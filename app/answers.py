"""Answer parsing and option matching — the Python port of shared.js.

The browser side does the DOM work; this module turns whatever the model
returned into a stable answer object and maps free text onto option indices.
Kept dependency-free so it is unit-testable without a browser.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Iterable, Optional

SYSTEM_PROMPT = (
    "You are a precise quiz-solving assistant inside a browser automation tool. "
    "You receive one question from an educational video, its answer options (if any), "
    "the video title and the moment it was asked. Choose the answer that is correct. "
    "If the question is a comprehension question about the video and you cannot see the "
    "video, use the question wording and general knowledge. Do not invent a scene. "
    "Reply with JSON only. No markdown fences, no commentary outside the JSON object."
)

_SCHEME = re.compile(r"^```(?:json)?\s*", re.M)
_FENCE = re.compile(r"\s*```$", re.M)


def norm(text: Any) -> str:
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    s = s.replace("\u00a0", " ").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "")
    return re.sub(r"\s+", " ", s).strip()


def key(text: Any) -> str:
    s = norm(text).lower()
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def tokens(text: Any) -> list[str]:
    return [t for t in key(text).split(" ") if t]


def similarity(a: Any, b: Any) -> float:
    A, B = set(tokens(a)), set(tokens(b))
    if not A or not B:
        return 0.0
    inter = len(A & B)
    return inter / (len(A) + len(B) - inter)


def clean_choice(text: Any) -> str:
    """Drop the "A." / "Option C:" prefixes some players put inside the label."""
    t = norm(text)
    return norm(re.sub(r"^(?:option\s+)?([A-H])[).:\-]\s+", "", t, flags=re.IGNORECASE))


def match_option(answer: Any, options: Iterable[str]) -> int:
    """Map a free-text answer onto one option index, or -1."""
    options = list(options or [])
    if not answer or not options:
        return -1
    a = norm(answer)
    if not a:
        return -1

    letter = re.match(r"^(?:option\s+)?([a-h])(?:\s*[).:\-]|\s*$)", a, re.IGNORECASE)
    if letter:
        idx = ord(letter.group(1).lower()) - ord("a")
        if 0 <= idx < len(options):
            return idx

    ka = key(a)
    if not ka:
        return -1
    for i, opt in enumerate(options):
        if key(opt) == ka:
            return i

    contained = []
    for i, opt in enumerate(options):
        ko = key(opt)
        if not ko:
            continue
        if len(ka) >= 4 and (ka in ko or ko in ka):
            contained.append(i)
    if len(contained) == 1:
        return contained[0]

    best, best_score = -1, 0.0
    for i, opt in enumerate(options):
        score = similarity(a, opt)
        if score > best_score:
            best, best_score = i, score
    return best if best_score >= 0.6 else -1


def parse_json_loose(text: Any) -> Optional[dict]:
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    s = _FENCE.sub("", _SCHEME.sub("", s)).strip()

    def attempt(candidate: str):
        try:
            return json.loads(candidate)
        except Exception:
            return None

    out = attempt(s)
    if out is not None:
        if isinstance(out, list):
            out = out[0] if out else None
        return out if isinstance(out, dict) else {"answer_text": str(out)}

    first, last = s.find("{"), s.rfind("}")
    if first >= 0 and last > first:
        chunk = s[first:last + 1]
        out = attempt(chunk)
        if out is None:
            out = attempt(re.sub(r",\s*([}\]])", r"\1", chunk))
        if isinstance(out, dict):
            return out

    a_first, a_last = s.find("["), s.rfind("]")
    if a_first >= 0 and a_last > a_first:
        out = attempt(s[a_first:a_last + 1])
        if isinstance(out, list) and out and isinstance(out[0], dict):
            return out[0]
    return None


def as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        return int(value)
    return None


def coerce_answer(parsed: Any, options: Iterable[str]) -> dict:
    """Normalise a model reply into {indices, text, explanation, confidence}."""
    options = list(options or [])
    out = {"indices": [], "text": "", "explanation": "", "confidence": None}
    if not isinstance(parsed, dict):
        return out

    idx: list[int] = []

    def push(value: Any) -> None:
        n = as_int(value)
        if n is not None and 0 <= n < len(options):
            idx.append(n)

    push(parsed.get("answer_index"))
    for field in ("answer_indices", "answer_indexes", "correct_indices", "answers"):
        value = parsed.get(field)
        if isinstance(value, list):
            for item in value:
                push(item)

    texts = []
    for field in ("answer_text", "answer", "choice"):
        value = parsed.get(field)
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, list):
            texts.extend([v for v in value if isinstance(v, str)])

    plain = ""
    for candidate in texts:
        t = norm(candidate)
        if not t:
            continue
        matched = match_option(t, options)
        if matched >= 0:
            idx.append(matched)
        elif not plain:
            plain = t

    out["indices"] = sorted(set(idx))
    if not out["indices"] and len(options) == 1:
        out["indices"] = [0]
    if out["indices"]:
        out["text"] = clean_choice(options[out["indices"][0]])
    else:
        out["text"] = plain

    out["explanation"] = norm(parsed.get("explanation") or parsed.get("reasoning") or parsed.get("reason") or "")

    confidence = parsed.get("confidence")
    try:
        conf = float(confidence)
    except (TypeError, ValueError):
        conf = None
    if conf is not None:
        out["confidence"] = min(1.0, max(0.0, conf / 100 if conf > 1 else conf))
    return out


def format_time(seconds: Any) -> str:
    try:
        n = float(seconds)
    except (TypeError, ValueError):
        return "0:00"
    if n < 0 or n != n:
        return "0:00"
    return f"{int(n // 60)}:{int(n % 60):02d}"


def build_prompt(title: str, question: str, options: list[str], at: Any = None) -> tuple[str, str]:
    lines = []
    if title:
        lines.append(f"VIDEO TITLE: {title}")
    if at is not None:
        lines.append(f"QUESTION TIMESTAMP: {format_time(at)}")
    lines.append("")
    lines.append("QUESTION:")
    lines.append(question or "(missing)")
    if options:
        lines.append("")
        lines.append("OPTIONS:")
        for i, opt in enumerate(options):
            lines.append(f"{i}) {clean_choice(opt)}")
        lines.append("")
        lines.append("Reply with JSON only:")
        lines.append('{"answer_indices":[0],"confidence":0.0}')
        lines.append("Use zero-based indexes into OPTIONS. Include every correct index when "
                     "multiple answers are requested. Otherwise use exactly one index. "
                     "Confidence is between 0 and 1. Omit option text and explanations.")
    else:
        lines.append("")
        lines.append("This is a free-response question. Write a concise answer (1-3 sentences) a "
                     "student could type.")
        lines.append("")
        lines.append("Reply with JSON only:")
        lines.append('{"answer_indices":[],"answer_text":"your answer",'
                     '"explanation":"1-2 sentences","confidence":0.0}')
    return SYSTEM_PROMPT, "\n".join(lines)
