"""Vercel entrypoint — exposes the FastAPI ASGI app as `app`."""
import os
import sys

# make the project root importable (…/app, …/templates, …/static)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import APP_NAME
from app.routers import pages, dg, coil, quality, shearing, pdi, eightd, complaint, admin, customer, pwa, forgot, maint, analysis, purchase, consumer, inspcoverage, calib, dpr, qrecover, docno, ccseed

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None)


@app.middleware("http")
async def _hub_frame(request, call_next):
    # The group hub (app.thebharatsteelgroup.com) may show QMS inside its own tabs; no other site may frame it.
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = ("frame-ancestors 'self' https://app.thebharatsteelgroup.com "
                                               "https://bsg-hub-one.vercel.app")
    if "x-frame-options" in resp.headers:
        del resp.headers["x-frame-options"]
    return resp

# Static assets (Vercel also serves /static directly; this covers local runs)
_static_dir = os.path.join(_BASE, "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

app.include_router(pages.router)
app.include_router(dg.router)
app.include_router(coil.router)
app.include_router(quality.router)
app.include_router(shearing.router)
app.include_router(pdi.router)
app.include_router(eightd.router)
app.include_router(complaint.router)
app.include_router(customer.router)
app.include_router(admin.router)
app.include_router(pwa.router)
app.include_router(forgot.router)
app.include_router(maint.router)
app.include_router(analysis.router)
app.include_router(purchase.router)
app.include_router(consumer.router)
app.include_router(inspcoverage.router)
app.include_router(calib.router)
app.include_router(dpr.router)
app.include_router(qrecover.router)
app.include_router(ccseed.router)
app.include_router(docno.router)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "app": APP_NAME}


# The WhatsApp maintenance reminder's button links to qms.bharatsteels.in/<token>
# (the template's dynamic URL button). The token is a URL-safe staff name, not a
# real page, so anyone who taps it would hit "Not Found". Send them to the
# Maintenance Board instead. Declared LAST so it only catches single-segment
# paths that no real route (login, /, /coil, /maint, /static, …) already handles.
@app.get("/{slug}")
async def _reminder_button_redirect(slug: str):
    return RedirectResponse("/maint", status_code=307)
