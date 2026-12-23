"""General homework: review parsing, the state machine, uploads/API, Classroom bridge.

Passive only — the model and telerouter are faked, nothing leaves the process.
"""
from __future__ import annotations

import json
import json as _json
import os
import sys
import tempfile
from io import BytesIO

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import classroom  # noqa: E402
from app import handwriting  # noqa: E402
from app import homework as homework_mod  # noqa: E402
from app import llm as llm_mod  # noqa: E402
from app import review  # noqa: E402
from app.store import Store  # noqa: E402

REAL_VERIFY = classroom._verify


@pytest.fixture(autouse=True)
def no_live_ca(monkeypatch):
    """Classroom tests never fetch telerouter's CA; the CA tests put the real one back."""
    monkeypatch.setattr(classroom, "_verify", lambda cfg: True)


def make_pdf(pages: int = 1) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(300, 300)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


class FakeLLM:
    def __init__(self, replies=None):
        self.replies = list(replies or [])
        self.calls = 0

    def configured(self):
        return True

    def complete(self, system, user):
        self.calls += 1
        assert "THE STUDENT'S ANSWERS" in user
        return self.replies.pop(0) if self.replies else json.dumps(
            {"verdict": "pass", "score": 92, "problems": [], "notes": "Fine."})


def reply(verdict="pass", score=90, problems=None, notes=""):
    return json.dumps({"verdict": verdict, "score": score,
                       "problems": problems or [], "notes": notes})


@pytest.fixture()
def store(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="rubikon-hw-")
    monkeypatch.setattr(homework_mod, "UPLOAD_DIR", os.path.join(tmp, "uploads"))
    return Store(os.path.join(tmp, "app.db"))


@pytest.fixture()
def fake_llm(monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: llm)
    return llm


# --------------------------------------------------------------- review parse
def test_parse_clean_pass_and_threshold():
    parsed = review.parse_review(reply(score=91))
    assert parsed["verdict"] == "pass"
    assert parsed["problems"] == []
    assert review.decide(parsed, 78) == "pass"


def test_a_listed_problem_outranks_a_pass_headline():
    parsed = review.parse_review(reply(verdict="pass", score=95, problems=[
        {"where": "Q2", "issue": "No working shown", "fix": "Show the steps"}]))
    assert parsed["verdict"] == "revise"
    assert parsed["problems"][0]["fix"] == "Show the steps"
    assert review.decide(parsed, 78) == "revise"


def test_low_score_without_problems_still_revises():
    parsed = review.parse_review(reply(score=40))
    assert review.decide(parsed, 78) == "revise"


def test_parse_handles_fenced_and_malformed_replies():
    fenced = "```json\n" + reply(verdict="revise", score=60, problems=["Too polished"]) + "\n```"
    parsed = review.parse_review(fenced)
    assert parsed["verdict"] == "revise"
    assert parsed["problems"][0]["issue"] == "Too polished"

    parsed = review.parse_review("not json at all")
    assert parsed["verdict"] == "pass"
    assert parsed["score"] is None


# ------------------------------------------------------------- state machine
def test_submission_goes_back_for_a_revision_then_passes(store, fake_llm, monkeypatch):
    fake_llm.replies = [
        reply(verdict="revise", score=64, problems=["Reads like AI"]),
        reply(score=93),
    ]
    hw = homework_mod.submit(store, title="Essay", submission="First draft", instructions="Write 300 words.")
    assert hw["state"] == "revise"
    assert hw["verdict"] == "revise"
    assert json.loads(hw["review"])["problems"][0]["issue"] == "Reads like AI"

    hw = homework_mod.revise(store, hw["id"], "Second draft, more human.", note="simplified")
    assert hw["state"] == "ready"
    assert hw["verdict"] == "pass"
    assert hw["revision"] == 1
    events = " | ".join(e["message"] for e in store.homework_events(hw["id"]))
    assert "Revision 1" in events and "Review passed" in events


def test_upload_and_finish_are_ordered(store, fake_llm):
    hw = homework_mod.submit(store, title="Worksheet", submission="Answers")
    assert hw["state"] == "ready"
    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.mark_finished(store, hw["id"])

    hw = homework_mod.attach_finished(store, hw["id"], "hw-x-sheet.pdf")
    assert hw["state"] == "uploaded"
    hw = homework_mod.mark_finished(store, hw["id"])
    assert hw["state"] == "finished"
    assert hw["finished_at"]

    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.revise(store, hw["id"], "late change")


def test_upload_before_a_passing_review_is_refused(store, fake_llm):
    fake_llm.replies = [reply(verdict="revise", score=50, problems=["Incomplete"])]
    hw = homework_mod.submit(store, title="Lab", submission="partial")
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.attach_finished(store, hw["id"], "x.pdf")
    assert exc.value.code == "bad_state"


def test_missing_model_keeps_the_submission(store, monkeypatch):
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: llm_mod.LLM("", "", "", "openai"))
    hw = homework_mod.submit(store, title="Poem", submission="Roses")
    assert hw["state"] == "submitted"
    events = " | ".join(e["message"] for e in store.homework_events(hw["id"]))
    assert "No model configured" in events


def test_submit_requires_title_and_text(store, fake_llm):
    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.submit(store, title="", submission="x")
    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.submit(store, title="T", submission="   ")


# ------------------------------------------------------- discover and queue
def test_discover_dedupes_and_waits_for_approval(store):
    first, created = homework_mod.discover(
        store, title="Worksheet 4", course="Physics", course_id="c1", coursework_id="w4")
    assert created is True
    assert first["state"] == "discovered"

    again, created = homework_mod.discover(
        store, title="Worksheet 4 (retitled)", course="Physics", course_id="c1",
        coursework_id="w4")
    assert created is False
    assert again["id"] == first["id"]


def test_add_to_queue_then_dequeue(store):
    hw, _ = homework_mod.discover(store, title="Essay", course="History")
    queued = homework_mod.enqueue(store, hw["id"])
    assert queued["state"] == "queued"
    assert [h["id"] for h in homework_mod.queue(store)] == [hw["id"]]

    again = homework_mod.enqueue(store, hw["id"])
    assert again["state"] == "queued"

    back = homework_mod.dequeue(store, hw["id"])
    assert back["state"] == "discovered"
    assert homework_mod.queue(store) == []

    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.dequeue(store, hw["id"])


def _sample_font() -> bytes:
    """Any TTF on the box: the image has DejaVu, the dev host Liberation."""
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf"):
        if os.path.exists(path):
            with open(path, "rb") as fh:
                return fh.read()
    pytest.skip("no TTF on this host")


def test_discovery_collapses_the_same_work_from_a_second_account(store):
    first, created = homework_mod.discover(
        store, title="Weekend homework", course="History", course_id="c1",
        coursework_id="777", due_at="2026-12-13T23:59:00+03:00")
    assert created

    again, created = homework_mod.discover(
        store, title="Weekend homework", course="History", course_id="c2",
        coursework_id="888", due_at="2026-12-13")
    assert not created and again["id"] == first["id"]

    # A later week with the same title is separate work.
    later, created = homework_mod.discover(
        store, title="Weekend homework", course="History", course_id="c2",
        coursework_id="889", due_at="2026-12-20")
    assert created and later["id"] != first["id"]


def test_paper_submission_is_rendered_as_handwriting(store, fake_llm):
    handwriting.save_font(_sample_font(), store.config())
    hw, _ = homework_mod.discover(store, title="Handwritten essay", course="History")

    out = homework_mod.submit(store, homework_id=hw["id"], paper=True,
                              submission="The treaty of Kadesh\nwas signed in 1259 BC.")
    assert out["state"] in ("ready", "revise")
    assert int(out["paper"]) == 1
    assert out["submission_pages"] >= 1
    path = os.path.join(homework_mod.UPLOAD_DIR, out["submission_file"])
    assert os.path.getsize(path) > 2000
    assert open(path, "rb").read(5) == b"%PDF-"
    assert any("Rendered on paper" in e["message"] for e in store.homework_events(hw["id"]))


def test_paper_submission_without_a_font_is_refused(store, fake_llm):
    handwriting.remove_font(store.config())
    hw, _ = homework_mod.discover(store, title="No font yet")
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.submit(store, homework_id=hw["id"], paper=True, submission="text")
    assert exc.value.code == "no_font"
    # Put it back for the tests that follow.
    handwriting.save_font(_sample_font(), store.config())


def test_classroom_turn_in_finishes_the_entry(store):
    hw, _ = homework_mod.discover(store, title="Stoichiometry", course_id="826401434828",
                                  coursework_id="901888253155")
    homework_mod.enqueue(store, hw["id"])
    homework_mod.submit(store, homework_id=hw["id"], submission="1) n = m/M")
    homework_mod.upload_finished(store, hw["id"], "essay.pdf", b"%PDF-1.4 test") if hasattr(homework_mod, "upload_finished") else None
    store.update_homework(hw["id"], state="ready", submission_file="x.pdf")

    done = homework_mod.mark_turned_in(store, hw["id"])
    assert done["state"] == "finished"
    assert done["finished_at"]
    assert "turned in" in store.homework_events(hw["id"])[-1]["message"]

    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.mark_turned_in(store, hw["id"])


def test_turn_in_also_closes_a_plain_submission_without_a_draft(store):
    hw, _ = homework_mod.discover(store, title="Book report", course_id="1", coursework_id="2")
    store.update_homework(hw["id"], state="submitted", submission="text body")

    done = homework_mod.mark_turned_in(store, hw["id"])
    assert done["state"] == "finished"


def test_turn_in_leaves_found_and_queued_work_alone(store):
    hw, _ = homework_mod.discover(store, title="Not started", course_id="1", coursework_id="3")
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.mark_turned_in(store, hw["id"])
    assert exc.value.code == "bad_state"


def test_classroom_ids_match_in_their_url_form():
    classroom_mod = __import__("app.classroom", fromlist=["course_id_in"])
    assert classroom_mod.course_id_in("ODI2NDAxNDM0ODI4") == "826401434828"
    assert classroom_mod.course_id_in("826401434828") == "826401434828"
    assert classroom_mod.course_id_in("") == ""
    assert classroom_mod.course_id_in("not-an-id") == "not-an-id"


def test_cancelled_entry_can_go_back_to_found(store):
    hw, _ = homework_mod.discover(store, title="Trig exercises", course="Maths")
    cancelled = homework_mod.cancel(store, hw["id"])
    assert cancelled["state"] == "cancelled"

    back = homework_mod.reopen(store, hw["id"])
    assert back["state"] == "discovered"
    assert back["title"] == "Trig exercises"
    assert "found list" in store.homework_events(hw["id"])[-1]["message"]

    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.reopen(store, hw["id"])
    assert exc.value.code == "bad_state"


def test_queue_cap(store, monkeypatch):
    monkeypatch.setattr(homework_mod, "QUEUE_CAP", 2)
    ids = []
    for n in range(3):
        hw, _ = homework_mod.discover(store, title=f"Task {n}")
        ids.append(hw["id"])
    homework_mod.enqueue(store, ids[0])
    homework_mod.enqueue(store, ids[1])
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.enqueue(store, ids[2])
    assert exc.value.code == "queue_full"


def test_submit_fills_a_queued_entry_instead_of_duplicating(store, fake_llm):
    hw, _ = homework_mod.discover(
        store, title="Questions 1-5", course="Physics", instructions="Show working.",
        coursework_id="cw9")
    homework_mod.enqueue(store, hw["id"])

    filled = homework_mod.submit(store, homework_id=hw["id"], submission="1) W = F·d …")
    assert filled["state"] == "ready"
    assert filled["title"] == "Questions 1-5"
    assert filled["instructions"] == "Show working."
    assert len(store.homeworks(limit=50)) == 1
    events = " | ".join(e["message"] for e in store.homework_events(hw["id"]))
    assert "Added to the queue" in events and "filled in by the agent" in events


# ------------------------------------------------------------------- PDFs
def test_pdf_submission_is_stored_and_finishes_without_an_upload(store, fake_llm):
    hw = homework_mod.submit(store, title="Worksheet 4", submission="1) Answers go here.",
                             pdf_bytes=make_pdf(2))
    assert hw["state"] == "ready"
    assert hw["submission_file"] and hw["submission_pages"] == 2
    view = homework_mod.view(store, hw)
    assert view["has_pdf"] is True
    assert view["submission_url"].endswith("/submission.pdf")
    assert os.path.exists(os.path.join(homework_mod.UPLOAD_DIR, hw["submission_file"]))

    hw = homework_mod.mark_finished(store, hw["id"])
    assert hw["state"] == "finished"


def test_pdf_revision_replaces_the_file(store, fake_llm):
    fake_llm.replies = [reply(verdict="revise", score=55, problems=["Q2 missing"])]
    hw = homework_mod.submit(store, title="Lab", pdf_bytes=make_pdf(1))
    assert hw["state"] == "revise"
    hw = homework_mod.revise(store, hw["id"], pdf_bytes=make_pdf(2), note="added Q2")
    assert hw["state"] == "ready"
    assert hw["submission_pages"] == 2
    assert hw["revision"] == 1


def test_non_pdf_bytes_are_rejected(store, fake_llm):
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.submit(store, title="Bad", pdf_bytes=b"not a pdf")
    assert exc.value.code == "bad_pdf"
    assert store.homeworks(limit=5) == []


def test_pdf_page_cap(store, fake_llm, monkeypatch):
    from app import pdf as pdf_mod

    monkeypatch.setattr(pdf_mod, "MAX_PAGES", 2)
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.submit(store, title="Long", pdf_bytes=make_pdf(3))
    assert exc.value.code == "pdf_too_large"


# --------------------------------------------------------- user change requests
def test_request_changes_sends_it_back_to_the_agent(store, fake_llm):
    hw = homework_mod.submit(store, title="Essay", pdf_bytes=make_pdf(1))
    assert hw["state"] == "ready"

    hw = homework_mod.request_revision(store, hw["id"], "Shorten Q2 and show the working.")
    assert hw["state"] == "revision_requested"
    assert hw["user_note"] == "Shorten Q2 and show the working."
    assert hw["id"] in [h["id"] for h in homework_mod.queue(store)]

    # The next run revises; the note goes into the review prompt and clears after.
    seen = {}

    def complete(system, user):
        seen["prompt"] = user
        return reply(score=95)

    fake_llm.complete = complete
    hw = homework_mod.revise(store, hw["id"], pdf_bytes=make_pdf(1), note="shortened Q2")
    assert hw["state"] == "ready"
    assert hw["user_note"] == ""
    assert "Shorten Q2" in seen["prompt"]


def test_request_changes_needs_a_note_and_a_reviewable_state(store, fake_llm):
    hw, _ = homework_mod.discover(store, title="Not solved")
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.request_revision(store, hw["id"], "do it")
    assert exc.value.code == "bad_state"

    hw = homework_mod.submit(store, title="Essay", pdf_bytes=make_pdf(1))
    with pytest.raises(homework_mod.HomeworkError):
        homework_mod.request_revision(store, hw["id"], "   ")


# ------------------------------------------------------------------- HTTP API
def test_agent_homework_round_trip(client, monkeypatch):
    # The app store is already built by the test run; use its real DB and a fake model.
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: FakeLLM())
    headers = {"Authorization": "Bearer test-token"}
    res = client.post("/agent/homework", headers=headers, json={
        "title": "Physics questions", "submission": "1) W = F d ...",
        "course": "Physics", "instructions": "Answer all five.",
        "sources": ["MEB book p. 42"],
    })
    assert res.status_code == 200, res.text
    hw = res.json()["homework"]
    assert hw["state"] == "ready"
    assert hw["sources"] == ["MEB book p. 42"]
    hid = hw["homework_id"]

    res = client.post(f"/api/homework/{hid}/upload",
                      files={"file": ("answers.pdf", b"%PDF-1.4", "application/pdf")})
    assert res.status_code == 200, res.text
    assert res.json()["homework"]["state"] == "uploaded"

    res = client.post(f"/agent/homework/{hid}/finish", headers=headers)
    assert res.status_code == 200
    assert res.json()["homework"]["state"] == "finished"

    res = client.get(f"/api/homework/{hid}/finished")
    assert res.status_code == 200
    assert res.content == b"%PDF-1.4"

    assert client.get(f"/agent/homework/{hid}", headers=headers).status_code == 200
    assert any(h["homework_id"] == hid for h in
               client.get("/api/homework").json()["homework"])


def test_agent_discover_and_queue_round_trip(client, monkeypatch):
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: FakeLLM())
    headers = {"Authorization": "Bearer test-token"}

    res = client.post("/agent/homework/discover", headers=headers, json={
        "title": "Reading response", "course": "English", "coursework_id": "eng-7",
        "due_at": "9 Ara 22:00"})
    assert res.status_code == 200, res.text
    hw = res.json()["homework"]
    assert hw["state"] == "discovered" and res.json()["created"] is True

    dup = client.post("/agent/homework/discover", headers=headers, json={
        "title": "Reading response", "course": "English", "coursework_id": "eng-7"}).json()
    assert dup["created"] is False and dup["homework"]["homework_id"] == hw["homework_id"]

    assert client.post(f"/api/homework/{hw['homework_id']}/queue").json()["homework"]["state"] == "queued"
    queue = client.get("/agent/homework/queue", headers=headers).json()["homework"]
    assert hw["homework_id"] in [h["homework_id"] for h in queue]

    res = client.post("/agent/homework", headers=headers, json={
        "homework_id": hw["homework_id"], "submission": "The chapter argues …"})
    assert res.status_code == 200, res.text
    assert res.json()["homework"]["state"] == "ready"
    assert res.json()["homework"]["title"] == "Reading response"


def test_agent_pdf_submission_round_trip(client, monkeypatch):
    import base64

    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: FakeLLM())
    headers = {"Authorization": "Bearer test-token"}
    res = client.post("/agent/homework", headers=headers, json={
        "title": "PDF worksheet", "submission": "Answers 1-3",
        "pdf_base64": base64.b64encode(make_pdf(1)).decode(),
    })
    assert res.status_code == 200, res.text
    hw = res.json()["homework"]
    assert hw["state"] == "ready" and hw["has_pdf"] is True
    pdf = client.get(hw["submission_url"])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert client.post(f"/agent/homework/{hw['homework_id']}/finish", headers=headers).status_code == 200


def test_agent_request_changes_endpoint(client, monkeypatch):
    import base64

    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: FakeLLM())
    headers = {"Authorization": "Bearer test-token"}
    hw = client.post("/agent/homework", headers=headers, json={
        "title": "Change me", "pdf_base64": base64.b64encode(make_pdf(1)).decode(),
    }).json()["homework"]
    res = client.post(f"/api/homework/{hw['homework_id']}/request-changes", json={"note": "redo Q1"})
    assert res.status_code == 200
    assert res.json()["homework"]["state"] == "revision_requested"
    queue = client.get("/agent/homework/queue", headers=headers).json()["homework"]
    assert hw["homework_id"] in [h["homework_id"] for h in queue]
    assert client.post(f"/api/homework/{hw['homework_id']}/request-changes",
                       json={"note": ""}).status_code == 400


def test_upload_rejects_unknown_extensions(client, monkeypatch):
    monkeypatch.setattr(llm_mod, "from_config", lambda cfg: FakeLLM())
    headers = {"Authorization": "Bearer test-token"}
    hw = client.post("/agent/homework", headers=headers,
                     json={"title": "T", "submission": "S"}).json()["homework"]
    res = client.post(f"/api/homework/{hw['homework_id']}/upload",
                      files={"file": ("virus.exe", b"MZ", "application/octet-stream")})
    assert res.status_code == 400


def test_settings_mask_the_telerouter_token(client):
    body = client.post("/api/settings", json={
        "telerouter_url": "http://127.0.0.1:47801/mcp/",
        "telerouter_token": "trm_secret_value"}).json()
    assert body["telerouter_url"] == "http://127.0.0.1:47801/mcp"
    assert body["telerouter_token_set"] is True
    assert "trm_secret_value" not in json.dumps(body)
    assert body["telerouter_token_masked"].startswith("trm_")

    body = client.post("/api/settings", json={"telerouter_url": ""}).json()
    assert body["telerouter_token_set"] is True  # blank keeps it


# ------------------------------------------------------------------ classroom
def _rpc_response(text: str) -> httpx.Response:
    return httpx.Response(200, json={
        "jsonrpc": "2.0", "id": 2,
        "result": {"content": [{"type": "text", "text": text}]},
    })


def test_classroom_overview_decodes_the_tool_payload(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, verify=None):
        calls.append(json)
        assert json is not None
        if json["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        if json["method"] == "notifications/initialized":
            return httpx.Response(202, text="")
        body = _json.dumps({
            "account": "a@b.c", "note": "page text",
            "pages": [{"view": "assigned", "url": "https://classroom/x", "title": "Todo", "text": "HW"}],
        })
        return _rpc_response(body)

    monkeypatch.setattr(classroom.httpx, "post", fake_post)
    data = classroom.overview({"telerouter_url": "http://x/mcp", "telerouter_token": "t"})
    assert data["account"] == "a@b.c"
    assert data["pages"][0]["title"] == "Todo"
    assert calls[-1]["params"]["name"] == "classroom_upcoming"
    assert calls[-1]["params"]["arguments"]["days"] == 14


def test_classroom_reports_a_bad_token(monkeypatch):
    monkeypatch.setattr(classroom.httpx, "post",
                        lambda *a, **k: httpx.Response(401, text="nope"))
    with pytest.raises(classroom.ClassroomError) as exc:
        classroom.overview({"telerouter_url": "http://x/mcp", "telerouter_token": "t"})
    assert exc.value.code == "auth"


def test_classroom_needs_a_url():
    with pytest.raises(classroom.ClassroomError) as exc:
        classroom.overview({})
    assert exc.value.code == "not_configured"


# ------------------------------------------------------------- draft uploads
def test_classroom_upload_rewrites_loopback_and_attaches(monkeypatch):
    seen = {}

    def fake_tool(cfg, name, args):
        seen.setdefault("tools", []).append(name)
        if name == "classroom_prepare_upload":
            return {"upload_id": "u1",
                    "command": "curl -H 'X-Upload-Code: code123' --data-binary @x "
                               "http://127.0.0.1:47801/v1/classroom/uploads"}
        return {"ok": True, "draft": "attached"}

    def fake_post(url, content=None, headers=None, timeout=None, verify=None):
        seen["url"] = url
        seen["code"] = (headers or {}).get("X-Upload-Code")
        seen["bytes"] = content
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(classroom, "_tool", fake_tool)
    monkeypatch.setattr(classroom.httpx, "post", fake_post)
    result = classroom.upload_draft(
        {"telerouter_url": "https://192.168.68.45:8443/mcp", "telerouter_token": "t"},
        "c1", "w1", "answers.pdf", b"%PDF-1.4")
    assert result["ok"] is True
    assert seen["url"] == "https://192.168.68.45:8443/v1/classroom/uploads"
    assert seen["code"] == "code123" and seen["bytes"] == b"%PDF-1.4"
    assert seen["tools"] == ["classroom_prepare_upload", "classroom_attach_draft"]


def test_homework_upload_draft_needs_ids_and_sets_the_stamp(store, fake_llm, monkeypatch):
    hw = homework_mod.submit(store, title="Draft me", pdf_bytes=make_pdf(1))
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.upload_draft(store, hw["id"])
    assert exc.value.code == "not_found"

    store.update_homework(hw["id"], course_id="c1", coursework_id="w1")
    calls = []
    monkeypatch.setattr("app.homework.classroom.upload_draft",
                        lambda *a, **k: calls.append(a) or {"state": "draft"})
    hw = homework_mod.upload_draft(store, hw["id"])
    assert hw["draft_at"]
    assert calls and calls[0][1:3] == ("c1", "w1")
    assert "as a draft" in " ".join(e["message"] for e in store.homework_events(hw["id"]))


def test_homework_upload_draft_reports_telerouter_errors(store, fake_llm, monkeypatch):
    hw = homework_mod.submit(store, title="Nope", pdf_bytes=make_pdf(1))
    store.update_homework(hw["id"], course_id="c1", coursework_id="w1")

    def boom(*a, **k):
        raise classroom.ClassroomError("already turned in", "provider")

    monkeypatch.setattr("app.homework.classroom.upload_draft", boom)
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.upload_draft(store, hw["id"])
    assert "already turned in" in str(exc.value)
    assert "Draft upload failed" in " ".join(e["message"] for e in store.homework_events(hw["id"]))


def test_tool_raises_on_is_error(monkeypatch):
    """A failed attach answered {"isError": true}; it must not pass as a draft."""
    calls = iter([
        {}, {},
        {"isError": True, "content": [{"type": "text", "text": "no such upload"}]},
    ])
    monkeypatch.setattr(classroom, "_rpc", lambda *a, **k: next(calls))
    with pytest.raises(classroom.ClassroomError) as exc:
        classroom._tool({}, "classroom_attach_draft", {})
    assert "no such upload" in str(exc.value)
    assert exc.value.code == "tool_error"


def test_homework_upload_draft_requires_a_draft_state(store, fake_llm, monkeypatch):
    hw = homework_mod.submit(store, title="Turned in", pdf_bytes=make_pdf(1))
    store.update_homework(hw["id"], course_id="c1", coursework_id="w1")
    monkeypatch.setattr("app.homework.classroom.upload_draft",
                        lambda *a, **k: {"state": "turned_in"})
    with pytest.raises(homework_mod.HomeworkError) as exc:
        homework_mod.upload_draft(store, hw["id"])
    assert exc.value.code == "not_draft"
    assert homework_mod._get(store, hw["id"])["draft_at"] is None


def test_ca_is_fetched_once_and_pinned(tmp_path, monkeypatch):
    monkeypatch.setattr(classroom, "_verify", REAL_VERIFY)
    ca = tmp_path / "ca.pem"
    cfg = {"telerouter_url": "https://192.0.2.1:8443/mcp", "telerouter_ca": str(ca)}
    monkeypatch.setattr(classroom.httpx, "get",
                        lambda *a, **k: httpx.Response(200, content=b"-----BEGIN CERTIFICATE-----\nx\n"))
    assert classroom._verify(cfg) == str(ca)
    assert ca.read_bytes().startswith(b"-----BEGIN")
    assert (tmp_path / "ca.pem.sha256").exists()
    classroom._verify(cfg)                      # same file, same pin

    ca.write_bytes(b"-----BEGIN CERTIFICATE-----\nother\n")
    with pytest.raises(classroom.ClassroomError) as exc:
        classroom._verify(cfg)
    assert exc.value.code == "ca_changed"


def test_draft_upload_blocks_overlap_and_repeated_clicks(store, fake_llm, monkeypatch):
    hw = homework_mod.submit(store, title="Draft", pdf_bytes=make_pdf(1),
                             course_id="c1", coursework_id="w1")
    calls = []

    def attach(cfg, course, work, filename, data):
        calls.append(filename)
        with pytest.raises(homework_mod.HomeworkError, match="already in progress"):
            homework_mod.upload_draft(store, hw["id"])
        return {"state": "draft"}

    monkeypatch.setattr(classroom, "upload_draft", attach)
    first = homework_mod.upload_draft(store, hw["id"])
    assert homework_mod.upload_draft(store, hw["id"])["draft_at"] == first["draft_at"]
    assert calls == ["Draft.pdf"]

    revised = homework_mod.revise(store, hw["id"], pdf_bytes=make_pdf(2))
    assert revised["draft_at"] is None
    assert homework_mod.upload_draft(store, hw["id"])["draft_at"]
    assert calls == ["Draft.pdf", "Draft - revision 1.pdf"]


def test_draft_upload_does_not_stamp_concurrent_revision(store, fake_llm, monkeypatch):
    hw = homework_mod.submit(store, title="Draft", pdf_bytes=make_pdf(1),
                             course_id="c1", coursework_id="w1")

    def attach(*args):
        homework_mod.revise(store, hw["id"], pdf_bytes=make_pdf(2))
        return {"state": "draft"}

    monkeypatch.setattr(classroom, "upload_draft", attach)
    with pytest.raises(homework_mod.HomeworkError, match="earlier PDF"):
        homework_mod.upload_draft(store, hw["id"])
    assert store.homework(hw["id"])["draft_at"] is None


def test_handwriting_revision_keeps_worksheet(store, fake_llm):
    from pypdf import PdfReader

    handwriting.save_font(_sample_font(), store.config())
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject

    writer = PdfWriter()
    writer.append(BytesIO(make_pdf(2)))
    ruled = DecodedStreamObject()
    ruled.set_data(b"20 245 m 140 245 l S")
    writer.pages[1].replace_contents(ruled)
    source = BytesIO()
    writer.write(source)
    original = source.getvalue()
    hw = homework_mod.submit(store, title="Worksheet", pdf_bytes=original, submission="typed")
    key = hw["id"]
    homework_mod.request_revision(store, key, "yazılı")
    with pytest.raises(homework_mod.HomeworkError, match="Keep the original"):
        homework_mod.revise(store, key, submission="answer", paper=True)
    assert store.homework(key)["state"] == "revision_requested"
    assert store.homework(key)["revision"] == 0
    lines = [dict(page=2, x=20, y=50, width=120, text="İslam")]
    out = homework_mod.revise(store, key, worksheet=original, placements=lines)
    assert out["paper"] and out["revision"] == 1
    assert "İslam" in out["submission"]
    pages = PdfReader(os.path.join(homework_mod.UPLOAD_DIR, out["submission_file"])).pages
    assert len(pages) == 2 and pages[0].get_contents() is None
    contents = pages[1].get_contents().get_data()
    assert b"/IM true" in contents and ruled.get_data() in contents
    with pytest.raises(homework_mod.HomeworkError, match="line 1"):
        homework_mod.revise(store, key, worksheet=original, placements=[dict(lines[0], width=1)])
    assert store.homework(key)["revision"] == 1
