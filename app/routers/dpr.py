"""Daily Production Report (BSCQMS-PRD-PMP-004) - built from SAP every morning.

Data path: SAP B1 server task "BSC Production Report Feed" (09:15 IST, refresh_dpr.ps1)
pushes dpr_lines.csv / dpr_so.csv / dpr_cust.csv / dpr_slp.csv / dpr_meta.json to the
GitHub repo BSC23609/bsc-stock-data. This module reads them, builds one workbook for the
three Chennai machines (CTL-2, CTL 6-25 MM, Shearing) from 01.01.2026 to yesterday, and
overwrites  OneDrive: BSC Inspections/Production/Daily_Production_Report_2026.xlsx

Triggered by .github/workflows/dpr-daily.yml from 09:30 IST; runs once a day.
"""
import io
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response

from .. import db, graph
from ..auth import require_employee
from ..config import AGENT_TOKEN, ONEDRIVE_BASE
from .. import dpr_build

router = APIRouter(prefix="/dpr", tags=["dpr"])
IST = ZoneInfo("Asia/Kolkata")
RAW = "https://raw.githubusercontent.com/BSC23609/bsc-stock-data/main/"
START = date(2026, 1, 1)
FILE_NAME = "Daily_Production_Report_2026.xlsx"
OD_PATH = f"{ONEDRIVE_BASE}/Production/{FILE_NAME}"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DPR_BUILD = "2026-12-18-v2"


async def ensure_table():
    await db.execute("""CREATE TABLE IF NOT EXISTS dpr_runs(
        id SERIAL PRIMARY KEY, run_date DATE NOT NULL, ok BOOLEAN NOT NULL,
        rows_ctl2 INT, rows_ctl625 INT, rows_shear INT, sap_generated TEXT,
        detail TEXT, created_at TIMESTAMPTZ DEFAULT now())""")


async def _fetch(name: str) -> str:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        r = await c.get(RAW + name, params={"t": datetime.now().timestamp()},
                        headers={"Cache-Control": "no-cache"})
    if r.status_code != 200:
        raise RuntimeError(f"{name}: HTTP {r.status_code}")
    return r.text


async def build(end: date | None = None):
    """Returns (xlsx bytes, info dict)."""
    import json
    meta = {}
    try:
        meta = json.loads(await _fetch("dpr_meta.json"))
    except Exception:
        pass
    lines = dpr_build.read_csv(await _fetch("dpr_lines.csv"))
    so = dpr_build.read_csv(await _fetch("dpr_so.csv"))
    cust = dpr_build.read_csv(await _fetch("dpr_cust.csv"))
    slp = dpr_build.read_csv(await _fetch("dpr_slp.csv"))
    today = datetime.now(IST).date()
    end = end or (today - timedelta(days=1))
    rows = dpr_build.build_rows(lines, so, cust, slp, start=START, end=end)
    gen = str(meta.get("generated") or "")
    wb = dpr_build.build_workbook(rows, START, end, generated_at=(gen + " IST") if gen else None)
    buf = io.BytesIO(); wb.save(buf)
    info = {"end": end.isoformat(), "sap_generated": gen,
            "rows": {name: len(rows.get(code, [])) for code, name, _ in dpr_build.MACHINES},
            "sap_lines": len(lines)}
    return buf.getvalue(), info


async def run(force: bool = False) -> dict:
    """Build and upload once a day, from 09:30 IST. Waits (until 11:00) for the SAP
    feed of the day so the file isn't built from yesterday's export."""
    await ensure_table()
    now = datetime.now(IST); today = now.date()
    if not force:
        if (now.hour, now.minute) < (9, 30):
            return {"skipped": "before 09:30 IST"}
        done = await db.fetchval("SELECT 1 FROM dpr_runs WHERE run_date=$1 AND ok LIMIT 1", today)
        if done:
            return {"skipped": "already updated today"}
    data, info = await build()
    if not force and not info["sap_generated"].startswith(today.isoformat()) and now.hour < 11:
        return {"skipped": "waiting for today's SAP feed", **info}
    try:
        tok = await graph.get_token()
        await graph.upload_file(tok, OD_PATH, data, XLSX)
        ok, detail = True, f"uploaded {OD_PATH}"
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {str(e)[:300]}"
    r = info["rows"]
    await db.execute("""INSERT INTO dpr_runs(run_date, ok, rows_ctl2, rows_ctl625, rows_shear,
        sap_generated, detail) VALUES($1,$2,$3,$4,$5,$6,$7)""", today, ok,
        r.get("CTL-2 (01-06 MM)"), r.get("CTL 6-25 MM"), r.get("SHEARING"),
        info["sap_generated"], detail)
    return {"ok": ok, "detail": detail, **info}


@router.get("/run")
async def run_endpoint(token: str = Query(default=""), force: int = Query(default=0)):
    if not AGENT_TOKEN or token != AGENT_TOKEN:
        raise HTTPException(401, "bad token")
    try:
        return JSONResponse(await run(force=bool(force)))
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}, 500)


@router.get("/status")
async def status(emp=Depends(require_employee)):
    await ensure_table()
    rows = await db.fetch("SELECT * FROM dpr_runs ORDER BY id DESC LIMIT 15")
    return JSONResponse({"build": DPR_BUILD, "onedrive_path": OD_PATH, "runs": [
        {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(r).items()} for r in rows]})


@router.get("/download")
async def download(emp=Depends(require_employee)):
    """Builds the report live from the latest SAP feed (same as the OneDrive file)."""
    data, _ = await build()
    return Response(data, media_type=XLSX,
                    headers={"Content-Disposition": f'attachment; filename="{FILE_NAME}"'})
