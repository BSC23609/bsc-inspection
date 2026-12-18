"""Daily Production Report builder: SAP schedule-execution CSVs -> rows per machine."""
import csv, io, re
from datetime import datetime, date, time, timedelta

MACHINES = [  # (code, sheet name, report title)
    ("MACHINE02 (MDS)", "CTL-2 (01-06 MM)", "DAILY PRODUCTION REPORT CTL-2"),
    ("MACHINE01 (MDS)", "CTL 6-25 MM", "DAILY PRODUCTION REPORT CTL 6-25 MM (MDS)"),
    ("MACHINE15 (MDS)", "SHEARING", "DAILY PRODUCTION REPORT SHEARING 06-25 MM (MDS)"),
]

def _f(x):
    try: return float(x)
    except (TypeError, ValueError): return None

def _d(x):
    if not x: return None
    try: return datetime.strptime(x[:10], "%Y-%m-%d").date()
    except ValueError: return None

def _t(x):
    v = _f(x)
    if v is None: return None
    v = int(v); h, m = divmod(v, 100)
    if 0 <= h < 24 and 0 <= m < 60: return time(h, m)
    return None

def _num(x):
    v = _f(x)
    if v is None: return x or None
    return int(v) if v == int(v) else v

def read_csv(text):
    return list(csv.DictReader(io.StringIO(text)))

def build_rows(lines, so=None, cust=None, slp=None, start=date(2026, 1, 1), end=None):
    so_slp = {r["DocEntry"]: r.get("SlpCode") for r in (so or [])}
    so_num = {r["DocNum"]: r.get("SlpCode") for r in (so or [])}
    card_slp = {r["CardCode"]: r.get("SlpCode") for r in (cust or [])}
    slp_name = {r["SlpCode"]: r["SlpName"] for r in (slp or [])}
    groups = {}
    for r in lines:
        if (r.get("H_Canceled") or "N") == "Y" or (r.get("L_U_Cancel") or "") == "Y":
            continue
        mc = r.get("L_U_MachCode")
        bat = (r.get("L_U_IPBatNo") or "").strip()
        if not bat or bat.upper().startswith("REGROUP"):
            continue  # stock regrouping entries are not production
        groups.setdefault((r["H_DocEntry"], bat), []).append(r)
    out = {m[0]: [] for m in MACHINES}
    for (de, bat), ls in groups.items():
        # a document can carry a stray line on a second machine:
        # the row belongs to the machine on the document's first line
        ls.sort(key=lambda l: int(_f(l.get("L_LineId")) or 0))
        mc = ls[0].get("L_U_MachCode")
        if mc not in out: continue
        # date = first production date inside the report period
        dates = sorted(d for d in (_d(l.get("L_U_ProdDate")) for l in ls) if d)
        dates = [d for d in dates if d >= start] if dates else [_d(ls[0].get("H_U_SDate"))]
        dt = dates[0] if dates else None
        if not dt or dt < start or (end and dt > end): continue
        l0 = ls[0]
        coil = (l0.get("L_U_IPCoilNo") or "").strip()
        batch = bat if (not coil or coil.lower() == bat.lower()) else f"{bat} / {coil}"
        rec, ion = _f(l0.get("L_U_RecStock")), _f(l0.get("L_U_IOnStock"))
        cw = max([v for v in (rec, ion) if v is not None], default=None)
        pq = _f(l0.get("L_U_ProdQty"))
        status = "In Process" if any((l.get("L_U_Status") or "") == "O" for l in ls) else "Completed"
        poc = None
        for l in ls:
            s = so_slp.get(l.get("L_U_SalEntry") or "") or so_num.get(l.get("L_U_SalesNo") or "")
            if s: poc = slp_name.get(s); break
        if not poc:
            # no linked sales order: fall back to the customer's sales employee
            s = card_slp.get((l0.get("H_U_CardCode") or "").strip())
            if s and s != "-1": poc = slp_name.get(s)
        out[mc].append(dict(
            date=dt, grade=(l0.get("L_U_IPGrade") or "").strip() or None,
            thick=_num(l0.get("L_U_IPThick")), width=_num(l0.get("L_U_IPWidth")),
            coil_wt=round(cw, 3) if cw is not None else None,
            plan_qty=round(pq, 3) if pq is not None else None,
            batch=batch, poc=poc, process=status,
            cin=_t(l0.get("L_U_MSTime")), cout=_t(l0.get("L_U_METime")),
            doc=int(de), docnum=(l0.get("H_DocNum") or de), customer=(l0.get("H_U_CardName") or "").strip(),
            kind={"J": "Job work", "T": "Own stock", "O": "Against order"}.get(l0.get("H_U_Type") or "", "Other")))
    for k in out:
        out[k].sort(key=lambda r: (r["date"], r["cin"] or time(0), r["doc"]))
    return out


def clean_open_entries(rows_by_machine):
    """Report-side clean-up of SAP Schedule Execution entries left open:
    - an open entry for a coil that already has a completed entry is a duplicate -> removed
    - every other open entry is shown as Completed (closed in the report).
    Returns (cleaned rows, list of (machine, row, action)) for the audit list on the dashboard."""
    done = set()
    for rows in rows_by_machine.values():
        for x in rows:
            if x["process"] == "Completed":
                done.add(x["batch"].split(" / ")[0].strip().lower())
    log, out = [], {}
    for code, rows in rows_by_machine.items():
        keep = []
        for x in rows:
            if x["process"] != "Completed":
                if x["batch"].split(" / ")[0].strip().lower() in done:
                    log.append((code, x, "Duplicate - removed from report")); continue
                x = dict(x, process="Completed")
                log.append((code, x, "Open in SAP - shown as Completed"))
            keep.append(x)
        out[code] = keep
    return out, log


# ---------------------------------------------------------------- Excel writer
def build_workbook(rows_by_machine, start, end, generated_at=None):
    """Workbook in the BSCQMS-PRD-PMP-004 layout: SUMMARY + one sheet per machine."""
    rows_by_machine, open_log = clean_open_entries(rows_by_machine)
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    thin = Side(style="thin")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    yellow = PatternFill("solid", fgColor="FFFFE599")
    green = PatternFill("solid", fgColor="FFB6D7A8")
    amber = PatternFill("solid", fgColor="FFFFD966")
    grey = PatternFill("solid", fgColor="FFF2F2F2")
    white = PatternFill("solid", fgColor="FFFFFFFF")
    cc = Alignment(horizontal="center", vertical="center")
    c_ = Alignment(horizontal="center")
    tnr = lambda sz: Font(name="Times New Roman", size=sz, bold=True)
    cal = lambda sz, b=False: Font(name="Calibri", size=sz, bold=b)
    d1 = start.strftime("%d.%m.%Y"); d2 = end.strftime("%d.%m.%Y")

    wb = Workbook()
    sm = wb.active; sm.title = "SUMMARY"
    sheets = []
    heads = ["S.No", "Date", "Grade", "Thick", "Width", "Coil wt", "Plan qty", "Batch No",
             "Sales POC", "PROCESS", "Coil In", "Coil OUT", "Run time", "UTILISAZTION PERCENTAGE"]
    widths = [7.9, 15.1, 9.4, 11.0, 11.6, 10.0, 10.0, 22.1, 18.1, 13.0, 11.1, 10.4, 15.0, 31.7]
    for code, name, title in MACHINES:
        ws = wb.create_sheet(name)
        rows = rows_by_machine.get(code, [])
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for r in range(2, 6):
            for c in range(1, 15):
                ws.cell(r, c).border = box
        ws.merge_cells("A2:C4"); ws.merge_cells("A5:C5"); ws.merge_cells("D2:M5")
        ws["A2"] = "BSPL"; ws["A2"].font = tnr(20); ws["A2"].alignment = cc; ws["A2"].fill = white
        ws["A5"] = "BHARAT STEEL"; ws["A5"].font = tnr(11); ws["A5"].alignment = cc
        ws["D2"] = title; ws["D2"].font = tnr(20); ws["D2"].alignment = cc
        for r, v in zip(range(2, 6), ["BSCQMS -PRD-PMP-004", "REVISION : 0", "DTD 1st JUL' 25", "PAGE 1 OF 1"]):
            c = ws.cell(r, 14, v); c.font = tnr(10); c.alignment = c_; c.fill = white
        ws.row_dimensions[2].height = 26; ws.row_dimensions[6].height = 37
        for i, h in enumerate(heads, 1):
            c = ws.cell(6, i, h); c.font = cal(14, True); c.fill = yellow; c.border = box
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=(i == 14))
        r = 7
        for n, x in enumerate(rows, 1):
            vals = [n, datetime.combine(x["date"], time()), x["grade"], x["thick"], x["width"],
                    x["coil_wt"], x["plan_qty"], x["batch"], x["poc"], x["process"], x["cin"], x["cout"],
                    f'=INT(MOD(L{r}-K{r},1)*24) & " hr " & INT(MOD(MOD(L{r}-K{r},1)*1440,60)) & " min"'
                    if x["cin"] is not None and x["cout"] is not None else None, None]
            for i, v in enumerate(vals, 1):
                c = ws.cell(r, i, v); c.border = box; c.alignment = cc
                c.font = cal(11 if i == 14 else 12)
            ws.cell(r, 2).number_format = "dd.mm.yy"
            ws.cell(r, 6).number_format = ws.cell(r, 7).number_format = "0.000"
            ws.cell(r, 8).number_format = "@"
            ws.cell(r, 11).number_format = ws.cell(r, 12).number_format = "h:mm"
            ws.cell(r, 10).fill = green if x["process"] == "Completed" else amber
            r += 1
        last = max(r - 1, 7)
        tr = last + 2
        for col, v in (("E", "TOTAL"), ("F", f"=SUBTOTAL(9,F7:F{last})"), ("G", f"=SUBTOTAL(9,G7:G{last})"),
                       ("H", "No. of coils"), ("I", f"=SUBTOTAL(3,A7:A{last})")):
            c = ws[f"{col}{tr}"]; c.value = v; c.font = cal(12, True); c.alignment = c_; c.border = box
            if col in "FG": c.number_format = "0.000"
        ws.freeze_panes = "A7"
        ws.auto_filter.ref = f"A6:N{last}"
        ws.print_title_rows = "6:6"
        ws.page_setup.orientation = "landscape"; ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        sheets.append((name, last))

    # ---- SUMMARY: month x machine, live formulas over the machine sheets
    sm.merge_cells("A1:N1")
    sm["A1"] = f"PRODUCTION SUMMARY - {d1} TO {d2} (SOURCE: SAP SCHEDULE EXECUTION)"
    sm["A1"].font = Font(name="Times New Roman", size=16, bold=True); sm["A1"].alignment = c_
    sm.row_dimensions[1].height = 24; sm.row_dimensions[3].height = 32
    hdr = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sm.merge_cells("A3:A4"); sm["A3"] = "Month"
    labels = ["CTL-2", "CTL 6-25 MM (MDS)", "SHEARING 06-25 MM (MDS)"]
    for k, lab in enumerate(labels):
        c0 = 2 + 3 * k
        sm.merge_cells(start_row=3, start_column=c0, end_row=3, end_column=c0 + 2)
        sm.cell(3, c0, lab)
        for j, s in enumerate(["Coils", "Coil wt (MT)", "Plan qty (MT)"]):
            sm.cell(4, c0 + j, s)
    tc = 2 + 3 * len(labels)
    sm.merge_cells(start_row=3, start_column=tc, end_row=3, end_column=tc + 1)
    sm.cell(3, tc, "TOTAL"); sm.cell(4, tc, "Coils"); sm.cell(4, tc + 1, "Coil wt (MT)")
    for r in (3, 4):
        for c in range(1, tc + 2):
            x = sm.cell(r, c); x.font = cal(12, True); x.fill = yellow; x.border = box; x.alignment = hdr
    months = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append((y, m)); y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    r = 5
    for (y, m) in months:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        sm.cell(r, 1, datetime(y, m, 1)).number_format = "mmm-yy"
        crit = lambda rng: f'{rng},">="&DATE({y},{m},1),{rng},"<"&DATE({ny},{nm},1)'
        for k, (name, last) in enumerate(sheets):
            c0 = 2 + 3 * k
            B = f"'{name}'!$B$7:$B${last}"
            sm.cell(r, c0, f"=COUNTIFS({crit(B)})").number_format = "0"
            sm.cell(r, c0 + 1, f"=SUMIFS('{name}'!$F$7:$F${last},{crit(B)})").number_format = "#,##0.000"
            sm.cell(r, c0 + 2, f"=SUMIFS('{name}'!$G$7:$G${last},{crit(B)})").number_format = "#,##0.000"
        cols = [get_column_letter(2 + 3 * k) for k in range(len(sheets))]
        wcols = [get_column_letter(3 + 3 * k) for k in range(len(sheets))]
        sm.cell(r, tc, "=" + "+".join(f"{c}{r}" for c in cols)).number_format = "0"
        sm.cell(r, tc + 1, "=" + "+".join(f"{c}{r}" for c in wcols)).number_format = "#,##0.000"
        for c in range(1, tc + 2):
            x = sm.cell(r, c); x.border = box; x.alignment = c_; x.font = cal(12, c == 1)
        r += 1
    sm.cell(r, 1, "TOTAL")
    for c in range(2, tc + 2):
        L = get_column_letter(c)
        sm.cell(r, c, f"=SUM({L}5:{L}{r - 1})").number_format = sm.cell(r - 1, c).number_format
    for c in range(1, tc + 2):
        x = sm.cell(r, c); x.border = box; x.alignment = c_; x.font = cal(12, True); x.fill = grey
    notes = [
        f"Source: SAP B1 Schedule Execution (@SMS_OSHE / @SMS_SHE1), production date {d1} to {d2}; stock regrouping entries excluded.",
        "Coil In / Coil OUT = machine start / end time entered in SAP. Run time includes overnight gaps where a coil was started one day and finished the next.",
        "Sales POC comes from the linked sales order or the customer's sales employee in SAP; blank where neither is recorded. Machine utilisation by month is on the DASHBOARD sheet.",
        "Shearing entries in SAP start from May 2026.",
    ]
    if generated_at:
        notes.append(f"Updated automatically from SAP: {generated_at}.")
    for i, t in enumerate(notes):
        sm.cell(r + 2 + i, 1, t).font = cal(10)
    sm.column_dimensions["A"].width = 11
    for c in range(2, tc + 2):
        sm.column_dimensions[get_column_letter(c)].width = 12
    sm.freeze_panes = "B5"
    sm.page_setup.orientation = "landscape"
    sm.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    add_dashboard(wb, rows_by_machine, start, end, generated_at, open_log)
    return wb


# Company holidays 2026 (besides Sundays) - used for working days in machine utilisation
HOLIDAYS = {
    date(2026, 1, 15): "Pongal", date(2026, 1, 16): "Tiruvallur Day", date(2026, 1, 26): "Republic Day",
    date(2026, 4, 14): "Tamil New Year's Day", date(2026, 4, 23): "Election Day", date(2026, 5, 1): "May Day",
    date(2026, 8, 15): "Independence Day", date(2026, 9, 14): "Vinayagar Chathurthi",
    date(2026, 10, 2): "Gandhi Jayanthi", date(2026, 10, 19): "Ayutha Pooja",
    date(2026, 11, 8): "Deepavali", date(2026, 11, 9): "Diwali",
}
SHIFT_HOURS = 9


def working_days(a, b):
    """Days from a to b (inclusive) that are not Sundays or company holidays."""
    n, d = 0, a
    while d <= b:
        if d.weekday() != 6 and d not in HOLIDAYS:
            n += 1
        d += timedelta(days=1)
    return n


SHEARING_IN_SERVICE = date(2026, 5, 1)   # first Shearing run posted in SAP 07-May-2026
WINDOW = (8 * 60, 21 * 60)               # operating window 08:00-21:00 used to clip run times


def in_service(code, d):
    return not (code == "MACHINE15 (MDS)" and d < SHEARING_IN_SERVICE)


def _next_working(d):
    d += timedelta(days=1)
    while d.weekday() == 6:
        d += timedelta(days=1)
    return d


def machine_run_hours(rows, a, b):
    """Net running hours of one machine between dates a and b - same method as the
    BSCQMS Machine Utilisation report (Rev 00, 26-Nov-2026):
    1. Coil In -> Coil OUT of each CLOSED run (In Process entries left out).
    2. A run whose OUT is earlier than IN (coil left on the machine overnight) is split:
       evening part on the production date, morning part on the next working day.
    3. Each part is clipped to the 08:00-21:00 operating window (overnight idle not counted).
    4. Overlapping runs on the same machine and day are merged."""
    per_day = {}
    for x in rows:
        if x["process"] != "Completed" or x["cin"] is None or x["cout"] is None:
            continue
        s0 = x["cin"].hour * 60 + x["cin"].minute
        e0 = x["cout"].hour * 60 + x["cout"].minute
        segs = [(x["date"], s0, e0)] if e0 >= s0 else [(x["date"], s0, 1440), (_next_working(x["date"]), 0, e0)]
        for d, s1, e1 in segs:
            s1, e1 = max(s1, WINDOW[0]), min(e1, WINDOW[1])
            if e1 > s1 and a <= d <= b:
                per_day.setdefault(d, []).append((s1, e1))
    total = 0
    for iv in per_day.values():
        iv.sort(); cs, ce = iv[0]
        for s1, e1 in iv[1:]:
            if s1 <= ce: ce = max(ce, e1)
            else: total += ce - cs; cs, ce = s1, e1
        total += ce - cs
    return total / 60.0


def _run_hours(x):
    """Machine hours for one coil: Coil OUT - Coil In (next day if OUT < IN).
    Entries over 12 h are overnight gaps (coil left on the line), not run time."""
    if x["cin"] is None or x["cout"] is None:
        return None
    a = x["cin"].hour * 60 + x["cin"].minute
    b = x["cout"].hour * 60 + x["cout"].minute
    m = (b - a) % 1440
    if m == 0 or m > 720:
        return None
    return m / 60.0


def add_dashboard(wb, rows_by_machine, start, end, generated_at=None, open_log=()):
    from collections import defaultdict
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    thin = Side(style="thin")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    yellow = PatternFill("solid", fgColor="FFFFE599")
    grey = PatternFill("solid", fgColor="FFF2F2F2")
    green = PatternFill("solid", fgColor="FFB6D7A8")
    amber = PatternFill("solid", fgColor="FFFFD966")
    cc = Alignment(horizontal="center", vertical="center", wrap_text=True)
    lf = Alignment(horizontal="left", vertical="center")
    cal = lambda sz, b=False: Font(name="Calibri", size=sz, bold=b)

    ws = wb.create_sheet("DASHBOARD", 0)
    wb.active = 0
    short = {"MACHINE02 (MDS)": "CTL-2", "MACHINE01 (MDS)": "CTL 6-25 MM", "MACHINE15 (MDS)": "SHEARING"}
    codes = [m[0] for m in MACHINES]
    names = [short[c] for c in codes] + ["TOTAL"]
    allrows = [(c, x) for c in codes for x in rows_by_machine.get(c, [])]

    def put(r, c, v, fmt=None, bold=False, fill=None, sz=11, align=cc):
        cell = ws.cell(r, c, v)
        cell.border = box; cell.alignment = align; cell.font = cal(sz, bold)
        if fmt: cell.number_format = fmt
        if fill: cell.fill = fill
        return cell

    def head(r, c, labels, fill=yellow):
        for i, t in enumerate(labels):
            put(r, c + i, t, bold=True, fill=fill)

    def section(r, title):
        ws.cell(r, 1, title).font = Font(name="Times New Roman", size=13, bold=True)

    ws.merge_cells("A1:N1")
    ws["A1"] = f"PRODUCTION DASHBOARD - CHENNAI MACHINES - {start:%d.%m.%Y} TO {end:%d.%m.%Y}"
    ws["A1"].font = Font(name="Times New Roman", size=18, bold=True)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30
    ws.merge_cells("A2:N2")
    ws["A2"] = ("Source: SAP B1 Schedule Execution" + (f" | updated {generated_at}" if generated_at else "")
                + " | Processed qty = Plan qty | Run hours exclude overnight gaps (> 12 h)")
    ws["A2"].font = Font(name="Calibri", size=10, italic=True)
    ws["A2"].alignment = Alignment(horizontal="center")

    # ---------- 1. KPI table per machine, for 3 periods
    mstart = end.replace(day=1)
    periods = [("Yesterday", end, end), ("This month", mstart, end), ("Year to date", start, end)]
    kpis = ["Coils processed", "Coil weight (MT)", "Processed qty (MT)", "Avg processed / coil (MT)",
            "Working days", "Coils per working day", "Processed MT per working day",
            "Run hours", "Throughput (MT / run hour)", "Avg run time / coil (min)",
            "Part coils (processed < 95% of coil)", "Open entries in SAP (In Process)",
            "Utilisation % (TOTAL = overall)"]
    fmts = ["#,##0", "#,##0.000", "#,##0.000", "0.000", "0", "0.0", "#,##0.000",
            "#,##0.0", "0.00", "0", "#,##0", "#,##0", "0.0%"]

    def stats(rs):
        n = len(rs); cw = sum(x["coil_wt"] or 0 for x in rs); pq = sum(x["plan_qty"] or 0 for x in rs)
        days = len({x["date"] for x in rs})
        hrs = [h for h in (_run_hours(x) for x in rs) if h]
        pq_t = sum((x["plan_qty"] or 0) for x in rs if _run_hours(x))
        part = sum(1 for x in rs if x["coil_wt"] and (x["plan_qty"] or 0) < 0.95 * x["coil_wt"])
        op = sum(1 for x in rs if x["process"] != "Completed")
        return [n, cw, pq, pq / n if n else None, days, n / days if days else None,
                pq / days if days else None, sum(hrs), pq_t / sum(hrs) if hrs else None,
                sum(hrs) * 60 / len(hrs) if hrs else None, part, op]

    r = 4
    section(r, "1. KEY FIGURES"); r += 1
    c = 1
    ws.merge_cells(start_row=r, start_column=1, end_row=r + 1, end_column=1)
    put(r, 1, "KPI", bold=True, fill=yellow); put(r + 1, 1, None, fill=yellow)
    col = 2
    for pname, a, b in periods:
        ws.merge_cells(start_row=r, start_column=col, end_row=r, end_column=col + 3)
        put(r, col, f"{pname}  ({a:%d.%m}" + (f" - {b:%d.%m.%y})" if a != b else f".{a:%y})"), bold=True, fill=yellow)
        for k in range(1, 4): put(r, col + k, None, fill=yellow)
        head(r + 1, col, names, fill=grey)
        sel = [[x for cc_, x in allrows if cc_ == code and a <= x["date"] <= b] for code in codes]
        sel.append([x for s_ in sel for x in s_])
        cols = [stats(s_) for s_ in sel]
        avails = [working_days(max(a, SHEARING_IN_SERVICE) if code == "MACHINE15 (MDS)" else a, b) * SHIFT_HOURS
                  if in_service(code, b) else 0 for code in codes]
        hrs_ = [machine_run_hours(rows_by_machine.get(code, []), a, b) for code in codes]
        uts = [h / av if av else None for h, av in zip(hrs_, avails)]
        uts.append(sum(hrs_) / sum(avails) if sum(avails) else None)
        for j, u in enumerate(uts):
            cols[j].append(u)
        for i, k in enumerate(kpis):
            for j, st in enumerate(cols):
                put(r + 2 + i, col + j, st[i], fmt=fmts[i], bold=(j == 3))
        col += 4
    for i, k in enumerate(kpis):
        put(r + 2 + i, 1, k, bold=True, align=lf)
    r += 2 + len(kpis) + 2

    # ---------- 2. Monthly trend (processed MT) + chart
    section(r, "2. MONTHLY PROCESSED QTY (MT)"); r += 1
    head(r, 1, ["Month"] + names + ["Coils (total)", "Avg MT / coil"])
    months = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append((y, m)); y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    t0 = r
    for (y, m) in months:
        r += 1
        put(r, 1, datetime(y, m, 1), fmt="mmm-yy", bold=True)
        tot = 0; n = 0
        for j, code in enumerate(codes):
            v = sum(x["plan_qty"] or 0 for cc_, x in allrows if cc_ == code and (x["date"].year, x["date"].month) == (y, m))
            put(r, 2 + j, v, fmt="#,##0.000"); tot += v
        n = sum(1 for _, x in allrows if (x["date"].year, x["date"].month) == (y, m))
        put(r, 5, tot, fmt="#,##0.000", bold=True); put(r, 6, n, fmt="#,##0")
        put(r, 7, tot / n if n else None, fmt="0.000")
    ch = BarChart(); ch.type = "col"; ch.grouping = "stacked"; ch.overlap = 100
    ch.title = "Processed qty by month (MT)"; ch.y_axis.title = "MT"
    ch.add_data(Reference(ws, min_col=2, max_col=4, min_row=t0, max_row=r), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=1, min_row=t0 + 1, max_row=r))
    ch.y_axis.numFmt = "#,##0"; ch.height = 7.5; ch.width = 17
    ch.x_axis.delete = False; ch.y_axis.delete = False
    ws.add_chart(ch, f"I{t0}")
    r = max(r, t0 + 15) + 2

    # ---------- 2b. Machine utilisation by month
    section(r, "2b. MACHINE UTILISATION = running hours / (working days x 9 h)"); r += 1
    head(r, 1, ["Month", "Calendar days", "Sundays", "Holidays", "Working days", "Available hrs / machine",
                "CTL-2 run hrs", "CTL 6-25 MM run hrs", "SHEARING run hrs", "Total run hrs (3 machines)",
                "CTL-2 util %", "CTL 6-25 MM util %", "SHEARING util %", "OVERALL util % (machines in service)"])
    ws.row_dimensions[r].height = 45
    t0 = r

    def ut_row(r, label, a, b, fmt_lab, fill=None, bold=False):
        days = (b - a).days + 1
        sund = sum(1 for k in range(days) if (a + timedelta(days=k)).weekday() == 6)
        hol = sum(1 for d in HOLIDAYS if a <= d <= b and d.weekday() != 6)
        wd = working_days(a, b)
        hrs = [machine_run_hours(rows_by_machine.get(code, []), a, b) for code in codes]
        av_m = [working_days(max(a, SHEARING_IN_SERVICE), b) * SHIFT_HOURS if code == "MACHINE15 (MDS)"
                else wd * SHIFT_HOURS for code in codes]
        avail_total = sum(av_m)
        put(r, 1, label, fmt=fmt_lab, bold=True, fill=fill)
        for c_, v, f_ in ((2, days, "0"), (3, sund, "0"), (4, hol, "0"), (5, wd, "0"), (6, wd * SHIFT_HOURS, "#,##0")):
            put(r, c_, v, fmt=f_, bold=bold, fill=fill)
        for j, h in enumerate(hrs):
            put(r, 7 + j, h, fmt="#,##0.0", bold=bold, fill=fill)
            if av_m[j]:
                put(r, 11 + j, h / av_m[j], fmt="0.0%", bold=True, fill=fill)
            else:
                put(r, 11 + j, "Not in service", fill=fill)
        put(r, 10, sum(hrs), fmt="#,##0.0", bold=True, fill=fill)
        put(r, 14, sum(hrs) / avail_total if avail_total else None, fmt="0.0%", bold=True, fill=fill or green)

    for (y, m) in months:
        a = date(y, m, 1)
        b = min(date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1), end)
        r += 1
        ut_row(r, datetime(y, m, 1), a, b, "mmm-yy")
    r += 1
    ut_row(r, "TOTAL / YTD", start, end, None, fill=grey, bold=True)
    last_m = r - 1
    r += 1
    ws.cell(r, 1, "Method as BSCQMS Machine Utilisation report (Rev 00): run hrs = Coil In to Coil OUT of closed runs; "
                  "a coil left overnight is split (evening on its date, morning on the next working day); "
                  "times clipped to 08:00-21:00; overlapping runs merged. Overall % = total run hrs / available hrs of "
                  "machines in service (Shearing in service from May 2026). Current month counted up to the report date.").font = cal(9)
    r += 2

    # chart below the table
    ch = BarChart(); ch.type = "col"; ch.title = "Machine utilisation % by month"
    ch.add_data(Reference(ws, min_col=11, max_col=13, min_row=t0, max_row=last_m), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=1, min_row=t0 + 1, max_row=last_m))
    ch.y_axis.numFmt = "0%"; ch.x_axis.delete = False; ch.y_axis.delete = False
    ln = LineChart()
    ln.add_data(Reference(ws, min_col=14, max_col=14, min_row=t0, max_row=last_m), titles_from_data=True)
    for sr in ln.series: sr.smooth = False
    ch += ln
    ch.height = 8; ch.width = 26
    ws.add_chart(ch, f"A{r}")
    r += 17

    # ---------- 2c. Holidays used for working days
    section(r, f"2c. HOLIDAYS {start.year} (excluded from working days, along with all Sundays)"); r += 1
    head(r, 1, ["Date", "Day", "Holiday", "Falls on Sunday?"])
    for d, n in sorted(HOLIDAYS.items()):
        if not (start <= d <= date(start.year, 12, 31)): continue
        r += 1
        put(r, 1, datetime.combine(d, time()), fmt="dd.mm.yyyy", bold=True)
        put(r, 2, d.strftime("%A")); put(r, 3, n, align=lf)
        put(r, 4, "Yes - already a Sunday" if d.weekday() == 6 else "No")
    r += 3

    # ---------- 3. Last 14 days
    section(r, "3. LAST 14 DAYS - PROCESSED QTY (MT)"); r += 1
    head(r, 1, ["Date"] + names + ["Coils (total)"])
    t0 = r
    for k in range(13, -1, -1):
        dd = end - timedelta(days=k)
        r += 1
        put(r, 1, datetime.combine(dd, time()), fmt="dd.mm.yy ddd", bold=True)
        tot = 0
        for j, code in enumerate(codes):
            v = sum(x["plan_qty"] or 0 for cc_, x in allrows if cc_ == code and x["date"] == dd)
            put(r, 2 + j, v, fmt="#,##0.000"); tot += v
        put(r, 5, tot, fmt="#,##0.000", bold=True)
        put(r, 6, sum(1 for _, x in allrows if x["date"] == dd), fmt="#,##0")
    ch = LineChart(); ch.title = "Daily processed qty - last 14 days (MT)"
    ch.add_data(Reference(ws, min_col=2, max_col=4, min_row=t0, max_row=r), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=1, min_row=t0 + 1, max_row=r))
    ch.y_axis.numFmt = "#,##0"; ch.height = 7.5; ch.width = 17
    ch.x_axis.number_format = "dd.mm"; ch.x_axis.delete = False; ch.y_axis.delete = False
    for sr in ch.series: sr.smooth = False
    ws.add_chart(ch, f"I{t0}")
    r = max(r, t0 + 15) + 2

    # ---------- 4/5/6 breakdown tables (year to date)
    def gradekey(x):
        g = (x["grade"] or "").upper()
        mm = re.search(r"E\s*(250|300|350|410|450|550)", g)
        if mm: return f"E{mm.group(1)} (IS 2062, all qualities)"
        return re.sub(r"\s+", " ", g).strip() or None

    def breakdown(title, keyf, top=None, order=None, skip_blank=False):
        nonlocal r
        section(r, title); r += 1
        head(r, 1, ["Item"] + names + ["Coils", "Share %"])
        agg = defaultdict(lambda: [0.0] * len(codes)); cnt = defaultdict(int)
        for code, x in allrows:
            k = keyf(x)
            if not k:
                if skip_blank: continue
                k = "(blank)"
            agg[k][codes.index(code)] += x["plan_qty"] or 0; cnt[k] += 1
        keys = order or sorted(agg, key=lambda k: -sum(agg[k]))
        keys = [k for k in keys if k in agg]
        if top: keys = keys[:top]
        grand = sum(x["plan_qty"] or 0 for _, x in allrows) or 1
        for k in keys:
            r += 1
            put(r, 1, k, bold=True, align=lf)
            for j in range(len(codes)): put(r, 2 + j, agg[k][j], fmt="#,##0.000")
            put(r, 5, sum(agg[k]), fmt="#,##0.000", bold=True)
            put(r, 6, cnt[k], fmt="#,##0")
            put(r, 7, sum(agg[k]) / grand, fmt="0.0%")
        r += 2

    def band(x):
        t = x["thick"]
        try: t = float(t)
        except (TypeError, ValueError): return "Other / chequered"
        for lim, lab in ((2, "Up to 2 mm"), (4, "2.1 - 4 mm"), (6, "4.1 - 6 mm"), (10, "6.1 - 10 mm"), (16, "10.1 - 16 mm")):
            if t <= lim: return lab
        return "Above 16 mm"

    breakdown("4. THICKNESS MIX - YEAR TO DATE (MT)", band,
              order=["Up to 2 mm", "2.1 - 4 mm", "4.1 - 6 mm", "6.1 - 10 mm", "10.1 - 16 mm", "Above 16 mm", "Other / chequered"])
    breakdown("5. OWN STOCK / JOB WORK / AGAINST ORDER - YEAR TO DATE (MT)", lambda x: x["kind"])
    breakdown("6. TOP 10 GRADES - YEAR TO DATE (MT)", gradekey, top=10)
    breakdown("7. TOP 10 CUSTOMERS - YEAR TO DATE (MT, where the customer is recorded in SAP)",
              lambda x: x["customer"], top=10, skip_blank=True)
    breakdown("8. SALES POC - YEAR TO DATE (MT, where recorded in SAP)", lambda x: x["poc"], top=10, skip_blank=True)

    # ---------- 9. Open SAP entries handled in this report
    section(r, "9. OPEN SAP ENTRIES - duplicates removed, others shown as Completed (still to be cancelled / closed in SAP)"); r += 1
    head(r, 1, ["Machine", "Date", "Batch No", "Coil wt", "Plan qty", "SAP Doc", "Action in report"])
    for code, x, action in sorted(open_log, key=lambda t: (codes.index(t[0]), t[1]["date"])):
        r += 1
        put(r, 1, short[code]); put(r, 2, datetime.combine(x["date"], time()), fmt="dd.mm.yy")
        put(r, 3, x["batch"], align=lf); put(r, 4, x["coil_wt"], fmt="0.000"); put(r, 5, x["plan_qty"], fmt="0.000")
        put(r, 6, int(_f(x["docnum"]) or x["doc"]))
        put(r, 7, action, fill=amber if action.startswith("Duplicate") else green)
    ws.cell(r + 1, 1, "SAP Doc = Schedule Execution document number. Production team to cancel the duplicates "
                      "and close the open entries in SAP so SAP matches this report.").font = cal(9)

    ws.column_dimensions["A"].width = 38
    for i in range(2, 15):
        ws.column_dimensions[get_column_letter(i)].width = 13
    ws.column_dimensions["C"].width = 26
    ws.column_dimensions["G"].width = 24
    ws.freeze_panes = "A3"
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
