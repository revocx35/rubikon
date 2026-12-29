# Architecture

## Goal

Rubikon has two shapes of work behind one UI and one MCP endpoint.

1. **Edpuzzle.** Take an assignment link and finish it inside a real Firefox that is signed
   in as the user: answer every question with a model, press Submit/Continue/Finish, report
   progress to the web UI and to an MCP agent.
2. **General homework.** Be the hand-in desk for everything else: an agent reads Google
   Classroom, solves the work and submits it; Rubikon's model reviews the submission for
   human-likeness and completeness; the agent revises until the review passes; the user
   uploads the finished file; the entry is marked finished.

## Hard rules

1. **One browser, one job.** The Firefox instance is shared state; the worker runs jobs
   strictly in order and the API refuses live navigation while a job owns the browser.
   Homework never touches the browser, so it is not queued.
2. **The model key stays in the app.** It lives in `/data/app.db`, is used only by
   `app/llm.py` and `app/review.py`, and is never injected into the page, logged or returned
   unmasked. The same holds for the telerouter token.
3. **Agent endpoints are token-gated.** `/mcp` and `/agent/*` require a bearer token even
   when the site sits behind SSO, because agents cannot complete an SSO flow.
4. **Never guess a button.** Every synthetic click is classified by whole-label match
   (Submit / Check / Continue / Next question / Try again / Finish) and scoped to the
   question card. "Rewatch", nav links and anything else is unreachable.
5. **Bounded actions.** One Submit per question, at most `retries_per_question` retries,
   a per-question action cap, a per-job deadline, and a stop-with-a-reason path.
6. **A submission is not finished until the file is uploaded.** `ready` means "the review
   passed, the submission stays"; `finished` needs a stored file. Nothing marks itself
   handed in.

## Processes (one container)

| Process | Role |
| --- | --- |
| `Xvfb :99` | virtual display, 1600×1000 |
| `x11vnc` | VNC server on 127.0.0.1:5900 |
| `websockify` | noVNC websocket on 127.0.0.1:6080 (proxied by the app) |
| `firefox-esr` | the kiosk browser, persistent profile at `/data/firefox/profile` |
| `uvicorn app.main:app` | UI, API, MCP, noVNC proxy |

Supervisor keeps all five alive; `docker compose logs` shows them line by line.

## Data flow

```
Edpuzzle
UI / MCP ──POST /api/jobs | solve_edpuzzle──► Store (SQLite, state=queued)
                                              │
                                    Runner thread (FIFO)
                                              ▼
                                    Driver (Marionette, 127.0.0.1:2828)
                                              │  navigate + inject bridge
                                              ▼
                          Edpuzzle page: jsvendor (shared.js, scrape.js, bridge.js)
                                              │  __EA__.poll() / click() / play()
                                              ▼
                                    Solver state machine ──► LLM (app/llm.py)
                                              │
                                   Store: events + progress + screenshot
```

```
General
Agent ──classroom_overview──► telerouter MCP ──► Google Classroom (read-only pages)
Agent ──discover_homework──► discovered list ──(user: Add to queue)──► queued
Agent next run ──homework_queue──► queued items ──submit_homework(homework_id)──► review
                                              │
                                     Review (app/review.py) ──► LLM
                                              │
                           pass ──► ready ──► user upload (/data/uploads) ──► finished
                           fail ──► revise ──► back to the agent
```

## Why these choices

**Firefox ESR, not release Firefox.** The bundled extension is unsigned. Release Firefox
enforces signatures unconditionally; ESR honours `xpinstall.signatures.required=false`, and
the XPI is dropped straight into `<profile>/extensions/`, so no policy file, no AMO account
and no user gesture is involved.

**Marionette, not WebDriver via Selenium.** Selenium would need a driver process, a session
per job and a separate profile (losing the login). Marionette is built into Firefox, speaks
JSON over a local socket, and — with `dom.webdriver.enabled=false` — does not stamp
`navigator.webdriver`, which Google's sign-in flow otherwise notices.

**Reuse `edpuzzle_ai`'s detection code, not its extension runtime.** `jsvendor/shared.js`
and `scrape.js` are vendored byte-for-byte from
[edpuzzle_ai](https://github.com/revocx35/edpuzzle_ai) v1.1.0 (hashed in `ext/README.md`).
They own every DOM heuristic: card detection by type label, `detectForText`, option
matching, action classification, selection state. `bridge.js` is the only new page code and
is a thin JSON-serialisable surface over those functions. The extension in `ext/` is still
installed: it is what presses Submit/Continue/Finish inside the page when the app is not
driving, and it is the fallback if the bridge cannot inject.

**Question list from the API, not just the DOM.** Edpuzzle's current card uses CSS-module
hash class names and several questions can share one timestamp. `quiz.py` fetches
`/api/v3/assignments/<id>` (or the `/learning/assignments/...` variant) and
`/api/v3/media/<contentId>` with the page's own cookies, then `bridge.js` uses the canonical
text to locate the visible card via `detectForText`. Without the API the app still works
from `scrape.detect()` alone.

**No video frames.** The player is a cross-origin YouTube embed; the canvas is tainted, so
frames cannot be captured and `tabs.captureVisibleTab` does not exist outside an extension.
The prompt therefore carries the question, the options and the video title. This is a
deliberate trade: a frame pipeline would need a screenshot channel from VNC into the model.

**General homework is a filled PDF, not a browser run.** Classroom hands out PDFs and textbook
pages; an agent reads those and draws answers onto the same document. Rubikon's value is the
*approval queue*, the *review gate*, the PDF record and the upload-ready artifact, so the state
machine lives on the server and the browser stays free for Edpuzzle.

**The PDF is inspected, not trusted.** `app/pdf.py` checks the magic bytes, page count (40) and
size (20 MB), extracts the text layer for the review and stores the file under a generated name.
A scanned page has no text layer; the agent's answer notes then stand in for it, which is why
`submit_homework` still carries `submission` as notes.

**The review is a separate prompt and a separate budget.** `review_max_tokens` keeps the
checker from rambling, `review_min_score` sets the bar, and `max_revisions` (default 6)
stops an agent from looping forever. A listed blocking problem always outranks a lenient
"pass" headline, and a clean review under the threshold still revises.

**Upload and finish are two steps.** Upload stores the file and sets `uploaded`; only
`finish` sets `finished` and stamps `finished_at`. That way an upload can be replaced before
the entry is closed out.

## Job state machine

```
queued ─► starting ─► running ─┬─► succeeded
                               ├─► failed      (message says why)
                               └─► cancelled
```

Per question (`app/solver.py`):

```
answer  ── click option / type text ──►  submit  ── click Submit once ──►  wait
   ▲                                        │                               │
   │                                        └──── Submit still disabled ────►│
   └──── Try again (retries left) ◄──────────────── feedback incorrect ──────┤
                                                                            ▼
                                                        advance ── click Continue
```

Then `current` clears, the next question becomes visible when the video resumes, and after
the last one `finishIfReady` presses Finish exactly once.

## Homework state machine

```
discovered ──(user: Add to queue)──► queued ──(submit_homework)──► submitted
     ▲                                  │                              │
     └──────────(dequeue)───────────────┘                              ▼
                                                                  reviewing
                                                                    │      │
                                                        pass ◄──────┘      └──────► revise
                                                          │                          │
                                                          ▼                          │
                                                        ready ──(upload)──► uploaded │
                                                          ▲                          │
                                                          └──────(revise_homework)────┘
any submitted/ready ──(user: request changes)──► revision_requested ──(next run: revise)──► reviewing
any non-terminal ──(cancel)──► cancelled        uploaded ──(finish)──► finished
cancelled ──(reopen, user)──► discovered        (the entry is unchanged, it only leaves the terminal state)
submitted…uploaded ──(classroom watch: turned in)──► finished   (any work that exists; Classroom says it is in)
```

- `revision_requested` is the user's own read-back: `request_revision` stores his `user_note`
  and puts the entry back on the agent queue ahead of new work. The review prompt carries the
  note, and it clears once the revision has been reviewed.
- **Draft upload** (`upload_draft`) is the only Classroom write: it prepares a one-time upload
  with telerouter, POSTs the PDF (25 MB cap) and attaches it as a DRAFT — never a turn-in. It
  needs the entry's `course_id`/`coursework_id` and a configured telerouter. The upload URL
  from telerouter's command is loopback, so it is rebuilt from the configured host. A tool
  reply with `isError` raises, and `draft_at` is only set when telerouter answers
  `state == "draft"`; anything else is a visible failure, never a false success. The bearer
  token is sent over TLS verified against telerouter's `/ca.pem`, fetched once and pinned by
  SHA-256 (a changed fingerprint stops the call until it is re-pinned).

- `discovered` is what the agent found; nothing is solved until the user approves it into
  the queue (capacity `QUEUE_CAP`, 25).
- `homework_queue` returns `queued` items oldest approval first, and `submit_homework` with
  a `homework_id` fills that entry instead of creating a duplicate.
- `submitted` also appears when no model is configured: the work is stored and the review
  is skipped with a warning, so nothing is lost. A submission is a PDF (`submission_file`);
  text-only is the fallback.
- A provider error leaves the entry in `submitted` (or back in `revise`/`ready`) with an
  error event.
- Upload is accepted only in `ready`/`uploaded`; finish needs a PDF (`submission_file` or a
  replacement `finished_file`).
- Every transition writes a row in `homework_events`, which the UI and MCP both read.

## Paper (handwriting)

A homework a teacher expects on real paper is submitted with `paper: true` (agent only: `submit_homework` /
`revise_homework`). `app/handwriting.py` then draws the answer text with the owner's own font in dark pen/graphite
ink (with paper-tooth stroke roughness) over full-color generated paper and simulates a phone scanner capture
("Magic Color" style). The renderer adds uneven warm/cool ambient lighting, patchy corner shadow clouds, subtle
fold/bend shading and tiny paper specks, a continuous non-planar `MESH` warp (page bow/curl, 2D paper waviness,
residual camera perspective, and curved auto-crop desk edge shadows), phone-scanner tone enhancement, subtle lens
chromatic aberration, optical softness/sharpening, and seeded CMOS luma/chroma noise. If `scan-bg.jpg` exists
beside the database (`/data/scan-bg.jpg`), `_desk_backdrop` uses a seeded crop/flip of that desk photo behind the
sheet's drop shadow (falling back to a muted desk tone when absent); no personal photos or fonts are stored in the
repo. It stores the result as the submission PDF, so the review, the Classroom draft and the hand-in all work
unchanged. There is no font in the repo. Settings accepts repeated `file` fields (up to eight TTF/OTF fonts, 8 MB
each). The original font remains active alongside content-addressed files in its `.variants` directory. DELETE with
`font_id` removes one entry; omitting it clears the set. An empty set raises `no_font`.

For multiple fonts, fontTools reads Unicode coverage. The homework id seeds per-character choices in stable
font order. Even with one font, layout picks each glyph’s width and spacing before wrapping. Drawing uses
those same advances, varies stroke weight with a light mask filter, and combines height, width, slant,
rotation and vertical jitter in one affine pass about the baseline. Each line interpolates between seeded
heights (±4 px) across word boundaries. The same text, id and font set reproduce the same letter choices
and geometry. Rendering individual characters does not preserve whole-word ligatures.

Before mixing, every face is normalised (`_normalise`): it is reloaded at the size that gives an x-height of
`X_HEIGHT` (0.4 × `FONT_PX`, Caveat's own), and its median x-letter ink bottom becomes a per-glyph `dy` so the
letters sit on the baseline. Uploaded handwriting fonts are often small and drawn high in the em box (the owner's
'My Handwriting' sat ~0.3 em up at half Caveat's size), which made mixed letters jump. Scale is clamped to 0.5–2.5×.

Pen width is matched too. `_pen_width` measures each scaled face (2 × ink area / outline length, median over the
x-height letters, at 4× size) and `_fonts` gives every lighter face a per-glyph `stroke` that brings it up to the
boldest one, capped at `MAX_STROKE` per side. Strokes are only ever thickened, since thinning can break them. The
boldest face, or a single font on its own, is drawn unchanged.

Worksheets keep their original pages. With `worksheet_base64` and `placements`, `write_on_pdf` draws each answer
line as a transparent 1-bit ink stencil over the clean PDF (points from the visible top left, y at the baseline),
then runs `scan_pdf` (via `pdftoppm` when available) to finish every page with the same full-color phone scan on
the desk backdrop. Both `submit_homework` and `revise_homework` (REST and MCP) accept `book_spine` (`""`,
`"left"`, `"right"`, or `"both"`) so book pages keep the binding edge free of the desk backdrop and add 3D
open-book curvature (spine foreshortening, top/bottom arch toward the binding, deep-to-wide gutter shadow with arch
highlight, and a deeper book-stack shadow on the desk). Lines that do not fit are refused before anything is stored. Once an entry holds a
submitted PDF, a blank-sheet `paper` revision is refused (`worksheet_required`). A finished `pdf_base64` still wins.

## Security model

- SSO (authentik forward auth) in front of the UI and API; `/mcp` and `/agent/*` bypass SSO
  but require `Authorization: Bearer <token>` — generated on first boot, shown in Settings,
  rotatable by clearing the row or setting `API_TOKEN`.
- The Google session lives only in the container volume. Anyone who reaches the UI or the
  live view controls that session — keep both behind SSO and HTTPS.
- The app never stores Edpuzzle or Classroom credentials; it reuses the browser cookies and
  a telerouter bearer token.
- Uploads are capped at 25 MB, extension-allowlisted (PDF, image, text, Office), stored
  under a generated name and served back by id — never by a client-supplied path.
- No telemetry, no outbound calls except the configured model endpoint, telerouter (when
  configured) and Edpuzzle itself.

## Failure modes

| Failure | Behaviour |
| --- | --- |
| Profile lost the Google session | job fails with `sign-in required`; live view lets you fix it |
| Extension missing from the profile | the app still drives the page through the bridge |
| API question list unavailable | degrades to DOM detection, logs a warning |
| Model 401/429/timeout | Edpuzzle job fails with the provider's message; homework keeps the submission with an error event |
| Submit never enables | bounded wait, then stop with a reason on that question |
| Finish pressed but still on screen | fails after 8 s and asks for a manual submit |
| Container restart mid-job | todos marked failed at boot (`requeue_running`) |
| Two links at once | queued; the worker takes them in order |
| telerouter unreachable | the Classroom panel says so; the rest of General works |
| telerouter token rejected | 401 surfaced in the panel, never echoed into the page |
| Review loops past the cap | warning event; the entry stays `revise` until finished/cancelled |

## Tests

- `tests/test_core.py` — URL validation, model JSON coercion and option matching, store
  lifecycle, and the solver against a scripted `FakePage`.
- `tests/test_api.py` — pages render, bad links rejected, settings masking, agent 401s, MCP
  mount.
- `tests/test_general.py` — review parsing, the full homework state machine, upload/finish
  ordering, API round trip, and the telerouter bridge against a fake HTTP transport.
- `tests/conftest.py` — one temp DB/token and one app client for the whole run.
- No browser and no network: `Driver` and `FakePage` share one small contract (`navigate`,
  `poll`, `call`, `play`, `video_state`, `login_wall`), and both the model and telerouter
  are faked.
