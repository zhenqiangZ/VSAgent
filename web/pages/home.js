// 工作空间首页：默认页。只做三件事——发现任务、恢复任务、看哪一条还在跑。
//
// 列表不轮询整表：解析状态文件要半秒（6.6MB），运行中的行只拉 live 快照（几 KB）。
// 某一行从「运行中」变成别的状态时，才重取一次整表，那时状态文件刚写完，正好读到
// 新封存的主题。

(function () {
  const { fetchJson, formatNumber, formatTime } = window.vsWeb;

  const TEMPLATE = `
    <div class="home">
      <aside class="home-side">
        <div class="home-brand">VSAgent</div>
        <div class="home-side-label">工作空间</div>
        <div id="home-running" class="home-running"></div>
        <div class="home-side-label">全部任务</div>
        <ul id="home-side-list" class="home-side-list"></ul>
      </aside>
      <main class="home-main">
        <section class="home-hero">
          <h1>把一件事交给它</h1>
          <p>查靶点、取结构、准备受体、对接、打分。过程按主题分段记录，产物留在右侧。</p>
        </section>
        <div id="home-composer" class="home-composer"></div>
        <section class="home-panel home-progress-panel">
          <div class="home-panel-head"><span>研究进展</span><span class="home-panel-note">来自任务状态记录</span></div>
          <div id="home-progress" class="home-progress"></div>
        </section>
        <section class="home-panel home-campaign-panel">
          <div class="home-panel-head"><span>Agent 任务依赖</span><span class="home-panel-note">结构化派发 · 任务 DAG</span></div>
          <div id="home-campaigns"></div>
        </section>
        <section class="home-panel">
          <div class="home-panel-head">
            <span>最近任务</span>
            <a href="#/history">打开会话历史</a>
          </div>
          <div id="home-tasks"></div>
        </section>
      </main>
    </div>
  `;

  // 与 Chat 左栏同一套词。`idle` 是刚建出来还没跑过的会话。
  const STATUS_TEXT = {
    idle: "待开始",
    running: "运行中",
    done: "已完成",
    failed: "失败",
    cancelled: "已中断",
  };

  const POLL_INTERVAL = 15000;
  const MAX_HOME_STREAMS = 8;

  let root = null;
  let sessions = [];
  let timer = null;
  const liveStreams = new Map();
  // 换页时旧请求可能还在路上；回来时页面对不上就不画。
  let token = 0;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function relativeTime(seconds) {
    if (!seconds) return "—";
    const gap = Date.now() / 1000 - seconds;
    if (gap < 60) return "刚刚";
    if (gap < 3600) return `${Math.floor(gap / 60)} 分钟前`;
    if (gap < 86400) return `${Math.floor(gap / 3600)} 小时前`;
    if (gap < 86400 * 7) return `${Math.floor(gap / 86400)} 天前`;
    return formatTime(seconds).slice(0, 10);
  }

  function statusBadge(status) {
    const value = STATUS_TEXT[status] ? status : "idle";
    return el("span", `home-status status-${value}`, STATUS_TEXT[value]);
  }

  // 任务按「在跑的排前面，其余按更新时间倒序」排。服务端已经按时间倒序给过一次，
  // 这里只把运行中的挑到前面。
  function ordered() {
    const roots = sessions.filter((item) => !item.parentId);
    const running = roots.filter((item) => item.status === "running");
    const rest = roots.filter((item) => item.status !== "running");
    return running.concat(rest);
  }

  function liveLine(item) {
    const data = item.live;
    if (!data || !data.running) return "";
    const step = (data.steps ? data.steps.length : 0) + 1;
    const title = data.title || "正在进行的主题";
    return `第 ${data.topicIndex || 0} 个主题 · ${title} · 第 ${step} 步`;
  }

  function openTask(item, eventId) {
    const suffix = eventId ? `?event=${encodeURIComponent(eventId)}` : "";
    window.location.hash = `#/history/${encodeURIComponent(item.id)}${suffix}`;
  }

  // 左栏：一行一个任务，只放标题与状态。这里是导航，详细信息在右边那张表里。
  function renderSide(list) {
    const box = root.querySelector("#home-side-list");
    const runningBox = root.querySelector("#home-running");
    box.innerHTML = "";
    runningBox.innerHTML = "";

    const running = list.filter((item) => item.status === "running");
    if (running.length) {
      for (const item of running) runningBox.appendChild(sideRow(item, true));
    } else {
      runningBox.appendChild(el("div", "home-empty-line", "没有正在跑的任务"));
    }

    for (const item of list) {
      if (item.status === "running") continue;
      box.appendChild(sideRow(item, false));
    }
    if (!list.length) {
      box.appendChild(el("li", "home-empty-line", "还没有任务"));
    }
  }

  function sideRow(item, withLive) {
    const row = el("button", "home-side-row");
    row.type = "button";
    row.dataset.task = item.id;
    row.appendChild(el("span", "home-side-title", item.title || "（没有标题）"));
    row.appendChild(statusBadge(item.status));
    if (withLive) {
      const line = el("span", "home-side-live");
      line.dataset.liveFor = item.id;
      line.textContent = liveLine(item);
      row.appendChild(line);
    }
    row.addEventListener("click", () => openTask(item, item.lastEvent && item.lastEvent.id));
    return row;
  }

  // 主区：最近任务表。一行给到「最近一个主题」，点进去直接落在那一章。
  function renderTable(list) {
    const box = root.querySelector("#home-tasks");
    box.innerHTML = "";
    if (!list.length) {
      box.appendChild(
        el("p", "home-empty", "还没有任务。在终端里开一轮，跑过的任务会出现在这里。")
      );
      return;
    }

    const table = el("table", "home-table");
    const head = el("thead");
    const headRow = el("tr");
    for (const [label, name] of [
      ["任务", "task"],
      ["状态", "status"],
      ["主题", "topics"],
      ["产物", "artifacts"],
      ["更新", "updated"],
    ]) {
      headRow.appendChild(el("th", `home-col-${name}`, label));
    }
    head.appendChild(headRow);
    table.appendChild(head);

    const body = el("tbody");
    for (const item of list.slice(0, 10)) {
      const row = el("tr", "home-task-row");
      row.dataset.task = item.id;
      row.tabIndex = 0;

      const name = el("td", "home-col-task");
      name.appendChild(el("div", "home-task-title", item.title || "（没有标题）"));
      const sub = el("div", "home-task-sub");
      if (item.status === "running") {
        const live = el("span", "home-task-live");
        live.dataset.liveFor = item.id;
        live.textContent = liveLine(item);
        sub.appendChild(live);
      } else if (item.lastEvent) {
        sub.appendChild(
          el(
            "span",
            "",
            `主题 ${String(item.lastEvent.topicIndex || 0).padStart(2, "0")} · ${item.lastEvent.title || "（没有标题）"}`
          )
        );
      } else {
        sub.appendChild(el("span", "", "还没有封存的主题"));
      }
      name.appendChild(sub);

      row.appendChild(name);
      const status = el("td", "home-col-status");
      status.appendChild(statusBadge(item.status));
      row.appendChild(status);
      row.appendChild(el("td", "home-col-topics", formatNumber(item.eventCount)));
      row.appendChild(el("td", "home-col-artifacts", formatNumber(item.artifactCount)));
      const updated = el("td", "home-col-updated", relativeTime(item.updatedAt));
      updated.title = formatTime(item.updatedAt);
      row.appendChild(updated);

      row.addEventListener("click", () => openTask(item, item.lastEvent && item.lastEvent.id));
      row.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        openTask(item, item.lastEvent && item.lastEvent.id);
      });
      body.appendChild(row);
    }
    table.appendChild(body);
    box.appendChild(table);
  }

  function renderProgress(list) {
    const box = root.querySelector("#home-progress");
    box.innerHTML = "";
    const totals = list.reduce((sum, item) => {
      const p = item.taskProgress || {};
      sum.done += Number(p.done || 0);
      sum.todo += Number(p.todo || 0);
      sum.blockers += Number(p.blockers || 0);
      sum.hypotheses += Number(p.openHypotheses || 0);
      return sum;
    }, { done: 0, todo: 0, blockers: 0, hypotheses: 0 });
    const metrics = [
      ["已完成事项", totals.done],
      ["待办事项", totals.todo],
      ["阻塞事项", totals.blockers],
      ["待检验假设", totals.hypotheses],
    ];
    for (const [label, value] of metrics) {
      const card = el("div", "home-metric");
      card.appendChild(el("div", "home-metric-label", label));
      card.appendChild(el("div", "home-metric-value", formatNumber(value)));
      box.appendChild(card);
    }
    const active = list.filter((item) => item.status === "running").length;
    const note = el("div", "home-progress-note",
      `${list.length} 个研究任务 · ${active} 个正在执行`);
    box.appendChild(note);
  }

  function taskKey(value) {
    return String(value || "").replace(/#[0-9]+$/, "");
  }

  function drawCampaignEdges(flow, svg, edges, nodes, markerId) {
    const bounds = flow.getBoundingClientRect();
    const width = Math.max(flow.clientWidth, flow.scrollWidth);
    const height = Math.max(flow.clientHeight, flow.scrollHeight);
    if (!width || !height) return;
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.innerHTML = "";
    const defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
    const marker = document.createElementNS("http://www.w3.org/2000/svg", "marker");
    marker.setAttribute("id", markerId);
    marker.setAttribute("markerWidth", "7");
    marker.setAttribute("markerHeight", "7");
    marker.setAttribute("refX", "6");
    marker.setAttribute("refY", "3");
    marker.setAttribute("orient", "auto");
    const tip = document.createElementNS("http://www.w3.org/2000/svg", "path");
    tip.setAttribute("d", "M0,0 L6,3 L0,6");
    tip.setAttribute("fill", "none");
    tip.setAttribute("stroke", "currentColor");
    marker.appendChild(tip);
    defs.appendChild(marker);
    svg.appendChild(defs);
    for (const edge of edges) {
      const from = nodes.get(edge.from);
      const to = nodes.get(edge.to);
      if (!from || !to) continue;
      const a = from.getBoundingClientRect();
      const b = to.getBoundingClientRect();
      const x1 = a.right - bounds.left + flow.scrollLeft;
      const y1 = a.top + a.height / 2 - bounds.top + flow.scrollTop;
      const x2 = b.left - bounds.left + flow.scrollLeft;
      const y2 = b.top + b.height / 2 - bounds.top + flow.scrollTop;
      const bend = Math.max(24, (x2 - x1) * 0.45);
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`);
      path.setAttribute("class", "campaign-edge");
      path.setAttribute("marker-end", `url(#${markerId})`);
      svg.appendChild(path);
    }
  }

  function renderCampaigns(list) {
    const box = root.querySelector("#home-campaigns");
    box.innerHTML = "";
    const groups = [];
    for (const parent of list) {
      const children = sessions.filter((item) =>
        item.parentId === parent.id && item.taskId
      );
      const byCampaign = new Map();
      for (const child of children) {
        const key = child.campaignId || parent.id;
        if (!byCampaign.has(key)) byCampaign.set(key, []);
        byCampaign.get(key).push(child);
      }
      for (const [campaignId, items] of byCampaign) {
        groups.push({ parent, campaignId, items });
      }
    }
    groups.sort((a, b) =>
      Math.max(...b.items.map((item) => item.updatedAt || 0))
      - Math.max(...a.items.map((item) => item.updatedAt || 0))
    );
    if (!groups.length) {
      box.appendChild(el("p", "home-empty", "结构化派发后，任务之间的前置关系会显示在这里。"));
      return;
    }
    for (const [groupIndex, group] of groups.slice(0, 4).entries()) {
      const section = el("section", "campaign-group");
      const heading = el("div", "campaign-group-head");
      heading.appendChild(el("strong", "", group.parent.title || "研究任务"));
      heading.appendChild(el("span", "campaign-group-meta",
        `${group.items.length} 个 Agent · ${group.campaignId}`));
      section.appendChild(heading);

      const byKey = new Map();
      for (const item of group.items) {
        const key = taskKey(item.taskId);
        const old = byKey.get(key);
        if (!old || (item.updatedAt || 0) > (old.updatedAt || 0)) byKey.set(key, item);
      }
      const nodes = new Map();
      for (const item of byKey.values()) {
        const key = taskKey(item.taskId);
        nodes.set(key, {
          key, item, title: item.agentRole || item.title || item.taskId,
          goal: item.taskProgress && item.taskProgress.goal || "",
          status: item.status || "idle",
          dependencies: (item.taskDependencies || []).map(taskKey).filter(Boolean),
          placeholder: false,
        });
      }
      for (const node of [...nodes.values()]) {
        for (const dependency of node.dependencies) {
          if (!nodes.has(dependency)) {
            nodes.set(dependency, {
              key: dependency, item: null, title: dependency,
              goal: "等待前置任务派发", status: "idle",
              dependencies: [], placeholder: true,
            });
          }
        }
      }
      const levels = new Map();
      const visiting = new Set();
      const levelOf = (key) => {
        if (levels.has(key)) return levels.get(key);
        if (visiting.has(key)) return 0;
        visiting.add(key);
        const node = nodes.get(key);
        const parents = node.dependencies.filter((id) => nodes.has(id));
        const level = parents.length
          ? 1 + Math.max(...parents.map(levelOf))
          : 0;
        visiting.delete(key);
        levels.set(key, level);
        return level;
      };
      for (const key of nodes.keys()) levelOf(key);

      const flow = el("div", "campaign-flow");
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("class", "campaign-edges");
      svg.setAttribute("aria-hidden", "true");
      flow.appendChild(svg);
      const nodeElements = new Map();
      const maxLevel = Math.max(0, ...levels.values());
      for (let level = 0; level <= maxLevel; level += 1) {
        const column = el("div", "campaign-column");
        column.appendChild(el("div", "campaign-column-label",
          level === 0 ? "起始任务" : `第 ${level + 1} 层`));
        const members = [...nodes.values()]
          .filter((node) => levels.get(node.key) === level)
          .sort((a, b) => a.title.localeCompare(b.title));
        for (const node of members) {
          const card = el("article", `campaign-node${node.placeholder ? " is-placeholder" : ""}`);
          card.dataset.nodeId = node.key;
          const head = el("div", "campaign-node-head");
          head.appendChild(el("strong", "campaign-node-title", node.title));
          head.appendChild(statusBadge(node.status));
          card.appendChild(head);
          if (node.goal) card.appendChild(el("div", "campaign-node-goal", node.goal));
          if (node.dependencies.length) {
            card.appendChild(el("div", "campaign-node-deps",
              `依赖：${node.dependencies.join("、")}`));
          }
          if (node.item) {
            card.tabIndex = 0;
            card.addEventListener("click", () => openTask(node.item));
          }
          column.appendChild(card);
          nodeElements.set(node.key, card);
        }
        flow.appendChild(column);
      }
      section.appendChild(flow);
      box.appendChild(section);
      const edges = [];
      for (const node of nodes.values()) {
        for (const dependency of node.dependencies) {
          if (nodes.has(dependency)) edges.push({ from: dependency, to: node.key });
        }
      }
      const markerId = `campaign-arrow-${groupIndex}`;
      requestAnimationFrame(() => drawCampaignEdges(flow, svg, edges, nodeElements, markerId));
    }
  }

  function render() {
    const list = ordered();
    renderSide(list);
    renderTable(list);
    renderProgress(list);
    renderCampaigns(list);
    syncLiveStreams();
  }

  // 只改运行中那几行的实时文字，不重画整页：重画会打断悬停与键盘焦点。
  function patchLive(data) {
    const step = (data.steps ? data.steps.length : 0) + 1;
    const text = `第 ${data.topicIndex || 0} 个主题 · ${data.title || "正在进行的主题"} · 第 ${step} 步`;
    for (const node of root.querySelectorAll(`[data-live-for="${data.sessionId}"]`)) {
      node.textContent = text;
    }
  }

  function stopLiveStreams() {
    for (const stream of liveStreams.values()) stream.close();
    liveStreams.clear();
  }

  function syncLiveStreams() {
    if (!root || document.visibilityState !== "visible" || typeof EventSource === "undefined") {
      return;
    }
    const wanted = sessions
      .filter((item) => item.status === "running")
      .slice(0, MAX_HOME_STREAMS);
    const ids = new Set(wanted.map((item) => item.id));
    for (const [id, stream] of liveStreams) {
      if (!ids.has(id)) {
        stream.close();
        liveStreams.delete(id);
      }
    }
    for (const item of wanted) {
      if (liveStreams.has(item.id)) continue;
      const pageToken = token;
      const stream = new EventSource(
        `/api/sessions/${encodeURIComponent(item.id)}/live/stream`
      );
      stream.addEventListener("live", (event) => {
        if (!root || pageToken !== token) return;
        let data;
        try {
          data = JSON.parse(event.data);
        } catch (error) {
          return;
        }
        if (!data.present) return;
        const current = sessions.find((entry) => entry.id === item.id);
        if (!current) return;
        if (data.running) {
          current.live = data;
          patchLive(data);
        } else if (current.status === "running") {
          loadSessions().catch(() => {});
        }
      });
      liveStreams.set(item.id, stream);
    }
  }

  async function pollRunning() {
    if (document.visibilityState !== "visible") return;
    const running = sessions.filter((item) => item.status === "running");
    if (!running.length) return;

    let finished = false;
    for (const item of running) {
      let data = null;
      try {
        data = await fetchJson(`/api/sessions/${encodeURIComponent(item.id)}/live`);
      } catch (error) {
        // 单行取不到就跳过这一轮，其它行照常更新；下一轮再试。
        continue;
      }
      if (!data || !data.present) continue;
      if (!data.running) {
        finished = true;
        continue;
      }
      item.live = data;
      patchLive(data);
    }
    if (finished) await loadSessions();
  }

  function startPolling() {
    stopPolling();
    timer = window.setInterval(
      pollRunning,
      typeof EventSource === "undefined" ? 5000 : POLL_INTERVAL
    );
  }

  function stopPolling() {
    if (timer) window.clearInterval(timer);
    timer = null;
  }

  async function loadSessions() {
    const current = token;
    const payload = await fetchJson("/api/sessions");
    if (current !== token) return;
    stopLiveStreams();
    sessions = payload.sessions || [];
    render();
  }

  async function mount(container) {
    container.innerHTML = TEMPLATE;
    root = container;
    token += 1;
    sessions = [];

    const composer = window.vsComposer.createComposer({
      quick: true,
      // 提交成功就进这个任务的会话页：进度、主题与产物都在那一页，
      // 留在首页只能看到一个刚变成「运行中」的行。
      onSubmitted(sessionId) {
        window.location.hash = `#/history/${encodeURIComponent(sessionId)}`;
      },
    });
    container.querySelector("#home-composer").appendChild(composer.element);

    try {
      await loadSessions();
    } catch (error) {
      const box = container.querySelector("#home-tasks");
      box.innerHTML = "";
      box.appendChild(el("p", "home-empty", `读取任务列表失败：${error.message}`));
    }
    startPolling();

    const onVisible = () => {
      if (document.visibilityState === "visible") {
        syncLiveStreams();
        pollRunning();
      } else {
        stopLiveStreams();
      }
    };
    document.addEventListener("visibilitychange", onVisible);

    return {
      unmount() {
        document.removeEventListener("visibilitychange", onVisible);
        stopPolling();
        stopLiveStreams();
        root = null;
        token += 1;
      },
    };
  }

  window.vsPages.home = { mount };
})();
