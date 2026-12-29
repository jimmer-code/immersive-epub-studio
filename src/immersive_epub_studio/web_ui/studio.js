const $ = id => document.getElementById(id);
const state = {
  books: [], terms: [], view: "queue", book: "", chapter: 0, proof: null,
  providers: {}, pro: false, loading: false, revision: 0,
};
const paths = {
  moon: "M20 15A9 9 0 0 1 9 3a9 9 0 1 0 11 12Z",
  sun: "M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0",
  upload: "M12 16V3m-5 5 5-5 5 5M3 14v5q0 2 2 2h14q2 0 2-2v-5",
  download: "M12 3v13m-5-5 5 5 5-5M3 16v3q0 2 2 2h14q2 0 2-2v-3",
  close: "M6 6l12 12M6 18 18 6",
  edit: "m4 16 12-12q1-1 2 0l2 2q1 1 0 2L8 20l-5 1 1-5Zm10-10 4 4",
  remove: "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
  side: "M3 4h18v16H3zM12 4v16",
  inter: "M3 4h18v16H3zM3 12h18",
  check: "M4 12l5 5L20 6",
};
const icon = name => `<svg class="icon" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" fill="none" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
const esc = value => String(value ?? "").replace(/[&<>"']/g, ch => "&#" + ch.charCodeAt(0) + ";");
const fmt = value => value.toLocaleString("en-US");
const active = book => ["running", "queued"].includes(book.status);
const current = () => state.books.find(book => book.job_id === state.book);
const selectedProvider = () => state.providers[$("provider").value];
const connection = () => Object.fromEntries(["provider", "model", "base_url", "api_key"].map(id => [id, $(id).value.trim()]));
const jobURL = book => "/api/jobs/" + book.job_id;
const endpoint = (book, uid) => jobURL(book) + "/units/" + uid;
const language = code => state.languages.find(lang => lang.code === code)?.label.split(" (")[0] || code;
const option = (id, text) => `<option value="${esc(id)}">${esc(text)}</option>`;

async function request(url, method = "GET", data) {
  const options = { method };
  if (data instanceof FormData) options.body = data;
  else if (data) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(url, options);
  if (!response.headers.get("Content-Type")?.includes("application/json")) {
    throw new Error("Studio could not finish the request. Check the server and try again.");
  }
  const result = await response.json();
  if (!response.ok) {
    const message = result.error || result.detail;
    throw new Error(typeof message === "string" ? message : "Check the highlighted fields and try again.");
  }
  return result;
}

function showError(error) {
  const el = $($("modal").open ? "modalError" : "error");
  el.hidden = !error;
  el.textContent = error?.message || "";
  if (error) el.scrollIntoView({ block: "nearest" });
}

function handle(handler) {
  return async event => {
    showError(null);
    try { await handler(event); } catch (error) { showError(error); }
  };
}

let toastTimer;
function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3200);
}

function theme(dark) {
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  document.querySelector("meta[name=theme-color]").content = getComputedStyle(document.documentElement).getPropertyValue("--top").trim();
  $("theme").innerHTML = icon(dark ? "sun" : "moon");
  $("theme").ariaLabel = dark ? "Use light theme" : "Use dark theme";
}

function navigate(view) {
  state.view = view;
  for (const id of ["queue", "glossary", "preview"]) $(id).hidden = id !== view;
  document.querySelectorAll("nav button").forEach(button => {
    if (button.dataset.view === view) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  window.scrollTo(0, 0);
  if (view === "glossary") renderTerms();
  if (view === "preview") return renderPreview(true);
}

function modal(title, fields, submitLabel, onSubmit) {
  $("modalTitle").textContent = title;
  $("save").disabled = false;
  $("fields").innerHTML = fields;
  $("save").textContent = submitLabel;
  $("modalError").hidden = true;
  $("modalForm").onsubmit = handle(async event => {
    event.preventDefault();
    $("save").disabled = true;
    try {
      $("cancel").disabled = $("closeModal").disabled = true;
      await onSubmit();
      $("modal").close();
    } finally {
      $("cancel").disabled = $("closeModal").disabled = $("save").disabled = false;
    }
  });
  $("modal").showModal();
}

function license() {
  if (state.pro) {
    modal("Pro Lifetime", "<p>Full books, batch translation, term extraction and up to 8 workers are enabled on this computer.</p>",
      "Remove license", async () => {
        await request("/api/license/deactivate", "POST");
        await status();
        await refresh();
      });
    return;
  }
  modal("Unlock Pro Lifetime", `<p>Free Trial includes 2 chapters, 15,000 characters and 1 worker per book. Pro adds full books, batches, term extraction and up to 8 workers.</p>
    <p><a target="_blank" rel="noreferrer" href="https://br.acity.me/store/epub">Buy Pro for $19 once</a></p>
    <label>Activation code or license token<input type="password" id="licenseKey" autocomplete="off" required></label>`,
    "Activate", async () => {
      await request("/api/license/activate", "POST", {key: $("licenseKey").value.trim()});
      await status();
      await refresh();
    });
}

async function status() {
  const data = await request("/api/status");
  state.pro = data.license.active;
  state.languages = data.languages;
  state.providers = Object.fromEntries(data.providers.map(p => [p.id, p]));
  $("license").textContent = state.pro ? "Pro Lifetime" : "Free Trial";
  $("license").classList.toggle("pro", state.pro);
  $("trial").hidden = state.pro;
  $("file").multiple = state.pro;
  $("dropTitle").textContent = state.pro ? "Drop EPUBs here or browse files" : "Drop an EPUB here or browse files";
  $("workers").innerHTML = Array.from({length: state.pro ? 8 : 1}, (_, i) => option(i + 1, i + 1)).join("");
  $("workers").disabled = !state.pro;
  $("extract").textContent = state.pro ? "Extract terms" : "Extract terms · Pro";
  if (!$("provider").value) {
    $("provider").innerHTML = data.providers.map(p => option(p.id, p.label)).join("");
    const languages = data.languages.map(l => option(l.code, language(l.code))).join("");
    $("target_lang").innerHTML = languages;
    $("source_lang").insertAdjacentHTML("beforeend", languages);
    let prefs = {};
    try { prefs = JSON.parse(localStorage.getItem("iep-studio.prefs")) || {}; } catch {}
    $("provider").value = state.providers[prefs.provider] ? prefs.provider : "deepseek";
    for (const id of ["source_lang", "target_lang", "model", "base_url"]) {
      if (prefs[id]) $(id).value = prefs[id];
    }
    if (prefs.mode === "target-only") $("settings").elements.mode.value = prefs.mode;
    providerChanged(false, prefs.customEndpoint);
    if (prefs.customEndpoint && !$("base_url").value) {
      $("base_url").required = true;
      $("base_url").placeholder = "Re-enter your endpoint";
      $("endpoint").open = true;
    }
  }
  renderBooks();
}

function providerChanged(reset, restoreEndpoint = false) {
  const p = selectedProvider();
  if (reset) {
    $("model").value = $("base_url").value = $("api_key").value = "";
    $("api_key").type = "password";
    $("showKey").textContent = "Show";
  }
  $("endpoint").open = p.id === "custom" || !!$("base_url").value;
  $("model").placeholder = p.default_model || "Model name";
  $("base_url").placeholder = p.base_url || "https://";
  $("model").required = $("base_url").required = p.id === "custom";
  $("api_key").required = p.requires_api_key;
  $("api_key").placeholder = p.requires_api_key ? "Enter your API key" : "Optional";
  $("rates").textContent = p.rates ? `Default model · $${p.rates[0]} input / $${p.rates[1]} output per million tokens${p.id === "deepseek" ? " (peak)" : ""}.` : "Rates depend on your provider.";
  settingsChanged(restoreEndpoint);
}

function settingsChanged(restoreEndpoint = false) {
  const p = selectedProvider();
  $("modelName").textContent = $("model").value || p.default_model || "Model and endpoint";
  const prefs = {provider: p.id, customEndpoint: restoreEndpoint || !!$("base_url").value || $("base_url").required, model: $("model").value, mode: $("settings").elements.mode.value,
    target_lang: $("target_lang").value, source_lang: $("source_lang").value};
  try { localStorage.setItem("iep-studio.prefs", JSON.stringify(prefs)); } catch {}
  renderEstimate();
}

function price(tokens, provider, model) {
  const preset = state.providers[provider];
  if (!preset?.rates || (model && model !== preset.default_model)) return "";
  const cost = (tokens.input * preset.rates[0] + tokens.output * preset.rates[1]) / 1e6;
  return "$" + cost.toFixed(cost > 0 && cost < .01 ? 4 : 2);
}

function renderEstimate() {
  const ready = state.books.filter(book => book.status === "ready");
  const n = ready.length;
  $("translate").textContent = n > 1 ? `Translate ${n} books` : "Translate book";
  $("translate").disabled = state.loading || !n || (!state.pro && state.books.some(active));
  $("estimate").hidden = !n;
  if (!n) return;
  const totals = {input: 0, output: 0};
  const glossary = Object.fromEntries(state.terms.map(term => [term.source, term.target]));
  const extra = $("apply").checked ? Math.ceil(new TextEncoder().encode(JSON.stringify(glossary)).length / 3) : 0;
  for (const {estimate} of ready) {
    totals.input += estimate.input + extra * estimate.batches;
    totals.output += estimate.output;
  }
  const cost = !$("base_url").value && price(totals, $("provider").value, $("model").value);
  $("estimate").innerHTML = `<div class="bar"><strong>Estimated usage</strong>${cost || "Custom rates"}</div>
    <small>${fmt(totals.input)} in · ${fmt(totals.output)} out tokens</small>`;
}

function chapterList(book) {
  return book.chapters.map((c, index) => `<button class="quiet chapterRow" data-chapter="${index}">
    <span>${esc(c.label)}</span><span class="actions"><progress value="${c.percent}" max="100"></progress>${c.completed}/${c.total}</span></button>`).join("");
}

function bookRow(book) {
  const {title, status, chapters_done, chapters_total, progress_pct, free_tier_capped, usage, estimate} = book;
  const ready = status === "ready";
  const resume = ["failed", "paused"].includes(status) || (state.pro && free_tier_capped && status === "completed");
  const label = status === "completed" && free_tier_capped ? "Trial complete" :
    ({ready:"Ready", queued:"Queued", running:"Translating", completed:"Complete", failed:"Interrupted", paused:"Paused"})[status];
  const hasUsage = usage.input + usage.output > 0;
  const tokens = hasUsage ? usage : estimate;
  const cost = !book.custom_endpoint && price(tokens, book.provider, book.model);
  const meta = ready ? book.filename : `${language(book.target_lang)} · ${book.model}`;
  return `<div class="bookRow">
    <span class="cover" aria-hidden="true">${esc(Array.from(title)[0])}</span>
    <div><h3>${esc(title)}</h3>
      <small>${esc(meta)}</small>
      <small><span class="state">${label}</span> · ${ready ? chapters_total : chapters_done + " of " + chapters_total} chapters${ready && free_tier_capped ? " · Trial limit" : ""}</small>
    </div>
    <div class="actions">
      ${active(book) ? '<button data-action="pause">Pause</button>' : ""}
      ${resume ? '<button data-action="resume">Resume</button>' : ""}
      ${book.chapters.length ? '<button data-action="read">Preview</button>' : ""}
      ${book.download_url ? `<a class="button" href="${book.download_url}" aria-label="Download EPUB" download>${icon("download")}</a>` : ""}
      ${!active(book) ? `<button class="quiet" data-action="remove" aria-label="Remove book">${icon("close")}</button>` : ""}
    </div>
  </div>
  ${book.error ? `<p role="alert">${esc(book.error)}</p>` : ""}
  ${!ready ? `<div class="progress"><progress aria-label="Book progress" value="${progress_pct}" max="100"></progress>
    <small class="bar"><span>${fmt(tokens.input + tokens.output)} ${hasUsage ? "reported" : "estimated"} tokens${cost ? " · ≈ " + cost : ""}</span><span>${progress_pct}% of book</span></small></div>` : ""}
  ${book.chapters.length ? `<details><summary>Chapters</summary>${chapterList(book)}</details>` : ""}`;
}

function renderBooks() {
  const root = $("books");
  root.classList.toggle("sheet", !!state.books.length);
  const finished = state.books.filter(book => book.download_url);
  $("bundle").hidden = !state.pro || !finished.length;
  $("bundle").href = "/api/bundle?ids=" + finished.map(b => b.job_id).join(",");
  for (const item of [...root.children]) {
    if (!state.books.some(book => book.job_id === item.dataset.job)) item.remove();
  }
  for (const book of state.books) {
    let item = root.querySelector(`[data-job="${book.job_id}"]`);
    if (!item) {
      item = document.createElement("section");
      item.dataset.job = book.job_id;
      item.className = "book";
      root.append(item);
    }
    const markup = bookRow(book);
    if (item.markup !== markup) {
      const open = item.querySelector("details")?.open;
      item.innerHTML = markup;
      item.markup = markup;
      if (open) item.querySelector("details").open = true;
    }
  }
  renderEstimate();
}

let pollTimer;
async function refresh() {
  const revision = ++state.revision;
  clearTimeout(pollTimer);
  try {
    const books = await request("/api/jobs");
    if (revision !== state.revision) return;
    state.books = books;
    renderBooks();
    if (state.view === "preview") await renderPreview();
  } finally {
    if (revision === state.revision && state.books.some(active)) pollTimer = setTimeout(handle(refresh), 800);
  }
}

async function upload(files) {
  if (!files.length || state.loading) return;
  if (!state.pro && (files.length > 1 || state.books.some(b => b.status === "ready"))) return license();
  const data = new FormData();
  for (const file of files) data.append("files", file);
  state.loading = true;
  const title = $("dropTitle").textContent;
  $("dropTitle").textContent = "Reading chapters…";
  try {
    const staged = await request("/api/books", "POST", data);
    state.book = staged[0].job_id;
    state.chapter = 0;
    await refresh();
  } finally {
    state.loading = false;
    $("dropTitle").textContent = title;
    renderEstimate();
  }
}

function checkProvider() {
  if (!$("settings").checkValidity()) {
    $("endpoint").open = true;
    navigate("queue");
    $("settings").reportValidity();
    return false;
  }
  return true;
}

async function enqueue(books) {
  if (state.loading || !checkProvider()) return;
  if (books.length > 1 && !state.pro) return license();
  state.loading = true;
  renderEstimate();
  try {
    await request("/api/queue", "POST", {
      ...connection(), job_ids: books.map(b => b.job_id), source_lang: $("source_lang").value,
      target_lang: $("target_lang").value, workers: Number($("workers").value),
      mode: $("settings").elements.mode.value, apply_glossary: $("apply").checked,
    });
    await refresh();
  } finally {
    state.loading = false;
    renderEstimate();
  }
}

async function pause(book) {
  await request(jobURL(book) + "/pause", "POST");
  await refresh();
}

$("books").onclick = handle(async event => {
  const button = event.target.closest("button");
  if (!button) return;
  const book = state.books.find(b => b.job_id === button.closest(".book").dataset.job);
  switch (button.dataset.action) {
    case "pause": return pause(book);
    case "resume": return enqueue([book]);
    case "remove":
      return modal("Remove book?", `<p>Delete ${esc(book.title)}, its local checkpoint and output from Studio?</p>`, "Remove", async () => {
        await request(jobURL(book), "DELETE");
        await refresh();
      });
    default:
      state.book = book.job_id;
      state.chapter = Number(button.dataset.chapter || 0);
      return navigate("preview");
  }
});

$("settings").onsubmit = handle(event => {
  event.preventDefault();
  return enqueue(state.books.filter(b => b.status === "ready"));
});
$("file").onchange = handle(event => {
  const files = Array.from(event.target.files);
  event.target.value = "";
  return upload(files);
});
$("drop").ondragover = event => {
  event.preventDefault();
  $("drop").classList.add("over");
};
$("drop").ondragleave = () => $("drop").classList.remove("over");
$("drop").ondrop = handle(event => {
  event.preventDefault();
  $("drop").classList.remove("over");
  return upload(event.dataTransfer.files);
});
$("provider").onchange = () => providerChanged(true);
$("settings").oninput = event => {
  if (event.target.id === "base_url" && selectedProvider().id !== "custom") {
    $("base_url").required = false;
  }
  if (event.target.id !== "api_key" && event.target.id !== "provider") settingsChanged();
};
$("showKey").onclick = () => {
  const visible = $("api_key").type === "text";
  $("api_key").type = visible ? "password" : "text";
  $("showKey").textContent = visible ? "Show" : "Hide";
};

function renderTerms() {
  const query = $("search").value.toLowerCase().trim();
  const count = state.terms.length;
  $("termCount").textContent = count ? `${count} ${count === 1 ? "term" : "terms"}` : "Add terms";
  $("apply").disabled = !count;
  if (!count) $("apply").checked = false;
  $("useTerms").disabled = !count;
  $("termInfo").textContent = `${count} ${count === 1 ? "term" : "terms"} · Saved locally. Notes stay in Studio.`;
  const rows = state.terms.map((term, index) => {
    if (!Object.values(term).some(value => value.toLowerCase().includes(query))) return "";
    return `<div class="term" data-index="${index}">
      <strong dir="auto">${esc(term.source)}</strong>
      <div dir="auto" lang="${esc($("target_lang").value)}">${esc(term.target)}</div>
      <div class="muted" dir="auto">${esc(term.note)}</div>
      <div class="actions">
        <button class="quiet" data-action="edit" aria-label="Edit term">${icon("edit")}</button>
        <button class="quiet" data-action="remove" aria-label="Delete term">${icon("remove")}</button>
      </div></div>`;
  }).join("");
  $("terms").innerHTML = rows ? `<div class="term head"><span>Source term</span><span>Translation</span><span>Notes</span><span></span></div>` + rows :
    `<p class="empty">${query ? "No matching terms." : "Add a term or import a JSON glossary to keep names and phrases consistent."}</p>`;
  renderEstimate();
}

async function saveTerms(terms) {
  state.terms = await request("/api/glossary", "PUT", terms);
  $("search").value = "";
  renderTerms();
}

function editTerm(index) {
  const term = state.terms[index];
  modal(term ? "Edit term" : "Add term",
    `<label>Source term<input id="sourceTerm" required maxlength="500" autofocus value="${esc(term?.source)}"></label>
    <label>Translation<input id="targetTerm" required maxlength="1000" value="${esc(term?.target)}"></label>
    <label>Notes<textarea id="note" maxlength="2000">${esc(term?.note)}</textarea></label>`,
    "Save term", async () => {
      const terms = [...state.terms];
      terms[index] = {source: $("sourceTerm").value, target: $("targetTerm").value, note: $("note").value};
      await saveTerms(terms);
    });
}

$("terms").onclick = event => {
  const button = event.target.closest("button");
  if (!button) return;
  const index = Number(button.closest(".term").dataset.index);
  if (button.dataset.action === "edit") return editTerm(index);
  modal("Delete term?", `<p>Remove ${esc(state.terms[index].source)} from the glossary?</p>`, "Delete",
    () => saveTerms(state.terms.filter((_, i) => i !== index)));
};
$("add").onclick = () => editTerm(state.terms.length);
$("search").oninput = renderTerms;
$("useTerms").onclick = () => {
  $("apply").checked = true;
  renderEstimate();
  navigate("queue");
};
$("import").onchange = handle(event => {
  const file = event.target.files[0];
  if (!file) return;
  event.target.value = "";
  const data = new FormData();
  data.append("file", file);
  modal("Import glossary", "<p>Import a JSON list with source, target and note fields, or a source-to-translation object. Matching source terms will be replaced.</p>",
    "Import", async () => {
      state.terms = await request("/api/glossary/import", "POST", data);
      $("search").value = "";
      renderTerms();
    });
});

function bookOptions() {
  return state.books.map(book => option(book.job_id, book.title)).join("");
}

$("extract").onclick = handle(() => {
  if (!state.pro) return license();
  if (!state.books.length) throw new Error("Add an EPUB to the queue first.");
  if (!checkProvider()) return;
  const params = new URLSearchParams({target_lang: $("target_lang").value, source_lang: $("source_lang").value});
  modal("Extract terms", `<label>Book<select id="sample">${bookOptions()}</select></label>
    <p>Send chapter excerpts to ${esc(selectedProvider().label)} for ${esc(language($("target_lang").value))} suggestions.</p>`, "Extract", async () => {
    $("save").textContent = "Extracting…";
    const sample = $("sample");
    const url = "/api/jobs/" + sample.value + "/extract?" + params;
    let candidates;
    try {
      candidates = await request(url, "POST", connection());
    } finally {
      $("save").textContent = "Extract";
    }
    if (!sample.isConnected || !$("modal").open) return;
    const terms = candidates.filter(t => !state.terms.some(item => item.source === t.source));
    if (!terms.length) throw new Error("No new terms found in this book.");
    $("modal").addEventListener("close", () => {
      modal("Review suggestions", terms.map((term, i) =>
        `<label class="check"><input type="checkbox" value="${i}" checked>${esc(term.source)} → ${esc(term.target)}</label>`).join(""),
        "Add selected", () => saveTerms([...state.terms,
          ...Array.from($("fields").querySelectorAll(":checked"), box => terms[Number(box.value)])]));
    }, {once: true});
  });
});

let proofRequest = 0;
function spans(parts) {
  return parts.map(({text, style}) => {
    if (style === "br") return "<br>";
    if (["code","i","em","b","strong","sub","sup","small"].includes(style)) {
      return `<${style}>${esc(text)}</${style}>`;
    }
    return style ? `<span class="${esc(style)}">${esc(text)}</span>` : esc(text);
  }).join("");
}

function renderProof(book, proof) {
  const {aligned, total, units, source_lang, target_lang} = proof;
  const protections = Object.entries(proof.protected).map(([name, count]) => `<span>${name} · ${count}</span>`).join("");
  $("checks").innerHTML = `<span class="actions">${aligned === total ? icon("check") : ""} ${aligned} of ${total} aligned</span>` +
    (protections ? `<span class="actions">Protected ${protections}</span>` : "");
  $("proof").innerHTML = `<div class="pairText languages"><span>Original · ${esc(language(source_lang))}</span>
    <span>Translation · ${esc(language(target_lang))}</span></div>` + units.map((unit, i) => {
    if (unit.status === "protected") {
      return unit.content ? `<p>${spans(unit.content)}</p>` : `<pre>${esc(unit.text)}</pre>`;
    }
    const translated = unit.status === "completed";
    const missing = ["invalid", "failed"].includes(unit.status) ? "Check alignment" :
      book.free_tier_capped && book.status === "completed" ? "Outside trial" : "Awaiting translation";
    return `<div class="passage ${unit.heading ? "heading" : ""}">
      <div class="pairText">
        <p dir="auto" lang="${esc(source_lang)}">${spans(unit.source)}</p>
        <p dir="auto" lang="${esc(target_lang)}">${translated ? spans(unit.target) : `<small>${missing}</small>`}</p>
      </div>
      ${translated && !active(book) ? `<button class="quiet" data-unit="${i}">${icon("edit")} Edit</button>` : ""}
    </div>`;
  }).join("");
}

async function renderPreview(force = false) {
  const id = ++proofRequest;
  if (!current()) {
    state.book = state.books[0]?.job_id;
    state.chapter = 0;
  }
  const book = current();
  $("noBooks").hidden = !!book;
  $("reader").hidden = !book;
  if (!book) return;
  $("bookSelect").innerHTML = bookOptions();
  $("bookSelect").value = book.job_id;
  $("chapters").innerHTML = book.chapters.map((c, index) =>
    `<button class="quiet" data-index="${index}" ${state.chapter === index ? 'aria-current="true"' : ""}>
      <span>${esc(c.label)}</span><small>${Math.floor(c.percent)}%</small></button>`).join("");
  $("chapterSelect").innerHTML = book.chapters.map((c, i) => option(i, c.label)).join("");
  $("chapterSelect").value = state.chapter;
  $("pauseRead").hidden = !active(book) && !["paused", "failed"].includes(book.status);
  $("pauseRead").textContent = active(book) ? "Pause to edit" : "Resume";
  const chapter = book.chapters[state.chapter];
  const key = [book.job_id, state.chapter, book.status, chapter?.completed, chapter?.failed].join("-");
  if (key === state.proofKey && !force) return;
  state.proofKey = null;
  $("proof").replaceChildren();
  $("checks").textContent = chapter ? "Loading chapter…" : "No text chapters in this EPUB.";
  if (!chapter) return;
  const proof = await request(jobURL(book) + "/preview/" + state.chapter);
  if (id !== proofRequest) return;
  state.proofKey = key;
  state.proof = proof;
  renderProof(book, proof);
}

function selectChapter(index) {
  state.chapter = Number(index);
  window.scrollTo(0, 0);
  return renderPreview();
}
$("bookSelect").onchange = handle(event => {
  state.book = event.target.value;
  return selectChapter(0);
});
$("chapters").onclick = handle(event => {
  const button = event.target.closest("button");
  if (button) return selectChapter(button.dataset.index);
});
$("chapterSelect").onchange = handle(event => selectChapter(event.target.value));
$("pauseRead").onclick = handle(() => active(current()) ? pause(current()) : enqueue([current()]));
for (const mode of ["side", "inter"]) {
  $(mode).insertAdjacentHTML("afterbegin", icon(mode));
  $(mode).onclick = () => {
    $("proof").classList.toggle("interlinear", mode === "inter");
    $("side").ariaPressed = mode === "side";
    $("inter").ariaPressed = mode === "inter";
  };
}

$("proof").onclick = event => {
  const button = event.target.closest("button");
  if (!button) return;
  const unit = state.proof.units[Number(button.dataset.unit)];
  const url = endpoint(current(), unit.id);
  modal("Edit translation", `<p>${spans(unit.source)}</p>
    <label>Translation<textarea id="revision" rows="6" required>${esc(unit.translation)}</textarea></label>
    ${unit.translation.includes("⟦") ? "<small>Keep the numbered markers intact to preserve formatting and references.</small>" : ""}
    <button type="button" id="retry">Retranslate with ${esc(selectedProvider().label)}</button>`,
    "Save changes", async () => {
      await request(url, "PUT", {translation: $("revision").value, previous: unit.translation});
      await renderPreview(true);
      toast("Translation updated");
    });
  $("retry").onclick = handle(async () => {
    if (!$("settings").checkValidity()) throw new Error("Complete your provider settings in Queue first.");
    const field = $("revision");
    const retry = $("retry");
    const source = field.value;
    retry.disabled = field.readOnly = $("save").disabled = true;
    field.value = "Retranslating…";
    try {
      const result = await request(url + "/retranslate", "POST", connection());
      field.value = result.translation;
    } catch (error) {
      field.value = source;
      if (field.isConnected) throw error;
    } finally {
      if (field.isConnected) retry.disabled = field.readOnly = $("save").disabled = false;
    }
  });
};

document.querySelectorAll("[data-view]").forEach(button => {
  button.onclick = handle(() => navigate(button.dataset.view));
});
$("license").onclick = document.querySelector("[data-license]").onclick = license;
$("theme").onclick = () => {
  theme(document.documentElement.dataset.theme !== "dark");
  try { localStorage.setItem("iep.theme", document.documentElement.dataset.theme); } catch {}
};
$("uploadIcon").innerHTML = icon("upload");
$("closeModal").innerHTML = icon("close");
$("closeModal").onclick = $("cancel").onclick = () => $("modal").close();
$("modal").oncancel = event => {
  if ($("cancel").disabled) event.preventDefault();
};
$("modal").addEventListener("close", () => {
  if ($("modal").open) return;
  $("fields").replaceChildren();
  $("modalForm").onsubmit = null;
});
let dark = false;
try { dark = localStorage.getItem("iep.theme") === "dark"; } catch {}
theme(dark);
await handle(async () => {
  await status();
  state.terms = await request("/api/glossary");
  renderTerms();
  await refresh();
})();
