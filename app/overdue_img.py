"""Render the maintenance overdue board as a PNG image, so it can be delivered
to admins through a WhatsApp image-header template (same pattern as the daily
stock report: the template header points at a hosted PNG, and this module keeps
that PNG current). Pure Pillow — no matplotlib — so it runs in the Vercel/Render
runtime with just `Pillow` added to requirements.

build_overdue_png(tdisp, pm, bd) -> PNG bytes.
  pm: list of dicts {code,name,cat,who,date,status}  (preventive: overdue / due today)
  bd: list of dicts {code,name,prob,who,status,date}  (open breakdowns)
"""
import os
from PIL import Image, ImageDraw, ImageFont

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FONT_DIR = os.path.join(_BASE, "static", "fonts")
_LOGO = os.path.join(_BASE, "static", "bsc-logo.png")

# ---- palette (matches maint_pdf.py) ----
NAVY = (31, 59, 91)
DARK = (31, 42, 55)
MUT = (107, 114, 128)
LINEC = (215, 222, 231)
SOFT = (243, 246, 250)
WHITE = (255, 255, 255)
RED = (197, 48, 48)
RED_BG = (253, 232, 232)
AMBER = (146, 94, 7)
AMBER_BG = (255, 243, 214)
GREY_BG = (236, 240, 245)
ORANGE = (180, 83, 9)        # On Hold (matches the board's hold badge)
ORANGE_BG = (255, 243, 224)

# columns: (key, header, width)
COLS = [
    ("sno", "S.No", 60),
    ("date", "Date", 150),
    ("code", "M/C Code", 122),
    ("name", "Machine Name", 218),
    ("cat", "Category", 182),
    ("status", "Status", 132),
    ("dur", "Duration", 132),
    ("who", "Assigned To", 192),
    ("by", "Assigned By", 192),
]
PAD = 12           # cell left/right padding
VPAD = 9           # cell top/bottom padding
MARGIN = 28        # page margin
HEADER_H = 96      # title band height
ROWH_HDR = 42      # table header row height


def _font(bold=False, size=20):
    path = os.path.join(_FONT_DIR, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        try:
            return ImageFont.load_default(size)
        except Exception:
            return ImageFont.load_default()


def _cat(c):
    c = (c or "").lower()
    if "unscheduled" in c:
        return "Unscheduled PM"
    if "quarter" in c:
        return "Quarterly Maintenance"
    if "daily" in c:
        return "Daily Maintenance"
    return (c.title() if c else "-")


def _wrap(draw, text, font, max_w):
    """Greedy word-wrap to a pixel width; returns a list of lines."""
    text = "" if text is None else str(text)
    if not text:
        return ["-"]
    lines, cur = [], ""
    for word in text.split():
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    # hard-break any single token still too wide
    out = []
    for ln in lines:
        while draw.textlength(ln, font=font) > max_w and len(ln) > 1:
            cut = len(ln)
            while cut > 1 and draw.textlength(ln[:cut], font=font) > max_w:
                cut -= 1
            out.append(ln[:cut])
            ln = ln[cut:]
        out.append(ln)
    return out or ["-"]


def _rows(pm, bd):
    """Flatten preventive + breakdown dicts into display rows and order them
    Overdue -> Open -> Due today."""
    rows = []
    for it in (pm or []):
        rows.append({
            "date": it.get("date") or "-",
            "code": (it.get("code") or "").strip() or "-",
            "name": (it.get("name") or "").strip() or "-",
            "cat": _cat(it.get("cat")),
            "status": it.get("status") or "Overdue",
            "dur": (it.get("dur") or "-"),
            "who": (it.get("who") or "-").strip() or "-",
            "by": (it.get("by") or "-").strip() or "-",
            "sub": "",   # PM rows have no hold reason
        })
    for it in (bd or []):
        # Match the board: an Unscheduled PM work order is labelled "Unscheduled PM", a real
        # breakdown "Breakdown"; both show as Overdue (they are on the overdue board).
        wl = str(it.get("wo_type") or "Breakdown")
        is_upm = wl.strip().lower().startswith("unscheduled")
        st = it.get("status") or "Overdue"
        hr = (it.get("hold_reason") or "").strip()
        rows.append({
            "date": it.get("date") or "-",
            "code": (it.get("code") or "").strip() or "-",
            "name": (it.get("name") or "").strip() or "-",
            "cat": "Unscheduled PM" if is_upm else "Breakdown",
            # carry the breakdown's own status so a paused one shows "On Hold", not "Overdue"
            "status": st,
            "dur": (it.get("dur") or "-"),
            "who": (it.get("who") or "-").strip() or "-",
            "by": (it.get("by") or "-").strip() or "-",
            # for a paused breakdown, show WHY it is on hold under the machine name
            "sub": ("Hold: " + hr) if (st == "On Hold" and hr) else "",
        })
    prio = {"Overdue": 0, "Open": 1, "On Hold": 3, "Due today": 2}
    rows.sort(key=lambda r: prio.get(r["status"], 1))
    for i, r in enumerate(rows, 1):
        r["sno"] = str(i)
    return rows


def _status_style(s):
    s = (s or "").lower()
    if "hold" in s:
        return ORANGE, ORANGE_BG   # On Hold
    if "due today" in s:
        return AMBER, AMBER_BG
    if "open" in s:
        return RED, RED_BG
    return RED, RED_BG  # Overdue


def build_overdue_png(tdisp, pm, bd):
    rows = _rows(pm, bd)
    f_hdr = _font(bold=True, size=19)
    f_cell = _font(bold=False, size=19)
    f_cell_b = _font(bold=True, size=19)
    f_title = _font(bold=True, size=30)
    f_sub = _font(bold=False, size=20)
    f_foot = _font(bold=True, size=18)
    f_hold = _font(bold=False, size=16)   # muted hold-reason line under the machine name
    line_h = 25

    table_w = sum(c[2] for c in COLS)
    W = table_w + 2 * MARGIN

    tmp = Image.new("RGB", (10, 10))
    d0 = ImageDraw.Draw(tmp)

    # pre-compute wrapped lines + row heights
    wrap_cols = {"name", "cat", "who", "by"}
    name_w = next((w for k, _h, w in COLS if k == "name"), 218)
    prepared = []
    for r in rows:
        cell_lines, max_lines = {}, 1
        for key, _hdr, w in COLS:
            avail = w - 2 * PAD
            if key in wrap_cols:
                ls = _wrap(d0, r[key], f_cell, avail)
            else:
                ls = [str(r[key])]
            cell_lines[key] = ls
            max_lines = max(max_lines, len(ls))
        # hold reason (if any) wraps under the Machine Name as muted line(s)
        sub = (r.get("sub") or "").strip()
        sub_lines = _wrap(d0, sub, f_hold, name_w - 2 * PAD) if sub else []
        max_lines = max(max_lines, len(cell_lines["name"]) + len(sub_lines))
        rh = max_lines * line_h + 2 * VPAD
        prepared.append((r, cell_lines, sub_lines, rh))

    body_h = sum(p[3] for p in prepared) if prepared else 60
    H = MARGIN + HEADER_H + ROWH_HDR + body_h + 54  # +footer band

    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    # ---- title band ----
    y = MARGIN
    logo_w = 0
    try:
        if os.path.exists(_LOGO):
            logo = Image.open(_LOGO).convert("RGBA")
            lw = 150
            lh = int(logo.height * lw / logo.width)
            logo = logo.resize((lw, lh))
            img.paste(logo, (MARGIN, y), logo)
            logo_w = lw + 18
    except Exception:
        logo_w = 0
    d.text((MARGIN + logo_w, y + 6), "BSC MAINTENANCE", font=f_title, fill=NAVY)
    d.text((MARGIN + logo_w, y + 48), f"Maintenance due & overdue as of {tdisp}", font=f_sub, fill=MUT)
    y += HEADER_H

    # ---- table header ----
    x = MARGIN
    d.rectangle([MARGIN, y, MARGIN + table_w, y + ROWH_HDR], fill=NAVY)
    for key, hdr, w in COLS:
        d.text((x + PAD, y + (ROWH_HDR - line_h) // 2 + 2), hdr, font=f_hdr, fill=WHITE)
        x += w
    y += ROWH_HDR

    # ---- body ----
    if not prepared:
        d.rectangle([MARGIN, y, MARGIN + table_w, y + 60], outline=LINEC, width=1)
        d.text((MARGIN + PAD, y + 20), "No overdue or due items right now.",
               font=f_cell, fill=MUT)
        y += 60
    for idx, (r, cell_lines, sub_lines, rh) in enumerate(prepared):
        bg = WHITE if idx % 2 == 0 else SOFT
        d.rectangle([MARGIN, y, MARGIN + table_w, y + rh], fill=bg)
        x = MARGIN
        for key, _hdr, w in COLS:
            cy = y + VPAD
            if key == "status":
                st = r["status"]
                fg, chip = _status_style(st)
                tw = d0.textlength(st, font=f_cell_b)
                chip_w = tw + 20
                chip_x = x + PAD
                d.rounded_rectangle([chip_x, cy - 1, chip_x + chip_w, cy + line_h + 1],
                                    radius=9, fill=chip)
                d.text((chip_x + 10, cy + 1), st, font=f_cell_b, fill=fg)
            else:
                fnt = f_cell_b if key == "sno" else f_cell
                col = NAVY if key == "sno" else DARK
                for ln in cell_lines[key]:
                    d.text((x + PAD, cy), ln, font=fnt, fill=col)
                    cy += line_h
                # the hold reason sits just under the Machine Name, in muted grey
                if key == "name" and sub_lines:
                    for ln in sub_lines:
                        d.text((x + PAD, cy), ln, font=f_hold, fill=MUT)
                        cy += line_h
            x += w
        # row separator
        d.line([MARGIN, y + rh, MARGIN + table_w, y + rh], fill=LINEC, width=1)
        y += rh

    # ---- grid: outer box + vertical column lines ----
    top = MARGIN + HEADER_H
    bottom = y
    d.rectangle([MARGIN, top, MARGIN + table_w, bottom], outline=LINEC, width=1)
    x = MARGIN
    for key, _hdr, w in COLS[:-1]:
        x += w
        d.line([x, top, x, bottom], fill=LINEC, width=1)

    # ---- footer ----
    d.text((MARGIN, bottom + 16), "THE BHARAT STEEL GROUP", font=f_foot, fill=NAVY)
    n = len(rows)
    tag = f"{n} item{'s' if n != 1 else ''}"
    tw = d0.textlength(tag, font=f_sub)
    d.text((MARGIN + table_w - tw, bottom + 17), tag, font=f_sub, fill=MUT)

    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---- weekly incomplete-PM report image ----
WCOLS = [
    ("sno", "S.No", 58),
    ("date", "Date", 122),
    ("code", "M/C Code", 118),
    ("name", "Machine Name", 236),
    ("checklist", "Checklist", 170),
    ("who", "Not completed by", 214),
]


def build_weekly_incomplete_png(week_range, rows):
    """PNG of the week's incomplete daily-PM checks.
    rows: list of {date, code, name/machine, checklist, who/assignee}."""
    f_hdr = _font(bold=True, size=19)
    f_cell = _font(bold=False, size=19)
    f_cell_b = _font(bold=True, size=19)
    f_title = _font(bold=True, size=30)
    f_sub = _font(bold=False, size=20)
    f_foot = _font(bold=True, size=18)
    line_h = 25
    table_w = sum(c[2] for c in WCOLS)
    W = table_w + 2 * MARGIN

    tmp = Image.new("RGB", (10, 10))
    d0 = ImageDraw.Draw(tmp)
    wrap_cols = {"name", "checklist", "who"}
    prepared = []
    for i, r in enumerate(rows, 1):
        vals = {"sno": str(i), "date": str(r.get("date") or "-"),
                "code": (r.get("code") or "-").strip() or "-",
                "name": (r.get("name") or r.get("machine") or "-").strip() or "-",
                "checklist": (r.get("checklist") or "-").strip() or "-",
                "who": (r.get("who") or r.get("assignee") or "-").strip() or "-"}
        cell_lines, max_lines = {}, 1
        for key, _hdr, w in WCOLS:
            ls = _wrap(d0, vals[key], f_cell, w - 2 * PAD) if key in wrap_cols else [vals[key]]
            cell_lines[key] = ls
            max_lines = max(max_lines, len(ls))
        rh = max_lines * line_h + 2 * VPAD
        prepared.append((cell_lines, rh))

    body_h = sum(p[1] for p in prepared) if prepared else 60
    H = MARGIN + HEADER_H + ROWH_HDR + body_h + 54
    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    y = MARGIN
    logo_w = 0
    try:
        if os.path.exists(_LOGO):
            logo = Image.open(_LOGO).convert("RGBA")
            lw = 150
            lh = int(logo.height * lw / logo.width)
            logo = logo.resize((lw, lh))
            img.paste(logo, (MARGIN, y), logo)
            logo_w = lw + 18
    except Exception:
        logo_w = 0
    d.text((MARGIN + logo_w, y + 4), "WEEKLY INCOMPLETE PM", font=f_title, fill=NAVY)
    d.text((MARGIN + logo_w, y + 44), f"Daily PM not completed  |  {week_range}", font=f_sub, fill=MUT)
    d.text((MARGIN + logo_w, y + 72), "Report schedule: every Saturday at 8:00 PM", font=f_foot, fill=NAVY)
    y += HEADER_H

    x = MARGIN
    d.rectangle([MARGIN, y, MARGIN + table_w, y + ROWH_HDR], fill=NAVY)
    for key, hdr, w in WCOLS:
        d.text((x + PAD, y + (ROWH_HDR - line_h) // 2 + 2), hdr, font=f_hdr, fill=WHITE)
        x += w
    y += ROWH_HDR

    if not prepared:
        d.rectangle([MARGIN, y, MARGIN + table_w, y + 60], fill=(233, 249, 241))
        d.text((MARGIN + PAD, y + 18), "All daily PM checks were completed this week.",
               font=f_cell_b, fill=(10, 125, 85))
        y += 60
    for idx, (cell_lines, rh) in enumerate(prepared):
        bg = WHITE if idx % 2 == 0 else SOFT
        d.rectangle([MARGIN, y, MARGIN + table_w, y + rh], fill=bg)
        x = MARGIN
        for key, _hdr, w in WCOLS:
            cy = y + VPAD
            fnt = f_cell_b if key in ("sno", "who") else f_cell
            col = NAVY if key == "sno" else (RED if key == "who" else DARK)
            for ln in cell_lines[key]:
                d.text((x + PAD, cy), ln, font=fnt, fill=col)
                cy += line_h
            x += w
        d.line([MARGIN, y + rh, MARGIN + table_w, y + rh], fill=LINEC, width=1)
        y += rh

    top = MARGIN + HEADER_H
    d.rectangle([MARGIN, top, MARGIN + table_w, y], outline=LINEC, width=1)
    x = MARGIN
    for key, _hdr, w in WCOLS[:-1]:
        x += w
        d.line([x, top, x, y], fill=LINEC, width=1)

    d.text((MARGIN, y + 16), "THE BHARAT STEEL GROUP", font=f_foot, fill=NAVY)
    n = len(rows)
    tag = f"{n} incomplete" if n != 1 else "1 incomplete"
    tw = d0.textlength(tag, font=f_sub)
    d.text((MARGIN + table_w - tw, y + 17), tag, font=f_sub, fill=MUT)

    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_incomplete_chart_png(week_range, by_machine: dict):
    """Horizontal bar chart (PNG) of incomplete daily-PM count per machine for the week.
    by_machine: {machine_code_or_name: count}. Pure Pillow, matches the report palette."""
    import io
    items = sorted(by_machine.items(), key=lambda kv: (-kv[1], str(kv[0])))[:14]
    f_title = _font(bold=True, size=28)
    f_sub = _font(bold=False, size=19)
    f_lab = _font(bold=True, size=18)
    f_val = _font(bold=True, size=18)
    f_empty = _font(bold=True, size=22)

    MARG = 28
    lab_w = 210          # machine-label column
    bar_max = 560        # max bar pixel length
    val_w = 70
    W = MARG * 2 + lab_w + bar_max + val_w
    row_h = 40
    top = MARG + 96
    H = top + (max(1, len(items)) * row_h) + MARG + 10

    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    # header band
    y = MARG
    logo_w = 0
    try:
        if os.path.exists(_LOGO):
            logo = Image.open(_LOGO).convert("RGBA")
            lw = 140; lh = int(logo.height * lw / logo.width)
            logo = logo.resize((lw, lh)); img.paste(logo, (MARG, y), logo); logo_w = lw + 16
    except Exception:
        logo_w = 0
    d.text((MARG + logo_w, y + 2), "INCOMPLETE PM BY MACHINE", font=f_title, fill=NAVY)
    d.text((MARG + logo_w, y + 40), f"Daily PM not completed  |  {week_range}", font=f_sub, fill=MUT)
    d.line([MARG, top - 14, W - MARG, top - 14], fill=LINEC, width=2)

    if not items:
        d.rectangle([MARG, top, W - MARG, top + 60], fill=(233, 249, 241))
        d.text((MARG + 16, top + 16), "All daily PM checks completed this week.",
               font=f_empty, fill=(10, 125, 85))
        buf = io.BytesIO(); img.save(buf, format="PNG"); return buf.getvalue()

    mx = max(v for _k, v in items) or 1
    y = top
    for i, (name, cnt) in enumerate(items):
        cy = y + row_h // 2
        lab = (str(name) or "-").strip() or "-"
        if len(lab) > 22:
            lab = lab[:21] + "…"
        d.text((MARG, cy - 9), lab, font=f_lab, fill=DARK)
        bx = MARG + lab_w
        blen = max(6, int(bar_max * cnt / mx))
        # track + bar
        d.rounded_rectangle([bx, cy - 12, bx + bar_max, cy + 12], radius=6, fill=SOFT)
        col = RED if cnt >= max(3, mx * 0.66) else (AMBER if cnt >= max(2, mx * 0.33) else NAVY)
        d.rounded_rectangle([bx, cy - 12, bx + blen, cy + 12], radius=6, fill=col)
        d.text((bx + bar_max + 14, cy - 9), str(cnt), font=f_val, fill=col)
        y += row_h

    buf = io.BytesIO(); img.save(buf, format="PNG"); return buf.getvalue()


def build_coverage_incomplete_png(range_label, streams, items):
    """Weekly incomplete-inspections image report: per-stream coverage bars + the list of
    SAP receipts/production/dispatches with no matching inspection.
      streams: [{label,total,inspected,incomplete,coverage_pct}]
      items:   [{date,stream,ref,detail}]  (the not-inspected rows)"""
    import io
    f_title = _font(bold=True, size=30)
    f_sub = _font(bold=False, size=19)
    f_sh = _font(bold=True, size=19)
    f_lab = _font(bold=True, size=18)
    f_small = _font(bold=False, size=16)
    f_hdr = _font(bold=True, size=17)
    f_cell = _font(bold=False, size=16)
    f_cell_b = _font(bold=True, size=16)

    MARG = 28
    W = 980
    # ---- geometry ----
    top = MARG + 92
    seg_h = 46
    seg_y = top + 30
    seg_block = len(streams) * seg_h + 44
    # table
    TCOLS = [("date", "Date", 120), ("stream", "Stream", 150), ("ref", "Coil / SO", 230),
             ("detail", "Supplier / Customer", 300)]
    table_w = sum(c[2] for c in TCOLS)
    rowh = 34
    shown = items[:22]
    tbl_y = seg_y + seg_block + 16
    tbl_block = 30 + ROWH_HDR + (max(1, len(shown)) * rowh) + 20
    H = tbl_y + tbl_block + MARG

    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    # header
    y = MARG
    logo_w = 0
    try:
        if os.path.exists(_LOGO):
            logo = Image.open(_LOGO).convert("RGBA")
            lw = 150; lh = int(logo.height * lw / logo.width)
            logo = logo.resize((lw, lh)); img.paste(logo, (MARG, y), logo); logo_w = lw + 18
    except Exception:
        logo_w = 0
    d.text((MARG + logo_w, y + 2), "WEEKLY INCOMPLETE INSPECTIONS", font=f_title, fill=NAVY)
    total_inc = sum(int(s.get("incomplete", 0)) for s in streams)
    d.text((MARG + logo_w, y + 44), f"Not inspected  |  {range_label}  |  {total_inc} gap(s)",
           font=f_sub, fill=MUT)

    # per-stream coverage bars
    d.text((MARG, top + 2), "COVERAGE BY STAGE", font=f_sh, fill=DARK)
    bar_x = MARG + 205
    bar_w = W - bar_x - 230
    yy = seg_y
    for s in streams:
        cy = yy + seg_h // 2
        d.text((MARG, cy - 10), str(s.get("label", "")), font=f_lab, fill=DARK)
        tot = max(1, int(s.get("total", 0)))
        insp = int(s.get("inspected", 0))
        pct = s.get("coverage_pct", 0)
        d.rounded_rectangle([bar_x, cy - 12, bar_x + bar_w, cy + 12], radius=6, fill=SOFT)
        fillw = int(bar_w * insp / tot)
        col = (10, 125, 85) if pct >= 99.9 else (AMBER if pct >= 80 else RED)
        if fillw > 0:
            d.rounded_rectangle([bar_x, cy - 12, bar_x + max(6, fillw), cy + 12], radius=6, fill=col)
        inc = int(s.get("incomplete", 0))
        d.text((bar_x + bar_w + 14, cy - 10),
               f"{insp}/{s.get('total',0)}  ·  {inc} left", font=f_small, fill=col)
        yy += seg_h

    # incomplete items table
    d.text((MARG, tbl_y - 2), "NOT-INSPECTED ITEMS", font=f_sh, fill=DARK)
    ty = tbl_y + 30
    x = MARG
    d.rectangle([MARG, ty, MARG + table_w, ty + ROWH_HDR], fill=NAVY)
    for key, hdr, w in TCOLS:
        d.text((x + PAD, ty + 10), hdr, font=f_hdr, fill=WHITE)
        x += w
    ty += ROWH_HDR
    if not shown:
        d.rectangle([MARG, ty, MARG + table_w, ty + rowh], fill=(233, 249, 241))
        d.text((MARG + PAD, ty + 8), "All receipts, production and dispatches were inspected.",
               font=f_cell_b, fill=(10, 125, 85))
    else:
        for i, it in enumerate(shown):
            bg = WHITE if i % 2 == 0 else SOFT
            d.rectangle([MARG, ty, MARG + table_w, ty + rowh], fill=bg)
            x = MARG
            for key, hdr, w in TCOLS:
                val = str(it.get(key, "") or "-")
                if len(val) > int(w / 8.4):
                    val = val[:int(w / 8.4) - 1] + "…"
                d.text((x + PAD, ty + 8), val, font=f_cell, fill=DARK)
                x += w
            d.line([MARG, ty + rowh, MARG + table_w, ty + rowh], fill=LINEC, width=1)
            ty += rowh
    buf = io.BytesIO(); img.save(buf, format="PNG"); return buf.getvalue()
