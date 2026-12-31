"""Pre-Delivery Inspection (PDI) API — per-SO reports with spec vs observed
dimensions, surface checks and auto out-of-spec flags. Same contract as the Node
app: Neon table `pdi_reports`, auto report number BSCQMS-PRD-009-<DDMMYY>-<NN>,
a CSV register on OneDrive and a per-report PDF."""
import json
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import JSONResponse, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel

from .. import db, graph, odsync, insp_data
from ..auth import require_employee, current_employee
from ..config import ONEDRIVE_BASE
from .. import config as _pcfg
AGENT_TOKEN = getattr(_pcfg, "AGENT_TOKEN", "BSC@123")
from ..pdfgen import build_pdi_pdf, build_wil_pdi_pdf

router = APIRouter(prefix="/pdi", tags=["pdi"])
IST = ZoneInfo("Asia/Kolkata")
_ensured = False

PDI_TOL = {"thickness": 0.5, "width": 5, "length": 10}
CSV_PATH = f"{ONEDRIVE_BASE}/Pre-Delivery/PDI_Register.csv"
# Wheels India pre-delivery inspection reports (WIL format) save under their own folder.
WIL_FOLDER = f"{ONEDRIVE_BASE}/WIL PRE-DELIVERY INSPECTION REPORT FOLDER"
# Excel log, mirroring the Inward/Quality/Shearing logs (an Excel Table the app appends to).
PDI_XLSX = f"{ONEDRIVE_BASE}/Pre-Delivery/PDI_Log.xlsx"
PDI_TABLE = "PDILog"
PDI_HEADERS = ["Report No", "Date", "Customer", "SO No", "Slip No", "Dispatch Date", "Make",
               "Spec Thk", "Spec Width", "Spec Length", "Obs Thk", "Obs Width", "Obs Length",
               "Qty", "Weight", "Line", "Water", "Colour", "Sticker", "Waviness",
               "Inspected By", "Reviewed By", "Approved By", "Created By", "Created At", "Remarks"]


def _xl_dt(v):
    """An Excel serial date-time read back through Graph -> 'dd-Mon-yyyy HH:MM' text."""
    try:
        return (datetime(1899, 12, 30) + timedelta(days=float(v))).strftime("%d-%b-%Y %H:%M")
    except Exception:
        return v


def _item_blank(it: dict) -> bool:
    if not isinstance(it, dict):
        return True
    vals = [it.get(k) for k in ("so", "slip", "qty", "wt", "make")]
    return not any(str(v or "").strip() for v in vals)


def _pdi_rows(rep: dict, date_val=None) -> list:
    """One log row per inspected item (SO line) of a report — full details, like the other logs."""
    head = [rep.get("report_no", ""), date_val if date_val is not None else rep.get("report_date", ""),
            (rep.get("customer") or "").strip()]
    tail = [rep.get("inspected_by", ""), rep.get("reviewed_by", ""), rep.get("approved_by", ""),
            rep.get("created_by", ""), rep.get("created_at", "")]
    items = [it for it in (rep.get("items") or []) if not _item_blank(it)]
    if not items:
        return [head + [""] * 17 + tail + ["No items entered"]]
    out = []
    for it in items:
        sp, ob, ck = it.get("spec") or {}, it.get("obs") or {}, it.get("checks") or {}
        out.append(head + [
            str(it.get("so") or "").strip(), str(it.get("slip") or "").strip(),
            str(it.get("date") or "").strip(), str(it.get("make") or "").strip(),
            sp.get("th", ""), sp.get("wd", ""), sp.get("len", ""),
            ob.get("th", ""), ob.get("wd", ""), ob.get("len", ""),
            str(it.get("qty") or "").strip(), str(it.get("wt") or "").strip(),
            ck.get("line", ""), ck.get("water", ""), ck.get("colour", ""), ck.get("sticker", ""),
            ck.get("waviness", "")] + tail + [""])
    return out


def _pdi_row(rep: dict) -> list:          # kept for any old caller: first item row
    return _pdi_rows(rep)[0]


async def _write_pdi_excel(token, rep: dict, dedupe: bool = False):
    """Append one row to PDI_Log.xlsx (PDILog table). Returns 'no-log' if the file hasn't
    been created yet (run /pdi/admin/create-log once), or 'exists' when the report is already
    logged (dedupe)."""
    item_id = await graph.get_item_id(token, PDI_XLSX)
    if not item_id:
        return "no-log"
    if dedupe:
        names = {str(x).strip() for x in await graph.column_values(token, item_id, PDI_TABLE, 0)}
        if (rep.get("report_no") or "").strip() in names:
            return "exists"
    cols = await graph.table_columns(token, item_id, PDI_TABLE)
    rows = _pdi_rows(rep)
    if cols:
        rows = [(r + [""] * len(cols))[:len(cols)] for r in rows]
    await graph.add_table_rows(token, item_id, PDI_TABLE, rows)


@router.get("/admin/create-log")
async def pdi_create_log(token: str = Query(default=""), overwrite: int = Query(default=0),
                         emp: Optional[dict] = Depends(current_employee)):
    """Create PDI_Log.xlsx (with the PDILog table) in the Pre-Delivery folder if it's missing,
    so Pre-delivery gets an Excel log like the other modules. Admin or ?token=AGENT_TOKEN.
    ?overwrite=1 replaces an existing file with a fresh empty one (headers only)."""
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    try:
        from openpyxl.utils import get_column_letter
        addr = f"Sheet1!A1:{get_column_letter(len(PDI_HEADERS))}1"
        gtok = await graph.get_token()
        item_id = await graph.get_item_id(gtok, PDI_XLSX)
        # File already there: the headers exist, only the table may be missing (Excel's repair
        # can drop it). Just ADD the table — no re-upload, so a brief lock is far less likely.
        if item_id and not int(overwrite or 0):
            cols = await graph.table_columns(gtok, item_id, PDI_TABLE)
            if cols:
                return {"ok": True, "status": "already has table", "path": PDI_XLSX,
                        "table": PDI_TABLE, "columns": cols}
            tname, detail = await graph.create_table(gtok, item_id, addr, PDI_TABLE)
            return {"ok": True, "status": "table added to existing file", "path": PDI_XLSX,
                    "table": tname or PDI_TABLE, "table_created": bool(tname), "detail": detail}
        # New file (or overwrite=1): build header-only xlsx, upload, then create the table.
        import io
        from openpyxl import Workbook
        wb = Workbook(); ws = wb.active; ws.title = "Sheet1"
        ws.append(PDI_HEADERS)
        buf = io.BytesIO(); wb.save(buf)
        await graph.upload_file(gtok, PDI_XLSX, buf.getvalue(),
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        item_id = await graph.get_item_id(gtok, PDI_XLSX)
        tname, detail = await graph.create_table(gtok, item_id, addr, PDI_TABLE)
        return {"ok": True, "status": ("overwritten" if item_id else "created"),
                "path": PDI_XLSX, "table": tname or PDI_TABLE,
                "table_created": bool(tname), "detail": detail, "columns": PDI_HEADERS}
    except Exception as e:
        import traceback
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}",
                                     "trace": traceback.format_exc()[-800:]})


def _rep_from_row(d: dict) -> dict:
    """Build the log/PDF 'rep' dict from a pdi_reports DB row (same shape od_sync uses)."""
    ca = d.get("created_at")
    return {"report_no": d.get("report_no") or "", "report_date": str(d.get("report_date") or ""),
            "customer": d.get("customer") or "", "items": odsync.as_obj(d.get("items"), []) or [],
            "inspected_by": d.get("inspected_by") or "", "reviewed_by": d.get("reviewed_by") or "",
            "approved_by": d.get("approved_by") or "", "created_by": d.get("created_by") or "",
            "created_at": ca.astimezone(IST).strftime("%d-%b-%Y %H:%M") if ca else ""}


@router.get("/admin/sync-log")
async def pdi_sync_log(token: str = Query(default=""), limit: int = Query(default=0),
                       emp: Optional[dict] = Depends(current_employee)):
    """Reconcile PDI_Log.xlsx with the database: append EVERY pdi_reports entry that is not yet
    in the log, and skip any already present (matched by Report No). Idempotent and safe to
    re-run — it never creates a duplicate and never misses a report, so running it once
    back-fills all existing reports and running it any time catches a report a live save missed.
    Admin or ?token=AGENT_TOKEN. Optional &limit=N caps how many are added in one run (re-run to
    continue); 0 = no cap. Returns a summary."""
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    await ensure_table()
    try:
        gtok = await graph.get_token()
        item_id = await graph.get_item_id(gtok, PDI_XLSX)
        if not item_id:
            raise HTTPException(400, "PDI_Log.xlsx not found — run /pdi/admin/create-log first.")
        # One read of the existing Report No column -> the dedupe set (never duplicate a report).
        existing = {str(x).strip() for x in await graph.column_values(gtok, item_id, PDI_TABLE, 0)}
        cols = await graph.table_columns(gtok, item_id, PDI_TABLE)
        width = len(cols) if cols else len(PDI_HEADERS)
        rows = await db.fetch("SELECT * FROM pdi_reports ORDER BY created_at ASC NULLS FIRST, id ASC")
        to_add, added_nos, skipped = [], [], 0
        for r in rows:
            d = dict(r)
            rno = (d.get("report_no") or "").strip()
            if not rno:
                continue
            if rno in existing:            # already logged -> never add a second time
                skipped += 1
                continue
            existing.add(rno)              # guard against any duplicate within this run too
            to_add.extend((r + [""] * width)[:width] for r in _pdi_rows(_rep_from_row(d)))
            added_nos.append(rno)
            if limit and len(to_add) >= limit:
                break
        if to_add:
            await graph.add_table_rows(gtok, item_id, PDI_TABLE, to_add)
        remaining = max(0, len([r for r in rows if (dict(r).get("report_no") or "").strip()])
                        - skipped - len(added_nos)) if limit else 0
        return {"ok": True, "db_reports": len(rows), "already_in_log": skipped,
                "added": len(added_nos), "remaining": remaining,
                "added_report_nos": added_nos[:100]}
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}",
                                     "trace": traceback.format_exc()[-800:]})


@router.get("/admin/rebuild-log")
async def pdi_rebuild_log(token: str = Query(default=""), emp: Optional[dict] = Depends(current_employee)):
    """Regenerate PDI_Log.xlsx from the database in DATE ORDER — oldest at the top, the most
    recent report at the BOTTOM — with the Date column stored as a real Excel date (so it sorts
    and filters as a date, not text). It rebuilds a clean, ordered, duplicate-free copy of every
    report from the database (the source of truth), so nothing is lost. New reports keep appending
    at the bottom, so the order stays correct. Admin or ?token=AGENT_TOKEN.
    NOTE: close PDI_Log.xlsx in Excel/browser first, or OneDrive may report the file as locked."""
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    await ensure_table()
    try:
        import io
        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter
        # Oldest first so the newest ("current") report ends up at the bottom of the sheet.
        rows = await db.fetch(
            "SELECT * FROM pdi_reports ORDER BY "
            "COALESCE(report_date, created_at::date) ASC NULLS FIRST, created_at ASC, id ASC")
        gtok = await graph.get_token()
        # Reports that are in the current log but no longer in the database (deleted in the app)
        # are carried over as one row with a note, so the log never silently loses a line.
        carried = []
        old_id = await graph.get_item_id(gtok, PDI_XLSX)
        backup = ""
        if old_id:
            raw = await graph.download_item(gtok, old_id)
            if raw:
                backup = f"{ONEDRIVE_BASE}/Pre-Delivery/Backup/PDI_Log_{datetime.now(IST).strftime('%Y%m%d_%H%M%S')}.xlsx"
                await graph.upload_file(gtok, backup, raw,
                                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            ocols, orows = await graph.read_table(gtok, old_id, PDI_TABLE)
            db_nos = {(dict(r).get("report_no") or "").strip() for r in rows}
            ix = {str(c).strip().lower(): i for i, c in enumerate(ocols)}
            seen = set()
            for o in orows:
                g = lambda k: (o[ix[k]] if k in ix and ix[k] < len(o) else "")
                rno = str(g("report no") or "").strip()
                if rno and rno not in db_nos and rno not in seen:
                    seen.add(rno)
                    dv = g("date")
                    try:
                        dv = (datetime(1899, 12, 30) + timedelta(days=float(dv))).date()
                    except Exception:
                        pass
                    carried.append([rno, dv, str(g("customer") or "").strip()] + [""] * 17 +
                                   [g("inspected by"), g("reviewed by"), g("approved by"), g("created by"),
                                    _xl_dt(g("created at")), "Deleted in app - item details no longer available"])
        wb = Workbook(); ws = wb.active; ws.title = "Sheet1"
        ws.append(PDI_HEADERS)
        allrows = []
        for r in rows:
            d = dict(r)
            rd = d.get("report_date")
            ca = d.get("created_at")
            date_val = rd or (ca.date() if ca else None)   # real date; fall back to the created date
            for x in _pdi_rows(_rep_from_row(d), date_val):
                allrows.append(x)
        allrows.extend(carried)
        allrows.sort(key=lambda x: (str(x[1]), str(x[0])))
        for x in allrows:
            ws.append(x)
        nrows = len(allrows)
        for cell in ws["B"][1:]:                            # Date column -> real date format
            cell.number_format = "dd-mmm-yyyy"
        ws.column_dimensions["B"].width = 13
        for i, h in enumerate(PDI_HEADERS, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(10, min(26, len(h) + 4))
        ws.column_dimensions["A"].width = 27
        ws.column_dimensions["Z"].width = 40
        buf = io.BytesIO(); wb.save(buf)
        await graph.upload_file(gtok, PDI_XLSX, buf.getvalue(),
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        item_id = await graph.get_item_id(gtok, PDI_XLSX)
        addr = f"Sheet1!A1:{get_column_letter(len(PDI_HEADERS))}{nrows + 1}"
        tname, detail = await graph.create_table(gtok, item_id, addr, PDI_TABLE)
        return {"ok": True, "reports": len(rows), "rows": nrows, "carried_deleted": [c[0] for c in carried], "backup": backup, "path": PDI_XLSX, "table": tname or PDI_TABLE,
                "order": "oldest at top, current (newest) at bottom", "detail": detail}
    except Exception as e:
        import traceback
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": f"{type(e).__name__}: {str(e)[:400]}",
                                     "trace": traceback.format_exc()[-800:]})


async def ensure_table():
    global _ensured
    if _ensured:
        return
    await db.execute("""
        CREATE TABLE IF NOT EXISTS pdi_reports (
            id SERIAL PRIMARY KEY, report_no TEXT UNIQUE, report_date DATE, customer TEXT,
            items JSONB, inspected_by TEXT, reviewed_by TEXT, approved_by TEXT,
            pdf_path TEXT, created_by TEXT, created_at TIMESTAMPTZ DEFAULT now(),
            updated_at TIMESTAMPTZ, wheels_india BOOLEAN DEFAULT FALSE, wil_pdf_path TEXT,
            wil_rows INTEGER DEFAULT 36, wil_meta JSONB)
    """)
    # Self-heal: older copies of this table may be missing newer columns, which
    # makes the ON CONFLICT ... DO UPDATE (e.g. updated_at=now()) fail. Add any gaps.
    for col, typ in (("report_date", "DATE"), ("customer", "TEXT"), ("items", "JSONB"),
                     ("inspected_by", "TEXT"), ("reviewed_by", "TEXT"), ("approved_by", "TEXT"),
                     ("pdf_path", "TEXT"), ("created_by", "TEXT"),
                     ("created_at", "TIMESTAMPTZ"), ("updated_at", "TIMESTAMPTZ"),
                     ("wheels_india", "BOOLEAN DEFAULT FALSE"), ("wil_pdf_path", "TEXT"),
                     ("wil_rows", "INTEGER DEFAULT 36"), ("wil_meta", "JSONB")):
        try:
            await db.execute(f"ALTER TABLE pdi_reports ADD COLUMN IF NOT EXISTS {col} {typ}")
        except Exception as e:
            print("[pdi-ensure]", col, e)
    _ensured = True


def _emp_name(emp: dict) -> str:
    return emp.get("name") or emp.get("emp_no") or ""


async def _next_number(wil: bool = False) -> str:
    d = datetime.now(IST)
    ddmmyy = f"{d.day:02d}{d.month:02d}{str(d.year)[-2:]}"
    if wil:
        # WIL reports get their own series: BSCQMS-WIL-<DDMMYY>-<NN> (NN is the 4th part).
        prefix = f"BSCQMS-WIL-{ddmmyy}-"
        idx = 4
    else:
        prefix = f"BSCQMS-PRD-009-{ddmmyy}-"
        idx = 5
    n = await db.fetchval(
        f"SELECT COALESCE(MAX((split_part(report_no,'-',{idx}))::int),0) FROM pdi_reports "
        "WHERE report_no LIKE $1", prefix + "%")
    return prefix + f"{int(n or 0) + 1:02d}"


@router.get("/next-number")
async def pdi_next(wil: int = Query(default=0), emp: dict = Depends(require_employee)):
    await ensure_table()
    return JSONResponse({"report_no": await _next_number(wil=bool(wil))}, headers={"Cache-Control": "no-store"})


async def _append_csv(token, row: dict):
    ex = await graph.read_text(token, CSV_PATH) or (
        "Report No,Date,Customer,Items,Inspected By,Reviewed By,Approved By,Created By,Created At\n")
    key = odsync.csv_cell(row["report_no"]) + ","
    if ex.startswith(key) or ("\n" + key) in ex:
        return "exists"
    line = odsync.csv_line([
        row["report_no"], row["report_date"], row["customer"],
        f"{len(row.get('items') or [])} item(s)", row["inspected_by"],
        row.get("reviewed_by", ""), row.get("approved_by", ""), row.get("created_by", ""),
        row.get("created_at", "")])
    if not ex.endswith("\n"):
        ex += "\n"
    await graph.upload_file(token, CSV_PATH, (ex + line).encode("utf-8"), "text/csv")


async def od_sync(rno: str, dedupe: bool = False, pdf: bool = True) -> dict:
    """PDF -> Pre-Delivery/PDF/<Mon-YYYY>/<date>/<report no>.pdf, a line in PDI_Register.csv, and a row in
    PDI_Log.xlsx (awaited). pdf=False skips the PDF and writes only the CSV + Excel log."""
    await ensure_table()
    st = odsync.Steps("pdi", rno)
    row = await db.fetchrow("SELECT * FROM pdi_reports WHERE report_no=$1", rno)
    if not row:
        st.fail("record", "not found in database")
        return await odsync.record(st)
    d = dict(row)
    ca = d.get("created_at")
    rep = {"report_no": d["report_no"], "report_date": str(d.get("report_date") or ""),
           "customer": d.get("customer") or "", "items": odsync.as_obj(d.get("items"), []) or [],
           "inspected_by": d.get("inspected_by") or "", "reviewed_by": d.get("reviewed_by") or "",
           "approved_by": d.get("approved_by") or "", "created_by": d.get("created_by") or "",
           "wheels_india": bool(d.get("wheels_india")), "wil_rows": int(d.get("wil_rows") or 36),
           "wil_meta": odsync.as_obj(d.get("wil_meta"), {}) or {},
           "created_at": ca.astimezone(IST).strftime("%d-%b-%Y %H:%M") if ca else ""}
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in rno)
    dfold = odsync.month_date(d.get("report_date") or ca)
    token = await st.run("OneDrive sign-in", graph.get_token())
    if token:
        if rep["wheels_india"]:
            # WIL report is its own thing: save ONLY the WIL PDF to the WIL folder — no
            # Pre-Delivery PDI PDF, and no PDI register/Excel entry (keeps the two separate).
            wpath = f"{WIL_FOLDER}/{dfold}/{safe}.pdf"
            await st.run("WIL PDI report", graph.upload_file(token, wpath, build_wil_pdi_pdf(rep),
                                                             "application/pdf"))
            if "WIL PDI report" in st.saved:
                await db.execute("UPDATE pdi_reports SET wil_pdf_path=$1 WHERE report_no=$2", wpath, rno)
        else:
            # File under Pre-Delivery/PDF/<Mon-YYYY>/<date>/ to match the other streams
            # (Quality/PDF, Shearing/PDF, Inward/PDF) and the existing report folders.
            path = f"{ONEDRIVE_BASE}/Pre-Delivery/PDF/{dfold}/{safe}.pdf"
            if pdf:
                await st.run("PDF report", graph.upload_file(token, path, build_pdi_pdf(rep, PDI_TOL),
                                                             "application/pdf"))
                if "PDF report" in st.saved:
                    await db.execute("UPDATE pdi_reports SET pdf_path=$1 WHERE report_no=$2", path, rno)
            await st.run("Register CSV (PDI_Register.csv)", _append_csv(token, rep))
            await st.run("Excel log (PDI_Log.xlsx)", _write_pdi_excel(token, rep, dedupe))
    return await odsync.record(st)


class PdiIn(BaseModel):
    report_no: str
    report_date: Optional[str] = None
    customer: Optional[str] = ""
    items: list = []
    inspected_by: Optional[str] = ""
    reviewed_by: Optional[str] = ""
    approved_by: Optional[str] = ""
    wheels_india: Optional[bool] = False
    wil_rows: Optional[int] = 36
    wil_meta: Optional[dict] = None


@router.get("/list")
async def pdi_list(wil: int = Query(default=-1), emp: dict = Depends(require_employee)):
    """Report register. wil=1 -> only Wheels India (WIL) reports; wil=0 -> only normal PDI
    (exclude WIL); default (-1) -> everything. This keeps the PDI page and the WIL page
    showing separate lists while sharing one table."""
    await ensure_table()
    where = ""
    if wil == 1:
        where = "WHERE wheels_india IS TRUE "
    elif wil == 0:
        where = "WHERE wheels_india IS NOT TRUE "
    rows = await db.fetch(
        "SELECT report_no,report_date,customer,inspected_by,created_by,created_at,pdf_path,"
        "wheels_india,"
        "CASE WHEN jsonb_typeof(items)='array' THEN jsonb_array_length(items) ELSE 0 END "
        "AS item_count FROM pdi_reports " + where +
        "ORDER BY created_at DESC LIMIT 3000")
    return JSONResponse(jsonable_encoder([dict(r) for r in rows]),
                        headers={"Cache-Control": "no-store"})


@router.get("/record")
async def pdi_record(report_no: str = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM pdi_reports WHERE report_no=$1", report_no)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    items = d.get("items")
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            items = []
    return JSONResponse(jsonable_encoder({
        "report_no": d["report_no"], "report_date": d.get("report_date"),
        "customer": d.get("customer"), "inspected_by": d.get("inspected_by"),
        "wheels_india": bool(d.get("wheels_india")), "wil_rows": int(d.get("wil_rows") or 36),
        "wil_meta": odsync.as_obj(d.get("wil_meta"), {}) or {},
        "items": items or []}), headers={"Cache-Control": "no-store"})


def _rep(body: PdiIn):
    return {"report_no": body.report_no.strip(), "report_date": body.report_date or "",
            "customer": body.customer or "", "items": body.items or [],
            "inspected_by": body.inspected_by or "", "reviewed_by": body.reviewed_by or "",
            "approved_by": body.approved_by or ""}


def _alnum_key(x) -> str:
    return "".join(ch for ch in str(x or "") if ch.isalnum()).upper()


@router.get("/wil-invoice-lookup")
async def wil_invoice_lookup(q: str = Query(...), emp: dict = Depends(require_employee)):
    """Fetch Invoice (dispatch) No + Date from the SAP dispatch feed for a Wheels India
    Sales Order No or Customer PO (NumAtCard). Read-only — never writes to SAP.
    Returns the matching deliveries, most recent first."""
    key = _alnum_key(q)
    if not key:
        return JSONResponse({"matches": []}, headers={"Cache-Control": "no-store"})
    if not insp_data.is_configured():
        raise HTTPException(503, "SAP feed not configured")
    try:
        rows = await insp_data.dispatch()
    except Exception as e:
        raise HTTPException(502, f"SAP feed not reachable: {e}")
    out = []
    for r in rows:
        if _alnum_key(r.get("SO_No")) == key or _alnum_key(r.get("NumAtCard")) == key:
            # Qty is present only once the SAP dispatch export adds a delivered-quantity column.
            out.append({"invoice_no": str(r.get("DispatchDoc") or ""),
                        "invoice_date": (str(r.get("DispatchDate") or ""))[:10],
                        "so_no": str(r.get("SO_No") or ""),
                        "customer_po": str(r.get("NumAtCard") or ""),
                        "customer": str(r.get("Customer") or ""),
                        "qty": str(r.get("Qty") or r.get("Quantity") or "")})
    out.sort(key=lambda x: x["invoice_date"], reverse=True)
    return JSONResponse({"matches": out}, headers={"Cache-Control": "no-store"})


@router.get("/wil-batch-lookup")
async def wil_batch_lookup(q: str = Query(...), emp: dict = Depends(require_employee)):
    """Fetch Quantity + Heat/Batch (and dimensions) from the SAP inward/production feeds
    for a Coil No or Batch No. Read-only — never writes to SAP. Most recent first."""
    key = insp_data.norm(q)
    if not key or len(key) < 3:
        return JSONResponse({"matches": []}, headers={"Cache-Control": "no-store"})
    if not insp_data.is_configured():
        raise HTTPException(503, "SAP feed not configured")
    try:
        inward = await insp_data.inward()
        prod = await insp_data.production()
    except Exception as e:
        raise HTTPException(502, f"SAP feed not reachable: {e}")
    out = []
    for r in prod:
        toks = insp_data.coil_tokens(r.get("CoilNo"))
        if key in toks or key == insp_data.norm(r.get("CoilNo")):
            dims = insp_data.parse_dims(r.get("OutDescr"))
            out.append({"source": "production", "batch": str(r.get("CoilNo") or ""),
                        "coil_no": str(r.get("CoilNo") or ""), "qty": str(r.get("Qty") or ""),
                        "grade": str(r.get("Grade") or ""), "descr": str(r.get("OutDescr") or ""),
                        "date": (str(r.get("ProdDate") or ""))[:10],
                        "thk": dims["thk"], "wid": dims["wid"], "len": dims["len"]})
    for r in inward:
        toks = insp_data.coil_tokens(r.get("CoilNo"))
        if key in toks or key == insp_data.norm(r.get("CoilNo")) or key == insp_data.norm(r.get("SapBatch")):
            dims = insp_data.parse_dims(r.get("Descr"))
            out.append({"source": "inward", "batch": str(r.get("SapBatch") or r.get("CoilNo") or ""),
                        "coil_no": str(r.get("CoilNo") or ""), "qty": str(r.get("Qty") or ""),
                        "grade": "", "descr": str(r.get("Descr") or ""),
                        "date": (str(r.get("GRPODate") or ""))[:10],
                        "thk": dims["thk"], "wid": dims["wid"], "len": dims["len"]})
    out.sort(key=lambda x: x["date"], reverse=True)
    return JSONResponse({"matches": out}, headers={"Cache-Control": "no-store"})


@router.post("/wil-preview")
async def pdi_wil_preview(body: PdiIn, emp: dict = Depends(require_employee)):
    """Build the WIL-format report straight from the form (no save needed), so the
    'View WIL report' button works before the report is submitted."""
    rep = _rep(body)
    rep["wheels_india"] = bool(body.wheels_india)
    rep["wil_rows"] = 80 if int(body.wil_rows or 36) >= 80 else 36
    rep["wil_meta"] = body.wil_meta or {}
    pdf = build_wil_pdi_pdf(rep)
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in (rep["report_no"] or "WIL")) or "WIL"
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{safe}_WIL.pdf"',
                             "Cache-Control": "no-store"})


@router.post("/submit")
async def pdi_submit(body: PdiIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    rno = (body.report_no or "").strip()
    if not rno:                       # auto-assign if the form didn't have a number yet
        rno = await _next_number(wil=bool(body.wheels_india))
    by = _emp_name(emp)
    try:
        rdate = date.fromisoformat(str(body.report_date)[:10]) if body.report_date else None
    except ValueError:
        rdate = None
    _today = datetime.now(IST).date()
    if rdate and rdate > _today:
        raise HTTPException(400, "Report date cannot be in the future — select today or a past date")
    for _it in (body.items or []):
        _dv = str((_it or {}).get("date") or "")[:10]
        try:
            _idt = date.fromisoformat(_dv) if _dv else None
        except ValueError:
            _idt = None
        if _idt and _idt > _today:
            raise HTTPException(400, "An item date cannot be in the future — select today or a past date")
    try:
        await db.execute(
            "INSERT INTO pdi_reports (report_no,report_date,customer,items,inspected_by,reviewed_by,"
            "approved_by,created_by,wheels_india,wil_rows,wil_meta) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) "
            "ON CONFLICT (report_no) DO UPDATE SET report_date=EXCLUDED.report_date,"
            "customer=EXCLUDED.customer,items=EXCLUDED.items,inspected_by=EXCLUDED.inspected_by,"
            "reviewed_by=EXCLUDED.reviewed_by,approved_by=EXCLUDED.approved_by,"
            "wheels_india=EXCLUDED.wheels_india,wil_rows=EXCLUDED.wil_rows,"
            "wil_meta=EXCLUDED.wil_meta,updated_at=now()",
            rno, rdate, body.customer or "", (body.items or []),
            body.inspected_by or "", body.reviewed_by or "", body.approved_by or "", by,
            bool(body.wheels_india), (80 if int(body.wil_rows or 36) >= 80 else 36),
            (json.dumps(body.wil_meta) if body.wil_meta else None))
    except Exception as e:
        print("[pdi-submit]", repr(e))
        raise HTTPException(500, f"Save failed: {e}")
    # dedupe=True so a re-submit / edit of the same report never appends a SECOND Excel-log row
    # (the first row stays; the DB row is updated). This is what keeps PDI_Log.xlsx duplicate-free.
    od = await od_sync(rno, dedupe=True)  # awaited: Vercel kills post-response work
    return {"ok": True, "report_no": rno, "onedrive": od}


class DelIn(BaseModel):
    report_no: str


@router.post("/delete")
async def pdi_delete(body: DelIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    await db.execute("DELETE FROM pdi_reports WHERE report_no=$1", body.report_no)
    return {"ok": True}


@router.get("/pdf")
async def pdi_pdf(report_no: str = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM pdi_reports WHERE report_no=$1", report_no)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    items = d.get("items")
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            items = []
    rep = {"report_no": d["report_no"], "report_date": str(d.get("report_date") or ""),
           "customer": d.get("customer") or "", "items": items or [],
           "inspected_by": d.get("inspected_by") or ""}
    pdf = build_pdi_pdf(rep, PDI_TOL)
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(report_no))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{safe}.pdf"',
                             "Cache-Control": "no-store"})


@router.get("/wil-pdf")
async def pdi_wil_pdf(report_no: str = Query(...), emp: dict = Depends(require_employee)):
    """The Wheels India (WIL) format pre-delivery inspection report for a PDI record."""
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM pdi_reports WHERE report_no=$1", report_no)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    items = d.get("items")
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            items = []
    rep = {"report_no": d["report_no"], "report_date": str(d.get("report_date") or ""),
           "customer": d.get("customer") or "", "items": items or [],
           "inspected_by": d.get("inspected_by") or "", "wheels_india": bool(d.get("wheels_india")),
           "wil_rows": int(d.get("wil_rows") or 36),
           "wil_meta": odsync.as_obj(d.get("wil_meta"), {}) or {}}
    pdf = build_wil_pdi_pdf(rep)
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(report_no))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{safe}_WIL.pdf"',
                             "Cache-Control": "no-store"})
