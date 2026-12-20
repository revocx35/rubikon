/* Rubikon — General tab. Homework list, review findings, finished-file upload. */
const $ = (id) => document.getElementById(id);

const state = { timer: null, busy: false, open: new Set(), drafts: {}, focused: "" };

const uploading = new Set();
const draftErrors = new Map();

function snapshotUi() {
  document.querySelectorAll("details[data-k]").forEach((d) => {
    if (d.open) state.open.add(d.getAttribute("data-k"));
    else state.open.delete(d.getAttribute("data-k"));
  });
  document.querySelectorAll("[data-noteinput]").forEach((t) => {
    const k = t.getAttribute("data-noteinput");
    state.drafts[k] = t.value;
    if (document.activeElement === t) state.focused = k;
  });
}

function restoreUi() {
  document.querySelectorAll("details[data-k]").forEach((d) => {
    if (state.open.has(d.getAttribute("data-k"))) d.open = true;
  });
  document.querySelectorAll("[data-noteinput]").forEach((t) => {
    const k = t.getAttribute("data-noteinput");
    if (state.drafts[k]) t.value = state.drafts[k];
    if (state.focused === k) {
      t.focus();
      t.setSelectionRange(t.value.length, t.value.length);
      state.focused = "";
    }
  });
}

function esc(text) {
  return String(text == null ? "" : text)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function fmtWhen(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" });
}

async function api(path, options) {
  const res = await fetch(path, options);
  let body = null;
  try { body = await res.json(); } catch (err) { body = null; }
  if (!res.ok) throw new Error((body && (body.detail || body.error)) || res.statusText);
  return body;
}

/* ---------------------------------------------------------------- classroom */
async function loadClassroom() {
  $("classroomState").textContent = "Reading Classroom through telerouter…";
  $("classroom").innerHTML = "";
  try {
    const done = $("includeDone").checked ? "&include_done=true" : "";
    const data = await api(`/api/general/classroom?days=14&past_days=7${done}`);
    if (!data.ok) {
      $("classroomState").textContent = data.configured
        ? `Could not read Classroom: ${data.error}`
        : "telerouter is not configured — add it in Settings.";
      return;
    }
    $("classroomState").textContent = data.account
      ? `Account ${data.account}. ${data.note || ""}`
      : (data.note || "Classroom answered.");
    if (!data.pages.length) {
      $("classroom").innerHTML = `<p class="hint">Nothing due in this window.</p>`;
      return;
    }
    $("classroom").innerHTML = data.pages.map((page, i) => `
      <details class="classroom-page"${i === 0 ? " open" : ""}>
        <summary>${esc(page.title || page.view || "Classroom")} — <span class="mono">${esc(page.url || "")}</span></summary>
        <pre>${esc(page.text || "")}</pre>
      </details>`).join("");
  } catch (err) {
    $("classroomState").textContent = `Could not read Classroom: ${err.message}`;
  }
}

/* ----------------------------------------------------------------- homework */
function reviewBlock(hw) {
  const review = hw.review || {};
  const note = hw.user_note
    ? `<div class="hw-review"><div><strong>You asked for changes:</strong> ${esc(hw.user_note)}</div></div>`
    : "";
  if (!hw.review) return note;
  const problems = review.problems || [];
  const passed = hw.verdict === "pass";
  const items = problems.map((p) => {
    const where = p.where ? `<strong>${esc(p.where)}</strong> — ` : "";
    const fix = p.fix ? ` <em>Fix: ${esc(p.fix)}</em>` : "";
    return `<li>${where}${esc(p.issue)}${fix}</li>`;
  }).join("");
  const notes = review.notes ? `<div>${esc(review.notes)}</div>` : "";
  return `${note}<div class="hw-review${passed ? " pass" : ""}">
    <div>${passed ? "Review passed." : "Review asks for changes."}
      ${hw.review_score != null ? `<span class="score">score ${esc(hw.review_score)}</span>` : ""}</div>
    ${notes}${items ? `<ul>${items}</ul>` : ""}
  </div>`;
}

function changeBox(hw) {
  if (!["submitted", "reviewing", "revise", "ready", "uploaded", "revision_requested"].includes(hw.state)) return "";
  return `<details class="hw-change" data-k="chg:${esc(hw.homework_id)}"${hw.state === "revision_requested" ? " open" : ""}>
    <summary class="hw-meta">Request changes</summary>
    <textarea data-noteinput="chg:${esc(hw.homework_id)}" rows="3" placeholder="Say what should change — e.g. 'Q2 working is wrong, redo it' or 'answers too long, shorten'"></textarea>
    <div class="hw-actions"><button class="small primary" data-send="${esc(hw.homework_id)}">Send to agent</button>
      <span class="hw-meta">It goes back on the next homework run.</span></div>
  </details>`;
}

function actions(hw) {
  const parts = [];
  if (hw.state === "discovered") {
    parts.push(`<button class="primary small" data-queue="${esc(hw.homework_id)}">Add to queue</button>`);
  }
  if (hw.state === "queued") {
    parts.push(`<button class="small ghost" data-dequeue="${esc(hw.homework_id)}">Remove from queue</button>`);
  }
  if (hw.state === "ready" || hw.state === "uploaded") {
    if (hw.has_pdf || hw.finished_file) {
      parts.push(`<button class="primary small" data-finish="${esc(hw.homework_id)}">Mark finished</button>`);
    }
    parts.push(`<input type="file" data-upload="${esc(hw.homework_id)}" title="Optional: replace with your own file"
      accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.md,.docx,.odt,.pptx,.xlsx">`);
    if (hw.state === "uploaded") {
      parts.push(`<a class="small" href="${esc(hw.finished_url)}">Download uploaded file</a>`);
    }
  }
  if (hw.state === "revise" || hw.state === "submitted") {
    parts.push(`<button class="small" data-review="${esc(hw.homework_id)}">Review again</button>`);
  }
  if (hw.has_pdf && hw.course_id && hw.coursework_id && hw.state !== "cancelled") {
    const pending = uploading.has(hw.homework_id);
    const label = hw.draft_at ? "Draft uploaded" : pending ? "Uploading…" : "Upload draft";
    parts.push(`<button class="small" ${pending || hw.draft_at ? "disabled" : ""} data-draft="${esc(hw.homework_id)}" title="Attach this PDF to Classroom's Your work as a draft — it is not turned in">${label}</button>`);
  }
  if (hw.state === "cancelled") {
    parts.push(`<button class="small primary" data-reopen="${esc(hw.homework_id)}">Put back in found</button>`);
  }
  if (hw.state !== "finished" && hw.state !== "cancelled") {
    parts.push(`<button class="small ghost" data-cancel="${esc(hw.homework_id)}">Cancel</button>`);
  }
  return `<div class="hw-actions">${parts.join("")}</div>`;
}

function card(hw) {
  const meta = [hw.course, hw.subject, hw.due_at ? `due ${hw.due_at}` : ""]
    .filter(Boolean).map(esc).join(" · ");
  const stamp = hw.created_at ? `found ${fmtWhen(hw.created_at)}` : "";
  const instructions = hw.instructions
    ? `<details data-k="ins:${esc(hw.homework_id)}"><summary class="hw-meta">Instructions</summary>
        <div class="hw-preview">${esc(hw.instructions)}</div></details>` : "";
  const pdf = hw.has_pdf
    ? `<div class="hw-actions"><a class="small" href="${esc(hw.submission_url)}" target="_blank" rel="noopener">
        Open PDF (${esc(hw.submission_pages)} page${hw.submission_pages === 1 ? "" : "s"})</a>
        <a class="small" href="${esc(hw.submission_url)}" download>Download PDF</a></div>` : "";
  const submission = hw.submission
    ? `<details class="hw-sub" data-k="sub:${esc(hw.homework_id)}"><summary class="hw-meta">${hw.has_pdf ? "Text extracted from the PDF" : "Answer text"}
        <button class="small ghost" type="button" data-copy="${esc(hw.homework_id)}">Copy text</button>
      </summary>
        <div class="hw-preview" data-preview>${esc(hw.submission)}</div></details>` : "";
  return `<article class="hw" data-id="${esc(hw.homework_id)}">
    <div class="hw-head">
      <span class="state ${esc(hw.state)}">${esc(hw.state)}</span>
      <h3>${esc(hw.title)}</h3>
      ${hw.paper ? `<span class="state">paper</span>` : ""}
      ${hw.revision ? `<span class="score">revision ${esc(hw.revision)}/${esc(hw.max_revisions)}</span>` : ""}
    </div>
    <div class="hw-meta">${meta || "no course set"} · ${stamp}</div>
    <div class="hw-body">
      ${hw.page_url ? `<a class="hw-meta" href="${esc(hw.page_url)}" target="_blank" rel="noopener">Open on Classroom</a>` : ""}
      ${reviewBlock(hw)}
      ${instructions}
      ${pdf}
      ${submission}
      ${changeBox(hw)}
      ${actions(hw)}
      <div class="hw-meta" data-note role="status">${hw.draft_at ? "" : esc(draftErrors.get(hw.homework_id))}</div>
    </div>
  </article>`;
}

async function refresh(force) {
  if (!force && document.activeElement?.matches("[data-noteinput]")) return;
  snapshotUi();
  try {
    const data = await api("/api/homework?limit=100");
    const rows = data.homework || [];
    const found = rows.filter((h) => h.state === "discovered");
    const queued = rows.filter((h) => h.state === "queued" || h.state === "revision_requested");
    const rest = rows.filter((h) => h.state !== "discovered" && h.state !== "queued"
      && h.state !== "revision_requested");
    const done = rest.filter((h) => h.state === "finished" || h.state === "cancelled");
    const live = rest.filter((h) => h.state !== "finished" && h.state !== "cancelled");

    $("foundCount").textContent = found.length ? `${found.length} waiting for your OK` : "";
    $("queueCount").textContent = queued.length ? `${queued.length} waiting for the agent` : "";
    $("hwCount").textContent = live.length ? `${live.length} entries` : "";

    $("foundList").innerHTML = found.length
      ? found.map(card).join("")
      : `<p class="hint">Nothing found yet. An agent records Classroom homework here.</p>`;
    $("queueList").innerHTML = queued.length
      ? queued.map(card).join("")
      : `<p class="hint">The queue is empty.</p>`;
    $("hwList").innerHTML = live.length
      ? live.map(card).join("")
      : `<p class="hint">Nothing submitted yet.</p>`;
    $("doneCount").textContent = done.length ? `${done.length}` : "";
    $("doneList").innerHTML = done.length
      ? done.map(card).join("")
      : `<p class="hint">Nothing done yet.</p>`;
    restoreUi();
    bind();
  } catch (err) {
    $("hwList").innerHTML = `<p class="notice err">Could not load homework: ${esc(err.message)}</p>`;
  }
}

function note(id, message, kind) {
  const el = document.querySelector(`.hw[data-id="${id}"] [data-note]`);
  if (!el) return;
  el.textContent = message;
  el.className = "hw-meta " + (kind || "");
}

function note0(id, message, kind) {
  note(id, message, kind);
}

function bind() {
  document.querySelectorAll("[data-queue]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-queue");
      btn.disabled = true;
      note(id, "Adding…");
      try {
        await api(`/api/homework/${id}/queue`, { method: "POST" });
        await refresh(true);
      } catch (err) {
        note(id, err.message);
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll("[data-reopen]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-reopen");
      btn.disabled = true;
      note(id, "Putting it back…");
      try {
        await api(`/api/homework/${id}/reopen`, { method: "POST" });
        await refresh(true);
      } catch (err) {
        note(id, err.message);
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll("[data-dequeue]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-dequeue");
      try {
        await api(`/api/homework/${id}/dequeue`, { method: "POST" });
        await refresh(true);
      } catch (err) {
        note(id, err.message);
      }
    });
  });

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async (ev) => {
      ev.preventDefault();
      const id = btn.getAttribute("data-copy");
      const text = document.querySelector(`.hw[data-id="${id}"] [data-preview]`)?.textContent || "";
      try {
        await navigator.clipboard.writeText(text);
        note(id, "Submission copied.");
      } catch (err) {
        note(id, "Could not copy — select the text instead.");
      }
    });
  });

  document.querySelectorAll("[data-send]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-send");
      const box = btn.closest(".hw-change");
      const note = box?.querySelector("[data-noteinput]")?.value.trim() || "";
      if (!note) {
        note0(id, "Write what should change first.");
        return;
      }
      btn.disabled = true;
      note0(id, "Sending to the agent…");
      try {
        await api(`/api/homework/${id}/request-changes`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ note }),
        });
        state.drafts[`chg:${id}`] = "";
        await refresh(true);
        note0(id, "Sent — the agent picks it up on the next homework run.");
      } catch (err) {
        note0(id, err.message);
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll("[data-draft]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-draft");
      if (uploading.has(id)) return;
      uploading.add(id);
      draftErrors.delete(id);
      btn.disabled = true;
      btn.textContent = "Uploading…";
      note(id, "Uploading to Classroom as a draft…");
      try {
        await api(`/api/homework/${id}/upload-draft`, { method: "POST" });
      } catch (err) {
        draftErrors.set(id, err.message);
      } finally {
        uploading.delete(id);
        await refresh(true);
      }
    });
  });

  document.querySelectorAll("[data-review]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-review");
      btn.disabled = true;
      note(id, "Reviewing…");
      try {
        await api(`/api/homework/${id}/review`, { method: "POST" });
        await refresh(true);
      } catch (err) {
        note(id, err.message);
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll("[data-cancel]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-cancel");
      try {
        await api(`/api/homework/${id}/cancel`, { method: "POST" });
        await refresh(true);
      } catch (err) {
        note(id, err.message);
      }
    });
  });

  document.querySelectorAll("[data-finish]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-finish");
      try {
        await api(`/api/homework/${id}/finish`, { method: "POST" });
        await refresh(true);
      } catch (err) {
        note(id, err.message);
      }
    });
  });

  document.querySelectorAll("[data-upload]").forEach((input) => {
    input.addEventListener("change", async () => {
      const id = input.getAttribute("data-upload");
      if (!input.files || !input.files.length) return;
      const body = new FormData();
      body.append("file", input.files[0]);
      note(id, "Uploading…");
      try {
        await api(`/api/homework/${id}/upload`, { method: "POST", body });
        await refresh(true);
        note(id, "Uploaded — press Mark finished when it is really done.");
      } catch (err) {
        note(id, err.message);
      }
    });
  });
}

$("loadClassroom").addEventListener("click", loadClassroom);
$("includeDone").addEventListener("change", loadClassroom);

state.timer = setInterval(refresh, 5000);
refresh();
