"""Correct breakdown / unscheduled-PM start-end times against actual SAP production
windows (Coil In -> Coil OUT) on the same machine and date.

When a recorded downtime overlaps a time the machine was actually RUNNING (per the
Daily Production Report / SAP Schedule Execution), the recorded time is wrong. The
downtime is shifted - keeping the same duration - to the nearest idle gap inside the
09:00-19:00 plant working window. Only the three production machines (M/C-001 CTL-1,
M/C-002 CTL-2, M/C-015 Shearing) have a production record; every other asset is
returned unchanged.

Production windows use the SAME split/clip method as the DPR utilisation report:
a coil left overnight (Coil OUT earlier than Coil In) is split - evening on its own
date, morning on the next working day. Pure module: build_intervals() takes the
already-fetched dpr_lines rows; no network here.
"""
from datetime import date, datetime, time
from . import dpr_build

# SAP machine code -> maintenance asset code
SAP2CODE = {"MACHINE01 (MDS)": "M/C-001", "MACHINE02 (MDS)": "M/C-002",
            "MACHINE15 (MDS)": "M/C-015"}
PROD_CODES = set(SAP2CODE.values())
WLO, WHI = 9 * 60, 19 * 60   # 09:00-19:00 plant working window for downtime


def _tmin(v):
    if v is None or v == "":
        return None
    if isinstance(v, (time, datetime)):
        return v.hour * 60 + v.minute
    s = str(v).strip()
    if ":" not in s:
        return None
    try:
        hh, mm = s.split(":")[:2]
        return int(hh) * 60 + int(mm)
    except Exception:
        return None


def hm(m):
    if m is None or m == "":
        return ""
    m = int(round(m))
    if m >= 1440:
        return "%02d:%02d (+1d)" % (((m - 1440) // 60) % 24, (m - 1440) % 60)
    return "%02d:%02d" % (m // 60, m % 60)


def _merge(iv):
    iv = sorted(iv)
    out = []
    for s, e in iv:
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def build_intervals(lines):
    """dpr_lines.csv rows -> {(asset_code, date): [(start_min, end_min), ...]} of actual
    production. Overnight coils split to the next working day (evening clipped to 19:00,
    morning from 09:00) - same method as the DPR."""
    try:
        rbm = dpr_build.build_rows(lines)
    except Exception:
        return {}
    try:
        rbm, _ = dpr_build.clean_open_entries(rbm)
    except Exception:
        pass
    prod = {}
    for sap, rows in rbm.items():
        code = SAP2CODE.get(sap)
        if not code:
            continue
        for x in rows:
            if x.get("process") != "Completed" or x.get("cin") is None or x.get("cout") is None:
                continue
            s0 = x["cin"].hour * 60 + x["cin"].minute
            e0 = x["cout"].hour * 60 + x["cout"].minute
            d = x["date"]
            if not isinstance(d, date):
                continue
            if e0 > s0:
                prod.setdefault((code, d), []).append((s0, e0))
            else:                                   # overnight coil
                if s0 < WHI:
                    prod.setdefault((code, d), []).append((s0, WHI))
                nd = dpr_build._next_working(d)
                if e0 > WLO:
                    prod.setdefault((code, nd), []).append((WLO, e0))
    for k in prod:
        prod[k] = _merge(prod[k])
    return prod


def _intersect(a, P):
    out = []
    for s, e in P:
        lo, hi = max(a[0], s), min(a[1], e)
        if hi > lo:
            out.append((lo, hi))
    return out


def _fin(res):
    res["start"] = hm(res["cs"])
    res["end"] = hm(res["ce"])
    return res


def correct(prod, code, d, start_v, end_v):
    """Return dict with: cs/ce (minutes or None), start/end ('HH:MM' / 'HH:MM (+1d)'),
    changed(bool), status, overlap, prod_txt, overnight(bool). `prod` is build_intervals()."""
    code = (str(code or "")).strip()
    if isinstance(d, datetime):
        d = d.date()
    bs, be = _tmin(start_v), _tmin(end_v)
    P = prod.get((code, d), []) if (code in PROD_CODES and isinstance(d, date)) else []
    res = {"cs": bs, "ce": be, "changed": False, "status": "", "overlap": "",
           "prod_txt": "; ".join("%s-%s" % (hm(s), hm(e)) for s, e in P), "overnight": False}
    if bs is None and be is None:
        res.update(cs=None, ce=None, status="No recorded time"); return _fin(res)
    if bs is None or be is None:
        res.update(cs=None, ce=None, status="No end time recorded"); return _fin(res)
    crossed = be <= bs
    be_eff = be + 1440 if crossed else be
    res["overnight"] = crossed
    if be_eff <= bs:
        res["status"] = "Zero/invalid recorded time"; return _fin(res)
    res["ce"] = be_eff
    night = " (overnight)" if crossed else ""
    if code not in PROD_CODES:
        res["status"] = "Unchanged (no production line)"; return _fin(res)
    if not P:
        res["status"] = "No clash - no production that day" + night; return _fin(res)
    on_end = min(be_eff, 1440)
    ov = _intersect((bs, on_end), P)
    if not ov:
        res["status"] = "No clash - outside production" + night; return _fin(res)
    res["overlap"] = "; ".join("%s-%s" % (hm(s), hm(e)) for s, e in ov)
    D = be_eff - bs
    lo = min(WLO, P[0][0], bs)
    hi = max(WHI, P[-1][1])
    gaps = []
    cur = lo
    for s, e in P:
        if s > cur:
            gaps.append((cur, s))
        cur = max(cur, e)
    gaps.append((cur, max(hi, cur) + 100000))        # open-ended trailing idle
    best = None
    for gs, ge in gaps:
        if ge - gs >= D:
            cand = min(max(bs, gs), ge - D)
            dist = abs(cand - bs)
            if best is None or dist < best[0] or (dist == best[0] and cand < best[1]):
                best = (dist, cand)
    fits = best is not None and best[1] + D <= max(hi, P[-1][1])
    if fits:
        res.update(cs=best[1], ce=best[1] + D, changed=True,
                   status="Corrected - shifted to idle gap" + night)
    else:
        endp = max(e for s, e in P if not (e <= bs or s >= on_end))
        res.update(cs=endp, ce=endp + D, changed=True,
                   status="Corrected - downtime exceeds idle time, review" + night)
    return _fin(res)
