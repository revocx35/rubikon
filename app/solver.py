"""The job solver: drive one Edpuzzle assignment to completion.

Sequence per question:
    detect -> ask the model -> click the option (or type the answer)
    -> wait for Submit to enable -> press it once -> read the verdict
    -> press Continue / Next question -> next question
and at the end, press Finish once.

Every DOM detail comes from the page bridge (jsvendor/), which is the tested
edpuzzle_ai detection code. This module owns only pacing, retries and limits.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from . import answers
from .llm import LlmError


class JobError(RuntimeError):
    def __init__(self, message: str, code: str = "job_error"):
        super().__init__(message)
        self.code = code


class Cancelled(RuntimeError):
    pass


@dataclass
class Limits:
    max_seconds: int = 45 * 60
    tick: float = 1.2
    submit_delay: float = 0.8
    select_tries: int = 3
    submit_waits: int = 14
    feedback_timeout: float = 14.0
    no_question_play_after: float = 12.0
    retries_per_question: int = 1
    finish_grace: float = 60.0


@dataclass
class Totals:
    answered: int = 0
    submitted: int = 0
    correct: int = 0
    wrong: int = 0
    asked: int = 0


@dataclass
class QuestionState:
    signature: str
    text: str
    options: list[str]
    chosen: list[int] = field(default_factory=list)
    declined: list[int] = field(default_factory=list)
    answer: dict = field(default_factory=dict)
    phase: str = "answer"  # answer | submit | wait
    select_tries: dict[int, int] = field(default_factory=dict)
    submit_waits: int = 0
    retries: int = 0
    submitted_at: float = 0.0
    last_action: float = 0.0
    explained: bool = False


class Solver:
    """Runs a single job. `page` is a Driver (or a fake with the same methods)."""

    def __init__(
        self,
        page: Any,
        llm: Any,
        on_event: Callable[[str, str, dict], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        limits: Limits | None = None,
        debug_path: str | None = None,
    ):
        self.page = page
        self.llm = llm
        self.limits = limits or Limits()
        self._on_event = on_event or (lambda message, level, data: None)
        self._should_stop = should_stop or (lambda: False)
        self.totals = Totals()
        self.current: Optional[QuestionState] = None
        self.cache: dict[str, dict] = {}
        self.total_questions = 0
        self.video_title = ""
        self.debug_path = debug_path
        self.counted: set[str] = set()
        self._missing_card_logged = False
        self._missing_card_at = 0.0
        self._play_warned = False
        self._saw_end = False
        self._dumped = False

    # ------------------------------------------------------------------ events
    def event(self, message: str, level: str = "info", **data: Any) -> None:
        self._on_event(message, level, {**data, **self.snapshot()})

    def snapshot(self) -> dict:
        return {
            "answered": self.totals.answered,
            "submitted": self.totals.submitted,
            "correct": self.totals.correct,
            "wrong": self.totals.wrong,
            "question": self.current.text[:120] if self.current else "",
        }

    def check_stop(self) -> None:
        if self._should_stop():
            raise Cancelled("cancelled")

    # -------------------------------------------------------------------- main
    def run(self, url: str, fetch_quiz=None) -> dict:
        l = self.limits
        deadline = time.time() + l.max_seconds

        if not self._open_assignment(url, fetch_quiz):
            self.check_stop()
            self.event("Edpuzzle rejected the session (HTTP 401) and no player appeared. "
                       "Reopening the assignment once.", "warn")
            if not self._open_assignment(url, fetch_quiz):
                raise JobError(
                    "Edpuzzle rejected the session twice (HTTP 401). Open the Edpuzzle login "
                    "in Jobs, sign in through the live view, then re-run the job.", "login_required")

        self._start_playback()
        return self._watch(url, fetch_quiz, deadline)

    def _watch(self, url, fetch_quiz, deadline):
        # A stale player or card can survive bridge reinjection. Reopen once
        # using Edpuzzle's own saved position and the original job deadline.
        try:
            return self._play_loop(deadline)
        except JobError as exc:
            if exc.code not in {"stuck", "advance_stuck", "submit_missing", "submit_disabled",
                                "no_advance", "click_failed", "select_failed", "no_input"}:
                raise
            self.check_stop()
            if time.time() >= deadline:
                raise
            self.event(f"{exc} Reopening once from saved progress.", "warn")
            self.current = None
            self._saw_end = False
            if not self._open_assignment(url, fetch_quiz):
                raise JobError("Edpuzzle requires sign-in. Open the live view.", "login_required")
            self._start_playback()
            return self._play_loop(deadline)

    def _play_loop(self, deadline: float) -> dict:
        l = self.limits
        self.pending_advance = None
        furthest = -1
        started = time.time()
        last_play = started
        last_progress = started
        finish_clicked_at = 0.0
        finish_label = ""

        while True:
            self.check_stop()
            now = time.time()
            if now > deadline:
                raise JobError(
                    f"Timed out after {l.max_seconds // 60} minutes. "
                    f"{self.totals.answered} question(s) answered.", "timeout")

            video = self.page.video_state()
            poll = self.page.poll(video.get("t") if isinstance(video, dict) else None)
            if not poll:
                if now - last_progress > 90:
                    raise JobError("Lost contact with the assignment.", "stuck")
                # Page navigated (or lost the bridge): re-inject and look again.
                self.page.ensure_bridge()
                time.sleep(l.tick)
                continue

            if self.page.login_wall():
                raise JobError(
                    "Edpuzzle dropped the session and is asking for a sign-in. "
                    "Open the live view, sign in, then re-run the job.", "login_required")

            question = poll.get("question")
            position = (video or {}).get("t") or 0
            if position > furthest + 1 and not self._video_done(video):
                last_progress = now
                furthest = position

            if poll.get("summary"):
                return self._submit_summary(poll, deadline)

            if self.pending_advance:
                if self._check_advance(poll, now):
                    time.sleep(l.tick)
                    continue
                last_progress = now

            if poll.get("note"):
                self.current = None
                if (poll.get("advance") or {}).get("enabled") and not poll.get("submit"):
                    self._advance(poll, now, "note")
                elif now - last_progress > 20:
                    raise JobError("No enabled Continue button on the note.", "advance_stuck")
            elif question and question.get("text"):
                if self._handle_question(question, poll, now):
                    last_progress = time.time()
            else:
                self.current = None
                finished = poll.get("finish")
                if finished and not finish_clicked_at and self._can_finish(video):
                    result = self._click_action("finish")
                    if not result.get("ok"):
                        raise JobError("Finish could not be pressed.", "click_failed")
                    finish_clicked_at = time.time()
                    finish_label = str(result.get("label") or "Finish")
                    self.event(f"Pressed “{finish_label}” — waiting for the results screen.", "ok")
                    self.totals.submitted += 1
                elif finish_clicked_at:
                    if not finished:
                        # The Finish button is gone: Edpuzzle moved on to the results screen.
                        return self._success("assignmentsubmitted", finish_label)
                    if now - finish_clicked_at > 8:
                        raise JobError(
                            "Pressed Finish but the button is still on the page — "
                            "check the live view and submit it by hand.", "finish_stuck")
                elif self._video_done(video):
                    # Playing an ended video restarts it from zero, which is how
                    # the run used to rewatch the assignment forever.
                    self._saw_end = True
                    if now - last_progress > min(l.finish_grace, 15.0):
                        return self._success("videoended", "")

                # A card that was just submitted stops looking like a question
                # (its editor is disabled, its inputs are locked) but still has a
                # Continue button: press it rather than idling on it.
                advance = poll.get("advance") or {}
                if poll.get("already_answered") and advance.get("enabled") \
                        and now - last_progress > 1.0:
                    self._advance(poll, now, "feedback")
                    time.sleep(l.tick)
                    continue

                if video and video.get("paused") and not self._video_done(video):
                    if time.time() - last_play > 15:
                        self._start_playback()
                        last_play = time.time()
                elif video is None and self._saw_end:
                    # Edpuzzle put us back on the overview: the film is over.
                    return self._success("videoended", "")
                elif video is None:
                    # Back on the overview. If Edpuzzle reports the assignment as
                    # watched, there is nothing left to play.
                    state = self.page.page_state()
                    if state.get("percent") is not None and state["percent"] >= 100:
                        return self._success("assignmentcomplete", "")
                    if time.time() - last_play > 15:
                        self._ensure_player(timeout=8)
                        last_play = time.time()

            if time.time() - last_progress > 90:
                raise JobError(
                    "No progress for 90 seconds — stopped. " + self._stuck_hint(poll), "stuck")

            time.sleep(l.tick)

    # ----------------------------------------------------------------- helpers
    def _submit_summary(self, poll: dict, deadline: float) -> dict:
        """The end-of-lesson summary uses the ordinary Submit label."""
        clicked = False
        until = min(deadline, time.time() + 20)
        while time.time() < until:
            self.check_stop()
            if self.page.login_wall():
                raise JobError("Sign in again to finish the assignment.", "login_required")
            if clicked and poll.get("completed") and not poll.get("submit"):
                return self._success("assignmentsubmitted", "Submit")
            if poll.get("summary"):
                score = poll.get("score")
                if score:
                    self.totals.correct = score["correct"]
                    self.totals.wrong = score["wrong"]
                    self.totals.answered = max(self.totals.answered,
                                               self.totals.correct + self.totals.wrong)
                submit = poll.get("submit") or {}
                if not clicked and submit.get("enabled"):
                    result = self._click_action("submit")
                    if not result.get("ok"):
                        raise JobError("Could not press Submit on the lesson summary.", "click_failed")
                    clicked = True
                    self.totals.submitted += 1
                    self.event("Pressed Submit on the lesson summary. Checking completion.")
            elif clicked and poll and not poll.get("question"):
                state = self.page.page_state()
                if (state.get("percent") or 0) >= 100:
                    return self._success("assignmentsubmitted", "Submit")
            time.sleep(self.limits.tick)
            poll = self.page.poll(None) or {}
        raise JobError("Could not verify submission on the lesson summary.", "finish_stuck")

    def _open_assignment(self, url: str, fetch_quiz) -> bool:
        self.event("Opening the assignment in Firefox.", "info")
        self.page.navigate(url)
        self.page.wait_for_document(timeout=60)
        self.page.ensure_bridge()

        if self.page.login_wall():
            raise JobError(
                "Edpuzzle is asking for a sign-in. Open the live view, sign in with the "
                "Google account once, then re-run the job.", "login_required")

        self.video_title = self.page.title() or ""
        quiz_error = None
        if fetch_quiz:
            quiz, quiz_error = fetch_quiz(self.page)
            if quiz and quiz.get("questions"):
                self.total_questions = len(quiz["questions"])
                self.page.configure_quiz(quiz)
                if quiz.get("title"):
                    self.video_title = quiz["title"]
                self.event(f"Loaded {self.total_questions} question(s) from Edpuzzle.", "info")
            elif quiz_error:
                self.event(f"Question list unavailable ({quiz_error}); reading it from the page.",
                           "warn")

        if self._ensure_player() or "HTTP 401 " not in (quiz_error or ""):
            return True
        # A rejected API request need not block a usable page.
        poll = self.page.poll(None) or {}
        return bool((poll.get("question") or {}).get("el")
                    or (self.page.page_state().get("percent") or 0) >= 100)

    def _ensure_player(self, timeout: int = 20) -> bool:
        """Edpuzzle shows an assignment overview first; the player is behind Resume."""
        if self.page.video_state():
            return True
        result = self.page.call("enterPlayer", default={}) or {}
        if result.get("ok"):
            self.event(f"Opened the player ({result.get('via')}).", "info")
        else:
            self.event(f"No player control yet ({result.get('reason', 'unknown')}).", "warn")
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.check_stop()
            if self.page.login_wall():
                raise JobError("Edpuzzle requires sign-in. Sign in through the live view, "
                               "then re-run the job.", "login_required")
            if self.page.video_state():
                self.event("Player is up.", "info")
                return True
            if not result.get("ok"):
                state = self.page.page_state()
                if state.get("summary") or (state.get("percent") or 0) >= 100:
                    return False
                if state.get("resume"):
                    result = self.page.call("enterPlayer", default={}) or {}
                    if result.get("ok"):
                        self.event("Opened the player after Resume appeared.")
            time.sleep(1)
        return False

    def _start_playback(self) -> None:
        video = self.page.video_state()
        if video is None:
            # No player on the page: the loop reopens it from the overview.
            return
        if self._video_done(video):
            if not self._play_warned:
                self._play_warned = True
                self.event("The video is at its end — not restarting it.", "info")
            return
        result = self.page.play()
        if isinstance(result, dict) and result.get("ok"):
            if result.get("already"):
                return
            # Confirm with the player instead of trusting the click.
            for _ in range(6):
                video = self.page.video_state()
                if video and not video.get("paused"):
                    self.event("Playing.", "info")
                    return
                time.sleep(0.5)
            if not self._play_warned:
                self._play_warned = True
                self.event("Playback did not start — click play once in the live view.", "warn")
        else:
            reason = (result or {}).get("reason") if isinstance(result, dict) else "no video"
            if not self._play_warned:
                self._play_warned = True
                self.event(f"Could not start playback yet ({reason}).", "warn")

    @staticmethod
    def _video_done(video: Any) -> bool:
        """True when the player has reached its end (Edpuzzle stops a hair short)."""
        if not isinstance(video, dict):
            return False
        if video.get("ended"):
            return True
        t = video.get("t")
        d = video.get("duration") or video.get("d")
        return bool(t and d and d > 0 and t >= d - 1.5)

    def _can_finish(self, video: Any) -> bool:
        if self.total_questions:
            if self.totals.answered < self.total_questions and not self._video_done(video):
                return False
            return True
        # No question list (page hook blocked): require at least one answered
        # question or the end of the video before pressing Finish.
        return self.totals.answered > 0 or self._video_done(video)

    def _stuck_hint(self, poll: dict) -> str:
        if poll.get("question"):
            return f"Question on screen: “{str(poll['question'].get('text', ''))[:80]}”."
        if poll.get("video") and poll["video"].get("paused"):
            return "The video is paused and no question is visible."
        return "The page shows no question and no playable video."

    def _success(self, reason: str, finish_label: str) -> dict:
        if reason == "assignmentsubmitted":
            message = f"Assignment submitted ({self.totals.answered} question(s), " \
                      f"{self.totals.correct} marked correct)."
        else:
            message = f"Video ended and Edpuzzle shows no Finish button. " \
                      f"{self.totals.answered} question(s) answered."
        self.event(message, "ok")
        return {
            "state": "succeeded",
            "message": message,
            "answered": self.totals.answered,
            "submitted": self.totals.submitted,
            "correct": self.totals.correct,
            "wrong": self.totals.wrong,
        }

    # ---------------------------------------------------------------- question
    def _handle_question(self, question: dict, poll: dict, now: float) -> bool:
        acted = self._handle_question_inner(question, poll, now)
        st = self.current
        if not acted and st is not None and not getattr(st, "explained", False) \
                and now - st.last_action > 3:
            st.explained = True
            self.event(
                "Waiting on this card: "
                f"phase={st.phase}, verdict={poll.get('feedback')}, "
                f"advance={poll.get('advance')}, answered={poll.get('already_answered')}.",
                "info")
        return acted

    def _handle_question_inner(self, question: dict, poll: dict, now: float) -> bool:
        """Advance the state machine by at most one action. Returns True if it acted."""
        l = self.limits
        text = str(question.get("text") or "")
        if not question.get("el") and not poll.get("already_answered"):
            # The question list is known before Edpuzzle renders the card, and
            # clicking or typing into a card that is not there cannot work.
            if not self._missing_card_logged:
                self._missing_card_logged = True
                self._missing_card_at = now
            elif now - self._missing_card_at > 60:
                self._missing_card_at = now
                self.event("Question is due but its card has not appeared yet — waiting.", "warn")
            return False
        self._missing_card_logged = False
        options = [str(o) for o in (question.get("options") or [])]
        signature = str(question.get("signature") or answers.key(text))

        if not self.current or self.current.signature != signature:
            self.current = QuestionState(signature=signature, text=text, options=options)
            if poll.get("already_answered"):
                # Edpuzzle is replaying a question that was answered before: the
                # inputs are disabled, so clicking can never select anything.
                self._advance(poll, now, "replay")
                return True
            if not self._dumped:
                self._dumped = True
                try:
                    html = self.page.dump_card_html(text)
                    if html and self.debug_path:
                        with open(self.debug_path, "w", encoding="utf-8") as fh:
                            fh.write(html)
                        self.event(f"Card markup saved to {self.debug_path}.", "info")
                except Exception:  # noqa: BLE001
                    pass
            self.event(f"Question detected: “{answers.norm(text)[:90]}”.", "info")
            self.current.last_action = 0.0
            self._ensure_answer(self.current)
            return True

        st = self.current
        if (st.phase in ("answer", "submit") and poll.get("already_answered")
                and (poll.get("advance") or {}).get("enabled") and not poll.get("submit")):
            self._advance(poll, now, "replay")
            return True
        if st.phase == "answer":
            return self._step_answer(st, poll, now)
        if st.phase == "submit":
            return self._step_submit(st, poll, now)
        if st.phase in ("wait", "advancing"):
            return self._step_feedback(st, poll, now)
        return False

    @staticmethod
    def _card_key(poll):
        if poll.get("note"):
            return ("note", poll.get("note"))
        question = poll.get("question") or {}
        if not question and poll.get("already_answered"):
            return ("feedback", bool(poll.get("advance")))
        return ("card", question.get("signature") or question.get("text"))

    def _advance(self, poll, now, kind):
        result = self._click_action("advance")
        self.pending_advance = (self._card_key(poll), kind, now, 1)
        if not result.get("ok"):
            self.event("Continue did not register. Checking the card again.", "warn")
        else:
            self.event("Pressed Continue on a note." if kind == "note" else
                       "Pressed Next question." if kind == "group" else "Pressed Continue.")

    def _check_advance(self, poll, now):
        """Count a transition once, even if Firefox reported a no-op click."""
        key, kind, at, tries = self.pending_advance
        if self._card_key(poll) != key:
            self.pending_advance = None
            signature = self.current.signature if self.current else None
            self.current = None
            if kind == "note":
                self.event("Continued past the note.", "ok")
            elif signature and signature in self.counted:
                self.event("Continued past the reviewed answer.")
            else:
                if signature:
                    self.counted.add(signature)
                self.totals.answered += 1
                self.event(f"Moved on ({self.totals.answered} answered"
                           + (f"/{self.total_questions}" if self.total_questions else "")
                           + ").", "ok")
            return False
        if now - at >= 4:
            if tries >= 3:
                raise JobError("The card did not change after Continue.", "advance_stuck")
            if (poll.get("advance") or {}).get("enabled") and not poll.get("submit"):
                self.event("Card unchanged. Retrying Continue.", "warn")
                if tries == 1:
                    self.page.call("click", "advance", default={})
                else:
                    self._click_action("advance")
            self.pending_advance = (key, kind, now, tries + 1)
        return True

    def _click_option(self, index: int, attempt: int = 1) -> bool:
        """Native WebDriver click first (trusted), synthetic DOM click second."""
        try:
            if self.page.native_click_option(index, attempt):
                return True
        except Exception:  # noqa: BLE001 - fall through to the DOM click
            pass
        result = self.page.call("clickOption", index, default={}) or {}
        return bool(result.get("ok"))

    def _click_action(self, action: str) -> dict:
        try:
            if self.page.native_click(action):
                return {"ok": True, "label": action, "native": True}
        except Exception:  # noqa: BLE001
            pass
        result = self.page.call("click", action, default={}) or {}
        return result if isinstance(result, dict) else {"ok": False}

    def _ensure_answer(self, st: QuestionState) -> None:
        if st.answer:
            return
        cached = self.cache.get(st.signature)
        if cached:
            st.answer = cached
            st.chosen = list(cached.get("indices") or [])
            self.event("Using the cached answer for this question.", "info")
            return
        if not self.llm.configured():
            raise JobError("No model key configured. Open Settings, add the key, try again.",
                           "not_configured")
        system, user = answers.build_prompt(self.video_title, st.text, st.options)
        self.totals.asked += 1
        self.event("Asking the model…", "info")
        try:
            raw = self.llm.complete(system, user)
        except LlmError as exc:
            raise JobError(f"Model call failed: {exc}", exc.code) from exc
        parsed = answers.parse_json_loose(raw)
        if parsed is None:
            raise JobError(f"The model did not return JSON: {raw[:160]}", "bad_response")
        answer = answers.coerce_answer(parsed, st.options)
        if not answer["indices"] and not answer["text"]:
            raise JobError("The model returned an empty answer.", "bad_response")
        if not answer["indices"] and st.options and answer.get("text"):
            best, best_score = -1, 0.0
            for i, opt in enumerate(st.options):
                score = answers.similarity(answer["text"], opt)
                if score > best_score:
                    best, best_score = i, score
            if best >= 0 and best_score >= 0.3:
                answer["indices"] = [best]
                self.event(
                    f"Model paraphrased the answer; closest option is "
                    f"“{answers.clean_choice(st.options[best])[:60]}” "
                    f"({round(best_score * 100)}% similar).", "warn")
        st.answer = answer
        st.chosen = list(answer["indices"])
        self.cache[st.signature] = answer
        label = answer["text"] or ", ".join(str(i) for i in answer["indices"])
        conf = answer.get("confidence")
        self.event(
            f"Model picked “{label}”" + (f" ({round(conf * 100)}% confident)" if conf else "") + ".",
            "info")

    def _step_answer(self, st: QuestionState, poll: dict, now: float) -> bool:
        l = self.limits
        if not st.options:
            # Free response: type the model's text, then submit.
            if not st.answer.get("text"):
                raise JobError("Free-response question but the model gave no text.", "no_answer")
            # Edpuzzle mounts the answer box when the player pauses at the
            # question; give the player a moment to actually stop first.
            pause_deadline = time.time() + 20
            while time.time() < pause_deadline:
                self.check_stop()
                now_poll = self.page.poll(None) or {}
                video = self.page.video_state() or now_poll.get("video") or {}
                if video.get("paused") or now_poll.get("already_answered"):
                    break
                time.sleep(0.5)
            filled = {}
            for _ in range(10):
                filled = self.page.call("fillText", st.answer["text"], default={}) or {}
                if filled.get("ok"):
                    break
                # The card (and its editor) can render after the pause; re-poll
                # so the next attempt sees it.
                time.sleep(1.0)
                self.page.poll(None)
            if filled.get("ok"):
                st.phase = "submit"
                st.last_action = now
                self.event("Typed the answer into the response box.", "info")
                return True
            raise JobError(f"Could not type into the response box ({filled.get('reason')}).",
                           "no_input")

        if not st.chosen:
            raise JobError("The model's answer did not match any option on the page.", "no_match")

        selected = poll.get("selected") or []
        pending = [i for i in st.chosen
                   if i >= len(selected) or not selected[i]]
        if not pending:
            st.phase = "submit"
            return False

        index = pending[0]
        attempt = st.select_tries.get(index, 0) + 1
        if attempt > l.select_tries:
            detail = ""
            try:
                detail = json.dumps(self.page.dump_card())[:900]
            except Exception:  # noqa: BLE001
                detail = ""
            raise JobError("The option never registered as selected." + (" " + detail if detail else ""),
                           "select_failed")

        if now - st.last_action < 0.4:
            return False
        st.select_tries[index] = attempt
        st.last_action = now
        if not self._click_option(index, attempt):
            raise JobError("Could not click the option.", "click_failed")
        self.event(f"Selected “{answers.clean_choice(st.options[pending[0]])[:70]}”.", "info")
        return True

    def _step_submit(self, st: QuestionState, poll: dict, now: float) -> bool:
        l = self.limits
        submit = poll.get("submit") or {}
        if not submit:
            feedback = poll.get("feedback")
            if feedback:
                st.phase = "wait"
                st.submitted_at = st.submitted_at or now
                return False
            st.submit_waits += 1
            advance = poll.get("advance") or {}
            selected = poll.get("selected") or []
            ready = (not st.options or (st.chosen and
                     all(i < len(selected) and selected[i] for i in st.chosen)))
            if (st.submit_waits >= 2 and ready and advance.get("enabled")
                    and str(advance.get("label")).strip().lower() == "next question"):
                self._advance(poll, now, "group")
                return True
            if st.submit_waits > l.submit_waits:
                raise JobError("The Submit button never appeared.", "submit_missing")
            return False
        if not submit.get("enabled"):
            st.submit_waits += 1
            if st.submit_waits > l.submit_waits:
                raise JobError("The Submit button never became enabled.", "submit_disabled")
            return False
        if now - st.last_action < l.submit_delay:
            return False

        st.submit_waits = 0
        st.last_action = now
        result = self._click_action("submit")
        if not result.get("ok"):
            raise JobError(f"Could not press Submit ({result.get('reason')}).", "click_failed")
        st.phase = "wait"
        st.submitted_at = now
        self.totals.submitted += 1
        self.event(f"Pressed “{result.get('label', 'Submit')}”.", "ok")
        return True

    def _step_feedback(self, st: QuestionState, poll: dict, now: float) -> bool:
        l = self.limits
        feedback = poll.get("feedback") if st.phase == "wait" else None
        if feedback and feedback.get("kind") == "correct":
            self.totals.correct += 1
            self.event("Edpuzzle marked it correct.", "ok")
            st.phase = "advancing"
        elif feedback and feedback.get("kind") == "incorrect":
            self.totals.wrong += 1
            self.event("Edpuzzle marked it wrong.", "warn")
            if st.retries < l.retries_per_question:
                retry = self._click_action("retry")
                if retry.get("ok"):
                    st.retries += 1
                    st.declined = st.declined + list(st.chosen)
                    remaining = [i for i in range(len(st.options)) if i not in st.declined]
                    st.chosen = remaining[:1]
                    st.phase = "answer"
                    st.select_tries.clear()
                    st.submit_waits = 0
                    st.answer = dict(st.answer)
                    self.event("Retrying with a different option.", "info")
                    return True
            st.phase = "advancing"

        advance = poll.get("advance") or {}
        if advance.get("enabled") and st.phase in ("advancing", "wait"):
            if now - st.last_action < 0.5:
                return False
            st.last_action = now
            self._advance(poll, now, "feedback")
            return True

        if st.submitted_at and now - st.submitted_at > l.feedback_timeout:
            if st.phase != "advancing":
                # No verdict and no button: treat as submitted and move on.
                st.phase = "advancing"
            raise JobError(
                "Submitted, but Edpuzzle showed no verdict and no Continue button.", "no_advance")
        return False
