"""General-homework service: submit, AI review, revise, upload, finish.

Homework is not driven by the browser. An agent reads Google Classroom, solves
the work and submits the text here; the app's model reviews it for
human-likeness and completeness; a failing review goes back to the agent for a
revision; a passing one parks the entry as `ready`, where the user picks up the
finished file, uploads it and marks the entry finished.

Every transition is stored as an event, so the General tab and MCP show the same
story.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Optional

from . import classroom
from . import handwriting
from . import llm as llm_mod
from . import pdf as pdf_mod
from . import review as review_mod

SUBMITTED = "submitted"
REVIEWING = "reviewing"
REVISE = "revise"
READY = "ready"
UPLOADED = "uploaded"
FINISHED = "finished"
CANCELLED = "cancelled"
# Found by an agent, waiting for the user to approve it into the queue.
DISCOVERED = "discovered"
# Approved by the user; the next agent run picks it up.
QUEUED = "queued"
# The user read the work and asked for changes in his own words; next run revises it.
REVISION_REQUESTED = "revision_requested"

ACTIVE_STATES = (DISCOVERED, QUEUED, SUBMITTED, REVIEWING, REVISE, READY, UPLOADED,
                 REVISION_REQUESTED)
TERMINAL_STATES = (FINISHED, CANCELLED)
# States where the user can hand in the finished file.
UPLOAD_STATES = (READY, UPLOADED)
# States a submission may start from.
SUBMIT_STATES = (DISCOVERED, QUEUED, REVISE)
QUEUE_CAP = 25
UPLOAD_DIR = __import__("os").environ.get("UPLOAD_DIR", "/data/uploads")


class HomeworkError(RuntimeError):
    def __init__(self, message: str, code: str = "homework_error"):
        super().__init__(message)
        self.code = code


def view(store, homework: dict, events: Optional[list[dict]] = None) -> dict[str, Any]:
    try:
        sources = json.loads(homework.get("sources") or "[]")
    except ValueError:
        sources = []
    out = {
        "homework_id": homework["id"],
        "title": homework.get("title") or "",
        "subject": homework.get("subject") or "",
        "course": homework.get("course") or "",
        "course_id": homework.get("course_id") or "",
        "coursework_id": homework.get("coursework_id") or "",
        "page_url": homework.get("page_url") or "",
        "due_at": homework.get("due_at") or "",
        "instructions": homework.get("instructions") or "",
        "submission": homework.get("submission") or "",
        "sources": sources,
        "state": homework.get("state") or "",
        "verdict": homework.get("verdict") or "",
        "review": _review_json(homework),
        "review_score": homework.get("review_score"),
        "revision": homework.get("revision") or 0,
        "max_revisions": _max_revisions(store),
        "user_note": homework.get("user_note") or "",
        "has_pdf": bool(homework.get("submission_file")),
        "paper": bool(homework.get("paper")),
        "submission_pages": homework.get("submission_pages") or 0,
        "submission_url": (f"/api/homework/{homework['id']}/submission.pdf"
                           if homework.get("submission_file") else ""),
        "finished_file": homework.get("finished_file") or "",
        "draft_at": homework.get("draft_at"),
        "finished_url": (f"/api/homework/{homework['id']}/finished"
                         if homework.get("finished_file") else ""),
        "created_at": homework.get("created_at"),
        "updated_at": homework.get("updated_at"),
        "finished_at": homework.get("finished_at"),
    }
    if events is not None:
        out["events"] = [{"at": e["at"], "level": e["level"], "message": e["message"]}
                         for e in events[-60:]]
    return out


def _review_json(homework: dict) -> Optional[dict]:
    raw = homework.get("review") or ""
    if not raw:
        return None
    try:
        out = json.loads(raw)
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def _max_revisions(store) -> int:
    try:
        return int(store.get("max_revisions", 6))
    except (TypeError, ValueError):
        return 6


def _get(store, homework_id: str) -> dict:
    homework = store.homework(homework_id)
    if not homework:
        raise HomeworkError("no such homework", "not_found")
    return homework


def _due_day(value: Any) -> str:
    return str(value or "").strip()[:10]


def discover(store, **fields: Any) -> tuple[dict, bool]:
    """Record a homework an agent found. Returns (homework, created).

    Deduplicated on the Classroom coursework id, else on title + course + due day, so a
    second pass — including the same class read through a second account, where the
    coursework ids differ — does not pile up duplicates.
    """
    title = str(fields.get("title") or "").strip()
    if not title:
        raise HomeworkError("A title is required.", "bad_request")
    coursework_id = str(fields.get("coursework_id") or "").strip()
    course_id = str(fields.get("course_id") or "").strip()
    course = str(fields.get("course") or "").strip()

    for existing in store.homeworks(limit=300):
        if existing["state"] in TERMINAL_STATES:
            continue
        if coursework_id and existing.get("coursework_id") == coursework_id:
            return existing, False
        if existing.get("title", "").strip().lower() != title.lower():
            continue
        if course and existing.get("course", "").strip().lower() != course.lower():
            continue
        old_day = _due_day(existing.get("due_at"))
        day = _due_day(fields.get("due_at"))
        if not old_day or not day or old_day == day:
            return existing, False

    homework = store.create_homework(
        title=title[:300],
        subject=str(fields.get("subject") or "").strip()[:120],
        course=course[:200],
        course_id=course_id[:200],
        coursework_id=coursework_id[:200],
        page_url=str(fields.get("page_url") or "").strip()[:500],
        due_at=str(fields.get("due_at") or "").strip()[:80],
        instructions=str(fields.get("instructions") or "").strip()[:20000],
    )
    store.update_homework(homework["id"], state=DISCOVERED)
    store.homework_event(homework["id"], "Found by an agent — waiting for approval.", level="info")
    return _get(store, homework["id"]), True


def enqueue(store, homework_id: str) -> dict:
    """The user's Add to queue: discovered/review changes become queued."""
    homework = _get(store, homework_id)
    if homework["state"] in TERMINAL_STATES:
        raise HomeworkError(f"Homework is {homework['state']}; find it again.", "bad_state")
    if homework["state"] == QUEUED:
        return homework
    if homework["state"] not in (DISCOVERED, REVISE, SUBMITTED):
        raise HomeworkError(f"Homework is {homework['state']}; it is already past the queue.",
                            "bad_state")
    queued = [h for h in store.homeworks(limit=500, states=[QUEUED])]
    if len(queued) >= QUEUE_CAP:
        raise HomeworkError(f"The queue is full ({QUEUE_CAP}). Finish or remove one first.",
                            "queue_full")
    store.update_homework(homework_id, state=QUEUED)
    store.homework_event(homework_id, "Added to the queue by the user.", level="ok")
    return _get(store, homework_id)


def dequeue(store, homework_id: str) -> dict:
    """Take a queued entry back out; it returns to the discovered list."""
    homework = _get(store, homework_id)
    if homework["state"] != QUEUED:
        raise HomeworkError("Only a queued homework can be removed from the queue.", "bad_state")
    store.update_homework(homework_id, state=DISCOVERED)
    store.homework_event(homework_id, "Removed from the queue.", level="warn")
    return _get(store, homework_id)


def queue(store, limit: int = 25) -> list[dict]:
    """The work an agent should pick up on its next run, oldest approval first.

    Includes the user's own change requests: those must jump the new-work queue.
    """
    rows = store.homeworks(limit=limit, states=[QUEUED, REVISION_REQUESTED])
    return sorted(rows, key=lambda h: h.get("updated_at") or h.get("created_at") or 0)


def request_revision(store, homework_id: str, note: str) -> dict:
    """The user's read-back: send the work back to the agent with his words."""
    homework = _get(store, homework_id)
    text = (note or "").strip()
    if not text:
        raise HomeworkError("Write what should change first.", "bad_request")
    if homework["state"] in TERMINAL_STATES:
        raise HomeworkError(f"Homework is {homework['state']}; it cannot be revised.", "bad_state")
    if homework["state"] not in (SUBMITTED, REVIEWING, REVISE, READY, UPLOADED):
        raise HomeworkError("Only a submitted homework can be sent back for changes.", "bad_state")
    store.update_homework(homework_id, state=REVISION_REQUESTED, user_note=text[:4000])
    store.homework_event(homework_id, f"Changes requested: {text[:300]}", level="warn")
    return _get(store, homework_id)


def _apply_submission(store, homework_id: str, pdf_bytes: Optional[bytes], notes: str,
                      paper: bool = False, worksheet: Optional[bytes] = None,
                      placements: Optional[list[dict]] = None,
                      book_spine: str = "") -> None:
    """Store the PDF (preferred) or the text, rendering it as handwriting when asked."""
    overlay = not pdf_bytes and (worksheet is not None or placements is not None)
    if overlay:
        if not worksheet or not placements:
            raise HomeworkError("Send worksheet_base64 and placements together.", "bad_placement")
        try:
            pdf_mod.inspect(worksheet)
            pdf_bytes = handwriting.write_on_pdf(
                worksheet, placements, homework_id, store.config(), book_spine=book_spine
            )
        except (pdf_mod.PdfError, handwriting.HandwritingError) as exc:
            raise HomeworkError(str(exc), exc.code) from exc
        except Exception as exc:
            raise HomeworkError("Could not overlay the worksheet PDF.", "bad_pdf") from exc
        notes = "\n".join(line["text"] for line in placements)
    if pdf_bytes:
        try:
            stored, pages, text = pdf_mod.store(UPLOAD_DIR, homework_id, pdf_bytes)
        except pdf_mod.PdfError as exc:
            raise HomeworkError(str(exc), exc.code) from exc
        body = text
        if notes:
            body = (body + "\n\nAGENT NOTES:\n" + notes).strip()
        store.update_homework(
            homework_id, submission_file=stored, submission_pages=pages,
            submission=body[:60000], finished_file="", state=SUBMITTED, paper=int(overlay),
        )
        if overlay:
            store.homework_event(homework_id, "Handwriting added to the original worksheet.", level="info")
        store.homework_event(homework_id, f"PDF submitted ({pages} page{'s' if pages != 1 else ''}).",
                             level="info")
        if not text:
            store.homework_event(homework_id, "The PDF has no text layer; review uses the notes.",
                                 level="warn")
        return

    if not notes:
        raise HomeworkError("Send the filled PDF (or at least the answer text).", "bad_request")
    if not paper:
        store.update_homework(homework_id, submission=notes[:40000], state=SUBMITTED,
                              submission_file="", submission_pages=0, finished_file="")
        store.homework_event(homework_id, "Text submission (no PDF).", level="info")
        return

    previous = _get(store, homework_id)
    if (previous.get("submission_file") or "").endswith("-submission.pdf"):
        raise HomeworkError("Keep the original PDF. Send worksheet_base64 and placements "
                            "for handwriting instead of a blank sheet.", "worksheet_required")
    if not handwriting.configured(store.config()):
        raise HomeworkError("Paper was asked for but no handwriting font is uploaded "
                            "(Settings → Handwriting).", "no_font")
    target = os.path.join(UPLOAD_DIR, f"{homework_id}-paper.pdf")
    try:
        pages = handwriting.render_pdf(
            notes, target, seed=homework_id, cfg=store.config(), book_spine=book_spine
        )
    except handwriting.HandwritingError as exc:
        raise HomeworkError(str(exc), exc.code) from exc
    except OSError as exc:
        raise HomeworkError(f"Could not write the paper PDF: {exc}", "upload_failed") from exc
    store.update_homework(homework_id, submission=notes[:60000], state=SUBMITTED,
                          submission_file=os.path.basename(target), submission_pages=pages,
                          finished_file="", paper=1)
    store.homework_event(homework_id, f"Rendered on paper as handwriting ({pages} page"
                                      f"{'s' if pages != 1 else ''}).", level="info")


def _as_bytes(fields: dict) -> Optional[bytes]:
    raw = fields.get("pdf_bytes")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return None


def submit(store, **fields: Any) -> dict:
    """Create the entry from an agent submission and review it once.

    The submission is a filled PDF (`pdf_bytes`); `submission` carries the agent's
    answer notes and is the fallback when no PDF can be produced. With
    `homework_id` it fills an existing discovered/queued entry instead of creating
    a second record.
    """
    title = str(fields.get("title") or "").strip()
    notes = str(fields.get("submission") or "").strip()
    pdf_bytes = _as_bytes(fields)
    if not notes and not pdf_bytes and not fields.get("placements"):
        raise HomeworkError("The submission is empty — attach the filled PDF.", "bad_request")

    sources = fields.get("sources") or []
    if isinstance(sources, str):
        sources = [sources]
    sources = [str(s).strip() for s in sources if str(s).strip()][:50]

    homework_id = str(fields.get("homework_id") or "").strip()
    if homework_id:
        homework = _get(store, homework_id)
        if homework["state"] in TERMINAL_STATES:
            raise HomeworkError(f"Homework is {homework['state']}; find it again.", "bad_state")
        patch = {"sources": json.dumps(sources)}
        if title:
            patch["title"] = title[:300]
        if str(fields.get("instructions") or "").strip():
            patch["instructions"] = str(fields["instructions"]).strip()[:20000]
        store.update_homework(homework_id, **patch)
        store.homework_event(homework_id, "Submission filled in by the agent.", level="info")
        _apply_submission(store, homework_id, pdf_bytes, notes, paper=bool(fields.get("paper")),
                      worksheet=fields.get("worksheet"), placements=fields.get("placements"),
                      book_spine=str(fields.get("book_spine") or ""))
        try:
            review_now(store, homework_id)
        except HomeworkError:
            pass
        return _get(store, homework_id)

    if not title:
        raise HomeworkError("A title is required.", "bad_request")
    if pdf_bytes:
        try:
            pdf_mod.inspect(pdf_bytes)
        except pdf_mod.PdfError as exc:
            raise HomeworkError(str(exc), exc.code) from exc

    homework = store.create_homework(
        title=title[:300],
        subject=str(fields.get("subject") or "").strip()[:120],
        course=str(fields.get("course") or "").strip()[:200],
        course_id=str(fields.get("course_id") or "").strip()[:200],
        coursework_id=str(fields.get("coursework_id") or "").strip()[:200],
        page_url=str(fields.get("page_url") or "").strip()[:500],
        due_at=str(fields.get("due_at") or "").strip()[:80],
        instructions=str(fields.get("instructions") or "").strip()[:20000],
        sources=json.dumps(sources),
    )
    store.homework_event(homework["id"], "Submitted by an agent.", level="info")
    _apply_submission(store, homework["id"], pdf_bytes, notes, paper=bool(fields.get("paper")),
                  worksheet=fields.get("worksheet"), placements=fields.get("placements"),
                  book_spine=str(fields.get("book_spine") or ""))
    try:
        review_now(store, homework["id"])
    except HomeworkError:
        pass  # stored as submitted with the failure event; the caller reports it
    return _get(store, homework["id"])


def revise(store, homework_id: str, submission: str = "", sources: Optional[list[str]] = None,
           note: str = "", pdf_bytes: Optional[bytes] = None, paper: bool = False,
           worksheet: Optional[bytes] = None, placements: Optional[list[dict]] = None,
           book_spine: str = "") -> dict:
    homework = _get(store, homework_id)
    if homework["state"] in TERMINAL_STATES:
        raise HomeworkError(f"Homework is {homework['state']}; start a new submission.", "bad_state")
    notes = (submission or "").strip()
    if not notes and not pdf_bytes and not placements:
        raise HomeworkError("The revised submission is empty.", "bad_request")
    revision = int(homework.get("revision") or 0) + 1
    _apply_submission(store, homework_id, pdf_bytes, notes, paper=paper,
                      worksheet=worksheet, placements=placements, book_spine=book_spine)
    if sources is not None:
        cleaned = [str(s).strip() for s in sources if str(s).strip()][:50]
        store.update_homework(homework_id, sources=json.dumps(cleaned))
    message = f"Revision {revision} submitted" + (f": {note.strip()}" if note.strip() else ".")
    store.homework_event(homework_id, message, level="info")
    store.update_homework(homework_id, revision=revision)
    try:
        review_now(store, homework_id)
    except HomeworkError:
        return _get(store, homework_id)
    store.update_homework(homework_id, user_note="")
    return _get(store, homework_id)


def review_now(store, homework_id: str) -> dict:
    """Run one review pass and store its verdict.

    Returns the homework row. A provider failure leaves the entry in `submitted`
    (or `revise`) with a stored error event instead of losing the work.
    """
    homework = _get(store, homework_id)
    if homework["state"] in TERMINAL_STATES:
        raise HomeworkError(f"Homework is {homework['state']}; it cannot be reviewed.", "bad_state")

    cfg = store.config()
    if int(homework.get("revision") or 0) > _max_revisions(store):
        store.homework_event(
            homework_id,
            f"Revision cap reached ({_max_revisions(store)}) — mark finished or start over.",
            level="warn",
        )

    llm = llm_mod.from_config(cfg)
    if not llm.configured():
        store.update_homework(homework_id, state=SUBMITTED)
        store.homework_event(homework_id, "No model configured — review skipped.", level="warn")
        raise HomeworkError("No model configured. Add one in Settings, then review again.",
                            "not_configured")

    store.update_homework(homework_id, state=REVIEWING, finished_file="")
    store.homework_event(homework_id, "Review started.", level="info")
    try:
        raw = llm.complete(review_mod.SYSTEM_PROMPT, review_mod.build_prompt(homework))
    except llm_mod.LlmError as exc:
        fallback = REVISE if homework["state"] in (REVISE, READY, UPLOADED) else SUBMITTED
        store.update_homework(homework_id, state=fallback)
        store.homework_event(homework_id, f"Review failed: {exc}", level="error")
        raise HomeworkError(str(exc), exc.code) from exc

    parsed = review_mod.parse_review(raw)
    verdict = review_mod.decide(parsed, int(cfg.get("review_min_score", 78) or 78))
    store.update_homework(
        homework_id,
        verdict=verdict,
        review=json.dumps(parsed),
        review_score=parsed["score"],
        state=READY if verdict == "pass" else REVISE,
    )
    if verdict == "pass":
        store.homework_event(
            homework_id,
            "Review passed — submission stays. Upload the finished homework, then mark it finished.",
            level="ok",
        )
    else:
        count = len(parsed["problems"])
        store.homework_event(
            homework_id,
            f"Review asked for changes ({count} problem{'s' if count != 1 else ''}).",
            level="warn",
        )
    return _get(store, homework_id)


def attach_finished(store, homework_id: str, filename: str) -> dict:
    homework = _get(store, homework_id)
    if homework["state"] not in UPLOAD_STATES:
        raise HomeworkError(
            "Upload the file only after the review passed (state ready).", "bad_state"
        )
    store.update_homework(homework_id, finished_file=filename, state=UPLOADED)
    store.homework_event(homework_id, f"Finished file uploaded: {filename}", level="ok")
    return _get(store, homework_id)


def mark_finished(store, homework_id: str) -> dict:
    homework = _get(store, homework_id)
    if homework["state"] not in UPLOAD_STATES:
        raise HomeworkError("Only a reviewed submission can be marked finished.", "bad_state")
    if not homework.get("finished_file") and not homework.get("submission_file"):
        raise HomeworkError("There is no PDF to hand in yet.", "upload_required")
    store.update_homework(homework_id, state=FINISHED, finished_at=time.time())
    store.homework_event(homework_id, "Marked finished.", level="ok")
    return _get(store, homework_id)


def cancel(store, homework_id: str) -> dict:
    homework = _get(store, homework_id)
    if homework["state"] in TERMINAL_STATES:
        return homework
    store.update_homework(homework_id, state=CANCELLED)
    store.homework_event(homework_id, "Cancelled.", level="warn")
    return _get(store, homework_id)


TURNED_IN_STATES = (SUBMITTED, REVIEWING, REVISE, READY, UPLOADED)


def mark_turned_in(store, homework_id: str) -> dict:
    """Classroom reports the work as turned in: the entry is done."""
    homework = _get(store, homework_id)
    if homework["state"] not in TURNED_IN_STATES:
        raise HomeworkError("Only work that exists can be turned in.", "bad_state")
    store.update_homework(homework_id, state=FINISHED, finished_at=time.time())
    store.homework_event(homework_id, "Classroom says it was turned in.", level="ok")
    return _get(store, homework_id)


def reopen(store, homework_id: str) -> dict:
    """Put a cancelled entry back into the found list, unchanged otherwise."""
    homework = _get(store, homework_id)
    if homework["state"] != CANCELLED:
        raise HomeworkError("Only a cancelled homework can be put back.", "bad_state")
    store.update_homework(homework_id, state=DISCOVERED, finished_at=None)
    store.homework_event(homework_id, "Put back in the found list.", level="info")
    return _get(store, homework_id)


_draft_lock = threading.Lock()
_drafts_in_progress: set[str] = set()


def upload_draft(store, homework_id: str) -> dict:
    """Put the stored PDF on Classroom's 'Your work' as a draft (never turned in)."""
    with _draft_lock:
        if homework_id in _drafts_in_progress:
            raise HomeworkError("A draft upload is already in progress.", "bad_state")
        _drafts_in_progress.add(homework_id)
    try:
        return _upload_draft(store, homework_id)
    finally:
        with _draft_lock:
            _drafts_in_progress.remove(homework_id)


def _upload_draft(store, homework_id: str) -> dict:
    homework = _get(store, homework_id)
    if homework["state"] == CANCELLED:
        raise HomeworkError("Cancelled homework cannot be uploaded.", "bad_state")
    if homework.get("draft_at"):
        return homework
    stored = homework.get("submission_file")
    if not stored:
        raise HomeworkError("There is no PDF to upload.", "upload_required")
    path = pdf_mod.path_of(UPLOAD_DIR, stored)
    if not path:
        raise HomeworkError("The PDF file is missing on disk.", "upload_required")
    if not homework.get("course_id") or not homework.get("coursework_id"):
        raise HomeworkError("This entry has no Classroom ids — find it again from Classroom.", "not_found")

    with open(path, "rb") as fh:
        data = fh.read()
    title = (homework.get("title") or "homework").strip()[:60]
    filename = "".join(c if c.isalnum() or c in " ._-" else "-" for c in title).strip() or "homework"
    if homework.get("revision"):
        filename += f" - revision {homework['revision']}"
    store.homework_event(homework_id, "Uploading PDF to Classroom as a draft.")
    try:
        result = classroom.upload_draft(store.config(), homework["course_id"],
                                        homework["coursework_id"], filename + ".pdf", data)
    except classroom.ClassroomError as exc:
        store.homework_event(homework_id, f"Draft upload failed: {exc}", level="error")
        raise HomeworkError(str(exc), exc.code) from exc
    if str(result.get("state") or "") != "draft":
        store.homework_event(homework_id, "Attached, but Classroom reports the work as turned in.",
                             level="warn")
        raise HomeworkError("The file is attached, but Classroom does not show it as a draft.",
                            "not_draft")
    if not store.confirm_draft(homework_id, homework["updated_at"]):
        message = "The earlier PDF was attached. Check Classroom before uploading the new PDF."
        store.homework_event(homework_id, message, level="warn")
        raise HomeworkError(message, "bad_state")
    store.homework_event(homework_id, "Uploaded to Classroom as a draft — not turned in.", level="ok")
    return _get(store, homework_id)
