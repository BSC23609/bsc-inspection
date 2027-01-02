"""Inspection Analysis — one admin view across the four inspection modules:
Coil Inward, CTL Quality, Shearing Quality and PDI. Turns the recorded
inspections into quality insight: per-stage KPIs, a supplier (make) scorecard,
a defect/rejection Pareto, a monthly trend, and a batch traceability lookup.

Read-only; aggregates existing tables (coil_inward, quality_inspection,
shearing_inspection, pdi_reports). Small data volumes, so rows are fetched and
aggregated in Python to keep the JSON-field handling simple and robust.
"""
import csv
import io
import json
from collections import defaultdict
from datetime import date, datetime, timedelta
import httpx
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import JSONResponse

from .. import db, graph
from ..auth import require_employee
from ..config import AGENT_TOKEN

router = APIRouter(prefix="/analysis", tags=["analysis"])

ANALYSIS_BUILD = "2027-01-02-v10-sheets-processed"

# PDI auto out-of-spec tolerances (same as the PDI form)
PDI_TOL = {"th": 0.5, "wd": 5.0, "len": 10.0}


# ---------------- helpers ----------------
def _json(obj):
    return JSONResponse(obj, headers={"Cache-Control": "no-store"})


def _isyes(v) -> bool:
    return str(v or "").strip().lower() in ("yes", "y", "true", "1")


def _isno(v) -> bool:
    return str(v or "").strip().lower() in ("no", "n", "false", "0")


def _num(v):
    try:
        if v is None or v == "":
            return None
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _norm(v) -> str:
    s = str(v or "").strip().upper()
    return s or "UNKNOWN"


def _payload(p):
    if isinstance(p, str):
        try:
            return json.loads(p or "{}")
        except Exception:
            return {}
    return p or {}


def _inward_flagged(r) -> bool:
    """A coil counts as 'damaged' — same rule the Inward screen uses."""
    if any(_isyes(r.get(k)) for k in ("edge_inner", "edge_outer", "scratch", "rust")):
        return True
    if _isno(r.get("id_sticker")):
        return True
    od = str(r.get("other_damages") or "").strip().lower()
    return bool(od and od != "nil")


def _pct(n, d):
    return round(100.0 * n / d, 1) if d else 0.0


def _rej_yes(flag) -> bool:
    return str(flag or "").strip().lower() in ("yes", "y", "true", "1")


def _rejections(payload):
    """Yield (defect_type, qty) for each rejection recorded in a CTL/Shearing payload."""
    p = _payload(payload)
    for rj in (p.get("rejections") or []):
        if not isinstance(rj, dict):
            continue
        qty = _num(rj.get("qty")) or 0
        types = rj.get("types") or []
        if isinstance(types, str):
            types = [t.strip() for t in types.split(",") if t.strip()]
        if not types:
            types = ["(unspecified)"]
        for t in types:
            yield (_norm(t), qty)


def _rej_sheets(payload):
    """(rejected pieces, sheets processed) of one CTL / Shearing report, the basis of the reported
    rejection %: rejected pieces / sheets in the processed-quantity table. Each rejection line
    is counted once, however many defect types it carries; a rejection still counts when the report
    has no processed quantity, as in the reported figures (Dec 2026: 220 / 15822 = 1.39%)."""
    p = _payload(payload)
    pq = p.get("processed_qty")
    vals = pq.values() if isinstance(pq, dict) else (pq if isinstance(pq, list) else [])
    sheets = sum(int(_num(v.get("nos")) or 0) for v in vals if isinstance(v, dict))
    return sum(int(_num(rj.get("qty")) or 0) for rj in (p.get("rejections") or [])
               if isinstance(rj, dict)), sheets


def _rej_pct(pairs):
    """Rejection % to 2 decimals over (rejected, processed) pairs."""
    pairs = list(pairs)
    n = sum(s for _, s in pairs)
    return round(100.0 * sum(r for r, _ in pairs) / n, 2) if n else 0.0


def _pdi_item_oos(it):
    """Is a PDI item out of spec? (any dimension beyond tol, or any surface check NOT OK)"""
    if not isinstance(it, dict):
        return False
    sp, ob = it.get("spec") or {}, it.get("obs") or {}
    for k, tol in PDI_TOL.items():
        s, o = _num(sp.get(k)), _num(ob.get(k))
        if s is not None and o is not None and abs(o - s) > tol:
            return True
    for v in (it.get("checks") or {}).values():
        if str(v or "").strip().upper() in ("NOT OK", "NOTOK", "NO", "FAIL"):
            return True
    return False


def _month(d):
    if isinstance(d, (date, datetime)):
        return d.strftime("%Y-%m")
    s = str(d or "")[:7]
    return s or "?"


# ---------------- data endpoint ----------------
@router.get("/inspection/data")
async def inspection_data(
        frm: str = Query(default="", alias="from"),
        to: str = Query(default=""),
        make: str = Query(default=""),
        grade: str = Query(default=""),
        customer: str = Query(default=""),
        emp: dict = Depends(require_employee)):
    if not emp.get("is_admin"):
        raise HTTPException(403, "Admins only")

    today = date.today()
    try:
        d_to = datetime.strptime(to, "%Y-%m-%d").date() if to else today
    except ValueError:
        d_to = today
    try:
        d_from = datetime.strptime(frm, "%Y-%m-%d").date() if frm else (d_to - timedelta(days=365))
    except ValueError:
        d_from = d_to - timedelta(days=365)
    mk, gr, cu = make.strip().lower(), grade.strip().lower(), customer.strip().lower()

    def mkeep(v):
        return (not mk) or mk in str(v or "").lower()

    def gkeep(v):
        return (not gr) or gr in str(v or "").lower()

    def ckeep(v):
        return (not cu) or cu in str(v or "").lower()

    # ---- fetch (date-bounded), then filter/aggregate in Python ----
    inward = [dict(r) for r in await db.fetch(
        "SELECT log_date, make_of_coil, grade, batch_number, thickness, actual_thickness, "
        "width, actual_width, edge_inner, edge_outer, scratch, strapping, rust, "
        "other_damages, id_sticker, inspected_by FROM coil_inward "
        "WHERE log_date BETWEEN $1 AND $2", d_from, d_to)]
    inward = [r for r in inward if mkeep(r.get("make_of_coil")) and gkeep(r.get("grade"))]

    ctl = [dict(r) for r in await db.fetch(
        "SELECT log_date, make, grade, customer_name, batch_number, coil_number, machine_name, "
        "inspector, sheets_measured, oot_count, rejection_flag, payload FROM quality_inspection "
        "WHERE log_date BETWEEN $1 AND $2", d_from, d_to)]
    ctl = [r for r in ctl if mkeep(r.get("make")) and gkeep(r.get("grade")) and ckeep(r.get("customer_name"))]

    shr = [dict(r) for r in await db.fetch(
        "SELECT log_date, make, grade, customer_name, batch_number, qc_name, sheets_measured, "
        "rejection_flag, has_reworks, payload FROM shearing_inspection "
        "WHERE log_date BETWEEN $1 AND $2", d_from, d_to)]
    shr = [r for r in shr if mkeep(r.get("make")) and gkeep(r.get("grade")) and ckeep(r.get("customer_name"))]

    pdi = [dict(r) for r in await db.fetch(
        "SELECT report_date, customer, items, inspected_by FROM pdi_reports "
        "WHERE report_date BETWEEN $1 AND $2", d_from, d_to)]
    pdi = [r for r in pdi if ckeep(r.get("customer"))]

    # ---- per-stage KPI summary ----
    kpis = []

    inw_dmg = sum(1 for r in inward if _inward_flagged(r))
    thdevs = [(_num(r.get("actual_thickness")) - _num(r.get("thickness")))
              for r in inward
              if _num(r.get("actual_thickness")) is not None and _num(r.get("thickness")) is not None]
    kpis.append({"stage": "Inward", "records": len(inward), "units": len(inward),
                 "units_label": "coils",
                 "reject_pct": _pct(inw_dmg, len(inward)), "reject_label": "Damage %",
                 "oot_pct": None, "rework_pct": None,
                 "note": (("avg thk dev %.2f mm" % (sum(thdevs) / len(thdevs))) if thdevs else "")})

    ctl_sheets = sum(int(_num(r.get("sheets_measured")) or 0) for r in ctl)
    ctl_oot = sum(int(_num(r.get("oot_count")) or 0) for r in ctl)
    ctl_fp = sum(1 for r in ctl
                 if not _rej_yes(r.get("rejection_flag")) and int(_num(r.get("oot_count")) or 0) == 0)
    kpis.append({"stage": "CTL", "records": len(ctl), "units": ctl_sheets, "units_label": "sheets",
                 "reject_pct": _rej_pct(_rej_sheets(r.get("payload")) for r in ctl), "reject_label": "Rejection %",
                 "oot_pct": _pct(ctl_oot, ctl_sheets), "rework_pct": None,
                 "first_pass_pct": _pct(ctl_fp, len(ctl))})

    shr_sheets = sum(int(_num(r.get("sheets_measured")) or 0) for r in shr)
    shr_rw = sum(1 for r in shr if _rej_yes(r.get("has_reworks")))
    shr_fp = sum(1 for r in shr if not _rej_yes(r.get("rejection_flag")))
    kpis.append({"stage": "Shearing", "records": len(shr), "units": shr_sheets, "units_label": "sheets",
                 "reject_pct": _rej_pct(_rej_sheets(r.get("payload")) for r in shr), "reject_label": "Rejection %",
                 "oot_pct": None, "rework_pct": _pct(shr_rw, len(shr)),
                 "first_pass_pct": _pct(shr_fp, len(shr))})

    pdi_items_total = 0
    pdi_oos_reports = 0
    for r in pdi:
        items = r.get("items")
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        items = items or []
        pdi_items_total += len(items)
        if any(_pdi_item_oos(it) for it in items):
            pdi_oos_reports += 1
    kpis.append({"stage": "PDI", "records": len(pdi), "units": pdi_items_total, "units_label": "items",
                 "reject_pct": _pct(pdi_oos_reports, len(pdi)), "reject_label": "Out-of-spec %",
                 "oot_pct": None, "rework_pct": None})

    # ---- supplier (make) scorecard ----
    sup = {}

    def _sup(mk_):
        return sup.setdefault(mk_, {"make": mk_, "coils": 0, "inw_dmg": 0,
                                    "ctl": [], "shr": [],
                                    "thdev_sum": 0.0, "thdev_n": 0})
    for r in inward:
        g = _sup(_norm(r.get("make_of_coil")))
        g["coils"] += 1
        if _inward_flagged(r):
            g["inw_dmg"] += 1
        a, d0 = _num(r.get("actual_thickness")), _num(r.get("thickness"))
        if a is not None and d0 is not None:
            g["thdev_sum"] += (a - d0); g["thdev_n"] += 1
    for r in ctl:
        g = _sup(_norm(r.get("make")))
        g["ctl"].append(_rej_sheets(r.get("payload")))
    for r in shr:
        g = _sup(_norm(r.get("make")))
        g["shr"].append(_rej_sheets(r.get("payload")))
    suppliers = []
    for g in sup.values():
        suppliers.append({
            "make": g["make"], "coils": g["coils"],
            "inward_damage_pct": _pct(g["inw_dmg"], g["coils"]),
            "avg_thk_dev": (round(g["thdev_sum"] / g["thdev_n"], 2) if g["thdev_n"] else None),
            "ctl_reject_pct": _rej_pct(g["ctl"]),
            "shr_reject_pct": _rej_pct(g["shr"]),
            "overall_reject_pct": _rej_pct(g["ctl"] + g["shr"])})
    suppliers.sort(key=lambda s: (s["overall_reject_pct"], s["inward_damage_pct"]), reverse=True)

    # ---- defect / rejection Pareto ----
    par = {}

    def _par(stage, typ, qty=0):
        k = (stage, typ)
        d0 = par.setdefault(k, {"stage": stage, "type": typ, "count": 0, "qty": 0})
        d0["count"] += 1
        d0["qty"] += int(qty or 0)
    _INW_FLAGS = [("edge_inner", "EDGE DAMAGE - INNER"), ("edge_outer", "EDGE DAMAGE - OUTER"),
                  ("scratch", "SCRATCH"), ("rust", "RUST")]
    for r in inward:
        for col, lab in _INW_FLAGS:
            if _isyes(r.get(col)):
                _par("Inward", lab)
        if _isno(r.get("id_sticker")):
            _par("Inward", "STICKER MISSING")
        od = str(r.get("other_damages") or "").strip()
        if od and od.lower() != "nil":
            _par("Inward", "OTHER DAMAGE")
    for r in ctl:
        for t, q in _rejections(r.get("payload")):
            _par("CTL", t, q)
    for r in shr:
        for t, q in _rejections(r.get("payload")):
            _par("Shearing", t, q)
    for r in pdi:
        items = r.get("items")
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        for it in (items or []):
            if not isinstance(it, dict):
                continue
            sp, ob = it.get("spec") or {}, it.get("obs") or {}
            for k, tol in PDI_TOL.items():
                s, o = _num(sp.get(k)), _num(ob.get(k))
                if s is not None and o is not None and abs(o - s) > tol:
                    _par("PDI", {"th": "THICKNESS OOS", "wd": "WIDTH OOS", "len": "LENGTH OOS"}[k])
            for cname, cv in (it.get("checks") or {}).items():
                if str(cv or "").strip().upper() in ("NOT OK", "NOTOK", "NO", "FAIL"):
                    _par("PDI", cname.upper() + " NOT OK")
    pareto = sorted(par.values(), key=lambda d: (d["count"], d["qty"]), reverse=True)

    # ---- monthly trend (defect-bearing records per stage) ----
    tr = {}

    def _tr(m, stage, bad=False, rej_pcs=0, lot_pcs=0):
        d0 = tr.setdefault((m, stage), {"month": m, "stage": stage, "records": 0, "bad": 0,
                                        "rej_pcs": 0, "lot_pcs": 0})
        d0["records"] += 1
        if bad:
            d0["bad"] += 1
        d0["rej_pcs"] += int(rej_pcs or 0)
        d0["lot_pcs"] += int(lot_pcs or 0)

    for r in inward:
        _tr(_month(r.get("log_date")), "Inward", _inward_flagged(r))
    for r in ctl:
        rj, sh = _rej_sheets(r.get("payload"))
        _tr(_month(r.get("log_date")), "CTL", _rej_yes(r.get("rejection_flag")), rej_pcs=rj, lot_pcs=sh)
    for r in shr:
        rj, sh = _rej_sheets(r.get("payload"))
        _tr(_month(r.get("log_date")), "Shearing", _rej_yes(r.get("rejection_flag")), rej_pcs=rj, lot_pcs=sh)
    for r in pdi:
        items = r.get("items")
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        _tr(_month(r.get("report_date")), "PDI", any(_pdi_item_oos(it) for it in (items or [])))
    trend = sorted(tr.values(), key=lambda d: (d["month"], d["stage"]))
    for d0 in trend:
        # CTL / Shearing: rejected pieces / sheets processed. Inward / PDI: share of records.
        d0["bad_pct"] = (_rej_pct([(d0["rej_pcs"], d0["lot_pcs"])]) if d0["stage"] in ("CTL", "Shearing")
                         else _pct(d0["bad"], d0["records"]))

    return _json({"ok": True, "build": ANALYSIS_BUILD,
                  "from": d_from.isoformat(), "to": d_to.isoformat(),
                  # reported Quality Objective 8 figures (not affected by the page filters)
                  "final_rejection": [{"year": yy, "months": [REJOBJ_FINAL[yy].get(mm) for mm in range(1, 13)]}
                                      for yy in sorted(REJOBJ_FINAL, reverse=True)],
                  "kpis": kpis, "suppliers": suppliers, "pareto": pareto, "trend": trend,
                  "counts": {"inward": len(inward), "ctl": len(ctl),
                             "shearing": len(shr), "pdi": len(pdi)}})


# ---------------- batch traceability ----------------
@router.get("/inspection/batch")
async def inspection_batch(q: str = Query(default=""), emp: dict = Depends(require_employee)):
    if not emp.get("is_admin"):
        raise HTTPException(403, "Admins only")
    q = (q or "").strip()
    if not q:
        return _json({"ok": False, "msg": "Enter a batch or coil number."})
    like = "%" + q + "%"
    rows = []
    for r in await db.fetch(
            "SELECT log_date, make_of_coil, grade, batch_number, thickness, actual_thickness, "
            "edge_inner, edge_outer, scratch, rust, id_sticker, other_damages, inspected_by "
            "FROM coil_inward WHERE batch_number ILIKE $1 OR coil_id ILIKE $1 "
            "ORDER BY log_date", like):
        r = dict(r)
        rows.append({"stage": "Inward", "date": str(r.get("log_date") or ""),
                     "make": r.get("make_of_coil") or "", "grade": r.get("grade") or "",
                     "ref": r.get("batch_number") or "",
                     "detail": ("Flagged" if _inward_flagged(r) else "Condition OK"),
                     "by": r.get("inspected_by") or ""})
    for r in await db.fetch(
            "SELECT log_date, make, grade, batch_number, coil_number, machine_name, inspector, "
            "sheets_measured, oot_count, rejection_flag FROM quality_inspection "
            "WHERE batch_number ILIKE $1 OR coil_number ILIKE $1 ORDER BY log_date", like):
        r = dict(r)
        rows.append({"stage": "CTL", "date": str(r.get("log_date") or ""),
                     "make": r.get("make") or "", "grade": r.get("grade") or "",
                     "ref": r.get("batch_number") or r.get("coil_number") or "",
                     "detail": "%s · %s sheets · OOT %s · %s" % (
                         r.get("machine_name") or "-", r.get("sheets_measured") or 0,
                         r.get("oot_count") or 0,
                         "Rejected" if _rej_yes(r.get("rejection_flag")) else "No rejection"),
                     "by": r.get("inspector") or ""})
    for r in await db.fetch(
            "SELECT log_date, make, grade, batch_number, qc_name, sheets_measured, "
            "rejection_flag, has_reworks FROM shearing_inspection "
            "WHERE batch_number ILIKE $1 ORDER BY log_date", like):
        r = dict(r)
        rows.append({"stage": "Shearing", "date": str(r.get("log_date") or ""),
                     "make": r.get("make") or "", "grade": r.get("grade") or "",
                     "ref": r.get("batch_number") or "",
                     "detail": "%s sheets · %s · %s" % (
                         r.get("sheets_measured") or 0,
                         "Rejected" if _rej_yes(r.get("rejection_flag")) else "No rejection",
                         "Rework" if _rej_yes(r.get("has_reworks")) else "No rework"),
                     "by": r.get("qc_name") or ""})
    rows.sort(key=lambda x: (x["date"], x["stage"]))
    return _json({"ok": True, "q": q, "rows": rows,
                  "note": "PDI is recorded per sales order (no batch field), so it is not linked here."})


@router.get("/version")
async def analysis_version():
    return _json({"build": ANALYSIS_BUILD})


# ---------------------------------------------------------------------------
# Final-inspection rejection objective (Quality Objectives, obj 8) — auto-fill
#
# Rejection % per month = Shearing rejected pieces / Shearing sheets processed, both from
# this app's inspection records. This is the method behind the reported 2026 figures
# (e.g. Jul 56/7908 = 0.71%, Dec 220/15822 = 1.39%).  With write=1 it writes the FY row into the Quality
# Objectives workbook (sheet "MONTHLY DATA", objective 8), month cells only.
# ---------------------------------------------------------------------------
REJOBJ_DRIVE = "b!Arkg84_l_kKKNfx9k5IVutR9-WKl53JMsihvSye-q8SJOxS8srRcRJ8W-QRDZx7f"
REJOBJ_ITEM = "01HL5OBXLO54C2FT74PJB3LJCF2NY533QF"   # Performance_Monitoring_of_Quality_Objectives_FY2026-27.xlsx
REJOBJ_SHEET = "MONTHLY DATA"
DPR_LINES_CSV = "https://raw.githubusercontent.com/BSC23609/bsc-stock-data/main/dpr_lines.csv"
_MON3 = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
         "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


# Figures given by the QMS team for a finished year (entered 02-Jan-2027). They replace the
# calculated % for that year, so a re-run can never overwrite the reported row.
REJOBJ_FINAL = {
    2026: {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0, 6: 0.25, 7: 0.71, 8: 1.99,
           9: 0.54, 10: 0.84, 11: 0.70, 12: 1.39},
}


def _hdr_year(grid: list) -> int:
    """Year the workbook's month headers belong to ('Apr-26' / '26-Jan' -> 2026), else 0."""
    for row in grid:
        if sum(1 for c in row if _hdr_month(c)) < 6:
            continue
        seen = defaultdict(int)
        for c in row:
            if not _hdr_month(c):
                continue
            for part in str(c).strip().replace(" ", "-").split("-"):
                if part.isdigit() and len(part) in (2, 4):
                    seen[int(part) if len(part) == 4 else 2000 + int(part)] += 1
        if seen:
            return max(seen, key=seen.get)
    return 0


def _hdr_month(label) -> int:
    """Month number from a header like '26-Jan', 'Jan-26', 'Apr-26', '26-Dec' — else 0."""
    s = str(label or "").strip().lower()
    for part in s.replace(" ", "-").split("-"):
        if part[:3] in _MON3:
            return _MON3[part[:3]]
    return 0


def _locate_rejobj(top_row: int, grid: list):
    """Find, in the MONTHLY DATA grid: the objective-8 row (1-based Excel row), a
    {month:int -> 1-based column} map, and the FY-total column (or None). Column
    detection is read live so a layout shift can't misplace the write."""
    month_col, obj_row, fy_col = {}, None, None
    for ri, row in enumerate(grid):
        # header row = the one with the most month labels
        hits = {}
        for ci, cell in enumerate(row):
            mm = _hdr_month(cell)
            if mm:
                hits[mm] = ci + 1          # 1-based column
        if len(hits) >= len(month_col):
            if len(hits) > len(month_col):
                month_col = hits
                for ci, cell in enumerate(row):
                    lc = str(cell or "").strip().lower()
                    if "fy" in lc and "total" in lc:
                        fy_col = ci + 1
        # objective-8 row: column B text
        b = str(row[1] if len(row) > 1 else "").lower()
        if "rejection at final" in b:
            obj_row = top_row + ri
    return obj_row, month_col, fy_col


def _sap_line(machname: str) -> str:
    m = (machname or "").upper()
    if "SHEAR" in m:
        return "Shearing"
    if "CTL" in m:
        return "CTL"
    return ""


async def _sap_pieces_by_month(year: int) -> dict:
    """{month:int -> produced pieces (Shearing+CTL)} from the SAP line feed.
    Completed lines only (L_U_Status='C'), scrap output excluded."""
    out = defaultdict(int)
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(DPR_LINES_CSV)
        r.raise_for_status()
        text = r.text
    for row in csv.DictReader(io.StringIO(text)):
        if not _sap_line(row.get("L_U_MachName")):
            continue
        if (row.get("L_U_Status") or "") != "C":
            continue
        desc = (str(row.get("L_U_OPDesrp") or "") + str(row.get("L_U_OPItem") or "")
                + str(row.get("L_U_OPType") or "")).upper()
        if "SCRAP" in desc:
            continue
        d = str(row.get("L_U_ProdDate") or "")
        if len(d) < 7 or d[:4] != str(year):
            continue
        try:
            mm = int(d[5:7])
        except ValueError:
            continue
        out[mm] += int(_num(row.get("L_U_OutPcs")) or 0)
    return out


REJOBJ_SOURCE = "Pre-Dispatch Inspection Report (BSCQMS-PRD-009)"


@router.get("/rejection-objective")
async def rejection_objective(token: str = Query(default=""),
                              year: int = Query(default=0),
                              write: int = Query(default=0),
                              fix_source: int = Query(default=0)):
    """Compute (and optionally write) the final-inspection rejection objective row.
    Auth by AGENT_TOKEN so it can run unattended from a scheduled job."""
    if not (AGENT_TOKEN and token == AGENT_TOKEN):
        raise HTTPException(status_code=403, detail="bad token")
    y = year or date.today().year
    d1, d2 = date(y, 1, 1), date(y, 12, 31)

    # Basis: rejected pieces / sheets processed per month, Shearing.
    rej = defaultdict(int)        # month -> rejected pieces
    lot = defaultdict(int)        # month -> sheets processed
    for tbl, dcol in (("shearing_inspection", "log_date"),):
        rows = await db.fetch(
            f"SELECT {dcol} AS d, payload FROM {tbl} WHERE {dcol} BETWEEN $1 AND $2", d1, d2)
        for r in rows:
            mstr = _month(r["d"])
            if not mstr:
                continue
            mm = int(mstr[5:7])
            rj, sh = _rej_sheets(r["payload"])
            rej[mm] += rj
            lot[mm] += sh

    months = []
    for mm in range(1, 13):
        rj, pc = int(rej.get(mm, 0)), int(lot.get(mm, 0))
        # every month shows a figure: 0% when there are no rejections (NIL), even if no lots
        pct = (rj / pc) if pc else 0.0
        calc = round(pct * 100, 2)
        final = REJOBJ_FINAL.get(y, {}).get(mm)
        months.append({"month": mm, "rejected": rj, "sheets_processed": pc, "calculated_pct": calc,
                       "pct": calc if final is None else final})

    if write == 9:        # debug: show what Graph returns + how detection maps it
        gtok = await graph.get_token()
        grid = await graph.range_text_drive(
            gtok, REJOBJ_DRIVE, REJOBJ_ITEM, REJOBJ_SHEET, "A1:S14")
        obj_row, month_col, fy_col = _locate_rejobj(1, grid)
        hdr = next((row for row in grid if sum(1 for c in row if _hdr_month(c)) >= 6), [])
        return _json({"debug": True, "obj_row": obj_row, "fy_col": fy_col,
                      "month_col": month_col, "header_row": hdr,
                      "row13": grid[12] if len(grid) > 12 else None})

    wrote = None
    if write == 1:
        gtok = await graph.get_token()
        # explicit-address read within the used range (reading past it shifts the grid's
        # column origin on Graph, so keep the address inside the populated rows).
        grid = await graph.range_text_drive(
            gtok, REJOBJ_DRIVE, REJOBJ_ITEM, REJOBJ_SHEET, "A1:S14")
        obj_row, month_col, fy_col = _locate_rejobj(1, grid)
        if not obj_row or len(month_col) < 12:
            raise HTTPException(status_code=500,
                                detail=f"layout check failed (row={obj_row}, months={len(month_col)})")
        # The workbook covers ONE year. On 1-Jan-2027 the daily job moved to 2027 and wrote 0%
        # over the whole 2026 row, so never write a year the sheet's headers do not show.
        wb_year = _hdr_year(grid)
        if wb_year != y:
            return _json({"ok": True, "build": ANALYSIS_BUILD, "year": y, "months": months,
                          "wrote": None,
                          "skipped": f"workbook is for {wb_year or 'an unknown year'}, not {y}"})
        # month_col / fy_col are 1-based column numbers; graph.col_letter is 0-based.
        def _L(col1: int) -> str:
            return graph.col_letter(col1 - 1)
        pct_by_m = {m["month"]: m["pct"] for m in months}
        cmin, cmax = min(month_col.values()), max(month_col.values())
        col2m = {c: mm for mm, c in month_col.items()}
        rowvals = []
        for c in range(cmin, cmax + 1):
            p = pct_by_m.get(col2m.get(c))
            rowvals.append((p / 100.0) if p is not None else "")
        addr = f"{_L(cmin)}{obj_row}:{_L(cmax)}{obj_row}"
        await graph.update_range_drive(gtok, REJOBJ_DRIVE, REJOBJ_ITEM, REJOBJ_SHEET, addr, [rowvals])
        wrote = {"row": obj_row, "range": addr}
        if fy_col:                           # keep the FY-total cell a live SUM, never a value
            fcell = f"{_L(fy_col)}{obj_row}"
            await graph.set_formulas_drive(gtok, REJOBJ_DRIVE, REJOBJ_ITEM, REJOBJ_SHEET,
                                           fcell, [[f'=IF(COUNT({addr})=0,"",SUM({addr}))']])
            wrote["fy"] = fcell
            if fix_source:                   # restore SOURCE / RESP / FREQUENCY labels
                mcell = f"{_L(fy_col + 1)}{obj_row}:{_L(fy_col + 3)}{obj_row}"
                await graph.update_range_drive(
                    gtok, REJOBJ_DRIVE, REJOBJ_ITEM, REJOBJ_SHEET,
                    mcell, [[REJOBJ_SOURCE, "QA", "Monthly"]])
                wrote["meta"] = mcell

    return _json({"ok": True, "build": ANALYSIS_BUILD, "year": y,
                  "basis": "rejected pieces / sheets processed, Shearing",
                  "months": months, "wrote": wrote})
