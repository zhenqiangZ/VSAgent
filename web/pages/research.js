// 科研对象工作台：把跨 Agent 共用的科研对象、证据等级与产物引用放在同一处只读查看。
// 对象身份与持久化完全由 ResearchWorkspace 管理；网页只读对象快照，不自行创建 ID。
(function () {
  const { fetchJson, formatTime, formatNumber } = window.vsWeb;
  const KIND_LABEL = {
    target: "靶点", structure: "结构", pocket: "口袋", ligand: "配体",
    pose: "位姿", score: "评分", evidence: "证据", hypothesis: "假设", report: "报告",
  };
  const EVIDENCE_LABEL = {
    experimental_activity: "实测活性", experimental_structure: "实验结构",
    database: "数据库记录", literature: "文献证据", user_data: "用户提供",
    prediction: "计算预测", inference: "模型推断",
  };
  const TEMPLATE = `
    <div id="research-workspace" class="research-workspace">
      <aside class="research-sessions">
        <div class="research-panel-head"><span>研究任务</span><button id="research-refresh" class="link-button" type="button">刷新</button></div>
        <div id="research-session-list" class="research-session-list"></div>
      </aside>
      <main class="research-main">
        <header class="research-main-head">
          <div class="research-main-title"><h2 id="research-title">科研对象</h2><p id="research-subtitle">选择一个根会话查看共享对象表</p></div>
          <div class="research-actions">
            <input id="research-search" type="search" placeholder="搜索 ID、标签、来源或引用">
            <select id="research-kind"><option value="">全部类别</option></select>
            <select id="research-status"><option value="">全部状态</option><option value="active">使用中</option><option value="retired">已退役</option></select>
            <a id="research-open-session" class="link-button" href="#/history">打开会话</a>
          </div>
        </header>
        <div id="research-summary" class="research-summary"></div>
        <div class="research-content">
          <div id="research-object-list" class="research-object-list"></div>
          <aside id="research-object-detail" class="research-object-detail"><p class="research-empty">选择一个对象查看身份、证据等级与来源引用。</p></aside>
        </div>
      </main>
    </div>
  `;
  let root = null;
  let sessions = [];
  let selectedSession = "";
  let objects = [];
  let selectedObject = "";
  let requestToken = 0;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function rootSessions() {
    return sessions.filter((item) => !item.parentId);
  }

  function renderSessions() {
    const list = root.querySelector("#research-session-list");
    list.innerHTML = "";
    for (const item of rootSessions()) {
      const button = el("button", `research-session-row${item.id === selectedSession ? " is-active" : ""}`);
      button.type = "button";
      button.dataset.sessionId = item.id;
      button.appendChild(el("span", "research-session-title", item.title || item.id));
      const progress = item.taskProgress || {};
      button.appendChild(el("span", "research-session-meta",
        `${item.status === "running" ? "运行中" : item.status || "空闲"} · 完成 ${progress.done || 0} / 待办 ${progress.todo || 0}`));
      button.addEventListener("click", () => loadWorkspace(item.id));
      list.appendChild(button);
    }
    if (!list.children.length) list.appendChild(el("p", "research-empty", "暂无根会话。"));
  }

  function renderSummary(payload) {
    const box = root.querySelector("#research-summary");
    box.innerHTML = "";
    const counts = payload.counts || {};
    const active = payload.objects.filter((item) => item.status === "active").length;
    const retired = payload.objects.length - active;
    const metrics = [
      ["全部对象", payload.objects.length],
      ["靶点", counts.target || 0],
      ["结构", counts.structure || 0],
      ["口袋", counts.pocket || 0],
      ["配体", counts.ligand || 0],
      ["证据", counts.evidence || 0],
      ["假设", counts.hypothesis || 0],
    ];
    box.dataset.active = String(active);
    box.dataset.retired = String(retired);
    for (const [label, value] of metrics) {
      const card = el("div", "research-metric");
      card.appendChild(el("div", "research-metric-label", label));
      card.appendChild(el("div", "research-metric-value", formatNumber(value)));
      box.appendChild(card);
    }
  }

  function filteredObjects() {
    const kind = root.querySelector("#research-kind").value;
    const status = root.querySelector("#research-status").value;
    const query = root.querySelector("#research-search").value.trim().toLowerCase();
    return objects.filter((item) => {
      if (kind && item.kind !== kind) return false;
      if (status && item.status !== status) return false;
      if (!query) return true;
      return [item.id, item.key, item.label, item.source, ...(item.refs || [])]
        .join(" ").toLowerCase().includes(query);
    }).sort((a, b) => (a.status === "active" ? 0 : 1) - (b.status === "active" ? 0 : 1)
      || (b.updated_at || 0) - (a.updated_at || 0));
  }

  function refNode(ref) {
    if (/^(receptor|ligandset|artifact)#[0-9]+$/.test(ref)) {
      const link = el("a", "research-ref", ref);
      link.href = `#/history/${encodeURIComponent(selectedSession)}`;
      return link;
    }
    return el("code", "research-ref", ref);
  }

  function renderDetail(item) {
    const box = root.querySelector("#research-object-detail");
    box.innerHTML = "";
    if (!item) {
      box.appendChild(el("p", "research-empty", "选择一个对象查看身份、证据等级与来源引用。"));
      return;
    }
    box.appendChild(el("h3", "", item.label || item.id));
    const fields = [
      ["对象 ID", item.id], ["类别", KIND_LABEL[item.kind] || item.kind],
      ["身份键", item.key], ["来源", item.source || "—"],
      ["证据等级", EVIDENCE_LABEL[item.evidence_class] || item.evidence_class || "—"],
      ["Agent 角色", item.agent_role || "—"], ["任务 ID", item.task_id || "—"],
      ["版本", String(item.version || 1)], ["状态", item.status === "retired" ? "已退役" : "使用中"],
      ["创建时间", formatTime(item.created_at)], ["更新时间", formatTime(item.updated_at)],
    ];
    for (const [label, value] of fields) {
      const row = el("div", "research-detail-row");
      row.appendChild(el("div", "research-detail-label", label));
      row.appendChild(el("div", "research-detail-value", value));
      box.appendChild(row);
    }
    for (const [label, values] of [["来源引用", item.refs || []], ["支持假设", item.supports || []], ["反驳假设", item.refutes || []]]) {
      const row = el("div", "research-detail-row");
      row.appendChild(el("div", "research-detail-label", label));
      const refs = el("div", "research-ref-list");
      if (!values.length) refs.appendChild(el("span", "research-detail-value", "—"));
      else values.forEach((value) => refs.appendChild(refNode(value)));
      row.appendChild(refs);
      box.appendChild(row);
    }
  }

  function renderObjects() {
    const box = root.querySelector("#research-object-list");
    box.innerHTML = "";
    const items = filteredObjects();
    if (!items.length) {
      box.appendChild(el("p", "research-empty", objects.length ? "没有符合筛选条件的对象。" : "这个研究家族还没有登记科研对象。对象由 Agent 的研究工作区工具登记。"));
      renderDetail(null);
      return;
    }
    const chosen = items.find((item) => item.id === selectedObject) || items[0];
    selectedObject = chosen.id;
    const table = el("table", "research-object-table");
    table.innerHTML = "<thead><tr><th>对象</th><th>类别</th><th>来源</th><th>引用</th><th>状态</th><th>版本</th></tr></thead>";
    const body = el("tbody");
    for (const item of items) {
      const row = el("tr", item.id === selectedObject ? "is-selected" : "");
      row.appendChild(el("td", "research-object-label", item.label || item.key || item.id));
      row.appendChild(el("td", "", KIND_LABEL[item.kind] || item.kind));
      row.appendChild(el("td", "", item.source || "—"));
      row.appendChild(el("td", "", formatNumber((item.refs || []).length)));
      row.appendChild(el("td", "", item.status === "retired" ? "已退役" : "使用中"));
      row.appendChild(el("td", "", String(item.version || 1)));
      row.addEventListener("click", () => {
        selectedObject = item.id;
        renderObjects();
      });
      body.appendChild(row);
    }
    table.appendChild(body);
    box.appendChild(table);
    renderDetail(chosen);
  }

  async function loadWorkspace(sessionId) {
    selectedSession = sessionId;
    selectedObject = "";
    const token = ++requestToken;
    renderSessions();
    const session = sessions.find((item) => item.id === sessionId);
    root.querySelector("#research-title").textContent = session ? session.title : sessionId;
    root.querySelector("#research-subtitle").textContent = "正在读取共享科研对象表…";
    root.querySelector("#research-open-session").href = `#/history/${encodeURIComponent(sessionId)}`;
    try {
      const payload = await fetchJson(`/api/sessions/${encodeURIComponent(sessionId)}/research-workspace`);
      if (!root || token !== requestToken || selectedSession !== sessionId) return;
      objects = payload.objects || [];
      const active = objects.filter((item) => item.status === "active").length;
      root.querySelector("#research-subtitle").textContent =
        `家族 ${payload.familyId} · ${payload.total} 个对象 · ${active} 个使用中 · ${payload.total - active} 个已退役 · 只读快照`;
      renderSummary(payload);
      renderObjects();
    } catch (error) {
      if (!root || token !== requestToken) return;
      objects = [];
      root.querySelector("#research-subtitle").textContent = `读取失败：${error.message}`;
      renderSummary({ objects: [], counts: {} });
      renderObjects();
    }
  }

  async function mount(container, param = "") {
    container.innerHTML = TEMPLATE;
    root = container;
    requestToken += 1;
    const kind = root.querySelector("#research-kind");
    for (const [value, label] of Object.entries(KIND_LABEL)) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      kind.appendChild(option);
    }
    root.querySelector("#research-kind").addEventListener("change", renderObjects);
    root.querySelector("#research-status").addEventListener("change", renderObjects);
    root.querySelector("#research-search").addEventListener("input", renderObjects);
    root.querySelector("#research-refresh").addEventListener("click", () => loadWorkspace(selectedSession));
    try {
      const payload = await fetchJson("/api/sessions");
      sessions = (payload.sessions || []).filter((item) => !item.parentId);
      renderSessions();
      const requestedSession = (payload.sessions || []).find((item) => item.id === param);
      const requestedId = requestedSession && requestedSession.parentId
        ? requestedSession.parentId
        : requestedSession && requestedSession.id;
      const requested = sessions.some((item) => item.id === requestedId)
        ? requestedId
        : (sessions[0] && sessions[0].id);
      if (requested) await loadWorkspace(requested);
      else {
        renderSummary({ objects: [], counts: {} });
        renderObjects();
      }
    } catch (error) {
      root.querySelector("#research-session-list").appendChild(el("p", "research-empty", `读取会话失败：${error.message}`));
    }
    return { unmount() { requestToken += 1; root = null; } };
  }

  window.vsPages.research = { mount };
})();
