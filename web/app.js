const $ = (id) => document.getElementById(id);
const api = async (url, body) => {
  const r = await fetch(url, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : undefined);
  const j = await r.json();
  if (!r.ok) {
    const d = j.detail;
    const msg = Array.isArray(d) ? d.map((e) => `${(e.loc || []).join(".")}: ${e.msg}`).join("; ") : (typeof d === "string" ? d : JSON.stringify(j));
    throw new Error(msg);
  }
  return j;
};
const mediaUrl = (p) => "/media?path=" + encodeURIComponent(p);

const state = { videos: [], images: [], settings: {}, defaults: {}, serverStartedAt: 0, dirty: false, running: false, poll: null };

// ---------- 参数绑定 ----------
const FIELDS = ["noise_db", "min_pause", "keep_pad", "image_duration", "image_min_gap", "image_mode", "image_repeat",
  "canvas_mode", "resolution", "asr_mode", "speech_variant", "cloud_asr_model", "playback_speed", "model_size", "cover_title", "cover_subtitle", "extra_keywords", "subtitle_position", "highlight_scale", "video_topic", "topic_count",
  "bgm_path", "voice_volume_db", "bgm_volume_db", "bgm_fade", "bgm_start",
  "subtitle_font", "font_size", "subtitle_outline", "bilingual_font_size", "bilingual_font", "subtitle_style", "jump_zoom", "subtitle_spacing"];
const CHECKS = { enable_loudnorm: "opt_loudnorm", enable_subtitles: "opt_enable_subtitles", highlight_keywords: "opt_highlight_keywords",
  smart_image_match: "opt_smart_image_match", enable_llm: "opt_enable_llm", llm_correct_subtitles: "opt_llm_correct_subtitles", llm_place_images: "opt_llm_place_images",
  remove_fillers: "opt_remove_fillers", cut_filler_clusters: "opt_cut_filler_clusters",
  enable_sensitive_check: "opt_enable_sensitive_check", enable_topic_recommend: "opt_enable_topic_recommend",
  enable_bgm: "opt_enable_bgm", bgm_ducking: "opt_bgm_ducking",
  subtitle_bold: "opt_subtitle_bold", subtitle_bilingual: "opt_subtitle_bilingual" };
state.repeat = {};   // 单张图片的展示策略覆盖：{path: "every"|"first"}
state.fonts = [];
state.presets = {};

const SETTINGS_VERSION = 10;
const PARAM_KEYS = FIELDS.concat(Object.keys(CHECKS), ["publish_platforms"]);

function updateSettingsStatus() {
  const el = $("settingsStatus");
  if (!el) return;
  if (state.dirty) {
    el.textContent = "有未保存的临时调整 · 点右侧「保存参数」可选是否存为默认";
    el.classList.add("settings-status-dirty");
  } else {
    el.textContent = "默认参数：config.defaults.json（改该文件后重启服务生效）";
    el.classList.remove("settings-status-dirty");
  }
}
let statusTimer = null;
function flashStatus(msg) {
  const el = $("settingsStatus");
  el.textContent = msg;
  el.classList.add("settings-status-dirty");
  clearTimeout(statusTimer);
  statusTimer = setTimeout(updateSettingsStatus, 2800);
}
function hasLocalChanges(s) {
  return PARAM_KEYS.some((k) => s[k] !== undefined && String(s[k]) !== String(state.defaults[k]));
}

function fillFontSelect(fonts) {
  const sel = $("subtitle_font");
  if (!sel || !fonts || !fonts.length) return;
  const cur = state.settings.subtitle_font || sel.value;
  sel.innerHTML = "";
  for (const f of fonts) {
    const o = document.createElement("option");
    o.value = f.name;
    o.textContent = `${f.label}（${f.source}）`;
    sel.appendChild(o);
  }
  if (cur && [...sel.options].some((o) => o.value === cur)) sel.value = cur;
}

// 风格预设：一键套用一组字幕 + 跳剪节奏参数，之后还能继续手改
function applyPreset(key) {
  const p = state.presets[key];
  if (!p) { flashStatus("预设未加载，请刷新页面"); return; }
  const s = { ...state.settings, ...p.settings };
  for (const k of FIELDS) if (s[k] !== undefined && $(k)) $(k).value = s[k];
  for (const k of Object.keys(CHECKS)) if (s[k] !== undefined) $(CHECKS[k]).checked = !!s[k];
  for (const k of ["subtitle_position", "highlight_scale"]) if ($(k + "_val")) $(k + "_val").textContent = $(k).value + "%";
  syncSpeedLabel();
  syncDbLabels();
  collectSettings();
  document.querySelectorAll(".preset-btn").forEach((b) => b.classList.remove("active"));
  const btn = key === "netfeel" ? $("presetNetfeel") : $("presetClassic");
  if (btn) btn.classList.add("active");
  $("presetNote").textContent = `${p.label}：${p.note}`;
  flashStatus(`已套用「${p.label}」`);
}
$("presetNetfeel").addEventListener("click", () => applyPreset("netfeel"));
$("presetClassic").addEventListener("click", () => applyPreset("classic"));

function loadSettings(st) {
  state.serverStartedAt = st.server_started_at || 0;
  state.defaults = { ...st.settings };
  // 变速是 0.1 一档的滑块：把历史默认值（如 1.25）规整到最近档位，避免"显示 1.3 实际按 1.25 跑"
  if (state.defaults.playback_speed !== undefined) {
    state.defaults.playback_speed = Math.round((Number(state.defaults.playback_speed) || 1) * 10) / 10;
  }
  let cached = {};
  const cachedStarted = Number(localStorage.getItem("autocut_settings_started") || 0);
  const cacheOk = Number(localStorage.getItem("autocut_settings_v")) === SETTINGS_VERSION
    && cachedStarted > 0 && Math.abs(cachedStarted - state.serverStartedAt) < 1;
  if (cacheOk) {
    try { cached = JSON.parse(localStorage.getItem("autocut_settings") || "{}") || {}; }
    catch (_) { cached = {}; }
  } else {
    // 服务已重启（或版本升级）：丢弃上一次运行的临时缓存，默认参数以 config.defaults.json 为准
    localStorage.removeItem("autocut_settings");
    localStorage.removeItem("autocut_settings_started");
    localStorage.setItem("autocut_settings_v", String(SETTINGS_VERSION));
  }
  state.settings = { ...state.defaults, ...cached };
  state.fonts = st.fonts || state.fonts;
  state.presets = st.style_presets || state.presets;
  state.platforms = st.platforms || state.platforms || [];
  fillFontSelect(state.fonts);
  for (const k of FIELDS) if (state.settings[k] !== undefined && $(k)) $(k).value = state.settings[k];
  // 滑块会吸附到 0.1 档位，把吸附后的真实值同步回设置，保证界面显示与实际执行一致
  if ($("playback_speed")) {
    state.settings.playback_speed = Math.round((parseFloat($("playback_speed").value) || 1) * 10) / 10;
  }
  for (const k of Object.keys(CHECKS)) if (state.settings[k] !== undefined) $(CHECKS[k]).checked = !!state.settings[k];
  for (const k of ["subtitle_position", "highlight_scale"]) if ($(k + "_val")) $(k + "_val").textContent = $(k).value + "%";
  syncSpeedLabel();
  syncDbLabels();
  renderBgmPicked();
  renderPubPlatforms();
  document.querySelectorAll(".preset-btn").forEach((b) => b.classList.remove("active"));
  if (state.settings.subtitle_style === "netfeel" && $("presetNetfeel")) $("presetNetfeel").classList.add("active");
  if (state.settings.subtitle_style !== "netfeel" && $("presetClassic")) $("presetClassic").classList.add("active");
  state.dirty = hasLocalChanges(state.settings);
  updateSettingsStatus();
}
const NUMERIC = ["noise_db", "min_pause", "keep_pad", "image_duration", "image_min_gap", "subtitle_position", "highlight_scale", "playback_speed", "topic_count",
  "voice_volume_db", "bgm_volume_db", "bgm_fade", "bgm_start",
  "font_size", "subtitle_outline", "bilingual_font_size", "jump_zoom", "subtitle_spacing"];
for (const k of ["subtitle_position", "highlight_scale"]) $(k).addEventListener("input", () => { $(k + "_val").textContent = $(k).value + "%"; collectSettings(); });
$("playback_speed").addEventListener("input", () => { syncSpeedLabel(); collectSettings(); });
for (const k of ["voice_volume_db", "bgm_volume_db"]) {
  $(k).addEventListener("input", () => { syncDbLabels(); collectSettings(); });
}
function syncDbLabels() {
  const v = parseFloat($("voice_volume_db").value) || 0;
  const m = parseFloat($("bgm_volume_db").value) || 0;
  $("voice_volume_db_val").textContent = (v > 0 ? "+" : "") + v.toFixed(1) + " dB";
  $("bgm_volume_db_val").textContent = (m > 0 ? "+" : "") + m.toFixed(1) + " dB";
}
function syncSpeedLabel() {
  const el = $("playback_speed"), lab = $("playback_speed_val");
  if (!el || !lab) return;
  const v = Math.min(3, Math.max(0.1, parseFloat(el.value) || 1));
  lab.textContent = v.toFixed(1) + "x";
}

function collectSettings() {
  const s = { ...state.settings };
  for (const k of FIELDS) if ($(k)) {
    if (!NUMERIC.includes(k)) { s[k] = $(k).value; continue; }
    let v = parseFloat($(k).value) || 0;
    if (k === "playback_speed") v = Math.round(v * 10) / 10;   // 滑块浮点累积误差收敛到 0.1
    s[k] = v;
  }
  for (const k of Object.keys(CHECKS)) s[k] = $(CHECKS[k]).checked;
  s.publish_platforms = pubSelected();
  s.image_repeat_overrides = state.repeat;
  s.enable_images = state.images.length > 0;
  s.enable_jumpcut = true;
  const cached = Object.fromEntries(PARAM_KEYS.map((k) => [k, s[k]]));
  localStorage.setItem("autocut_settings", JSON.stringify(cached));
  localStorage.setItem("autocut_settings_started", String(state.serverStartedAt));
  localStorage.setItem("autocut_settings_v", String(SETTINGS_VERSION));
  state.settings = { ...state.settings, ...cached };
  state.dirty = hasLocalChanges(s);
  updateSettingsStatus();
  return s;
}
for (const k of FIELDS) { const el = $(k); if (el) el.addEventListener("change", collectSettings); }
for (const k of Object.values(CHECKS)) $(k).addEventListener("change", collectSettings);

// 根据识别方式显示对应的模型选择
function syncAsrModelVisibility() {
  const mode = $("asr_mode").value;
  $("wrap_speech_variant").hidden = mode !== "flash";
  $("wrap_cloud_model").hidden = mode !== "cloud";
}
$("asr_mode").addEventListener("change", syncAsrModelVisibility);
$("resetSettings").addEventListener("click", async (e) => {
  e.preventDefault();
  try {
    const st = await api("/api/state");
    localStorage.removeItem("autocut_settings");
    localStorage.removeItem("autocut_settings_started");
    loadSettings(st);
    syncAsrModelVisibility();
    flashStatus("已恢复为 config.defaults.json 中的默认参数");
  } catch (err) { alert("恢复默认失败：" + err.message); }
});

// ---------- 统一保存参数（五个页签共用同一个入口） ----------
function closeSaveModal() { $("saveModal").classList.add("hidden"); }
$("saveParamsBtn").addEventListener("click", () => { $("saveModal").classList.remove("hidden"); });
$("saveCancel").addEventListener("click", closeSaveModal);
$("saveModal").addEventListener("click", (e) => { if (e.target === $("saveModal")) closeSaveModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSaveModal(); });

$("saveTempOnly").addEventListener("click", () => {
  collectSettings();
  closeSaveModal();
  flashStatus("已保留为本次使用，未改动默认参数");
});

$("saveAsDefault").addEventListener("click", async () => {
  const s = collectSettings();
  const btn = $("saveAsDefault");
  const oldText = btn.textContent;
  btn.textContent = "正在保存…";
  btn.disabled = true;
  try {
    // 只写用户可配置参数；enable_images / enable_jumpcut 等运行时值不固化进默认文件
    const payload = Object.fromEntries(PARAM_KEYS.map((k) => [k, s[k]]));
    const r = await api("/api/settings/save", { settings: payload, save_as_default: true });
    state.settings = { ...state.settings, ...r.settings };
    state.defaults = { ...r.settings };
    localStorage.setItem("autocut_settings", JSON.stringify(payload));
    localStorage.setItem("autocut_settings_started", String(state.serverStartedAt));
    localStorage.setItem("autocut_settings_v", String(SETTINGS_VERSION));
    state.dirty = false;
    updateSettingsStatus();
    closeSaveModal();
    flashStatus("已写入 config.defaults.json，重启服务后生效");
  } catch (err) {
    alert("保存失败：" + err.message);
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
  }
});

// ---------- 设置页签 ----------
function activateSettingsTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".settings-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `panel-${tabName}`);
  });
  localStorage.setItem("autocut_settings_tab", tabName);
}
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => activateSettingsTab(btn.dataset.tab));
});
const savedTab = location.hash.slice(1) || localStorage.getItem("autocut_settings_tab");
if (savedTab && document.getElementById(`panel-${savedTab}`)) {
  activateSettingsTab(savedTab);
} else {
  activateSettingsTab("subtitle");
}

// ---------- 发布辅助 ----------
let sensitiveFilePath = "";
function renderPublishResult(r) {
  const hits = r.sensitive_hits || [];
  $("sensitiveResult").replaceChildren();
  if (!hits.length) {
    $("sensitiveResult").textContent = "未发现本地词库命中。本地检测不替代平台最终审核。";
  } else {
    const intro = document.createElement("div");
    intro.textContent = `共 ${hits.length} 处，已在字幕/封面中打 *：`;
    $("sensitiveResult").appendChild(intro);
    hits.forEach((hit) => {
      const row = document.createElement("div");
      row.className = "publish-row";
      row.textContent = `第 ${hit.cue_index} 条：${hit.word}（${hit.reason}）`;
      $("sensitiveResult").appendChild(row);
    });
  }
}
$("openSensitiveFile").addEventListener("click", async () => {
  if (!sensitiveFilePath) return;
  try { await api("/api/open", { path: sensitiveFilePath }); }
  catch (err) { alert("打开词库失败：" + err.message); }
});
let skillFilePath = "";
$("openSkillFile").addEventListener("click", async () => {
  if (!skillFilePath) return;
  try { await api("/api/open", { path: skillFilePath }); }
  catch (err) { alert("打开技能文件失败：" + err.message); }
});

// ---------- 各平台发布文案（剪辑前勾选，剪完自动生成） ----------
const pub = { dir: "", items: {}, platforms: [], assets: {} };

function pubSelected() {
  const box = $("pubPlatforms");
  const boxes = box ? [...box.querySelectorAll("input[type=checkbox]")] : [];
  if (!boxes.length) return state.settings.publish_platforms || ["dy"];
  return boxes.filter((x) => x.checked).map((x) => x.dataset.code);
}

function renderPubPlatforms() {
  const box = $("pubPlatforms");
  if (!box) return;
  box.replaceChildren();
  const selected = state.settings.publish_platforms || ["dy"];
  (state.platforms || []).forEach((p) => {
    const row = document.createElement("label");
    row.className = "pub-platform-row";
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = selected.includes(p.code); cb.dataset.code = p.code;
    cb.addEventListener("change", collectSettings);
    const name = document.createElement("span");
    name.textContent = p.name; name.title = p.note;
    const ratio = document.createElement("span");
    ratio.className = "muted small pub-ratio";
    const cv = p.covers || {};
    ratio.textContent = [cv.vertical && cv.vertical.label, cv.horizontal && cv.horizontal.label]
      .filter(Boolean).join(" + ").replace(/竖屏 /g, "竖").replace(/横屏 /g, "横");
    row.append(cb, name, ratio);
    box.appendChild(row);
  });
}

function setPubDir(dir) {
  pub.dir = dir || "";
  $("pubDirText").textContent = pub.dir
    ? ("成片文件夹：" + pub.dir)
    : "完成一次剪辑后自动带入成片并按勾选平台生成文案；也可手动选输出文件夹。";
}

function pubCard(p) {
  const item = pub.items[p.code] || {};
  const card = document.createElement("div");
  card.className = "pub-card";
  card.dataset.code = p.code;
  const head = document.createElement("div");
  head.className = "pub-card-head";
  head.innerHTML = `<b>${p.name}</b><span class="muted small">${p.note}</span>`;
  const copyBtn = document.createElement("button");
  copyBtn.type = "button"; copyBtn.className = "ghost small"; copyBtn.textContent = "复制整段";
  copyBtn.addEventListener("click", async () => {
    const get = (f) => (card.querySelector(`[data-field=${f}]`) || {}).value || "";
    const tags = get("tags").split(/[\s,，]+/).filter(Boolean).map((t) => "#" + t.replace(/^#+/, "")).join(" ");
    const text = [get("title"), get("description"), tags].filter(Boolean).join("\n");
    try {
      await navigator.clipboard.writeText(text);
      copyBtn.textContent = "已复制";
      setTimeout(() => { copyBtn.textContent = "复制整段"; }, 1200);
    } catch (err) { alert("复制失败：" + err.message); }
  });
  head.appendChild(copyBtn);
  card.appendChild(head);

  const coverPair = (pub.assets.covers || {})[p.code] || {};
  if (coverPair.vertical || coverPair.horizontal) {
    const grid = document.createElement("div");
    grid.className = "pub-covers";
    for (const orient of ["vertical", "horizontal"]) {
      const coverPath = coverPair[orient];
      if (!coverPath) continue;
      const spec = (p.covers || {})[orient] || {};
      const fig = document.createElement("a");
      const coverUrl = mediaUrl(coverPath) + "&t=" + Date.now();   // 重新生成后文件名不变，防浏览器缓存旧图
      fig.className = "pub-cover"; fig.href = coverUrl; fig.target = "_blank";
      fig.title = "点击查看大图";
      const img = document.createElement("img");
      img.src = coverUrl; img.alt = p.name + (spec.label || "");
      const cap = document.createElement("span");
      cap.className = "muted small";
      cap.textContent = spec.label || (orient === "vertical" ? "竖屏" : "横屏");
      fig.append(img, cap);
      grid.appendChild(fig);
    }
    card.appendChild(grid);
  }

  const titleLabel = document.createElement("label");
  const counter = document.createElement("span");
  counter.className = "muted small pub-count";
  const title = document.createElement("input");
  title.value = item.title || ""; title.maxLength = p.title_max; title.dataset.field = "title";
  const syncCount = () => { counter.textContent = `${title.value.length}/${p.title_max}`; };
  title.addEventListener("input", syncCount);
  titleLabel.append("标题 ", counter, title);
  card.appendChild(titleLabel);
  syncCount();

  if (p.short_title) {
    const sl = document.createElement("label");
    sl.textContent = "短标题（6~16字）";
    const si = document.createElement("input");
    si.value = item.shortTitle || ""; si.maxLength = 16; si.dataset.field = "shortTitle";
    sl.appendChild(si);
    card.appendChild(sl);
  }
  const dl = document.createElement("label");
  dl.textContent = "简介";
  const ta = document.createElement("textarea");
  ta.rows = 3; ta.value = item.description || ""; ta.dataset.field = "description";
  dl.appendChild(ta);
  card.appendChild(dl);

  const tl = document.createElement("label");
  tl.textContent = "话题（空格分隔，带#）";
  const ti = document.createElement("input");
  ti.value = (item.tags || []).map((t) => "#" + String(t).replace(/^#+/, "")).join(" "); ti.dataset.field = "tags";
  tl.appendChild(ti);
  card.appendChild(tl);
  return card;
}

function renderPubCopy(payload) {
  pub.items = payload.items || {};
  pub.platforms = payload.platforms || state.platforms || [];
  pub.assets = payload.assets || {};
  const box = $("pubCards");
  box.replaceChildren();
  const info = document.createElement("div");
  info.className = "muted small";
  info.style.margin = "8px 0";
  const hits = payload.sensitive_hits || [];
  const srcText = payload.source === "llm" ? "文案由大模型按平台调性生成"
    : payload.source === "manual" ? "已保存的手改文案"
    : "未配置大模型，文案取自封面标题与字幕";
  info.textContent = srcText + (hits.length
    ? `；违禁词命中 ${hits.length} 处已打*：` + hits.map((h) => h.word).join("、")
    : "；违禁词零命中");
  box.appendChild(info);
  pub.platforms.forEach((p) => { if (pub.items[p.code]) box.appendChild(pubCard(p)); });
  $("pubSaveRow").classList.remove("hidden");
}

function collectPubItems() {
  const items = {};
  document.querySelectorAll(".pub-card").forEach((card) => {
    const item = {};
    card.querySelectorAll("[data-field]").forEach((el) => {
      item[el.dataset.field] = el.dataset.field === "tags"
        ? el.value.split(/[\s,，]+/).map((t) => t.replace(/^#+/, "")).filter(Boolean)
        : el.value.trim();
    });
    if (item.title) items[card.dataset.code] = item;
  });
  return items;
}

$("pubPickDir").addEventListener("click", async () => {
  try {
    const r = await api("/api/pick", { kind: "folder" });
    if (!r.paths || !r.paths[0]) return;
    setPubDir(r.paths[0]);
    const saved = await api("/api/copygen/load", { dir: pub.dir });
    if (saved.found) renderPubCopy(saved.payload);
    else { $("pubCards").replaceChildren(); $("pubSaveRow").classList.add("hidden"); }
  } catch (err) { alert("选择失败：" + err.message); }
});

$("pubGenerate").addEventListener("click", async () => {
  if (!pub.dir) return alert("先完成一次剪辑，或点「选成片文件夹」");
  const codes = pubSelected();
  if (!codes.length) return alert("先勾选至少一个平台");
  const btn = $("pubGenerate"); btn.disabled = true; btn.textContent = "生成中…";
  try {
    // 把输入框里的当前封面标题/副标题传给后端：封面按它重渲染，各平台标题与封面一致
    const r = await api("/api/copygen/generate", {
      dir: pub.dir, codes,
      title: $("cover_title").value.trim(), subtitle: $("cover_subtitle").value.trim(),
    });
    renderPubCopy(r);
    let filled = false;
    if (r.cover_title && !$("cover_title").value.trim()) { $("cover_title").value = r.cover_title; filled = true; }
    if (r.cover_subtitle && !$("cover_subtitle").value.trim()) { $("cover_subtitle").value = r.cover_subtitle; filled = true; }
    if (filled) collectSettings();
  } catch (err) { alert("文案生成失败：" + err.message); }
  finally { btn.disabled = false; btn.textContent = "✨ 生成 / 重新生成"; }
});

$("pubSave").addEventListener("click", async () => {
  const items = collectPubItems();
  if (!Object.keys(items).length) return alert("没有可保存的文案");
  try {
    const r = await api("/api/copygen/save", { dir: pub.dir, items });
    $("pubSaveStatus").textContent = "已保存到 发布文案.json · " + r.time;
  } catch (err) { alert("保存失败：" + err.message); }
});

// ---------- 背景音乐 ----------
let musicDir = "";
let previewBusy = false;

function setPreviewStatus(msg) { $("previewStatus").textContent = msg || ""; }

function renderBgmPicked() {
  const p = state.settings.bgm_path || "";
  const el = $("bgmPicked");
  if (!p) {
    el.textContent = "未选择音乐（选了会自动勾上「启用背景音乐」）";
    el.classList.remove("has");
    el.removeAttribute("title");
    return;
  }
  el.textContent = "🎵 " + p.split(/[\\/]/).pop();
  el.classList.add("has");
  el.title = p;
}

function chooseMusic(path) {
  state.settings.bgm_path = path;
  $("opt_enable_bgm").checked = true;
  collectSettings();
  renderBgmPicked();
  flashStatus("已选用配乐：" + path.split(/[\\/]/).pop() + "，可先试听再剪");
}

function musicRow(title, sub, actionText, onAction) {
  const row = document.createElement("div");
  row.className = "music-row";
  const info = document.createElement("div");
  info.className = "music-info";
  const t = document.createElement("div");
  t.className = "music-title";
  t.textContent = title;
  const s = document.createElement("div");
  s.className = "muted small";
  s.textContent = sub;
  info.append(t, s);
  const btns = document.createElement("div");
  btns.className = "music-btns";
  const b = document.createElement("button");
  b.type = "button";
  b.className = "ghost small";
  b.textContent = actionText;
  b.onclick = onAction;
  btns.appendChild(b);
  row.append(info, btns);
  return row;
}

async function loadMusicLibrary() {
  try {
    const r = await api("/api/music/library");
    musicDir = r.dir || "";
    $("musicDirText").textContent = musicDir;
    const box = $("musicList");
    box.replaceChildren();
    if (!r.items.length) {
      const d = document.createElement("div");
      d.className = "muted small";
      d.textContent = "音乐文件夹是空的：可以「从电脑选音乐」，或者联网找一首。";
      box.appendChild(d);
      return;
    }
    r.items.forEach((it) => {
      box.appendChild(musicRow(it.name, `${it.folder || "音乐库"} · ${it.size_mb}MB · ${it.mtime}`, "选用", () => chooseMusic(it.path)));
    });
  } catch (err) {
    $("musicList").textContent = "读取音乐库失败：" + err.message;
  }
}

function renderOnline(list) {
  const box = $("musicOnline");
  box.replaceChildren();
  if (!list.length) {
    const d = document.createElement("div");
    d.className = "muted small";
    d.textContent = "没搜到合适的曲子，换个检索词再试。";
    box.appendChild(d);
    return;
  }
  list.forEach((tr) => {
    box.appendChild(musicRow(
      tr.title,
      `${tr.creator} · ${tr.duration_text} · ${tr.license_note}${tr.duration >= 60 ? "" : " · 偏短会循环"}`,
      "下载并使用",
      async (e) => {
        const btn = e.currentTarget;
        btn.textContent = "下载中…";
        btn.disabled = true;
        try {
          const r = await api("/api/music/download", { url: tr.url, title: tr.title, creator: tr.creator });
          chooseMusic(r.path);
          btn.textContent = "已下载";
          loadMusicLibrary();
        } catch (err) {
          btn.textContent = "下载并使用";
          btn.disabled = false;
          alert("下载失败：" + err.message);
        }
      },
    ));
  });
}

$("bgmPickFile").addEventListener("click", () => pick("music"));
$("bgmPlayRaw").addEventListener("click", () => {
  const p = state.settings.bgm_path;
  if (!p) return alert("先选一首音乐");
  const a = $("previewAudio");
  a.src = mediaUrl(p) + "&t=" + Date.now();
  a.classList.remove("hidden");
  a.play().catch(() => {});
  setPreviewStatus("正在播放原曲（没有混音，只用来确认音乐本身）");
});
$("bgmClear").addEventListener("click", () => {
  state.settings.bgm_path = "";
  $("opt_enable_bgm").checked = false;
  collectSettings();
  renderBgmPicked();
});
$("fileMusic").addEventListener("change", (e) => { if (e.target.files[0]) upload([e.target.files[0]], "music"); e.target.value = ""; });
$("openMusicFolder").addEventListener("click", (e) => {
  e.preventDefault();
  if (!musicDir) return;
  api("/api/open", { path: musicDir }).catch((err) => alert("打开失败：" + err.message));
});

$("musicSearchBtn").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const q = ($("musicQuery").value || "").trim();
  if (!q) return alert("先填一个检索词，例如 calm piano minimal");
  btn.disabled = true;
  btn.textContent = "搜索中…";
  try {
    const r = await api("/api/music/search", { query: q, need_seconds: 60 });
    renderOnline(r.items || []);
  } catch (err) {
    renderOnline([]);
    $("musicOnline").textContent = "搜索失败：" + err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = "用检索词搜索";
  }
});

$("musicAutoBtn").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "正在找…";
  const topic = $("video_topic").value || $("cover_title").value || "";
  try {
    const r = await api("/api/music/auto", { topic, text: $("cover_title").value || "", need_seconds: 60 });
    chooseMusic(r.path);
    $("musicQuery").value = (r.queries || [])[0] || "";
    setPreviewStatus(r.fallback
      ? `联网曲库连不上，先用音乐库里的「${r.track.title}」`
      : `已下载：${r.track.title}（${r.track.creator}）`);
    loadMusicLibrary();
  } catch (err) {
    alert("自动选曲失败：" + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "按内容自动选一首";
  }
});

$("previewMixBtn").addEventListener("click", async () => {
  if (previewBusy) return;
  if (!state.videos[0]) return alert("请先选择口播视频");
  if (!state.settings.bgm_path) return alert("请先选择或下载一首配乐");
  const s = collectSettings();
  previewBusy = true;
  const btn = $("previewMixBtn");
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = "生成试听中…";
  setPreviewStatus("正在用成片同一条混音链路渲染…");
  try {
    const r = await api("/api/preview/mix", {
      video: state.videos[0], music: s.bgm_path,
      voice_db: s.voice_volume_db, music_db: s.bgm_volume_db,
      ducking: s.bgm_ducking, loudnorm: s.enable_loudnorm,
      fade: s.bgm_fade, music_start: s.bgm_start, duration: 20,
    });
    const a = $("previewAudio");
    a.src = mediaUrl(r.path) + "&t=" + Date.now();
    a.classList.remove("hidden");
    a.play().catch(() => {});
    setPreviewStatus(`试听 ${r.duration}s，取自原片 ${Math.round(r.start)}s 起`);
  } catch (err) {
    setPreviewStatus("试听失败：" + err.message);
  } finally {
    previewBusy = false;
    btn.disabled = false;
    btn.textContent = old;
  }
});

// ---------- 素材选择 ----------
async function pick(kind) {
  try {
    const r = await api("/api/pick", { kind });
    if (!r.paths || !r.paths.length) return;
    if (kind === "video") addVideos(r.paths);
    if (kind === "images") addImages(r.paths);
    if (kind === "music") chooseMusic(r.paths[0]);
  } catch (err) { alert("选择失败：" + err.message); }
}
$("pickVideo").addEventListener("click", (e) => { e.preventDefault(); pick("video"); });
$("pickImages").addEventListener("click", (e) => { e.preventDefault(); pick("images"); });
$("fileVideo").addEventListener("change", (e) => { if (e.target.files.length) upload([...e.target.files], "video"); e.target.value = ""; });
$("fileImages").addEventListener("change", (e) => { upload([...e.target.files], "image"); e.target.value = ""; });
$("clearImages").addEventListener("click", (e) => { e.preventDefault(); state.images = []; renderImages(); });

async function upload(files, kind) {
  const fd = new FormData();
  fd.append("kind", kind);
  files.forEach((f) => fd.append("files", f));
  const r = await fetch("/api/upload", { method: "POST", body: fd });
  const j = await r.json();
  if (!r.ok) return alert("上传失败：" + (j.detail || r.status));
  if (kind === "music") return chooseMusic(j.paths[0]);
  if (kind === "video") addVideos(j.paths); else addImages(j.paths);
}

// 口播视频：可多段，按列表顺序拼接
function addVideos(paths) {
  paths.forEach((p) => { if (!state.videos.includes(p)) state.videos.push(p); });
  renderVideos();
}
function renderVideos() {
  const box = $("videoList");
  box.innerHTML = "";
  state.videos.forEach((p, i) => {
    const d = document.createElement("div");
    d.className = "vitem";
    d.innerHTML = `<span class="vno">${i + 1}</span>
      <span class="vname" title="${p}">${p.split(/[\\/]/).pop()}</span>
      <span class="vmeta" data-meta="${i}"></span>
      <span class="vbtn" data-up="${i}" title="上移">▲</span>
      <span class="vbtn" data-down="${i}" title="下移">▼</span>
      <span class="vbtn" data-del="${i}" title="移除">✕</span>`;
    box.appendChild(d);
  });
  box.querySelectorAll("[data-del]").forEach((el) => {
    el.onclick = () => { state.videos.splice(+el.dataset.del, 1); renderVideos(); };
  });
  box.querySelectorAll("[data-up]").forEach((el) => {
    el.onclick = () => {
      const i = +el.dataset.up;
      if (i > 0) { [state.videos[i - 1], state.videos[i]] = [state.videos[i], state.videos[i - 1]]; renderVideos(); }
    };
  });
  box.querySelectorAll("[data-down]").forEach((el) => {
    el.onclick = () => {
      const i = +el.dataset.down;
      if (i < state.videos.length - 1) {
        [state.videos[i + 1], state.videos[i]] = [state.videos[i], state.videos[i + 1]]; renderVideos();
      }
    };
  });
  $("dropVideo").querySelector(".drop-text").classList.toggle("hidden", state.videos.length > 0);
  probeVideos();
}
let videoProbeSeq = 0;
function probeVideos() {
  const tip = $("videoProbe");
  if (!state.videos.length) { tip.classList.add("hidden"); tip.textContent = ""; return; }
  const seq = ++videoProbeSeq;
  Promise.all(state.videos.map((p) => api("/api/probe", { path: p }).catch(() => null))).then((list) => {
    if (seq !== videoProbeSeq) return;          // 连续上传时只让最后一次结果生效
    const metas = list.map((x) => (x
      ? `${x.duration.toFixed(1)}s · ${x.width}×${x.height}${x.has_audio ? "" : " · ⚠ 无音轨"}`
      : "读取失败"));
    document.querySelectorAll("[data-meta]").forEach((n, i) => { n.textContent = metas[i] || ""; });
    const total = list.filter(Boolean).reduce((a, b) => a + b.duration, 0);
    tip.classList.remove("hidden");
    tip.textContent = `共 ${state.videos.length} 段，合计 ${total.toFixed(1)}s，按上表顺序拼接`;
  });
}
function addImages(paths) {
  state.images = [...state.images, ...paths.filter((p) => !state.images.includes(p))];
  renderImages();
}
function renderImages() {
  const box = $("thumbs");
  box.innerHTML = "";
  state.images.forEach((p, i) => {
    const d = document.createElement("div");
    d.className = "thumb";
    const mode = state.repeat[p] || "";
    const label = mode === "every" ? "每次" : mode === "first" ? "首次" : "🔁";
    d.innerHTML = `<img src="${mediaUrl(p)}" title="${p.split(/[\\/]/).pop()}"><i data-i="${i}">×</i><b data-i="${i}" title="切换展示策略：默认 / 每次提到 / 仅首次">${label}</b>`;
    d.querySelector("i").onclick = () => { state.images.splice(i, 1); delete state.repeat[p]; renderImages(); };
    d.querySelector("b").onclick = () => {
      const cur = state.repeat[p] || "";
      state.repeat[p] = cur === "" ? "every" : cur === "every" ? "first" : "";
      if (state.repeat[p] === "") delete state.repeat[p];
      renderImages();
    };
    box.appendChild(d);
  });
  $("imgCount").textContent = `${state.images.length} 张`;
}
function bindDrop(el, handler) {
  el.addEventListener("dragover", (e) => { e.preventDefault(); el.classList.add("over"); });
  el.addEventListener("dragleave", () => el.classList.remove("over"));
  el.addEventListener("drop", (e) => {
    e.preventDefault(); el.classList.remove("over");
    const files = [...e.dataTransfer.files];
    const vids = files.filter((f) => f.type.startsWith("video/"));
    const imgs = files.filter((f) => f.type.startsWith("image/"));
    if (vids.length) upload(vids, "video");
    if (imgs.length) upload(imgs, "image");
    handler && handler(files);
  });
}
bindDrop($("dropVideo")); bindDrop($("dropImages"));

// ---------- 任务 ----------
$("startBtn").addEventListener("click", async () => {
  if (!state.videos.length) return alert("请先选择口播视频");
  const s = collectSettings();
  $("startBtn").disabled = true; $("cancelBtn").classList.remove("hidden"); $("errorBox").classList.add("hidden");
  $("progressWrap").classList.remove("hidden"); $("log").classList.remove("hidden"); $("resultCard").classList.add("hidden");
  try {
    await api("/api/job/start", { video: state.videos[0], videos: state.videos, images: state.images, settings: s });
    poll();
  } catch (err) { showError(err.message); finishUi(); }
});
$("cancelBtn").addEventListener("click", () => api("/api/job/cancel", {}));
function showError(m) { $("errorBox").textContent = "出错：" + m; $("errorBox").classList.remove("hidden"); }
function finishUi() { $("startBtn").disabled = false; $("cancelBtn").classList.add("hidden"); }

async function poll() {
  if (state.poll) return;
  state.poll = setInterval(async () => {
    const j = (await api("/api/state")).job;
    $("stage").textContent = j.stage || ""; $("pct").textContent = Math.round(j.progress * 100) + "%";
    $("bar").style.width = (j.progress * 100) + "%";
    $("log").textContent = j.logs.join("\n"); $("log").scrollTop = $("log").scrollHeight;
    if (j.status === "done") { renderResult(j); clearInterval(state.poll); state.poll = null; finishUi(); }
    if (j.status === "error" || j.status === "cancelled") {
      if (j.error) showError(j.error); clearInterval(state.poll); state.poll = null; finishUi();
    }
  }, 700);
}
function renderResult(j) {
  const r = j.result; if (!r) return;
  const s = r.summary;
  $("stats").innerHTML = `
    <div class="stat">原片<b>${s.before}s</b></div><div class="stat">成片<b>${s.after}s</b></div>
    <div class="stat">跳剪<b>${s.cuts} 处</b></div><div class="stat">配图<b>${s.images} 张</b></div>
    <div class="stat">字幕<b>${s.cues} 条</b></div><div class="stat">耗时<b>${s.elapsed}s</b></div>`
    + (r.bgm ? `<div class="stat">配乐<b>${r.bgm.name}</b></div><div class="stat">音乐音量<b>${r.bgm.music_volume_db} dB</b></div>` : "");
  $("outVideo").src = mediaUrl(r.video);
  // 剪辑前没填封面标题/副标题：把本次实际用在封面上的文案回填到输入框；已填的不覆盖
  let filled = false;
  if (r.cover_title && !$("cover_title").value.trim()) { $("cover_title").value = r.cover_title; filled = true; }
  if (r.cover_subtitle && !$("cover_subtitle").value.trim()) { $("cover_subtitle").value = r.cover_subtitle; filled = true; }
  if (filled) collectSettings();
  renderPublishResult(r);
  setPubDir(r.dir);
  if (r.platform_copy) renderPubCopy(r.platform_copy);
  $("openFolder").onclick = (e) => { e.preventDefault(); api("/api/open", { path: r.dir }); };
  $("outFiles").textContent = r.video.split(/[\\/]/).pop();
  $("resultCard").classList.remove("hidden");
  $("resultCard").scrollIntoView({ behavior: "smooth" });
}

// ---------- 大模型配置 ----------
async function loadLlm() {
  try {
    const r = await api("/api/llm");
    $("llmStatus").textContent = r.configured
      ? `方舟 Key 已配置：${r.key_masked}（模型 ${r.model}）`
      : "方舟 Key 未配置：不填也能用本地逻辑剪辑";
    $("llm_model").value = r.model || "";
    $("speechStatus").textContent = r.speech_configured
      ? `语音 Key 已配置：${r.speech_key_masked}`
      : "语音 Key 未配置";
  } catch (err) { $("llmStatus").textContent = "读取配置失败：" + err.message; }
}
$("llmSave").addEventListener("click", async (e) => {
  e.preventDefault();
  const oldText = $("llmStatus").textContent;
  $("llmStatus").textContent = "正在保存模型 ID…";
  try {
    await api("/api/llm", { llm_model: $("llm_model").value || null });
    await loadLlm();
    $("llmStatus").textContent += "｜模型 ID 已保存，Key 仍在 .env 中管理";
  } catch (err) {
    $("llmStatus").textContent = oldText;
    alert("保存失败：" + err.message);
  }
});
$("llmTest").addEventListener("click", async (e) => {
  e.preventDefault();
  $("llmStatus").textContent = "正在测试连接…";
  try {
    const r = await api("/api/llm/test", {});
    $("llmStatus").textContent = `连接成功：${r.reply}（${r.elapsed}s，模型 ${r.model}）`;
  } catch (err) { $("llmStatus").textContent = "连接失败：" + err.message; }
});

// ---------- 启动 ----------
(async () => {
  const st = await api("/api/state");
  sensitiveFilePath = st.sensitive_file || "";
  $("sensitiveFileText").textContent = sensitiveFilePath.split(/[\\/]/).pop();
  skillFilePath = st.copy_skill_file || "";
  $("skillFileText").textContent = skillFilePath.split(/[\\/]/).pop();
  loadSettings(st);
  syncAsrModelVisibility();
  loadLlm();
  loadMusicLibrary();
  renderBgmPicked();
  $("encoderBadge").textContent = "编码器：" + ({ h264_amf: "AMD 核显硬件加速", h264_nvenc: "NVIDIA 硬件加速", libx264: "CPU" }[st.encoder] || st.encoder);
  if (st.job && st.job.status === "running") { $("startBtn").disabled = true; $("cancelBtn").classList.remove("hidden"); $("progressWrap").classList.remove("hidden"); $("log").classList.remove("hidden"); poll(); }
  if (st.job && st.job.status === "done" && st.job.result) { renderResult(st.job); }
})();



