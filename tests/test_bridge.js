// node --test tests/test_bridge.js
const test = require("node:test");
const assert = require("node:assert/strict");
const visible = { getClientRects: () => [{}], closest: () => null, isConnected: true };
const prompt = { ...visible, innerText: "TRUE/FALSE\nThe temperature is in the correct unit." };
const rows = ["TRUE", "FALSE"].map(innerText => ({
  ...visible, innerText, querySelector: () => ({ type: "checkbox" })
}));
const card = {
  ...visible,
  querySelectorAll(selector) {
    return selector.includes("rich-content-texts") ? [prompt] : rows;
  }
};
global.document = {
  body: { innerText: "" }, getElementById: () => null, querySelector: () => null,
  querySelectorAll: selector => selector.includes("media-interaction-card") ? [card] : []
};
global.EPAI = { scrape: {
  detectForText: () => null, isSelected: () => false,
  findAction: (_, kind) => kind === "advance" ? { enabled: true, label: "Continue" } : null
} };
require("../app/jsvendor/bridge.js");

test("reads visible multiline choices and separates reshuffled answers", () => {
  __EA__.configure({ questions: [{time: 232, text: "TRUE/FALSE The temperature", options: ["TRUE", "FALSE"]}] });
  const first = __EA__.poll(232).question;
  assert.equal(first.text, prompt.innerText);
  assert.deepEqual(first.options, ["TRUE", "FALSE"]);
  rows.reverse();
  assert.notEqual(__EA__.poll(232).question.signature, first.signature);
});

test("notes take priority over an upcoming card", () => {
  document.body.innerText = "Note\nTake notes\nRewatch\nContinue";
  const poll = __EA__.poll(44);
  assert.ok(poll.note);
  assert.equal(poll.question, null);
});

test("distinguishes review scores from question text", () => {
  document.body.innerText = "MULTIPLE-CHOICE QUESTION\n100/100\nFeedback";
  assert.equal(__EA__.poll(44).already_answered, true);
  document.body.innerText = "MULTIPLE-CHOICE QUESTION\nIs 100/100 equal to one?";
  assert.equal(__EA__.poll(44).already_answered, false);
});

test("lesson summary and graded results are distinct", () => {
  document.body.innerText = "Another lesson down!\nRetry lesson\nSubmit";
  assert.equal(__EA__.poll(null).summary, true);
  document.body.innerText = "Video completed\n100%\nAttempts\n1\nCorrect responses\n7/8\nGrade\n88 out of 100";
  const poll = __EA__.poll(null);
  assert.ok(poll.results);
  assert.deepEqual(poll.score, { correct: 7, wrong: 1 });
});
