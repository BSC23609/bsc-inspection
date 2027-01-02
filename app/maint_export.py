"""Build the Maintenance Log / Machine History Card workbook from the app's own
recorded data (maint_logs + maint_breakdowns), in the Bharat Steel "Machine
History Card" layout: README, DASHBOARD, LOG (master log), one two-pane Machine
History Card per machine (identity + KPI tiles + record log on the left, a
monthly-trend table on the right), plus Machines, Calendar and Lists.

Values are computed in Python (no Excel formulas) so the saved file is correct
the moment it opens. Only the PRESENTATION is defined here — the data logic
(which jobs/breakdowns become rows, and how hours are measured) lives in
`_events` / `_summary` and is unchanged."""
import io
import re
import calendar as _cal
from datetime import datetime, date, time, timedelta, timezone
from collections import defaultdict

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.formatting.rule import DataBarRule, ColorScaleRule

from . import maint_correct

# ---- Bharat Steel "Machine History Card" palette (matches the master template) ----
NAVY = "1F3864"        # title bands, KPI label strips, table headers
BLUE = "2E5496"        # section bands (ANALYSIS / RECORD LOG / MONTHLY TREND)
LIGHTBLUE = "D9E1F2"   # machine-number chip
GREY = "F2F2F2"        # KPI value tiles, trend data, alternate record rows
DOCGREY = "D9D9D9"     # doc-control chips
ORANGE = "C55A11"      # TOTAL row in the monthly-trend table
YELLOW = "FFF2CC"      # manual fill-in fields (capacity, mfg/purchase)
GREEN = "E2EFDA"
LINE = "BFBFBF"

SHIFT_HRS = 9          # single shift, 09:00-19:00 working window
SHIFT_START = time(9, 0)
SHIFT_END = time(19, 0)

CAT_BD = "Breakdown Maintenance"
CAT_SCHED = "Scheduled Preventive Maintenance"
CAT_UNSCHED = "Unscheduled Preventive Maintenance"

TITLE_FONT = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
BAND_FONT = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
HEAD_FONT = Font(name="Calibri", size=9, bold=True, color="FFFFFF")
LBL_FONT = Font(name="Calibri", size=9, bold=True, color="404040")
IDLBL_FONT = Font(name="Calibri", size=9, bold=True, color="000000")
NAME_FONT = Font(name="Calibri", size=10, bold=True, color="2E75B6")
CHIP_FONT = Font(name="Calibri", size=10, bold=True, color="1F3864")
KPI_FONT = Font(name="Calibri", size=13, bold=True, color="1F3864")
VAL_FONT = Font(name="Calibri", size=10)
BODY_FONT = Font(name="Calibri", size=9)
DOC_FONT = Font(name="Calibri", size=9, bold=True, color="404040")
TOTAL_FONT = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
TOTVAL_FONT = Font(name="Calibri", size=10, bold=True, color="1F3864")

CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)
_thin = Side(style="thin", color=LINE)
BORDER = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)


def _fill(hexc):
    return PatternFill("solid", fgColor=hexc)


def _hrs(start, end):
    """Hours between two datetimes, rounded to 2 dp; None if either missing."""
    if not start or not end:
        return None
    try:
        return round((end - start).total_seconds() / 3600.0, 2)
    except Exception:
        return None


def _work_hrs(start, end, holidays):
    """Breakdown downtime counting only the plant working window (09:00-19:00) on
    working days - Sundays and dates in `holidays` (ISO strings) contribute 0."""
    if not start or not end:
        return None
    try:
        if end <= start:
            return 0.0
    except Exception:
        return None
    holidays = holidays or set()
    total = 0.0
    day = start.date()
    last = end.date()
    while day <= last:
        if not (day.weekday() == 6 or day.isoformat() in holidays):
            ws = datetime.combine(day, SHIFT_START, tzinfo=start.tzinfo)
            we = datetime.combine(day, SHIFT_END, tzinfo=start.tzinfo)
            s = start if start > ws else ws
            e = end if end < we else we
            if e > s:
                total += (e - s).total_seconds() / 3600.0
        day = day + timedelta(days=1)
    return round(total, 2)


# Stored timestamps are TIMESTAMPTZ (UTC). Convert to IST (UTC+5:30, no DST).
IST = timezone(timedelta(hours=5, minutes=30))


def _d(v):
    if isinstance(v, datetime):
        if v.tzinfo is not None:
            try:
                return v.astimezone(IST)
            except Exception:
                return v
        return v
    return None


def _datepart(v):
    v = _d(v)
    return v.date() if v else None


def _timepart(v):
    v = _d(v)
    return v.strftime("%H:%M") if v else ""


def _month(v):
    v = _datepart(v)
    return v.strftime("%b-%y") if v else ""


def _names(ids, emp_by):
    out = []
    for i in (ids or []):
        e = emp_by.get(i)
        if e:
            out.append(e)
    return ", ".join(out)


def _sheet_name(code, name):
    base = f"{(code or '').replace('/', '-')} {(name or '')}".strip()
    base = re.sub(r"[\\/?*\[\]:]", "-", base)
    return base[:31] or "SHEET"


def _working_days(y, m, holidays):
    """Days in month y-m that are not Sundays and not in `holidays` (ISO strings)."""
    holidays = holidays or set()
    n = _cal.monthrange(y, m)[1]
    cnt = 0
    for d in range(1, n + 1):
        dt = date(y, m, d)
        if dt.weekday() != 6 and dt.isoformat() not in holidays:
            cnt += 1
    return cnt


def _months_span(events):
    """Ordered list of (first-of-month date, 'Mon-YY') from the earliest event month
    to the latest. Empty -> the current IST month alone."""
    today = datetime.now(IST).date()
    cap = date(today.year, today.month, 1)   # don't show months beyond the current one
    ds = [_datepart(e["dt"]) for e in events if e.get("dt")]
    ds = [d for d in ds if d]
    if not ds:
        return [(cap, cap.strftime("%b-%y"))]
    lo = min(ds)
    hi = min(max(ds), cap)
    if hi < lo:
        hi = lo
    out = []
    y, m = lo.year, lo.month
    while (y, m) <= (hi.year, hi.month):
        d0 = date(y, m, 1)
        out.append((d0, d0.strftime("%b-%y")))
        m += 1
        if m > 12:
            m = 1; y += 1
    return out


# ------------------------------------------------------------------ events
def _events(logs, breakdowns, assets, employees, holidays=None):
    """Normalise PM completions + breakdowns into one list of log dicts."""
    a_by = {a["id"]: a for a in assets}
    emp_by = {e["id"]: (e.get("name") or e.get("emp_no") or f"#{e['id']}") for e in employees}
    ev = []

    for b in breakdowns:
        a = a_by.get(b.get("asset_id")) or {}
        raised = _d(b.get("raised_at"))
        closed = _d(b.get("closed_at"))
        ag = b.get("assignees")
        if isinstance(ag, str):
            try:
                import json as _j
                ag = _j.loads(ag)
            except Exception:
                ag = []
        who = _names(ag, emp_by) or (emp_by.get(b.get("assignee_emp_id")) or b.get("reported_by") or "")
        ev.append({
            "dt": raised, "code": a.get("code", ""), "name": a.get("name", ""),
            "asset_id": b.get("asset_id"),
            "desc": (b.get("problem") or "").strip() or "Breakdown",
            "start": _timepart(raised), "end": _timepart(closed),
            "hrs": _work_hrs(raised, closed, holidays),
            "category": (CAT_UNSCHED
                         if str(b.get("wo_type") or "").strip().lower().startswith("unscheduled")
                         else CAT_BD),
            "by": who, "action": (b.get("resolution") or b.get("remarks") or "").strip(),
            "status": "Completed" if (b.get("status") == "closed" or closed) else "Pending",
            "is_breakdown": True,
        })

    pm_latest = {}
    for l in logs:
        done = _d(l.get("done_at"))
        if not done:
            continue
        a = a_by.get(l.get("asset_id")) or {}
        st = (l.get("status") or "").strip()
        key = (l.get("asset_id"), done.date())
        sa = _d(l.get("started_at"))
        ea = _d(l.get("ended_at"))
        rec = {
            "dt": done, "code": a.get("code", ""), "name": a.get("name", ""),
            "asset_id": l.get("asset_id"),
            "desc": "Preventive maintenance checklist",
            "start": _timepart(sa), "end": _timepart(ea), "hrs": _hrs(sa, ea),
            "category": CAT_SCHED,
            "by": emp_by.get(l.get("done_by_emp_id")) or (l.get("done_by") or ""),
            "action": (l.get("remarks") or "").strip() or "Checklist completed",
            "status": "Completed" if st in ("", "done", "completed", "ok") else st.title(),
            "is_breakdown": False,
        }
        prev = pm_latest.get(key)
        if prev is None or done >= prev["dt"]:
            pm_latest[key] = rec
    ev.extend(pm_latest.values())

    ev = [e for e in ev if e["dt"]]
    ev.sort(key=lambda e: e["dt"])
    return ev


def _summary(events):
    bd = [e for e in events if e["is_breakdown"]]
    sched = [e for e in events if e["category"] == CAT_SCHED]
    unsched = [e for e in events if e["category"] == CAT_UNSCHED]
    pm = [e for e in events if not e["is_breakdown"]]
    bd_hrs = round(sum(e["hrs"] or 0 for e in bd), 2)
    pm_hrs = round(sum(e["hrs"] or 0 for e in pm), 2)
    down = round(sum(e["hrs"] or 0 for e in events), 2)
    by_machine = defaultdict(float)
    for e in events:
        by_machine[e["code"] or e["name"]] += (e["hrs"] or 0)
    worst = max(by_machine, key=by_machine.get) if by_machine and max(by_machine.values()) > 0 else "-"
    _now = datetime.now(IST)
    last = max((e["dt"] for e in events if e["dt"] and e["dt"] <= _now), default=None)
    return {
        "jobs": len(events), "breakdowns": len(bd), "bd_hrs": bd_hrs,
        "sched_pm": len(sched), "unsched_pm": len(unsched), "pm_jobs": len(pm),
        "pm_hrs": pm_hrs, "down": down,
        "avg_hrs_bd": round(bd_hrs / len(bd), 2) if bd else 0,
        "worst": worst, "last": last,
    }


def _month_trend(mine, months, holidays):
    """Per-month trend rows for one machine's events.
    Returns list of dicts keyed month, wdays, avail, bd_cnt, bd_hrs, pm_hrs, down, pct."""
    by = defaultdict(lambda: {"bd_cnt": 0, "bd_hrs": 0.0, "pm_hrs": 0.0, "down": 0.0})
    for e in mine:
        m = _month(e["dt"])
        h = e["hrs"] or 0
        rec = by[m]
        rec["down"] += h
        if e["is_breakdown"]:
            rec["bd_cnt"] += 1
            rec["bd_hrs"] += h
        else:
            rec["pm_hrs"] += h
    rows = []
    for d0, label in months:
        wd = _working_days(d0.year, d0.month, holidays)
        avail = wd * SHIFT_HRS
        r = by.get(label, {"bd_cnt": 0, "bd_hrs": 0.0, "pm_hrs": 0.0, "down": 0.0})
        pct = (r["down"] / avail) if avail else 0
        rows.append({"month": label, "wdays": wd, "avail": avail,
                     "bd_cnt": r["bd_cnt"], "bd_hrs": round(r["bd_hrs"], 2),
                     "pm_hrs": round(r["pm_hrs"], 2), "down": round(r["down"], 2),
                     "pct": pct})
    return rows


# ------------------------------------------------------------------ styling helpers
def _band(ws, row, col1, col2, text, fill=NAVY, font=BAND_FONT, height=None):
    ws.merge_cells(start_row=row, start_column=col1, end_row=row, end_column=col2)
    c = ws.cell(row, col1, text)
    c.fill = _fill(fill); c.font = font; c.alignment = CENTER
    if height:
        ws.row_dimensions[row].height = height


def _tiles(ws, lab_row, labels, values, groups, nf="0"):
    """Draw KPI tiles: each (start_col, span) in `groups` gets a navy label (lab_row)
    and a grey value (lab_row+1), both merged across the span."""
    for (c0, span), lab, val in zip(groups, labels, values):
        ws.merge_cells(start_row=lab_row, start_column=c0, end_row=lab_row, end_column=c0 + span - 1)
        lc = ws.cell(lab_row, c0, lab)
        lc.fill = _fill(NAVY); lc.font = HEAD_FONT; lc.alignment = CENTER; lc.border = BORDER
        ws.merge_cells(start_row=lab_row + 1, start_column=c0, end_row=lab_row + 1, end_column=c0 + span - 1)
        vc = ws.cell(lab_row + 1, c0, val)
        vc.fill = _fill(GREY); vc.font = KPI_FONT; vc.alignment = CENTER; vc.border = BORDER
        if isinstance(val, (int, float)):
            vc.number_format = nf


def _thead(ws, row, headers, start=1, fill=NAVY, font=HEAD_FONT):
    for i, h in enumerate(headers, start):
        c = ws.cell(row, i, h)
        c.fill = _fill(fill); c.font = font; c.alignment = CENTER; c.border = BORDER


# ------------------------------------------------------------------ LOG
def _log_sheet(ws, events):
    cols = ["SI.NO", "DATE", "MAC. NO.", "MACHINE NAME", "DESCRIPTION OF PROBLEM / WORK",
            "START TIME", "END TIME", "TOTAL HRS", "CATEGORY", "ATTENDED BY",
            "ACTION TAKEN", "STATUS", "MONTH"]
    widths = [7, 12, 12, 26, 38, 10, 10, 9, 24, 18, 34, 12, 9]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    _band(ws, 1, 1, len(cols), "MASTER MAINTENANCE LOG  —  Bharat Steel (Chennai) Pvt. Ltd.",
          NAVY, TITLE_FONT, height=24)
    ws.cell(2, 1, "Every completed maintenance job and breakdown. Auto-generated daily from the QMS maintenance module — one row per job.").font = Font(size=8, italic=True, color="808080")
    ws.cell(3, 1, "TOTAL HRS = breakdown downtime inside the 09:00–19:00 working window (Sundays & holidays skipped); PM hours = actual start→end.").font = Font(size=8, italic=True, color="808080")
    hr = 5
    _thead(ws, hr, cols)
    r = hr + 1
    for n, e in enumerate(events, 1):
        vals = [n, _datepart(e["dt"]), e["code"], e["name"], e["desc"], e["start"], e["end"],
                e["hrs"] if e["hrs"] is not None else "", e["category"], e["by"], e["action"],
                e["status"], _month(e["dt"])]
        for i, v in enumerate(vals, 1):
            cell = ws.cell(r, i, v)
            cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = CENTER if i in (1, 2, 3, 6, 7, 8, 12, 13) else LEFT
            if i == 2 and isinstance(v, date):
                cell.number_format = "dd-mmm-yy"
            if i == 8 and isinstance(v, (int, float)):
                cell.number_format = "0.0"
        if (r - hr) % 2 == 0:
            for i in range(1, len(cols) + 1):
                if ws.cell(r, i).fill.patternType is None:
                    ws.cell(r, i).fill = _fill(GREY)
        if e["is_breakdown"]:
            ws.cell(r, 9).fill = _fill(YELLOW)
        r += 1
    ws.freeze_panes = f"A{hr+1}"
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(cols))}{max(hr, r-1)}"


# ------------------------------------------------------------------ CATEGORY SHEETS
def _cat_sheet(ws, events, category, prod, title):
    """One category (Breakdown or Unscheduled PM) with START/END corrected against actual
    SAP production windows (maint_correct). Same layout as LOG; duplicate rows removed."""
    cols = ["SI.NO", "DATE", "MAC. NO.", "MACHINE NAME", "DESCRIPTION OF PROBLEM / WORK",
            "START TIME", "END TIME", "TOTAL HRS", "CATEGORY", "ATTENDED BY",
            "ACTION TAKEN", "STATUS", "MONTH"]
    widths = [7, 12, 12, 26, 38, 10, 10, 9, 24, 18, 34, 12, 9]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    _band(ws, 1, 1, len(cols), title, NAVY, TITLE_FONT, height=24)
    ws.cell(2, 1, ("Auto-generated daily from the QMS maintenance module. START/END corrected against actual SAP "
                   "production time (Coil In→Coil OUT) for M/C-001 CTL-1, M/C-002 CTL-2, M/C-015 Shearing; other "
                   "machines unchanged. One row per job; duplicates removed.")
            ).font = Font(size=8, italic=True, color="808080")
    ws.cell(3, 1, ("Corrected time keeps the same duration and is moved to the nearest idle gap when production was "
                   "NOT running (09:00–19:00). Amber START/END = time corrected. '(+1d)' = ends next day.")
            ).font = Font(size=8, italic=True, color="808080")
    hr = 5
    _thead(ws, hr, cols)
    r = hr + 1
    seen = set()
    rows_out = sorted((e for e in events if e["category"] == category), key=lambda e: e["dt"])
    n = 0
    for e in rows_out:
        key = (_datepart(e["dt"]), e["code"], (e["desc"] or "").strip(), e["start"], e["end"],
               (e["by"] or "").strip(), (e["action"] or "").strip(), e["status"])
        if key in seen:
            continue
        seen.add(key)
        n += 1
        c = maint_correct.correct(prod or {}, e["code"], e["dt"], e["start"], e["end"])
        start_v = c["start"] or e["start"]
        end_v = c["end"] or e["end"]
        vals = [n, _datepart(e["dt"]), e["code"], e["name"], e["desc"], start_v, end_v,
                e["hrs"] if e["hrs"] is not None else "", e["category"], e["by"], e["action"],
                e["status"], _month(e["dt"])]
        for i, v in enumerate(vals, 1):
            cell = ws.cell(r, i, v)
            cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = CENTER if i in (1, 2, 3, 6, 7, 8, 12, 13) else LEFT
            if i == 2 and isinstance(v, date):
                cell.number_format = "dd-mmm-yy"
            if i == 8 and isinstance(v, (int, float)):
                cell.number_format = "0.0"
        if (r - hr) % 2 == 0:
            for i in range(1, len(cols) + 1):
                if ws.cell(r, i).fill.patternType is None:
                    ws.cell(r, i).fill = _fill(GREY)
        if c["changed"]:
            ws.cell(r, 6).fill = _fill("FFE699")
            ws.cell(r, 7).fill = _fill("FFE699")
        r += 1
    ws.freeze_panes = f"A{hr+1}"
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(cols))}{max(hr, r-1)}"


# ------------------------------------------------------------------ DASHBOARD
def _db_total(ws, row, c0, vals, nf_map=None):
    """Orange 'TOTAL' cell at c0, grey bold values across."""
    tc = ws.cell(row, c0, "TOTAL"); tc.fill = _fill(ORANGE); tc.font = TOTAL_FONT
    tc.alignment = CENTER; tc.border = BORDER
    for j, v in enumerate(vals, 1):
        cell = ws.cell(row, c0 + j, v); cell.fill = _fill(GREY); cell.font = TOTVAL_FONT
        cell.alignment = CENTER; cell.border = BORDER
        if nf_map and (j in nf_map):
            cell.number_format = nf_map[j]


def _bars(ws, col, r1, r2, color):
    ws.conditional_formatting.add(f"{col}{r1}:{col}{r2}",
        DataBarRule(start_type="num", start_value=0, end_type="max", color=color))


def _scale(ws, col, r1, r2):
    ws.conditional_formatting.add(f"{col}{r1}:{col}{r2}",
        ColorScaleRule(start_type="min", start_color="63BE7B",
                       mid_type="percentile", mid_value=50, mid_color="FFEB84",
                       end_type="max", end_color="F8696B"))


def _dashboard(ws, events, assets, months, holidays):
    widths = {"A": 10, "B": 16, "C": 13, "D": 17, "E": 14, "F": 14, "G": 14, "H": 11,
              "I": 3, "J": 10, "K": 28, "L": 8, "M": 12, "N": 10, "O": 11, "P": 9}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    _band(ws, 1, 1, 16, "BHARAT STEEL CHENNAI  —  MAINTENANCE DASHBOARD", NAVY, TITLE_FONT, height=24)
    ws.cell(2, 1, "All figures come from the LOG. Monthly tables cover the active months; refreshed automatically every day.").font = Font(size=8, italic=True, color="808080")

    s = _summary(events)
    bdm = defaultdict(lambda: [0, 0.0])
    for e in events:
        if e["category"] == CAT_BD:
            m = _month(e["dt"]); bdm[m][0] += 1; bdm[m][1] += (e["hrs"] or 0)
    peak = max(bdm, key=lambda k: bdm[k][0]) if bdm else "-"

    kpis = [("TOTAL JOBS LOGGED", s["jobs"]), ("TOTAL BREAKDOWNS", s["breakdowns"]),
            ("TOTAL B/D HOURS", s["bd_hrs"]), ("PM JOBS", s["pm_jobs"]),
            ("PM HOURS", s["pm_hrs"]), ("TOTAL DOWNTIME HRS", s["down"]),
            ("WORST MACHINE", s["worst"]), ("PEAK B/D MONTH", peak)]
    _tiles(ws, 4, [k[0] for k in kpis], [k[1] for k in kpis],
           [(c, 2) for c in range(1, 16, 2)], nf="0.0")
    ws.row_dimensions[4].height = 22; ws.row_dimensions[5].height = 22
    ws.freeze_panes = "A6"

    active = sum(1 for a in assets if a.get("active", True)) or 1
    # per-month aggregates
    md = []
    for d0, label in months:
        wd = _working_days(d0.year, d0.month, holidays); avail = wd * SHIFT_HRS; fleet = avail * active
        bd_c = bd_h = sp_h = up_h = 0.0
        for e in events:
            if _month(e["dt"]) != label:
                continue
            h = e["hrs"] or 0
            if e["category"] == CAT_BD:
                bd_c += 1; bd_h += h
            elif e["category"] == CAT_UNSCHED:
                up_h += h
            else:
                sp_h += h
        down = bd_h + sp_h + up_h
        md.append({"m": label, "bd_c": int(bd_c), "bd_h": round(bd_h, 2), "sp_h": round(sp_h, 2),
                   "up_h": round(up_h, 2), "down": round(down, 2), "avail": avail, "fleet": fleet,
                   "bdpct": (bd_h / avail) if avail else 0, "opct": (down / fleet) if fleet else 0})

    # ---------- LEFT: SECTION 1 — BREAKDOWN TREND ----------
    _band(ws, 7, 1, 5, "SECTION 1  —  BREAKDOWN TREND", BLUE)
    _thead(ws, 8, ["MONTH", "NO. OF BREAKDOWNS", "TOTAL B/D HRS", "AVG HRS / BREAKDOWN", "BREAKDOWN %"])
    r = 9
    for x in md:
        avg = (x["bd_h"] / x["bd_c"]) if x["bd_c"] else 0
        row = [x["m"], x["bd_c"], x["bd_h"], round(avg, 2), x["bdpct"]]
        for i, v in enumerate(row, 1):
            cell = ws.cell(r, i, v); cell.font = BODY_FONT; cell.alignment = CENTER; cell.border = BORDER
            if i in (3, 4):
                cell.number_format = "0.0"
            if i == 5:
                cell.number_format = "0.0%"
        r += 1
    s1_last = r - 1
    _db_total(ws, r, 1, [s["breakdowns"], s["bd_hrs"],
                         round(s["bd_hrs"] / s["breakdowns"], 2) if s["breakdowns"] else 0,
                         (sum(x["bd_h"] for x in md) / sum(x["avail"] for x in md)) if md else 0],
              nf_map={2: "0.0", 3: "0.0", 4: "0.0%"})
    if md:
        _bars(ws, "B", 9, s1_last, "F59D56"); _bars(ws, "C", 9, s1_last, "638EC6"); _scale(ws, "E", 9, s1_last)
    s1_total = r

    # ---------- LEFT: SECTION 2 — OVERALL MACHINE DOWNTIME TREND ----------
    r = s1_total + 2
    _band(ws, r, 1, 8, "SECTION 2  —  OVERALL MACHINE DOWNTIME TREND  (breakdown + preventive)", BLUE)
    _thead(ws, r + 1, ["MONTH", "TOTAL B/D HRS", "SCHED PM HRS", "UNSCHED PM HRS",
                       "TOTAL DOWNTIME HRS", "AVAIL HRS / MACHINE", "FLEET AVAIL HRS", "OVERALL B/D %"])
    rr = r + 2; s2_first = rr
    for x in md:
        row = [x["m"], x["bd_h"], x["sp_h"], x["up_h"], x["down"], x["avail"], x["fleet"], x["opct"]]
        for i, v in enumerate(row, 1):
            cell = ws.cell(rr, i, v); cell.font = BODY_FONT; cell.alignment = CENTER; cell.border = BORDER
            if i in (2, 3, 4, 5):
                cell.number_format = "0.0"
            if i == 8:
                cell.number_format = "0.0%"
        rr += 1
    s2_last = rr - 1
    tot_av = sum(x["avail"] for x in md); tot_fl = sum(x["fleet"] for x in md)
    _db_total(ws, rr, 1, [s["bd_hrs"], round(sum(x["sp_h"] for x in md), 2),
                          round(sum(x["up_h"] for x in md), 2), s["down"], tot_av, tot_fl,
                          (s["down"] / tot_fl) if tot_fl else 0],
              nf_map={1: "0.0", 2: "0.0", 3: "0.0", 4: "0.0", 7: "0.0%"})
    if md:
        _bars(ws, "E", s2_first, s2_last, "638EC6"); _scale(ws, "H", s2_first, s2_last)

    # ---------- RIGHT: SECTION 3 — BY MACHINE ----------
    _band(ws, 7, 10, 15, "SECTION 3  —  BY MACHINE", BLUE)
    _thead(ws, 8, ["MAC. NO.", "MACHINE NAME", "# B/D", "TOTAL B/D HRS", "PM HRS", "TOTAL HRS"], start=10)
    rr = 9; m3_first = rr
    tb_c = tb_h = tp_h = tt_h = 0.0
    for a in sorted(assets, key=lambda x: str(x.get("code") or "")):
        mine = [e for e in events if e.get("asset_id") == a["id"]]
        bc = sum(1 for e in mine if e["category"] == CAT_BD)
        bh = round(sum(e["hrs"] or 0 for e in mine if e["category"] == CAT_BD), 2)
        ph = round(sum(e["hrs"] or 0 for e in mine if e["category"] != CAT_BD), 2)
        th = round(bh + ph, 2)
        tb_c += bc; tb_h += bh; tp_h += ph; tt_h += th
        vals = [a.get("code", ""), a.get("name", ""), bc, bh, ph, th]
        for i, v in enumerate(vals, 10):
            cell = ws.cell(rr, i, v); cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = LEFT if i == 11 else CENTER
            if i in (13, 14, 15):
                cell.number_format = "0.0"
        rr += 1
    m3_last = rr - 1
    _db_total(ws, rr, 10, ["", tb_c, round(tb_h, 2), round(tp_h, 2), round(tt_h, 2)],
              nf_map={3: "0.0", 4: "0.0", 5: "0.0"})
    ws.cell(rr, 11, "").fill = _fill(GREY); ws.cell(rr, 11).border = BORDER
    if m3_last >= m3_first:
        _bars(ws, "L", m3_first, m3_last, "F59D56"); _bars(ws, "M", m3_first, m3_last, "638EC6")
        _bars(ws, "N", m3_first, m3_last, "A9D08E"); _bars(ws, "O", m3_first, m3_last, "638EC6")

    # ---------- RIGHT: SECTION 4 — JOBS BY TECHNICIAN ----------
    tech = defaultdict(lambda: [0, 0, 0.0])   # jobs, breakdowns, hours
    for e in events:
        names = [x.strip() for x in str(e.get("by") or "").replace(";", ",").split(",") if x.strip()]
        for nm in names:
            t = tech[nm]; t[0] += 1
            if e["category"] == CAT_BD:
                t[1] += 1
            t[2] += (e["hrs"] or 0)
    r4 = rr + 2
    _band(ws, r4, 10, 13, "SECTION 4  —  JOBS BY TECHNICIAN", BLUE)
    _thead(ws, r4 + 1, ["TECHNICIAN", "JOBS ATTENDED", "BREAKDOWNS", "HOURS"], start=10)
    tr = r4 + 2; t4_first = tr
    for nm, (j, b, h) in sorted(tech.items(), key=lambda kv: -kv[1][0]):
        vals = [nm, j, b, round(h, 2)]
        for i, v in enumerate(vals, 10):
            cell = ws.cell(tr, i, v); cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = LEFT if i == 10 else CENTER
            if i == 13:
                cell.number_format = "0.0"
        tr += 1
    if tr > t4_first:
        _bars(ws, "K", t4_first, tr - 1, "638EC6"); _bars(ws, "M", t4_first, tr - 1, "F59D56")
    ws.cell(tr + 1, 10, "A job attended by two people counts once for each, so these columns can add to more than the fleet total.").font = Font(size=8, italic=True, color="808080")


# ------------------------------------------------------------------ CARD
def _card(ws, asset, events, months, holidays):
    code = asset.get("code", ""); name = asset.get("name", "")
    widths = {"A": 7, "B": 12, "C": 15, "D": 9, "E": 9, "F": 13, "G": 9, "H": 9, "I": 9,
              "J": 18, "K": 9, "L": 9, "M": 11, "N": 26, "O": 20, "P": 5, "Q": 2,
              "R": 11, "S": 10, "T": 11, "U": 10, "V": 11, "W": 10, "X": 12, "Y": 10}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    # ---- title + doc control ----
    _band(ws, 1, 1, 12, "MACHINE HISTORY CARD  /  BREAKDOWN & MAINTENANCE RECORD", NAVY, TITLE_FONT, height=24)
    for col, txt in ((13, "BSCQMS-PRD-004/1"), (14, "REVISION : 0"), (15, "DTD 01-Jul-25")):
        c = ws.cell(1, col, txt); c.fill = _fill(DOCGREY); c.font = DOC_FONT; c.alignment = CENTER; c.border = BORDER
    # ---- identity block (rows 3-4) ----
    ws.row_dimensions[3].height = 30; ws.row_dimensions[4].height = 30

    def idlabel(row, col, text):
        c = ws.cell(row, col, text); c.font = IDLBL_FONT; c.alignment = LEFT

    idlabel(3, 1, "MACHINE NAME")
    ws.merge_cells("B3:E3"); nc = ws.cell(3, 2, name); nc.font = NAME_FONT; nc.alignment = LEFT
    idlabel(3, 6, "MACHINE NUMBER")
    gc = ws.cell(3, 7, code); gc.fill = _fill(LIGHTBLUE); gc.font = CHIP_FONT; gc.alignment = CENTER; gc.border = BORDER
    idlabel(3, 9, "MOTOR CAPACITY")
    ws.merge_cells("J3:L3"); mc = ws.cell(3, 10, ""); mc.fill = _fill(YELLOW); mc.border = BORDER
    idlabel(3, 13, "MACHINE CAPACITY")
    ws.merge_cells("N3:O3"); cc = ws.cell(3, 14, asset.get("notes", "") or ""); cc.fill = _fill(YELLOW); cc.border = BORDER; cc.alignment = LEFT
    idlabel(4, 1, "MONTH / YEAR OF MFG.")
    ws.merge_cells("B4:E4"); ws.cell(4, 2, "").fill = _fill(YELLOW); ws.cell(4, 2).border = BORDER
    idlabel(4, 6, "MAKE")
    ws.merge_cells("G4:H4"); ws.cell(4, 7, asset.get("make", "") or "").font = VAL_FONT; ws.cell(4, 7).alignment = LEFT
    idlabel(4, 9, "SHIFT")
    ws.merge_cells("J4:L4"); ws.cell(4, 10, "Single shift").font = VAL_FONT; ws.cell(4, 10).alignment = LEFT
    idlabel(4, 13, "LOCATION")
    ws.merge_cells("N4:O4"); ws.cell(4, 14, asset.get("location", "") or "").font = VAL_FONT; ws.cell(4, 14).alignment = LEFT

    # ---- analysis band + KPI tiles ----
    mine = [e for e in events if e.get("asset_id") == asset["id"]]
    s = _summary(mine)
    trend = _month_trend(mine, months, holidays)
    _band(ws, 6, 1, 15, "BREAKDOWN & MAINTENANCE ANALYSIS   (calculated live from this machine's log)", BLUE, height=17)
    groups5 = [(1, 3), (4, 3), (7, 3), (10, 3), (13, 3)]
    ws.row_dimensions[7].height = 24; ws.row_dimensions[8].height = 30
    _tiles(ws, 7, ["TOTAL BREAKDOWNS", "TOTAL B/D HOURS", "SCHED. PM JOBS", "UNSCHED. PM JOBS", "PM HOURS"],
           [s["breakdowns"], s["bd_hrs"], s["sched_pm"], s["unsched_pm"], s["pm_hrs"]], groups5, nf="0.0")
    # worst month by downtime
    worst_m = "-"
    if trend:
        wm = max(trend, key=lambda t: t["down"])
        if wm["down"] > 0:
            worst_m = wm["month"]
    active_pcts = [t["pct"] for t in trend if t["down"] > 0]
    avg_pct = (sum(active_pcts) / len(active_pcts)) if active_pcts else 0
    ws.row_dimensions[9].height = 24; ws.row_dimensions[10].height = 22
    _tiles(ws, 9, ["TOTAL DOWNTIME HRS", "AVG HRS / BREAKDOWN", "AVG B/D % (active mths)", "WORST MONTH", "LAST JOB LOGGED"],
           [s["down"], s["avg_hrs_bd"], avg_pct, worst_m,
            s["last"].strftime("%d-%b-%y") if s["last"] else "-"], groups5, nf="0.0")
    # fix number formats for the pct / text tiles on row 10
    ws.cell(10, 7).number_format = "0.0%"   # AVG B/D %

    # ---- monthly trend table (right pane, cols R..Y) ----
    _band(ws, 7, 18, 25, f"MONTHLY TREND  —  {code}", BLUE)
    thdr = ["MONTH", "WORKING DAYS", "AVAILABLE HRS", "B/D COUNT", "TOTAL B/D HRS",
            "PM HRS", "TOTAL DOWNTIME HRS", "B/D %"]
    _thead(ws, 8, thdr, start=18)
    tr = 9
    tot = {"wdays": 0, "avail": 0, "bd_cnt": 0, "bd_hrs": 0.0, "pm_hrs": 0.0, "down": 0.0}
    for t in trend:
        vals = [t["month"], t["wdays"], t["avail"], t["bd_cnt"], t["bd_hrs"], t["pm_hrs"], t["down"], t["pct"]]
        for j, v in enumerate(vals):
            cell = ws.cell(tr, 18 + j, v); cell.font = BODY_FONT; cell.alignment = CENTER; cell.border = BORDER
            cell.fill = _fill(GREY)
            if j in (4, 5, 6):
                cell.number_format = "0.0"
            if j == 7:
                cell.number_format = "0.0%"
        if t["down"] > 0:
            tot["wdays"] += t["wdays"]; tot["avail"] += t["avail"]
        tot["bd_cnt"] += t["bd_cnt"]; tot["bd_hrs"] += t["bd_hrs"]
        tot["pm_hrs"] += t["pm_hrs"]; tot["down"] += t["down"]
        tr += 1
    # TOTAL row
    tc = ws.cell(tr, 18, "TOTAL"); tc.fill = _fill(ORANGE); tc.font = TOTAL_FONT; tc.alignment = CENTER; tc.border = BORDER
    tpct = (tot["down"] / tot["avail"]) if tot["avail"] else 0
    totvals = [tot["wdays"], tot["avail"], tot["bd_cnt"], round(tot["bd_hrs"], 2),
               round(tot["pm_hrs"], 2), round(tot["down"], 2), tpct]
    for j, v in enumerate(totvals):
        cell = ws.cell(tr, 19 + j, v); cell.fill = _fill(GREY); cell.font = TOTVAL_FONT; cell.alignment = CENTER; cell.border = BORDER
        if j in (3, 4, 5):
            cell.number_format = "0.0"
        if j == 6:
            cell.number_format = "0.0%"

    # ---- record log (left pane) ----
    _band(ws, 12, 1, 15, "RECORD LOG FOR THIS MACHINE   —   every job and breakdown on this machine", BLUE, height=18)
    rcols = [(1, 1, "SI.NO"), (2, 1, "DATE"), (3, 4, "BREAKDOWN / MAINTENANCE DETAILS"),
             (7, 1, "FROM"), (8, 1, "TO"), (9, 1, "TOTAL HRS"),
             (10, 3, "CORRECTIVE ACTION TAKEN"), (13, 1, "STATUS"),
             (14, 1, "CATEGORY"), (15, 1, "ATTENDED BY")]
    for c0, span, text in rcols:
        if span > 1:
            ws.merge_cells(start_row=13, start_column=c0, end_row=13, end_column=c0 + span - 1)
        cell = ws.cell(13, c0, text); cell.fill = _fill(NAVY); cell.font = HEAD_FONT; cell.alignment = CENTER; cell.border = BORDER
    r = 14
    for n, e in enumerate(mine, 1):
        shade = ((r - 14) % 2 == 1)
        cells = {
            1: n, 2: _datepart(e["dt"]), 3: e["desc"], 7: e["start"], 8: e["end"],
            9: (e["hrs"] if e["hrs"] is not None else ""), 10: e["action"],
            13: e["status"], 14: e["category"], 15: e["by"],
        }
        for c0, span, _t in rcols:
            if span > 1:
                ws.merge_cells(start_row=r, start_column=c0, end_row=r, end_column=c0 + span - 1)
            v = cells.get(c0, "")
            cell = ws.cell(r, c0, v); cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = CENTER if c0 in (1, 2, 7, 8, 9, 13) else LEFT
            if c0 == 2 and isinstance(v, date):
                cell.number_format = "dd-mmm-yy"
            if c0 == 9 and isinstance(v, (int, float)):
                cell.number_format = "0.0"
            if shade and cell.fill.patternType is None:
                cell.fill = _fill(GREY)
        # fill the hidden merged cells' border/shade across the span
        for c0, span, _t in rcols:
            if span > 1:
                for cc in range(c0 + 1, c0 + span):
                    bcell = ws.cell(r, cc); bcell.border = BORDER
                    if shade and bcell.fill.patternType is None:
                        bcell.fill = _fill(GREY)
        if e["is_breakdown"]:
            ws.cell(r, 14).fill = _fill(YELLOW)
        r += 1
    if not mine:
        ws.cell(14, 1, "No jobs logged for this machine yet.").font = Font(size=9, italic=True, color="808080")
    ws.freeze_panes = "A14"


# ------------------------------------------------------------------ Machines / Calendar / Lists
def _machines_sheet(ws, assets, events):
    for col, w in [("A", 12), ("B", 34), ("C", 30), ("D", 12), ("E", 10)]:
        ws.column_dimensions[col].width = w
    _band(ws, 1, 1, 5, "MACHINE MASTER", NAVY, TITLE_FONT, height=22)
    _thead(ws, 2, ["MAC. NO.", "MACHINE NAME", "HISTORY CARD SHEET", "IN SERVICE?", "RECORDS"])
    counts = defaultdict(int)
    for e in events:
        counts[e.get("asset_id")] += 1
    r = 3
    for a in assets:
        row = [a.get("code", ""), a.get("name", ""), _sheet_name(a.get("code"), a.get("name")),
               "Yes" if a.get("active", True) else "No", counts.get(a["id"], 0)]
        for i, v in enumerate(row, 1):
            cell = ws.cell(r, i, v); cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = LEFT if i in (2, 3) else CENTER
            if (r % 2) == 0:
                cell.fill = _fill(GREY)
        r += 1


def _calendar_sheet(ws, months, holidays):
    for col, w in [("A", 12), ("B", 14), ("C", 14), ("D", 20), ("E", 36)]:
        ws.column_dimensions[col].width = w
    _band(ws, 1, 1, 5, "PLANT CALENDAR  —  working days & available hours", NAVY, TITLE_FONT, height=22)
    ws.cell(2, 1, "Single shift. Working day = any day except Sundays and holidays. Available hrs/machine = working days x shift hours.").font = Font(size=8, italic=True, color="808080")
    ws.cell(4, 1, "SHIFT HOURS PER WORKING DAY").font = LBL_FONT
    ws.cell(4, 3, SHIFT_HRS).font = VAL_FONT
    _thead(ws, 6, ["MONTH", "MONTH START", "WORKING DAYS", "AVAILABLE HRS / MACHINE", "SOURCE OF WORKING DAYS"])
    r = 7
    for d0, label in months:
        wd = _working_days(d0.year, d0.month, holidays)
        row = [label, d0, wd, wd * SHIFT_HRS, "Calculated (days − Sundays − holidays)"]
        for i, v in enumerate(row, 1):
            cell = ws.cell(r, i, v); cell.font = BODY_FONT; cell.border = BORDER
            cell.alignment = LEFT if i == 5 else CENTER
            if i == 2 and isinstance(v, date):
                cell.number_format = "dd-mmm-yy"
            if (r % 2) == 0:
                cell.fill = _fill(GREY)
        r += 1


def _lists_sheet(ws, assets, employees):
    for col, w in [("A", 14), ("B", 36), ("C", 26), ("D", 16)]:
        ws.column_dimensions[col].width = w
    _band(ws, 1, 1, 4, "DROPDOWN SOURCE LISTS", NAVY, TITLE_FONT, height=22)
    _thead(ws, 3, ["MAC. NO.", "CATEGORY", "ATTENDED BY", "STATUS"])
    cats = [CAT_BD, CAT_SCHED, CAT_UNSCHED]
    stats = ["Completed", "Not Completed", "Pending"]
    names = [e.get("name") for e in employees if e.get("name")]
    codes = [a.get("code", "") for a in assets]
    maxr = max(len(codes), len(cats), len(names), len(stats))
    for i in range(maxr):
        vals = [codes[i] if i < len(codes) else "",
                cats[i] if i < len(cats) else "",
                names[i] if i < len(names) else "",
                stats[i] if i < len(stats) else ""]
        for j, v in enumerate(vals, 1):
            cell = ws.cell(4 + i, j, v); cell.font = BODY_FONT; cell.border = BORDER; cell.alignment = LEFT


def _readme(ws):
    ws.column_dimensions["A"].width = 112
    _band(ws, 1, 1, 1, "MAINTENANCE LOG  /  MACHINE HISTORY CARD", NAVY, TITLE_FONT, height=24)
    lines = [
        "",
        "This workbook is generated automatically every day by the Bharat Steel QMS maintenance module",
        "(qms.bharatsteels.in) and saved to OneDrive. Do not type into it by hand — your edits will be",
        "overwritten on the next daily refresh.",
        "",
        "DASHBOARD  — live totals, breakdowns-by-month and downtime-by-machine.",
        "LOG        — every completed maintenance job and breakdown, newest data appended each day.",
        "Per machine— one 'Machine History Card' sheet: identity, KPI tiles, a monthly-trend table and the",
        "             full record log for that machine.",
        "Machines   — the machine master with a record count for each.",
        "Calendar   — working days and available hours per month (drives the trend table).",
        "Lists      — dropdown source lists (machines, categories, technicians, status).",
        "",
        "Source of truth: the maintenance database. To add a record, complete the job in the app",
        "(Maintenance Board → Complete, or a Work Order) — it will appear here on the next refresh.",
    ]
    for i, t in enumerate(lines, 3):
        ws.cell(i, 1, t).font = Font(size=10) if t else BODY_FONT


# Master List of Equipments order (BSCQMS-MST-PRD-001, Rev 01). History-card tabs follow
# the SAME location-wise order as the Reports folders and the master list. Machines not in
# the master list trail, code-ordered. Ordering only — never changes sheet data or names.
_ML_SERIAL = {
    "M-C-001": 1, "M-C-002": 2, "M-C-003": 3, "M-C-004": 4, "M-C-019": 5,
    "EOT-001": 6, "EOT-002": 7, "M-C-015": 8, "M-C-017": 9, "M-C-020": 10,
    "EOT-004": 11, "EOT-006": 12, "M-C-005": 13, "M-C-006": 14, "M-C-007": 15,
    "M-C-008": 16, "EOT-005": 17, "EOT-007": 18, "EOT-008": 19, "EOT-009": 20,
    "EOT-003": 21, "M-C-010": 22, "M-C-011": 23, "M-C-022": 24, "M-C-009": 25,
    "DG-002": 26, "DG-001": 27,
}


def _loc_sort_key(a):
    """Sort a machine to its Master-List location slot. Transformer 800 KVA historically
    filed under M-C-020 maps to M-C-022. Unknown machines trail, ordered by code."""
    code = str(a.get("code") or "")
    name = str(a.get("name") or "")
    sc = re.sub(r'[\\/:*?"<>|]+', "-", code).strip().upper()
    if sc == "M-C-020" and ("transformer" in name.lower() or "800" in name.lower()):
        sc = "M-C-022"
    sl = _ML_SERIAL.get(sc)
    return (0, sl, "") if sl else (1, 9999, sc)


# ------------------------------------------------------------------ main
def build(logs, breakdowns, assets, employees, holidays=None, prod=None) -> bytes:
    assets = [dict(a) for a in assets]
    logs = [dict(l) for l in logs]
    breakdowns = [dict(b) for b in breakdowns]
    employees = [dict(e) for e in employees]
    events = _events(logs, breakdowns, assets, employees, holidays)
    months = _months_span(events)

    wb = openpyxl.Workbook()
    _readme(wb.active); wb.active.title = "README"
    _dashboard(wb.create_sheet("DASHBOARD"), events, assets, months, holidays)
    _log_sheet(wb.create_sheet("LOG"), events)
    _cat_sheet(wb.create_sheet("Breakdown"), events, CAT_BD, prod,
               "BREAKDOWN MAINTENANCE — CORRECTED TIMINGS — Bharat Steel (Chennai) Pvt. Ltd.")
    _cat_sheet(wb.create_sheet("Unscheduled PM"), events, CAT_UNSCHED, prod,
               "UNSCHEDULED PREVENTIVE MAINTENANCE — CORRECTED TIMINGS — Bharat Steel (Chennai) Pvt. Ltd.")
    used = set()
    for a in sorted(assets, key=_loc_sort_key):
        nm = _sheet_name(a.get("code"), a.get("name"))
        base = nm; k = 2
        while nm in used:
            nm = f"{base[:28]}-{k}"; k += 1
        used.add(nm)
        _card(wb.create_sheet(nm), a, events, months, holidays)
    _machines_sheet(wb.create_sheet("Machines"), assets, events)
    _calendar_sheet(wb.create_sheet("Calendar"), months, holidays)
    _lists_sheet(wb.create_sheet("Lists"), assets, employees)

    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()
