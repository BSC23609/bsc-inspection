"""One-off: record the 2026 customer quality complaints (3 x Wheels India job work,
1 x Prabha Automotive) in the complaint register as CMP-2026-001..004, numbered by
receiving date, and create their 8D reports BSC-8D-2026-001..004 (doc BSCQMS-QUA-003).

GET /quality/admin/ccseed/preview?token=   -> what will be written (no changes)
GET /quality/admin/ccseed/apply?token=&confirm=yes
    upserts the 4 complaints + 4 8D reports, regenerates their PDFs, updates
    Complaints_Log.xlsx / Complaints_Register.csv, and rewrites 8D_Register.csv.
The internal BSC-QC complaints raised on SAIL are not touched.
"""
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from .. import db, graph, odsync
from ..config import ONEDRIVE_BASE, AGENT_TOKEN
from . import complaint as C
from . import eightd as E

router = APIRouter(prefix="/quality/admin/ccseed", tags=["ccseed"])
IST = ZoneInfo("Asia/Kolkata")

SIGN = {"d8_prepared": "Primith P - Executive PPC",
        "d8_reviewed": "Vignesh A - Quality Inspector",
        "d8_approved": "Kannan K - VP Operation"}

COMPLAINTS = [
    dict(complaint_no="CMP-2026-001", qc_date="2026-04-21", customer_name="WHEELS INDIA",
         filed_by="Wheels India", dimensions="11.2 x 1250 x 1834 (WIR006) - job work",
         quantity="12 nos", handler="Primith P",
         defect_description="Plate length undersize: plates of 11.2 x 1250 x 1834 mm (WIR006) "
                            "received shorter than the specified length. Detected at the customer's process.",
         resolution="Containment: 100% inspection of all plates and machine settings checked. "
                    "Machine length setting moved to the upper setting; work instruction updated. "
                    "8D report BSC-8D-2026-001; customer accepted on 21-04-2026.",
         closed="2026-04-27", eightd="BSC-8D-2026-001"),
    dict(complaint_no="CMP-2026-002", qc_date="2026-07-07",
         customer_name="PRABHA AUTOMOTIVE ENGINEERS PVT LTD - UNIT 10",
         customer_email="sqah3@prabhaengineers.com", filed_by="Sankaran. R", grade="CR D",
         dimensions="2 x 1250 x 2491 CR D", batch_number="D103282103", tc_number="2026069583",
         invoice_no="TN2600709330", invoice_date="2026-06-30", quantity="342 no's", mill="SAIL",
         vendor_name="SAIL", handler="SHIVAM Shroff (BSC/017)",
         defect_description="2mm sheet Width variation observed. (Spec: 1250mm, Actual: 1267mm & 1269mm)",
         resolution="Width traced to the as-received mother coil (mill-edge width); the CTL process "
                    "cuts to length only and does not change width. Taken up with the coil supplier (SAIL). "
                    "Coil width now checked against the customer requirement at inward and order review. "
                    "Customer accepted (15-07-2026) and closed the complaint. 8D report BSC-8D-2026-002.",
         photos=[f"{ONEDRIVE_BASE}/Customer Complaints/CMP-2026-002/photo-1.png",
                 f"{ONEDRIVE_BASE}/Customer Complaints/CMP-2026-002/photo-2.png"],
         closed="2026-07-14", eightd="BSC-8D-2026-002"),
    dict(complaint_no="CMP-2026-003", qc_date="2026-08-07", customer_name="WHEELS INDIA",
         filed_by="Wheels India", dimensions="11.2 x 245 x 1834 (WIR006) - job work",
         quantity="350 nos", handler="Primith P",
         defect_description="Strip width oversize on 11.2 x 245 x 1834 mm (WIR006): specification "
                            "max 248 mm, observed 250-251 mm.",
         resolution="Containment: 100% width inspection of available and customer-end stock. "
                    "Additional stopper locking provided on the shearing machine; control plan updated. "
                    "8D report BSC-8D-2026-003; customer accepted on 07-08-2026.",
         closed="2026-08-07", eightd="BSC-8D-2026-003"),
    dict(complaint_no="CMP-2026-004", qc_date="2026-08-12", customer_name="WHEELS INDIA",
         filed_by="Wheels India", dimensions="16 x 218 x 1970 (WIR006) - job work",
         quantity="348 nos", handler="Primith P",
         defect_description="Strip width oversize on 16 x 218 x 1970 mm (WIR006): specification "
                            "max 218 mm, observed 222-223 mm.",
         resolution="Containment: 100% width inspection of available and customer-end stock. "
                    "Additional stopper locking provided on the shearing machine; control plan updated. "
                    "8D report BSC-8D-2026-004; customer accepted on 13-08-2026.",
         closed="2026-08-13", eightd="BSC-8D-2026-004"),
]

_SHEAR_WHY = ("Why 1: Strip width above the maximum - Why 2: front / back gauge not at the required "
              "setting - Why 3: stopper shifted during the run - Why 4: stopper locking was loose - "
              "Why 5: existing locking arrangement was not sufficient, so the stopper locking was modified.")


def _shear(rno, cmp, rdate, part, spec, obs, qty, close):
    return dict(
        report_no=rno, report_date=rdate, customer="WHEELS INDIA", part=part, ncr_ref=cmp,
        priority="High", status="Closed", details=dict(
            d1_champion="Kannan K - VP Operation", d1_leader="Primith P - Executive PPC",
            d1_members="Kannan K - VP Operation (Champion)\nPrimith P - Executive PPC\n"
                       "Vignesh A - Quality Inspector\nSuryadev - Quality Engineer",
            d2_problem=f"Strips of size {part.replace('X', ' x ')} supplied to Wheels India under job "
                       f"work were found oversize in width. Specification: max {spec} mm; observed "
                       f"{obs} mm.\nIS: width oversize. IS NOT: length, thickness or surface defect.",
            d2_where="Wheels India - customer end", d2_when=_dmy(rdate),
            d2_detected="Customer inspection", d2_qty=qty,
            d3_containment="1. 100% width inspection of available stock and customer-end stock - "
                           f"Quality Engineer - {_dmy(rdate)} - Closed",
            d4_root_cause="Occurrence: the shearing width setting was not adequately controlled. The "
                          "stopper locking was loose, so the stopper shifted and the front / back gauge "
                          "was not held at the required setting.",
            d4_why=_SHEAR_WHY,
            d4_escape="Inspection frequency and monitoring of strip width during the shearing run were "
                      "not sufficient to catch the drift before dispatch.",
            d5_corrective="1. Additional locking arrangement provided for the stopper - Operator / "
                          "Maintenance - Implemented",
            d6_implement="100% inspection of sheared plates after fitting the additional stopper locking; "
                         "width found within specification. Validated by Quality.",
            d7_prevent="1. Control plan updated for critical strips (width check frequency).\n"
                       "2. All shearing products reviewed for width variation.\n"
                       "Lesson learned: 100% inspection before dispatch for critical strips.",
            d8_close_date=close, d8_customer_accept=close,
            d8_recognition="Customer accepted the corrective actions and the complaint is closed. "
                           "Team recognised for quick containment and closure.",
            **SIGN))


def _dmy(iso):
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d-%m-%Y")


EIGHTDS = [
    dict(report_no="BSC-8D-2026-001", report_date="2026-04-27", customer="WHEELS INDIA",
         part="11.2X1250X1834 WIR006", ncr_ref="CMP-2026-001", priority="High", status="Closed",
         details=dict(
             d1_champion="Kannan K - VP Operation", d1_leader="Primith P - Executive PPC",
             d1_members="Kannan K - VP Operation (Champion)\nPrimith P - Executive PPC\n"
                        "Subulakshmi - Executive PPC\nVignesh A - Quality Engineer",
             d2_problem="Plates of size 11.2 x 1250 x 1834 mm (WIR006) supplied to Wheels India under "
                        "job work were found shorter than the specified length.\n"
                        "IS: plate length undersize. IS NOT: oversize, width or surface defect.",
             d2_where="Wheels India - customer process", d2_when="21-04-2026",
             d2_detected="At the customer's process", d2_qty="12 nos",
             d3_containment="1. 100% inspection of all plates - Quality - 21-04-2026 - Closed\n"
                            "2. Machine settings checked during the process - Operator - 21-04-2026 - Closed",
             d4_root_cause="Occurrence: the machine length parameter was kept at the lower / middle level "
                           "of the setting, so the cut plate length was insufficient.",
             d4_why="Why 1: Plate length short - Why 2: length setting at the lower / middle level - "
                    "Why 3: set-up not verified against the required length before regular production.",
             d4_escape="The machine setting was not verified during set-up.",
             d5_corrective="1. Machine setting adjusted to the upper setting to achieve the required plate "
                           "length - Operator - 21-04-2026 - Implemented",
             d6_implement="Production run after the setting adjustment; plate length verified through the "
                          "QI report and HMI display. Validated by Yuvaraj (Machine Operator). PCA "
                          "implemented on 21-04-2026.",
             d7_prevent="1. Work instruction updated with the correct (upper-level) setting - Operator - "
                        "25-04-2026 - Completed\n2. Periodic audit of machine parameters - VP Operation - "
                        "25-04-2026 - Planned\nLessons learned: set-up verification and first-piece "
                        "inspection before regular production.",
             d8_close_date="2026-04-27", d8_customer_accept="2026-04-21",
             d8_recognition="Customer accepted the corrective action and the complaint is closed.",
             **SIGN)),
    dict(report_no="BSC-8D-2026-002", report_date="2026-07-07",
         customer="PRABHA AUTOMOTIVE ENGINEERS PVT LTD - UNIT 10",
         part="2 x 1250 x 2491 CR D (Batch D103282103)", ncr_ref="CMP-2026-002", priority="Medium",
         status="Closed", details=dict(
             d1_champion="Kannan K - VP Operation", d1_leader="Primith P - Executive PPC",
             d1_members="Kannan K - VP Operation (Champion)\nPrimith P - Executive PPC\n"
                        "SHIVAM Shroff - Complaint handler\nVignesh A - Quality Inspector",
             d2_problem="The customer reported width variation on 2 x 1250 x 2491 mm CR D sheets "
                        "(batch D103282103, TC 2026069583, invoice TN2600709330 dated 30-06-2026). "
                        "Specified width 1250 mm; measured 1267 mm and 1269 mm.",
             d2_where="Prabha Automotive Engineers - Unit 10 (incoming)", d2_when="07-07-2026",
             d2_detected="Customer incoming inspection", d2_qty="342 nos (supplied lot)",
             d3_containment="1. Balance stock of the same batch checked for width - Quality - Closed\n"
                            "2. Material Test Certificate and inward inspection record of the coil "
                            "reviewed - Quality - Closed\n"
                            "3. Measurements and photos shared with the coil supplier (SAIL) - "
                            "Quality / Purchase - Closed",
             d4_root_cause="The sheet width corresponds to the width of the incoming mother coil as "
                           "received from the supplier (mill-edge coil). Cut-to-length processing cuts "
                           "the sheets to length only and does not change the coil width, so the "
                           "variation comes from the as-received coil width and did not arise in "
                           "BSC processing.",
             d4_why="Why 1: Sheet width above 1250 mm - Why 2: sheet width equals the as-received coil "
                    "width (CTL does not trim width) - Why 3: coil supplied with a mill-edge width above "
                    "the nominal 1250 mm.",
             d4_escape="The as-received coil width was not compared with the customer's specific width "
                       "requirement at inward inspection and order review before processing.",
             d5_corrective="1. Width deviation taken up with the coil supplier (SAIL) for correction at "
                           "source - Quality / Purchase - Completed\n"
                           "2. Customer width requirement captured at order review and matched to the "
                           "coil allotted for processing - Sales / PPC - Implemented",
             d6_implement="Inward inspection records the actual coil width against the customer's "
                          "requirement before the coil is released to CTL; coils outside the requirement "
                          "are held and reviewed with Sales. Effectiveness monitored on subsequent "
                          "supplies to the customer.",
             d7_prevent="1. Inward inspection checklist: coil width vs customer requirement added - Quality\n"
                        "2. Order review: customer width tolerance recorded and coils allotted to suit - "
                        "Sales / PPC\n3. Supplier feedback shared with SAIL on mill-edge width control",
             d8_close_date="2026-07-14", d8_customer_accept="2026-07-15",
             d8_recognition="The width variation was traced to the as-received coil and taken up with the "
                            "supplier. The customer accepted the explanation and actions and closed the "
                            "complaint.",
             **SIGN)),
    _shear("BSC-8D-2026-003", "CMP-2026-003", "2026-08-07", "11.2X245X1834 WIR006", 248, "250-251",
           "350 nos", "2026-08-07"),
    _shear("BSC-8D-2026-004", "CMP-2026-004", "2026-08-12", "16X218X1970 WIR006", 218, "222-223",
           "348 nos", "2026-08-13"),
]


def _auth(token):
    if not AGENT_TOKEN or token != AGENT_TOKEN:
        raise HTTPException(401, "bad token")


def _d(s):
    return date.fromisoformat(s) if s else None


@router.get("/preview")
async def preview(token: str = Query("")):
    _auth(token)
    return JSONResponse({"complaints": [{k: c.get(k) for k in ("complaint_no", "qc_date", "customer_name",
                                                                 "dimensions", "quantity")} for c in COMPLAINTS],
                         "eightd": [{k: e[k] for k in ("report_no", "report_date", "customer", "part",
                                                         "ncr_ref", "status")} for e in EIGHTDS]})


@router.get("/apply")
async def apply(token: str = Query(""), confirm: str = Query("")):
    _auth(token)
    if confirm != "yes":
        raise HTTPException(400, "confirm=yes required")
    await C.ensure_table()
    await E.ensure_table()
    out = {"complaints": [], "eightd": []}
    for c in COMPLAINTS:
        closed = c.get("closed")
        log = [{"at": _dmy(c["qc_date"]), "by": c.get("handler") or "", "action": "received",
                "from": "", "to": "Open", "note": "Complaint received from the customer"},
               {"at": _dmy(closed) if closed else "", "by": c.get("handler") or "", "action": "close",
                "from": "Open", "to": "Closed", "note": f"Closed with 8D report {c['eightd']}"}]
        payload = {"assets": {"attachments": {}, "photos": c.get("photos") or []},
                   "eightd_ref": c["eightd"], "recorded_by": "register update 28-12-2026"}
        upd = datetime.fromisoformat(closed + "T18:00:00+05:30") if closed else None
        await db.execute(
            "INSERT INTO quality_complaints (complaint_no,source,filed_by,qc_date,customer_name,"
            "customer_email,grade,dimensions,batch_number,tc_number,invoice_no,invoice_date,quantity,"
            "mill,vendor_name,defect_description,status,resolution,payload,created_by,handler,"
            "decision,stage_log,created_at,updated_at) VALUES ($1,'Customer',$2,$3,$4,$5,$6,$7,$8,$9,$10,"
            "$11,$12,$13,$14,$15,'Closed',$16,$17,$18,$19,'Close Internally',$20,$21,$22) "
            "ON CONFLICT (complaint_no) DO UPDATE SET source='Customer',filed_by=EXCLUDED.filed_by,"
            "qc_date=EXCLUDED.qc_date,customer_name=EXCLUDED.customer_name,customer_email=EXCLUDED.customer_email,"
            "grade=EXCLUDED.grade,dimensions=EXCLUDED.dimensions,batch_number=EXCLUDED.batch_number,"
            "tc_number=EXCLUDED.tc_number,invoice_no=EXCLUDED.invoice_no,invoice_date=EXCLUDED.invoice_date,"
            "quantity=EXCLUDED.quantity,mill=EXCLUDED.mill,vendor_name=EXCLUDED.vendor_name,"
            "defect_description=EXCLUDED.defect_description,status='Closed',resolution=EXCLUDED.resolution,"
            "payload=EXCLUDED.payload,handler=EXCLUDED.handler,decision=EXCLUDED.decision,"
            "stage_log=EXCLUDED.stage_log,updated_at=EXCLUDED.updated_at",
            c["complaint_no"], c.get("filed_by", ""), _d(c["qc_date"]), c["customer_name"],
            c.get("customer_email", ""), c.get("grade", ""), c.get("dimensions", ""),
            c.get("batch_number", ""), c.get("tc_number", ""), c.get("invoice_no", ""),
            _d(c.get("invoice_date")), c.get("quantity", ""), c.get("mill", ""), c.get("vendor_name", ""),
            c["defect_description"], c["resolution"], json.dumps(payload), "Primith P",
            c.get("handler", ""), json.dumps(log),
            datetime.fromisoformat(c["qc_date"] + "T10:00:00+05:30"), upd)
        out["complaints"].append({"no": c["complaint_no"], "onedrive": await C.od_sync(c["complaint_no"])})

    for e in EIGHTDS:
        await db.execute(
            "INSERT INTO eightd_reports (report_no,report_date,customer,part,ncr_ref,priority,status,"
            "details,created_by,created_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'Primith P',$9) "
            "ON CONFLICT (report_no) DO UPDATE SET report_date=EXCLUDED.report_date,"
            "customer=EXCLUDED.customer,part=EXCLUDED.part,ncr_ref=EXCLUDED.ncr_ref,"
            "priority=EXCLUDED.priority,status=EXCLUDED.status,details=EXCLUDED.details,"
            "created_by='Primith P',created_at=EXCLUDED.created_at,updated_at=now()",
            e["report_no"], _d(e["report_date"]), e["customer"], e["part"], e["ncr_ref"],
            e["priority"], e["status"], json.dumps(e["details"]),
            datetime.fromisoformat(e["report_date"] + "T10:00:00+05:30"))

    # 8D register: rewrite from the DB so it holds one current line per report
    tok = await graph.get_token()
    old = await graph.read_text(tok, E.CSV_PATH) or ""
    if old:
        stamp = datetime.now(IST).strftime("%Y%m%d-%H%M")
        await graph.upload_file(tok, f"{ONEDRIVE_BASE}/8D reports/8D_Register_backup_{stamp}.csv",
                                old.encode("utf-8"), "text/csv")
    await graph.upload_file(tok, E.CSV_PATH,
                            b"Report No,Date,Customer,Part,NCR Ref,Priority,Status,PDF,Created By,Created At\n",
                            "text/csv")
    rows = await db.fetch("SELECT report_no FROM eightd_reports ORDER BY report_no")
    for r in rows:
        out["eightd"].append({"no": r["report_no"], "onedrive": await E.od_sync(r["report_no"])})
    # OneDrive reads lag behind writes, so per-report appends can overwrite each other:
    # write the whole register once at the end.
    full = await db.fetch("SELECT * FROM eightd_reports ORDER BY report_no")
    lines = ["Report No,Date,Customer,Part,NCR Ref,Priority,Status,PDF,Created By,Created At"]
    for r in full:
        ca = r["created_at"]
        lines.append(odsync.csv_line([r["report_no"], str(r["report_date"] or ""), r["customer"] or "",
                                      r["part"] or "", r["ncr_ref"] or "", r["priority"] or "",
                                      r["status"] or "", r["pdf_path"] or "", r["created_by"] or "",
                                      ca.astimezone(IST).strftime("%d-%b-%Y %H:%M") if ca else ""]).rstrip("\n"))
    await graph.upload_file(tok, E.CSV_PATH, ("\n".join(lines) + "\n").encode("utf-8"), "text/csv")
    out["register_rows"] = len(full)

    # Complaint register CSV: rebuild from the database (all complaints, by number)
    qs = await db.fetch("SELECT * FROM quality_complaints ORDER BY complaint_no")
    ql = ["Complaint No,Source,Date,Filed By,Customer,Grade,Batch,Invoice,Qty (T),Mill,"
          "Vendor,Status,Defect,Created By,Created At"]
    for r in qs:
        ca = r["created_at"]
        ql.append(odsync.csv_line([r["complaint_no"], r["source"] or "", str(r["qc_date"] or ""),
                                   r["filed_by"] or "", r["customer_name"] or "", r["grade"] or "",
                                   r["batch_number"] or "", r["invoice_no"] or "", r["quantity"] or "",
                                   r["mill"] or "", r["vendor_name"] or "", r["status"] or "",
                                   r["defect_description"] or "", r["created_by"] or "",
                                   ca.astimezone(IST).strftime("%d-%b-%Y %H:%M") if ca else ""]).rstrip("\n"))
    await graph.upload_file(tok, C.CSV_PATH, ("\n".join(ql) + "\n").encode("utf-8"), "text/csv")
    out["complaint_register_rows"] = len(qs)
    return JSONResponse(json.loads(json.dumps(out, default=str)))
