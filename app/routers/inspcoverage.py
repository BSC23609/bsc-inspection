"""Inspection Coverage — reconcile what SAP says was received / produced / dispatched
against what the QMS actually inspected, so gaps (un-inspected material) are visible.

SAP side  : app/insp_data.py  (insp_inward / insp_production / insp_dispatch CSVs)
QMS side  : Neon tables coil_inward / quality_inspection / shearing_inspection /
            pdi_reports, PLUS the legacy OneDrive logs (inspections before the Neon
            tables existed) via each module's own legacy reader.

Match keys:
  Inward / CTL / Shearing  ->  coil number  (mill batch, normalised; see insp_data)
  Pre-dispatch             ->  Sales Order  (PDI item 'so' vs dispatched SO)

Admin or ?token=AGENT_TOKEN. Read-only; never writes to SAP or QMS.
"""
import asyncio
import json
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import db, graph, odsync
from .. import insp_data as idata
from ..auth import current_employee
from ..config import AGENT_TOKEN, SAP_COMPANY_DB, ONEDRIVE_BASE

router = APIRouter(prefix="/insp")
IST = ZoneInfo("Asia/Kolkata")
DEFAULT_FROM = "2026-06-01"


def _json(obj):
    return JSONResponse(json.loads(json.dumps(obj, default=str)))


async def _gate(request, token):
    emp = await current_employee(request)
    if (emp and emp.get("is_admin")) or (AGENT_TOKEN and token == AGENT_TOKEN):
        return emp
    raise HTTPException(403, "Admins only")


def _in_range(d: str, d1: str, d2: str) -> bool:
    d = (d or "")[:10]
    return (not d) or (d1 <= d <= d2)


# ----- QMS inspection key sets (Neon + legacy) --------------------------------

async def _inward_keys(d1=None, d2=None, legacy=True):
    # d1/d2 None => match against EVERY recorded inspection (window-independent coverage).
    keys, raw = set(), []  # raw = sample of what QMS actually stored
    if d1 and d2:
        rows = await db.fetch(
            "SELECT batch_number FROM coil_inward WHERE log_date BETWEEN $1 AND $2",
            date.fromisoformat(d1), date.fromisoformat(d2))
    else:
        rows = await db.fetch("SELECT batch_number FROM coil_inward")
    for r in rows:
        raw.append(r["batch_number"])
        keys |= idata.qms_tokens(r["batch_number"])
    neon = len(keys)
    if legacy:
        try:
            from .coil import _read_inward_legacy
            for rec in await _read_inward_legacy(use_cache=True):
                if not (d1 and d2) or _in_range(str(rec.get("log_date") or ""), d1, d2):
                    raw.append(rec.get("batch_number"))
                    keys |= idata.qms_tokens(rec.get("batch_number"))
        except Exception as e:
            print("[insp inward legacy]", e)
    return keys, {"neon": neon, "total": len(keys), "raw": [x for x in raw if x][:12]}


async def _ctl_keys(d1=None, d2=None, legacy=True):
    # d1/d2 None => match against EVERY recorded inspection (window-independent coverage).
    keys, raw = set(), []
    if d1 and d2:
        rows = await db.fetch(
            "SELECT batch_number, coil_number FROM quality_inspection WHERE log_date BETWEEN $1 AND $2",
            date.fromisoformat(d1), date.fromisoformat(d2))
    else:
        rows = await db.fetch("SELECT batch_number, coil_number FROM quality_inspection")
    for r in rows:
        raw.append(r["coil_number"] or r["batch_number"])
        for v in (r["batch_number"], r["coil_number"]):
            keys |= idata.qms_tokens(v)
    neon = len(keys)
    if legacy:
        try:
            from .quality import _read_quality_legacy
            for rec in await _read_quality_legacy():
                if not (d1 and d2) or _in_range(str(rec.get("log_date") or rec.get("date") or ""), d1, d2):
                    raw.append(rec.get("coil_number") or rec.get("batch_number"))
                    for v in (rec.get("batch_number"), rec.get("coil_number")):
                        keys |= idata.qms_tokens(v)
        except Exception as e:
            print("[insp ctl legacy]", e)
    return keys, {"neon": neon, "total": len(keys), "raw": [x for x in raw if x][:12]}


async def _shearing_keys(d1=None, d2=None, legacy=True):
    # d1/d2 None => match against EVERY recorded inspection (window-independent coverage).
    keys, raw = set(), []
    if d1 and d2:
        rows = await db.fetch(
            "SELECT batch_number FROM shearing_inspection WHERE log_date BETWEEN $1 AND $2",
            date.fromisoformat(d1), date.fromisoformat(d2))
    else:
        rows = await db.fetch("SELECT batch_number FROM shearing_inspection")
    for r in rows:
        raw.append(r["batch_number"])
        keys |= idata.qms_tokens(r["batch_number"])
    neon = len(keys)
    if legacy:
        try:
            from .shearing import _read_shearing_legacy
            for rec in await _read_shearing_legacy():
                if not (d1 and d2) or _in_range(str(rec.get("log_date") or rec.get("date") or ""), d1, d2):
                    raw.append(rec.get("batch_number"))
                    keys |= idata.qms_tokens(rec.get("batch_number"))
        except Exception as e:
            print("[insp shearing legacy]", e)
    return keys, {"neon": neon, "total": len(keys), "raw": [x for x in raw if x][:12]}


async def _pdi_sos(d1, d2):
    sos = set()
    for r in await db.fetch(
            "SELECT items FROM pdi_reports WHERE report_date BETWEEN $1 AND $2",
            date.fromisoformat(d1), date.fromisoformat(d2)):
        items = r["items"]
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        for it in (items or []):
            if isinstance(it, dict):
                k = idata.so_key(it.get("so"))
                if k:
                    sos.add(k)
                sl = idata.so_key(it.get("slip"))      # SO typed into the slip field (Wheels SOs are 400xxx)
                if sl.startswith("400") and len(sl) == 6 and not k.startswith("400"):
                    sos.add(sl)
    return sos


async def _wheels_delivery_kinds() -> dict:
    """DocNum -> 'scrap' (only scrap / CTL end bits) | 'items' from the SAP Wheels India job-work statement (DC lines).
    A Wheels delivery with no DC line at all is a cancelled delivery / cancellation document."""
    kinds = {}
    try:
        rows = await idata._csv("wheels_statement_moves.csv")
    except Exception as e:
        print("[insp wheels moves]", e)
        return {}
    for r in rows:
        if (r.get("DocType") or "") != "DC":
            continue
        dn = str(r.get("DocNum") or "").strip()
        nm = (r.get("ItemName") or "").upper()
        # PDI is not required for scrap or CTL end bits / samples (the generic "...XCTL" plate items)
        scrap = "SCRAP" in nm or re.search(r"X\s*CTL", nm) is not None
        kinds[dn] = "scrap" if scrap and kinds.get(dn, "scrap") == "scrap" else "items"
    return kinds


def _predispatch(disp, pdi_sos, kinds):
    """Wheels India SOs vs PDI. An SO is 'not required' when every live delivery carries only
    scrap, and 'cancelled' when none of its deliveries has delivered items in SAP."""
    so_rec, so_docs, so_blank = {}, {}, []
    for r in [x for x in disp if x.get("Customer") == "Wheels India"]:
        so = idata.so_key(r.get("SO_No"))
        rec = {"so": (r.get("SO_No") or "").strip(), "customer": r.get("Customer", ""),
               "date": (r.get("DispatchDate") or "")[:10], "doc": r.get("DispatchDoc", ""),
               "doctype": r.get("DocType", "")}
        if not so:
            so_blank.append(rec)          # cancellation documents carry no SO
            continue
        so_docs.setdefault(so, []).append(str(r.get("DispatchDoc") or "").strip())
        g = so_rec.get(so)
        if not g or rec["date"] < g["date"]:
            so_rec[so] = rec
    need, done, not_req, cancelled = {}, 0, [], []
    for so, rec in so_rec.items():
        if so in pdi_sos:
            done += 1
            continue
        ks = {kinds.get(d) for d in so_docs[so]} - {None} if kinds else {"items"}
        if kinds and not ks:
            cancelled.append(dict(rec, note="Cancelled delivery - no delivered items in SAP"))
        elif ks == {"scrap"}:
            not_req.append(dict(rec, note="Scrap / CTL end bits only - PDI not required"))
        else:
            need[so] = rec
    missing = sorted(need.values(), key=lambda r: (r["customer"], r["date"]))
    total = done + len(missing)
    return {"total": total, "inspected": done, "missing_count": len(missing),
            "coverage_pct": round(100.0 * done / total, 1) if total else 100.0,
            "missing": missing, "no_so_count": len(so_blank),
            "not_required_count": len(not_req), "not_required": not_req,
            "cancelled_count": len(cancelled), "cancelled": cancelled}


# ----- coil-stream reconciliation --------------------------------------------

def _reconcile_coils(sap_rows, coil_field, date_field, qms_keys, extra=()):
    """Group SAP rows by coil number, mark inspected if any token hits qms_keys."""
    by_coil = {}
    for r in sap_rows:
        coil = (r.get(coil_field) or "").strip()
        if not coil:
            continue
        g = by_coil.setdefault(coil, {"coil": coil, "date": r.get(date_field, ""),
                                      "tokens": idata.coil_tokens(coil)})
        d = (r.get(date_field) or "")[:10]
        if d and (not g["date"] or d < g["date"]):
            g["date"] = d
        for x in extra:
            g.setdefault(x, r.get(x, ""))
    missing, done = [], 0
    for g in by_coil.values():
        if g["tokens"] & qms_keys:
            done += 1
        else:
            row = {"coil": g["coil"], "date": g["date"]}
            for x in extra:
                row[x] = g.get(x, "")
            missing.append(row)
    total = len(by_coil)
    missing.sort(key=lambda r: r["date"])
    return {"total": total, "inspected": done, "missing_count": len(missing),
            "coverage_pct": round(100.0 * done / total, 1) if total else 100.0,
            "missing": missing}


async def _weekly_incomplete_inspection(days: int) -> dict:
    """Compact coverage for the last `days`: per-stage total/inspected/incomplete plus the
    flat list of not-inspected SAP items. Reuses the same reconciliation as /coverage/data."""
    d2 = datetime.now(IST).date()
    d1 = d2 - timedelta(days=max(1, int(days)) - 1)
    s1, s2 = d1.isoformat(), d2.isoformat()
    inward_all = [r for r in await idata.inward() if _in_range(r.get("GRPODate"), s1, s2)]
    prod = [r for r in await idata.production() if _in_range(r.get("ProdDate"), s1, s2)]
    disp = [r for r in await idata.dispatch() if _in_range(r.get("DispatchDate"), s1, s2)]
    inward = [r for r in inward_all if idata.is_coil_desc(r.get("Descr", ""))]
    _ret = await idata.returned_keys()
    if _ret:
        inward = [r for r in inward
                  if idata.norm(r.get("CoilNo")) not in _ret and idata.norm(r.get("SapBatch")) not in _ret]
    for r in inward:
        dd = idata.parse_dims(r.get("Descr", "")); r["thk"], r["wid"] = dd["thk"], dd["wid"]
    _clen = idata.best_cut_lengths(prod)
    for r in prod:
        dd = idata.parse_dims(r.get("OutDescr") or r.get("InDescr") or "")
        r["thk"], r["wid"] = dd["thk"], dd["wid"]
        # length: SAP L_U_OPLength if the feed carries it, else the coil's main plate-cut length
        r["len"] = idata.op_length(r) or _clen.get((r.get("Process"), r.get("CoilNo"))) or dd["len"]
    (inward_keys, _mi), (ctl_keys, _mc), (shear_keys, _ms), pdi_sos = await asyncio.gather(
        _inward_keys(None, None, True), _ctl_keys(None, None, True),
        _shearing_keys(None, None, True), _pdi_sos(s1, s2))
    s_inward = _reconcile_coils(inward, "CoilNo", "GRPODate", inward_keys,
                                extra=("thk", "wid", "ItemGroup", "Supplier"))
    s_ctl = _reconcile_coils([r for r in prod if r.get("Process") == "CTL"],
                             "CoilNo", "ProdDate", ctl_keys, extra=("thk", "wid", "len", "MachCode", "Grade"))
    s_shear = _reconcile_coils([r for r in prod if r.get("Process") == "Shearing"],
                               "CoilNo", "ProdDate", shear_keys, extra=("thk", "wid", "MachCode", "Grade"))
    s_pre = _predispatch(disp, pdi_sos, await _wheels_delivery_kinds())

    def stream(key, label, s):
        return {"key": key, "label": label, "total": s["total"], "inspected": s["inspected"],
                "incomplete": s["missing_count"], "coverage_pct": s["coverage_pct"],
                "missing": s["missing"]}
    streams = [stream("inward", "Coil Inward", s_inward),
               stream("ctl", "CTL Quality", s_ctl),
               stream("shearing", "Shearing", s_shear),
               stream("predispatch", "Pre-Delivery", s_pre)]
    # flat not-inspected list for the table/image
    items = []
    for s in streams[:3]:
        for m in s["missing"]:
            dim = ""
            if m.get("thk") and m.get("wid"):
                dim = f"{m.get('thk')}×{m.get('wid')}" + (f"×{m.get('len')}" if m.get("len") else "")
            items.append({"date": m.get("date", ""), "stream": s["label"],
                          "ref": m.get("coil", ""),
                          "detail": (m.get("Supplier") or m.get("Grade") or m.get("MachCode") or dim or "")})
    for m in s_pre["missing"]:
        items.append({"date": m.get("date", ""), "stream": "Pre-Delivery (PDI)",
                      "ref": m.get("so", ""), "detail": m.get("customer", "")})
    items.sort(key=lambda r: (r["date"], r["stream"]))
    return {"range": f"{d1.strftime('%d-%m-%Y')} to {d2.strftime('%d-%m-%Y')}",
            "days": int(days), "streams": streams, "items": items,
            "total_incomplete": sum(s["incomplete"] for s in streams)}


@router.get("/coverage/weekly")
async def coverage_weekly(request: Request, token: str = Query(default=""),
                          days: int = Query(default=7)):
    """Weekly incomplete-inspections summary for the dashboard module (coverage gaps for the
    last `days`). Admin session or ?token=AGENT_TOKEN. Read-only."""
    await _gate(request, token)
    if not idata.is_configured():
        raise HTTPException(503, "SAP feed not configured")
    data = await _weekly_incomplete_inspection(int(days))
    out = dict(data)
    out["items"] = out["items"][:200]
    for s in out["streams"]:
        s = s.pop("missing", None)
    return _json(out)


@router.get("/coverage/weekly.png")
async def coverage_weekly_png(request: Request, token: str = Query(default=""),
                              days: int = Query(default=7)):
    """PNG image report of the weekly incomplete inspections (coverage bars + not-inspected
    list), for inline display and sharing. Admin session or ?token=AGENT_TOKEN."""
    await _gate(request, token)
    if not idata.is_configured():
        raise HTTPException(503, "SAP feed not configured")
    data = await _weekly_incomplete_inspection(int(days))
    from .. import overdue_img
    png = overdue_img.build_coverage_incomplete_png(data["range"], data["streams"], data["items"])
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store, max-age=0"})


@router.get("/coverage/data")
async def coverage(request: Request,
                   token: str = Query(default=""),
                   date_from: str = Query(default=DEFAULT_FROM, alias="from"),
                   date_to: str = Query(default=""),
                   legacy: int = Query(default=1),
                   limit: int = Query(default=500)):
    await _gate(request, token)
    if not idata.is_configured():
        raise HTTPException(503, "SAP feed not configured (CONSUMER_DATA_BASE)")
    d1 = date_from[:10]
    d2 = (date_to or datetime.now(IST).date().isoformat())[:10]

    try:
        inward_all = [r for r in await idata.inward() if _in_range(r.get("GRPODate"), d1, d2)]
        prod = [r for r in await idata.production() if _in_range(r.get("ProdDate"), d1, d2)]
        disp = [r for r in await idata.dispatch() if _in_range(r.get("DispatchDate"), d1, d2)]
    except Exception as e:
        raise HTTPException(502, f"Could not read SAP feeds: {e}")

    # Coil Inward is for mother COILS only — drop plate/sheet items (T x W x L) that are
    # misfiled under the HR-coil item groups in SAP. Needs the Descr column in the feed;
    # if it's absent (older feed) nothing is dropped.
    inward = [r for r in inward_all if idata.is_coil_desc(r.get("Descr", ""))]
    plates_dropped = len(inward_all) - len(inward)
    # drop coils returned to the supplier (Goods Return in SAP) — no-op until the returns feed exists
    _ret = await idata.returned_keys()
    if _ret:
        inward = [r for r in inward
                  if idata.norm(r.get("CoilNo")) not in _ret and idata.norm(r.get("SapBatch")) not in _ret]

    # parse thickness/width/length from the item descriptions for the drill-down tables
    for r in inward:
        d = idata.parse_dims(r.get("Descr", ""))
        r["thk"], r["wid"] = d["thk"], d["wid"]
    _clen = idata.best_cut_lengths(prod)
    for r in prod:
        d = idata.parse_dims(r.get("OutDescr") or r.get("InDescr") or "")
        r["thk"], r["wid"] = d["thk"], d["wid"]
        r["len"] = idata.op_length(r) or _clen.get((r.get("Process"), r.get("CoilNo"))) or d["len"]

    lg = bool(legacy)
    # Match SAP ops against ALL recorded inspections (None dates), not only inspections whose
    # own log_date falls inside the chosen window — otherwise an op is wrongly "not inspected"
    # whenever its inspection was logged on a different day, and the count changes with the range.
    (inward_keys, m_in), (ctl_keys, m_ctl), (shear_keys, m_sh), pdi_sos = await asyncio.gather(
        _inward_keys(None, None, lg), _ctl_keys(None, None, lg),
        _shearing_keys(None, None, lg), _pdi_sos(d1, d2))

    s_inward = _reconcile_coils(inward, "CoilNo", "GRPODate", inward_keys,
                                extra=("thk", "wid", "ItemGroup", "Supplier"))
    s_inward["plates_excluded"] = plates_dropped
    s_ctl = _reconcile_coils([r for r in prod if r.get("Process") == "CTL"],
                             "CoilNo", "ProdDate", ctl_keys, extra=("thk", "wid", "len", "MachCode", "Grade"))
    s_shear = _reconcile_coils([r for r in prod if r.get("Process") == "Shearing"],
                               "CoilNo", "ProdDate", shear_keys, extra=("thk", "wid", "MachCode", "Grade"))

    # Pre-dispatch: Wheels India Sales Orders matched to PDI 'so' (PDI is Wheels India only).
    s_pre = _predispatch(disp, pdi_sos, await _wheels_delivery_kinds())

    def cap(s):
        s = dict(s)
        s["missing"] = s["missing"][:limit]
        return s

    return _json({
        "range": {"from": d1, "to": d2},
        "company_db": SAP_COMPANY_DB,
        "streams": {
            "inward": cap(s_inward), "ctl": cap(s_ctl),
            "shearing": cap(s_shear), "predispatch": cap(s_pre),
        },
        "qms_counts": {"inward_keys": len(inward_keys), "ctl_keys": len(ctl_keys),
                       "shearing_keys": len(shear_keys), "pdi_sos": len(pdi_sos),
                       "legacy_on": lg},
        "diagnostics": {
            "inward": {"sap": [r.get("CoilNo") for r in inward[:12]],
                       "qms_raw": m_in["raw"], "neon": m_in["neon"], "total": m_in["total"]},
            "ctl": {"sap": [r.get("CoilNo") for r in prod if r.get("Process") == "CTL"][:12],
                    "qms_raw": m_ctl["raw"], "neon": m_ctl["neon"], "total": m_ctl["total"]},
            "shearing": {"sap": [r.get("CoilNo") for r in prod if r.get("Process") == "Shearing"][:12],
                         "qms_raw": m_sh["raw"], "neon": m_sh["neon"], "total": m_sh["total"]},
            "predispatch": {"sap": [r.get("SO_No") for r in disp[:12]],
                            "qms_raw": sorted(list(pdi_sos))[:12]},
        },
    })


# =============================================================================
#  ONE-OFF: file EXISTING report PDFs into date-wise sub-folders
#  New reports already save into <module>/PDF/<YYYY-MM-DD>/… ; this moves the
#  historical flat files in. Idempotent, dry-run by default, chunked by `limit`.
#    /insp/organize-pdfs?token=BSC%40123&module=all&dry=1
#    …&module=coil&dry=0&limit=150   (repeat until remaining=0)
# =============================================================================
_ROOTS = {"coil": "Inward/PDF", "quality": "Quality/PDF",
          "shearing": "Shearing/PDF", "pdi": "Pre-Delivery"}
_DATEDIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _date_from_name(name: str, pdi_map: dict | None = None) -> str | None:
    base = name[:-4] if name.lower().endswith(".pdf") else name
    d = odsync.date_folder(name)                 # parses (dd-mm-yyyy)
    if d != "undated":
        return d
    if pdi_map and base in pdi_map:              # PDI: look up report_date by report_no
        d = odsync.date_folder(pdi_map[base])
        if d != "undated":
            return d
    m = re.search(r"-(\d{2})(\d{2})(\d{2})(?:-|$)", base)   # report_no …-161126-09
    if m:
        dd, mm, yy = m.groups()
        return f"20{yy}-{mm}-{dd}"
    return None


@router.get("/organize-pdfs")
async def organize_pdfs(request: Request, token: str = Query(default=""),
                        module: str = Query(default="all"),
                        dry: int = Query(default=1), limit: int = Query(default=50)):
    await _gate(request, token)
    mods = list(_ROOTS) if module == "all" else [m for m in [module] if m in _ROOTS]
    if not mods:
        raise HTTPException(400, "module must be coil|quality|shearing|pdi|all")
    tok = await graph.get_token()
    if not tok:
        raise HTTPException(502, "OneDrive sign-in failed")
    out = {}
    budget = max(1, limit)
    for m in mods:
        rootp = f"{ONEDRIVE_BASE}/{_ROOTS[m]}"
        # DB fallbacks for files whose NAME carries no (dd-mm-yyyy): map by file_name,
        # and for CTL by the trailing record id in the file name.
        pdi_map, name_map, id_map = {}, {}, {}
        if m == "pdi":
            for r in await db.fetch("SELECT report_no, report_date FROM pdi_reports"):
                pdi_map[str(r["report_no"])] = str(r["report_date"] or "")
        elif m == "coil":
            for r in await db.fetch("SELECT file_name, log_date, created_at FROM coil_inward WHERE file_name IS NOT NULL"):
                name_map[str(r["file_name"])] = odsync.date_folder(r["log_date"] or r["created_at"])
        elif m == "shearing":
            for r in await db.fetch("SELECT file_name, log_date, created_at FROM shearing_inspection WHERE file_name IS NOT NULL"):
                name_map[str(r["file_name"])] = odsync.date_folder(r["log_date"] or r["created_at"])
        elif m == "quality":
            for r in await db.fetch("SELECT id, log_date, created_at FROM quality_inspection"):
                id_map[int(r["id"])] = odsync.date_folder(r["log_date"] or r["created_at"])
        files = await graph.list_files_deep(tok, rootp, max_depth=2)
        planned, moved, errors = [], [], []
        skipped = undated = 0
        ensured: dict[str, str] = {}   # target folder path -> id (cache)
        for f in files:
            name = f["name"]
            if not name.lower().endswith(".pdf"):
                continue
            parent = f["parent_path"]
            rel = parent[len(rootp):].strip("/")         # "" or "CTL-1" or "2026-11-26[/CTL-1]"
            segs = [s for s in rel.split("/") if s]
            if segs and _DATEDIR.match(segs[0]):          # already in a date folder
                skipped += 1
                continue
            d = _date_from_name(name, pdi_map)
            if not d:                                   # DB fallback by file name / record id
                base = name[:-4]
                cand = name_map.get(base)
                if (not cand or cand == "undated") and m == "quality":
                    mm = re.search(r"_(\d+)$", base)
                    if mm:
                        cand = id_map.get(int(mm.group(1)))
                if cand and cand != "undated":
                    d = cand
            if not d:
                undated += 1
                continue
            tail = "/".join(segs)                         # preserve e.g. the CTL-1 machine folder
            target = f"{rootp}/{d}" + (f"/{tail}" if tail else "")
            planned.append({"file": name, "from": parent or rootp, "to": target})
            if dry or budget <= 0:
                continue
            try:
                if target not in ensured:
                    await graph.create_folder(tok, rootp, d)
                    if tail:
                        await graph.create_folder(tok, f"{rootp}/{d}", tail)
                    tid = await graph.get_item_id(tok, target)
                    if not tid:
                        errors.append({"file": name, "error": f"target folder missing: {target}"})
                        continue
                    ensured[target] = tid
                if await graph.move_item(tok, f["id"], ensured[target]):
                    moved.append(name)
                    budget -= 1
                else:
                    errors.append({"file": name, "error": "move failed"})
            except Exception as e:
                errors.append({"file": name, "error": str(e)[:160]})
        out[m] = {"pdf_files": sum(1 for f in files if f["name"].lower().endswith(".pdf")),
                  "already_filed": skipped, "undated": undated,
                  "to_move": len(planned), "moved": len(moved),
                  "remaining": len(planned) - len(moved),
                  "errors": errors[:20], "sample": planned[:12]}
    return _json({"dry_run": bool(dry), "modules": out})
