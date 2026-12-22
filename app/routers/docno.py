"""One-time admin routine: stamp the document-control block (BSCQMS-PRD-008/N,
REV, DATED) onto every stored CTL / Shearing inspection PDF in OneDrive.

Walks  Quality/PDF/<date>/{CTL-1,CTL-2}/*.pdf  and  Shearing/PDF/<date>/*.pdf
in a stable order, carrying the cursor (cur_line, di, si, fo) and running
totals in the URL — same self-chaining pattern as the PDF backfill. Each call
handles `limit` files to stay inside the function time limit; follow next_url
until remaining is 0.

  commit=0  (default) : classify + count only, NOTHING is written  (verify pass)
  commit=1            : classify, stamp, and upload the replacement PDF

Idempotent: a PDF that already carries a /N block is counted as 'already' and
left untouched, so a re-run never double-stamps.

Auth: a logged-in admin, or ?token=AGENT_TOKEN (for the GitHub Action loop).
"""
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import JSONResponse

from .. import graph
from ..auth import current_employee
from ..config import ONEDRIVE_BASE
from .. import config as _cfg
from ..docno_stamp import stamp_bytes, clean_current_meta_bytes

AGENT_TOKEN = getattr(_cfg, "AGENT_TOKEN", "BSC@123")

router = APIRouter(prefix="/quality", tags=["docno"])

BASE = {"ctl": f"{ONEDRIVE_BASE}/Quality/PDF", "sh": f"{ONEDRIVE_BASE}/Shearing/PDF",
        "inw": f"{ONEDRIVE_BASE}/Inward/PDF"}
SUBS = {"ctl": ["CTL-1", "CTL-2"], "sh": [""], "inw": [""]}
LINES = ["ctl", "sh", "inw"]
FMT_KEY = {"ctl_a": "a", "ctl_b": "b", "ctl_c": "c", "sh_old": "so", "sh_new": "sn",
           "inw_a": "ia", "inw_b": "ib", "inw_c1": "ic", "inw_c2": "ic"}
MAX_LEAVES_PER_CALL = 60   # guard against pathological empty-folder runs


async def _dates(gtoken, cl, cache):
    if cl not in cache:
        kids = await graph.list_children(gtoken, BASE[cl])
        cache[cl] = sorted(k["name"] for k in kids if k.get("is_folder"))
    return cache[cl]


async def _pdfs(gtoken, leaf):
    kids = await graph.list_children(gtoken, leaf)
    files = [(k["name"], k["id"]) for k in kids
             if not k.get("is_folder") and (k["name"] or "").lower().endswith(".pdf")]
    files.sort(key=lambda t: t[0])
    return files


@router.get("/admin/stamp-docno")
async def stamp_docno(
    token: str = Query(default=""),
    line: str = Query(default="all"),          # ctl | sh | inw | all  (scope)
    cur_line: str = Query(default=""),          # cursor: active line
    di: int = Query(default=0),                 # cursor: date index
    si: int = Query(default=0),                 # cursor: sub index
    fo: int = Query(default=0),                 # cursor: file offset
    limit: int = Query(default=5),              # files per call
    commit: int = Query(default=0),             # 0 = dry-run, 1 = write
    op: str = Query(default="stamp"),           # stamp | cleanmeta (remove Report#/date on current formats)
    # running totals carried across calls
    p: int = Query(default=0), up: int = Query(default=0), al: int = Query(default=0),
    un: int = Query(default=0), er: int = Query(default=0), a: int = Query(default=0),
    b: int = Query(default=0), c: int = Query(default=0), so: int = Query(default=0),
    sn: int = Query(default=0), ia: int = Query(default=0), ib: int = Query(default=0),
    ic: int = Query(default=0),
    emp: dict = Depends(current_employee),
):
    if not ((emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN)):
        raise HTTPException(403, "Admins only")

    scope = LINES if line == "all" else [x for x in LINES if x == line]
    if not scope:
        raise HTTPException(400, "line must be ctl, sh, inw or all")
    cl = cur_line or scope[0]
    if cl not in scope:
        cl = scope[0]

    budget = max(1, min(int(limit or 5), 10))
    gtoken = await graph.get_token()

    pg = {"p": 0, "up": 0, "al": 0, "un": 0, "er": 0, "a": 0, "b": 0, "c": 0, "so": 0, "sn": 0,
          "ia": 0, "ib": 0, "ic": 0}
    date_cache = {}
    leaves_seen = 0
    at = ""

    while budget > 0 and cl:
        dates = await _dates(gtoken, cl, date_cache)
        if di >= len(dates):
            nxt = scope[scope.index(cl) + 1] if scope.index(cl) + 1 < len(scope) else ""
            cl, di, si, fo = nxt, 0, 0, 0
            continue
        subs = SUBS[cl]
        if si >= len(subs):
            di, si, fo = di + 1, 0, 0
            continue
        sub = subs[si]
        leaf = f"{BASE[cl]}/{dates[di]}" + (f"/{sub}" if sub else "")
        files = await _pdfs(gtoken, leaf)
        leaves_seen += 1
        if fo >= len(files):
            si, fo = si + 1, 0
            if leaves_seen >= MAX_LEAVES_PER_CALL:
                break
            continue
        at = f"{cl}:{dates[di]}" + (f"/{sub}" if sub else "")
        while fo < len(files) and budget > 0:
            fname, fid = files[fo]
            fo += 1
            budget -= 1
            pg["p"] += 1
            pdf = await graph.download_item(gtoken, fid)
            if pdf is None:
                pg["er"] += 1
                continue
            if op == "cleanmeta":
                out, status, fmt = clean_current_meta_bytes(pdf, cl)
            else:
                out, status, fmt = stamp_bytes(pdf, cl)
            if status in ("already", "nomatch"):
                pg["al"] += 1
            elif status in ("unknown", "skip"):
                pg["un"] += 1
            elif status == "error":
                pg["er"] += 1
            elif status == "done":
                k = FMT_KEY.get(fmt)
                if k:
                    pg[k] += 1
                if commit and out:
                    try:
                        await graph.upload_file(gtoken, f"{leaf}/{fname}", out, "application/pdf")
                        pg["up"] += 1
                    except Exception as e:
                        pg["er"] += 1
                        print("[stamp-docno upload]", f"{leaf}/{fname}", e)
        if fo >= len(files):
            si, fo = si + 1, 0
        if leaves_seen >= MAX_LEAVES_PER_CALL:
            break

    tot = {"p": p + pg["p"], "up": up + pg["up"], "al": al + pg["al"], "un": un + pg["un"],
           "er": er + pg["er"], "a": a + pg["a"], "b": b + pg["b"], "c": c + pg["c"],
           "so": so + pg["so"], "sn": sn + pg["sn"],
           "ia": ia + pg["ia"], "ib": ib + pg["ib"], "ic": ic + pg["ic"]}
    remaining = 1 if cl else 0
    base_url = (f"https://qms.bharatsteels.in/quality/admin/stamp-docno"
                f"?token={token}&line={line}&limit={limit}&commit={commit}&op={op}")
    out = {
        "ok": True, "commit": bool(commit), "at": at,
        "page": pg, "totals": tot,
        "cursor": {"cur_line": cl, "di": di, "si": si, "fo": fo},
        "remaining": remaining,
    }
    if remaining:
        out["next_url"] = (
            f"{base_url}&cur_line={cl}&di={di}&si={si}&fo={fo}"
            f"&p={tot['p']}&up={tot['up']}&al={tot['al']}&un={tot['un']}&er={tot['er']}"
            f"&a={tot['a']}&b={tot['b']}&c={tot['c']}&so={tot['so']}&sn={tot['sn']}"
            f"&ia={tot['ia']}&ib={tot['ib']}&ic={tot['ic']}")
    else:
        out["note"] = ("Scan complete." if not commit else "Stamping complete.")
    return JSONResponse(out)
