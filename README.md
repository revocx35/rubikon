# Rubikon

A docker-compose appliance for schoolwork. It runs a real Firefox signed in to Edpuzzle
and finishes an assignment link you give it — and it is the hand-in desk for every other
homework: an agent reads Google Classroom, solves the work, hands it in over MCP, and
Rubikon's model checks the submission until it reads like a human student's work before
you upload the finished file.

```
Edpuzzle:  you / agent ──► web UI or MCP ──► job queue ──► Firefox (persistent profile)
                                                             │ extension: detect + auto-submit
                                                             ▼ assignment finished

General:   agent ──► submit_homework ──► AI review ──► revise? ──► ready ──► you upload ──► finished
```

- **Real browser, real session.** One persistent Firefox profile in a volume; you sign in to
  Edpuzzle with Google once, and every run reuses that session.
- **Live view.** The UI embeds the container's screen (noVNC), so you can watch it run, or
  take over to sign in / handle a captcha.
- **General homework.** Classroom overview, submission review, revision loop, upload and a
  finished state — no browser involved.
- **MCP server.** Edpuzzle and homework tools over streamable HTTP with a bearer token.
- **Jobs are queued**, one at a time, because there is one browser. Homework is not queued.

> It submits graded work under your own account. Use it only where that is allowed.

---

## How an Edpuzzle run works

1. You paste a link: `https://edpuzzle.com/assignments/<id>/watch`.
2. The worker opens it in the kiosk Firefox, waits for the player.
3. The bundled [edpuzzle_ai](https://github.com/revocx35/edpuzzle_ai) detection code
   (vendored in `app/jsvendor/`) finds each question card and its options in the DOM.
4. The question list is also read from Edpuzzle's own API with your session, so questions
   that share a timestamp still resolve to the right card.
5. The configured model answers; the app clicks the option (or types a free-response
   answer), presses Submit once, reads the verdict, presses Continue, and moves on.
6. After the last question it presses Finish once and the job is done — with a screenshot.

If anything is unexpected it stops on that question and says why in the panel instead of
guessing. The guards are the same ones the extension uses: whole-label button matching
(never "Rewatch"), scoped to the question card, one submit per question, bounded actions.

## How general homework works

1. An agent reads Google Classroom through telerouter (`classroom_overview` proxies the
   due-work list), gets the PDF or finds the required book. Every task it finds is recorded
   with `discover_homework` (deduplicated) and appears under **Found by the agent**.
2. **You** press **Add to queue** on the tasks you want. Nothing is solved before that.
3. On its next run the agent calls `homework_queue`, solves the approved items, fills the
   task's PDF (the teacher's worksheet or the book pages) and hands in **that PDF** with
   `submit_homework` + `homework_id` + `pdf_base64`. Rubikon extracts the text and reviews
   it for human-likeness and completeness and stores every finding.
4. A failing review sets `revise`; the agent regenerates the PDF with the fixes and calls
   `revise_homework` with the new file. A passing review sets `ready` — the PDF stays.
5. You open the PDF from the card and press **Mark finished** once you have handed it in.
   Uploading your own replacement file is optional.
6. Disagree with something? **Request changes** takes a note in your own words; the entry
   goes back to the queue with that note and the next run fixes the PDF and re-reviews it.
7. **Upload draft** attaches the PDF to the assignment's Classroom "Your work" through
   telerouter. It is a draft only — you still press Turn in in Classroom.

The review is deliberately strict: machine-sounding prose, missed sub-questions, wrong
format, invented facts and missing working all count as problems. The minimum score and the
revision cap are in Settings.

## Android client

`revocx35/rubikon_android` is the native phone app: jobs with the live log and last frame, the General
approval/review/upload queue, and settings, with authentik sign-in. It is foldable-aware (list and detail side
by side when the phone is open, the break on the hinge when it is half folded) and ships on the self-hosted
F-Droid repo. The server needs nothing extra beyond the `rubikon-android` OAuth2 client.

## Requirements

- Docker + compose v2 on a Linux host with ~1.5 GB RAM free (Firefox + Xvfb).
- An API key for an OpenAI-compatible or Anthropic model — used both to answer and to review.
- An Edpuzzle account that can open the assignment (student session).
- Optional: telerouter with the Classroom feature, for the due-work overview.

## Install

```bash
git clone https://github.com/revocx35/rubikon.git
cd rubikon
cp .env.example .env          # optional: pin API_TOKEN
docker compose up -d --build
```

Open `http://<host>:8080`.

### First run

1. **Settings → Model**: pick the provider, paste the base URL, model and API key, save,
   then **Test connection**. Without a key every job fails with a clear message and every
   review is skipped.
2. **Settings → Homework review**: set the pass threshold and revision cap if the defaults
   (78, 6) do not suit you.
3. **Settings → Google Classroom**: paste telerouter's MCP URL and token to show the due list
   on the General tab and to use **Upload draft**. The URL must be reachable from the app
   container (the LAN address, not telerouter's loopback). Optional.
4. **Jobs → Open the Edpuzzle login**, then use the live view to sign in with Google.
   The container's profile keeps that session across restarts.
5. Paste an assignment link and press **Solve it** — or hand a homework in over MCP.

### Behind a reverse proxy

The app listens on `:8080` and serves the UI, the MCP endpoint and the noVNC websocket on
that one port. Put it behind HTTPS with forward auth for humans and a token for agents:

- gate `/` and `/api/*` with your SSO (authentik forward auth works out of the box);
- leave `/mcp` and `/agent/*` reachable without SSO — they require
  `Authorization: Bearer <token>` themselves. The token is shown in Settings.

## Paper homework (handwriting)

In **Settings → Handwriting**, select one or more TTF or OTF files and click **Add fonts**. You can keep
up to eight fonts (8 MB each) and remove them individually. Your existing font stays active. For subtle
variation, fill the same glyph sheet several times and build a separate font from each sample. Include
Turkish letters in each sample if you want those letters to vary too.

Rubikon picks a font for each character from the fonts that contain it. Even with one font, letters vary
slightly in size, tilt, slant, spacing, position and stroke weight. Each line follows a gently drifting
baseline. When fonts differ in boldness, the thinner ones are thickened to match the
boldest. These effects apply automatically to newly rendered pages. Use `paper: true` with answer
text only for blank sheets. For handwriting on a worksheet or assigned book pages, send the clean
original PDF as `worksheet_base64` to submit or revise, plus one placement per answer line.

```json
{"placements": [{"page": 1, "x": 50, "y": 125, "width": 160, "size": 14, "text": "Answer"}]}
```

Use PDF points from the visible top left. Page numbers start at 1 and y marks the baseline.
Lines that exceed their width are rejected. Adjust the placement or split the answer across lines.
Both handwriting modes require an uploaded font. A finished `pdf_base64` always takes precedence.

## Agent access (MCP)

The endpoint is `https://<host>/mcp/` using the streamable-HTTP transport.

```json
{
  "mcpServers": {
    "rubikon": {
      "type": "http",
      "url": "https://rubikon.example.com/mcp/",
      "headers": { "Authorization": "Bearer <token from Settings>" }
    }
  }
}
```

Tools:

| Tool | Arguments | Returns |
| --- | --- | --- |
| `solve_edpuzzle` | `url`, `label?` | `{ok, job_id, state}` |
| `job_status` | `job_id` | state, message, progress, recent events |
| `list_jobs` | `limit?` | recent Edpuzzle jobs, newest first |
| `cancel_job` | `job_id` | `{ok}` |
| `classroom_overview` | `days?`, `past_days?`, `include_done?` | Classroom's due pages through telerouter |
| `discover_homework` | `title`, `instructions?`, `subject?`, `course?`, `course_id?`, `coursework_id?`, `page_url?`, `due_at?` | found entry, `created` false when it already exists |
| `homework_queue` | `limit?` | approved work, oldest approval first |
| `submit_homework` | `pdf_base64`, `homework_id?`, `submission?` (answer notes), `sources?` | homework with state `ready` or `revise` |
| `homework_status` | `homework_id` | state, verdict, problems, events |
| `revise_homework` | `homework_id`, `pdf_base64`, `submission?` (notes), `sources?`, `note?` | homework after the new review |
| `review_homework` | `homework_id` | run another review pass |
| `list_homework` | `limit?` | recent homework, newest first |
| `request_revision` | `homework_id`, `note` | send the work back with the user's words |
| `upload_draft` | `homework_id` | attach the PDF to Classroom as a draft (never turns in) |
| `finish_homework` | `homework_id` | `{ok}` after the upload |
| `cancel_homework` | `homework_id` | `{ok}` |
| `app_status` | — | model configured, classroom configured, busy, queue depth |

REST fallback for agents without MCP (same Bearer token): `POST /agent/solve`,
`GET /agent/jobs/<id>`, `POST /agent/homework/discover`, `GET /agent/homework/queue`,
`POST /agent/homework`, `GET /agent/homework/<id>`, `POST /agent/homework/<id>/revise`,
`POST /agent/homework/<id>/review`, `POST /agent/homework/<id>/request-changes`,
`POST /agent/homework/<id>/finish`, `POST /agent/homework/<id>/cancel`,
`POST /agent/homework/<id>/upload-draft`.

## Logo

`app/static/logo.png` (with `favicon.ico` and `apple-touch-icon.png`) is the app mark; the
header and every page icon use it. Replace those three files to re-brand.

## Settings

| Setting | Meaning |
| --- | --- |
| Provider | `openai` (any `/chat/completions`) or `anthropic` (`/v1/messages`) |
| Base URL | API root, e.g. `https://api.openai.com/v1`, `https://openrouter.ai/api/v1`, `http://localhost:11434/v1` |
| Model | e.g. `gpt-4o-mini`, `claude-sonnet-4-5`, `google/gemini-2.5-flash` |
| API key | stored in `/data/app.db` inside the container |
| Max tokens | reply budget per Edpuzzle question |
| Give up after | per-job wall-clock limit, default 45 min |
| Minimum score to pass | homework review threshold (default 78) |
| Revision cap | warns the agent after this many revisions (default 6) |
| Review reply budget | tokens for one review reply (default 900) |
| telerouter URL / token | optional Classroom overview and draft upload |
| telerouter CA | fetched from `/ca.pem` on first use and pinned by SHA-256 (shown on the page) |

The keys never enter the page. Model calls happen in the app process (`app/llm.py`,
`app/review.py`).

## What it cannot do

- **No video frames.** Edpuzzle plays school videos through a cross-origin embed, so the
  video canvas is tainted and cannot be read. Answers come from the question text, the
  options and the video title.
- **No captcha solving.** If Google or Edpuzzle challenges the session, the job fails with
  "sign-in required" — open the live view and handle it yourself.
- **One browser job at a time.** The browser is shared; extra Edpuzzle jobs queue.
- **Submissions are PDFs.** A text-only hand-in is accepted as a fallback, but the artifact
  you download and hand in is the filled PDF (max 20 MB, 40 pages).
- **The review is a model, not a teacher.** It catches obvious AI style and missing parts; it
  cannot know the class's marking scheme.
- **Nothing is handed in to Classroom by Rubikon.** The agent hands it in; Rubikon keeps the
  record, the review and your uploaded copy.
- **Not stealthy.** Edpuzzle can see the account, the watch time and the answer timings.

## Troubleshooting

| Symptom | Meaning |
| --- | --- |
| `sign-in required` | the profile lost the Google session — live view → sign in |
| `Model call failed: … 401` | wrong key in Settings |
| `The option never registered as selected` | Edpuzzle changed its card markup — update the vendored jsvendor files |
| job stuck in `running` | container restarted; jobs are marked failed on boot, re-run it |
| live view is black | `x11vnc`/`websockify` failed to start — check `docker compose logs` |
| General tab: "telerouter is not configured" | add the URL and token in Settings |
| review says "No model configured" | the submission is kept; configure a model, then **Review again** |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests -q      # 62 tests, no browser and no network
docker compose up -d --build             # the real thing
```

The solver is driven against a `FakePage` in `tests/test_core.py`, which implements the same
contract as the Marionette driver. Homework tests fake the model and the telerouter HTTP
calls, so nothing touches your Classroom account.

## Layout

```
app/
  main.py        ASGI assembly, agent auth middleware, mounts
  api.py         HTTP API + the three pages
  mcp_server.py  MCP tools (Edpuzzle + homework)
  runner.py      job queue + the single browser worker
  solver.py      per-question state machine (the heart)
  driver.py      Marionette: navigate, inject the bridge, poll, screenshot
  quiz.py        question list from Edpuzzle's same-origin API (page fetch)
  answers.py     JSON parsing, option matching, prompt
  llm.py         OpenAI-compatible + Anthropic transport
  homework.py    general homework state machine
  review.py      human-likeness review prompt and verdict parsing
  pdf.py         PDF validation, page cap, text extraction, storage
  classroom.py   read-only telerouter bridge (due-work overview)
  store.py       SQLite: jobs, homework, events, config
  vnc.py         noVNC viewer + websocket proxy
  jsvendor/      shared.js, scrape.js (from edpuzzle_ai) + bridge.js
  static/        UI (Jobs, General, Settings)
docker/          supervisord, entrypoint, kiosk user.js
ext/             the bundled extension build (see ext/README.md)
tests/           pytest, no browser and no network
```

## License

MIT.
