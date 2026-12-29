/* OMR Checker — front-end controller (vanilla JS, no build step) */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const MAX_UPLOAD = 25 * 1024 * 1024;
  const MAX_ASSET = 10 * 1024 * 1024;
  const LAST_JOB_KEY = "omr.lastJob";
  const AUTO_TEMPLATE_ID = "__auto__";

  const FILE_KEYS = {
    layout: "template.json",
    config: "config.json",
    evaluation: "evaluation.json",
  };
  const EDITOR_TABS = ["layout", "config", "evaluation", "assets", "preview", "details"];

  const EXAMPLE_EVALUATION = `${JSON.stringify(
    {
      source_type: "custom",
      options: {
        questions_in_order: ["q1..10"],
        answers_in_order: ["A", "B", "C", "D", "A", "B", "C", "D", "A", "B"],
        should_explain_scoring: false,
      },
      marking_schemes: {
        DEFAULT: { correct: "1", incorrect: "0", unmarked: "0" },
      },
    },
    null,
    2
  )}\n`;

  const CONFIG_STARTER = '{\n  "outputs": {\n    "show_image_level": 0\n  }\n}\n';

  const state = {
    view: "check",
    templates: [],
    templateId: AUTO_TEMPLATE_ID,
    file: null,
    demoLayout: false,
    previewUrl: null,
    busy: false,
    result: null,
    editor: null,
  };

  // ---------------------------------------------------------------------
  // Small helpers
  // ---------------------------------------------------------------------
  class ApiError extends Error {
    constructor(message, logs = "", status = 0) {
      super(message);
      this.name = "ApiError";
      this.logs = logs;
      this.status = status;
    }
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function icon(name, className = "") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", `icon ${className}`.trim());
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#i-${name}`);
    svg.append(use);
    return svg;
  }

  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n < 0) return "";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) {
      const kb = n / 1024;
      return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
    }
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  function formatScore(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return String(value ?? "");
    if (Math.abs(n - Math.round(n)) < 1e-9) return String(Math.round(n));
    return n.toFixed(2).replace(/\.?0+$/, "");
  }

  function isPdfFile(file) {
    return Boolean(file) && (file.type === "application/pdf" || /\.pdf$/i.test(file.name || ""));
  }

  function isSupportedImage(file) {
    const name = file.name || "";
    const type = file.type || "";
    return /\.(jpe?g|png)$/i.test(name) || type === "image/jpeg" || type === "image/png";
  }

  async function api(path, options = {}) {
    const opts = { credentials: "same-origin", ...options };
    if (opts.json !== undefined) {
      opts.headers = { ...(opts.headers || {}), "Content-Type": "application/json" };
      opts.body = JSON.stringify(opts.json);
      delete opts.json;
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (_err) {
      throw new ApiError("Could not reach the server. Check your connection and try again.");
    }
    const contentType = res.headers.get("content-type") || "";
    let data = null;
    if (contentType.includes("application/json")) {
      try {
        data = await res.json();
      } catch (_err) {
        data = null;
      }
    }
    if (!res.ok) {
      if (res.status === 401) {
        throw new ApiError("Password required. Reload the page and enter the app password.", "", 401);
      }
      const message =
        data && typeof data.error === "string" && data.error
          ? data.error
          : `Request failed (${res.status}). Please try again.`;
      const logs = data && typeof data.logs === "string" ? data.logs : "";
      throw new ApiError(message, logs, res.status);
    }
    return data;
  }

  // ---------------------------------------------------------------------
  // Toast + confirm dialog + inline messages
  // ---------------------------------------------------------------------
  let toastTimer = null;
  function toast(message, kind = "ok") {
    const node = $("#toast");
    node.textContent = message;
    node.classList.toggle("is-error", kind === "error");
    node.classList.add("is-visible");
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => node.classList.remove("is-visible"), 2800);
  }

  function confirmAction({ title, text, okLabel = "Delete", danger = true }) {
    return new Promise((resolve) => {
      const dialog = $("#confirmDialog");
      const ok = $("#confirmOk");
      const cancel = $("#confirmCancel");
      $("#confirmTitle").textContent = title;
      $("#confirmText").textContent = text;
      ok.textContent = okLabel;
      ok.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
      const cleanup = () => {
        ok.removeEventListener("click", onOk);
        cancel.removeEventListener("click", onCancel);
        dialog.removeEventListener("cancel", onCancel);
        dialog.removeEventListener("click", onBackdrop);
      };
      const finish = (value) => {
        cleanup();
        if (dialog.open) dialog.close();
        resolve(value);
      };
      const onOk = () => finish(true);
      const onCancel = (event) => {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        finish(false);
      };
      const onBackdrop = (event) => {
        if (event.target === dialog) finish(false);
      };
      ok.addEventListener("click", onOk);
      cancel.addEventListener("click", onCancel);
      dialog.addEventListener("cancel", onCancel);
      dialog.addEventListener("click", onBackdrop);
      dialog.showModal();
      (danger ? cancel : ok).focus();
    });
  }

  function setMsg(container, payload) {
    if (!container) return;
    container.replaceChildren();
    if (!payload || !payload.text) {
      container.hidden = true;
      return;
    }
    const alert = el("div", "alert");
    alert.append(icon("alert"));
    const body = el("div", "alert-body");
    body.append(el("p", "alert-text", payload.text));
    if (payload.logs && String(payload.logs).trim()) {
      const details = el("details", "logs");
      details.append(el("summary", null, "Technical details"));
      details.append(el("pre", null, String(payload.logs).trim()));
      body.append(details);
    }
    alert.append(body);
    container.append(alert);
    container.hidden = false;
  }

  function byId(id) {
    return document.getElementById(id);
  }

  // ---------------------------------------------------------------------
  // View switching (Check / Templates)
  // ---------------------------------------------------------------------
  function switchView(view, { updateHash = true, focusTab = false } = {}) {
    const target = view === "templates" ? "templates" : "check";
    state.view = target;
    const tabs = $$(".tab");
    for (const tab of tabs) {
      const active = tab.dataset.view === target;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
    }
    const checkView = byId("view-check");
    const templatesView = byId("view-templates");
    checkView.hidden = target !== "check";
    templatesView.hidden = target !== "templates";
    if (updateHash) {
      const hash = target === "templates" ? "#templates" : "#check";
      if (location.hash !== hash) history.replaceState(null, "", hash);
    }
    if (focusTab) tabs.find((tab) => tab.dataset.view === target)?.focus();
    window.scrollTo(0, 0);
  }

  function bindViewEvents() {
    for (const tab of $$(".tab")) {
      tab.addEventListener("click", () => switchView(tab.dataset.view));
    }
    $(".tabs").addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const tabs = $$(".tab");
      const current = tabs.findIndex((tab) => tab.classList.contains("is-active"));
      let next = current;
      if (event.key === "ArrowLeft") next = (current - 1 + tabs.length) % tabs.length;
      if (event.key === "ArrowRight") next = (current + 1) % tabs.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = tabs.length - 1;
      event.preventDefault();
      switchView(tabs[next].dataset.view, { focusTab: true });
    });
    byId("brandLink").addEventListener("click", (event) => {
      event.preventDefault();
      switchView("check");
    });
    byId("manageTemplatesLink").addEventListener("click", () => switchView("templates"));
    window.addEventListener("hashchange", () => {
      const target = location.hash === "#templates" ? "templates" : "check";
      if (state.view !== target) switchView(target, { updateHash: false });
    });
  }

  // ---------------------------------------------------------------------
  // Templates: list + select
  // ---------------------------------------------------------------------
  function isAutoMode() {
    return state.templateId === AUTO_TEMPLATE_ID;
  }

  function getSelectedTemplate() {
    return state.templates.find((t) => t.id === state.templateId) || null;
  }

  async function loadTemplates() {
    try {
      const data = await api("/api/templates");
      state.templates = Array.isArray(data?.templates) ? data.templates : [];
    } catch (err) {
      toast(err.message || "Could not load templates.", "error");
      return false;
    }
    renderTemplateSelect();
    renderTemplateList();
    renderNewCopyOptions();
    return true;
  }

  function refreshTemplates() {
    return loadTemplates();
  }

  function renderTemplateSelect() {
    const select = byId("templateSelect");
    const previous = state.templateId;
    select.replaceChildren();
    const autoOption = document.createElement("option");
    autoOption.value = AUTO_TEMPLATE_ID;
    autoOption.textContent = "Detect automatically";
    select.append(autoOption);
    for (const template of state.templates) {
      const option = document.createElement("option");
      option.value = template.id;
      option.textContent = template.name + (template.has_evaluation ? " · With answer key" : "");
      select.append(option);
    }
    const stillExists =
      previous === AUTO_TEMPLATE_ID || state.templates.some((t) => t.id === previous);
    if (stillExists) {
      state.templateId = previous;
    } else {
      state.templateId = AUTO_TEMPLATE_ID;
    }
    select.value = state.templateId || AUTO_TEMPLATE_ID;
    select.disabled = state.busy;

    const count = byId("templateCount");
    count.hidden = state.templates.length === 0;
    count.textContent = String(state.templates.length);
    byId("templateListEmpty").hidden = state.templates.length > 0;

    updateTemplateHints();
    syncCheckButton();
  }

  function defaultDemo() {
    return state.templates.find(t => t.is_demo && t.has_evaluation) ||
      state.templates.find(t => t.is_demo);
  }

  function updateTemplateHints() {
    const template = getSelectedTemplate();
    const badge = byId("templateBadge");
    const hint = byId("templateHint");
    const demo = byId("demoBtn");
    if (isAutoMode()) {
      badge.hidden = true;
      hint.textContent =
        "We’ll find the bubbles and save the layout. Choose a saved layout here if you already have a key.";
      hint.hidden = false;
      demo.hidden = !defaultDemo();
      return;
    }
    if (!template) {
      badge.hidden = true;
      hint.hidden = true;
      demo.hidden = true;
      return;
    }
    badge.hidden = !template.has_evaluation;
    hint.textContent =
      (template.has_evaluation
        ? "Answer sheets are scored against its key."
        : "Reads the marks. You can add an answer key after scanning.");
    hint.hidden = false;
    demo.hidden = !template.is_demo;
  }

  function renderTemplateList() {
    const list = byId("templateList");
    list.replaceChildren();
    for (const template of state.templates) {
      list.append(renderTemplateCard(template));
    }
  }

  function renderTemplateCard(template) {
    const card = el("article", "tcard");
    card.addEventListener("click", (event) => {
      if (!event.target.closest("button, a")) openEditor(template.id);
    });

    const top = el("div", "tcard-top");
    const glyph = el("span", "tcard-glyph");
    glyph.append(icon("grid"));
    const badges = el("div", "badge-row");
    if (template.is_demo) badges.append(el("span", "badge badge-accent", "Demo"));
    if (template.has_evaluation) badges.append(el("span", "badge badge-good", "Answer key"));
    const assetCount = Array.isArray(template.assets) ? template.assets.length : 0;
    badges.append(el("span", "badge", `${assetCount} asset${assetCount === 1 ? "" : "s"}`));
    top.append(glyph, badges);
    card.append(top);

    const nameButton = el("button", "tcard-name", template.name);
    nameButton.type = "button";
    nameButton.addEventListener("click", () => openEditor(template.id));
    card.append(nameButton);

    card.append(
      el(
        "p",
        `tcard-desc${template.description ? "" : " is-empty"}`,
        template.description || "No description yet."
      )
    );

    const foot = el("div", "tcard-foot");
    const openButton = el("button", "text-link tcard-open");
    openButton.type = "button";
    openButton.append(el("span", null, "Edit layout"));
    openButton.append(icon("arrow-right"));
    openButton.addEventListener("click", () => openEditor(template.id));

    const tools = el("div", "tcard-tools");
    const duplicate = el("button", "icon-btn");
    duplicate.type = "button";
    duplicate.title = "Duplicate";
    duplicate.setAttribute("aria-label", `Duplicate ${template.name}`);
    duplicate.append(icon("copy"));
    duplicate.addEventListener("click", () => duplicateTemplate(template));

    const remove = el("button", "icon-btn icon-btn-danger");
    remove.type = "button";
    remove.title = state.templates.length <= 1 ? "Keep at least one template" : "Delete";
    remove.setAttribute("aria-label", `Delete ${template.name}`);
    remove.disabled = state.templates.length <= 1;
    remove.append(icon("trash"));
    remove.addEventListener("click", () => deleteTemplateById(template.id, template.name));

    tools.append(duplicate, remove);
    const keyButton = el("button", "text-link", template.has_evaluation ? "Edit key" : "Add key");
    keyButton.type = "button";
    keyButton.addEventListener("click", () => openEditor(template.id, "evaluation"));
    foot.append(openButton, keyButton, tools);
    card.append(foot);
    return card;
  }

  async function duplicateTemplate(template) {
    const name = `${template.name.slice(0, 54).trim()} copy`;
    try {
      const detail = await api(`/api/templates/${encodeURIComponent(template.id)}/duplicate`, {
        method: "POST",
        json: { name },
      });
      toast("Template duplicated");
      await refreshTemplates();
      await openEditor(detail.id, "details");
    } catch (err) {
      toast(err.message || "Could not duplicate the template.", "error");
    }
  }

  async function deleteTemplateById(templateId, name, { fromEditor = false } = {}) {
    const ok = await confirmAction({
      title: `Delete "${name}"?`,
      text: "Its JSON files and assets are removed from the server. This can't be undone.",
      okLabel: "Delete template",
    });
    if (!ok) return false;
    try {
      await api(`/api/templates/${encodeURIComponent(templateId)}`, { method: "DELETE" });
      toast("Template deleted");
      if (fromEditor) {
        state.editor = null;
        byId("templateEditor").hidden = true;
        byId("templateListView").hidden = false;
      }
      await refreshTemplates();
      window.scrollTo(0, 0);
      return true;
    } catch (err) {
      toast(err.message || "Could not delete the template.", "error");
      return false;
    }
  }

  // ---------------------------------------------------------------------
  // New template dialog
  // ---------------------------------------------------------------------
  function renderNewCopyOptions() {
    const select = byId("newCopyFrom");
    const previous = select.value;
    select.replaceChildren();
    for (const template of state.templates) {
      const option = document.createElement("option");
      option.value = template.id;
      option.textContent = template.name;
      select.append(option);
    }
    if (state.templates.some((t) => t.id === previous)) select.value = previous;
  }

  function openNewTemplateDialog() {
    const dialog = byId("newTemplateDialog");
    byId("newTemplateForm").reset();
    renderNewCopyOptions();
    byId("copySelectWrap").hidden = true;
    setMsg(byId("newTemplateMsg"), null);
    const copyRadio = $('input[name="newSource"][value="copy"]');
    copyRadio.disabled = state.templates.length === 0;
    dialog.showModal();
    window.setTimeout(() => byId("newName").focus(), 30);
  }

  function bindNewTemplateDialog() {
    byId("newTemplateBtn").addEventListener("click", openNewTemplateDialog);
    byId("emptyNewTemplateBtn").addEventListener("click", openNewTemplateDialog);
    byId("newTemplateClose").addEventListener("click", () => byId("newTemplateDialog").close());
    byId("newTemplateCancel").addEventListener("click", () => byId("newTemplateDialog").close());
    for (const radio of $$('input[name="newSource"]')) {
      radio.addEventListener("change", () => {
        byId("copySelectWrap").hidden = $('input[name="newSource"]:checked')?.value !== "copy";
      });
    }
    byId("newTemplateForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const msg = byId("newTemplateMsg");
      const name = byId("newName").value.trim();
      const description = byId("newDescription").value.trim();
      const source = $('input[name="newSource"]:checked')?.value || "blank";
      if (!name) {
        setMsg(msg, { text: "Give the new template a name." });
        byId("newName").focus();
        return;
      }
      const payload = { name };
      if (description) payload.description = description;
      if (source === "copy") {
        const from = byId("newCopyFrom").value;
        if (!from) {
          setMsg(msg, { text: "Pick which template to copy." });
          return;
        }
        payload.from_template = from;
      }
      const submit = byId("newTemplateSubmit");
      const original = submit.textContent;
      submit.disabled = true;
      submit.textContent = "Creating…";
      try {
        const detail = await api("/api/templates", { method: "POST", json: payload });
        byId("newTemplateDialog").close();
        toast("Template created");
        await refreshTemplates();
        await openEditor(detail.id, "layout");
      } catch (err) {
        setMsg(msg, { text: err.message || "Could not create the template.", logs: err.logs });
      } finally {
        submit.disabled = false;
        submit.textContent = original;
      }
    });
  }

  // ---------------------------------------------------------------------
  // Template editor
  // ---------------------------------------------------------------------
  function editorTextarea(key) {
    return byId(`edit-${key}`);
  }

  // ---------------------------------------------------------------------
  // Answer key quick entry: "a,b,c,d,a" -> evaluation.json
  // ---------------------------------------------------------------------
  const QUESTION_LABEL_RE = /^q(?:uestion)?[-_ ]?(\d+)$/i;
  const FIELD_RANGE_RE = /^([^.\d]+)(\d+)\.{2,3}(\d+)$/;

  function expandFieldLabel(label) {
    const text = String(label ?? "").trim();
    if (!text) return [];
    const range = FIELD_RANGE_RE.exec(text);
    if (!range) return [text];
    const [, prefix, startText, endText] = range;
    const start = Number(startText);
    const end = Number(endText);
    if (!Number.isInteger(start) || !Number.isInteger(end) || start > end || end - start > 1000) {
      return [text];
    }
    const expanded = [];
    for (let n = start; n <= end; n += 1) expanded.push(`${prefix}${n}`);
    return expanded;
  }

  function templateFieldsFromLayout(layoutText) {
    let layout;
    try {
      layout = JSON.parse(layoutText || "{}");
    } catch (err) {
      throw new Error(err.message || "invalid JSON");
    }
    const blocks =
      layout && typeof layout.fieldBlocks === "object" && layout.fieldBlocks ? layout.fieldBlocks : {};
    const custom =
      layout && typeof layout.customLabels === "object" && layout.customLabels ? layout.customLabels : {};

    const customForLabel = new Map();
    for (const [key, labels] of Object.entries(custom)) {
      if (!Array.isArray(labels)) continue;
      for (const label of labels.flatMap(expandFieldLabel)) customForLabel.set(label, key);
    }

    const all = [];
    const seen = new Set();
    const seenCustom = new Set();
    for (const block of Object.values(blocks)) {
      if (!block || typeof block !== "object") continue;
      const labels = Array.isArray(block.fieldLabels) ? block.fieldLabels : [];
      for (const label of labels) {
        for (const expanded of expandFieldLabel(label)) {
          if (customForLabel.has(expanded)) {
            const customKey = customForLabel.get(expanded);
            if (!seenCustom.has(customKey)) {
              seenCustom.add(customKey);
              if (!seen.has(customKey)) {
                seen.add(customKey);
                all.push(customKey);
              }
            }
            continue;
          }
          if (!seen.has(expanded)) {
            seen.add(expanded);
            all.push(expanded);
          }
        }
      }
    }
    for (const key of Object.keys(custom)) {
      if (!seen.has(key)) {
        seen.add(key);
        all.push(key);
      }
    }
    return all;
  }

  function parseQuickAnswers(text) {
    const raw = String(text || "").trim();
    if (!raw) return { answers: [] };
    const tokens = raw.split(/[\s,;|]+/).filter(Boolean);
    const answers = [];
    for (const token of tokens) {
      let answer = token.toUpperCase();
      if (!/^[A-Z0-9]+$/.test(answer)) {
        return {
          error: `"${token}" is not a valid answer. Use letters like A, B or C (BC for multiple marks), or digits.`,
        };
      }
      if (/^[A-Z]{2,}$/.test(answer)) {
        answer = answer.split("").sort().join("");
      }
      answers.push(answer);
    }
    return { answers };
  }

  function summarizeFieldList(fields) {
    if (fields.length <= 4) return fields.join(", ");
    const first = fields[0];
    const last = fields[fields.length - 1];
    const firstMatch = /^([^\d]+)(\d+)$/.exec(first);
    const lastMatch = /^([^\d]+)(\d+)$/.exec(last);
    if (firstMatch && lastMatch && firstMatch[1] === lastMatch[1]) {
      const start = Number(firstMatch[2]);
      const contiguous = fields.every((field, index) => {
        const match = /^([^\d]+)(\d+)$/.exec(field);
        return match && match[1] === firstMatch[1] && Number(match[2]) === start + index;
      });
      if (contiguous) return `${first}–${last}`;
    }
    return `${fields[0]}, ${fields[1]} … ${last}`;
  }

  function orderedQuestions(allFields) {
    const withNumbers = [];
    for (const field of allFields) {
      const match = QUESTION_LABEL_RE.exec(field);
      if (match) withNumbers.push({ field, number: Number(match[1]) });
    }
    withNumbers.sort((a, b) => a.number - b.number);
    const questionFields = withNumbers.map((entry) => entry.field);

    return questionFields.length ? questionFields : allFields;
  }

  function chooseAnswerFields(allFields, count) {
    if (!allFields.length) {
      return { error: "This template has no fields to match answers against. Check template.json." };
    }
    const fields = orderedQuestions(allFields);
    if (count > 0 && count <= fields.length) {
      return { fields: fields.slice(0, count), total: fields.length };
    }
    // Preserve explicit full-field keys for layouts that also include IDs.
    if (allFields.length === count) {
      return { fields: allFields, total: count };
    }
    return { error: `Found ${count} answers. Enter up to ${fields.length} for ${summarizeFieldList(fields)}.` };
  }

  function buildQuickEvaluation(answers, fields, existingText) {
    let markingSchemes = { DEFAULT: { correct: "1", incorrect: "0", unmarked: "0" } };
    let shouldExplain = false;
    let enableCsv = false;
    if (existingText && existingText.trim()) {
      try {
        const existing = JSON.parse(existingText);
        if (existing && typeof existing === "object" && !Array.isArray(existing)) {
          if (
            existing.marking_schemes &&
            typeof existing.marking_schemes === "object" &&
            existing.marking_schemes.DEFAULT
          ) {
            markingSchemes = existing.marking_schemes;
          }
          const options = existing.options && typeof existing.options === "object" ? existing.options : {};
          if (typeof options.should_explain_scoring === "boolean") {
            shouldExplain = options.should_explain_scoring;
          }
          if (typeof options.enable_evaluation_table_to_csv === "boolean") {
            enableCsv = options.enable_evaluation_table_to_csv;
          }
        }
      } catch (_) {
        // Keep defaults when the current editor text is not valid JSON yet.
      }
    }
    // The engine requires every question in a scoring section to have a key.
    const included = new Set(fields);
    for (const [name, scheme] of Object.entries(markingSchemes)) {
      if (name === "DEFAULT" || !scheme?.questions) continue;
      const questions = [scheme.questions].flat().flatMap(expandFieldLabel);
      const graded = questions.filter(field => included.has(field));
      if (!graded.length) delete markingSchemes[name];
      else if (graded.length !== questions.length) scheme.questions = graded;
    }
    const options = {
      questions_in_order: fields,
      answers_in_order: answers,
      should_explain_scoring: shouldExplain,
    };
    if (enableCsv) options.enable_evaluation_table_to_csv = true;
    return {
      source_type: "custom",
      options,
      marking_schemes: markingSchemes,
    };
  }

  function setQuickStatus(kind, text) {
    byId("quickAnswerInput").setAttribute("aria-invalid", String(kind === "error"));
    const status = byId("quickAnswerStatus");
    if (!status) return;
    status.className = `quick-answer-status${kind ? ` is-${kind}` : ""}`;
    delete status.dataset.summary;
    status.textContent = text || "";
    status.hidden = !text;
  }

  function parsePenalty(value) {
    const amount = value.trim().replace(/^[-−]/, "").replace(",", ".");
    if (!/^(?:\d+(?:\.\d+)?|\.\d+|\d+\/\d+)$/.test(amount)) return null;
    const [numerator, denominator = 1] = amount.split("/").map(Number);
    if (!denominator || !Number.isFinite(denominator) || !Number.isFinite(numerator)) return null;
    if (!numerator) return "0";
    return amount.includes("/") ? `-${amount}` : String(-numerator);
  }

  function showPenalty(schemes, error = "") {
    const input = byId("wrongPenalty");
    const status = byId("penaltyStatus");
    const rule = schemes?.DEFAULT;
    const score = String(rule?.incorrect ?? 0);
    input.setAttribute("aria-invalid", String(Boolean(error)));
    status.classList.toggle("is-error", Boolean(error));
    for (const button of $$("[data-penalty]")) {
      button.disabled = input.disabled;
      button.setAttribute("aria-pressed", String(!error && score === parsePenalty(button.dataset.penalty)));
    }
    const sections = Object.keys(schemes || {}).some(name => name !== "DEFAULT");
    status.textContent = error || `Correct ${rule?.correct ?? 1} · Wrong ${score} · Blank ${rule?.unmarked ?? 0}` +
      (sections ? ". Sections with their own scoring keep their rules." : "");
  }

  function loadPenalty(text) {
    const ed = state.editor;
    const input = byId("wrongPenalty");
    ed.penaltyOverride = undefined;
    ed.penaltyPending = false;
    let schemes;
    if (text.trim()) {
      try {
        schemes = JSON.parse(text)?.marking_schemes;
      } catch {
        // The JSON editor may still contain a partial key.
      }
    }
    input.disabled = Boolean(text.trim() && !schemes?.DEFAULT);
    input.value = input.disabled ? "" : String(schemes?.DEFAULT?.incorrect ?? 0).replace(/^-/, "");
    showPenalty(schemes, input.disabled ? "Complete the scoring rules in Advanced scoring and JSON first." : "");
  }

  function changePenalty() {
    const ed = state.editor;
    const textarea = editorTextarea("evaluation");
    const score = parsePenalty(byId("wrongPenalty").value);
    setMsg(byId("msg-evaluation"), null);
    ed.penaltyPending = score === null || !textarea.value.trim();
    if (score === null) {
      showPenalty(null, "Enter 0 for no penalty, a number like 0.25, or a fraction like 1/3.");
    } else {
      ed.penaltyOverride = score;
      const key = textarea.value.trim() ? JSON.parse(textarea.value) : null;
      const schemes = key?.marking_schemes || { DEFAULT: {} };
      schemes.DEFAULT.incorrect = score;
      if (key) textarea.value = `${JSON.stringify(key, null, 2)}\n`;
      showPenalty(schemes);
      const status = byId("quickAnswerStatus");
      if (status.dataset.summary) status.textContent = status.dataset.summary;
    }
    updateDirtyUI();
  }

  function drawAnswerGrid(fields, answers = [], fixed = false) {
    const grid = byId("answerGrid");
    const ed = state.editor;
    ed.fixedKey = fixed;
    ed.gridFields = fields;
    byId("numberedKey").hidden = !fields.length;
    byId("keyJump").hidden = fields.length < 12;
    byId("questionNumber").value = "";
    byId("jumpError").hidden = true;
    grid.replaceChildren();
    grid.scrollTop = 0;
    ed.cells = fields.map((field, index) => {
      const name = field.replace(/^q(\d+)$/i, "Q$1");
      const label = el("label", null, name);
      const input = el("input", "text-input");
      input.autocomplete = "off";
      input.spellcheck = false;
      input.autocapitalize = "characters";
      input.setAttribute("aria-describedby", "quickAnswerStatus");
      const answer = answers[index];
      if (Array.isArray(answer)) {
        input.value = answer.map(item => Array.isArray(item) ? item[0] : item).join("/");
        input.readOnly = true;
        input.title = "Edit these alternatives in Advanced scoring and JSON";
      } else {
        input.value = answer ?? "";
      }
      input.addEventListener("focus", () => input.select());
      input.addEventListener("click", () => input.select());
      input.addEventListener("keydown", event => {
        if (event.key !== "Enter" || event.isComposing) return;
        event.preventDefault();
        ed.cells[index + 1]?.focus();
      });
      label.append(input);
      grid.append(label);
      return input;
    });
  }

  function jumpToQuestion() {
    const { cells, gridFields } = state.editor;
    const number = Number(byId("questionNumber").value);
    const index = gridFields.findIndex((field, i) => {
      const match = QUESTION_LABEL_RE.exec(field);
      return (match ? Number(match[1]) : i + 1) === number;
    });
    const error = byId("jumpError");
    error.hidden = index >= 0;
    if (index < 0) {
      error.textContent = "Enter a question number shown on this sheet.";
      return;
    }
    cells[index].scrollIntoView({ block: "center" });
    cells[index].focus({ preventScroll: true });
    cells[index].select();
  }

  function editNumberedAnswer(event) {
    const ed = state.editor;
    const input = event.target;
    if (event.isComposing || input.readOnly) return;
    setMsg(byId("msg-evaluation"), null);
    if (input.value !== input.value.toUpperCase()) input.value = input.value.toUpperCase();
    const values = ed.cells.map(cell => cell.value.trim());
    if (!ed.fixedKey) {
      while (values.length && !values.at(-1)) values.pop();
    }
    const invalid = values.findIndex((value, i) =>
      !ed.cells[i].readOnly && !/^[A-Z0-9]+$/.test(value));
    for (const cell of ed.cells) cell.removeAttribute("aria-invalid");
    const bulk = byId("quickAnswerInput");
    if (!ed.fixedKey) bulk.value = values.join(", ");
    if (invalid >= 0) {
      ed.cells[invalid].setAttribute("aria-invalid", "true");
      ed.quickPending = true;
      updateDirtyUI();
      setQuickStatus("error", `Enter an answer for ${ed.gridFields[invalid]} using letters or digits. Later answers will stay in place.`);
      return;
    }
    if (!ed.fixedKey) {
      applyQuickAnswers(true);
      return;
    }
    // Keep custom question order, weighted choices and alternative answers intact.
    const textarea = editorTextarea("evaluation");
    const key = JSON.parse(textarea.value);
    key.options.answers_in_order = values.map((value, i) =>
      ed.cells[i].readOnly ? key.options.answers_in_order[i] : value);
    textarea.value = `${JSON.stringify(key, null, 2)}\n`;
    ed.quickPending = false;
    updateDirtyUI();
    setQuickStatus("ok", "Ready to save.");
    setMsg(byId("msg-evaluation"), null);
  }

  function applyQuickAnswers(fromGrid = false) {
    const ed = state.editor;
    if (!ed) return;
    const input = byId("quickAnswerInput");
    const textarea = editorTextarea("evaluation");
    if (!fromGrid) {
      byId("numberedKey").hidden = true;
      updateAnswerGuide();
    }
    // Rebuild from the original rules so deleting and retyping restores section weights.
    if (!ed.quickEdited) ed.quickSource = textarea.value;
    ed.quickEdited = true;
    ed.quickPending = true;
    updateDirtyUI();
    setMsg(byId("msg-evaluation"), null);
    if (!input.value.trim()) {
      if (!fromGrid) drawAnswerGrid(ed.defaultFields);
      setQuickStatus("error", "Enter the correct answers before saving.");
      return;
    }
    if (/^\s*,|,\s*,/.test(input.value)) {
      setQuickStatus("error", "Fill the missing answer between commas before saving.");
      return;
    }
    const parsed = parseQuickAnswers(input.value);
    if (parsed.error) {
      setQuickStatus("error", parsed.error);
      return;
    }
    let allFields;
    try {
      allFields = templateFieldsFromLayout(editorTextarea("layout").value);
    } catch (err) {
      setQuickStatus("error", `Cannot read template.json: ${err.message}`);
      return;
    }
    const chosen = chooseAnswerFields(allFields, parsed.answers.length);
    if (chosen.error) {
      setQuickStatus("error", chosen.error);
      return;
    }
    if (fromGrid && chosen.fields.some((field, i) => ed.gridFields[i] !== field)) {
      setQuickStatus("error", "The layout changed. Check the question order in the list before saving.");
      return;
    }
    if (!fromGrid) {
      drawAnswerGrid(chosen.total === chosen.fields.length ? chosen.fields : orderedQuestions(allFields), parsed.answers);
    }
    const evaluation = buildQuickEvaluation(parsed.answers, chosen.fields, ed.quickSource);
    if (ed.penaltyOverride !== undefined) {
      evaluation.marking_schemes.DEFAULT.incorrect = ed.penaltyOverride;
    }
    if (byId("wrongPenalty").disabled) loadPenalty(JSON.stringify(evaluation));
    ed.penaltyPending = byId("wrongPenalty").getAttribute("aria-invalid") === "true";
    if (!ed.penaltyPending) showPenalty(evaluation.marking_schemes);
    textarea.value = `${JSON.stringify(evaluation, null, 2)}\n`;
    ed.quickPending = false;
    updateDirtyUI();
    setMsg(byId("msg-evaluation"), null);
    const summary = `Grading ${chosen.fields.length} of ${chosen.total} (${summarizeFieldList(chosen.fields)}).`;
    setQuickStatus("ok", `${summary} Ready to save.`);
    byId("quickAnswerStatus").dataset.summary = summary;
  }

  function syncQuickAnswerFromEvaluation(text) {
    const input = byId("quickAnswerInput");
    state.editor.quickPending = false;
    state.editor.quickEdited = false;
    input.value = "";
    setQuickStatus(null, "");
    loadPenalty(text);
    updateAnswerGuide();
    const ed = state.editor;
    drawAnswerGrid(text.trim() ? [] : ed.defaultFields);
    if (!text.trim()) return;
    try {
      const evaluation = JSON.parse(text);
      if (!evaluation || evaluation.source_type !== "custom") return;
      const answers = evaluation.options?.answers_in_order;
      if (!Array.isArray(answers) || !answers.length) return;
      const fields = evaluation.options.questions_in_order.flatMap(expandFieldLabel);
      if (fields.length !== answers.length) return;
      const fixed = !answers.every((answer, i) => typeof answer === "string" &&
        /^[A-Za-z0-9]+$/.test(answer) && fields[i] === ed.defaultFields[i]);
      drawAnswerGrid(fixed ? fields : ed.defaultFields, answers, fixed);
      if (fixed) {
        byId("answerGuide").textContent = "Edit a numbered answer below. Use Advanced scoring and JSON for alternatives or weights.";
        return;
      }
      input.value = answers.join(", ");
      setQuickStatus(null, `This key grades ${answers.length} question${answers.length === 1 ? "" : "s"}.`);
    } catch (_) {
      // The advanced editor can contain incomplete JSON while typing.
    }
  }

  function updateAnswerGuide() {
    let fields = [];
    try {
      fields = templateFieldsFromLayout(state.editor.saved.layout);
    } catch {
      // Keep the editor accessible so a broken layout can be repaired.
    }
    state.editor.defaultFields = orderedQuestions(fields);
    const count = state.editor.defaultFields.length;
    byId("answerGuide").textContent = `Tap a box to replace an answer. Enter up to ${count} in order and leave unused boxes at the end blank. Use BC for both B and C.`;
  }

  function editorMetaDirty() {
    const ed = state.editor;
    if (!ed) return false;
    return (
      byId("metaName").value.trim() !== ed.detail.name ||
      byId("metaDescription").value.trim() !== (ed.detail.description || "")
    );
  }

  function anyEditorDirty() {
    const ed = state.editor;
    if (!ed) return false;
    if (ed.quickPending || ed.penaltyPending) return true;
    if (["layout", "config", "evaluation"].some((key) => editorTextarea(key).value !== ed.saved[key])) {
      return true;
    }
    return editorMetaDirty();
  }

  function updateDirtyUI() {
    const ed = state.editor;
    if (!ed) return;
    for (const key of ["layout", "config", "evaluation"]) {
      byId(`etab-${key}`).classList.toggle("is-dirty", editorTextarea(key).value !== ed.saved[key] || (key === "evaluation" && (ed.quickPending || ed.penaltyPending)));
    }
    byId("etab-details").classList.toggle("is-dirty", editorMetaDirty());
  }

  function setEditorTab(name) {
    const ed = state.editor;
    if (!ed) return;
    const tab = EDITOR_TABS.includes(name) ? name : "layout";
    ed.activeTab = tab;
    byId("editorSub").hidden = tab === "evaluation";
    for (const button of $$(".etab")) {
      const active = button.dataset.etab === tab;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", String(active));
      button.tabIndex = active ? 0 : -1;
    }
    for (const panel of $$(".editor-panel")) {
      panel.hidden = panel.id !== `epanel-${tab}`;
    }
  }

  function renderEditorHeader() {
    const ed = state.editor;
    if (!ed) return;
    byId("editorTitle").textContent = ed.detail.name;
    byId("editorSub").textContent = `templates/${ed.detail.id}`;
  }

  function resetAssetPicker() {
    const ed = state.editor;
    if (ed) ed.assetFile = null;
    byId("assetInput").value = "";
    byId("assetChosen").textContent = "";
    byId("assetUploadBtn").disabled = true;
  }

  function resetPreviewPicker() {
    const ed = state.editor;
    if (ed) ed.previewFile = null;
    byId("previewInput").value = "";
    byId("previewFileName").textContent = "";
    byId("previewRunBtn").disabled = true;
    byId("previewFrame").hidden = true;
    byId("previewImg").removeAttribute("src");
  }

  function populateEditor() {
    const ed = state.editor;
    if (!ed) return;
    const detail = ed.detail;
    renderEditorHeader();
    for (const key of ["layout", "config", "evaluation"]) {
      editorTextarea(key).value = ed.saved[key];
      setMsg(byId(`msg-${key}`), null);
    }
    syncQuickAnswerFromEvaluation(ed.saved.evaluation);
    const advanced = ed.saved.evaluation.trim() && !byId("quickAnswerInput").value;
    byId("bulkKey").open = false;
    byId("advancedKey").open = Boolean(advanced && !ed.cells.length);
    if (advanced) setQuickStatus(null, "Pasting a new list replaces the advanced answer rules.");
    byId("metaName").value = detail.name;
    byId("metaDescription").value = detail.description || "";
    setMsg(byId("metaMsg"), null);
    setMsg(byId("assetMsg"), null);
    setMsg(byId("previewMsg"), null);
    resetAssetPicker();
    resetPreviewPicker();
    renderAssets();
    setEditorTab(ed.activeTab || "layout");
    syncCheckButton();
    updateDirtyUI();
  }

  async function openEditor(templateId, tab = "layout") {
    if (state.editor?.detail.id === templateId) {
      setEditorTab(tab);
      return;
    }
    if (state.editor) {
      await requestCloseEditor();
      if (state.editor) return;
    }
    try {
      const detail = await api(`/api/templates/${encodeURIComponent(templateId)}`);
      const files = detail.files || {};
      state.editor = {
        detail,
        saved: {
          layout: files["template.json"] ?? "",
          config: files["config.json"] ?? CONFIG_STARTER,
          evaluation: files["evaluation.json"] ?? "",
        },
        activeTab: tab,
        assetFile: null,
        previewFile: null,
        previewBusy: false,
      };
      byId("templateListView").hidden = true;
      byId("templateEditor").hidden = false;
      populateEditor();
      window.scrollTo(0, 0);
    } catch (err) {
      toast(err.message || "Could not open the template.", "error");
      await refreshTemplates();
    }
  }

  async function requestCloseEditor() {
    if (anyEditorDirty()) {
      const ok = await confirmAction({
        title: "Discard unsaved changes?",
        text: "Your edits to the layout, config, answer key or details haven't been saved yet.",
        okLabel: "Discard",
        danger: true,
      });
      if (!ok) return;
    }
    state.editor = null;
    byId("templateEditor").hidden = true;
    byId("templateListView").hidden = false;
    window.scrollTo(0, 0);
  }

  async function saveEditorFile(key, grade = false) {
    const ed = state.editor;
    if (!ed) return;
    const filename = FILE_KEYS[key];
    const textarea = editorTextarea(key);
    const content = textarea.value;
    const msg = byId(`msg-${key}`);
    if (key === "evaluation" && editorTextarea("layout").value !== ed.saved.layout) {
      setMsg(msg, { text: "Save the changes in Layout first, then check the question count before saving the key." });
      return;
    }
    if (key === "evaluation" && ed.penaltyPending && byId("wrongPenalty").getAttribute("aria-invalid") === "true") {
      byId("wrongPenalty").focus();
      return;
    }
    if (key === "evaluation" && ed.quickPending) {
      const invalid = $("#answerGrid [aria-invalid=true]");
      if (invalid && !byId("numberedKey").hidden) invalid.focus();
      else if (!byId("numberedKey").hidden && !byId("bulkKey").open && ed.cells.length) ed.cells[0].focus();
      else {
        byId("bulkKey").open = true;
        byId("quickAnswerInput").focus();
      }
      return;
    }
    if (key === "evaluation" && !content.trim()) {
      setMsg(msg, { text: "There is no answer key yet. Type quick answers above, paste JSON, or press Fill example, then save." });
      return;
    }
    const button = $(`[data-save="${key}"]`);
    const original = button.textContent;
    button.disabled = true;
    if (key === "evaluation") byId("gradeNow").disabled = true;
    button.textContent = "Saving…";
    try {
      const detail = await api(
        `/api/templates/${encodeURIComponent(ed.detail.id)}/files/${filename}`,
        { method: "PUT", json: { content } }
      );
      if (state.editor !== ed) return;
      ed.detail = detail;
      ed.saved[key] = content;
      if (key === "layout") {
        updateAnswerGuide();
        if (ed.quickEdited) {
          if (!ed.quickPending) applyQuickAnswers();
        } else if (!ed.quickPending) {
          syncQuickAnswerFromEvaluation(editorTextarea("evaluation").value);
        }
      }
      setMsg(msg, null);
      if (key === "evaluation" && textarea.value === content && !ed.quickPending && !ed.penaltyPending) {
        ed.quickEdited = false;
        const quickStatus = byId("quickAnswerStatus");
        if (quickStatus.classList.contains("is-ok") && quickStatus.dataset.summary) {
          quickStatus.textContent = `${quickStatus.dataset.summary} Answer key saved.`;
        }
      }
      updateDirtyUI();
      renderEditorHeader();
      const refreshed = await refreshTemplates();
      if (state.editor !== ed || !refreshed) return;
      toast(key === "evaluation" ? "Answer key saved" : `${filename} saved`);
      if (grade && canGradeSheet() && state.view === "templates" &&
          textarea.value === content && !ed.quickPending && !ed.penaltyPending && getResultTemplate()?.has_evaluation) {
        selectLayout(ed.detail.id);
        switchView("check");
        byId("checkForm").requestSubmit();
      }
    } catch (err) {
      if (state.editor === ed) {
        setMsg(msg, { text: err.message || "Could not save this file.", logs: err.logs });
      }
    } finally {
      button.disabled = false;
      if (key === "evaluation") byId("gradeNow").disabled = false;
      button.textContent = original;
      syncCheckButton();
    }
  }

  function formatEditorJson(key) {
    const ed = state.editor;
    if (!ed) return;
    const textarea = editorTextarea(key);
    const msg = byId(`msg-${key}`);
    try {
      const parsed = JSON.parse(textarea.value);
      textarea.value = `${JSON.stringify(parsed, null, 2)}\n`;
      setMsg(msg, null);
      updateDirtyUI();
    } catch (err) {
      setMsg(msg, { text: `Cannot format: ${err.message}` });
    }
  }

  // Editor: assets
  function renderAssets() {
    const ed = state.editor;
    if (!ed) return;
    const list = byId("assetList");
    list.replaceChildren();
    const assets = Array.isArray(ed.detail.assets) ? ed.detail.assets : [];
    if (!assets.length) {
      list.append(
        el(
          "li",
          "asset-empty",
          "No assets yet. Upload a marker image or answer-key CSV here if your template refers to one."
        )
      );
      return;
    }
    for (const asset of assets) {
      const item = el("li", "asset-row");
      const url = `/api/templates/${encodeURIComponent(ed.detail.id)}/assets/${encodeURIComponent(asset.name)}`;
      const isImage = /\.(jpe?g|png)$/i.test(asset.name);
      const isCsv = /\.csv$/i.test(asset.name);
      if (isImage) {
        const img = el("img", "asset-thumb");
        img.src = url;
        img.alt = "";
        img.loading = "lazy";
        img.decoding = "async";
        item.append(img);
      } else {
        const holder = el("span", "asset-thumb asset-icon");
        holder.append(icon(isCsv ? "table" : "file"));
        item.append(holder);
      }
      const info = el("div", "asset-info");
      info.append(el("span", "asset-name", asset.name));
      info.append(
        el("span", "asset-size", `${formatBytes(asset.size)}${isImage ? " · image" : isCsv ? " · CSV" : ""}`)
      );
      item.append(info);

      const open = el("a", "icon-btn");
      open.href = url;
      open.target = "_blank";
      open.rel = "noopener";
      open.title = "Open";
      open.setAttribute("aria-label", `Open ${asset.name}`);
      open.append(icon("external"));

      const remove = el("button", "icon-btn icon-btn-danger");
      remove.type = "button";
      remove.title = "Delete asset";
      remove.setAttribute("aria-label", `Delete ${asset.name}`);
      remove.append(icon("trash"));
      remove.addEventListener("click", () => deleteAsset(asset.name));

      item.append(open, remove);
      list.append(item);
    }
  }

  async function uploadAsset() {
    const ed = state.editor;
    if (!ed || !ed.assetFile) return;
    const file = ed.assetFile;
    const msg = byId("assetMsg");
    const button = byId("assetUploadBtn");
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Uploading…";
    const form = new FormData();
    form.append("file", file, file.name);
    try {
      const detail = await api(`/api/templates/${encodeURIComponent(ed.detail.id)}/assets`, {
        method: "POST",
        body: form,
      });
      if (state.editor !== ed) return;
      ed.detail = detail;
      setMsg(msg, null);
      resetAssetPicker();
      renderAssets();
      await refreshTemplates();
      toast(`${file.name} uploaded`);
    } catch (err) {
      if (state.editor === ed) {
        setMsg(msg, { text: err.message || "Could not upload this asset.", logs: err.logs });
      }
    } finally {
      button.textContent = original;
      button.disabled = !ed.assetFile;
    }
  }

  async function deleteAsset(name) {
    const ed = state.editor;
    if (!ed) return;
    const ok = await confirmAction({
      title: `Delete ${name}?`,
      text: "Any template that refers to this file won't run until you upload it again.",
      okLabel: "Delete asset",
    });
    if (!ok) return;
    try {
      const detail = await api(
        `/api/templates/${encodeURIComponent(ed.detail.id)}/assets/${encodeURIComponent(name)}`,
        { method: "DELETE" }
      );
      if (state.editor !== ed) return;
      ed.detail = detail;
      renderAssets();
      await refreshTemplates();
      toast(`${name} deleted`);
    } catch (err) {
      if (state.editor === ed) {
        setMsg(byId("assetMsg"), { text: err.message || "Could not delete this asset.", logs: err.logs });
      }
    }
  }

  // Editor: layout preview
  async function runPreview() {
    const ed = state.editor;
    if (!ed || !ed.previewFile || ed.previewBusy) return;
    const msg = byId("previewMsg");
    const button = byId("previewRunBtn");
    ed.previewBusy = true;
    button.disabled = true;
    button.classList.add("is-busy");
    button.textContent = "Rendering preview…";
    const form = new FormData();
    form.append("file", ed.previewFile, ed.previewFile.name);
    try {
      const data = await api(
        `/api/templates/${encodeURIComponent(ed.detail.id)}/layout-preview`,
        { method: "POST", body: form }
      );
      if (state.editor !== ed) return;
      setMsg(msg, null);
      byId("previewImg").src = data.image;
      byId("previewFrame").hidden = false;
    } catch (err) {
      if (state.editor === ed) {
        setMsg(msg, { text: err.message || "Could not render the preview.", logs: err.logs });
        byId("previewFrame").hidden = true;
      }
    } finally {
      ed.previewBusy = false;
      button.classList.remove("is-busy");
      button.textContent = "Render layout preview";
      button.disabled = !ed.previewFile;
    }
  }

  // Editor: details
  async function saveDetails() {
    const ed = state.editor;
    if (!ed) return;
    const name = byId("metaName").value.trim();
    const description = byId("metaDescription").value.trim();
    const msg = byId("metaMsg");
    if (!name) {
      setMsg(msg, { text: "Give the template a name." });
      byId("metaName").focus();
      return;
    }
    const button = byId("metaSaveBtn");
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Saving…";
    try {
      const detail = await api(`/api/templates/${encodeURIComponent(ed.detail.id)}/meta`, {
        method: "PUT",
        json: { name, description },
      });
      if (state.editor !== ed) return;
      ed.detail = detail;
      byId("metaName").value = detail.name;
      byId("metaDescription").value = detail.description || "";
      setMsg(msg, null);
      renderEditorHeader();
      updateDirtyUI();
      await refreshTemplates();
      toast("Details saved");
    } catch (err) {
      if (state.editor === ed) {
        setMsg(msg, { text: err.message || "Could not save details.", logs: err.logs });
      }
    } finally {
      button.disabled = false;
      button.textContent = original;
    }
  }

  function bindEditorEvents() {
    byId("editorBackBtn").addEventListener("click", requestCloseEditor);
    byId("editorDeleteBtn").addEventListener("click", () => {
      const ed = state.editor;
      if (!ed) return;
      deleteTemplateById(ed.detail.id, ed.detail.name, { fromEditor: true });
    });

    for (const tab of $$(".etab")) {
      tab.addEventListener("click", () => setEditorTab(tab.dataset.etab));
    }
    $(".editor-tabs").addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const ed = state.editor;
      if (!ed) return;
      const current = EDITOR_TABS.indexOf(ed.activeTab);
      let next = current;
      if (event.key === "ArrowLeft") next = (current - 1 + EDITOR_TABS.length) % EDITOR_TABS.length;
      if (event.key === "ArrowRight") next = (current + 1) % EDITOR_TABS.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = EDITOR_TABS.length - 1;
      event.preventDefault();
      setEditorTab(EDITOR_TABS[next]);
      byId(`etab-${EDITOR_TABS[next]}`).focus();
    });

    for (const key of ["layout", "config", "evaluation"]) {
      const textarea = editorTextarea(key);
      textarea.addEventListener("input", updateDirtyUI);

    }
    byId("gradeNow").addEventListener("click", () => saveEditorFile("evaluation", true));
    editorTextarea("evaluation").addEventListener("input", event => {
      syncQuickAnswerFromEvaluation(event.target.value);
      updateDirtyUI();
    });
    byId("quickAnswerInput").addEventListener("input", () => applyQuickAnswers());
    byId("answerGrid").addEventListener("input", editNumberedAnswer);
    byId("jumpBtn").addEventListener("click", jumpToQuestion);
    byId("questionNumber").addEventListener("keydown", event => {
      if (event.key === "Enter") {
        event.preventDefault();
        jumpToQuestion();
      }
    });
    byId("wrongPenalty").addEventListener("input", changePenalty);
    for (const button of $$("[data-penalty]")) {
      button.addEventListener("click", () => {
        byId("wrongPenalty").value = button.dataset.penalty;
        changePenalty();
      });
    }
    for (const button of $$("[data-format]")) {
      button.addEventListener("click", () => formatEditorJson(button.dataset.format));
    }
    for (const button of $$("[data-save]")) {
      button.addEventListener("click", () => saveEditorFile(button.dataset.save));
    }

    byId("fillExampleBtn").addEventListener("click", async () => {
      const ed = state.editor;
      if (!ed) return;
      const textarea = editorTextarea("evaluation");
      if (textarea.value.trim()) {
        const ok = await confirmAction({
          title: "Replace the answer key text?",
          text: "The editor's current text will be replaced with the example. Nothing is saved until you press Save answer key.",
          okLabel: "Replace",
          danger: false,
        });
        if (!ok) return;
      }
      byId("quickAnswerInput").value = "";
      setQuickStatus(null, "");
      textarea.value = EXAMPLE_EVALUATION;
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
      setMsg(byId("msg-evaluation"), null);
      textarea.focus();
    });

    // Assets
    byId("assetPickBtn").addEventListener("click", () => byId("assetInput").click());
    byId("assetInput").addEventListener("change", (event) => {
      const ed = state.editor;
      if (!ed) return;
      const input = event.target;
      const file = input.files && input.files[0] ? input.files[0] : null;
      const msg = byId("assetMsg");
      ed.assetFile = null;
      byId("assetChosen").textContent = "";
      byId("assetUploadBtn").disabled = true;
      if (!file) return;
      if (!/\.(jpe?g|png|csv)$/i.test(file.name || "")) {
        setMsg(msg, { text: "Assets must be JPG, PNG or CSV files." });
        input.value = "";
        return;
      }
      if (file.size > MAX_ASSET) {
        setMsg(msg, { text: "That asset is over 10 MB. Keep marker images and CSVs under 10 MB." });
        input.value = "";
        return;
      }
      setMsg(msg, null);
      ed.assetFile = file;
      byId("assetChosen").textContent = `${file.name} · ${formatBytes(file.size)}`;
      byId("assetUploadBtn").disabled = false;
    });
    byId("assetUploadBtn").addEventListener("click", uploadAsset);

    // Preview
    byId("previewPickBtn").addEventListener("click", () => byId("previewInput").click());
    byId("previewInput").addEventListener("change", (event) => {
      const ed = state.editor;
      if (!ed) return;
      const input = event.target;
      const file = input.files && input.files[0] ? input.files[0] : null;
      const msg = byId("previewMsg");
      ed.previewFile = null;
      byId("previewFileName").textContent = "";
      byId("previewRunBtn").disabled = true;
      if (!file) return;
      if (!isPdfFile(file) && !isSupportedImage(file)) {
        setMsg(msg, { text: "Use a JPG, PNG or PDF for the preview." });
        input.value = "";
        return;
      }
      if (file.size > MAX_UPLOAD) {
        setMsg(msg, { text: "That file is over 25 MB. Keep test sheets under 25 MB." });
        input.value = "";
        return;
      }
      setMsg(msg, null);
      ed.previewFile = file;
      byId("previewFileName").textContent = `${file.name} · ${formatBytes(file.size)}`;
      byId("previewRunBtn").disabled = false;
      byId("previewFrame").hidden = true;
    });
    byId("previewRunBtn").addEventListener("click", runPreview);

    // Details
    byId("metaName").addEventListener("input", updateDirtyUI);
    byId("metaDescription").addEventListener("input", updateDirtyUI);
    byId("metaSaveBtn").addEventListener("click", saveDetails);
  }

  // Warn before leaving the page with unsaved template edits
  window.addEventListener("beforeunload", (event) => {
    if (anyEditorDirty()) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  // ---------------------------------------------------------------------
  // Check flow
  // ---------------------------------------------------------------------
  function syncCheckButton() {
    const button = byId("checkBtn");
    button.disabled = state.busy || !state.file;
    if (!state.busy) {
      byId("checkBtnLabel").textContent = getSelectedTemplate()?.has_evaluation ? "Grade sheet" : "Check sheet";
    }
    const grading = canGradeSheet();
    byId("gradeNow").hidden = !grading;
    const saveKey = $('[data-save="evaluation"]');
    saveKey.classList.toggle("btn-primary", !grading);
    if (!saveKey.disabled) saveKey.textContent = grading ? "Save key only" : "Save answer key";
    byId("templateSelect").disabled = state.busy;
  }

  function setBusy(busy) {
    state.busy = busy;
    const button = byId("checkBtn");
    button.classList.toggle("is-busy", busy);
    button.setAttribute("aria-busy", String(busy));
    byId("checkBtnLabel").textContent = busy ? "Checking sheet…" : "Check sheet";
    byId("busyNote").hidden = !busy;
    for (const id of ["chooseFileBtn", "takePhotoBtn", "removeFileBtn", "demoBtn", "pdfPages", "autoAlign"]) {
      byId(id).disabled = busy;
    }
    byId("result").inert = busy;
    syncCheckButton();
  }

  function clearCheckError() {
    setMsg(byId("checkError"), null);
  }

  function showCheckError(err) {
    const box = byId("checkError");
    setMsg(box, { text: err.message || "Something went wrong.", logs: err.logs || "" });
    window.requestAnimationFrame(() => {
      box.scrollIntoView({ block: "nearest" });
    });
  }

  function renderSelectedFile() {
    const file = state.file;
    const drop = byId("dropZone");
    if (!file) {
      drop.classList.remove("has-file");
      byId("dropEmpty").hidden = false;
      byId("dropFilled").hidden = true;
      const img = byId("dropImg");
      img.hidden = true;
      img.removeAttribute("src");
      img.alt = "";
      byId("dropFile").hidden = true;
      byId("removeFileBtn").hidden = true;
      byId("fileMeta").textContent = "";
      byId("pdfPagesField").hidden = true;
      syncCheckButton();
      return;
    }
    const pdf = isPdfFile(file);
    drop.classList.add("has-file");
    byId("dropEmpty").hidden = true;
    byId("dropFilled").hidden = false;
    byId("removeFileBtn").hidden = false;
    byId("pdfPagesField").hidden = !pdf;
    byId("fileMeta").textContent = `${file.name} · ${formatBytes(file.size)}`;
    if (pdf) {
      const img = byId("dropImg");
      img.hidden = true;
      img.removeAttribute("src");
      byId("dropFile").hidden = false;
      byId("dropFileName").textContent = file.name || "Document.pdf";
    } else {
      byId("dropFile").hidden = true;
      const img = byId("dropImg");
      img.src = state.previewUrl || "";
      img.alt = "Chosen sheet photo";
      img.hidden = false;
    }
    syncCheckButton();
  }

  function clearFile() {
    if (state.previewUrl) {
      URL.revokeObjectURL(state.previewUrl);
      state.previewUrl = null;
    }
    resetResults();
    state.file = null;
    const camera = byId("cameraInput");
    const picker = byId("fileInput");
    camera.value = "";
    picker.value = "";
    renderSelectedFile();
  }

  function setFile(file) {
    if (!file || state.busy) return;
    const name = file.name || "sheet";
    const pdf = isPdfFile(file);
    const image = isSupportedImage(file);
    if (!pdf && !image) {
      const heic = /\.(heic|heif)$/i.test(name) || /hei[cf]/i.test(file.type || "");
      showCheckError(
        new ApiError(
          heic
            ? "HEIC photos aren't supported yet. On iPhone, set Camera → Formats → Most Compatible, or export the photo as JPG and try again."
            : "That file type isn't supported. Upload a JPG, PNG or PDF."
        )
      );
      return;
    }
    if (file.size === 0) {
      showCheckError(new ApiError("That file is empty. Pick another photo or PDF."));
      return;
    }
    if (file.size > MAX_UPLOAD) {
      showCheckError(new ApiError("That file is over 25 MB. Keep photos and PDFs under 25 MB."));
      return;
    }
    resetResults();
    if (state.previewUrl) {
      URL.revokeObjectURL(state.previewUrl);
      state.previewUrl = null;
    }
    state.file = file;
    if (!pdf) state.previewUrl = URL.createObjectURL(file);
    renderSelectedFile();
  }

  async function loadDemoSheet() {
    const template = getSelectedTemplate();
    const demoId = isAutoMode() ? defaultDemo()?.id : template?.is_demo ? template.id : null;
    if (!demoId) return;
    const currentFile = state.file;
    const currentLayout = state.templateId;
    const link = byId("demoBtn");
    const label = byId("demoLabel");
    const original = label.textContent;
    link.disabled = true;
    label.textContent = "Loading sample…";
    try {
      const res = await fetch(`/api/demo-sheet/${encodeURIComponent(demoId)}`, {
        credentials: "same-origin",
      });
      if (!res.ok) {
        let message = "Could not load the demo sheet.";
        try {
          const data = await res.json();
          if (data && typeof data.error === "string") message = data.error;
        } catch (_err) {
          /* keep default */
        }
        throw new ApiError(message);
      }
      const blob = await res.blob();
      const file = new File([blob], `${demoId}-sample.jpg`, { type: "image/jpeg" });
      if (state.busy || currentFile !== state.file || currentLayout !== state.templateId) return;
      const auto = isAutoMode() || state.demoLayout;
      setFile(file);
      if (auto) {
        selectLayout(demoId);
        state.demoLayout = true;
      }
      byId("checkBtn").scrollIntoView({ block: "nearest" });
    } catch (err) {
      showCheckError(err);
    } finally {
      link.disabled = state.busy;
      label.textContent = original;
    }
  }

  function resetResults() {
    if (state.demoLayout) selectLayout(AUTO_TEMPLATE_ID);
    state.result = null;
    forgetLastJob();
    renderResult(null);
    clearCheckError();
    byId("pdfPages").value = "";
  }

  function getResultTemplate() {
    return state.templates.find(template => template.id === state.result?.template?.id);
  }

  function canGradeSheet() {
    return Boolean(state.file && !state.busy && state.editor &&
      state.result?.template?.id === state.editor.detail.id);
  }

  function selectLayout(id) {
    state.demoLayout = false;
    state.templateId = id;
    byId("templateSelect").value = id;
    updateTemplateHints();
    syncCheckButton();
  }

  function bindCheckEvents() {
    byId("templateSelect").addEventListener("change", (event) => {
      selectLayout(event.target.value);
      clearCheckError();
    });

    byId("takePhotoBtn").addEventListener("click", () => byId("cameraInput").click());
    byId("chooseFileBtn").addEventListener("click", () => byId("fileInput").click());
    byId("cameraInput").addEventListener("change", (event) => {
      const file = event.target.files && event.target.files[0];
      event.target.value = "";
      if (file) setFile(file);
    });
    byId("fileInput").addEventListener("change", (event) => {
      const file = event.target.files && event.target.files[0];
      event.target.value = "";
      if (file) setFile(file);
    });
    byId("removeFileBtn").addEventListener("click", (event) => {
      event.stopPropagation();
      clearFile();
    });
    byId("demoBtn").addEventListener("click", loadDemoSheet);

    const drop = byId("dropZone");
    byId("dropEmpty").addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        drop.click();
      }
    });
    drop.addEventListener("click", () => {
      if (!state.file && !state.busy) byId("fileInput").click();
    });
    drop.addEventListener("dragover", (event) => {
      event.preventDefault();
      drop.classList.add("is-dragover");
    });
    drop.addEventListener("dragleave", (event) => {
      if (!drop.contains(event.relatedTarget)) drop.classList.remove("is-dragover");
    });
    drop.addEventListener("drop", (event) => {
      event.preventDefault();
      drop.classList.remove("is-dragover");
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) setFile(file);
    });

    byId("checkForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (state.busy) return;
      const auto = isAutoMode();
      const template = getSelectedTemplate();
      if (!auto && !template) {
        showCheckError(new ApiError("Choose a template first, or use Auto-detect."));
        return;
      }
      if (!state.file) {
        showCheckError(new ApiError("Add a photo or PDF of the sheet first."));
        const dropZone = byId("dropZone");
        dropZone.classList.remove("is-nudge");
        void dropZone.offsetWidth;
        dropZone.classList.add("is-nudge");
        return;
      }
      clearCheckError();
      byId("toast").classList.remove("is-visible");
      setBusy(true);
      const form = new FormData();
      if (!auto) form.append("template_id", template.id);
      form.append("file", state.file, state.file.name || "sheet.jpg");
      form.append("auto_align", byId("autoAlign").checked ? "true" : "false");
      if (isPdfFile(state.file) && byId("pdfPages").value.trim()) {
        form.append("pdf_pages", byId("pdfPages").value.trim());
      }
      try {
        const result = await api(auto ? "/api/auto-check" : "/api/check", {
          method: "POST",
          body: form,
        });
        state.result = result;
        rememberLastJob(result.job_id);
        if (result.auto_config) await refreshTemplates();
        renderResult(result);
        if (state.view === "check") {
          byId("result").focus({ preventScroll: true });
          byId("result").scrollIntoView({ block: "start" });
        }
      } catch (err) {
        state.result = null;
        forgetLastJob();
        renderResult(null);
        showCheckError(err);
      } finally {
        setBusy(false);
      }
    });
  }

  // ---------------------------------------------------------------------
  // Results
  // ---------------------------------------------------------------------
  function rememberLastJob(jobId) {
    try {
      localStorage.setItem(LAST_JOB_KEY, jobId);
    } catch (_err) {
      /* storage can be unavailable in private mode */
    }
  }

  function forgetLastJob() {
    try {
      localStorage.removeItem(LAST_JOB_KEY);
    } catch (_err) {
      /* ignore */
    }
  }

  async function restoreLastJob() {
    let jobId = null;
    try {
      jobId = localStorage.getItem(LAST_JOB_KEY);
    } catch (_err) {
      jobId = null;
    }
    if (!jobId || state.result) return;
    try {
      const result = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
      const created = Date.parse(result.created_at || "");
      const fresh = Number.isFinite(created) && Date.now() - created < 24 * 3600 * 1000;
      if (state.file || state.result || state.busy) return;
      if (fresh) {
        state.result = result;
        renderResult(result);
      } else {
        forgetLastJob();
      }
    } catch (_err) {
      if (!state.result) forgetLastJob();
    }
  }

  const verdictLabels = { correct: "Correct", incorrect: "Wrong", unmarked: "Unanswered" };

  function gradingSummary(answers) {
    const counts = { correct: 0, incorrect: 0, unmarked: 0 };
    let deducted = 0;
    for (const answer of answers) {
      counts[answer.status]++;
      if (answer.status === "incorrect" && answer.marks < 0) deducted -= answer.marks;
    }
    const summary = el("div", "grading-summary");
    for (const [status, label] of Object.entries(verdictLabels)) {
      const item = el("div", `grade-${status}`);
      item.append(el("strong", null, counts[status]), el("span", null, label));
      summary.append(item);
    }
    summary.append(el("p", "deductions", `Marks deducted for wrong answers: ${formatScore(deducted)}`));
    return summary;
  }

  function renderReview(grading, index) {
    const review = el("div", "review");
    const list = el("ol", "review-list");
    list.id = `review-${index}`;
    const header = el("div", "review-head");
    header.append(el("h3", null, "Answer review"));
    const wrong = Object.values(grading).filter(answer => answer.status === "incorrect").length;
    if (wrong && wrong < Object.keys(grading).length) {
      const filter = el("button", "btn btn-sm", `Wrong only (${wrong})`);
      filter.type = "button";
      filter.setAttribute("aria-controls", list.id);
      filter.setAttribute("aria-pressed", "false");
      filter.addEventListener("click", () => {
        const active = filter.getAttribute("aria-pressed") !== "true";
        filter.setAttribute("aria-pressed", String(active));
        for (const row of list.children) row.hidden = active && !row.classList.contains("grade-incorrect");
      });
      header.append(filter);
    }
    for (const [question, answer] of Object.entries(grading)) {
      const row = el("li", `grade-${answer.status}`);
      const name = el("strong", null, question.replace(/^q(\d+)$/i, "Q$1"));
      const verdict = el("span", "verdict", verdictLabels[answer.status]);
      const marks = el("strong", "review-marks", (answer.marks > 0 ? "+" : "") + formatScore(answer.marks));
      const detail = el("div", "review-detail");
      if (answer.status !== "unmarked") detail.append(el("span", null, `Marked ${answer.marked}`));
      if (answer.status !== "correct") {
        detail.append(el("strong", null, `Correct answer: ${answer.accepted.join(" or ")}`));
      }
      row.append(name, verdict, detail, marks);
      list.append(row);
    }
    review.append(header, list);
    return review;
  }

  function renderPageCard(page, index, multiple) {
    const card = el("article", "page-card");
    const head = el("div", "page-card-head");
    head.append(el("span", "page-name", page.file_id || `Page ${index + 1}`));
    const pills = el("div", "pill-row");
    if (page.score !== null && page.score !== undefined) {
      pills.append(el("span", "pill pill-good", `Score ${formatScore(page.score)}`));
    }
    if (page.multi_marked) pills.append(el("span", "pill pill-warn", "Multi-marked"));
    if (pills.childElementCount) head.append(pills);
    card.append(head);
    if (page.note) card.append(el("p", "page-note", page.note));

    const responses = page.responses && typeof page.responses === "object" ? page.responses : {};
    const grading = page.grading;
    if (grading) {
      if (multiple) card.append(gradingSummary(Object.values(grading)));
      card.append(renderReview(grading, index));
    }
    const keys = Object.keys(responses).filter(key => !grading || !Object.hasOwn(grading, key));
    if (keys.length) {
      const grid = el("div", "answers");
      for (const key of keys) {
        const raw = responses[key];
        const value = raw === null || raw === undefined ? "" : String(raw);
        const empty = value.trim() === "";
        const wide = !empty && value.length > 6;
        const cell = el("div", `answer${empty ? " is-empty" : ""}${wide ? " is-wide" : ""}`);
        cell.append(el("span", "answer-label", key));
        const valueNode = el("span", "answer-value", empty ? "—" : value);
        if (empty) valueNode.title = "Not marked";
        cell.append(valueNode);
        grid.append(cell);
      }
      if (grading) {
        const extra = el("details", "ungraded");
        extra.append(el("summary", null, `Not graded (${keys.length})`), grid);
        card.append(extra);
      } else {
        card.append(grid);
      }
    }

    if (page.marked_image_url) {
      const wrapId = `marked-img-${index}`;
      const foot = el("div", "page-foot");
      const toggle = el("button", "btn btn-ghost btn-sm marked-toggle");
      toggle.type = "button";
      toggle.setAttribute("aria-expanded", "false");
      toggle.setAttribute("aria-controls", wrapId);
      const toggleLabel = el("span", null, "Show marked sheet");
      toggle.append(icon("eye"), toggleLabel);

      const wrap = el("div", "marked-wrap");
      wrap.id = wrapId;
      wrap.hidden = true;
      const img = el("img", "marked-img");
      img.alt = "Sheet with detected answers marked";
      img.loading = "lazy";
      img.decoding = "async";
      wrap.append(img);

      toggle.addEventListener("click", () => {
        const open = toggle.getAttribute("aria-expanded") === "true";
        toggle.setAttribute("aria-expanded", String(!open));
        toggleLabel.textContent = open ? "Show marked sheet" : "Hide marked sheet";
        wrap.hidden = open;
        if (!open && !img.getAttribute("src")) img.src = page.marked_image_url;
      });
      foot.append(toggle);
      card.append(foot, wrap);
    }
    return card;
  }

  function renderAutoConfig(info) {
    const template = info && info.template ? info.template : {};
    const summary = info && info.summary ? info.summary : {};
    const blocks = Array.isArray(summary.blocks) ? summary.blocks : [];
    const card = el("section", "auto-card");

    const head = el("div", "auto-head");
    const heading = el("div", "auto-heading");
    heading.append(el("p", "eyebrow", "Auto-configured template"));
    heading.append(el("h3", "auto-title", template.name || "Detected layout"));
    const parts = [];
    if (summary.fields !== undefined) {
      parts.push(`${summary.fields} field${summary.fields === 1 ? "" : "s"}`);
    }
    if (summary.block_count !== undefined) {
      parts.push(`${summary.block_count} block${summary.block_count === 1 ? "" : "s"}`);
    }
    const digitBlocks = blocks.filter((block) => block.kind === "digits").length;
    const mcqBlocks = blocks.filter((block) => block.kind === "mcq").length;
    if (digitBlocks && mcqBlocks) {
      parts.push(`${digitBlocks} digit col${digitBlocks === 1 ? "" : "s"}, ${mcqBlocks} question block${mcqBlocks === 1 ? "" : "s"}`);
    } else if (digitBlocks) {
      parts.push(`${digitBlocks} digit col${digitBlocks === 1 ? "" : "s"}`);
    } else if (mcqBlocks) {
      parts.push(`${mcqBlocks} question block${mcqBlocks === 1 ? "" : "s"}`);
    }
    if (parts.length) heading.append(el("p", "auto-sub", parts.join("  ·  ")));
    head.append(heading);
    const badge = el(
      "span",
      `pill${info.created ? " pill-good" : ""}`,
      info.created ? "New template saved" : "Saved template reused"
    );
    head.append(badge);
    card.append(head);
    card.append(el("p", "field-hint", "Before grading, check that every question has boxes over its bubbles. If any are missing, try a clearer photo or choose a matching layout."));

    if (info.preview) {
      const frame = el("div", "auto-preview");
      const img = el("img", "auto-preview-img");
      img.src = info.preview;
      img.alt = "Detected bubble boxes drawn on the photographed sheet";
      img.loading = "lazy";
      img.decoding = "async";
      frame.append(img);
      card.append(frame);
    }

    const actions = el("div", "auto-actions");
    const open = el("button", "btn btn-sm", "Edit layout");
    open.type = "button";
    open.addEventListener("click", () => editResultTemplate("layout"));
    const use = el("button", "btn btn-sm", "Use this layout");
    use.type = "button";
    use.addEventListener("click", () => {
      if (!getResultTemplate()) return toast("This layout is no longer available.", "error");
      selectLayout(template.id);
      byId("templateSelect").focus();
      window.scrollTo(0, 0);
    });
    actions.append(open, use);
    card.append(actions);
    return card;
  }

  async function editResultTemplate(tab) {
    const template = getResultTemplate();
    if (!template) return toast("This layout is no longer available.", "error");
    switchView("templates");
    await openEditor(template.id, tab);
    if (state.editor?.detail.id === template.id && state.view === "templates") {
      if (tab === "evaluation") (state.editor.cells[0] || byId("etab-evaluation")).focus();
      else byId("etab-layout").focus();
    }
  }

  function renderResult(result) {
    const root = byId("result");
    root.replaceChildren();
    if (!result) {
      root.hidden = true;
      return;
    }
    root.hidden = false;

    const pages = Array.isArray(result.pages) ? result.pages : [];
    const errors = Array.isArray(result.errors) ? result.errors : [];
    const columns = Array.isArray(result.columns) ? result.columns : [];
    const graded = Boolean(result.has_evaluation);
    const durationMs = Number(result.duration_ms) || 0;
    const durationText =
      durationMs >= 1000 ? `${(durationMs / 1000).toFixed(1)} s` : `${Math.max(1, Math.round(durationMs))} ms`;

    // Header
    const head = el("div", "result-head");
    const heading = el("div", "result-heading");
    heading.append(el("p", "eyebrow", graded ? "Graded result" : "Reading result"));
    heading.append(el("h2", "result-title", result.template?.name || "Result"));
    const metaParts = [result.file_name || "Upload"];
    metaParts.push(`${pages.length} page${pages.length === 1 ? "" : "s"}`);
    if (errors.length) metaParts.push(`${errors.length} problem${errors.length === 1 ? "" : "s"}`);
    heading.append(el("p", "result-sub", metaParts.join("  ·  ")));
    head.append(heading);
    if (result.csv_url) {
      const csv = el("a", "btn btn-secondary btn-sm");
      csv.href = result.csv_url;
      csv.download = `omr-results-${result.job_id || "job"}.csv`;
      csv.append(icon("download"), el("span", null, "Download CSV"));
      head.append(csv);
    }
    root.append(head);



    // Score card (only when at least one page was read)
    if (pages.length) {
      const scored = pages.filter(
        (page) => page.score !== null && page.score !== undefined && Number.isFinite(Number(page.score))
      );
      const total = graded ? scored.reduce((sum, page) => sum + Number(page.score), 0) : columns.length;
      const card = el("div", "score-card");
      const main = el("div", "score-main");
      const left = el("div");
      left.append(el("p", "score-label", graded ? "Total score" : "Fields read"));
      const value = el("p", "score-value", "0");
      left.append(value);
      main.append(left, el("span", `score-stamp${graded ? "" : " stamp-good"}`, graded ? "Graded" : "Checked"));
      card.append(main);

      const stats = el("div", "score-stats");
      const statParts = [`${pages.length} page${pages.length === 1 ? "" : "s"}`];
      if (columns.length || Object.keys(pages[0]?.responses || {}).length) {
        const fieldCount = columns.length || Object.keys(pages[0]?.responses || {}).length;
        statParts.push(`${fieldCount} field${fieldCount === 1 ? "" : "s"}`);
      }
      if (graded) statParts.push(`${scored.length} scored`);
      statParts.push(durationText);
      for (const part of statParts) stats.append(el("span", null, part));
      card.append(stats);
      if (scored.length && scored.every(page => page.grading)) {
        card.append(gradingSummary(scored.flatMap(page => Object.values(page.grading))));
      }
      root.append(card);
      value.textContent = formatScore(Number(total) || 0);
      const actions = el("div", "auto-actions");
      if (!graded) {
        const key = el("button", "btn btn-primary", getResultTemplate()?.has_evaluation ? "Review answer key" : "Add answer key");
        key.type = "button";
        key.addEventListener("click", () => editResultTemplate("evaluation"));
        actions.append(key);
        if (!state.file) card.append(el("p", "field-hint", "Previous result. Choose the file again to grade it."));
      }
      const next = el("button", "btn", "Check another sheet");
      next.type = "button";
      next.addEventListener("click", () => {
        clearFile();
        byId("chooseFileBtn").focus();
        window.scrollTo(0, 0);
      });
      actions.append(next);
      card.append(actions);
    }

    // Page problems
    for (const problem of errors) {
      const alert = el("div", "alert warn");
      alert.append(icon("alert"));
      const body = el("div", "alert-body");
      body.append(
        el(
          "p",
          "alert-text",
          `${problem.file_id || "File"}: ${problem.message || "This sheet could not be read."}`
        )
      );
      alert.append(body);
      root.append(alert);
    }

    if (result.auto_config) root.append(renderAutoConfig(result.auto_config));
    for (const [index, page] of pages.entries()) {
      root.append(renderPageCard(page, index, pages.length > 1));
    }
  }

  // ---------------------------------------------------------------------
  // Boot
  // ---------------------------------------------------------------------
  async function init() {
    bindViewEvents();
    bindNewTemplateDialog();
    bindEditorEvents();
    bindCheckEvents();

    const initial = location.hash === "#templates" ? "templates" : "check";
    switchView(initial, { updateHash: false });
    renderTemplateSelect();
    renderSelectedFile();

    const ok = await loadTemplates();
    if (ok) restoreLastJob();
  }

  init();
})();
