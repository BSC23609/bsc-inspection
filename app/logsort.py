"""Keep the OneDrive inspection log tables ordered by their Date column
(ascending — oldest at the top, newest at the bottom).

It READS a log table, works out a sortable key for each row from its Date cell
(falling back to the Timestamp), and rewrites the body rows in sorted order with a
single values-only range PATCH. It only REORDERS the rows that already exist: it
never adds, removes or blanks a row or a column, never touches the header, the cell
formats or the table definition, and writes nothing when the table is already in
order. The live submit/entry path is untouched — this runs on demand
(/admin/sort-logs) and on a nightly schedule.
"""
import re
from datetime import datetime, timedelta

from . import graph
from . import xlsxlog

_EXCEL_EPOCH = datetime(1899, 12, 30)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _targets(base: str) -> dict:
    """category -> (workbook path, table name). Mirrors the routers' own constants."""
    return {
        "inward":   (f"{base}/Inward/Inward_Log.xlsx", "InwardLog"),
        "quality":  (f"{base}/Quality/Quality_Log.xlsx", "QualityLog"),
        "shearing": (f"{base}/Shearing/Shearing_Log.xlsx", "ShearingLog"),
        "pdi":      (f"{base}/Pre-Delivery/PDI_Log.xlsx", "PDILog"),
    }


def _date_key(dval, tval):
    """A sortable (year, month, day) from a Date cell — handles text M/D/YYYY (the
    app's own format), ISO yyyy-mm-dd, dd-mmm-yyyy and Excel serial numbers. Falls
    back to the (reliable, ISO) Timestamp's date. Returns None when nothing parses."""
    s = str(dval if dval is not None else "").strip()
    # Excel serial number (date-typed cell read back as a number)
    try:
        f = float(s)
        if 20000 <= f <= 90000:                       # ~1954-2146
            dt = _EXCEL_EPOCH + timedelta(days=f)
            return (dt.year, dt.month, dt.day)
    except ValueError:
        pass
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)   # ISO yyyy-mm-dd
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})$", s)   # M/D/YYYY
    if m:
        mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yy < 100:
            yy += 2000
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return (yy, mm, dd)
    m = re.match(r"^(\d{1,2})[- ]([A-Za-z]{3})[A-Za-z]*[-' ]*(\d{2,4})$", s)  # dd-mmm-yyyy
    if m:
        dd = int(m.group(1)); mm = _MONTHS.get(m.group(2).lower()); yy = int(m.group(3))
        if yy < 100:
            yy += 2000
        if mm:
            return (yy, mm, dd)
    ts = str(tval if tval is not None else "").strip()   # fall back to Timestamp
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", ts)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


async def sort_one(token: str, xlsx_path: str, table: str, dry: bool = False) -> dict:
    item_id = await graph.get_item_id(token, xlsx_path)
    if not item_id:
        return {"table": table, "ok": False, "error": "workbook not found", "path": xlsx_path}
    cols, rows = await graph.read_table(token, item_id, table)
    if not cols:
        return {"table": table, "ok": False, "error": "no table / columns"}
    n = len(rows)
    if n < 2:
        return {"table": table, "ok": True, "rows": n, "changed": False}
    hmap = xlsxlog.header_map(cols)
    di = hmap.get("date")
    ti = hmap.get("timestamp")
    if di is None and ti is None:
        return {"table": table, "ok": False, "rows": n,
                "error": "no Date or Timestamp column"}

    def sort_key(i):
        row = rows[i]
        dv = row[di] if (di is not None and di < len(row)) else None
        tv = row[ti] if (ti is not None and ti < len(row)) else None
        dk = _date_key(dv, tv)
        # unparseable-date rows sort to the top (treated as oldest/unknown), stably
        return (dk if dk is not None else (0, 0, 0),
                str(tv if tv is not None else ""), i)

    order = sorted(range(n), key=sort_key)
    changed = order != list(range(n))

    def _dstr(i):
        k = sort_key(i)[0]
        return f"{k[0]:04d}-{k[1]:02d}-{k[2]:02d}" if k != (0, 0, 0) else "(no date)"

    info = {"table": table, "ok": True, "rows": n, "changed": changed,
            "first_date": _dstr(order[0]), "last_date": _dstr(order[-1])}
    if dry or not changed:
        return info

    width = len(cols)
    body = []
    for i in order:
        r = list(rows[i])
        r = (r + [""] * width)[:width]               # exact table width — no stray columns
        body.append(["" if v is None else v for v in r])

    anchor = await graph.table_body_anchor(token, item_id, table)
    if not anchor:
        return {"table": table, "ok": False, "error": "no body anchor"}
    sheet, top, left = anchor
    col_start = graph.col_letter(left)
    col_end = graph.col_letter(left + width - 1)
    # Write the reordered body in row-chunks. A single range PATCH of a wide log (e.g. the
    # Quality log, ~316 cols x 1476 rows) exceeds Graph's limits and 504s, so cap each PATCH
    # at ~60k cells. The full order is computed up front, so chunked writes land the same result.
    chunk = max(1, 60000 // max(1, width))
    for off in range(0, len(body), chunk):
        part = body[off:off + chunk]
        r1 = top + off
        r2 = r1 + len(part) - 1
        await graph.update_range(token, item_id, sheet, f"{col_start}{r1}:{col_end}{r2}", part)
    info["range"] = f"{col_start}{top}:{col_end}{top + len(body) - 1}"
    info["chunks"] = (len(body) + chunk - 1) // chunk
    return info


async def sort_logs(token: str, base: str, cats: list, dry: bool = False) -> list:
    out = []
    targets = _targets(base)
    for c in cats:
        tgt = targets.get(c)
        if not tgt:
            out.append({"cat": c, "ok": False, "error": "unknown category"})
            continue
        try:
            res = await sort_one(token, tgt[0], tgt[1], dry=dry)
        except Exception as e:
            res = {"table": tgt[1], "ok": False, "error": str(e)[:300]}
        res["cat"] = c
        out.append(res)
    return out
