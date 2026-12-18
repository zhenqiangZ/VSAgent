// 参考与候选叠合页。数据来自 record_view_page 为 pose_comparison 产物写出的
// overlay.json 与三份坐标；页面只负责把两侧配体按不同颜色显示、画关键相互作用
// 与药效特征匹配线，不做任何比较计算。

(function () {
  const { ensureViewer, fetchJson } = window.vsWeb;

  let root = null;
  let loadSeq = 0;

  const TEMPLATE = `
    <div id="overlay-page" style="display:flex;height:100%;gap:16px;padding:12px;box-sizing:border-box">
      <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:8px">
        <div id="overlay-title" style="font-weight:600">加载中</div>
        <div id="overlay-viewer" style="flex:1;min-height:320px;border:1px solid #d7dde6;border-radius:8px"></div>
      </div>
      <aside style="width:320px;overflow:auto;border:1px solid #d7dde6;border-radius:8px;padding:12px">
        <section><h2>叠合概览</h2><div id="overlay-summary"></div></section>
        <section><h2>关键相互作用</h2><ul id="overlay-interactions"></ul></section>
        <section><h2>药效特征匹配</h2><ul id="overlay-features"></ul></section>
      </aside>
    </div>`;

  function appendItem(list, text) {
    const item = document.createElement("li");
    item.textContent = text;
    list.appendChild(item);
  }

  async function mount(container, param) {
    await ensureViewer();
    container.innerHTML = TEMPLATE;
    root = container;
    const token = ++loadSeq;
    const viewId = String(param || "");
    if (!viewId) {
      container.querySelector("#overlay-title").textContent = "缺少叠合视图编号";
      return { unmount() { root = null; } };
    }
    const base = `/runs/views/${encodeURIComponent(viewId)}/`;
    let overlay;
    try {
      overlay = await fetchJson(`${base}overlay.json`);
    } catch (error) {
      container.querySelector("#overlay-title").textContent =
        `读取叠合数据失败：${error.message}`;
      return { unmount() { root = null; } };
    }
    if (token !== loadSeq || !root) return { unmount() { root = null; } };

    const reference = overlay.reference || {};
    const candidate = overlay.candidate || {};
    container.querySelector("#overlay-title").textContent =
      `叠合 · ${reference.label || "参考"} vs ${candidate.label || "候选"}`;

    const viewerEl = container.querySelector("#overlay-viewer");
    await window.vsViewer.initViewer(viewerEl, { background: "#eef2f7" });
    if (token !== loadSeq || !root) {
      window.vsViewer.disposeViewer();
      return { unmount() { root = null; } };
    }

    const receptorRef = await window.vsViewer.loadStructure({
      url: `${base}${(overlay.receptor || {}).file || "receptor.pdb"}`,
      format: "pdb",
    });
    await window.vsViewer.setRepresentation("cartoon", { color: "#9aa4b2" }, receptorRef);

    const referenceRef = await window.vsViewer.loadStructure({
      url: `${base}${reference.file || "reference.pdb"}`,
      format: "pdb",
    });
    await window.vsViewer.setRepresentation(
      "ball-and-stick",
      { color: reference.color || "#3b6fe0", size: 0.26, sizeAromatic: 0.34 },
      referenceRef
    );

    const candidateRef = await window.vsViewer.loadStructure({
      url: `${base}${candidate.file || "candidate.pdb"}`,
      format: "pdb",
    });
    await window.vsViewer.setRepresentation(
      "ball-and-stick",
      { color: candidate.color || "#e05a4f", size: 0.26, sizeAromatic: 0.34 },
      candidateRef
    );

    let featureRef = "";
    const featureFile = (overlay.features || {}).file || "";
    if (featureFile) {
      featureRef = await window.vsViewer.loadStructure({
        url: `${base}${featureFile}`,
        format: "pdb",
      });
      await window.vsViewer.clearRepresentations(featureRef);
    }
    if (token !== loadSeq || !root) return { unmount() { root = null; } };

    const schemas = [];
    for (const pair of (overlay.features || {}).pairs || []) {
      if (!featureRef) continue;
      schemas.push({
        kind: "pi-stacking",
        aStructureRef: featureRef,
        bStructureRef: featureRef,
        a: pair.a,
        b: pair.b,
        description: `药效特征匹配 · ${pair.type || ""} ${pair.distance ?? ""} Å`,
      });
    }
    for (const item of overlay.interactions || []) {
      const ligandRef = item.side === "candidate" ? candidateRef : referenceRef;
      schemas.push({
        kind: item.kind || "hydrophobic",
        aStructureRef: receptorRef,
        bStructureRef: ligandRef,
        a: item.a,
        b: item.b,
        description: `${item.side === "candidate" ? "候选" : "参考"} · ${item.label || ""} · ${item.detail || item.kind || ""}`,
      });
    }
    if (schemas.length) {
      await window.vsViewer.showInteractionSchemas(schemas);
    }
    await window.vsViewer.focusStructures([referenceRef, candidateRef], 4);

    const summary = container.querySelector("#overlay-summary");
    const comparability = overlay.comparability || {};
    const lines = [
      `参考：${reference.label || "—"}（${reference.evidence_class || "未知"}）`,
      `候选：${candidate.label || "—"}（${candidate.evidence_class || "未知"}）`,
      `可比性：${comparability.comparable ? "可比" : "不可比"}（${comparability.mode || "—"}）`,
    ];
    const metrics = overlay.metrics || {};
    if (metrics.shape && metrics.shape.available) {
      lines.push(`空间重叠：Jaccard ${Number(metrics.shape.jaccard).toFixed(3)}`);
    }
    if (metrics.mapping && metrics.mapping.available && metrics.mapping.rmsd !== null) {
      lines.push(`原子映射 RMSD：${Number(metrics.mapping.rmsd).toFixed(3)} Å`);
    }
    if (metrics.interaction && metrics.interaction.available) {
      lines.push(`IFP Jaccard：${Number(metrics.interaction.jaccard_ifp).toFixed(3)}`);
    }
    if (metrics.pharmacophore && metrics.pharmacophore.available) {
      lines.push(
        `药效特征匹配：${metrics.pharmacophore.matched_count}/${metrics.pharmacophore.ref_feature_count}`
      );
    }
    for (const line of lines) {
      const paragraph = document.createElement("p");
      paragraph.textContent = line;
      summary.appendChild(paragraph);
    }
    const interactionList = container.querySelector("#overlay-interactions");
    for (const item of (overlay.interactions || []).slice(0, 40)) {
      appendItem(
        interactionList,
        `${item.side === "candidate" ? "候选" : "参考"} · ${item.label || ""} · ${item.kind || ""} ${item.distance ?? ""} Å`
      );
    }
    if (!(overlay.interactions || []).length) {
      appendItem(interactionList, "没有关键相互作用记录。");
    }
    const featureList = container.querySelector("#overlay-features");
    for (const pair of (overlay.features || {}).pairs || []) {
      appendItem(featureList, `${pair.type || ""} · 距离 ${pair.distance ?? "—"} Å`);
    }
    if (!((overlay.features || {}).pairs || []).length) {
      appendItem(featureList, "没有药效特征匹配记录。");
    }
    window.__overlay = overlay;
    window.__ready = true;

    return {
      unmount() {
        loadSeq += 1;
        window.vsViewer.disposeViewer();
        root = null;
      },
    };
  }

  window.vsPages.overlay = { mount };
})();
