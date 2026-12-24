"""CTL Quality Inspection API — full-parity with the legacy form. Stores the
complete collected payload to Neon (JSONB) for list/edit/PDF, and appends the
exact 315-column row to the EXISTING OneDrive workbook `Quality_Log.xlsx`
(table QualityLog) via Microsoft Graph — same contract as the Node app."""
import asyncio
import base64
import json
import re
from datetime import date, datetime
from typing import Optional, Any
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import JSONResponse, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel

from .. import db, graph, xlsxlog, odsync
from ..auth import require_employee, current_employee
from ..config import ONEDRIVE_BASE
from .. import config as _qcfg
AGENT_TOKEN = getattr(_qcfg, "AGENT_TOKEN", "BSC@123")
from ..pdfgen import build_quality_pdf

router = APIRouter(prefix="/quality", tags=["quality"])
IST = ZoneInfo("Asia/Kolkata")
_ensured = False

QUALITY_XLSX = f"{ONEDRIVE_BASE}/Quality/Quality_Log.xlsx"
QUALITY_TABLE = "QualityLog"

# Machine Setting Parameters for CTL — key, label (order must match the workbook)
MP_SPEC = [
    ("coil_car_pressure", "Coil Car Monitor Pressure"),
    ("coil_center_align", "Coil Center Alignment"),
    ("bound_spreader_roller", "Bound Spreader Roller"),
    ("rack_angle", "Rack Angle"),
    ("leveller_entry_gap", "Leveller Entry Gap"),
    ("leveller_exit_gap", "Leveller Exit Gap"),
    ("blade_gap_clearance", "Blade Gap Clearance"),
]


async def ensure_table():
    global _ensured
    if _ensured:
        return
    await db.execute("""
        CREATE TABLE IF NOT EXISTS quality_inspection (
            id SERIAL PRIMARY KEY, log_date DATE, time TEXT,
            customer_name TEXT, coil_number TEXT, batch_number TEXT,
            grade TEXT, make TEXT, machine_name TEXT, inspector TEXT,
            sheets_measured INTEGER, oot_count INTEGER, rejection_flag TEXT,
            payload JSONB, file_name TEXT,
            created_by TEXT, created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ)
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS ix_quality_date ON quality_inspection (log_date)")
    _ensured = True


# ---------- Excel row contract (byte-for-byte with legacy appendExcelRow) ----------
def _s(v):
    return "" if v is None else str(v)


def _mp_adj_cell(a: dict) -> str:
    v = _s(a.get("value")).strip()
    t = _s(a.get("time")).strip()
    if v and t:
        return f"{v} @ {t}"
    return v or (f"@ {t}" if t else "")


def _mp_progression(rec: Optional[dict]) -> str:
    if not rec:
        return ""
    init = _s(rec.get("initial")).strip()
    adjs = [a for a in (rec.get("adjustments") or [])
            if a and (_s(a.get("value")).strip() or _s(a.get("time")).strip())]
    parts = []
    if init:
        parts.append("Set: " + init)
    for i, a in enumerate(adjs):
        parts.append(f"Adj{i+1}: " + _mp_adj_cell(a))
    return "  |  ".join(parts)


def quality_headers() -> list[str]:
    h = ["File Name", "Timestamp", "Customer Name", "Date", "Time", "Coil Number",
         "Batch Number", "Make", "Coil Thickness", "Coil Grade", "Coil Width", "Coil Weight",
         "First Bit", "Last Bit", "Defective", "Balance Wt", "Coil Verified", "Blade Clearance",
         "Operator", "Machine No", "Inspector", "Remarks", "Bur", "Cutting Finish", "Scalling",
         "Pit Marks", "Waviness", "Center Bow", "Cutting Bow", "Surface Defects"]
    for i in range(1, 21):
        h += [f"Size {i} Length", f"Size {i} Sheets", f"Size {i} Weight (T)"]
    for i in range(1, 31):
        h += [f"Sheet {i} No", f"Sheet {i} Thickness", f"Sheet {i} Width",
              f"Sheet {i} Length", f"Sheet {i} Diag 1", f"Sheet {i} Diag 2"]
    h.append("Rejection Flag")
    for i in range(1, 11):
        h += [f"Rej {i} Size", f"Rej {i} Qty", f"Rej {i} Types"]
    h += ["Lot Size", "Required Samples", "Tolerance Profile", "Cut Lengths",
          "Sheets Measured", "Out Of Tolerance Count", "Cut Groups"]
    h += ["MP: " + lbl for _k, lbl in MP_SPEC]
    return h


def quality_row(data: dict, file_name: str) -> list:
    pq = data.get("processed_qty") or {}

    def s(n):
        return pq.get(f"size_{n}") or {}

    sm = data.get("sheet_measurements") or []

    def m(i):
        return sm[i] if i < len(sm) else {}

    rj = data.get("rejections") or []

    def r(i):
        return rj[i] if i < len(rj) else {}

    mp_by_key = {}
    for p in (data.get("machine_params") or []):
        if p and p.get("key"):
            mp_by_key[p["key"]] = p

    row = [
        file_name, _clean_ts(data.get("timestamp")), _s(data.get("customer_name")),
        _s(data.get("date")), _s(data.get("time")), _s(data.get("coil_number")),
        _s(data.get("batch_number")), _s(data.get("make")), _s(data.get("coil_thickness")),
        _s(data.get("coil_grade")), _s(data.get("coil_width")), _s(data.get("coil_weight")),
        _s(data.get("first_bit")), _s(data.get("last_bit")), _s(data.get("defective")),
        _s(data.get("balance_wt")), _s(data.get("coil_verified")), _s(data.get("blade_clearance")),
        _s(data.get("operator")), _s(data.get("machine_name")), _s(data.get("inspector")),
        _s(data.get("remarks")), _s(data.get("bur")), _s(data.get("cutting_finish")),
        _s(data.get("scalling")), _s(data.get("pit_marks")), _s(data.get("waviness")),
        _s(data.get("center_bow")), _s(data.get("cutting_bow")), _s(data.get("surface_defects")),
    ]
    for i in range(1, 21):
        row += [_s(s(i).get("length")), _s(s(i).get("nos")), _s(s(i).get("weight_t"))]
    for i in range(30):
        mm = m(i)
        row += [_s(mm.get("sheet_no")), _s(mm.get("thickness")), _s(mm.get("width")),
                _s(mm.get("length")), _s(mm.get("d1")), _s(mm.get("d2"))]
    row.append(_s(data.get("rejection_flag")) or "No")
    for i in range(10):
        rr = r(i)
        types = rr.get("types") or []
        row += [_s(rr.get("size")), _s(rr.get("qty")), ", ".join(str(t) for t in types)]
    row += [_s(data.get("lot_size")), _s(data.get("required_samples")),
            _s(data.get("tolerance_profile")), _s(data.get("cut_lengths")),
            _s(data.get("sheets_measured")), _s(data.get("oot_count")),
            json.dumps(data.get("cut_groups") or [])]
    row += [_mp_progression(mp_by_key.get(k)) for k, _lbl in MP_SPEC]
    return row


# ---------- helpers ----------
def _emp_name(emp: dict) -> str:
    return emp.get("name") or emp.get("emp_no") or ""


def _safe(s: str, n=40) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "", str(s or ""))[:n]


def _clean_ts(v) -> str:
    """Turn a raw ISO timestamp (e.g. '2026-12-08T10:53:27.426Z') into a clean, readable
    'DD-MM-YYYY HH:MM' in IST for the Quality_Log Timestamp column. Anything that is not an
    ISO timestamp (blank, or already clean) is returned unchanged."""
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(IST).strftime("%d-%m-%Y %H:%M")
    except (ValueError, TypeError):
        return s


async def _upload_photos(token, batch: str, photos: list) -> list:
    out = []
    for idx, p in enumerate(photos or []):
        m = re.match(r"^data:image/(png|jpe?g|webp);base64,(.+)$", p or "", re.I | re.S)
        if not m:
            continue
        ext = "jpg" if m.group(1).lower().startswith("jp") else m.group(1).lower()
        try:
            raw = base64.b64decode(m.group(2))
        except Exception:
            continue
        stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
        path = f"{ONEDRIVE_BASE}/Quality/Photos/{_safe(batch) or 'ctl'}_{idx+1}_{stamp}.{ext}"
        ct = "image/png" if ext == "png" else "image/jpeg" if ext in ("jpg", "jpeg") else "image/webp"
        try:
            await graph.upload_file(token, path, raw, ct)
            out.append(path)
        except Exception as e:
            print("[quality-photo]", e)
    return out


async def _write_excel(data: dict, file_name: str, strict: bool = False):
    """Append the 315-col row to the existing OneDrive QualityLog table.
    Best-effort — swallows errors unless strict=True (the log backfill passes strict so the
    real error is reported)."""
    try:
        token = await graph.get_token()
        item_id = await graph.get_item_id(token, QUALITY_XLSX)
        if not item_id:
            print("[quality-xlsx] workbook not found:", QUALITY_XLSX)
            if strict:
                raise RuntimeError(f"workbook not found: {QUALITY_XLSX}")
            return
        headers = quality_headers()
        await graph.ensure_table_columns(token, item_id, QUALITY_TABLE, headers)
        row = quality_row(data, file_name)
        # Graph's rows/add demands the row match the TABLE's actual column count exactly.
        # The live table can be wider/narrower than len(headers) (e.g. headers changed but the
        # existing table kept its old width) — so size the row to the real table width, like the
        # Inward module does. Falls back to header length only if the columns can't be read.
        cols = await graph.table_columns(token, item_id, QUALITY_TABLE)
        width = len(cols) if cols else len(headers)
        if len(row) < width:
            row += [""] * (width - len(row))
        row = row[:width]
        await graph.add_table_row(token, item_id, QUALITY_TABLE, row)
    except Exception as e:
        print("[quality-xlsx]", e)
        if strict:
            raise


async def _save_quality_pdf(data: dict, rec_id, s: dict, token=None, strict=False):
    """Save the inspection's PDF to OneDrive/<base>/Quality/PDF/<machine>/ with a UNIQUE
    name (coil + date + record id), matching the existing per-machine folder layout
    (CTL-1, CTL-2) and so two inspections of the same coil on the same day never overwrite
    each other. Best-effort — never raises (unless strict=True, used by the targeted
    regenerate so the real error is reported)."""
    try:
        if token is None:
            token = await graph.get_token()
        pdf = build_quality_pdf(data or {}, rec_id, MP_SPEC)
        coil = _safe(s.get("coil_number") or s.get("batch_number") or "coil")
        ld = s.get("log_date")
        dt = ld.strftime("%d-%m-%Y") if ld else "nodate"
        mc = re.sub(r"[^A-Za-z0-9-]", "", re.sub(r"\s+", "", str(s.get("machine_name") or ""))) or "CTL"
        fname = f"{coil}_({dt})_CTL_Inspection_{rec_id}.pdf"
        dfold = odsync.date_folder(ld)
        path = f"{ONEDRIVE_BASE}/Quality/PDF/{dfold}/{mc}/{fname}"
        await graph.upload_file(token, path, pdf, "application/pdf")
        print("[quality-pdf] saved:", path)
        return path
    except Exception as e:
        print("[quality-pdf]", e)
        if strict:
            raise
        return None


class QIn(BaseModel):
    id: Optional[int] = None
    data: dict


def _summ(data: dict):
    d = (data.get("date") or "")[:10]
    try:
        log_date = date.fromisoformat(d) if d else None
    except ValueError:
        log_date = None
    if log_date and log_date > datetime.now(IST).date():
        raise HTTPException(400, "Date of inspection cannot be in the future — select today or a past date")
    def _int(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return 0
    return {
        "log_date": log_date, "time": (data.get("time") or "")[:8],
        "customer_name": (data.get("customer_name") or "")[:120],
        "coil_number": (data.get("coil_number") or "")[:60],
        "batch_number": (data.get("batch_number") or "")[:60],
        "grade": (data.get("coil_grade") or "")[:40],
        "make": (data.get("make") or "")[:60],
        "machine_name": (data.get("machine_name") or "")[:40],
        "inspector": (data.get("inspector") or "")[:80],
        "sheets_measured": _int(data.get("sheets_measured")),
        "oot_count": _int(data.get("oot_count")),
        "rejection_flag": (data.get("rejection_flag") or "No")[:8],
    }


def _qlog_record(row, hmap):
    def c(*n):
        return xlsxlog.cell(row, hmap, *n)
    return {
        "id": None, "_legacy": True,
        "log_date": xlsxlog.date_part(c("Date")),
        "customer_name": c("Customer Name", "Customer"),
        "coil_number": c("Coil Number"),
        "batch_number": c("Batch Number", "Batch"),
        "grade": c("Coil Grade", "Grade"),
        "make": c("Make"),
        "machine_name": c("Machine No", "Machine Name"),
        "inspector": c("Inspector"),
        "sheets_measured": c("Sheets Measured"),
        "oot_count": c("Out Of Tolerance Count"),
        "rejection_flag": c("Rejection Flag"),
    }


def _qlog_payload(row, hmap):
    """Reconstruct a Quality payload from an Excel row (for the historical PDF)."""
    import json as _json

    def c(*n):
        return xlsxlog.cell(row, hmap, *n)
    pq = {}
    for i in range(1, 21):
        pq[f"size_{i}"] = {"length": c(f"Size {i} Length"), "nos": c(f"Size {i} Sheets"),
                           "weight_t": c(f"Size {i} Weight (T)")}
    try:
        cut_groups = _json.loads(c("Cut Groups") or "[]")
    except Exception:
        cut_groups = []
    rejections = []
    for i in range(1, 11):
        sz, qt, ty = c(f"Rej {i} Size"), c(f"Rej {i} Qty"), c(f"Rej {i} Types")
        if sz or qt or ty:
            rejections.append({"size": sz, "qty": qt, "types": [t.strip() for t in ty.split(",") if t.strip()]})
    mps = []
    for key, label in MP_SPEC:
        prog = c(f"MP: {label}")
        initial, adjs = "", []
        if prog:
            parts = [p.strip() for p in prog.split("|")]
            for p in parts:
                if p.lower().startswith("set:"):
                    initial = p.split(":", 1)[1].strip()
                elif p.lower().startswith("adj"):
                    seg = p.split(":", 1)[1].strip() if ":" in p else p
                    val, tm = seg, ""
                    if "@" in seg:
                        val, tm = [x.strip() for x in seg.split("@", 1)]
                    adjs.append({"value": val, "time": tm})
        mps.append({"key": key, "label": label, "initial": initial, "adjustments": adjs})
    return {
        "date": xlsxlog.date_part(c("Date")), "time": c("Time"),
        "customer_name": c("Customer Name", "Customer"), "coil_number": c("Coil Number"),
        "batch_number": c("Batch Number", "Batch"), "make": c("Make"),
        "coil_thickness": c("Coil Thickness"), "coil_grade": c("Coil Grade", "Grade"),
        "coil_width": c("Coil Width"), "coil_weight": c("Coil Weight"),
        "first_bit": c("First Bit"), "last_bit": c("Last Bit"), "defective": c("Defective"),
        "balance_wt": c("Balance Wt"), "coil_verified": c("Coil Verified"),
        "blade_clearance": c("Blade Clearance"), "operator": c("Operator"),
        "machine_name": c("Machine No", "Machine Name"), "inspector": c("Inspector"),
        "remarks": c("Remarks"), "bur": c("Bur"), "cutting_finish": c("Cutting Finish"),
        "scalling": c("Scalling"), "pit_marks": c("Pit Marks"), "waviness": c("Waviness"),
        "center_bow": c("Center Bow"), "cutting_bow": c("Cutting Bow"),
        "surface_defects": c("Surface Defects"), "processed_qty": pq, "cut_groups": cut_groups,
        "rejection_flag": c("Rejection Flag") or "No", "rejections": rejections,
        "lot_size": c("Lot Size"), "required_samples": c("Required Samples"),
        "tolerance_profile": c("Tolerance Profile"), "cut_lengths": c("Cut Lengths"),
        "sheets_measured": c("Sheets Measured"), "oot_count": c("Out Of Tolerance Count"),
        "machine_params": mps,
    }


async def _read_quality_legacy(full=False):
    try:
        token = await graph.get_token()
        item_id = await graph.get_item_id(token, QUALITY_XLSX)
        if not item_id:
            return []
        cols, rows = await graph.read_table(token, item_id, QUALITY_TABLE)
        hmap = xlsxlog.header_map(cols)
        out = []
        for i, r in enumerate(rows):
            rec = (_qlog_payload(r, hmap) if full else _qlog_record(r, hmap))
            if full:
                rec["_row"] = i
                rec["file_name"] = xlsxlog.cell(r, hmap, "File Name")
                out.append(rec)
            elif rec["coil_number"] or rec["batch_number"]:
                rec["_row"] = i
                out.append(rec)
        out.reverse()
        return out
    except Exception as e:
        print("[quality-legacy]", e)
        return []


def _qkey(r):
    d = r.get("log_date") or r.get("date")
    return (str(r.get("coil_number") or "").strip().lower(),
            str(r.get("batch_number") or "").strip().lower(),
            str(d or "")[:10])


@router.get("/list")
async def q_list(emp: dict = Depends(require_employee)):
    await ensure_table()
    neon = [dict(r) for r in await db.fetch(
        "SELECT id,log_date,customer_name,coil_number,batch_number,grade,make,machine_name,"
        "inspector,sheets_measured,oot_count,rejection_flag,created_at FROM quality_inspection "
        "ORDER BY log_date DESC NULLS LAST, id DESC LIMIT 2000")]
    seen = {_qkey(r) for r in neon}
    legacy = await _read_quality_legacy()
    merged = neon + [r for r in legacy if _qkey(r) not in seen]
    merged.sort(key=lambda r: str(r.get("log_date") or ""), reverse=True)
    return JSONResponse(jsonable_encoder(merged), headers={"Cache-Control": "no-store"})


@router.get("/record")
async def q_record(id: int = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT id, payload FROM quality_inspection WHERE id=$1", id)
    if not row:
        raise HTTPException(404, "not found")
    d = dict(row)
    payload = d.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    return JSONResponse({"id": d["id"], "payload": payload or {}},
                        headers={"Cache-Control": "no-store"})


@router.post("/submit")
async def q_submit(body: QIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    data = body.data or {}
    by = _emp_name(emp)
    s = _summ(data)
    file_name = f"CTL_{_safe(s['batch_number']) or 'rec'}_{s['log_date'] or ''}"
    photos = data.pop("photos", []) if isinstance(data.get("photos"), list) else []
    new_id = await db.fetchval(
        "INSERT INTO quality_inspection (log_date,time,customer_name,coil_number,batch_number,"
        "grade,make,machine_name,inspector,sheets_measured,oot_count,rejection_flag,payload,"
        "file_name,created_by) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) RETURNING id",
        s["log_date"], s["time"], s["customer_name"], s["coil_number"], s["batch_number"],
        s["grade"], s["make"], s["machine_name"], s["inspector"], s["sheets_measured"],
        s["oot_count"], s["rejection_flag"], json.dumps(data), file_name, by)

    async def _bg():
        token = None
        try:
            token = await graph.get_token()
        except Exception as e:
            print("[quality-bg-token]", e)
        try:
            if photos and token:
                paths = await _upload_photos(token, s["batch_number"], photos)
                if paths:
                    data["photo_paths"] = paths
        except Exception as e:
            print("[quality-photos-bg]", e)
        await _write_excel(data, file_name)
        await _save_quality_pdf(data, new_id, s, token)   # one PDF per inspection, unique name
    # AWAIT it — on Vercel the serverless instance is frozen right after the response is
    # returned, so a fire-and-forget asyncio.create_task() is killed before the OneDrive PDF
    # (and Excel) upload finishes, leaving records saved in the DB with no PDF. Awaiting makes
    # the upload complete before we respond (same pattern the coil module uses).
    await _bg()
    return {"ok": True, "id": new_id}


@router.post("/update")
async def q_update(body: QIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    if not body.id:
        raise HTTPException(400, "id required")
    data = body.data or {}
    data.pop("photos", None)
    s = _summ(data)
    await db.execute(
        "UPDATE quality_inspection SET log_date=$1,time=$2,customer_name=$3,coil_number=$4,"
        "batch_number=$5,grade=$6,make=$7,machine_name=$8,inspector=$9,sheets_measured=$10,"
        "oot_count=$11,rejection_flag=$12,payload=$13,updated_at=now() WHERE id=$14",
        s["log_date"], s["time"], s["customer_name"], s["coil_number"], s["batch_number"],
        s["grade"], s["make"], s["machine_name"], s["inspector"], s["sheets_measured"],
        s["oot_count"], s["rejection_flag"], json.dumps(data), body.id)
    # AWAIT (not create_task) — Vercel kills post-response background work, so a fire-and-forget
    # task would not finish refreshing the OneDrive PDF after an edit.
    await _save_quality_pdf(data, body.id, s)   # refresh the OneDrive PDF on edit
    return {"ok": True, "id": body.id}


class DelIn(BaseModel):
    id: int


@router.post("/delete")
async def q_delete(body: DelIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    await db.execute("DELETE FROM quality_inspection WHERE id=$1", body.id)
    return {"ok": True}


@router.get("/pdf")
async def q_pdf(id: int = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT id, payload FROM quality_inspection WHERE id=$1", id)
    if not row:
        raise HTTPException(404, "not found")
    payload = dict(row).get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    pdf = build_quality_pdf(payload or {}, id, MP_SPEC)
    b = _safe((payload or {}).get("batch_number") or str(id))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="CTL_Quality_{b}.pdf"',
                             "Cache-Control": "no-store"})


@router.get("/pdf-legacy")
async def q_pdf_legacy(i: int = Query(...), emp: dict = Depends(require_employee)):
    legacy = await _read_quality_legacy(full=True)
    rec = next((r for r in legacy if r.get("_row") == i), None)
    if rec is None:
        raise HTTPException(404, "not found")
    pdf = build_quality_pdf(rec, rec.get("coil_number") or rec.get("batch_number") or i, MP_SPEC)
    b = _safe(rec.get("batch_number") or str(i))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="CTL_Quality_{b}.pdf"',
                             "Cache-Control": "no-store"})


@router.get("/admin/fix-log-format")
async def q_fix_log_format(token: str = Query(default=""), dry: int = Query(default=0),
                           emp: Optional[dict] = Depends(current_employee)):
    """Tidy + professionally format Quality_Log.xlsx (safe to re-run any time):
      1) convert the Timestamp column (col B) from raw ISO (…T..Z) to clean 'DD-MM-YYYY HH:MM' IST;
      2) apply a clean banded table style (TableStyleMedium2);
      3) brand the header row navy (#0A2B66) white-bold, centred, wrapped;
      4) freeze the header row so it stays visible when scrolling;
      5) auto-fit every column so no cell shows '#####'.
    Data and the append table are untouched (formatting + the one Timestamp column only).
    New rows are already written clean from now on. Admin or ?token=AGENT_TOKEN; &dry=1 previews."""
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    gtok = await graph.get_token()
    item_id = await graph.get_item_id(gtok, QUALITY_XLSX)
    if not item_id:
        raise HTTPException(404, "Quality_Log.xlsx not found in OneDrive")
    anchor = await graph.table_body_anchor(gtok, item_id, QUALITY_TABLE)
    if not anchor:
        raise HTTPException(500, "Could not locate the QualityLog table body")
    sheet, top, _left = anchor
    cols = await graph.table_columns(gtok, item_id, QUALITY_TABLE)
    ncol = len([c for c in cols if c is not None]) or len(cols)
    last_col = graph.col_letter(max(ncol - 1, 0))
    hdr_row = max(top - 1, 1)                               # header row (table body starts at `top`)
    colb = await graph.column_values(gtok, item_id, QUALITY_TABLE, 1)   # Timestamp column
    new_vals, changed = [], 0
    for v in colb:
        nv = _clean_ts(v)
        if nv != (str(v or "")):
            changed += 1
        new_vals.append([nv])
    steps = {"timestamp_cells_cleaned": changed}
    if not dry:
        # 1) clean the Timestamp column values
        if new_vals:
            await graph.update_range(gtok, item_id, sheet,
                                     f"B{top}:B{top + len(new_vals) - 1}", new_vals)
        # 2) clean banded table style + 3) branded navy header (white, bold, centred, wrapped)
        for label, coro in (
            ("table_style", graph.set_table_style(gtok, item_id, QUALITY_TABLE, "TableStyleMedium2")),
            ("header", graph.format_range(
                gtok, item_id, sheet, f"A{hdr_row}:{last_col}{hdr_row}",
                fill="#0A2B66", bold=True, font_color="#FFFFFF", font_name="Calibri",
                font_size=11, h_align="Center", v_align="Center", wrap=True, row_height=34)),
            ("freeze_header", graph.freeze_rows(gtok, item_id, sheet, hdr_row)),
            ("autofit", graph.autofit_columns(gtok, item_id, sheet)),
        ):
            try:
                await coro
                steps[label] = "done"
            except Exception as e:  # noqa: BLE001
                steps[label] = f"skipped ({str(e)[:100]})"
    return JSONResponse({"ok": True, "dry": bool(dry), "sheet": sheet, "rows": len(colb),
                         "columns": ncol, **steps})


@router.get("/admin/backfill-log")
async def q_backfill_log(token: str = Query(default=""), limit: int = Query(default=10),
                         skip: int = Query(default=0), since: str = Query(default=""),
                         emp: Optional[dict] = Depends(current_employee)):
    """Backfill the Quality_Log.xlsx ROWS (not PDFs) from DB records — deduped by file name
    so no row is written twice, with the real error per record (strict). Admin or
    ?token=AGENT_TOKEN. Follow next_url until remaining=0. ?since=YYYY-MM-DD limits the range."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    try:
        limit = max(1, min(int(limit or 10), 10))
        skip = max(0, int(skip or 0))
        where = ""
        s = (since or "").strip()
        if s:
            try:
                d = date.fromisoformat(s)
            except ValueError:
                return JSONResponse(status_code=400, content={"ok": False, "error": "since must be YYYY-MM-DD"})
            where = f"WHERE created_at >= '{d.isoformat()}'::timestamptz"
        total = await db.fetchval(f"SELECT count(*) FROM quality_inspection {where}")
        rows = await db.fetch(
            f"SELECT id, payload, file_name FROM quality_inspection {where} ORDER BY id LIMIT {limit} OFFSET {skip}")
        existing = set()                      # dedupe: file names already in the log (column 0)
        try:
            gtok = await graph.get_token()
            item_id = await graph.get_item_id(gtok, QUALITY_XLSX)
            if item_id:
                existing = {str(x).strip() for x in await graph.column_values(gtok, item_id, QUALITY_TABLE, 0)}
        except Exception as e:
            print("[q-backfill-log existing]", e)
        results = []
        for r in rows:
            r = dict(r)
            fn = (r.get("file_name") or "").strip()
            if fn and fn in existing:
                results.append({"id": r["id"], "file": fn, "ok": True, "skipped": "already logged"})
                continue
            payload = r.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    payload = {}
            try:
                await _write_excel(payload or {}, fn, strict=True)
                results.append({"id": r["id"], "file": fn, "ok": True})
            except Exception as e:
                results.append({"id": r["id"], "file": fn, "ok": False, "error": str(e)[:250]})
        done_through = skip + len(rows)
        remaining = max(0, (total or 0) - done_through)
        nxt = (f"https://qms.bharatsteels.in/quality/admin/backfill-log?token={token}"
               f"&limit={limit}&skip={done_through}" + (f"&since={s}" if s else ""))
        return {"ok": True, "records_total": total, "done_through": done_through, "remaining": remaining,
                "ok_count": sum(1 for x in results if x["ok"]), "results": results,
                "next_url": (nxt if remaining > 0 else None)}
    except Exception as e:
        import traceback
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}",
                                     "trace": traceback.format_exc()[-700:]})


@router.get("/admin/backfill-pdfs")
async def q_backfill_pdfs(token: str = Query(default=""), limit: int = Query(default=6),
                          skip: int = Query(default=0), coil: str = Query(default=""),
                          source: str = Query(default="db"), dry: int = Query(default=0),
                          index: int = Query(default=0), restore: int = Query(default=0),
                          emp: dict = Depends(current_employee)):
    """Generate and save a uniquely-named PDF per CTL inspection into
    OneDrive/<base>/Quality/PDF/<machine>/. Admin or ?token=AGENT_TOKEN.
    - No args: paginated over ALL records (open the reply's next_url until remaining is 0).
    - ?coil=<coil no>: regenerate only that coil's records and report each one's result
      (and the exact error if an upload fails) — handy to fix a single missing PDF."""
    await ensure_table()
    # Allow EITHER a logged-in admin OR the agent token (so a GitHub Action with no
    # login session can run it). require_employee would 401 before the body, so this
    # endpoint uses the optional current_employee and checks access here.
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")

    # --- targeted: regenerate just one coil's PDFs, with per-record result ---
    coil = (coil or "").strip()
    if coil:
        rows = await db.fetch(
            "SELECT id, coil_number, batch_number, log_date, machine_name, payload "
            "FROM quality_inspection "
            "WHERE lower(coil_number)=lower($1) OR lower(batch_number)=lower($1) ORDER BY id", coil)
        gtoken = None
        try:
            gtoken = await graph.get_token()
        except Exception as e:
            print("[q-backfill-token]", e)
        results = []
        for r in rows:
            r = dict(r)
            payload = r.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except Exception:
                    payload = {}
            s = {"coil_number": r.get("coil_number") or "", "batch_number": r.get("batch_number") or "",
                 "machine_name": r.get("machine_name") or "", "log_date": r.get("log_date")}
            rec = {"id": r["id"],
                   "date": r["log_date"].strftime("%d-%m-%Y") if r.get("log_date") else None,
                   "machine": r.get("machine_name")}
            try:
                p = await _save_quality_pdf(payload or {}, r["id"], s, gtoken, strict=True)
                rec["ok"] = True; rec["file"] = p
            except Exception as e:
                rec["ok"] = False; rec["error"] = str(e)[:300]
            results.append(rec)
        return JSONResponse({"ok": True, "coil": coil, "matched": len(rows), "results": results})

    limit = max(1, min(int(limit or 6), 12))
    skip = max(0, int(skip or 0))

    # --- restore: undo an overwrite by restoring each file's larger prior version ---
    if restore:
        if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
            raise HTTPException(403, "Admins only")
        PDF_ROOT = f"{ONEDRIVE_BASE}/Quality/PDF"
        gtoken = await graph.get_token()
        dates = sorted(c["name"] for c in await graph.list_children(gtoken, PDF_ROOT)
                       if c.get("is_folder"))
        limit = max(1, min(int(limit or 4), 8)); skip = max(0, int(skip or 0))
        restored = checked = 0
        for dname in dates[skip:skip + limit]:
            for mc in await graph.list_children(gtoken, f"{PDF_ROOT}/{dname}"):
                files = ([mc] if not mc.get("is_folder")
                         else await graph.list_children(gtoken, f"{PDF_ROOT}/{dname}/{mc['name']}"))
                for f in files:
                    if f.get("is_folder"):
                        continue
                    cur = f.get("size") or 0
                    if cur >= 200000:            # large files are intact originals
                        continue
                    checked += 1
                    vers = await graph.list_versions(gtoken, f["id"])
                    bigger = [v for v in vers if (v.get("size") or 0) > cur + 2000]
                    if not bigger:
                        continue
                    bigger.sort(key=lambda v: v.get("size") or 0, reverse=True)
                    if await graph.restore_version(gtoken, f["id"], bigger[0]["id"]):
                        restored += 1
        done_through = min(skip + limit, len(dates))
        remaining = max(0, len(dates) - done_through)
        out = {"ok": True, "restore": True, "folders_total": len(dates),
               "folders_done": done_through, "checked_this_page": checked,
               "restored_this_page": restored, "remaining": remaining}
        if remaining:
            out["next_url"] = (f"https://qms.bharatsteels.in/quality/admin/backfill-pdfs"
                               f"?token={token}&restore=1&limit={limit}&skip={done_through}")
        return JSONResponse(out)

    # --- legacy: generate reports for CTL inspections that live in the Excel log ---
    if (source or "").strip().lower() == "log":
        import re as _re
        _L_RE = _re.compile(r"_L\d+\.pdf$", _re.I)
        PDF_ROOT = f"{ONEDRIVE_BASE}/Quality/PDF"
        gtoken = await graph.get_token()

        # --- index mode: per date folder, delete photo-less _L backfill files and
        #     record the remaining real reports into quality_pdf_index (paged) ---
        if index:
            await db.execute("CREATE TABLE IF NOT EXISTS quality_pdf_index "
                             "(dfold text, coil text, PRIMARY KEY (dfold, coil))")
            if skip == 0:
                await db.execute("TRUNCATE quality_pdf_index")
            dates = sorted(c["name"] for c in await graph.list_children(gtoken, PDF_ROOT)
                           if c.get("is_folder"))
            deleted = indexed = 0
            for dname in dates[skip:skip + limit]:
                for mc in await graph.list_children(gtoken, f"{PDF_ROOT}/{dname}"):
                    files = ([mc] if not mc.get("is_folder")
                             else await graph.list_children(gtoken, f"{PDF_ROOT}/{dname}/{mc['name']}"))
                    for f in files:
                        if f.get("is_folder"):
                            continue
                        if _L_RE.search(f["name"]):
                            if await graph.delete_item(gtoken, f["id"]):
                                deleted += 1
                            continue
                        coil = _re.sub(r"_CTL_Inspection.*$", "",
                                       f["name"].split("_(")[0], flags=_re.I)
                        await db.execute(
                            "INSERT INTO quality_pdf_index(dfold,coil) VALUES($1,$2) "
                            "ON CONFLICT DO NOTHING", dname, odsync.legacy_safe(coil).lower())
                        indexed += 1
            done_through = min(skip + limit, len(dates))
            remaining = max(0, len(dates) - done_through)
            out = {"ok": True, "index": True, "folders_total": len(dates),
                   "folders_done": done_through, "deleted_L_this_page": deleted,
                   "indexed_this_page": indexed, "remaining": remaining}
            if remaining:
                out["next_url"] = (f"https://qms.bharatsteels.in/quality/admin/backfill-pdfs"
                                   f"?token={token}&source=log&index=1&limit={limit}&skip={done_through}")
            else:
                out["note"] = "Index built. Call source=log (no index) to generate missing-only."
            return JSONResponse(out)

        # --- generate missing-only, using the cached index + DB records ---
        idx = {(r["dfold"], r["coil"]) for r in
               await db.fetch("SELECT dfold, coil FROM quality_pdf_index")}
        db_keys = {_qkey(dict(r)) for r in await db.fetch(
            "SELECT coil_number, batch_number, log_date FROM quality_inspection")}

        def _is_test(r):
            for k in ("customer_name", "batch_number", "coil_number"):
                if str(r.get(k) or "").strip().upper().startswith("TEST"):
                    return True
            return False

        def _has_pdf(r):
            return (odsync.date_folder(r.get("date")),
                    odsync.legacy_safe(r.get("coil_number")).lower()) in idx

        legacy = await _read_quality_legacy(full=True)
        legacy = [r for r in legacy
                  if (r.get("coil_number") or r.get("batch_number"))
                  and not _is_test(r) and _qkey(r) not in db_keys and not _has_pdf(r)]
        total = len(legacy)
        if dry:
            from ..pdfgen import _ctl_docblock
            rev = {}
            for r in legacy:
                lbl = _ctl_docblock(r).split("<br/>")[1]
                rev[lbl] = rev.get(lbl, 0) + 1
            return JSONResponse({"ok": True, "source": "log", "dry": True,
                                 "index_size": len(idx), "missing_total": total,
                                 "by_revision": rev})

        saved, paths = 0, []
        for rec in legacy[skip:skip + limit]:
            ld = None
            try:
                ld = date.fromisoformat(str(rec.get("date"))[:10]) if rec.get("date") else None
            except ValueError:
                ld = None
            fn = (rec.get("file_name") or "").strip()
            if fn.lower().endswith(".pdf"):
                fn = fn[:-4]
            if not fn:
                coil = _safe(rec.get("coil_number") or rec.get("batch_number") or "coil")
                dts = ld.strftime("%d-%m-%Y") if ld else "nodate"
                fn = f"{coil}_({dts})_CTL_Inspection"
            mc = _re.sub(r"[^A-Za-z0-9-]", "", _re.sub(r"\s+", "",
                         str(rec.get("machine_name") or ""))) or "CTL"
            dfold = odsync.date_folder(ld)
            try:
                pdf = build_quality_pdf(rec, f"L{rec.get('_row')}", MP_SPEC)
                await graph.upload_file(gtoken, f"{PDF_ROOT}/{dfold}/{mc}/{fn}.pdf",
                                        pdf, "application/pdf")
                saved += 1
                paths.append(f"{dfold}/{mc}/{fn}.pdf")
            except Exception as e:
                print("[q-regen]", rec.get("coil_number"), e)
        done_through = min(skip + limit, total)
        remaining = max(0, total - done_through)
        base = f"https://qms.bharatsteels.in/quality/admin/backfill-pdfs?token={token}&source=log&limit={limit}"
        out = {"ok": True, "source": "log", "records_total": total, "saved_this_page": saved,
               "done_through": done_through, "remaining": remaining, "files": paths}
        if remaining:
            out["next_url"] = f"{base}&skip={done_through}"
        else:
            out["note"] = "All missing CTL reports generated into Quality/PDF/<date>/<machine>."
        return JSONResponse(out)

    rows = await db.fetch(
        "SELECT id, coil_number, batch_number, log_date, machine_name, payload "
        "FROM quality_inspection ORDER BY id")
    total = len(rows)
    saved, paths = 0, []
    gtoken = None
    try:
        gtoken = await graph.get_token()
    except Exception as e:
        print("[q-backfill-token]", e)
    for r in rows[skip:skip + limit]:
        r = dict(r)
        payload = r.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        s = {"coil_number": r.get("coil_number") or "",
             "batch_number": r.get("batch_number") or "",
             "machine_name": r.get("machine_name") or "",
             "log_date": r.get("log_date")}
        p = await _save_quality_pdf(payload or {}, r["id"], s, gtoken)
        if p:
            saved += 1; paths.append(p)
    done_through = min(skip + limit, total)
    remaining = max(0, total - done_through)
    base = f"https://qms.bharatsteels.in/quality/admin/backfill-pdfs?token={token}&limit={limit}"
    out = {"ok": True, "records_total": total, "saved_this_page": saved,
           "done_through": done_through, "remaining": remaining,
           "folder": f"{ONEDRIVE_BASE}/Quality/PDF/<machine>", "files": paths}
    if remaining:
        out["next_url"] = f"{base}&skip={done_through}"
    else:
        out["note"] = "All inspection PDFs generated into Quality/PDF/<machine>."
    return JSONResponse(out)
