"""Document-number stamping for stored CTL / Shearing inspection PDFs in OneDrive.

Adds a uniform top-right document-control block to every report:

    BSCQMS-PRD-008/<N>
    REV 0<X>
    DATED: <dd-mm-yyyy>

/1 = CTL (CTL-1 & CTL-2), /2 = Shearing. REV + effective date depend on the
report's format (its layout generation), detected from the header text:

  CTL  A  "CTL Quality Inspection Report"  -> /1 REV 01  16-03-2026
  CTL  B  "Cut-to-Length Inspection"       -> /1 REV 02  30-05-2026
  CTL  C  "Cut-to-Length Quality Report"   -> /1 REV 03  12-10-2026
  SH  old "Shearing Inspection"            -> /2 REV 01  03-06-2026
  SH  new "Shearing Line Quality Report"   -> /2 REV 02  12-10-2026

For the three OLD layouts (CTL A, CTL B, Shearing old) the legacy inline
"... · BSCQMS-PRD-008 REV 0X" text in the subtitle is whited out first, so the
only document number on the page is the new top-right block.

Idempotent: a PDF that already carries a "BSCQMS-PRD-008/1" or "/2" block is
left untouched, so a re-run never double-stamps.
"""
import io
import re
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.lib.colors import Color, white, HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth

# fmt -> dict(docno, rev, dated, subcol=subtitle grey, is_old,
#             top=block top-start topY, size, lead=leading, clear_ref=white out "Ref:")
CFG = {
    "ctl_a":  dict(docno="BSCQMS-PRD-008/1", rev="REV 01", dated="16-03-2026",
                   subcol="#606060", is_old=True,  top=14.0, size=7.6, lead=9.0, clear_ref=False),
    "ctl_b":  dict(docno="BSCQMS-PRD-008/1", rev="REV 02", dated="30-05-2026",
                   subcol="#6b7280", is_old=True,  top=100.0, size=8.0, lead=11.0, clear_ref=False),
    "ctl_c":  dict(docno="BSCQMS-PRD-008/1", rev="REV 03", dated="12-10-2026",
                   subcol="#6b7280", is_old=False, top=16.0, size=7.6, lead=9.0, clear_ref=False),
    "sh_old": dict(docno="BSCQMS-PRD-008/2", rev="REV 01", dated="03-06-2026",
                   subcol="#6b7280", is_old=True,  top=106.0, size=8.0, lead=11.0, clear_ref=False),
    "sh_new": dict(docno="BSCQMS-PRD-008/2", rev="REV 02", dated="12-10-2026",
                   subcol="#6b7280", is_old=False, top=16.0, size=7.6, lead=9.0, clear_ref=False),
}

_REV_RE = re.compile(r"REV\s*0\d")


def classify(text: str, line: str) -> str:
    """Return the fmt key from the first-page text. line is 'ctl' or 'sh'."""
    t = (text or "").lower()
    if "cut-to-length quality report" in t:
        return "ctl_c"
    if "cut-to-length inspection" in t:
        return "ctl_b"
    if "ctl quality inspection report" in t:
        return "ctl_a"
    if "shearing line quality report" in t:
        return "sh_new"
    if "shearing inspection" in t:
        return "sh_old"
    return "unknown"


def already_stamped(text: str) -> bool:
    t = (text or "")
    return ("BSCQMS-PRD-008/1" in t) or ("BSCQMS-PRD-008/2" in t)


def _first_page_text(reader: PdfReader) -> str:
    try:
        return reader.pages[0].extract_text() or ""
    except Exception:
        return ""


def _find_subtitle(page):
    """(text, devX_start, devY_baseline, effSize) for the subtitle fragment
    that holds the inline 'REV 0X' doc number. None if not present."""
    found = {}

    def vis(text, cm, tm, fontdict, fontsize):
        if text and _REV_RE.search(text) and "f" not in found:
            tx, ty = tm[4], tm[5]
            dx = cm[0] * tx + cm[2] * ty + cm[4]
            dy = cm[1] * tx + cm[3] * ty + cm[5]
            scale = (cm[0] ** 2 + cm[1] ** 2) ** 0.5
            found["f"] = (text, dx, dy, fontsize * scale)

    page.extract_text(visitor_text=vis)
    return found.get("f")


def _overlay(page, draw):
    """Run draw(canvas) on a transparent overlay the size of page, merge it on."""
    W = float(page.mediabox.width)
    H = float(page.mediabox.height)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    draw(c, W, H)
    c.save()
    buf.seek(0)
    page.merge_page(PdfReader(buf).pages[0])


def _find_fragment(page, needle):
    """(text, devX, devY, effSize) for the first fragment containing needle."""
    found = {}

    def vis(text, cm, tm, fontdict, fontsize):
        if text and needle in text and "f" not in found:
            tx, ty = tm[4], tm[5]
            dx = cm[0] * tx + cm[2] * ty + cm[4]
            dy = cm[1] * tx + cm[3] * ty + cm[5]
            scale = (cm[0] ** 2 + cm[1] ** 2) ** 0.5
            found["f"] = (text, dx, dy, fontsize * scale)

    page.extract_text(visitor_text=vis)
    return found.get("f")


def _remove_inline_docno(page, hexcolor):
    """White out the subtitle line and redraw only the descriptive part,
    left-anchored (drops '· BSCQMS-PRD-008 REV 0X')."""
    frag = _find_subtitle(page)
    if not frag:
        return False
    text, x0, y0, size = frag
    desc = re.split(r"\s*·\s*", text)[0].strip()
    w_old = stringWidth(text, "Helvetica", size)

    def draw(c, W, H):
        c.setFillColor(white)
        c.rect(x0 - 2.0, y0 - 0.30 * size, w_old + 5.0, 1.15 * size, stroke=0, fill=1)
        c.setFillColor(HexColor(hexcolor))
        c.setFont("Helvetica", size)
        c.drawString(x0, y0, desc)

    _overlay(page, draw)
    return True


def _add_docblock(page, docno, rev, dated, top_start, size, leading,
                  clear_ref=False, right_margin=28.0, hexcolor="#005483"):
    lines = [(docno, True), (rev, False), ("DATED: " + dated, False)]
    # locate "Ref:" line to white out, if asked
    ref = _find_fragment(page, "Ref:") if clear_ref else None

    def draw(c, W, H):
        if ref:
            rtext, rx, ry, rsz = ref
            rw = stringWidth(rtext, "Helvetica", rsz)
            c.setFillColor(white)
            c.rect(rx - 3.0, ry - 0.32 * rsz, rw + 8.0, 1.2 * rsz, stroke=0, fill=1)
        xr = W - right_margin
        c.setFillColor(HexColor(hexcolor))
        ty = top_start
        for txt, bold in lines:
            font = "Helvetica-Bold" if bold else "Helvetica"
            c.setFont(font, size)
            w = stringWidth(txt, font, size)
            c.drawString(xr - w, H - ty, txt)
            ty += leading

    _overlay(page, draw)


def _all_fragments(page):
    frags = []

    def vis(text, cm, tm, fontdict, fontsize):
        if text and text.strip():
            tx, ty = tm[4], tm[5]
            dx = cm[0] * tx + cm[2] * ty + cm[4]
            dy = cm[1] * tx + cm[3] * ty + cm[5]
            scale = (cm[0] ** 2 + cm[1] ** 2) ** 0.5
            frags.append((text.strip(), dx, dy, fontsize * scale))

    page.extract_text(visitor_text=vis)
    return frags


def clean_current_meta_bytes(pdf_bytes: bytes, line: str):
    """For current formats (CTL C / Shearing NEW) only: white out the
    'Report #...' line and the date line beneath it in the top-right, leaving
    just the 3-line document-control block. Visual-only (overlay). Safe to
    re-run. Returns (out_bytes_or_None, status, fmt)."""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        text = _first_page_text(reader)
        fmt = classify(text, line)
        if fmt not in ("ctl_c", "sh_new"):
            return None, "skip", fmt
        page = reader.pages[0]
        W = float(page.mediabox.width)
        frags = _all_fragments(page)
        # Anchor to the block's own "DATED:" line (the 3rd block line); the
        # Report#/date meta sits in the band just below it, in the right column.
        dated = next((f for f in frags if "DATED:" in f[0]), None)
        if not dated:
            return None, "nomatch", fmt
        dy = dated[2]  # DATED baseline (device y, up)
        # White a fixed band below the block across the right meta column,
        # staying clear of the block above and the header rule below.
        top = dy - 4.0
        bottom = dy - 32.0
        left = W - 135.0
        right = W - 12.0

        def draw(c, Wd, H):
            c.setFillColor(white)
            c.rect(left, bottom, right - left, top - bottom, stroke=0, fill=1)

        _overlay(page, draw)
        writer = PdfWriter()
        for p in reader.pages:
            writer.add_page(p)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue(), "done", fmt
    except Exception as e:
        return None, "error", f"{type(e).__name__}: {str(e)[:160]}"


def stamp_bytes(pdf_bytes: bytes, line: str):
    """Classify and stamp one report. line is 'ctl' or 'sh'.
    Returns (out_bytes_or_None, status, fmt):
      status 'done'    -> out_bytes is the stamped PDF
      status 'already' -> already carries a /N block, out_bytes None
      status 'unknown' -> header not recognised, out_bytes None
      status 'error'   -> failed, out_bytes None
    """
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        text = _first_page_text(reader)
        if already_stamped(text):
            return None, "already", classify(text, line)
        fmt = classify(text, line)
        if fmt not in CFG:
            return None, "unknown", fmt
        cfg = CFG[fmt]
        page = reader.pages[0]
        if cfg["is_old"]:
            _remove_inline_docno(page, cfg["subcol"])
        _add_docblock(page, cfg["docno"], cfg["rev"], cfg["dated"],
                      top_start=cfg["top"], size=cfg["size"], leading=cfg["lead"],
                      clear_ref=cfg["clear_ref"])
        writer = PdfWriter()
        for p in reader.pages:
            writer.add_page(p)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue(), "done", fmt
    except Exception as e:
        return None, "error", f"{type(e).__name__}: {str(e)[:160]}"
