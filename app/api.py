"""HTTP API + the two HTML pages."""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from . import classroom
from . import handwriting
from . import homework as homework_mod
from . import llm as llm_mod
from . import urls
from .context import CTX, job_summary, require
from .fixture import FIXTURE_HTML

router = APIRouter()
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
SHOT_DIR = os.environ.get("SHOT_DIR", "/data/shots")
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/data/uploads")
MAX_UPLOAD = 25 * 1024 * 1024
UPLOAD_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".txt", ".md", ".docx", ".odt", ".pptx", ".xlsx"}

MASK = "••••••••"


class HomeworkIn(BaseModel):
    title: str = ""
    submission: str = ""
    instructions: str = ""
    subject: str = ""
    course: str = ""
    course_id: str = ""
    coursework_id: str = ""
    page_url: str = ""
    due_at: str = ""
    sources: list[str] = []
    homework_id: str = ""
    pdf_base64: str = ""
    filename: str = ""
    paper: bool = False
    worksheet_base64: str = ""
    placements: list[dict] | None = None
    book_spine: str = ""


class DiscoverIn(BaseModel):
    title: str
    instructions: str = ""
    subject: str = ""
    course: str = ""
    course_id: str = ""
    coursework_id: str = ""
    page_url: str = ""
    due_at: str = ""


class ReviseIn(BaseModel):
    submission: str = ""
    sources: Optional[list[str]] = None
    note: str = ""
    pdf_base64: str = ""
    filename: str = ""
    paper: bool = False
    worksheet_base64: str = ""
    placements: list[dict] | None = None
    book_spine: str = ""


class NoteIn(BaseModel):
    note: str


class JobIn(BaseModel):
    url: str
    label: str = ""


class SettingsIn(BaseModel):
    llm_provider: Optional[str] = None
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None
    llm_api_key: Optional[str] = None
    max_tokens: Optional[int] = None
    max_minutes: Optional[int] = None
    review_max_tokens: Optional[int] = None
    review_min_score: Optional[int] = None
    max_revisions: Optional[int] = None
    telerouter_url: Optional[str] = None
    telerouter_token: Optional[str] = None
    telerouter_ca: Optional[str] = None


class OpenIn(BaseModel):
    url: str = "https://edpuzzle.com/login"


# ------------------------------------------------------------------- pages
@router.get("/", include_in_schema=False)
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@router.get("/settings", include_in_schema=False)
def settings_page():
    return FileResponse(os.path.join(STATIC, "settings.html"))


@router.get("/general", include_in_schema=False)
def general_page():
    return FileResponse(os.path.join(STATIC, "general.html"))


# ------------------------------------------------------------------ status
@router.get("/api/status")
def status():
    ctx = require()
    cfg = ctx.store.config()
    llm = llm_mod.from_config(cfg)
    jobs = ctx.store.jobs(limit=100)
    return {
        "ok": True,
        "busy": ctx.runner.busy,
        "current_job": ctx.runner.current_job_id,
        "current_message": ctx.runner.current_message,
        "queued": sum(1 for j in jobs if j["state"] == "queued"),
        "running": sum(1 for j in jobs if j["state"] in ("running", "starting")),
        "model": cfg.get("llm_model", ""),
        "provider": cfg.get("llm_provider", "openai"),
        "model_configured": llm.configured(),
        "max_minutes": cfg.get("max_minutes", 45),
        "extension_version": CTX.extension_version,
        "uptime_seconds": int(time.time() - CTX.started_at),
        "homework": ctx.store.homework_counts(),
        "classroom_configured": classroom.configured(cfg),
    }


@router.get("/api/ping")
def ping():
    return {"ok": True, "app": "rubikon"}


# -------------------------------------------------------------------- jobs
@router.post("/api/jobs")
def create_job(body: JobIn):
    ctx = require()
    try:
        clean = urls.check(body.url)
    except urls.BadUrl as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    job = ctx.runner.enqueue(clean, label=body.label, source="ui")
    return {"ok": True, "job": job_summary(job)}


@router.get("/api/jobs")
def list_jobs(limit: int = 30):
    ctx = require()
    return {"ok": True, "jobs": [job_summary(j) for j in ctx.store.jobs(limit=max(1, min(limit, 200)))]}


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    ctx = require()
    job = ctx.store.job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="no such job")
    return {
        "ok": True,
        "job": job_summary(job),
        "events": ctx.store.events(job_id, limit=120),
        "busy": ctx.runner.busy,
        "current_job": ctx.runner.current_job_id,
    }


@router.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    ctx = require()
    if not ctx.store.job(job_id):
        raise HTTPException(status_code=404, detail="no such job")
    return {"ok": ctx.runner.cancel(job_id)}


@router.get("/api/jobs/{job_id}/screenshot")
def job_screenshot(job_id: str):
    ctx = require()
    job = ctx.store.job(job_id)
    if not job or not job.get("screenshot"):
        raise HTTPException(status_code=404, detail="no screenshot")
    path = os.path.join(SHOT_DIR, os.path.basename(job["screenshot"]))
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="screenshot missing")
    return FileResponse(path, media_type="image/png")


# ---------------------------------------------------------------- settings
@router.get("/api/settings")
def get_settings():
    ctx = require()
    cfg = ctx.store.config()
    llm = llm_mod.from_config(cfg)
    fonts = handwriting.font_list(cfg)
    return {
        "ok": True,
        "llm_provider": cfg.get("llm_provider", "openai"),
        "llm_base_url": cfg.get("llm_base_url", ""),
        "llm_model": cfg.get("llm_model", ""),
        "llm_api_key_set": bool(cfg.get("llm_api_key")),
        "llm_api_key_masked": llm_mod.mask(cfg.get("llm_api_key", "")),
        "max_tokens": cfg.get("max_tokens", 700),
        "max_minutes": cfg.get("max_minutes", 45),
        "review_max_tokens": cfg.get("review_max_tokens", 900),
        "review_min_score": cfg.get("review_min_score", 78),
        "max_revisions": cfg.get("max_revisions", 6),
        "telerouter_url": cfg.get("telerouter_url", ""),
        "telerouter_token_set": bool(cfg.get("telerouter_token")),
        "telerouter_token_masked": llm_mod.mask(cfg.get("telerouter_token", "")),
        "telerouter_ca": str(classroom.ca_path(cfg)) if cfg.get("telerouter_url") else "",
        "telerouter_ca_sha256": classroom.ca_sha(cfg) if cfg.get("telerouter_url") else "",
        "model_configured": llm.configured(),
        "handwriting_available": bool(fonts),
        "handwriting_font": fonts[0]["name"] if fonts else "",
        "handwriting_fonts": fonts,
        "api_token": ctx.store.token(),
        "mcp_url": "/mcp/",
        "extension_version": CTX.extension_version,
    }


@router.post("/api/settings")
def save_settings(body: SettingsIn):
    ctx = require()
    patch = body.model_dump(exclude_none=True)
    for secret in ("llm_api_key", "telerouter_token"):
        if secret in patch:
            value = str(patch[secret]).strip()
            if not value or value == MASK:
                patch.pop(secret)
            else:
                patch[secret] = value
    if "llm_provider" in patch and patch["llm_provider"] not in ("openai", "anthropic"):
        raise HTTPException(status_code=400, detail="provider must be openai or anthropic")
    if "max_tokens" in patch:
        patch["max_tokens"] = max(64, min(4000, int(patch["max_tokens"])))
    if "review_max_tokens" in patch:
        patch["review_max_tokens"] = max(128, min(4000, int(patch["review_max_tokens"])))
    if "review_min_score" in patch:
        patch["review_min_score"] = max(0, min(100, int(patch["review_min_score"])))
    if "max_revisions" in patch:
        patch["max_revisions"] = max(1, min(20, int(patch["max_revisions"])))
    if "max_minutes" in patch:
        patch["max_minutes"] = max(5, min(180, int(patch["max_minutes"])))
    for key in ("llm_base_url", "telerouter_url", "telerouter_ca"):
        if key in patch:
            patch[key] = str(patch[key]).strip().rstrip("/")
    old_url = str(ctx.store.config().get("telerouter_url") or "").strip().rstrip("/")
    if "telerouter_url" in patch and patch["telerouter_url"] != old_url and "telerouter_ca" not in patch:
        ca = classroom.ca_path(ctx.store.config())
        for path in (ca, ca.with_suffix(ca.suffix + ".sha256")):
            try:
                path.unlink()
            except OSError:
                pass
    for k, v in patch.items():
        ctx.store.set(k, v)
    return get_settings()


@router.post("/api/settings/handwriting")
def upload_handwriting_font(file: list[UploadFile] = File(...)):
    ctx = require()
    if len(file) > handwriting.MAX_FONTS:
        raise HTTPException(status_code=400, detail=f"Select at most {handwriting.MAX_FONTS} fonts.")
    try:
        handwriting.save_fonts([(f.filename or "font.ttf", f.file.read(handwriting.MAX_BYTES + 1))
                                for f in file], ctx.store.config())
    except handwriting.HandwritingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_settings()


@router.delete("/api/settings/handwriting")
def delete_handwriting_font(font_id: str | None = None):
    ctx = require()
    try:
        handwriting.remove_font(ctx.store.config(), font_id)
    except handwriting.HandwritingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_settings()


@router.post("/api/settings/test")
def test_settings():
    ctx = require()
    cfg = ctx.store.config()
    llm = llm_mod.from_config(cfg)
    if not llm.configured():
        raise HTTPException(status_code=400, detail="Add a model and an API key first.")
    try:
        reply = llm.test()
    except llm_mod.LlmError as exc:
        return {"ok": False, "error": str(exc), "code": exc.code}
    return {"ok": True, "reply": reply}


# ----------------------------------------------------------------- browser
@router.post("/api/browser/open")
def browser_open(body: OpenIn):
    """Navigate the shared Firefox (login flow, manual checks). Only when idle."""
    ctx = require()
    if ctx.runner.busy:
        raise HTTPException(status_code=409, detail="a job is running — use the live view")
    try:
        with ctx.runner.driver_session() as driver:
            driver.navigate(body.url, timeout=45)
            driver.ensure_bridge()
            return {
                "ok": True,
                "url": driver.url(),
                "title": driver.title(),
                "login_wall": driver.login_wall(),
            }
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"could not drive Firefox: {exc}") from exc


SELFTEST_URL = "http://127.0.0.1:8080/fixture"


@router.get("/fixture", response_class=HTMLResponse)
def fixture():
    """The rehearsal page a self-test job drives."""
    return HTMLResponse(FIXTURE_HTML)


@router.post("/api/selftest")
def selftest():
    """Run the whole loop against the rehearsal page instead of a real assignment."""
    ctx = require()
    if ctx.runner.busy:
        raise HTTPException(status_code=409, detail="a job is already running")
    job = ctx.runner.enqueue(SELFTEST_URL, label="rehearsal", source="selftest")
    return {"ok": True, "job": job, "url": SELFTEST_URL}


@router.post("/api/debug/snapshot")
def debug_snapshot():
    """Save the current page's HTML + a screenshot for troubleshooting."""
    ctx = require()
    if ctx.runner.busy:
        raise HTTPException(status_code=409, detail="a job is running — snapshot it after it stops")
    import time as _time

    stamp = _time.strftime("%Y%m%d-%H%M%S")
    html_path = os.path.join(SHOT_DIR, f"manual-{stamp}.html")
    png_path = os.path.join(SHOT_DIR, f"manual-{stamp}.png")
    try:
        with ctx.runner.driver_session() as driver:
            driver.ensure_bridge()
            html = driver.js("return String(document.body ? document.body.outerHTML : '')",
                             new_sandbox=False) or ""
            html = str(html)[:400000]
            with open(html_path, "w", encoding="utf-8") as fh:
                fh.write(html or "")
            driver.screenshot(png_path)
            return {
                "ok": True,
                "url": driver.url(),
                "title": driver.title(),
                "html_bytes": len(html or ""),
                "html_file": os.path.basename(html_path),
                "png_file": os.path.basename(png_path),
            }
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"could not snapshot: {exc}") from exc


@router.get("/api/browser/state")
def browser_state():
    ctx = require()
    if ctx.runner.busy:
        return {"ok": True, "busy": True, "url": "", "title": ""}
    try:
        with ctx.runner.driver_session() as driver:
            return {"ok": True, "busy": False, "url": driver.url(), "title": driver.title()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "busy": False, "error": str(exc)}


# ------------------------------------------------------------- agent (REST)
@router.post("/agent/solve")
def agent_solve(body: JobIn):
    """Same as POST /api/jobs, for agents that speak REST instead of MCP."""
    ctx = require()
    try:
        clean = urls.check(body.url)
    except urls.BadUrl as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    job = ctx.runner.enqueue(clean, label=body.label, source="agent")
    return {"ok": True, "job": job_summary(job)}


@router.get("/agent/jobs/{job_id}")
def agent_job(job_id: str):
    ctx = require()
    job = ctx.store.job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="no such job")
    return {"ok": True, "job": job_summary(job), "events": ctx.store.events(job_id, limit=60)}


# ------------------------------------------------------------- general (UI)
def _hw_error(exc: homework_mod.HomeworkError) -> HTTPException:
    status = {"not_found": 404, "bad_state": 409, "upload_required": 409}.get(exc.code, 400)
    return HTTPException(status_code=status, detail=str(exc))


def _safe_ext(filename: str) -> str:
    ext = os.path.splitext(os.path.basename(filename or ""))[1].lower()
    return ext if ext in UPLOAD_EXT else ""


def _decode_pdf(value: str) -> bytes:
    import base64
    import binascii

    raw = (value or "").strip()
    if raw.startswith("data:"):
        raw = raw.split(",", 1)[-1]
    try:
        return base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="pdf_base64 is not valid base64.") from exc


def _store_finished_upload(homework_id: str, filename: str, data: bytes) -> str:
    ext = _safe_ext(filename)
    if not ext:
        raise HTTPException(status_code=400,
                            detail="Use a PDF, image, text or Office file.")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="The file is larger than 25 MB.")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.splitext(os.path.basename(filename))[0])[:60]
    stored = f"{homework_id}-{stem or 'finished'}{ext}"
    with open(os.path.join(UPLOAD_DIR, stored), "wb") as fh:
        fh.write(data)
    return stored


@router.get("/api/homework")
def list_homework(limit: int = 40):
    ctx = require()
    rows = ctx.store.homeworks(limit=max(1, min(limit, 200)))
    return {"ok": True, "homework": [homework_mod.view(ctx.store, h) for h in rows]}


@router.get("/api/homework/{homework_id}")
def get_homework(homework_id: str):
    ctx = require()
    homework = ctx.store.homework(homework_id)
    if not homework:
        raise HTTPException(status_code=404, detail="no such homework")
    return {
        "ok": True,
        "homework": homework_mod.view(ctx.store, homework, ctx.store.homework_events(homework_id)),
    }


@router.post("/api/homework/{homework_id}/review")
def review_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.review_now(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/upload")
async def upload_finished(homework_id: str, file: UploadFile = File(...)):
    ctx = require()
    homework = ctx.store.homework(homework_id)
    if not homework:
        raise HTTPException(status_code=404, detail="no such homework")
    if homework["state"] not in homework_mod.UPLOAD_STATES:
        raise HTTPException(status_code=409,
                            detail="Upload the finished file only after the review passed.")
    data = await file.read(MAX_UPLOAD + 1)
    stored = _store_finished_upload(homework_id, file.filename or "finished", data)
    homework = homework_mod.attach_finished(ctx.store, homework_id, stored)
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/finish")
def finish_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.mark_finished(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/cancel")
def cancel_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.cancel(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/reopen")
def reopen_homework(homework_id: str):
    """A cancelled entry goes back into the found list."""
    ctx = require()
    try:
        homework = homework_mod.reopen(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/queue")
def queue_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.enqueue(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/dequeue")
def dequeue_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.dequeue(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/request-changes")
def request_changes(homework_id: str, body: NoteIn):
    ctx = require()
    try:
        homework = homework_mod.request_revision(ctx.store, homework_id, body.note)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/api/homework/{homework_id}/upload-draft")
def upload_draft(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.upload_draft(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.get("/api/homework/{homework_id}/finished")
def finished_file(homework_id: str):
    ctx = require()
    homework = ctx.store.homework(homework_id)
    stored = homework and (homework.get("finished_file") or homework.get("submission_file"))
    if not stored:
        raise HTTPException(status_code=404, detail="no finished file")
    path = os.path.join(UPLOAD_DIR, os.path.basename(stored))
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="file missing")
    name = os.path.basename(stored).split("-", 1)[-1]
    return FileResponse(path, filename=name)


@router.get("/api/homework/{homework_id}/submission.pdf")
def submission_pdf(homework_id: str):
    ctx = require()
    homework = ctx.store.homework(homework_id)
    if not homework or not homework.get("submission_file"):
        raise HTTPException(status_code=404, detail="no submission PDF")
    path = os.path.join(UPLOAD_DIR, os.path.basename(homework["submission_file"]))
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="file missing")
    name = f"{(homework.get('title') or 'homework')[:60]}.pdf"
    name = re.sub(r"[^A-Za-z0-9._ -]+", "-", name)
    return FileResponse(path, media_type="application/pdf", filename=name)


@router.get("/api/general/classroom")
def classroom_overview(days: int = 14, past_days: int = 7, include_done: bool = False):
    ctx = require()
    cfg = ctx.store.config()
    try:
        data = classroom.overview(cfg, days=days, past_days=past_days, include_done=include_done)
    except classroom.ClassroomError as exc:
        return {"ok": False, "error": str(exc), "code": exc.code,
                "configured": classroom.configured(cfg)}
    return {"ok": True, **data, "configured": True}


# -------------------------------------------------------- general (agents)
@router.post("/agent/homework")
def agent_submit_homework(body: HomeworkIn):
    ctx = require()
    data = body.model_dump()
    pdf = _decode_pdf(data.pop("pdf_base64", "")) if data.get("pdf_base64") else None
    data.pop("pdf_base64", None)
    data["pdf_bytes"] = pdf
    worksheet = data.pop("worksheet_base64")
    data["worksheet"] = _decode_pdf(worksheet) if worksheet and not pdf else None
    data.pop("filename", None)
    try:
        homework = homework_mod.submit(ctx.store, **data)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.get("/agent/homework")
def agent_list_homework(limit: int = 20):
    ctx = require()
    rows = ctx.store.homeworks(limit=max(1, min(limit, 100)))
    return {"ok": True, "homework": [homework_mod.view(ctx.store, h) for h in rows]}


@router.post("/agent/homework/discover")
def agent_discover_homework(body: DiscoverIn):
    """Record homework the agent found; the user approves it into the queue."""
    ctx = require()
    try:
        homework, created = homework_mod.discover(ctx.store, **body.model_dump())
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "created": created,
            "homework": homework_mod.view(ctx.store, homework)}


@router.get("/agent/homework/queue")
def agent_homework_queue(limit: int = 25):
    """The approved work an agent should solve on its next run, soonest first."""
    ctx = require()
    rows = homework_mod.queue(ctx.store, limit=max(1, min(limit, 100)))
    return {"ok": True, "homework": [homework_mod.view(ctx.store, h) for h in rows]}


@router.get("/agent/homework/{homework_id}")
def agent_homework(homework_id: str):
    ctx = require()
    homework = ctx.store.homework(homework_id)
    if not homework:
        raise HTTPException(status_code=404, detail="no such homework")
    return {
        "ok": True,
        "homework": homework_mod.view(ctx.store, homework, ctx.store.homework_events(homework_id)),
    }


@router.post("/agent/homework/{homework_id}/revise")
def agent_revise_homework(homework_id: str, body: ReviseIn):
    ctx = require()
    data = body.model_dump()
    pdf = _decode_pdf(data.pop("pdf_base64", "")) if data.get("pdf_base64") else None
    data.pop("pdf_base64", None)
    data["pdf_bytes"] = pdf
    worksheet = data.pop("worksheet_base64")
    data["worksheet"] = _decode_pdf(worksheet) if worksheet and not pdf else None
    data.pop("filename", None)
    try:
        homework = homework_mod.revise(ctx.store, homework_id, **data)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/agent/homework/{homework_id}/review")
def agent_review_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.review_now(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/agent/homework/{homework_id}/request-changes")
def agent_request_changes(homework_id: str, body: NoteIn):
    ctx = require()
    try:
        homework = homework_mod.request_revision(ctx.store, homework_id, body.note)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/agent/homework/{homework_id}/upload-draft")
def agent_upload_draft(homework_id: str):
    """Put the stored PDF on Classroom as a draft, through telerouter."""
    ctx = require()
    try:
        homework = homework_mod.upload_draft(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/agent/homework/{homework_id}/finish")
def agent_finish_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.mark_finished(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/agent/homework/{homework_id}/cancel")
def agent_cancel_homework(homework_id: str):
    ctx = require()
    try:
        homework = homework_mod.cancel(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}


@router.post("/agent/homework/{homework_id}/reopen")
def agent_reopen_homework(homework_id: str):
    """Put a cancelled entry back into the found list."""
    ctx = require()
    try:
        homework = homework_mod.reopen(ctx.store, homework_id)
    except homework_mod.HomeworkError as exc:
        raise _hw_error(exc) from exc
    return {"ok": True, "homework": homework_mod.view(ctx.store, homework)}
