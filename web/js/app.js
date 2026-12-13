/**
 * 面试复盘助手 — 本地前端（SSE 进度 + 逐题/长篇/JD）
 */

(() => {
  const API = "/api/v1";

  const els = {
    sidebar: document.getElementById("sidebar"),
    sessionList: document.getElementById("session-list"),
    workspace: document.getElementById("workspace"),
    topbarTitle: document.getElementById("topbar-title"),
    topbarActions: document.getElementById("topbar-actions"),
    btnNew: document.getElementById("btn-new"),
    btnPrep: document.getElementById("btn-prep"),
    btnMemory: document.getElementById("btn-memory"),
    btnSettings: document.getElementById("btn-settings"),
    btnToggle: document.getElementById("btn-toggle-sidebar"),
    toastHost: document.getElementById("toast-host"),
  };

  const SETTINGS_STAGES = [
    { id: "resume", label: "简历摘要" },
    { id: "dialogue", label: "对话整理" },
    { id: "analysis", label: "逐题分析" },
  ];
  const SETTINGS_FIELDS = [
    { id: "base_url", label: "Base URL", kind: "text" },
    { id: "api_key", label: "API Key", kind: "secret" },
    { id: "model", label: "模型名", kind: "text" },
    { id: "temperature", label: "温度（可选）", kind: "text", optional: true },
    { id: "max_tokens", label: "max_tokens（可选）", kind: "text", optional: true },
  ];

  const state = {
    sessions: [],
    historyKind: "review",
    activeId: null,
    detail: null,
    tab: "per_qa", // per_qa | report | extras
    qaIndex: 0,
    generating: false,
    live: null, // { sessionId, qaItems, analyses, completedCount, totalCount, reviewMd, jd, resumeNotes, resumeFilename, hasResume, position, title, paused, done }
    jdMode: "text", // text | file
    selectedVersions: {}, // { qa_id: versionNumber } 刷新后默认最新
    revising: false,
    // 阶段读秒（需求4）
    stageBaseLabel: "",
    stageStartedAt: 0,
    stageTimerId: null,
    stageStep: null,
    prepComposer: null,
    crossDirectionKey: null,
    crossDraftCleanup: null,
    crossDraftFlush: null,
    crossTrainingError: null,
    crossTargetsError: null,
    memoryIndex: 0,
    memoryVersions: {},
    memoryStreaming: false,
    memorySessionId: "",
  };

  function groupAnalysesByQa(analyses) {
    const map = {};
    (analyses || []).forEach((a) => {
      const id = a.qa_id;
      if (!id) return;
      if (!map[id]) map[id] = [];
      map[id].push(a);
    });
    Object.keys(map).forEach((id) => {
      map[id].sort((x, y) => (Number(x.version) || 1) - (Number(y.version) || 1));
    });
    return map;
  }

  function uniqueCompletedCount(analyses) {
    return new Set((analyses || []).map((a) => a.qa_id).filter(Boolean)).size;
  }

  function pickAnalysisVersion(qaId, versions) {
    if (!versions || !versions.length) return null;
    const want = state.selectedVersions[qaId];
    if (want != null) {
      const found = versions.find((v) => (Number(v.version) || 1) === Number(want));
      if (found) return found;
    }
    return versions[versions.length - 1];
  }

  function canReviseQa(vm) {
    return vm.status === "completed" || vm.status === "paused" || !!vm.paused;
  }

  function stopStageTimer() {
    if (state.stageTimerId) {
      clearInterval(state.stageTimerId);
      state.stageTimerId = null;
    }
  }

  function paintWait(host, { label, hint = "", started, phase = "running", progress }) {
    if (!host) return;
    let view = host.querySelector(".wait-content");
    if (!view) {
      host.innerHTML = `<div class="wait-content">
        <span class="wait-pulse" aria-hidden="true"><i></i><i></i><i></i></span>
        <div class="wait-copy">
          <div class="wait-label" role="status"></div>
          <p class="wait-hint"></p>
          <progress class="wait-progress" aria-label="已处理进度" hidden></progress>
        </div>
        <span class="wait-elapsed" aria-hidden="true"></span>
      </div>`;
      view = host.firstElementChild;
    }
    view.dataset.phase = phase;
    const title = view.querySelector(".wait-label");
    if (title.textContent !== label) title.textContent = label;
    const detail = view.querySelector(".wait-hint");
    if (detail.textContent !== hint) detail.textContent = hint;
    const elapsed = view.querySelector(".wait-elapsed");
    elapsed.textContent = phase === "running" && started != null
      ? `已等待 ${Math.max(0, Math.floor((Date.now() - started) / 1000))} 秒` : "";
    const bar = view.querySelector("progress");
    bar.hidden = !progress?.total;
    if (progress?.total) {
      if (bar.max !== progress.total) bar.max = progress.total;
      if (bar.value !== progress.count) bar.value = progress.count;
    }
  }

  function startInlineWait(host, label) {
    const started = Date.now();
    const paint = () => { if (host?.isConnected) paintWait(host, { label, started }); };
    paint();
    const timer = setInterval(paint, 1000);
    return () => clearInterval(timer);
  }

  function paintStageLabel() {
    const lab = document.getElementById("progress-label");
    if (!lab || !state.stageBaseLabel) return;
    if (state.stageOwner !== lab && state.stageOwner !== state.live) return;
    if (lab.hasAttribute("data-analysis-wait")) {
      paintAnalysisWait(lab, getViewModel());
      return;
    }
    paintWait(lab, { label: state.stageBaseLabel, hint: state.stageHint, started: state.stageStartedAt });
  }

  /** 开始新阶段并重置读秒；阶段结束时请 stopStageTimer() */
  function startStageTimer(baseLabel, stepKey, hint = "") {
    state.stageBaseLabel = baseLabel || "";
    state.stageHint = hint;
    state.stageStartedAt = Date.now();
    state.stageOwner = stepKey === 3 || stepKey === 4
      ? state.live : document.getElementById("progress-label");
    if (stepKey !== undefined) state.stageStep = stepKey;
    stopStageTimer();
    paintStageLabel();
    state.stageTimerId = setInterval(paintStageLabel, 1000);
  }

  /** 同阶段内只改文案，不重置秒数 */
  function updateStageLabel(baseLabel) {
    state.stageBaseLabel = baseLabel || state.stageBaseLabel;
    if (!state.stageTimerId) {
      stopStageTimer();
      state.stageTimerId = setInterval(paintStageLabel, 1000);
    }
    paintStageLabel();
  }

  function toast(msg, type = "") {
    const el = document.createElement("div");
    el.className = `toast ${type}`.trim();
    el.textContent = msg;
    els.toastHost.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  async function api(path, options = {}) {
    const res = await activationFetch(`${API}${path}`, options);
    let data = null;
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) data = await res.json();
    else data = await res.text();
    if (!res.ok) {
      const detail = data && data.detail ? data.detail : String(data);
      const error = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
      error.status = res.status;
      throw error;
    }
    return data;
  }

  async function readEventStream(response, onChunk) {
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      throw new Error(typeof payload?.detail === "string" ? payload.detail : `请求失败（HTTP ${response.status}）`);
    }
    if (!response.body) throw new Error("无法读取生成进度，请重试。");
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const chunks = buffer.split(/\r?\n\r?\n/);
        buffer = chunks.pop() || "";
        chunks.forEach(onChunk);
      }
      buffer += decoder.decode();
      if (buffer.trim()) onChunk(buffer);
    } finally {
      reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderMarkdown(md) {
    const parse = typeof marked !== "undefined" ? marked.parse || marked : null;
    if (typeof parse !== "function") {
      // 不用 <pre>：会套上深色代码块样式，整页看起来像黑底
      return `<div class="raw-box">${escapeHtml(md || "")}</div>`;
    }
    if (typeof marked.setOptions === "function") {
      marked.setOptions({ breaks: true, gfm: true });
    }
    return parse(md || "_（空）_");
  }

  function copyBtnHtml() {
    return `<button type="button" class="btn-copy-section" title="复制本段正文">复制</button>`;
  }

  function isCopyablePlain(text) {
    const t = String(text || "")
      .replace(/\u00a0/g, " ")
      .trim();
    if (!t) return false;
    if (/^_?（空）_?$/.test(t)) return false;
    if (/^_?（无）_?$/.test(t)) return false;
    if (t === "无法生成" || t === "_无法生成_") return false;
    return true;
  }

  function copyViaExecCommand(text) {
    const ta = document.createElement("textarea");
    ta.value = String(text || "");
    ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0;";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    ta.remove();
    return ok;
  }

  async function writeClipboard(text) {
    const value = String(text || "");
    // 桌面窗口：WebView 的 clipboard API 常写不进系统剪贴板，优先走原生桥
    const api = window.pywebview && window.pywebview.api;
    if (api && typeof api.copy_text === "function") {
      try {
        const res = await api.copy_text(value);
        if (res && res.ok) return;
      } catch (_) {
        /* 继续回退 */
      }
    }
    // 浏览器 / 回退：同步 execCommand（需在点击手势内尽早调用）
    if (copyViaExecCommand(value)) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(value);
      return;
    }
    throw new Error("复制失败");
  }

  async function copyPlainWithButtonFeedback(text, btn) {
    const plain = String(text || "")
      .replace(/\u00a0/g, " ")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
    if (!isCopyablePlain(plain)) {
      toast("没有可复制的内容", "error");
      return;
    }
    try {
      await writeClipboard(plain);
    } catch (e) {
      toast(e.message || "复制失败", "error");
      return;
    }
    if (!btn) return;
    const prev = btn.textContent;
    btn.textContent = "已复制";
    btn.disabled = true;
    window.setTimeout(() => {
      btn.textContent = prev || "复制";
      btn.disabled = false;
    }, 1200);
  }

  function plainTextAfterHeadingRow(row) {
    if (!row) return "";
    const parts = [];
    let el = row.nextElementSibling;
    while (el) {
      if (
        el.matches(
          "h1,h2,h3,h4,.section-heading-row,.prep-label-row,hr,.prep-learn,.prep-versions,label"
        )
      ) {
        break;
      }
      if (el.classList?.contains("prep-label")) break;
      if (el.matches("button")) break;
      parts.push(el.innerText || "");
      el = el.nextElementSibling;
    }
    return parts.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  }

  function analysisSectionPlain(a, qa, key) {
    if (!a) return "";
    if (key === "assessment") return String(a.assessment_point || "").trim();
    if (key === "original") {
      return String(a.original_answer || qa?.answer || "").trim();
    }
    if (key === "issues") {
      const list = a.issues || [];
      if (!list.length) return "";
      return list.map((i) => `- ${i}`).join("\n").trim();
    }
    if (key === "answer") return String(a.improved_answer || "").trim();
    return "";
  }

  /** 给分析段 h3/h4 标题挂上「复制」；可选在末段再挂修订/追问按钮。 */
  function injectSectionCopyChrome(bodyHtml, { twoSeg = false, actionBtns = "" } = {}) {
    const specs = twoSeg
      ? [
          {
            re: /<(h[34])([^>]*)>\s*1\.\s*问题考察点\s*<\/\1>/i,
            key: "assessment",
            extra: "",
          },
          {
            re: /<(h[2-6])([^>]*)>\s*(?:2[.、．]\s*)?(?:合理回答|改进回答|建议回答)(?:\s*[（(]改进示例[）)])?\s*<\/\1>/i,
            key: "answer",
            extra: actionBtns || "",
          },
        ]
      : [
          {
            re: /<(h[34])([^>]*)>\s*1\.\s*问题考察点\s*<\/\1>/i,
            key: "assessment",
            extra: "",
          },
          {
            re: /<(h[34])([^>]*)>\s*2\.\s*原文回答\s*<\/\1>/i,
            key: "original",
            extra: "",
          },
          {
            re: /<(h[34])([^>]*)>\s*3\.\s*原回答不妥之处\s*<\/\1>/i,
            key: "issues",
            extra: "",
          },
          {
            re: /<(h[2-6])([^>]*)>\s*(?:4[.、．]\s*)?(?:合理回答|改进回答|建议回答)(?:\s*[（(]改进示例[）)])?\s*<\/\1>/i,
            key: "answer",
            extra: actionBtns || "",
          },
        ];
    let out = bodyHtml;
    for (const spec of specs) {
      out = out.replace(spec.re, (full) => {
        return `<div class="section-heading-row" data-copy-key="${spec.key}">${full}<button type="button" class="btn-copy-section" data-copy-section="${spec.key}" title="复制本段正文">复制</button>${spec.extra}</div>`;
      });
    }
    return out;
  }

  function renderThinkCard(label = "合理回答") {
    return `
        <button type="button" class="prep-think" aria-label="查看${label}">
          <span class="prep-think-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
              <path d="M9.5 18h5"></path>
              <path d="M10.5 21h3"></path>
              <path d="M12 3a6 6 0 0 0-3.6 10.7c.46.37.86.83 1.07 1.33.13.31.44.47.78.47h3.5c.34 0 .65-.16.78-.47.21-.5.61-.96 1.07-1.33A6 6 0 0 0 12 3z"></path>
            </svg>
          </span>
          <span class="prep-think-copy">
            <span class="prep-think-title">先自己想一想</span>
            <span class="prep-think-sub">组织好你的回答后，再点开对照参考</span>
          </span>
          <span class="prep-think-cta" aria-hidden="true">查看${label}</span>
        </button>`;
  }

  const reviewAnswerDrafts = new Map();
  let reviewAnswerSave = Promise.resolve();

  function wrapReviewAnswer(html, sessionId, qa, analysis) {
    if (!analysis?.success) return html;
    const root = document.createElement("div");
    root.innerHTML = html;
    const heading = root.querySelector('[data-copy-key="answer"]');
    if (!heading) return html;

    const key = JSON.stringify([qa.id, Number(analysis.version) || 1, analysis.created_at || ""]);
    const draft = reviewAnswerDrafts.get(sessionId)?.get(key);
    const saved = state.detail?.meta?.session_id === sessionId
      && state.detail.revealed_review_answers?.includes(key);
    const label = isTwoSegmentQa(qa) ? "建议回答" : "合理回答";
    const reveal = document.createElement("div");
    reveal.className = "review-answer";
    reveal.dataset.revealKey = key;
    reveal.innerHTML = `${renderThinkCard(label)}
      <div class="prep-answer">
        <div class="prep-label-row prep-answer-head">
          <div class="prep-label">${label}</div>
          <span class="prep-answer-actions">
            <button type="button" class="btn-ghost prep-hide" title="收起${label}" aria-label="收起${label}">收起</button>
          </span>
        </div>
        <div class="review-answer-body"></div>
      </div>`;
    const card = reveal.querySelector(".prep-think");
    const panel = reveal.querySelector(".prep-answer");
    const open = draft ?? Boolean(saved);
    card.hidden = open;
    panel.hidden = !open;
    const copy = heading.querySelector(".btn-copy-section");
    if (copy) reveal.querySelector(".prep-answer-actions").prepend(copy);
    const answerBody = reveal.querySelector(".review-answer-body");
    while (heading.nextSibling) answerBody.append(heading.nextSibling);
    heading.querySelector("h2,h3,h4,h5,h6")?.remove();
    heading.after(reveal);
    if (!heading.children.length) heading.remove();
    return root.innerHTML;
  }

  function bindReviewAnswer(root, sessionId) {
    const reveal = root?.querySelector(".review-answer");
    if (!reveal) return;
    const card = reveal.querySelector(".prep-think");
    const panel = reveal.querySelector(".prep-answer");
    const hide = reveal.querySelector(".prep-hide");
    function toggle(revealed) {
      card.hidden = revealed;
      panel.hidden = !revealed;
      (revealed ? hide : card).focus({ preventScroll: true });
      const key = reveal.dataset.revealKey;
      const draft = reviewAnswerDrafts.get(sessionId) || new Map();
      draft.set(key, revealed);
      reviewAnswerDrafts.set(sessionId, draft);
      reviewAnswerSave = reviewAnswerSave.then(() =>
        api(`/sessions/${encodeURIComponent(sessionId)}/review-answer-reveal`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key, revealed }),
        })
      ).catch(() => toast("回答展开状态保存失败", "error"));
    }
    card.addEventListener("click", () => toggle(true));
    hide.addEventListener("click", () => toggle(false));
  }

  /** 长篇报告：不区分两段/四段，凡匹配段标题都挂复制。 */
  function injectReportSectionCopyChrome(bodyHtml) {
    const re =
      /<(h[34])([^>]*)>\s*([1-4])\.\s*(问题考察点|原文回答|原回答不妥之处|合理回答（改进示例）|建议回答)\s*<\/\1>/gi;
    return bodyHtml.replace(re, (full) => {
      return `<div class="section-heading-row">${full}${copyBtnHtml()}</div>`;
    });
  }

  function bindSectionCopyButtons(root, getTextByKey) {
    if (!root) return;
    root.querySelectorAll(".btn-copy-section").forEach((btn) => {
      const key = btn.dataset.copySection;
      const row = btn.closest(".section-heading-row, .prep-label-row");
      let plain = "";
      if (key && typeof getTextByKey === "function") {
        plain = getTextByKey(key) || "";
      } else {
        plain = plainTextAfterHeadingRow(row);
      }
      if (!isCopyablePlain(plain)) {
        btn.remove();
        return;
      }
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        let fresh = "";
        if (key && typeof getTextByKey === "function") {
          fresh = getTextByKey(key);
        } else if (btn.closest(".prep-point-summary")) {
          // 考察点折叠块内的复制按钮：取同 block 的正文
          const block = btn.closest(".prep-point");
          const bodyEl = block ? block.querySelector(".prep-point-body") : null;
          fresh = bodyEl ? (bodyEl.innerText || "").trim() : "";
        } else {
          fresh = plainTextAfterHeadingRow(btn.closest(".section-heading-row, .prep-label-row"));
        }
        copyPlainWithButtonFeedback(fresh, btn);
      });
    });
  }

  /** 解析长篇报告中的 h2 章节，为每个章节加 id，返回带 id 的 html 与目录项列表。 */
  function buildReportToc(html) {
    const div = document.createElement("div");
    div.innerHTML = html;
    const items = [];
    div.querySelectorAll("h2").forEach((h, i) => {
      const id = `report-sec-${i}`;
      h.id = id;
      const text = (h.textContent || "").replace(/\s+/g, " ").trim();
      if (text) items.push({ id, text });
    });
    return { html: div.innerHTML, items };
  }

  function renderReportTocHtml(items) {
    if (!items || !items.length) return "";
    return `
      <nav class="report-toc" aria-label="报告章节目录">
        <div class="report-toc-head">章节</div>
        <div class="report-toc-list">
          ${items
            .map((it, i) => {
              const raw = (it.text || "").trim();
              let idText = "总览";
              let rest = raw;
              const qm = raw.match(/^(Q\d+)\s*[｜|]\s*(.*)$/);
              const fm = raw.match(/^(.+?)\s*[｜|]\s*自由(追问|设问)\s*[｜|]\s*(.*)$/);
              if (qm) {
                idText = qm[1];
                rest = qm[2];
              } else if (fm) {
                idText = fm[2] === "设问" ? "设问" : "追问";
                rest = fm[3];
              } else if (raw.startsWith("汇总")) {
                idText = "总览";
                rest = raw;
              }
              const active = i === 0 ? "active" : "";
              return `<button type="button" class="report-toc-item ${active}" data-target="${escapeHtml(
                it.id
              )}">
                <span class="report-toc-id">${escapeHtml(idText)}</span>
                <span class="report-toc-topic">${escapeHtml(rest || raw)}</span>
              </button>`;
            })
            .join("")}
        </div>
      </nav>`;
  }

  function bindReportToc() {
    const container = document.getElementById("report-scroll");
    const tocEls = document.querySelectorAll(".report-toc-item");
    if (!container || !tocEls.length) return;

    const ids = [];
    tocEls.forEach((el) => {
      const id = el.dataset.target;
      if (id && document.getElementById(id)) ids.push(id);
    });

    tocEls.forEach((el) => {
      el.addEventListener("click", () => {
        const target = document.getElementById(el.dataset.target);
        if (!target) return;
        target.scrollIntoView({ behavior: "smooth", block: "start" });
        tocEls.forEach((x) => x.classList.toggle("active", x === el));
      });
    });

    const onScroll = () => {
      const top = container.getBoundingClientRect().top + 28;
      let current = ids[0] || "";
      for (let i = ids.length - 1; i >= 0; i--) {
        const h = document.getElementById(ids[i]);
        if (h && h.getBoundingClientRect().top <= top) {
          current = ids[i];
          break;
        }
      }
      tocEls.forEach((el) =>
        el.classList.toggle("active", el.dataset.target === current)
      );
    };
    container.addEventListener("scroll", onScroll, { passive: true });
    requestAnimationFrame(onScroll);
  }

  function formatTime(iso) {
    if (!iso) return "";
    return iso.replace("T", " ").slice(0, 16);
  }

  function statusLabel(s) {
    return (
      {
        pending: "待处理",
        running: "生成中",
        completed: "已完成",
        failed: "失败",
        awaiting_transcript: "待确认转写",
        awaiting_questions: "待确认问题",
        awaiting_qa: "待确认问答",
        analyzing: "逐题分析中",
        paused: "已暂停",
      }[s] || s
    );
  }

  function closeSidebarOnMobile() {
    els.sidebar.classList.remove("open");
  }

  function isFreeAskQa(qa) {
    return (qa?.origin || "interview") === "free_ask";
  }

  function isFreeFollowupQa(qa) {
    return (qa?.origin || "interview") === "free_followup";
  }

  function isTwoSegmentQa(qa) {
    return isFreeAskQa(qa) || isFreeFollowupQa(qa);
  }

  function analysisToMarkdown(a, qa) {
    if (!a) return "_尚未生成_";
    if (isTwoSegmentQa(qa)) {
      if (!a.improved_answer && a.raw_markdown) return a.raw_markdown;
      return [
        "### 1. 问题考察点",
        "",
        a.assessment_point || "_（空）_",
        "",
        "### 2. 建议回答",
        "",
        a.improved_answer || "_（空）_",
      ].join("\n");
    }
    if (a.assessment_point || a.improved_answer || (a.issues && a.issues.length)) {
      const issues = (a.issues || []).map((i) => `- ${i}`).join("\n") || "_（无）_";
      return [
        "### 1. 问题考察点",
        "",
        a.assessment_point || "_（空）_",
        "",
        "### 2. 原文回答",
        "",
        a.original_answer || qa?.answer || "_（空）_",
        "",
        "### 3. 原回答不妥之处",
        "",
        issues,
        "",
        "### 4. 合理回答（改进示例）",
        "",
        a.improved_answer || "_（空）_",
      ].join("\n");
    }
    return a.raw_markdown || qa?.answer || "_（空）_";
  }

  // ---------- sessions list ----------

  const HISTORY_LABELS = { review: "复盘", cross: "跨场复盘", prep: "面试准备", memory: "凭记忆复盘" };

  const INTERVIEW_RESULT_LABELS = {
    passed: "通过",
    failed: "未通过",
    pending: "待定",
    undisclosed: "不透露",
  };

  const TRAINING_STATUS_LABELS = {
    not_started: "待选重点",
    focus_selected: "已选重点",
    practicing: "重答中",
    awaiting_validation: "待验证",
    validating: "验证中",
    improved: "已改善",
    partially_improved: "部分改善",
    needs_practice: "仍需练习",
    insufficient_evidence: "证据不足",
    ended: "已结束",
  };

  function interviewResultLabel(value) {
    return value ? INTERVIEW_RESULT_LABELS[value] || value : "未补充";
  }

  function crossTrainingStatusLabel(status) {
    return TRAINING_STATUS_LABELS[status] || "待选重点";
  }

  const TRAINING_STAGES = [
    { key: "focus", label: "选重点" },
    { key: "practice", label: "重答" },
    { key: "wait", label: "等下一场" },
    { key: "validate", label: "验证" },
  ];

  function trainingStageIndex(status) {
    if (["focus_selected", "practicing"].includes(status)) return 1;
    if (status === "awaiting_validation") return 2;
    if (["validating", "improved", "partially_improved", "needs_practice", "insufficient_evidence"].includes(status)) {
      return 3;
    }
    return 0;
  }

  function trainingNextStepLabel(status) {
    return {
      not_started: "下一步：从候选中选择训练重点。",
      focus_selected: "下一步：在当前重点里选择一道原题开始重答。",
      practicing: "下一步：完成并保存本次重答。",
      awaiting_validation: "下一步：等待下一场同方向复盘，完成后手动发起验证。",
      validating: "下一步：等待验证完成，期间无需重复提交。",
      insufficient_evidence: "验证证据不足；可继续补充重答，或重新选择符合条件的验证场次。",
    }[status] || "下一步：从候选中选择训练重点。";
  }

  function trainingProgressMarkup(status) {
    const current = trainingStageIndex(status);
    return `<nav class="training-stepper" aria-label="训练进度">
      <ol>${TRAINING_STAGES.map((stage, index) => {
        const state = index < current ? "is-complete" : index === current ? "is-current" : "is-upcoming";
        return `<li class="training-step ${state}" ${index === current ? 'aria-current="step"' : ""}>
          <span class="training-step-index" aria-hidden="true">${index < current ? "✓" : index + 1}</span>
          <span>${stage.label}</span>
        </li>`;
      }).join("")}</ol>
      <p class="training-next-step" role="status" aria-live="polite">${escapeHtml(trainingNextStepLabel(status))}</p>
    </nav>`;
  }

  function crossScopeSummaryMarkup(result, groups, cycle) {
    const status = trainingStatusFromClientState(result.training_state);
    const generated = formatTime(result.created_at || result.meta?.created_at).slice(0, 10);
    const canTrain = groups.some((group) => group.repeated.length);
    const showStatus = canTrain || status !== "not_started";
    return `<section class="cross-scope-summary" aria-labelledby="cross-scope-title">
      <header class="cross-scope-head">
        <div>
          <p class="training-meta">${result.sources?.length || 0} 场面试 · ${groups.length} 个方向 · ${escapeHtml(generated)}</p>
          <h2 id="cross-scope-title">核心发现</h2>
        </div>
        ${cycle ? `<button type="button" class="btn-primary" data-cross-jump="${cycle.selected_evidence_id ? '[data-training-anchor=workbench]' : '.training-selected .training-evidence-section'}">继续训练 · ${escapeHtml(crossTrainingStatusLabel(status))}</button>`
          : showStatus ? `<span class="training-status training-status-${escapeHtml(status)}">${escapeHtml(crossTrainingStatusLabel(status))}</span>` : ""}
      </header>
      ${groups.map(({ direction, topics, repeated, projects, failed }, index) => {
        const top = topics[0];
        const current = cycle?.direction_key === direction.direction_key && cycle?.focus_snapshot;
        const gap = current || repeated[0];
        const preparation = gap?.practice || projects.find((row) => row.takeaway)?.takeaway ||
          (top && !failed ? `回看「${top.topic}」的原题，挑一道练习首答。` : "");
        return `<section class="cross-findings">
          <strong>${escapeHtml(direction.position)} · ${direction.session_count} 场</strong>
          ${top ? `<p>${escapeHtml(top.topic)}在 ${Number(top.coverage)} 场共问了 ${Number(top.count)} 次${top.concentration ? `，${escapeHtml(top.concentration)}` : ""}。</p>` : ""}
          ${gap ? `<p><b>${current ? "当前重点 · " : ""}${Number(gap.coverage)} 场出现</b> ${escapeHtml(gap.gap_summary)}</p>` :
            `<p>${failed ? "训练诊断未完成。" : direction.session_count < 2 ? "仅有单场观察，暂时无法判断重复短板。" : "现有原话不足以确认重复短板。"}</p>`}
          ${preparation ? `<p><b>下场准备</b> ${escapeHtml(preparation)}</p>` : ""}
          ${gap ? `<button type="button" class="insight-link" data-cross-jump="#cross-gaps-${index}">查看 ${repeated.length} 项短板与练法</button>` : ""}
        </section>`;
      }).join("")}
      ${!Array.isArray(result.projects) && !Array.isArray(result.strengths)
        ? '<p class="training-meta">这份历史报告未包含项目与正向原话分析。返回选择场次后重新生成可获取新版分析。</p>' : ""}
    </section>`;
  }

  async function loadSessions() {
    const data = await api("/sessions?include_all=true");
    state.sessions = data.sessions || [];
    renderSessionList();
  }

  function renderSessionList() {
    const list = els.sessionList;
    const label = HISTORY_LABELS[state.historyKind];
    document.getElementById("history-picker-label").textContent = label;
    document.getElementById("history-picker-trigger").setAttribute("aria-label", `历史分类：${label}`);
    document.querySelectorAll("[data-history-kind]").forEach((button) => {
      button.setAttribute("aria-checked", String(button.dataset.historyKind === state.historyKind));
    });
    const entries = state.sessions.filter((item) => (item.kind || "review") === state.historyKind)
      .sort((a, b) => b.created_at.localeCompare(a.created_at));
    if (!entries.length) {
      list.innerHTML = `<div class="session-empty">还没有${label}记录。</div>`;
      return;
    }
    list.innerHTML = entries
      .map((s) => {
        const active = s.session_id === state.activeId ? "active" : "";
        const sid = escapeHtml(s.session_id);
        const title = escapeHtml(s.title || s.session_id);
        const isCross = s.kind === "cross";
        const stText = s.kind === "prep"
          ? prepStatusLabel(s)
          : s.kind === "memory"
            ? memoryStatusLabel(s)
            : s.kind === "cross"
            ? crossTrainingStatusLabel(s.training_status)
            : statusLabel(s.status);
        const memoryMark = s.kind === "memory" ? `<span class="memory-badge">凭记忆</span>` : "";
        return `
          <div class="session-item ${active}" data-id="${sid}" role="listitem">
            <button type="button" class="session-item-main" data-id="${sid}" title="${title}">
              <div class="t">${memoryMark}${title}</div>
              <div class="m">
                <span>${escapeHtml(stText)}</span>
                ${isCross ? "" : `<span>${s.qa_count || 0} 题</span>`}
                <span>${escapeHtml(formatTime(s.created_at))}</span>
              </div>
            </button>
            <div class="session-item-actions">
              <button type="button" class="session-act session-act-rename" data-id="${sid}" title="重命名" aria-label="重命名">
                <span class="session-act-r" aria-hidden="true">R</span>
              </button>
              <button type="button" class="session-act session-act-delete" data-id="${sid}" title="删除" aria-label="删除">
                <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M3 6h18"/>
                  <path d="M8 6V4h8v2"/>
                  <path d="M19 6l-1 14H6L5 6"/>
                  <path d="M10 11v6"/>
                  <path d="M14 11v6"/>
                </svg>
              </button>
            </div>
          </div>`;
      })
      .join("");
    list.querySelectorAll(".session-item-main").forEach((btn) => {
      btn.addEventListener("click", () => openSession(btn.dataset.id));
    });
    list.querySelectorAll(".session-act-rename").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const id = btn.dataset.id;
        const meta = state.sessions.find((x) => x.session_id === id);
        renameSession(id, meta?.title || "");
      });
    });
    list.querySelectorAll(".session-act-delete").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        deleteSession(btn.dataset.id);
      });
    });
  }

  function bindHistoryPicker() {
    const picker = document.getElementById("history-picker");
    const trigger = document.getElementById("history-picker-trigger");
    const menu = document.getElementById("history-picker-menu");
    const options = [...menu.querySelectorAll("[data-history-kind]")];

    function close(restoreFocus = false) {
      menu.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      if (restoreFocus) trigger.focus();
    }

    function open(option) {
      menu.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      option.focus();
    }

    trigger.onclick = () => {
      if (menu.hidden) open(options.find((option) => option.dataset.historyKind === state.historyKind));
      else close(true);
    };
    trigger.onkeydown = (event) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      event.preventDefault();
      open(options.at(event.key === "ArrowUp" ? -1 : 0));
    };
    options.forEach((option) => {
      option.onclick = () => {
        if (state.historyKind !== option.dataset.historyKind) {
          state.historyKind = option.dataset.historyKind;
          els.sessionList.scrollTop = 0;
          renderSessionList();
        }
        close(true);
      };
    });
    picker.onkeydown = (event) => {
      if (event.key === "Escape" && !menu.hidden) {
        event.preventDefault();
        event.stopPropagation();
        close(true);
        return;
      }
      const index = options.indexOf(document.activeElement);
      if (index < 0) return;
      const targets = {
        ArrowDown: (index + 1) % options.length,
        ArrowUp: (index + options.length - 1) % options.length,
        Home: 0,
        End: options.length - 1,
      };
      if (!Object.hasOwn(targets, event.key)) return;
      event.preventDefault();
      options[targets[event.key]].focus();
    };
    picker.addEventListener("focusout", (event) => {
      if (!picker.contains(event.relatedTarget)) close();
    });
    document.addEventListener("pointerdown", (event) => {
      if (!picker.contains(event.target) && !menu.hidden) close();
    });
  }

  function stopWatchProgress() {
    if (state.watchTimer) {
      clearInterval(state.watchTimer);
      state.watchTimer = null;
    }
    state.watchSessionId = null;
    state.watchFingerprint = null;
  }

  function sessionWatchFingerprint(detail) {
    const m = detail?.meta || {};
    const n = (detail?.analyses || []).length;
    return `${m.status}|${m.workflow_step}|${n}|${m.updated_at || ""}`;
  }

  function memoryStatusLabel(s) {
    if (s.status === "analyzing" || s.status === "running") return "分析中";
    if (s.status === "paused") return "已暂停";
    if (s.status === "failed") return "失败";
    if (s.status === "completed") return "可回看";
    return "记录中";
  }

  function prepStatusLabel(s) {
    if (s.status === "analyzing" || s.status === "running") return "生成中";
    if (s.status === "failed") return "失败";
    if ((s.qa_count || 0) > 0) return "准备记录";
    return "待出题";
  }

  function paintSessionDetail(id, detail) {
    state.detail = detail;
    if ((detail.meta?.kind || "review") === "prep") {
      renderPrepWorkspace(detail);
      return;
    }
    if ((detail.meta?.kind || "review") === "memory") {
      renderMemoryWorkspace(detail);
      return;
    }
    const step = detail.meta?.workflow_step || "";
    const st = detail.meta?.status || "";
    if (step.startsWith("audio_")) {
      renderAudioProgress(id);
    } else if (
      st === "awaiting_transcript" ||
      (step === "transcript" && detail.cleaned_transcript)
    ) {
      renderWizardStep("transcript", {
        session_id: id,
        cleaned_transcript: detail.cleaned_transcript,
        audio_speaker_notice: detail.meta.audio_speaker_notice,
        message: "请核对转写文稿，可编辑后点击下一步",
      });
    } else if (
      st === "awaiting_questions" ||
      (step === "questions" && detail.clarified_questions)
    ) {
      renderWizardStep("questions", {
        session_id: id,
        clarified_questions: detail.clarified_questions,
        message: "请核对澄清后的问题列表，可编辑后点击下一步",
      });
    } else if (st === "awaiting_qa" || (step === "qa" && detail.interview_qa_md)) {
      renderWizardStep("qa", {
        session_id: id,
        interview_qa_md: detail.interview_qa_md,
        message: "请核对问答对，可编辑后开始逐题分析",
      });
    } else {
      renderResultView();
    }
  }

  function startWatchProgress(sessionId) {
    /** 外部脚本驱动流程时：打开会话后轮询，刷新向导/分析进度。 */
    if (!sessionId) return;
    if (state.watchSessionId === sessionId && state.watchTimer) return;
    stopWatchProgress();
    state.watchSessionId = sessionId;
    state.watchTimer = setInterval(async () => {
      if (state.activeId !== sessionId) {
        stopWatchProgress();
        return;
      }
      if (state.live && !state.live.done) return;
      try {
        const detail = await api(`/sessions/${encodeURIComponent(sessionId)}`);
        const fp = sessionWatchFingerprint(detail);
        const st = detail.meta?.status || "";
        await loadSessions();
        if (fp !== state.watchFingerprint) {
          state.watchFingerprint = fp;
          state.live = null;
          paintSessionDetail(sessionId, detail);
        }
        const inFlight =
          st === "awaiting_transcript" ||
          st === "awaiting_questions" ||
          st === "awaiting_qa" ||
          st === "analyzing" ||
          st === "running" ||
          st === "paused";
        if (!inFlight) stopWatchProgress();
      } catch (e) {
        console.warn("watch progress failed", e);
      }
    }, 2000);
  }

  async function openSession(id) {
    try {
      if (!(await flushCrossDraft())) return;
      stopWatchProgress();
      stopCrossDraftAutosave();
      const meta = state.sessions.find((entry) => entry.session_id === id);
      if (meta) state.historyKind = meta.kind || "review";
      state.activeId = id;
      state.live = null;
      state.detail = null;
      state.tab = "per_qa";
      state.qaIndex = 0;
      state.selectedVersions = {};
      renderSessionList();
      els.workspace.innerHTML = `<div class="panel empty-state">加载中…</div>`;
      const loading = els.workspace.firstElementChild;
      if (meta?.kind === "cross") {
        const { result } = await api(`/cross-review/${encodeURIComponent(id)}`);
        if (loading.isConnected) openCrossInsightResult(result);
        return;
      }
      const detail = await api(`/sessions/${encodeURIComponent(id)}`);
      if (!loading.isConnected || state.activeId !== id) return;
      if (!meta) state.historyKind = detail.meta?.kind || "review";
      renderSessionList();
      state.watchFingerprint = sessionWatchFingerprint(detail);
      paintSessionDetail(id, detail);
      const st = detail.meta?.status || "";
      const inFlight =
        st === "awaiting_transcript" ||
        st === "awaiting_questions" ||
        st === "awaiting_qa" ||
        st === "analyzing" ||
        st === "running" ||
        st === "paused";
      const kind = detail.meta?.kind || "review";
      const isPrep = kind === "prep";
      const isMemory = kind === "memory";
      if (inFlight && !isPrep && !isMemory && !detail.meta?.workflow_step?.startsWith("audio_")) startWatchProgress(id);
      else stopWatchProgress();
      closeSidebarOnMobile();
    } catch (e) {
      toast(e.message || "加载失败", "error");
    }
  }

  // ---------- result view ----------

  function getViewModel() {
    if (state.live) {
      const paused = !!state.live.paused;
      return {
        sessionId: state.live.sessionId,
        title: state.live.title,
        position: state.live.position,
        status: state.live.done ? "completed" : paused ? "paused" : "analyzing",
        company: state.live.company || "",
        interviewRound: state.live.interviewRound || "",
        interviewDate: state.live.interviewDate || "",
        interviewResult: state.live.interviewResult || "",
        qaItems: state.live.qaItems,
        analyses: state.live.analyses,
        completedCount: state.live.completedCount,
        totalCount: state.live.totalCount,
        reviewMd: state.live.reviewMd,
        jd: state.live.jd,
        resumeNotes: state.live.resumeNotes || "",
        resumeFilename: state.live.resumeFilename || "",
        hasResume: !!state.live.hasResume,
        resumeExt: fileExt(state.live.resumeFilename || ""),
        warnings: state.live.warnings || [],
        analysisError: state.live.error,
        freeAskBank: state.live.freeAskBank || [],
        analyzing: !state.live.done,
        paused,
      };
    }
    const d = state.detail;
    if (!d) return null;
    const m = d.meta || {};
    const analyzing =
      m.status === "running" || m.status === "analyzing" || m.status === "paused";
    const analyses = d.analyses || [];
    const resumeFilename = m.resume_filename || "";
    return {
      sessionId: m.session_id,
      title: m.title,
      position: m.position || "待确认",
      status: m.status,
      company: m.company || "",
      interviewRound: m.interview_round || "",
      interviewDate: m.interview_date || "",
      interviewResult: m.interview_result || "",
      qaItems: d.qa_items || [],
      analyses,
      completedCount: uniqueCompletedCount(analyses),
      totalCount: (d.qa_items || []).length,
      reviewMd: d.interview_review_md || "",
      jd: d.job_description || "",
      resumeNotes: d.resume_notes || "",
      resumeFilename,
      hasResume: !!m.has_resume,
      resumeExt: fileExt(resumeFilename),
      warnings: m.warnings || [],
      freeAskBank: d.free_ask_bank || [],
      analyzing,
      paused: m.status === "paused",
    };
  }

  const REPORT_SECTIONS = [
    ["assessment", "考察点"],
    ["original", "原回答"],
    ["issues", "原回答不妥之处"],
    ["answer", "合理回答"],
  ];

  const reportSectionDrafts = new Map();
  let reportSectionSave = Promise.resolve();

  function reportSections(sessionId) {
    const saved = state.detail?.meta?.session_id === sessionId ? state.detail.report_sections : null;
    return new Set(reportSectionDrafts.get(sessionId) ?? saved ?? REPORT_SECTIONS.map(([key]) => key));
  }

  function selectReportMarkdown(markdown, selected) {
    const allSelected = REPORT_SECTIONS.every(([key]) => selected.has(key));
    const names = new Map([
      ["问题考察点", "assessment"], ["考察点", "assessment"],
      ["原文回答", "original"], ["原回答", "original"],
      ["原回答不妥之处", "issues"],
      ["合理回答", "answer"], ["合理回答（改进示例）", "answer"], ["建议回答", "answer"],
    ]);
    let include = true;
    let inQuestion = false;
    let feedback = false;
    let inQuestionText = false;
    let fence = "";
    return markdown.split(/\r?\n/).filter((line) => {
      const marker = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
      if (fence) {
        if (marker && marker[1][0] === fence[0] && marker[1].length >= fence.length && !marker[2].trim()) fence = "";
        return include;
      }
      if (marker) {
        fence = marker[1];
        return include;
      }
      if (/^##\s+.*[｜|]\s*(?:自由设问|自由追问|话题)/.test(line)) {
        inQuestion = true;
        include = allSelected;
        feedback = false;
        inQuestionText = false;
        return true;
      }
      if (!inQuestion) return true;
      if (/^\*\*问[：:]\*\*/.test(line)) {
        inQuestionText = true;
        return true;
      }
      if (inQuestionText) {
        if (line.trim()) return true;
        inQuestionText = false;
        return true;
      }
      if (/^###\s+版本\s+/.test(line)) {
        include = allSelected;
        feedback = false;
        return true;
      }
      const heading = line.match(/^#{3,4}\s+(?:[1-4][.、．]\s*)?(.+?)\s*#*\s*$/);
      const section = heading && names.get(heading[1]);
      if (section) {
        feedback = false;
        include = selected.has(section);
        return include;
      }
      if (/^（用户要求：/.test(line)) feedback = true;
      if (feedback) return false;
      if (/^>\s*切分标记：/.test(line)) return false;
      return include;
    }).join("\n");
  }

  function insightQuestionLink(sessionId, part) {
    const mark = part?.unanswered ? ` <span class="memory-unanswered">没答上来</span>` : "";
    return `<button type="button" class="insight-link" data-insight-session="${escapeHtml(sessionId)}"
      data-insight-qa="${escapeHtml(part.qa_id)}" ${part.quote ? `data-insight-quote="${escapeHtml(part.quote)}"` : ""}>${escapeHtml(part.question)}</button>${mark}`;
  }

  function bindInsightLinks(root) {
    root.querySelectorAll("[data-insight-qa]").forEach((button) => {
      button.onclick = async () => {
        const { insightSession, insightQa } = button.dataset;
        await openSession(insightSession);
        if ((state.detail?.meta?.kind || "") === "memory") {
          focusMemoryCard(insightQa);
          return;
        }
        const vm = getViewModel();
        if (state.activeId !== insightSession || vm?.sessionId !== insightSession) return;
        const byQa = groupAnalysesByQa(vm.analyses);
        const index = vm.qaItems.filter((item) => byQa[item.id]?.length)
          .findIndex((item) => item.id === insightQa);
        if (index < 0) {
          const item = vm.qaItems.find((qa) => qa.id === insightQa);
          showWizardAlert(item ? item.answer || "这道题没有原回答。" : "这道题已不可用。", item?.question || "原题");
          return;
        }
        state.qaIndex = index;
        state.tab = "per_qa";
        renderResultView();
      };
    });
  }

  function mountTopicGuidance(root, sessionId, groups) {
    if (!groups.length) {
      root.innerHTML = "<p>本场没有可统计的真实面试题。</p>";
      return;
    }
    const byTopic = new Map();
    groups.forEach((group) => {
      if (!byTopic.has(group.topic)) byTopic.set(group.topic, []);
      byTopic.get(group.topic).push(group);
    });
    const topics = [...byTopic].sort((a, b) => b[1].length - a[1].length);
    const questions = [];
    root.innerHTML = `
      <p class="insight-muted">共 ${groups.length} 个实质问题，追问已按考察意图归并。</p>
      <div class="topic-guidance-grid">
        <div class="topic-guidance-list" aria-label="提问分类">
          <h3 class="topic-navigation-title">提问分类</h3>
          ${topics.map(([topic, items], topicIndex) => `
            <details class="insight-card" ${topicIndex === 0 ? "open" : ""}>
              <summary data-topic-index="${topicIndex}">${escapeHtml(topic)} <span class="chip">${items.length} 次</span></summary>
              <ol>${items.map((group) => `<li>${group.parts.map((part, index) => {
                const partIndex = questions.push({ topic, part }) - 1;
                return `${index ? '<span class="insight-muted">同组提问 </span>' : ""}
                  <button type="button" class="insight-link" data-topic-question="${partIndex}">
                    ${escapeHtml(part.question)}
                  </button>${part.unanswered ? ' <span class="memory-unanswered">没答上来</span>' : ""}`;
              }).join("<br>")}</li>`).join("")}</ol>
            </details>`).join("")}
        </div>
        <section class="topic-guidance-detail" aria-labelledby="topic-guidance-title">
          <header class="topic-guidance-header">
            <p class="topic-guidance-scope insight-muted"></p>
            <h3 id="topic-guidance-title" tabindex="-1"></h3>
          </header>
          <div class="topic-guidance-body"></div>
          <footer hidden></footer>
        </section>
      </div>`;

    const summaries = [...root.querySelectorAll("[data-topic-index]")];
    const questionButtons = [...root.querySelectorAll("[data-topic-question]")];
    const panel = root.querySelector(".topic-guidance-detail");
    const body = panel.querySelector(".topic-guidance-body");
    const navigation = panel.querySelector("footer");
    const title = panel.querySelector("h3");
    const requests = new Map();
    let selection = 0;

    async function showGuidance(topic, part = null, button = null, reveal = false) {
      const requestId = ++selection;
      title.textContent = part ? part.question : `${topic}类 · 回答策略`;
      panel.querySelector(".topic-guidance-scope").textContent = part ? `${topic} · 单题拆解` : "通用策略";
      summaries.forEach((summary) => {
        if (!part && topics[Number(summary.dataset.topicIndex)][0] === topic) summary.setAttribute("aria-current", "true");
        else summary.removeAttribute("aria-current");
      });
      questionButtons.forEach((questionButton) => {
        if (questionButton === button) questionButton.setAttribute("aria-current", "true");
        else questionButton.removeAttribute("aria-current");
      });
      body.innerHTML = `<p role="status" class="insight-muted">正在生成${part ? "单题拆解" : "通用策略"}…</p>`;
      navigation.hidden = !part;
      navigation.innerHTML = part
        ? insightQuestionLink(sessionId, { ...part, question: "查看逐题分析", unanswered: false })
        : "";
      bindInsightLinks(navigation);
      if (reveal && !window.matchMedia("(min-width: 1050px) and (min-height: 550px)").matches) {
        title.focus({ preventScroll: true });
        panel.scrollIntoView({ block: "start" });
      }
      const target = part ? { topic, qa_id: part.qa_id, question: part.question } : { topic };
      const key = JSON.stringify(target);
      if (!requests.has(key)) {
        requests.set(key, api(`/sessions/${encodeURIComponent(sessionId)}/topic-guidance`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: key,
        }).catch((error) => {
          requests.delete(key);
          throw error;
        }));
      }
      try {
        const guidance = await requests.get(key);
        if (!root.isConnected || requestId !== selection) return;
        const section = (heading, items, tag, kind) => `
          <section class="topic-strategy topic-strategy-${kind}"><h4>${heading}</h4>
            <${tag}>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</${tag}></section>`;
        body.innerHTML = section("核心考察点", guidance.assessment, "ul", "assessment")
          + section("回答框架", guidance.framework, "ol", "framework")
          + section("避坑指南", guidance.pitfalls, "ul", "pitfalls");
      } catch (error) {
        if (!root.isConnected || requestId !== selection) return;
        body.innerHTML = `<p role="status">${escapeHtml(error.message)}</p>
          <button type="button" class="btn-secondary topic-guidance-retry">重试</button>`;
        body.querySelector(".topic-guidance-retry").onclick = () => showGuidance(topic, part, button);
      }
    }

    summaries.forEach((summary, index) => {
      summary.onclick = (event) => {
        event.preventDefault();
        const details = summary.parentElement;
        const open = !details.open || !summary.hasAttribute("aria-current");
        summaries.forEach((item) => { item.parentElement.open = item === summary && open; });
        showGuidance(topics[index][0]);
      };
    });
    questionButtons.forEach((button) => {
      button.onclick = () => {
        const { topic, part } = questions[Number(button.dataset.topicQuestion)];
        showGuidance(topic, part, button, true);
      };
    });
    showGuidance(topics[0][0]);
  }

  function mountSingleInsight(sessionId) {
    const root = document.getElementById("single-insight");
    const endpoint = `/sessions/${encodeURIComponent(sessionId)}/topic-summary`;
    let started = Date.now();
    async function refresh(method = "GET") {
      try {
        const result = await api(endpoint, { method });
        if (!root.isConnected) return;
        if (result.status === "ready") {
          mountTopicGuidance(root, sessionId, result.groups);
        } else if (result.status === "running") {
          paintWait(root, { label: "正在归并问法并总结本场提问重点…", started });
          setTimeout(() => { if (root.isConnected) refresh(); }, 1500);
        } else {
          showGenerate(result.status === "failed" ? "本场总结生成失败，可以重试。" : "本场尚未生成提问总结。");
        }
      } catch (error) {
        if (root.isConnected) showGenerate(error.message);
      }
    }

    function showGenerate(message) {
      root.innerHTML = `<p>${escapeHtml(message)}</p><button type="button" class="btn-primary">生成本场总结</button>`;
      root.querySelector("button").onclick = (event) => {
        event.currentTarget.disabled = true;
        started = Date.now();
        refresh("POST");
      };
    }

    refresh();
  }

  function crossDirections(result) {
    const sources = result?.sources || [];
    const sourceDirections = new Map();
    sources.forEach((source) => {
      const key = directionKeyForSource(source);
      if (!key) return;
      if (!sourceDirections.has(key)) {
        sourceDirections.set(key, {
          direction_key: key,
          position: source.position || "未补充",
          session_count: 0,
        });
      }
      sourceDirections.get(key).session_count += 1;
    });
    const scoped = result?.scope?.directions || [];
    if (scoped.length) {
      return scoped.map((direction) => ({
        ...direction,
        position: direction.position || sourceDirections.get(direction.direction_key)?.position || "未补充",
        session_count: Number(direction.session_count) || sourceDirections.get(direction.direction_key)?.session_count || 0,
      }));
    }
    return [...sourceDirections.values()];
  }

  function crossDirectionTraining(result, direction, directionCount) {
    const key = direction.direction_key;
    const group = (result.training_by_direction || []).find((item) => item.direction_key === key);
    if (group && Array.isArray(group.training)) return group.training;
    return (result.training || []).filter((item) => item.direction_key === key || (directionCount === 1 && !item.direction_key));
  }

  function crossDirectionTopics(result, direction, directionCount) {
    const key = direction.direction_key;
    const group = (result.topics_by_direction || []).find((item) => item.direction_key === key);
    if (group && Array.isArray(group.topics)) return group.topics;
    const sourceDirections = new Map((result.sources || []).map((source) => [source.session_id, directionKeyForSource(source)]));
    return (result.topics || []).filter((item) => {
      if (item.direction_key) return item.direction_key === key;
      if (directionCount === 1) return true;
      return (item.questions || []).some((question) => sourceDirections.get(question.session_id) === key);
    });
  }

  function activeTrainingCycle(result) {
    const state = result?.training_state || {};
    const activeId = state.active_cycle_id;
    return activeId ? (state.cycles || []).find((cycle) => cycle.cycle_id === activeId) || null : null;
  }

  function latestTrainingCycle(result) {
    return (result?.training_state?.cycles || []).at(-1) || null;
  }

  function trainingStatusFromClientState(trainingState) {
    const activeId = trainingState?.active_cycle_id;
    const cycles = trainingState?.cycles || [];
    if (activeId) {
      const active = cycles.find((cycle) => cycle.cycle_id === activeId);
      if (active) return active.status || "not_started";
    }
    return cycles.at(-1)?.status || "not_started";
  }

  function safeMarkdownHtml(value) {
    const text = String(value || "").trim();
    if (!text) return `<p class="insight-muted">未补充</p>`;
    const template = document.createElement("template");
    template.innerHTML = renderMarkdown(escapeHtml(text));
    template.content.querySelectorAll("script,style,iframe,object,embed,form,input,button,textarea,select").forEach((node) => node.remove());
    template.content.querySelectorAll("*").forEach((node) => {
      [...node.attributes].forEach((attribute) => {
        if (/^on/i.test(attribute.name) || attribute.name === "style") node.removeAttribute(attribute.name);
      });
      ["href", "src", "xlink:href"].forEach((name) => {
        const href = node.getAttribute(name);
        if (href && /^(?:javascript|data|vbscript):/i.test(href.trim())) node.removeAttribute(name);
      });
    });
    return template.innerHTML;
  }

  function highlightedTextHtml(text, quote) {
    let html = escapeHtml(text || "");
    const needle = escapeHtml(quote || "");
    if (needle && html.includes(needle)) {
      html = html.replace(needle, `<mark>${needle}</mark>`);
    }
    return html.replace(/\r?\n/g, "<br>");
  }

  function crossSourceMetaLine(source, missing = false, missingLabel = "原记录已删除，仅展示生成时快照") {
    return `<span class="cross-source-meta-line">
      <span>${escapeHtml(source?.title || source?.session_id || "未知场次")}</span>
      ${crossSourceMetadata(source)}
      ${missing ? `<span class="source-deleted-mark">${escapeHtml(missingLabel)}</span>` : ""}
    </span>`;
  }

  function trainingFrameworkMarkup(framework) {
    const steps = (Array.isArray(framework) ? framework : [])
      .map((step) => String(step || "").trim())
      .filter(Boolean)
      .slice(0, 5);
    if (!steps.length) return '<p class="insight-muted training-empty">暂无回答框架。</p>';
    return `<ol class="training-framework-list">${steps.map((step) => `<li>${escapeHtml(step)}</li>`).join("")}</ol>`;
  }

  function trainingEvidenceCardMarkup(entry, source, candidate, cycle, activeCycle) {
    const missing = !source || source.source_exists === false;
    const hasCompleted = (cycle?.practice_attempts || []).some((attempt) => attempt.completed_at);
    const selected = cycle?.focus_candidate_id === candidate.candidate_id && !!entry.evidence_id &&
      cycle?.selected_evidence_id === entry.evidence_id;
    const canSelect = activeCycle && activeCycle.focus_candidate_id === candidate.candidate_id &&
      !hasCompleted && activeCycle.status !== "validating";
    const answerAvailable = !!String(entry.original_answer_snapshot || "").trim();
    const evidenceId = entry.evidence_id || "";
    return `<article class="training-evidence-card${selected ? " is-selected" : ""}"
      ${selected ? 'aria-current="true" aria-label="当前选中的原题证据"' : ""}>
      ${selected ? '<span class="training-evidence-selected-badge">已选为本次重答原题</span>' : ""}
      <button type="button" class="training-evidence-open" ${evidenceId ? `data-cross-evidence="${escapeHtml(evidenceId)}" data-cross-candidate="${escapeHtml(candidate.candidate_id || "")}"` : "disabled"}>
        <span class="training-evidence-source">${crossSourceMetaLine(source, missing)}</span>
        <strong>${escapeHtml(entry.question || "暂无原题")}</strong>
        <blockquote>${escapeHtml(entry.quote || "暂无引文")}</blockquote>
        ${entry.answer_source === "memory" ? `<span class="memory-recall-note">来自回忆，不是录音原文</span>` : ""}
        ${entry.reason ? `<span class="training-meta">${escapeHtml(entry.reason)}</span>` : ""}
        <span class="training-evidence-action">${entry.answer_source === "memory" ? "查看回忆中的回答与来源" : "查看完整原回答与来源"}</span>
      </button>
      ${canSelect ? `<button type="button" class="btn-secondary training-evidence-select"
        data-training-evidence="${escapeHtml(evidenceId)}" ${selected ? 'aria-pressed="true"' : 'aria-pressed="false"'}
        ${!answerAvailable ? 'disabled title="暂无完整原回答，不能发起重答"' : ""}>
        ${selected ? "已选这道原题" : answerAvailable ? "选择这道原题重答" : "缺少原回答快照"}
      </button>` : ""}
    </article>`;
  }

  function trainingCandidateMarkup(item, direction, index, cycle, sourcesById, isTie = false) {
    const active = cycle;
    const evidence = Array.isArray(item.evidence) ? item.evidence : [];
    const coverage = Number(item.coverage) || new Set(evidence.map((entry) => entry.session_id).filter(Boolean)).size;
    const selectable = item.selectable == null ? coverage >= 2 : !!item.selectable;
    const rank = Number(item.rank) || index + 1;
    const selected = !!item.candidate_id && active?.focus_candidate_id === item.candidate_id;
    const bySession = new Map();
    for (const entry of evidence) {
      if (!bySession.has(entry.session_id)) bySession.set(entry.session_id, []);
      bySession.get(entry.session_id).push(entry);
    }
    const sessionCards = [...bySession].map(([sessionId, entries]) => {
      const render = (entry) => trainingEvidenceCardMarkup(entry, sourcesById.get(sessionId), item, active, active);
      const others = entries.slice(1);
      const showMore = selected && others.some((entry) => entry.evidence_id === active.selected_evidence_id);
      return `<div class="training-session-evidence">
        ${render(entries[0])}
        ${others.length ? `<details class="cross-more" ${showMore ? "open" : ""}>
          <summary>本场另有 ${others.length} 道原题</summary>
          ${others.map(render).join("")}
        </details>` : ""}
      </div>`;
    });
    const highlighted = item.highlighted == null ? selectable && rank <= 3 : !!item.highlighted;
    const canSelect = selectable && !!item.candidate_id;
    const buttonLabel = selected
      ? "本次训练重点"
      : active ? "切换为本次训练重点" : "选为本次训练重点";
    return `<article class="training-item${highlighted ? " training-highlight" : ""}${selected ? " training-selected" : ""}"
      data-training-candidate="${escapeHtml(item.candidate_id || "")}" tabindex="-1"
      ${selected ? 'aria-current="true" aria-label="当前训练重点候选"' : ""}>
      <div class="training-rank-row">
        <span class="training-rank">${isTie ? "并列排名" : "排名"} ${rank}</span>
        ${coverage === 1 ? '<span class="training-observation-tag">单场观察 · 不可选为重点</span>' : ""}
        ${selected ? '<span class="training-focus-tag">本次训练重点</span>' : ""}
      </div>
      <p class="training-meta">${escapeHtml(direction.position || direction.direction_key || "未补充")} · 覆盖 ${coverage} 场 · ${Number(item.evidence_count) || evidence.length} 道题</p>
      <section class="training-gap-summary" aria-label="回答不足总结">
        <p class="training-part-label">回答不足总结</p>
        <h3><span class="training-category">${escapeHtml(item.category || "暂无问题大类")}</span>${item.category ? "：" : ""}${escapeHtml(item.gap_summary || "暂无回答不足总结。")}</h3>
      </section>
      <details class="training-candidate-details" data-training-candidate-details ${selected ? "open" : ""}>
        <summary>
          <span>${selected ? "当前训练重点 · 已展开证据" : "展开回答框架与原题证据"}</span>
          <span class="training-meta">${(Array.isArray(item.answer_framework) ? item.answer_framework.length : 0)} 步框架 · ${evidence.length} 条原话</span>
        </summary>
        <div class="training-candidate-details-body">
          ${item.practice ? `<p class="cross-practice"><strong>练法</strong> ${escapeHtml(item.practice)}</p>` : ""}
          <section class="training-answer-framework" aria-label="回答框架">
            <p class="training-part-label">回答框架</p>
            ${trainingFrameworkMarkup(item.answer_framework)}
          </section>
          <section class="training-evidence-section" aria-label="原题证据" tabindex="-1">
            <div class="training-evidence-heading">
              <p class="training-part-label">原题证据</p>
              <span class="training-meta">覆盖 ${coverage} 场 · ${evidence.length} 条原话</span>
            </div>
            ${sessionCards.length ? `<div class="training-evidence-grid">${sessionCards.join("")}</div>` : '<p class="insight-muted">暂无可展示的原题证据。</p>'}
          </section>
        </div>
      </details>
      ${canSelect ? `<button type="button" class="btn-primary training-select" data-training-focus="${escapeHtml(item.candidate_id)}"
        aria-pressed="${selected ? "true" : "false"}" ${selected ? "disabled" : ""}>${buttonLabel}</button>`
        : selectable ? '<span class="training-meta">缺少稳定的候选 ID，暂不能选择。</span>' : ""}
    </article>`;
  }

  function validationOutcomeLabel(outcome) {
    return {
      improved: "已改善",
      partially_improved: "部分改善",
      needs_practice: "仍需练习",
      insufficient_evidence: "证据不足",
    }[outcome] || "证据不足";
  }

  function crossValidationMarkup(validation, sourcesById, missingSources, missingValidationTargets) {
    if (!validation) return "";
    const target = validation.target_source_snapshot || sourcesById.get(validation.target_session_id) || {};
    const targetMissing = missingSources.has(validation.target_session_id) ||
      missingValidationTargets.has(validation.target_session_id);
    const evidence = Array.isArray(validation.evidence) ? validation.evidence : [];
    return `<section class="training-validation-result" aria-labelledby="validation-result-title">
      <div class="training-result-head">
        <h3 id="validation-result-title">${escapeHtml(validationOutcomeLabel(validation.outcome))}</h3>
        <span class="training-outcome training-outcome-${escapeHtml(validation.outcome || "insufficient_evidence")}">${escapeHtml(validationOutcomeLabel(validation.outcome))}</span>
      </div>
      ${crossSourceMetaLine(target, targetMissing, "原记录已删除，仅展示验证时快照")}
      <p>${escapeHtml(validation.summary || "没有摘要。")}</p>
      ${validation.reason ? `<div class="training-reason"><strong>判定原因</strong><p>${escapeHtml(validation.reason)}</p></div>` : ""}
      <div class="training-validation-evidence">
        <strong>逐条原话证据</strong>
        ${evidence.length ? `<ul>${evidence.map((item) => `<li>
          <span class="chip">${item.kind === "improved" ? "改善" : "重复缺口"}</span>
          <strong>${escapeHtml(item.question || "目标场次原题")}</strong>
          <blockquote>${escapeHtml(item.quote || "")}</blockquote>
          ${item.answer_source === "memory" ? `<span class="memory-recall-note">${escapeHtml(item.source_note || "来自回忆，不是录音原文")}</span>` : ""}
        </li>`).join("")}</ul>` : '<p class="insight-muted">没有可展示的有效原话证据。</p>'}
      </div>
    </section>`;
  }

  function trainingTargetsMarkup(cycle, result, targetsError = "") {
    if (!["awaiting_validation", "insufficient_evidence"].includes(cycle.status)) return "";
    const targets = result.available_validation_targets || [];
    return `<section class="training-targets" aria-labelledby="training-targets-title">
      <h3 id="training-targets-title">下一场验证</h3>
      <p class="insight-muted">验证只读取下一场真实复盘的原回答，不自动评分，也不把面试结果当作能力证据。</p>
      ${targets.length ? `<div class="training-target-list">${targets.map((target) => `
        <label class="training-target">
          <input type="radio" name="training-target-${escapeHtml(cycle.cycle_id)}" value="${escapeHtml(target.session_id)}"
            data-training-target="${escapeHtml(target.session_id)}">
          <span>
            <strong>${target.kind === "memory" ? `<span class="memory-badge">凭记忆</span>` : ""}${escapeHtml(target.title || target.session_id)}</strong>
            <span class="cross-source-meta-line">${crossSourceMetadata(target)}</span>
            ${target.needs_time_confirmation ? '<small>验证前需确认面试发生在重答之后</small>' : ""}
          </span>
        </label>`).join("")}</div>
        <button type="button" class="btn-primary" id="training-start-validation" disabled>开始验证选中的复盘</button>`
        : targetsError ? "" : `<div class="training-waiting-note"><strong>还没有符合条件的新复盘</strong><p>需要一场重答完成后产生、方向一致且已完成的真实复盘或凭记忆复盘。完成后回到这里手动发起验证。</p></div>`}
    </section>`;
  }

  const checkingAttempts = new Set();

  function feedbackContent(attempt, error = "") {
    const feedback = attempt.feedback;
    if (!feedback) {
      if (checkingAttempts.has(attempt.attempt_id)) return "<p>正在对照本版重答检查回答…</p>";
      return `${error ? `<p role="alert">${escapeHtml(error)}</p>` : ""}
        <button type="button" class="btn-secondary" data-check-answer>
          ${error ? "重试反馈" : "调用模型检查本版重答"}
        </button>`;
    }
    const { covered = [], missing = [], next_step } = feedback;
    return `<h4>重答反馈</h4>
      <strong>已补充</strong>
      ${covered.length ? covered.map(({ point, quote }) => `<p>${escapeHtml(point)}</p>
        <blockquote>${escapeHtml(quote)}</blockquote>`).join("") : "<p>暂无能从本版原话确认的补充。</p>"}
      <strong>仍需补充</strong>
      ${missing.length ? missing.map((text) => `<p>${escapeHtml(text)}</p>`).join("") : "<p>本次未发现其他缺口。</p>"}
      <strong>下一步</strong><p>${escapeHtml(next_step)}</p>`;
  }

  function attemptFeedbackMarkup(attempt) {
    if (!attempt.attempt_id) return "";
    return `<section class="training-feedback" aria-live="polite" data-attempt-feedback="${escapeHtml(attempt.attempt_id)}">
      ${feedbackContent(attempt)}
    </section>`;
  }

  function trainingAttemptHistoryMarkup(attempts, excludeAttemptId = "") {
    const completed = [...attempts]
      .filter((attempt) => attempt.completed_at && (
        typeof excludeAttemptId !== "string" || !excludeAttemptId || attempt.attempt_id !== excludeAttemptId
      ))
      .sort((a, b) => {
        const versionDiff = (Number(b.version) || 0) - (Number(a.version) || 0);
        return versionDiff || String(b.completed_at).localeCompare(String(a.completed_at));
      });
    if (!completed.length) return "";
    return `<details class="training-version-history">
      <summary>历史重答版本 <span class="training-meta">${completed.length} 个</span></summary>
      <ol>${completed.map((attempt, index) => {
        const version = Number(attempt.version) || completed.length - index;
        return `<li>
          <div class="training-version-head">
            <strong>V${version}</strong>
            <span>${escapeHtml(formatTime(attempt.completed_at))}</span>
          </div>
          <div class="training-version-answer">${escapeHtml(attempt.answer_text || "未保存回答")}</div>
          ${attemptFeedbackMarkup(attempt)}
        </li>`;
      }).join("")}</ol>
    </details>`;
  }

  function trainingWorkbenchMarkup(result, sourcesById, missingSources) {
    const active = activeTrainingCycle(result);
    const cycle = active || latestTrainingCycle(result);
    if (!cycle) return "";
    const status = cycle.status || "not_started";
    const focus = cycle.focus_snapshot || {};
    const evidence = (Array.isArray(focus.evidence) ? focus.evidence : [])
      .find((item) => item.evidence_id === cycle.selected_evidence_id) || null;
    const source = evidence ? sourcesById.get(evidence.session_id) : null;
    const attempts = Array.isArray(cycle.practice_attempts) ? cycle.practice_attempts : [];
    const activeAttempt = attempts.find((item) => item.attempt_id === cycle.active_attempt_id) || null;
    const completed = attempts.filter((item) => item.completed_at);
    const missingValidationTargets = new Set(result.missing_validation_targets || []);
    const latestCompleted = [...completed].sort((a, b) => String(a.completed_at).localeCompare(String(b.completed_at))).at(-1);
    const latestValidation = (cycle.validations || []).at(-1);
    const draftAttempt = activeAttempt && !activeAttempt.completed_at ? activeAttempt : null;
    const editorAttempt = cycle.status === "practicing" ? (draftAttempt || { answer_text: "" }) : null;
    const showTargets = active && ["awaiting_validation", "insufficient_evidence"].includes(cycle.status);
    const persistentValidationError = state.crossTrainingError?.crossId === result.meta?.session_id &&
      state.crossTrainingError?.cycleId === cycle.cycle_id ? state.crossTrainingError.message : "";
    const persistentTargetsError = state.crossTargetsError?.crossId === result.meta?.session_id &&
      state.crossTargetsError?.cycleId === cycle.cycle_id ? state.crossTargetsError.message : "";
    const memoryOriginal = evidence?.answer_source === "memory";
    return `<section class="cross-training-workbench${active ? "" : " cross-training-recent"}" aria-labelledby="training-workbench-title" data-training-anchor="workbench" tabindex="-1">
      <div class="training-workbench-head">
        <div>
          <p class="training-kicker">${active ? "本轮训练" : "最近训练"}</p>
          <h2 id="training-workbench-title">训练重点</h2>
        </div>
        <span class="training-status training-status-${escapeHtml(status)}">${escapeHtml(crossTrainingStatusLabel(status))}</span>
      </div>
      ${active ? trainingProgressMarkup(status) : ""}
      <section class="training-task-section training-context" data-training-anchor="context" tabindex="-1" aria-labelledby="training-context-title">
        <h3 class="training-task-title" id="training-context-title"><span>1</span>训练重点上下文</h3>
        <p class="training-meta">${escapeHtml(cycle.direction_position || focus.direction_key || "未补充")}</p>
        <div class="training-focus-note training-workbench-gap">
          <strong>回答不足</strong>
          <p><span class="training-category">${escapeHtml(focus.category || "暂无问题大类")}</span>${focus.category ? "：" : ""}${escapeHtml(focus.gap_summary || "暂无回答不足总结。")}</p>
        </div>
        <div class="training-focus-note training-workbench-framework">
          <strong>回答框架</strong>
          ${trainingFrameworkMarkup(focus.answer_framework)}
        </div>
      </section>
      <section class="training-task-section training-original" data-training-anchor="original" tabindex="-1" aria-labelledby="training-original-title">
        <h3 class="training-task-title" id="training-original-title"><span>2</span>${memoryOriginal ? "当前原题与回忆中的回答" : "当前原题与完整原回答"}</h3>
        ${evidence ? `<p class="training-meta">${crossSourceMetaLine(source, !source || missingSources.has(evidence.session_id))}</p>
          <h4>${escapeHtml(evidence.question || "暂无原题")}</h4>
          <div class="training-original-answer"><strong>${memoryOriginal ? "回忆中的回答" : "完整原回答"}</strong>
          ${memoryOriginal ? `<span class="memory-recall-note">来自回忆，不是录音原文</span>` : ""}
          <div>${highlightedTextHtml(
            evidence.original_answer_snapshot || (memoryOriginal ? "这题没有写下回忆。" : "暂无完整原回答。"), evidence.quote || ""
          )}</div>
          ${memoryOriginal && evidence.session_id ? `<button type="button" class="btn-secondary" data-open-memory-card="${escapeHtml(evidence.session_id)}" data-memory-qa="${escapeHtml(evidence.qa_id || "")}">打开原场题卡</button>` : ""}
          </div>
          ${(evidence.issues_snapshot || []).length ? `<div class="training-original-issues"><strong>当时的不妥之处</strong><ul>${evidence.issues_snapshot.map((issue) => `<li>${escapeHtml(issue)}</li>`).join("")}</ul></div>` : ""}`
          : active ? '<div class="training-waiting-note"><strong>请先选择一道原题</strong><button type="button" class="insight-link" data-cross-jump=".training-selected">回到训练重点选择原题</button></div>' : "本轮未选择原题。"}
      </section>
      ${editorAttempt ? `<section class="training-task-section training-editor" data-training-anchor="answer" tabindex="-1" aria-labelledby="training-editor-title">
        <h3 class="training-task-title" id="training-editor-title"><span>3</span>我的重答</h3>
        <label for="training-answer-input">重答内容</label>
        <textarea id="training-answer-input" data-training-draft rows="8" maxlength="50000"
          placeholder="按回答框架重新回答这道题…">${escapeHtml(editorAttempt.answer_text || "")}</textarea>
        <label class="training-check-option"><input type="checkbox" data-auto-feedback checked>
          完成时调用分析模型获取重答反馈，取消勾选可只保存
        </label>
        <div class="training-editor-actions">
          <div class="training-save-feedback">
            <p class="training-save-status" role="status" aria-live="polite" data-state="pending" data-training-save-status>等待自动保存</p>
            <button type="button" class="btn-secondary training-retry-save" data-retry-save hidden>重试保存</button>
          </div>
          <button type="button" class="btn-primary" data-training-complete ${String(editorAttempt.answer_text || "").trim() ? "" : "disabled"}>完成本次重答</button>
        </div>
      </section>` : latestCompleted ? `<section class="training-task-section training-completed" data-training-anchor="answer" tabindex="-1" aria-label="已完成重答">
        <h3 class="training-task-title"><span>3</span>我的重答</h3>
        <div class="training-completed-head"><strong>已完成重答${latestCompleted.version ? ` · V${latestCompleted.version}` : ""}</strong><span>${escapeHtml(formatTime(latestCompleted.completed_at))}</span></div>
        <div class="training-completed-answer">${highlightedTextHtml(latestCompleted.answer_text || "", evidence?.quote || "")}</div>
        ${attemptFeedbackMarkup(latestCompleted)}
        ${active && ["awaiting_validation", "insufficient_evidence"].includes(cycle.status) ? '<button type="button" class="btn-secondary" data-start-reanswer data-training-complete>验证前再次重答</button>' : ""}
      </section>` : ""}
      ${trainingAttemptHistoryMarkup(completed, editorAttempt ? "" : (latestCompleted?.attempt_id || ""))}
      <section class="training-task-section training-result-stack" data-training-anchor="validation" tabindex="-1" aria-labelledby="training-result-stack-title">
        <h3 class="training-task-title" id="training-result-stack-title"><span>4</span>下一场验证 / 最近结果</h3>
        ${latestValidation ? crossValidationMarkup(latestValidation, sourcesById, missingSources, missingValidationTargets) : ""}
        ${showTargets ? trainingTargetsMarkup(cycle, result, persistentTargetsError) : latestValidation ? "" : active ? '<p class="training-next-note">完成本次重答后，系统会等待下一场同方向真实复盘供你手动验证。</p>' : "本轮未验证。"}
        <div class="cross-inline-error training-targets-error" id="training-targets-error" role="alert" ${persistentTargetsError ? "" : "hidden"}>
          <div>
            <strong>验证场次加载失败</strong>
            <p data-training-targets-error-message>${escapeHtml(persistentTargetsError)}</p>
          </div>
          <button type="button" class="btn-secondary" data-retry-targets>重新加载验证场次</button>
        </div>
        <div class="cross-inline-error training-validation-error" id="training-validation-error" role="alert" ${persistentValidationError ? "" : "hidden"}>
          <div>
            <strong>验证未完成</strong>
            <p data-training-error-message>${escapeHtml(persistentValidationError)}</p>
          </div>
          <button type="button" class="btn-secondary" data-retry-validation>重新验证</button>
        </div>
        <div class="progress-panel" id="training-validation-progress"><div id="training-validation-wait"></div></div>
      </section>
      ${active ? `<div class="training-workbench-actions">
        ${cycle.status === "validating" ? "" : '<button type="button" class="btn-ghost training-end" data-end-training>结束本轮训练</button>'}
      </div>` : ""}
    </section>`;
  }
  function crossTopicDistribution(item, sources) {
    const counts = new Map();
    for (const { session_id } of item.questions || []) {
      counts.set(session_id, (counts.get(session_id) || 0) + 1);
    }
    const distribution = sources.map((source) => ({
      title: source.title || source.session_id,
      count: counts.get(source.session_id) || 0,
    }));
    const largest = distribution.reduce((top, entry) => entry.count > top.count ? entry : top, { count: 0 });
    const total = Number(item.count) || 0;
    const concentration = sources.length > 1 && largest.count > 1 && largest.count > total / 2
      ? `其中 ${largest.count} 次集中在「${largest.title}」` : "";
    return { ...item, distribution, concentration };
  }

  function crossTopicMarkup(topic, sourcesById) {
    return `<details class="insight-card cross-topic">
      <summary>${escapeHtml(topic.topic || "未分类")}
        <span class="chip">${Number(topic.count) || 0} 次 · 覆盖 ${Number(topic.coverage) || 0}/${topic.distribution.length} 场</span>
        <span class="cross-topic-counts">${topic.distribution.map(({ title, count }) =>
          `<span>${escapeHtml(title)} <b>${count} 次</b></span>`).join("")}</span>
      </summary>
      <ol>${(topic.questions || []).map((question) => `
        <li><span class="insight-muted">${escapeHtml(sourcesById.get(question.session_id)?.title || question.session_id)}</span><br>
          ${(question.parts || []).map((part) => insightQuestionLink(question.session_id, part)).join("<br>")}</li>`).join("")}</ol>
    </details>`;
  }

  function crossProjectMarkup(projects, topics, sourcesById) {
    if (!projects.length) return "";
    const byQuestion = new Map();
    for (const topic of topics) {
      for (const group of topic.questions || []) {
        for (const part of group.parts || []) {
          const key = `${group.session_id}:${part.qa_id}`;
          const previous = byQuestion.get(key);
          byQuestion.set(key, previous ? `${previous} / ${part.question}` : part.question);
        }
      }
    }
    const byProject = new Map();
    for (const row of projects) {
      const project = row.project || "其他考察主题";
      if (!byProject.has(project)) byProject.set(project, []);
      byProject.get(project).push(row);
    }
    return `<h3>项目与追问</h3>${[...byProject].map(([project, rows]) => {
      const intents = [...new Set(rows.map((row) => row.intent).filter(Boolean))];
      const coverage = new Set(rows.map((row) => row.session_id)).size;
      return `<details class="insight-card">
        <summary>${escapeHtml(project)} <span class="chip">${coverage} 场 · ${intents.length} 个考察意图</span>
          <small>${escapeHtml(intents.join(" · "))}</small>
        </summary>
        ${rows.map((row) => {
          const questions = row.qa_ids || [];
          return `<section class="cross-project-intent">
            <strong>${escapeHtml(row.intent)}</strong>
            <p class="training-meta">${escapeHtml(sourcesById.get(row.session_id)?.title || row.session_id)}${questions.length > 1 ? ` · 连续 ${questions.length} 题` : ""}</p>
            <ol>${questions.map((id) => `<li>${insightQuestionLink(row.session_id, {
              qa_id: id, question: byQuestion.get(`${row.session_id}:${id}`) || id,
            })}</li>`).join("")}</ol>
            ${row.takeaway ? `<p>${escapeHtml(row.takeaway)}</p>` : ""}
          </section>`;
        }).join("")}
      </details>`;
    }).join("")}`;
  }

  function crossDirectionReport(group, index, cycle, sourcesById) {
    const { direction, topics, repeated, observations, strengths, projects, failed } = group;
    const rankCounts = new Map();
    for (const item of repeated) rankCounts.set(item.rank, (rankCounts.get(item.rank) || 0) + 1);
    const topicCards = topics.map((topic) => crossTopicMarkup(topic, sourcesById));
    return `<section class="cross-direction-report" aria-labelledby="cross-direction-${index}">
      <h2 id="cross-direction-${index}">${escapeHtml(direction.position)} · ${direction.session_count} 场</h2>
      <h3>跨场提问倾向</h3>
      ${topicCards.slice(0, 3).join("") || '<p class="insight-muted">暂无可统计的真实面试题。</p>'}
      ${topicCards.length > 3 ? `<details class="cross-more"><summary>其余 ${topicCards.length - 3} 类提问</summary>${topicCards.slice(3).join("")}</details>` : ""}
      ${crossProjectMarkup(projects, topics, sourcesById)}
      ${strengths.length ? `<h3>值得沿用的表达</h3>
        ${strengths.map((entry) => `<details class="insight-card">
          <summary>${escapeHtml(entry.takeaway)}</summary>
          <blockquote>${escapeHtml(entry.quote)}</blockquote>
          <p class="training-meta">${escapeHtml(sourcesById.get(entry.session_id)?.title || entry.session_id)}</p>
          ${insightQuestionLink(entry.session_id, entry)}
        </details>`).join("")}` : ""}
      <h3 id="cross-gaps-${index}" tabindex="-1">重复回答短板</h3>
      ${failed ? '<p class="insight-muted">本方向训练诊断生成失败，已保留提问统计。可返回选择场次后重新生成。</p>'
        : repeated.map((item, i) => trainingCandidateMarkup(item, direction, i, cycle, sourcesById, rankCounts.get(item.rank) > 1)).join("")
          || `<p class="insight-muted">${direction.session_count < 2 ? "此方向只有一场，至少需要两场独立面试才能判断重复短板。" : "暂未发现有多场原话支持的重复短板。"}</p>`}
      ${observations.length ? `<details class="training-observations">
        <summary>单场观察 <span class="training-meta">${observations.length} 项</span></summary>
        <div class="training-list">${observations.map((item, i) => trainingCandidateMarkup(item, direction, i, null, sourcesById)).join("")}</div>
      </details>` : ""}
    </section>`;
  }

  function renderCrossInsights(root, result) {
    if (!result) {
      root.innerHTML = "";
      return;
    }
    const sourcesById = new Map((result.sources || []).map((source) => [source.session_id, source]));
    const directions = crossDirections(result);
    const groups = directions.map((direction) => {
      const inDirection = (item) => item.direction_key === direction.direction_key;
      const sources = (result.sources || []).filter((source) => directionKeyForSource(source) === direction.direction_key);
      const candidates = crossDirectionTraining(result, direction, directions.length);
      const status = result.training_by_direction?.find(inDirection)?.training_status || result.training_status;
      const isRepeat = (item) => item.selectable ?? Number(item.coverage) >= 2;
      return {
        direction,
        failed: status === "failed",
        projects: (result.projects || []).filter(inDirection),
        strengths: (result.strengths || []).filter(inDirection),
        topics: crossDirectionTopics(result, direction, directions.length).map((item) => crossTopicDistribution(item, sources)),
        repeated: candidates.filter(isRepeat),
        observations: candidates.filter((item) => !isRepeat(item)),
      };
    });
    const cycle = activeTrainingCycle(result);
    const previous = latestTrainingCycle(result);
    const workbench = trainingWorkbenchMarkup(result, sourcesById, new Set(result.missing_sources || []));
    root.innerHTML = `
      ${crossScopeSummaryMarkup(result, groups, cycle)}
      ${groups.map((group, index) => crossDirectionReport(group, index, cycle, sourcesById)).join("")}
      ${!cycle && previous
        ? `<details class="cross-more" ${previous.status !== "ended" ? "open" : ""}><summary>最近训练 · ${escapeHtml(crossTrainingStatusLabel(previous.status))}</summary>${workbench}</details>`
        : workbench}`;
    root.querySelectorAll("[data-cross-jump]").forEach((button) => {
      button.onclick = () => {
        const target = root.querySelector(button.dataset.crossJump);
        const details = target?.closest("details");
        if (details) details.open = true;
        target?.focus({ preventScroll: true });
        target?.scrollIntoView({ block: "start" });
      };
    });
  }

  function mergeTrainingPayload(result, payload) {
    if (payload?.training_state) result.training_state = payload.training_state;
    if (Object.hasOwn(payload || {}, "available_targets")) {
      result.available_validation_targets = payload.available_targets || [];
    }
    if (Object.hasOwn(payload || {}, "targets")) {
      result.available_validation_targets = payload.targets || [];
    }
    if (Object.hasOwn(payload || {}, "missing_validation_targets")) {
      result.missing_validation_targets = payload.missing_validation_targets || [];
    }
    if (result.meta) {
      result.meta.training_status = trainingStatusFromClientState(result.training_state);
    }
    return result;
  }

  function stopCrossDraftAutosave() {
    const cleanup = state.crossDraftCleanup;
    state.crossDraftCleanup = null;
    state.crossDraftFlush = null;
    if (typeof cleanup === "function") cleanup();
  }

  async function flushCrossDraft() {
    const flush = state.crossDraftFlush;
    if (typeof flush !== "function") return true;
    try {
      const flushed = await flush();
      if (!flushed) toast("草稿未保存，已中止本次切换。", "error");
      return !!flushed;
    } catch (error) {
      toast(error.message || "草稿保存失败，已中止本次切换。", "error");
      return false;
    }
  }

  function refreshSessionListAfterTraining() {
    loadSessions().catch(() => {
      toast("训练已保存，但历史列表刷新失败，可稍后重新打开查看。", "");
    });
  }

  function crossResultControlDescriptor(element) {
    if (!element) return null;
    const attributes = [
      "data-training-focus",
      "data-training-evidence",
      "data-cross-evidence",
      "data-training-target",
      "data-training-draft",
      "data-start-reanswer",
      "data-training-complete",
      "data-end-training",
      "data-retry-validation",
      "data-retry-save",
    ];
    const matched = attributes.find((name) => element.hasAttribute(name));
    if (matched) return { attribute: matched, value: element.getAttribute(matched) };
    if (element.id) return { attribute: "id", value: element.id };
    return null;
  }

  function captureCrossResultView(output) {
    const scroller = output.closest(".cross-result-main");
    const active = document.activeElement;
    if (!active || !output.contains(active)) return { scrollTop: scroller?.scrollTop || 0 };
    const anchor = active.closest("[data-training-anchor]");
    const candidate = active.closest("[data-training-candidate]");
    return {
      scrollTop: scroller?.scrollTop || 0,
      control: crossResultControlDescriptor(active),
      anchor: anchor?.dataset.trainingAnchor || "",
      candidateId: candidate?.dataset.trainingCandidate || "",
    };
  }

  function findCrossResultControl(output, descriptor) {
    if (!descriptor) return null;
    if (descriptor.attribute === "id") return output.querySelector(`[id="${descriptor.value}"]`);
    return [...output.querySelectorAll(`[${descriptor.attribute}]`)]
      .find((element) => element.getAttribute(descriptor.attribute) === descriptor.value) || null;
  }

  function restoreCrossResultView(output, snapshot) {
    const scroller = output.closest(".cross-result-main");
    if (scroller) scroller.scrollTop = snapshot.scrollTop || 0;
    let target;
    if (snapshot.control?.attribute === "data-training-focus") {
      target = output.querySelector(".training-selected .training-evidence-section");
    } else if (snapshot.control?.attribute === "data-training-evidence") {
      target = output.querySelector("[data-training-draft]");
    }
    target ||= findCrossResultControl(output, snapshot.control);
    if (target?.disabled) target = null;
    target ||= snapshot.candidateId
      ? [...output.querySelectorAll("[data-training-candidate]")]
        .find((element) => element.dataset.trainingCandidate === snapshot.candidateId) || null
      : null;
    target ||= snapshot.anchor
      ? [...output.querySelectorAll("[data-training-anchor]")]
        .find((element) => element.dataset.trainingAnchor === snapshot.anchor) || null
      : null;
    if (!target) return;
    requestAnimationFrame(() => {
      if (!target.isConnected) return;
      target.focus({ preventScroll: true });
      const align = target.classList.contains("training-evidence-section") ? "start" : "nearest";
      target.scrollIntoView({ block: align, inline: "nearest" });
    });
  }

  function crossResultViewIsCurrent(root, result) {
    return !!(
      root?.isConnected &&
      root === document.getElementById("cross-insight-result") &&
      state.activeId === result?.meta?.session_id &&
      result?.meta?.kind === "cross"
    );
  }

  function paintCrossResult(result, expectedRoot = null, focusHint = null) {
    const output = document.getElementById("cross-insight-result");
    if (!output?.isConnected || output !== (expectedRoot || output) ||
        state.activeId !== result?.meta?.session_id || result?.meta?.kind !== "cross") {
      return false;
    }
    stopCrossDraftAutosave();
    state.crossResult = result;
    const view = captureCrossResultView(output);
    if (!view.control && focusHint?.isConnected) {
      view.control = crossResultControlDescriptor(focusHint);
      view.anchor ||= focusHint.closest("[data-training-anchor]")?.dataset.trainingAnchor || "";
    }
    renderCrossInsights(output, result);
    bindCrossComparison(output, result);
    bindCrossTraining(output, result);
    restoreCrossResultView(output, view);
    return true;
  }

  function openCrossInsightResult(result, selection) {
    const { session_id: id, title } = result.meta;
    state.crossTrainingError = null;
    state.crossTargetsError = null;
    state.activeId = id;
    state.detail = null;
    state.live = null;
    renderSessionList();
    closeSidebarOnMobile();
    els.topbarTitle.textContent = title;
    els.topbarActions.innerHTML = `
      <button type="button" class="btn-secondary" id="cross-insight-rename">重命名</button>
      <button type="button" class="btn-danger" id="cross-insight-delete">删除</button>`;
    document.getElementById("cross-insight-rename").onclick = () => renameSession(id, els.topbarTitle.textContent);
    document.getElementById("cross-insight-delete").onclick = () => deleteSession(id);
    els.workspace.innerHTML = `
      <div class="cross-result-viewport">
        <div class="cross-result-layout" id="cross-result-layout">
          <section class="panel cross-result-main" aria-label="跨场总结">
            <button type="button" class="btn-secondary" id="cross-insight-back">返回选择场次</button>
            <div id="cross-insight-result"></div>
          </section>
          <div class="cross-result-divider" role="separator" aria-label="调整对照栏宽度"
            aria-orientation="vertical" aria-controls="cross-source-panel" tabindex="0" hidden></div>
          <aside class="panel cross-source-panel" id="cross-source-panel" aria-label="复盘对照" hidden>
            <header class="cross-source-header">
              <h2 class="cross-source-title" id="cross-source-title" tabindex="-1">复盘对照</h2>
              <button type="button" class="btn-secondary" id="cross-source-close">关闭对照</button>
            </header>
            <div class="cross-source-content" id="cross-source-content" aria-live="polite"></div>
          </aside>
        </div>
      </div>`;
    document.getElementById("cross-insight-back").onclick = () =>
      openCrossInsights(selection ?? {
        sessionIds: (result.sources || []).map((source) => source.session_id),
        directionKey: state.crossDirectionKey,
      });
    const output = document.getElementById("cross-insight-result");
    paintCrossResult(result, output);
    els.workspace.scrollTop = 0;
    const heading = output.querySelector("h2");
    heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
  }

  function crossComparisonMarkup({
    source,
    question,
    answer,
    assessment,
    issues,
    example,
    quote,
    deleted,
    memory = false,
    unanswered = false,
    answerKind = "",
    sessionId = "",
    qaId = "",
  }) {
    const issueList = Array.isArray(issues) ? issues : [];
    const answerTitle = memory ? "回忆中的回答" : "完整原回答";
    const emptyAnswer = memory ? (unanswered ? "没答上来" : "这题没有写下回忆。") : "暂无完整原回答。";
    const answerLabel = answerKind === "suggested" ? "建议回答" : "合理回答";
    return `<div class="cross-source-meta">${crossSourceMetaLine(source, deleted)}</div>
      ${deleted ? '<div class="source-deleted-note">原记录已删除，以下内容来自生成时保存的快照。</div>' : ""}
      ${memory ? '<p class="memory-recall-note">来自回忆，不是录音原文</p>' : ""}
      <h2>${escapeHtml(question || "原题不可用")}</h2>
      <section>
        <h3>${answerTitle}</h3>
        <div class="cross-source-text cross-source-answer">${highlightedTextHtml(answer || emptyAnswer, quote || "")}</div>
      </section>
      ${assessment ? `<section><h3>问题考察点</h3><div class="markdown-body">${safeMarkdownHtml(assessment)}</div></section>` : ""}
      ${issueList.length ? `<section><h3>原回答不妥之处</h3><ul class="cross-source-issues">${issueList.map((issue) => `<li>${escapeHtml(issue)}</li>`).join("")}</ul></section>` : ""}
      ${example ? `<details class="insight-card">
        <summary>${answerLabel} <small>先自己想一想</small></summary>
        <div class="markdown-body">${safeMarkdownHtml(example)}</div>
      </details>` : ""}
      ${memory && sessionId ? `<button type="button" class="btn-secondary" data-open-memory-card="${escapeHtml(sessionId)}" data-memory-qa="${escapeHtml(qaId)}">打开原场题卡</button>` : ""}`;
  }

  function bindCrossComparison(root, result) {
    const layout = root.closest(".cross-result-layout");
    const left = root.closest(".cross-result-main");
    const right = layout.querySelector(".cross-source-panel");
    const content = right.querySelector(".cross-source-content");
    const divider = layout.querySelector(".cross-result-divider");
    const close = right.querySelector("#cross-source-close");
    const comparisonTitle = right.querySelector("#cross-source-title");
    const sourcesById = new Map((result.sources || []).map((source) => [source.session_id, source]));
    const missingSources = new Set(result.missing_sources || []);
    const evidenceLookup = new Map();
    (result.training || []).forEach((candidate) => {
      (candidate.evidence || []).forEach((evidence) => {
        if (candidate.candidate_id && evidence.evidence_id) {
          evidenceLookup.set(`${candidate.candidate_id}:${evidence.evidence_id}`, { candidate, evidence });
        }
      });
    });
    (result.training_state?.cycles || []).forEach((cycle) => {
      const candidate = cycle.focus_snapshot || {};
      (candidate.evidence || []).forEach((evidence) => {
        if (candidate.candidate_id && evidence.evidence_id) {
          evidenceLookup.set(`${candidate.candidate_id}:${evidence.evidence_id}`, { candidate, evidence });
        }
      });
    });
    let requestId = 0;
    let currentLink;
    let ratio = parseFloat(layout.style.getPropertyValue("--cross-left-ratio")) || 0.52;
    let activePointer = null;

    function setWidth(fraction) {
      if (!divider.offsetWidth) return;
      const available = layout.clientWidth - divider.offsetWidth;
      const minimum = parseFloat(getComputedStyle(layout).getPropertyValue("--cross-pane-min"));
      if (available <= 0) return;
      const lower = Math.min(minimum / available, 0.5);
      ratio = Math.min(1 - lower, Math.max(lower, fraction));
      divider.setAttribute("aria-valuemin", String(Math.ceil(lower * 100)));
      divider.setAttribute("aria-valuemax", String(Math.floor((1 - lower) * 100)));
      divider.setAttribute("aria-valuenow", String(Math.round(ratio * 100)));
      layout.style.setProperty("--cross-left-ratio", String(ratio));
    }

    if (!divider.dataset.resizeBound) {
      divider.dataset.resizeBound = "true";
      divider.addEventListener("pointerdown", (event) => {
        if (event.button !== 0 || activePointer !== null) return;
        activePointer = event.pointerId;
        divider.setPointerCapture(activePointer);
        divider.focus({ preventScroll: true });
      });
      divider.addEventListener("pointermove", (event) => {
        if (event.pointerId !== activePointer) return;
        const bounds = layout.getBoundingClientRect();
        setWidth((event.clientX - bounds.left - divider.offsetWidth / 2) /
          (layout.clientWidth - divider.offsetWidth));
      });
      divider.addEventListener("lostpointercapture", () => { activePointer = null; });
      divider.addEventListener("keydown", (event) => {
        const adjustments = { ArrowLeft: ratio - 0.04, ArrowRight: ratio + 0.04, Home: 0, End: 1 };
        if (!Object.hasOwn(adjustments, event.key)) return;
        event.preventDefault();
        setWidth(adjustments[event.key]);
      });
    }

    function preserveReading(anchor, update) {
      const top = anchor?.getBoundingClientRect().top;
      update();
      if (top !== undefined) left.scrollTop += anchor.getBoundingClientRect().top - top;
    }

    close.onclick = () => {
      requestId++;
      const returnLink = currentLink;
      const bounds = left.getBoundingClientRect();
      const visibleAnchor = document.elementFromPoint(bounds.left + 24, bounds.top + 28);
      preserveReading(root.contains(visibleAnchor) ? visibleAnchor : null, () => {
        delete layout.dataset.split;
        right.hidden = true;
        divider.hidden = true;
      });
      returnLink?.removeAttribute("aria-current");
      currentLink = null;
      if (returnLink) {
        requestAnimationFrame(() => {
          if (!returnLink.isConnected) return;
          returnLink.focus({ preventScroll: true });
          returnLink.scrollIntoView({ block: "nearest", inline: "nearest" });
        });
      }
    };

    function showComparison(button, html) {
      currentLink?.removeAttribute("aria-current");
      currentLink = button;
      button.setAttribute("aria-current", "true");
      if (!layout.dataset.split) {
        preserveReading(button, () => {
          layout.dataset.split = "true";
          right.hidden = false;
          divider.hidden = false;
          setWidth(ratio);
        });
      }
      content.innerHTML = html;
      content.querySelector("[data-open-memory-card]")?.addEventListener("click", async (event) => {
        event.preventDefault();
        const opener = event.currentTarget;
        await openSession(opener.dataset.openMemoryCard);
        focusMemoryCard(opener.dataset.memoryQa);
      });
      right.scrollTop = 0;
      requestAnimationFrame(() => {
        if (!layout.isConnected || !comparisonTitle) return;
        comparisonTitle.focus({ preventScroll: true });
        if (layout.clientWidth <= 640) {
          right.scrollIntoView({ block: "start", inline: "nearest" });
        }
      });
    }

    function currentQaParts(detail, qa) {
      const versions = groupAnalysesByQa(detail.analyses)[qa.id] || [];
      const analysis = [...versions].reverse().find((item) => item.success) || versions.at(-1);
      return {
        analysis,
        answer: analysisSectionPlain(analysis, qa, "original") || qa.answer || "",
        assessment: analysisSectionPlain(analysis, qa, "assessment"),
        issues: analysis?.issues || [],
        example: analysisSectionPlain(analysis, qa, "answer"),
      };
    }

    root.querySelectorAll("[data-open-memory-card]").forEach((button) => {
      if (button.closest("#cross-source-content")) return;
      button.addEventListener("click", async (event) => {
        event.preventDefault();
        await openSession(button.dataset.openMemoryCard);
        focusMemoryCard(button.dataset.memoryQa);
      });
    });
    root.querySelectorAll("[data-cross-evidence]").forEach((button) => {
      button.onclick = async () => {
        const request = ++requestId;
        const key = `${button.dataset.crossCandidate || ""}:${button.dataset.crossEvidence || ""}`;
        const found = evidenceLookup.get(key);
        if (!found) {
          toast("缺少这道证据的快照。", "error");
          return;
        }
        const { candidate, evidence } = found;
        const sessionId = evidence.session_id;
        const snapshotSource = sourcesById.get(sessionId) || { session_id: sessionId };
        let deleted = missingSources.has(sessionId) || snapshotSource.source_exists === false;
        let detail = null;
        if (!deleted) {
          try {
            detail = await api(`/sessions/${encodeURIComponent(sessionId)}`);
          } catch (error) {
            if (error.status !== 404) {
              toast(error.message || "读取来源复盘失败", "error");
              return;
            }
            deleted = true;
          }
        }
        if (request !== requestId || !layout.isConnected) return;
        const fromMemory = detail?.meta?.kind === "memory" || evidence.answer_source === "memory";
        if (fromMemory) {
          const card = memoryComparisonFields(detail, evidence.qa_id);
          const recalled = card?.answer || evidence.original_answer_snapshot || "";
          showComparison(button, crossComparisonMarkup({
            source: snapshotSource,
            question: card?.question || evidence.question,
            answer: recalled,
            assessment: card?.assessment || evidence.assessment_snapshot,
            issues: card ? card.issues : evidence.issues_snapshot,
            example: card?.example || "",
            quote: evidence.quote || "",
            deleted,
            memory: true,
            unanswered: !String(recalled).trim() && !!card?.unanswered,
            answerKind: card?.answerKind || "",
            sessionId,
            qaId: evidence.qa_id,
          }));
          return;
        }
        const qa = detail?.qa_items?.find((item) => item.id === evidence.qa_id) || null;
        const parts = qa ? currentQaParts(detail, qa) : {};
        showComparison(button, crossComparisonMarkup({
          source: snapshotSource,
          question: qa?.question || evidence.question,
          answer: parts.answer || evidence.original_answer_snapshot,
          assessment: parts.assessment || evidence.assessment_snapshot,
          issues: parts.issues?.length ? parts.issues : evidence.issues_snapshot,
          example: parts.example || "",
          quote: evidence.quote || "",
          deleted,
        }));
      };
    });

    root.querySelectorAll("[data-insight-qa]").forEach((button) => {
      button.onclick = async () => {
        const request = ++requestId;
        const { insightSession, insightQa } = button.dataset;
        try {
          const detail = await api(`/sessions/${encodeURIComponent(insightSession)}`);
          if (request !== requestId || !layout.isConnected) return;
          if (detail?.meta?.kind === "memory") {
            const card = memoryComparisonFields(detail, insightQa);
            if (!card) {
              toast("这道题已不可用。", "error");
              return;
            }
            showComparison(button, crossComparisonMarkup({
              source: sourcesById.get(insightSession) || { session_id: insightSession, kind: "memory" },
              question: card.question,
              answer: card.answer,
              assessment: card.assessment,
              issues: card.issues,
              example: card.example,
              quote: button.dataset.insightQuote || "",
              deleted: false,
              memory: true,
              unanswered: card.unanswered,
              answerKind: card.answerKind,
              sessionId: insightSession,
              qaId: insightQa,
            }));
            return;
          }
          const qa = detail.qa_items.find((item) => item.id === insightQa);
          if (!qa) {
            toast("这道题已不可用。", "error");
            return;
          }
          const parts = currentQaParts(detail, qa);
          showComparison(button, crossComparisonMarkup({
            source: sourcesById.get(insightSession) || { session_id: insightSession },
            question: qa.question,
            answer: parts.answer,
            assessment: parts.assessment,
            issues: parts.issues,
            example: parts.example,
            quote: button.dataset.insightQuote || "",
            deleted: false,
          }));
        } catch (error) {
          if (request !== requestId || !layout.isConnected) return;
          toast(error.status === 404 ? "部分来源已删除" : error.message, "error");
        }
      };
    });
  }

  function activeDraftAttempt(cycle) {
    const attempt = (cycle?.practice_attempts || []).find(
      (item) => item.attempt_id === cycle.active_attempt_id
    );
    return attempt && !attempt.completed_at && String(attempt.answer_text || "").trim()
      ? attempt
      : null;
  }

  async function confirmDiscardDraftBeforeSwitch(cycle, title) {
    const attempt = activeDraftAttempt(cycle);
    const typed = rootDraftText();
    if (!attempt && !typed.trim()) return true;
    return confirmUiAction({
      title,
      message: "当前重答草稿会随原题或训练重点切换而清空。确认继续吗？",
      confirmText: "继续切换",
      danger: true,
    });
  }

  function rootDraftText() {
    return document.querySelector("[data-training-draft]")?.value || "";
  }

  async function checkTrainingAttempt(crossId, cycleId, attemptId) {
    if (!attemptId || checkingAttempts.has(attemptId)) return;
    // 只替换对应版本的反馈区，保留正在编辑的草稿和验证选择。
    function updateFeedback(feedback, error = "") {
      const current = state.crossResult;
      if (current?.meta?.session_id !== crossId) return;
      const cycle = current.training_state?.cycles?.find((item) => item.cycle_id === cycleId);
      const attempt = cycle?.practice_attempts?.find((item) => item.attempt_id === attemptId);
      if (!attempt) return;
      if (feedback) attempt.feedback = feedback;
      const root = document.getElementById("cross-insight-result");
      if (!crossResultViewIsCurrent(root, current)) return;
      const panel = [...root.querySelectorAll("[data-attempt-feedback]")]
        .find((node) => node.dataset.attemptFeedback === attemptId);
      if (panel) panel.innerHTML = feedbackContent(attempt, error);
    }
    checkingAttempts.add(attemptId);
    updateFeedback();
    let feedback = null;
    let failure = "";
    try {
      const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/feedback`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cycle_id: cycleId, attempt_id: attemptId }),
      });
      if (payload.cycle_id !== cycleId || payload.attempt_id !== attemptId || !payload.feedback) {
        throw new Error("未收到本版重答的反馈，请重试。");
      }
      feedback = payload.feedback;
    } catch (error) {
      failure = error.message || "重答已保存，反馈暂时不可用。";
    } finally {
      checkingAttempts.delete(attemptId);
      updateFeedback(feedback, failure);
    }
  }

  function bindCrossTraining(root, result) {
    const crossId = result.meta?.session_id;
    if (!crossId) return;
    const isCurrent = () => crossResultViewIsCurrent(root, result);
    const cycle = activeTrainingCycle(result);
    const displayedCycle = cycle || latestTrainingCycle(result);
    root.querySelectorAll("[data-attempt-feedback]").forEach((panel) => {
      panel.onclick = (event) => {
        if (displayedCycle && isCurrent() && event.target.closest("[data-check-answer]")) {
          checkTrainingAttempt(crossId, displayedCycle.cycle_id, panel.dataset.attemptFeedback);
        }
      };
    });

    root.querySelectorAll("[data-training-focus]").forEach((button) => {
      button.onclick = async () => {
        const candidateId = button.dataset.trainingFocus;
        if (!candidateId || button.disabled || !isCurrent()) return;
        button.disabled = true;
        if (!(await confirmDiscardDraftBeforeSwitch(cycle, "切换训练重点？"))) {
          if (button.isConnected && isCurrent()) button.disabled = false;
          return;
        }
        if (!isCurrent()) return;
        if (!(await flushCrossDraft())) {
          if (button.isConnected && isCurrent()) button.disabled = false;
          return;
        }
        if (!isCurrent()) return;
        const select = async (confirmEnd) => api(`/cross-review/${encodeURIComponent(crossId)}/training/focus`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            candidate_id: candidateId,
            confirm_end_current: !!confirmEnd,
          }),
        });
        try {
          let payload;
          try {
            payload = await select(false);
          } catch (error) {
            if (error.status !== 409) throw error;
            if (!isCurrent()) return;
            const confirmed = await confirmUiAction({
              title: "结束当前训练循环？",
              message: "当前训练已有完成的重答。切换训练重点会结束这一轮训练，并保留历史重答与验证记录。",
              confirmText: "结束并切换",
              danger: true,
            });
            if (!confirmed || !isCurrent()) {
              if (button.isConnected && isCurrent()) button.disabled = false;
              return;
            }
            payload = await select(true);
          }
          if (!isCurrent()) return;
          mergeTrainingPayload(result, payload);
          paintCrossResult(result, root, button);
          refreshSessionListAfterTraining();
        } catch (error) {
          if (isCurrent()) toast(error.message || "选择训练重点失败", "error");
          if (button.isConnected && isCurrent()) button.disabled = false;
        }
      };
    });

    root.querySelectorAll("[data-training-evidence]").forEach((button) => {
      button.onclick = async () => {
        if (!cycle || button.disabled || !isCurrent()) return;
        button.disabled = true;
        if (cycle.selected_evidence_id && cycle.selected_evidence_id !== button.dataset.trainingEvidence) {
          if (!(await confirmDiscardDraftBeforeSwitch(cycle, "切换原题？"))) {
            if (button.isConnected && isCurrent()) button.disabled = false;
            return;
          }
        }
        if (!isCurrent()) return;
        if (!(await flushCrossDraft())) {
          if (button.isConnected && isCurrent()) button.disabled = false;
          return;
        }
        if (!isCurrent()) return;
        try {
          const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/evidence`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ cycle_id: cycle.cycle_id, evidence_id: button.dataset.trainingEvidence }),
          });
          if (!isCurrent()) return;
          mergeTrainingPayload(result, payload);
          paintCrossResult(result, root, button);
          refreshSessionListAfterTraining();
        } catch (error) {
          if (isCurrent()) toast(error.message || "选择原题失败", "error");
          if (button.isConnected && isCurrent()) button.disabled = false;
        }
      };
    });

    const textarea = root.querySelector("[data-training-draft]");
    const completeButton = root.querySelector("[data-training-complete]");
    if (textarea && completeButton && cycle) {
      let timer = null;
      let lastSaved = textarea.value;
      let pendingSave = Promise.resolve(true);
      let stopped = false;
      const initialCycle = (result.training_state?.cycles || [])
        .find((item) => item.cycle_id === cycle.cycle_id) || cycle;
      const initialAttempt = (initialCycle.practice_attempts || [])
        .find((item) => item.attempt_id === initialCycle.active_attempt_id) || null;
      let currentEvidenceId = initialCycle.selected_evidence_id || "";
      let currentAttemptId = initialAttempt?.attempt_id || "";
      let baseUpdatedAt = initialAttempt?.updated_at || "";
      const saveStatus = root.querySelector("[data-training-save-status]");
      const retrySaveButton = root.querySelector("[data-retry-save]");
      let saveRetryMode = "";
      const setSaveStatus = (text, stateName = "pending", retryMode = "") => {
        if (saveStatus) {
          saveStatus.textContent = text;
          saveStatus.dataset.state = stateName;
          saveStatus.classList.toggle("is-error", stateName === "error");
        }
        saveRetryMode = retryMode;
        if (retrySaveButton) {
          retrySaveButton.hidden = !retryMode;
          retrySaveButton.disabled = false;
          retrySaveButton.textContent = retryMode === "reload" ? "重新加载" : "重试保存";
        }
      };
      const syncDraftCursor = (trainingState, fallbackEvidenceId = currentEvidenceId) => {
        const activeId = trainingState?.active_cycle_id;
        const currentCycle = (trainingState?.cycles || []).find((item) => item.cycle_id === activeId) ||
          (trainingState?.cycles || []).find((item) => item.cycle_id === cycle.cycle_id);
        currentEvidenceId = currentCycle?.selected_evidence_id || fallbackEvidenceId || "";
        const attempt = (currentCycle?.practice_attempts || [])
          .find((item) => item.attempt_id === currentCycle?.active_attempt_id) || null;
        currentAttemptId = attempt?.attempt_id || "";
        baseUpdatedAt = attempt?.updated_at || "";
      };
      const cleanup = () => {
        stopped = true;
        clearTimeout(timer);
        timer = null;
        if (state.crossDraftCleanup === cleanup) state.crossDraftCleanup = null;
        if (state.crossDraftFlush === flush) state.crossDraftFlush = null;
      };
      state.crossDraftCleanup = cleanup;
      const saveDraft = (savingLabel = "正在保存草稿…") => {
        const text = textarea.value;
        const run = async () => {
          if (stopped || !isCurrent()) return false;
          setSaveStatus(savingLabel, "saving");
          const evidenceId = currentEvidenceId;
          const attemptId = currentAttemptId;
          const baseUpdated = baseUpdatedAt;
          try {
            const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/draft`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                cycle_id: cycle.cycle_id,
                answer_text: text,
                evidence_id: evidenceId || null,
                attempt_id: attemptId || null,
                base_updated_at: baseUpdated || null,
              }),
            });
            if (stopped || !textarea.isConnected || !isCurrent()) return false;
            mergeTrainingPayload(result, payload);
            syncDraftCursor(payload.training_state, evidenceId);
            lastSaved = text;
            if (textarea.isConnected) {
              setSaveStatus(`已保存 ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`, "saved");
            }
            return true;
          } catch (error) {
            if (stopped || !textarea.isConnected || !isCurrent()) return false;
            if (error.status === 409) {
              cleanup();
              completeButton.disabled = true;
              setSaveStatus("原题或草稿已变化，请重新加载后继续。", "error", "reload");
              return false;
            }
            if (textarea.isConnected) setSaveStatus(`草稿保存失败：${error.message || "请重试"}`, "error", "save");
            return false;
          }
        };
        pendingSave = pendingSave.then(run, run);
        return pendingSave;
      };
      const flush = async () => {
        if (stopped) return false;
        clearTimeout(timer);
        timer = null;
        if (textarea.value !== lastSaved) {
          const ok = await saveDraft();
          if (!ok) return false;
        } else {
          const ok = await pendingSave;
          if (!ok) return false;
        }
        return true;
      };
      state.crossDraftFlush = flush;
      if (retrySaveButton) {
        retrySaveButton.onclick = async () => {
          retrySaveButton.disabled = true;
          if (saveRetryMode === "reload") {
            try {
              const { result: fresh } = await api(`/cross-review/${encodeURIComponent(crossId)}`);
              if (isCurrent()) paintCrossResult(fresh, root);
            } catch (error) {
              if (isCurrent()) setSaveStatus(`重新加载失败：${error.message || "请稍后重试"}`, "error", "reload");
            }
            return;
          }
          const saved = await saveDraft();
          if (!saved && retrySaveButton.isConnected) retrySaveButton.disabled = false;
        };
      }
      textarea.addEventListener("input", () => {
        if (stopped) {
          completeButton.disabled = true;
          setSaveStatus("原题或草稿已变化，请重新加载后继续。", "error", "reload");
          return;
        }
        completeButton.disabled = !textarea.value.trim();
        setSaveStatus("正在等待自动保存…", "pending");
        clearTimeout(timer);
        timer = setTimeout(saveDraft, 700);
      });
      textarea.addEventListener("blur", () => {
        if (stopped) return;
        clearTimeout(timer);
        if (textarea.value !== lastSaved) saveDraft();
      });
      completeButton.onclick = async () => {
        if (stopped || !isCurrent()) {
          setSaveStatus("原题或草稿已变化，请重新加载后继续。", "error", "reload");
          return;
        }
        if (!textarea.value.trim()) {
          setSaveStatus("重答内容不能为空。", "error");
          textarea.focus();
          return;
        }
        completeButton.disabled = true;
        const autoFeedback = root.querySelector("[data-auto-feedback]");
        const requestFeedback = autoFeedback.checked;
        autoFeedback.disabled = true;
        textarea.readOnly = true;
        clearTimeout(timer);
        const restoreCompleteFocus = () => {
          autoFeedback.disabled = false;
          textarea.readOnly = false;
          if (!isCurrent()) return;
          const active = document.activeElement;
          if (active && active !== document.body && active !== document.documentElement) return;
          if (completeButton.isConnected && !completeButton.disabled) {
            completeButton.focus({ preventScroll: true });
            return;
          }
          if (stopped && retrySaveButton?.isConnected && !retrySaveButton.hidden && !retrySaveButton.disabled) {
            retrySaveButton.focus({ preventScroll: true });
          }
        };
        const saved = await saveDraft("正在保存完成的回答…");
        if (!saved) {
          if (completeButton.isConnected && isCurrent()) completeButton.disabled = stopped;
          restoreCompleteFocus();
          return;
        }
        if (!isCurrent()) return;
        try {
          const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/complete`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ cycle_id: cycle.cycle_id }),
          });
          let targetPayload = null;
          let targetError = null;
          try {
            targetPayload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/targets?cycle_id=${encodeURIComponent(cycle.cycle_id)}`);
          } catch (error) {
            targetError = error;
          }
          if (!isCurrent()) return;
          mergeTrainingPayload(result, payload);
          if (targetPayload) {
            mergeTrainingPayload(result, targetPayload);
            state.crossTargetsError = null;
          } else {
            result.available_validation_targets = [];
            state.crossTargetsError = {
              crossId,
              cycleId: cycle.cycle_id,
              message: targetError?.message || "无法读取可验证的下一场复盘。",
            };
          }
          paintCrossResult(result, root, completeButton);
          if (requestFeedback) {
            checkTrainingAttempt(crossId, cycle.cycle_id, payload.active_attempt?.attempt_id);
          }
          refreshSessionListAfterTraining();
          if (targetError) toast("重答已完成，但验证场次加载失败，可重新加载", "error");
          else toast("重答已完成，等待下一场同方向复盘验证", "ok");
        } catch (error) {
          if (isCurrent()) toast(error.message || "完成重答失败", "error");
          if (completeButton.isConnected && isCurrent()) completeButton.disabled = false;
          restoreCompleteFocus();
        }
      };
    }

    const reanswerButton = root.querySelector("[data-start-reanswer]");
    if (reanswerButton && cycle) {
      reanswerButton.onclick = async () => {
        if (!isCurrent()) return;
        stopCrossDraftAutosave();
        const completed = (cycle.practice_attempts || [])
          .filter((attempt) => attempt.completed_at)
          .sort((a, b) => String(a.completed_at).localeCompare(String(b.completed_at)));
        const latest = completed.at(-1);
        if (!latest) return;
        reanswerButton.disabled = true;
        try {
          const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/draft`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              cycle_id: cycle.cycle_id,
              answer_text: latest.answer_text || "",
              evidence_id: cycle.selected_evidence_id || null,
              attempt_id: latest.attempt_id || null,
              base_updated_at: latest.updated_at || null,
            }),
          });
          if (!isCurrent()) return;
          mergeTrainingPayload(result, payload);
          paintCrossResult(result, root);
          refreshSessionListAfterTraining();
        } catch (error) {
          if (isCurrent()) toast(error.message || "无法开始再次重答", "error");
          if (reanswerButton.isConnected && isCurrent()) reanswerButton.disabled = false;
        }
      };
    }

    const retryTargetsButton = root.querySelector("[data-retry-targets]");
    if (retryTargetsButton && cycle) {
      retryTargetsButton.onclick = async () => {
        if (!isCurrent()) return;
        retryTargetsButton.disabled = true;
        try {
          const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/targets?cycle_id=${encodeURIComponent(cycle.cycle_id)}`);
          if (!isCurrent()) return;
          mergeTrainingPayload(result, payload);
          state.crossTargetsError = null;
          paintCrossResult(result, root);
          refreshSessionListAfterTraining();
        } catch (error) {
          if (!isCurrent()) return;
          state.crossTargetsError = {
            crossId,
            cycleId: cycle.cycle_id,
            message: error.message || "无法读取可验证的下一场复盘。",
          };
          paintCrossResult(result, root);
        }
      };
    }

    const validationButton = root.querySelector("#training-start-validation");
    const validationErrorPanel = root.querySelector("#training-validation-error");
    const validationErrorMessage = root.querySelector("[data-training-error-message]");
    const retryValidationButton = root.querySelector("[data-retry-validation]");
    const rememberValidationError = (message, targetSessionId = "") => {
      state.crossTrainingError = {
        crossId,
        cycleId: cycle?.cycle_id || "",
        message,
        targetSessionId,
      };
      validationErrorPanel?.removeAttribute("hidden");
      if (validationErrorMessage) validationErrorMessage.textContent = message;
      if (retryValidationButton) retryValidationButton.disabled = false;
    };
    const clearValidationError = () => {
      state.crossTrainingError = null;
      validationErrorPanel?.setAttribute("hidden", "");
      if (validationErrorMessage) validationErrorMessage.textContent = "";
    };
    const targetRadios = root.querySelectorAll('input[name^="training-target-"]');
    targetRadios.forEach((radio) => {
      radio.onchange = () => {
        if (validationButton) validationButton.disabled = !radio.checked;
      };
    });

    const runValidation = async () => {
      if (!isCurrent()) return;
      const selected = root.querySelector('input[name^="training-target-"]:checked');
      if (!selected) {
        toast("请先选择一场下一场复盘", "error");
        return;
      }
      const targetSessionId = selected.value;
      const target = result.available_validation_targets?.find((item) => item.session_id === targetSessionId);
      const confirmTime = !!target?.needs_time_confirmation;
      if (confirmTime) {
        const confirmed = await confirmUiAction({
          title: "确认面试发生时间",
          message: `请确认「${target.title || targetSessionId}」的实际面试发生在本版重答完成之后。`,
          confirmText: "在重答之后，开始验证",
        });
        if (!confirmed || !isCurrent() || !selected.isConnected || !selected.checked) return;
      }
      clearValidationError();
      validationButton.disabled = true;
      targetRadios.forEach((radio) => { radio.disabled = true; });
      const progress = root.querySelector("#training-validation-progress");
      const wait = root.querySelector("#training-validation-wait");
      const started = Date.now();
      let stage = { label: "正在准备验证…", hint: "只读取目标复盘的原回答作为证据。" };
      const paint = () => {
        if (wait?.isConnected) paintWait(wait, { ...stage, started });
      };
      progress?.classList.add("visible");
      paint();
      const timer = setInterval(paint, 1000);
      const labels = {
        prepare: "正在准备训练重点与重答内容…",
        evidence: "正在读取下一场原题与原回答…",
        validate: "正在核对可追溯的原话证据…",
        save: "正在保存验证结果…",
      };
      let completed = null;
      let failed = false;
      let failureMessage = "";
      try {
        const response = await activationFetch(
          `${API}/cross-review/${encodeURIComponent(crossId)}/training/validate/stream`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              cycle_id: cycle.cycle_id,
              target_session_id: targetSessionId,
              confirm_after_practice: confirmTime,
            }),
          },
        );
        await readEventStream(response, (chunk) => {
          const event = parseSseChunk(chunk);
          if (event?.type === "error") throw new Error(event.message || "验证失败");
          if (event?.type === "done") completed = event.result;
          if (event?.type !== "progress") return;
          stage = { label: labels[event.stage] || "正在验证下一场复盘…" };
          paint();
        });
        if (!completed) throw new Error("验证进度连接已断开。");
        if (!isCurrent()) return;
        mergeTrainingPayload(result, completed);
        state.crossTrainingError = null;
        paintCrossResult(result, root);
        refreshSessionListAfterTraining();
        const outcome = validationOutcomeLabel(completed.validation?.outcome);
        toast(`验证完成：${outcome}`, "ok");
      } catch (error) {
        if (!isCurrent()) return;
        failed = true;
        failureMessage = error.message || "验证失败，状态已保留，可重试。";
        rememberValidationError(failureMessage, targetSessionId);
        if (wait?.isConnected) {
          paintWait(wait, {
            label: "验证未完成",
            hint: `${failureMessage} 状态已保留，可在下方重新验证。`,
            phase: "error",
          });
        }
        try {
          const { result: fresh } = await api(`/cross-review/${encodeURIComponent(crossId)}`);
          if (isCurrent()) paintCrossResult(fresh, root);
        } catch {}
        if (isCurrent()) toast(failureMessage, "error");
      } finally {
        clearInterval(timer);
        targetRadios.forEach((radio) => { radio.disabled = false; });
        if (failed && validationButton.isConnected) validationButton.disabled = false;
        if (!failed && progress?.isConnected) progress.classList.remove("visible");
      }
    };

    if (validationButton && cycle) validationButton.onclick = runValidation;
    if (retryValidationButton && cycle) {
      retryValidationButton.onclick = () => {
        if (!isCurrent()) return;
        const stored = state.crossTrainingError;
        if (!stored || stored.crossId !== crossId || stored.cycleId !== cycle.cycle_id) return;
        const radio = [...root.querySelectorAll("input[data-training-target]")]
          .find((input) => input.dataset.trainingTarget === stored.targetSessionId);
        if (!radio) {
          rememberValidationError("目标场次已不可用，请重新选择一场符合条件的复盘。");
          return;
        }
        radio.checked = true;
        if (validationButton) validationButton.disabled = false;
        runValidation();
      };
    }

    const endButton = root.querySelector("[data-end-training]");
    if (endButton && cycle) {
      endButton.onclick = async () => {
        if (!isCurrent()) return;
        if (!(await flushCrossDraft())) return;
        if (!isCurrent()) return;
        const confirmed = await confirmUiAction({
          title: "结束本轮训练？",
          message: "已保存的重答和验证历史会保留，之后可以选择新的训练重点开始下一轮。",
          confirmText: "结束本轮",
          danger: true,
        });
        if (!confirmed || !isCurrent()) return;
        stopCrossDraftAutosave();
        endButton.disabled = true;
        try {
          const payload = await api(`/cross-review/${encodeURIComponent(crossId)}/training/end`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ cycle_id: cycle.cycle_id }),
          });
          if (!isCurrent()) return;
          mergeTrainingPayload(result, payload);
          result.available_validation_targets = [];
          state.crossTargetsError = null;
          paintCrossResult(result, root);
          refreshSessionListAfterTraining();
          toast("本轮训练已结束", "ok");
        } catch (error) {
          if (isCurrent()) toast(error.message || "结束训练失败", "error");
          if (endButton.isConnected && isCurrent()) endButton.disabled = false;
        }
      };
    }
  }

  function confirmUiAction({ title, message, confirmText = "确认", danger = false }) {
    return new Promise((resolve) => {
      document.getElementById("ui-confirm-dialog")?.remove();
      const backdrop = document.createElement("div");
      backdrop.id = "ui-confirm-dialog";
      backdrop.className = "modal-backdrop";
      backdrop.innerHTML = `
        <div class="modal-card" role="alertdialog" aria-modal="true"
          aria-labelledby="ui-confirm-title" aria-describedby="ui-confirm-message">
          <h3 id="ui-confirm-title"></h3>
          <p class="hint" id="ui-confirm-message"></p>
          <div class="modal-actions">
            <button type="button" class="btn-ghost" id="ui-confirm-cancel">取消</button>
            <button type="button" class="${danger ? "btn-danger" : "btn-primary"}" id="ui-confirm-ok"></button>
          </div>
        </div>`;
      backdrop.querySelector("#ui-confirm-title").textContent = title || "请确认";
      backdrop.querySelector("#ui-confirm-message").textContent = message || "";
      backdrop.querySelector("#ui-confirm-ok").textContent = confirmText;
      document.body.appendChild(backdrop);
      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        backdrop.remove();
        resolve(value);
      };
      backdrop.querySelector("#ui-confirm-cancel").onclick = () => finish(false);
      backdrop.querySelector("#ui-confirm-ok").onclick = () => finish(true);
      backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) finish(false);
      });
      backdrop.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          finish(false);
        }
      });
      requestAnimationFrame(() => backdrop.querySelector("#ui-confirm-cancel").focus());
    });
  }

  function directionKeyForSource(source) {
    const position = String(source?.position || "").trim().replace(/\s+/g, " ").toLocaleLowerCase();
    return source?.direction_key || position;
  }

  function crossSourceMetadata(source) {
    if (!source) return "";
    const memory = source.kind === "memory" ? `<span class="memory-badge">凭记忆</span>` : "";
    const fields = [
      ["公司", source.company],
      ["轮次", source.interview_round],
      source.interview_date ? ["面试日期", source.interview_date] : ["复盘时间", formatTime(source.created_at)],
      ["结果", source.interview_result && interviewResultLabel(source.interview_result)],
    ];
    return memory + fields.filter(([, value]) => value && value !== "未补充")
      .map(([label, value]) => `<span><b>${label}</b> ${escapeHtml(value)}</span>`).join("");
  }

  async function openCrossInsights(selection) {
    if (!(await flushCrossDraft())) return;
    stopWatchProgress();
    stopCrossDraftAutosave();
    state.activeId = null;
    state.live = null;
    state.detail = null;
    state.crossResult = null;
    renderSessionList();
    closeSidebarOnMobile();
    els.topbarTitle.textContent = "跨场复盘";
    els.topbarActions.innerHTML = "";
    els.workspace.innerHTML = `<section class="panel insight-panel" id="cross-insight">
      <form id="cross-insight-form">
        <div class="cross-selection-toolbar">
          <label for="cross-direction-select">求职方向</label>
          <select id="cross-direction-select" aria-describedby="cross-direction-summary"></select>
          <span id="cross-direction-summary" class="insight-muted">加载中…</span>
        </div>
        <section class="cross-selection-basket" aria-labelledby="cross-basket-title">
          <div class="cross-basket-head">
            <h3 id="cross-basket-title" tabindex="-1">已选场次篮</h3>
            <span id="cross-basket-summary" role="status" aria-live="polite">已选 0 场 · 涉及 0 个方向</span>
          </div>
          <div class="cross-selected-tags" id="cross-selected-tags"></div>
        </section>
        <div class="cross-mixed-warning" id="cross-mixed-warning" role="alert" hidden>
          所选场次包含不同求职方向，方向和场次覆盖将分别统计。生成前需要再次确认。
        </div>
        <div class="cross-mixed-warning" id="cross-duplicate-warning" role="alert" hidden></div>
        <fieldset>
          <legend>选择至少两场已完成的面试</legend>
          <div id="cross-insight-sources">
            <div class="cross-loading-state" role="status" aria-live="polite">
              <span class="cross-loading-pulse" aria-hidden="true"></span>
              <span><strong>正在加载可选场次</strong><small>正在读取已完成复盘与最近一次跨场结果…</small></span>
            </div>
          </div>
        </fieldset>
        <div class="cross-insight-actions">
          <div class="cross-submit-row">
            <button type="submit" class="btn-primary" disabled>生成跨场总结</button>
            <p class="cross-selection-summary" id="cross-selection-summary" role="status" aria-live="polite">至少选择两场已完成的真实面试复盘。</p>
          </div>
          <button type="button" class="btn-secondary" id="cross-insight-latest" hidden>查看最近一次结果</button>
        </div>
        <p role="status" aria-live="polite" id="cross-insight-status"></p>
        <div class="progress-panel" id="cross-insight-progress">
          <div id="cross-insight-wait"></div>
        </div>
      </form>
    </section>`;
    const form = document.getElementById("cross-insight-form");
    const list = document.getElementById("cross-insight-sources");
    const note = document.getElementById("cross-insight-status");
    const latest = document.getElementById("cross-insight-latest");
    const progressPanel = document.getElementById("cross-insight-progress");
    const wait = document.getElementById("cross-insight-wait");
    const submit = form.querySelector('button[type="submit"]');
    const directionSelect = document.getElementById("cross-direction-select");
    const directionSummary = document.getElementById("cross-direction-summary");
    const selectionSummary = document.getElementById("cross-selection-summary");
    const basketSummary = document.getElementById("cross-basket-summary");
    const selectedTags = document.getElementById("cross-selected-tags");
    const basketTitle = document.getElementById("cross-basket-title");
    const mixedWarning = document.getElementById("cross-mixed-warning");
    const duplicateWarning = document.getElementById("cross-duplicate-warning");
    els.workspace.scrollTop = 0;
    const initialSelection = Array.isArray(selection)
      ? selection
      : selection?.sessionIds || selection?.session_ids || [];
    const selectedIds = new Set(initialSelection.slice(0, 20));
    const initialSelectionClipped = initialSelection.length > 20;
    const requestedDirection = typeof selection === "object" && selection
      ? selection.directionKey
      : state.crossDirectionKey;
    let sources = [];
    let currentDirection = requestedDirection;
    let sourcesReady = false;
    let sourcesLoadingFailed = false;
    let latestResultAvailable = false;
    const sourceMap = new Map();

    function selectedDirections() {
      return new Set([...selectedIds].map((id) => directionKeyForSource(sourceMap.get(id))).filter(Boolean));
    }

    function duplicateNames() {
      const groups = new Map();
      for (const id of selectedIds) {
        const source = sourceMap.get(id);
        if (!source?.duplicate_group) continue;
        const title = source.title || id;
        const previous = groups.get(source.duplicate_group);
        if (previous) return `「${previous}」和「${title}」的面试原文相同，请只保留一个版本。`;
        groups.set(source.duplicate_group, title);
      }
      return "";
    }

    function renderSelectedTags() {
      if (!selectedTags) return;
      const busy = form.dataset.busy === "true";
      selectedTags.setAttribute("aria-busy", String(busy));
      selectedTags.classList.toggle("is-busy", busy);
      const tags = [...selectedIds].map((id) => {
        const source = sourceMap.get(id);
        const title = source?.title || source?.session_id || id;
        const direction = source ? (source.position || directionKeyForSource(source) || "未补充") : "方向加载中";
        return { id, title, direction };
      });
      selectedTags.innerHTML = tags.length ? tags.map((tag) => `
        <span class="cross-selected-tag">
          <span><strong>${escapeHtml(tag.title)}</strong><small>${escapeHtml(tag.direction)}</small></span>
          <button type="button" data-remove-selected="${escapeHtml(tag.id)}"
            aria-label="移除场次 ${escapeHtml(tag.title)}" ${busy ? "disabled" : ""}>移除</button>
        </span>`).join("") : '<p class="insight-muted">暂未选择场次。可从下方按方向勾选。</p>';
      selectedTags.querySelectorAll("[data-remove-selected]").forEach((button) => {
        button.onclick = () => {
          if (form.dataset.busy === "true") return;
          const id = button.dataset.removeSelected;
          if (!selectedIds.has(id)) return;
          const ids = [...selectedIds];
          const index = ids.indexOf(id);
          selectedIds.delete(id);
          if (!sourcesReady || sourcesLoadingFailed) updateSelectionState();
          else renderSourceCards();
          requestAnimationFrame(() => {
            const removeButtons = [...selectedTags.querySelectorAll("[data-remove-selected]")];
            const next = removeButtons[Math.min(Math.max(index, 0), removeButtons.length - 1)];
            (next || basketTitle)?.focus({ preventScroll: true });
          });
        };
      });
    }

    function updateSelectionState() {
      const count = selectedIds.size;
      const directions = selectedDirections();
      const busy = form.dataset.busy === "true";
      const duplicate = duplicateNames();
      duplicateWarning.textContent = duplicate;
      duplicateWarning.hidden = !duplicate;
      if (basketSummary) basketSummary.textContent = `已选 ${count} 场 · 涉及 ${directions.size} 个方向`;
      selectionSummary.textContent = busy
        ? "正在生成跨场总结，所选场次保持不变。"
        : sourcesLoadingFailed
          ? "场次加载失败，暂时不能生成。"
          : count < 2
            ? `还需选择 ${2 - count} 场；当前已选 ${count} 场。`
            : count >= 20
              ? "已选 20 场（上限），可以生成。"
              : `已选 ${count} 场 · ${directions.size} 个方向，可以生成。`;
      mixedWarning.hidden = directions.size <= 1;
      mixedWarning.textContent = directions.size === count
        ? "每个方向仅选了一场，只能分方向查看提问和单场观察。要发现重复短板，请在同一方向至少选两场。"
        : "已选多个方向，将分别统计。只选一场的方向无法形成重复训练重点。";
      if (duplicate) selectionSummary.textContent = "请移除重复的面试记录。";
      submit.disabled = busy || !sourcesReady || sourcesLoadingFailed || !!duplicate || count < 2 || form.querySelector("fieldset").disabled;
      latest.disabled = busy || !latestResultAvailable;
      renderSelectedTags();
    }

    function renderSourceCards() {
      const visible = sources.filter((source) => directionKeyForSource(source) === currentDirection);
      list.innerHTML = visible.map((source) => {
        return `<label class="insight-source cross-source-card">
          <input type="checkbox" value="${escapeHtml(source.session_id)}" ${selectedIds.has(source.session_id) ? "checked" : ""}
            ${!selectedIds.has(source.session_id) && (source.source_unreadable || selectedIds.size >= 20) ? "disabled" : ""}>
          <span class="cross-source-copy">
            <strong>${source.kind === "memory" ? `<span class="memory-badge">凭记忆</span>` : ""}${escapeHtml(source.title || source.session_id)}</strong>
            <span class="cross-source-position">${escapeHtml(source.position || "未补充")}</span>
            <span class="cross-source-meta">${crossSourceMetadata(source)}
              ${source.source_unreadable ? '<span class="cross-duplicate">面试原文无法读取，请检查文件和权限后重试</span>' : ""}
              ${source.duplicate_group ? '<span class="cross-duplicate">同一场面试有多个版本</span>' : ""}
            </span>
          </span>
        </label>`;
      }).join("") || `<p class="insight-muted">这个方向下还没有已完成的真实面试复盘。</p>`;
      updateSelectionState();
    }

    function paintDirectionOptions(directions) {
      directionSelect.innerHTML = directions.map((direction) =>
        `<option value="${escapeHtml(direction.direction_key)}">${escapeHtml(direction.position || direction.direction_key)} · ${direction.session_count} 场</option>`
      ).join("");
      if (!directions.some((direction) => direction.direction_key === currentDirection)) {
        currentDirection = directions[0]?.direction_key || "";
      }
      directionSelect.value = currentDirection || "";
      state.crossDirectionKey = currentDirection || null;
      const current = directions.find((direction) => direction.direction_key === currentDirection);
      directionSummary.textContent = current
        ? `${current.position || current.direction_key} · 已完成 ${current.session_count} 场`
        : "暂无已完成复盘";
    }

    latest.onclick = async () => {
      if (form.dataset.busy === "true" || !latestResultAvailable || latest.disabled) return;
      latest.disabled = true;
      try {
        const { result: saved } = await api("/cross-review");
        if (!form.isConnected) return;
        if (saved) {
          state.historyKind = "cross";
          openCrossInsightResult(saved, {
            sessionIds: [...selectedIds],
            directionKey: currentDirection,
          });
        } else {
          latestResultAvailable = false;
          latest.hidden = true;
          note.textContent = "没有可查看的跨场总结。";
        }
      } catch (error) {
        if (form.isConnected) note.textContent = error.message;
      } finally {
        if (form.isConnected) updateSelectionState();
      }
    };

    function setSelectionBusy(busy) {
      if (busy) form.dataset.busy = "true";
      else delete form.dataset.busy;
      const fieldset = form.querySelector("fieldset");
      fieldset.disabled = busy;
      directionSelect.disabled = busy;
      if (busy) submit.disabled = true;
      updateSelectionState();
    }

    async function submitSelection(event) {
      event.preventDefault();
      if (form.dataset.busy === "true") return;
      if (!sourcesReady) {
        if (form.isConnected && !sourcesLoadingFailed) note.textContent = "可选场次仍在加载，请稍候。";
        return;
      }
      const fieldset = form.querySelector("fieldset");
      if (fieldset.disabled) return;
      const sessionIds = [...selectedIds];
      const directionCount = selectedDirections().size;
      if (sessionIds.length < 2 || duplicateNames()) return;

      setSelectionBusy(true);
      let startDelay = null;
      let timer = null;
      let failed = false;
      try {
        if (directionCount > 1) {
          const confirmed = await confirmUiAction({
            title: "确认混合方向生成？",
            message: mixedWarning.textContent,
            confirmText: "确认生成",
          });
          if (!confirmed || !form.isConnected) return;
        }
        note.textContent = "";
        const started = Date.now();
        let stage = { label: "正在启动跨场总结…" };
        const hint = directionCount === sessionIds.length
          ? "将按方向分别展示提问倾向和单场观察。"
          : "完成后可查看常问主题、回答表现和下一场准备建议。";
        const paint = () => {
          if (form.isConnected) paintWait(wait, { ...stage, started, hint });
        };
        startDelay = setTimeout(() => {
          progressPanel.classList.add("visible");
          paint();
        }, 200);
        timer = setInterval(paint, 1000);
        let generated;
        const response = await activationFetch(`${API}/cross-review/stream`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session_ids: sessionIds,
            confirm_mixed_directions: directionCount > 1,
          }),
        });
        await readEventStream(response, (chunk) => {
          const event = parseSseChunk(chunk);
          if (event?.type === "error") throw new Error(event.message);
          if (event?.type === "done") generated = event.result;
          if (event?.type !== "progress") return;
          const labels = {
            sources: `正在准备各场题型统计 · 已就绪 ${event.ready} / ${event.total} 场`,
            aggregate: "正在汇总跨场提问倾向…",
            training: "正在比较原回答并生成训练建议…",
            save: "正在保存跨场总结…",
          };
          stage = {
            label: labels[event.stage] || "正在生成跨场总结…",
            progress: event.stage === "sources" ? { count: event.ready, total: event.total } : undefined,
          };
          paint();
        });
        if (!generated) throw new Error("生成进度连接已断开。可查看最近一次结果，或在此重试。");
        state.sessions = [generated.meta, ...state.sessions.filter(
          (entry) => entry.session_id !== generated.meta.session_id,
        )];
        if (form.isConnected) {
          state.historyKind = "cross";
          openCrossInsightResult(generated, { sessionIds, directionKey: currentDirection });
        } else {
          renderSessionList();
        }
      } catch (error) {
        failed = true;
        if (form.isConnected) {
          progressPanel.classList.add("visible");
          paintWait(wait, { label: error.message, hint: "已保留所选场次，可以重新生成。", phase: "error" });
        }
      } finally {
        if (startDelay) clearTimeout(startDelay);
        if (timer) clearInterval(timer);
        if (form.isConnected) {
          if (!failed) progressPanel.classList.remove("visible");
          delete form.dataset.busy;
          fieldset.disabled = false;
          directionSelect.disabled = false;
          updateSelectionState();
        }
      }
    }
    form.onsubmit = submitSelection;

    try {
      const [sourceData, { result }] = await Promise.all([
        api("/cross-review/sources"), api("/cross-review"),
      ]);
      if (!form.isConnected) return;
      sources = sourceData.sources || [];
      sourceData.sources?.forEach((source) => sourceMap.set(source.session_id, source));
      for (const id of selectedIds) {
        if (!sourceMap.has(id)) selectedIds.delete(id);
      }
      const directions = sourceData.directions || [];
      if (requestedDirection && directions.some((direction) => direction.direction_key === requestedDirection)) {
        currentDirection = requestedDirection;
      } else if (!selectedIds.size) {
        currentDirection = sourceData.default_direction_key || directions[0]?.direction_key || "";
      } else {
        currentDirection = directionKeyForSource(sourceMap.get([...selectedIds][0]));
      }
      sourcesReady = true;
      sourcesLoadingFailed = false;
      paintDirectionOptions(directions);
      renderSourceCards();
      if (initialSelectionClipped) note.textContent = "旧结果包含超过 20 场，已保留前 20 场；请取消多余场次后再生成。";
      else if (!sources.length) note.textContent = "还没有已完成的真实面试复盘，请先新建并完成复盘。";
      else if (sources.length === 1) note.textContent = "再完成一场面试复盘就可以生成跨场总结。";

      directionSelect.onchange = () => {
        currentDirection = directionSelect.value;
        state.crossDirectionKey = currentDirection || null;
        const current = directions.find((direction) => direction.direction_key === currentDirection);
        directionSummary.textContent = current
          ? `${current.position || current.direction_key} · 已完成 ${current.session_count} 场`
          : "暂无已完成复盘";
        renderSourceCards();
      };
      list.addEventListener("change", (event) => {
        const input = event.target.closest('input[type="checkbox"]');
        if (!input) return;
        if (form.dataset.busy === "true") {
          input.checked = selectedIds.has(input.value);
          return;
        }
        if (input.checked && !selectedIds.has(input.value) && selectedIds.size >= 20) {
          input.checked = false;
          note.textContent = "跨场复盘最多选择 20 场，请先取消一场再继续。";
          return;
        }
        if (input.checked) selectedIds.add(input.value);
        else selectedIds.delete(input.value);
        const value = input.value;
        renderSourceCards();
        requestAnimationFrame(() => {
          const replacement = [...list.querySelectorAll('input[type="checkbox"]')]
            .find((checkbox) => checkbox.value === value);
          replacement?.focus({ preventScroll: true });
        });
      });
      latestResultAvailable = !!result;
      latest.hidden = !latestResultAvailable;
      updateSelectionState();
    } catch (error) {
      sourcesReady = false;
      sourcesLoadingFailed = true;
      latestResultAvailable = false;
      latest.hidden = true;
      const message = error.message || "场次加载失败，请稍后重试。";
      list.innerHTML = `<div class="cross-inline-error" role="alert">
        <div><strong>场次加载失败</strong><p>${escapeHtml(message)}</p></div>
        <button type="button" class="btn-secondary" data-retry-sources>重新加载</button>
      </div>`;
      note.textContent = "未能读取已完成场次，已选内容仍会保留。";
      list.querySelector("[data-retry-sources]")?.addEventListener("click", () => {
        openCrossInsights({ sessionIds: [...selectedIds], directionKey: currentDirection });
      });
      updateSelectionState();
    }
  }

  function sessionInfoSummaryMarkup(vm) {
    const items = [
      ["公司", vm.company || "未补充"],
      ["轮次", vm.interviewRound || "未补充"],
      ["日期", vm.interviewDate || "未补充"],
      ["结果", interviewResultLabel(vm.interviewResult)],
    ];
    return `<div class="session-info-summary" aria-label="场次信息">
      ${items.map(([label, value]) => `<span><b>${label}</b>${escapeHtml(value)}</span>`).join("")}
    </div>`;
  }

  function openSessionInfoEditor(vm) {
    document.getElementById("session-info-editor")?.remove();
    const backdrop = document.createElement("div");
    backdrop.id = "session-info-editor";
    backdrop.className = "modal-backdrop";
    backdrop.innerHTML = `
      <form class="modal-card session-info-modal" role="dialog" aria-modal="true"
        aria-labelledby="session-info-title" aria-describedby="session-info-desc">
        <h3 id="session-info-title">场次信息</h3>
        <p class="hint" id="session-info-desc">只修改检索与跨场展示信息，不重新分析，也不改变已有报告。</p>
        <div class="session-info-grid">
          <div class="field-block">
            <label for="session-info-position">面试岗位 <span class="req">*</span></label>
            <input id="session-info-position" maxlength="100" required value="${escapeHtml(vm.position || "")}" />
          </div>
          <div class="field-block">
            <label for="session-info-company">公司</label>
            <input id="session-info-company" maxlength="100" autocomplete="organization"
              value="${escapeHtml(vm.company || "")}" placeholder="未补充" />
          </div>
          <div class="field-block">
            <label for="session-info-round">轮次</label>
            <input id="session-info-round" maxlength="30" value="${escapeHtml(vm.interviewRound || "")}"
              placeholder="例如：一面、HR 面、终面" />
          </div>
          <div class="field-block">
            <label for="session-info-date">面试日期</label>
            <input type="date" id="session-info-date" value="${escapeHtml(vm.interviewDate || "")}" />
          </div>
          <div class="field-block">
            <label for="session-info-result">面试结果</label>
            <select id="session-info-result">
              ${["", "passed", "failed", "pending", "undisclosed"].map((value) =>
                `<option value="${value}" ${(vm.interviewResult || "") === value ? "selected" : ""}>${interviewResultLabel(value)}</option>`
              ).join("")}
            </select>
          </div>
        </div>
        <p class="form-error" role="alert" id="session-info-error" hidden></p>
        <p class="hint" role="status" id="session-info-status"></p>
        <div class="modal-actions">
          <button type="button" class="btn-ghost" id="session-info-cancel">取消</button>
          <button type="submit" class="btn-primary" id="session-info-save">保存</button>
        </div>
      </form>`;
    document.body.appendChild(backdrop);
    const form = backdrop.querySelector("form");
    const error = backdrop.querySelector("#session-info-error");
    const status = backdrop.querySelector("#session-info-status");
    const save = backdrop.querySelector("#session-info-save");
    const cancel = backdrop.querySelector("#session-info-cancel");
    let saving = false;
    const close = () => {
      if (!saving) backdrop.remove();
    };
    cancel.onclick = close;
    backdrop.addEventListener("click", (event) => {
      if (event.target === backdrop) close();
    });
    backdrop.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !saving) {
        event.preventDefault();
        close();
      }
    });
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (saving) return;
      const position = backdrop.querySelector("#session-info-position").value.trim();
      const company = backdrop.querySelector("#session-info-company").value.trim();
      const interviewRound = backdrop.querySelector("#session-info-round").value.trim();
      const interviewDate = backdrop.querySelector("#session-info-date").value;
      const interviewResult = backdrop.querySelector("#session-info-result").value;
      if (!position) {
        error.hidden = false;
        error.textContent = "面试岗位不能为空。";
        backdrop.querySelector("#session-info-position").focus();
        return;
      }
      error.hidden = true;
      saving = true;
      save.disabled = true;
      status.textContent = "正在保存…";
      try {
        const updated = await api(`/sessions/${encodeURIComponent(vm.sessionId)}/session-info`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            position,
            company,
            interview_round: interviewRound,
            interview_date: interviewDate,
            interview_result: interviewResult,
          }),
        });
        if (state.detail?.meta?.session_id === vm.sessionId) {
          state.detail.meta = { ...state.detail.meta, ...updated };
        }
        state.sessions = state.sessions.map((item) =>
          item.session_id === vm.sessionId ? { ...item, ...updated } : item
        );
        saving = false;
        backdrop.remove();
        renderResultView();
        loadSessions().catch(() => {});
        toast("场次信息已保存", "ok");
      } catch (saveError) {
        saving = false;
        save.disabled = false;
        status.textContent = "";
        error.hidden = false;
        error.textContent = saveError.message || "保存失败，请保留内容后重试。";
      }
    };
    requestAnimationFrame(() => backdrop.querySelector("#session-info-position").focus());
  }


  function renderResultView() {
    const vm = getViewModel();
    if (!vm) return;

    els.topbarTitle.textContent = vm.title || "会话详情";
    els.topbarActions.innerHTML = `
      <button type="button" class="btn-secondary" id="act-download-report">下载报告</button>
      <details class="result-more">
        <summary class="btn-secondary">更多</summary>
        <div class="result-more-actions">
          <button type="button" id="act-session-info">场次信息</button>
          <button type="button" id="act-rename">重命名</button>
          <button type="button" class="result-more-remove" id="act-delete">删除</button>
        </div>
      </details>
    `;
    const more = els.topbarActions.querySelector(".result-more");
    const closeMore = () => {
      more.open = false;
      more.querySelector("summary").focus({ preventScroll: true });
    };
    more.onkeydown = (event) => {
      if (event.key === "Escape" && more.open) {
        event.preventDefault();
        closeMore();
      }
    };
    document.getElementById("act-session-info").onclick = () => {
      closeMore();
      openSessionInfoEditor(vm);
    };
    document.getElementById("act-rename").onclick = () => { closeMore(); renameActive(); };
    document.getElementById("act-delete").onclick = () => { closeMore(); deleteActive(); };
    document.getElementById("act-download-report").onclick = async () => {
      const selected = reportSections(vm.sessionId);
      const saveDesktop = window.pywebview?.api?.save_review_report;
      if (!vm.reviewMd) {
        toast("报告尚未生成", "error");
        return;
      }
      if (!selected.size && !confirm("未选择任何分析段落。下载的报告将保留题干和报告信息，继续下载吗？")) return;
      const markdown = selectReportMarkdown(vm.reviewMd, selected);
      if (saveDesktop) {
        try {
          const result = await saveDesktop(markdown);
          if (result.ok) toast("报告已保存", "ok");
          else if (!result.cancelled) toast(result.error || "报告保存失败", "error");
        } catch (error) {
          toast(error.message || "报告保存失败", "error");
        }
        return;
      }
      const blob = new Blob([markdown], { type: "text/markdown;charset=utf-8" });
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = "interview_review.md";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    };

    const completed = vm.completedCount || 0;
    const maxIdx = Math.max(0, completed - 1);
    if (state.qaIndex > maxIdx) state.qaIndex = maxIdx;

    const warnHtml = (vm.warnings || []).length
      ? `<div class="warnings"><strong>提示</strong><ul>${vm.warnings
          .slice(0, 6)
          .map((w) => `<li>${escapeHtml(w)}</li>`)
          .join("")}</ul></div>`
      : "";

    let body = "";
    if (state.tab === "per_qa") {
      body = renderPerQaBody(vm);
    } else if (state.tab === "insight") {
      body = `<section class="insight-panel single-topic-insight"><h2>本场提问重点</h2><div id="single-insight">正在读取总结…</div></section>`;
    } else if (state.tab === "report") {
      const selected = reportSections(vm.sessionId);
      const rendered = renderMarkdown(selectReportMarkdown(vm.reviewMd, selected) || "_报告生成中或尚未完成…_");
      const reportHtml = injectReportSectionCopyChrome(rendered);
      const { html: bodyHtml, items: tocItems } = buildReportToc(reportHtml);
      body = `
        <div class="report-layout">
          ${renderReportTocHtml(tocItems)}
          <div class="report-scroll" id="report-scroll">
            <fieldset id="report-sections" class="report-sections">
              <legend>报告内容</legend>
              ${REPORT_SECTIONS.map(([key, label]) =>
                `<label><input type="checkbox" value="${key}" ${selected.has(key) ? "checked" : ""}> ${label}</label>`
              ).join("")}
            </fieldset>
            <div class="markdown-body analysis-noselect" id="report-markdown">${bodyHtml}</div>
          </div>
        </div>`;
    } else if (state.tab === "free_ask") {
      body = renderFreeAskPanel(vm);
    } else if (state.tab === "extras") {
      body = renderExtrasBody(vm);
    } else {
      // 兼容旧 tab=jd
      state.tab = "extras";
      body = renderExtrasBody(vm);
    }

    const showAnalyzeControls = vm.analyzing && (state.live || vm.paused);
    const waiting = vm.analyzing
      ? `
      <div class="analysis-wait-row">
        <div class="progress-panel visible">
          <div id="progress-label" data-analysis-wait></div>
        </div>
        ${showAnalyzeControls && (state.live?.canPause || vm.paused || vm.analysisError) ? `
          <button type="button" class="btn-secondary" id="btn-pause-analyze">
            ${vm.analysisError ? "继续分析剩余题目" : vm.paused ? "继续分析" : "暂停分析"}
          </button>` : ""}
      </div>`
      : "";

    els.workspace.innerHTML = `
      <div class="panel result-panel">
        <div class="meta-row">
          <span class="chip">${escapeHtml(vm.position || "待确认")}</span>
          <span>${escapeHtml(statusLabel(vm.status))}</span>
        </div>
        ${sessionInfoSummaryMarkup(vm)}
        ${warnHtml}
        ${waiting}
        <div class="tabs-row">
          <div class="tabs">
            <button type="button" class="tab ${state.tab === "per_qa" ? "active" : ""}" data-tab="per_qa">逐题分析</button>
            ${vm.status === "completed" ? `<button type="button" class="tab ${state.tab === "insight" ? "active" : ""}" data-tab="insight">提问重点</button>` : ""}
            <button type="button" class="tab ${state.tab === "report" ? "active" : ""}" data-tab="report">长篇报告</button>
            <button type="button" class="tab ${state.tab === "extras" || state.tab === "jd" ? "active" : ""}" data-tab="extras">补充信息查看</button>
          </div>
          <button type="button" class="btn-free-ask ${state.tab === "free_ask" ? "active" : ""}" id="btn-free-ask" title="自拟面试题并生成考察点与建议回答">自由设问</button>
        </div>
        <div id="tab-body" class="tab-body ${state.tab === "per_qa" ? "tab-body-per-qa" : ""} ${state.tab === "free_ask" ? "tab-body-free-ask" : ""}">${body}</div>
      </div>
    `;

    if (vm.analyzing) paintAnalysisWait(document.getElementById("progress-label"), vm);

    els.workspace.querySelectorAll(".tab").forEach((t) => {
      t.addEventListener("click", () => {
        state.tab = t.dataset.tab;
        renderResultView();
      });
    });
    document.getElementById("btn-free-ask")?.addEventListener("click", () => {
      state.tab = "free_ask";
      renderResultView();
    });

    if (state.tab === "extras" || state.tab === "jd") {
      requestAnimationFrame(() => mountExtrasPreview());
    }

    if (state.tab === "insight") mountSingleInsight(vm.sessionId);

    if (state.tab === "free_ask") {
      requestAnimationFrame(() => bindFreeAskPanel(vm));
    }

    if (state.tab === "report") {
      const reportRoot = document.getElementById("report-markdown");
      const filters = document.getElementById("report-sections");
      filters.addEventListener("change", () => {
        const selected = [...filters.querySelectorAll("input:checked")].map((input) => input.value);
        reportSectionDrafts.set(vm.sessionId, selected);
        reportSectionSave = reportSectionSave.then(() =>
          api(`/sessions/${encodeURIComponent(vm.sessionId)}/report-sections`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(selected),
          })
        ).catch(() => toast("报告筛选偏好保存失败", "error"));
        const markdown = selectReportMarkdown(vm.reviewMd, new Set(selected));
        const rendered = injectReportSectionCopyChrome(renderMarkdown(markdown || "_报告生成中或尚未完成…_"));
        reportRoot.innerHTML = buildReportToc(rendered).html;
        bindSectionCopyButtons(reportRoot);
      });
      bindSectionCopyButtons(reportRoot);
      bindReportToc();
    }

    if (state.tab === "per_qa") {
      requestAnimationFrame(() => syncQaNavFooter());
      const prev = document.getElementById("nav-prev");
      const next = document.getElementById("nav-next");
      if (prev) {
        prev.onclick = () => {
          if (state.qaIndex > 0) {
            state.qaIndex -= 1;
            renderResultView();
          }
        };
      }
      if (next) {
        next.onclick = () => {
          if (state.qaIndex < maxIdx) {
            state.qaIndex += 1;
            renderResultView();
          }
        };
      }
      const jumpInput = document.getElementById("qa-jump-input");
      if (jumpInput) {
        const maxCount = maxIdx + 1;
        const commit = () => jumpToQaIndex(jumpInput.value, maxCount);
        jumpInput.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            commit();
          }
        });
        jumpInput.addEventListener("change", () => commit());
        jumpInput.addEventListener("focus", () => jumpInput.select());
      }
      bindPerQaVersionControls(vm);
      const perQaRoot = document.querySelector(".per-qa-scroll .markdown-body");
      const ctx = currentPerQaContext(vm);
      bindSectionCopyButtons(perQaRoot, (key) => {
        const plain = analysisSectionPlain(ctx.analysis, ctx.qa, key);
        if (plain || key !== "answer") return plain;
        const answer = perQaRoot?.querySelector(".review-answer-body");
        return answer && !answer.closest(".prep-answer").hidden ? answer.innerText : answer?.textContent || "";
      });
      bindReviewAnswer(perQaRoot, vm.sessionId);
      const practiceJump = document.getElementById("qa-practice-jump");
      const practiceArea = perQaRoot?.querySelector(".review-answer");
      if (practiceJump && practiceArea) {
        practiceJump.hidden = false;
        practiceJump.onclick = () => {
          const control = practiceArea.querySelector(".prep-think:not([hidden]), .prep-answer:not([hidden]) .prep-hide");
          control?.scrollIntoView({ block: "nearest" });
          control?.focus({ preventScroll: true });
        };
      }
      document.querySelectorAll(".qa-outline-item").forEach((btn) => {
        btn.addEventListener("click", () => {
          const target = Number(btn.dataset.qaIndex);
          if (Number.isFinite(target)) {
            state.qaIndex = target;
            renderResultView();
          }
        });
      });
    }

    if (state.tab !== "per_qa") {
      syncQaNavFooter();
    }

    const pauseBtn = document.getElementById("btn-pause-analyze");
    if (pauseBtn) {
      pauseBtn.onclick = () => togglePauseAnalyze(vm.sessionId);
    }
  }

  function currentPerQaContext(vm) {
    const byQa = groupAnalysesByQa(vm.analyses || []);
    const ordered = (vm.qaItems || []).filter((q) => byQa[q.id]?.length);
    const list =
      ordered.length > 0
        ? ordered
        : Object.keys(byQa).map((id) => ({ id, topic: "", question: "", answer: "" }));
    const idx = Math.min(state.qaIndex, Math.max(0, list.length - 1));
    const qa = list[idx];
    const qaId = qa?.id;
    const versions = byQa[qaId] || [];
    const analysis = pickAnalysisVersion(qaId, versions);
    return { qa, qaId, versions, analysis, idx };
  }

  function bindPerQaVersionControls(vm) {
    const ctx = currentPerQaContext(vm);
    document.querySelectorAll(".version-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ver = Number(btn.dataset.version);
        if (!ctx.qaId || !Number.isFinite(ver)) return;
        state.selectedVersions[ctx.qaId] = ver;
        renderResultView();
      });
    });

    const delBtn = document.getElementById("btn-del-version");
    if (delBtn) {
      delBtn.onclick = () => deleteCurrentVersion(vm, ctx);
    }

    const reviseBtn = document.getElementById("btn-revise-qa");
    const modal = document.getElementById("revise-modal");
    const cancel = document.getElementById("revise-cancel");
    const submit = document.getElementById("revise-submit");
    if (reviseBtn && modal) {
      reviseBtn.onclick = () => {
        if (!canReviseQa(vm)) {
          toast("请在分析完成或暂停后再修改", "error");
          return;
        }
        modal.hidden = false;
        document.getElementById("revise-feedback")?.focus();
      };
    }
    if (cancel && modal) {
      cancel.onclick = () => {
        modal.hidden = true;
      };
      modal.addEventListener("click", (e) => {
        if (e.target === modal) modal.hidden = true;
      });
    }
    if (submit) {
      submit.onclick = () => submitRevise(vm, ctx);
    }

    const followBtn = document.getElementById("btn-free-followup");
    const followModal = document.getElementById("followup-modal");
    const followCancel = document.getElementById("followup-cancel");
    const followSubmit = document.getElementById("followup-submit");
    if (followBtn && followModal) {
      followBtn.onclick = () => {
        if (!canReviseQa(vm) || !ctx.analysis?.success) {
          toast("请在分析完成或暂停、且本版成功后再追问", "error");
          return;
        }
        followModal.hidden = false;
        document.getElementById("followup-question")?.focus();
      };
    }
    if (followCancel && followModal) {
      followCancel.onclick = () => {
        followModal.hidden = true;
      };
      followModal.addEventListener("click", (e) => {
        if (e.target === followModal) followModal.hidden = true;
      });
    }
    if (followSubmit) {
      followSubmit.onclick = () => submitFreeFollowup(vm, ctx);
    }
  }

  async function submitFreeFollowup(vm, ctx) {
    if (state.revising) return;
    const question = document.getElementById("followup-question")?.value?.trim() || "";
    if (!question) {
      toast("请填写追问题干", "error");
      return;
    }
    if (!ctx.qaId || !ctx.analysis?.success) {
      toast("当前题目无效或尚未成功分析", "error");
      return;
    }
    const baseVersion = Number(ctx.analysis.version) || 1;
    const submit = document.getElementById("followup-submit");
    const cancel = document.getElementById("followup-cancel");
    const panel = document.getElementById("followup-progress");
    const lab = document.getElementById("followup-progress-label");
    state.revising = true;
    if (submit) submit.disabled = true;
    if (cancel) cancel.disabled = true;
    if (panel) panel.classList.add("visible");
    const stopWait = startInlineWait(lab, "正在生成追问的考察点和建议回答…");
    try {
      const data = await api(
        `/sessions/${encodeURIComponent(vm.sessionId)}/qa/${encodeURIComponent(ctx.qaId)}/free-followup`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question, base_version: baseVersion }),
        }
      );
      applySessionPayload(data);
      const newId = data.qa?.id;
      const byQa = groupAnalysesByQa(data.analyses || []);
      const ordered = (data.qa_items || []).filter((q) => byQa[q.id]?.length);
      const idx = ordered.findIndex((q) => q.id === newId);
      if (idx >= 0) state.qaIndex = idx;
      const modal = document.getElementById("followup-modal");
      if (modal) modal.hidden = true;
      toast("追问已生成", "ok");
      renderResultView();
    } catch (e) {
      paintWait(lab, { label: e.message || "追问生成失败。", hint: "追问题干仍在，可以再次提交。", phase: "error" });
    } finally {
      stopWait();
      state.revising = false;
      if (submit) submit.disabled = false;
      if (cancel) cancel.disabled = false;
    }
  }

  async function deleteCurrentVersion(vm, ctx) {
    if (!ctx.qaId || !ctx.analysis) return;
    if ((ctx.versions || []).length <= 1) {
      toast("仅剩一个版本，不能删除", "error");
      return;
    }
    const ver = Number(ctx.analysis.version) || 1;
    if (!confirm(`确定删除 ${ctx.qaId} 的 V${ver}？`)) return;
    try {
      const data = await api(
        `/sessions/${encodeURIComponent(vm.sessionId)}/analyses/${encodeURIComponent(
          ctx.qaId
        )}/versions/${ver}`,
        { method: "DELETE" }
      );
      if (state.detail) {
        const others = (state.detail.analyses || []).filter(
          (a) => !(a.qa_id === ctx.qaId && (Number(a.version) || 1) === ver)
        );
        // 用接口返回的 versions 替换该题
        const kept = others.filter((a) => a.qa_id !== ctx.qaId);
        state.detail.analyses = kept.concat(data.versions || []);
        state.detail.interview_review_md = data.interview_review_md || state.detail.interview_review_md;
      }
      const latest = data.latest_version;
      if (latest != null) state.selectedVersions[ctx.qaId] = latest;
      else delete state.selectedVersions[ctx.qaId];
      toast("已删除该版本", "ok");
      renderResultView();
    } catch (e) {
      toast(e.message || "删除失败", "error");
    }
  }

  async function submitRevise(vm, ctx) {
    if (state.revising) return;
    const feedback = document.getElementById("revise-feedback")?.value?.trim() || "";
    if (!feedback) {
      toast("请填写修改要求", "error");
      return;
    }
    if (!ctx.qaId || !ctx.analysis) {
      toast("当前题目无效", "error");
      return;
    }
    const baseVersion = Number(ctx.analysis.version) || 1;
    const submit = document.getElementById("revise-submit");
    const cancel = document.getElementById("revise-cancel");
    const panel = document.getElementById("revise-progress");
    const lab = document.getElementById("revise-progress-label");
    state.revising = true;
    if (submit) submit.disabled = true;
    if (cancel) cancel.disabled = true;
    if (panel) panel.classList.add("visible");
    const stopWait = startInlineWait(lab, "正在按你的要求重写回答…");

    try {
      const data = await api(
        `/sessions/${encodeURIComponent(vm.sessionId)}/analyses/${encodeURIComponent(
          ctx.qaId
        )}/revise`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ feedback, base_version: baseVersion }),
        }
      );
      const newA = data.analysis;
      if (state.detail) {
        const rest = (state.detail.analyses || []).filter((a) => a.qa_id !== ctx.qaId);
        state.detail.analyses = rest.concat(data.versions || []);
        state.detail.interview_review_md =
          data.interview_review_md || state.detail.interview_review_md;
      }
      if (state.live) {
        state.live.analyses = (state.live.analyses || [])
          .filter((a) => a.qa_id !== ctx.qaId)
          .concat(data.versions || []);
        state.live.reviewMd = data.interview_review_md || state.live.reviewMd;
      }
      if (newA?.version != null) {
        state.selectedVersions[ctx.qaId] = Number(newA.version);
      }
      toast(`已生成 ${ctx.qaId} V${newA?.version || "?"}`, "ok");
      const modal = document.getElementById("revise-modal");
      if (modal) modal.hidden = true;
      renderResultView();
    } catch (e) {
      paintWait(lab, { label: e.message || "重写失败。", hint: "原版本已保留，可以再次提交。", phase: "error" });
    } finally {
      stopWait();
      state.revising = false;
      if (submit) submit.disabled = false;
      if (cancel) cancel.disabled = false;
    }
  }

  function paintAnalysisWait(host, vm) {
    if (!vm) return;
    const count = vm.completedCount || 0;
    const progress = vm.totalCount ? { count, total: vm.totalCount } : undefined;
    const countText = progress ? `已处理 ${count} / ${progress.total} 题` : "";
    const failed = new Set(vm.analyses.filter((item) => item.success === false).map((item) => item.qa_id)).size;
    const label = vm.analysisError ? "逐题分析中断" : vm.paused ? "已暂停提交新题"
      : state.live ? state.stageBaseLabel || "正在逐题分析…" : "正在逐题分析…";
    const guidance = vm.analysisError ? vm.analysisError : vm.paused ? "已经启动的分析仍可能完成并保存。"
      : count > failed ? "可以先查看已经生成的题。" : "第一题生成后会显示在这里。";
    const hint = [countText, failed ? `${failed} 题分析失败` : "", guidance].filter(Boolean).join(" · ");
    paintWait(host, {
      label, hint, progress, started: state.live ? state.stageStartedAt : undefined,
      phase: vm.analysisError ? "error" : vm.paused ? "paused" : "running",
    });
  }

  async function togglePauseAnalyze(sessionId) {
    const btn = document.getElementById("btn-pause-analyze");
    if (btn) btn.disabled = true;
    try {
      // 无进行中 SSE（刷新后打开已暂停会话）：重新拉起分析流，后端会跳过已完成题
      if (!state.live || state.live.done || state.live.error) {
        const detail = state.detail || (await api(`/sessions/${encodeURIComponent(sessionId)}`));
        state.detail = detail;
        const qaMd = state.live?.qaMd || detail.interview_qa_md || "";
        if (!qaMd.trim()) throw new Error("缺少问答内容，无法继续分析");
        await startAnalyze(sessionId, qaMd);
        return;
      }
      const pausing = !state.live.paused;
      const path = pausing
        ? `/sessions/${encodeURIComponent(sessionId)}/wizard/analyze/pause`
        : `/sessions/${encodeURIComponent(sessionId)}/wizard/analyze/resume`;
      const data = await api(path, { method: "POST" });
      state.live.paused = pausing;
      if (pausing) {
        stopStageTimer();
      } else {
        startStageTimer("正在逐题分析…", 3);
      }
      toast(data.message || (pausing ? "已暂停" : "已继续"), "ok");
      renderResultView();
    } catch (e) {
      toast(e.message || "操作失败", "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function canJumpQa(vm) {
    // 仅暂停中，或全部分析完毕时可输入题号跳转
    if (vm.paused) return true;
    if (!vm.analyzing) return true;
    const total = vm.totalCount || 0;
    const completed = vm.completedCount || 0;
    return total > 0 && completed >= total;
  }


  function syncQaNavFooter() {
    const footer = document.querySelector(".qa-nav-footer");
    if (!footer) return;
    // 清除历史 fixed 方案写入的内联定位，避免残留错位
    footer.style.left = "";
    footer.style.width = "";
    footer.style.right = "";
    footer.style.bottom = "";
    footer.style.position = "";
    footer.style.visibility = "";
    footer.style.display = state.tab === "per_qa" ? "" : "none";
  }

  function fileExt(name) {
    const m = /\.([a-z0-9]+)$/i.exec(name || "");
    return m ? `.${m[1].toLowerCase()}` : "";
  }

  function resumeUploadUrl(sessionId, download = false) {
    const base = `${API}/sessions/${encodeURIComponent(sessionId)}/uploads/resume`;
    return download ? `${base}?download=1` : base;
  }

  function renderResumePreview(vm) {
    if (!vm.hasResume) {
      return `<div class="empty-state compact">未上传简历</div>`;
    }
    const name = escapeHtml(vm.resumeFilename || "简历文件");
    const previewUrl = resumeUploadUrl(vm.sessionId, false);
    const downloadUrl = resumeUploadUrl(vm.sessionId, true);
    const toolbar = `
      <div class="extras-toolbar">
        <span class="muted extras-filename">${name}</span>
        <a class="btn-secondary" href="${downloadUrl}">下载原文件</a>
      </div>`;
    const ext = (vm.resumeExt || "").toLowerCase();
    if (ext === ".pdf") {
      return `${toolbar}<iframe class="resume-preview-frame" title="简历 PDF 预览" src="${escapeHtml(
        previewUrl
      )}"></iframe>`;
    }
    if (ext === ".docx") {
      return `${toolbar}<div class="resume-docx-host" id="resume-docx-host" data-src="${escapeHtml(
        previewUrl
      )}">正在加载 Word 预览…</div>`;
    }
    return `${toolbar}<div class="empty-state compact">暂不支持该格式的页内预览，请下载原文件查看。</div>`;
  }

  function renderExtrasBody(vm) {
    const jdBlock = vm.jd
      ? `<pre class="raw-box">${escapeHtml(vm.jd)}</pre>`
      : `<div class="empty-state compact">未提供岗位 JD</div>`;
    const notes = (vm.resumeNotes || "").trim();
    const notesBlock = notes
      ? `<pre class="raw-box">${escapeHtml(notes)}</pre>`
      : `<div class="empty-state compact">未填写简历注释</div>`;
    return `
      <div class="extras-view">
        <section class="extras-section">
          <h3 class="extras-heading">简历原文</h3>
          ${renderResumePreview(vm)}
        </section>
        <section class="extras-section">
          <h3 class="extras-heading">岗位 JD</h3>
          ${jdBlock}
        </section>
        <section class="extras-section">
          <h3 class="extras-heading">简历注释</h3>
          ${notesBlock}
        </section>
      </div>`;
  }

  async function mountExtrasPreview() {
    const host = document.getElementById("resume-docx-host");
    if (!host) return;
    const src = host.dataset.src;
    if (!src) return;
    if (typeof docx === "undefined" || typeof docx.renderAsync !== "function") {
      host.textContent = "Word 预览组件未加载，请下载原文件查看。";
      return;
    }
    try {
      const res = await fetch(src);
      if (!res.ok) throw new Error(`加载失败 (${res.status})`);
      const buf = await res.arrayBuffer();
      host.innerHTML = "";
      await docx.renderAsync(buf, host, null, {
        className: "docx-preview",
        inWrapper: true,
        breakPages: true,
      });
    } catch (e) {
      host.textContent = `Word 预览失败：${e.message || e}。请下载原文件查看。`;
    }
  }

  function applySessionPayload(data) {
    if (!data) return;
    if (data.qa_items) {
      if (state.detail) state.detail.qa_items = data.qa_items;
      if (state.live) state.live.qaItems = data.qa_items;
    }
    if (data.analyses) {
      if (state.detail) state.detail.analyses = data.analyses;
      if (state.live) {
        state.live.analyses = data.analyses;
        state.live.completedCount = uniqueCompletedCount(data.analyses);
        state.live.totalCount = (data.qa_items || state.live.qaItems || []).length;
      }
    }
    if (data.interview_review_md != null) {
      if (state.detail) state.detail.interview_review_md = data.interview_review_md;
      if (state.live) state.live.reviewMd = data.interview_review_md;
    }
    if (data.items) {
      if (state.detail) state.detail.free_ask_bank = data.items;
      if (state.live) state.live.freeAskBank = data.items;
    }
    if (data.warnings && state.detail?.meta) {
      state.detail.meta.warnings = data.warnings;
    }
  }

  function renderFreeAskPanel(vm) {
    const items = vm.freeAskBank || [];
    const listHtml = items.length
      ? items
          .map((it) => {
            const ready = !!it.has_analysis;
            const preview = escapeHtml((it.question || "").slice(0, 80));
            return `
            <div class="free-ask-item" data-id="${escapeHtml(it.id)}">
              <div class="free-ask-item-main">
                <span class="chip free-ask-chip">${ready ? "已生成" : "草稿"}</span>
                <textarea class="free-ask-q" rows="2" data-id="${escapeHtml(it.id)}">${escapeHtml(it.question || "")}</textarea>
              </div>
              <div class="free-ask-item-actions">
                <button type="button" class="btn-secondary free-ask-gen" data-id="${escapeHtml(it.id)}">${ready ? "重新分析" : "生成"}</button>
                ${
                  ready
                    ? `<button type="button" class="btn-ghost free-ask-jump" data-id="${escapeHtml(it.id)}">在逐题中查看</button>`
                    : ""
                }
                <button type="button" class="btn-danger free-ask-del" data-id="${escapeHtml(it.id)}" title="删除">删除</button>
              </div>
            </div>`;
          })
          .join("")
      : `<div class="empty-state">还没有自拟题。在下方输入面试官可能问的问题并添加。</div>`;

    return `
      <div class="free-ask-panel">
        <p class="settings-intro">自拟面试题不会带「原回答 / 不妥之处」。生成后会出现在逐题分析与长篇报告末尾，并可修订建议回答。</p>
        <div class="free-ask-list">${listHtml}</div>
        <div class="free-ask-composer">
          <textarea id="free-ask-new-q" rows="3" placeholder="输入一道面试官可能问的问题…"></textarea>
          <div class="settings-actions">
            <button type="button" class="btn-primary" id="free-ask-add">添加到题库</button>
          </div>
        </div>
        <div class="progress-panel" id="free-ask-progress"><div id="free-ask-progress-label"></div></div>
      </div>`;
  }

  async function refreshFreeAskBank(sid) {
    try {
      const data = await api(`/sessions/${encodeURIComponent(sid)}/free-ask`);
      applySessionPayload({ items: data.items || [] });
      return data.items || [];
    } catch {
      return null;
    }
  }

  function bindFreeAskPanel(vm) {
    const sid = vm.sessionId;
    if (!sid) return;

    // live 态可能尚未带题库：静默拉一次
    if (!(vm.freeAskBank || []).length) {
      refreshFreeAskBank(sid).then((items) => {
        if (items && items.length) renderResultView();
      });
    }

    const progress = document.getElementById("free-ask-progress");
    const progressLabel = document.getElementById("free-ask-progress-label");

    document.getElementById("free-ask-add")?.addEventListener("click", async () => {
      const ta = document.getElementById("free-ask-new-q");
      const q = (ta?.value || "").trim();
      if (!q) {
        toast("请填写自拟问题", "error");
        return;
      }
      try {
        const data = await api(`/sessions/${encodeURIComponent(sid)}/free-ask`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question: q }),
        });
        applySessionPayload({ items: data.items });
        if (ta) ta.value = "";
        toast("已添加", "ok");
        renderResultView();
      } catch (e) {
        toast(e.message || "添加失败", "error");
      }
    });

    els.workspace.querySelectorAll(".free-ask-q").forEach((ta) => {
      ta.addEventListener("change", async () => {
        const id = ta.dataset.id;
        const q = (ta.value || "").trim();
        if (!id || !q) return;
        try {
          const data = await api(`/sessions/${encodeURIComponent(sid)}/free-ask/${encodeURIComponent(id)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ question: q }),
          });
          applySessionPayload({ items: data.items });
          if (data.needs_regen) toast("题干已更新，请重新分析以刷新考察点与建议", "ok");
        } catch (e) {
          toast(e.message || "保存失败", "error");
        }
      });
    });

    els.workspace.querySelectorAll(".free-ask-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.dataset.id;
        if (!id || !confirm("删除该自拟题及其分析结果？")) return;
        try {
          const data = await api(`/sessions/${encodeURIComponent(sid)}/free-ask/${encodeURIComponent(id)}`, {
            method: "DELETE",
          });
          applySessionPayload(data);
          toast("已删除", "ok");
          renderResultView();
        } catch (e) {
          toast(e.message || "删除失败", "error");
        }
      });
    });

    els.workspace.querySelectorAll(".free-ask-jump").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.dataset.id;
        const byQa = groupAnalysesByQa(vm.analyses || []);
        const ordered = (vm.qaItems || []).filter((q) => byQa[q.id]?.length);
        const idx = ordered.findIndex((q) => q.id === id);
        if (idx < 0) {
          toast("尚未生成，无法跳转", "error");
          return;
        }
        state.qaIndex = idx;
        state.tab = "per_qa";
        renderResultView();
      });
    });

    els.workspace.querySelectorAll(".free-ask-gen").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const id = btn.dataset.id;
        if (!id) return;
        const ta = els.workspace.querySelector(`.free-ask-q[data-id="${CSS.escape(id)}"]`);
        const q = (ta?.value || "").trim();
        if (!q) {
          toast("请填写自拟问题", "error");
          return;
        }
        btn.disabled = true;
        if (progress) progress.classList.add("visible");
        const stopWait = startInlineWait(progressLabel, "正在分析这道自拟题…");
        try {
          // 先同步题干
          await api(`/sessions/${encodeURIComponent(sid)}/free-ask/${encodeURIComponent(id)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ question: q }),
          });
          const data = await api(
            `/sessions/${encodeURIComponent(sid)}/free-ask/${encodeURIComponent(id)}/generate`,
            { method: "POST" }
          );
          applySessionPayload(data);
          toast("已生成，可在逐题分析与报告中查看", "ok");
          renderResultView();
        } catch (e) {
          paintWait(progressLabel, { label: e.message || "生成失败。", hint: "自拟题仍在，可以再次生成。", phase: "error" });
        } finally {
          stopWait();
          btn.disabled = false;
        }
      });
    });
  }

  function renderPerQaBody(vm) {
    const completed = vm.completedCount || 0;
    if (!completed) {
      if (vm.analysisError || vm.paused) return "";
      if (vm.analyzing) return `<div class="qa-wait-skeleton" aria-hidden="true">
        ${["题目", "问题考察点", "原文回答", "原回答不妥之处"].map((title) => `
          <div class="qa-wait-section"><span>${title}</span><i></i><i></i></div>`).join("")}
      </div>`;
      return `<div class="empty-state">等待第一题分析完成…</div>`;
    }
    const byQa = groupAnalysesByQa(vm.analyses || []);
    const ordered = (vm.qaItems || []).filter((q) => byQa[q.id]?.length);
    const list =
      ordered.length > 0
        ? ordered.map((q) => {
            const versions = byQa[q.id];
            return { qa: q, versions, analysis: pickAnalysisVersion(q.id, versions) };
          })
        : Object.keys(byQa).map((id) => {
            const versions = byQa[id];
            const analysis = pickAnalysisVersion(id, versions);
            return {
              qa: {
                id,
                topic: "",
                question: "",
                answer: analysis?.original_answer || "",
              },
              versions,
              analysis,
            };
          });

    const idx = Math.min(state.qaIndex, list.length - 1);
    const cur = list[idx];
    const versions = cur.versions || [];
    const curAnalysis = cur.analysis;
    const curVer = Number(curAnalysis?.version) || 1;
    const md = analysisToMarkdown(curAnalysis, cur.qa);
    const atFirst = idx <= 0;
    const atLast = idx >= list.length - 1;
    const jumpable = canJumpQa(vm);
    const revisable = canReviseQa(vm);
    const multi = versions.length > 1;

    const twoSeg = isTwoSegmentQa(cur.qa);
    const followable = revisable && !!curAnalysis?.success;
    const reviseBtn = revisable
      ? `<button type="button" class="version-chip revise-chip" id="btn-revise-qa">输入要求并修改</button>`
      : `<button type="button" class="version-chip revise-chip" id="btn-revise-qa" disabled title="分析完成或暂停后可修改">输入要求并修改</button>`;
    const followBtn = followable
      ? `<button type="button" class="btn-free-ask btn-free-followup" id="btn-free-followup">自由追问</button>`
      : `<button type="button" class="btn-free-ask btn-free-followup" id="btn-free-followup" disabled title="分析完成或暂停且本版成功后可追问">自由追问</button>`;
    const actionBtns = `${reviseBtn}${followBtn}`;

    const versionBar =
      versions.length > 0
        ? `<div class="version-bar" aria-label="分析版本">
            <div class="version-bar-left" role="tablist">
              ${versions
                .map((v) => {
                  const ver = Number(v.version) || 1;
                  const active = ver === curVer ? "active" : "";
                  return `<button type="button" class="version-chip ${active}" data-version="${ver}">V${ver}</button>`;
                })
                .join("")}
              ${
                multi
                  ? `<button type="button" class="btn-ghost version-del" id="btn-del-version" title="删除当前版本">删除此版</button>`
                  : ""
              }
            </div>
          </div>`
        : "";

    // 各分析段标题旁挂「复制」；真实题末段 / 两段题建议回答旁再挂修订与自由追问
    const sectionHtml = injectSectionCopyChrome(renderMarkdown(md), {
      twoSeg,
      actionBtns,
    });
    const bodyHtml = wrapReviewAnswer(sectionHtml, vm.sessionId, cur.qa, curAnalysis);

    const feedbackNote =
      curAnalysis?.user_feedback
        ? `<p class="version-feedback muted">本版依据用户要求：${escapeHtml(
            curAnalysis.user_feedback
          )}</p>`
        : "";
    const questionDetails = [
      cur.qa.id,
      isFreeFollowupQa(cur.qa) ? `自由追问${cur.qa.parent_id ? ` · 来源 ${cur.qa.parent_id}` : ""}`
        : isFreeAskQa(cur.qa) ? "自由设问" : "",
      cur.qa.topic,
    ].filter(Boolean).join(" · ");

    // 题号大纲：左侧列出整场题目，点选即跳题；窄屏由 CSS 隐藏，回落到底部翻页
    const outlineHtml = `
      <nav class="qa-outline" aria-label="题目目录">
        <div class="qa-outline-head">题目</div>
        <div class="qa-outline-list" role="tablist" aria-orientation="vertical">
          ${list
            .map((item, i) => {
              const q = item.qa || {};
              const kind = isFreeFollowupQa(q)
                ? "追问"
                : isFreeAskQa(q)
                  ? "设问"
                  : "";
              const active = i === idx ? "active" : "";
              const qid = escapeHtml(q.id || `${i + 1}`);
              const preview = escapeHtml((q.question || q.topic || "").slice(0, 48));
              return `<button type="button" class="qa-outline-item ${active}" data-qa-index="${i}" role="tab" aria-selected="${i === idx}">
                <span class="qa-outline-id">${qid}</span>
                <span class="qa-outline-topic">${preview || "（无题目文本）"}</span>
                ${kind ? `<span class="qa-outline-kind">${kind}</span>` : ""}
              </button>`;
            })
            .join("")}
        </div>
      </nav>`;

    const pagerHtml = jumpable
      ? `<div class="qa-pager qa-pager-jump" title="输入题号后回车跳转">
           <input type="number" id="qa-jump-input" class="qa-jump-input" min="1" max="${list.length}" value="${idx + 1}" aria-label="跳转到题号" />
           <span class="qa-pager-sep">/</span>
           <span>${list.length}</span>
         </div>`
      : `<div class="qa-pager">${idx + 1} / ${list.length}</div>`;

    return `
      <div class="per-qa-layout">
        <div class="per-qa-columns">
          ${outlineHtml}
          <div class="per-qa-scroll">
            <header class="qa-reading-header">
              <p class="qa-reading-meta">${escapeHtml(questionDetails)}</p>
              <h2>${escapeHtml(cur.qa.question || "题目详情")}</h2>
              ${versionBar}
              <button type="button" class="qa-practice-jump" id="qa-practice-jump" hidden>去练这道题</button>
            </header>
            ${feedbackNote}
            <div class="markdown-body analysis-noselect">${bodyHtml}</div>
          </div>
        </div>
        <div class="qa-nav-footer">
          <div class="qa-nav">
            <button type="button" class="nav-arrow" id="nav-prev" ${atFirst ? "disabled" : ""} aria-label="上一题">‹</button>
            ${pagerHtml}
            <button type="button" class="nav-arrow" id="nav-next" ${atLast ? "disabled" : ""} aria-label="下一题">›</button>
          </div>
          ${
            vm.totalCount
              ? `<p class="muted qa-nav-hint">已处理 ${completed} / 共 ${vm.totalCount} 题${
                  jumpable ? " · 可输入题号跳转" : " · 分析进行中请用左右翻页"
                }</p>`
              : ""
          }
        </div>
      </div>
      <div class="modal-backdrop" id="revise-modal" hidden>
        <div class="modal-card" role="dialog" aria-labelledby="revise-title">
          <h3 id="revise-title">按要求修改本分析结果</h3>
          <p class="hint">${
            twoSeg
              ? `将保持考察点不变，只按你的要求重写建议回答；可在当前 <strong>V${curVer}</strong> 建议回答基础上改。`
              : `将保持考察点与不妥之处不变，只按你的要求重写合理回答；可在当前 <strong>V${curVer}</strong> 合理回答基础上改。`
          }</p>
          <textarea id="revise-feedback" rows="6" placeholder="${
            twoSeg
              ? "例如：建议回答请更突出量化结果，并控制在两分钟口述篇幅…"
              : "例如：第4段改进回答请更突出用户侧指标，并缩短篇幅…"
          }"></textarea>
          <div class="modal-actions">
            <button type="button" class="btn-ghost" id="revise-cancel">取消</button>
            <button type="button" class="btn-primary" id="revise-submit">按要求重新生成</button>
          </div>
          <div class="progress-panel" id="revise-progress"><div id="revise-progress-label"></div></div>
        </div>
      </div>
      <div class="modal-backdrop" id="followup-modal" hidden>
        <div class="modal-card" role="dialog" aria-labelledby="followup-title">
          <h3 id="followup-title">自由追问</h3>
          <p class="hint">针对当前题 <strong>${escapeHtml(cur.qa?.id || "")}</strong>（V${curVer}）自拟一道追问；将生成考察点与建议回答。</p>
          <textarea id="followup-question" rows="5" placeholder="例如：刚才提到的指标，具体是怎么拆解到周维度的？"></textarea>
          <div class="modal-actions">
            <button type="button" class="btn-ghost" id="followup-cancel">取消</button>
            <button type="button" class="btn-primary" id="followup-submit">生成追问分析</button>
          </div>
          <div class="progress-panel" id="followup-progress"><div id="followup-progress-label"></div></div>
        </div>
      </div>
    `;
  }

  function jumpToQaIndex(targetOneBased, maxCount) {
    const n = Number(targetOneBased);
    if (!Number.isFinite(n) || !Number.isInteger(n)) {
      toast(`请输入 1–${maxCount} 的整数题号`, "error");
      return false;
    }
    if (n < 1 || n > maxCount) {
      toast(`题号需在 1–${maxCount} 之间`, "error");
      return false;
    }
    state.qaIndex = n - 1;
    renderResultView();
    return true;
  }

  async function renameSession(id, currentTitle) {
    if (!id) return;
    const cur =
      (currentTitle != null && String(currentTitle)) ||
      (id === state.activeId || id === state.live?.sessionId
        ? getViewModel()?.title || ""
        : "") ||
      "";
    const title = prompt("输入新的会话标题", cur);
    if (!title || !title.trim()) return;
    try {
      const meta = await api(`/sessions/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: title.trim() }),
      });
      toast("已重命名", "ok");
      await loadSessions();
      if (meta.kind === "cross" && state.activeId === id) els.topbarTitle.textContent = meta.title;
      else if (state.detail?.meta?.session_id === id) await openSession(id);
      else if (state.live?.sessionId === id) {
        state.live.title = title.trim();
        renderResultView();
      }
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function deleteSession(id) {
    if (!id) return;
    const kind = state.sessions.find((entry) => entry.session_id === id)?.kind || "review";
    const message = kind === "review" || kind === "memory"
      ? "确定删除这场复盘？本地会话文件将一并删除，已有跨场总结仍会保留当时的引用。"
      : "确定删除该会话？本地文件将一并删除。";
    showWizardConfirm({
      title: "确认删除？",
      message,
      confirmText: "删除",
      onConfirm: () => { removeSession(id, kind); },
    });
  }

  async function removeSession(id, kind) {
    try {
      await api(`/sessions/${encodeURIComponent(id)}`, { method: "DELETE" });
      toast("已删除", "ok");
      const wasActive =
        state.activeId === id || state.live?.sessionId === id || state.detail?.meta?.session_id === id;
      if (wasActive) {
        state.activeId = null;
        state.detail = null;
        state.live = null;
        stopWatchProgress();
        await loadSessions();
        if (kind === "cross") await openCrossInsights();
        else if (kind === "prep") showPrepNewView();
        else if (kind === "memory") showMemoryNewView();
        else showNewView();
      } else {
        await loadSessions();
      }
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function renameActive() {
    const id = state.activeId || state.live?.sessionId;
    await renameSession(id, getViewModel()?.title || "");
  }

  async function deleteActive() {
    const id = state.activeId || state.live?.sessionId;
    await deleteSession(id);
  }

  // ---------- new / wizard + SSE analyze ----------

  function showNewView() {
    stopCrossDraftAutosave();
    state.activeId = null;
    state.detail = null;
    state.live = null;
    renderSessionList();
    els.topbarTitle.textContent = "新建面试复盘";
    els.topbarActions.innerHTML = "";

    const recommended = `<span class="review-recommendation">
      <span>推荐填写指数：</span>
      <span class="review-recommendation-stars" role="img" aria-label="5 星（满分 5 星）">
        ${Array.from({ length: 5 }, () => `<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <path fill="currentColor" d="m12 2 3.1 6.3 6.9 1-5 4.9 1.2 6.9-6.2-3.3-6.2 3.3 1.2-6.9-5-4.9 6.9-1z"/>
        </svg>`).join("")}
      </span>
    </span>`;
    els.workspace.innerHTML = `
      <div class="hero-compose panel composer-panel review-composer">
        <h2 class="brand-hero">新建面试复盘</h2>
        <p class="lead">上传面试文稿或录音，核对问答后逐题复盘。</p>

        <section class="composer-required" aria-label="必填材料">
          <form id="review-form" class="review-source" autocomplete="off">
            <div class="review-source-toolbar">
              <h3 class="review-source-title"><span class="composer-step-index" aria-hidden="true">1</span> 面试对话</h3>
              <div class="mode-toggle" id="dialogue-mode-toggle" role="group" aria-label="面试对话上传方式">
                <button type="button" class="mode-btn active" data-dialogue-mode="document" aria-pressed="true">上传文稿</button>
                <button type="button" class="mode-btn" data-dialogue-mode="audio" aria-pressed="false">上传录音</button>
              </div>
            </div>
            <div class="file-field review-drop" data-drop="dialogue" role="button" tabindex="0" aria-label="选择面试文稿" aria-describedby="dialogue-upload-hint file-dialogue-error">
              <input type="file" id="file-dialogue" accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" required tabindex="-1" />
              <div class="review-drop-empty">
                <span class="review-upload-icon" aria-hidden="true">↑</span>
                <strong id="dialogue-upload-title">拖拽面试文稿到这里</strong>
                <div class="hint" id="dialogue-upload-hint">支持 DOCX 文稿</div>
              </div>
              <div class="file-name" id="name-dialogue"></div>
              <span class="review-upload-action" id="dialogue-upload-action">选择文稿</span>
            </div>
          </form>
          <p class="composer-field-error" id="file-dialogue-error" role="alert" hidden></p>
          <div class="field-block review-position">
            <label for="session-position">面试岗位 <span class="req">*</span></label>
            <input type="text" id="session-position" placeholder="例如：AI 产品经理" maxlength="100" required aria-describedby="session-position-error" />
            <p class="composer-field-error" id="session-position-error" role="alert" hidden></p>
          </div>
        </section>

        <details class="composer-optional composer-collapsible" id="supplement-details">
          <summary>
            <span class="composer-collapsible-copy">
              <span class="composer-collapsible-title"><span class="composer-step-index" aria-hidden="true">2</span><span>让AI更懂你·建议填写</span></span>
              <span class="composer-collapsible-hint" id="resume-file-summary">可补充会话标题、简历、岗位 JD 和简历注释。</span>
            </span>
            <span class="composer-collapsible-affordance" aria-hidden="true">
              <span class="composer-collapsible-label"></span>
              <span class="composer-collapsible-chevron"></span>
            </span>
          </summary>
          <p class="supplement-submit-status" id="supplement-submit-status" role="status" hidden></p>
          <p class="supplement-submit-error" id="supplement-submit-error" role="alert" hidden></p>
          <div class="supplement-grid" id="supplement-grid" data-submit-state="idle">
            <section class="supplement-panel supplement-title-panel" data-supplement-card="title" data-state="empty">
              <div class="supplement-panel-head">
                <div>
                  <h3><label for="session-title">会话标题（可选）</label></h3>
                  <p>留空时按岗位与面试文稿自动命名</p>
                </div>
                <span class="supplement-state" id="session-title-status" data-supplement-state role="status">未填写</span>
              </div>
              <input type="text" id="session-title" placeholder="例如：某厂产品岗一面" maxlength="200" aria-describedby="session-title-status" />
              <p class="supplement-inline-error" id="session-title-error" role="alert" hidden></p>
            </section>

            <section class="supplement-panel supplement-upload-panel review-resume" data-supplement-card="resume" data-state="loading">
              <div class="supplement-panel-head">
                <div>
                  <div class="review-supplement-heading"><h3>简历</h3>${recommended}</div>
                  <p>PDF / DOCX · 用于个性化改进回答</p>
                </div>
                <span class="supplement-state" data-supplement-state role="status">正在读取</span>
              </div>
              <div class="file-field review-resume-file" data-drop="resume" role="button" tabindex="0" aria-label="上传或更换简历">
                <input type="file" id="file-resume" accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document" tabindex="-1" />
                <input type="hidden" id="resume-file-choice" value="" />
                <div class="file-name" id="name-resume"></div>
                <p class="hint" id="resume-file-status">正在读取上次使用的简历…</p>
                <p class="supplement-inline-error" data-supplement-error role="alert" hidden></p>
              </div>
              <details class="review-resume-menu">
                <summary>管理</summary>
                <div class="resume-file-actions">
                  <button type="button" class="resume-file-action" id="review-resume-replace">上传或更换简历</button>
                  <button type="button" class="resume-file-action" id="resume-file-clear" hidden>本次不使用</button>
                  <button type="button" class="resume-file-action" id="resume-file-delete" hidden>删除历史简历</button>
                </div>
              </details>
            </section>

            <section class="supplement-panel supplement-jd-panel" data-supplement-card="jd" data-state="empty">
              <div class="supplement-panel-head">
                <div>
                  <div class="review-supplement-heading"><h3>岗位 JD</h3>${recommended}</div>
                  <p>粘贴文本或上传 DOCX，二选一</p>
                </div>
                <span class="supplement-state" id="jd-file-state" data-supplement-state role="status">未添加</span>
              </div>
              <div class="mode-toggle" id="jd-mode-toggle" role="group" aria-label="岗位 JD 输入方式">
                <button type="button" class="mode-btn active" data-jd-mode="text" aria-pressed="true">粘贴文本</button>
                <button type="button" class="mode-btn" data-jd-mode="file" aria-pressed="false">上传文件</button>
              </div>
              <div id="jd-panel-text" class="jd-panel">
                <textarea id="job-description" class="autosize-textarea" rows="1" placeholder="粘贴岗位职责与要求，帮助复盘贴合岗位。" aria-describedby="jd-file-status"></textarea>
              </div>
              <div id="jd-panel-file" class="jd-panel" hidden>
                <div class="file-field supplement-jd-drop" data-drop="jd" role="button" tabindex="0" aria-label="上传岗位 JD 文件">
                  <input type="file" id="file-jd" accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" tabindex="-1" />
                  <div class="file-name" id="name-jd"></div>
                </div>
              </div>
              <p class="hint" id="jd-file-status">文本模式 · 可直接粘贴岗位职责与要求</p>
              <p class="supplement-inline-error" data-supplement-error role="alert" hidden></p>
            </section>

            <section class="supplement-panel resume-notes-block" data-supplement-card="notes" data-state="empty">
              <div class="supplement-panel-head">
                <div>
                  <h3><label for="resume-notes">简历注释</label></h3>
                  <p>补充项目背景、指标口径或面试里没说清的经历</p>
                </div>
                <span class="supplement-state" id="resume-notes-status" data-supplement-state role="status">未填写</span>
              </div>
              <details class="notes-history" id="notes-history">
                <summary><span>历史注释</span><span class="notes-history-count" id="notes-history-count" aria-live="polite">加载中</span></summary>
                <div class="notes-history-list" id="notes-history-list">
                  <div class="notes-history-empty">加载中…</div>
                </div>
              </details>
              <textarea id="resume-notes" class="autosize-textarea" rows="1" placeholder="例如：某某项目里我负责的评测指标实际是…；离职原因文稿里没写全…" aria-describedby="resume-notes-status"></textarea>
            </section>
          </div>
        </details>

        <details class="composer-session-info composer-collapsible">
          <summary>
            <span class="composer-collapsible-copy">
              <span class="composer-collapsible-title"><span class="composer-step-index" aria-hidden="true">3</span><span>场次信息·选填</span></span>
              <span class="composer-collapsible-hint">公司、轮次、日期和结果只用于历史检索与跨场筛选</span>
            </span>
            <span class="composer-collapsible-affordance" aria-hidden="true">
              <span class="composer-collapsible-label"></span>
              <span class="composer-collapsible-chevron"></span>
            </span>
          </summary>
          <div class="session-info-grid">
            <div class="field-block">
              <label for="session-company">公司</label>
              <input type="text" id="session-company" maxlength="100" autocomplete="organization" placeholder="例如：某科技有限公司" />
            </div>
            <div class="field-block">
              <label for="session-round">轮次</label>
              <input type="text" id="session-round" maxlength="30" placeholder="例如：一面、HR 面、终面" />
            </div>
            <div class="field-block">
              <label for="session-date">面试日期</label>
              <input type="date" id="session-date" />
            </div>
            <div class="field-block">
              <label for="session-result">面试结果</label>
              <select id="session-result">
                <option value="">未补充</option>
                <option value="passed">通过</option>
                <option value="failed">未通过</option>
                <option value="pending">待定</option>
                <option value="undisclosed">不透露</option>
              </select>
            </div>
          </div>
          <p class="hint">全部可留空，不会影响上传、澄清、分析或保存。</p>
        </details>

        <section class="composer-submit-footer" aria-labelledby="composer-submit-title">
          <div class="composer-submit-copy">
            <strong id="composer-submit-title">需上传面试对话并填写面试岗位</strong>
          </div>
          <div class="composer-submit-action">
            <button type="button" class="btn-primary composer-submit-button" id="btn-submit" disabled>
              开始整理问答
              <span aria-hidden="true">→</span>
            </button>
            <div class="progress-panel" id="progress-panel">
              <div id="progress-label">准备中…</div>
            </div>
          </div>
        </section>

      </div>
      <dialog class="review-loading" id="review-loading" aria-labelledby="review-loading-title">
        <picture>
          <source media="(prefers-reduced-motion: reduce)" srcset="/static/assets/review-dinosaur-still.png">
          <img src="/static/assets/review-dinosaur.webp" width="216" height="138" alt="">
        </picture>
        <h2 id="review-loading-title" tabindex="-1" autofocus>正在准备面试复盘</h2>
        <p class="review-loading-status" role="status" id="review-loading-status"></p>
        <p class="review-loading-hint" id="review-loading-hint"></p>
      </dialog>
    `;

    const dialogueInput = document.getElementById("file-dialogue");
    const resumeInput = document.getElementById("file-resume");
    const jdInput = document.getElementById("file-jd");
    const positionInput = document.getElementById("session-position");
    const source = dialogueInput.closest(".review-source");
    const drop = dialogueInput.closest("[data-drop]");
    const submit = document.getElementById("btn-submit");
    const submitTitle = document.getElementById("composer-submit-title");
    function updateReviewInput() {
      const file = dialogueInput.files[0];
      const audio = document.querySelector('[data-dialogue-mode="audio"]').getAttribute("aria-pressed") === "true";
      const kind = audio ? "录音" : "文稿";
      const hasPosition = !!positionInput.value.trim();
      source.classList.toggle("has-file", !!file);
      document.getElementById("name-dialogue").textContent = file?.name || "";
      document.getElementById("dialogue-upload-title").textContent = `拖拽面试${kind}到这里`;
      document.getElementById("dialogue-upload-action").textContent = `${file ? "更换" : "选择"}${kind}`;
      drop.setAttribute("aria-label", file ? `更换${kind}，当前为${file.name}` : `选择面试${kind}`);
      submit.disabled = !file || !hasPosition;
      submitTitle.textContent = !file && !hasPosition ? "需上传面试对话并填写面试岗位"
        : !file ? "还需上传面试对话" : !hasPosition ? "还需填写面试岗位" : "已完成必填项 · 可以开始整理问答";
    }
    source.addEventListener("submit", (event) => event.preventDefault());
    dialogueInput.addEventListener("change", updateReviewInput);
    positionInput.addEventListener("input", updateReviewInput);
    document.getElementById("review-resume-replace").addEventListener("click", (event) => {
      event.currentTarget.closest("details").open = false;
      resumeInput.click();
    });
    document.getElementById("review-loading").addEventListener("cancel", (event) => event.preventDefault());
    updateReviewInput();
    resumeInput.addEventListener("change", () => {
      document.getElementById("name-resume").textContent = resumeInput.files[0]?.name || "";
    });
    jdInput.addEventListener("change", () => {
      document.getElementById("name-jd").textContent = jdInput.files[0]?.name || "";
      refreshSupplementFieldStates();
    });

    const dialogueExts = [".docx"];
    const dialogueModes = document.querySelectorAll("#dialogue-mode-toggle button");
    dialogueModes.forEach((mode) => mode.addEventListener("click", () => {
      if (mode.getAttribute("aria-pressed") === "true" || state.generating) return;
      const audio = mode.dataset.dialogueMode === "audio";
      dialogueExts.splice(0, dialogueExts.length, ...(audio ? [".mp3", ".m4a", ".wav"] : [".docx"]));
      dialogueInput.accept = dialogueExts.join(",");
      dialogueInput.value = "";
      setComposerFieldError("file-dialogue");
      document.getElementById("name-dialogue").textContent = "";
      document.getElementById("dialogue-upload-hint").textContent = audio
        ? "支持 MP3、M4A、WAV，最多 100 MB 和 2 小时。识别时尝试区分说话人。多声道会先在本机混成单声道，原录音保留，识别用音频会上传至阿里云百炼。"
        : "支持 DOCX 文稿";
      dialogueModes.forEach((button) => {
        button.classList.toggle("active", button === mode);
        button.setAttribute("aria-pressed", String(button === mode));
      });
      updateReviewInput();
    }));
    setupDrop(
      document.querySelector('[data-drop="dialogue"]'),
      dialogueInput,
      document.getElementById("name-dialogue"),
      dialogueExts
    );
    setupDrop(
      document.querySelector('[data-drop="resume"]'),
      resumeInput,
      document.getElementById("name-resume"),
      [".pdf", ".docx"]
    );
    setupDrop(
      document.querySelector('[data-drop="jd"]'),
      jdInput,
      document.getElementById("name-jd"),
      [".docx"]
    );

    // 岗位 JD：文本 / 文件二选一切换
    state.jdMode = "text";
    document.querySelectorAll("#jd-mode-toggle .mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.jdMode;
        state.jdMode = mode;
        document.querySelectorAll("#jd-mode-toggle .mode-btn").forEach((b) => {
          const active = b.dataset.jdMode === mode;
          b.classList.toggle("active", active);
          b.setAttribute("aria-pressed", String(active));
        });
        document.getElementById("jd-panel-text").hidden = mode !== "text";
        document.getElementById("jd-panel-file").hidden = mode !== "file";
        if (mode === "text") {
          jdInput.value = "";
          document.getElementById("name-jd").textContent = "";
          requestAnimationFrame(() =>
            autosizeTextarea(document.getElementById("job-description"), 36)
          );
        } else {
          const ta = document.getElementById("job-description");
          if (ta) {
            ta.value = "";
            autosizeTextarea(ta, 36);
          }
        }
        clearSupplementSubmissionFeedback();
        refreshSupplementFieldStates();
      });
    });

    bindAutosizeTextarea(document.getElementById("resume-notes"), 36);
    bindAutosizeTextarea(document.getElementById("job-description"), 36);

    bindComposerFields();
    bindSupplementFieldStates();
    document.getElementById("btn-submit").onclick = () => startWizard();
    bindResumeFileHistory(resumeInput);
    loadResumeNotesHistory();
  }

  function supplementCard(name) {
    return document.querySelector(`[data-supplement-card="${name}"]`);
  }

  function refreshSupplementSummary() {
    const summary = document.getElementById("resume-file-summary");
    if (!summary) return;
    const labels = [
      ["title", "标题"],
      ["resume", "简历"],
      ["jd", "JD"],
      ["notes", "注释"],
    ];
    const selected = labels.flatMap(([name, label]) => {
      const card = supplementCard(name);
      if (!card || !["ready", "busy", "error"].includes(card.dataset.state)) return [];
      const status = card.querySelector("[data-supplement-state]")?.textContent?.trim();
      return status ? [`${label}${status}`] : [];
    });
    summary.textContent = selected.length ? selected.join(" · ") : "可补充会话标题、简历、岗位 JD 和简历注释。";
  }

  function setSupplementCardState(name, state, label, error = "") {
    const card = supplementCard(name);
    if (!card) return;
    card.dataset.state = state;
    const stateLabel = card.querySelector("[data-supplement-state]");
    if (stateLabel) stateLabel.textContent = label;
    const errorEl = card.querySelector(".supplement-inline-error");
    if (errorEl) {
      errorEl.textContent = error;
      errorEl.hidden = !error;
    }
    refreshSupplementSummary();
  }

  function clearSupplementSubmissionFeedback() {
    const grid = document.getElementById("supplement-grid");
    if (!grid || grid.dataset.submitState === "busy") return;
    grid.dataset.submitState = "idle";
    const busy = document.getElementById("supplement-submit-status");
    const error = document.getElementById("supplement-submit-error");
    if (busy) busy.hidden = true;
    if (error) error.hidden = true;
  }

  function refreshSupplementFieldStates() {
    const grid = document.getElementById("supplement-grid");
    if (!grid || ["busy", "error"].includes(grid.dataset.submitState)) return;
    const title = document.getElementById("session-title")?.value?.trim() || "";
    const notes = document.getElementById("resume-notes")?.value?.trim() || "";
    const jdText = document.getElementById("job-description")?.value?.trim() || "";
    const jdFile = document.getElementById("file-jd")?.files?.[0] || null;
    const jdMode = state.jdMode || "text";
    setSupplementCardState("title", title ? "ready" : "empty", title ? "已填写" : "未填写");
    setSupplementCardState("notes", notes ? "ready" : "empty", notes ? "已填写" : "未填写");

    const jdStatus = document.getElementById("jd-file-status");
    if (jdMode === "text") {
      setSupplementCardState("jd", jdText ? "ready" : "empty", jdText ? "已填写文本" : "未添加");
      if (jdStatus) jdStatus.textContent = jdText
        ? `已填写 ${jdText.length} 个字符 · 可切换为 DOCX 上传`
        : "文本模式 · 可直接粘贴岗位职责与要求";
    } else {
      setSupplementCardState("jd", jdFile ? "ready" : "empty", jdFile ? "已选择" : "未添加");
      if (jdStatus) jdStatus.textContent = jdFile
        ? `已选择 DOCX · ${jdFile.name}`
        : "文件模式 · 点击上传框或拖拽 DOCX 文件";
    }
  }

  function setSupplementSubmissionBusy(busy) {
    const grid = document.getElementById("supplement-grid");
    if (!grid) return;
    grid.querySelectorAll("input:not([type=hidden]), textarea, button").forEach((control) => {
      control.disabled = busy;
    });
    grid.querySelectorAll('[data-drop="resume"], [data-drop="jd"]').forEach((zone) => {
      zone.setAttribute("aria-disabled", String(busy));
    });
    const status = document.getElementById("supplement-submit-status");
    if (busy) {
      clearSupplementSubmissionFeedback();
      grid.dataset.submitState = "busy";
      if (status) {
        status.textContent = "正在提交补充材料，请稍候…";
        status.hidden = false;
      }
      const stateOf = (name) => supplementCard(name)?.dataset.state || "empty";
      if (stateOf("resume") === "ready") {
        setSupplementCardState("resume", "busy", "正在上传");
      }
      if (stateOf("jd") === "ready") {
        setSupplementCardState("jd", "busy", "正在上传");
      }
      if (stateOf("title") === "ready") {
        setSupplementCardState("title", "busy", "正在提交");
      }
      if (stateOf("notes") === "ready") {
        setSupplementCardState("notes", "busy", "正在提交");
      }
    } else {
      if (status) status.hidden = true;
      if (grid.dataset.submitState === "busy") grid.dataset.submitState = "idle";
      refreshSupplementFieldStates();
    }
  }

  function setSupplementSubmissionError(message) {
    const grid = document.getElementById("supplement-grid");
    if (!grid) return;
    grid.dataset.submitState = "idle";
    refreshSupplementFieldStates();
    grid.dataset.submitState = "error";
    const error = document.getElementById("supplement-submit-error");
    if (error) {
      error.textContent = message || "补充材料提交失败，已填写内容仍保留，请重试。";
      error.hidden = false;
    }
    if (supplementCard("resume")?.dataset.state === "ready") {
      setSupplementCardState("resume", "error", "上传失败", "简历未能提交，可重新选择或保留历史简历后重试。");
    }
    if (supplementCard("jd")?.dataset.state === "ready") {
      setSupplementCardState("jd", "error", "上传失败", "岗位 JD 未能提交，可保留当前内容后重试。");
    }
  }

  function bindSupplementFieldStates() {
    const clearAndRefresh = (event) => {
      if (state.generating || event?.target?.disabled) return;
      clearSupplementSubmissionFeedback();
      refreshSupplementFieldStates();
    };
    document.getElementById("session-title")?.addEventListener("input", clearAndRefresh);
    document.getElementById("resume-notes")?.addEventListener("input", clearAndRefresh);
    document.getElementById("job-description")?.addEventListener("input", clearAndRefresh);
    document.getElementById("file-jd")?.addEventListener("change", clearAndRefresh);
    refreshSupplementFieldStates();
  }

  function bindResumeFileHistory(input, options = {}) {
    const allowDelete = options.allowDelete !== false;
    const choice = document.getElementById("resume-file-choice");
    const clear = document.getElementById("resume-file-clear");
    const remove = document.getElementById("resume-file-delete");
    const status = document.getElementById("resume-file-status");
    const filename = document.getElementById("name-resume");
    const zone = input.closest('[data-drop="resume"]');
    let items = [];
    let selectedId = "";
    let touched = false;
    let loadFailed = false;
    let deleting = false;
    choice.dataset.loading = "true";
    setSupplementCardState("resume", "loading", "正在读取");

    function render() {
      const current = items.find((item) => item.id === selectedId);
      const file = input.files[0];
      if (current && file) selectedId = "";
      const history = items.find((item) => item.id === selectedId);
      choice.value = history?.id || "";
      choice.dataset.unavailable = String(!!history && !history.available);
      zone.classList.toggle("has-file", !!history || !!file);
      if (clear) clear.hidden = !history;
      if (remove) {
        remove.hidden = !history || !allowDelete;
        remove.disabled = deleting;
      }
      if (history) {
        const saved = history.saved_at ? ` · ${history.saved_at.slice(0, 10)}` : "";
        filename.textContent = history.filename;
        status.textContent = history.available
          ? `上次使用${saved} · 点击上传框可更换文件`
          : allowDelete
            ? "上次简历已失效，请重新上传、选择本次不使用或删除历史。"
            : "上次简历已失效，请重新上传或选择本次不使用。";
        if (history.available) {
          setSupplementCardState("resume", "ready", "已载入");
        } else {
          setSupplementCardState("resume", "error", "无法载入", "上次简历已失效，请重新上传或删除这条历史。");
        }
        zone.setAttribute("aria-label", `更换简历，当前为${history.filename}`);
      } else if (file) {
        filename.textContent = file.name;
        const suffix = (file.name.split(".").pop() || "").toUpperCase();
        status.textContent = `已选择 ${suffix || "文件"} · 点击上传框可重新选择`;
        setSupplementCardState("resume", "ready", "已选择");
        zone.setAttribute("aria-label", `更换简历，当前为${file.name}`);
      } else {
        filename.textContent = "";
        status.textContent = loadFailed
          ? "暂时无法读取上次简历，可上传 PDF 或 DOCX 文件。"
          : "点击整框或拖拽 PDF / DOCX 文件";
        if (loadFailed) {
          setSupplementCardState("resume", "error", "读取失败", "暂时无法读取上次简历，可重新上传文件。");
        } else {
          setSupplementCardState("resume", "empty", "未添加");
        }
        zone.setAttribute("aria-label", "上传简历");
      }
    }

    input.addEventListener("change", () => {
      touched = true;
      selectedId = "";
      clearSupplementSubmissionFeedback();
      render();
    });
    clear?.addEventListener("click", (event) => {
      event.stopPropagation();
      touched = true;
      selectedId = "";
      input.value = "";
      clearSupplementSubmissionFeedback();
      render();
      zone.focus({ preventScroll: true });
    });
    remove?.addEventListener("click", async (event) => {
      event.stopPropagation();
      const item = items.find((row) => row.id === selectedId);
      if (deleting || !item) return;
      deleting = true;
      render();
      try {
        if (!(await confirmUiAction({
          title: "删除历史简历？",
          message: `将从本机简历历史删除「${item.filename}」。已完成的复盘仍保留当时使用的文件。`,
          confirmText: "删除历史",
          danger: true,
        }))) return;
        await api(`/resume-files/history/${encodeURIComponent(item.id)}`, { method: "DELETE" });
        if (!zone.isConnected) return;
        touched = true;
        items = items.filter((row) => row.id !== item.id);
        selectedId = "";
        render();
      } catch (error) {
        if (zone.isConnected) {
          status.textContent = error.message;
          setSupplementCardState("resume", "error", "删除失败", error.message);
        }
      } finally {
        deleting = false;
        if (zone.isConnected) render();
      }
    });
    (async () => {
      let defaultId = "";
      try {
        const data = await api("/resume-files/history");
        items = data.items || [];
        defaultId = data.default_id || "";
      } catch {
        loadFailed = true;
      } finally {
        delete choice.dataset.loading;
        if (zone.isConnected) {
          if (!touched) selectedId = defaultId;
          render();
        }
      }
    })();
  }

  function setComposerFieldError(id, message = "") {
    const error = document.getElementById(`${id}-error`);
    if (!error) return;
    const field = document.getElementById(id);
    const target = field.closest("[data-drop]") || field;
    error.hidden = !message;
    error.textContent = message;
    if (message) target.setAttribute("aria-invalid", "true");
    else target.removeAttribute("aria-invalid");
  }

  function validateComposerFields(checks) {
    let firstInvalid;
    checks.forEach(([id, message]) => {
      setComposerFieldError(id, message);
      if (message && !firstInvalid) firstInvalid = document.getElementById(id);
    });
    if (!firstInvalid) return true;
    (firstInvalid.closest("[data-drop]") || firstInvalid).focus();
    return false;
  }

  function bindComposerFields() {
    const panel = els.workspace.querySelector(".composer-panel");
    const clear = (event) => {
      if (event.target.id) setComposerFieldError(event.target.id);
    };
    panel.addEventListener("input", clear);
    panel.addEventListener("change", clear);
    const optional = panel.querySelector(".composer-optional");
    optional.addEventListener("toggle", () => {
      if (optional.open) {
        optional.querySelectorAll(".autosize-textarea").forEach((field) => autosizeTextarea(field, 36));
      }
    });
  }

  async function loadResumeNotesHistory() {
    const listEl = document.getElementById("notes-history-list");
    const countEl = document.getElementById("notes-history-count");
    if (!listEl) return;
    try {
      const data = await api("/resume-notes/history?limit=10");
      const items = data.items || [];
      if (countEl) countEl.textContent = `${items.length} 条`;
      if (!items.length) {
        listEl.innerHTML = `<div class="notes-history-empty">暂无历史。填写注释并提交后会自动保存在这里。</div>`;
        return;
      }
      listEl.innerHTML = items
        .map((it) => {
          const preview = escapeHtml(it.preview || it.text || "");
          const when = escapeHtml((it.saved_at || "").replace("T", " ").slice(0, 16));
          return `
            <div class="notes-history-item" data-id="${escapeHtml(it.id)}">
              <button type="button" class="notes-history-pick" title="点击填入注释框">
                <span class="notes-history-preview">${preview}</span>
                <span class="notes-history-meta">${when}</span>
              </button>
              <button type="button" class="notes-history-del" title="删除这条历史" aria-label="删除">×</button>
            </div>`;
        })
        .join("");

      listEl.querySelectorAll(".notes-history-item").forEach((row) => {
        const id = row.dataset.id;
        const full = items.find((x) => x.id === id);
        row.querySelector(".notes-history-pick")?.addEventListener("click", () => {
          const ta = document.getElementById("resume-notes");
          if (!ta || !full) return;
          ta.value = full.text || "";
          autosizeTextarea(ta, 36);
          refreshSupplementFieldStates();
          ta.focus();
          toast("已填入历史注释", "ok");
        });
        row.querySelector(".notes-history-del")?.addEventListener("click", async (e) => {
          e.stopPropagation();
          if (!id) return;
          try {
            await api(`/resume-notes/history/${encodeURIComponent(id)}`, { method: "DELETE" });
            toast("已删除", "ok");
            loadResumeNotesHistory();
          } catch (err) {
            toast(err.message || "删除失败", "error");
          }
        });
      });
    } catch (e) {
      if (countEl) countEl.textContent = "加载失败";
      listEl.innerHTML = `<div class="notes-history-empty">历史加载失败：${escapeHtml(
        e.message || String(e)
      )}</div>`;
    }
  }

  function parseQuestionCards(text) {
    const raw = String(text || "").replace(/\r\n/g, "\n").trim();
    if (!raw) return [{ body: "" }];
    const parts = raw.split(/\n(?=\d+[\.、．]\s*)/);
    const items = parts
      .map((p) => ({
        body: p.replace(/^\d+[\.、．]\s*/, "").replace(/\s+$/g, ""),
      }))
      .filter((it) => it.body.length > 0);
    return items.length ? items : [{ body: "" }];
  }

  function serializeQuestionCards(items) {
    return items
      .map((it, i) => `${i + 1}. ${String(it.body || "").trim()}`)
      .join("\n");
  }

  function parseQaCards(md) {
    const raw = String(md || "").replace(/\r\n/g, "\n").trim();
    if (!raw) return [{ body: "" }];
    const parts = raw.split(/(?=^##\s*Q\d+)/m).map((p) => p.trim()).filter(Boolean);
    const items = [];
    for (const block of parts) {
      if (!/^##\s*Q\d+/m.test(block)) continue;
      // 去掉机器序号标题前缀，保留「话题：…」及问/答正文供用户编辑
      const body = block.replace(/^##\s*Q\d+\s*[｜|]\s*/, "").trim();
      items.push({ body });
    }
    return items.length ? items : [{ body: "" }];
  }

  function serializeQaCards(items) {
    return items
      .map((it, i) => {
        let body = String(it.body || "").trim();
        if (!body) body = "话题：待确认\n**问：**\n**答：**";
        if (/^话题\s*[：:]/.test(body)) {
          return `## Q${i + 1}｜${body}`;
        }
        if (/^##\s*话题\s*[：:]/.test(body)) {
          return body.replace(/^##\s*/, `## Q${i + 1}｜`);
        }
        return `## Q${i + 1}｜话题：待确认\n${body}`;
      })
      .join("\n\n");
  }

  function showWizardAlert(message, title = "无法进入下一步") {
    let backdrop = document.getElementById("wizard-alert-modal");
    if (!backdrop) {
      backdrop = document.createElement("div");
      backdrop.id = "wizard-alert-modal";
      backdrop.className = "modal-backdrop";
      backdrop.hidden = true;
      backdrop.innerHTML = `
        <div class="modal-card" role="dialog" aria-labelledby="wizard-alert-title">
          <h3 id="wizard-alert-title"></h3>
          <p class="hint" id="wizard-alert-msg"></p>
          <div class="modal-actions">
            <button type="button" class="btn-primary" id="wizard-alert-ok">知道了</button>
          </div>
        </div>`;
      document.body.appendChild(backdrop);
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.hidden = true;
      });
      backdrop.querySelector("#wizard-alert-ok").onclick = () => {
        backdrop.hidden = true;
      };
    }
    backdrop.querySelector("#wizard-alert-title").textContent = title;
    backdrop.querySelector("#wizard-alert-msg").textContent = message;
    backdrop.hidden = false;
  }

  function showWizardConfirm({ title, message, confirmText = "确认", onConfirm }) {
    let backdrop = document.getElementById("wizard-confirm-modal");
    if (!backdrop) {
      backdrop = document.createElement("div");
      backdrop.id = "wizard-confirm-modal";
      backdrop.className = "modal-backdrop";
      backdrop.hidden = true;
      backdrop.innerHTML = `
        <div class="modal-card" role="dialog" aria-labelledby="wizard-confirm-title">
          <h3 id="wizard-confirm-title"></h3>
          <p class="hint" id="wizard-confirm-msg"></p>
          <div class="modal-actions">
            <button type="button" class="btn-ghost" id="wizard-confirm-cancel">取消</button>
            <button type="button" class="btn-danger" id="wizard-confirm-ok">确认</button>
          </div>
        </div>`;
      document.body.appendChild(backdrop);
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.hidden = true;
      });
      backdrop.querySelector("#wizard-confirm-cancel").onclick = () => {
        backdrop.hidden = true;
      };
    }
    backdrop.querySelector("#wizard-confirm-title").textContent = title || "请确认";
    backdrop.querySelector("#wizard-confirm-msg").textContent = message || "";
    const ok = backdrop.querySelector("#wizard-confirm-ok");
    ok.textContent = confirmText;
    ok.onclick = () => {
      backdrop.hidden = true;
      if (typeof onConfirm === "function") onConfirm();
    };
    backdrop.hidden = false;
  }

  function autosizeTextarea(ta, minPx = 32) {
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = `${Math.max(ta.scrollHeight, minPx)}px`;
  }

  function autosizeWizardTextarea(ta) {
    autosizeTextarea(ta, 32);
  }

  function bindAutosizeTextarea(ta, minPx = 32) {
    if (!ta) return;
    const grow = () => autosizeTextarea(ta, minPx);
    ta.addEventListener("input", grow);
    // 初始按内容（含空）收成一行起
    requestAnimationFrame(grow);
  }

  function bindWizardChrome(step, sid, getCurrentContent) {
    const backBtn =
      step === "questions" || step === "qa"
        ? `<button type="button" class="btn-secondary" id="wizard-back">返回上一步</button>`
        : "";
    els.topbarActions.innerHTML = `
      ${backBtn}
      <button type="button" class="btn-ghost" id="wizard-exit">退出</button>
    `;
    document.getElementById("wizard-exit").onclick = () => {
      showNewView();
      loadSessions();
      toast("已退出当前澄清流程，会话仍保留在侧边栏", "ok");
    };
    const back = document.getElementById("wizard-back");
    if (back) {
      back.onclick = async () => {
        if (state.generating) return;
        const content = typeof getCurrentContent === "function" ? getCurrentContent() : "";
        back.disabled = true;
        try {
          const data = await api(`/sessions/${encodeURIComponent(sid)}/wizard/back`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ from_step: step, content }),
          });
          await loadSessions();
          if (data.workflow_step === "transcript") {
            renderWizardStep("transcript", data);
          } else {
            renderWizardStep("questions", data);
          }
          toast(data.message || "已返回上一步", "ok");
        } catch (e) {
          toast(e.message || "返回失败", "error");
          back.disabled = false;
        }
      };
    }
  }

  function splitTranscriptTurns(text) {
    const marker = /^[ \t]*(面试官|候选人|我|说话人[ \t]*\d+|说话人待确认|角色待确认)[ \t]*[：:][ \t]*/gm;
    const matches = [...text.matchAll(marker)];
    const turns = [];
    const add = (role, prefix, raw) => {
      const trailing = raw.match(/(?:\r\n|\n|\r)[\s]*$/)?.[0] || "";
      const body = trailing ? raw.slice(0, -trailing.length) : raw;
      turns.push({ role, prefix, original: body, body, trailing });
    };
    if (!matches.length) {
      add("说话人待确认", "", text);
      return turns;
    }
    if (matches[0].index > 0) add("文稿开头", "", text.slice(0, matches[0].index));
    matches.forEach((match, index) => {
      const end = matches[index + 1]?.index ?? text.length;
      add(match[1], match[0], text.slice(match.index + match[0].length, end));
    });
    return turns;
  }

  function bindTranscriptEditor(content) {
    const container = document.getElementById("transcript-turns");
    const full = document.getElementById("wizard-editor");
    const toggle = document.getElementById("transcript-mode");
    let turns = [];
    let fullOriginal = content;
    const fromTextarea = (value, original) => {
      const normalized = original.replace(/\r\n?/g, "\n");
      if (value === normalized) return original;
      const newline = original.match(/\r\n|\n|\r/)?.[0] || "\n";
      return value.replace(/\n/g, newline);
    };
    const collectTurns = () => turns.map(({ prefix, body, trailing }) => prefix + body + trailing).join("");
    function showTurns(text) {
      turns = splitTranscriptTurns(text);
      container.innerHTML = turns.map(({ role, body }, index) => {
        if (!role || (role === "文稿开头" && !body.trim())) return "";
        const kind = role === "面试官" ? "interviewer" : ["候选人", "我"].includes(role) ? "candidate" : "neutral";
        return `
          <article class="transcript-turn" data-turn="${index}">
            <span class="transcript-role" data-kind="${kind}">${escapeHtml(role)}</span>
            <div class="transcript-turn-text">
              <p>${escapeHtml(body)}</p>
              <textarea rows="2" hidden aria-label="${escapeHtml(role)}，第 ${index + 1} 段"></textarea>
            </div>
            <button type="button" class="btn-ghost transcript-edit" aria-label="编辑第 ${index + 1} 段">编辑</button>
          </article>`;
      }).join("");
    }
    container.addEventListener("click", (event) => {
      const button = event.target.closest(".transcript-edit");
      if (!button) return;
      const row = button.closest("[data-turn]");
      const turn = turns[Number(row.dataset.turn)];
      const field = row.querySelector("textarea");
      const preview = row.querySelector(".transcript-turn-text p");
      const editing = field.hidden;
      field.hidden = !editing;
      preview.hidden = editing;
      button.textContent = editing ? "完成" : "编辑";
      button.setAttribute("aria-label", `${editing ? "完成编辑" : "编辑"}第 ${Number(row.dataset.turn) + 1} 段`);
      if (editing) {
        field.value = turn.body;
        autosizeTextarea(field, 52);
        field.focus();
      } else {
        preview.textContent = turn.body;
      }
    });
    container.addEventListener("input", (event) => {
      const field = event.target;
      if (field.tagName !== "TEXTAREA") return;
      const turn = turns[Number(field.closest("[data-turn]").dataset.turn)];
      turn.body = fromTextarea(field.value, turn.original);
      autosizeTextarea(field, 52);
    });
    toggle.addEventListener("click", () => {
      const openFull = full.hidden;
      if (openFull) {
        fullOriginal = collectTurns();
        full.value = fullOriginal;
      } else {
        showTurns(fromTextarea(full.value, fullOriginal));
      }
      full.hidden = !openFull;
      container.hidden = openFull;
      toggle.textContent = openFull ? "按发言查看" : "编辑全文";
      if (openFull) full.focus();
    });
    showTurns(content);
    return () => full.hidden ? collectTurns() : fromTextarea(full.value, fullOriginal);
  }

  function renderWizardStep(step, data) {
    const sid = data.session_id;
    state.activeId = sid;
    let title = "";
    let hint = data.message || "";
    let stageNote = "";
    let content = "";
    let nextLabel = "下一步";
    if (step === "transcript") {
      title = "步骤 1/3 · 转写文稿";
      stageNote =
        "先快速核对对话内容。需要修改时，可以编辑单段或切换到全文。";
      content = data.cleaned_transcript || "";
      nextLabel = "确认并澄清问题";
    } else if (step === "questions") {
      title = "步骤 2/3 · 澄清问题";
      stageNote =
        "文本澄清阶段2/3，本阶段用于确认面试官所问问题，请确认对应问题以及问题背景是否正确";
      content = data.clarified_questions || "";
      nextLabel = "确认并生成问答对";
    } else {
      title = "步骤 3/3 · 问答对";
      stageNote = "文本澄清阶段3/3，本阶段用于校验问答对，重点关注问题即可";
      content = data.interview_qa_md || "";
      nextLabel = "开始逐题分析";
    }
    els.topbarTitle.textContent = title;

    // 3 步 stepper：转写 → 问题 → 问答
    const stepIndex = step === "transcript" ? 0 : step === "questions" ? 1 : 2;
    const stepLabels = ["转写", "问题", "问答"];
    const stepperHtml = `
      <ol class="wizard-stepper" aria-label="澄清进度">
        ${stepLabels
          .map((lb, i) => {
            const cls = i < stepIndex ? "is-done" : i === stepIndex ? "is-active" : "";
            const mark = i < stepIndex ? "✓" : String(i + 1);
            return `<li class="wizard-step ${cls}">
              <span class="wizard-step-dot">${mark}</span>
              <span class="wizard-step-label">${lb}</span>
            </li>`;
          })
          .join("")}
      </ol>`;

    if (step === "transcript") {
      els.workspace.innerHTML = `
        <div class="panel transcript-review">
          ${stepperHtml}
          <p class="wizard-stage-note">${escapeHtml(stageNote)}</p>
          ${hint ? `<p class="lead" style="margin-top:0.5rem">${escapeHtml(hint)}</p>` : ""}
          ${data.audio_speaker_notice ? `<div class="warnings" role="status">${escapeHtml(data.audio_speaker_notice)}</div>` : ""}
          <div class="transcript-toolbar">
            <h2>核对文稿</h2>
            <button type="button" class="btn-ghost" id="transcript-mode">编辑全文</button>
          </div>
          <div id="transcript-turns" class="transcript-turns"></div>
          <textarea id="wizard-editor" rows="14" aria-label="编辑完整文稿" hidden></textarea>
          <div class="form-actions transcript-actions">
            <button type="button" class="btn-primary" id="wizard-next">${escapeHtml(nextLabel)}</button>
            <div class="progress-panel" id="progress-panel"><div id="progress-label"></div></div>
          </div>
        </div>
      `;
      const getContent = bindTranscriptEditor(content);
      bindWizardChrome(step, sid, getContent);
      document.getElementById("wizard-next").onclick = () => confirmTranscript(sid, getContent());
      return;
    }

    let items =
      step === "questions" ? parseQuestionCards(content) : parseQaCards(content);
    if (!items.length) items = [{ body: "" }];

    const numLabel = (i) => (step === "questions" ? `${i + 1}` : `Q${i + 1}`);

    const syncBodiesFromDom = () => {
      document.querySelectorAll(".wizard-card-body").forEach((ta) => {
        const idx = Number(ta.dataset.body);
        if (!Number.isNaN(idx) && items[idx]) items[idx].body = ta.value;
      });
    };

    const collectSerialized = () => {
      syncBodiesFromDom();
      return step === "questions"
        ? serializeQuestionCards(items)
        : serializeQaCards(items);
    };

    const paintCards = () => {
      const list = document.getElementById("wizard-card-list");
      if (!list) return;
      list.innerHTML = items
        .map((it, i) => {
          return `
          <div class="wizard-card" data-index="${i}">
            <span class="wizard-card-num" aria-hidden="true">${numLabel(i)}</span>
            <textarea class="wizard-card-body" data-body="${i}" rows="1" placeholder="${
              step === "questions"
                ? "编辑问题内容（可含背景说明）"
                : "编辑本问答：话题 / 问 / 答（序号由系统自动生成）"
            }">${escapeHtml(it.body || "")}</textarea>
            <button type="button" class="btn-ghost wizard-card-del" data-del="${i}" title="删除此题">删除</button>
            <div class="wizard-card-add-zone" title="在下方添加一题">
              <button type="button" class="wizard-card-add" data-add-after="${i}" aria-label="在下方添加一题">+</button>
            </div>
          </div>`;
        })
        .join("");

      list.querySelectorAll(".wizard-card-body").forEach((ta) => {
        autosizeWizardTextarea(ta);
        ta.addEventListener("input", () => {
          const idx = Number(ta.dataset.body);
          if (!Number.isNaN(idx) && items[idx]) items[idx].body = ta.value;
          autosizeWizardTextarea(ta);
        });
      });
      list.querySelectorAll("[data-del]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const idx = Number(btn.getAttribute("data-del"));
          if (Number.isNaN(idx)) return;
          showWizardConfirm({
            title: "确认删除？",
            message: `将删除第 ${idx + 1} 题，删除后序号会自动重排。`,
            confirmText: "删除",
            onConfirm: () => {
              syncBodiesFromDom();
              items.splice(idx, 1);
              if (!items.length) items = [{ body: "" }];
              paintCards();
            },
          });
        });
      });
      list.querySelectorAll("button.wizard-card-add").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          syncBodiesFromDom();
          const idx = Number(btn.getAttribute("data-add-after"));
          if (Number.isNaN(idx)) return;
          items.splice(idx + 1, 0, { body: "" });
          paintCards();
          const nextTa = document.querySelector(`.wizard-card-body[data-body="${idx + 1}"]`);
          nextTa?.focus();
        });
      });
    };

    els.workspace.innerHTML = `
      <div class="panel">
        ${stepperHtml}
        <p class="wizard-stage-note">【${escapeHtml(stageNote)}】</p>
        ${hint ? `<p class="lead" style="margin-top:0.5rem">${escapeHtml(hint)}</p>` : ""}
        <div class="field-block">
          <label>${step === "questions" ? "问题列表（一题一框，序号自动排列）" : "问答对（一题一框，序号自动排列）"}</label>
          <div id="wizard-card-list" class="wizard-card-list"></div>
        </div>
        <div class="form-actions">
          <button type="button" class="btn-primary" id="wizard-next">${escapeHtml(nextLabel)}</button>
        </div>
        <div class="progress-panel" id="progress-panel"><div id="progress-label"></div></div>
      </div>
    `;
    bindWizardChrome(step, sid, collectSerialized);
    paintCards();

    document.getElementById("wizard-next").onclick = () => {
      syncBodiesFromDom();
      const emptyIndexes = [];
      items.forEach((it, i) => {
        if (!String(it.body || "").trim()) emptyIndexes.push(i + 1);
      });
      if (!items.length || emptyIndexes.length) {
        const detail = emptyIndexes.length
          ? `第 ${emptyIndexes.join("、")} 题内容为空。请补齐内容，或删除空框后再继续。`
          : "当前没有题目，请至少添加一题并填写内容。";
        showWizardAlert(detail);
        return;
      }
      const text = collectSerialized();
      if (step === "questions") confirmQuestions(sid, text);
      else startAnalyze(sid, text);
    };
  }

  function renderAudioProgress(sessionId) {
    const labels = {
      audio_preparing: "正在把多声道录音转换为单声道",
      audio_uploading: "正在上传录音至阿里云",
      audio_recognizing: "正在识别录音并区分说话人",
      audio_cleanup: "正在整理转写文稿",
    };
    const base = "/sessions/" + encodeURIComponent(sessionId) + "/wizard/audio/";
    els.workspace.innerHTML = `<section class="panel audio-wait-panel">
      <h2>准备转写文稿</h2>
      <ol class="audio-wait-steps" aria-label="录音处理阶段">
        <li data-audio-stage="audio_preparing" hidden>转换声道</li>
        <li data-audio-stage="audio_uploading">上传录音</li>
        <li data-audio-stage="audio_recognizing">识别语音</li>
        <li data-audio-stage="audio_cleanup">整理文稿</li>
      </ol>
      <div class="progress-panel visible"><div id="audio-wait"></div></div>
      <div class="form-actions" id="audio-wait-actions"></div>
    </section>`;
    const panel = els.workspace.firstElementChild;
    const status = panel.querySelector("#audio-wait");
    const actions = panel.querySelector("#audio-wait-actions");
    let started = Date.now();
    const stepList = [...panel.querySelectorAll("[data-audio-stage]")];
    function paintAudio(label, step = "", phase = "running", hint = "完成后会打开转写稿供你校对。") {
      const current = stepList.findIndex((item) => item.dataset.audioStage === step);
      stepList.forEach((item, index) => {
        item.classList.toggle("done", index < current);
        if (index === current) item.setAttribute("aria-current", "step");
        else item.removeAttribute("aria-current");
      });
      paintWait(status, { label, hint, started, phase });
    }
    paintAudio("正在读取录音进度…");
    function addAction(text, action) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn btn-primary";
      button.textContent = text;
      button.addEventListener("click", action);
      actions.append(button);
    }
    async function poll() {
      if (!panel.isConnected || state.activeId !== sessionId) return;
      try {
        const data = await api(base + "status");
        if (!panel.isConnected || state.activeId !== sessionId) return;
        stepList[0].hidden = !data.needs_mono_conversion;
        if (!data.step.startsWith("audio_")) {
          await loadSessions();
          if (panel.isConnected && state.activeId === sessionId) await openSession(sessionId);
          return;
        }
        if (data.active) {
          paintAudio(labels[data.step] || "正在处理录音…", data.step);
          setTimeout(poll, 2000);
          return;
        }
        paintAudio(data.error || "录音处理已中断。", data.step, "error", "可以从当前阶段重试。");
        await loadSessions();
        const retryLabel = data.step === "audio_preparing" ? "重试转换"
          : data.raw_available ? "重试整理" : "重试识别";
        addAction(retryLabel, () => retry(false));
        if (data.raw_available) addAction("使用原始转写", () => retry(true));
      } catch (e) {
        if (!panel.isConnected) return;
        paintAudio("暂时无法读取录音进度。", "", "error", e.message || "可以重试查询。");
        addAction("重试查询", () => {
          actions.replaceChildren();
          poll();
        });
      }
    }
    async function retry(useRaw) {
      actions.querySelectorAll("button").forEach((button) => { button.disabled = true; });
      started = Date.now();
      paintAudio(useRaw ? "正在准备原始转写…" : "正在重新提交处理…");
      try {
        await api(base + "retry?use_raw=" + useRaw, { method: "POST" });
        actions.replaceChildren();
        await poll();
      } catch (e) {
        paintAudio(e.message || "重试失败。", "", "error", "可以再次重试。");
        actions.querySelectorAll("button").forEach((button) => { button.disabled = false; });
      }
    }
    poll();
  }

  async function startWizard() {
    if (state.generating) return;
    const position = document.getElementById("session-position")?.value?.trim() || "";
    const dialogue = document.getElementById("file-dialogue")?.files?.[0];
    const resume = document.getElementById("file-resume")?.files?.[0];
    const resumeChoice = document.getElementById("resume-file-choice");
    if (!resume && resumeChoice?.dataset.loading) {
      toast("正在读取历史简历，请稍候。", "");
      return;
    }
    if (!resume && resumeChoice?.dataset.unavailable === "true") {
      const zone = document.querySelector('[data-drop="resume"]');
      zone?.focus();
      toast("上次简历已失效，请重新上传，或点「本次不使用」后继续。", "error");
      return;
    }
    const resumeNotes = document.getElementById("resume-notes")?.value?.trim() || "";
    const jdMode = state.jdMode || "text";
    const jdFile =
      jdMode === "file" ? document.getElementById("file-jd")?.files?.[0] : null;
    const jdText =
      jdMode === "text"
        ? document.getElementById("job-description")?.value?.trim() || ""
        : "";
    const title = document.getElementById("session-title")?.value?.trim() || "";
    const company = document.getElementById("session-company")?.value?.trim() || "";
    const interviewRound = document.getElementById("session-round")?.value?.trim() || "";
    const interviewDate = document.getElementById("session-date")?.value || "";
    const interviewResult = document.getElementById("session-result")?.value || "";
    const btn = document.getElementById("btn-submit");
    const panel = document.getElementById("progress-panel");
    const lab = document.getElementById("progress-label");

    const audio = document.querySelector('#dialogue-mode-toggle [data-dialogue-mode="audio"]')
      ?.getAttribute("aria-pressed") === "true";
    let dialogueError = "";
    if (!dialogue) dialogueError = audio ? "请先上传面试录音。" : "请先上传面试文稿。";
    else if (audio && !/\.(mp3|m4a|wav)$/i.test(dialogue.name)) dialogueError = "请选择 MP3、M4A 或 WAV 录音。";
    else if (!audio && !/\.docx$/i.test(dialogue.name)) dialogueError = "请选择 DOCX 文稿。";
    else if (audio && dialogue.size > 100 * 1024 * 1024) dialogueError = "录音文件不能超过 100 MB。";
    if (!validateComposerFields([
      ["session-position", position ? "" : "请填写面试岗位。"],
      ["file-dialogue", dialogueError],
    ])) return;

    const fd = new FormData();
    fd.append("dialogue", dialogue);
    fd.append("position", position);
    if (resume) fd.append("resume", resume);
    else if (resumeChoice?.value) fd.append("resume_history_id", resumeChoice.value);
    if (resumeNotes) fd.append("resume_notes", resumeNotes);
    if (jdText) fd.append("job_description", jdText);
    if (jdFile) fd.append("jd_file", jdFile);
    if (title) fd.append("title", title);
    if (company) fd.append("company", company);
    if (interviewRound) fd.append("interview_round", interviewRound);
    if (interviewDate) fd.append("interview_date", interviewDate);
    if (interviewResult) fd.append("interview_result", interviewResult);

    state.generating = true;
    setSupplementSubmissionBusy(true);
    const loading = document.getElementById("review-loading");
    const loadingStatus = document.getElementById("review-loading-status");
    const buttonLabel = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "处理中…";
    panel.classList.remove("visible");
    loadingStatus.textContent = audio ? "正在提交面试录音…" : "正在读取面试文稿…";
    document.getElementById("review-loading-hint").textContent = audio
      ? "提交后将进入录音识别进度" : "完成后将进入文稿核对";
    loading.showModal();
    const waitMessage = setTimeout(() => {
      loadingStatus.textContent = audio ? "录音仍在提交，请稍候…" : "文稿仍在处理，请稍候…";
    }, 6000);
    startStageTimer(
      audio ? "正在提交面试录音…" : "正在读取面试文稿并准备问答整理…",
      undefined,
      audio ? "提交后可以查看录音识别进度。" : "处理完成后，你可以先核对文稿。",
    );

    try {
      const res = await activationFetch(`${API}/sessions/wizard/start`, { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.resume_history_warning) toast(data.resume_history_warning, "error");
      stopStageTimer();
      await loadSessions();
      if (!panel?.isConnected) return;
      if (audio) {
        await openSession(data.session_id);
        return;
      }
      renderWizardStep("transcript", data);
      toast("转写完成，请核对", "ok");
    } catch (e) {
      stopStageTimer();
      setSupplementSubmissionError(e.message || "补充材料提交失败，已填写内容仍保留，请重试。");
      toast(e.message || "启动失败", "error");
      panel.classList.add("visible");
      paintWait(lab, { label: e.message || "启动失败。", hint: "已填写的材料仍在，可重新开始。", phase: "error" });
    } finally {
      state.generating = false;
      setSupplementSubmissionBusy(false);
      clearTimeout(waitMessage);
      loading.close();
      if (btn.isConnected) {
        btn.innerHTML = buttonLabel;
        btn.disabled = false;
        btn.focus({ preventScroll: true });
      }
    }
  }

  async function confirmTranscript(sessionId, content) {
    if (state.generating) return;
    if (!content.trim()) {
      toast("转写文稿不能为空", "error");
      return;
    }
    state.generating = true;
    const btn = document.getElementById("wizard-next");
    const lab = document.getElementById("progress-label");
    const panel = document.getElementById("progress-panel");
    if (btn) btn.disabled = true;
    if (panel) panel.classList.add("visible");
    startStageTimer("正在提取面试官的问题…", undefined, "完成后可以核对和编辑问题列表。");
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/wizard/confirm-transcript`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content }),
      });
      stopStageTimer();
      await loadSessions();
      if (!panel?.isConnected) return;
      renderWizardStep("questions", data);
      toast(
        data.skipped_llm ? "转写未修改，已恢复上次问题列表" : "问题澄清完成，请核对",
        "ok"
      );
    } catch (e) {
      stopStageTimer();
      toast(e.message, "error");
      paintWait(lab, { label: e.message || "整理问题失败。", hint: "文稿仍在，可重新提交。", phase: "error" });
      if (btn) btn.disabled = false;
    } finally {
      state.generating = false;
    }
  }

  async function confirmQuestions(sessionId, content) {
    if (state.generating) return;
    if (!content.trim()) {
      toast("问题列表不能为空", "error");
      return;
    }
    state.generating = true;
    const btn = document.getElementById("wizard-next");
    const lab = document.getElementById("progress-label");
    const panel = document.getElementById("progress-panel");
    if (btn) btn.disabled = true;
    if (panel) panel.classList.add("visible");
    startStageTimer("正在匹配问题和原回答…", undefined, "完成后可以核对每道题对应的原回答。");
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/wizard/confirm-questions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content }),
      });
      stopStageTimer();
      await loadSessions();
      if (!panel?.isConnected) return;
      renderWizardStep("qa", data);
      toast(
        data.skipped_llm ? "问题未修改，已恢复上次问答对" : "问答对已生成，请核对",
        "ok"
      );
    } catch (e) {
      stopStageTimer();
      toast(e.message, "error");
      paintWait(lab, { label: e.message || "匹配问答失败。", hint: "问题列表仍在，可重新提交。", phase: "error" });
      if (btn) btn.disabled = false;
    } finally {
      state.generating = false;
    }
  }

  async function startAnalyze(sessionId, qaMd) {
    if (state.generating) return;
    if (!qaMd.trim()) {
      toast("问答内容不能为空", "error");
      return;
    }
    state.generating = true;
    const btn = document.getElementById("wizard-next");
    if (btn) btn.disabled = true;

    const job = state.live = {
      sessionId,
      qaMd,
      title: state.detail?.meta?.title || "面试复盘",
      position: state.detail?.meta?.position || "",
      company: state.detail?.meta?.company || "",
      interviewRound: state.detail?.meta?.interview_round || "",
      interviewDate: state.detail?.meta?.interview_date || "",
      interviewResult: state.detail?.meta?.interview_result || "",
      qaItems: [],
      analyses: [],
      completedCount: 0,
      totalCount: 0,
      reviewMd: "",
      jd: state.detail?.job_description || "",
      resumeNotes: state.detail?.resume_notes || "",
      resumeFilename: state.detail?.meta?.resume_filename || "",
      hasResume: !!state.detail?.meta?.has_resume,
      warnings: [],
      done: false,
      paused: false,
    };
    state.activeId = sessionId;
    state.tab = "per_qa";
    state.qaIndex = 0;
    startStageTimer("正在准备逐题分析…", 3);
    renderResultView();

    try {
      const detail = await api(`/sessions/${encodeURIComponent(sessionId)}`);
      if (state.live !== job) return;
      state.detail = detail;
      job.title = detail.meta?.title || job.title;
      job.position = detail.meta?.position || job.position;
      job.company = detail.meta?.company || "";
      job.interviewRound = detail.meta?.interview_round || "";
      job.interviewDate = detail.meta?.interview_date || "";
      job.interviewResult = detail.meta?.interview_result || "";
      job.jd = detail.job_description || "";
      job.resumeNotes = detail.resume_notes || "";
      job.resumeFilename = detail.meta?.resume_filename || "";
      job.hasResume = !!detail.meta?.has_resume;
      job.qaItems = detail.qa_items || [];
      job.analyses = detail.analyses || [];
      job.completedCount = uniqueCompletedCount(job.analyses);
      job.totalCount = job.qaItems.filter((item) => !isTwoSegmentQa(item)).length;
      renderResultView();

      const response = await activationFetch(`${API}/sessions/${encodeURIComponent(sessionId)}/wizard/analyze/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: qaMd }),
      });
      const refresh = () => {
        const current = els.workspace.querySelector(".per-qa-scroll");
        const top = current?.scrollTop || 0;
        const oldElement = document.activeElement;
        const focusId = current?.contains(oldElement) ? oldElement.id : "";
        renderResultView();
        const next = els.workspace.querySelector(".per-qa-scroll");
        if (next) next.scrollTop = top;
        if (focusId) document.getElementById(focusId)?.focus({ preventScroll: true });
      };
      await readEventStream(response, (chunk) => {
        if (state.live !== job) return;
        const error = handleSseChunk(chunk, { onEnterResult: refresh });
        if (error) throw new Error(error);
      });
      if (state.live !== job) return;
      if (!job.done) throw new Error("进度连接已关闭。已保存的题目可以继续查看。");
      stopStageTimer();
      toast("分析完成", "ok");
      const [, fresh] = await Promise.allSettled([
        loadSessions(), api(`/sessions/${encodeURIComponent(sessionId)}`),
      ]);
      if (state.live === job && fresh.status === "fulfilled") {
        state.detail = fresh.value;
        state.live = null;
        refresh();
      }
    } catch (error) {
      if (state.live !== job) return;
      stopStageTimer();
      job.error = error.message || "分析暂时中断，可以继续剩余题目。";
      renderResultView();
    } finally {
      state.generating = false;
    }
  }

  function setupDrop(zone, input, nameEl, exts) {
    if (!zone || !input) return;
    // 整框点击即选文件（已隐藏系统「选择文件」按钮）
    zone.addEventListener("click", (e) => {
      if (zone.getAttribute("aria-disabled") === "true") return;
      if (e.target === input || e.target.closest("button, a, select, textarea")) return;
      e.preventDefault();
      input.click();
    });
    zone.addEventListener("keydown", (e) => {
      if (zone.getAttribute("aria-disabled") === "true") return;
      if (e.target.closest("button, a, input, select, textarea")) return;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        input.click();
      }
    });
    ["dragenter", "dragover"].forEach((ev) => {
      zone.addEventListener(ev, (e) => {
        e.preventDefault();
        if (zone.getAttribute("aria-disabled") === "true") return;
        zone.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((ev) => {
      zone.addEventListener(ev, (e) => {
        e.preventDefault();
        zone.classList.remove("dragover");
      });
    });
    zone.addEventListener("drop", (e) => {
      if (zone.getAttribute("aria-disabled") === "true") return;
      const file = e.dataTransfer.files?.[0];
      if (!file) return;
      const lower = file.name.toLowerCase();
      if (!exts.some((x) => lower.endsWith(x))) {
        toast(`请上传 ${exts.join(" / ")} 文件`, "error");
        return;
      }
      const dt = new DataTransfer();
      dt.items.add(file);
      input.files = dt.files;
      if (nameEl) nameEl.textContent = file.name;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }

  function setProgressUI(step, label, skipped) {
    const base = skipped ? `${label}（已跳过）` : label;
    if (state.stageStep !== step) startStageTimer(base, step);
    else updateStageLabel(base);
  }

  function parseSseChunk(chunk) {
    const lines = chunk.split("\n");
    let eventType = "message";
    let dataLine = "";
    for (const line of lines) {
      if (line.startsWith("event:")) eventType = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLine += line.slice(5).trim();
    }
    if (!dataLine) return null;
    let data;
    try {
      data = JSON.parse(dataLine);
    } catch {
      return null;
    }
    return { ...data, type: data.type || eventType };
  }

  /** @returns {string|null} error message if error event */
  function handleSseChunk(chunk, { onEnterResult }) {
    const data = parseSseChunk(chunk);
    if (!data) return null;
    const { type } = data;

    if (type === "session") {
      state.live.sessionId = data.session_id;
      state.live.title = data.title || state.live.title;
      state.live.position = data.position || state.live.position;
    } else if (type === "progress") {
      const canPause = data.can_pause === true;
      const controlsChanged = !!state.live.canPause !== canPause;
      state.live.canPause = canPause;
      state.live.paused = false;
      setProgressUI(data.step, data.label || "", !!data.skipped);
      if (controlsChanged) {
        if (canPause) loadSessions().catch(() => {});
        onEnterResult();
      }
    } else if (type === "qa_done") {
      if (!state.live.analyses) state.live.analyses = [];
      const existing = state.live.analyses.findIndex((a) => a.qa_id === data.analysis.qa_id);
      if (existing >= 0) state.live.analyses[existing] = data.analysis;
      else state.live.analyses.push(data.analysis);

      if (data.qa) {
        const qi = state.live.qaItems.findIndex((q) => q.id === data.qa.id);
        if (qi >= 0) state.live.qaItems[qi] = data.qa;
        else state.live.qaItems.push(data.qa);
      }
      state.live.completedCount = data.completed_count;
      state.live.totalCount = data.total_count;
      onEnterResult();
    } else if (type === "paused") {
      state.live.paused = true;
      state.live.completedCount = data.completed_count ?? state.live.completedCount;
      state.live.totalCount = data.total_count ?? state.live.totalCount;
      stopStageTimer();
      onEnterResult();
    } else if (type === "resumed") {
      state.live.paused = false;
      state.live.completedCount = data.completed_count ?? state.live.completedCount;
      state.live.totalCount = data.total_count ?? state.live.totalCount;
      startStageTimer("正在逐题分析…", 3);
      onEnterResult();
    } else if (type === "done") {
      state.live.done = true;
      state.live.paused = false;
      state.live.reviewMd = data.interview_review_md || "";
      state.live.warnings = data.warnings || [];
      state.live.title = data.title || state.live.title;
      stopStageTimer();
      onEnterResult();
    } else if (type === "error") {
      stopStageTimer();
      return data.message || "分析失败";
    }
    return null;
  }

  // ---------- settings ----------

  const ASR_SETTINGS_FIELDS = [
    { id: "workspace_id", label: "工作空间 ID", placeholder: "阿里云百炼工作空间 ID", envPlaceholder: "DASHSCOPE_WORKSPACE_ID" },
    { id: "region", label: "地域", placeholder: "cn-beijing", envPlaceholder: "DASHSCOPE_REGION" },
    { id: "api_key", label: "API Key", kind: "secret", envPlaceholder: "QWEN_API_KEY" },
    { id: "model", label: "模型名", envPlaceholder: "QWEN_MODEL" },
  ];

  function emptyField() {
    return { mode: "value", value: "", env_name: "" };
  }

  function normalizeStages(raw) {
    const stages = {};
    SETTINGS_STAGES.forEach(({ id }) => {
      const src = (raw && raw[id]) || {};
      stages[id] = {};
      SETTINGS_FIELDS.forEach(({ id: fid }) => {
        const f = src[fid] || emptyField();
        stages[id][fid] = {
          mode: f.mode === "env" ? "env" : "value",
          value: f.value != null ? String(f.value) : "",
          env_name: f.env_name != null ? String(f.env_name) : "",
        };
      });
    });
    return stages;
  }

  function renderSettingsField(stageId, field, data) {
    const mode = data.mode === "env" ? "env" : "value";
    const inputId = `set-${stageId}-${field.id}`;
    const isSecret = field.kind === "secret" && mode === "value";
    let inputHtml;
    if (mode === "env") {
      inputHtml = `<input type="text" id="${inputId}" data-stage="${stageId}" data-field="${field.id}" data-part="env_name" placeholder="${escapeHtml(field.envPlaceholder ?? "环境变量名，如 interview")}" value="${escapeHtml(data.env_name)}" autocomplete="off" />`;
    } else if (isSecret) {
      inputHtml = `
        <div class="settings-key-row">
          <input type="password" id="${inputId}" data-stage="${stageId}" data-field="${field.id}" data-part="value" placeholder="粘贴 API Key" value="${escapeHtml(data.value)}" autocomplete="off" />
          <button type="button" class="settings-key-toggle" data-toggle-for="${inputId}" aria-label="显示或隐藏密钥">显示</button>
        </div>`;
    } else {
      const ph = field.placeholder ?? (field.optional ? "留空则用内置默认" : "");
      inputHtml = `<input type="text" id="${inputId}" data-stage="${stageId}" data-field="${field.id}" data-part="value" placeholder="${escapeHtml(ph)}" value="${escapeHtml(data.value)}" autocomplete="off" />`;
    }
    return `
      <div class="settings-field" data-stage="${stageId}" data-field="${field.id}">
        <div class="settings-field-label">
          <label for="${inputId}">${escapeHtml(field.label)}</label>
          <div class="settings-mode" role="group" aria-label="配置方式">
            <button type="button" class="${mode === "value" ? "active" : ""}" data-mode-set="value" data-stage="${stageId}" data-field="${field.id}">手填</button>
            <button type="button" class="${mode === "env" ? "active" : ""}" data-mode-set="env" data-stage="${stageId}" data-field="${field.id}">变量名</button>
          </div>
        </div>
        ${inputHtml}
      </div>`;
  }

  function readSettingsFields(stageId, fields, draft) {
    return Object.fromEntries(fields.map(({ id: fieldId }) => {
        const prev = draft[fieldId] || emptyField();
        const wrap = els.workspace.querySelector(
          `.settings-field[data-stage="${stageId}"][data-field="${fieldId}"]`
        );
        if (!wrap) return [fieldId, prev];
        const modeBtn = wrap.querySelector(".settings-mode button.active");
        const mode = modeBtn?.getAttribute("data-mode-set") === "env" ? "env" : "value";
        const valueEl = wrap.querySelector('[data-part="value"]');
        const envEl = wrap.querySelector('[data-part="env_name"]');
        return [fieldId, {
          mode,
          value: valueEl ? valueEl.value : prev.value,
          env_name: envEl ? envEl.value.trim() : prev.env_name,
        }];
    }));
  }

  function collectSettingsFromDom() {
    const stages = normalizeStages(state._settingsDraft || {});
    SETTINGS_STAGES.forEach(({ id }) => {
      stages[id] = readSettingsFields(id, SETTINGS_FIELDS, stages[id]);
    });
    state._settingsDraft = stages;
    const asr = readSettingsFields("asr", ASR_SETTINGS_FIELDS, state.asrSettings || {});
    state.asrSettings = asr;
    return { stages, asr };
  }

  function bindSettingsInteractions() {
    els.workspace.querySelectorAll("[data-mode-set]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const stageId = btn.getAttribute("data-stage");
        const fieldId = btn.getAttribute("data-field");
        const mode = btn.getAttribute("data-mode-set");
        const snap = collectSettingsFromDom();
        const fields = stageId === "asr" ? snap.asr : snap.stages[stageId];
        fields[fieldId].mode = mode === "env" ? "env" : "value";
        paintSettingsForm(snap.stages, state._settingsPath || "");
      });
    });
    els.workspace.querySelectorAll(".settings-key-toggle").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-toggle-for");
        const input = id ? document.getElementById(id) : null;
        if (!input) return;
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.textContent = show ? "隐藏" : "显示";
      });
    });
    document.getElementById("btn-settings-save")?.addEventListener("click", async () => {
      const payload = collectSettingsFromDom();
      const saveBtn = document.getElementById("btn-settings-save");
      if (saveBtn) saveBtn.disabled = true;
      try {
        const data = await api("/settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        state._settingsPath = data.path || state._settingsPath;
        state.asrSettings = data.asr || {};
        toast("设置已保存，立即生效", "ok");
        paintSettingsForm(normalizeStages(data.stages), data.path || "");
      } catch (e) {
        toast(e.message || "保存失败", "error");
      } finally {
        if (saveBtn) saveBtn.disabled = false;
      }
    });
    document.getElementById("btn-settings-back")?.addEventListener("click", () => {
      showNewView();
    });
  }

  function paintSettingsForm(stages, path) {
    state._settingsPath = path || "";
    state._settingsDraft = stages;
    els.topbarTitle.textContent = "设置";
    els.topbarActions.innerHTML = "";
    const stageHtml = SETTINGS_STAGES.map(({ id, label }) => {
      const fields = SETTINGS_FIELDS.map((f) =>
        renderSettingsField(id, f, stages[id][f.id])
      ).join("");
      return `<section class="settings-stage"><h3>${escapeHtml(label)}</h3>${fields}</section>`;
    }).join("");
    els.workspace.innerHTML = `
      <div class="panel settings-page">
        <p class="settings-intro">按环节配置大模型连接信息。每个字段可选手填明文，或填写环境变量名由软件读取。保存后立即生效，无需重启。</p>
        ${path ? `<p class="settings-path">配置文件：${escapeHtml(path)}</p>` : ""}
        ${stageHtml}
        <section class="settings-stage" aria-label="阿里云录音识别">
          <h3>阿里云录音识别</h3>
          ${ASR_SETTINGS_FIELDS.map((field) =>
            renderSettingsField("asr", field, state.asrSettings?.[field.id] || emptyField())
          ).join("")}
        </section>
        <div class="settings-actions">
          <button type="button" class="btn-primary" id="btn-settings-save">保存</button>
          <button type="button" class="btn-ghost" id="btn-settings-back">返回</button>
        </div>
        <p class="settings-hint">可选字段留空时使用内置默认。密钥仅保存在本机 config/settings.json，请勿把含 Key 的配置发给他人。</p>
      </div>`;
    bindSettingsInteractions();
  }

  async function showSettingsView() {
    els.workspace.innerHTML = `<div class="panel empty-state">加载设置…</div>`;
    els.topbarTitle.textContent = "设置";
    els.topbarActions.innerHTML = "";
    closeSidebarOnMobile();
    try {
      const data = await api("/settings");
      state.asrSettings = data.asr || {};
      paintSettingsForm(normalizeStages(data.stages), data.path || "");
    } catch (e) {
      els.workspace.innerHTML = `<div class="panel empty-state">无法加载设置：${escapeHtml(e.message || String(e))}</div>`;
      toast(e.message || "无法加载设置", "error");
    }
  }

  // ---------- 面试准备 ----------

  function applyPrepPayload(data) {
    if (!data) return;
    if (!state.detail) state.detail = {};
    if (data.prep) state.detail.prep = data.prep;
    if (data.meta) {
      state.detail.meta = data.meta;
      const i = state.sessions.findIndex((s) => s.session_id === data.meta.session_id);
      if (i >= 0) state.sessions[i] = data.meta;
      else state.sessions.unshift(data.meta);
      renderSessionList();
    }
  }

  function rerenderPrep(scrollToId) {
    const y = els.workspace.scrollTop;
    if (state.detail) renderPrepWorkspace(state.detail);
    if (scrollToId) {
      const node = document.getElementById(`prep-q-${scrollToId}`);
      if (node) {
        node.scrollIntoView({ block: "start" });
        return;
      }
    }
    els.workspace.scrollTop = y;
  }

  function pickPrepVersion(q) {
    const versions = q?.versions || [];
    if (!versions.length) return null;
    const want = state.selectedVersions[q.id];
    if (want != null) {
      const found = versions.find((v) => Number(v.version) === Number(want));
      if (found) return found;
    }
    return versions[versions.length - 1];
  }

  function prepHasAnswer(ver) {
    return !!(ver && ver.success && String(ver.reasonable_answer || "").trim());
  }

  function renderPrepQuestionCard(q) {
    const ver = pickPrepVersion(q);
    const versions = q.versions || [];
    const point = (ver && ver.assessment_point) || "";
    const hasAnswer = prepHasAnswer(ver);
    const failed = q.status === "failed" || (ver && ver.success === false);
    const analyzing = q.status === "analyzing" && !ver;
    const parentBit = q.parent_id
      ? `<span class="prep-kicker">追问自 ${escapeHtml(q.parent_id)}</span>`
      : `<span class="prep-kicker">准备题</span>`;
    const versionBar =
      versions.length > 1
        ? `<div class="prep-versions">${versions
            .map((v) => {
              const on = ver && Number(v.version) === Number(ver.version) ? "active" : "";
              return `<button type="button" class="prep-ver ${on}" data-ver="${v.version}">V${v.version}</button>`;
            })
            .join("")}</div>`
        : "";
    const feedback =
      ver && String(ver.user_feedback || "").trim()
        ? `<p class="hint">这版按要求修订：${escapeHtml(ver.user_feedback)}</p>`
        : "";
    let answerBlock = "";
    if (analyzing) {
      answerBlock = `<p class="hint">正在分析这道题…</p>`;
    } else if (hasAnswer && ver.revealed) {
      const answerCopy = isCopyablePlain(ver.reasonable_answer)
        ? `<button type="button" class="btn-copy-section" title="复制本段正文">复制</button>`
        : "";
      answerBlock = `
        <div class="prep-answer">
          <div class="prep-label-row prep-answer-head">
            <div class="prep-label">合理回答</div>
            <span class="prep-answer-actions">
              ${answerCopy}
              <button type="button" class="btn-ghost prep-hide" title="收起合理回答" aria-label="收起合理回答">收起</button>
            </span>
          </div>
          <div class="markdown-body analysis-noselect">${renderMarkdown(ver.reasonable_answer)}</div>
        </div>`;
    } else if (hasAnswer) {
      answerBlock = renderThinkCard();
    }
    const errorBlock = failed
      ? `<p class="prep-error">${escapeHtml(q.error || (ver && ver.error) || "分析失败")}</p>
         <button type="button" class="btn-secondary prep-retry">重试这一题</button>`
      : "";
    const learnBlock = hasAnswer
      ? `
        <details class="prep-learn">
          <summary class="prep-learn-summary">
            <span class="prep-learn-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 20h9"></path>
                <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4 12.5-12.5z"></path>
              </svg>
            </span>
            <span>更多操作</span>
            <span class="prep-learn-hint">修订合理回答 · 继续追问</span>
            <span class="prep-learn-chevron" aria-hidden="true">›</span>
          </summary>
          <div class="prep-learn-body">
            <div class="prep-learn-field">
              <label>修订合理回答（考察点不变）</label>
              <textarea class="prep-revise-input" rows="2" placeholder="想怎么改这版合理回答？例如：更短、先讲结论"></textarea>
              <button type="button" class="btn-secondary prep-revise-btn">按要求修订</button>
            </div>
            <div class="prep-learn-field">
              <label>继续追问（题干由你来写）</label>
              <textarea class="prep-follow-input" rows="2" placeholder="写下追问，例如：当时的指标是怎么定的？"></textarea>
              <button type="button" class="btn-secondary prep-follow-btn">生成追问</button>
            </div>
          </div>
        </details>`
      : "";
    const pointCopy = isCopyablePlain(point)
      ? `<button type="button" class="btn-copy-section" title="复制本段正文">复制</button>`
      : "";
    const pointBlock = point
      ? `
        <details class="prep-point" ${analyzing ? "" : ""}>
          <summary class="prep-point-summary">
            <span class="prep-point-icon" aria-hidden="true">◈</span>
            <span>考察点</span>
            ${pointCopy}
          </summary>
          <div class="prep-point-body markdown-body analysis-noselect">${renderMarkdown(point)}</div>
        </details>`
      : analyzing
        ? ""
        : `<p class="hint">考察点还没有生成。</p>`;
    return `
      <article class="prep-q ${analyzing ? "is-analyzing" : ""}" id="prep-q-${escapeHtml(q.id)}" data-qid="${escapeHtml(q.id)}" data-version="${ver ? ver.version : ""}">
        <header class="prep-q-head">
          <div class="prep-q-title">${parentBit}<span class="prep-qid">${escapeHtml(q.id)}</span></div>
          <button type="button" class="btn-ghost prep-del" title="删除此题" aria-label="删除此题">删除</button>
        </header>
        <div class="prep-stem">${escapeHtml(q.question || "")}</div>
        ${pointBlock}
        ${versionBar}
        ${feedback}
        <div class="prep-thought-block">
          <label class="prep-label" for="thought-${escapeHtml(q.id)}">我的思路 <span class="prep-label-sub">可选 · 只存本机</span></label>
          <textarea id="thought-${escapeHtml(q.id)}" class="prep-thought" rows="3" placeholder="先把你自己的讲法写在这里，再对照合理回答。">${escapeHtml(q.user_thought || "")}</textarea>
        </div>
        ${answerBlock}
        ${errorBlock}
        ${learnBlock}
      </article>`;
  }

  function renderPrepTree(q, byParent) {
    const kids = (byParent[q.id] || []).map((child) => renderPrepTree(child, byParent)).join("");
    return `<div class="prep-node">${renderPrepQuestionCard(q)}${kids ? `<div class="prep-children">${kids}</div>` : ""}</div>`;
  }

  function renderPrepBatches(questions) {
    const known = new Set((questions || []).map((q) => q.id));
    const byParent = {};
    const roots = [];
    (questions || []).forEach((q) => {
      const pid = (q.parent_id || "").trim();
      if (pid && known.has(pid)) {
        if (!byParent[pid]) byParent[pid] = [];
        byParent[pid].push(q);
      } else {
        roots.push(q);
      }
    });
    const batches = [];
    const index = {};
    roots.forEach((q) => {
      const bid = q.batch_id || "B0";
      if (index[bid] == null) {
        index[bid] = batches.length;
        batches.push({ id: bid, scope: q.scope || "", items: [q] });
      } else {
        batches[index[bid]].items.push(q);
      }
    });
    if (!batches.length) {
      return `<div class="empty-state compact">还没有确认的题目。</div>`;
    }
    return batches
      .map((batch) => {
        return `
          <section class="prep-batch">
            <p class="prep-batch-scope">本批范围：${escapeHtml(batch.scope || "（未填写）")}</p>
            ${batch.items.map((q) => renderPrepTree(q, byParent)).join("")}
          </section>`;
      })
      .join("");
  }

  function renderPrepWorkspace(detail) {
    const meta = detail?.meta || {};
    const prep = detail?.prep || { draft: null, questions: [] };
    const failed = meta.status === "failed";
    els.topbarTitle.textContent = meta.title || "面试准备";
    els.topbarActions.innerHTML = failed
      ? `<button type="button" class="btn-danger" id="act-delete">删除</button>`
      : `
      <button type="button" class="btn-secondary" id="act-rename">重命名</button>
      <button type="button" class="btn-secondary" id="act-prep-export" title="只包含已经点开的合理回答">下载</button>
      <button type="button" class="btn-danger" id="act-delete">删除</button>`;
    document.getElementById("act-delete")?.addEventListener("click", () => deleteActive());
    document.getElementById("act-rename")?.addEventListener("click", () => renameActive());
    document.getElementById("act-prep-export")?.addEventListener("click", () => downloadPrepExport(meta.session_id, meta.position));

    if (failed) {
      els.workspace.innerHTML = `
        <div class="panel">
          <h2>这次准备没有建立成功</h2>
          <p class="prep-error">${escapeHtml(meta.error || "材料没有准备好")}</p>
          <p class="hint">可以删掉这条记录后重新开始。复盘流程不受影响。</p>
        </div>`;
      return;
    }

    const draft = prep.draft || null;
    const questions = prep.questions || [];
    const scopeValue = draft?.scope || state.prepComposer?.scope || "";
    const countValue = Number(draft?.count || state.prepComposer?.count || 3);
    const countOptions = [1, 2, 3, 4, 5]
      .map((n) => `<option value="${n}" ${n === countValue ? "selected" : ""}>${n} 道</option>`)
      .join("");
    const genLabel = draft ? "重新生成本批" : "生成面试题";
    const appendHint =
      questions.length && !draft
        ? `<p class="hint">已确认的题会保留，新的一批追加在后面。</p>`
        : "";
    const draftHtml = draft
      ? `
        <section class="prep-draft prep-stage-card" aria-label="待确认的题目">
          <div class="prep-stage-head">
            <span class="prep-stage-num" aria-hidden="true">2</span>
            <div class="prep-stage-txt">
              <h3>待确认的题目</h3>
              <p class="hint">改题干、删题或自己加题。确认后题干不再修改，才会写考察点和合理回答。</p>
            </div>
          </div>
          <div id="prep-draft-list">
            ${(draft.stems || [])
              .map(
                (stem, i) => `
              <div class="prep-draft-row">
                <span class="prep-draft-num">${i + 1}</span>
                <textarea class="prep-stem-input" rows="2">${escapeHtml(stem || "")}</textarea>
                <button type="button" class="btn-ghost prep-stem-del" data-stem="${i}" title="删除此题" aria-label="删除此题">删除</button>
              </div>`
              )
              .join("")}
          </div>
          <div class="form-actions">
            <button type="button" class="btn-secondary" id="prep-add-stem">自己加一题</button>
            <button type="button" class="btn-ghost" id="prep-clear-draft">清空未确认题目</button>
            <button type="button" class="btn-primary" id="prep-confirm">确认并分析</button>
          </div>
        </section>`
      : "";
    const warnHtml = (meta.warnings || []).length
      ? `<div class="warnings"><strong>提示</strong><ul>${meta.warnings
          .slice(0, 6)
          .map((w) => `<li>${escapeHtml(w)}</li>`)
          .join("")}</ul></div>`
      : "";
    const vm = {
      sessionId: meta.session_id,
      hasResume: !!meta.has_resume,
      resumeFilename: meta.resume_filename || "",
      resumeExt: fileExt(meta.resume_filename || ""),
      jd: detail.job_description || "",
      resumeNotes: detail.resume_notes || "",
    };

    // 已确认题目的进度统计（用于章节头）
    const revealedCount = questions.filter((q) => {
      const v = pickPrepVersion(q);
      return v && v.revealed;
    }).length;
    const readyCount = questions.filter((q) => {
      const v = pickPrepVersion(q);
      return v && prepHasAnswer(v);
    }).length;

    els.workspace.innerHTML = `
      <div class="panel prep-page">
        <div class="meta-row">
          <span class="chip">${escapeHtml(meta.position || "待确认")}</span>
          <span class="kind-badge">准备</span>
        </div>
        ${warnHtml}
        <section class="prep-composer prep-stage-card" aria-label="设定出题范围">
          <div class="prep-stage-head">
            <span class="prep-stage-num" aria-hidden="true">1</span>
            <div class="prep-stage-txt">
              <h3>设定出题范围</h3>
              <p class="hint">用自己的话写。例如：针对简历中的某项目提问；问沟通协作方面的问题；问 agent 评估方面的问题。</p>
            </div>
          </div>
          <textarea id="prep-scope" rows="3" placeholder="针对简历中的某项目提问">${escapeHtml(scopeValue)}</textarea>
          <div class="prep-count-row">
            <label for="prep-count">本次出题数量</label>
            <select id="prep-count">${countOptions}</select>
          </div>
          ${appendHint}
          <div class="form-actions">
            <button type="button" class="btn-primary" id="prep-generate">${genLabel}</button>
          </div>
        </section>
        ${draftHtml}
        <div class="progress-panel" id="progress-panel"><div id="progress-label"></div></div>
        <section class="prep-confirmed" aria-label="已确认的题目">
          <div class="prep-stage-head prep-confirmed-head">
            <span class="prep-stage-num" aria-hidden="true">3</span>
            <div class="prep-stage-txt">
              <h3 class="prep-confirmed-title">已确认的题目</h3>
              <p class="hint">${questions.length ? `共 ${questions.length} 题 · 已生成 ${readyCount} 道回答 · 已查看 ${revealedCount} 道` : "确认并分析后，题目会按批次列在这里。"}</p>
            </div>
          </div>
          ${renderPrepBatches(questions)}
        </section>
        <details class="prep-materials">
          <summary>本次材料</summary>
          ${renderExtrasBody(vm)}
        </details>
      </div>`;

    bindAutosizeTextarea(document.getElementById("prep-scope"), 72);
    document.querySelectorAll(".prep-stem-input, .prep-thought, .prep-revise-input, .prep-follow-input").forEach((ta) => {
      bindAutosizeTextarea(ta, 64);
    });
    document.getElementById("prep-generate")?.addEventListener("click", () => onPrepGenerate(meta.session_id, !!draft));
    document.getElementById("prep-add-stem")?.addEventListener("click", () => onPrepAddStem(meta.session_id));
    document.getElementById("prep-clear-draft")?.addEventListener("click", () => onPrepClearDraft(meta.session_id));
    document.getElementById("prep-confirm")?.addEventListener("click", () => onPrepConfirm(meta.session_id, draft));
    document.querySelectorAll(".prep-stem-input").forEach((ta) => {
      ta.addEventListener("input", () => schedulePrepDraft(meta.session_id));
    });
    document.querySelectorAll(".prep-stem-del").forEach((btn) => {
      btn.addEventListener("click", () => onPrepDeleteStem(meta.session_id, Number(btn.dataset.stem)));
    });
    document.querySelectorAll(".prep-q").forEach((card) => {
      const qid = card.dataset.qid;
      const version = Number(card.dataset.version);
      bindSectionCopyButtons(card);
      card.querySelector(".prep-del")?.addEventListener("click", () => onPrepDeleteQuestion(meta.session_id, qid));
      card.querySelector(".prep-think")?.addEventListener("click", () => togglePrepReveal(meta.session_id, qid, version, true));
      card.querySelector(".prep-hide")?.addEventListener("click", () => togglePrepReveal(meta.session_id, qid, version, false));
      card.querySelector(".prep-retry")?.addEventListener("click", () => retryPrepQuestion(meta.session_id, qid));
      card.querySelectorAll(".prep-ver").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await flushPrepThoughts(meta.session_id);
          state.selectedVersions[qid] = Number(btn.dataset.ver);
          rerenderPrep(qid);
        });
      });
      const thought = card.querySelector(".prep-thought");
      if (thought) {
        thought.addEventListener("input", () => schedulePrepThought(meta.session_id, qid, thought.value));
        thought.addEventListener("focusout", () => flushPrepThought(meta.session_id, qid, thought.value));
      }
      card.querySelector(".prep-revise-btn")?.addEventListener("click", () => {
        const feedback = card.querySelector(".prep-revise-input")?.value || "";
        revisePrepQuestion(meta.session_id, qid, version, feedback);
      });
      card.querySelector(".prep-follow-btn")?.addEventListener("click", () => {
        const question = card.querySelector(".prep-follow-input")?.value || "";
        followupPrepQuestion(meta.session_id, qid, question);
      });
    });
    mountExtrasPreview();
  }

  function currentPrepScope() {
    return document.getElementById("prep-scope")?.value?.trim() || "";
  }

  function currentPrepCount() {
    const n = Number(document.getElementById("prep-count")?.value || 3);
    return n >= 1 && n <= 5 ? n : 3;
  }

  function currentPrepStems() {
    return [...document.querySelectorAll(".prep-stem-input")].map((el) => el.value);
  }

  function enqueuePrepDraft(sessionId, stems) {
    const snapshot = stems.slice();
    const scope = currentPrepScope();
    const body = { stems: snapshot };
    if (scope) body.scope = scope;
    state.prepDraftChain = (state.prepDraftChain || Promise.resolve()).catch(() => {}).then(async () => {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/draft`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      applyPrepPayload(data);
      return data;
    });
    return state.prepDraftChain;
  }

  function schedulePrepDraft(sessionId) {
    if (state.prepDraftTimer) clearTimeout(state.prepDraftTimer);
    state.prepDraftTimer = setTimeout(() => {
      state.prepDraftTimer = null;
      enqueuePrepDraft(sessionId, currentPrepStems()).catch((e) => {
        toast(e.message || "题干没有保存", "error");
      });
    }, 400);
  }

  async function flushPrepThoughts(sessionId) {
    const cards = [...document.querySelectorAll(".prep-q")];
    for (const card of cards) {
      const qid = card.dataset.qid;
      const thought = card.querySelector(".prep-thought");
      if (qid && thought) await flushPrepThought(sessionId, qid, thought.value);
    }
  }

  async function onPrepGenerate(sessionId, hasDraft) {
    const run = () => generatePrepDraft(sessionId);
    if (!currentPrepScope()) {
      toast("请先填写提问范围", "error");
      return;
    }
    if (hasDraft) {
      showWizardConfirm({
        title: "重新生成本批？",
        message: "将替换当前未确认的题目。已经确认过的题会保留。",
        confirmText: "重新生成",
        onConfirm: run,
      });
      return;
    }
    await run();
  }

  async function generatePrepDraft(sessionId) {
    if (state.generating) return;
    await flushPrepThoughts(sessionId);
    const scope = currentPrepScope();
    const count = currentPrepCount();
    if (!scope) {
      toast("请先填写提问范围", "error");
      return;
    }
    state.generating = true;
    const btn = document.getElementById("prep-generate");
    if (btn) btn.disabled = true;
    const panel = document.getElementById("progress-panel");
    if (panel) panel.classList.add("visible");
    startStageTimer("正在生成面试题目…", undefined, "完成后可以先确认或调整题干。");
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/draft`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope, count }),
      });
      stopStageTimer();
      state.prepComposer = null;
      applyPrepPayload(data);
      await loadSessions();
      rerenderPrep();
      toast("题目已生成，确认后才会分析", "ok");
    } catch (e) {
      stopStageTimer();
      toast(e.message || "出题失败", "error");
      if (btn) btn.disabled = false;
    } finally {
      state.generating = false;
    }
  }

  async function onPrepAddStem(sessionId) {
    if (state.generating) return;
    const stems = currentPrepStems();
    if (stems.length >= 8) {
      toast("单批最多 8 道题", "error");
      return;
    }
    stems.push("");
    try {
      if (state.prepDraftTimer) clearTimeout(state.prepDraftTimer);
      await enqueuePrepDraft(sessionId, stems);
      rerenderPrep();
      const boxes = document.querySelectorAll(".prep-stem-input");
      boxes[boxes.length - 1]?.focus();
    } catch (e) {
      toast(e.message || "没有加上这道题", "error");
    }
  }

  function onPrepDeleteStem(sessionId, index) {
    const stems = currentPrepStems();
    const text = (stems[index] || "").trim();
    const remove = async () => {
      stems.splice(index, 1);
      try {
        if (state.prepDraftTimer) clearTimeout(state.prepDraftTimer);
        await enqueuePrepDraft(sessionId, stems);
        rerenderPrep();
      } catch (e) {
        toast(e.message || "删除失败", "error");
      }
    };
    if (!text) {
      remove();
      return;
    }
    showWizardConfirm({
      title: "删除这道待确认的题？",
      message: "还没分析，删掉后不会进入已确认列表。",
      confirmText: "删除",
      onConfirm: remove,
    });
  }

  function onPrepClearDraft(sessionId) {
    showWizardConfirm({
      title: "清空未确认题目？",
      message: "已经确认过的题会保留。",
      confirmText: "清空",
      onConfirm: async () => {
        try {
          const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/draft`, { method: "DELETE" });
          applyPrepPayload(data);
          rerenderPrep();
        } catch (e) {
          toast(e.message || "清空失败", "error");
        }
      },
    });
  }

  function onPrepConfirm(sessionId, draft) {
    if (state.generating) return;
    const stems = currentPrepStems().map((s) => s.trim());
    const scope = currentPrepScope();
    if (!scope) {
      toast("请先填写提问范围", "error");
      return;
    }
    if (!stems.length) {
      toast("没有待确认的题目", "error");
      return;
    }
    const empty = stems.map((s, i) => (s ? null : i + 1)).filter(Boolean);
    if (empty.length) {
      toast(`第 ${empty.join("、")} 题内容为空，请补齐或删除后再确认`, "error");
      return;
    }
    const run = () => confirmPrepBatch(sessionId, stems, scope);
    const original = (draft?.scope || "").trim();
    if (original && original !== scope) {
      showWizardConfirm({
        title: "范围和出题时不一致",
        message: "提问范围已经改过。建议先重新生成。仍要按当前题干分析吗？",
        confirmText: "仍要分析",
        onConfirm: run,
      });
      return;
    }
    run();
  }

  async function confirmPrepBatch(sessionId, stems, scope) {
    if (state.generating) return;
    await flushPrepThoughts(sessionId);
    state.generating = true;
    const before = new Set((state.detail?.prep?.questions || []).map((q) => q.id));
    const btn = document.getElementById("prep-confirm");
    if (btn) btn.disabled = true;
    const panel = document.getElementById("progress-panel");
    if (panel) panel.classList.add("visible");
    startStageTimer("正在分析已确认的题目…", undefined, "完成后可查看考察点，并先想一想再看合理回答。");
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/confirm`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stems, scope }),
      });
      stopStageTimer();
      applyPrepPayload(data);
      await loadSessions();
      const added = (data.prep?.questions || []).find((q) => !before.has(q.id));
      rerenderPrep(added?.id);
      const failed = (data.prep?.questions || []).filter((q) => !before.has(q.id) && q.status === "failed");
      if (failed.length) toast("有题目没有分析成功，可以单独重试", "error");
      else toast("分析完成。合理回答先自己想一想，再点开。", "ok");
    } catch (e) {
      stopStageTimer();
      toast(e.message || "分析失败", "error");
      try {
        const detail = await api(`/sessions/${encodeURIComponent(sessionId)}`);
        state.detail = detail;
        rerenderPrep();
      } catch (_) {}
    } finally {
      state.generating = false;
    }
  }

  async function togglePrepReveal(sessionId, qid, version, revealed) {
    if (!version) return;
    await flushPrepThoughts(sessionId);
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/questions/${encodeURIComponent(qid)}/reveal`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ version, revealed }),
      });
      applyPrepPayload(data);
      rerenderPrep(qid);
    } catch (e) {
      toast(e.message || "没有切换显示", "error");
    }
  }

  function schedulePrepThought(sessionId, qid, text) {
    const q = (state.detail?.prep?.questions || []).find((item) => item.id === qid);
    if (q) q.user_thought = text;
    const key = `${sessionId}:${qid}`;
    if (!state.prepThoughtTimers) state.prepThoughtTimers = {};
    if (state.prepThoughtTimers[key]) clearTimeout(state.prepThoughtTimers[key]);
    state.prepThoughtTimers[key] = setTimeout(() => {
      flushPrepThought(sessionId, qid, text);
    }, 500);
  }

  async function flushPrepThought(sessionId, qid, text) {
    const key = `${sessionId}:${qid}`;
    if (state.prepThoughtTimers?.[key]) {
      clearTimeout(state.prepThoughtTimers[key]);
      delete state.prepThoughtTimers[key];
    }
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/questions/${encodeURIComponent(qid)}/thought`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (state.detail?.prep && data.prep) {
        const local = (state.detail.prep.questions || []).find((item) => item.id === qid);
        const fresh = (data.prep.questions || []).find((item) => item.id === qid);
        if (local && fresh) local.user_thought = fresh.user_thought;
      }
    } catch (e) {
      toast(e.message || "思路没有保存", "error");
    }
  }

  async function retryPrepQuestion(sessionId, qid) {
    if (state.generating) return;
    await flushPrepThoughts(sessionId);
    state.generating = true;
    const panel = document.getElementById("progress-panel");
    if (panel) panel.classList.add("visible");
    startStageTimer("正在重试这一题");
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/questions/${encodeURIComponent(qid)}/retry`, {
        method: "POST",
      });
      stopStageTimer();
      applyPrepPayload(data);
      await loadSessions();
      const q = (data.prep?.questions || []).find((item) => item.id === qid);
      if (q) state.selectedVersions[qid] = pickPrepVersion(q)?.version;
      rerenderPrep(qid);
      if (q && q.status === "failed") toast("这一题仍然没有分析成功", "error");
      else toast("这一题已补上", "ok");
    } catch (e) {
      stopStageTimer();
      toast(e.message || "重试失败", "error");
    } finally {
      state.generating = false;
    }
  }

  async function revisePrepQuestion(sessionId, qid, version, feedback) {
    const text = (feedback || "").trim();
    if (!text) {
      toast("请填写修改要求", "error");
      return;
    }
    if (state.generating) return;
    await flushPrepThoughts(sessionId);
    state.generating = true;
    const panel = document.getElementById("progress-panel");
    if (panel) panel.classList.add("visible");
    startStageTimer("正在按要求重写合理回答…");
    try {
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/questions/${encodeURIComponent(qid)}/revise`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ feedback: text, base_version: version }),
      });
      stopStageTimer();
      applyPrepPayload(data);
      const q = (data.prep?.questions || []).find((item) => item.id === qid);
      const latest = q && (q.versions || [])[q.versions.length - 1];
      if (latest) state.selectedVersions[qid] = latest.version;
      await loadSessions();
      rerenderPrep(qid);
      toast("已写成新版本。合理回答仍然先收着。", "ok");
    } catch (e) {
      stopStageTimer();
      toast(e.message || "修订失败", "error");
    } finally {
      state.generating = false;
    }
  }

  async function followupPrepQuestion(sessionId, qid, question) {
    const text = (question || "").trim();
    if (!text) {
      toast("请写下追问题干", "error");
      return;
    }
    if (state.generating) return;
    await flushPrepThoughts(sessionId);
    state.generating = true;
    const panel = document.getElementById("progress-panel");
    if (panel) panel.classList.add("visible");
    startStageTimer("正在分析这道追问…");
    try {
      const before = new Set((state.detail?.prep?.questions || []).map((q) => q.id));
      const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/questions/${encodeURIComponent(qid)}/followup`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: text }),
      });
      stopStageTimer();
      applyPrepPayload(data);
      await loadSessions();
      const added = (data.prep?.questions || []).find((q) => !before.has(q.id));
      rerenderPrep(added?.id || qid);
      toast("追问已生成。合理回答先自己想一想。", "ok");
    } catch (e) {
      stopStageTimer();
      toast(e.message || "追问失败", "error");
    } finally {
      state.generating = false;
    }
  }

  function childCountOf(qid) {
    const questions = state.detail?.prep?.questions || [];
    const byParent = {};
    questions.forEach((q) => {
      if (!q.parent_id) return;
      if (!byParent[q.parent_id]) byParent[q.parent_id] = [];
      byParent[q.parent_id].push(q.id);
    });
    let n = 0;
    const stack = [...(byParent[qid] || [])];
    const seen = new Set();
    while (stack.length) {
      const cur = stack.pop();
      if (seen.has(cur)) continue;
      seen.add(cur);
      n += 1;
      stack.push(...(byParent[cur] || []));
    }
    return n;
  }

  function onPrepDeleteQuestion(sessionId, qid) {
    const kids = childCountOf(qid);
    const extra = kids ? `会同时删除它的 ${kids} 道追问。` : "";
    showWizardConfirm({
      title: `删除 ${qid}？`,
      message: `${extra}剩下的题编号不会重排。`.trim(),
      confirmText: "删除",
      onConfirm: async () => {
        try {
          await flushPrepThoughts(sessionId);
          const data = await api(`/sessions/${encodeURIComponent(sessionId)}/prep/questions/${encodeURIComponent(qid)}`, {
            method: "DELETE",
          });
          applyPrepPayload(data);
          await loadSessions();
          rerenderPrep();
        } catch (e) {
          toast(e.message || "删除失败", "error");
        }
      },
    });
  }

  async function downloadPrepExport(sessionId, position) {
    try {
      const res = await activationFetch(`${API}/sessions/${encodeURIComponent(sessionId)}/prep/export`);
      if (!res.ok) {
        let detail = `下载失败 HTTP ${res.status}`;
        try {
          const j = await res.json();
          detail = j.detail || detail;
        } catch (_) {}
        throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
      }
      const blob = await res.blob();
      const safePos = String(position || "未命名").replace(/[\\/:*?"<>|]/g, "");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `面试准备-${safePos}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(a.href);
    } catch (e) {
      toast(e.message || "下载失败", "error");
    }
  }

  function showPrepNewView() {
    state.activeId = null;
    state.detail = null;
    state.live = null;
    state.prepComposer = null;
    renderSessionList();
    els.topbarTitle.textContent = "面试准备";
    els.topbarActions.innerHTML = "";
    els.workspace.innerHTML = `
      <div class="hero-compose panel composer-panel">
        <h2 class="brand-hero">面试准备</h2>
        <p class="lead">按简历和目标岗位生成练习题。</p>

        <section class="composer-required" aria-label="必填材料">
          <div class="field-block">
            <label for="session-position">面试岗位 <span class="req">*</span></label>
            <input type="text" id="session-position" placeholder="例如：AI 产品经理" maxlength="100" required aria-describedby="session-position-error" />
            <p class="composer-field-error" id="session-position-error" role="alert" hidden></p>
          </div>
          <form id="prep-form" class="upload-grid upload-grid--single" autocomplete="off">
            <div class="file-field" data-drop="resume" role="button" tabindex="0" aria-label="上传简历" aria-describedby="file-resume-error">
              <label>简历（必填）</label>
              <div class="hint">支持 .pdf / .docx · 点击整框或拖拽上传</div>
              <input type="file" id="file-resume" accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document" tabindex="-1" />
              <div class="file-name" id="name-resume"></div>
            </div>
          </form>
          <p class="composer-field-error" id="file-resume-error" role="alert" hidden></p>
          <div class="field-block">
            <label for="prep-scope">提问范围 <span class="req">*</span></label>
            <div class="hint">例如，针对一个项目追问个人贡献和协作过程。</div>
            <textarea id="prep-scope" rows="2" placeholder="写下想练的问题范围" required aria-describedby="prep-scope-error"></textarea>
            <p class="composer-field-error" id="prep-scope-error" role="alert" hidden></p>
            <div class="prep-count-row">
              <label for="prep-count">本次出题数量</label>
              <select id="prep-count" aria-describedby="prep-count-error">
                <option value="1">1 道</option>
                <option value="2">2 道</option>
                <option value="3" selected>3 道</option>
                <option value="4">4 道</option>
                <option value="5">5 道</option>
              </select>
            </div>
          </div>
          <p class="composer-field-error" id="prep-count-error" role="alert" hidden></p>
          <div class="form-actions composer-actions">
            <button type="button" class="btn-primary" id="btn-prep-submit">生成题目</button>
            <span class="composer-action-hint">生成后可先确认题目。</span>
          </div>
          <div class="progress-panel" id="progress-panel">
            <div id="progress-label">准备中…</div>
          </div>
        </section>

        <details class="composer-optional">
          <summary>补充材料（选填）</summary>
          <div class="field-block">
            <label for="session-title">会话标题（可选）</label>
            <input type="text" id="session-title" placeholder="例如：某厂产品岗准备" maxlength="200" />
          </div>
          <div class="field-block">
            <label>岗位 JD（可选）</label>
            <div class="hint">二选一：粘贴纯文本，或上传 .docx。</div>
            <div class="mode-toggle" id="jd-mode-toggle" role="group" aria-label="岗位 JD 输入方式">
              <button type="button" class="mode-btn active" data-jd-mode="text">粘贴文本</button>
              <button type="button" class="mode-btn" data-jd-mode="file">上传文件</button>
            </div>
            <div id="jd-panel-text" class="jd-panel">
              <textarea id="job-description" class="autosize-textarea" rows="1" placeholder="粘贴岗位职责与要求…"></textarea>
            </div>
            <div id="jd-panel-file" class="jd-panel" hidden>
              <div class="file-field" data-drop="jd" role="button" tabindex="0" aria-label="上传岗位 JD 文件">
                <div class="hint">仅支持 .docx · 点击整框或拖拽上传</div>
                <input type="file" id="file-jd" accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" tabindex="-1" />
                <div class="file-name" id="name-jd"></div>
              </div>
            </div>
          </div>
          <div class="field-block resume-notes-block" id="resume-notes-block">
            <label for="resume-notes">简历注释（可选）</label>
            <div class="hint">补充项目背景、指标口径等。提交后若与历史不完全相同则存入下方（最多近 10 条），下次可一键回填。</div>
            <textarea id="resume-notes" class="autosize-textarea" rows="1" placeholder="例如：某某项目里我负责的评测指标实际是…"></textarea>
            <div class="notes-history" id="notes-history">
              <div class="notes-history-head">历史注释</div>
              <div class="notes-history-list" id="notes-history-list">
                <div class="notes-history-empty">加载中…</div>
              </div>
            </div>
          </div>
        </details>

        <p class="privacy-note">本服务不脱敏。结果保存在本机。</p>
      </div>`;

    const resumeInput = document.getElementById("file-resume");
    const jdInput = document.getElementById("file-jd");
    resumeInput.addEventListener("change", () => {
      document.getElementById("name-resume").textContent = resumeInput.files[0]?.name || "";
    });
    jdInput.addEventListener("change", () => {
      document.getElementById("name-jd").textContent = jdInput.files[0]?.name || "";
    });
    setupDrop(document.querySelector('[data-drop="resume"]'), resumeInput, document.getElementById("name-resume"), [".pdf", ".docx"]);
    setupDrop(document.querySelector('[data-drop="jd"]'), jdInput, document.getElementById("name-jd"), [".docx"]);

    state.jdMode = "text";
    document.querySelectorAll("#jd-mode-toggle .mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.jdMode;
        state.jdMode = mode;
        document.querySelectorAll("#jd-mode-toggle .mode-btn").forEach((b) => {
          b.classList.toggle("active", b.dataset.jdMode === mode);
        });
        document.getElementById("jd-panel-text").hidden = mode !== "text";
        document.getElementById("jd-panel-file").hidden = mode !== "file";
        if (mode === "text") {
          jdInput.value = "";
          document.getElementById("name-jd").textContent = "";
        } else {
          const ta = document.getElementById("job-description");
          if (ta) ta.value = "";
        }
      });
    });
    bindAutosizeTextarea(document.getElementById("resume-notes"), 36);
    bindAutosizeTextarea(document.getElementById("job-description"), 36);
    bindAutosizeTextarea(document.getElementById("prep-scope"), 72);
    bindComposerFields();
    document.getElementById("btn-prep-submit").onclick = () => startPrep();
    loadResumeNotesHistory();
  }

  async function startPrep() {
    if (state.generating) return;
    const position = document.getElementById("session-position")?.value?.trim() || "";
    const resume = document.getElementById("file-resume")?.files?.[0];
    const resumeNotes = document.getElementById("resume-notes")?.value?.trim() || "";
    const jdMode = state.jdMode || "text";
    const jdFile = jdMode === "file" ? document.getElementById("file-jd")?.files?.[0] : null;
    const jdText = jdMode === "text" ? document.getElementById("job-description")?.value?.trim() || "" : "";
    const title = document.getElementById("session-title")?.value?.trim() || "";
    const scope = document.getElementById("prep-scope")?.value?.trim() || "";
    const count = Number(document.getElementById("prep-count")?.value || 3);
    if (!validateComposerFields([
      ["session-position", position ? "" : "请填写面试岗位。"],
      ["file-resume", resume ? "" : "请上传 PDF 或 DOCX 简历。"],
      ["prep-scope", scope ? "" : "请先填写提问范围。"],
      ["prep-count", count >= 1 && count <= 5 ? "" : "出题数量需在 1 到 5 之间。"],
    ])) return;

    const fd = new FormData();
    fd.append("position", position);
    fd.append("resume", resume);
    if (resumeNotes) fd.append("resume_notes", resumeNotes);
    if (jdText) fd.append("job_description", jdText);
    if (jdFile) fd.append("jd_file", jdFile);
    if (title) fd.append("title", title);

    state.generating = true;
    state.prepComposer = { scope, count };
    const btn = document.getElementById("btn-prep-submit");
    const panel = document.getElementById("progress-panel");
    if (btn) btn.disabled = true;
    if (panel) panel.classList.add("visible");
    startStageTimer("正在读取并整理简历…", undefined, "整理后会按你划定的范围出题。");
    let sessionId = "";
    try {
      const res = await activationFetch(`${API}/sessions/prep/start`, { method: "POST", body: fd });
      const started = await res.json();
      if (!res.ok) throw new Error(started.detail || `HTTP ${res.status}`);
      sessionId = started.session_id;
      stopStageTimer();
      startStageTimer("正在生成面试题目…", undefined, "完成后可以先确认或调整题干。");
      await api(`/sessions/${encodeURIComponent(sessionId)}/prep/draft`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope, count }),
      });
      stopStageTimer();
      state.prepComposer = null;
      await loadSessions();
      await openSession(sessionId);
      toast("题目已生成，确认后才会分析", "ok");
    } catch (e) {
      stopStageTimer();
      toast(e.message || "准备失败", "error");
      const lab = document.getElementById("progress-label");
      if (lab) lab.textContent = `失败：${e.message || "准备失败"}`;
      if (sessionId) {
        try {
          await openSession(sessionId);
        } catch (_) {}
      } else if (btn) {
        btn.disabled = false;
      }
    } finally {
      state.generating = false;
    }
  }

  // ---------- 凭记忆复盘 ----------

  function memoryComparisonFields(detail, qaId) {
    const card = (detail?.memory?.cards || []).find((item) => item.id === qaId);
    if (!card) return null;
    const versions = card.versions || [];
    const version = [...versions].reverse().find((item) => item.success) || null;
    const recall = String(version?.recall || "").trim();
    return {
      question: version?.question || card.question || "",
      answer: recall,
      assessment: version?.assessment_point || "",
      issues: version?.answer_kind === "reasonable" ? (version.issues || []) : [],
      example: version?.answer_text || "",
      unanswered: !recall && !!(version ? version.unanswered : card.unanswered),
      answerKind: version?.answer_kind || "",
    };
  }

  function focusMemoryCard(qaId) {
    const cards = state.detail?.memory?.cards || [];
    const index = cards.findIndex((card) => card.id === qaId);
    if (index >= 0) state.memoryIndex = index;
    if (state.detail?.meta?.kind === "memory") renderMemoryWorkspace(state.detail);
    document.querySelector(`[data-memory-focus="${CSS.escape(qaId || "")}"]`)?.scrollIntoView({ block: "start" });
  }

  function applyMemoryPayload(payload) {
    const meta = payload?.meta || state.detail?.meta || {};
    const memory = payload?.memory || state.detail?.memory || {};
    if (!state.detail || state.detail.meta?.session_id !== meta.session_id) {
      state.detail = { meta, memory };
    } else {
      if (payload?.memory) state.detail.memory = payload.memory;
      if (payload?.meta) state.detail.meta = payload.meta;
    }
    return state.detail;
  }

  function shownMemoryVersion(card) {
    const versions = card?.versions || [];
    const picked = state.memoryVersions[card?.id];
    return versions.find((item) => item.version === picked) || versions[versions.length - 1] || null;
  }

  function selectLatestMemoryVersion(card) {
    const versions = card?.versions || [];
    if (card && versions.length) state.memoryVersions[card.id] = versions[versions.length - 1].version;
  }

  function memoryAnswerLabel(kind) {
    return kind === "suggested" ? "建议回答" : "合理回答";
  }

  function syncMemoryUnanswered(node) {
    const recall = node.querySelector("[data-memory-recall], [data-add-recall], [data-correct-recall]");
    const row = node.querySelector("[data-memory-unanswered-row]");
    const box = node.querySelector("[data-memory-unanswered], [data-add-unanswered], [data-correct-unanswered]");
    if (!recall || !row) return;
    const empty = !String(recall.value || "").trim();
    row.hidden = !empty;
    if (!empty && box) box.checked = false;
  }

  function readMemoryEditorCards() {
    return [...document.querySelectorAll("[data-memory-card]")].map((node) => ({
      id: node.dataset.cardId || "",
      question: node.querySelector("[data-memory-question]")?.value || "",
      recall: node.querySelector("[data-memory-recall]")?.value || "",
      unanswered: !!node.querySelector("[data-memory-unanswered]")?.checked,
    }));
  }

  function memoryEditorCard(card, index, total) {
    const recall = card.recall || "";
    const empty = !String(recall).trim();
    return `<article class="memory-card" data-memory-card data-card-id="${escapeHtml(card.id || "")}">
      <header class="memory-card-head"><strong>题 ${index + 1}</strong>
        ${total > 1 ? `<button type="button" class="btn-ghost" data-remove-memory-card>移除此卡</button>` : ""}
      </header>
      <div class="memory-card-fields">
        <div>
          <label>面试官问了什么</label>
          <textarea data-memory-question rows="4" placeholder="按你记得的原话写下">${escapeHtml(card.question || "")}</textarea>
        </div>
        <div>
          <label>我当时大概怎么答的</label>
          <p class="hint">按当时的说法写，卡壳、含糊和说错的地方也写上。追问请另加一张卡。</p>
          <textarea data-memory-recall rows="4">${escapeHtml(recall)}</textarea>
          <label class="memory-unanswered" data-memory-unanswered-row ${empty ? "" : "hidden"}>
            <input type="checkbox" data-memory-unanswered ${card.unanswered && empty ? "checked" : ""} />
            这题没答上来
          </label>
        </div>
      </div>
    </article>`;
  }

  function renderMemoryEditor(detail) {
    const cards = detail.memory?.cards?.length
      ? detail.memory.cards
      : [{ id: "", question: "", recall: "", unanswered: false }];
    els.workspace.innerHTML = `<section class="panel memory-panel">
      <h2>凭记忆复盘</h2>
      <p class="lead">把还记得的题记下来。系统按写下的字分析，不会改写成另一道题。</p>
      <div id="memory-card-list">${cards.map((card, index) => memoryEditorCard(card, index, cards.length)).join("")}</div>
      <div class="form-actions">
        <button type="button" class="btn-secondary" id="memory-add-card">再加一张卡</button>
        <button type="button" class="btn-primary" id="memory-continue">继续</button>
      </div>
    </section>`;
    const list = document.getElementById("memory-card-list");
    const bindCards = () => {
      list.querySelectorAll("[data-memory-card]").forEach((node) => {
        syncMemoryUnanswered(node);
        node.querySelector("[data-memory-recall]")?.addEventListener("input", () => syncMemoryUnanswered(node));
        node.querySelector("[data-remove-memory-card]")?.addEventListener("click", () => {
          const remaining = readMemoryEditorCards().filter((_, index) => index !== [...list.children].indexOf(node));
          const next = remaining.length ? remaining : [{ id: "", question: "", recall: "", unanswered: false }];
          list.innerHTML = next.map((card, index) => memoryEditorCard(card, index, next.length)).join("");
          bindCards();
        });
      });
    };
    bindCards();
    document.getElementById("memory-add-card").onclick = () => {
      const next = readMemoryEditorCards().concat([{ id: "", question: "", recall: "", unanswered: false }]);
      list.innerHTML = next.map((card, index) => memoryEditorCard(card, index, next.length)).join("");
      bindCards();
    };
    document.getElementById("memory-continue").onclick = () => submitMemoryCards(detail.meta.session_id);
  }

  async function submitMemoryCards(sessionId) {
    const cards = readMemoryEditorCards();
    let saved;
    try {
      saved = await api(`/sessions/${encodeURIComponent(sessionId)}/memory/cards`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cards }),
      });
    } catch (error) {
      toast(error.message || "题卡没有保存", "error");
      return;
    }
    applyMemoryPayload(saved);
    try {
      applyMemoryPayload(await api(`/sessions/${encodeURIComponent(sessionId)}/memory/confirm`, { method: "POST" }));
    } catch (error) {
      toast(error.message || "题干为空不能进入分析", "error");
    }
    renderMemoryWorkspace(state.detail);
    loadSessions().catch(() => {});
  }

  function renderMemoryConfirm(detail) {
    const memory = detail.memory || {};
    els.workspace.innerHTML = `<section class="panel memory-panel">
      <h2>确认后开始分析</h2>
      <p>${Number(memory.recalled_count) || 0} 道带回忆，${Number(memory.question_only_count) || 0} 道只有题目。</p>
      <p class="hint">只有题目里包含标了「没答上来」的题。确认后才开始逐题分析。</p>
      <div class="form-actions">
        <button type="button" class="btn-secondary" id="memory-back-cards">返回改题卡</button>
        <button type="button" class="btn-primary" id="memory-start">开始分析</button>
      </div>
    </section>`;
    document.getElementById("memory-back-cards").onclick = async () => {
      try {
        applyMemoryPayload(await api(`/sessions/${encodeURIComponent(detail.meta.session_id)}/memory/cards`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cards: memory.cards || [] }),
        }));
        renderMemoryWorkspace(state.detail);
      } catch (error) {
        toast(error.message || "暂时不能返回修改", "error");
      }
    };
    document.getElementById("memory-start").onclick = () => streamMemoryAnalysis(detail.meta.session_id, "confirm");
  }

  function memoryRecallMarkup(version, card) {
    const recall = version ? version.recall : card.recall;
    const unanswered = version ? version.unanswered : card.unanswered;
    if (String(recall || "").trim()) {
      return `<section><h3>回忆中的回答</h3><div class="memory-recall">${escapeHtml(recall)}</div></section>`;
    }
    if (unanswered) return `<p class="memory-unanswered">没答上来</p>`;
    return `<p class="hint">这题没有写下回忆。</p>`;
  }

  function captureMemoryDrafts() {
    const root = document.getElementById("memory-drafts");
    if (!root) return null;
    return {
      addQuestion: root.querySelector("[data-add-question]")?.value || "",
      addRecall: root.querySelector("[data-add-recall]")?.value || "",
      addUnanswered: !!root.querySelector("[data-add-unanswered]")?.checked,
      correctQuestion: root.querySelector("[data-correct-question]")?.value || "",
      correctRecall: root.querySelector("[data-correct-recall]")?.value || "",
      correctUnanswered: !!root.querySelector("[data-correct-unanswered]")?.checked,
      revise: root.querySelector("[data-revise-feedback]")?.value || "",
      focus: document.activeElement?.dataset?.memoryField || "",
    };
  }

  function renderMemoryQuestions(detail) {
    const memory = detail.memory || {};
    const cards = memory.cards || [];
    const drafts = state.memoryStreamId === detail.meta.session_id ? captureMemoryDrafts() : null;
    const scroll = state.memoryStreamId === detail.meta.session_id ? els.workspace.scrollTop : 0;
    if (!cards.length) {
      els.workspace.innerHTML = `<section class="panel"><p>还没有题卡。</p></section>`;
      return;
    }
    const index = Math.max(0, Math.min(state.memoryIndex, cards.length - 1));
    state.memoryIndex = index;
    const card = cards[index];
    const version = shownMemoryVersion(card);
    const label = memoryAnswerLabel(version?.answer_kind);
    const busyCard = card.status === "analyzing";
    const phase = memory.phase || "";
    const streaming = state.memoryStreamId === detail.meta.session_id;
    const canResume = phase === "paused" || (phase === "analyzing" && !streaming);
    const canPause = phase === "analyzing" && !canResume;
    const failed = version && version.success === false;
    const answerBlock = version?.success && version.answer_text
      ? (version.revealed
        ? `<section><h3>${label}</h3><div class="markdown-body">${safeMarkdownHtml(version.answer_text)}</div>
            <button type="button" class="btn-secondary" data-memory-cover="${version.version}">收起回答</button></section>`
        : `<div data-memory-reveal="${version.version}">${renderThinkCard(label)}</div>`)
      : "";
    const issues = version?.success && version.answer_kind === "reasonable"
      ? `<section><h3>不妥之处</h3>${(version.issues || []).length
        ? `<ul>${version.issues.map((issue) => `<li>${escapeHtml(issue)}</li>`).join("")}</ul>`
        : `<p class="hint">这一版没有列出不妥之处。</p>`}</section>`
      : "";
    els.workspace.innerHTML = `<section class="panel memory-question" data-memory-focus="${escapeHtml(card.id)}">
      ${memory.answer_without_resume ? `<p class="hint">没有可用简历，合理回答受限。</p>` : ""}
      <div class="memory-pager">
        <button type="button" class="btn-secondary" id="memory-prev" ${index === 0 ? "disabled" : ""}>上一题</button>
        <span>第 ${index + 1} / ${cards.length} 题</span>
        <button type="button" class="btn-secondary" id="memory-next" ${index === cards.length - 1 ? "disabled" : ""}>下一题</button>
        ${canPause ? `<button type="button" class="btn-secondary" id="memory-pause">暂停</button>` : ""}
        ${canResume ? `<button type="button" class="btn-secondary" id="memory-resume">继续</button>` : ""}
      </div>
      <p class="hint" id="memory-live-status">${streaming ? "正在逐题分析，完成一题就可以翻看。" : phase === "paused" ? "分析已暂停。" : ""}</p>
      ${(card.versions || []).length > 1 ? `<div class="memory-versions">${card.versions.map((item) =>
        `<button type="button" class="btn-ghost" data-memory-version="${item.version}" ${item.version === version?.version ? 'aria-current="true"' : ""}>V${item.version}${item.success ? "" : " 失败"}</button>`
      ).join("")}</div>` : ""}
      <h2>${escapeHtml((version?.question || card.question || "未填写题干"))}</h2>
      ${memoryRecallMarkup(version, card)}
      ${failed ? `<p role="alert">这题没有生成结果。${escapeHtml(version.error || "")}</p>
        <button type="button" class="btn-secondary" id="memory-retry">重试这一题</button>` : ""}
      ${version?.success && version.assessment_point ? `<section><h3>问题考察点</h3><div class="markdown-body">${safeMarkdownHtml(version.assessment_point)}</div></section>` : ""}
      ${issues}
      ${answerBlock}
      <div id="memory-drafts">
        <details class="memory-card" ${busyCard ? "hidden" : ""}>
          <summary>改正题干或回忆</summary>
          <label>面试官问了什么</label>
          <textarea data-correct-question data-memory-field="correctQuestion" rows="3">${escapeHtml(drafts?.correctQuestion ?? card.question ?? "")}</textarea>
          <label>我当时大概怎么答的</label>
          <textarea data-correct-recall data-memory-field="correctRecall" rows="3">${escapeHtml(drafts?.correctRecall ?? card.recall ?? "")}</textarea>
          <label data-memory-unanswered-row ${String(drafts?.correctRecall ?? card.recall ?? "").trim() ? "hidden" : ""}>
            <input type="checkbox" data-correct-unanswered ${(drafts ? drafts.correctUnanswered : card.unanswered) ? "checked" : ""} />
            这题没答上来
          </label>
          <button type="button" class="btn-secondary" id="memory-correct" ${busyCard ? "disabled" : ""}>保存并分析这一版</button>
        </details>
        <details class="memory-card">
          <summary>按要求修订</summary>
          <p class="hint">不改回忆。考察点和当前这版不妥之处保持不动，只追加一版回答。</p>
          <textarea data-revise-feedback data-memory-field="revise" rows="3" placeholder="写下希望回答怎么改">${escapeHtml(drafts?.revise || "")}</textarea>
          <button type="button" class="btn-secondary" id="memory-revise" ${busyCard || !version?.success ? "disabled" : ""}>修订回答</button>
        </details>
        <details class="memory-card">
          <summary>补一道题</summary>
          <label>面试官问了什么</label>
          <textarea data-add-question data-memory-field="addQuestion" rows="3">${escapeHtml(drafts?.addQuestion || "")}</textarea>
          <label>我当时大概怎么答的</label>
          <textarea data-add-recall data-memory-field="addRecall" rows="3">${escapeHtml(drafts?.addRecall || "")}</textarea>
          <label data-memory-unanswered-row ${String(drafts?.addRecall || "").trim() ? "hidden" : ""}>
            <input type="checkbox" data-add-unanswered ${drafts?.addUnanswered ? "checked" : ""} />
            这题没答上来
          </label>
          <button type="button" class="btn-secondary" id="memory-add-question">只分析这道新题</button>
        </details>
      </div>
    </section>`;
    document.querySelectorAll("#memory-drafts [data-memory-unanswered-row]").forEach((row) => {
      const node = row.parentElement;
      const recall = node.querySelector("[data-add-recall], [data-correct-recall]");
      recall?.addEventListener("input", () => syncMemoryUnanswered(node));
    });
    document.getElementById("memory-prev").onclick = () => {
      state.memoryIndex = Math.max(0, index - 1);
      renderMemoryQuestions(detail);
    };
    document.getElementById("memory-next").onclick = () => {
      state.memoryIndex = Math.min(cards.length - 1, index + 1);
      renderMemoryQuestions(detail);
    };
    document.getElementById("memory-pause")?.addEventListener("click", () => pauseMemory(detail.meta.session_id));
    document.getElementById("memory-resume")?.addEventListener("click", () => resumeMemory(detail.meta.session_id));
    document.getElementById("memory-retry")?.addEventListener("click", () => retryMemoryCard(detail.meta.session_id, card.id));
    document.querySelectorAll("[data-memory-version]").forEach((button) => {
      button.onclick = () => {
        state.memoryVersions[card.id] = Number(button.dataset.memoryVersion);
        renderMemoryQuestions(detail);
      };
    });
    document.querySelector("[data-memory-reveal]")?.addEventListener("click", () => revealMemory(detail.meta.session_id, card.id, version.version, true));
    document.querySelector("[data-memory-cover]")?.addEventListener("click", () => revealMemory(detail.meta.session_id, card.id, version.version, false));
    document.getElementById("memory-correct")?.addEventListener("click", () => correctMemoryCard(detail.meta.session_id, card.id));
    document.getElementById("memory-revise")?.addEventListener("click", () => reviseMemoryCard(detail.meta.session_id, card.id, version?.version));
    document.getElementById("memory-add-question")?.addEventListener("click", () => addMemoryCard(detail.meta.session_id));
    if (drafts?.focus) document.querySelector(`[data-memory-field="${drafts.focus}"]`)?.focus({ preventScroll: true });
    if (scroll) els.workspace.scrollTop = scroll;
  }

  function renderMemoryWorkspace(detail) {
    const meta = detail.meta || {};
    const id = meta.session_id || "";
    if (state.memorySessionId !== id) {
      state.memorySessionId = id;
      state.memoryIndex = 0;
      state.memoryVersions = {};
    }
    const title = meta.title || "凭记忆复盘";
    els.topbarTitle.textContent = title.includes("凭记忆") ? title : `凭记忆 · ${title}`;
    els.topbarActions.innerHTML = `
      <a class="btn-secondary" href="${API}/sessions/${encodeURIComponent(id)}/memory/export">导出</a>
      <button type="button" class="btn-ghost" id="act-rename">重命名</button>
      <button type="button" class="btn-ghost" id="act-delete">删除</button>`;
    document.getElementById("act-rename").onclick = () => renameActive();
    document.getElementById("act-delete").onclick = () => deleteActive();
    const memory = detail.memory || { phase: "cards", cards: [] };
    if (!memory.confirmed || memory.phase === "cards") renderMemoryEditor(detail);
    else if (memory.phase === "confirm") renderMemoryConfirm(detail);
    else renderMemoryQuestions(detail);
  }

  async function streamMemoryAnalysis(sessionId, mode) {
    if (state.memoryStreamId) return;
    state.memoryStreamId = sessionId;
    if (state.detail?.memory) {
      state.detail.memory.phase = "analyzing";
      renderMemoryWorkspace(state.detail);
    }
    try {
      const response = await activationFetch(`${API}/sessions/${encodeURIComponent(sessionId)}/memory/analyze/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      await readEventStream(response, (chunk) => {
        const event = parseSseChunk(chunk);
        if (!event) return;
        if (event.type === "error") throw new Error(event.message || "分析失败");
        if (state.activeId !== sessionId) return;
        if (event.memory || event.meta) applyMemoryPayload({ memory: event.memory, meta: event.meta });
        else if (event.type === "progress" && state.detail?.memory) state.detail.memory.phase = "analyzing";
        if (state.detail) renderMemoryWorkspace(state.detail);
      });
      await loadSessions();
    } catch (error) {
      toast(error.message || "分析失败", "error");
      try {
        const fresh = await api(`/sessions/${encodeURIComponent(sessionId)}`);
        if (state.activeId === sessionId) {
          state.detail = fresh;
          renderMemoryWorkspace(fresh);
        }
      } catch (_) {}
    } finally {
      if (state.memoryStreamId === sessionId) state.memoryStreamId = "";
      if (state.activeId === sessionId && state.detail) renderMemoryWorkspace(state.detail);
    }
  }

  async function pauseMemory(sessionId) {
    try {
      await api(`/sessions/${encodeURIComponent(sessionId)}/memory/pause`, { method: "POST" });
    } catch (error) {
      toast(error.message || "暂停失败", "error");
    }
  }

  async function resumeMemory(sessionId) {
    try {
      const result = await api(`/sessions/${encodeURIComponent(sessionId)}/memory/resume`, { method: "POST" });
      if (result.restart) await streamMemoryAnalysis(sessionId, "resume");
    } catch (error) {
      toast(error.message || "继续失败", "error");
    }
  }

  async function revealMemory(sessionId, qid, version, revealed) {
    try {
      applyMemoryPayload(await api(`/sessions/${encodeURIComponent(sessionId)}/memory/cards/${encodeURIComponent(qid)}/reveal`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ version, revealed }),
      }));
      renderMemoryWorkspace(state.detail);
    } catch (error) {
      toast(error.message || "暂时不能切换", "error");
    }
  }

  function memoryRoundBusy(detail) {
    const phase = detail?.memory?.phase;
    return phase === "analyzing" || phase === "paused" || state.memoryStreamId === detail?.meta?.session_id;
  }

  async function correctMemoryCard(sessionId, qid) {
    const root = document.getElementById("memory-drafts");
    const body = {
      question: root.querySelector("[data-correct-question]")?.value || "",
      recall: root.querySelector("[data-correct-recall]")?.value || "",
      unanswered: !!root.querySelector("[data-correct-unanswered]")?.checked,
    };
    try {
      const payload = await api(`/sessions/${encodeURIComponent(sessionId)}/memory/cards/${encodeURIComponent(qid)}/correct`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      applyMemoryPayload(payload);
      const card = (payload.memory?.cards || []).find((item) => item.id === qid);
      if (card?.needs_run && memoryRoundBusy(state.detail)) toast("将在这一轮结束后分析", "ok");
      else selectLatestMemoryVersion(card);
      renderMemoryWorkspace(state.detail);
    } catch (error) {
      toast(error.message || "改正失败", "error");
    }
  }

  async function retryMemoryCard(sessionId, qid) {
    try {
      const payload = await api(`/sessions/${encodeURIComponent(sessionId)}/memory/cards/${encodeURIComponent(qid)}/retry`, { method: "POST" });
      applyMemoryPayload(payload);
      const card = (payload.memory?.cards || []).find((item) => item.id === qid);
      if (card?.needs_run && memoryRoundBusy(state.detail)) toast("将在这一轮结束后重试", "ok");
      else selectLatestMemoryVersion(card);
      renderMemoryWorkspace(state.detail);
    } catch (error) {
      toast(error.message || "重试失败", "error");
    }
  }

  async function reviseMemoryCard(sessionId, qid, baseVersion) {
    const feedback = document.querySelector("[data-revise-feedback]")?.value || "";
    try {
      const payload = await api(`/sessions/${encodeURIComponent(sessionId)}/memory/cards/${encodeURIComponent(qid)}/revise`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ feedback, base_version: baseVersion }),
      });
      applyMemoryPayload(payload);
      selectLatestMemoryVersion((payload.memory?.cards || []).find((item) => item.id === qid));
      renderMemoryWorkspace(state.detail);
    } catch (error) {
      toast(error.message || "修订失败", "error");
    }
  }

  async function addMemoryCard(sessionId) {
    const root = document.getElementById("memory-drafts");
    const card = {
      question: root.querySelector("[data-add-question]")?.value || "",
      recall: root.querySelector("[data-add-recall]")?.value || "",
      unanswered: !!root.querySelector("[data-add-unanswered]")?.checked,
    };
    try {
      const payload = await api(`/sessions/${encodeURIComponent(sessionId)}/memory/cards`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cards: [card] }),
      });
      applyMemoryPayload(payload);
      const created = (payload.memory?.cards || []).slice(-1)[0];
      if (created) {
        state.memoryIndex = Math.max(0, payload.memory.cards.length - 1);
        selectLatestMemoryVersion(created);
      }
      if (memoryRoundBusy(state.detail)) {
        toast("将在这一轮结束后分析新题", "ok");
        renderMemoryWorkspace(state.detail);
      } else {
        await streamMemoryAnalysis(sessionId, "pending");
      }
    } catch (error) {
      toast(error.message || "补题失败", "error");
    }
  }

  function showMemoryNewView() {
    stopWatchProgress();
    stopCrossDraftAutosave();
    state.activeId = null;
    state.detail = null;
    state.live = null;
    renderSessionList();
    els.topbarTitle.textContent = "凭记忆复盘";
    els.topbarActions.innerHTML = "";
    els.workspace.innerHTML = `
      <div class="hero-compose panel composer-panel">
        <h2 class="brand-hero">凭记忆复盘</h2>
        <p class="lead">没有录音或文稿时，把还记得的面试题记成一场可回看的复盘。</p>
        <section class="composer-required" aria-label="必填材料">
          <div class="field-block">
            <label for="session-position">面试岗位 <span class="req">*</span></label>
            <input type="text" id="session-position" placeholder="例如：AI 产品经理" maxlength="100" required aria-describedby="session-position-error" />
            <p class="composer-field-error" id="session-position-error" role="alert" hidden></p>
          </div>
        </section>
        <details class="composer-optional" open>
          <summary>补充材料（选填）</summary>
          <div class="field-block">
            <div class="file-field" data-drop="resume" role="button" tabindex="0" aria-label="上传或更换简历">
              <label>简历（可选）</label>
              <div class="hint">没有简历也可以分析。合理回答会受限。</div>
              <input type="file" id="file-resume" accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document" tabindex="-1" />
              <input type="hidden" id="resume-file-choice" value="" />
              <div class="file-name" id="name-resume"></div>
              <p class="hint" id="resume-file-status">正在读取上次使用的简历…</p>
              <div class="resume-file-actions">
                <button type="button" class="resume-file-action" id="resume-file-clear" hidden>本次不使用</button>
              </div>
            </div>
          </div>
          <div class="field-block">
            <label>岗位 JD（可选）</label>
            <div class="mode-toggle" id="memory-jd-mode" role="group" aria-label="岗位 JD 输入方式">
              <button type="button" class="mode-btn active" data-jd-mode="text" aria-pressed="true">粘贴文本</button>
              <button type="button" class="mode-btn" data-jd-mode="file" aria-pressed="false">上传文件</button>
            </div>
            <div id="jd-panel-text"><textarea id="job-description" class="autosize-textarea" rows="2" placeholder="粘贴岗位职责与要求…"></textarea></div>
            <div id="jd-panel-file" hidden>
              <div class="file-field" data-drop="jd" role="button" tabindex="0" aria-label="上传岗位 JD 文件">
                <input type="file" id="file-jd" accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" tabindex="-1" />
                <div class="file-name" id="name-jd"></div>
              </div>
            </div>
          </div>
          <div class="field-block">
            <label for="resume-notes">简历注释（可选）</label>
            <textarea id="resume-notes" class="autosize-textarea" rows="2" placeholder="补充项目背景、指标口径或面试里没说清的经历"></textarea>
            <details class="notes-history" id="notes-history">
              <summary><span>历史注释</span><span class="notes-history-count" id="notes-history-count" aria-live="polite">加载中</span></summary>
              <div class="notes-history-list" id="notes-history-list"><div class="notes-history-empty">加载中…</div></div>
            </details>
          </div>
        </details>
        <details class="composer-session-info">
          <summary>场次信息（选填）</summary>
          <div class="session-info-grid">
            <div class="field-block"><label for="session-company">公司</label><input type="text" id="session-company" maxlength="100" autocomplete="organization" /></div>
            <div class="field-block"><label for="session-round">轮次</label><input type="text" id="session-round" maxlength="30" placeholder="例如：一面" /></div>
            <div class="field-block"><label for="session-date">面试日期</label><input type="date" id="session-date" /></div>
            <div class="field-block"><label for="session-result">面试结果</label>
              <select id="session-result">
                <option value="">未补充</option>
                <option value="passed">通过</option>
                <option value="failed">未通过</option>
                <option value="pending">待定</option>
                <option value="undisclosed">不透露</option>
              </select>
            </div>
          </div>
        </details>
        <div class="form-actions">
          <button type="button" class="btn-primary" id="btn-memory-submit">记下这场面试</button>
        </div>
      </div>`;
    const resumeInput = document.getElementById("file-resume");
    setupDrop(resumeInput.closest('[data-drop="resume"]'), resumeInput, document.getElementById("name-resume"), [".pdf", ".docx"]);
    bindResumeFileHistory(resumeInput, { allowDelete: false });
    const jdInput = document.getElementById("file-jd");
    setupDrop(document.querySelector('[data-drop="jd"]'), jdInput, document.getElementById("name-jd"), [".docx"]);
    document.querySelectorAll("#memory-jd-mode .mode-btn").forEach((button) => {
      button.onclick = () => {
        const mode = button.dataset.jdMode;
        document.querySelectorAll("#memory-jd-mode .mode-btn").forEach((item) => {
          const active = item.dataset.jdMode === mode;
          item.classList.toggle("active", active);
          item.setAttribute("aria-pressed", String(active));
        });
        document.getElementById("jd-panel-text").hidden = mode !== "text";
        document.getElementById("jd-panel-file").hidden = mode !== "file";
        if (mode === "text") jdInput.value = "";
        else document.getElementById("job-description").value = "";
      };
    });
    bindAutosizeTextarea(document.getElementById("resume-notes"), 36);
    bindAutosizeTextarea(document.getElementById("job-description"), 36);
    loadResumeNotesHistory();
    document.getElementById("btn-memory-submit").onclick = submitMemorySession;
  }

  async function submitMemorySession() {
    const position = document.getElementById("session-position")?.value?.trim() || "";
    if (!validateComposerFields([["session-position", position ? "" : "请填写面试岗位"]])) return;
    const fd = new FormData();
    fd.append("position", position);
    const resume = document.getElementById("file-resume")?.files?.[0];
    const historyId = document.getElementById("resume-file-choice")?.value || "";
    if (resume) fd.append("resume", resume);
    else if (historyId) fd.append("resume_history_id", historyId);
    const notes = document.getElementById("resume-notes")?.value?.trim() || "";
    const jdText = document.getElementById("job-description")?.value?.trim() || "";
    const jdFile = document.getElementById("file-jd")?.files?.[0];
    if (notes) fd.append("resume_notes", notes);
    if (jdText) fd.append("job_description", jdText);
    if (jdFile) fd.append("jd_file", jdFile);
    ["company", "round", "date", "result"].forEach((name) => {
      const value = document.getElementById(`session-${name}`)?.value?.trim() || "";
      if (!value) return;
      fd.append(name === "round" ? "interview_round" : name === "date" ? "interview_date" : name === "result" ? "interview_result" : "company", value);
    });
    const button = document.getElementById("btn-memory-submit");
    if (button) button.disabled = true;
    try {
      const started = await api("/sessions/memory/start", { method: "POST", body: fd });
      (started.warnings || []).forEach((warning) => toast(warning, "error"));
      state.historyKind = "memory";
      await loadSessions();
      await openSession(started.session_id);
    } catch (error) {
      toast(error.message || "没有创建凭记忆复盘", "error");
      if (button) button.disabled = false;
    }
  }

  // ---------- boot ----------

  els.btnNew.addEventListener("click", async () => {
    if (!(await flushCrossDraft())) return;
    state.historyKind = "review";
    showNewView();
    closeSidebarOnMobile();
  });
  els.btnPrep?.addEventListener("click", async () => {
    if (!(await flushCrossDraft())) return;
    state.historyKind = "prep";
    showPrepNewView();
    closeSidebarOnMobile();
  });
  els.btnMemory?.addEventListener("click", async () => {
    if (!(await flushCrossDraft())) return;
    state.historyKind = "memory";
    showMemoryNewView();
    closeSidebarOnMobile();
  });
  els.btnSettings?.addEventListener("click", async () => {
    if (!(await flushCrossDraft())) return;
    stopCrossDraftAutosave();
    showSettingsView();
  });
  els.btnToggle?.addEventListener("click", () => {
    els.sidebar.classList.toggle("open");
  });

  const E2E_DEFAULT = {
    position: "AI产品经理",
    title: "默认测试1",
    resumeNotes:
      "度小满的AI客服项目，我参与了整个产品的框架构建（用户识别层-业务执行层-服务保障层）工作，同时在迭代阶段，通过badcase的发现，推动了几个子模块的上线（如：安全模块，从输入输出两端进行检测，无违规信息才放行，有违规则改为兜底话术；首次进行判断模块：再次进线距离上次进线时间太长或太短，直接走固定规则新开会话或延续之前会话，如果处于中间态，则采用模型语义判断的方式；转人工监管模型：独立的审查此时的对话是否应该转人工的模块，与主对话模型一起判断，提高应转问题的召回率）。\n" +
      "新开普AI生成教学动画的项目调研环节的竞品有oiioii、可灵、即梦。调研的目的是确定视频生成产品从输入到输出的功能流程。最终模仿了oiioii较为细致的工作流，同时做出了针对教学场景的改造，如添加了“预对话”步骤收集参数（如学生年级、知识学科）用于辅助模型锁定知识点范围，减少错误风险。",
    dialogueUrl: "/static/e2e_fixtures/dialogue.docx",
    dialogueName: "懂车帝二面.docx",
    resumeUrl: "/static/e2e_fixtures/resume.docx",
    resumeName: "测试简历.docx",
  };

  async function assignFileInput(inputEl, nameEl, url, filename) {
    const res = await fetch(url);
    if (!res.ok) {
      throw new Error(`无法加载测试文件 ${url}（HTTP ${res.status}）`);
    }
    const blob = await res.blob();
    const file = new File([blob], filename, {
      type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    });
    const dt = new DataTransfer();
    dt.items.add(file);
    inputEl.files = dt.files;
    if (nameEl) nameEl.textContent = filename;
    inputEl.dispatchEvent(new Event("change", { bubbles: true }));
  }

  async function runDefaultE2EAutofill() {
    /** 测试脚本打开 ?e2e=default 时：填表并点「开始整理问答」，之后交给用户。 */
    showNewView();
    await new Promise((r) => setTimeout(r, 80));

    const positionEl = document.getElementById("session-position");
    const titleEl = document.getElementById("session-title");
    const notesEl = document.getElementById("resume-notes");
    const jdEl = document.getElementById("job-description");
    const dialogueInput = document.getElementById("file-dialogue");
    const resumeInput = document.getElementById("file-resume");
    const submitBtn = document.getElementById("btn-submit");

    if (!positionEl || !dialogueInput || !submitBtn) {
      throw new Error("新建页表单未就绪");
    }

    positionEl.value = E2E_DEFAULT.position;
    if (titleEl) titleEl.value = E2E_DEFAULT.title;
    if (notesEl) {
      notesEl.value = E2E_DEFAULT.resumeNotes;
      autosizeTextarea(notesEl, 36);
    }
    if (jdEl) {
      jdEl.value = "";
      autosizeTextarea(jdEl, 36);
    }

    await assignFileInput(
      dialogueInput,
      document.getElementById("name-dialogue"),
      E2E_DEFAULT.dialogueUrl,
      E2E_DEFAULT.dialogueName
    );
    await assignFileInput(
      resumeInput,
      document.getElementById("name-resume"),
      E2E_DEFAULT.resumeUrl,
      E2E_DEFAULT.resumeName
    );

    // 去掉 e2e 参数，避免刷新重复提交；保留页面给用户继续操作
    history.replaceState({}, "", "/");
    toast("测试脚本已自动填表，正在点击「开始整理问答」…", "ok");
    submitBtn.click();
  }

  
  if (!window.__qaNavFooterResizeBound) {
    window.__qaNavFooterResizeBound = true;
    window.addEventListener("resize", () => syncQaNavFooter());
  }

  async function boot() {
    showNewView();
    try {
      await loadSessions();
      const params = new URLSearchParams(location.search);
      const sid = params.get("session");
      const e2e = params.get("e2e");
      if (e2e === "default") {
        await runDefaultE2EAutofill();
        return;
      }
      if (sid) {
        await openSession(sid);
      }
    } catch (e) {
      toast(e.message || "无法连接本地服务，请先启动后端", "error");
      console.error(e);
    }
  }

  document.getElementById("btn-cross-insight").onclick = () => {
    state.historyKind = "cross";
    openCrossInsights();
  };
  document.addEventListener("pointerdown", (event) => {
    const more = els.topbarActions.querySelector(".result-more[open]");
    if (more && !more.contains(event.target)) more.open = false;
  });
  bindHistoryPicker();
  boot();
})();
