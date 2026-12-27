(() => {
  "use strict";

  const DEFAULT_REPO_FALLBACK = "moshem-a/gemini-bot-sandbox";
  const DEFAULT_SCRAPER_URL = "https://books.toscrape.com/";
  const ALLOWED_BUILDER_TOOLS = new Set([
    "list_prs",
    "list_issues",
    "list_workflow_runs",
    "get_repo_tree",
    "read_repo_file",
    "fetch_url",
    "open_issue",
    "open_pr",
    "comment_pr",
    "trigger_workflow",
  ]);
  const ENTITY_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
  const SECRET_KEY_RE = /^[A-Z][A-Z0-9_]{0,127}$/;

  // Held strictly in closure memory; never persisted to browser storage.
  let csrfToken = "";
  let confirmCallback = null;
  let runTimerId = null;
  let runTimerStart = 0;

  const state = {
    authenticated: false,
    tokenConfigured: true,
    defaultRepo: DEFAULT_REPO_FALLBACK,
    activeTab: "run",
    status: null,
    environments: [],
    bots: [],
    models: null,
    runs: [],
    costReport: null,
    lastSavedBotName: "",
  };

  // ---------- DOM helpers ----------

  function byId(id) {
    return document.getElementById(id);
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (value === null || value === undefined || value === false) {
          continue;
        }
        if (key === "className") {
          node.className = String(value);
        } else if (key === "text") {
          node.textContent = String(value);
        } else if (key === "dataset" && typeof value === "object") {
          for (const [dk, dv] of Object.entries(value)) {
            if (dv !== null && dv !== undefined) {
              node.dataset[dk] = String(dv);
            }
          }
        } else if (key === "hidden") {
          node.hidden = Boolean(value);
        } else if (key === "disabled") {
          node.disabled = Boolean(value);
        } else if (key === "checked") {
          node.checked = Boolean(value);
        } else if (key === "open") {
          node.open = Boolean(value);
        } else if (key === "value") {
          node.value = String(value);
        } else {
          node.setAttribute(key, value === true ? "" : String(value));
        }
      }
    }
    for (const child of children) {
      if (child === null || child === undefined || child === false) {
        continue;
      }
      if (typeof child === "string" || typeof child === "number") {
        node.appendChild(document.createTextNode(String(child)));
      } else {
        node.appendChild(child);
      }
    }
    return node;
  }

  function isSafeHttpsUrl(url) {
    if (typeof url !== "string") {
      return false;
    }
    const trimmed = url.trim();
    if (!trimmed.startsWith("https://")) {
      return false;
    }
    if (/[\s\u0000-\u001f]/.test(trimmed)) {
      return false;
    }
    try {
      const parsed = new URL(trimmed);
      return parsed.protocol === "https:" && Boolean(parsed.hostname);
    } catch {
      return false;
    }
  }

  function safeExternalLink(url, label, className) {
    if (!isSafeHttpsUrl(url)) {
      return el("span", { className: "chip", dir: "ltr", text: label || String(url || "") });
    }
    return el("a", {
      href: url.trim(),
      target: "_blank",
      rel: "noopener noreferrer",
      className: className || "link-pill",
      dir: "ltr",
      text: label || url.trim(),
    });
  }

  function showToast(message, variant) {
    const region = byId("toast-region");
    if (!region) {
      return;
    }
    const toast = el("div", {
      className: variant ? `toast toast-${variant}` : "toast",
      text: message,
    });
    region.appendChild(toast);
    window.setTimeout(() => {
      toast.remove();
    }, 4200);
  }

  async function copyText(text, successMsg) {
    try {
      await navigator.clipboard.writeText(text);
      showToast(successMsg || "הועתק ללוח.", "success");
    } catch {
      showToast("לא ניתן להעתיק אוטומטית בדפדפן זה.", "warning");
    }
  }

  function makeCodeBlock(label, text) {
    const copyBtn = el("button", { type: "button", className: "btn btn-ghost btn-xs", text: "העתק" });
    copyBtn.addEventListener("click", () => copyText(text));
    return el(
      "div",
      { className: "code-block-wrap" },
      el("div", { className: "code-block-head" }, el("span", { dir: "ltr", text: label }), copyBtn),
      el("pre", { dir: "ltr" }, el("code", { text })),
    );
  }

  function setBanner(id, message) {
    const node = byId(id);
    if (!node) {
      return;
    }
    if (!message) {
      node.hidden = true;
      node.replaceChildren();
      return;
    }
    node.textContent = message;
    node.hidden = false;
  }

  // ---------- Formatters ----------

  function fmtInt(value) {
    const num = Number(value || 0);
    return Number.isFinite(num) ? num.toLocaleString("en-US") : "0";
  }

  function fmtUsd(value, digits) {
    const num = Number(value || 0);
    if (!Number.isFinite(num)) {
      return "$0.00";
    }
    const d = typeof digits === "number" ? digits : num > 0 && num < 0.01 ? 6 : 4;
    return `$${num.toFixed(d)}`;
  }

  function fmtDateTime(iso) {
    if (!iso || typeof iso !== "string") {
      return "—";
    }
    const parsed = new Date(iso);
    if (Number.isNaN(parsed.getTime())) {
      return iso;
    }
    return parsed.toLocaleString("he-IL", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function fmtDuration(startIso, endIso) {
    if (!startIso || !endIso) {
      return "";
    }
    const s = new Date(startIso).getTime();
    const e = new Date(endIso).getTime();
    if (!Number.isFinite(s) || !Number.isFinite(e) || e < s) {
      return "";
    }
    const sec = (e - s) / 1000;
    return sec < 10 ? `${sec.toFixed(1)}s` : `${Math.round(sec)}s`;
  }

  function statusMeta(status) {
    if (status === "completed") {
      return { label: "הושלם", cls: "badge-success" };
    }
    if (status === "awaiting_approval") {
      return { label: "ממתין לאישור", cls: "badge-warning" };
    }
    if (status === "failed") {
      return { label: "נכשל", cls: "badge-error" };
    }
    return { label: String(status || "לא ידוע"), cls: "badge-neutral" };
  }

  function severityClass(sev) {
    const s = String(sev || "").toLowerCase();
    if (s === "critical" || s === "high") {
      return "badge-error";
    }
    if (s === "medium") {
      return "badge-warning";
    }
    return "badge-neutral";
  }

  function shellSingleQuote(value) {
    return `'${String(value).replace(/'/g, "'\"'\"'")}'`;
  }

  function effectiveRepo() {
    return (
      (state.status && state.status.default_repo) ||
      state.defaultRepo ||
      DEFAULT_REPO_FALLBACK
    );
  }

  function parseCsv(value) {
    return String(value || "")
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function extractErrorMessage(data, statusCode) {
    if (data && typeof data === "object") {
      if (typeof data.detail === "string" && data.detail.trim()) {
        return data.detail.trim();
      }
      if (Array.isArray(data.detail) && data.detail.length > 0) {
        return data.detail
          .map((item) => {
            if (typeof item === "string") {
              return item;
            }
            const loc = Array.isArray(item.loc)
              ? item.loc.filter((part) => part !== "body").join(".")
              : "";
            const msg = item.msg || "ערך לא תקין";
            return loc ? `${loc}: ${msg}` : msg;
          })
          .join(" | ");
      }
    }
    return `שגיאת שרת (HTTP ${statusCode})`;
  }

  // ---------- Safe API client ----------

  async function apiGet(path) {
    const response = await fetch(path, {
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    return handleResponse(response, path);
  }

  async function apiPost(path, body) {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify(body === undefined ? {} : body),
    });
    return handleResponse(response, path);
  }

  async function apiDelete(path) {
    const response = await fetch(path, {
      method: "DELETE",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
    });
    return handleResponse(response, path);
  }

  async function handleResponse(response, path) {
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    if (response.ok) {
      return data;
    }
    const message = extractErrorMessage(data, response.status);
    if (response.status === 401 && path !== "/auth/login" && path !== "/auth/me") {
      csrfToken = "";
      state.authenticated = false;
      renderView();
      setBanner("login-error", "פג תוקף ההתחברות. התחבר מחדש.");
    } else if (response.status === 403 && /csrf/i.test(message)) {
      syncCsrfToken();
    }
    const err = new Error(message);
    err.status = response.status;
    throw err;
  }

  async function syncCsrfToken() {
    try {
      const res = await fetch("/auth/me", { credentials: "same-origin" });
      if (!res.ok) {
        return;
      }
      const me = await res.json();
      if (me && me.authenticated && typeof me.csrf_token === "string") {
        csrfToken = me.csrf_token;
      }
    } catch {
      // Ignore background sync failures.
    }
  }

  // ---------- Safe Markdown & Diff renderers ----------

  function appendInlineMarkdown(parent, text) {
    const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`)/g;
    const parts = String(text).split(tokenRe);
    for (const part of parts) {
      if (!part) {
        continue;
      }
      if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
        parent.appendChild(el("strong", { text: part.slice(2, -2) }));
      } else if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
        parent.appendChild(el("code", { dir: "ltr", text: part.slice(1, -1) }));
      } else {
        parent.appendChild(document.createTextNode(part));
      }
    }
  }

  function renderSafeMarkdown(text) {
    const container = el("div", { className: "prose" });
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    let inFence = false;
    let fenceLines = [];
    let activeList = null;
    let activeListTag = "";

    function flushList() {
      if (activeList) {
        container.appendChild(activeList);
        activeList = null;
        activeListTag = "";
      }
    }

    for (const line of lines) {
      if (line.trim().startsWith("```")) {
        flushList();
        if (inFence) {
          container.appendChild(el("pre", { dir: "ltr" }, el("code", { text: fenceLines.join("\n") })));
          fenceLines = [];
          inFence = false;
        } else {
          inFence = true;
          fenceLines = [];
        }
        continue;
      }
      if (inFence) {
        fenceLines.push(line);
        continue;
      }

      const trimmed = line.trim();
      if (!trimmed) {
        flushList();
        continue;
      }

      const headingMatch = /^(#{1,3})\s+(.*)$/.exec(trimmed);
      if (headingMatch) {
        flushList();
        const tag = `h${headingMatch[1].length}`;
        const heading = el(tag, { dir: "auto" });
        appendInlineMarkdown(heading, headingMatch[2]);
        container.appendChild(heading);
        continue;
      }

      const ulMatch = /^[-*]\s+(.*)$/.exec(trimmed);
      if (ulMatch) {
        if (activeListTag !== "ul") {
          flushList();
          activeList = el("ul");
          activeListTag = "ul";
        }
        const li = el("li", { dir: "auto" });
        appendInlineMarkdown(li, ulMatch[1]);
        activeList.appendChild(li);
        continue;
      }

      const olMatch = /^\d+\.\s+(.*)$/.exec(trimmed);
      if (olMatch) {
        if (activeListTag !== "ol") {
          flushList();
          activeList = el("ol");
          activeListTag = "ol";
        }
        const li = el("li", { dir: "auto" });
        appendInlineMarkdown(li, olMatch[1]);
        activeList.appendChild(li);
        continue;
      }

      flushList();
      const p = el("p", { dir: "auto" });
      appendInlineMarkdown(p, trimmed);
      container.appendChild(p);
    }

    flushList();
    if (inFence && fenceLines.length > 0) {
      container.appendChild(el("pre", { dir: "ltr" }, el("code", { text: fenceLines.join("\n") })));
    }
    return container;
  }

  function renderDiffBlock(title, diffText) {
    const copyBtn = el("button", { type: "button", className: "btn btn-ghost btn-xs", text: "העתק Diff" });
    copyBtn.addEventListener("click", () => copyText(diffText, "ה-Diff הועתק."));
    const viewer = el("div", { className: "diff-viewer", dir: "ltr" });
    const lines = String(diffText).replace(/\r\n/g, "\n").split("\n");
    for (const line of lines) {
      let cls = "diff-line";
      if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ") || line.startsWith("index ")) {
        cls += " diff-line-meta";
      } else if (line.startsWith("@@")) {
        cls += " diff-line-hunk";
      } else if (line.startsWith("+")) {
        cls += " diff-line-add";
      } else if (line.startsWith("-")) {
        cls += " diff-line-del";
      }
      viewer.appendChild(el("span", { className: cls, text: line.length ? line : " " }));
    }
    return el(
      "div",
      { className: "code-block-wrap" },
      el("div", { className: "code-block-head" }, el("span", { dir: "ltr", text: title || "Unified Diff" }), copyBtn),
      viewer,
    );
  }

  // ---------- RunReceipt renderer ----------

  function collectReceiptLinks(output) {
    const links = [];
    const seen = new Set();
    function add(url, label) {
      if (typeof url !== "string") {
        return;
      }
      const trimmed = url.trim();
      if (!trimmed || seen.has(trimmed)) {
        return;
      }
      seen.add(trimmed);
      links.push({ url: trimmed, label });
    }

    if (!output || typeof output !== "object") {
      return links;
    }
    add(output.pr_url, "פתח Pull Request");
    if (output.verification && typeof output.verification === "object") {
      add(output.verification.pr_url, "פתח Pull Request (תיקון)");
    }
    add(output.issue_url, "פתח GitHub Issue");
    if (Array.isArray(output.reviews_posted)) {
      output.reviews_posted.forEach((item, idx) => {
        if (typeof item === "string") {
          add(item, `Review #${idx + 1}`);
        } else if (item && typeof item === "object") {
          const url = item.review_url || item.html_url || item.url;
          const ev = item.effective_event || item.event || "";
          const suffix = ev ? ` (${ev})` : "";
          add(url, `Review #${idx + 1}${suffix}`);
        }
      });
    }
    if (Array.isArray(output.commits_pushed)) {
      output.commits_pushed.forEach((item, idx) => {
        if (typeof item === "string") {
          add(item, `Commit #${idx + 1}`);
        } else if (item && typeof item === "object") {
          const url = item.html_url || item.url || item.commit_url;
          const shortSha = typeof item.sha === "string" ? ` ${item.sha.slice(0, 7)}` : "";
          add(url, `Commit #${idx + 1}${shortSha}`);
        }
      });
    }
    if (output.target_url) {
      add(output.target_url, "אתר היעד");
    }
    return links;
  }

  function renderStepsTable(steps) {
    if (!Array.isArray(steps) || steps.length === 0) {
      return null;
    }
    const tbody = el("tbody");
    for (const step of steps) {
      tbody.appendChild(
        el(
          "tr",
          null,
          el("td", { dir: "ltr", text: step.step || "—" }),
          el("td", { dir: "ltr", text: step.tier || "—" }),
          el("td", { dir: "ltr", text: step.model || "—" }),
          el("td", { dir: "ltr", text: step.service_tier || "—" }),
          el("td", { dir: "ltr", text: fmtInt(step.input_tokens) }),
          el("td", { dir: "ltr", text: fmtInt(step.cached_input_tokens) }),
          el("td", { dir: "ltr", text: fmtInt(step.output_tokens) }),
          el("td", { dir: "ltr", text: `${Math.round(Number(step.latency_ms || 0))} ms` }),
          el("td", { dir: "ltr", text: fmtUsd(step.estimated_cost_usd, 6) }),
        ),
      );
    }
    return el(
      "div",
      { className: "stack-xs" },
      el("h4", { text: "פירוט שלבים (Tokens & Latency)" }),
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "data-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { text: "שלב" }),
              el("th", { text: "רמה" }),
              el("th", { text: "מודל" }),
              el("th", { text: "שירות" }),
              el("th", { text: "קלט" }),
              el("th", { text: "מטמון" }),
              el("th", { text: "פלט" }),
              el("th", { text: "זמן" }),
              el("th", { text: "עלות" }),
            ),
          ),
          tbody,
        ),
      ),
    );
  }

  function renderWorkflowDetails(receipt) {
    const out = receipt.output && typeof receipt.output === "object" ? receipt.output : {};
    const frag = el("div", { className: "stack-md" });
    const diffs = [];

    if (receipt.workflow === "pr_review") {
      const verdict = out.verdict && typeof out.verdict === "object" ? out.verdict : null;
      const summaryRow = el("div", { className: "meta-list" });
      if (out.repo) {
        summaryRow.appendChild(
          el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "ריפו / PR" }), el("code", { dir: "ltr", text: `${out.repo}#${out.pr_number || ""}` })),
        );
      }
      if (out.head_branch || out.base_branch) {
        summaryRow.appendChild(
          el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "ענפים" }), el("code", { dir: "ltr", text: `${out.head_branch || "?"} -> ${out.base_branch || "main"}` })),
        );
      }
      if (out.stop_reason) {
        summaryRow.appendChild(
          el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "סיבת סיום" }), el("span", { className: out.approved ? "badge badge-success" : "badge badge-warning", text: out.approved ? "אושר" : String(out.stop_reason) })),
        );
      }
      if (summaryRow.childNodes.length) {
        frag.appendChild(summaryRow);
      }
      if (verdict && verdict.summary) {
        frag.appendChild(el("div", { className: "stack-xs" }, el("h4", { text: "סיכום סקירה" }), renderSafeMarkdown(verdict.summary)));
      }
      if (verdict && Array.isArray(verdict.issues) && verdict.issues.length > 0) {
        const list = el("div", { className: "stack-xs" }, el("h4", { text: `ממצאים (${verdict.issues.length})` }));
        for (const issue of verdict.issues) {
          list.appendChild(
            el(
              "div",
              { className: "issue-card" },
              el(
                "div",
                { className: "row-between" },
                el("code", { dir: "ltr", text: issue.file || "unknown" }),
                el("span", { className: `badge ${severityClass(issue.severity)}`, dir: "ltr", text: issue.severity || "info" }),
              ),
              el("p", { dir: "auto", className: "text-sm", text: issue.message || "" }),
              issue.suggestion ? el("p", { dir: "auto", className: "text-sm muted", text: `המלצה: ${issue.suggestion}` }) : null,
            ),
          );
        }
        frag.appendChild(list);
      }
      if (out.checks && typeof out.checks === "object") {
        const passed = Boolean(out.checks.passed);
        const noTests = Boolean(out.checks.no_tests);
        const badgeCls = passed ? "badge-success" : noTests ? "badge-warning" : "badge-error";
        const badgeText = passed ? "בדיקות עברו" : noTests ? "לא נמצאו בדיקות" : "בדיקות נכשלו";
        const checkBox = el(
          "div",
          { className: "stack-xs" },
          el("div", { className: "row-between" }, el("h4", { text: "תוצאות בדיקות" }), el("span", { className: `badge ${badgeCls}`, text: badgeText })),
        );
        const logText = [out.checks.stdout, out.checks.stderr].filter(Boolean).join("\n").trim();
        if (logText) {
          checkBox.appendChild(makeCodeBlock(out.checks.command || "pytest -q", logText));
        }
        frag.appendChild(checkBox);
      }
      if (out.last_patch && typeof out.last_patch === "object") {
        if (out.last_patch.summary) {
          frag.appendChild(el("div", { className: "stack-xs" }, el("h4", { text: "תיקון אחרון" }), el("p", { dir: "auto", className: "text-sm", text: out.last_patch.summary })));
        }
        if (out.last_patch.patch_diff) {
          diffs.push({ title: "Patch Diff (last_patch)", text: out.last_patch.patch_diff });
        }
      }
      if (Array.isArray(out.history)) {
        for (const entry of out.history) {
          if (entry && entry.role === "developer" && entry.patch && entry.patch.patch_diff) {
            const already = diffs.some((d) => d.text === entry.patch.patch_diff);
            if (!already) {
              diffs.push({ title: `Patch Diff (iter ${entry.iteration || "?"})`, text: entry.patch.patch_diff });
            }
          }
        }
      }
    } else if (receipt.workflow === "scraping_fleet") {
      if (out.health && typeof out.health === "object") {
        const h = out.health;
        const meta = el(
          "div",
          { className: "meta-list" },
          el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "מצב סקרייפר" }), el("span", { className: h.healthy ? "badge badge-success" : "badge badge-error", text: h.healthy ? "תקין" : "לא תקין" })),
          el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "HTTP Status" }), el("code", { dir: "ltr", text: String(h.status_code ?? "—") })),
          h.selector ? el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "Selector" }), el("code", { dir: "ltr", text: h.selector })) : null,
          h.matched_count !== null && h.matched_count !== undefined
            ? el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "התאמות שנמצאו" }), el("span", { dir: "ltr", text: fmtInt(h.matched_count) }))
            : null,
        );
        frag.appendChild(el("div", { className: "stack-xs" }, el("h4", { text: "בדיקת תקינות" }), meta));
        if (h.error_message) {
          frag.appendChild(el("div", { className: "banner banner-error text-sm", dir: "auto", text: h.error_message }));
        }
        if (Array.isArray(h.sample_values) && h.sample_values.length > 0) {
          frag.appendChild(
            el(
              "div",
              { className: "chip-list" },
              ...h.sample_values.map((v) => el("span", { className: "chip", dir: "ltr", text: String(v) })),
            ),
          );
        }
      }
      if (out.diagnosis && typeof out.diagnosis === "object") {
        const d = out.diagnosis;
        const confPct = typeof d.confidence === "number" ? `${Math.round(d.confidence <= 1 ? d.confidence * 100 : d.confidence)}%` : "—";
        frag.appendChild(
          el(
            "div",
            { className: "stack-xs" },
            el("h4", { text: "אבחון ופתרון מוצע" }),
            el(
              "div",
              { className: "meta-list" },
              d.target_file ? el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "קובץ יעד" }), el("code", { dir: "ltr", text: d.target_file })) : null,
              d.updated_selector ? el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "Selector חדש" }), el("code", { dir: "ltr", text: d.updated_selector })) : null,
              el("div", { className: "meta-row" }, el("span", { className: "meta-label", text: "רמת ביטחון" }), el("span", { dir: "ltr", text: confPct })),
            ),
            d.root_cause ? el("p", { className: "text-sm", dir: "auto", text: `סיבת שורש: ${d.root_cause}` }) : null,
            d.proposed_fix ? el("p", { className: "text-sm muted", dir: "auto", text: `תיקון מוצע: ${d.proposed_fix}` }) : null,
          ),
        );
      }
      if (out.proposed_diff) {
        diffs.push({ title: "Proposed Diff", text: out.proposed_diff });
      }
      if (out.verification && typeof out.verification === "object") {
        const v = out.verification;
        frag.appendChild(
          el(
            "div",
            { className: "stack-xs" },
            el(
              "div",
              { className: "row-between" },
              el("h4", { text: "אימות ופריסה" }),
              el("span", { className: v.verified ? "badge badge-success" : "badge badge-warning", text: v.verified ? "אומת" : "דורש בדיקה" }),
            ),
            v.details ? el("p", { className: "text-sm", dir: "auto", text: v.details }) : null,
          ),
        );
      }
    } else if (receipt.workflow === "architect") {
      const plan = out.plan && typeof out.plan === "object" ? out.plan : null;
      if (plan) {
        if (plan.summary) {
          frag.appendChild(el("div", { className: "stack-xs" }, el("h4", { text: "תקציר ארכיטקטורה" }), el("p", { className: "text-sm", dir: "auto", text: plan.summary })));
        }
        const buildBullets = (title, items) => {
          if (!Array.isArray(items) || items.length === 0) {
            return null;
          }
          return el(
            "div",
            { className: "mini-card" },
            el("h4", { text: title }),
            el("ul", { className: "plain-list" }, ...items.map((item) => el("li", { dir: "auto", text: String(item) }))),
          );
        };
        const planGrid = el(
          "div",
          { className: "grid-3-compact" },
          buildBullets("רכיבים", plan.components),
          buildBullets("חוזי API", plan.api_contracts),
          buildBullets("סיכונים", plan.risks),
        );
        if (planGrid.childNodes.length) {
          frag.appendChild(planGrid);
        }
        if (plan.adr_markdown) {
          frag.appendChild(el("div", { className: "stack-xs" }, el("h4", { text: "מסמך ADR" }), renderSafeMarkdown(plan.adr_markdown)));
        }
      }
      if (out.adr_path) {
        frag.appendChild(el("p", { className: "text-sm muted" }, "נתיב ADR מקומי: ", el("code", { dir: "ltr", text: out.adr_path })));
      }
    } else if (receipt.workflow === "bot") {
      if (out.response) {
        frag.appendChild(el("div", { className: "stack-xs" }, el("h4", { text: "פלט הבוט" }), renderSafeMarkdown(out.response)));
      }
      if (out.tool_results) {
        frag.appendChild(
          el(
            "details",
            { className: "card details-card" },
            el("summary", { className: "details-summary", text: "תוצאות כלים שנאספו (tool_results)" }),
            el("div", { className: "details-body" }, makeCodeBlock("JSON", JSON.stringify(out.tool_results, null, 2))),
          ),
        );
      }
    }

    for (const d of diffs) {
      frag.appendChild(renderDiffBlock(d.title, d.text));
    }
    return frag;
  }

  function renderReceiptInto(container, receipt, options) {
    container.replaceChildren();
    if (!receipt || typeof receipt !== "object") {
      return;
    }
    const opts = options || {};
    const st = statusMeta(receipt.status);
    const out = receipt.output && typeof receipt.output === "object" ? receipt.output : {};
    const titleLabel = receipt.workflow === "bot" && out.bot_name ? `bot: ${out.bot_name}` : receipt.workflow;
    const copyIdBtn = el("button", { type: "button", className: "btn btn-ghost btn-xs", text: "העתק ID" });
    copyIdBtn.addEventListener("click", () => copyText(receipt.run_id || "", "מזהה הריצה הועתק."));

    const duration = fmtDuration(receipt.started_at, receipt.finished_at);
    const header = el(
      "div",
      { className: "row-between" },
      el(
        "div",
        { className: "row-actions" },
        el("span", { className: `badge ${st.cls}`, text: st.label }),
        el("span", { className: receipt.mode === "live" ? "badge badge-live" : "badge badge-neutral", dir: "ltr", text: receipt.mode === "live" ? "LIVE" : "DEMO" }),
        el("strong", { dir: "ltr", text: titleLabel }),
        el("span", { className: "chip", dir: "ltr", text: receipt.environment || "—" }),
      ),
      el(
        "div",
        { className: "row-actions" },
        el("code", { dir: "ltr", text: receipt.run_id || "—" }),
        copyIdBtn,
        duration ? el("span", { className: "muted text-xs", dir: "ltr", text: duration }) : null,
      ),
    );
    container.appendChild(header);

    // HITL Approval box
    if (receipt.status === "awaiting_approval") {
      const approveBtn = el("button", { type: "button", className: "btn btn-success", text: "אשר ובצע ב-GitHub" });
      const rejectBtn = el("button", { type: "button", className: "btn btn-danger", text: "דחה ועצור" });
      const hitlErr = el("div", { className: "banner banner-error", hidden: true });

      const handleDecision = async (approved) => {
        approveBtn.disabled = true;
        rejectBtn.disabled = true;
        hitlErr.hidden = true;
        try {
          const updated = await apiPost(`/api/v1/runs/${encodeURIComponent(receipt.run_id)}/approve`, { approved });
          showToast(approved ? "הפעולה אושרה ובוצעה." : "הפעולה נדחתה ונעצרה.", approved ? "success" : "warning");
          renderReceiptInto(container, updated, opts);
          if (typeof opts.onUpdated === "function") {
            opts.onUpdated(updated);
          }
          refreshAfterRun();
        } catch (err) {
          hitlErr.textContent = err.message;
          hitlErr.hidden = false;
          approveBtn.disabled = false;
          rejectBtn.disabled = false;
        }
      };

      approveBtn.addEventListener("click", () => handleDecision(true));
      rejectBtn.addEventListener("click", () => handleDecision(false));

      container.appendChild(
        el(
          "div",
          { className: "hitl-box" },
          el("div", { className: "hitl-box-title", text: "נדרש אישור אנושי (HITL) לפני ביצוע פעולת כתיבה" }),
          el(
            "p",
            { className: "text-sm" },
            "פעולה ממתינה: ",
            el("code", { dir: "ltr", text: receipt.hitl_pending_action || "mutating action" }),
          ),
          el("p", { className: "text-sm muted", text: "בדוק את האבחון וה-Diff למטה לפני האישור." }),
          hitlErr,
          el("div", { className: "row-actions" }, approveBtn, rejectBtn),
        ),
      );
    }

    if (receipt.error) {
      container.appendChild(el("div", { className: "banner banner-error", dir: "auto", text: `שגיאה: ${receipt.error}` }));
    }

    // Metrics strip
    const totalTokens = Number(receipt.total_input_tokens || 0) + Number(receipt.total_output_tokens || 0);
    container.appendChild(
      el(
        "div",
        { className: "receipt-meta-grid" },
        el(
          "div",
          { className: "receipt-metric" },
          el("div", { className: "receipt-metric-label", text: "טוקנים (סה״כ)" }),
          el("div", { className: "receipt-metric-value", dir: "ltr", text: fmtInt(totalTokens) }),
          el("div", { className: "text-xs muted", dir: "ltr", text: `in ${fmtInt(receipt.total_input_tokens)} / out ${fmtInt(receipt.total_output_tokens)}` }),
        ),
        el(
          "div",
          { className: "receipt-metric" },
          el("div", { className: "receipt-metric-label", text: "טוקנים במטמון" }),
          el("div", { className: "receipt-metric-value", dir: "ltr", text: fmtInt(receipt.total_cached_input_tokens) }),
        ),
        el(
          "div",
          { className: "receipt-metric" },
          el("div", { className: "receipt-metric-label", text: "עלות (USD)" }),
          el("div", { className: "receipt-metric-value", dir: "ltr", text: fmtUsd(receipt.total_cost_usd, 6) }),
          el("div", { className: "text-xs muted", dir: "ltr", text: `SP 10%: ${fmtUsd(receipt.total_cost_with_sp_usd, 6)}` }),
        ),
        el(
          "div",
          { className: "receipt-metric" },
          el("div", { className: "receipt-metric-label", text: "איטרציות / זמן" }),
          el("div", { className: "receipt-metric-value", dir: "ltr", text: fmtInt(receipt.iterations || 1) }),
          el("div", { className: "text-xs muted", text: fmtDateTime(receipt.started_at) }),
        ),
      ),
    );

    // GitHub & external links
    const links = collectReceiptLinks(out);
    if (links.length > 0) {
      container.appendChild(
        el(
          "div",
          { className: "stack-xs" },
          el("h4", { text: "קישורים שנוצרו / נבדקו" }),
          el("div", { className: "link-pills" }, ...links.map((item) => safeExternalLink(item.url, item.label))),
        ),
      );
    }

    // Workflow details
    const details = renderWorkflowDetails(receipt);
    if (details.childNodes.length > 0) {
      container.appendChild(details);
    }

    // Steps table
    const stepsTable = renderStepsTable(receipt.steps);
    if (stepsTable) {
      container.appendChild(stepsTable);
    }

    // Raw JSON
    container.appendChild(
      el(
        "details",
        { className: "card details-card" },
        el("summary", { className: "details-summary", text: "JSON גולמי (RunReceipt)" }),
        el("div", { className: "details-body" }, makeCodeBlock("RunReceipt", JSON.stringify(receipt, null, 2))),
      ),
    );
  }

  // ---------- View & Tab rendering ----------

  function renderView() {
    byId("boot-view").hidden = true;
    byId("login-view").hidden = state.authenticated;
    byId("app-shell").hidden = !state.authenticated;
    if (!state.authenticated) {
      byId("login-unconfigured").hidden = state.tokenConfigured;
      byId("login-submit").disabled = !state.tokenConfigured;
    }
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll("[data-tab]").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll("[data-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.panel !== tabName;
    });
    if (tabName === "history") {
      loadHistoryAndCosts();
    } else if (tabName === "integrations") {
      renderIntegrations();
    }
  }

  function renderStatus() {
    const ghPill = byId("pill-github");
    const gmPill = byId("pill-gemini");
    const banner = byId("status-warning-banner");
    const st = state.status;

    if (!st) {
      ghPill.className = "status-pill pill-neutral";
      ghPill.textContent = "GitHub: לא ידוע";
      gmPill.className = "status-pill pill-neutral";
      gmPill.textContent = "Gemini: לא ידוע";
      banner.hidden = true;
      return;
    }

    const gh = st.github || {};
    const gm = st.gemini || {};

    if (gh.connected) {
      ghPill.className = "status-pill pill-success";
      ghPill.textContent = gh.login ? `GitHub: מחובר (@${gh.login})` : "GitHub: מחובר";
    } else {
      ghPill.className = "status-pill pill-error";
      ghPill.textContent = "GitHub: לא מחובר";
    }

    if (gm.connected) {
      gmPill.className = "status-pill pill-success";
      gmPill.textContent = "Gemini: מחובר";
    } else {
      gmPill.className = "status-pill pill-error";
      gmPill.textContent = "Gemini: לא מחובר";
    }

    const warnings = [];
    if (!gh.connected) {
      warnings.push(
        el(
          "p",
          { className: "text-sm" },
          el("strong", { dir: "ltr", text: "GitHub: " }),
          gh.reason ? String(gh.reason) : "חיבור לא זמין.",
          " — הגדר ",
          el("code", { dir: "ltr", text: "GITHUB_TOKEN" }),
          " בקובץ ",
          el("code", { dir: "ltr", text: ".env" }),
          ".",
        ),
      );
    } else if (gh.repo_accessible === false && st.default_repo) {
      warnings.push(
        el(
          "p",
          { className: "text-sm" },
          el("strong", { dir: "ltr", text: "GitHub: " }),
          "לא נמצאה גישה לריפו ",
          el("code", { dir: "ltr", text: st.default_repo }),
          gh.reason ? ` (${gh.reason})` : "",
          ".",
        ),
      );
    }

    if (!gm.connected) {
      warnings.push(
        el(
          "p",
          { className: "text-sm" },
          el("strong", { dir: "ltr", text: "Gemini: " }),
          gm.reason ? String(gm.reason) : "חיבור לא זמין.",
          " — הרץ ",
          el("code", { dir: "ltr", text: "gcloud auth application-default login" }),
          " או הגדר ",
          el("code", { dir: "ltr", text: "GEMINI_API_KEY" }),
          " בקובץ ",
          el("code", { dir: "ltr", text: ".env" }),
          ".",
        ),
      );
    }

    if (warnings.length > 0) {
      banner.replaceChildren(...warnings);
      banner.hidden = false;
    } else {
      banner.replaceChildren();
      banner.hidden = true;
    }
  }

  function prefillDefaultRepos(force) {
    const repo = effectiveRepo();
    const ids = ["pr-repo", "sc-repo", "arch-repo", "gen-repo", "bot-repo"];
    for (const id of ids) {
      const input = byId(id);
      if (!input) {
        continue;
      }
      input.placeholder = repo;
      const isDirty = input.dataset.dirty === "1";
      const current = input.value.trim();
      if (force && !isDirty && (!current || current === DEFAULT_REPO_FALLBACK)) {
        input.value = repo;
      }
    }
    const scUrl = byId("sc-url");
    if (scUrl && !scUrl.value.trim() && scUrl.dataset.dirty !== "1") {
      scUrl.value = DEFAULT_SCRAPER_URL;
    }
  }

  function populateEnvSelects() {
    const names = state.environments.map((e) => e.name);
    const list = names.length ? names : ["dev-python", "dev-scraper"];
    document.querySelectorAll("select[data-env-select]").forEach((select) => {
      const previous = select.value;
      const preferred = select.dataset.envSelect;
      select.replaceChildren(...list.map((name) => el("option", { value: name, text: name })));
      if (previous && list.includes(previous)) {
        select.value = previous;
      } else if (preferred && list.includes(preferred)) {
        select.value = preferred;
      }
    });
  }

  function populateTierSelects() {
    const tiersObj = state.models && state.models.tiers ? state.models.tiers : null;
    const entries = tiersObj
      ? Object.entries(tiersObj).map(([key, cfg]) => ({
          key,
          label: cfg && cfg.model ? `${key} — ${cfg.model}` : key,
        }))
      : [
          { key: "fast", label: "fast" },
          { key: "coder", label: "coder" },
          { key: "architect", label: "architect" },
        ];
    const keys = entries.map((e) => e.key);
    document.querySelectorAll("select[data-tier-select]").forEach((select) => {
      const previous = select.value;
      const preferred = select.dataset.tierSelect || "fast";
      select.replaceChildren(...entries.map((item) => el("option", { value: item.key, text: item.label })));
      if (previous && keys.includes(previous)) {
        select.value = previous;
      } else if (keys.includes(preferred)) {
        select.value = preferred;
      }
    });
  }

  function renderBots() {
    const grid = byId("bots-grid");
    const empty = byId("bots-empty");
    grid.replaceChildren();
    if (!state.bots.length) {
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    for (const bot of state.bots) {
      const delBtn = el("button", {
        type: "button",
        className: "btn btn-danger-ghost btn-xs",
        text: "מחק",
        "aria-label": `מחק את הבוט ${bot.name}`,
      });
      delBtn.addEventListener("click", () => {
        openConfirmDialog(
          `האם למחוק את הבוט "${bot.name}" מתיקיית bots/? פעולה זו אינה ניתנת לביטול.`,
          async () => {
            await apiDelete(`/api/v1/bots/${encodeURIComponent(bot.name)}`);
            showToast(`הבוט "${bot.name}" נמחק.`, "success");
            await loadBots();
            loadStatus();
          },
        );
      });

      const badges = el(
        "div",
        { className: "chip-list" },
        el("span", { className: "badge badge-primary", dir: "ltr", text: bot.model_tier || "fast" }),
        el("span", { className: "badge badge-neutral", dir: "ltr", text: bot.environment || "dev-python" }),
        bot.schedule_cron ? el("span", { className: "chip", dir: "ltr", text: bot.schedule_cron }) : null,
        bot.hitl_required ? el("span", { className: "badge badge-warning", text: "HITL" }) : null,
      );

      const tools = Array.isArray(bot.tools) && bot.tools.length
        ? el("div", { className: "chip-list" }, ...bot.tools.map((t) => el("span", { className: t === "open_issue" || t === "open_pr" ? "chip chip-warn" : "chip", dir: "ltr", text: t })))
        : null;

      const promptInput = el("input", {
        type: "text",
        dir: "auto",
        placeholder: "הוראה לריצה (אופציונלי — ברירת מחדל: בדיקה שגרתית)",
        "aria-label": `הוראה להרצת ${bot.name}`,
      });
      const runBtn = el("button", { type: "submit", className: "btn btn-primary btn-sm btn-block", text: "הרץ עכשיו" });
      const runForm = el("form", { className: "bot-run-form" }, promptInput, runBtn);
      runForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const prompt = promptInput.value.trim() || "Run scheduled check and summarize findings.";
        const payload = { prompt };
        if (bot.repo) {
          payload.repo_override = bot.repo;
        }
        if (bot.target_url) {
          payload.url_override = bot.target_url;
        }
        await executeLiveRun(
          `הרצת בוט: ${bot.name}`,
          {
            workflow: "bot",
            environment: bot.environment || "dev-python",
            demo: false,
            approved: false,
            bot_name: bot.name,
            model_tier_override: null,
            payload,
          },
          runBtn,
        );
      });

      const card = el(
        "article",
        { className: "card bot-card", dataset: { botName: bot.name } },
        el("div", { className: "row-between" }, el("h4", { dir: "ltr", text: bot.name }), delBtn),
        el("p", { className: "text-sm muted", dir: "auto", text: bot.description || "" }),
        badges,
        tools,
        bot.repo ? el("p", { className: "text-xs muted" }, "ריפו: ", el("code", { dir: "ltr", text: bot.repo })) : null,
        bot.target_url ? el("p", { className: "text-xs muted" }, "יעד: ", el("code", { dir: "ltr", text: bot.target_url })) : null,
        runForm,
      );
      grid.appendChild(card);
    }
  }

  function renderEnvironments() {
    const grid = byId("envs-grid");
    grid.replaceChildren();
    if (!state.environments.length) {
      grid.appendChild(el("div", { className: "card empty-state muted", text: "לא נמצאו סביבות." }));
      return;
    }

    for (const env of state.environments) {
      const secretKeys = env.secrets && typeof env.secrets === "object" ? Object.keys(env.secrets) : [];
      const hitlTools = env.permissions && Array.isArray(env.permissions.hitl_required_tools) ? env.permissions.hitl_required_tools : [];
      const mcps = Array.isArray(env.mcp_servers) ? env.mcp_servers : [];

      const chipGroup = (label, items, warn) => {
        if (!items || !items.length) {
          return null;
        }
        return el(
          "div",
          { className: "env-section" },
          el("span", { className: "env-label", text: label }),
          el("div", { className: "chip-list" }, ...items.map((item) => el("span", { className: warn ? "chip chip-warn" : "chip", dir: "ltr", text: item }))),
        );
      };

      const dockerBtn = el("button", { type: "button", className: "btn btn-secondary btn-sm", text: "הצג Dockerfile ופקודת Deploy" });
      dockerBtn.addEventListener("click", () => openDockerfileDialog(env.name));

      const card = el(
        "article",
        { className: "card env-card" },
        el(
          "div",
          { className: "row-between" },
          el("div", null, el("h3", { dir: "ltr", text: env.name }), el("p", { className: "text-sm muted", dir: "auto", text: env.description || "" })),
          el("span", { className: "badge badge-primary", dir: "ltr", text: env.model_tier_default || "fast" }),
        ),
        el(
          "div",
          { className: "chip-list" },
          el("span", { className: "chip", dir: "ltr", text: env.base_image || "—" }),
          el("span", { className: "chip", dir: "ltr", text: `CPU ${env.cpu || "1"}` }),
          el("span", { className: "chip", dir: "ltr", text: `RAM ${env.memory || "1Gi"}` }),
          el("span", { className: "chip", dir: "ltr", text: `max ${env.max_instances || 5}` }),
        ),
        chipGroup("Python packages", env.packages, false),
        chipGroup("System packages", env.system_packages, false),
        chipGroup("Secrets (keys)", secretKeys, false),
        chipGroup("MCP servers", mcps.map((m) => `${m.name} (${m.transport || "http"})`), false),
        chipGroup("HITL tools", hitlTools, true),
        el("div", { className: "card-footer" }, dockerBtn),
      );
      grid.appendChild(card);
    }
  }

  function renderCostReport() {
    const strip = byId("cost-kpi-strip");
    const projOut = byId("cost-projection-output");
    const breakdowns = byId("cost-breakdowns");
    const r = state.costReport;

    strip.replaceChildren();
    projOut.replaceChildren();
    breakdowns.replaceChildren();

    if (!r) {
      return;
    }

    const totalTokens = Number(r.total_input_tokens || 0) + Number(r.total_output_tokens || 0);
    const kpi = (label, value, sub) =>
      el(
        "div",
        { className: "kpi-card" },
        el("span", { className: "kpi-label", text: label }),
        el("span", { className: "kpi-value", dir: "ltr", text: value }),
        sub ? el("span", { className: "kpi-sub", dir: "ltr", text: sub }) : null,
      );

    strip.appendChild(
      kpi("ריצות חיות / סה״כ", `${fmtInt(r.live_runs)} / ${fmtInt(r.total_runs)}`, `completed: ${fmtInt(r.completed_runs)} · pending: ${fmtInt(r.awaiting_approval_runs)}`),
    );
    strip.appendChild(
      kpi("סה״כ טוקנים", fmtInt(totalTokens), `in ${fmtInt(r.total_input_tokens)} · out ${fmtInt(r.total_output_tokens)} · cached ${fmtInt(r.total_cached_input_tokens)}`),
    );
    strip.appendChild(
      kpi("עלות מצטברת (USD)", fmtUsd(r.total_cost_usd, 6), `ממוצע לריצה: ${fmtUsd(r.avg_cost_per_run_usd, 6)}`),
    );
    strip.appendChild(
      kpi("עלות עם SP 10%", fmtUsd(r.total_cost_with_sp_usd, 6), `ממוצע לריצה: ${fmtUsd(r.avg_cost_with_sp_per_run_usd, 6)}`),
    );

    projOut.appendChild(
      el("span", null, "תחזית חודשית: ", el("strong", { dir: "ltr", text: fmtUsd(r.projected_monthly_cost_usd, 4) })),
    );
    projOut.appendChild(
      el("span", null, "עם SP 10%: ", el("strong", { dir: "ltr", text: fmtUsd(r.projected_monthly_cost_with_sp_usd, 4) })),
    );
    if (r.estimated_monthly_savings_usd !== null && r.estimated_monthly_savings_usd !== undefined) {
      projOut.appendChild(
        el(
          "span",
          null,
          "חיסכון חודשי משוער: ",
          el("strong", {
            dir: "ltr",
            text: `${fmtUsd(r.estimated_monthly_savings_usd, 2)} (${Number(r.estimated_savings_pct || 0).toFixed(1)}%)`,
          }),
        ),
      );
    }

    const byWf = r.by_workflow && typeof r.by_workflow === "object" ? Object.entries(r.by_workflow) : [];
    if (byWf.length > 0) {
      const tbody = el("tbody");
      for (const [wf, info] of byWf) {
        tbody.appendChild(
          el(
            "tr",
            null,
            el("td", { dir: "ltr", text: wf }),
            el("td", { dir: "ltr", text: fmtInt(info.runs) }),
            el("td", { dir: "ltr", text: fmtUsd(info.total_cost_usd, 6) }),
            el("td", { dir: "ltr", text: fmtUsd(info.total_cost_with_sp_usd, 6) }),
          ),
        );
      }
      breakdowns.appendChild(
        el(
          "article",
          { className: "card stack-sm" },
          el("h3", { text: "פילוח לפי תרחיש" }),
          el(
            "div",
            { className: "table-wrap" },
            el(
              "table",
              { className: "data-table" },
              el("thead", null, el("tr", null, el("th", { text: "תרחיש" }), el("th", { text: "ריצות" }), el("th", { text: "עלות" }), el("th", { text: "SP 10%" }))),
              tbody,
            ),
          ),
        ),
      );
    }

    const byTier = r.by_tier && typeof r.by_tier === "object" ? Object.entries(r.by_tier) : [];
    if (byTier.length > 0) {
      const tbody = el("tbody");
      for (const [tier, info] of byTier) {
        tbody.appendChild(
          el(
            "tr",
            null,
            el("td", { dir: "ltr", text: tier }),
            el("td", { dir: "ltr", text: fmtInt(info.steps) }),
            el("td", { dir: "ltr", text: fmtInt(Number(info.input_tokens || 0) + Number(info.output_tokens || 0)) }),
            el("td", { dir: "ltr", text: fmtUsd(info.total_cost_usd, 6) }),
          ),
        );
      }
      breakdowns.appendChild(
        el(
          "article",
          { className: "card stack-sm" },
          el("h3", { text: "פילוח לפי רמת מודל" }),
          el(
            "div",
            { className: "table-wrap" },
            el(
              "table",
              { className: "data-table" },
              el("thead", null, el("tr", null, el("th", { text: "רמה" }), el("th", { text: "שלבים" }), el("th", { text: "טוקנים" }), el("th", { text: "עלות" }))),
              tbody,
            ),
          ),
        ),
      );
    }
  }

  function renderRunsTable() {
    const tbody = byId("runs-table-body");
    const empty = byId("runs-empty");
    const label = byId("runs-count-label");
    tbody.replaceChildren();
    label.textContent = state.runs.length ? `${state.runs.length} ריצות מוצגות` : "";

    if (!state.runs.length) {
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    for (const run of state.runs) {
      const st = statusMeta(run.status);
      const out = run.output && typeof run.output === "object" ? run.output : {};
      const wfText = run.workflow === "bot" && out.bot_name ? `bot: ${out.bot_name}` : run.workflow;
      const totalTok = Number(run.total_input_tokens || 0) + Number(run.total_output_tokens || 0);
      const tr = el(
        "tr",
        { className: "is-clickable", tabindex: "0", role: "button", "aria-label": `הצג פרטי ריצה ${run.run_id}` },
        el("td", null, el("code", { dir: "ltr", text: run.run_id || "—" })),
        el("td", { dir: "ltr", text: wfText || "—" }),
        el("td", { dir: "ltr", text: run.environment || "—" }),
        el("td", null, el("span", { className: run.mode === "live" ? "badge badge-live" : "badge badge-neutral", dir: "ltr", text: run.mode === "live" ? "LIVE" : "DEMO" })),
        el("td", null, el("span", { className: `badge ${st.cls}`, text: st.label })),
        el("td", { dir: "ltr", text: fmtInt(totalTok) }),
        el("td", { dir: "ltr", text: fmtUsd(run.total_cost_usd, 6) }),
        el("td", { text: fmtDateTime(run.started_at) }),
      );
      const open = () => openReceiptDialog(run);
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          open();
        }
      });
      tbody.appendChild(tr);
    }
  }

  function renderIntegrations() {
    const webhookUrl = `${window.location.origin}/webhooks/github`;
    byId("webhook-url").textContent = webhookUrl;

    const scheduled = state.bots.filter((b) => typeof b.schedule_cron === "string" && b.schedule_cron.trim());
    byId("scheduler-count").textContent = `${scheduled.length} בוטים מתוזמנים`;
    const container = byId("scheduler-snippets");
    const empty = byId("scheduler-empty");
    container.replaceChildren();

    if (!scheduled.length) {
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    for (const bot of scheduled) {
      const payload = {
        workflow: "bot",
        bot_name: bot.name,
        environment: bot.environment || "dev-python",
        demo: false,
        approved: false,
        payload: { prompt: "Run scheduled check and summarize findings." },
      };
      const jobName = `agentops-${bot.name.replace(/[^a-z0-9-]/g, "-")}`;
      const cmd = [
        `gcloud scheduler jobs create http ${shellSingleQuote(jobName)} \\`,
        `  --location="us-central1" \\`,
        `  --schedule=${shellSingleQuote(bot.schedule_cron.trim())} \\`,
        `  --uri="https://YOUR_CLOUD_RUN_URL/api/v1/runs" \\`,
        `  --http-method=POST \\`,
        `  --headers="Content-Type=application/json,Authorization=Bearer \${AGENTOPS_API_TOKEN}" \\`,
        `  --message-body=${shellSingleQuote(JSON.stringify(payload))}`,
      ].join("\n");
      container.appendChild(makeCodeBlock(`${bot.name} (${bot.schedule_cron.trim()})`, cmd));
    }
  }

  // ---------- Dialogs ----------

  function closeDialog(id) {
    const dialog = byId(id);
    if (dialog && dialog.open) {
      dialog.close();
    }
  }

  async function openReceiptDialog(run) {
    const dialog = byId("receipt-dialog");
    const title = byId("receipt-dialog-title");
    const body = byId("receipt-dialog-body");
    title.textContent = `פרטי ריצה — ${run.run_id}`;
    renderReceiptInto(body, run, {
      onUpdated: (updated) => {
        title.textContent = `פרטי ריצה — ${updated.run_id}`;
      },
    });
    dialog.showModal();

    try {
      const fresh = await apiGet(`/api/v1/runs/${encodeURIComponent(run.run_id)}`);
      if (fresh && fresh.run_id && dialog.open) {
        renderReceiptInto(body, fresh, {
          onUpdated: (updated) => {
            title.textContent = `פרטי ריצה — ${updated.run_id}`;
          },
        });
      }
    } catch {
      // Keep cached row receipt displayed if refresh fails.
    }
  }

  async function openDockerfileDialog(envName) {
    const dialog = byId("dockerfile-dialog");
    const title = byId("dockerfile-dialog-title");
    const body = byId("dockerfile-dialog-body");
    title.textContent = `Dockerfile ו-Deploy — ${envName}`;
    body.replaceChildren(
      el("div", { className: "loading-box" }, el("span", { className: "spinner", "aria-hidden": "true" }), el("span", { text: "טוען קובץ Dockerfile..." })),
    );
    dialog.showModal();

    try {
      const data = await apiGet(`/api/v1/environments/${encodeURIComponent(envName)}/dockerfile`);
      body.replaceChildren(
        makeCodeBlock(`Dockerfile (${data.environment || envName})`, data.dockerfile || ""),
        makeCodeBlock("Deploy Command", data.deploy_command || ""),
      );
    } catch (err) {
      body.replaceChildren(el("div", { className: "banner banner-error", text: err.message }));
    }
  }

  function openConfirmDialog(message, onAccept) {
    byId("confirm-dialog-message").textContent = message;
    confirmCallback = onAccept;
    byId("confirm-dialog").showModal();
  }

  // ---------- Active Run Execution ----------

  function stopRunTimer() {
    if (runTimerId !== null) {
      window.clearInterval(runTimerId);
      runTimerId = null;
    }
  }

  function startRunTimer() {
    stopRunTimer();
    runTimerStart = Date.now();
    const timerNode = byId("active-result-timer");
    const tick = () => {
      const elapsed = Math.floor((Date.now() - runTimerStart) / 1000);
      const mins = String(Math.floor(elapsed / 60)).padStart(2, "0");
      const secs = String(elapsed % 60).padStart(2, "0");
      timerNode.textContent = `${mins}:${secs}`;
    };
    tick();
    runTimerId = window.setInterval(tick, 500);
  }

  async function executeLiveRun(label, requestBody, submitBtn) {
    const section = byId("active-result-section");
    const title = byId("active-result-title");
    const loading = byId("active-result-loading");
    const loadingText = byId("active-result-loading-text");
    const body = byId("active-result-body");

    section.hidden = false;
    title.textContent = label;
    loadingText.textContent = `מריץ: ${label} מול Gemini ו-GitHub...`;
    loading.hidden = false;
    setBanner("active-result-error", "");
    body.replaceChildren();
    startRunTimer();
    section.scrollIntoView({ behavior: "smooth", block: "nearest" });

    if (submitBtn) {
      submitBtn.disabled = true;
    }
    try {
      const receipt = await apiPost("/api/v1/runs", { ...requestBody, demo: false });
      stopRunTimer();
      loading.hidden = true;
      renderReceiptInto(body, receipt);
      if (receipt.status === "awaiting_approval") {
        showToast("הריצה ממתינה לאישור HITL.", "warning");
      } else if (receipt.status === "completed") {
        showToast("הריצה הסתיימה בהצלחה.", "success");
      } else {
        showToast("הריצה הסתיימה בשגיאה.", "error");
      }
      refreshAfterRun();
    } catch (err) {
      stopRunTimer();
      loading.hidden = true;
      setBanner("active-result-error", err.message);
      showToast(err.message, "error");
    } finally {
      if (submitBtn) {
        submitBtn.disabled = false;
      }
    }
  }

  async function refreshAfterRun() {
    await Promise.allSettled([loadStatus(), loadHistoryAndCosts()]);
  }

  // ---------- Data loaders ----------

  async function loadStatus() {
    const btn = byId("btn-refresh-status");
    if (btn) {
      btn.disabled = true;
    }
    try {
      state.status = await apiGet("/api/v1/status");
      if (state.status && state.status.default_repo) {
        state.defaultRepo = state.status.default_repo;
      }
      renderStatus();
      prefillDefaultRepos(true);
    } catch (err) {
      showToast(`שגיאה בטעינת סטטוס: ${err.message}`, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
      }
    }
  }

  async function loadEnvironments() {
    try {
      const data = await apiGet("/api/v1/environments");
      state.environments = Array.isArray(data && data.environments) ? data.environments : [];
      populateEnvSelects();
      renderEnvironments();
    } catch (err) {
      showToast(`שגיאה בטעינת סביבות: ${err.message}`, "error");
    }
  }

  async function loadBots() {
    try {
      const data = await apiGet("/api/v1/bots");
      state.bots = Array.isArray(data && data.bots) ? data.bots : [];
      renderBots();
      renderIntegrations();
    } catch (err) {
      showToast(`שגיאה בטעינת בוטים: ${err.message}`, "error");
    }
  }

  async function loadModels() {
    try {
      state.models = await apiGet("/api/v1/models");
      populateTierSelects();
    } catch {
      populateTierSelects();
    }
  }

  async function loadCostReport() {
    const params = new URLSearchParams();
    const projRuns = byId("proj-runs").value.trim();
    const baseline = byId("proj-baseline").value.trim();
    if (projRuns) {
      params.set("projected_runs_per_month", projRuns);
    }
    if (baseline !== "") {
      params.set("baseline_monthly_usd", baseline);
    }
    const qs = params.toString();
    state.costReport = await apiGet(qs ? `/api/v1/cost-report?${qs}` : "/api/v1/cost-report");
    renderCostReport();
  }

  async function loadRuns() {
    const data = await apiGet("/api/v1/runs?limit=30");
    state.runs = Array.isArray(data && data.runs) ? data.runs : [];
    renderRunsTable();
  }

  async function loadHistoryAndCosts() {
    const results = await Promise.allSettled([loadCostReport(), loadRuns()]);
    const failed = results.find((r) => r.status === "rejected");
    if (failed && state.activeTab === "history") {
      showToast(`שגיאה בטעינת היסטוריה: ${failed.reason.message}`, "error");
    }
  }

  async function hydrateApp() {
    renderView();
    prefillDefaultRepos(true);
    await Promise.allSettled([
      loadStatus(),
      loadModels(),
      loadEnvironments(),
      loadBots(),
    ]);
    renderIntegrations();
  }

  // ---------- Event wiring ----------

  function bindAuth() {
    byId("login-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner("login-error", "");
      const tokenInput = byId("login-token");
      const token = tokenInput.value.trim();
      if (!token) {
        setBanner("login-error", "יש להזין אסימון גישה.");
        return;
      }
      const btn = byId("login-submit");
      btn.disabled = true;
      try {
        const res = await apiPost("/auth/login", { token });
        tokenInput.value = "";
        csrfToken = typeof res.csrf_token === "string" ? res.csrf_token : "";
        state.authenticated = Boolean(res.authenticated);
        if (state.authenticated) {
          await hydrateApp();
        }
      } catch (err) {
        setBanner("login-error", err.message);
      } finally {
        btn.disabled = false;
      }
    });

    byId("btn-logout").addEventListener("click", async () => {
      try {
        await apiPost("/auth/logout", {});
      } catch {
        // Proceed with local sign-out even if server already expired the session.
      }
      csrfToken = "";
      state.authenticated = false;
      state.status = null;
      state.runs = [];
      state.costReport = null;
      stopRunTimer();
      for (const id of ["pr-repo", "sc-repo", "arch-repo", "ci-repo", "gen-repo", "bot-repo", "sc-url"]) {
        const input = byId(id);
        if (input) {
          delete input.dataset.dirty;
        }
      }
      byId("active-result-section").hidden = true;
      renderView();
      showToast("התנתקת בהצלחה.");
    });

    byId("btn-refresh-status").addEventListener("click", () => loadStatus());
  }

  function bindNavigationAndDialogs() {
    document.querySelectorAll("[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    byId("btn-goto-builder").addEventListener("click", () => switchTab("builder"));
    byId("btn-jump-to-run").addEventListener("click", () => {
      switchTab("run");
      const targetName = state.lastSavedBotName;
      const cards = targetName ? Array.from(document.querySelectorAll("#bots-grid .bot-card")) : [];
      const match = cards.find((c) => c.dataset.botName === targetName);
      if (match) {
        match.scrollIntoView({ behavior: "smooth", block: "center" });
        const input = match.querySelector('input[type="text"]');
        if (input) {
          input.focus({ preventScroll: true });
        }
      } else {
        byId("bots-heading").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
      btn.addEventListener("click", () => closeDialog(btn.dataset.closeDialog));
    });

    document.querySelectorAll("dialog.modal").forEach((dialog) => {
      dialog.addEventListener("click", (event) => {
        if (event.target === dialog) {
          dialog.close();
        }
      });
    });

    byId("confirm-dialog-accept").addEventListener("click", async () => {
      const btn = byId("confirm-dialog-accept");
      const fn = confirmCallback;
      confirmCallback = null;
      btn.disabled = true;
      try {
        if (typeof fn === "function") {
          await fn();
        }
        closeDialog("confirm-dialog");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    document.querySelectorAll("[data-copy-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = byId(btn.dataset.copyTarget);
        if (target) {
          copyText(target.textContent || "");
        }
      });
    });
  }

  function bindRunForms() {
    byId("form-pr-review").addEventListener("submit", async (event) => {
      event.preventDefault();
      const repo = byId("pr-repo").value.trim();
      const prNumber = Number.parseInt(byId("pr-number").value, 10);
      const maxIter = Number.parseInt(byId("pr-max-iter").value, 10);
      if (!repo || !Number.isInteger(prNumber) || prNumber < 1) {
        showToast("יש להזין ריפו ומספר PR תקין.", "warning");
        return;
      }
      const btn = event.submitter || event.target.querySelector('button[type="submit"]');
      await executeLiveRun(
        `PR Review — ${repo}#${prNumber}`,
        {
          workflow: "pr_review",
          environment: byId("pr-env").value || "dev-python",
          demo: false,
          approved: false,
          bot_name: null,
          model_tier_override: null,
          payload: {
            repo,
            pr_number: prNumber,
            max_iterations: Number.isInteger(maxIter) ? Math.min(5, Math.max(1, maxIter)) : 3,
            reviewer_tier: (byId("pr-reviewer-tier") && byId("pr-reviewer-tier").value) || null,
            post_review: byId("pr-post-review").checked,
            push_fixes: byId("pr-push-fixes").checked,
          },
        },
        btn,
      );
    });

    byId("form-scraping").addEventListener("submit", async (event) => {
      event.preventDefault();
      const scraperName = byId("sc-name").value.trim();
      const targetUrl = byId("sc-url").value.trim();
      const repo = byId("sc-repo").value.trim();
      const selector = byId("sc-selector").value.trim();
      const targetFile = byId("sc-file").value.trim();
      if (!scraperName || !targetUrl) {
        showToast("יש להזין שם סקרייפר וכתובת יעד.", "warning");
        return;
      }
      const payload = {
        scraper_name: scraperName,
        target_url: targetUrl,
      };
      if (repo) {
        payload.repo = repo;
      }
      if (selector) {
        payload.selector = selector;
      }
      if (targetFile) {
        payload.target_file = targetFile;
      }
      const deployWf = byId("sc-deploy-wf") ? byId("sc-deploy-wf").value.trim() : "";
      if (deployWf) {
        payload.deploy_workflow = deployWf;
      }
      payload.open_issue_on_failure = Boolean(byId("sc-open-issue") && byId("sc-open-issue").checked);
      const btn = event.submitter || event.target.querySelector('button[type="submit"]');
      await executeLiveRun(
        `Scraping Fleet — ${scraperName}`,
        {
          workflow: "scraping_fleet",
          environment: byId("sc-env").value || "dev-scraper",
          demo: false,
          approved: false,
          bot_name: null,
          model_tier_override: null,
          payload,
        },
        btn,
      );
    });

    byId("form-architect").addEventListener("submit", async (event) => {
      event.preventDefault();
      const componentName = byId("arch-component").value.trim();
      const requirements = byId("arch-requirements").value.trim();
      const repo = byId("arch-repo").value.trim();
      const openPr = byId("arch-open-pr").checked;
      if (!componentName || !requirements) {
        showToast("יש להזין שם רכיב ודרישות.", "warning");
        return;
      }
      if (openPr && !repo) {
        showToast("כדי לפתוח PR עם ADR יש להזין ריפו (owner/repo).", "warning");
        return;
      }
      const payload = {
        component_name: componentName,
        requirements,
        open_pr: openPr,
        refine_passes: Number.parseInt((byId("arch-refine") && byId("arch-refine").value) || "1", 10) || 1,
      };
      if (repo) {
        payload.repo = repo;
      }
      const archModel = byId("arch-model-override") ? byId("arch-model-override").value.trim() : "";
      const btn = event.submitter || event.target.querySelector('button[type="submit"]');
      await executeLiveRun(
        `Architect — ${componentName}`,
        {
          workflow: "architect",
          environment: byId("arch-env").value || "dev-python",
          demo: false,
          approved: false,
          bot_name: null,
          model_tier_override: null,
          model_override: archModel || null,
          payload,
        },
        btn,
      );
    });

    const fleetBtn = byId("btn-run-fleet-batch");
    if (fleetBtn) {
      fleetBtn.addEventListener("click", async () => {
        await executeLiveRun(
          "Scraping Fleet Batch",
          {
            workflow: "scraping_fleet_batch",
            environment: "dev-scraper",
            demo: false,
            approved: false,
            payload: { only_enabled: true },
          },
          fleetBtn,
        );
      });
    }

    const ciForm = byId("form-ci-triage");
    if (ciForm) {
      ciForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const repo = byId("ci-repo").value.trim() || state.defaultRepo;
        const branch = byId("ci-branch").value.trim() || "main";
        const logExcerpt = byId("ci-log").value.trim();
        const btn = event.submitter || event.target.querySelector('button[type="submit"]');
        await executeLiveRun(
          `CI/CD Triage — ${repo}`,
          {
            workflow: "ci_triage",
            environment: "dev-ci",
            demo: false,
            approved: false,
            payload: {
              repo,
              branch,
              log_excerpt: logExcerpt || null,
              open_issue: byId("ci-open-issue").checked,
              open_pr: byId("ci-open-pr").checked,
            },
          },
          btn,
        );
      });
    }

    const syncBtn = byId("btn-sync-schedules-preview");
    if (syncBtn) {
      syncBtn.addEventListener("click", async () => {
        syncBtn.disabled = true;
        try {
          const res = await apiPost("/api/v1/schedules/sync", { apply: false });
          const count = (res && res.count) || 0;
          setBanner("scheduler-sync-result", `מוכנים לסנכרון ${count} תזמוני Cloud Scheduler (הרץ עם CLI: agentops sync-schedules --apply).`);
        } catch (err) {
          setBanner("scheduler-sync-result", err.message);
        } finally {
          syncBtn.disabled = false;
        }
      });
    }

    byId("btn-reload-bots").addEventListener("click", () => loadBots());
    byId("btn-clear-result").addEventListener("click", () => {
      stopRunTimer();
      byId("active-result-section").hidden = true;
      byId("active-result-body").replaceChildren();
      setBanner("active-result-error", "");
    });
  }

  function fillBotForm(bot) {
    byId("bot-name").value = bot.name || "";
    byId("bot-description").value = bot.description || "";
    const envSelect = byId("bot-env");
    if (bot.environment && Array.from(envSelect.options).some((o) => o.value === bot.environment)) {
      envSelect.value = bot.environment;
    }
    const tierSelect = byId("bot-tier");
    if (bot.model_tier && Array.from(tierSelect.options).some((o) => o.value === bot.model_tier)) {
      tierSelect.value = bot.model_tier;
    }
    byId("bot-repo").value = bot.repo || "";
    byId("bot-target-url").value = bot.target_url || "";
    byId("bot-cron").value = bot.schedule_cron || "";
    byId("bot-hitl").checked = Boolean(bot.hitl_required);
    byId("bot-instruction").value = bot.instruction || "";
    if (byId("bot-memory-mode")) byId("bot-memory-mode").value = bot.memory_mode || "none";
    if (byId("bot-selector")) byId("bot-selector").value = bot.selector || "";
    if (byId("bot-notify-env")) byId("bot-notify-env").value = bot.notify_webhook_env || "";
    if (byId("bot-inst-repo")) byId("bot-inst-repo").value = bot.instruction_repo || "";
    if (byId("bot-inst-path")) byId("bot-inst-path").value = bot.instruction_path || "";
    if (byId("bot-mem-repo")) byId("bot-mem-repo").value = bot.memory_repo || "";
    if (byId("bot-mem-path")) byId("bot-mem-path").value = bot.memory_path || "";

    const selectedTools = new Set(Array.isArray(bot.tools) ? bot.tools : []);
    document.querySelectorAll('#form-bot-save input[name="tools"]').forEach((box) => {
      box.checked = selectedTools.has(box.value);
    });
  }

  function bindBuilderForms() {
    for (const toolId of ["bot-tool-open-issue", "bot-tool-open-pr", "bot-tool-comment-pr"]) {
      const box = byId(toolId);
      if (box) {
        box.addEventListener("change", (event) => {
          if (event.target.checked) {
            byId("bot-hitl").checked = true;
          }
        });
      }
    }

    byId("form-bot-generate").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner("gen-error", "");
      setBanner("gen-preview-banner", "");
      const description = byId("gen-description").value.trim();
      if (description.length < 5) {
        setBanner("gen-error", "יש להזין תיאור של לפחות 5 תווים.");
        return;
      }
      const btn = byId("btn-bot-generate");
      btn.disabled = true;
      btn.textContent = "מייצר הגדרה עם Gemini...";
      try {
        const res = await apiPost("/api/v1/bots/generate", {
          description,
          repo: byId("gen-repo").value.trim() || null,
          environment: byId("gen-env").value || "dev-python",
          model_tier: byId("gen-tier").value || "fast",
        });
        if (res && res.bot) {
          fillBotForm(res.bot);
          byId("bot-repo").dataset.dirty = "1";
          const cost = res.cost && typeof res.cost.total_cost_usd === "number" ? ` (${fmtUsd(res.cost.total_cost_usd, 6)})` : "";
          const rawTools = Array.isArray(res.bot.tools) ? res.bot.tools : [];
          const skipped = rawTools.filter((t) => !ALLOWED_BUILDER_TOOLS.has(t));
          const skippedNote = skipped.length ? ` (הכלים הבאים הושמטו כי אינם נתמכים בטופס: ${skipped.join(", ")})` : "";
          setBanner(
            "gen-preview-banner",
            `ההגדרה נוצרה עבור "${res.bot.name}" ומולאה בטופס למטה${cost}.${skippedNote} בדוק את הכלים וההנחיות ולחץ «שמור תרחיש ב-bots/».`,
          );
          byId("bot-save-success").hidden = true;
          byId("form-bot-save").scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      } catch (err) {
        setBanner("gen-error", err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "צור הגדרה עם Gemini";
      }
    });

    byId("form-bot-save").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner("bot-save-error", "");
      byId("bot-save-success").hidden = true;

      const name = byId("bot-name").value.trim();
      const description = byId("bot-description").value.trim();
      const instruction = byId("bot-instruction").value.trim();
      if (!ENTITY_NAME_RE.test(name)) {
        setBanner("bot-save-error", "שם הבוט חייב להיות באותיות אנגליות קטנות, ספרות, מקף או קו תחתון (ללא רווחים).");
        return;
      }
      if (!description || (!instruction && !(byId("bot-inst-repo") && byId("bot-inst-repo").value.trim() && byId("bot-inst-path") && byId("bot-inst-path").value.trim()))) {
        setBanner("bot-save-error", "יש למלא תיאור והנחיית מערכת (או ריפו + נתיב הוראות חייל).");
        return;
      }

      const tools = Array.from(document.querySelectorAll('#form-bot-save input[name="tools"]:checked'))
        .map((box) => box.value)
        .filter((t) => ALLOWED_BUILDER_TOOLS.has(t));

      const body = {
        name,
        description,
        environment: byId("bot-env").value || "dev-python",
        model_tier: byId("bot-tier").value || "fast",
        repo: byId("bot-repo").value.trim() || null,
        target_url: byId("bot-target-url").value.trim() || null,
        schedule_cron: byId("bot-cron").value.trim() || null,
        tools,
        hitl_required: byId("bot-hitl").checked,
        instruction,
        memory_mode: (byId("bot-memory-mode") && byId("bot-memory-mode").value) || "none",
        selector: (byId("bot-selector") && byId("bot-selector").value.trim()) || null,
        notify_webhook_env: (byId("bot-notify-env") && byId("bot-notify-env").value.trim()) || null,
        instruction_repo: (byId("bot-inst-repo") && byId("bot-inst-repo").value.trim()) || null,
        instruction_path: (byId("bot-inst-path") && byId("bot-inst-path").value.trim()) || null,
        memory_repo: (byId("bot-mem-repo") && byId("bot-mem-repo").value.trim()) || null,
        memory_path: (byId("bot-mem-path") && byId("bot-mem-path").value.trim()) || null,
        output_dir: "outputs",
      };

      const btn = byId("btn-bot-save");
      btn.disabled = true;
      try {
        const res = await apiPost("/api/v1/bots", body);
        const savedName = (res && res.bot && res.bot.name) || name;
        state.lastSavedBotName = savedName;
        byId("bot-save-success-text").textContent = `התרחיש "${savedName}" נשמר בהצלחה ב-bots/${savedName}.yaml.`;
        byId("bot-save-success").hidden = false;
        showToast(`הבוט "${savedName}" נשמר.`, "success");
        await loadBots();
        loadStatus();
      } catch (err) {
        setBanner("bot-save-error", err.message);
      } finally {
        btn.disabled = false;
      }
    });

    for (const id of ["pr-repo", "sc-repo", "arch-repo", "ci-repo", "gen-repo", "bot-repo", "sc-url"]) {
      const input = byId(id);
      if (input) {
        input.addEventListener("input", () => {
          input.dataset.dirty = "1";
        });
      }
    }

    byId("btn-bot-reset").addEventListener("click", () => {
      byId("form-bot-save").reset();
      delete byId("bot-repo").dataset.dirty;
      prefillDefaultRepos(true);
      setBanner("bot-save-error", "");
      byId("bot-save-success").hidden = true;
      setBanner("gen-preview-banner", "");
    });
  }

  function bindEnvironmentAndHistory() {
    byId("btn-reload-envs").addEventListener("click", () => loadEnvironments());

    byId("form-env-save").addEventListener("submit", async (event) => {
      event.preventDefault();
      setBanner("env-save-error", "");
      const name = byId("env-name").value.trim();
      const description = byId("env-description").value.trim();
      if (!ENTITY_NAME_RE.test(name)) {
        setBanner("env-save-error", "שם הסביבה חייב להיות באותיות אנגליות קטנות, ספרות, מקף או קו תחתון.");
        return;
      }
      if (!description) {
        setBanner("env-save-error", "יש להזין תיאור לסביבה.");
        return;
      }

      const secrets = {};
      const secretLines = byId("env-secrets").value.replace(/\r\n/g, "\n").split("\n");
      for (const rawLine of secretLines) {
        const line = rawLine.trim();
        if (!line) {
          continue;
        }
        const eqIdx = line.indexOf("=");
        if (eqIdx <= 0) {
          setBanner("env-save-error", `שורת סוד לא תקינה: "${line}". נדרש פורמט KEY=VALUE.`);
          return;
        }
        const key = line.slice(0, eqIdx).trim();
        const val = line.slice(eqIdx + 1).trim();
        if (!SECRET_KEY_RE.test(key) || !val) {
          setBanner("env-save-error", `מפתח סוד לא תקין: "${key}". השתמש באותיות גדולות, ספרות וקו תחתון.`);
          return;
        }
        secrets[key] = val;
      }

      const maxInst = Number.parseInt(byId("env-max-inst").value, 10);
      const body = {
        name,
        description,
        base_image: byId("env-base-image").value.trim() || "python:3.13-slim",
        packages: parseCsv(byId("env-packages").value),
        system_packages: parseCsv(byId("env-sys-packages").value),
        secrets,
        mcp_servers: [],
        model_tier_default: byId("env-model-tier").value || "fast",
        permissions: {
          allowed_roles: parseCsv(byId("env-roles").value) || ["engineer"],
          can_edit: parseCsv(byId("env-editors").value) || ["platform"],
          hitl_required_tools: parseCsv(byId("env-hitl-tools").value),
          allowed_workspace_paths: ["."],
        },
        cpu: byId("env-cpu").value.trim() || "1",
        memory: byId("env-memory").value.trim() || "1Gi",
        max_instances: Number.isInteger(maxInst) ? Math.min(100, Math.max(1, maxInst)) : 5,
      };
      if (body.permissions.allowed_roles.length === 0) {
        body.permissions.allowed_roles = ["engineer"];
      }
      if (body.permissions.can_edit.length === 0) {
        body.permissions.can_edit = ["platform"];
      }

      const btn = byId("btn-env-save");
      btn.disabled = true;
      try {
        await apiPost("/api/v1/environments", body);
        showToast(`הסביבה "${name}" נשמרה.`, "success");
        byId("form-env-save").reset();
        byId("create-env-details").open = false;
        await loadEnvironments();
        loadStatus();
      } catch (err) {
        setBanner("env-save-error", err.message);
      } finally {
        btn.disabled = false;
      }
    });

    byId("btn-reload-history").addEventListener("click", () => loadHistoryAndCosts());
    byId("form-cost-projection").addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await loadCostReport();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  // ---------- Bootstrap ----------

  async function init() {
    bindAuth();
    bindNavigationAndDialogs();
    bindRunForms();
    bindBuilderForms();
    bindEnvironmentAndHistory();

    try {
      const me = await apiGet("/auth/me");
      state.tokenConfigured = me && me.token_configured !== false;
      if (me && me.default_repo) {
        state.defaultRepo = me.default_repo;
      }
      if (me && me.authenticated) {
        csrfToken = typeof me.csrf_token === "string" ? me.csrf_token : "";
        state.authenticated = true;
        await hydrateApp();
      } else {
        state.authenticated = false;
        renderView();
      }
    } catch (err) {
      state.authenticated = false;
      renderView();
      setBanner("login-error", `לא ניתן להתחבר לשרת: ${err.message}`);
    }
  }

  init();
})();
