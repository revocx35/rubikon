"""Unit tests for URL validation, answer parsing, the store and the solver.

No browser and no network: the solver is driven against a scripted fake page,
which is the same contract the Marionette driver implements.
"""
from __future__ import annotations

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import answers, urls  # noqa: E402
from app.solver import JobError, Limits, Solver  # noqa: E402
from app.store import Store  # noqa: E402


# ----------------------------------------------------------------- urls
def test_accepts_edpuzzle_assignment_links():
    assert urls.check("https://edpuzzle.com/assignments/abc123/watch") == \
        "https://edpuzzle.com/assignments/abc123/watch"
    assert urls.check("edpuzzle.com/assignments/abc123/watch") == \
        "https://edpuzzle.com/assignments/abc123/watch"
    assert urls.check("http://edpuzzle.com/assignments/64f0a/watch?attachmentId=x").startswith("https://")


@pytest.mark.parametrize("bad", [
    "",
    "https://example.com/assignments/abc/watch",
    "https://edpuzzle.com/",
    "https://edpuzzle.com/teacher/class",
    "javascript:alert(1)",
])
def test_rejects_everything_else(bad):
    with pytest.raises(urls.BadUrl):
        urls.check(bad)


# -------------------------------------------------------------- answers
def test_parse_json_loose_survives_fences_and_prose():
    assert answers.parse_json_loose('```json\n{"answer_indices":[1]}\n```')["answer_indices"] == [1]
    assert answers.parse_json_loose('Sure: {"answer_text":"B"} done')["answer_text"] == "B"


def test_coerce_answer_maps_letters_text_and_indices():
    options = ["Photosynthesis", "Respiration", "Diffusion"]
    a = answers.coerce_answer({"answer_index": 1, "confidence": 82}, options)
    assert a["indices"] == [1] and a["text"] == "Respiration" and a["confidence"] == pytest.approx(0.82)

    b = answers.coerce_answer({"answer_text": "C. Diffusion"}, options)
    assert b["indices"] == [2]

    c = answers.coerce_answer({"answer": "photosynthesis"}, options)
    assert c["indices"] == [0]


def test_coerce_answer_keeps_free_text():
    a = answers.coerce_answer({"answer_text": "Light drives photosynthesis."}, [])
    assert a["indices"] == [] and "photosynthesis" in a["text"]


def test_build_prompt_states_the_contract():
    system, user = answers.build_prompt("Cell energy", "What is work?", ["W=F*d", "W=m*a"])
    assert "JSON" in user and "0) W=F*d" in user
    assert "Cell energy" in user
    assert "quiz" in system.lower()


# ---------------------------------------------------------------- store
def test_store_job_lifecycle(tmp_path):
    store = Store(str(tmp_path / "app.db"))
    assert store.token(), "a bearer token is generated on first boot"

    job = store.create_job("https://edpuzzle.com/assignments/x/watch", "biology", "api")
    assert job["state"] == "queued"
    assert store.next_queued()["id"] == job["id"]

    store.update_job(job["id"], state="running", started_at=time.time())
    assert store.job(job["id"])["state"] == "running"
    assert store.requeue_running() == 1
    assert store.job(job["id"])["state"] == "failed"

    store.event(job["id"], "hello", level="ok")
    assert store.events(job["id"])[-1]["message"] == "hello"

    assert store.cancel(job["id"]) is False, "terminal jobs cannot be cancelled"


def test_store_ignores_unknown_fields(tmp_path):
    store = Store(str(tmp_path / "app.db"))
    job = store.create_job("https://edpuzzle.com/assignments/x/watch")
    store.update_job(job["id"], state="queued", id="hijack", url="http://evil")
    row = store.job(job["id"])
    assert row["url"] == "https://edpuzzle.com/assignments/x/watch"


# --------------------------------------------------------------- solver
class FakePage:
    """Scripted Edpuzzle page: one question, then a Finish button."""

    def __init__(self, verdict="correct"):
        self.verdict = verdict
        self.url = ""
        self.phase = "answer"
        self.selected = [False, False]
        self.feedback = None
        self.advance = False
        self.finish = {"label": "Finish"}
        self.finish_pending = False
        self.clicks: list[tuple] = []
        self.video = {"t": 10.0, "d": 600.0, "paused": True, "ended": False}
        self.plays = 0
        self.login = False
        self.already_answered = False

    # driver contract used by Solver
    def navigate(self, url):
        self.url = url

    def wait_for_document(self, timeout=60):
        return None

    def ensure_bridge(self):
        return True

    def login_wall(self):
        return self.login

    def title(self):
        return "Test video"

    def video_state(self):
        return dict(self.video)

    def configure_quiz(self, quiz):
        return len(quiz.get("questions") or [])

    def play(self):
        self.plays += 1
        return {"ok": True}

    def poll(self, time_hint=None):
        done = self.phase == "done"
        return {
            "url": self.url,
            "title": "Test video",
            "question": None if done else {"text": "What is work?", "options": ["W=F*d", "W=m*a"],
                                           "signature": "q1", "el": True},
            "selected": list(self.selected),
            "submit": {"label": "Submit", "enabled": any(self.selected)},
            "advance": {"label": "Continue", "enabled": self.advance},
            "feedback": self.feedback,
            "already_answered": self.already_answered,
            "finish": self.finish if self.finish_pending else None,
            "video": dict(self.video),
            "body": "",
        }

    def native_click_option(self, index, attempt=1):
        return False

    def native_click(self, what):
        return False

    def page_state(self):
        return {"percent": None, "resume": False, "onOverview": False}

    def dump_card(self):
        return {"page": "fake"}

    def call(self, method, *args, default=None):
        if method == "clickOption":
            self.selected[args[0]] = True
            self.clicks.append(("option", args[0]))
            return {"ok": True}
        if method == "click":
            what = args[0]
            if what == "submit":
                self.clicks.append(("submit",))
                self.phase = "feedback"
                self.feedback = {"kind": self.verdict, "text": self.verdict.title()}
                self.advance = True
                return {"ok": True, "label": "Submit"}
            if what == "advance":
                self.clicks.append(("advance",))
                self.phase = "done"
                self.finish_pending = True
                return {"ok": True, "label": "Continue"}
            if what == "retry":
                self.clicks.append(("retry",))
                self.feedback = None
                self.advance = False
                self.selected = [False, False]
                self.phase = "answer"
                return {"ok": True, "label": "Try again"}
            if what == "finish":
                self.clicks.append(("finish",))
                self.finish = None
                self.finish_pending = False
                return {"ok": True, "label": "Finish"}
        if method == "play":
            self.plays += 1
            return {"ok": True}
        return default or {}


class FakeLLM:
    def __init__(self, indices=(0,)):
        self.indices = list(indices)
        self.calls = 0

    def configured(self):
        return True

    def complete(self, system, user):
        self.calls += 1
        return '{"answer_indices": [%d], "answer_text": "W=F*d", "confidence": 0.9}' % self.indices[0]


def run_solver(page, llm, retries=1):
    solver = Solver(page=page, llm=llm,
                    limits=Limits(tick=0.01, submit_delay=0, feedback_timeout=3,
                                  retries_per_question=retries))
    return solver.run("https://edpuzzle.com/assignments/x/watch")


def test_solver_selects_submits_and_continues():
    page = FakePage()
    result = run_solver(page, FakeLLM())
    assert result["state"] == "succeeded"
    assert ("option", 0) in page.clicks
    assert page.clicks.count(("submit",)) == 1
    assert ("advance",) in page.clicks
    assert page.clicks[-1] == ("finish",)
    assert result["answered"] == 1


def test_solver_retries_a_wrong_answer_once():
    page = FakePage(verdict="incorrect")
    llm = FakeLLM()
    solver = Solver(page=page, llm=llm,
                    limits=Limits(tick=0.01, submit_delay=0, feedback_timeout=3,
                                  retries_per_question=1))
    result = solver.run("https://edpuzzle.com/assignments/x/watch")
    # First submit is wrong, retry is offered, the second option is tried, then the
    # page reports "incorrect" again and the solver moves on instead of looping.
    assert ("retry",) in page.clicks
    assert ("option", 1) in page.clicks
    assert page.clicks.count(("submit",)) == 2
    assert result["state"] == "succeeded"


def test_solver_stops_when_edpuzzle_asks_for_a_login():
    page = FakePage()
    page.login = True
    with pytest.raises(JobError) as err:
        run_solver(page, FakeLLM())
    assert err.value.code == "login_required"


def test_solver_refuses_to_finish_before_the_last_question():
    solver = Solver(page=FakePage(), llm=FakeLLM())
    solver.total_questions = 3
    solver.totals.answered = 1
    assert solver._can_finish({"ended": False}) is False
    assert solver._can_finish({"ended": True}) is True
    solver.totals.answered = 3
    assert solver._can_finish({"ended": False}) is True

class OverviewPage(FakePage):
    """Edpuzzle's assignment overview: no player until Resume is pressed."""

    def __init__(self):
        super().__init__()
        self.player_open = False
        self.entered = 0

    def video_state(self):
        return dict(self.video) if self.player_open else None

    def call(self, method, *args, default=None):
        if method == "enterPlayer":
            self.entered += 1
            self.player_open = True
            return {"ok": True, "via": "button:resume"}
        return super().call(method, *args, default=default)


def test_solver_opens_the_player_from_the_overview():
    page = OverviewPage()
    result = run_solver(page, FakeLLM())
    assert page.entered == 1, "Resume was clicked exactly once"
    assert result["state"] == "succeeded"


class NativePage(FakePage):
    """A browser where the trusted WebDriver click is the one that works."""

    def __init__(self):
        super().__init__()
        self.native_clicks = []

    def native_click_option(self, index, attempt=1):
        self.native_clicks.append(("option", index))
        self.selected[index] = True
        return True

    def native_click(self, what):
        self.native_clicks.append((what,))
        # drive the fake's own state machine, bypassing this class's override
        return bool(FakePage.call(self, "click", what, default={}).get("ok"))

    def call(self, method, *args, default=None):
        if method in ("clickOption", "click"):
            return {"ok": False, "reason": "synthetic disabled in this fake"}
        return super().call(method, *args, default=default)


def test_solver_prefers_native_clicks():
    page = NativePage()
    result = run_solver(page, FakeLLM())
    assert result["state"] == "succeeded"
    assert ("option", 0) in page.native_clicks
    assert ("submit",) in page.native_clicks
    assert ("advance",) in page.native_clicks


def test_solver_finishes_a_video_it_has_already_watched():
    """A finished assignment must end, not restart the film and rewatch it."""
    page = FakePage()
    page.phase = "done"
    page.video = {"t": 599.4, "d": 600.0, "paused": True, "ended": False}
    solver = Solver(page=page, llm=FakeLLM(),
                    limits=Limits(tick=0.01, finish_grace=0.2, submit_delay=0))
    result = solver.run("https://edpuzzle.com/assignments/x/watch")
    assert result["state"] == "succeeded"
    assert page.plays == 0, "an ended video must never be played again"


def test_solver_stops_when_the_assignment_is_already_watched():
    """Overview at 100% with no player: nothing left to do, do not reopen it."""
    class WatchedPage(FakePage):
        def video_state(self):
            return None

        def page_state(self):
            return {"percent": 100, "resume": True, "onOverview": True}

    page = WatchedPage()
    page.phase = "done"
    result = Solver(page=page, llm=FakeLLM(),
                    limits=Limits(tick=0.01, submit_delay=0)).run(
        "https://edpuzzle.com/assignments/x/watch")
    assert result["state"] == "succeeded"
    assert page.plays == 0


def test_solver_skips_a_question_that_was_already_answered():
    """A replayed question is read-only: no model call, just Continue."""
    page = FakePage()
    page.already_answered = True
    llm = FakeLLM()
    result = run_solver(page, llm)
    assert llm.calls == 0, "no model call for a question that is already answered"
    assert ("advance",) in page.clicks
    assert ("submit",) not in page.clicks
    assert result["answered"] == 1


def test_solver_does_not_revisit_a_skipped_question():
    """Already answered and no Continue: keep waiting, never call the model again."""

    class StuckPage(FakePage):
        def call(self, method, *args, default=None):
            if method == "click" and args and args[0] == "advance":
                return {"ok": False, "reason": "no advance button"}
            return super().call(method, *args, default=default)

    page = StuckPage()
    page.already_answered = True
    llm = FakeLLM()
    solver = Solver(page=page, llm=llm,
                    limits=Limits(tick=0.01, max_seconds=2, submit_delay=0))
    with pytest.raises(JobError) as err:
        solver.run("https://edpuzzle.com/assignments/x/watch")
    assert err.value.code == "timeout"
    assert llm.calls == 0


@pytest.mark.parametrize("player_on", [1, 2, None])
def test_solver_handles_missing_auth_token(monkeypatch, player_on):
    class SessionPage(FakePage):
        opens = 0

        def navigate(self, url):
            super().navigate(url)
            self.opens += 1

        def video_state(self):
            return super().video_state() if self.opens == player_on else None

        def poll(self, time_hint=None):
            return super().poll(time_hint) if self.video_state() else {"question": None}

    class Clock:
        elapsed = 0.0

        def time(self):
            return 1000.0 + self.elapsed

        def sleep(self, seconds):
            self.elapsed += seconds

    clock = Clock()
    monkeypatch.setattr("app.solver.time", clock)

    def fetch(page):
        if page.opens == 2 and player_on == 2:
            return {"questions": [{"text": "What is work?"}]}, None
        return {}, 'Error: HTTP 401 /api/v3/assignments/x {"errorCode":"missing-auth-token"}'

    page = SessionPage()
    llm = FakeLLM()
    solver = Solver(page, llm)
    url = "https://edpuzzle.com/assignments/x/watch"
    if player_on:
        assert solver.run(url, fetch)["state"] == "succeeded"
        assert page.opens == player_on
    else:
        with pytest.raises(JobError, match="HTTP 401") as exc:
            solver.run(url, fetch)
        assert exc.value.code == "login_required"
        assert page.opens == 2
        assert llm.calls == page.plays == 0
        assert clock.elapsed < 60


@pytest.fixture
def fast_clock(monkeypatch):
    class Clock:
        elapsed = 1000.0

        def time(self):
            return self.elapsed

        def sleep(self, seconds):
            self.elapsed += seconds

    clock = Clock()
    monkeypatch.setattr("app.solver.time", clock)
    return clock


class NotePage(FakePage):
    note = True
    attempts = 0
    opens = 0

    def navigate(self, url):
        self.opens += 1
        super().navigate(url)

    def poll(self, time_hint=None):
        if self.note:
            return {"note": "Teacher note", "advance": {"label": "Continue", "enabled": True}}
        return super().poll(time_hint)

    def call(self, method, *args, default=None):
        if self.note and method == "click" and args == ("advance",):
            self.attempts += 1
            self.note = self.attempts < 2
            return {"ok": True}
        return super().call(method, *args, default=default)


def test_note_retries_noop_then_answers_same_timestamp(fast_clock):
    page = NotePage()
    llm = FakeLLM()
    result = Solver(page, llm).run("https://edpuzzle.com/assignments/x/watch")
    assert page.attempts == 2
    assert llm.calls == result["answered"] == 1


def test_stuck_note_reopens_only_once(fast_clock):
    page = NotePage()
    page.attempts = -10
    with pytest.raises(JobError, match="card did not change"):
        Solver(page, FakeLLM()).run("https://edpuzzle.com/assignments/x/watch")
    assert page.opens == 2
    assert page.attempts == -4


def test_next_question_without_submit_requires_selection(fast_clock):
    class GroupPage(FakePage):
        def poll(self, time_hint=None):
            data = super().poll(time_hint)
            if data["question"]:
                data["submit"] = None
                data["advance"] = {"enabled": True, "label": "Next question"}
            return data

    page = GroupPage()
    result = Solver(page, FakeLLM()).run("https://edpuzzle.com/assignments/x/watch")
    assert page.clicks == [("option", 0), ("advance",), ("finish",)]
    assert result["answered"] == 1


def test_grouped_review_does_not_resubmit_or_double_count(fast_clock):
    class GroupReview(FakePage):
        index = 0

        def poll(self, time_hint=None):
            data = super().poll(time_hint)
            if self.index < 4:
                data["question"]["signature"] = f"q{self.index % 2}"
                if self.index != 1:
                    data["submit"] = None
                    data["advance"] = {"enabled": True,
                                       "label": "Continue" if self.index == 3 else "Next question"}
                data["already_answered"] = self.index >= 2
            return data

        def call(self, method, *args, default=None):
            if method == "click" and args[0] in ("submit", "advance") and self.index < 3:
                self.clicks.append(args)
                self.index += 1
                self.selected = [self.index >= 2, False]
                return {"ok": True}
            if method == "click" and args == ("advance",):
                self.index += 1
            return super().call(method, *args, default=default)

    page = GroupReview()
    llm = FakeLLM()
    result = Solver(page, llm).run("https://edpuzzle.com/assignments/x/watch")
    assert result["answered"] == llm.calls == 2
    assert page.clicks.count(("submit",)) == 1
    assert page.clicks.count(("advance",)) == 3


def test_solver_handles_late_resume_button(fast_clock):
    class LateResume(OverviewPage):
        def page_state(self):
            return {"resume": True, "percent": 90}

        def call(self, method, *args, default=None):
            if method == "enterPlayer" and not self.entered:
                self.entered += 1
                return {"ok": False}
            return super().call(method, *args, default=default)

    page = LateResume()
    assert Solver(page, FakeLLM()).run("https://edpuzzle.com/assignments/x/watch")["answered"] == 1
    assert page.entered == 2


def test_multi_choice_retries_each_option_before_submit(fast_clock):
    class CheckboxPage(FakePage):
        def native_click_option(self, index, attempt=1):
            self.clicks.append(("option", index, attempt))
            self.selected[index] = attempt == 2
            return True

    class Both(FakeLLM):
        def complete(self, system, user):
            return '{"answer_indices":[0,1]}'

    page = CheckboxPage()
    Solver(page, Both()).run("https://edpuzzle.com/assignments/x/watch")
    assert page.clicks[:5] == [
        ("option", 0, 1), ("option", 0, 2),
        ("option", 1, 1), ("option", 1, 2), ("submit",)]


@pytest.mark.parametrize("confirmed", [True, False])
def test_summary_submits_once_and_verifies_completion(fast_clock, confirmed):
    class SummaryPage(FakePage):
        def poll(self, time_hint=None):
            if self.clicks and confirmed:
                return {"summary": False}
            return {"summary": True, "score": {"correct": 7, "wrong": 1},
                    "submit": {"label": "Submit", "enabled": True}}

        def page_state(self):
            return {"percent": 100 if confirmed else 90}

    page = SummaryPage()
    solver = Solver(page, FakeLLM())
    if confirmed:
        result = solver.run("https://edpuzzle.com/assignments/x/watch")
        assert result["answered"] == 8
        assert result["correct"] == 7
    else:
        with pytest.raises(JobError, match="verify submission"):
            solver.run("https://edpuzzle.com/assignments/x/watch")
    assert page.clicks == [("submit",)]


@pytest.mark.parametrize("already_done", [False, True])
def test_live_results_sidebar_supplies_verified_score(fast_clock, already_done):
    class GradedPage(FakePage):
        def poll(self, time_hint=None):
            if self.clicks or already_done:
                return {"results": True, "score": {"correct": 7, "wrong": 1}}
            return {"summary": True, "submit": {"enabled": True}}

    page = GradedPage()
    result = Solver(page, FakeLLM()).run("https://edpuzzle.com/assignments/x/watch")
    assert result["correct"] == 7 and result["answered"] == 8
    assert page.clicks == ([] if already_done else [("submit",)])


@pytest.mark.parametrize("recovers", [True, False])
def test_malformed_model_reply_has_bounded_recovery(fast_clock, recovers):
    class Truncated(FakeLLM):
        def complete(self, system, user):
            self.calls += 1
            if self.calls == 1:
                return '{"answer_indices":[0,1],"answer_text":"broken'
            if recovers and self.calls == 3:
                return '{"answer_indices":[1]}'
            return '{"answer_indices":[999]}'

    page = FakePage()
    llm = Truncated()
    solver = Solver(page, llm)
    if recovers:
        solver.run("https://edpuzzle.com/assignments/x/watch")
        assert page.clicks[:2] == [("option", 1), ("submit",)]
    else:
        with pytest.raises(JobError, match="3 attempts"):
            solver.run("https://edpuzzle.com/assignments/x/watch")
        assert not page.clicks
    assert llm.calls == 3
