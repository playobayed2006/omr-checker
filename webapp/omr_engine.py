"""Server-side wrapper around the OMRChecker engine.

Everything that touches OMRChecker's global state runs under ``RUN_LOCK`` so
concurrent requests on a single free-tier instance cannot interfere.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import cv2
import numpy as np
from jsonschema import Draft202012Validator

from src.constants.common import (
    CONFIG_FILENAME,
    EVALUATION_FILENAME,
    TEMPLATE_FILENAME,
)
from src.defaults import CONFIG_DEFAULTS, TEMPLATE_DEFAULTS
from src.entry import entry_point
from src.schemas import SCHEMA_JSONS
from src.template import Template
from src.utils.image import ImageUtils
from src.utils.parsing import (
    OVERRIDE_MERGER,
    open_config_with_defaults,
    open_evaluation_with_validation,
)
from src.utils.file import load_json
from src.utils.parsing import open_template_with_defaults
from webapp import auto_config

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = Path(
    os.environ.get("OMR_TEMPLATES_DIR") or (REPO_ROOT / "templates")
).resolve()
RUNTIME_DIR = Path(
    os.environ.get("OMR_DATA_DIR") or (REPO_ROOT / "runtime")
).resolve()
JOBS_DIR = RUNTIME_DIR / "jobs"
STARTERS_DIR = Path(__file__).resolve().parent / "starters"

DEMO_MOBILE_ID = "demo-mobile"
DEMO_TEMPLATE_IDS = {DEMO_MOBILE_ID, "demo-mcq4"}

EDITABLE_FILES = ("template.json", "config.json", "evaluation.json", "meta.json")
JSON_EDITABLE_FILES = set(EDITABLE_FILES)
RESERVED_FILES = set(EDITABLE_FILES)
ASSET_FILENAMES = ("assets",)

ALLOWED_UPLOAD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}
ALLOWED_ASSET_EXTENSIONS = {".jpg", ".jpeg", ".png", ".csv"}

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_ASSET_BYTES = 10 * 1024 * 1024
MAX_JSON_BYTES = 512 * 1024
MAX_META_BYTES = 4 * 1024

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}$")
ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
PDF_PAGE_RE = re.compile(r"^\d+(?:-\d*)?$")

RUN_LOCK = threading.RLock()


# --------------------------------------------------------------------------
# Errors and logging helpers
# --------------------------------------------------------------------------
class OMRError(Exception):
    def __init__(self, message: str, logs: str = "", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.logs = logs
        self.status_code = status_code


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s  %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:  # pragma: no cover - logging must never crash a request
            pass


@contextlib.contextmanager
def _capture_logs():
    handler = _LogCapture()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield handler
    finally:
        root.removeHandler(handler)


def _summarize_logs(lines: Iterable[str], limit: int = 14, max_chars: int = 3500) -> str:
    lines = [str(line).strip() for line in lines if str(line).strip()]
    interesting = [
        line
        for line in lines
        if re.match(r"^(ERROR|CRITICAL|WARNING)", line)
        or re.search(
            r"could not|unable to|failed|not found|invalid|missing|overlap|overflow|error",
            line,
            re.IGNORECASE,
        )
    ]
    chosen = interesting[-limit:] if interesting else lines[-limit:]
    text = "\n".join(chosen)
    return text[-max_chars:]


def _friendly_runtime_error(message: str) -> str:
    text = (message or "").strip()
    if "NoneType' object has no attribute 'shape'" in text:
        return "Could not read the uploaded image. Make sure it's a valid JPG or PNG."
    return text or "OMRChecker stopped while processing this upload."


def _precheck_upload(ext: str, data: bytes) -> None:
    """Reject corrupt or unreadable uploads before OMRChecker trips over them."""
    if ext == ".pdf":
        try:  # PyMuPDF >= 1.24.3 prefers ``pymupdf``; older wheels only have ``fitz``.
            import pymupdf as fitz
        except ImportError:  # pragma: no cover
            import fitz

        try:
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception:
            raise OMRError(
                "That PDF could not be opened. Export the scan again or upload the page as an image."
            ) from None
        try:
            if getattr(doc, "needs_pass", False):
                raise OMRError("This PDF is password-protected. Remove the password and try again.")
            if doc.page_count < 1:
                raise OMRError("That PDF has no pages.")
        finally:
            doc.close()
        return
    try:
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    except Exception:
        image = None
    if image is None or getattr(image, "size", 0) == 0:
        raise OMRError("Could not read the uploaded image. Make sure it's a valid JPG or PNG.")


def _first_error_line(lines: Iterable[str]) -> str:
    for line in reversed(list(lines)):
        cleaned = re.sub(r"^(ERROR|CRITICAL)\s+", "", str(line).strip())
        if cleaned and not cleaned.startswith("Traceback"):
            return cleaned[:400]
    return ""


def _diagnose(log_text: str) -> str:
    text = log_text or ""
    if "Marker not found" in text:
        return "A marker/reference image required by the template is missing. Upload it in the template's Assets."
    if "No circle found in Quad" in text or "No matchings for given scaleRange" in text:
        return "Corner markers were not detected. Photograph the whole sheet, keep all corners visible and avoid glare."
    if "Paper boundary not found" in text:
        return "The paper boundary was not found. Use a plain, contrasting background around the sheet."
    if "No page corners" in text or "paper boundary" in text.lower():
        return "The sheet could not be located in the photo. Retake it with the full sheet in frame."
    return "Could not read this sheet. Check the photo and template, then try again."


# --------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_upload_name(filename: str, ext: str) -> str:
    stem = Path(filename or "sheet").stem
    stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "sheet"
    return f"{stem[:60]}{ext}"


def _slugify(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:40] or "template"


def _clean_json_error(exc: json.JSONDecodeError) -> str:
    return f"{exc.msg} (line {exc.lineno}, column {exc.colno})"


def _validate_schema(schema_name: str, instance: Any) -> list[str]:
    validator = Draft202012Validator(SCHEMA_JSONS[schema_name])
    errors = sorted(
        validator.iter_errors(instance),
        key=lambda e: (len(list(e.absolute_path)), [str(p) for p in e.absolute_path]),
    )
    out = []
    for error in errors[:8]:
        path = ".".join(str(p) for p in error.absolute_path) or "(root)"
        out.append(f"{path}: {error.message}")
    if len(errors) > 8:
        out.append(f"... and {len(errors) - 8} more")
    return out


# --------------------------------------------------------------------------
# Template storage helpers
# --------------------------------------------------------------------------
def _template_path(template_id: str) -> Path:
    if not isinstance(template_id, str) or not TEMPLATE_ID_RE.match(template_id):
        raise OMRError("Invalid template id.")
    path = (TEMPLATES_DIR / template_id).resolve()
    if path.parent != TEMPLATES_DIR or not path.is_dir():
        raise OMRError("Template not found.", status_code=404)
    if not (path / TEMPLATE_FILENAME).is_file():
        raise OMRError(
            "This template has no template.json yet. Save one in the editor first.",
            status_code=400,
        )
    return path


def _read_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _read_meta(tdir: Path) -> tuple[str, str]:
    name, description = tdir.name, ""
    meta_path = tdir / "meta.json"
    if meta_path.is_file():
        try:
            meta = _read_json_file(meta_path)
            if isinstance(meta, dict):
                if isinstance(meta.get("name"), str) and meta["name"].strip():
                    name = meta["name"].strip()
                if isinstance(meta.get("description"), str):
                    description = meta["description"].strip()
        except Exception:
            pass
    return name, description


def _list_assets(tdir: Path) -> list[dict[str, Any]]:
    assets = []
    for path in sorted(tdir.iterdir(), key=lambda p: p.name.lower()):
        if not path.is_file() or path.name in RESERVED_FILES:
            continue
        assets.append({"name": path.name, "size": path.stat().st_size})
    return assets


def list_templates() -> list[dict[str, Any]]:
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for child in TEMPLATES_DIR.iterdir():
        if not child.is_dir() or not (child / TEMPLATE_FILENAME).is_file():
            continue
        if not TEMPLATE_ID_RE.match(child.name):
            continue
        name, description = _read_meta(child)
        try:
            updated = datetime.fromtimestamp(
                max(p.stat().st_mtime for p in child.iterdir() if p.is_file()),
                tz=timezone.utc,
            ).isoformat(timespec="seconds")
        except Exception:
            updated = _now_iso()
        items.append(
            {
                "id": child.name,
                "name": name,
                "description": description,
                "is_demo": child.name in DEMO_TEMPLATE_IDS,
                "has_evaluation": (child / EVALUATION_FILENAME).is_file(),
                "has_config": (child / CONFIG_FILENAME).is_file(),
                "has_marker": any(a["name"].lower().endswith((".jpg", ".png")) for a in _list_assets(child)),
                "assets": [a["name"] for a in _list_assets(child)],
                "updated_at": updated,
            }
        )
    items.sort(key=lambda t: (t["id"] != DEMO_MOBILE_ID, not t["is_demo"], t["name"].lower()))
    return items


def get_template_detail(template_id: str) -> dict[str, Any]:
    tdir = _template_path(template_id)
    name, description = _read_meta(tdir)
    editable: dict[str, str | None] = {}
    for filename in EDITABLE_FILES:
        p = tdir / filename
        if p.is_file():
            try:
                editable[filename] = p.read_text(encoding="utf-8")
            except Exception:
                editable[filename] = None
        else:
            editable[filename] = None
    return {
        "id": tdir.name,
        "name": name,
        "description": description,
        "is_demo": tdir.name in DEMO_TEMPLATE_IDS,
        "files": editable,
        "assets": _list_assets(tdir),
    }


def _write_meta(tdir: Path, name: str, description: str = "") -> None:
    payload = {"name": name, "description": description}
    (tdir / "meta.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _new_template_id(name: str) -> str:
    base = _slugify(name)
    candidate = base
    suffix = 2
    while (TEMPLATES_DIR / candidate).exists():
        candidate = f"{base}-{suffix}"[:49].rstrip("-")
        suffix += 1
    return candidate


def _clean_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise OMRError("Give the template a name.")
    cleaned = " ".join(name.split())
    if len(cleaned) > 60:
        raise OMRError("Template name must be 60 characters or fewer.")
    return cleaned


def _clean_description(description: Any) -> str:
    if description is None:
        return ""
    if not isinstance(description, str):
        raise OMRError("Description must be text.")
    return " ".join(description.split())[:300]


def create_template(
    name: str, from_template: str | None = None, description: str | None = None
) -> dict[str, Any]:
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    clean = _clean_name(name)
    clean_desc = _clean_description(description) if description is not None else None
    with RUN_LOCK:
        if from_template:
            source = _template_path(from_template)
            template_id = _new_template_id(clean)
            dest = TEMPLATES_DIR / template_id
            shutil.copytree(source, dest)
            _, source_desc = _read_meta(source)
            _write_meta(dest, clean, clean_desc if clean_desc is not None else source_desc)
        else:
            starter = STARTERS_DIR / "basic"
            if not (starter / TEMPLATE_FILENAME).is_file():
                raise OMRError("Starter template is missing from the deployment.", status_code=500)
            template_id = _new_template_id(clean)
            dest = TEMPLATES_DIR / template_id
            shutil.copytree(starter, dest)
            _write_meta(dest, clean, clean_desc or "")
        return get_template_detail(template_id)


def duplicate_template(template_id: str, name: str | None = None) -> dict[str, Any]:
    detail = get_template_detail(template_id)
    new_name = _clean_name(name) if name else _clean_name(f"{detail['name']} copy")
    return create_template(new_name, from_template=template_id)


def delete_template(template_id: str) -> None:
    with RUN_LOCK:
        tdir = _template_path(template_id)
        remaining = [p for p in TEMPLATES_DIR.iterdir() if p.is_dir() and p.name != template_id]
        if not remaining:
            raise OMRError("Keep at least one template.")
        shutil.rmtree(tdir)


def update_meta(template_id: str, name: Any, description: Any) -> dict[str, Any]:
    tdir = _template_path(template_id)
    clean = _clean_name(name)
    desc = _clean_description(description)
    with RUN_LOCK:
        _write_meta(tdir, clean, desc)
    return get_template_detail(template_id)


# --------------------------------------------------------------------------
# Template work-dir assembly (only the files OMRChecker actually needs)
# --------------------------------------------------------------------------
def _parse_template_text(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _referenced_relpaths(
    template_obj: dict[str, Any] | None, evaluation_obj: dict[str, Any] | None
) -> list[str]:
    refs: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip() and value not in refs:
            refs.append(value)

    if template_obj:
        for processor in template_obj.get("preProcessors", []) or []:
            if not isinstance(processor, dict):
                continue
            options = processor.get("options") or {}
            if processor.get("name") == "CropOnMarkers":
                add(options.get("relativePath"))
            elif processor.get("name") == "FeatureBasedAlignment":
                add(options.get("reference"))
    if evaluation_obj:
        options = evaluation_obj.get("options") or {}
        if evaluation_obj.get("source_type") == "csv":
            add(options.get("answer_key_csv_path"))
            add(options.get("answer_key_image_path"))
    return refs


def _safe_relpath(relpath: str) -> Path | None:
    rel = Path(relpath)
    if not relpath or rel.is_absolute() or ".." in rel.parts:
        return None
    # Keep assets flat-or-nested inside the template dir only.
    return rel


def _prepare_work_dir(
    tdir: Path,
    work: Path,
    *,
    template_text: str | None = None,
    config_obj: dict[str, Any] | None = None,
    evaluation_text: str | None = None,
    include_evaluation: bool = True,
) -> None:
    """Fill ``work`` with the template files needed to validate/run a sheet."""
    work.mkdir(parents=True, exist_ok=True)

    tpath = tdir / TEMPLATE_FILENAME
    t_text = template_text if template_text is not None else tpath.read_text(encoding="utf-8-sig")
    (work / TEMPLATE_FILENAME).write_text(t_text, encoding="utf-8")
    template_obj = _parse_template_text(t_text)

    if config_obj is not None:
        (work / CONFIG_FILENAME).write_text(json.dumps(config_obj, indent=2), encoding="utf-8")
    else:
        cpath = tdir / CONFIG_FILENAME
        if cpath.is_file():
            shutil.copyfile(cpath, work / CONFIG_FILENAME)

    evaluation_obj: dict[str, Any] | None = None
    epath = tdir / EVALUATION_FILENAME
    if include_evaluation and (evaluation_text is not None or epath.is_file()):
        e_text = (
            evaluation_text
            if evaluation_text is not None
            else epath.read_text(encoding="utf-8-sig")
        )
        (work / EVALUATION_FILENAME).write_text(e_text, encoding="utf-8")
        try:
            parsed = json.loads(e_text)
            evaluation_obj = parsed if isinstance(parsed, dict) else None
        except Exception:
            evaluation_obj = None

    for relpath in _referenced_relpaths(template_obj, evaluation_obj):
        rel = _safe_relpath(relpath)
        if rel is None:
            continue
        src = (tdir / rel).resolve()
        try:
            src.relative_to(tdir)
        except ValueError:
            continue
        if src.is_file():
            dest = work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)


# --------------------------------------------------------------------------
# Save / validate JSON files
# --------------------------------------------------------------------------
def save_json_file(template_id: str, filename: str, content: Any) -> dict[str, Any]:
    if filename not in JSON_EDITABLE_FILES:
        raise OMRError("That file cannot be edited here.")
    if not isinstance(content, str):
        raise OMRError("File content must be text.")
    if len(content.encode("utf-8")) > MAX_JSON_BYTES:
        raise OMRError("File is too large (max 512 KB).")
    if filename == "meta.json":
        try:
            meta = json.loads(content)
        except json.JSONDecodeError as exc:
            raise OMRError(f"Invalid JSON: {_clean_json_error(exc)}") from None
        if not isinstance(meta, dict):
            raise OMRError("meta.json must be a JSON object with 'name' and 'description'.")
        name = _clean_name(meta.get("name"))
        description = _clean_description(meta.get("description", ""))
        return update_meta(template_id, name, description)

    tdir = _template_path(template_id)
    with RUN_LOCK:
        _validate_json_content(tdir, filename, content)
        (tdir / filename).write_text(content, encoding="utf-8")
    return get_template_detail(template_id)


def _validate_json_content(tdir: Path, filename: str, content: str) -> None:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise OMRError(f"Invalid JSON: {_clean_json_error(exc)}") from None
    if not isinstance(parsed, dict):
        raise OMRError(f"{filename} must contain a JSON object (curly braces).")

    if filename == "template.json":
        merged = OVERRIDE_MERGER.merge(
            json.loads(json.dumps(TEMPLATE_DEFAULTS)), parsed
        )
        issues = _validate_schema("template", merged)
        if issues:
            raise OMRError("Template schema errors:\n" + "\n".join(issues))
        _validate_template_in_workspace(tdir, template_text=content)
    elif filename == "config.json":
        merged = OVERRIDE_MERGER.merge(json.loads(json.dumps(CONFIG_DEFAULTS)), parsed)
        issues = _validate_schema("config", merged)
        if issues:
            raise OMRError("Config schema errors:\n" + "\n".join(issues))
        with _work_dir(tdir, config_obj=parsed) as work:
            with _capture_logs() as cap:
                try:
                    open_config_with_defaults(str(work / CONFIG_FILENAME))
                except SystemExit:
                    raise OMRError(
                        "Config could not be validated.",
                        logs=_summarize_logs(cap.lines),
                    ) from None
                except Exception as exc:
                    raise OMRError(
                        str(exc).strip() or "Config could not be validated.",
                        logs=_summarize_logs(cap.lines),
                    ) from None
    elif filename == "evaluation.json":
        issues = _validate_schema("evaluation", parsed)
        if issues:
            raise OMRError("Evaluation schema errors:\n" + "\n".join(issues))
        with _work_dir(tdir, evaluation_text=content) as work:
            with _capture_logs() as cap:
                try:
                    open_evaluation_with_validation(str(work / EVALUATION_FILENAME))
                except Exception as exc:
                    raise OMRError(
                        str(exc).strip() or "Evaluation config is invalid.",
                        logs=_summarize_logs(cap.lines),
                    ) from None


@contextlib.contextmanager
def _work_dir(
    tdir: Path,
    *,
    template_text: str | None = None,
    config_obj: dict[str, Any] | None = None,
    evaluation_text: str | None = None,
    include_evaluation: bool = True,
):
    with tempfile.TemporaryDirectory(prefix="omr_work_") as tmp:
        work = Path(tmp) / "input"
        _prepare_work_dir(
            tdir,
            work,
            template_text=template_text,
            config_obj=config_obj,
            evaluation_text=evaluation_text,
            include_evaluation=include_evaluation,
        )
        yield work


def _missing_references(work: Path) -> list[str]:
    """Referenced template assets (markers, answer keys...) absent from ``work``."""
    t_text = (work / TEMPLATE_FILENAME).read_text(encoding="utf-8-sig") if (work / TEMPLATE_FILENAME).is_file() else ""
    e_path = work / EVALUATION_FILENAME
    e_text = e_path.read_text(encoding="utf-8-sig") if e_path.is_file() else None
    missing: list[str] = []
    for relpath in _referenced_relpaths(_parse_template_text(t_text), _parse_template_text(e_text)):
        rel = _safe_relpath(relpath)
        if rel is None:
            continue
        if not (work / rel).is_file() and relpath not in missing:
            missing.append(relpath)
    return missing


def _validate_template_in_workspace(tdir: Path, template_text: str) -> None:
    with _work_dir(tdir, template_text=template_text, include_evaluation=False) as work:
        with _capture_logs() as cap:
            try:
                config_path = work / CONFIG_FILENAME
                if not config_path.is_file():
                    config_path.write_text("{}", encoding="utf-8")
                config = open_config_with_defaults(str(config_path))
                Template(work / TEMPLATE_FILENAME, config)
            except SystemExit:
                # Missing marker/reference images exit(31); assets can be uploaded
                # afterwards, so don't block saving the template itself.
                logs_text = "\n".join(cap.lines)
                if "not found" in logs_text.lower() or "marker" in logs_text.lower():
                    return
                raise OMRError(
                    "Template could not be loaded.",
                    logs=_summarize_logs(cap.lines),
                ) from None
            except Exception as exc:
                message = str(exc).strip() or "Template is invalid."
                logs = _summarize_logs(cap.lines)
                if logs and logs not in message:
                    message = f"{message}\n{logs}"
                raise OMRError(message, logs=logs) from None


# --------------------------------------------------------------------------
# Assets
# --------------------------------------------------------------------------
def _clean_asset_name(filename: str) -> str:
    name = Path(filename or "").name.strip()
    if not ASSET_NAME_RE.match(name):
        raise OMRError(
            "Use a file name with letters, numbers, dots, dashes or underscores (max 81 chars)."
        )
    if name in RESERVED_FILES:
        raise OMRError("That file name is reserved. Edit this file in the text editor instead.")
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_ASSET_EXTENSIONS:
        raise OMRError("Only JPG, PNG and CSV assets can be uploaded.")
    return name


def save_asset(template_id: str, filename: str, data: bytes) -> dict[str, Any]:
    tdir = _template_path(template_id)
    name = _clean_asset_name(filename)
    if not data:
        raise OMRError("The file is empty.")
    if len(data) > MAX_ASSET_BYTES:
        raise OMRError("Asset is too large (max 10 MB).")
    if Path(name).suffix.lower() == ".csv":
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise OMRError("CSV files must be UTF-8 encoded.") from None
    with RUN_LOCK:
        (tdir / name).write_bytes(data)
    return get_template_detail(template_id)


def asset_file(template_id: str, filename: str) -> Path:
    tdir = _template_path(template_id)
    name = Path(filename or "").name
    if name in RESERVED_FILES or not ASSET_NAME_RE.match(name):
        raise OMRError("Asset not found.", status_code=404)
    target = (tdir / name).resolve()
    if target.parent != tdir or not target.is_file():
        raise OMRError("Asset not found.", status_code=404)
    return target


def delete_asset(template_id: str, filename: str) -> dict[str, Any]:
    tdir = _template_path(template_id)
    name = Path(filename or "").name
    if name in RESERVED_FILES or not ASSET_NAME_RE.match(name):
        raise OMRError("That asset cannot be deleted.")
    target = (tdir / name).resolve()
    if target.parent != tdir or not target.is_file():
        raise OMRError("Asset not found.", status_code=404)
    with RUN_LOCK:
        target.unlink()
    return get_template_detail(template_id)


# --------------------------------------------------------------------------
# Job persistence
# --------------------------------------------------------------------------
def _cleanup_jobs(now: float | None = None, max_age: float = 24 * 3600, keep: int = 30) -> None:
    now = now or time.time()
    try:
        if not JOBS_DIR.is_dir():
            return
        dirs = sorted(
            (d for d in JOBS_DIR.iterdir() if d.is_dir()),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        for index, directory in enumerate(dirs):
            try:
                too_old = (now - directory.stat().st_mtime) > max_age
                if index >= keep or too_old:
                    shutil.rmtree(directory, ignore_errors=True)
            except FileNotFoundError:
                continue
    except Exception:
        pass


def job_dir(job_id: str) -> Path:
    if not re.match(r"^[a-f0-9]{12}$", job_id or ""):
        raise OMRError("Result not found.", status_code=404)
    directory = (JOBS_DIR / job_id).resolve()
    if directory.parent != JOBS_DIR or not directory.is_dir():
        raise OMRError("Result not found.", status_code=404)
    return directory


def load_job(job_id: str) -> dict[str, Any]:
    directory = job_dir(job_id)
    result_path = directory / "result.json"
    if not result_path.is_file():
        raise OMRError("Result not found.", status_code=404)
    return _read_json_file(result_path)


def _find_marked_image(out_dir: Path, file_id: str) -> Path | None:
    candidates = [p for p in out_dir.rglob(file_id) if p.is_file()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: ("CheckedOMRs" not in p.parts, len(p.parts)))
    return candidates[0]


def _read_csv_rows(path: Path) -> tuple[list[str], list[list[str]]]:
    if not path.is_file():
        return [], []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return [], []
        rows = [row for row in reader if any(cell.strip() for cell in row)]
    return header, rows


def _parse_pdf_pages(spec: str) -> Any:
    raw = spec.strip()
    if raw.lower() in ("all", "*"):
        return None
    tokens = [token.strip() for token in raw.split(",") if token.strip()]
    if not tokens:
        raise OMRError("PDF pages must look like 1, 1-3 or all.")
    parsed: list[Any] = []
    for token in tokens:
        if not PDF_PAGE_RE.match(token):
            raise OMRError("PDF pages must look like 1, 1-3 or all.")
        if "-" in token:
            start_s, end_s = token.split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else None
            if start < 1 or (end is not None and end < start):
                raise OMRError("PDF page ranges must count up from page 1 (e.g. 1-3).")
            parsed.append(token)
        else:
            number = int(token)
            if number < 1:
                raise OMRError("PDF page numbers start at 1.")
            parsed.append(number)
    return parsed[0] if len(parsed) == 1 else parsed


def _merge_server_config(
    cfg: dict[str, Any], *, auto_align: bool = False, pdf_pages: str | None = None
) -> dict[str, Any]:
    merged = json.loads(json.dumps(cfg))
    outputs = merged.setdefault("outputs", {})
    outputs["show_image_level"] = 0
    outputs["save_image_level"] = 0
    if auto_align:
        merged.setdefault("alignment_params", {})["auto_align"] = True
    if pdf_pages is not None and str(pdf_pages).strip():
        merged.setdefault("pdf_params", {})["pdf_page"] = _parse_pdf_pages(str(pdf_pages))
    return merged


@dataclass
class _Page:
    file_id: str
    score: float | None
    responses: dict[str, str]
    marked_image: str | None = None
    multi_marked: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def _format_score(value: str) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if abs(number - round(number)) < 1e-9:
        return float(round(number))
    return round(number, 2)


def run_omr(
    template_id: str,
    filename: str,
    data: bytes,
    *,
    auto_align: bool = False,
    pdf_pages: str | None = None,
) -> dict[str, Any]:
    tdir = _template_path(template_id)
    if not data:
        raise OMRError("The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise OMRError("File is too large. Keep photos or PDFs under 25 MB.")
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise OMRError("Unsupported file type. Upload a JPG, PNG or PDF.")
    if pdf_pages is not None and str(pdf_pages).strip() and ext != ".pdf":
        pdf_pages = None
    _precheck_upload(ext, data)
    safe_name = _safe_upload_name(filename, ext)
    template_name, _ = _read_meta(tdir)
    started = time.time()

    with RUN_LOCK:
        with tempfile.TemporaryDirectory(prefix="omr_run_") as tmp:
            tmp_path = Path(tmp)
            work = tmp_path / "input"
            out_dir = tmp_path / "output"

            raw_cfg: dict[str, Any] = {}
            cfg_path = tdir / CONFIG_FILENAME
            if cfg_path.is_file():
                try:
                    loaded = _read_json_file(cfg_path)
                except Exception as exc:
                    raise OMRError(f"config.json is not valid JSON: {exc}") from None
                if not isinstance(loaded, dict):
                    raise OMRError("config.json must contain a JSON object.")
                raw_cfg = loaded
            cfg = _merge_server_config(raw_cfg, auto_align=auto_align, pdf_pages=pdf_pages)

            _prepare_work_dir(tdir, work, config_obj=cfg)
            had_evaluation = (work / EVALUATION_FILENAME).is_file()
            (work / safe_name).write_bytes(data)
            missing = _missing_references(work)
            if missing:
                raise OMRError(
                    "This template needs these files, but they are missing: "
                    + ", ".join(missing)
                    + ". Upload them under Templates -> Assets."
                )

            grading_details: dict[str, dict] = {}
            run_error: str | None = None
            with _capture_logs() as cap:
                try:
                    entry_point(
                        work,
                        {
                            "output_dir": str(out_dir),
                            "grading_details": grading_details,
                            "setLayout": False,
                            "autoAlign": False,
                            "debug": True,
                        },
                    )
                except SystemExit:
                    run_error = (
                        _first_error_line(cap.lines)
                        or "OMRChecker stopped while reading the template or config."
                    )
                except Exception as exc:  # noqa: BLE001 - surfaced to the user
                    run_error = str(exc).strip() or exc.__class__.__name__
            logs = list(cap.lines)
            log_text = _summarize_logs(logs)

            if run_error:
                run_error = _friendly_runtime_error(run_error)
            if run_error and not (out_dir / "Results").is_dir():
                raise OMRError(run_error, logs=log_text)

            pages: list[_Page] = []
            columns: list[str] = []
            errors: list[dict[str, Any]] = []

            result_file = None
            candidate = sorted((out_dir / "Results").glob("Results_*.csv")) if (out_dir / "Results").is_dir() else []
            if candidate:
                result_file = candidate[-1]
            header, rows = _read_csv_rows(result_file) if result_file else ([], [])
            if header:
                columns = header[4:]
            for row in rows:
                if len(row) < 4:
                    continue
                record = dict(zip(header, row)) if header else {}
                file_id = row[0]
                responses = {col: record.get(col, "") for col in columns}
                score = _format_score(row[3]) if had_evaluation else None
                pages.append(_Page(file_id=file_id, score=score, responses=responses))

            # Multi-marked files filtered out by config (filter_out_multimarked_files).
            _, multi_rows = _read_csv_rows(out_dir / "Manual" / "MultiMarkedFiles.csv")
            for row in multi_rows:
                if len(row) < 4:
                    continue
                record = dict(zip(header, row)) if header else {}
                file_id = row[0]
                responses = {col: record.get(col, "") for col in columns}
                if not columns:
                    responses = {
                        k: v
                        for k, v in record.items()
                        if k not in ("file_id", "input_path", "output_path", "score")
                    }
                pages.append(
                    _Page(
                        file_id=file_id,
                        score=None,
                        responses=responses,
                        multi_marked=True,
                    )
                )

            _, error_rows = _read_csv_rows(out_dir / "Manual" / "ErrorFiles.csv")
            for row in error_rows:
                if not row:
                    continue
                errors.append(
                    {
                        "file_id": row[0],
                        "message": _diagnose(log_text),
                    }
                )

            if not pages and not errors:
                if run_error:
                    raise OMRError(run_error, logs=log_text)
                raise OMRError(
                    "No sheets were found in the upload.",
                    logs=log_text,
                )

            if not columns:
                for page in pages:
                    for key in page.responses:
                        if key not in columns:
                            columns.append(key)

            _cleanup_jobs()
            job_id = uuid.uuid4().hex[:12]
            jdir = JOBS_DIR / job_id
            jdir.mkdir(parents=True, exist_ok=True)

            page_payload: list[dict[str, Any]] = []
            for index, page in enumerate(pages, start=1):
                marked_name = None
                marked_path = _find_marked_image(out_dir, page.file_id)
                if marked_path is not None:
                    suffix = marked_path.suffix.lower() or ".jpg"
                    marked_name = f"marked_{index}{suffix}"
                    shutil.copyfile(marked_path, jdir / marked_name)
                item: dict[str, Any] = {
                    "file_id": page.file_id,
                    "score": page.score,
                    "responses": page.responses,
                    "marked_image": marked_name,
                    "multi_marked": page.multi_marked,
                }
                if page.score is not None and page.file_id in grading_details:
                    item["grading"] = grading_details[page.file_id]
                if page.multi_marked:
                    item["note"] = (
                        "Skipped: more than one bubble was marked in a field and this template "
                        "filters multi-marked sheets out."
                    )
                page_payload.append(item)

            # Build a tidy CSV for download.
            csv_buffer = io.StringIO()
            writer = csv.writer(csv_buffer, lineterminator="\r\n")
            writer.writerow(["file_id", "status", "score", *columns])
            for item in page_payload:
                status = "multi_marked" if item["multi_marked"] else "checked"
                score_text = "" if item["score"] is None else f"{item['score']:g}"
                writer.writerow(
                    [item["file_id"], status, score_text, *[item["responses"].get(col, "") for col in columns]]
                )
            for err in errors:
                writer.writerow([err["file_id"], "error", "", *["" for _ in columns]])
            (jdir / "results.csv").write_text(csv_buffer.getvalue(), encoding="utf-8-sig")

            result: dict[str, Any] = {
                "job_id": job_id,
                "created_at": _now_iso(),
                "template": {"id": tdir.name, "name": template_name},
                "file_name": filename,
                "columns": columns,
                "pages": page_payload,
                "errors": errors,
                "has_evaluation": bool(had_evaluation and any(p.score is not None for p in pages)),
                "duration_ms": int((time.time() - started) * 1000),
            }
            (jdir / "result.json").write_text(
                json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            _cleanup_jobs()
            return result


# --------------------------------------------------------------------------
# Auto-configuration: infer a template from an uploaded sheet photo
# --------------------------------------------------------------------------
def _auto_template_names(filename: str, summary: dict[str, Any]) -> tuple[str, str]:
    safe = _safe_upload_name(filename or "sheet.jpg", ".jpg")
    stem = Path(safe).stem or "sheet"
    name = f"Auto · {stem[:44]}"
    description = (
        f"Auto-configured from {stem[:60]} · "
        f"{summary.get('fields', 0)} fields in {summary.get('block_count', 0)} blocks."
    )
    return name[:60], description[:300]


def _store_auto_template(
    template: dict[str, Any],
    config: dict[str, Any],
    filename: str,
    summary: dict[str, Any],
) -> tuple[str, str, bool]:
    """Persist an inferred template, reusing an identical one when possible."""
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"template": template, "config": config},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]
    base_id = f"auto-{digest}"
    template_text = json.dumps(template, indent=2) + "\n"
    config_text = json.dumps(config, indent=2) + "\n"
    name, description = _auto_template_names(filename, summary)

    for suffix in range(1, 50):
        template_id = base_id if suffix == 1 else f"{base_id}-{suffix}"
        dest = (TEMPLATES_DIR / template_id).resolve()
        if dest.parent != TEMPLATES_DIR.resolve():
            continue
        if dest.exists():
            try:
                existing_template = _read_json_file(dest / TEMPLATE_FILENAME)
                existing_config = _read_json_file(dest / CONFIG_FILENAME)
            except Exception:
                continue
            if existing_template == template and existing_config == config:
                stored_name, _ = _read_meta(dest)
                return template_id, stored_name, False
            continue

        dest.mkdir(parents=True)
        try:
            (dest / TEMPLATE_FILENAME).write_text(template_text, encoding="utf-8")
            (dest / CONFIG_FILENAME).write_text(config_text, encoding="utf-8")
            _write_meta(dest, name, description)
            _validate_template_in_workspace(dest, template_text)
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        return template_id, name, True

    raise OMRError("Could not save the auto-configured template. Try again.")


def auto_check_sheet(
    filename: str,
    data: bytes,
    *,
    auto_align: bool = False,
    pdf_pages: str | None = None,
) -> dict[str, Any]:
    """Infer a template from the photo, save it, then run it on the upload."""
    if not data:
        raise OMRError("The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise OMRError("File is too large. Keep photos or PDFs under 25 MB.")
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise OMRError("Unsupported file type. Upload a JPG, PNG or PDF.")
    _precheck_upload(ext, data)
    started = time.time()

    with RUN_LOCK:
        try:
            detection = auto_config.detect_template(filename or "sheet.jpg", data)
        except auto_config.AutoConfigError as exc:
            raise OMRError(str(exc)) from None
        except OMRError:
            raise
        except Exception:
            logger.exception("Auto-configuration failed for %s", filename)
            raise OMRError(
                "Could not analyze this photo. Make sure the whole sheet is visible, "
                "in good light, and try again."
            ) from None

        template = detection["template"]
        config = detection["config"]
        summary = detection["summary"]

        merged_template = OVERRIDE_MERGER.merge(
            json.loads(json.dumps(TEMPLATE_DEFAULTS)), template
        )
        issues = _validate_schema("template", merged_template)
        if issues:
            raise OMRError("The auto-configured layout was invalid:\n" + "\n".join(issues))
        merged_config = OVERRIDE_MERGER.merge(
            json.loads(json.dumps(CONFIG_DEFAULTS)), config
        )
        issues = _validate_schema("config", merged_config)
        if issues:
            raise OMRError("The auto-configured config was invalid:\n" + "\n".join(issues))

        try:
            template_id, template_name, created = _store_auto_template(
                template, config, filename or "sheet.jpg", summary
            )
        except OMRError:
            raise
        except Exception as exc:
            logger.exception("Saving the auto-configured template failed")
            raise OMRError(
                f"The auto-configured template could not be saved: {exc}"
            ) from None

        result = run_omr(
            template_id,
            filename,
            data,
            auto_align=auto_align,
            pdf_pages=pdf_pages,
        )
        result["duration_ms"] = int((time.time() - started) * 1000)
        result["template"] = {"id": template_id, "name": template_name}
        result["auto_config"] = {
            "template": {"id": template_id, "name": template_name},
            "summary": summary,
            "preview": detection.get("preview"),
            "created": created,
            "page_dimensions": template.get("pageDimensions"),
            "bubble_dimensions": template.get("bubbleDimensions"),
        }
        result_path = JOBS_DIR / result["job_id"] / "result.json"
        try:
            result_path.write_text(
                json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            logger.exception("Could not persist auto_config result metadata")
        return result


# --------------------------------------------------------------------------
# Layout preview (headless replacement for `--setLayout`)
# --------------------------------------------------------------------------
def render_layout_preview(template_id: str, filename: str, data: bytes) -> dict[str, Any]:
    tdir = _template_path(template_id)
    if not data:
        raise OMRError("The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise OMRError("File is too large. Keep photos or PDFs under 25 MB.")
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS:
        raise OMRError("Unsupported file type. Upload a JPG, PNG or PDF.")
    _precheck_upload(ext, data)
    safe_name = _safe_upload_name(filename, ext)

    with RUN_LOCK:
        with tempfile.TemporaryDirectory(prefix="omr_preview_") as tmp:
            work = Path(tmp) / "input"
            raw_cfg: dict[str, Any] = {}
            cfg_path = tdir / CONFIG_FILENAME
            if cfg_path.is_file():
                try:
                    loaded = _read_json_file(cfg_path)
                except Exception as exc:
                    raise OMRError(f"config.json is not valid JSON: {exc}") from None
                if isinstance(loaded, dict):
                    raw_cfg = loaded
            cfg = _merge_server_config(raw_cfg)
            _prepare_work_dir(tdir, work, config_obj=cfg)
            (work / safe_name).write_bytes(data)
            missing = _missing_references(work)
            if missing:
                raise OMRError(
                    "This template needs these files, but they are missing: "
                    + ", ".join(missing)
                    + ". Upload them under Templates -> Assets."
                )

            with _capture_logs() as cap:
                try:
                    config = open_config_with_defaults(str(work / CONFIG_FILENAME))
                    template = Template(work / TEMPLATE_FILENAME, config)
                    upload_path = work / safe_name
                    images = ImageUtils.load_omr_image(upload_path, config)
                    if not images:
                        raise OMRError(
                            "Could not read the uploaded file.",
                            logs=_summarize_logs(cap.lines),
                        )
                    image_name, in_omr = images[0]
                    if in_omr is None or getattr(in_omr, "size", 0) == 0:
                        raise OMRError(
                            "Could not decode the uploaded image.",
                            logs=_summarize_logs(cap.lines),
                        )
                    in_omr = template.image_instance_ops.apply_preprocessors(
                        str(upload_path), in_omr, template
                    )
                    if in_omr is None:
                        raise OMRError(
                            _diagnose("\n".join(cap.lines)),
                            logs=_summarize_logs(cap.lines),
                        )
                    layout = template.image_instance_ops.draw_template_layout(
                        in_omr, template, shifted=False, border=2
                    )
                except OMRError:
                    raise
                except SystemExit:
                    raise OMRError(
                        _first_error_line(cap.lines)
                        or "OMRChecker stopped while reading the template or config.",
                        logs=_summarize_logs(cap.lines),
                    ) from None
                except Exception as exc:  # noqa: BLE001
                    message = str(exc).strip() or exc.__class__.__name__
                    raise OMRError(message, logs=_summarize_logs(cap.lines)) from None

            ok, buffer = cv2.imencode(".png", layout)
            if not ok:
                raise OMRError("Could not render the layout preview.")
            encoded = base64.b64encode(buffer.tobytes()).decode("ascii")
            return {
                "image": f"data:image/png;base64,{encoded}",
                "file_id": image_name,
                "page_count": len(images),
            }


def list_public_templates() -> list[dict[str, Any]]:
    """Templates as exposed to the check screen (no internal file details)."""
    return [
        {
            "id": t["id"],
            "name": t["name"],
            "description": t["description"],
            "is_demo": t["is_demo"],
            "has_evaluation": t["has_evaluation"],
        }
        for t in list_templates()
    ]


# Ensure folders exist when the module is imported.
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)
