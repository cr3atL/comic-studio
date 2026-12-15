const state = {
  projects: [],
  revisions: {},
  activeProjectId: null,
  status: null,
  activeTab: "dual",
  selectedRowId: null,
  reader: {
    mode: "none", // "images" | "screen" | "none"
    zoom: 100,
    snipActive: false,
    dragging: false,
    startX: 0,
    startY: 0,
    screenStream: null,
  },
  typesetPos: { x: 0.5, y: 0.85 },
  inpaint: {
    drawing: false,
    strokes: [],
    currentStroke: [],
    panelId: null,
    imgW: 0,
    imgH: 0,
  },
};

const TAB_TITLES = {
  dual: "边看边写·双栏创作",
  storyboard: "分镜总览",
  slice: "漫画智能切图",
  video: "视频抽帧去重",
  inpaint: "AI 无痕擦字 (LaMa)",
  upscale: "Real-ESRGAN 动漫超分",
  typeset: "多语言嵌字与配音",
  jianying: "剪映 PC 草稿导出",
  settings: "引擎状态与设置",
};

const KF_OPTIONS = [
  ["default", "默认运镜"],
  ["up", "向上平移"],
  ["down", "向下平移"],
  ["zoom_in", "推进放大"],
  ["zoom_out", "拉远缩小"],
  ["left", "向左平移"],
  ["right", "向右平移"],
  ["none", "静止无运镜"],
];

function $(id) { return document.getElementById(id); }

function showToast(msg, type = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  $("toastContainer").appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

function setLoading(show, text = "正在处理中，请稍候...") {
  $("loadingText").textContent = text;
  $("loadingOverlay").classList.toggle("hidden", !show);
}

const projectWrites = new Map();

function apiJson(url, options = {}) {
  const body = options.body instanceof FormData ? options.body.get("project_id")
    : typeof options.body === "string" ? JSON.parse(options.body).project_id : null;
  const id = url.match(/^\/api\/projects\/([^/]+)/)?.[1] || body;
  if (!id || id === "restore" || !options.method || options.method === "GET") {
    return sendJson(url, options);
  }
  // 同一页面连续提交时，后一个请求使用前一个请求成功后的版本。
  const previous = projectWrites.get(id) || Promise.resolve();
  const pending = previous.then(() => {
    const revision = state.revisions[id];
    if (!revision) throw new Error("工程已移走，请刷新页面。");
    return sendJson(url, { ...options, headers: { ...options.headers, "If-Match": `"${revision}"` } });
  });
  projectWrites.set(id, pending);
  return pending.finally(() => {
    if (projectWrites.get(id) === pending) projectWrites.delete(id);
  });
}

async function sendJson(url, options) {
  const res = await fetch(url, options);
  const data = await res.json();
  if (!res.ok || data.error) {
    throw new Error(data.error || `请求失败 (${res.status})`);
  }
  if (data.project && data.revision) state.revisions[data.project.id] = data.revision;
  return data;
}

function activeProject() {
  return state.projects.find((p) => p.id === state.activeProjectId) || null;
}

function html(value) {
  return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function mediaUrl(pid, rel, ver = 0) {
  const path = rel.replaceAll("\\", "/").split("/").map(encodeURIComponent).join("/");
  return `/api/media/${encodeURIComponent(pid)}/${path}?v=${encodeURIComponent(ver)}`;
}

function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tab}`);
  });
  $("pageTitle").textContent = TAB_TITLES[tab] || tab;

  if (tab === "inpaint") loadInpaintPanel();
  if (tab === "typeset") renderTypesetAndTts();
}

function syncProjectState(updatedProj) {
  const idx = state.projects.findIndex((p) => p.id === updatedProj.id);
  if (idx >= 0) state.projects[idx] = updatedProj;
  else state.projects.unshift(updatedProj);
  renderAll();
}

function renderAll() {
  const sel = $("projectSelect");
  sel.innerHTML = state.projects
    .map((p) => `<option value="${html(p.id)}" ${p.id === state.activeProjectId ? "selected" : ""}>${html(p.name)} (${p.panels.length})</option>`)
    .join("");

  const proj = activeProject();
  const count = proj ? proj.panels.length : 0;
  const totalSec = proj ? proj.panels.reduce((a, p) => a + (Number(p.duration) || 3.5), 0) : 0;
  $("badgePanelCount").textContent = count;
  $("pageMeta").textContent = `当前项目：${proj ? proj.name : "-"} · ${count} 张分镜 · 预计总时长 ${totalSec.toFixed(1)} 秒`;

  renderDualTable();
  renderStoryboard();
  populatePanelSelects();
  if (state.activeTab === "inpaint") loadInpaintPanel();
  if (state.activeTab === "typeset") renderTypesetAndTts();
}

function renderDualTable() {
  const proj = activeProject();
  const tbody = $("dualTableBody");
  if (!tbody) return;
  if (!proj || proj.panels.length === 0) {
    $("totalWordCount").textContent = "0";
    tbody.innerHTML = `
      <tr>
        <td colspan="4" style="text-align:center;padding:36px 16px;color:var(--muted);">
          暂无分镜行，点击上方「+ 新增行」或「📝 导入文案分行」，或在左侧开启拉框截图自动生成！
        </td>
      </tr>
    `;
    return;
  }

  if (!state.selectedRowId || !proj.panels.some((p) => p.id === state.selectedRowId)) {
    state.selectedRowId = proj.panels[0].id;
  }

  const totalChars = proj.panels.reduce((acc, p) => acc + (p.text || "").replace(/\s+/g, "").length, 0);
  $("totalWordCount").textContent = totalChars;

  tbody.innerHTML = proj.panels
    .map((p, i) => {
      const selCls = p.id === state.selectedRowId ? "selected" : "";
      const kfVal = p.keyframe || "default";
      const kfOpts = KF_OPTIONS.map(([v, l]) => `<option value="${v}" ${v === kfVal ? "selected" : ""}>${l}</option>`).join("");
      const thumbHtml = p.image_rel
        ? `<img src="${mediaUrl(proj.id, p.image_rel, p.ver)}" alt="panel" />
           <div class="dual-thumb-tools">
             <button class="thumb-ico-btn" onclick="event.stopPropagation();jumpToInpaint(${html(JSON.stringify(p.id))})" title="AI擦字">擦</button>
             <button class="thumb-ico-btn" onclick="event.stopPropagation();upscaleSingle(${html(JSON.stringify(p.id))})" title="超分">超</button>
             <button class="thumb-ico-btn" onclick="event.stopPropagation();jumpToTypeset(${html(JSON.stringify(p.id))})" title="嵌字">字</button>
             ${p.backup_rel ? `<button class="thumb-ico-btn" onclick="event.stopPropagation();revertPanel(${html(JSON.stringify(p.id))})" title="还原">原</button>` : ""}
           </div>`
        : `<span>点击选中<br/>左侧拉框截图<br/>或 Ctrl+V 粘贴</span>`;
      return `
        <tr class="dual-row ${selCls}" data-row-id="${html(p.id)}" onclick="selectDualRow(${html(JSON.stringify(p.id))})">
          <td>
            <div class="row-id-col">
              <span>${i}</span>
              <button class="row-mini-btn" onclick="event.stopPropagation();insertBlankRow(${i + 1})" title="在下方插入空白行">+</button>
              <button class="row-mini-btn del" onclick="event.stopPropagation();deletePanel(${html(JSON.stringify(p.id))})" title="删除此行">-</button>
            </div>
          </td>
          <td>
            <div class="dual-thumb-box">${thumbHtml}</div>
          </td>
          <td>
            <div class="dual-kf-col">
              <select class="input-ctrl" onclick="event.stopPropagation()" onchange="updatePanelField(${html(JSON.stringify(p.id))}, { keyframe: this.value })">${kfOpts}</select>
              <input class="input-ctrl" type="number" step="0.1" min="0.5" value="${Number(p.duration) || 3.5}"
                onclick="event.stopPropagation()" onchange="updatePanelField(${html(JSON.stringify(p.id))}, { duration: parseFloat(this.value) })" title="分镜时长(秒)" />
              ${p.audio_rel ? `<span style="font-size:11px;color:#10b981;">🔊 已配音</span>` : `<span style="font-size:11px;color:var(--muted);">未配音</span>`}
            </div>
          </td>
          <td>
            <textarea class="dual-script-input" placeholder="看着左侧漫画，在这里直接写解说文案..."
              onfocus="selectDualRow(${html(JSON.stringify(p.id))}, false)"
              oninput="updateLiveWordCount()"
              onchange="updatePanelField(${html(JSON.stringify(p.id))}, { text: this.value })">${html(p.text)}</textarea>
          </td>
        </tr>
      `;
    })
    .join("");
}

window.selectDualRow = (panelId, rerender = true) => {
  state.selectedRowId = panelId;
  if (rerender) {
    document.querySelectorAll(".dual-row").forEach((tr) => {
      tr.classList.toggle("selected", tr.dataset.rowId === panelId);
    });
  }
};

window.updateLiveWordCount = () => {
  let total = 0;
  document.querySelectorAll(".dual-script-input").forEach((ta) => {
    total += (ta.value || "").replace(/\s+/g, "").length;
  });
  $("totalWordCount").textContent = total;
};

window.insertBlankRow = async (insertIndex = null) => {
  const proj = activeProject();
  if (!proj) return;
  try {
    const res = await apiJson(`/api/projects/${proj.id}/panels/blank`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ insert_index: insertIndex }),
    });
    state.selectedRowId = res.panel.id;
    syncProjectState(res.project);
  } catch (e) {
    showToast(e.message, "err");
  }
};

async function submitCapturedImage(dataUrl) {
  const proj = activeProject();
  if (!proj) return;
  // 如果当前选中行还没有图，就填到选中行；如果已有图，则询问/自动追加或覆盖当前选中行
  const curPanel = proj.panels.find((p) => p.id === state.selectedRowId);
  const targetPanelId = curPanel ? curPanel.id : null;
  try {
    const res = await apiJson(`/api/projects/${proj.id}/capture`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ image_data_url: dataUrl, panel_id: targetPanelId }),
    });
    // 自动把焦点跳到下一行（若当前是最后一行则保持，方便继续写文案）
    const panels = res.project.panels;
    const idx = panels.findIndex((p) => p.id === res.panel.id);
    if (idx >= 0 && idx + 1 < panels.length && !panels[idx + 1].image_rel) {
      state.selectedRowId = panels[idx + 1].id;
    } else {
      state.selectedRowId = res.panel.id;
    }
    syncProjectState(res.project);
    showToast(`截图已存入第 ${idx} 行！`);
  } catch (e) {
    showToast("截图保存失败：" + e.message, "err");
  }
}

function setSnipMode(on) {
  state.reader.snipActive = on;
  const ov = $("snipOverlay");
  const btn = $("btnToggleSnip");
  ov.classList.toggle("hidden", !on);
  btn.classList.toggle("btn-snip-active", on);
  btn.textContent = on ? "🔴 正在拉框截图（再点关闭 / Alt+S）" : "✂️ 开启拉框截图 (Alt+S)";
  if (on) {
    // 调整 overlay 高度贴合可视区
    const st = $("readerStage");
    ov.style.height = `${st.clientHeight}px`;
    ov.style.marginTop = `-${st.clientHeight}px`;
  }
}

function captureRegionFromReader(rectViewport) {
  const { left, top, width, height } = rectViewport;
  if (width < 12 || height < 12) return;

  if (state.reader.mode === "screen") {
    const vid = $("readerScreenVideo");
    if (!vid.videoWidth || !vid.videoHeight) return;
    const vRect = vid.getBoundingClientRect();
    // 计算 object-fit: contain 的真实画面区域
    const vidRatio = vid.videoWidth / vid.videoHeight;
    const boxRatio = vRect.width / vRect.height;
    let drawW, drawH, offsetX, offsetY;
    if (vidRatio > boxRatio) {
      drawW = vRect.width;
      drawH = vRect.width / vidRatio;
      offsetX = vRect.left;
      offsetY = vRect.top + (vRect.height - drawH) / 2;
    } else {
      drawH = vRect.height;
      drawW = vRect.height * vidRatio;
      offsetX = vRect.left + (vRect.width - drawW) / 2;
      offsetY = vRect.top;
    }
    const sx = Math.max(0, (left - offsetX) * (vid.videoWidth / drawW));
    const sy = Math.max(0, (top - offsetY) * (vid.videoHeight / drawH));
    const sw = Math.min(vid.videoWidth - sx, width * (vid.videoWidth / drawW));
    const sh = Math.min(vid.videoHeight - sy, height * (vid.videoHeight / drawH));
    if (sw < 10 || sh < 10) return showToast("框选区域超出了画面范围", "err");
    const c = document.createElement("canvas");
    c.width = Math.round(sw);
    c.height = Math.round(sh);
    c.getContext("2d").drawImage(vid, sx, sy, sw, sh, 0, 0, c.width, c.height);
    submitCapturedImage(c.toDataURL("image/png"));
    return;
  }

  if (state.reader.mode === "images") {
    const imgs = Array.from($("readerImagesContainer").querySelectorAll("img"));
    const hits = [];
    for (const img of imgs) {
      const r = img.getBoundingClientRect();
      const ix1 = Math.max(left, r.left);
      const iy1 = Math.max(top, r.top);
      const ix2 = Math.min(left + width, r.right);
      const iy2 = Math.min(top + height, r.bottom);
      if (ix2 > ix1 && iy2 > iy1) {
        hits.push({ img, r, ix1, iy1, ix2, iy2 });
      }
    }
    if (!hits.length) return showToast("请框选漫画画面区域", "err");
    // 按首张命中图的原始像素比例还原高清裁剪
    const scale = hits[0].img.naturalWidth / hits[0].r.width;
    const c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(width * scale));
    c.height = Math.max(1, Math.round(height * scale));
    const ctx = c.getContext("2d");
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, c.width, c.height);
    for (const h of hits) {
      const scX = h.img.naturalWidth / h.r.width;
      const scY = h.img.naturalHeight / h.r.height;
      const sx = (h.ix1 - h.r.left) * scX;
      const sy = (h.iy1 - h.r.top) * scY;
      const sw = (h.ix2 - h.ix1) * scX;
      const sh = (h.iy2 - h.iy1) * scY;
      const dx = (h.ix1 - left) * scale;
      const dy = (h.iy1 - top) * scale;
      const dw = (h.ix2 - h.ix1) * scale;
      const dh = (h.iy2 - h.iy1) * scale;
      ctx.drawImage(h.img, sx, sy, sw, sh, dx, dy, dw, dh);
    }
    submitCapturedImage(c.toDataURL("image/png"));
  }
}

function initDualReaderEvents() {
  // 加载本地漫画图
  $("readerFilesInput").addEventListener("change", (e) => {
    const files = Array.from(e.target.files || []).sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
    if (!files.length) return;
    stopScreenCapture();
    const box = $("readerImagesContainer");
    box.innerHTML = "";
    for (const f of files) {
      const img = document.createElement("img");
      img.src = URL.createObjectURL(f);
      img.style.width = `${state.reader.zoom}%`;
      box.appendChild(img);
    }
    state.reader.mode = "images";
    $("readerEmpty").classList.add("hidden");
    $("readerScreenVideo").classList.add("hidden");
    box.classList.remove("hidden");
    showToast(`已加载 ${files.length} 张漫画，按 Alt+S 开启拉框截图`);
    e.target.value = "";
  });

  // 捕获外部漫画网页/窗口
  $("btnCaptureScreen").addEventListener("click", async () => {
    try {
      const stream = await navigator.mediaDevices.getDisplayMedia({ video: { cursor: "never" }, audio: false });
      stopScreenCapture();
      state.reader.screenStream = stream;
      state.reader.mode = "screen";
      const vid = $("readerScreenVideo");
      vid.srcObject = stream;
      $("readerEmpty").classList.add("hidden");
      $("readerImagesContainer").classList.add("hidden");
      vid.classList.remove("hidden");
      $("btnStopScreen").classList.remove("hidden");
      stream.getVideoTracks()[0].addEventListener("ended", stopScreenCapture);
      showToast("已同步漫画窗口！开启「拉框截图」即可直接截取分镜");
    } catch (e) {
      if (e.name !== "NotAllowedError") showToast("窗口捕获失败：" + e.message, "err");
    }
  });

  $("btnStopScreen").addEventListener("click", stopScreenCapture);

  function stopScreenCapture() {
    if (state.reader.screenStream) {
      state.reader.screenStream.getTracks().forEach((t) => t.stop());
      state.reader.screenStream = null;
    }
    $("readerScreenVideo").srcObject = null;
    $("readerScreenVideo").classList.add("hidden");
    $("btnStopScreen").classList.add("hidden");
    if (state.reader.mode === "screen") {
      state.reader.mode = "none";
      $("readerEmpty").classList.remove("hidden");
    }
  }

  // 缩放
  const applyZoom = () => {
    $("zoomLabel").textContent = `${state.reader.zoom}%`;
    $("readerImagesContainer").querySelectorAll("img").forEach((img) => {
      img.style.width = `${state.reader.zoom}%`;
    });
  };
  $("btnZoomIn").addEventListener("click", () => { state.reader.zoom = Math.min(200, state.reader.zoom + 15); applyZoom(); });
  $("btnZoomOut").addEventListener("click", () => { state.reader.zoom = Math.max(40, state.reader.zoom - 15); applyZoom(); });

  // 拉框截图开关 & 快捷键 Alt+S
  $("btnToggleSnip").addEventListener("click", () => {
    if (state.reader.mode === "none") return showToast("请先打开本地漫画或捕获漫画网页窗口", "err");
    setSnipMode(!state.reader.snipActive);
  });
  window.addEventListener("keydown", (e) => {
    if (e.altKey && e.key.toLowerCase() === "s") {
      e.preventDefault();
      if (state.activeTab === "dual" && state.reader.mode !== "none") {
        setSnipMode(!state.reader.snipActive);
      }
    }
  });

  // 拉框绘制事件
  const ov = $("snipOverlay");
  const box = $("snipBox");
  ov.addEventListener("mousedown", (e) => {
    if (!state.reader.snipActive) return;
    state.reader.dragging = true;
    const r = ov.getBoundingClientRect();
    state.reader.startX = e.clientX - r.left;
    state.reader.startY = e.clientY - r.top;
    box.style.left = `${state.reader.startX}px`;
    box.style.top = `${state.reader.startY}px`;
    box.style.width = "0px";
    box.style.height = "0px";
    box.classList.remove("hidden");
  });
  window.addEventListener("mousemove", (e) => {
    if (!state.reader.dragging) return;
    const r = ov.getBoundingClientRect();
    const cx = Math.max(0, Math.min(r.width, e.clientX - r.left));
    const cy = Math.max(0, Math.min(r.height, e.clientY - r.top));
    const x = Math.min(state.reader.startX, cx);
    const y = Math.min(state.reader.startY, cy);
    box.style.left = `${x}px`;
    box.style.top = `${y}px`;
    box.style.width = `${Math.abs(cx - state.reader.startX)}px`;
    box.style.height = `${Math.abs(cy - state.reader.startY)}px`;
  });
  window.addEventListener("mouseup", () => {
    if (!state.reader.dragging) return;
    state.reader.dragging = false;
    const rect = box.getBoundingClientRect();
    box.classList.add("hidden");
    if (rect.width >= 12 && rect.height >= 12) {
      captureRegionFromReader(rect);
    }
  });

  // 全局 Ctrl+V 粘贴截图到当前选中行
  window.addEventListener("paste", (e) => {
    if (state.activeTab !== "dual") return;
    const items = e.clipboardData?.items || [];
    for (const item of items) {
      if (item.type.startsWith("image/")) {
        e.preventDefault();
        const blob = item.getAsFile();
        const reader = new FileReader();
        reader.onload = () => submitCapturedImage(reader.result);
        reader.readAsDataURL(blob);
        break;
      }
    }
  });

  // 右侧工具栏按钮
  $("btnAddBlankRow").addEventListener("click", () => insertBlankRow(null));
  $("btnImportScript").addEventListener("click", async () => {
    const proj = activeProject();
    if (!proj) return;
    const text = prompt("请粘贴整篇解说文案（每换行一句会自动拆成一行分镜）：");
    if (!text || !text.trim()) return;
    try {
      const res = await apiJson(`/api/projects/${proj.id}/import-script`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ script: text }),
      });
      syncProjectState(res.project);
      showToast(`已拆分为 ${res.count} 行分镜文案！`);
    } catch (e) {
      showToast(e.message, "err");
    }
  });
  $("btnDownloadText").addEventListener("click", () => {
    const proj = activeProject();
    if (proj) window.open(`/api/projects/${proj.id}/export-text`, "_blank");
  });
  $("btnDownloadImages").addEventListener("click", () => {
    const proj = activeProject();
    if (proj) window.open(`/api/projects/${proj.id}/export-images`, "_blank");
  });
  $("batchKeyframeSelect").addEventListener("change", async (e) => {
    const val = e.target.value;
    if (!val) return;
    const proj = activeProject();
    if (!proj) return;
    try {
      const res = await apiJson(`/api/projects/${proj.id}/batch-update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ keyframe: val }),
      });
      syncProjectState(res.project);
      showToast("已批量更新所有分镜关键帧！");
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      e.target.value = "";
    }
  });
}

function renderStoryboard() {
  const proj = activeProject();
  const grid = $("storyboardGrid");
  const empty = $("emptyStoryboard");
  if (!proj || proj.panels.length === 0) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
  grid.innerHTML = proj.panels
    .map((p, i) => `
      <div class="panel-card" data-id="${html(p.id)}">
        <div class="panel-thumb-wrap">
          <span class="panel-idx">#${i + 1}</span>
          ${p.image_rel ? `<img src="${mediaUrl(proj.id, p.image_rel, p.ver)}" alt="panel" />` : `<span class="hint-text" style="margin:0;">尚未截图</span>`}
          <span class="panel-dim">${Number(p.width) || 0}×${Number(p.height) || 0}</span>
        </div>
        <div class="panel-body">
          <textarea class="panel-textarea" placeholder="输入该分镜的旁白/字幕/配音文案..."
            onchange="updatePanelField(${html(JSON.stringify(p.id))}, { text: this.value })">${html(p.text)}</textarea>
          <div class="panel-meta-row">
            <span>时长(秒): <input class="panel-dur-input" type="number" step="0.1" min="0.5" value="${Number(p.duration) || 3.5}"
              onchange="updatePanelField(${html(JSON.stringify(p.id))}, { duration: parseFloat(this.value) })" /></span>
            <div>
              <button class="btn btn-sm btn-secondary" onclick="movePanel(${html(JSON.stringify(p.id))}, -1)" title="前移">◀</button>
              <button class="btn btn-sm btn-secondary" onclick="movePanel(${html(JSON.stringify(p.id))}, 1)" title="后移">▶</button>
            </div>
          </div>
          ${p.audio_rel ? `<audio class="panel-audio" controls src="${mediaUrl(proj.id, p.audio_rel, p.ver)}"></audio>` : ""}
          <div class="panel-actions">
            <button class="btn btn-sm btn-secondary" onclick="jumpToInpaint(${html(JSON.stringify(p.id))})">擦字</button>
            <button class="btn btn-sm btn-secondary" onclick="jumpToTypeset(${html(JSON.stringify(p.id))})">嵌字</button>
            <button class="btn btn-sm btn-secondary" onclick="upscaleSingle(${html(JSON.stringify(p.id))})">超分</button>
            ${p.backup_rel ? `<button class="btn btn-sm btn-secondary" onclick="revertPanel(${html(JSON.stringify(p.id))})">还原</button>` : ""}
            <button class="btn btn-sm btn-danger-ghost" onclick="deletePanel(${html(JSON.stringify(p.id))})">删</button>
          </div>
        </div>
      </div>
    `)
    .join("");
}

function populatePanelSelects() {
  const proj = activeProject();
  const opts = proj && proj.panels.length
    ? proj.panels.map((p, i) => `<option value="${html(p.id)}">分镜 #${i + 1} (${Number(p.width) || 0}×${Number(p.height) || 0})</option>`).join("")
    : `<option value="">暂无分镜</option>`;

  const prevInpaint = $("inpaintPanelSelect").value;
  $("inpaintPanelSelect").innerHTML = opts;
  if (prevInpaint && proj?.panels.some((p) => p.id === prevInpaint)) {
    $("inpaintPanelSelect").value = prevInpaint;
  }

  const prevTypeset = $("typesetPanelSelect").value;
  $("typesetPanelSelect").innerHTML = opts;
  if (prevTypeset && proj?.panels.some((p) => p.id === prevTypeset)) {
    $("typesetPanelSelect").value = prevTypeset;
  }

  $("upscaleTarget").innerHTML =
    `<option value="all">当前项目全部 ${proj ? proj.panels.length : 0} 张分镜</option>` +
    (proj ? proj.panels.map((p, i) => `<option value="${html(p.id)}">仅分镜 #${i + 1} (${Number(p.width) || 0}×${Number(p.height) || 0})</option>`).join("") : "");
}

window.updatePanelField = async (panelId, payload) => {
  const proj = activeProject();
  if (!proj) return;
  try {
    const res = await apiJson(`/api/projects/${proj.id}/panels/${panelId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    syncProjectState(res.project);
  } catch (e) {
    showToast(e.message, "err");
  }
};

window.deletePanel = async (panelId) => {
  const proj = activeProject();
  if (!proj || !confirm("确定删除该分镜吗？")) return;
  try {
    const res = await apiJson(`/api/projects/${proj.id}/panels/${panelId}`, { method: "DELETE" });
    syncProjectState(res.project);
    showToast("已删除分镜");
  } catch (e) {
    showToast(e.message, "err");
  }
};

window.movePanel = async (panelId, dir) => {
  const proj = activeProject();
  if (!proj) return;
  const ids = proj.panels.map((p) => p.id);
  const idx = ids.indexOf(panelId);
  const target = idx + dir;
  if (idx < 0 || target < 0 || target >= ids.length) return;
  [ids[idx], ids[target]] = [ids[target], ids[idx]];
  try {
    const res = await apiJson(`/api/projects/${proj.id}/reorder`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ order: ids }),
    });
    syncProjectState(res.project);
  } catch (e) {
    showToast(e.message, "err");
  }
};

window.revertPanel = async (panelId) => {
  const proj = activeProject();
  if (!proj) return;
  try {
    const res = await apiJson(`/api/projects/${proj.id}/panels/${panelId}/revert`, { method: "POST" });
    syncProjectState(res.project);
    showToast("已还原为原始图片");
  } catch (e) {
    showToast(e.message, "err");
  }
};

window.jumpToInpaint = (panelId) => {
  $("inpaintPanelSelect").value = panelId;
  switchTab("inpaint");
};

window.jumpToTypeset = (panelId) => {
  $("typesetPanelSelect").value = panelId;
  switchTab("typeset");
};

window.upscaleSingle = async (panelId) => {
  const proj = activeProject();
  if (!proj) return;
  setLoading(true, "正在使用 Real-ESRGAN GPU 超分...");
  try {
    const res = await apiJson("/api/upscale", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        project_id: proj.id,
        panel_ids: [panelId],
        model_name: $("upscaleModel").value || "realesrgan-x4plus-anime",
        scale: parseInt($("upscaleScale").value || "4", 10),
      }),
    });
    syncProjectState(res.project);
    showToast("超分完成！");
  } catch (e) {
    showToast(e.message, "err");
  } finally {
    setLoading(false);
  }
};

/* ---------- Inpaint Canvas ---------- */
function loadInpaintPanel() {
  const proj = activeProject();
  const panelId = $("inpaintPanelSelect").value;
  const panel = proj?.panels.find((p) => p.id === panelId);
  const baseC = $("inpaintBaseCanvas");
  const maskC = $("inpaintMaskCanvas");
  const ctx = baseC.getContext("2d");
  const mctx = maskC.getContext("2d");

  if (!panel) {
    baseC.width = 400; baseC.height = 240;
    maskC.width = 400; maskC.height = 240;
    ctx.fillStyle = "#12151e"; ctx.fillRect(0, 0, 400, 240);
    ctx.fillStyle = "#8b95aa"; ctx.font = "14px sans-serif";
    ctx.fillText("请先导入分镜图片", 140, 125);
    return;
  }

  state.inpaint.panelId = panel.id;
  state.inpaint.strokes = [];
  const img = new Image();
  img.onload = () => {
    baseC.width = img.naturalWidth;
    baseC.height = img.naturalHeight;
    maskC.width = img.naturalWidth;
    maskC.height = img.naturalHeight;
    state.inpaint.imgW = img.naturalWidth;
    state.inpaint.imgH = img.naturalHeight;
    ctx.clearRect(0, 0, baseC.width, baseC.height);
    ctx.drawImage(img, 0, 0);
    mctx.clearRect(0, 0, maskC.width, maskC.height);
  };
  img.src = mediaUrl(proj.id, panel.image_rel, panel.ver);
}

function redrawMask() {
  const maskC = $("inpaintMaskCanvas");
  const mctx = maskC.getContext("2d");
  mctx.clearRect(0, 0, maskC.width, maskC.height);
  mctx.lineCap = "round";
  mctx.lineJoin = "round";
  mctx.strokeStyle = "#ff2d55";
  for (const s of state.inpaint.strokes) {
    if (!s.points.length) continue;
    mctx.lineWidth = s.size;
    mctx.beginPath();
    mctx.moveTo(s.points[0].x, s.points[0].y);
    for (let i = 1; i < s.points.length; i++) {
      mctx.lineTo(s.points[i].x, s.points[i].y);
    }
    mctx.stroke();
  }
}

function getCanvasCoords(e, canvas) {
  const rect = canvas.getBoundingClientRect();
  const scaleX = canvas.width / rect.width;
  const scaleY = canvas.height / rect.height;
  return {
    x: (e.clientX - rect.left) * scaleX,
    y: (e.clientY - rect.top) * scaleY,
  };
}

function initInpaintEvents() {
  const maskC = $("inpaintMaskCanvas");
  maskC.addEventListener("mousedown", (e) => {
    if (!state.inpaint.panelId) return;
    state.inpaint.drawing = true;
    const pt = getCanvasCoords(e, maskC);
    const scaleFactor = maskC.width / Math.max(1, maskC.getBoundingClientRect().width);
    const stroke = {
      size: parseInt($("brushSize").value, 10) * scaleFactor,
      points: [pt, { x: pt.x + 0.1, y: pt.y + 0.1 }],
    };
    state.inpaint.strokes.push(stroke);
    redrawMask();
  });
  window.addEventListener("mousemove", (e) => {
    if (!state.inpaint.drawing) return;
    const pt = getCanvasCoords(e, maskC);
    state.inpaint.strokes[state.inpaint.strokes.length - 1].points.push(pt);
    redrawMask();
  });
  window.addEventListener("mouseup", () => {
    state.inpaint.drawing = false;
  });

  $("brushSize").addEventListener("input", (e) => {
    $("brushSizeVal").textContent = e.target.value;
  });
  $("inpaintPanelSelect").addEventListener("change", loadInpaintPanel);
  $("btnUndoMask").addEventListener("click", () => {
    state.inpaint.strokes.pop();
    redrawMask();
  });
  $("btnClearMask").addEventListener("click", () => {
    state.inpaint.strokes = [];
    redrawMask();
  });
  $("btnRevertInpaint").addEventListener("click", () => {
    if (state.inpaint.panelId) revertPanel(state.inpaint.panelId);
  });
  $("btnRunInpaint").addEventListener("click", async () => {
    const proj = activeProject();
    if (!proj || !state.inpaint.panelId) return showToast("请先选择分镜", "err");
    if (!state.inpaint.strokes.length) return showToast("请先在画面上涂抹要擦除的区域", "err");
    const maskDataUrl = $("inpaintMaskCanvas").toDataURL("image/png");
    const engine = $("inpaintEngine").value;
    setLoading(true, engine === "lama" ? "LaMa 深度学习模型正在无痕修补..." : "正在快速修补...");
    try {
      const res = await apiJson("/api/inpaint", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: proj.id,
          panel_id: state.inpaint.panelId,
          mask_data_url: maskDataUrl,
          engine,
        }),
      });
      syncProjectState(res.project);
      showToast("AI 擦字完成！");
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });
}

/* ---------- Typeset & TTS ---------- */
function renderTypesetAndTts() {
  const proj = activeProject();
  const panelId = $("typesetPanelSelect").value;
  const panel = proj?.panels.find((p) => p.id === panelId);
  if (panel) {
    $("typesetPreviewImg").src = mediaUrl(proj.id, panel.image_rel, panel.ver);
    $("typesetPreviewImg").classList.remove("hidden");
  } else {
    $("typesetPreviewImg").classList.add("hidden");
  }

  const list = $("ttsPanelList");
  if (!proj || !proj.panels.length) {
    list.innerHTML = `<div class="hint-text">当前项目暂无分镜，请先在「分镜总览」添加图片并填写文案。</div>`;
    return;
  }
  list.innerHTML = proj.panels
    .map((p, i) => `
      <div class="tts-item">
        <div class="tts-item-head">
          <strong>分镜 #${i + 1}（${Number(p.duration) || 3.5}秒）</strong>
          <button class="btn btn-sm btn-secondary" onclick="runSingleTts(${html(JSON.stringify(p.id))})">单条配音</button>
        </div>
        <textarea class="panel-textarea" placeholder="输入配音旁白..."
          onchange="updatePanelField(${html(JSON.stringify(p.id))}, { text: this.value })">${html(p.text)}</textarea>
        ${p.audio_rel ? `<audio class="panel-audio" controls src="${mediaUrl(proj.id, p.audio_rel, p.ver)}"></audio>` : `<span class="hint-text" style="margin:0">尚未生成配音</span>`}
      </div>
    `)
    .join("");
}

window.runSingleTts = async (panelId) => {
  const proj = activeProject();
  if (!proj) return;
  setLoading(true, "正在调用 Edge-TTS 生成配音...");
  try {
    const res = await apiJson("/api/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        project_id: proj.id,
        panel_ids: [panelId],
        voice: $("ttsVoice").value,
        rate: $("ttsRate").value,
        pitch: $("ttsPitch").value,
      }),
    });
    syncProjectState(res.project);
    showToast("配音已生成并自动对齐时长！");
  } catch (e) {
    showToast(e.message, "err");
  } finally {
    setLoading(false);
  }
};

/* ---------- Upload helper ---------- */
async function uploadFiles(files) {
  const proj = activeProject();
  if (!proj || !files.length) return;
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  setLoading(true, `正在导入 ${files.length} 张分镜图...`);
  try {
    const res = await apiJson(`/api/projects/${proj.id}/upload`, { method: "POST", body: fd });
    syncProjectState(res.project);
    showToast(`成功导入 ${res.added} 张分镜`);
  } catch (e) {
    showToast(e.message, "err");
  } finally {
    setLoading(false);
  }
}

/* ---------- Status & Settings ---------- */
async function loadStatus() {
  const st = await apiJson("/api/status");
  state.status = st;

  $("miniStatus").innerHTML = `
    LaMa: ${st.lama_ready ? "✅" : "❌"} · ESRGAN: ${st.realesrgan_ready ? "✅" : "❌"} · 字体: ${st.fonts.length}
  `;

  $("statusBadges").innerHTML = `
    <div class="status-pill"><span><span class="dot ${st.lama_ready ? "ok" : "err"}"></span>LaMa 擦字模型</span><strong>${st.lama_ready ? "已就绪" : "未找到"}</strong></div>
    <div class="status-pill"><span><span class="dot ${st.realesrgan_ready ? "ok" : "err"}"></span>Real-ESRGAN 超分</span><strong>${st.realesrgan_ready ? "已就绪" : "未找到"}</strong></div>
    <div class="status-pill"><span><span class="dot ${st.fonts_ready ? "ok" : "err"}"></span>多语言字体库</span><strong>${st.fonts.length} 款字体</strong></div>
    <div class="status-pill"><span><span class="dot ${st.jianying_dir_exists ? "ok" : "err"}"></span>剪映草稿目录</span><strong>${st.jianying_dir_exists ? "已关联" : "将自动创建"}</strong></div>
  `;

  $("upscaleModel").innerHTML = st.upscale_models
    .map((m) => `<option value="${m.id}">${m.label}</option>`)
    .join("");
  $("typesetFont").innerHTML = (st.fonts.length ? st.fonts : ["zh-hans.ttf"])
    .map((f) => `<option value="${html(f)}" ${f === "zh-hans.ttf" ? "selected" : ""}>${html(f)}</option>`)
    .join("");
  $("ttsVoice").innerHTML = st.voices
    .map((v) => `<option value="${v.id}">${v.label}</option>`)
    .join("");

  const cfg = st.settings;
  $("setDataDir").value = cfg.data_dir || "";
  $("setJyDir").value = cfg.jianying_drafts_dir || "";
  $("setEsrganExe").value = cfg.realesrgan_exe || "";
  $("setLamaPath").value = cfg.lama_model_path || "";
  $("setFontsDir").value = cfg.fonts_dir || "";
}

async function loadProjects() {
  const data = await apiJson("/api/projects");
  state.projects = data.projects || [];
  state.revisions = data.revisions || {};
  const failed = Object.keys(data.failures || {});
  if (failed.length) showToast(`${failed.length} 个项目无法读取：${failed.slice(0, 3).join("、")}`, "err");
  if (!state.activeProjectId || !state.projects.some((p) => p.id === state.activeProjectId)) {
    state.activeProjectId = state.projects[0]?.id || null;
  }
  renderAll();
}

/* ---------- Bindings ---------- */
function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("projectSelect").addEventListener("change", (e) => {
    state.activeProjectId = e.target.value;
    renderAll();
  });

  $("btnNewProject").addEventListener("click", async () => {
    const name = prompt("请输入新漫剧项目名称：", "新漫剧项目");
    if (!name) return;
    try {
      const res = await apiJson("/api/projects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      state.projects.unshift(res.project);
      state.activeProjectId = res.project.id;
      renderAll();
      showToast("已新建项目");
    } catch (e) {
      showToast(e.message, "err");
    }
  });

  $("btnDelProject").addEventListener("click", async () => {
    const proj = activeProject();
    if (!proj || !confirm(`将项目「${proj.name}」及其素材移入回收区？`)) return;
    try {
      await apiJson(`/api/projects/${proj.id}`, { method: "DELETE" });
      await loadProjects();
      showToast("已移入回收区");
    } catch (e) {
      showToast(e.message, "err");
    }
  });

  $("btnRestoreProject").addEventListener("click", async () => {
    if (!confirm("恢复最近一次删除的项目及其素材？")) return;
    try {
      const res = await apiJson("/api/projects/restore", { method: "POST" });
      await loadProjects();
      showToast(res.count ? `已恢复 ${res.count} 个项目` : "暂无可恢复的项目");
    } catch (e) {
      showToast(e.message, "err");
    }
  });

  $("quickUploadInput").addEventListener("change", (e) => { uploadFiles(e.target.files); e.target.value = ""; });
  $("emptyUploadInput").addEventListener("change", (e) => { uploadFiles(e.target.files); e.target.value = ""; });
  $("btnTopExport").addEventListener("click", () => switchTab("jianying"));

  // 切图
  $("btnRunSlice").addEventListener("click", async () => {
    const proj = activeProject();
    const file = $("sliceFile").files[0];
    if (!proj || !file) return showToast("请先选择漫画长图文件", "err");
    const fd = new FormData();
    fd.append("project_id", proj.id);
    fd.append("file", file);
    fd.append("mode", $("sliceMode").value);
    fd.append("min_height", $("sliceMinH").value);
    fd.append("max_height", $("sliceMaxH").value);
    fd.append("std_threshold", $("sliceStd").value);
    fd.append("fixed_height", $("sliceFixedH").value);
    fd.append("trim_whitespace", $("sliceTrim").checked ? "true" : "false");
    setLoading(true, "正在智能识别分镜缝隙并切图...");
    try {
      const res = await apiJson("/api/slice", { method: "POST", body: fd });
      syncProjectState(res.project);
      showToast(`切图完成，共生成 ${res.count} 张分镜！`);
      switchTab("storyboard");
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });

  // 视频抽帧
  $("btnRunVideo").addEventListener("click", async () => {
    const proj = activeProject();
    const file = $("videoFile").files[0];
    if (!proj || !file) return showToast("请先选择视频文件", "err");
    const fd = new FormData();
    fd.append("project_id", proj.id);
    fd.append("file", file);
    fd.append("sample_fps", $("videoFps").value);
    fd.append("dedup", $("videoDedup").checked ? "true" : "false");
    fd.append("similarity", $("videoSim").value);
    fd.append("max_frames", $("videoMax").value);
    setLoading(true, "正在抽帧并进行相似帧去重...");
    try {
      const res = await apiJson("/api/extract-frames", { method: "POST", body: fd });
      syncProjectState(res.project);
      showToast(`抽帧完成，提取了 ${res.summary.extracted_count} 张不重复分镜！`);
      switchTab("storyboard");
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });

  // 超分
  $("btnRunUpscale").addEventListener("click", async () => {
    const proj = activeProject();
    if (!proj || !proj.panels.length) return showToast("当前项目没有分镜图", "err");
    const target = $("upscaleTarget").value;
    const panelIds = target === "all" ? proj.panels.map((p) => p.id) : [target];
    setLoading(true, `正在使用 Real-ESRGAN 超分处理 ${panelIds.length} 张图片...`);
    try {
      const res = await apiJson("/api/upscale", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: proj.id,
          panel_ids: panelIds,
          model_name: $("upscaleModel").value,
          scale: parseInt($("upscaleScale").value, 10),
        }),
      });
      syncProjectState(res.project);
      showToast(`超分完成：成功 ${res.done} 张` + (res.errors.length ? `，失败 ${res.errors.length} 张` : ""));
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });

  // 嵌字
  $("typesetPanelSelect").addEventListener("change", renderTypesetAndTts);
  $("typesetImgWrap").addEventListener("click", (e) => {
    const rect = $("typesetPreviewImg").getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const x = Math.max(0.05, Math.min(0.95, (e.clientX - rect.left) / rect.width));
    const y = Math.max(0.05, Math.min(0.95, (e.clientY - rect.top) / rect.height));
    state.typesetPos = { x, y };
    $("typesetMarker").style.left = `${(x * 100).toFixed(1)}%`;
    $("typesetMarker").style.top = `${(y * 100).toFixed(1)}%`;
    $("typesetPosLabel").textContent = `X ${(x * 100).toFixed(0)}%, Y ${(y * 100).toFixed(0)}%`;
  });

  $("btnRunTypeset").addEventListener("click", async () => {
    const proj = activeProject();
    const panelId = $("typesetPanelSelect").value;
    const text = $("typesetText").value.trim();
    if (!proj || !panelId) return showToast("请先选择分镜", "err");
    if (!text) return showToast("请输入嵌字台词", "err");
    setLoading(true, "正在渲染漫画嵌字...");
    try {
      const res = await apiJson("/api/typeset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: proj.id,
          panel_id: panelId,
          text,
          font_name: $("typesetFont").value,
          font_size: parseInt($("typesetSize").value, 10),
          x_ratio: state.typesetPos.x,
          y_ratio: state.typesetPos.y,
          text_color: $("typesetColor").value,
          stroke_color: $("typesetStrokeColor").value,
          bg_enabled: $("typesetBg").checked,
        }),
      });
      syncProjectState(res.project);
      showToast("嵌字已应用！");
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });

  $("btnRevertTypeset").addEventListener("click", () => {
    const pid = $("typesetPanelSelect").value;
    if (pid) revertPanel(pid);
  });

  // 批量配音
  $("btnRunTtsAll").addEventListener("click", async () => {
    const proj = activeProject();
    if (!proj) return;
    const withText = proj.panels.filter((p) => (p.text || "").trim());
    if (!withText.length) return showToast("请先为至少一个分镜填写配音文案", "err");
    setLoading(true, `正在批量生成 ${withText.length} 条 Edge-TTS 配音...`);
    try {
      const res = await apiJson("/api/tts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: proj.id,
          panel_ids: withText.map((p) => p.id),
          voice: $("ttsVoice").value,
          rate: $("ttsRate").value,
          pitch: $("ttsPitch").value,
        }),
      });
      syncProjectState(res.project);
      showToast(`批量配音完成：共生成 ${res.done} 条语音！`);
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });

  // 剪映草稿导出
  $("btnRunExportJy").addEventListener("click", async () => {
    const proj = activeProject();
    if (!proj || !proj.panels.length) return showToast("当前项目没有分镜可导出", "err");
    const fd = new FormData();
    fd.append("project_id", proj.id);
    fd.append("aspect", $("jyAspect").value);
    fd.append("motion_mode", $("jyMotion").value);
    fd.append("default_duration", $("jyDefaultDur").value);
    fd.append("include_subtitles", $("jySubtitles").checked ? "true" : "false");
    fd.append("bgm_volume", $("jyBgmVol").value);
    const bgm = $("jyBgmFile").files[0];
    if (bgm) fd.append("bgm", bgm);

    setLoading(true, "正在打包生成剪映 PC 草稿...");
    try {
      const res = await apiJson("/api/export-jianying", { method: "POST", body: fd });
      const r = res.result;
      const box = $("jyResultBox");
      box.classList.remove("hidden");
      box.innerHTML = `
        <div><strong>✅ 剪映草稿生成成功！</strong></div>
        <div>草稿名称：<code>${html(r.draft_name)}</code></div>
        <div>草稿路径：<code>${html(r.draft_dir)}</code></div>
        <div>轨道统计：${r.panel_count} 张分镜 · ${r.audio_count} 条配音 · ${r.subtitle_count} 条字幕 · 总时长 <strong>${r.total_duration} 秒</strong></div>
        <div style="margin-top:10px;">
          <button class="btn btn-sm btn-secondary" onclick="openFolder(${html(JSON.stringify(r.draft_dir))})">在资源管理器中打开草稿目录</button>
        </div>
      `;
      showToast("剪映草稿已生成，直接打开剪映即可看到！");
    } catch (e) {
      showToast(e.message, "err");
    } finally {
      setLoading(false);
    }
  });

  // 设置保存
  $("btnSaveSettings").addEventListener("click", async () => {
    try {
      await apiJson("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          data_dir: $("setDataDir").value.trim(),
          jianying_drafts_dir: $("setJyDir").value.trim(),
          realesrgan_exe: $("setEsrganExe").value.trim(),
          lama_model_path: $("setLamaPath").value.trim(),
          fonts_dir: $("setFontsDir").value.trim(),
        }),
      });
      await loadStatus();
      await loadProjects();
      showToast("配置已保存并生效");
    } catch (e) {
      showToast(e.message, "err");
    }
  });
}

window.openFolder = async (path) => {
  await apiJson("/api/open-folder", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  });
};

async function init() {
  initDualReaderEvents();
  initInpaintEvents();
  bindEvents();
  switchTab("dual");
  try {
    await loadStatus();
    await loadProjects();
  } catch (e) {
    showToast("初始化失败：" + e.message, "err");
  }
}

init();
