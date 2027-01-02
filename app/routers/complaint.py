"""Quality Complaint API — customer & vendor complaint intake with a register
and status tracking (Open → Under Investigation → Resolved → Closed). Stores to
Neon (`quality_complaints`), uploads defect photos and document attachments to
OneDrive, and (awaited, see app/odsync.py) writes the PDF to Complaints/PDF/,
keeps the row in the legacy Complaints_Log.xlsx (table ComplaintsLog) up to date
on every status change, and appends the CSV register."""
import base64
import json
import re
from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import JSONResponse, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel

from .. import db, graph, odsync, notify
from ..auth import require_employee
from ..config import ONEDRIVE_BASE
from ..pdfgen import build_complaint_pdf

router = APIRouter(prefix="/complaint", tags=["complaint"])
IST = ZoneInfo("Asia/Kolkata")
_ensured = False

CSV_PATH = f"{ONEDRIVE_BASE}/Complaints/Complaints_Register.csv"
LOG_XLSX = f"{ONEDRIVE_BASE}/Complaints/Complaints_Log.xlsx"
LOG_TABLE = "ComplaintsLog"
_DATAURL = re.compile(r"^data:([^;]+);base64,(.+)$", re.I | re.S)

_FIELDS = ("source", "filed_by", "qc_date", "customer_name", "customer_email", "grade",
           "dimensions", "batch_number", "tc_number", "invoice_no", "invoice_date",
           "quantity", "mill", "vendor_name", "vendor_email", "defect_description",
           "status", "resolution")


async def ensure_table():
    global _ensured
    if _ensured:
        return
    await db.execute("""
        CREATE TABLE IF NOT EXISTS quality_complaints (
            id SERIAL PRIMARY KEY, complaint_no TEXT UNIQUE, source TEXT, filed_by TEXT,
            qc_date DATE, customer_name TEXT, customer_email TEXT, grade TEXT, dimensions TEXT,
            batch_number TEXT, tc_number TEXT, invoice_no TEXT, invoice_date DATE, quantity TEXT,
            mill TEXT, vendor_name TEXT, vendor_email TEXT, defect_description TEXT,
            status TEXT DEFAULT 'Open', resolution TEXT, payload JSONB, pdf_path TEXT,
            created_by TEXT, created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ)
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS ix_qc_date ON quality_complaints (qc_date)")
    # workflow columns (added safely)
    for col, typ in (("decision", "TEXT"), ("handler", "TEXT"), ("sales_reviewer", "TEXT"),
                     ("customer_message", "TEXT"), ("stage_log", "JSONB")):
        await db.execute(f"ALTER TABLE quality_complaints ADD COLUMN IF NOT EXISTS {col} {typ}")
    _ensured = True


# ---- workflow state machine ----
PROD_PENDING = {"Open", "Under Review", "Vendor Notified", "Escalated for Re-review"}
SALES_PENDING = {"Pending Sales Review", "Awaiting Customer Response"}
DONE = {"Resolved", "Closed", "Declined"}


def _queue_of(status: str) -> str:
    s = status or "Open"
    if s in SALES_PENDING:
        return "sales"
    if s in DONE:
        return "done"
    return "production"


def _emp_name(emp: dict) -> str:
    return emp.get("name") or emp.get("emp_no") or ""


def _safe(s, n=50):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s or ""))[:n]


def _series(source: str) -> str:
    """Customer complaints use CMP-YYYY-NNN; vendor / internal complaints (e.g. raised
    by BSC on SAIL) keep BSC-QC-YYYY-NNN."""
    return "BSC-QC" if (source or "Customer").strip().lower().startswith("v") else "CMP"


async def _next_number(source: str = "Customer") -> str:
    yr = datetime.now(IST).year
    pre = f"{_series(source)}-{yr}-"
    n = await db.fetchval(
        "SELECT COALESCE(MAX(substring(complaint_no from '([0-9]+)$')::int),0) "
        "FROM quality_complaints WHERE complaint_no LIKE $1", pre + "%")
    return f"{pre}{int(n or 0) + 1:03d}"


@router.get("/next-number")
async def qc_next(source: str = Query("Customer"), emp: dict = Depends(require_employee)):
    await ensure_table()
    return JSONResponse({"complaint_no": await _next_number(source)}, headers={"Cache-Control": "no-store"})


async def _upload_asset(token, folder: str, name: str, data_url: str) -> Optional[dict]:
    m = _DATAURL.match(data_url or "")
    if not m:
        return None
    ctype = m.group(1)
    try:
        raw = base64.b64decode(m.group(2))
    except Exception:
        return None
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
           "application/pdf": "pdf"}.get(ctype, "bin")
    fname = _safe(name) or f"file.{ext}"
    if "." not in fname:
        fname += "." + ext
    path = f"{ONEDRIVE_BASE}/Complaints/{folder}/{fname}"
    try:
        await graph.upload_file(token, path, raw, ctype)
        return {"name": name, "path": path}
    except Exception as e:
        print("[qc-asset]", e)
        return None


async def _handle_assets(cno: str, attachments: dict, photos: list) -> dict:
    out = {"attachments": {}, "photos": []}
    try:
        token = await graph.get_token()
        stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
        for key in ("po", "so", "tc", "invoice"):
            a = (attachments or {}).get(key)
            if a and a.get("data"):
                r = await _upload_asset(token, _safe(cno), f"{cno}_{key}_{a.get('name') or key}", a["data"])
                if r:
                    out["attachments"][key] = r
        for i, p in enumerate(photos or []):
            r = await _upload_asset(token, _safe(cno), f"{cno}_photo_{i+1}_{stamp}.jpg", p)
            if r:
                out["photos"].append(r["path"])
    except Exception as e:
        print("[qc-assets]", e)
    return out


def _image_pdf_page(label: str, img_bytes: bytes) -> Optional[bytes]:
    """Render one Letter page with `label` at the top and the image scaled to fit."""
    try:
        import io as _io
        from PIL import Image, ImageOps
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas as _canvas
        im = Image.open(_io.BytesIO(img_bytes))
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        pw, ph = letter
        m, top = 36, 54
        buf = _io.BytesIO()
        c = _canvas.Canvas(buf, pagesize=letter)
        c.setFont("Helvetica-Bold", 12)
        c.drawString(m, ph - 36, label)
        c.setStrokeColorRGB(0.85, 0.88, 0.93)
        c.line(m, ph - 42, pw - m, ph - 42)
        avail_w, avail_h = pw - 2 * m, ph - top - m
        iw, ih = im.size
        scale = min(avail_w / iw, avail_h / ih)
        dw, dh = iw * scale, ih * scale
        x = (pw - dw) / 2
        y = m + (avail_h - dh) / 2
        c.drawImage(ImageReader(im), x, y, dw, dh, preserveAspectRatio=True, mask="auto")
        c.showPage()
        c.save()
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        print("[qc-img-pdf]", e)
        return None


async def _asset_pdf_pages(token, payload: dict) -> list:
    """Download the complaint's uploaded files from OneDrive and return them as a list of
    PDF byte-blobs (images rendered to a labelled page, PDFs passed through), in a sensible
    order: Invoice, Test Certificate, PO, SO, then defect photos."""
    assets = (payload or {}).get("assets") or {}
    att = assets.get("attachments") or {}
    photos = assets.get("photos") or []
    jobs = []  # (label, path)
    for key, label in (("invoice", "INVOICE"), ("tc", "TEST CERTIFICATE"),
                       ("po", "PURCHASE ORDER"), ("so", "SALES ORDER")):
        a = att.get(key)
        if a and a.get("path"):
            jobs.append((label, a["path"]))
    for i, p in enumerate(photos):
        if p:
            jobs.append((f"DEFECT PHOTO {i + 1}", p))
    out = []
    for label, path in jobs:
        try:
            iid = await graph.get_item_id(token, path)
            if not iid:
                continue
            raw = await graph.download_item(token, iid)
            if not raw:
                continue
            if path.lower().endswith(".pdf") or raw[:5] == b"%PDF-":
                out.append(raw)
            else:
                page = _image_pdf_page(label, raw)
                if page:
                    out.append(page)
        except Exception as e:  # noqa: BLE001
            print("[qc-asset-page]", path, e)
    return out


async def _full_complaint_pdf(rep: dict, token, payload: dict) -> bytes:
    """The complaint report PDF with the uploaded invoice/TC/photos appended as pages."""
    base = build_complaint_pdf(rep)
    try:
        extra = await _asset_pdf_pages(token, payload) if token else []
    except Exception as e:  # noqa: BLE001
        print("[qc-full-pdf]", e)
        extra = []
    if not extra:
        return base
    try:
        import io as _io
        from pypdf import PdfReader, PdfWriter
        w = PdfWriter()
        for blob in [base] + extra:
            try:
                for pg in PdfReader(_io.BytesIO(blob)).pages:
                    w.add_page(pg)
            except Exception as e:  # noqa: BLE001
                print("[qc-merge-skip]", e)
        buf = _io.BytesIO()
        w.write(buf)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        print("[qc-merge]", e)
        return base


async def _append_csv(token, row: dict):
    ex = await graph.read_text(token, CSV_PATH) or (
        "Complaint No,Source,Date,Filed By,Customer,Grade,Batch,Invoice,Qty (T),Mill,"
        "Vendor,Status,Defect,Created By,Created At\n")
    key = odsync.csv_cell(row["complaint_no"]) + ","
    if ex.startswith(key) or ("\n" + key) in ex:
        return "exists"
    line = odsync.csv_line([
        row["complaint_no"], row["source"], row["qc_date"], row["filed_by"],
        row["customer_name"], row["grade"], row["batch_number"], row["invoice_no"],
        row["quantity"], row["mill"], row["vendor_name"], row["status"],
        row["defect_description"], row.get("created_by", ""), row.get("created_at_ist", "")])
    if not ex.endswith("\n"):
        ex += "\n"
    await graph.upload_file(token, CSV_PATH, (ex + line).encode("utf-8"), "text/csv")


def _log_row(d: dict) -> list:
    """Complaints_Log.xlsx column order — identical to the Node appendComplaintRow."""
    def s(v):
        return "" if v is None else str(v)
    done = (d.get("status") or "") in DONE
    upd = d.get("updated_at")
    return [
        s(d.get("complaint_no")), odsync.iso_z(d.get("created_at")), s(d.get("source")),
        s(d.get("filed_by")), s(d.get("customer_name")), s(d.get("batch_number")), s(d.get("grade")),
        s(d.get("dimensions")), s(d.get("tc_number")), s(d.get("invoice_no")),
        s(d.get("invoice_date") or ""), s(d.get("quantity")), s(d.get("mill")),
        s(d.get("defect_description")), "", s(d.get("status") or "Open"),
        s(d.get("handler")), "", s(d.get("decision")), s(d.get("vendor_name")),
        s(d.get("vendor_email")), s(d.get("resolution")),
        upd.astimezone(IST).strftime("%Y-%m-%d") if (done and upd) else "",
        s(d.get("customer_email")), "", s(d.get("sales_reviewer")), s(d.get("customer_message")),
        "", ""]


async def _upsert_log(token, d: dict):
    item_id = await graph.require_item_id(token, LOG_XLSX)
    cols = await graph.table_columns(token, item_id, LOG_TABLE)
    width = max(len(cols), 1)
    new = _log_row(d)
    ids = await graph.column_values(token, item_id, LOG_TABLE, 0)
    idx = next((i for i, v in enumerate(ids) if str(v).strip() == d["complaint_no"]), -1)
    if idx < 0:
        await graph.add_table_row(token, item_id, LOG_TABLE, (new + [""] * width)[:width])
        return
    cur = await graph.get_table_row(token, item_id, LOG_TABLE, idx)
    cur = (cur + [""] * width)[:width]
    for i, v in enumerate(new[:width]):   # only overwrite with values we actually hold
        if v != "":
            cur[i] = v
    await graph.update_table_row(token, item_id, LOG_TABLE, idx, cur)


async def od_sync(cno: str, dedupe: bool = False) -> dict:
    """PDF + Complaints_Log.xlsx row (added or updated) + CSV register. Awaited."""
    await ensure_table()
    st = odsync.Steps("complaint", cno)
    row = await db.fetchrow("SELECT * FROM quality_complaints WHERE complaint_no=$1", cno)
    if not row:
        st.fail("record", "not found in database")
        return await odsync.record(st)
    d = dict(row)
    payload = odsync.as_obj(d.get("payload"), {}) or {}
    rep = {f: (d.get(f) if d.get(f) is not None else "") for f in _FIELDS}
    rep.update({"complaint_no": cno, "created_by": d.get("created_by") or "",
                "qc_date": str(d.get("qc_date") or ""), "invoice_date": str(d.get("invoice_date") or ""),
                "assets": payload.get("assets", {}),
                "created_at_ist": d["created_at"].astimezone(IST).strftime("%d-%b-%Y %H:%M")
                if d.get("created_at") else ""})
    path = f"{ONEDRIVE_BASE}/Complaints/PDF/{_safe(cno)}_Defect_Report.pdf"
    token = await st.run("OneDrive sign-in", graph.get_token())
    if token:
        full_pdf = await _full_complaint_pdf(rep, token, payload)
        await st.run("PDF report", graph.upload_file(token, path, full_pdf,
                                                     "application/pdf"))
        if "PDF report" in st.saved:
            await db.execute("UPDATE quality_complaints SET pdf_path=$1 WHERE complaint_no=$2", path, cno)
        await st.run("Excel log (Complaints_Log.xlsx)", _upsert_log(token, d))
        await st.run("Register CSV", _append_csv(token, rep))
    return await odsync.record(st)


class QCIn(BaseModel):
    complaint_no: str
    source: Optional[str] = "Customer"
    filed_by: Optional[str] = ""
    qc_date: Optional[str] = None
    customer_name: Optional[str] = ""
    customer_email: Optional[str] = ""
    grade: Optional[str] = ""
    dimensions: Optional[str] = ""
    batch_number: Optional[str] = ""
    tc_number: Optional[str] = ""
    invoice_no: Optional[str] = ""
    invoice_date: Optional[str] = None
    quantity: Optional[str] = ""
    mill: Optional[str] = ""
    vendor_name: Optional[str] = ""
    vendor_email: Optional[str] = ""
    defect_description: Optional[str] = ""
    status: Optional[str] = "Open"
    resolution: Optional[str] = ""
    attachments: dict = {}
    photos: list = []
    email_cc: Optional[bool] = True     # "Email CC" checkbox — copy the customer on the mail
    send_mail: Optional[bool] = True    # send the complaint mail to the vendor on raise


def _d(v):
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _rep(body: QCIn, by: str, assets: dict) -> dict:
    r = {f: getattr(body, f) or "" for f in _FIELDS}
    r["complaint_no"] = body.complaint_no.strip()
    r["created_by"] = by
    r["assets"] = assets
    return r


@router.get("/list")
async def qc_list(emp: dict = Depends(require_employee)):
    await ensure_table()
    rows = await db.fetch(
        "SELECT complaint_no,source,qc_date,customer_name,grade,batch_number,invoice_no,"
        "quantity,mill,vendor_name,status,decision,handler,sales_reviewer,defect_description,"
        "pdf_path,created_by,created_at FROM quality_complaints ORDER BY created_at DESC LIMIT 3000")
    out = []
    for r in rows:
        d = dict(r)
        d["queue"] = _queue_of(d.get("status"))
        out.append(d)
    return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})


@router.get("/export.xlsx")
async def qc_export(emp: dict = Depends(require_employee)):
    """Download the full complaint log as an Excel file — every complaint with all
    the fields entered in the report (table columns plus any extra payload fields)."""
    import io
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    await ensure_table()
    rows = await db.fetch("SELECT * FROM quality_complaints ORDER BY created_at DESC")

    base_cols = [
        ("complaint_no", "Complaint No"), ("qc_date", "Date"), ("source", "Source"),
        ("filed_by", "Filed By"), ("customer_name", "Customer"), ("customer_email", "Customer Email"),
        ("grade", "Grade"), ("dimensions", "Dimensions"), ("batch_number", "Batch No"),
        ("tc_number", "TC No"), ("invoice_no", "Invoice No"), ("invoice_date", "Invoice Date"),
        ("quantity", "Quantity"), ("mill", "Mill"), ("vendor_name", "Vendor"),
        ("vendor_email", "Vendor Email"), ("defect_description", "Defect Description"),
        ("status", "Status"), ("decision", "Decision"), ("handler", "Handler"),
        ("sales_reviewer", "Sales Reviewer"), ("resolution", "Resolution"),
        ("customer_message", "Customer Message"), ("created_by", "Created By"),
        ("created_at", "Created At"), ("updated_at", "Updated At"),
    ]
    base_keyset = {k for k, _ in base_cols}

    recs, pkeys, seen = [], [], set()
    for r in rows:
        d = dict(r)
        p = d.get("payload")
        if isinstance(p, str):
            try:
                p = json.loads(p)
            except Exception:
                p = {}
        d["_payload"] = p if isinstance(p, dict) else {}
        for k, v in d["_payload"].items():
            if (k not in seen and k not in base_keyset
                    and isinstance(v, (str, int, float, bool, type(None)))):
                seen.add(k)
                pkeys.append(k)
        recs.append(d)

    headers = [h for _, h in base_cols] + [k.replace("_", " ").title() for k in pkeys]
    keys = [k for k, _ in base_cols] + pkeys
    wide = {"defect_description", "resolution", "customer_message"}

    def val(d, k):
        v = d.get(k) if k in base_keyset else d["_payload"].get(k)
        if v is None:
            return ""
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        if hasattr(v, "isoformat"):
            try:
                return v.astimezone(IST).strftime("%Y-%m-%d %H:%M") if hasattr(v, "hour") else str(v)[:10]
            except Exception:
                return str(v)[:19]
        return str(v)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Complaints Log"
    thin = Side(style="thin", color="BFBFBF")
    bd = Border(left=thin, right=thin, top=thin, bottom=thin)
    ncol = max(1, len(headers))
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
    t = ws.cell(1, 1, f"QUALITY COMPLAINTS LOG  —  {datetime.now(IST).strftime('%d-%m-%Y %H:%M')}")
    t.font = Font(bold=True, size=13, color="FFFFFF")
    t.fill = PatternFill("solid", fgColor="1F3864")
    t.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 24
    for j, h in enumerate(headers, 1):
        c = ws.cell(2, j, h)
        c.font = Font(bold=True, size=10)
        c.fill = PatternFill("solid", fgColor="D9E1F2")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = bd
    ws.row_dimensions[2].height = 28
    rr = 2
    for d in recs:
        rr += 1
        for j, k in enumerate(keys, 1):
            c = ws.cell(rr, j, val(d, k))
            c.border = bd
            c.font = Font(size=9)
            c.alignment = Alignment(vertical="top", wrap_text=(k in wide))
    for j, k in enumerate(keys, 1):
        ws.column_dimensions[get_column_letter(j)].width = 40 if k in wide else 16
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:{get_column_letter(ncol)}2"

    buf = io.BytesIO()
    wb.save(buf)
    fn = f"Complaints_Log_{datetime.now(IST).strftime('%Y-%m-%d')}.xlsx"
    return Response(
        buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fn}"', "Cache-Control": "no-store"})


@router.get("/record")
async def qc_record(complaint_no: str = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM quality_complaints WHERE complaint_no=$1", complaint_no)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    payload = d.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    d["payload"] = payload or {}
    return JSONResponse(jsonable_encoder(d), headers={"Cache-Control": "no-store"})


def _complaint_html(d: dict) -> str:
    def row(lbl, val):
        val = "" if val in (None, "") else str(val)
        return (f"<tr><td style='padding:5px 10px;border:1px solid #d9e1ec;background:#f4f7fb;"
                f"font-weight:600;white-space:nowrap'>{lbl}</td>"
                f"<td style='padding:5px 10px;border:1px solid #d9e1ec'>{val}</td></tr>")
    rows = (row("Complaint No", d.get("complaint_no")) + row("Date", str(d.get("qc_date") or "")[:10])
            + row("Vendor / Mill", f"{d.get('vendor_name') or ''} {('(' + d.get('mill') + ')') if d.get('mill') else ''}".strip())
            + row("Grade", d.get("grade")) + row("Dimensions", d.get("dimensions"))
            + row("Batch No", d.get("batch_number")) + row("TC No", d.get("tc_number"))
            + row("Invoice No / Date", f"{d.get('invoice_no') or ''}  {str(d.get('invoice_date') or '')[:10]}".strip())
            + row("Quantity", d.get("quantity")) + row("Customer", d.get("customer_name")))
    return (
        "<div style='font-family:Arial,sans-serif;color:#1e1d1d;font-size:14px'>"
        f"<p>Dear {d.get('vendor_name') or 'Sir/Madam'},</p>"
        f"<p>Please find below a quality complaint raised against material supplied by you "
        f"(Complaint No <b>{d.get('complaint_no')}</b>). The complaint sheet is attached.</p>"
        f"<table style='border-collapse:collapse;margin:10px 0'>{rows}</table>"
        f"<p style='margin:10px 0 4px'><b>Defect reported:</b></p>"
        f"<div style='padding:8px 10px;border:1px solid #d9e1ec;background:#fff7f6;white-space:pre-wrap'>"
        f"{(d.get('defect_description') or '').strip()}</div>"
        "<p style='margin-top:14px'>We request your review and corrective action at the earliest.</p>"
        "<p>Regards,<br>Quality Assurance<br>Bharat Steel (Chennai) Pvt. Ltd.</p></div>")


async def _send_complaint_mail(d: dict, email_cc: bool) -> dict:
    """Mail the complaint: To = vendor, CC = customer (only when email_cc). Attaches the
    complaint PDF. Returns a small status dict for the UI. Never raises."""
    vendor_to = (d.get("vendor_email") or "").strip()
    cust_cc = (d.get("customer_email") or "").strip()
    if not vendor_to:
        return {"ok": False, "detail": "No vendor email — add one to send the complaint.",
                "to": "", "cc": ""}
    cc = cust_cc if (email_cc and cust_cc) else ""
    subject = f"Quality Complaint {d.get('complaint_no')} — {d.get('grade') or ''} {d.get('batch_number') or ''}".strip()
    try:
        payload = d.get("payload")
        if isinstance(payload, str):
            payload = json.loads(payload or "{}")
        rep = {f: d.get(f) for f in _FIELDS}
        rep["complaint_no"] = d["complaint_no"]
        rep["created_by"] = d.get("created_by")
        rep["qc_date"] = str(d.get("qc_date") or "")
        rep["invoice_date"] = str(d.get("invoice_date") or "")
        rep["assets"] = (payload or {}).get("assets", {})
        token = await graph.get_token()
        pdf = await _full_complaint_pdf(rep, token, payload or {})
        atts = [(f"{_safe(d['complaint_no'])}.pdf", pdf, "application/pdf")]
    except Exception:
        atts = None
    ok, detail = await notify.send_html_async(vendor_to, subject, _complaint_html(d),
                                              cc=cc, attachments=atts)
    return {"ok": ok, "detail": detail, "to": vendor_to, "cc": cc}


async def _mark_emailed(cno: str, res: dict):
    """Record the send on the complaint's payload so a later edit/save doesn't resend."""
    if not res.get("ok"):
        return
    row = await db.fetchrow("SELECT payload FROM quality_complaints WHERE complaint_no=$1", cno)
    payload = row and row["payload"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    payload = payload or {}
    payload["emailed_at"] = datetime.now(IST).strftime("%d-%b-%Y %H:%M")
    payload["emailed_to"] = res.get("to")
    payload["emailed_cc"] = res.get("cc")
    await db.execute("UPDATE quality_complaints SET payload=$1 WHERE complaint_no=$2",
                     json.dumps(payload), cno)


@router.post("/submit")
async def qc_submit(body: QCIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    if not body.complaint_no:
        raise HTTPException(400, "complaint_no required")
    cno = body.complaint_no.strip()
    by = _emp_name(emp)
    # upload assets first so paths can be stored in payload
    assets = await _handle_assets(cno, body.attachments or {}, body.photos or [])
    vals = {f: getattr(body, f) or "" for f in _FIELDS}
    # carry forward the email-sent marker so an edit/save doesn't resend the mail
    prev = await db.fetchrow("SELECT payload FROM quality_complaints WHERE complaint_no=$1", cno)
    prev_payload = prev and prev["payload"]
    if isinstance(prev_payload, str):
        try:
            prev_payload = json.loads(prev_payload)
        except Exception:
            prev_payload = {}
    prev_payload = prev_payload or {}
    already_emailed = bool(prev_payload.get("emailed_at"))
    new_payload = {"assets": assets}
    for k in ("emailed_at", "emailed_to", "emailed_cc"):
        if prev_payload.get(k):
            new_payload[k] = prev_payload[k]
    await db.execute(
        "INSERT INTO quality_complaints (complaint_no,source,filed_by,qc_date,customer_name,"
        "customer_email,grade,dimensions,batch_number,tc_number,invoice_no,invoice_date,quantity,"
        "mill,vendor_name,vendor_email,defect_description,status,resolution,payload,created_by) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21) "
        "ON CONFLICT (complaint_no) DO UPDATE SET source=EXCLUDED.source,filed_by=EXCLUDED.filed_by,"
        "qc_date=EXCLUDED.qc_date,customer_name=EXCLUDED.customer_name,customer_email=EXCLUDED.customer_email,"
        "grade=EXCLUDED.grade,dimensions=EXCLUDED.dimensions,batch_number=EXCLUDED.batch_number,"
        "tc_number=EXCLUDED.tc_number,invoice_no=EXCLUDED.invoice_no,invoice_date=EXCLUDED.invoice_date,"
        "quantity=EXCLUDED.quantity,mill=EXCLUDED.mill,vendor_name=EXCLUDED.vendor_name,"
        "vendor_email=EXCLUDED.vendor_email,defect_description=EXCLUDED.defect_description,"
        "status=EXCLUDED.status,resolution=EXCLUDED.resolution,payload=EXCLUDED.payload,updated_at=now()",
        cno, vals["source"] or "Customer", vals["filed_by"], _d(body.qc_date), vals["customer_name"],
        vals["customer_email"], vals["grade"], vals["dimensions"], vals["batch_number"],
        vals["tc_number"], vals["invoice_no"], _d(body.invoice_date), vals["quantity"], vals["mill"],
        vals["vendor_name"], vals["vendor_email"], vals["defect_description"],
        vals["status"] or "Open", vals["resolution"], json.dumps(new_payload), by)
    od = await od_sync(cno)              # awaited: Vercel kills post-response work
    # Send the complaint mail to the vendor (To) + customer CC, once, when raised.
    email = None
    if body.send_mail and not already_emailed:
        row = await db.fetchrow("SELECT * FROM quality_complaints WHERE complaint_no=$1", cno)
        email = await _send_complaint_mail(dict(row), bool(body.email_cc))
        await _mark_emailed(cno, email)
    return {"ok": True, "complaint_no": cno, "onedrive": od, "email": email}


class SendIn(BaseModel):
    complaint_no: str
    email_cc: Optional[bool] = True


@router.post("/send-email")
async def qc_send_email(body: SendIn, emp: dict = Depends(require_employee)):
    """Manually (re)send the complaint mail — To the vendor, CC the customer when email_cc."""
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM quality_complaints WHERE complaint_no=$1", body.complaint_no)
    if not row:
        raise HTTPException(404, "not found")
    res = await _send_complaint_mail(dict(row), bool(body.email_cc))
    await _mark_emailed(body.complaint_no, res)
    return {"ok": res.get("ok"), "email": res}


class StatusIn(BaseModel):
    complaint_no: str
    status: str
    resolution: Optional[str] = ""


@router.post("/status")
async def qc_status(body: StatusIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    await db.execute(
        "UPDATE quality_complaints SET status=$1, resolution=$2, updated_at=now() WHERE complaint_no=$3",
        body.status, body.resolution or "", body.complaint_no)
    od = await od_sync(body.complaint_no)   # keep the Excel row + PDF current
    return {"ok": True, "onedrive": od}


class AdvanceIn(BaseModel):
    complaint_no: str
    action: str
    note: Optional[str] = ""
    vendor_name: Optional[str] = ""


# action -> (new_status, requires_note, extra-field setter key)
def _transition(action: str, source: str):
    cust = (source or "Customer").lower().startswith("c")
    table = {
        # Production / QC
        "start_review": ("Under Review", False, "handler"),
        "close_internal": ("Pending Sales Review" if cust else "Resolved", True, "decision_close"),
        "escalate_vendor": ("Vendor Notified", True, "decision_escalate"),
        "vendor_resolved": ("Pending Sales Review" if cust else "Resolved", True, "handler_note"),
        # Sales
        "send_to_customer": ("Awaiting Customer Response", True, "sales_msg"),
        "customer_accepted": ("Closed", False, "sales_close"),
        "customer_escalated": ("Escalated for Re-review", True, "sales_reescalate"),
        # any
        "resolve": ("Resolved", True, "resolution"),
        "close": ("Closed", False, "handler"),
        "decline": ("Declined", True, "resolution"),
    }
    return table.get(action)


@router.post("/advance")
async def qc_advance(body: AdvanceIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow(
        "SELECT source, status, stage_log FROM quality_complaints WHERE complaint_no=$1",
        body.complaint_no)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    tr = _transition(body.action, d.get("source") or "Customer")
    if not tr:
        raise HTTPException(400, "unknown action")
    new_status, needs_note, kind = tr
    note = (body.note or "").strip()
    if needs_note and not note:
        raise HTTPException(400, "a note is required for this step")
    by = _emp_name(emp)

    sets = ["status=$1", "updated_at=now()"]
    args = [new_status]

    def add(expr, val):
        args.append(val)
        sets.append(f"{expr}=${len(args)}")

    if kind in ("decision_close",):
        add("decision", "Close Internally")
        add("handler", by)
        add("resolution", note)
    elif kind == "decision_escalate":
        add("decision", "Escalate to Vendor")
        add("handler", by)
        if body.vendor_name:
            add("vendor_name", body.vendor_name.strip())
        add("resolution", note)
    elif kind == "handler_note":
        add("handler", by)
        add("resolution", note)
    elif kind == "sales_msg":
        add("sales_reviewer", by)
        add("customer_message", note)
    elif kind == "sales_close":
        add("sales_reviewer", by)
    elif kind == "sales_reescalate":
        add("sales_reviewer", by)
        add("customer_message", note)
    elif kind in ("resolution",):
        add("handler", by)
        add("resolution", note)
    elif kind == "handler":
        add("handler", by)

    # append to stage log
    log = d.get("stage_log")
    if isinstance(log, str):
        try:
            log = json.loads(log)
        except Exception:
            log = []
    log = log or []
    log.append({"at": datetime.now(IST).strftime("%d-%b-%Y %H:%M"), "by": by,
                "action": body.action, "from": d.get("status"), "to": new_status,
                "note": note})
    add("stage_log", json.dumps(log))

    args.append(body.complaint_no)
    sql = f"UPDATE quality_complaints SET {', '.join(sets)} WHERE complaint_no=${len(args)}"
    await db.execute(sql, *args)
    od = await od_sync(body.complaint_no)   # keep the Excel row + PDF current
    return {"ok": True, "status": new_status, "onedrive": od}


# ---- one-off register corrections requested by the QMS team on 02-Jan-2027 ----
_FIX_VENDOR = [f"BSC-QC-2026-{n:03d}" for n in range(1, 7)]      # BSC's own claims on SAIL
_FIX_NEW = "CMP-2026-006"                                        # CMP-2026-005 is a SAIL claim
# rows of the previous app: they exist only in Complaints_Log.xlsx, not in the database
_FIX_OLD = {
    "BSC-QC-001-2026": "TEST ENTRY - not a real complaint. Closed on 02-Jan-2027.",
    "BSC-QC-002-2026": "TEST ENTRY - not a real complaint. Closed on 02-Jan-2027.",
    "BSC-QC-003-2026": "TEST ENTRY - not a real complaint. Closed on 02-Jan-2027.",
    "BSC-QC-009-2026": "Closed on 02-Jan-2027.",
}


async def _refresh_csv_lines(token, cnos: list) -> int:
    """Rewrite the register-CSV lines of these complaints from the database (_append_csv only
    ever adds a line, so a corrected Source / Status never reached the CSV)."""
    import csv as _csv
    import io as _io
    text = await graph.read_text(token, CSV_PATH)
    if not text:
        return 0
    rows = list(_csv.reader(_io.StringIO(text)))
    col = {h.strip(): i for i, h in enumerate(rows[0])}
    n = 0
    for r in rows[1:]:
        if r and r[0] in cnos:
            d = await db.fetchrow(
                "SELECT source, status FROM quality_complaints WHERE complaint_no=$1", r[0])
            if d:
                new = (d["source"] or "", d["status"] or "")
                if (r[col["Source"]], r[col["Status"]]) != new:
                    r[col["Source"]], r[col["Status"]] = new
                    n += 1
    if n:
        buf = _io.StringIO()
        _csv.writer(buf, lineterminator="\n").writerows(rows)
        await graph.upload_file(token, CSV_PATH, buf.getvalue().encode("utf-8"), "text/csv")
    return n


@router.get("/admin/register-fix-2026")
async def qc_register_fix(apply: int = Query(0), sync: str = Query(""),
                          emp: dict = Depends(require_employee)):
    """Signed-in admin only. Preview unless apply=1; safe to re-run; sends no e-mail.
    sync=<complaint no> refreshes that complaint's PDF / Excel row / CSV line."""
    await ensure_table()
    if not emp.get("is_admin"):
        raise HTTPException(403, "Admins only")
    allowed = _FIX_VENDOR + [_FIX_NEW]
    if sync:
        if sync not in allowed:
            raise HTTPException(400, "not part of this correction")
        od = await od_sync(sync)
        n = await _refresh_csv_lines(await graph.get_token(), [sync])
        return {"ok": True, "synced": sync, "onedrive": od, "csv_lines": n}
    by, now = _emp_name(emp), datetime.now(IST)
    stamp = now.strftime("%d-%b-%Y %H:%M")
    out = {"apply": bool(apply), "source_to_vendor": [], "added": None, "excel_log": []}
    for cno in _FIX_VENDOR:
        r = await db.fetchrow("SELECT source, mill, status, stage_log FROM quality_complaints "
                              "WHERE complaint_no=$1", cno)
        if not r or (r["mill"] or "").strip().upper() != "SAIL" or r["source"] == "Vendor":
            out["source_to_vendor"].append({"no": cno, "skipped": r["source"] if r else "not found"})
            continue
        if apply:
            log = odsync.as_obj(r["stage_log"], []) or []
            log.append({"at": stamp, "by": by, "action": "correct_source", "from": r["status"],
                        "to": r["status"], "note": "Source corrected from Customer to Vendor "
                                                   "(BSC's claim on SAIL)"})
            await db.execute("UPDATE quality_complaints SET source='Vendor', stage_log=$1, "
                             "updated_at=now() WHERE complaint_no=$2", json.dumps(log), cno)
        out["source_to_vendor"].append({"no": cno, "from": r["source"], "to": "Vendor"})
    if await db.fetchval("SELECT 1 FROM quality_complaints WHERE complaint_no=$1", _FIX_NEW):
        out["added"] = {"no": _FIX_NEW, "skipped": "already present"}
    else:
        rec = {
            "source": "Customer", "filed_by": "Wheels India", "qc_date": date(2026, 12, 18),
            "customer_name": "WHEELS INDIA", "dimensions": "12.1 x 195 x 1834 (WIR006) - job work",
            "quantity": "50 nos", "status": "Closed", "decision": "Close Internally",
            "handler": "HEMAKUMAR",
            "defect_description": "Strip length oversize on 12.1 x 195 x 1834 mm (WIR006): "
                                  "specification max 1837 mm, observed 1841/1842 mm.",
            "resolution": "As per 8D report BSC-8D-2026-005: 100% length inspection of available "
                          "stock, oversize pieces segregated, shearing setting corrected, operator "
                          "and inspector training given. Customer accepted on 29-12-2026; closed on "
                          "30-12-2026. Entered in the register on 02-01-2027.",
            "payload": json.dumps({"assets": {}, "eightd": "BSC-8D-2026-005"}),
            "stage_log": json.dumps([{"at": stamp, "by": by, "action": "late_entry", "from": "",
                                      "to": "Closed", "note": "Entered late in the register. "
                                      "Details as per 8D report BSC-8D-2026-005."}]),
            "created_by": by,
            # the Excel log takes its Resolved Date from updated_at: closing date as per the 8D.
            # created_at is left to default (the real entry time).
            "updated_at": datetime(2026, 12, 30, 12, 0, tzinfo=IST),
        }
        if apply:
            ks = list(rec)
            await db.execute(
                f"INSERT INTO quality_complaints (complaint_no,{','.join(ks)}) VALUES ($1,"
                + ",".join(f"${i + 2}" for i in range(len(ks))) + ") ON CONFLICT (complaint_no) DO NOTHING",
                _FIX_NEW, *[rec[k] for k in ks])
        out["added"] = {"no": _FIX_NEW, "date": "2026-12-18", "defect": rec["defect_description"],
                        "quantity": rec["quantity"], "status": rec["status"],
                        "resolution": rec["resolution"]}
    token = await graph.get_token()
    item_id = await graph.require_item_id(token, LOG_XLSX)
    cols = [str(c).strip() for c in await graph.table_columns(token, item_id, LOG_TABLE)]
    ids = [str(v).strip() for v in await graph.column_values(token, item_id, LOG_TABLE, 0)]
    for cno, note in _FIX_OLD.items():
        if cno not in ids:
            out["excel_log"].append({"no": cno, "skipped": "not found"})
            continue
        i = ids.index(cno)
        cur = await graph.get_table_row(token, item_id, LOG_TABLE, i)
        was = cur[cols.index("Status")]
        if was == "Closed":
            out["excel_log"].append({"no": cno, "skipped": "already closed"})
            continue
        if apply:
            cur[cols.index("Status")] = "Closed"
            cur[cols.index("Resolution")] = note
            cur[cols.index("Resolved Date")] = "2027-01-02"
            await graph.update_table_row(token, item_id, LOG_TABLE, i, cur)
        out["excel_log"].append({"no": cno, "customer": cur[cols.index("Customer Name")],
                                 "from": was, "to": "Closed", "note": note})
    return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})


class DelIn(BaseModel):
    complaint_no: str


@router.post("/delete")
async def qc_delete(body: DelIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    await db.execute("DELETE FROM quality_complaints WHERE complaint_no=$1", body.complaint_no)
    return {"ok": True}


@router.get("/pdf")
async def qc_pdf(complaint_no: str = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM quality_complaints WHERE complaint_no=$1", complaint_no)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    payload = d.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    rep = {f: d.get(f) for f in _FIELDS}
    rep["complaint_no"] = d["complaint_no"]
    rep["created_by"] = d.get("created_by")
    rep["qc_date"] = str(d.get("qc_date") or "")
    rep["invoice_date"] = str(d.get("invoice_date") or "")
    rep["assets"] = (payload or {}).get("assets", {})
    try:
        token = await graph.get_token()
    except Exception:
        token = None
    pdf = await _full_complaint_pdf(rep, token, payload or {})
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{_safe(complaint_no)}.pdf"',
                             "Cache-Control": "no-store"})


# ---------------- Scan to fill (photo / document -> pre-filled complaint) ----------------
# Reads photos or PDFs (coil sticker, defect photo with a tag, invoice, test certificate,
# customer's complaint letter / e-mail print) with Claude vision and returns the values it
# can see. NOTHING is saved here: the page fills only EMPTY fields, highlights them, and the
# user checks / corrects before pressing Save.
import os as _os
import httpx as _httpx

QC_SCAN_MODEL = _os.environ.get("COIL_SCAN_MODEL") or _os.environ.get("ANTHROPIC_MODEL") or "claude-sonnet-5-5"
_QC_MILLS = ["SAIL", "NMDC", "RINL", "JSW"]


class QcScanIn(BaseModel):
    files: list[str] = []          # data:image/...;base64,...  or  data:application/pdf;base64,...


_QC_PROMPT = (
    "These are photos / documents attached to a steel QUALITY COMPLAINT at a steel service centre "
    "(Bharat Steel Chennai). They may be: a coil or plate identification sticker / tag, a photo of the "
    "defective material, a tax invoice, a mill Test Certificate (TC / MTC), a delivery challan, or the "
    "customer's complaint letter / e-mail. Read ONLY what is clearly printed or written. Never guess or "
    "invent a value; leave out anything you cannot read.\n\n"
    "Note: Bharat Steel (Chennai) Pvt Ltd is OUR company (the seller). The customer is the buyer / "
    "consignee / 'Bill to' party, never Bharat Steel.\n\n"
    "Return one JSON object with any of these keys:\n"
    '- "customer_name": the customer / buyer company name\n'
    '- "customer_email": the customer\'s e-mail address, if printed\n'
    '- "grade": steel grade as printed (e.g. "IS 2062 E250 BR", "E350")\n'
    '- "dimensions": product and size as printed, e.g. "HR 4.8x1250" or "Plate 10x1500x6300"\n'
    '- "batch_number": the coil / batch / product ID (NOT the heat number, NOT an invoice number)\n'
    '- "heat_number": heat / cast number, if printed\n'
    '- "tc_number": test certificate number\n'
    '- "invoice_no": invoice number\n'
    '- "invoice_date": invoice date as YYYY-MM-DD\n'
    '- "quantity_t": quantity / net weight in TONNES (convert kg to tonnes)\n'
    '- "mill": the steel producer, one of SAIL, NMDC, RINL, JSW (RINL = Vizag Steel / Rashtriya Ispat); '
    "otherwise the producer name as printed\n"
    '- "defect_description": one or two plain sentences describing the defect, ONLY if a defect is '
    "visible in a photo or described in a letter / e-mail (e.g. \"Scaling and pitting on the top "
    "surface of the coil\")\n"
    '- "doc_type": what the FIRST file is: "po" (purchase order), "so" (sales order / order '
    'confirmation), "tc" (test certificate / MTC), "invoice" (tax invoice / delivery challan), '
    '"photo" (photo of the material, coil, sticker or defect), "letter" (complaint letter / e-mail) '
    'or "other"\n\n'
    "Numbers as plain numbers without units. Return ONLY the JSON object."
)


def _qc_f(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _qc_clean(raw: dict) -> dict:
    out = {}
    s = lambda k: re.sub(r"\s+", " ", str(raw.get(k) or "")).strip()
    cust = s("customer_name")
    if cust and "bharat steel" not in cust.lower():
        out["customer_name"] = cust[:120]
    em = s("customer_email").lower()
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", em) and "bharatsteels.in" not in em:
        out["customer_email"] = em[:120]
    for k, n in (("grade", 60), ("dimensions", 80), ("tc_number", 60), ("invoice_no", 60), ("heat_number", 40)):
        if s(k):
            out[k] = s(k)[:n]
    if s("batch_number"):
        out["batch_number"] = re.sub(r"\s+", "", s("batch_number"))[:60]
    d = s("invoice_date")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        try:
            datetime.strptime(d, "%Y-%m-%d")
            out["invoice_date"] = d
        except ValueError:
            pass
    q = _qc_f(raw.get("quantity_t"))
    if q and q > 0:
        if q > 200:              # clearly kg
            q = q / 1000
        if 0.01 <= q <= 200:
            out["quantity"] = f"{q:.3f}".rstrip("0").rstrip(".")
    mill = s("mill")
    if mill:
        u = mill.upper()
        if "VIZAG" in u or "RASHTRIYA" in u:
            u = "RINL"
        hit = next((m for m in _QC_MILLS if m in u), None)
        out["mill"] = hit or "Other"
        if not hit:
            out["mill_other"] = mill[:60]
    if s("defect_description"):
        out["defect_description"] = s("defect_description")[:600]
    dt = s("doc_type").lower()
    if dt in ("po", "so", "tc", "invoice", "photo", "letter", "other"):
        out["doc_type"] = dt
    return out


@router.post("/scan")
async def complaint_scan(body: QcScanIn, emp: dict = Depends(require_employee)):
    key = _os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise HTTPException(400, "Scan isn't set up yet: add ANTHROPIC_API_KEY in the server settings.")
    content = []
    for f in (body.files or [])[:5]:
        m = re.match(r"^data:(image/(?:png|jpe?g|webp)|application/pdf);base64,(.+)$", f or "", re.I | re.S)
        if not m:
            continue
        media = m.group(1).lower().replace("jpg", "jpeg")
        if media == "application/pdf":
            content.append({"type": "document", "source": {"type": "base64", "media_type": media, "data": m.group(2)}})
        else:
            content.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": m.group(2)}})
    if not content:
        raise HTTPException(400, "No photo or PDF received")
    content.append({"type": "text", "text": _QC_PROMPT})
    req = {"model": QC_SCAN_MODEL, "max_tokens": 800, "messages": [{"role": "user", "content": content}]}
    try:
        async with _httpx.AsyncClient(timeout=90) as c:
            r = await c.post("https://api.anthropic.com/v1/messages", json=req,
                             headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                      "content-type": "application/json"})
    except Exception as e:
        raise HTTPException(502, f"Scan service couldn't be reached: {e}")
    if r.status_code != 200:
        print("[complaint-scan]", r.status_code, r.text[:300])
        try:
            why = (r.json().get("error") or {}).get("message") or ""
        except ValueError:
            why = r.text[:200]
        raise HTTPException(502, f"Scan service error ({r.status_code}): {why or 'see server log'}")
    text = "".join(b.get("text", "") for b in (r.json().get("content") or []) if b.get("type") == "text")
    jm = re.search(r"\{.*\}", text, re.S)
    try:
        raw = json.loads(jm.group(0)) if jm else {}
    except ValueError:
        raw = {}
    return {"ok": True, "fields": _qc_clean(raw if isinstance(raw, dict) else {})}
