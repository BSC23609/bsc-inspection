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
from fastapi.encoders import jsonable_encoder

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


def _num(t):
    return re.match(r"^-?\d+(\.\d+)?$", t or "") is not None


def parse_pdf(data: bytes) -> dict:
    """Read header + measurement table from an original CTL report. Two layouts exist:
    - Jul-Sep 2026: 'MEASUREMENTS BY CUT LENGTH' with 'Cut Length: N mm' groups and a Sheet No column
    - Mar-Jun 2026: 'Sheet Measurements' (thk, width, length, diag 1, diag 2, line speed, remarks),
      sheet no often blank -> grouped by cut length (length rounded to 100 mm)."""
    from pypdf import PdfReader
    text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)

    def rx(pat):
        m = re.search(pat, text)
        v = m.group(1).strip() if m else ""
        return "" if v in ("-", "—") else v
    out = {
        "batch": rx(r"Batch Number[ \t]+([^\n]*)"),
        "coil": rx(r"Coil Number[ \t]+(\S+)"),
        "date": rx(r"Date of Inspection[ \t]+(\d{4}-\d{2}-\d{2})") or rx(r"\bDate[ \t]+(\d{4}-\d{2}-\d{2})"),
        "time": rx(r"\bTime[ \t]+(\d{1,2}:\d{2})"),
        "machine": rx(r"Machine[ \t]+(CTL[^\n]*)"),
        "groups": [],
    }
    if out["batch"].lower().startswith("make"):
        out["batch"] = ""
    stop = ("processed quantity", "rejection", "quality checklist", "operator", "final measurements",
            "number calculation", "remarks", "sign-off", "photos", "overall")
    i = text.find("MEASUREMENTS BY CUT LENGTH")
    if i >= 0:                                   # newer layout
        groups, cur = [], None
        for raw in text[i:].split("\n")[1:]:
            line = raw.strip(); low = line.lower()
            if not line or any(low.startswith(n) for n in HEADER_NOISE) or low.startswith("submitted"):
                continue
            if low.startswith(stop):
                break
            m = re.match(r"cut length:\s*([\d.]+)", low)
            if m:
                cur = {"cut_length": m.group(1), "sheets": []}; groups.append(cur); continue
            if low.startswith("sheet no"):
                continue
            tok = line.split()
            if cur is not None and tok and re.match(r"^\d+[A-Za-z]?$", tok[0]):
                keys = ("sheet_no", "thickness", "width", "length", "d1", "d2")
                s = {k: (tok[j] if j < len(tok) else "") for j, k in enumerate(keys)}
                s["line_speed"] = ""; s["remarks"] = " ".join(tok[6:])
                cur["sheets"].append(s)
        out["groups"] = [g for g in groups if g["sheets"]]
        return out
    i = text.find("Sheet Measurements")
    if i < 0:
        return out
    sheets = []
    for raw in text[i:].split("\n")[1:]:
        line = raw.strip(); low = line.lower()
        if not line or low.startswith("sheet no") or any(low.startswith(n) for n in HEADER_NOISE) \
                or low.startswith("bharat steel"):
            continue
        if low.startswith(stop):
            break
        tok = line.split()
        n = 0
        while n < len(tok) and _num(tok[n]):
            n += 1
        if n < 5:
            continue
        if n >= 7 and re.match(r"^\d+$", tok[0]):
            sno, vals = tok[0], tok[1:n]
        elif n == 6 and re.match(r"^\d+$", tok[0]) and "." in tok[1] and "." not in tok[0]:
            sno, vals = tok[0], tok[1:n]       # sheet no + 5 values, no line speed
        else:
            sno, vals = "", tok[:n]
        keys = ("thickness", "width", "length", "d1", "d2", "line_speed")
        s = {"sheet_no": sno, **{k: (vals[j] if j < len(vals) else "") for j, k in enumerate(keys)}}
        s["remarks"] = " ".join(tok[n:] + vals[6:])
        sheets.append(s)
    by = {}
    for s in sheets:
        try:
            cl = str(int(round(float(s["length"]) / 100.0) * 100))
        except ValueError:
            cl = ""
        by.setdefault(cl, []).append(s)
    out["groups"] = [{"cut_length": k, "sheets": v} for k, v in by.items()]
    return out


# ------------------------------------------------------------------ 1. scan
@router.get("/scan")
async def scan(token: str = Query(""), skip: int = Query(0), folders: int = Query(3), force: int = Query(0)):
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
                if not force and await db.fetchval("SELECT 1 FROM quality_recover WHERE path=$1 AND error IS NULL", path):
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
    by_file, by_key, by_coil = {}, {}, {}
    for i, r in enumerate(rows):
        fn = _norm(xlsxlog.cell(r, hmap, "File Name"))
        if fn:
            by_file.setdefault(fn, []).append(i)
        k = (_norm(xlsxlog.cell(r, hmap, "Batch Number", "Batch")), xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")))
        by_key.setdefault(k, []).append(i)
        kc = (_norm(xlsxlog.cell(r, hmap, "Coil Number")), k[1])
        by_coil.setdefault(kc, []).append(i)

    def cg_empty(i):
        v = rows[i][cg_idx] if cg_idx is not None and cg_idx < len(rows[i]) else ""
        try:
            return not json.loads(v or "[]")
        except Exception:
            return not str(v or "").strip()

    plan, used, details = {}, set(), []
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
            if not cand and r["coil"]:
                for dd in dates:
                    cand += [i for i in by_coil.get((_norm(r["coil"]), dd), []) if i not in used and i not in cand]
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
        details.append({"log_row": i + 2, "log_coil": xlsxlog.cell(rows[i], hmap, "Coil Number"),
                        "log_date": xlsxlog.date_part(xlsxlog.cell(rows[i], hmap, "Date")),
                        "pdf": r["path"], "pdf_sheets": r["nsheets"]})
    stats["_details"] = details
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


# ---------------------------------------------------------------------------
# Import of the manually rebuilt CTL inspection records (Dec 2026).
# Source: Quality/CTL_Missing_Rows_Import.json on OneDrive — a list of rows keyed by the
# Quality_Log headers (blank cells omitted). Steps:
#   preview  -> which rows are new vs already in the log, and which PDFs already exist
#   apply    -> append the new rows to the QualityLog table (&confirm=yes)
#   pdfs     -> (re)build the PDF of every imported row, paged with skip/limit
IMPORT_JSON = f"{ONEDRIVE_BASE}/Quality/CTL_Missing_Rows_Import.json"


async def _import_rows(tok):
    txt = await graph.read_text(tok, IMPORT_JSON)
    if not txt:
        raise HTTPException(404, f"{IMPORT_JSON} not found")
    return json.loads(txt)


def _imp_key(fn, coil, d):
    return _norm(fn), (_norm(coil), str(d or "")[:10])


@router.get("/import")
async def import_rows(token: str = Query(""), step: str = Query("preview"), confirm: str = Query(""),
                      skip: int = Query(0), limit: int = Query(10)):
    _auth(token)
    from . import quality as Q
    from .. import odsync
    from ..pdfgen import build_quality_pdf
    tok = await graph.get_token()
    data = await _import_rows(tok)
    if step == "pdfs":
        hdr = Q.quality_headers()
        hmap = xlsxlog.header_map(hdr)
        root = f"{ONEDRIVE_BASE}/Quality/PDF"
        done, errs, cleaned = [], [], []
        for i, rec in enumerate(data[skip:skip + limit], start=skip):
            row = [rec.get(h, "") for h in hdr]
            payload = Q._qlog_payload(row, hmap)
            mc = re.sub(r"[^A-Za-z0-9-]", "", re.sub(r"\s+", "", rec.get("Machine No", ""))) or "CTL"
            # File under Mon-YYYY/YYYY-MM-DD/<machine>/ to match the live quality + shearing layout.
            path = f"{root}/{odsync.month_date(rec.get('Date'))}/{mc}/{rec['File Name']}.pdf"
            try:
                pdf = build_quality_pdf(payload, f"M{i + 1}", Q.MP_SPEC)
                await graph.upload_file(tok, path, pdf, "application/pdf")
                done.append(path.split("/PDF/", 1)[1])
                # Remove the stray copy an earlier run left in the bare date folder (no month parent).
                old = f"{root}/{odsync.date_folder(rec.get('Date'))}/{mc}/{rec['File Name']}.pdf"
                try:
                    oid = await graph.get_item_id(tok, old)
                    if oid:
                        await graph.delete_item(tok, oid)
                        cleaned.append(old.split("/PDF/", 1)[1])
                except Exception:
                    pass
            except Exception as e:
                errs.append({"file": rec.get("File Name"), "error": f"{type(e).__name__}: {str(e)[:200]}"})
        nxt = skip + limit
        return JSONResponse({"ok": not errs, "total": len(data), "saved": len(done), "errors": errs,
                             "files": done, "cleaned_old": len(cleaned), "remaining": max(0, len(data) - nxt)})

    if step == "enrichlog":
        # Fill the team's readings into the EXISTING log rows for these coils (they were created
        # from SAP with only partial data). Gaps only — an already-filled cell is never overwritten.
        if confirm != "yes":
            raise HTTPException(400, "add &confirm=yes")
        iid = await graph.get_item_id(tok, Q.QUALITY_XLSX)
        cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
        hmap = xlsxlog.header_map(cols)
        have_fn, have_cd = {}, {}
        for i, r in enumerate(rows):
            fn, cd = _imp_key(xlsxlog.cell(r, hmap, "File Name"), xlsxlog.cell(r, hmap, "Coil Number"),
                              xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")))
            if fn:
                have_fn.setdefault(fn, i)
            have_cd.setdefault(cd, i)
        updated, not_found = [], []
        for rec in data[skip:skip + limit]:
            fn, cd = _imp_key(rec.get("File Name"), rec.get("Coil Number"), rec.get("Date"))
            i = have_fn.get(fn, have_cd.get(cd))
            if i is None:
                not_found.append(rec.get("File Name")); continue
            row = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            row = ["" if v is None else v for v in row]
            filled = 0
            for k, v in rec.items():
                j = hmap.get(k.strip().lower())
                if j is None or v in ("", None):
                    continue
                if row[j] in ("", None):          # fill gaps only; never overwrite existing log data
                    row[j] = v; filled += 1
            if filled:
                await graph.update_table_row(tok, iid, Q.QUALITY_TABLE, i, row)
                updated.append({"file": rec.get("File Name"), "filled": filled})
        nxt = skip + limit
        return JSONResponse({"ok": True, "total": len(data), "updated": len(updated),
                             "not_found": len(not_found), "sample": updated[:15],
                             "remaining": max(0, len(data) - nxt)})

    iid = await graph.get_item_id(tok, Q.QUALITY_XLSX)
    cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
    hmap = xlsxlog.header_map(cols)
    have_fn, have_cd = {}, {}
    for i, r in enumerate(rows):
        fn, cd = _imp_key(xlsxlog.cell(r, hmap, "File Name"), xlsxlog.cell(r, hmap, "Coil Number"),
                          xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")))
        if fn:
            have_fn.setdefault(fn, i)
        have_cd.setdefault(cd, i)
    new, existing = [], []
    for rec in data:
        fn, cd = _imp_key(rec.get("File Name"), rec.get("Coil Number"), rec.get("Date"))
        i = have_fn.get(fn, have_cd.get(cd))
        if i is None:
            new.append(rec)
        else:
            r = rows[i]
            existing.append({"file": rec.get("File Name"), "log_row": i + 2,
                             "log_has_measurements": xlsxlog.cell(r, hmap, "Cut Groups") not in ("", "[]"),
                             "log_first_bit": xlsxlog.cell(r, hmap, "First Bit"),
                             "log_last_bit": xlsxlog.cell(r, hmap, "Last Bit")})
    out = {"ok": True, "import_rows": len(data), "log_rows": len(rows), "new_rows": len(new),
           "already_in_log": len(existing), "existing_sample": existing[:40]}
    if step == "apply":
        if confirm != "yes":
            raise HTTPException(400, "add &confirm=yes")
        width = len(cols)
        vals = []
        for rec in new:
            row = [""] * width
            for k, v in rec.items():
                j = hmap.get(k.strip().lower())
                if j is not None:
                    row[j] = v
            vals.append(row)
        await graph.add_table_rows(tok, iid, Q.QUALITY_TABLE, vals)
        out["appended"] = len(vals)
    return JSONResponse(out)


# ---------------------------------------------------------------------------
# One-off tidy-up (Dec 2026): earlier recovery runs filed CTL report PDFs directly in
# Quality/PDF/<YYYY-MM-DD>/<machine>/ (bare date folder, no month parent). Relocate each
# into Quality/PDF/<Mon-YYYY>/<YYYY-MM-DD>/<machine>/ to match the live layout.
#   preview  -> count the bare date folders and the files in them
#   move     -> move the files (paged by skip/limit); a name clash in the destination is
#               left in place and reported, never overwritten
#   cleanup  -> delete the bare date folders (and machine sub-folders) left empty
@router.get("/relocate-ctl")
async def relocate_ctl(token: str = Query(""), step: str = Query("preview"),
                       skip: int = Query(0), limit: int = Query(8)):
    _auth(token)
    from .. import odsync
    tok = await graph.get_token()
    root = f"{ONEDRIVE_BASE}/Quality/PDF"
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    kids = await graph.list_children(tok, root)
    date_dirs = sorted([k for k in kids if k["is_folder"] and date_re.match(k["name"])],
                       key=lambda k: k["name"])

    if step == "cleanup":
        removed = []
        for d in date_dirs:
            empty = True
            for mc in await graph.list_children_by_id(tok, d["id"]):
                if mc["is_folder"]:
                    if await graph.list_children_by_id(tok, mc["id"]):
                        empty = False
                    else:
                        await graph.delete_item(tok, mc["id"])
                else:
                    empty = False
            if empty:
                await graph.delete_item(tok, d["id"]); removed.append(d["name"])
        return JSONResponse({"ok": True, "removed_empty_date_folders": len(removed), "removed": removed})

    page = date_dirs[skip:skip + limit]
    moved, skipped, errs, detail = 0, [], [], []
    for d in page:
        dname = d["name"]
        month = odsync.month_folder(dname)
        dmoved = 0
        for mc in await graph.list_children_by_id(tok, d["id"]):
            if not mc["is_folder"]:
                continue
            existing, dest_id = set(), None
            if step == "move":
                await graph.create_folder(tok, f"{root}/{month}", dname)
                await graph.create_folder(tok, f"{root}/{month}/{dname}", mc["name"])
                dest_id = await graph.get_item_id(tok, f"{root}/{month}/{dname}/{mc['name']}")
                existing = {c["name"] for c in (await graph.list_children_by_id(tok, dest_id) if dest_id else [])}
            for f in await graph.list_children_by_id(tok, mc["id"]):
                if f["is_folder"]:
                    continue
                if step == "move":
                    if f["name"] in existing or not dest_id:
                        skipped.append(f"{dname}/{mc['name']}/{f['name']}"); continue
                    if await graph.move_item(tok, f["id"], dest_id):
                        moved += 1; dmoved += 1
                    else:
                        errs.append(f"{dname}/{mc['name']}/{f['name']}")
                else:
                    moved += 1; dmoved += 1
        detail.append({"date": dname, "to": month, "files": dmoved})
    return JSONResponse({"ok": not errs, "date_folders_total": len(date_dirs),
                         "processed": len(page), "moved": moved,
                         "skipped_dupe": len(skipped), "skipped_sample": skipped[:25],
                         "errors": errs[:25], "detail": detail,
                         "remaining": max(0, len(date_dirs) - (skip + limit))})


# ---------------------------------------------------------------------------
# Coil-number corrections (Dec 2026): log rows saved under a mistyped coil number.
# Each entry: (date, coil number as typed in the log, SAP coil number to use).
COIL_FIXES = [
    ("2026-03-21", "BSC", "D100888202"),
    ("2026-03-28", "NE119612", "NE119611"),
    ("2026-03-30", "Ne0931689", "NE093169"),
    ("2026-04-10", "D202286205", "D200286204"),
    ("2026-05-02", "26547114", "26547113"),
    ("2026-07-04", "NF093283", "NE093283"),
    ("2026-07-23", "D103169204", "D103164204"),
    ("2026-07-29", "NF016701", "NF016707"),
    ("2026-12-01", "C26419204", "C264190204"),
    ("2026-12-03", "2206048201", "D206048201"),
    ("2026-12-07", "26368324", "26368334"),
    ("2026-12-23", "NF088559", "NF088959"),
]
# batch numbers that carry the same typo
BATCH_FIXES = {"D202286204": "D200286204"}


@router.get("/fixcoil")
async def fix_coil(token: str = Query(""), step: str = Query("preview")):
    _auth(token)
    from . import quality as Q
    from .. import odsync
    from ..pdfgen import build_quality_pdf
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, Q.QUALITY_XLSX)
    cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
    hmap = xlsxlog.header_map(cols)
    ci, bi, fi = hmap["coil number"], hmap["batch number"], hmap["file name"]
    out = []
    for d, old, new in COIL_FIXES:
        hits = [i for i, r in enumerate(rows)
                if xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")) == d
                and _norm(xlsxlog.cell_at(r, ci)) == _norm(old)]
        dbrows = await db.fetch(
            "SELECT id, coil_number, batch_number, machine_name, log_date, payload FROM quality_inspection "
            "WHERE log_date=$1 AND lower(coil_number)=lower($2)", datetime.strptime(d, "%Y-%m-%d").date(), old)
        rec = {"date": d, "old": old, "new": new, "log_rows": [i + 2 for i in hits],
               "db_ids": [r["id"] for r in dbrows]}
        if step == "apply":
            done = []
            for i in hits:
                r = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
                r = ["" if v is None else v for v in r]
                old_fn = str(r[fi] or "")
                r[ci] = new
                b = str(r[bi] or "")
                if _norm(b) == _norm(old) or b in BATCH_FIXES:
                    r[bi] = BATCH_FIXES.get(b, new)
                new_fn = f"{new}_({d[8:10]}-{d[5:7]}-{d[0:4]})_CTL_Inspection"
                r[fi] = new_fn
                await graph.update_table_row(tok, iid, Q.QUALITY_TABLE, i, r)
                if dbrows:      # app-entered inspection: its PDF is the DB one, rebuilt below
                    done.append({"log_row": i + 2, "log_updated": True}); continue
                mc = re.sub(r"[^A-Za-z0-9-]", "", re.sub(r"\s+", "", xlsxlog.cell(r, hmap, "Machine No"))) or "CTL"
                base = f"{ONEDRIVE_BASE}/Quality/PDF/{odsync.date_folder(d)}/{mc}"
                payload = Q._qlog_payload(r, hmap)
                pdf = build_quality_pdf(payload, f"L{i + 2}", Q.MP_SPEC)
                await graph.upload_file(tok, f"{base}/{new_fn}.pdf", pdf, "application/pdf")
                removed = False
                if old_fn and _norm(old_fn) != _norm(new_fn):
                    oid = await graph.get_item_id(tok, f"{base}/{old_fn.removesuffix('.pdf')}.pdf")
                    if oid:
                        removed = await graph.delete_item(tok, oid)   # goes to the OneDrive recycle bin
                done.append({"log_row": i + 2, "pdf": f"{odsync.date_folder(d)}/{mc}/{new_fn}.pdf",
                             "old_pdf_removed": removed})
            for r in dbrows:
                p = r["payload"]
                p = json.loads(p) if isinstance(p, str) else dict(p or {})
                p["coil_number"] = new
                nb = r["batch_number"]
                if _norm(nb) == _norm(old) or nb in BATCH_FIXES:
                    nb = BATCH_FIXES.get(nb, new); p["batch_number"] = nb
                await db.execute("UPDATE quality_inspection SET coil_number=$1, batch_number=$2, payload=$3, "
                                 "updated_at=now() WHERE id=$4", new, nb, json.dumps(p), r["id"])
                s = {"coil_number": new, "batch_number": nb, "machine_name": r["machine_name"],
                     "log_date": r["log_date"]}
                path = await Q._save_quality_pdf(p, r["id"], s, tok, strict=True)
                mcd = re.sub(r"[^A-Za-z0-9-]", "", re.sub(r"\s+", "", str(r["machine_name"] or ""))) or "CTL"
                oldp = (f"{ONEDRIVE_BASE}/Quality/PDF/{odsync.month_date(r['log_date'])}/{mcd}/"
                        f"{Q._safe(old)}_({r['log_date']:%d-%m-%Y})_CTL_Inspection_{r['id']}.pdf")
                removed = False
                if oldp != path:
                    oid = await graph.get_item_id(tok, oldp)
                    if oid:
                        removed = await graph.delete_item(tok, oid)
                done.append({"db_id": r["id"], "pdf": path, "old_pdf_removed": removed})
            rec["done"] = done
        out.append(rec)
    return JSONResponse({"ok": True, "step": step, "fixes": out})


# ---------------------------------------------------------------------------
# Link original inspection PDFs (with readings) to log rows that have no readings.
# (log coil, log date, original report: file name in quality_recover, or a full OneDrive path)
ORIGINALS = [
    ("A273951", "2026-03-23", "JW_007731_(23-03-2026)_CTL_Inspection.pdf"),
    ("D201581106", "2026-04-28", "JW_007934_(03-04-2026)_CTL_Inspection.pdf"),
    ("D104796105", "2026-09-11", "D104796105_(29-09-2026)_CTL_Inspection.pdf"),
    ("NH0913", "2026-09-16", "S37770_(16-09-2026)_CTL_Inspection.pdf"),
    ("A275612", "2026-09-17", "A275612_(17-09-2026)_CTL_Inspection.pdf"),
    ("D204150201", "2026-09-18", "D204150201_(18-09-2026)_CTL_Inspection.pdf"),
    ("D104398103", "2026-09-18", "104398103_(23-09-2026)_CTL_Inspection.pdf"),
    ("D204614202", "2026-09-18", "204614202_(26-09-2026)_CTL_Inspection.pdf"),
    ("561332016940", "2026-09-19", "56317796_(21-09-2026)_CTL_Inspection.pdf"),
    ("D103842207", "2026-09-23", "D103842207_(24-09-2026)_CTL_Inspection.pdf"),
    ("D104007109", "2026-09-23", "D104007109_(24-09-2026)_CTL_Inspection.pdf"),
    ("D103844201", "2026-09-24", "D103844201_(24-09-2026)_CTL_Inspection.pdf"),
    ("NG9535", "2026-09-24", "NG9535_(24-09-2026)_CTL_Inspection.pdf"),
    ("NF054688", "2026-09-24", "NF054688_(25-09-2026)_CTL_Inspection.pdf"),
    ("561332016921", "2026-09-25", "_561330216921_(25-09-2026)_CTL_Inspection.pdf"),
    ("NF051831", "2026-09-29", "NF051831_(30-09-2026)_CTL_Inspection.pdf"),
    ("NF036888", "2026-09-30", "NF036888_(30-09-2026)_CTL_Inspection.pdf"),
    ("NH1780", "2026-09-30", "NH1780_(30-09-2026)_CTL_Inspection.pdf"),
    ("A275839", "2026-10-01", f"{ONEDRIVE_BASE}/Quality/PDF/Oct-2026/2026-10-05/CTL-1/A275839_(05-10-2026)_CTL_Inspection.pdf"),
    ("NF051833", "2026-10-01", f"{ONEDRIVE_BASE}/Quality/PDF/Oct-2026/2026-10-03/CTL-1/NF051833_(03-10-2026)_CTL_Inspection.pdf"),
]


@router.get("/link-originals")
async def link_originals(token: str = Query(""), step: str = Query("preview")):
    _auth(token)
    from . import quality as Q
    from .. import odsync
    from ..pdfgen import build_quality_pdf
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, Q.QUALITY_XLSX)
    cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
    hmap = xlsxlog.header_map(cols)
    ci, cgi, ri, smi = hmap["coil number"], hmap["cut groups"], hmap["remarks"], hmap.get("sheets measured")
    out = []
    for coil, d, src in ORIGINALS:
        hits = [i for i, r in enumerate(rows) if _norm(xlsxlog.cell_at(r, ci)) == _norm(coil)
                and xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")) == d]
        groups, orig_name, err = [], src.rsplit("/", 1)[-1], ""
        if "/" in src:
            iid2 = await graph.get_item_id(tok, src)
            data = await graph.download_item(tok, iid2) if iid2 else None
            if data:
                groups = parse_pdf(data)["groups"]
            else:
                err = "original not found"
        else:
            rec = await db.fetchrow("SELECT groups FROM quality_recover WHERE file_name=$1 "
                                    "ORDER BY nsheets DESC NULLS LAST LIMIT 1", src)
            if rec:
                groups = rec["groups"] if isinstance(rec["groups"], list) else json.loads(rec["groups"] or "[]")
            else:
                err = "original not in scan"
        n = sum(len(g.get("sheets") or []) for g in groups)
        item = {"coil": coil, "date": d, "original": orig_name, "readings": n,
                "log_rows": [i + 2 for i in hits], "error": err}
        if step == "apply" and len(hits) == 1 and n:
            i = hits[0]
            r = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            r = ["" if v is None else v for v in r]
            rebuilt = "rebuilt from SAP" in str(r[ri])
            r[cgi] = json.dumps(groups)
            if smi is not None:
                r[smi] = str(n)
            if rebuilt:
                rest = str(r[ri]).split(".", 1)[1].strip() if "." in str(r[ri]) else ""
                r[ri] = f"Readings from original inspection report {orig_name}. {rest}".strip()
            await graph.update_table_row(tok, iid, Q.QUALITY_TABLE, i, r)
            mc = re.sub(r"[^A-Za-z0-9-]", "", re.sub(r"\s+", "", xlsxlog.cell(r, hmap, "Machine No"))) or "CTL"
            gen = f"{ONEDRIVE_BASE}/Quality/PDF/{odsync.date_folder(d)}/{mc}/{xlsxlog.cell(r, hmap, 'File Name')}.pdf"
            if rebuilt:
                # the original report stays as the coil's report; remove today's SAP-only copy
                gid = await graph.get_item_id(tok, gen)
                item["done"] = ("SAP-only copy removed" if gid and await graph.delete_item(tok, gid)
                                else "no SAP-only copy found")
            else:
                pdf = build_quality_pdf(Q._qlog_payload(r, hmap), f"L{i + 2}", Q.MP_SPEC)
                await graph.upload_file(tok, gen, pdf, "application/pdf")
                item["done"] = "log report rebuilt with readings"
        out.append(item)
    return JSONResponse({"ok": True, "step": step, "items": out})


# ---------------------------------------------------------------------------
# Read-only search: look for any CTL report (file name or PDF text) for given coils
# within a few days of their CTL date, across the month folders (Mon-YYYY/<date>/<machine>).
FIND_COILS = [
    ("2026-03-16", ["NE119612"]), ("2026-04-28", ["CME92440", "JW007914", "V67947"]),
    ("2026-06-25", ["D103122201", "103122201", "JW009021"]), ("2026-07-25", ["D300034204", "300034204", "JW009572"]),
    ("2026-09-03", ["NH0912"]), ("2026-10-01", ["A275839", "JW011047"]),
    ("2026-10-13", ["D205006205", "205006205", "JW011083"]), ("2026-10-28", ["26350735"]),
    ("2026-12-19", ["NF077106", "2619414", "JW011904"]), ("2026-12-22", ["2601030000", "JW004679"]),
    ("2026-12-22", ["26368184", "JW011948"]), ("2026-12-23", ["NF077795", "2619678", "JW011911"]),
]


@router.get("/find")
async def find_reports(token: str = Query(""), days: int = Query(7), i: int = Query(-1)):
    _auth(token)
    from datetime import date as _d, timedelta as _td
    from pypdf import PdfReader
    tok = await graph.get_token()
    root = f"{ONEDRIVE_BASE}/Quality/PDF"
    out = []
    for d0, toks in (FIND_COILS if i < 0 else FIND_COILS[i:i + 1]):
        base = _d.fromisoformat(d0)
        hits, checked = [], 0
        for k in range(-1, days + 1):
            dd = base + _td(days=k)
            for folder in (f"{root}/{dd:%b-%Y}/{dd:%Y-%m-%d}", f"{root}/{dd:%Y-%m-%d}"):
                try:
                    files = await graph.list_files_deep(tok, folder, 1)
                except Exception:
                    continue
                for f in files:
                    if not f["name"].lower().endswith(".pdf"):
                        continue
                    checked += 1
                    nm = _norm(f["name"])
                    if any(_norm(t) in nm for t in toks):
                        hits.append({"file": f"{f['parent_path']}/{f['name']}", "by": "name"}); continue
                    try:
                        data = await graph.download_item(tok, f["id"])
                        text = _norm(" ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages[:1]))
                    except Exception:
                        continue
                    if any(_norm(t) in text for t in toks):
                        hits.append({"file": f"{f['parent_path']}/{f['name']}", "by": "content"})
        out.append({"coil": toks[0], "ctl_date": d0, "pdfs_checked": checked, "found": hits})
    return JSONResponse({"ok": True, "days_after": days, "results": out})


# ---------------------------------------------------------------------------
# Read-only: CTL log rows without measurement readings, and whether readings exist
# for the same coil in the Neon table (quality_inspection) or in a scanned original PDF.
@router.get("/noread")
async def no_readings(token: str = Query(""), window: int = Query(5)):
    _auth(token)
    from . import quality as Q
    from datetime import date as _d, timedelta as _td
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, Q.QUALITY_XLSX)
    cols, rows = await graph.read_table(tok, iid, Q.QUALITY_TABLE)
    hmap = xlsxlog.header_map(cols)
    sheet_idx = [i for c, i in hmap.items() if re.fullmatch(r"sheet \d+ (thickness|length)", c)]
    cg = hmap.get("cut groups")

    def has_read(r):
        v = r[cg] if cg is not None and cg < len(r) else ""
        try:
            if json.loads(v or "[]"):
                return True
        except Exception:
            if str(v or "").strip():
                return True
        return any(i < len(r) and str(r[i] or "").strip() for i in sheet_idx)

    def toks(*vals):
        t = set()
        for v in vals:
            for p in re.split(r"[/\s]+", str(v or "")):
                n = _norm(p)
                if len(n) >= 5:
                    t.add(n); t.add(n.lstrip("0"))
                    m = re.fullmatch(r"[A-Z](\d{6,})", n)
                    if m:
                        t.add(m.group(1))
        return t - {""}

    # Neon records with readings, indexed by token
    dbi = {}
    for r in await db.fetch("SELECT id, coil_number, batch_number, log_date, payload FROM quality_inspection"):
        p = r["payload"]
        p = json.loads(p) if isinstance(p, str) else (p or {})
        n = sum(len(g.get("sheets") or []) for g in (p.get("cut_groups") or []) if isinstance(g, dict))
        n = n or len([s for s in (p.get("sheet_measurements") or []) if isinstance(s, dict) and any(s.values())])
        for t in toks(r["coil_number"], r["batch_number"]):
            dbi.setdefault(t, []).append({"id": r["id"], "date": str(r["log_date"] or ""), "readings": n})
    # scanned original PDFs with readings
    rci = {}
    for r in await db.fetch("SELECT path, batch, coil, insp_date, folder_date, nsheets FROM quality_recover "
                            "WHERE nsheets > 0"):
        stem = r["path"].rsplit("/", 1)[-1].split("_(")[0]
        for t in toks(r["batch"], r["coil"], stem):
            rci.setdefault(t, []).append({"file": r["path"].rsplit("/", 1)[-1],
                                          "date": r["insp_date"] or r["folder_date"] or "", "readings": r["nsheets"]})

    def near(lst, d):
        out = []
        for x in lst:
            try:
                if abs((_d.fromisoformat(str(x["date"])[:10]) - _d.fromisoformat(d)).days) <= window:
                    out.append(x)
            except ValueError:
                pass
        return out

    items, stats = [], {"log_rows": 0, "without_readings": 0, "neon_has_readings": 0,
                        "neon_record_no_readings": 0, "original_pdf_has_readings": 0, "nothing_found": 0}
    for i, r in enumerate(rows):
        coil, batch = xlsxlog.cell(r, hmap, "Coil Number"), xlsxlog.cell(r, hmap, "Batch Number", "Batch")
        if not (coil or batch) or "TEST" in f"{coil}{batch}{xlsxlog.cell(r, hmap, 'Customer Name')}".upper():
            continue
        stats["log_rows"] += 1
        if has_read(r):
            continue
        stats["without_readings"] += 1
        d = xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date"))
        tk = toks(coil, batch)
        dbh = near([x for t in tk for x in dbi.get(t, [])], d)
        dbh = list({x["id"]: x for x in dbh}.values())
        rch = near([x for t in tk for x in rci.get(t, [])], d)
        rch = list({x["file"]: x for x in rch}.values())
        if any(x["readings"] for x in dbh):
            stats["neon_has_readings"] += 1; where = "neon"
        elif rch:
            stats["original_pdf_has_readings"] += 1; where = "original_pdf"
        elif dbh:
            stats["neon_record_no_readings"] += 1; where = "neon_no_readings"
        else:
            stats["nothing_found"] += 1; where = "none"
        items.append({"log_row": i + 2, "coil": coil, "batch": batch, "date": d,
                      "machine": xlsxlog.cell(r, hmap, "Machine No"), "found": where,
                      "neon": dbh[:3], "original": rch[:3]})
    return JSONResponse({"ok": True, **stats, "items": items})


# ---------------------------------------------------------------------------
# Shearing coil-number corrections (Dec 2026): app records saved under a mistyped coil.
SHEAR_FIXES = [(7, "N14135", "NI4135"), (109, "16010630", "C6010630")]


@router.get("/shearfix")
async def shear_fix(token: str = Query(""), step: str = Query("preview")):
    _auth(token)
    from . import shearing as S
    from .. import odsync
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, S.SHEAR_XLSX)
    cols, rows = await graph.read_table(tok, iid, S.SHEAR_TABLE)
    hmap = xlsxlog.header_map(cols)
    fcol, bcol = hmap["file"], hmap["batch"]
    out = []
    for rid, old, new in SHEAR_FIXES:
        r = await db.fetchrow("SELECT id, batch_number, log_date, file_name, payload FROM shearing_inspection WHERE id=$1", rid)
        rec = {"id": rid, "old": old, "new": new}
        if not r or _norm(r["batch_number"]) != _norm(old):
            rec["skip"] = f"record batch is {r and r['batch_number']!r}"; out.append(rec); continue
        old_fn = r["file_name"] or ""
        hits = [i for i, x in enumerate(rows) if str(xlsxlog.cell_at(x, fcol) or "") == old_fn
                or (_norm(xlsxlog.cell_at(x, bcol)) == _norm(old)
                    and xlsxlog.date_part(xlsxlog.cell(x, hmap, "Date")) == str(r["log_date"]))]
        log_files = [str(xlsxlog.cell_at(rows[i], fcol) or "") for i in hits]
        rec.update({"log_date": str(r["log_date"]), "old_file": old_fn, "log_rows": [i + 2 for i in hits], "log_files": log_files})
        if step == "apply":
            p = r["payload"]; p = json.loads(p) if isinstance(p, str) else dict(p or {})
            p["batch_number"] = new
            await db.execute("UPDATE shearing_inspection SET batch_number=$1, payload=$2 WHERE id=$3",
                             new, json.dumps(p), rid)
            res = await S.od_sync(rid, excel=False, pdf=True)
            nr = await db.fetchrow("SELECT file_name FROM shearing_inspection WHERE id=$1", rid)
            new_fn = nr["file_name"]
            for i in hits:
                vals = await graph.get_table_row(tok, iid, S.SHEAR_TABLE, i)
                vals = vals + [""] * (len(cols) - len(vals))
                vals[fcol] = new_fn; vals[bcol] = new
                await graph.update_table_row(tok, iid, S.SHEAR_TABLE, i, vals)
            removed = False
            dfold = odsync.month_date(r["log_date"])
            for ofn in {old_fn, *log_files} - {"", new_fn}:
                oid = await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Shearing/PDF/{dfold}/{ofn}.pdf")
                if oid:
                    removed = (await graph.delete_item(tok, oid)) or removed
            rec.update({"new_file": new_fn, "old_pdf_removed": removed, "sync": res})
        out.append(rec)
    return JSONResponse(jsonable_encoder({"ok": True, "step": step, "fixes": out}))


# ---------------------------------------------------------------------------
# Shearing backfill (Dec 2026): team-entered readings for shearing runs with no report
# (new rows) and for PENDING log rows that had no readings (updated in place).
SHEAR_IMPORT_JSON = f"{ONEDRIVE_BASE}/Quality/Shearing_Import.json"


@router.get("/shear-import")
async def shear_import(token: str = Query(""), step: str = Query("preview"),
                       skip: int = Query(0), limit: int = Query(12)):
    _auth(token)
    from . import shearing as S
    from .. import odsync
    from ..pdfgen import build_shearing_pdf
    tok = await graph.get_token()
    txt = await graph.read_text(tok, SHEAR_IMPORT_JSON)
    if not txt:
        raise HTTPException(404, "Shearing_Import.json not found")
    data = json.loads(txt)
    iid = await graph.get_item_id(tok, S.SHEAR_XLSX)
    cols, rows = await graph.read_table(tok, iid, S.SHEAR_TABLE)
    hmap = xlsxlog.header_map(cols)
    fcol, bcol = hmap["file"], hmap["batch"]
    sheet_cols = [hmap[k] for k in hmap if k.startswith("sheet ") and ("width" in k or "diag" in k)]

    def has_read(r):
        return any(str(xlsxlog.cell_at(r, j) or "").strip() for j in sheet_cols)

    def find(rec):
        fns = {str(xlsxlog.cell_at(r, fcol) or ""): i for i, r in enumerate(rows)}
        if rec["File"] in fns:
            return fns[rec["File"]], "exists"
        if rec.get("_match") and rec["_match"] in fns:
            return fns[rec["_match"]], "pending"
        for i, r in enumerate(rows):
            if (_norm(xlsxlog.cell_at(r, bcol)) == _norm(rec["Batch"])
                    and xlsxlog.date_part(xlsxlog.cell(r, hmap, "Date")) == rec["Date"][:10]
                    and not has_read(r)):
                return i, "pending"
        return None, "new"

    if step == "pdfs":
        root = f"{ONEDRIVE_BASE}/Shearing/PDF"
        done, errs = [], []
        for rec in data[skip:skip + limit]:
            i, how = find(rec)
            if i is None or how != "exists":
                errs.append({"file": rec["File"], "error": f"log row not imported yet ({how})"}); continue
            r = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            payload = S._slog_payload(r, hmap)
            path = f"{root}/{odsync.month_date(rec['Date'])}/{rec['File']}.pdf"
            try:
                await graph.upload_file(tok, path, build_shearing_pdf(payload, f"L{i + 2}", S.MP_SPEC), "application/pdf")
                done.append(path.split("/PDF/", 1)[1])
            except Exception as e:
                errs.append({"file": rec["File"], "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return JSONResponse({"ok": not errs, "total": len(data), "saved": len(done), "files": done,
                             "errors": errs, "remaining": max(0, len(data) - skip - limit)})

    if step == "setqc":
        # QC inspector by inspection date: Vignesh up to 30-06-2026, Surya from 01-07-2026.
        qc_col = hmap["qc name"]
        res = []
        for rec in data:
            i, how = find(rec)
            if i is None or how != "exists":
                res.append({"file": rec["File"], "result": f"not found ({how})"}); continue
            name = "Vignesh" if rec["Date"][:10] <= "2026-06-30" else "Surya"
            row = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            row = ["" if v is None else v for v in row]
            row[qc_col] = name
            await graph.update_table_row(tok, iid, S.SHEAR_TABLE, i, row)
            res.append({"file": rec["File"], "qc": name})
        return JSONResponse({"ok": True, "step": "setqc", "rows": res})

    plan = []
    for rec in data:
        i, how = find(rec)
        plan.append({"file": rec["File"], "action": how, "log_row": (i + 2) if i is not None else None})
    if step == "apply":
        res = []
        for rec, p in zip(data, plan):
            vals = {k.strip().lower(): v for k, v in rec.items() if not k.startswith("_")}
            if p["action"] == "exists":
                res.append({**p, "result": "skipped (already imported)"}); continue
            if p["action"] == "pending":
                i = p["log_row"] - 2
                row = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
                row = ["" if v is None else v for v in row]
                for k, j in hmap.items():          # replace the whole row with the team's sheet
                    row[j] = vals.get(k, "")
                await graph.update_table_row(tok, iid, S.SHEAR_TABLE, i, row)
                res.append({**p, "result": "updated"})
            else:
                row = [vals.get(str(c).strip().lower(), "") for c in cols]
                await graph.add_table_row(tok, iid, S.SHEAR_TABLE, row)
                res.append({**p, "result": "added"})
        return JSONResponse({"ok": True, "step": "apply", "rows": res})
    from collections import Counter
    return JSONResponse({"ok": True, "step": "preview", "total": len(data), "log_rows": len(rows),
                         "actions": dict(Counter(p["action"] for p in plan)), "plan": plan})


# ---------------------------------------------------------------------------
# Shearing corrections (30-Dec-2026): the team's corrected sheet for 36 shearing runs.
# Only the listed cells are overwritten in the log; every report PDF is rebuilt (replace).
SHEAR_CORR_JSON = f"{ONEDRIVE_BASE}/Quality/Shearing_Corrections.json"


@router.get("/shear-correct")
async def shear_correct(token: str = Query(""), step: str = Query("preview"),
                        skip: int = Query(0), limit: int = Query(6)):
    _auth(token)
    from . import shearing as S
    from .. import odsync
    from ..pdfgen import build_shearing_pdf
    tok = await graph.get_token()
    txt = await graph.read_text(tok, SHEAR_CORR_JSON)
    if not txt:
        raise HTTPException(404, "Shearing_Corrections.json not found")
    data = json.loads(txt)
    iid = await graph.get_item_id(tok, S.SHEAR_XLSX)
    cols, rows = await graph.read_table(tok, iid, S.SHEAR_TABLE)
    hmap = xlsxlog.header_map(cols)
    fcol, bcol = hmap["file"], hmap["batch"]
    idx = {str(xlsxlog.cell_at(r, fcol) or "").strip(): i for i, r in enumerate(rows)}
    neon = {}
    try:
        for r in await db.fetch("SELECT id, batch_number, log_date, file_name FROM shearing_inspection"):
            neon.setdefault((_norm(r["batch_number"]), str(r["log_date"])[:10]), []).append(
                {"id": r["id"], "file": r["file_name"]})
    except Exception:
        pass

    def full(i):
        r = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
        return ["" if v is None else v for v in r]

    if step == "pdfs":
        root = f"{ONEDRIVE_BASE}/Shearing/PDF"
        done, errs = [], []
        for rec in data[skip:skip + limit]:
            i = idx.get(rec["File"])
            if i is None:
                errs.append({"file": rec["File"], "error": "log row not found"}); continue
            path = f"{root}/{odsync.month_date(rec['Date'])}/{rec['File']}.pdf"
            try:
                pdf = build_shearing_pdf(S._slog_payload(full(i), hmap), f"L{i + 2}", S.MP_SPEC)
                await graph.upload_file(tok, path, pdf, "application/pdf")
                done.append(path.split("/PDF/", 1)[1])
            except Exception as e:
                errs.append({"file": rec["File"], "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return JSONResponse({"ok": not errs, "total": len(data), "saved": len(done), "files": done,
                             "errors": errs, "remaining": max(0, len(data) - skip - limit)})

    plan = []
    for rec in data:
        i = idx.get(rec["File"])
        nk = (_norm(xlsxlog.cell_at(rows[i], bcol)), rec["Date"][:10]) if i is not None else None
        item = {"file": rec["File"], "log_row": (i + 2) if i is not None else None,
                "neon": neon.get(nk, []) if nk else [], "changes": {}}
        if i is not None:
            r = full(i)
            for k, v in rec.get("set", {}).items():
                j = hmap.get(k.strip().lower())
                item["changes"][k] = "UNKNOWN COLUMN" if j is None else [r[j], v]
        plan.append(item)
    if step == "apply":
        res = []
        for rec, p in zip(data, plan):
            if p["log_row"] is None or not rec.get("set"):
                res.append({"file": p["file"], "result": "no change" if p["log_row"] else "NOT FOUND"}); continue
            i = p["log_row"] - 2
            r = full(i)
            for k, v in rec["set"].items():
                r[hmap[k.strip().lower()]] = v
            await graph.update_table_row(tok, iid, S.SHEAR_TABLE, i, r)
            res.append({"file": p["file"], "result": f"updated {len(rec['set'])} cells"})
        return JSONResponse({"ok": True, "step": "apply", "rows": res})
    return JSONResponse({"ok": True, "step": "preview", "total": len(data),
                         "not_found": [p["file"] for p in plan if p["log_row"] is None],
                         "with_neon": [p for p in plan if p["neon"]],
                         "changed": [p for p in plan if p["changes"]]})


# ---------------------------------------------------------------------------
# Inward backfill (Dec 2026): team-entered inward readings for SAP coil receipts that
# had no inward report. Rows are appended to Inward_Log.xlsx and a PDF built for each.
INWARD_IMPORT_JSON = f"{ONEDRIVE_BASE}/Quality/Inward_Import.json"


@router.get("/inward-import")
async def inward_import(token: str = Query(""), step: str = Query("preview"),
                        skip: int = Query(0), limit: int = Query(20)):
    _auth(token)
    from . import coil as K
    from .. import odsync
    from ..pdfgen import build_coil_pdf
    tok = await graph.get_token()
    txt = await graph.read_text(tok, INWARD_IMPORT_JSON)
    if not txt:
        raise HTTPException(404, "Inward_Import.json not found")
    data = json.loads(txt)
    iid = await graph.get_item_id(tok, K.INWARD_XLSX)
    cols, rows = await graph.read_table(tok, iid, K.INWARD_TABLE)
    hmap = xlsxlog.header_map(cols)
    rcol = hmap["ref"]
    refs = {str(xlsxlog.cell_at(r, rcol) or ""): i for i, r in enumerate(rows)}

    if step == "pdfs":
        done, errs = [], []
        for rec in data[skip:skip + limit]:
            i = refs.get(rec["Ref"])
            if i is None:
                errs.append({"ref": rec["Ref"], "error": "not in log yet"}); continue
            r = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            pr = K._inward_record(r, hmap)
            pr.setdefault("id", "")
            path = f"{ONEDRIVE_BASE}/Inward/PDF/{odsync.month_date(pr.get('log_date'))}/{rec['Ref']}.pdf"
            try:
                await graph.upload_file(tok, path, build_coil_pdf(pr), "application/pdf")
                done.append(path.split("/PDF/", 1)[1])
            except Exception as e:
                errs.append({"ref": rec["Ref"], "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return JSONResponse({"ok": not errs, "total": len(data), "saved": len(done), "files": done[:5],
                             "errors": errs, "remaining": max(0, len(data) - skip - limit)})

    new = [rec for rec in data if rec["Ref"] not in refs]
    if step == "apply":
        payload = []
        for rec in new:
            vals = {k.strip().lower(): v for k, v in rec.items()}
            payload.append([vals.get(str(c).strip().lower(), "") for c in cols])
        added = 0
        for k in range(0, len(payload), 25):
            await graph.add_table_rows(tok, iid, K.INWARD_TABLE, payload[k:k + 25])
            added += len(payload[k:k + 25])
        return JSONResponse({"ok": True, "step": "apply", "added": added,
                             "skipped_existing": len(data) - len(new)})
    return JSONResponse({"ok": True, "step": "preview", "total": len(data), "log_rows": len(rows),
                         "new": len(new), "already_in_log": len(data) - len(new),
                         "existing_refs": [r["Ref"] for r in data if r["Ref"] in refs][:20],
                         "columns": cols})


# ---------------------------------------------------------------------------
# Inward coil-number corrections (Dec 2026): reports saved under a mistyped coil number.
# (app record id or None for log-only rows, inspection date, coil as typed, SAP coil number)
INWARD_TYPO_FIXES = [
    (None, "2026-03-26", "NE12719", "NE127194"),
    (None, "2026-03-26", "NE1227091", "NE127091"),
    (None, "2026-03-27", "NE128432", "NE128492"),
    (None, "2026-04-01", "NE129377", "NE129577"),
    (None, "2026-04-16", "Ne13591", "NE135981"),
    (None, "2026-04-16", "NE1355956", "NE135956"),
    (None, "2026-04-18", "26028257", "26028259"),
    (None, "2026-06-03", "NF016993", "NF015993"),
    (None, "2026-06-20", "CRF23490", "CRE23490"),
    (None, "2026-06-25", "NF0903", "NH0903"),
    (None, "2026-06-25", "NF0908", "NH0908"),
    (None, "2026-07-15", "26560283", "26569283"),
    (None, "2026-08-08", "56133016703", "561332016703"),
    (None, "2026-08-17", "N12818", "NI2818"),
    (None, "2026-08-17", "N12820", "NI2820"),
    (None, "2026-08-21", "NF04749", "NF047492"),
    (None, "2026-09-01", "561352016352", "561332016352"),
    (None, "2026-09-02", "56133016669", "561332016669"),
    (None, "2026-09-02", "5613320169140", "561332016940"),
    (38, "2026-10-22", "26356734", "26350734"),
    (55, "2026-10-28", "NF068777", "NF068177"),
    (54, "2026-10-28", "NF070624", "NF070524"),
    (76, "2026-11-05", "NF673383", "NF073383"),
    (63, "2026-11-02", "2635803", "26357803"),
    (283, "2026-12-17", "NF088730", "NF088930"),
    (285, "2026-12-17", "NF89009", "NF089009"),
    (295, "2026-12-18", "NF089283", "NF089282"),
    (318, "2026-12-26", "D263826203", "D263826103"),
]


@router.get("/inward-typofix")
async def inward_typofix(token: str = Query(""), step: str = Query("preview")):
    _auth(token)
    from . import coil as K
    from .. import odsync
    from ..pdfgen import build_coil_pdf
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, K.INWARD_XLSX)
    cols, rows = await graph.read_table(tok, iid, K.INWARD_TABLE)
    hmap = xlsxlog.header_map(cols)
    rcol, bcol = hmap["ref"], hmap["batch no"]
    out = []
    for rid, d, old, new in INWARD_TYPO_FIXES:
        rec = {"id": rid, "date": d, "old": old, "new": new}
        if rid:
            r = await db.fetchrow("SELECT id, batch_number, file_name, log_date FROM coil_inward WHERE id=$1", rid)
            if not r or _norm(r["batch_number"]) != _norm(old):
                rec["skip"] = f"record batch is {r and r['batch_number']!r}"; out.append(rec); continue
            rec["old_file"] = r["file_name"]
            if step == "apply":
                old_fn = r["file_name"] or ""
                await db.execute("UPDATE coil_inward SET batch_number=$1, file_name=NULL WHERE id=$2", new, rid)
                res = await K.od_sync(rid, excel=True, pdf=True, excel_update_ref=old_fn)
                nf = await db.fetchval("SELECT file_name FROM coil_inward WHERE id=$1", rid)
                removed = False
                if old_fn and old_fn != nf:
                    oid = await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{odsync.month_date(r['log_date'])}/{old_fn}.pdf")
                    if oid:
                        removed = await graph.delete_item(tok, oid)
                rec.update({"new_file": nf, "old_pdf_removed": removed,
                            "errors": (res or {}).get("errors") if isinstance(res, dict) else None})
            out.append(rec); continue
        hits = []
        for i, x in enumerate(rows):
            pr = K._inward_record(x, hmap)
            if _norm(pr.get("batch_number")) == _norm(old) and str(pr.get("log_date"))[:10] == d:
                hits.append(i)
        rec["log_rows"] = [i + 2 for i in hits]
        if len(hits) != 1:
            rec["skip"] = f"{len(hits)} log rows match"; out.append(rec); continue
        i = hits[0]
        row = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
        row = ["" if v is None else v for v in row]
        old_ref = str(row[rcol] or "")
        tail = old_ref[old_ref.index("_("):] if "_(" in old_ref else f"_({d[8:10]}-{d[5:7]}-{d[:4]})_Inward"
        new_ref = f"{new}{tail}"
        rec.update({"old_ref": old_ref, "new_ref": new_ref})
        if step == "apply":
            row[rcol] = new_ref; row[bcol] = new
            await graph.update_table_row(tok, iid, K.INWARD_TABLE, i, row)
            pr = K._inward_record(row, hmap); pr.setdefault("id", "")
            ci, si = await K._coil_imgs(tok, pr)
            dfold = odsync.month_date(pr.get("log_date"))
            await graph.upload_file(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{dfold}/{new_ref}.pdf",
                                    build_coil_pdf(pr, ci, si), "application/pdf")
            removed = False
            if old_ref and old_ref != new_ref:
                oid = await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{dfold}/{old_ref}.pdf")
                if oid:
                    removed = await graph.delete_item(tok, oid)
            rec["old_pdf_removed"] = removed
        out.append(rec)
    if step == "apply":
        K._bust_legacy_cache()
    return JSONResponse(jsonable_encoder({"ok": True, "step": step, "fixes": out}))


# ---------------------------------------------------------------------------
# Inward de-duplication (Dec 2026): 46 backfilled reports duplicated coils that already had a
# genuine inward report under another number (Wuhan label no. / AM-NS batch / typo).
# (original app id or None for log-only row, log date for log-only rows, number on the original,
#  SAP coil number to give it, Ref of the duplicate backfilled row to remove)
INWARD_DUPES = [
    (187, None, "62241374", "561332028219", "561332028219_(27-11-2026)_Inward"),
    (184, None, "62241702", "561332028285", "561332028285_(27-11-2026)_Inward"),
    (185, None, "62241703", "561332028286", "561332028286_(27-11-2026)_Inward"),
    (186, None, "62241718", "561332028301", "561332028301_(27-11-2026)_Inward"),
    (189, None, "62241723", "561332028306", "561332028306_(28-11-2026)_Inward"),
    (197, None, "62241714", "561332028298", "561332028298_(30-11-2026)_Inward"),
    (198, None, "62241728", "561332028311", "561332028311_(30-11-2026)_Inward"),
    (199, None, "62241739", "561332028322", "561332028322_(30-11-2026)_Inward"),
    (195, None, "62241740", "561332028323", "561332028323_(30-11-2026)_Inward"),
    (194, None, "62243378", "561332028688", "561332028688_(30-11-2026)_Inward"),
    (196, None, "62243344", "561332028691", "561332028691_(30-11-2026)_Inward"),
    (297, None, "62241735", "561332028318", "561332028318_(18-12-2026)_Inward"),
    (317, None, "62241707", "561332028290", "561332028290_(24-12-2026)_Inward"),
    (311, None, "62241716", "561332028299", "561332028299_(24-12-2026)_Inward"),
    (316, None, "62241717", "561332028300", "561332028300_(24-12-2026)_Inward"),
    (314, None, "62241731", "561332028314", "561332028314_(24-12-2026)_Inward"),
    (310, None, "62241738", "561332028321", "561332028321_(24-12-2026)_Inward"),
    (315, None, "62242586", "561332028586", "561332028586_(24-12-2026)_Inward"),
    (313, None, "62243346", "561332028694", "561332028694_(24-12-2026)_Inward"),
    (312, None, "62243347", "561332028695", "561332028695_(24-12-2026)_Inward"),
    (325, None, "62241705", "561332028288", "561332028288_(25-12-2026)_Inward"),
    (326, None, "62241715", "561332028297", "561332028297_(25-12-2026)_Inward"),
    (338, None, "62241724", "561332028307", "561332028307_(25-12-2026)_Inward"),
    (324, None, "62241730", "561332028313", "561332028313_(25-12-2026)_Inward"),
    (335, None, "62241732", "561332028315", "561332028315_(25-12-2026)_Inward"),
    (333, None, "62241737", "561332028320", "561332028320_(25-12-2026)_Inward"),
    (336, None, "62241743", "561332028326", "561332028326_(25-12-2026)_Inward"),
    (323, None, "62241744", "561332028327", "561332028327_(25-12-2026)_Inward"),
    (334, None, "62243376", "561332028687", "561332028687_(25-12-2026)_Inward"),
    (180, None, "62241708", "561332028291", "561332028291_(27-11-2026)_Inward"),
    (181, None, "62241709", "561332028292", "561332028292_(27-11-2026)_Inward"),
    (202, None, "62241371", "561332028217", "561332028217_(30-11-2026)_Inward"),
    (200, None, "62241372", "561332028218", "561332028218_(30-11-2026)_Inward"),
    (188, None, "62241722", "561332028305", "561332028305_(28-11-2026)_Inward"),
    (182, None, "62241733", "561332028316", "561332028316_(27-11-2026)_Inward"),
    (190, None, "62241745", "561332028328", "561332028328_(28-11-2026)_Inward"),
    (191, None, "62243204", "561332028654", "561332028654_(28-11-2026)_Inward"),
    (339, None, "62243343", "561332028690", "561332028690_(25-12-2026)_Inward"),
    (337, None, "62243379", "5613320286989", "5613320286989_(25-12-2026)_Inward"),
    (None, '2026-03-25', "V87941", "CNE65920", "CNE65920_(25-03-2026)_Inward"),
    (None, '2026-04-01', "NE9838", "26300805", "26300805_(04-04-2026)_Inward"),
    (None, '2026-04-01', "NF0277", "J86055", "J86055_(04-04-2026)_Inward"),
    (None, '2026-04-01', "NF0673", "J86056", "J86056_(04-04-2026)_Inward"),
    (None, '2026-04-10', "NE35038", "NE135938", "NE135938_(10-04-2026)_Inward"),
    (None, '2026-04-24', "NF00341", "NE003041", "NE003041_(25-04-2026)_Inward"),
    (None, '2026-05-30', "26558235", "26558220", "26558220_(30-05-2026)_Inward"),
]


@router.get("/inward-dedupe")
async def inward_dedupe(token: str = Query(""), step: str = Query("preview")):
    _auth(token)
    from . import coil as K
    from .. import odsync
    from ..pdfgen import build_coil_pdf
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, K.INWARD_XLSX)
    cols, rows = await graph.read_table(tok, iid, K.INWARD_TABLE)
    hmap = xlsxlog.header_map(cols)
    rcol, bcol = hmap["ref"], hmap["batch no"]
    out = []
    for rid, d, old, new, dup_ref in INWARD_DUPES:
        rec = {"new": new, "old": old, "id": rid, "dup_ref": dup_ref}
        rec["dup_rows"] = [i + 2 for i, x in enumerate(rows) if str(xlsxlog.cell_at(x, rcol) or "") == dup_ref]
        if rid:
            r = await db.fetchrow("SELECT id, batch_number, file_name, log_date FROM coil_inward WHERE id=$1", rid)
            if r and _norm(r["batch_number"]) == _norm(new):
                rec["already"] = True; out.append(rec); continue      # relabelled by an earlier run
            if not r or _norm(r["batch_number"]) != _norm(old):
                rec["skip"] = f"original batch is {r and r['batch_number']!r}"; out.append(rec); continue
            rec["orig"] = r["file_name"]
            if step == "apply":
                old_fn = r["file_name"] or ""
                await db.execute("UPDATE coil_inward SET batch_number=$1, file_name=NULL WHERE id=$2", new, rid)
                await K.od_sync(rid, excel=True, pdf=True, excel_update_ref=old_fn)
                nf = await db.fetchval("SELECT file_name FROM coil_inward WHERE id=$1", rid)
                if old_fn and old_fn != nf:
                    oid = await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{odsync.month_date(r['log_date'])}/{old_fn}.pdf")
                    if oid:
                        await graph.delete_item(tok, oid)
                rec["orig_new"] = nf
        else:
            hits = [i for i, x in enumerate(rows)
                    if _norm(K._inward_record(x, hmap).get("batch_number")) == _norm(old)
                    and str(K._inward_record(x, hmap).get("log_date"))[:10] == d]
            rec["orig_rows"] = [i + 2 for i in hits]
            if not hits and [x for x in rows if _norm(K._inward_record(x, hmap).get("batch_number")) == _norm(new)
                             and str(K._inward_record(x, hmap).get("log_date"))[:10] == d
                             and str(xlsxlog.cell_at(x, rcol) or "") != dup_ref]:
                rec["already"] = True; out.append(rec); continue      # relabelled by an earlier run
            if len(hits) != 1:
                rec["skip"] = f"{len(hits)} original rows match"; out.append(rec); continue
            i = hits[0]
            row = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            row = ["" if v is None else v for v in row]
            old_ref = str(row[rcol] or "")
            tail = old_ref[old_ref.index("_("):] if "_(" in old_ref else f"_({d[8:10]}-{d[5:7]}-{d[:4]})_Inward"
            new_ref = f"{new}{tail}"
            rec["orig"], rec["orig_new"] = old_ref, new_ref
            if step == "apply":
                row[rcol] = new_ref; row[bcol] = new
                await graph.update_table_row(tok, iid, K.INWARD_TABLE, i, row)
                pr = K._inward_record(row, hmap); pr.setdefault("id", "")
                ci, si = await K._coil_imgs(tok, pr)
                dfold = odsync.month_date(pr.get("log_date"))
                await graph.upload_file(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{dfold}/{new_ref}.pdf",
                                        build_coil_pdf(pr, ci, si), "application/pdf")
                if old_ref and old_ref != new_ref:
                    oid = await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{dfold}/{old_ref}.pdf")
                    if oid:
                        await graph.delete_item(tok, oid)
        out.append(rec)
    if step == "apply":
        K._bust_legacy_cache()
        return JSONResponse(jsonable_encoder({"ok": True, "step": "apply", "note": "relabel only; use /inward-dropdups to remove the backfilled rows",
                                              "already_done": sum(1 for o in out if o.get("already"))}))
    return JSONResponse(jsonable_encoder({"ok": True, "step": step, "already_done": sum(1 for o in out if o.get("already")),
                                          "pairs": out}))


@router.get("/inward-dropdups")
async def inward_dropdups(token: str = Query(""), step: str = Query("preview")):
    """Remove ONLY the 30-Dec backfilled duplicate rows listed in INWARD_DUPES. A row is taken as the
    backfilled copy only if its Ref matches AND its Timestamp/weight/inspector equal what the backfill
    wrote (Inward_Import.json). Its PDF is deleted only when no other log row still uses that Ref
    (when the relabelled original took the same name, the PDF at that path is the original's)."""
    _auth(token)
    from . import coil as K
    from .. import odsync
    tok = await graph.get_token()
    iid = await graph.get_item_id(tok, K.INWARD_XLSX)
    if step == "sheetinfo":          # read-only: what sits around the table on its worksheet
        import httpx
        base = f"{graph._GRAPH}/users/{graph.USER_ID}/drive/items/{iid}/workbook"
        h = {"Authorization": f"Bearer {tok}"}
        info = {}
        async with httpx.AsyncClient(timeout=60) as cl:
            ws = (await cl.get(f"{base}/tables/{K.INWARD_TABLE}/worksheet", headers=h)).json()
            info["worksheet"] = ws.get("name")
            info["table_range"] = (await cl.get(f"{base}/tables/{K.INWARD_TABLE}/range?$select=address", headers=h)).json().get("address")
            wsn = ws.get("id") or ws.get("name")
            info["used_range"] = (await cl.get(f"{base}/worksheets/{wsn}/usedRange?$select=address", headers=h)).json().get("address")
            tl = (await cl.get(f"{base}/worksheets/{wsn}/tables", headers=h)).json().get("value", [])
            info["tables_on_sheet"] = []
            for t in tl:
                a = (await cl.get(f"{base}/tables/{t['id']}/range?$select=address", headers=h)).json().get("address")
                info["tables_on_sheet"].append({"name": t.get("name"), "address": a})
            sheets = (await cl.get(f"{base}/worksheets?$select=name,visibility", headers=h)).json().get("value", [])
            info["sheets"] = sheets
            info["table_props"] = (await cl.get(f"{base}/tables/{K.INWARD_TABLE}", headers=h)).json()
            info["table_autofilter"] = (await cl.get(f"{base}/tables/{K.INWARD_TABLE}/autoFilter", headers=h)).text[:600]
            info["sheet_autofilter"] = (await cl.get(f"{base}/worksheets/{wsn}/autoFilter", headers=h)).text[:600]
            info["protection"] = (await cl.get(f"{base}/worksheets/{wsn}/protection", headers=h)).json()
            info["sheet_dims"] = (await cl.get(f"{base}/worksheets/{wsn}/range(address='A1460:U1473')/rowHidden", headers=h)).text[:300]
            info["all_tables"] = [{"name": t.get("name")} for t in (await cl.get(f"{base}/tables", headers=h)).json().get("value", [])]
        return JSONResponse(jsonable_encoder({"ok": True, "step": "sheetinfo", **info}))
    data = {r["Ref"]: r for r in json.loads(await graph.read_text(tok, INWARD_IMPORT_JSON) or "[]")}
    cols, rows = await graph.read_table(tok, iid, K.INWARD_TABLE)
    hmap = xlsxlog.header_map(cols)
    rcol = hmap["ref"]
    def c(x, name):
        j = hmap.get(name.lower())
        return str(xlsxlog.cell_at(x, j) or "").strip() if j is not None else ""
    plan = []
    for rid, d, old, new, dup_ref in INWARD_DUPES:
        if new in ("26300805",):        # original (NE9838, two rows that day) was not relabelled - keep this report
            continue
        src = data.get(dup_ref)
        same_ref = [i for i, x in enumerate(rows) if c(x, "ref") == dup_ref]
        match = [i for i in same_ref if src and c(rows[i], "timestamp").startswith(src["Timestamp"][:10] + "T00:00:00")
                 and _num_close(c(rows[i], "coil weight"), src.get("Coil Weight"))
                 and c(rows[i], "inspected by").lower() == str(src.get("Inspected By", "")).strip().lower()]
        plan.append({"new": new, "ref": dup_ref, "rows_with_ref": [i + 2 for i in same_ref],
                     "backfill_row": [i + 2 for i in match], "delete_pdf": len(same_ref) == 1 and len(match) == 1})
    ok = [p for p in plan if len(p["backfill_row"]) == 1]
    if step != "apply":
        return JSONResponse({"ok": True, "step": "preview", "deletable": len(ok),
                             "not_deletable": [p for p in plan if len(p["backfill_row"]) != 1], "plan": plan})
    removed, pdfs = 0, 0
    import httpx
    base = f"{graph._GRAPH}/users/{graph.USER_ID}/drive/items/{iid}/workbook"
    h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as cl:     # a filter on the table blocks row deletes; clearing it only changes the view
        await cl.post(f"{base}/tables/{K.INWARD_TABLE}/clearFilters", headers=h, json={})
    for p in sorted(ok, key=lambda p: p["backfill_row"][0], reverse=True):
        i = p["backfill_row"][0] - 2
        pr = K._inward_record(rows[i], hmap)
        try:
            live = await graph.get_table_row(tok, iid, K.INWARD_TABLE, i)   # never delete a row that moved
            if str(xlsxlog.cell_at(live, rcol) or "").strip() != p["ref"]:
                raise RuntimeError(f"row {i+2} now holds {xlsxlog.cell_at(live, rcol)!r}, not {p['ref']} - stopped")
            try:
                await graph.delete_table_row(tok, iid, K.INWARD_TABLE, i)
            except RuntimeError as e1:
                if "409" not in str(e1):
                    raise
                async with httpx.AsyncClient(timeout=60) as cl:   # fallback: delete the row's cells inside the table
                    r = await cl.post(f"{base}/worksheets('Sheet1')/range(address='A{i+2}:U{i+2}')/delete",
                                      headers=h, json={"shift": "Up"})
                if r.status_code >= 300:
                    raise RuntimeError(f"{e1} | range delete failed ({r.status_code}): {r.text[:200]}")
        except Exception as e:
            K._bust_legacy_cache()
            return JSONResponse({"ok": False, "rows_removed": removed, "pdfs_removed": pdfs,
                                 "failed_at": p["ref"], "row": i + 2, "error": str(e)[:400]})
        removed += 1
        if p["delete_pdf"]:
            oid = await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Inward/PDF/{odsync.month_date(pr.get('log_date'))}/{p['ref']}.pdf")
            if oid and await graph.delete_item(tok, oid):
                pdfs += 1
    K._bust_legacy_cache()
    return JSONResponse({"ok": True, "step": "apply", "rows_removed": removed, "pdfs_removed": pdfs})


def _num_close(a, b, tol=0.001):
    try:
        return abs(float(a) - float(b)) <= tol
    except Exception:
        return str(a).strip() == str(b).strip()


INWARD_PHOTO_ZIPS = [f"{ONEDRIVE_BASE}/Quality/inward_photos_part{i}.zip" for i in (1, 2, 3)]


@router.get("/inward-photos")
async def inward_photos(token: str = Query(""), part: int = Query(1), step: str = Query("preview"),
                        skip: int = Query(0), limit: int = Query(12)):
    """Attach the GRPO coil/sticker photos (checked against each coil's number) to backfilled inward
    reports: upload them to Inward/Photos/<Ref>/ and rebuild that report's PDF with the photos.
    Only touches reports listed in the part's manifest; a Ref must have exactly one log row."""
    _auth(token)
    import zipfile
    from . import coil as K
    from .. import odsync
    from ..pdfgen import build_coil_pdf
    if part not in (1, 2, 3):
        raise HTTPException(400, "part 1-3")
    tok = await graph.get_token()
    zid = await graph.get_item_id(tok, INWARD_PHOTO_ZIPS[part - 1])
    z = zipfile.ZipFile(io.BytesIO(await graph.download_item(tok, zid)))
    man = json.loads(z.read("manifest.json"))
    iid = await graph.get_item_id(tok, K.INWARD_XLSX)
    cols, rows = await graph.read_table(tok, iid, K.INWARD_TABLE)
    hmap = xlsxlog.header_map(cols)
    rc = hmap["ref"]
    idx = {}
    for i, x in enumerate(rows):
        idx.setdefault(str(xlsxlog.cell_at(x, rc) or "").strip(), []).append(i)
    if step != "apply":
        bad = [e["ref"] for e in man if len(idx.get(e["ref"], [])) != 1]
        return JSONResponse({"ok": not bad, "part": part, "reports": len(man), "not_single_row": bad})
    done, errs = [], []
    for e in man[skip:skip + limit]:
        ii = idx.get(e["ref"], [])
        if len(ii) != 1:
            errs.append({"ref": e["ref"], "error": f"{len(ii)} log rows"}); continue
        r = list(rows[ii[0]]) + [""] * (len(cols) - len(rows[ii[0]]))
        pr = K._inward_record(r, hmap)
        pr.setdefault("id", "")
        try:
            imgs = {}
            for k in ("coil", "sticker"):
                if e.get(k):
                    b = z.read(e[k]); imgs[k] = b
                    await graph.upload_file(tok, f"{ONEDRIVE_BASE}/Inward/Photos/{e['ref']}/{k}_photo.jpg", b, "image/jpeg")
            path = f"{ONEDRIVE_BASE}/Inward/PDF/{odsync.month_date(pr.get('log_date'))}/{e['ref']}.pdf"
            await graph.upload_file(tok, path, build_coil_pdf(pr, imgs.get("coil"), imgs.get("sticker")), "application/pdf")
            done.append(e["ref"])
        except Exception as ex:
            errs.append({"ref": e["ref"], "error": f"{type(ex).__name__}: {str(ex)[:200]}"})
    return JSONResponse({"ok": not errs, "part": part, "total": len(man), "saved": len(done),
                         "errors": errs, "remaining": max(0, len(man) - skip - limit)})


@router.get("/inward-relabel")
async def inward_relabel(token: str = Query(""), step: str = Query("preview")):
    """Correct a backfilled inward report's coil number (the photos prove the real number), attach
    its photos and rebuild the PDF under the new name. Driven by Quality/inward_photos_fix.zip."""
    _auth(token)
    import zipfile
    from . import coil as K
    from .. import odsync
    from ..pdfgen import build_coil_pdf
    tok = await graph.get_token()
    z = zipfile.ZipFile(io.BytesIO(await graph.download_item(tok, await graph.get_item_id(tok, f"{ONEDRIVE_BASE}/Quality/inward_photos_fix.zip"))))
    man = json.loads(z.read("manifest.json"))
    iid = await graph.get_item_id(tok, K.INWARD_XLSX)
    cols, rows = await graph.read_table(tok, iid, K.INWARD_TABLE)
    hmap = xlsxlog.header_map(cols)
    rc, bc = hmap["ref"], hmap.get("batch no")
    out = []
    for e in man:
        at = [i for i, x in enumerate(rows) if str(xlsxlog.cell_at(x, rc) or "").strip() == e["ref"]]
        clash = [i + 2 for i, x in enumerate(rows) if str(xlsxlog.cell_at(x, bc) or "").strip().upper() == e["new_batch"].upper()]
        o = {"ref": e["ref"], "new_ref": e["new_ref"], "rows": [i + 2 for i in at], "new_batch_already_in_log": clash}
        if step == "apply" and len(at) == 1 and not clash:
            i = at[0]
            r = list(rows[i]) + [""] * (len(cols) - len(rows[i]))
            r[rc] = e["new_ref"]; r[bc] = e["new_batch"]
            await graph.update_table_row(tok, iid, K.INWARD_TABLE, i, r)
            pr = K._inward_record(r, hmap); pr.setdefault("id", "")
            imgs = {}
            for k in ("coil", "sticker"):
                if e.get(k):
                    imgs[k] = z.read(e[k])
                    await graph.upload_file(tok, f"{ONEDRIVE_BASE}/Inward/Photos/{e['new_ref']}/{k}_photo.jpg", imgs[k], "image/jpeg")
            folder = f"{ONEDRIVE_BASE}/Inward/PDF/{odsync.month_date(pr.get('log_date'))}"
            await graph.upload_file(tok, f"{folder}/{e['new_ref']}.pdf",
                                    build_coil_pdf(pr, imgs.get("coil"), imgs.get("sticker")), "application/pdf")
            old = await graph.get_item_id(tok, f"{folder}/{e['ref']}.pdf")
            o["old_pdf_removed"] = bool(old and await graph.delete_item(tok, old))
            o["done"] = True
            K._bust_legacy_cache()
        out.append(o)
    return JSONResponse({"ok": True, "step": step, "items": out})


@router.get("/pdi-dump")
async def pdi_dump(token: str = Query("")):
    """Read-only: write every PDI report (header + items) to Quality/pdi_dump.json for reconciliation."""
    _auth(token)
    rows = await db.fetch("SELECT report_no, report_date, customer, inspected_by, wheels_india, items, wil_meta, "
                          "created_at FROM pdi_reports ORDER BY report_date, report_no")
    out = []
    for r in rows:
        d = dict(r)
        for k in ("items", "wil_meta"):
            if isinstance(d.get(k), str):
                try:
                    d[k] = json.loads(d[k])
                except Exception:
                    pass
        out.append(d)
    tok = await graph.get_token()
    await graph.upload_file(tok, f"{ONEDRIVE_BASE}/Quality/pdi_dump.json",
                            json.dumps(jsonable_encoder(out)).encode(), "application/json")
    return JSONResponse({"ok": True, "reports": len(out)})


PDI_IMPORT_JSON = f"{ONEDRIVE_BASE}/Quality/PDI_Import.json"


@router.get("/pdi-import")
async def pdi_import(token: str = Query(""), step: str = Query("preview"), skip: int = Query(0),
                     limit: int = Query(20)):
    """Backfill Wheels India PDI reports from the QC team's sheet (Quality/PDI_Import.json):
    one report per dispatch date + SO + inspector, numbered BSCQMS-PRD-009-<DDMMYY>-<NN> after the
    numbers already used that day. preview -> what would be created; apply -> insert (idempotent via
    wil_meta.backfill key); sync -> PDF + register CSV + PDI_Log rows for the backfilled reports."""
    _auth(token)
    from datetime import date as _d
    from . import pdi as P
    from .. import odsync
    await P.ensure_table()
    tok = await graph.get_token()
    reps = json.loads(await graph.read_text(tok, PDI_IMPORT_JSON) or "[]")
    have = {r["k"]: r["report_no"] for r in await db.fetch(
        "SELECT wil_meta->>'backfill' AS k, report_no FROM pdi_reports WHERE wil_meta->>'backfill' IS NOT NULL")}
    if step == "sync":
        nos = sorted(have.values())
        out = []
        for rno in nos[skip:skip + limit]:
            r = await P.od_sync(rno, dedupe=True)
            out.append({"report_no": rno, "saved": r.get("saved") if isinstance(r, dict) else None,
                        "failed": r.get("failed") if isinstance(r, dict) else None})
        return JSONResponse(jsonable_encoder({"ok": True, "total": len(nos), "done": out,
                                              "remaining": max(0, len(nos) - skip - limit)}))
    sos = {}
    for r in await db.fetch("SELECT report_no, report_date, items FROM pdi_reports"):
        for it in (odsync.as_obj(r["items"], []) or []):
            sos.setdefault(re.sub(r"\D", "", str(it.get("so") or "")).lstrip("0"), []).append(r["report_no"])
    clash = [{"key": r["key"], "existing": sos[so]} for r in reps
             for so in {re.sub(r"\D", "", r["items"][0]["so"]).lstrip("0")} if so in sos and r["key"] not in have]
    todo = [r for r in reps if r["key"] not in have]
    if step != "apply":
        return JSONResponse({"ok": True, "reports": len(reps), "already_imported": len(have), "to_create": len(todo),
                             "items": sum(len(r["items"]) for r in todo), "so_already_has_pdi": clash[:50]})
    made = []
    for r in todo:
        d = _d.fromisoformat(r["report_date"])
        prefix = f"BSCQMS-PRD-009-{d.day:02d}{d.month:02d}{str(d.year)[-2:]}-"
        n = await db.fetchval("SELECT COALESCE(MAX((split_part(report_no,'-',5))::int),0) FROM pdi_reports "
                              "WHERE report_no LIKE $1", prefix + "%")
        rno = prefix + f"{int(n or 0) + 1:02d}"
        await db.execute(
            "INSERT INTO pdi_reports (report_no,report_date,customer,items,inspected_by,reviewed_by,approved_by,"
            "created_by,wheels_india,wil_rows,wil_meta) VALUES ($1,$2,$3,$4,$5,'','',$6,FALSE,36,$7)",
            rno, d, r["customer"], r["items"], r["inspected_by"], "QC backfill (PDI-Actual sheet)",
            {"backfill": r["key"]})
        made.append(rno)
    return JSONResponse({"ok": True, "created": len(made), "first": made[:3], "last": made[-3:]})


# Wheels India PDI entries with the SO in the wrong field / mistyped (SAP delivery same day confirms)
PDI_SO_FIXES = {
    "BSCQMS-PRD-009-121126-02": ("swap", "400557"),
    "BSCQMS-PRD-009-121126-03": ("swap", "400554"),
    "BSCQMS-PRD-009-121126-04": ("swap", "400553"),
    "BSCQMS-PRD-009-081226-01": ("set", "400629"),
}


@router.get("/pdi-sofix")
async def pdi_sofix(token: str = Query(""), step: str = Query("preview")):
    _auth(token)
    from . import pdi as P
    from .. import odsync
    out = []
    for rno, (how, so) in PDI_SO_FIXES.items():
        r = await db.fetchrow("SELECT items FROM pdi_reports WHERE report_no=$1", rno)
        if not r:
            out.append({"report_no": rno, "error": "not found"}); continue
        items = odsync.as_obj(r["items"], []) or []
        new = []
        for it in items:
            it = dict(it)
            if how == "swap" and re.sub(r"\D", "", str(it.get("slip") or "")) == so:
                it["so"], it["slip"] = so, str(it.get("so") or "")
            elif how == "set" and re.sub(r"\D", "", str(it.get("so") or "")) == "40629":
                it["so"] = so
            new.append(it)
        changed = new != items
        out.append({"report_no": rno, "before": [(i.get("so"), i.get("slip")) for i in items],
                    "after": [(i.get("so"), i.get("slip")) for i in new], "changed": changed})
        if step == "apply" and changed:
            await db.execute("UPDATE pdi_reports SET items=$1, updated_at=now() WHERE report_no=$2", new, rno)
            await P.od_sync(rno, dedupe=True)
    return JSONResponse(jsonable_encoder({"ok": True, "step": step, "items": out}))


async def _audit_children(tok, path):
    """list_children with retries and paging, so a throttled call never drops a folder."""
    import asyncio, httpx
    from urllib.parse import quote
    url = (f"{graph._GRAPH}/users/{graph.USER_ID}/drive/root:/{quote(path)}:/children"
           f"?$select=id,name,folder,file,size,lastModifiedDateTime&$top=999")
    out = []
    while url:
        for k in range(6):
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.get(url, headers={"Authorization": f"Bearer {tok}"})
            if r.status_code == 200:
                break
            if r.status_code == 404:
                return out
            await asyncio.sleep(2 + 3 * k)
        else:
            raise HTTPException(503, f"list failed for {path}: {r.status_code}")
        j = r.json()
        out += [{"id": it.get("id"), "name": it.get("name"), "is_folder": ("folder" in it),
                 "size": it.get("size") or 0, "modified": it.get("lastModifiedDateTime") or ""}
                for it in (j.get("value") or [])]
        url = j.get("@odata.nextLink")
    return out


AUDIT_ROOTS = {"inward": "Inward/PDF", "ctl": "Quality/PDF", "shearing": "Shearing/PDF", "pdi": "Pre-Delivery/PDF"}


@router.get("/audit-pdfs")
async def audit_pdfs(token: str = Query(""), stream: str = Query("inward"), step: str = Query("list"),
                     skip: int = Query(0), limit: int = Query(40)):
    """Read-only 360 audit helper. list -> walk <stream>/PDF/** and save the file list;
    scan -> read page-1 text of PDFs [skip, skip+limit) and save the header facts;
    merge -> combine the scan chunks into Quality/audit/<stream>_scan.json."""
    _auth(token)
    import asyncio
    from pypdf import PdfReader
    if stream not in AUDIT_ROOTS:
        raise HTTPException(400, "stream?")
    tok = await graph.get_token()
    base = f"{ONEDRIVE_BASE}/Quality/audit"
    if step == "list":
        files, stack = [], [f"{ONEDRIVE_BASE}/{AUDIT_ROOTS[stream]}"]
        while stack:
            p = stack.pop()
            for ch in await _audit_children(tok, p):
                if ch["is_folder"]:
                    stack.append(f"{p}/{ch['name']}")
                elif ch["name"].lower().endswith(".pdf"):
                    files.append({"id": ch["id"], "path": f"{p}/{ch['name']}"[len(ONEDRIVE_BASE) + 1:],
                                  "size": ch["size"], "modified": ch["modified"]})
        files.sort(key=lambda f: f["path"])
        await graph.upload_file(tok, f"{base}/{stream}_files.json", json.dumps(files).encode(), "application/json")
        return JSONResponse({"ok": True, "files": len(files)})
    files = []
    for _try in range(4):
        fid = await graph.get_item_id(tok, f"{base}/{stream}_files.json")
        raw = await graph.download_item(tok, fid) if fid else None
        if raw:
            files = json.loads(raw.decode())
            break
        await asyncio.sleep(1.5)
    if not files:
        return JSONResponse({"ok": False, "error": "file list not readable yet"}, status_code=503)
    if step == "scan":
        sem = asyncio.Semaphore(8)

        async def one(f):
            async with sem:
                try:
                    b = None
                    for _t in range(3):
                        b = await graph.download_item(tok, f["id"])
                        if b:
                            break
                        await asyncio.sleep(1)
                    rd = PdfReader(io.BytesIO(b))
                    t = (rd.pages[0].extract_text() or "")
                    return {"path": f["path"], "pages": len(rd.pages), "text": t[:1500]}
                except Exception as e:
                    return {"path": f["path"], "error": f"{type(e).__name__}: {str(e)[:120]}"}
        res = await asyncio.gather(*[one(f) for f in files[skip:skip + limit]])
        await graph.upload_file(tok, f"{base}/{stream}_scan_{skip:05d}.json", json.dumps(res).encode(),
                                "application/json")
        return JSONResponse({"ok": True, "total": len(files), "scanned": len(res),
                             "errors": sum(1 for r in res if "error" in r),
                             "remaining": max(0, len(files) - skip - limit)})
    if step == "retry":
        fid = await graph.get_item_id(tok, f"{base}/{stream}_scan.json")
        cur = json.loads((await graph.download_item(tok, fid)).decode()) if fid else []
        have = {r["path"]: r for r in cur}
        todo = [f for f in files if "text" not in have.get(f["path"], {})][:limit]
        sem = asyncio.Semaphore(3)

        async def one2(f):
            async with sem:
                last = ""
                for _t in range(5):
                    try:
                        b = await graph.download_item(tok, f["id"])
                        if not b:
                            last = "empty download"
                            await asyncio.sleep(2 + 2 * _t)
                            continue
                        rd = PdfReader(io.BytesIO(b))
                        t = (rd.pages[0].extract_text() or "")
                        return {"path": f["path"], "pages": len(rd.pages), "text": t[:1500], "bytes": len(b)}
                    except Exception as e:
                        last = f"{type(e).__name__}: {str(e)[:120]}"
                        if b:
                            break
                return {"path": f["path"], "error": last, "bytes": len(b or b"")}
        for r in await asyncio.gather(*[one2(f) for f in todo]):
            have[r["path"]] = r
        allr = sorted(have.values(), key=lambda r: r["path"])
        await graph.upload_file(tok, f"{base}/{stream}_scan.json", json.dumps(allr).encode(), "application/json")
        errs = [r for r in allr if "text" not in r]
        return JSONResponse({"ok": True, "tried": len(todo), "records": len(allr), "files": len(files),
                             "still_bad": len(errs) + (len(files) - len(allr)),
                             "sample": [r.get("error") for r in errs[:5]]})
    if step == "merge":
        allr = []
        want = {f["path"] for f in files}
        seen, missing = {}, []
        for ch in sorted(await _audit_children(tok, base), key=lambda c: c["name"]):
            if ch["name"].startswith(f"{stream}_scan_") and ch["name"] != f"{stream}_scan.json":
                raw = None
                for _k in range(5):
                    raw = await graph.download_item(tok, ch["id"])
                    if raw:
                        break
                    await asyncio.sleep(2 + 2 * _k)
                if not raw:
                    missing.append(ch["name"])
                    continue
                for rec in json.loads(raw.decode()):
                    if rec.get("path") in want and ("text" in rec or rec.get("path") not in seen):
                        seen[rec["path"]] = rec
        allr = sorted(seen.values(), key=lambda r: r["path"])
        await graph.upload_file(tok, f"{base}/{stream}_scan.json", json.dumps(allr).encode(), "application/json")
        if missing:
            return JSONResponse({"ok": False, "missing_chunks": missing, "scanned": len(allr)})
        return JSONResponse({"ok": True, "files": len(files), "scanned": len(allr)})
    raise HTTPException(400, "step?")


@router.get("/audit-db")
async def audit_db(token: str = Query(""), table: str = Query("coil_inward")):
    """Read-only: dump one inspection table (minus binary/photo columns) to Quality/audit/db_<table>.json."""
    _auth(token)
    if table not in ("coil_inward", "quality_inspection", "shearing_inspection", "pdi_reports"):
        raise HTTPException(400, "table?")
    cols = await db.fetch("SELECT column_name, data_type FROM information_schema.columns WHERE table_name=$1", table)
    keep = [c["column_name"] for c in cols if c["data_type"] not in ("bytea",)
            and not c["column_name"].endswith(("_photo", "_img", "_image"))]
    rows = await db.fetch(f"SELECT {', '.join(chr(34) + k + chr(34) for k in keep)} FROM {table}")
    out = [dict(r) for r in rows]
    tok = await graph.get_token()
    await graph.upload_file(tok, f"{ONEDRIVE_BASE}/Quality/audit/db_{table}.json",
                            json.dumps(jsonable_encoder(out), default=str).encode(), "application/json")
    return JSONResponse({"ok": True, "rows": len(out), "cols": keep})
