# AGENTS.md — working on Rubikon

Guidance for AI coding agents (and humans) changing this repo. Rubikon: the Edpuzzle
solver plus the General homework hand-in desk.

## Non-negotiable rules

1. **One browser, one job.** Firefox is shared state. Do not start a second driver session
   while a job runs; use `Runner.driver_session()` (which locks) and refuse with 409 when
   busy. Two sessions on one Marionette port fail in confusing ways.
2. **The key never leaves the app.** `llm_api_key` must not be injected into the page,
   written to a job record, logged, or returned unmasked by any endpoint.
3. **Every click is classified, not guessed.** Use `__EA__.click("submit"|"advance"|
   "finish"|"retry")` and `__EA__.clickOption(i)`. Never add a raw
   `document.querySelector(...).click()` in Python. New labels go into
   `jsvendor/shared.js` (`classifyAction` / `classifyFinish`) as whole-string matches.
4. **Bounded automation.** A new step needs a cap (actions per question, wall clock, retry
   count) and a stop-with-message path. Never let a loop run unbounded on a page. The
   homework review loop is bounded by `max_revisions`.
5. **No secrets, hosts or paths in the repo.** The image installs nothing outside the
   Dockerfile; the app reads only `DB_PATH`, `SHOT_DIR`, `UPLOAD_DIR`, `API_TOKEN`,
   `LOG_LEVEL`.
6a. **Paper is a render, not a path.** `paper: true` on a submission draws the text with the uploaded
   handwriting font (`app/handwriting.py`) and stores the PDF; a supplied `pdf_base64` always wins. No font →
   `no_font`, never a silent typed fallback. Rendering is seeded by the homework id so it is reproducible.
   Faces are normalised to one x-height and baseline before mixing (`_normalise`), and lighter faces
   are stroked to the boldest one's pen width (`_pen_width`, `_fonts`); never mix raw faces.
   Handwriting on an existing sheet goes through `write_on_pdf` (`worksheet` + `placements`), never a blank page.
6. **Homework is never finished without a PDF.** `ready` only means the review passed; a
   submission is a filled PDF (`submission_file`), text is the fallback. Upload and finish
   stay separate.
7. **The review stays a separate prompt.** Its threshold, token budget and revision cap are
   config, not constants in the flow. A blocking problem always beats a "pass" headline.
8. **A user change request is queued work.** `request_revision` must put the entry in
   `revision_requested`, and `homework_queue` must return it before new discoveries; the
   user's note goes into the review prompt until the revision is reviewed.
9. **Draft upload is a Classroom write, but only a draft.** `upload_draft` must go through
   telerouter's prepare→upload→attach pair and must never turn the work in. A tool reply with
   `isError`, or an attach whose `state` is not `draft`, is a failure (no `draft_at`).
10. **TLS is pinned, not waved through.** The telerouter bearer token goes over TLS verified
    against its `/ca.pem`. The CA is fetched once and pinned by SHA-256; a changed fingerprint
    must stop the call with a message naming both hashes and the pin file.

11. **Discovery is gated.** `discover_homework` records only real homework (answers, pages,
   worksheets, something to hand in) — never study guides, exam topic lists, exam dates,
   announcements or material-only posts — and never undated or overdue work (due_at must be
   today or later). The gate lives in the MCP instructions and the tool docstring; both must say
   the same thing. `discover` dedupes on coursework id, else title + course + due day, so the same
   class read through two accounts collapses onto one entry.

## Layout

- `app/solver.py` — the per-question state machine. All pacing and decisions live here;
  keep it free of DOM knowledge (it only speaks the page contract).
- `app/driver.py` — Marionette transport and the bridge injection. It is the only place
  that talks to Firefox; it must keep the same small contract as `tests/test_core.py`'s
  `FakePage` (`navigate`, `poll`, `call`, `play`, `video_state`, `login_wall`, `title`).
- `app/jsvendor/` — **vendored** from `edpuzzle_ai` (see `ext/README.md`). Do not hand-edit
  detection logic here; change it upstream, release, then re-copy and update the hashes.
  `bridge.js` is ours and may change freely.
- `app/quiz.py` — page-context fetch of Edpuzzle's API. Any new endpoint guess goes here,
  with a fallback, never as the only path.
- `app/homework.py` — the General state machine (discover → queue → submit → review →
  revise/ready → upload → finished). `app/review.py` is the review prompt and verdict parser; `app/classroom.py` is
  the read-only telerouter bridge; `app/pdf.py` validates and extracts the submitted PDF.
  Keep all four free of DOM knowledge.
- `app/api.py` / `app/mcp_server.py` — HTTP and MCP surfaces. Both must return
  `{ok: false, error}` rather than raising for user errors.
- `app/store.py` — SQLite. `update_job` whitelists columns on purpose; keep it that way.
- `docker/` — supervisord, entrypoint, kiosk `user.js`. Prefs that matter: ESR signature
  bypass, `marionette.enabled`, `dom.webdriver.enabled=false`, autoplay, mute, no telemetry.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests -q     # 96 tests, no browser or network needed
docker compose up -d --build            # build + run the real thing
docker compose logs -f app              # supervisord output for all five processes
```

Run the tests before every commit. A change to `solver.py` needs a `FakePage` scenario; a
change to `driver.py` needs a live run on a real assignment. Homework tests fake the model
and telerouter — do not add live Classroom calls to the suite.

## Conventions

- Plain Python 3.11+ (the image has 3.13), FastAPI, no ORM, no build step for the UI.
- Two-space indent in HTML/CSS/JS, four in Python; double quotes in Python.
- UI text is plain English, sentence case; numeric ids in `mono`.
- Jobs are the unit of truth for Edpuzzle; homework entries are the unit of truth for
  General. Every user-visible step must also be a store event, so the UI and the MCP show
  the same story.
- The General tab is agent-first and approval-gated: the agent records what it found
  (`discover_homework`), the user approves it into the queue, the next run does the queued
  work. `submit_homework` carries a `homework_id` so a submission fills its queue entry
  instead of duplicating it. Keep both the REST and MCP surfaces in step with
  `app/homework.py`.
- The UI palette is red (`--brand-a/b/c`); new components take those tokens, not a new hue.

## Domain notes that save time

- Assignment URL: `https://edpuzzle.com/assignments/<id>/watch`, optional
  `?attachmentId=<id>` for new-style assignments. `app/urls.py` is the only validator.
- The player is a YouTube embed (`youtubeeducation.com`), so `document.querySelector('video')`
  is empty in the top document: `Driver.play()` and `video_state()` walk the frames.
- Edpuzzle pauses at `question.time` (seconds, float). Several questions can share a
  timestamp — `bridge.js` prefers the card whose text matches, exactly like `edpuzzle_ai`.
- The question card uses CSS-module hashes; never add a class selector. Text and aria state
  only.
- `navigator.webdriver` must stay false (`dom.webdriver.enabled=false`), or Google's
  sign-in flow refuses the browser.
- Root inside the container: Firefox runs as root with `--profile /data/firefox/profile`;
  the entrypoint refreshes `user.js` and the XPI on every start.

## Verified-by-hand list (keep it true)

- Live: container boots, all five processes `RUNNING`, `:8080` answers.
- Live: Google/Edpuzzle sign-in survives a `docker compose restart`.
- Live: one real assignment runs to `succeeded` with a screenshot.
- Live: `/mcp/` with the token lists 5 tools; without it, 401.
