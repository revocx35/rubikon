/*
 * bridge.js — the page-side API that the Python driver calls over Marionette.
 *
 * Runs in the Edpuzzle page's content sandbox, after jsvendor/shared.js and
 * jsvendor/scrape.js (vendored from edpuzzle_ai). All DOM knowledge lives in
 * those modules; this file only exposes them as a small, JSON-serialisable
 * command surface, so the Python side never needs a selector.
 */
(function (root) {
  "use strict";
  var EPAI = root.EPAI;
  if (!EPAI || !EPAI.scrape) return;
  var S = (root.__EA__ = root.__EA__ || { v: 1 });

  S.draft = null;
  S.quiz = { questions: [] };
  S.settings = null;

  function optionTexts(d) {
    return (d && d.options ? d.options : []).map(function (o) { return o.text; });
  }

  function brief(d) {
    if (!d) return null;
    return { text: d.text, options: optionTexts(d), signature: d.signature || "",
             el: !!(d.el && d.el.isConnected) };
  }

  function videoEl() {
    try {
      return root.document.querySelector("video");
    } catch (e) {
      return null;
    }
  }

  function videoState() {
    var v = videoEl();
    if (!v) return null;
    return {
      t: Number(v.currentTime) || 0,
      d: Number(v.duration) || 0,
      paused: !!v.paused,
      ended: !!v.ended,
      rate: Number(v.playbackRate) || 1
    };
  }

  /** Pick the current question: API list at the playhead first, DOM second. */
  /**
   * A free-response card found from the DOM alone, for when Edpuzzle's question
   * list is unavailable: an editor inside a question-ish container, with the
   * card's own text as the prompt.
   */
  function detectEditorCard() {
    var doc = root.document;
    var eds;
    try {
      eds = doc.querySelectorAll('textarea,[contenteditable="true"],[role="textbox"],.ProseMirror');
    } catch (e) {
      return null;
    }
    for (var i = 0; i < eds.length; i += 1) {
      var ed = eds[i];
      if (ed.closest && ed.closest("#epai-root")) continue;
      if (ed.disabled || ed.readOnly) continue;
      var r = ed.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      var card = null;
      var node = ed.parentElement;
      for (var up = 0; up < 8 && node && node !== doc.body; up += 1) {
        var marks = String(node.className || "") + " " +
          String(node.getAttribute ? (node.getAttribute("role") || "") : "");
        if (/(question|quiz|modal|overlay|dialog)/i.test(marks)) { card = node; break; }
        node = node.parentElement;
      }
      if (!card) card = ed.closest("section,form") || ed.parentElement;
      if (!card) continue;
      var text = "";
      try {
        var clone = card.cloneNode(true);
        var inner = clone.querySelectorAll("textarea,[contenteditable],[role=\"textbox\"]");
        for (var k = 0; k < inner.length; k += 1) inner[k].textContent = "";
        text = String(clone.textContent || "").replace(/\s+/g, " ").trim();
      } catch (e) {
        text = "";
      }
      text = text.replace(/\b(submit|submit answers for review|continue|finish|check|try again|rewatch)\b/gi, " ")
                 .replace(/\s+/g, " ").trim().slice(0, 400);
      if (text.length < 6) continue;
      return { text: text, options: [], el: card, signature: "editor:" + EPAI.key(text) };
    }
    return null;
  }

  // Edpuzzle can split prompts across paragraphs. A normalized API prompt
  // then differs from textContent, which joins those paragraphs without spaces.
  var choiceRow = '[data-test-id^="choice-"]:not([data-test-id="choice-content"])';

  function visibleChoiceCard() {
    var cards = root.document.querySelectorAll('[data-test-id="media-interaction-card"]');
    for (var card of cards) {
      if (!card.getClientRects().length || card.closest("#epai-root")) continue;
      var prompt = Array.from(card.querySelectorAll('[data-test-id="rich-content-texts"]'))
        .filter(function (el) { return !el.closest(choiceRow) && el.getClientRects().length; })
        .map(function (el) { return el.innerText.trim(); }).join(" ").trim();
      if (!prompt) continue;
      var options = Array.from(card.querySelectorAll(choiceRow))
        .filter(function (row) {
          return row.getClientRects().length && row.querySelector('input[type="checkbox"],input[type="radio"]');
        })
        .map(function (row) { return { text: row.innerText.trim(), el: row }; });
      if (options.length < 2 || options.some(function (o) { return !o.text; })) continue;
      // Edpuzzle shuffles rows on reload. Include their order in the cache key.
      return { text: prompt, options: options, el: card,
               signature: "rows:" + JSON.stringify([prompt].concat(optionTexts({ options: options }))) };
    }
    return null;
  }

  function pick(timeHint) {
    var questions = (S.quiz && S.quiz.questions) || [];
    var t = Number(timeHint);
    if (questions.length && isFinite(t)) {
      var near = questions.filter(function (q) {
        return q.time != null && Math.abs(q.time - t) <= 8;
      });
      for (var i = 0; i < near.length; i += 1) {
        var q = near[i];
        var texts = q.options || [];
        var found = null;
        if (texts.length >= 2) {
          try {
            found = EPAI.scrape.detectForText(q.text, texts);
          } catch (e) {
            found = null;
          }
        }
        if (!found && texts.length === 0) {
          // Open-ended question: no options to match, so anchor it by prompt.
          try {
            found = EPAI.scrape.detectByPrompt(q.text);
          } catch (e) {
            found = null;
          }
        }
        if (found) {
          found.text = found.text || q.text;
          found.signature = "api:" + (q.id || EPAI.key(q.text));
          return found;
        }
      }
    }
    var visible = visibleChoiceCard();
    if (visible) return visible;
    var fromDom = null;
    try {
      fromDom = EPAI.scrape.detect();
    } catch (e) {
      fromDom = null;
    }
    if (fromDom) return fromDom;
    try {
      return detectEditorCard();
    } catch (e) {
      return null;
    }
  }

  /** One poll: everything the driver needs, in a single round trip. */
  /**
   * The container that holds the question text. Used when there is no card
   * element (an answered card has no options and no editor to anchor on).
   */
  function promptScope(d) {
    if (d && d.el && d.el.isConnected) return d.el;
    var needle = d && d.text ? EPAI.key(d.text).slice(0, 40) : "";
    if (!needle) return root.document.body;
    var nodes = root.document.querySelectorAll("div,section,main,article");
    var best = null;
    for (var i = 0; i < nodes.length; i += 1) {
      var el = nodes[i];
      if (el.closest && el.closest("#epai-root")) continue;
      var t = String(el.textContent || "");
      if (t.length > 12000) continue;
      if (EPAI.key(t).indexOf(needle) < 0) continue;
      if (!best || t.length < best.len) best = { el: el, len: t.length };
    }
    if (best) {
      if (d) d.el = best.el;
      return best.el;
    }
    return root.document.body;
  }

  /** The bundled extension's panel floats over the card; hide it while the app drives. */
  function hideExtensionUi() {
    try {
      var panel = root.document.getElementById("epai-root");
      if (panel) panel.style.setProperty("display", "none", "important");
      var bubble = root.document.getElementById("epai-bubble");
      if (bubble) bubble.style.setProperty("display", "none", "important");
    } catch (e) { /* ignore */ }
  }

  function lessonSummary(text) {
    return /another lesson down/i.test(text) &&
      /answers summary|retry lesson|want another chance/i.test(text);
  }

  S.poll = function (timeHint) {
    hideExtensionUi();
    var body = String(root.document.body && root.document.body.innerText || "");
    // Notes may share a timestamp with a question. Ignore the upcoming API
    // prompt until the actual input card has replaced the note.
    var note = /(?:^|\n)\s*Note\s*(?:\n|$)/i.test(body) &&
      /\bRewatch\b/i.test(body) &&
      !Array.from(root.document.querySelectorAll(
        'input[type="radio"],input[type="checkbox"],textarea,[contenteditable="true"],[role="textbox"]'
      )).some(function (el) {
        return !el.closest("#epai-root") && el.getClientRects().length;
      });
    var summary = lessonSummary(body);
    var responses = body.match(/correct responses\s*(\d+)\s*\/\s*(\d+)/i);
    var results = /video completed\s*100\s*%/i.test(body) &&
      /attempts\s*[1-9]\d*/i.test(body) && /\bgrade\b/i.test(body);
    var score = summary && body.match(/(\d+)\s+correct(?:,?\s+(\d+)\s+incorrect)?/i);
    var d = note || summary ? null : pick(timeHint);
    S.draft = d;
    var selected = [];
    if (d && d.options) {
      selected = d.options.map(function (o) {
        if (!o.el) return false;
        // Read the same row that markOptions targets, even when the text
        // matcher returned a descendant next to the checkbox.
        var row = o.el.closest(choiceRow) || o.el;
        return EPAI.scrape.isSelected(row);
      });
    }
    var submit = null;
    var advance = null;
    {
      // Buttons matter even when no question is detected: after a submit the
      // card stops matching but its Continue is the way forward.
      var scope = promptScope(d || { text: "", el: null });
      var s = EPAI.scrape.findAction(scope, "submit", { depth: 14, enabledOnly: false });
      if (s) submit = { label: s.label, enabled: !!s.enabled };
      var a = EPAI.scrape.findAction(scope, "advance", { depth: 14, enabledOnly: false });
      if (a) advance = { label: a.label, enabled: !!a.enabled };
    }
    var fb = null;
    try {
      var f = EPAI.scrape.findFeedback();
      if (f) fb = { kind: f.kind, text: f.text };
    } catch (e) {
      fb = null;
    }
    var fin = null;
    try {
      fin = EPAI.scrape.findDocumentAction("finish");
    } catch (e) {
      fin = null;
    }
    // A replayed question is read-only: Edpuzzle renders the old feedback and
    // disables the inputs, so nothing can be selected any more.
    // Grouped feedback replays the choices with a score and navigation
    // controls, sometimes without disabled inputs or a feedback element.
    var scored = !submit && advance && advance.enabled &&
      /(?:multiple.choice|open.ended)\s+question\s*\d{1,3}\s*\/\s*100\b/i.test(body);
    var alreadyAnswered = false;
    var locked = false;
    try {
      var doc = root.document;
      var fbNode = doc.querySelector('[data-test-id="feedback-content"]');
      // An empty feedback node is a leftover from the previous card, not a verdict.
      alreadyAnswered = !!(fbNode && String(fbNode.textContent || "").trim().length > 0);
      var inputs = Array.from(doc.querySelectorAll('input[type="radio"],input[type="checkbox"]'))
        .filter(function (el) {
          return !el.closest("#epai-root") && el.parentElement.getClientRects().length;
        });
      if (inputs.length && advance && !submit) {
        locked = true;
        for (var k = 0; k < inputs.length; k += 1) {
          if (!inputs[k].disabled && inputs[k].getAttribute("aria-disabled") !== "true") {
            locked = false;
            break;
          }
        }
      }
      // Open-ended questions have no options at all; their answered state shows
      // the submitted answer ("TO BE GRADED"/"YOUR ANSWER") instead.
      if (!alreadyAnswered && !locked) {
        var bodyText = String((doc.body && doc.body.innerText) || "");
        if (/TO BE GRADED|YOUR ANSWER|CORRECT ANSWER/i.test(bodyText)) {
          alreadyAnswered = true;
        }
      }
    } catch (e) { /* ignore */ }

    return {
      results: results,
      completed: results || /(?:^|\n)\s*(?:assignment submitted|you.ve submitted (?:this|the) assignment|turned in|submitted)[.!]?\s*(?:\n|$)/i.test(body),
      summary: summary,
      score: results && responses ?
        { correct: Number(responses[1]), wrong: Number(responses[2]) - Number(responses[1]) } :
        score ? { correct: Number(score[1]), wrong: Number(score[2] || 0) } : null,
      note: note ? body.split(/(?:^|\n)\s*Note\s*\n/i).pop().slice(0, 160) || true : false,
      already_answered: !!scored || alreadyAnswered || locked,
      url: String(root.location && root.location.href || ""),
      title: String(root.document.title || ""),
      question: brief(d),
      selected: selected,
      submit: submit,
      advance: advance,
      feedback: fb,
      finish: fin ? { label: fin.label } : null,
      video: videoState(),
      body: body.slice(0, 300)
    };
  };

  S.configure = function (quiz) {
    if (quiz && Array.isArray(quiz.questions)) S.quiz = quiz;
    return S.quiz.questions.length;
  };

  S.clickOption = function (index) {
    var d = S.draft;
    if (!d || !d.options || !d.options[index]) return { ok: false, reason: "no option" };
    var el = d.options[index].el;
    if (!el || !el.isConnected) return { ok: false, reason: "option not on the page" };
    return { ok: EPAI.scrape.clickElement(el) };
  };

  S.click = function (what) {
    var d = S.draft;
    var scope = d ? promptScope(d) : root.document.body;
    var found = null;
    if (what === "submit") {
      found = scope ? EPAI.scrape.findAction(scope, "submit", { depth: 14, enabledOnly: false }) : null;
    } else if (what === "advance") {
      found = scope ? EPAI.scrape.findAction(scope, "advance", { depth: 14, enabledOnly: false }) : null;
    } else if (what === "finish") {
      found = EPAI.scrape.findDocumentAction("finish");
    } else if (what === "retry") {
      found = scope ? EPAI.scrape.findAction(scope, "retry", { depth: 14, enabledOnly: false }) : null;
    }
    if (!found) return { ok: false, reason: "not found" };
    if (!found.enabled) return { ok: false, reason: "disabled", label: found.label };
    var clicked = EPAI.scrape.clickElement(found.el);
    return { ok: clicked, label: found.label };
  };

  S.fillText = function (text) {
    // The card renders a moment after the player pauses: re-pick if the draft
    // has no element yet, so the editor can be found once it exists.
    if (!S.draft || !S.draft.el) {
      var fresh = pick(null);
      if (fresh) S.draft = fresh;
    }
    var d = S.draft;
    var scope = d && d.el ? d.el : root.document.body;
    var input = EPAI.scrape.findTextInput(scope);
    if (!input) return { ok: false, reason: "no input" };
    var current = EPAI.scrape.readTextValue(input);
    if (current && current.trim()) return { ok: true, already: true };
    return { ok: EPAI.scrape.setTextValue(input, String(text || "")) };
  };

  /** Start or resume playback from a real click/gesture context. */
  S.play = function () {
    var v0 = videoEl();
    // Never poke a play control while the media is running: .ytp-play-button
    // is a toggle, so a stray click pauses the film and the job stalls.
    if (v0 && !v0.paused && !v0.ended) return { ok: true, already: true };
    if (v0 && (v0.ended || (v0.duration && v0.currentTime >= v0.duration - 1.5))) {
      return { ok: false, reason: "the video has ended" };
    }
    var selectors = ['[aria-label*="play" i]', 'button[title*="play" i]', '.ytp-large-play-button',
                     '.ytp-play-button', '[data-testid*="play" i]', '.vjs-big-play-button'];
    for (var i = 0; i < selectors.length; i += 1) {
      var btn = root.document.querySelector(selectors[i]);
      if (!btn) continue;
      var r = btn.getBoundingClientRect();
      if (!r || r.width <= 0 || r.height <= 0) continue;
      try { btn.click(); } catch (e) { /* ignore */ }
      var vv = videoEl();
      if (vv) { vv.muted = true; try { vv.play(); } catch (e) { /* ignore */ } }
      return { ok: true, via: selectors[i] };
    }
    var v = videoEl();
    if (!v) return { ok: false, reason: "no video in this document" };
    if (!v.paused && !v.ended) return { ok: true, already: true };
    v.muted = true;
    var played = false;
    try {
      var p = v.play();
      if (p && typeof p.catch === "function") p.catch(function () {});
      played = true;
    } catch (e) {
      played = false;
    }
    try {
      v.click();
    } catch (e) { /* ignore */ }
    return { ok: played, paused: !!v.paused, t: Number(v.currentTime) || 0 };
  };

  S.hasVideo = function () {
    return !!videoEl();
  };

  /* ---- element marking, so the driver can issue real WebDriver clicks ---- */

  function clearMarks(name) {
    root.document.querySelectorAll("[" + name + "]").forEach(function (el) {
      el.removeAttribute(name);
    });
  }

  S.markOptions = function () {
    clearMarks("data-ea-opt");
    clearMarks("data-ea-input");
    var d = S.draft;
    if (!d || !d.options) return 0;
    var n = 0;
    d.options.forEach(function (o, i) {
      if (!o.el || !o.el.isConnected) return;
      // Edpuzzle's answer rows carry data-test-id="choice-<id>" and hold a
      // styled radio. Climb to the row so every option is addressed the same
      // way, and mark the radio itself: the row's own click does nothing.
      var row = o.el;
      if (o.el.closest) {
        var found = o.el.closest(choiceRow);
        if (found) row = found;
      }
      o.el = row;
      var input = row.querySelector && row.querySelector('input[type="radio"],input[type="checkbox"]');
      try {
        row.setAttribute("data-ea-opt", String(i));
        if (input) input.setAttribute("data-ea-input", String(i));
        n += 1;
      } catch (e) { /* ignore */ }
    });
    return n;
  };

  /** Edpuzzle's own progress figure on the assignment page ("Progress 100%"). */
  S.pageState = function () {
    var text = String((root.document.body && root.document.body.innerText) || "");
    var m = /Progress\s*[^\d]{0,20}(\d{1,3})\s*%/i.exec(text);
    var hasVideo = !!videoEl();
    return {
      percent: m ? Number(m[1]) : null,
      resume: !hasVideo && /\bResume\b/i.test(text),
      onOverview: !hasVideo,
      summary: lessonSummary(text),
    };
  };

  S.markAction = function (what) {
    clearMarks("data-ea-act");
    var d = S.draft;
    var scope = d ? promptScope(d) : root.document.body;
    var found = null;
    if (what === "submit") found = EPAI.scrape.findAction(scope, "submit", { depth: 14, enabledOnly: false });
    else if (what === "advance") found = EPAI.scrape.findAction(scope, "advance", { depth: 14, enabledOnly: false });
    else if (what === "retry") found = EPAI.scrape.findAction(scope, "retry", { depth: 14, enabledOnly: false });
    else if (what === "finish") found = EPAI.scrape.findDocumentAction("finish");
    if (!found || !found.el) return false;
    try {
      found.el.scrollIntoView({ block: "center", inline: "center" });
    } catch (e) { /* ignore */ }
    try {
      found.el.setAttribute("data-ea-act", what);
      return !!(found.enabled === undefined ? true : found.enabled);
    } catch (e) {
      return false;
    }
  };

  /** Compact snapshot of the card, logged when the option click does not take. */
  S.dumpCard = function () {
    var d = S.draft;
    var out = { question: d ? String(d.text).slice(0, 100) : null, options: [], buttons: [] };
    if (d && d.options) {
      out.options = d.options.map(function (o) {
        if (!o.el) return { text: String(o.text).slice(0, 40), el: false };
        return {
          text: String(o.text).slice(0, 40),
          connected: o.el.isConnected,
          tag: o.el.tagName,
          cls: String(o.el.className || "").slice(0, 40),
          ariaChecked: o.el.getAttribute("aria-checked"),
          ariaPressed: o.el.getAttribute("aria-pressed"),
          input: (function () {
            var i = o.el.querySelector && o.el.querySelector("input");
            return i ? { type: i.type, checked: i.checked } : null;
          })(),
          parent: o.el.parentElement ? {
            tag: o.el.parentElement.tagName,
            cls: String(o.el.parentElement.className || "").slice(0, 30),
            role: o.el.parentElement.getAttribute("role")
          } : null
        };
      });
    }
    var scope = d && d.el ? (d.el.parentElement || d.el) : root.document.body;
    var btns = scope ? scope.querySelectorAll('button,[role="button"]') : [];
    for (var i = 0; i < btns.length && i < 10; i += 1) {
      if (btns[i].closest && btns[i].closest("#epai-root")) continue;
      var br = btns[i].getBoundingClientRect();
      var bcs = getComputedStyle(btns[i]);
      out.buttons.push({
        text: String(btns[i].innerText || "").trim().slice(0, 24),
        disabled: btns[i].disabled === true,
        ariaDisabled: btns[i].getAttribute("aria-disabled"),
        disabledAttr: btns[i].getAttribute("disabled"),
        visible: !!br && br.width > 0 && br.height > 0,
        w: br ? Math.round(br.width) : 0,
        h: br ? Math.round(br.height) : 0,
        pointerEvents: bcs ? bcs.pointerEvents : null,
        opacity: bcs ? bcs.opacity : null,
        scrapeVisible: (function () { try { return EPAI.scrape.isVisible(btns[i]); } catch (e) { return "err"; } })(),
        top: br ? Math.round(br.top) : null,
        bottom: br ? Math.round(br.bottom) : null,
        inCardScope: (function () {
          try { return !!(d && d.el && d.el.contains(btns[i])); } catch (e) { return null; }
        })()
      });
    }
    return out;
  };

  /** Open the player from the assignment overview ("Resume" / the video tile). */
  S.enterPlayer = function () {
    var doc = root.document;
    var wanted = /^(resume|start|start assignment|start activity|begin|continue|play|watch)$/i;
    var nodes = doc.querySelectorAll("button,a,[role=\"button\"]");
    for (var i = 0; i < nodes.length; i += 1) {
      var el = nodes[i];
      if (el.closest && el.closest("#epai-root")) continue;
      var text = String(el.innerText != null ? el.innerText : el.textContent || "").trim();
      if (!text || text.length > 20 || !wanted.test(text)) continue;
      var r = el.getBoundingClientRect();
      if (!r || r.width <= 0 || r.height <= 0) continue;
      try {
        el.click();
        return { ok: true, via: "button:" + text.toLowerCase() };
      } catch (e) { /* try the next one */ }
    }
    var thumb = doc.querySelector('[class*="thumbnail" i],[class*="preview" i],' +
      '[class*="media-card" i],img[src*="youtube"],img[src*="cloudfront"]');
    if (thumb && (!thumb.closest || !thumb.closest("#epai-root"))) {
      var target = (thumb.closest && thumb.closest('a,button,[role="button"]')) || thumb;
      try {
        target.click();
        return { ok: true, via: "thumbnail" };
      } catch (e) { /* ignore */ }
    }
    var play = doc.querySelector('[aria-label*="play" i],.ytp-large-play-button');
    if (play) {
      try {
        play.click();
        return { ok: true, via: "play-control" };
      } catch (e) { /* ignore */ }
    }
    return { ok: false, reason: "no start or resume control on this page" };
  };

  S.loginWall = function () {
    var doc = root.document;
    var href = String((root.location && root.location.href) || "");
    if (/\/(login|signin|sign-in|auth)(\/|\?|$)/i.test(href)) return true;
    if (/accounts\.google\.com/.test(href)) return true;
    try {
      // A visible password field is the reliable signal: Edpuzzle's login page
      // has no /login in the URL, and its text is cut off in the viewport.
      var pw = doc && doc.querySelector('input[type="password"]');
      if (pw && (pw.offsetParent !== null || pw.getClientRects().length > 0)) return true;
      var email = doc && doc.querySelector('input[type="email"], input[name="identifier"]');
      if (email && (email.offsetParent !== null || email.getClientRects().length > 0)) return true;
    } catch (e) { /* ignore */ }
    var text = String((doc && doc.body && doc.body.innerText) || "").slice(0, 4000);
    if (/sign in with google|log in with google|continue with google|forgot your password|don't have an account/i.test(text)) {
      return true;
    }
    return false;
  };

  S.ready = function () {
    return !!(root.document && root.document.body);
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
