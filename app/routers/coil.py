"""Coil Inward Inspection API — mother-coil arrival checks. Stores to Neon
(`coil_inward`) and, inside the request, writes to OneDrive exactly like the Node
app: PDF -> Inward/PDF/<batch>_(dd-mm-yyyy)_Inward.pdf, row -> Inward_Log.xlsx
(table InwardLog), photos -> Inward/Photos/<file name>/."""
import base64
import json as _json
import os as _os
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import JSONResponse, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel
import httpx as _httpx

from .. import db, graph, xlsxlog, odsync
from ..auth import require_employee, current_employee
from ..config import ONEDRIVE_BASE, AGENT_TOKEN
from ..pdfgen import build_coil_pdf

router = APIRouter(prefix="/coil", tags=["coil"])
IST = ZoneInfo("Asia/Kolkata")
_ensured = False

INWARD_XLSX = f"{ONEDRIVE_BASE}/Inward/Inward_Log.xlsx"
INWARD_TABLE = "InwardLog"
# legacy InwardLog writer column order (used as a positional fallback)
_INWARD_POS = ["file", "timestamp", "vehicle_number", "batch_number", "make_of_coil", "grade",
               "width", "thickness", "coil_weight", "coil_id", "actual_thickness", "actual_width",
               "id_sticker", "edge_inner", "edge_outer", "scratch", "strapping", "rust",
               "other_damages", "inspected_by", "remarks"]


def _inward_record(row, hmap):
    """Map one InwardLog row to a coil record (prefer header names, else position)."""
    def by_pos(key):
        try:
            return xlsxlog.cell_at(row, _INWARD_POS.index(key))
        except ValueError:
            return ""

    def g(key, *names):
        v = xlsxlog.cell(row, hmap, *names) if names else ""
        return v or by_pos(key)

    ts = g("timestamp", "Timestamp")
    d = xlsxlog.cell(row, hmap, "Date") or xlsxlog.date_part(ts)
    return {
        "id": None, "_legacy": True,
        "log_date": xlsxlog.date_part(d),
        "vehicle_number": g("vehicle_number", "Vehicle Number", "Vehicle No", "Vehicle"),
        "batch_number": g("batch_number", "Batch Number", "Batch"),
        "make_of_coil": g("make_of_coil", "Make of Coil", "Make"),
        "grade": g("grade", "Grade"),
        "width": g("width", "Width", "Width (mm)"),
        "thickness": g("thickness", "Thickness", "Thickness (mm)", "Coil Thickness"),
        "coil_weight": g("coil_weight", "Coil Weight", "Coil Weight (T)", "Weight"),
        "coil_id": g("coil_id", "Coil ID", "Coil ID (mm)"),
        "actual_thickness": g("actual_thickness", "Actual Thickness"),
        "actual_width": g("actual_width", "Actual Width"),
        "id_sticker": g("id_sticker", "ID Sticker", "Identification Sticker"),
        "edge_inner": g("edge_inner", "Edge Inner", "Edge Damage Inner"),
        "edge_outer": g("edge_outer", "Edge Outer", "Edge Damage Outer"),
        "scratch": g("scratch", "Scratch", "Scratch Mark"),
        "strapping": g("strapping", "Strapping"),
        "rust": g("rust", "Rust", "Rust on Surface"),
        "other_damages": g("other_damages", "Other Damages", "Any Other Damages"),
        "inspected_by": g("inspected_by", "Inspector", "Inspected By"),
        "remarks": g("remarks", "Remarks"),
    }


import time as _time
# In-process cache for the legacy Excel read. The log has grown to ~1,000+ rows and re-reading
# all of it from OneDrive on every /coil/list load is slow — when that read is slow or errors,
# the older (Excel-only) entries silently drop off the page. We cache a SUCCESSFUL read for a few
# minutes so repeat loads are instant and reliable; a failed/empty read is never cached, so the
# next load simply retries. Legacy rows are historical, so short staleness is harmless.
_legacy_cache = {"value": None, "exp": 0.0}
_LEGACY_TTL = 900  # seconds


def _bust_legacy_cache():
    _legacy_cache["value"] = None
    _legacy_cache["exp"] = 0.0


async def _read_inward_legacy(use_cache: bool = False):
    """Read historical rows from the OneDrive InwardLog workbook (best effort). With use_cache,
    serve a recent successful read from memory instead of re-reading the whole sheet."""
    if use_cache and _legacy_cache["value"] is not None and _time.time() < _legacy_cache["exp"]:
        return _legacy_cache["value"]
    try:
        token = await graph.get_token()
        item_id = await graph.get_item_id(token, INWARD_XLSX)
        if not item_id:
            return []
        cols, rows = await graph.read_table(token, item_id, INWARD_TABLE)
        hmap = xlsxlog.header_map(cols)
        out = []
        for i, r in enumerate(rows):
            rec = _inward_record(r, hmap)
            if rec["batch_number"] or rec["vehicle_number"]:
                rec["_row"] = i
                out.append(rec)
        out.reverse()  # newest last in the sheet -> show newest first
        if use_cache and out:                      # only cache a successful, non-empty read
            _legacy_cache["value"] = out
            _legacy_cache["exp"] = _time.time() + _LEGACY_TTL
        return out
    except Exception as e:
        print("[coil-legacy]", e)
        return []

_FIELDS = ("log_date", "vehicle_number", "batch_number", "make_of_coil", "grade",
           "width", "thickness", "coil_weight", "coil_id", "actual_thickness", "actual_width",
           "id_sticker", "edge_inner", "edge_outer", "scratch", "strapping", "rust",
           "other_damages", "wheels_india", "inspected_by", "remarks",
           "coil_photo", "sticker_photo")


async def ensure_table():
    global _ensured
    if _ensured:
        return
    await db.execute("""
        CREATE TABLE IF NOT EXISTS coil_inward (
            id SERIAL PRIMARY KEY, log_date DATE,
            vehicle_number TEXT, batch_number TEXT, make_of_coil TEXT, grade TEXT,
            width TEXT, thickness NUMERIC, coil_weight NUMERIC, coil_id TEXT,
            actual_thickness NUMERIC, actual_width NUMERIC,
            id_sticker TEXT, edge_inner TEXT, edge_outer TEXT, scratch TEXT,
            strapping TEXT, rust TEXT, other_damages TEXT, wheels_india TEXT,
            inspected_by TEXT, remarks TEXT, coil_photo TEXT, sticker_photo TEXT,
            created_by TEXT, created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ)
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS ix_coil_date ON coil_inward (log_date)")
    await db.execute("ALTER TABLE coil_inward ADD COLUMN IF NOT EXISTS file_name TEXT")
    _ensured = True


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _num2(v, nd=2):
    """Round to `nd` decimals and return a Decimal, so NUMERIC columns store a clean short value
    (27.8, 3.78) instead of the full binary-float expansion."""
    f = _num(v)
    if f is None:
        return None
    return Decimal(f"{f:.{nd}f}")


def _s(v, n=120):
    return (str(v).strip()[:n] if v is not None else "")


class CoilIn(BaseModel):
    id: Optional[int] = None
    log_date: Optional[str] = None
    vehicle_number: Optional[str] = ""
    batch_number: Optional[str] = ""
    make_of_coil: Optional[str] = ""
    grade: Optional[str] = ""
    width: Optional[str] = ""
    thickness: Optional[float] = None
    coil_weight: Optional[float] = None
    coil_id: Optional[str] = ""
    actual_thickness: Optional[float] = None
    actual_width: Optional[float] = None
    id_sticker: Optional[str] = ""
    edge_inner: Optional[str] = ""
    edge_outer: Optional[str] = ""
    scratch: Optional[str] = ""
    strapping: Optional[str] = ""
    rust: Optional[str] = ""
    other_damages: Optional[str] = ""
    wheels_india: Optional[str] = "No"
    inspected_by: Optional[str] = ""
    remarks: Optional[str] = ""
    # data: URLs on create; existing OneDrive paths are passed back unchanged on edit
    coil_photo: Optional[str] = ""
    sticker_photo: Optional[str] = ""


_DATAURL = re.compile(r"^data:image/(png|jpe?g|webp);base64,(.+)$", re.I | re.S)


async def _save_photo(token, kind: str, batch: str, data_url: str) -> str:
    """Upload a base64 data URL to Inward/Photos/<file name>/ (Node layout)."""
    m = _DATAURL.match(data_url or "")
    if not m:
        return ""
    ext = "jpg" if m.group(1).lower().startswith("jp") else m.group(1).lower()
    try:
        raw = base64.b64decode(m.group(2))
    except Exception:
        return ""
    fn = odsync.legacy_file_name(batch, None, "Inward")
    path = f"{ONEDRIVE_BASE}/Inward/Photos/{fn}/{kind}_photo.{ext}"
    ct = "image/png" if ext == "png" else "image/jpeg" if ext in ("jpg", "jpeg") else "image/webp"
    await graph.upload_file(token, path, raw, ct)
    return path


async def _fetch_photo(token: str, stored) -> bytes | None:
    """Photo bytes for a stored coil/sticker value — a base64 data URL (decode) or an
    OneDrive path (fetch via Graph). None if missing or unreadable."""
    s = str(stored or "").strip()
    if not s:
        return None
    m = _DATAURL.match(s)
    if m:
        try:
            return base64.b64decode(m.group(2))
        except Exception:
            return None
    try:
        iid = await graph.get_item_id(token, s)
        if iid:
            return await graph.download_item(token, iid)
    except Exception:
        return None
    return None


async def _coil_imgs(token: str, r: dict) -> tuple:
    """(coil_photo_bytes, sticker_photo_bytes) for embedding into the report PDF."""
    return (await _fetch_photo(token, r.get("coil_photo")),
            await _fetch_photo(token, r.get("sticker_photo")))


async def _normalize(b: CoilIn):
    if not b.log_date:
        raise HTTPException(400, "log_date required")
    if not (b.vehicle_number and b.batch_number):
        raise HTTPException(400, "vehicle_number and batch_number required")
    try:
        d = date.fromisoformat(str(b.log_date)[:10])
    except ValueError:
        raise HTTPException(400, "bad log_date")
    if d > datetime.now(IST).date():
        raise HTTPException(400, "Inspection date cannot be in the future — select today or a past date")

    # photos: only upload fresh data: URLs; keep existing OneDrive paths as-is
    coil_photo, sticker_photo = b.coil_photo or "", b.sticker_photo or ""
    if coil_photo.startswith("data:") or sticker_photo.startswith("data:"):
        try:
            token = await graph.get_token()
            if coil_photo.startswith("data:"):
                coil_photo = await _save_photo(token, "coil", b.batch_number, coil_photo)
            if sticker_photo.startswith("data:"):
                sticker_photo = await _save_photo(token, "sticker", b.batch_number, sticker_photo)
        except Exception as e:
            print("[coil-photo]", e)
            if coil_photo.startswith("data:"):
                coil_photo = ""
            if sticker_photo.startswith("data:"):
                sticker_photo = ""

    return {
        "log_date": d,
        "vehicle_number": _s(b.vehicle_number, 40), "batch_number": _s(b.batch_number, 60),
        "make_of_coil": _s(b.make_of_coil, 60), "grade": _s(b.grade, 60),
        "width": _s(b.width, 30), "thickness": _num2(b.thickness),
        "coil_weight": _num2(b.coil_weight), "coil_id": _s(b.coil_id, 30),
        "actual_thickness": _num2(b.actual_thickness), "actual_width": _num2(b.actual_width),
        "id_sticker": _s(b.id_sticker, 8), "edge_inner": _s(b.edge_inner, 8),
        "edge_outer": _s(b.edge_outer, 8), "scratch": _s(b.scratch, 8),
        "strapping": _s(b.strapping, 8), "rust": _s(b.rust, 8),
        "other_damages": _s(b.other_damages, 120), "wheels_india": _s(b.wheels_india, 8) or "No",
        "inspected_by": _s(b.inspected_by, 80), "remarks": _s(b.remarks, 500),
        "coil_photo": _s(coil_photo, 300), "sticker_photo": _s(sticker_photo, 300),
    }


def _emp_name(emp: dict) -> str:
    return emp.get("name") or emp.get("emp_no") or ""


def _key(rec):
    return (str(rec.get("batch_number") or "").strip().lower(),
            str(rec.get("vehicle_number") or "").strip().lower(),
            str(rec.get("log_date") or "")[:10])


@router.get("/admin/backfill-log")
async def coil_backfill_log(token: str = Query(default=""), limit: int = Query(default=25),
                            skip: int = Query(default=0)):
    """Append InwardLog rows for DB records missing from the Excel log (deduped by file name;
    no PDF regen). Idempotent — re-runnable; follow next_url until remaining=0.
    /coil/admin/backfill-log?token=<AGENT_TOKEN>"""
    if token != AGENT_TOKEN:
        raise HTTPException(403, "bad token")
    await ensure_table()
    limit = max(1, min(int(limit or 25), 50))
    skip = max(0, int(skip or 0))
    total = await db.fetchval("SELECT count(*) FROM coil_inward")
    recs = await db.fetch("SELECT id, file_name FROM coil_inward ORDER BY id LIMIT $1 OFFSET $2",
                          limit, skip)
    tok = await graph.get_token()
    item_id = await graph.require_item_id(tok, INWARD_XLSX)
    existing = {str(x).strip() for x in await graph.column_values(tok, item_id, INWARD_TABLE, 0)}
    added, skipped, errs = 0, 0, []
    for r in recs:
        r = dict(r)
        fn = (r.get("file_name") or "").strip()
        if fn and fn in existing:
            skipped += 1
            continue
        try:
            await od_sync(r["id"], excel=True, pdf=False, dedupe=True)
            added += 1
            if fn:
                existing.add(fn)
        except Exception as e:
            errs.append({"id": r["id"], "error": str(e)[:200]})
    done_through = skip + len(recs)
    remaining = max(0, (total or 0) - done_through)
    nxt = (f"https://qms.bharatsteels.in/coil/admin/backfill-log?token={token}"
           f"&limit={limit}&skip={done_through}")
    return {"ok": not errs, "records_total": total, "done_through": done_through,
            "remaining": remaining, "added": added, "skipped": skipped, "errors": errs,
            "next_url": (nxt if remaining > 0 else None)}


@router.get("/list")
async def coil_list(emp: dict = Depends(require_employee)):
    await ensure_table()
    cols = "id," + ",".join(_FIELDS) + ",created_by,created_at"
    neon = [dict(r) for r in await db.fetch(
        f"SELECT {cols} FROM coil_inward ORDER BY log_date DESC NULLS LAST, id DESC LIMIT 2000")]
    seen = {_key(r) for r in neon}
    legacy = await _read_inward_legacy(use_cache=True)
    merged = neon + [r for r in legacy if _key(r) not in seen]
    merged.sort(key=lambda r: str(r.get("log_date") or ""), reverse=True)
    return JSONResponse(jsonable_encoder(merged), headers={"Cache-Control": "no-store"})


def _num_eq(a, b, tol=0.001):
    try:
        return abs(float(str(a).strip()) - float(str(b).strip())) <= tol
    except Exception:
        return str(a).strip() == str(b).strip()


@router.get("/relabel-inward")
async def coil_relabel_inward(token: str = Query(default=""),
                              match_batch: str = Query(default=""),
                              match_vehicle: str = Query(default=""),
                              match_weight: str = Query(default=""),
                              new_batch: str = Query(default=""),
                              new_weight: str = Query(default=""),
                              dry: int = Query(default=1),
                              emp: dict = Depends(current_employee)):
    """Fix ONE legacy (Excel-only) InwardLog row that was saved under the wrong batch, and
    rebuild its PDF. The row is found by its current batch + vehicle + weight (must match
    exactly one row — add vehicle/weight to pin it); then its Ref and Batch (and weight, if
    new_weight is given) are corrected in Inward_Log.xlsx and a correctly-named PDF is written
    from the row's data. Passing new_batch == the current batch (no new_weight) just rebuilds
    that row's PDF. dry=1 (default) previews every change and writes nothing. Admin or
    ?token=AGENT_TOKEN. Only for pre-Neon rows that live solely in the Excel log — records in
    the coil_inward table are edited by SQL / the normal save path instead."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    if not (match_batch.strip() and new_batch.strip()):
        raise HTTPException(400, "Pass match_batch and new_batch")
    is_dry = bool(int(dry))

    gtoken = await graph.get_token()
    item_id = await graph.get_item_id(gtoken, INWARD_XLSX)
    if not item_id:
        raise HTTPException(500, "Inward_Log.xlsx not found")

    legacy = await _read_inward_legacy()               # each record carries _row (table body index)
    cand = [r for r in legacy
            if str(r.get("batch_number", "")).strip().lower() == match_batch.strip().lower()
            and (not match_vehicle or str(r.get("vehicle_number", "")).strip().lower() == match_vehicle.strip().lower())
            and (not match_weight or _num_eq(r.get("coil_weight"), match_weight))]
    if len(cand) != 1:
        raise HTTPException(400, f"Match is not unique — {len(cand)} row(s) matched. "
                                 "Add match_vehicle and/or match_weight to pin exactly one row.")
    rec = cand[0]
    row_idx = rec.get("_row")

    ref_col = await graph.column_values(gtoken, item_id, INWARD_TABLE, 0)
    old_ref = ref_col[row_idx] if (row_idx is not None and row_idx < len(ref_col)) else ""

    # Keep the Ref format identical by reusing the existing Ref's "_(dd-mm-yyyy)_Inward" tail;
    # fall back to formatting the row's own date as dd-mm-yyyy only if the old Ref is unusable.
    if old_ref and "_(" in old_ref:
        suffix = old_ref[old_ref.index("_("):]          # "_(08-10-2026)_Inward"
    else:
        d = rec.get("log_date")
        if hasattr(d, "strftime"):
            dd = d.strftime("%d-%m-%Y")
        else:
            p = str(d).split("-")                        # "2026-10-08" -> "08-10-2026"
            dd = f"{p[2]}-{p[1]}-{p[0]}" if len(p) == 3 else str(d)
        suffix = f"_({dd})_Inward"
    new_ref = f"{new_batch.strip()}{suffix}"

    pdf_rec = dict(rec)
    pdf_rec["batch_number"] = new_batch.strip()
    if new_weight.strip():
        pdf_rec["coil_weight"] = new_weight.strip()

    anchor = await graph.table_body_anchor(gtoken, item_id, INWARD_TABLE)
    if not anchor:
        raise HTTPException(500, "Could not locate the InwardLog table body")
    sheet, top, left = anchor
    sheet_row = top + row_idx

    def cell(idx):
        return f"{graph.col_letter(left + idx)}{sheet_row}"

    changes = []                                       # (cell, field, new_value) — Ref=0, Batch=3, Weight=8
    changes.append((cell(0), "Ref", old_ref, new_ref, new_ref))
    changes.append((cell(3), "Batch", rec.get("batch_number"), new_batch.strip(), new_batch.strip()))
    if new_weight.strip():
        changes.append((cell(8), "Coil Weight", rec.get("coil_weight"), new_weight.strip(), new_weight.strip()))

    _dfold = odsync.month_date(rec.get("log_date") or old_ref)
    out = {"matched_row": row_idx, "sheet_row": sheet_row, "old_ref": old_ref, "new_ref": new_ref,
           "changes": [{"cell": c, "field": f, "old": str(o), "new": str(n)} for c, f, o, n, _ in changes],
           "pdf": f"{ONEDRIVE_BASE}/Inward/PDF/{_dfold}/{new_ref}.pdf", "dry_run": is_dry}
    if is_dry:
        return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})

    for c, _f, _o, _n, val in changes:
        await graph.update_cell(gtoken, item_id, sheet, c, val)
    _ci, _si = await _coil_imgs(gtoken, pdf_rec)
    await graph.upload_file(gtoken, f"{ONEDRIVE_BASE}/Inward/PDF/{_dfold}/{new_ref}.pdf",
                            build_coil_pdf(pdf_rec, _ci, _si), "application/pdf")
    _bust_legacy_cache()
    out["applied"] = True
    return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})


@router.get("/purge-inward-row")
async def coil_purge_inward_row(token: str = Query(default=""), batch: str = Query(default=""),
                                require_empty_ref: int = Query(default=1), dry: int = Query(default=1),
                                emp: dict = Depends(current_employee)):
    """Remove orphan InwardLog rows for a batch — rows typed straight into the Excel with no Ref
    and no backing record. By default only rows whose Ref cell is EMPTY are deleted, so a real
    full row is never removed. dry=1 (default) previews. Admin or ?token=AGENT_TOKEN."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    if not batch.strip():
        raise HTTPException(400, "Pass batch")
    is_dry = bool(int(dry))
    gtoken = await graph.get_token()
    item_id = await graph.get_item_id(gtoken, INWARD_XLSX)
    if not item_id:
        raise HTTPException(500, "Inward_Log.xlsx not found")
    refs = await graph.column_values(gtoken, item_id, INWARD_TABLE, 0)
    batches = await graph.column_values(gtoken, item_id, INWARD_TABLE, _INWARD_POS.index("batch_number"))
    targets = []
    for i, b in enumerate(batches):
        if str(b).strip().lower() != batch.strip().lower():
            continue
        ref = refs[i] if i < len(refs) else ""
        if require_empty_ref and str(ref).strip():
            continue                              # keep real rows (they carry a Ref)
        targets.append({"row_index": i, "ref": ref})
    out = {"batch": batch.strip(), "require_empty_ref": bool(require_empty_ref),
           "matched": targets, "deleted": 0, "dry_run": is_dry}
    if is_dry or not targets:
        return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})
    for t in sorted(targets, key=lambda x: x["row_index"], reverse=True):   # delete bottom-up
        await graph.delete_table_row(gtoken, item_id, INWARD_TABLE, t["row_index"])
    _bust_legacy_cache()
    out["deleted"] = len(targets)
    return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})


@router.get("/purge-stray-cells")
async def coil_purge_stray_cells(token: str = Query(default=""), batch: str = Query(default=""),
                                 dry: int = Query(default=1), emp: dict = Depends(current_employee)):
    """Clear stray cells typed into the sheet BELOW the InwardLog table (no Ref, no record) — the
    kind that show only in the Excel. Targets only rows whose Ref (col A) is empty and whose Batch
    (col D) matches, so real table rows (which carry a Ref) are never touched. dry=1 (default)
    previews. Admin or ?token=AGENT_TOKEN."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    if not batch.strip():
        raise HTTPException(400, "Pass batch")
    is_dry = bool(int(dry))
    gtoken = await graph.get_token()
    item_id = await graph.get_item_id(gtoken, INWARD_XLSX)
    if not item_id:
        raise HTTPException(500, "Inward_Log.xlsx not found")
    anchor = await graph.table_body_anchor(gtoken, item_id, INWARD_TABLE)
    sheet = anchor[0] if anchor else "Sheet1"
    top, values = await graph.worksheet_used_values(gtoken, item_id, sheet)
    if top is None:
        raise HTTPException(500, "Could not read the worksheet")
    bpos = _INWARD_POS.index("batch_number")
    ncols = max((len(r) for r in values), default=len(_INWARD_POS))
    targets = []
    for k, row in enumerate(values):
        ref = (str(row[0]).strip() if len(row) > 0 and row[0] is not None else "")
        bat = (str(row[bpos]).strip() if len(row) > bpos and row[bpos] is not None else "")
        if ref:                                           # a real row carries a Ref — never touch
            continue
        if bat.lower() == batch.strip().lower():
            targets.append({"sheet_row": top + k,
                            "preview": [("" if c is None else str(c)) for c in row]})
    out = {"batch": batch.strip(), "matched": targets, "cleared": 0, "dry_run": is_dry}
    if is_dry or not targets:
        return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})
    for t in targets:
        await graph.update_row_cells(gtoken, item_id, sheet, 0, t["sheet_row"], [""] * ncols)
    _bust_legacy_cache()
    out["cleared"] = len(targets)
    return JSONResponse(jsonable_encoder(out), headers={"Cache-Control": "no-store"})


async def _unique_inward_fn(rec_id, batch, vehicle, created_at) -> str:
    """OneDrive file name for an inward record, unique on the app's own coil identity
    (batch + vehicle + date). The legacy name was <batch>_(date)_Inward, which COLLIDES when the
    same coil number arrives on the same day on a different vehicle — the two reports then overwrite
    each other in OneDrive. Keep the legacy name when it is free; otherwise add the vehicle number
    (then the record id) so each receipt keeps its own PDF."""
    base = odsync.legacy_file_name(batch, created_at, "Inward")
    if not await db.fetchval("SELECT 1 FROM coil_inward WHERE file_name=$1 AND id<>$2 LIMIT 1", base, rec_id):
        return base
    if vehicle:
        alt = odsync.legacy_file_name(f"{batch} {vehicle}", created_at, "Inward")
        if not await db.fetchval("SELECT 1 FROM coil_inward WHERE file_name=$1 AND id<>$2 LIMIT 1", alt, rec_id):
            return alt
    return odsync.legacy_file_name(f"{batch} {vehicle or ''} {rec_id}", created_at, "Inward")


async def od_sync(rec_id: int, excel: bool = True, dedupe: bool = False, pdf: bool = True,
                  excel_update_ref: str = "") -> dict:
    """Write one coil record to OneDrive (PDF + InwardLog row). Awaited inside the
    request. `dedupe` (backfill) skips the Excel row if the batch is already logged.
    `excel_update_ref`: update the existing InwardLog row whose Ref equals this value
    (used on edit so the log always matches the record) instead of appending; falls back
    to appending if that row can't be found."""
    await ensure_table()
    st = odsync.Steps("coil", rec_id)
    row = await db.fetchrow("SELECT * FROM coil_inward WHERE id=$1", rec_id)
    if not row:
        st.fail("record", "not found in database")
        return await odsync.record(st)
    r = dict(row)
    fn = r.get("file_name")
    if not fn:
        fn = await _unique_inward_fn(rec_id, r.get("batch_number"), r.get("vehicle_number"), r.get("created_at"))
        await db.execute("UPDATE coil_inward SET file_name=$1 WHERE id=$2", fn, rec_id)
    token = await st.run("OneDrive sign-in", graph.get_token())
    if not token:
        return await odsync.record(st)

    _dfold = odsync.month_date(r.get("log_date") or r.get("created_at"))

    async def _pdf():
        ci, si = await _coil_imgs(token, r)
        await graph.upload_file(token, f"{ONEDRIVE_BASE}/Inward/PDF/{_dfold}/{fn}.pdf",
                                build_coil_pdf(r, ci, si), "application/pdf")
    if pdf:
        await st.run("PDF report", _pdf())

    async def _xlsx():
        item_id = await graph.require_item_id(token, INWARD_XLSX)
        if dedupe:
            names = await graph.column_values(token, item_id, INWARD_TABLE, 0)
            batches = await graph.column_values(token, item_id, INWARD_TABLE, _INWARD_POS.index("batch_number"))
            if fn in names or odsync.norm(r.get("batch_number")) in {odsync.norm(b) for b in batches}:
                return "exists"

        def v(k):
            x = r.get(k)
            if x is None:
                return ""
            return f"{float(x):g}" if isinstance(x, (float, Decimal)) else str(x)
        value = {k: v(k) for k in _INWARD_POS}
        value["file"] = fn
        value["timestamp"] = odsync.iso_z(r.get("created_at"))
        row_vals = [value.get(k, "") for k in _INWARD_POS]
        cols = await graph.table_columns(token, item_id, INWARD_TABLE)
        if cols:
            row_vals = (row_vals + [""] * len(cols))[:len(cols)]
        # On edit, update the record's existing row in place so the log never diverges from the
        # record (and never grows a duplicate row). Match on the OLD Ref; append only if missing.
        if excel_update_ref:
            anchor = await graph.table_body_anchor(token, item_id, INWARD_TABLE)
            refs = await graph.column_values(token, item_id, INWARD_TABLE, 0)
            idx = next((i for i, rf in enumerate(refs) if rf == excel_update_ref), -1)
            if anchor and idx >= 0:
                sheet, top, left = anchor
                await graph.update_row_cells(token, item_id, sheet, left, top + idx, row_vals)
                return
        await graph.add_table_row(token, item_id, INWARD_TABLE, row_vals)
    if excel:
        await st.run("Excel log (Inward_Log.xlsx)", _xlsx())
    return await odsync.record(st)


@router.get("/fix-dupe-names")
async def coil_fix_dupe_names(token: str = Query(default=""), dry: int = Query(default=1),
                             emp: dict = Depends(current_employee)):
    """Repair inward reports that share one OneDrive file name (same coil number + same day on a
    different vehicle), so each receipt gets its own PDF. Keeps the earliest record on the legacy
    name and renames the rest with the vehicle number, then re-uploads each PDF. dry=1 previews.
    Admin session or ?token=AGENT_TOKEN."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    rows = await db.fetch("SELECT id, batch_number, vehicle_number, created_at, file_name "
                          "FROM coil_inward ORDER BY id")
    groups: dict = {}
    for r in rows:
        base = r["file_name"] or odsync.legacy_file_name(r["batch_number"], r["created_at"], "Inward")
        groups.setdefault(base, []).append(dict(r))
    is_dry = bool(int(dry))
    changes = []
    resynced = 0
    for base, recs in groups.items():
        if len(recs) < 2:
            continue
        recs.sort(key=lambda x: x["id"])
        for i, rec in enumerate(recs):
            if i == 0:
                newfn = base
            else:
                veh = rec.get("vehicle_number") or ""
                newfn = odsync.legacy_file_name(f"{rec['batch_number']} {veh}", rec["created_at"], "Inward") \
                    if veh else odsync.legacy_file_name(f"{rec['batch_number']} {rec['id']}", rec["created_at"], "Inward")
                if await db.fetchval("SELECT 1 FROM coil_inward WHERE file_name=$1 AND id<>$2 LIMIT 1", newfn, rec["id"]):
                    newfn = odsync.legacy_file_name(f"{rec['batch_number']} {veh} {rec['id']}", rec["created_at"], "Inward")
            changes.append({"id": rec["id"], "vehicle": rec.get("vehicle_number"),
                            "coil": rec.get("batch_number"), "old": rec.get("file_name"), "new": newfn})
            if not is_dry:
                if newfn != rec.get("file_name"):
                    await db.execute("UPDATE coil_inward SET file_name=$1 WHERE id=$2", newfn, rec["id"])
                await od_sync(rec["id"], excel=False, pdf=True)
                resynced += 1
    return JSONResponse({"dry_run": is_dry,
                         "colliding_groups": sum(1 for b, rs in groups.items() if len(rs) > 1),
                         "records_affected": len(changes), "resynced": resynced,
                         "changes": changes[:200]},
                        headers={"Cache-Control": "no-store"})


@router.get("/photo-stats")
async def coil_photo_stats(token: str = Query(default=""), emp: dict = Depends(current_employee)):
    """How many coil-inward records have the coil / sticker photo saved (so the rebuilt PDF can
    embed it) vs none. Admin session or ?token=AGENT_TOKEN."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    row = await db.fetchrow("""
        SELECT COUNT(*) AS total,
          COUNT(*) FILTER (WHERE coalesce(btrim(coil_photo),'')    <> '') AS with_coil,
          COUNT(*) FILTER (WHERE coalesce(btrim(sticker_photo),'') <> '') AS with_sticker,
          COUNT(*) FILTER (WHERE coalesce(btrim(coil_photo),'')    <> ''
                              OR coalesce(btrim(sticker_photo),'') <> '') AS with_any_photo,
          COUNT(*) FILTER (WHERE coalesce(btrim(coil_photo),'')    <> ''
                             AND coalesce(btrim(sticker_photo),'') <> '') AS with_both_photos,
          COUNT(*) FILTER (WHERE coalesce(btrim(coil_photo),'')    =  ''
                             AND coalesce(btrim(sticker_photo),'') =  '') AS with_no_photo
        FROM coil_inward""")
    return JSONResponse(dict(row), headers={"Cache-Control": "no-store"})


@router.get("/regen-pdfs")
async def coil_regen_pdfs(token: str = Query(default=""), skip: int = Query(default=0),
                          limit: int = Query(default=8), emp: dict = Depends(current_employee)):
    """Rebuild the OneDrive PDF for existing coil-inward records so old reports pick up the
    clean rounded decimals (PDF only — the Excel log is not touched). Processed in batches to
    stay under the hosting time limit: start at ?skip=0 and keep calling with the returned
    next_skip until done=true (the coil-regen workflow does this loop automatically).
    Admin session or ?token=AGENT_TOKEN."""
    await ensure_table()
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")
    skip = max(0, int(skip or 0))
    limit = max(1, min(int(limit or 8), 20))
    total = (await db.fetchrow("SELECT COUNT(*) AS n FROM coil_inward"))["n"]
    rows = await db.fetch("SELECT id FROM coil_inward ORDER BY id LIMIT $1 OFFSET $2", limit, skip)
    done_ids, errs = [], []
    for r in rows:
        try:
            await od_sync(r["id"], excel=False, pdf=True)
            done_ids.append(r["id"])
        except Exception as e:
            errs.append({"id": r["id"], "error": str(e)[:120]})
    next_skip = skip + len(rows)
    return JSONResponse({"total": total, "from": skip, "processed": len(done_ids),
                         "ids": done_ids, "errors": errs, "next_skip": next_skip,
                         "done": (not rows) or next_skip >= total},
                        headers={"Cache-Control": "no-store"})


@router.post("/submit")
async def coil_submit(body: CoilIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    r = await _normalize(body)
    # Block a duplicate so a double-click / re-submit can't create two DB rows and two log rows.
    # Same coil = same batch + vehicle + date already in the table.
    if r.get("log_date"):
        dup = await db.fetchrow(
            "SELECT id FROM coil_inward "
            "WHERE lower(btrim(batch_number)) = lower(btrim($1)) "
            "AND lower(btrim(coalesce(vehicle_number,''))) = lower(btrim(coalesce($2,''))) "
            "AND log_date = $3 LIMIT 1",
            r.get("batch_number") or "", r.get("vehicle_number") or "", r.get("log_date"))
        if dup:
            raise HTTPException(409, f"This coil is already saved — batch {r.get('batch_number')}, "
                                     f"vehicle {r.get('vehicle_number')}, {r.get('log_date')}. "
                                     "Open and edit that entry instead of adding it again.")
    by = _emp_name(emp)
    cols = ",".join(_FIELDS)
    ph = ",".join(f"${i+1}" for i in range(len(_FIELDS)))
    vals = [r[f] for f in _FIELDS]
    new_id = await db.fetchval(
        f"INSERT INTO coil_inward ({cols},created_by) VALUES ({ph},${len(_FIELDS)+1}) RETURNING id",
        *vals, by)
    od = await od_sync(new_id)          # awaited: Vercel kills post-response work
    return {"ok": True, "id": new_id, "onedrive": od}


@router.post("/update")
async def coil_update(body: CoilIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    if not body.id:
        raise HTTPException(400, "id required")
    r = await _normalize(body)
    old = await db.fetchrow("SELECT batch_number, file_name, created_at FROM coil_inward WHERE id=$1", body.id)
    old_fn = (old and old["file_name"]) or ""
    sets = ",".join(f"{f}=${i+1}" for i, f in enumerate(_FIELDS))
    vals = [r[f] for f in _FIELDS]
    await db.execute(
        f"UPDATE coil_inward SET {sets},updated_at=now() WHERE id=${len(_FIELDS)+1}",
        *vals, body.id)
    # Keep the Ref/file name in step with the (possibly edited) batch so the log row and the PDF
    # name always match the record.
    new_fn = odsync.legacy_file_name(r.get("batch_number"), (old and old["created_at"]), "Inward")
    if new_fn != old_fn:
        await db.execute("UPDATE coil_inward SET file_name=$1 WHERE id=$2", new_fn, body.id)
    # Refresh the PDF AND update the existing Excel log row in place (no new/duplicate row).
    od = await od_sync(body.id, excel=True, pdf=True, excel_update_ref=(old_fn or new_fn))
    # If the batch (hence the file name) changed, delete the now-stale old PDF.
    if old_fn and new_fn != old_fn:
        try:
            gtoken = await graph.get_token()
            _mdf = odsync.month_date(old_fn)   # new month/date layout
            _odf = odsync.date_folder(old_fn)   # legacy date-only layout; folder unchanged by rename
            oid = (await graph.get_item_id(gtoken, f"{ONEDRIVE_BASE}/Inward/PDF/{_mdf}/{old_fn}.pdf")
                   or await graph.get_item_id(gtoken, f"{ONEDRIVE_BASE}/Inward/PDF/{_odf}/{old_fn}.pdf")
                   or await graph.get_item_id(gtoken, f"{ONEDRIVE_BASE}/Inward/PDF/{old_fn}.pdf"))
            if oid:
                await graph.delete_item(gtoken, oid)
        except Exception as e:
            print("[coil-update] stale PDF cleanup skipped:", e)
    return {"ok": True, "id": body.id, "onedrive": od}


class DelIn(BaseModel):
    id: int


@router.post("/delete")
async def coil_delete(body: DelIn, emp: dict = Depends(require_employee)):
    await ensure_table()
    await db.execute("DELETE FROM coil_inward WHERE id=$1", body.id)
    return {"ok": True}


@router.get("/pdf")
async def coil_pdf(id: int = Query(...), emp: dict = Depends(require_employee)):
    await ensure_table()
    row = await db.fetchrow("SELECT * FROM coil_inward WHERE id=$1", id)
    if not row:
        raise HTTPException(404, "not found")
    rec = dict(row)
    ci = si = None
    try:
        tok = await graph.get_token()
        if tok:
            ci, si = await _coil_imgs(tok, rec)
    except Exception:
        ci = si = None
    pdf = build_coil_pdf(rec, ci, si)
    b = (dict(row).get("batch_number") or str(id)).replace(" ", "_")
    fn = f"Coil_Inward_{b}.pdf"
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{fn}"',
                             "Cache-Control": "no-store"})


@router.get("/pdf-legacy")
async def coil_pdf_legacy(i: int = Query(...), emp: dict = Depends(require_employee)):
    """Build a PDF from a historical InwardLog row (i = the sheet row index)."""
    legacy = await _read_inward_legacy()
    rec = next((r for r in legacy if r.get("_row") == i), None)
    if rec is None:
        raise HTTPException(404, "not found")
    rec = dict(rec)
    rec.setdefault("id", "")
    pdf = build_coil_pdf(rec)
    b = (rec.get("batch_number") or str(i)).replace(" ", "_")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="Coil_Inward_{b}.pdf"',
                             "Cache-Control": "no-store"})


# ---------------- Sticker scan (photo -> pre-filled form) ----------------
# Reads a photo of the coil's identification sticker / tag with Claude vision and
# returns the values it can see. NOTHING is saved here: the page fills the form and
# the inspector checks / corrects it before pressing Save.
SCAN_MODEL = _os.environ.get("COIL_SCAN_MODEL") or "claude-sonnet-5-5"


class ScanIn(BaseModel):
    image: str                      # data:image/jpeg;base64,...
    makes: list = []                # the Make pills shown on the page
    grades: list = []               # the Grade pills shown on the page
    widths: list = []               # the Width pills shown on the page


def _scan_prompt(b: ScanIn) -> str:
    makes = ", ".join(str(m) for m in b.makes if m) or "SAIL, SAIL RSP, SAIL BSP, JSW, TATA, AMNS, NMDC, JSPL"
    grades = ", ".join(str(g) for g in b.grades if g) or "E250, E350/ST52, HSFQ450/450/EQV, HSFQ550/550/EQV"
    return (
        "This is a photo taken at a steel service centre of a hot-rolled steel COIL's identification "
        "sticker / tag (it may also show the coil itself or the truck). Read ONLY what is clearly "
        "printed or written. Never guess or invent a value; leave out anything you cannot read.\n\n"
        "Return one JSON object with any of these keys:\n"
        '- "batch_number": the coil\'s own ID, labelled Coil No / Batch No / Coil ID No / Product ID / '
        "Mother Coil No (NOT the Heat No, NOT an order or invoice number)\n"
        '- "heat_number": the Heat No / Cast No, if printed\n'
        f'- "make": the steel producer. Pick EXACTLY one of: {makes}. Use the plant when shown '
        "(Bhilai -> SAIL BSP, Rourkela -> SAIL RSP, ArcelorMittal Nippon Steel -> AMNS, Jindal -> JSPL, "
        "NMDC Steel -> NMDC). If it is none of these, give the producer name as printed.\n"
        '- "grade_raw": the grade exactly as printed (e.g. "IS 2062 E250 BR")\n'
        f'- "grade": the closest of: {grades}; omit if none clearly matches\n'
        '- "thickness_mm": coil thickness in mm (from "3.15 x 1250" the thickness is 3.15)\n'
        '- "width_mm": coil width in mm\n'
        '- "weight": the NET coil weight as printed (number only) and "weight_unit": "kg", "t" or "MT"\n'
        '- "coil_id_mm": the coil inner diameter (ID) in mm, only if labelled as ID / inner dia\n'
        '- "vehicle_number": an Indian vehicle registration plate, only if one is visible in the photo\n\n'
        "Numbers as plain numbers without units. Return ONLY the JSON object."
    )


def _f(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _clean_scan(raw: dict, b: ScanIn) -> dict:
    """Normalise what the model returned into the form's own values."""
    out = {}
    s = lambda k: str(raw.get(k) or "").strip()
    if s("batch_number"):
        out["batch_number"] = re.sub(r"\s+", "", s("batch_number"))[:60]
    if s("heat_number"):
        out["heat_number"] = s("heat_number")[:40]
    mk = s("make")
    if mk:
        hit = next((m for m in b.makes if str(m).strip().lower() == mk.lower()), None)
        out["make_of_coil"] = hit or mk[:60]
    gr, graw = s("grade"), s("grade_raw")
    if gr or graw:
        hit = next((g for g in b.grades if str(g).replace(" ", "").lower() == gr.replace(" ", "").lower()), None) if gr else None
        out["grade"] = hit or (graw or gr)[:60]
        if graw:
            out["grade_raw"] = graw[:80]
    t = _f(raw.get("thickness_mm"))
    if t and 0.2 <= t <= 50:
        out["thickness"] = round(t, 2)
    w = _f(raw.get("width_mm"))
    if w and 300 <= w <= 3000:
        out["width"] = str(int(round(w)))
    wt, unit = _f(raw.get("weight")), s("weight_unit").lower()
    if wt and wt > 0:
        tons = wt / 1000 if (unit == "kg" or (not unit and wt > 100)) else wt
        if 0.1 <= tons <= 60:
            out["coil_weight"] = round(tons, 3)
    cid = _f(raw.get("coil_id_mm"))
    if cid and 300 <= cid <= 1000:
        out["coil_id"] = str(int(round(cid)))
    vn = re.sub(r"[^A-Za-z0-9]", "", s("vehicle_number")).upper()
    if re.fullmatch(r"[A-Z]{2}\d{1,2}[A-Z]{0,3}\d{3,4}", vn or ""):
        out["vehicle_number"] = vn
    return out


@router.post("/scan")
async def coil_scan(body: ScanIn, emp: dict = Depends(require_employee)):
    key = _os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise HTTPException(400, "Scan isn't set up yet: add ANTHROPIC_API_KEY in the server settings.")
    m = re.match(r"^data:(image/(?:png|jpe?g|webp));base64,(.+)$", body.image or "", re.I | re.S)
    if not m:
        raise HTTPException(400, "No photo received")
    media = m.group(1).lower().replace("jpg", "jpeg")
    req = {"model": SCAN_MODEL, "max_tokens": 600, "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": media, "data": m.group(2)}},
        {"type": "text", "text": _scan_prompt(body)}]}]}
    try:
        async with _httpx.AsyncClient(timeout=60) as c:
            r = await c.post("https://api.anthropic.com/v1/messages", json=req,
                             headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                      "content-type": "application/json"})
    except Exception as e:
        raise HTTPException(502, f"Scan service couldn't be reached: {e}")
    if r.status_code != 200:
        print("[coil-scan]", r.status_code, r.text[:300])
        try:   # pass Anthropic's own reason through (e.g. "credit balance is too low")
            why = (r.json().get("error") or {}).get("message") or ""
        except ValueError:
            why = r.text[:200]
        hint = {401: "API key is wrong", 403: "API key not allowed", 404: f"model '{SCAN_MODEL}' not available",
                429: "too many scans at once, try again in a minute"}.get(r.status_code, "")
        raise HTTPException(502, f"Scan service error ({r.status_code}): {why or hint or 'see server log'}")
    text = "".join(b.get("text", "") for b in (r.json().get("content") or []) if b.get("type") == "text")
    jm = re.search(r"\{.*\}", text, re.S)
    try:
        raw = _json.loads(jm.group(0)) if jm else {}
    except ValueError:
        raw = {}
    fields = _clean_scan(raw if isinstance(raw, dict) else {}, body)
    return {"ok": True, "fields": fields}
