"""FastAPI web app for using OMRChecker from a phone."""

from __future__ import annotations

import base64
import binascii
import logging
import os
import secrets
import traceback
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from webapp import omr_engine
from webapp.omr_engine import OMRError

WEBAPP_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEBAPP_DIR / "static"
REPO_ROOT = WEBAPP_DIR.parent
DEMO_SHEETS = {
    "demo-mobile": REPO_ROOT / "samples" / "sample1" / "MobileCamera" / "sheet1.jpg",
    "demo-mcq4": REPO_ROOT / "samples" / "sample4" / "IMG_20201116_143512.jpg",
}

logger = logging.getLogger("webapp")

app = FastAPI(
    title="OMR Checker",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# --------------------------------------------------------------------------
# Middleware: optional password (HTTP Basic), security headers
# --------------------------------------------------------------------------
@app.middleware("http")
async def guard_requests(request: Request, call_next):
    if request.url.path != "/healthz":
        password = os.environ.get("APP_PASSWORD", "")
        if password:
            header = request.headers.get("authorization", "")
            authorized = False
            if header.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
                    _, _, provided = decoded.partition(":")
                    authorized = secrets.compare_digest(
                        provided.encode("utf-8"), password.encode("utf-8")
                    )
                except (binascii.Error, UnicodeDecodeError):
                    authorized = False
            if not authorized:
                return JSONResponse(
                    {"error": "Password required."},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="OMR Checker", charset="UTF-8"'},
                )

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'",
    )
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# --------------------------------------------------------------------------
# Error handling
# --------------------------------------------------------------------------
@app.exception_handler(OMRError)
async def handle_omr_error(request: Request, exc: OMRError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message, "logs": exc.logs},
    )


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/"):
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
        return JSONResponse(status_code=exc.status_code, content={"error": detail})
    return JSONResponse(status_code=exc.status_code, content={"error": str(exc.detail)})


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            status_code=422,
            content={"error": "The request was malformed."},
        )
    return JSONResponse(status_code=422, content={"error": "Bad request."})


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception):
    logger.error("Unhandled error on %s: %s\n%s", request.url.path, exc, traceback.format_exc())
    return JSONResponse(
        status_code=500,
        content={
            "error": "Something went wrong on the server. Please try again.",
            "logs": "",
        },
    )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
async def _read_upload(file: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise OMRError("File is too large. Keep uploads under 25 MB.")
        chunks.append(chunk)
    return b"".join(chunks)


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------
# Pages and static assets
# --------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"status": "ok"}


@app.get("/api/demo-sheet/{template_id}", include_in_schema=False)
async def demo_sheet(template_id: str):
    path = DEMO_SHEETS.get(template_id)
    if path is None or not path.is_file():
        raise OMRError("No demo sheet for this template.", status_code=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        filename=f"{template_id}-demo-sheet.jpg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --------------------------------------------------------------------------
# Check API
# --------------------------------------------------------------------------
@app.post("/api/check")
async def check_sheet(
    template_id: str = Form(...),
    file: UploadFile = File(...),
    auto_align: str | None = Form(default=None),
    pdf_pages: str | None = Form(default=None),
):
    data = await _read_upload(file, omr_engine.MAX_UPLOAD_BYTES)
    result = await run_in_threadpool(
        omr_engine.run_omr,
        template_id,
        file.filename or "sheet.jpg",
        data,
        auto_align=_truthy(auto_align),
        pdf_pages=pdf_pages,
    )
    return _decorate_result(result)


@app.post("/api/auto-check")
async def auto_check_sheet(
    file: UploadFile = File(...),
    auto_align: str | None = Form(default=None),
    pdf_pages: str | None = Form(default=None),
):
    data = await _read_upload(file, omr_engine.MAX_UPLOAD_BYTES)
    result = await run_in_threadpool(
        omr_engine.auto_check_sheet,
        file.filename or "sheet.jpg",
        data,
        auto_align=_truthy(auto_align),
        pdf_pages=pdf_pages,
    )
    return _decorate_result(result)


def _decorate_result(result: dict[str, Any]) -> dict[str, Any]:
    job_id = result["job_id"]
    for page in result.get("pages", []):
        if page.get("marked_image"):
            page["marked_image_url"] = f"/api/jobs/{job_id}/image/{page['marked_image']}"
        else:
            page["marked_image_url"] = None
    result["csv_url"] = f"/api/jobs/{job_id}/csv"
    return result


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    return _decorate_result(omr_engine.load_job(job_id))


@app.get("/api/jobs/{job_id}/image/{name}")
async def get_job_image(job_id: str, name: str):
    directory = omr_engine.job_dir(job_id)
    if not name.startswith("marked_") or Path(name).suffix.lower() not in (".jpg", ".jpeg", ".png"):
        raise OMRError("Image not found.", status_code=404)
    target = (directory / name).resolve()
    if target.parent != directory or not target.is_file():
        raise OMRError("Image not found.", status_code=404)
    media_type = "image/png" if target.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/jobs/{job_id}/csv")
async def get_job_csv(job_id: str):
    directory = omr_engine.job_dir(job_id)
    target = directory / "results.csv"
    if not target.is_file():
        raise OMRError("CSV not found.", status_code=404)
    return FileResponse(
        target,
        media_type="text/csv; charset=utf-8",
        filename=f"omr-results-{job_id}.csv",
        headers={"Cache-Control": "private, max-age=3600"},
    )


# --------------------------------------------------------------------------
# Templates API
# --------------------------------------------------------------------------
@app.get("/api/templates")
async def api_list_templates():
    return {"templates": await run_in_threadpool(omr_engine.list_templates)}


@app.post("/api/templates", status_code=201)
async def api_create_template(payload: dict[str, Any] = Body(...)):
    name = payload.get("name")
    from_template = payload.get("from_template") or None
    description = payload.get("description")
    if from_template is not None and not isinstance(from_template, str):
        raise OMRError("Invalid source template.")
    if description is not None and not isinstance(description, str):
        raise OMRError("Description must be text.")
    detail = await run_in_threadpool(
        omr_engine.create_template, name, from_template, description
    )
    return detail


@app.get("/api/templates/{template_id}")
async def api_get_template(template_id: str):
    return await run_in_threadpool(omr_engine.get_template_detail, template_id)


@app.put("/api/templates/{template_id}/meta")
async def api_update_meta(template_id: str, payload: dict[str, Any] = Body(...)):
    return await run_in_threadpool(
        omr_engine.update_meta, template_id, payload.get("name"), payload.get("description", "")
    )


@app.put("/api/templates/{template_id}/files/{filename}")
async def api_save_template_file(template_id: str, filename: str, payload: dict[str, Any] = Body(...)):
    content = payload.get("content")
    if not isinstance(content, str):
        raise OMRError("File content must be text.")
    return await run_in_threadpool(omr_engine.save_json_file, template_id, filename, content)


@app.post("/api/templates/{template_id}/duplicate", status_code=201)
async def api_duplicate_template(template_id: str, payload: dict[str, Any] = Body(default={})):
    name = payload.get("name") if isinstance(payload, dict) else None
    if name is not None and not isinstance(name, str):
        raise OMRError("Template name must be text.")
    return await run_in_threadpool(omr_engine.duplicate_template, template_id, name)


@app.delete("/api/templates/{template_id}")
async def api_delete_template(template_id: str):
    await run_in_threadpool(omr_engine.delete_template, template_id)
    return {"ok": True}


@app.post("/api/templates/{template_id}/assets")
async def api_upload_asset(template_id: str, file: UploadFile = File(...)):
    data = await _read_upload(file, omr_engine.MAX_ASSET_BYTES)
    return await run_in_threadpool(
        omr_engine.save_asset, template_id, file.filename or "asset", data
    )


@app.get("/api/templates/{template_id}/assets/{filename}")
async def api_get_asset(template_id: str, filename: str):
    target = await run_in_threadpool(omr_engine.asset_file, template_id, filename)
    suffix = target.suffix.lower()
    media_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".csv": "text/csv; charset=utf-8",
    }.get(suffix, "application/octet-stream")
    headers = {"Cache-Control": "private, no-cache"}
    if suffix == ".csv":
        headers["Content-Disposition"] = f'attachment; filename="{target.name}"'
    return FileResponse(target, media_type=media_type, headers=headers)


@app.delete("/api/templates/{template_id}/assets/{filename}")
async def api_delete_asset(template_id: str, filename: str):
    return await run_in_threadpool(omr_engine.delete_asset, template_id, filename)


@app.post("/api/templates/{template_id}/layout-preview")
async def api_layout_preview(template_id: str, file: UploadFile = File(...)):
    data = await _read_upload(file, omr_engine.MAX_UPLOAD_BYTES)
    return await run_in_threadpool(
        omr_engine.render_layout_preview,
        template_id,
        file.filename or "sheet.jpg",
        data,
    )
