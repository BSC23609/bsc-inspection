"""Recover CTL sheet measurements for old (Mar-Sep 2026) inspections.

The old app saved the measurement table only inside the original PDF it made at submit
time (Quality/PDF/<date>/<machine>/<batch>_(dd-mm-yyyy)_CTL_Inspection.pdf); its Excel
log rows have an empty "Cut Groups" column, so PDFs regenerated from the log have no
Sheet Measurements table. This module:

  1. /scan    reads each original PDF (a few date folders per call) and stores the parsed
              measurement groups in the quality_recover table (nothing in OneDrive changes);
  2. /summary matches the parsed PDFs to Quality_Log rows and reports what would be filled;
  3. /apply   writes the measurements into the empty "Cut Groups" cells of matched rows
              (never overwrites a cell that already has data).
The PDFs are then rebuilt with /quality/admin/backfill-pdfs?source=log.
All endpoints: ?token=AGENT_TOKEN.
"""
import io
import json
import re
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from .. import db, graph, xlsxlog
from ..config import ONEDRIVE_BASE, AGENT_TOKEN

router = APIRouter(prefix="/quality/admin/recover", tags=["quality-recover"])
PDF_ROOT = f"{ONEDRIVE_BASE}/Quality/PDF"
LAST_DAY = "2026-09-30"          # old-app period; later records already have measurements
ORIG_RE = re.compile(r"_CTL_Inspection(\s*\(\d+\))?\.pdf$", re.I)   # originals: no record-id suffix
HEADER_NOISE = ("bharat steel (chennai)", "ctl quality inspection", "cut-to-length inspection",
                "ref:", "sign-off", "sampling frequency")


def _auth(token):
    if not AGENT_TOKEN or token != AGENT_TOKEN:
        raise HTTPException(401, "bad token")


async def ensure_table():
    await db.execute("""CREATE TABLE IF NOT EXISTS quality_recover(
        path TEXT PRIMARY KEY, item_id TEXT, folder_date TEXT, file_name TEXT,
        batch TEXT, coil TEXT, insp_date TEXT, insp_time TEXT, machine TEXT,
        groups JSONB, nsheets INT, error TEXT, scanned_at TIMESTAMPTZ DEFAULT now())""")


# ------------------------------------------------------------------ PDF parsing
def _field(text, label, nxt):
    m = re.search(rf"{label}[ \t]+(.*?)[ \t]*{nxt}", text)
    return m.group(1).strip() if m else ""


def parse_pdf(data: bytes) -> dict:
    from pypdf import PdfReader
    text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
    out = {
        "batch": _field(text, "Batch Number", r"\n"),
        "coil": _field(text, "Coil Number", "Batch Number"),
        "date": _field(text, r"\bDate", r"\n"),
        "time": _field(text, r"\nTime", "Machine"),
        "machine": _field(text, "Machine", r"\n"),
        "groups": [],
    }
    i = text.find("MEASUREMENTS BY CUT LENGTH")
    if i < 0:
        return out
    groups, cur = [], None
    for raw in text[i:].split("\n")[1:]:
        line = raw.strip()
        low = line.lower()
        if not line or any(low.startswith(n) for n in HEADER_NOISE) or low.startswith("submitted"):
            continue
        if low.startswith(("processed quantity", "rejection", "quality checklist", "operator",
                           "final measurements", "number calculation", "remarks")):
            break
        m = re.match(r"cut length:\s*([\d.]+)", low)
        if m:
            cur = {"cut_length": m.group(1), "sheets": []}
            groups.append(cur)
            continue
        if low.startswith("sheet no"):
            continue
        tok = line.split()
        if cur is not None and tok and re.match(r"^\d+[A-Za-z]?$", tok[0]):
            keys = ("sheet_no", "thickness", "width", "length", "d1", "d2")
            nums = tok[:6]
            s = {k: (nums[j] if j < len(nums) else "") for j, k in enumerate(keys)}
            s["line_speed"] = ""
            s["remarks"] = " ".join(tok[6:])
            cur["sheets"].append(s)
    out["groups"] = [g for g in groups if g["sheets"]]
    return out


# ------------------------------------------------------------------ 1. scan
@router.get("/scan")
async def scan(token: str = Query(""), skip: int = Query(0), folders: int = Query(3)):
    """Parse the original PDFs of `folders` date folders starting at index `skip`."""
    _auth(token)
    await ensure_table()
    tok = await graph.get_token()
    dates = sorted(c["name"] for c in await graph.list_children(tok, PDF_ROOT)
                   if c["is_folder"] and re.match(r"^\d{4}-\d{2}-\d{2}$", c["name"]) and c["name"] <= LAST_DAY)
    batch = dates[skip:skip + max(1, min(folders, 6))]
    done = 0
    for d in batch:
        for mc in [c for c in await graph.list_children(tok, f"{PDF_ROOT}/{d}") if c["is_folder"]]:
            mpath = f"{PDF_ROOT}/{d}/{mc['name']}"
            for f in await graph.list_children(tok, mpath):
                if f["is_folder"] or not ORIG_RE.search(f["name"]):
                    continue
                path = f"{mpath}/{f['name']}"
                if await db.fetchval("SELECT 1 FROM quality_recover WHERE path=$1 AND error IS NULL", path):
                    continue
                err, p = None, {"groups": []}
                try:
                    raw = await graph.download_item(tok, f["id"])
                    if not raw:
                        raise RuntimeError("download failed")
                    p = parse_pdf(raw)
                except Exception as e:  # noqa: BLE001
                    err = f"{type(e).__name__}: {str(e)[:200]}"
                n = sum(len(g["sheets"]) for g in p.get("groups") or [])
                await db.execute(
                    """INSERT INTO quality_recover(path,item_id,folder_date,file_name,batch,coil,insp_date,
                       insp_time,machine,groups,nsheets,error,scanned_at)
                       VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11,$12,now())
                       ON CONFLICT(path) DO UPDATE SET groups=EXCLUDED.groups,nsheets=EXCLUDED.nsheets,
                       error=EXCLUDED.error,batch=EXCLUDED.batch,coil=EXCLUDED.coil,insp_date=EXCLUDED.insp_date,
                       insp_time=EXCLUDED.insp_time,machine=EXCLUDED.machine,scanned_at=now()""",
                    path, f["id"], d, f["name"], p.get("batch"), p.get("coil"), p.get("date"),
                    p.get("time"), p.get("machine") or mc["name"], json.dumps(p.get("groups") or []), n, err)
                done += 1
    nxt = skip + len(batch)
    return JSONResponse({"ok": True, "date_folders_total": len(dates), "processed_folders": batch,
                         "pdfs_read": done, "next_skip": nxt if nxt < len(dates) else None})


# ------------------------------------------------------------------ 2/3. match + apply
def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _dmy_to_iso(s):
    try:
        return datetime.strptime(s, "%d-%m-%Y").strftime("%Y-%m-%d")
    except ValueError:
        return ""


async def _match():
    from . import quality as Q
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, Q.QUALITY_XLSX)
    cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
    hmap = xlsxlog.header_map(cols)
    cg_idx = hmap.get("cut groups")
    recs = [dict(r) for r in await db.fetch("SELECT * FROM quality_recover")]
    by_file, by_key = {}, {}
    for i, r in enumerate(rows):
        fn = _norm(xlsxlog.cell(r, hmap, "File Name"))
        if fn:
            by_file.setdefault(fn, []).append(i)
        k = (_norm(xlsxlog.cell(r, hmap, "Batch Number", "Batch")), xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")))
        by_key.setdefault(k, []).append(i)

    def cg_empty(i):
        v = rows[i][cg_idx] if cg_idx is not None and cg_idx < len(rows[i]) else ""
        try:
            return not json.loads(v or "[]")
        except Exception:
            return not str(v or "").strip()

    plan, used = {}, set()
    stats = {"pdfs_scanned": len(recs), "pdfs_with_measurements": 0, "pdfs_without_measurements": 0,
             "read_errors": 0, "matched": 0, "matched_but_log_already_has_data": 0, "unmatched": 0}
    unmatched, per_month = [], {}
    for r in sorted(recs, key=lambda x: x["path"]):
        if r["error"]:
            stats["read_errors"] += 1; continue
        mon = (r["insp_date"] or r["folder_date"] or "")[:7]
        pm = per_month.setdefault(mon, {"pdfs": 0, "with_meas": 0, "to_fill": 0})
        pm["pdfs"] += 1
        if not r["nsheets"]:
            stats["pdfs_without_measurements"] += 1; continue
        stats["pdfs_with_measurements"] += 1; pm["with_meas"] += 1
        stem = _norm(r["file_name"].rsplit(".", 1)[0])
        cand = [i for i in by_file.get(stem, []) if i not in used]
        if not cand:
            m = re.match(r"(.+?)_\((\d{2}-\d{2}-\d{4})\)", r["file_name"])
            dates = {r["insp_date"] or "", _dmy_to_iso(m.group(2)) if m else ""} - {""}
            for b in {_norm(r["batch"]), _norm(m.group(1)) if m else ""} - {""}:
                for dd in dates:
                    cand += [i for i in by_key.get((b, dd), []) if i not in used and i not in cand]
            if len(cand) > 1 and r["insp_time"]:
                t = [i for i in cand if xlsxlog.cell(rows[i], hmap, "Time").strip()[:5] == r["insp_time"][:5]]
                cand = t or cand
        if not cand:
            stats["unmatched"] += 1
            if len(unmatched) < 40:
                unmatched.append({"file": r["file_name"], "folder": r["folder_date"], "batch": r["batch"],
                                  "date": r["insp_date"], "time": r["insp_time"]})
            continue
        i = cand[0]; used.add(i)
        if not cg_empty(i):
            stats["matched_but_log_already_has_data"] += 1; continue
        stats["matched"] += 1; pm["to_fill"] += 1
        g = r["groups"] if isinstance(r["groups"], list) else json.loads(r["groups"] or "[]")
        plan[i] = g
    return tok, iid, cg_idx, plan, stats, dict(sorted(per_month.items())), unmatched


@router.get("/summary")
async def summary(token: str = Query("")):
    _auth(token)
    await ensure_table()
    _t, _i, cg_idx, plan, stats, per_month, unmatched = await _match()
    return JSONResponse({"ok": True, "cut_groups_column_found": cg_idx is not None,
                         **stats, "log_rows_to_fill": len(plan), "per_month": per_month,
                         "unmatched_sample": unmatched})


@router.get("/apply")
async def apply(token: str = Query(""), confirm: str = Query("")):
    """Write the recovered measurements into empty Cut Groups cells. Needs &confirm=yes."""
    _auth(token)
    if confirm != "yes":
        raise HTTPException(400, "add &confirm=yes")
    from . import quality as Q
    await ensure_table()
    tok, iid, cg_idx, plan, stats, _pm, _u = await _match()
    if cg_idx is None:
        raise HTTPException(500, "Cut Groups column not found")
    sheet, top, left = await graph.table_body_anchor(tok, iid, Q.QUALITY_TABLE)
    col = graph.col_letter(left + cg_idx)
    # write in 250-row blocks of the Cut Groups column (other cells re-written unchanged)
    cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
    written = 0
    for b0 in range(0, len(rows), 250):
        idx = [i for i in plan if b0 <= i < b0 + 250]
        if not idx:
            continue
        block = []
        for i in range(b0, min(b0 + 250, len(rows))):
            cur = rows[i][cg_idx] if cg_idx < len(rows[i]) else ""
            block.append([json.dumps(plan[i]) if i in plan else ("" if cur is None else cur)])
        await graph.update_range(tok, iid, sheet, f"{col}{top + b0}:{col}{top + b0 + len(block) - 1}", block)
        written += len(idx)
    return JSONResponse({"ok": True, "rows_written": written, "column": col, **stats})
