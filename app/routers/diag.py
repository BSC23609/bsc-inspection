"""Read-only diagnostics (token protected)."""
import json
from collections import defaultdict
from fastapi import APIRouter, Query, HTTPException
from fastapi.responses import JSONResponse
from .. import db, graph, xlsxlog, odsync
from ..config import AGENT_TOKEN

router = APIRouter(prefix="/diag", tags=["diag"])


def _obj(p):
    if isinstance(p, str):
        try: return json.loads(p)
        except Exception: return {}
    return p or {}


@router.get("/measurements")
async def measurements(token: str = Query("")):
    if token != AGENT_TOKEN:
        raise HTTPException(401)
    from . import quality as Q, shearing as S
    out = {}
    # ---- DB
    for name, sql, field in (
        ("quality_db", "SELECT id, log_date, payload FROM quality_inspection ORDER BY id", "cut_groups"),
        ("shearing_db", "SELECT id, log_date, payload FROM shearing_inspection ORDER BY id", "measurements")):
        per = defaultdict(lambda: [0, 0]); miss = []
        for r in await db.fetch(sql):
            p = _obj(r["payload"]); v = p.get(field) or []
            n = sum(len(g.get("sheets") or []) for g in v) if field == "cut_groups" else len(v)
            m = r["log_date"].strftime("%Y-%m") if r["log_date"] else "none"
            per[m][0] += 1
            if not n:
                per[m][1] += 1
                if len(miss) < 6:
                    miss.append({"id": r["id"], "date": str(r["log_date"]), "keys": sorted(p.keys())[:80],
                                 "field_raw": str(p.get(field))[:200]})
        out[name] = {"per_month_total_missing": dict(sorted(per.items())), "samples": miss}
    # ---- Excel logs
    tok = await graph.get_token()
    for name, path, table, kind in (("quality_log", Q.QUALITY_XLSX, Q.QUALITY_TABLE, "q"),
                                    ("shearing_log", S.SHEAR_XLSX, S.SHEAR_TABLE, "s")):
        try:
            iid = await graph.get_item_id(tok, path)
            cols, rows = await graph.read_table(tok, iid, table)
            hmap = xlsxlog.header_map(cols)
            per = defaultdict(lambda: [0, 0]); miss = []
            for i, r in enumerate(rows):
                p = Q._qlog_payload(r, hmap) if kind == "q" else S._slog_payload(r, hmap)
                if kind == "q":
                    n = sum(len(g.get("sheets") or []) for g in (p.get("cut_groups") or []))
                else:
                    n = len(p.get("measurements") or [])
                m = str(p.get("date") or "")[:7] or "none"
                per[m][0] += 1
                if not n:
                    per[m][1] += 1
                    if len(miss) < 5:
                        rawcg = xlsxlog.cell(r, hmap, "Cut Groups") if kind == "q" else ""
                        nonempty = {c: str(r[j])[:60] for j, c in enumerate(cols)
                                    if j < len(r) and str(r[j]).strip() not in ("", "None")
                                    and any(k in c.lower() for k in ("sheet", "cut", "meas", "thick", "width", "diag", "length"))}
                        miss.append({"row": i, "date": p.get("date"), "batch": p.get("batch_number"),
                                     "cut_groups_cell": str(rawcg)[:300], "measure_like_cols": nonempty})
            out[name] = {"columns": len(cols),
                         "measure_cols": [c for c in cols if any(k in c.lower() for k in ("sheet", "cut group", "meas"))][:40],
                         "per_month_total_missing": dict(sorted(per.items())), "samples": miss}
        except Exception as e:
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    return JSONResponse(out)
