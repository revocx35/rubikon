/* Settings page: model config, MCP token, browser helpers. */
const $ = (id) => document.getElementById(id);

const MASK = "••••••••";

async function api(path, options) {
  const headers = (options && options.body instanceof FormData) ? {} : { "Content-Type": "application/json" };
  const res = await fetch(path, Object.assign({ headers }, options));
  let body = null;
  try { body = await res.json(); } catch (err) { body = null; }
  if (!res.ok) throw new Error((body && (body.detail || body.error)) || res.statusText);
  return body;
}

function say(kind, message) {
  const el = $("result");
  el.hidden = !message;
  el.className = "notice" + (kind ? " " + kind : "");
  el.textContent = message || "";
}

function load(data) {
  $("provider").value = data.llm_provider || "openai";
  $("baseUrl").value = data.llm_base_url || "";
  $("model").value = data.llm_model || "";
  $("maxTokens").value = data.max_tokens || 700;
  $("maxMinutes").value = data.max_minutes || 45;
  $("reviewMinScore").value = data.review_min_score == null ? 78 : data.review_min_score;
  $("maxRevisions").value = data.max_revisions || 6;
  $("reviewMaxTokens").value = data.review_max_tokens || 900;
  $("telerouterUrl").value = data.telerouter_url || "";
  $("telerouterToken").value = "";
  $("telerouterToken").placeholder = data.telerouter_token_set ? data.telerouter_token_masked : "token";
  $("telerouterState").textContent = data.telerouter_token_set
    ? "stored — leave blank to keep it"
    : "no token stored";
  showFonts(data.handwriting_fonts);
  $("telerouterCa").textContent = data.telerouter_ca_sha256
    ? `TLS: pinned to telerouter's CA, sha256 ${data.telerouter_ca_sha256} — compare it with the MCP access page.`
    : "TLS: the CA is fetched and pinned on the first call.";
  $("apiKey").value = "";
  $("apiKey").placeholder = data.llm_api_key_set ? data.llm_api_key_masked : "sk-…";
  $("keyState").textContent = data.llm_api_key_set
    ? "stored — leave blank to keep it"
    : "no key stored";
  $("token").value = data.api_token || "";
  const origin = window.location.origin;
  $("mcpUrl").value = origin + (data.mcp_url || "/mcp/");
  $("snippet").textContent = JSON.stringify({
    mcpServers: {
      "rubikon": {
        type: "http",
        url: origin + (data.mcp_url || "/mcp/"),
        headers: { Authorization: "Bearer " + (data.api_token || "<token>") },
      },
    },
  }, null, 2);
  $("about").textContent = `Rubikon · extension ${data.extension_version || "?"} · ` +
    (data.model_configured ? "model ready" : "model not configured");
}

function showFonts(fonts) {
  $("hwState").textContent = fonts.length
    ? `${fonts.length} of 8 fonts in use`
    : "No fonts uploaded. Paper submissions require at least one font.";
  $("hwFonts").replaceChildren();
  for (const font of fonts) {
    const row = document.createElement("div");
    row.className = "row";
    const label = document.createElement("span");
    label.textContent = font.name;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "small ghost";
    remove.textContent = "Remove";
    remove.setAttribute("aria-label", `Remove ${font.name}`);
    remove.addEventListener("click", () => changeFonts(font.id));
    row.append(label, remove);
    $("hwFonts").append(row);
  }
}

async function changeFonts(id) {
  const result = $("hwResult");
  const input = $("hwFont");
  const controls = [input, $("hwUpload"), ...$("hwFonts").querySelectorAll("button")];
  controls.forEach(el => { el.disabled = true; });
  result.hidden = false;
  result.className = "notice";
  result.textContent = id ? "Removing…" : "Uploading…";
  try {
    let url = "/api/settings/handwriting";
    let options;
    if (id) {
      url += `?font_id=${encodeURIComponent(id)}`;
      options = { method: "DELETE" };
    } else {
      if (!input.files.length) throw new Error("Choose at least one font first.");
      const body = new FormData();
      for (const file of input.files) body.append("file", file);
      options = { method: "POST", body };
    }
    const data = await api(url, options);
    showFonts(data.handwriting_fonts);
    if (!id) input.value = "";
    result.hidden = true;
  } catch (err) {
    result.className = "notice err";
    result.textContent = err.message;
  } finally {
    controls.forEach(el => { el.disabled = false; });
  }
}

$("hwUpload").addEventListener("click", () => changeFonts());

async function refresh() {
  try {
    load(await api("/api/settings"));
  } catch (err) {
    say("err", err.message);
  }
}

$("settings").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const payload = {
    llm_provider: $("provider").value,
    llm_base_url: $("baseUrl").value.trim(),
    llm_model: $("model").value.trim(),
    max_tokens: Number($("maxTokens").value),
    max_minutes: Number($("maxMinutes").value),
    review_min_score: Number($("reviewMinScore").value),
    max_revisions: Number($("maxRevisions").value),
    review_max_tokens: Number($("reviewMaxTokens").value),
    telerouter_url: $("telerouterUrl").value.trim(),
  };
  const key = $("apiKey").value.trim();
  if (key && key !== MASK) payload.llm_api_key = key;
  const trToken = $("telerouterToken").value.trim();
  if (trToken && trToken !== MASK) payload.telerouter_token = trToken;
  try {
    const data = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
    load(data);
    say("ok", "Saved.");
  } catch (err) {
    say("err", err.message);
  }
});

$("test").addEventListener("click", async () => {
  const button = $("test");
  button.disabled = true;
  button.textContent = "Testing…";
  say("", "Asking the model for a one-word reply…");
  try {
    const res = await api("/api/settings/test", { method: "POST" });
    say(res.ok ? "ok" : "err", res.ok ? `Connected. Reply: ${res.reply}` : res.error);
  } catch (err) {
    say("err", err.message);
  } finally {
    button.disabled = false;
    button.textContent = "Test connection";
  }
});

$("showToken").addEventListener("click", () => {
  const input = $("token");
  const hidden = input.type === "password";
  input.type = hidden ? "text" : "password";
  $("showToken").textContent = hidden ? "Hide" : "Show";
});

$("copyToken").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("token").value);
    $("copyToken").textContent = "Copied";
    setTimeout(() => { $("copyToken").textContent = "Copy"; }, 1200);
  } catch (err) {
    $("copyToken").textContent = "Failed";
  }
});

async function openInBrowser(url) {
  try {
    const res = await api("/api/browser/open", { method: "POST", body: JSON.stringify({ url }) });
    $("browserState").textContent = res.ok
      ? `Firefox is on ${res.url.replace(/^https?:\/\//, "")} — open the live view on the Jobs page to use it.`
      : "Could not drive Firefox.";
  } catch (err) {
    $("browserState").textContent = err.message;
  }
}

$("openLogin").addEventListener("click", () => openInBrowser("https://edpuzzle.com/login"));
$("openAssignments").addEventListener("click", () => openInBrowser("https://edpuzzle.com/"));

refresh();
