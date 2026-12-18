"""Daily Production Report builder: SAP schedule-execution CSVs -> rows per machine."""
import csv, io, re
from datetime import datetime, date, time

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
            doc=int(de), customer=(l0.get("H_U_CardName") or "").strip()))
    for k in out:
        out[k].sort(key=lambda r: (r["date"], r["cin"] or time(0), r["doc"]))
    return out


# ---------------------------------------------------------------- Excel writer
def build_workbook(rows_by_machine, start, end, generated_at=None):
    """Workbook in the BSCQMS-PRD-PMP-004 layout: SUMMARY + one sheet per machine."""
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
        "Sales POC comes from the linked sales order or the customer's sales employee in SAP; blank where neither is recorded. Utilisation % is not recorded in SAP.",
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
    return wb
