"""Calibration & Lifting module.

Two registers in one table (calib_items, column `category`):
  * "Calibration" - inspection, measuring & test equipment (IMTE): micrometers,
    tapes, verniers, pressure gauges ... (master list BSQMS-QUA-PMP-003)
  * "Lifting"     - lifting machines inspected every year by the competent person:
    EOT cranes, mobile cranes, transfer trolleys, gantry ...

Reports (certificates, master lists, inspection lists - photo / PDF / Excel) are kept
in calib_docs (the file itself in Neon so it always opens) and copied to OneDrive
"BSC Inspections/Calibration & Lifting/Reports/".

Weekly reminder: from 30 days before an item's Next Due date (and while it stays
overdue) a digest goes out ONCE A WEEK (Monday, from 10:00 IST):
  * e-mail to the PDQC mailbox (default pdqc@bharatsteels.in)
  * WhatsApp to the chosen staff (Kannan and HR) via WATI template bsc_calibration_due
It is driven by the hourly cron that already calls /maint/run-reminders, and is
logged in calib_notify_log so each week is sent only once.
"""
import base64
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from .. import db, graph, wati
from ..auth import require_employee
from ..config import ONEDRIVE_BASE

router = APIRouter(prefix="/calib")
IST = ZoneInfo("Asia/Kolkata")
CALIB_BUILD = "2026-12-17-v1"

CATEGORIES = ("Calibration", "Lifting")
DUE_WINDOW_DAYS = 30
OD_DIR = f"{ONEDRIVE_BASE}/Calibration & Lifting/Reports"
WA_TEMPLATE = (os.environ.get("CALIB_WATI_TEMPLATE") or "bsc_calibration_due").strip()
from ..config import AGENT_TOKEN
DEFAULT_EMAIL = "pdqc@bharatsteels.in"
SEED_DIR = Path(__file__).resolve().parent.parent / "seed_files" / "calib"

_READY = False


def _json(obj, status=200):
    return JSONResponse(json.loads(json.dumps(obj, default=str)), status_code=status,
                        headers={"Cache-Control": "no-store"})


def _today() -> date:
    return datetime.now(IST).date()


def _need_admin(emp):
    if not (emp and emp.get("is_admin")):
        raise HTTPException(403, "Only admins can change the calibration register.")


# ---------------------------------------------------------------- seed data
# Master list of IMTE (BSQMS-QUA-PMP-003, Rev 01, 01-Dec-26) - copied as given.
_SEED_CAL = [
    # sl, description, code, range, tolerance, parameter, least count, location, int, ext, freq, date, next due
    (1, "MICRO METER", "MI-001", "0-25 MM", "PLUS OR - 0.1 MM", "THICKNESS", "0.001 MM", "CHENNAI", "NIL", "EXT.", "2 YEARS", "2026-09-11", "2027-09-10"),
    (2, "MEASURING TAPE-5 MTR", "MI-002", "0-5 MTR", "0-3 MM", "LENGTH", "1 MM", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-09-11", "2027-09-10"),
    (3, "MEASURING TAPE-7.5 MTR", "MI-003", "0-7.5 MTR", "0-3 MM", "LENGTH", "1 MM", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-09-11", "2027-09-10"),
    (4, "MEASURING TAPE-15 MTR", "MI-004", "0-15 MTR", "0-3MM", "LENGTH", "1 MM", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-09-11", "2027-09-10"),
    (5, "VERNIER CALIPER", "MI-005", "0-300 MM", "PLUS OR - 0.5 MM", "LENGTH", "0.02 MM", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-22", "2027-10-21"),
    (6, "VERNIER CALIPER", "M1-006", "0-300 MM", "PLUS OR - 0.5 MM", "LENGTH", "0.02 MM", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-03", "2027-10-02"),
    (7, "VERNIER CALIPER", "MI-006", "0-300 MM", "PLUS OR - 0.5 MM", "LENGTH", "0.01 MM", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-03", "2027-10-02"),
    (8, "PRESSURE GAUGE", "MI-007", "0 TO 280 KG/CM2", "", "LENGTH", "5KG/CM2", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-12", "2027-10-11"),
    (9, "PRESSURE GAUGE", "MI-008", "0 TO 280 KG/CM2", "", "LENGTH", "5KG/CM2", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-12", "2027-10-11"),
    (10, "PRESSURE GAUGE", "MI-009", "0 TO 280 KG/CM2", "", "LENGTH", "5KG/CM2", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-12", "2027-10-11"),
    (11, "PRESSURE GAUGE", "MI-010", "0 TO 280 KG/CM2", "", "LENGTH", "5KG/CM2", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-12", "2027-10-11"),
    (12, "PRESSURE GAUGE", "MI-011", "0 TO 280 KG/CM2", "", "LENGTH", "5KG/CM2", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-12", "2027-10-11"),
    (13, "PRESSURE GAUGE", "MI-012", "0 TO 280 KG/CM2", "", "LENGTH", "5KG/CM2", "CHENNAI", "NIL", "EXT.", "1 YEAR", "2026-10-12", "2027-10-11"),
]
# List of items inspected for the year 2026-2027 - lifting machines.
_SEED_LIFT = [
    # sl, description, make, sl.no / co. sl.no, location, inspected on, next due
    (1, "40.0 T - EOT Crane", "Parbath Cranes", "EOT-001", "A' Shed", "2026-10-07", "2027-10-06"),
    (2, "15.0 T - EOT Crane", "Parbath Cranes", "EOT-002", "A' Shed", "2026-10-07", "2027-10-06"),
    (3, "15.0 T - EOT Crane", "Parbath Cranes", "EOT-003", "F' Shed", "2026-10-07", "2027-10-06"),
    (4, "35.0 T - EOT Crane", "Amsak Cranes", "4233 / EOT-004", "B' Shed", "2026-10-07", "2027-10-06"),
    (5, "15.0 T / 10.0 T - EOT Crane", "MM Cranes", "100501 / EOT-005", "C' Shed", "2026-10-07", "2027-10-06"),
    (6, "15.0 T - EOT Crane", "Parbath Cranes", "EOT-006", "B' Shed", "2026-10-07", "2027-10-06"),
    (7, "14.0 T - Hydraulic Mobile Crane", "ACE", "S433B46748 / MC-001", "C' Shed outside", "2026-10-07", "2027-10-06"),
    (8, "14.0 T - Hydraulic Mobile Crane", "ACE", "S433B46746 / MC-002", "C' Shed outside", "2026-10-07", "2027-10-06"),
    (9, "40.0 T - Transfer Trolley", "Amsak Cranes", "4235", "Between 'A' Shed and 'B' Shed", "2026-10-07", "2027-10-06"),
    (10, "15.0 T - EOT Crane", "K2 Crane", "4228", "E' Shed", "2026-10-07", "2027-10-06"),
    (11, "15.0 T - EOT Crane", "K2 Crane", "4229", "E' Shed", "2026-10-07", "2027-10-06"),
    (12, "15.0 T - EOT Crane", "K2 Crane", "4230", "F' Shed", "2026-10-07", "2027-10-06"),
    (13, "3.2 T - Semi Gantry Crane", "Amsak Cranes", "4503", "B' Shed", "2026-10-07", "2027-10-06"),
    (14, "35.0 T - Transfer Trolley", "Nil", "TT-02", "Near Office", "2026-10-07", "2027-10-06"),
]
# Certificates received from Hi Tech Calibration (code, certificate no.)
_CERTS_2026 = [
    ("MI-001", "HT/CC/260911-04/001"), ("MI-002", "HT/CC/260911-04/002"),
    ("MI-003", "HT/CC/260911-39/001"), ("MI-004", "HT/CC/260911-04/003"),
    ("MI-005", "HT/CC/261022-11/001"), ("M1-006", "HT/CC/260911-04/005"),
    ("MI-007", "HT/CC/261010-18/005"), ("MI-008", "HT/CC/261010-18/001"),
    ("MI-009", "HT/CC/261010-18/003"), ("MI-010", "HT/CC/261010-18/006"),
    ("MI-011", "HT/CC/261010-18/004"), ("MI-012", "HT/CC/261010-18/002"),
]
# Lifting machine examination reports 07.10.2026 (register code, file tag, T.C. No.)
_LIFT_REPORTS_2026 = [
    ("EOT-001", "EOT-001", "DT/BS/PL/EOT/2026/01"),
    ("EOT-002", "EOT-002", "DT/BS/PL/EOT/2026/02"),
    ("EOT-006", "EOT-006", "DT/BS/PL/EOT/2026/06"),
    ("S433B46746 / MC-002", "MC-002", "DT/BS/PL/MC/2026/08"),
    ("4235", "TT-4235", "DT/BS/PL/TT/2026/09"),
    ("4228", "K2-4228", "DT/BS/PL/EOT/2026/10"),
    ("4230", "K2-4230", "DT/BS/PL/EOT/2026/12"),
    ("4503", "SGC-4503", "DT/BS/PL/SGC/2026/13"),
    ("4233 / EOT-004", "EOT-004", "DT/BS/PL/EOT/2026/04"),
    ("S433B46748 / MC-001", "MC-001", "DT/BS/PL/MC/2026/07"),
    ("4229", "K2-4229", "DT/BS/PL/EOT/2026/11"),
    ("EOT-003", "EOT-003", "DT/BS/PL/EOT/2026/03"),
    ("100501 / EOT-005", "EOT-005", "DT/BS/PL/EOT/2026/05"),
    ("TT-02", "TT-02", "DT/BS/PL/TT/2026/14"),
]
_SEED_DOCS = [
    ("Calibration", "Master List of IMTE (BSQMS-QUA-PMP-003, Rev 01)",
     "Master_List_of_IMTE_BSQMS-QUA-PMP-003.xlsx",
     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ("Lifting", "List of Items Inspected 2026-2027 (Lifting Machines)",
     "Lifting_Machines_Inspection_2026-27.jpg", "image/jpeg"),
]


def _d(s):
    return date.fromisoformat(s) if s else None


async def ensure_tables():
    global _READY
    if _READY:
        return
    await db.execute("""
        CREATE TABLE IF NOT EXISTS calib_items (
            id SERIAL PRIMARY KEY,
            category TEXT NOT NULL,
            sl_no INT,
            description TEXT,
            code TEXT,
            make TEXT,
            range_ TEXT,
            tolerance TEXT,
            parameter TEXT,
            least_count TEXT,
            location TEXT,
            internal TEXT,
            external TEXT,
            frequency TEXT,
            last_date DATE,
            next_due DATE,
            remarks TEXT,
            active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMPTZ DEFAULT now(),
            updated_at TIMESTAMPTZ DEFAULT now(),
            updated_by TEXT
        )""")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS calib_docs (
            id SERIAL PRIMARY KEY,
            category TEXT,
            item_id INT,
            title TEXT,
            file_name TEXT,
            mime TEXT,
            data BYTEA,
            onedrive_path TEXT,
            uploaded_by TEXT,
            uploaded_at TIMESTAMPTZ DEFAULT now()
        )""")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS calib_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )""")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS calib_notify_log (
            id SERIAL PRIMARY KEY,
            week_key TEXT,
            channel TEXT,
            recipient TEXT,
            ok BOOLEAN,
            detail TEXT,
            items INT,
            manual BOOLEAN DEFAULT FALSE,
            sent_at TIMESTAMPTZ DEFAULT now()
        )""")
    # one-time seed (only when the register is empty)
    n = await db.fetchval("SELECT count(*) FROM calib_items")
    if not n:
        for r in _SEED_CAL:
            await db.execute(
                "INSERT INTO calib_items (category, sl_no, description, code, range_, tolerance, parameter,"
                " least_count, location, internal, external, frequency, last_date, next_due, updated_by)"
                " VALUES ('Calibration',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,'import')",
                r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], _d(r[11]), _d(r[12]))
        for r in _SEED_LIFT:
            await db.execute(
                "INSERT INTO calib_items (category, sl_no, description, make, code, location, frequency,"
                " last_date, next_due, updated_by) VALUES ('Lifting',$1,$2,$3,$4,$5,'1 YEAR',$6,$7,'import')",
                r[0], r[1], r[2], r[3], r[4], _d(r[5]), _d(r[6]))
    nd = await db.fetchval("SELECT count(*) FROM calib_docs")
    if not nd:
        for cat, title, fname, mime in _SEED_DOCS:
            p = SEED_DIR / fname
            if p.exists():
                await db.execute(
                    "INSERT INTO calib_docs (category, title, file_name, mime, data, uploaded_by)"
                    " VALUES ($1,$2,$3,$4,$5,'import')", cat, title, fname, mime, p.read_bytes())
    # one-time fix (17-Dec-2026): next-due year for MI-006 (3 m tape) and the pressure
    # gauges MI-007..MI-012 was typed as 2026 in the master list; it is 2027.
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='fix_2026_nextdue'"):
        await db.execute(
            "UPDATE calib_items SET next_due = (next_due + INTERVAL '1 year')::date, updated_at=now(),"
            " updated_by='fix: next due year 2027' WHERE category='Calibration' AND active"
            " AND code IN ('MI-006','MI-007','MI-008','MI-009','MI-010','MI-011','MI-012')"
            " AND next_due IN ('2026-10-02','2026-10-11')")
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('fix_2026_nextdue','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 17-Dec-2026: the Salem vernier caliper (M1-006) was removed and then asked back -
    # restore anything removed as "Salem" and renumber the calibration list in its
    # original order. Marker keeps this to a single run.
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='restore_salem'"):
        await db.execute("UPDATE calib_items SET active=TRUE, updated_at=now(), updated_by='restored'"
                         " WHERE NOT active AND updated_by='removed: Salem'")
        await db.execute(
            "UPDATE calib_items c SET sl_no = r.rn FROM (SELECT id, row_number() OVER (ORDER BY id) AS rn"
            " FROM calib_items WHERE active AND category='Calibration') r WHERE c.id = r.id")
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('remove_salem','done'),"
                         " ('restore_salem','done') ON CONFLICT (key) DO NOTHING")
    # 17-Dec-2026: Salem vernier caliper M1-006 dates set to 03-10-2026 / next due 02-10-2026
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='fix_salem_dates'"):
        await db.execute("UPDATE calib_items SET last_date='2026-10-03', next_due='2026-10-02', updated_at=now(),"
                         " updated_by='fix: Salem dates' WHERE category='Calibration' AND code='M1-006'")
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('fix_salem_dates','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 17-Dec-2026: Salem vernier caliper M1-006 dates corrected to 03-10-2026 / 02-10-2027.
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='fix_m1006_dates'"):
        await db.execute("UPDATE calib_items SET last_date='2026-10-03', next_due='2027-10-02', updated_at=now(),"
                         " updated_by='fix: M1-006 dates' WHERE code='M1-006' AND category='Calibration'")
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('fix_m1006_dates','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 18-Dec-2026: vernier caliper M1-006 location is Chennai (was Salem).
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='fix_m1006_chennai'"):
        await db.execute("UPDATE calib_items SET location='CHENNAI', updated_at=now(),"
                         " updated_by='fix: M1-006 location' WHERE code='M1-006' AND category='Calibration'")
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('fix_m1006_chennai','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 18-Dec-2026: Hi Tech Calibration certificates (one scanned PDF per instrument),
    # attached to each item by its code so "View" on that row opens its own certificate.
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='certs_2026_12_18'"):
        cdir = SEED_DIR / "certs"
        for code, certno in _CERTS_2026:
            fn = f"Calibration_Certificate_{code}.pdf"
            p = cdir / fn
            iid = await db.fetchval("SELECT id FROM calib_items WHERE category='Calibration' AND active"
                                    " AND code=$1 ORDER BY id LIMIT 1", code)
            if not (p.exists() and iid):
                continue
            if await db.fetchval("SELECT 1 FROM calib_docs WHERE item_id=$1 AND file_name=$2", iid, fn):
                continue
            await db.execute(
                "INSERT INTO calib_docs (category, item_id, title, file_name, mime, data, uploaded_by)"
                " VALUES ('Calibration',$1,$2,$3,'application/pdf',$4,'import')",
                iid, f"Calibration certificate {code} ({certno})", fn, p.read_bytes())
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('certs_2026_12_18','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 18-Dec-2026: MI-006 is a vernier caliper (certificate HT/CC/260911-04/005, Insize
    # 0-300 mm, least count 0.01 mm) - not a 3 m tape. Fix the row and attach that certificate.
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='mi006_vernier'"):
        iid = await db.fetchval("SELECT id FROM calib_items WHERE category='Calibration' AND active"
                                " AND code='MI-006' ORDER BY id LIMIT 1")
        if iid:
            await db.execute(
                "UPDATE calib_items SET description='VERNIER CALIPER', make='INSIZE', range_='0-300 MM',"
                " tolerance='PLUS OR - 0.5 MM', least_count='0.01 MM', updated_at=now(),"
                " updated_by='fix: MI-006 vernier caliper' WHERE id=$1", iid)
            p = SEED_DIR / "certs" / "Calibration_Certificate_M1-006.pdf"
            fn = "Calibration_Certificate_MI-006.pdf"
            if p.exists() and not await db.fetchval(
                    "SELECT 1 FROM calib_docs WHERE item_id=$1 AND file_name=$2", iid, fn):
                await db.execute(
                    "INSERT INTO calib_docs (category, item_id, title, file_name, mime, data, uploaded_by)"
                    " VALUES ('Calibration',$1,$2,$3,'application/pdf',$4,'import')",
                    iid, "Calibration certificate MI-006 (HT/CC/260911-04/005)", fn, p.read_bytes())
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('mi006_vernier','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 18-Dec-2026: competent-person examination reports (Form - Rule 55A, TN Factories
    # Rules 1950, dated 07.10.2026) for the lifting machines, one PDF per machine,
    # attached by the machine's code so "View" on its row opens its own report.
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='lift_reports_2026_v4'"):
        ldir = SEED_DIR / "lifting"
        for code, tag, tcno in _LIFT_REPORTS_2026:
            fn = f"Lifting_Inspection_{tag}.pdf"
            p = ldir / fn
            iid = await db.fetchval("SELECT id FROM calib_items WHERE category='Lifting' AND active"
                                    " AND code=$1 ORDER BY id LIMIT 1", code)
            if not (p.exists() and iid):
                print("[calib] lifting report not attached:", code)
                continue
            if await db.fetchval("SELECT 1 FROM calib_docs WHERE item_id=$1 AND file_name=$2", iid, fn):
                continue
            await db.execute(
                "INSERT INTO calib_docs (category, item_id, title, file_name, mime, data, uploaded_by)"
                " VALUES ('Lifting',$1,$2,$3,'application/pdf',$4,'import')",
                iid, f"Examination report {tag} ({tcno})", fn, p.read_bytes())
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('lift_reports_2026_v4','done')"
                         " ON CONFLICT (key) DO NOTHING")
    # 18-Dec-2026: TT-02 examined 07.10.2026, next due 06.10.2027 (report DT/BS/PL/TT/2026/14).
    if not await db.fetchval("SELECT 1 FROM calib_settings WHERE key='tt02_dates'"):
        await db.execute("UPDATE calib_items SET last_date='2026-10-07', next_due='2027-10-06', updated_at=now(),"
                         " updated_by='fix: TT-02 dates' WHERE category='Lifting' AND code='TT-02'"
                         " AND last_date IS NULL")
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ('tt02_dates','done')"
                         " ON CONFLICT (key) DO NOTHING")
    _READY = True


# ---------------------------------------------------------------- settings
async def _get_settings() -> dict:
    await ensure_tables()
    rows = await db.fetch("SELECT key, value FROM calib_settings")
    s = {r["key"]: r["value"] for r in rows}
    try:
        wa_ids = json.loads(s.get("wa_emp_ids") or "null")
    except ValueError:
        wa_ids = None
    if wa_ids is None:   # default: Kannan + anyone in HR (by name / designation / department)
        wa_ids = await _default_wa_ids()
    return {"email": s.get("email") or DEFAULT_EMAIL,
            "wa_emp_ids": wa_ids,
            "wa_extra": s.get("wa_extra") or "",
            "enabled": (s.get("enabled") or "1") == "1"}


async def _emp_cols() -> set:
    return {r["column_name"] for r in await db.fetch(
        "SELECT column_name FROM information_schema.columns WHERE lower(table_name)='employees'")}


async def _default_wa_ids() -> list:
    cols = await _emp_cols()
    conds = ["lower(name) LIKE '%kannan%'"]
    for c in ("designation", "department", "role"):
        if c in cols:
            conds.append(f"lower(COALESCE({c},'')) LIKE '%hr%' OR lower(COALESCE({c},'')) LIKE '%human%'")
    act = "AND COALESCE(active, TRUE)" if "active" in cols else ""
    rows = await db.fetch(f"SELECT id FROM employees WHERE ({' OR '.join(conds)}) {act} ORDER BY id")
    return [r["id"] for r in rows]


async def _wa_recipients(st: dict) -> list:
    out, seen = [], set()
    if st["wa_emp_ids"]:
        for r in await db.fetch("SELECT id, COALESCE(name,'') AS name, COALESCE(mobile,'') AS mobile"
                                " FROM employees WHERE id = ANY($1::int[]) ORDER BY name",
                                [int(i) for i in st["wa_emp_ids"]]):
            m = (r["mobile"] or "").strip()
            out.append({"name": r["name"], "mobile": m})
            if m:
                seen.add(re.sub(r"\D", "", m)[-10:])
    for part in re.split(r"[,;\n]", st.get("wa_extra") or ""):
        part = part.strip()
        if not part:
            continue
        nm, _, num = part.rpartition("=") if "=" in part else ("", "", part)
        key = re.sub(r"\D", "", num)[-10:]
        if key and key not in seen:
            seen.add(key)
            out.append({"name": nm.strip() or num.strip(), "mobile": num.strip()})
    return out


# ---------------------------------------------------------------- helpers
def _status(next_due, today=None):
    today = today or _today()
    if not next_due:
        return "nodate"
    if next_due < today:
        return "overdue"
    if (next_due - today).days <= DUE_WINDOW_DAYS:
        return "due"
    return "ok"


def _row(r, today=None):
    d = dict(r)
    d["status"] = _status(d.get("next_due"), today)
    d["days_left"] = (d["next_due"] - (today or _today())).days if d.get("next_due") else None
    return d


def _next_from_freq(last: date, freq: str):
    m = re.search(r"(\d+)\s*(YEAR|YR|MONTH|MON|WEEK|DAY)", (freq or "").upper())
    if not (last and m):
        return None
    n, unit = int(m.group(1)), m.group(2)
    if unit.startswith("Y"):
        try:
            return last.replace(year=last.year + n) - timedelta(days=1)
        except ValueError:   # 29 Feb
            return last.replace(year=last.year + n, day=28) - timedelta(days=1)
    if unit.startswith("MON"):
        import calendar
        y, mth = divmod(last.month - 1 + n, 12)
        yy, mm = last.year + y, mth + 1
        dd = min(last.day, calendar.monthrange(yy, mm)[1])
        return date(yy, mm, dd) - timedelta(days=1)
    if unit.startswith("W"):
        return last + timedelta(weeks=n) - timedelta(days=1)
    return last + timedelta(days=n - 1)


def _fmt(d):
    return d.strftime("%d-%m-%Y") if d else "-"


# ---------------------------------------------------------------- read API
@router.get("/version")
async def version():
    return {"build": CALIB_BUILD}


@router.get("/list")
async def list_items(emp: dict = Depends(require_employee)):
    await ensure_tables()
    today = _today()
    rows = await db.fetch("SELECT * FROM calib_items WHERE active ORDER BY category, sl_no NULLS LAST, id")
    items = [_row(r, today) for r in rows]
    docs = await db.fetch("SELECT id, category, item_id, title, file_name, mime, onedrive_path,"
                          " uploaded_by, uploaded_at, octet_length(data) AS size FROM calib_docs"
                          " ORDER BY uploaded_at DESC, id DESC")
    return _json({"today": today, "window_days": DUE_WINDOW_DAYS, "items": items,
                  "docs": [dict(d) for d in docs], "is_admin": bool(emp.get("is_admin"))})


@router.get("/doc/{doc_id}")
async def get_doc(doc_id: int, dl: int = 0, emp: dict = Depends(require_employee)):
    await ensure_tables()
    r = await db.fetchrow("SELECT file_name, mime, data FROM calib_docs WHERE id=$1", doc_id)
    if not r or r["data"] is None:
        raise HTTPException(404, "File not found")
    disp = "attachment" if dl else "inline"
    fn = re.sub(r'[^\w.\- ]', '_', r["file_name"] or "file")
    return Response(bytes(r["data"]), media_type=r["mime"] or "application/octet-stream",
                    headers={"Content-Disposition": f'{disp}; filename="{fn}"',
                             "Cache-Control": "no-store"})


# ---------------------------------------------------------------- write API
class ItemIn(BaseModel):
    id: int | None = None
    category: str
    sl_no: int | None = None
    description: str
    code: str = ""
    make: str = ""
    range_: str = ""
    tolerance: str = ""
    parameter: str = ""
    least_count: str = ""
    location: str = ""
    internal: str = ""
    external: str = ""
    frequency: str = ""
    last_date: str = ""
    next_due: str = ""
    remarks: str = ""


def _pd(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        raise HTTPException(400, f"Bad date: {s}")


@router.post("/save")
async def save_item(body: ItemIn, emp: dict = Depends(require_employee)):
    _need_admin(emp)
    await ensure_tables()
    if body.category not in CATEGORIES:
        raise HTTPException(400, "Unknown category")
    if not body.description.strip():
        raise HTTPException(400, "Description is required")
    last, nxt = _pd(body.last_date), _pd(body.next_due)
    if last and not nxt:
        nxt = _next_from_freq(last, body.frequency)
    vals = (body.category, body.sl_no, body.description.strip(), body.code.strip(), body.make.strip(),
            body.range_.strip(), body.tolerance.strip(), body.parameter.strip(), body.least_count.strip(),
            body.location.strip(), body.internal.strip(), body.external.strip(), body.frequency.strip(),
            last, nxt, body.remarks.strip(), emp.get("name") or "")
    if body.id:
        await db.execute(
            "UPDATE calib_items SET category=$1, sl_no=$2, description=$3, code=$4, make=$5, range_=$6,"
            " tolerance=$7, parameter=$8, least_count=$9, location=$10, internal=$11, external=$12,"
            " frequency=$13, last_date=$14, next_due=$15, remarks=$16, updated_by=$17, updated_at=now()"
            " WHERE id=$18", *vals, body.id)
        iid = body.id
    else:
        if body.sl_no is None:
            vals = (vals[0], (await db.fetchval(
                "SELECT COALESCE(max(sl_no),0)+1 FROM calib_items WHERE category=$1 AND active",
                body.category)),) + vals[2:]
        iid = await db.fetchval(
            "INSERT INTO calib_items (category, sl_no, description, code, make, range_, tolerance, parameter,"
            " least_count, location, internal, external, frequency, last_date, next_due, remarks, updated_by)"
            " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17) RETURNING id", *vals)
    return {"ok": True, "id": iid, "next_due": nxt}


@router.post("/delete/{item_id}")
async def delete_item(item_id: int, emp: dict = Depends(require_employee)):
    _need_admin(emp)
    await ensure_tables()
    await db.execute("UPDATE calib_items SET active=FALSE, updated_at=now(), updated_by=$2 WHERE id=$1",
                     item_id, emp.get("name") or "")
    return {"ok": True}


class DocIn(BaseModel):
    category: str
    item_id: int | None = None
    title: str = ""
    file_name: str
    data: str                 # data URL
    # optional: record a new calibration / inspection at the same time
    last_date: str = ""
    next_due: str = ""


_MIME_OK = re.compile(r"^data:([\w.+\-/]+);base64,(.+)$", re.S)


async def _to_onedrive(cat, fname, raw, mime):
    try:
        token = await graph.get_token()
        stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
        safe = re.sub(r'[\\/:*?"<>|#%]+', "_", fname or "file")
        path = f"{OD_DIR}/{cat}/{stamp}_{safe}"
        await graph.upload_file(token, path, raw, mime)
        return path
    except Exception as e:
        print("[calib-onedrive]", e)
        return None


@router.post("/doc")
async def upload_doc(body: DocIn, emp: dict = Depends(require_employee)):
    _need_admin(emp)
    await ensure_tables()
    if body.category not in CATEGORIES:
        raise HTTPException(400, "Unknown category")
    m = _MIME_OK.match(body.data or "")
    if not m:
        raise HTTPException(400, "No file received")
    mime = m.group(1)
    raw = base64.b64decode(m.group(2))
    if len(raw) > 4 * 1024 * 1024:
        raise HTTPException(400, "File is larger than 4 MB")
    title = body.title.strip() or body.file_name
    item = None
    if body.item_id:
        item = await db.fetchrow("SELECT * FROM calib_items WHERE id=$1", body.item_id)
        if not item:
            raise HTTPException(404, "Item not found")
        if not body.title.strip():
            title = f"{item['code'] or item['description']} - certificate"
    od = await _to_onedrive(body.category, body.file_name, raw, mime)
    did = await db.fetchval(
        "INSERT INTO calib_docs (category, item_id, title, file_name, mime, data, onedrive_path, uploaded_by)"
        " VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING id",
        body.category, body.item_id, title, body.file_name, mime, raw, od, emp.get("name") or "")
    nxt = None
    if item and body.last_date:
        last = _pd(body.last_date)
        nxt = _pd(body.next_due) or _next_from_freq(last, item["frequency"])
        await db.execute("UPDATE calib_items SET last_date=$1, next_due=$2, updated_at=now(), updated_by=$3"
                         " WHERE id=$4", last, nxt, emp.get("name") or "", body.item_id)
    return {"ok": True, "id": did, "onedrive": bool(od), "next_due": nxt}


@router.post("/doc/{doc_id}/delete")
async def delete_doc(doc_id: int, emp: dict = Depends(require_employee)):
    _need_admin(emp)
    await ensure_tables()
    await db.execute("DELETE FROM calib_docs WHERE id=$1", doc_id)
    return {"ok": True}


# ---------------------------------------------------------------- notifications
class SettingsIn(BaseModel):
    email: str = ""
    wa_emp_ids: list[int] = []
    wa_extra: str = ""
    enabled: bool = True


@router.get("/settings")
async def get_settings(emp: dict = Depends(require_employee)):
    _need_admin(emp)
    st = await _get_settings()
    cols = await _emp_cols()
    extra = ", COALESCE(designation,'') AS designation" if "designation" in cols else ", '' AS designation"
    act = "WHERE COALESCE(active, TRUE)" if "active" in cols else ""
    staff = await db.fetch(f"SELECT id, COALESCE(name,'') AS name, COALESCE(mobile,'') AS mobile{extra}"
                           f" FROM employees {act} ORDER BY name")
    log = await db.fetch("SELECT * FROM calib_notify_log ORDER BY sent_at DESC, id DESC LIMIT 30")
    return _json({"settings": st, "staff": [dict(s) for s in staff],
                  "recipients": await _wa_recipients(st), "template": WA_TEMPLATE,
                  "log": [dict(r) for r in log]})


@router.post("/settings")
async def save_settings(body: SettingsIn, emp: dict = Depends(require_employee)):
    _need_admin(emp)
    await ensure_tables()
    for k, v in (("email", body.email.strip() or DEFAULT_EMAIL),
                 ("wa_emp_ids", json.dumps([int(i) for i in body.wa_emp_ids])),
                 ("wa_extra", body.wa_extra.strip()),
                 ("enabled", "1" if body.enabled else "0")):
        await db.execute("INSERT INTO calib_settings (key, value) VALUES ($1,$2)"
                         " ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", k, v)
    return {"ok": True}


async def _due_items(today):
    rows = await db.fetch("SELECT * FROM calib_items WHERE active AND next_due IS NOT NULL"
                          " AND next_due <= $1 ORDER BY next_due, category, sl_no",
                          today + timedelta(days=DUE_WINDOW_DAYS))
    return [_row(r, today) for r in rows]


def _mail_html(items, today):
    def tr(i, it):
        od = it["status"] == "overdue"
        col = "#c0241c" if od else "#9a6a1a"
        days = it["days_left"]
        left = f"Overdue by {-days} day(s)" if days < 0 else (f"Due in {days} day(s)" if days else "Due today")
        bg = "#ffffff" if i % 2 else "#f6f8fb"
        return (f'<tr style="background:{bg}"><td style="padding:6px 8px;border:1px solid #d6dde6">{i}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6">{it["category"]}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6">{it["description"] or ""}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6">{it["code"] or ""}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6">{it["location"] or ""}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6">{_fmt(it["last_date"])}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6;font-weight:700">{_fmt(it["next_due"])}</td>'
                f'<td style="padding:6px 8px;border:1px solid #d6dde6;color:{col};font-weight:700">{left}</td></tr>')
    od = sum(1 for it in items if it["status"] == "overdue")
    od_txt = (' (<b style="color:#c0241c">%d already overdue</b>)' % od) if od else ""
    head = "".join(f'<th style="padding:7px 8px;border:1px solid #0a4a72;background:#00578C;color:#fff;text-align:left">{h}</th>'
                   for h in ("#", "Register", "Description", "Code / Sl. No.", "Location", "Last done", "Next due", "Status"))
    return (f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:13px;color:#1e1d1d">'
            f'<p>Dear Team,</p><p>The following <b>{len(items)}</b> calibration / lifting-equipment '
            f'item(s) are due within the next {DUE_WINDOW_DAYS} days'
            f'{od_txt}. '
            f'Please arrange calibration / inspection and upload the new certificate in QMS.</p>'
            f'<table style="border-collapse:collapse;font-size:12.5px">{"<tr>" + head + "</tr>"}'
            f'{"".join(tr(i + 1, it) for i, it in enumerate(items))}</table>'
            f'<p style="margin-top:14px">Open the register: <a href="https://qms.bharatsteels.in/calib">'
            f'qms.bharatsteels.in/calib</a></p>'
            f'<p style="color:#6b7a90;font-size:11.5px">Weekly reminder from Bharat Steel QMS - sent every Monday '
            f'while items are within {DUE_WINDOW_DAYS} days of their due date or overdue. '
            f'Report date {_fmt(today)}.</p></div>')


def _wa_summary(items):
    parts = []
    for it in items:
        tag = "OVERDUE" if it["status"] == "overdue" else "due"
        parts.append(f"{it['code'] or it['description']} ({(it['description'] or '')[:28]}) {tag} {_fmt(it['next_due'])}")
    s = "; ".join(parts)
    if len(s) > 900:
        s = s[:880].rsplit(";", 1)[0] + f"; +more (see QMS)"
    return s


async def send_reminder(manual: bool = False, dry: bool = False, force: bool = False):
    """Send the weekly digest. Automatic runs: Monday from 10:00 IST, once per ISO week."""
    await ensure_tables()
    now = datetime.now(IST)
    today = now.date()
    wk = f"{today.isocalendar()[0]}-W{today.isocalendar()[1]:02d}"
    st = await _get_settings()
    if not manual and not force:
        if not st["enabled"]:
            return {"skipped": "disabled"}
        if today.weekday() != 0 or now.hour < 10:
            return {"skipped": "not Monday 10:00+"}
        done = await db.fetchval("SELECT count(*) FROM calib_notify_log WHERE week_key=$1 AND NOT manual AND ok",
                                 wk)
        if done:
            return {"skipped": f"already sent for {wk}"}
    items = await _due_items(today)
    if not items:
        return {"skipped": "nothing due within 30 days", "week": wk}
    recips = await _wa_recipients(st)
    if dry:
        return {"week": wk, "items": len(items), "email": st["email"],
                "whatsapp": recips, "summary": _wa_summary(items)}
    out = {"week": wk, "items": len(items), "results": []}
    od = sum(1 for it in items if it["status"] == "overdue")
    subj = (f"Calibration / Lifting inspection due - {len(items)} item(s)"
            + (f", {od} overdue" if od else "") + f" ({_fmt(today)})")
    ok, det = await graph.send_mail(st["email"], subj, _mail_html(items, today))
    out["results"].append({"channel": "email", "to": st["email"], "ok": ok, "detail": det})
    await db.execute("INSERT INTO calib_notify_log (week_key, channel, recipient, ok, detail, items, manual)"
                     " VALUES ($1,'email',$2,$3,$4,$5,$6)", wk, st["email"], ok, det[:300], len(items), manual)
    params = [str(len(items)), _wa_summary(items)]
    for r in recips:
        if not r["mobile"]:
            ok2, det2 = False, "no mobile number on this staff record"
        else:
            ok2, det2 = await wati.send_template(WA_TEMPLATE, r["mobile"], params, broadcast="calibration_due")
        out["results"].append({"channel": "whatsapp", "to": f"{r['name']} {r['mobile']}", "ok": ok2, "detail": det2})
        await db.execute("INSERT INTO calib_notify_log (week_key, channel, recipient, ok, detail, items, manual)"
                         " VALUES ($1,'whatsapp',$2,$3,$4,$5,$6)", wk, f"{r['name']} {r['mobile']}".strip(),
                         ok2, (det2 or "")[:300], len(items), manual)
    return out


@router.post("/notify-now")
async def notify_now(dry: int = 0, emp: dict = Depends(require_employee)):
    _need_admin(emp)
    return _json(await send_reminder(manual=True, dry=bool(dry)))


@router.get("/run-weekly")
async def run_weekly(token: str = Query(default=""), dry: int = 0):
    """Cron entry (also called from /maint/run-reminders every hour)."""
    if not AGENT_TOKEN or token != AGENT_TOKEN:
        raise HTTPException(401, "bad token")
    return _json(await send_reminder(dry=bool(dry)))
