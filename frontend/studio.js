
"use strict";

/* ═══════════════════════════════════════════════════════════════════════════
 * UpDream Studio v2 — Demo-Faithful Mobile Shell + Real Video Agent Runtime
 * - 1:1 390px mobile viewport & homepage entry (#homepage -> <dialog id="studio">)
 * - 1:1 Demo tactile metaphors (.plan-book, .film-object, .shelf-print,
 *   .folder-object, .script-paper, .element-stack, .review-summary, .receipt)
 * - Scheme A Confirmation Gate (PLAN -> SMOKE collapsible .format-controls,
 *   patches budget/audio/shot_states via /api/runs/:id/patch BEFORE confirm)
 * - Dual Mode: Live Backend (127.0.0.1:3456) + Interactive Offline Showcase
 * ═══════════════════════════════════════════════════════════════════════════ */

const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];

const esc = (x) =>
  String(x ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );

const uid = () =>
  typeof crypto !== "undefined" && crypto.randomUUID
    ? crypto.randomUUID()
    : `id-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

const fmtClock = (sec) => {
  const s = Math.max(0, Math.floor(sec || 0));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
};

const markdown = window.markdownit?.({html: false, breaks: true, linkify: true});
if (markdown) {
  markdown.renderer.rules.link_open = (tokens, idx, options, env, renderer) => {
    tokens[idx].attrSet("target", "_blank");
    tokens[idx].attrSet("rel", "noopener noreferrer");
    return renderer.renderToken(tokens, idx, options);
  };
  const image = markdown.renderer.rules.image;
  markdown.renderer.rules.image = (tokens, idx, ...args) => {
    const token = tokens[idx];
    if (!assetPreviewUrl(token.attrGet("src"))) return esc(token.content || "图片");
    token.attrSet("loading", "lazy");
    return image(tokens, idx, ...args);
  };
}

const renderMd = (raw) => markdown ? markdown.render(raw || "") : esc(raw || "");

function assetPreviewUrl(value) {
  if (!value) return "";
  try {
    const url = new URL(value, location.href);
    const prefix = new URL("./api/conversations/", location.href).pathname;
    return !url.username && !url.password && url.origin === location.origin && url.pathname.startsWith(prefix) &&
      /^[^/]+\/assets\/[^/]+$/.test(url.pathname.slice(prefix.length)) ? url.href : "";
  } catch {
    return "";
  }
}

function fileEndpoint(value) {
  if (!value) return null;
  try {
    const url = new URL(value, location.href);
    const api = new URL("./api/", location.href).pathname;
    if (url.username || url.password || url.origin !== location.origin || !url.pathname.startsWith(api)) return null;
    const route = url.pathname.slice(api.length);
    if (!/^(conversations\/[^/]+\/(?:assets\/[^/]+|workspace-media)|studio\/library)$/.test(route)) return null;
    return url;
  } catch {
    return null;
  }
}

function downloadLink(value, name = "文件", className = "chip") {
  const url = fileEndpoint(value);
  if (!url) return "";
  url.searchParams.set("download", "true");
  return `<a class="${className} file-download" href="${esc(url.href)}" data-a="downloadFile" target="_blank" rel="noopener noreferrer"
    aria-label="${esc("下载 " + name)}" title="下载">${I("dl")}下载</a>`;
}

/* ─── Demo SVG Icon Set (1:1 paths) ──────────────────────────────────────── */
const ICONS = {
  gallery: "M6.5 3.5h11a3 3 0 0 1 3 3v11a3 3 0 0 1-3 3h-11a3 3 0 0 1-3-3v-11a3 3 0 0 1 3-3z M4 16.5l4.3-4.3a1.3 1.3 0 0 1 1.8 0l2.6 2.6 2.6-2.6a1.3 1.3 0 0 1 1.8 0l3.2 3.2 M14 8a1 1 0 1 0 2 0 1 1 0 1 0-2 0z",
  chain: "M10 13.8a3.4 3.4 0 0 0 4.8 0l4.3-4.3a3.4 3.4 0 0 0-4.8-4.8L12 7 M14 10.2a3.4 3.4 0 0 0-4.8 0l-4.3 4.3a3.4 3.4 0 0 0 4.8 4.8L12 17",
  audioMix: "M3 10v5m3-8v10m3-12v13m5-3V5l7-2v10m-7 2a2 2 0 1 1-4 0 2 2 0 0 1 4 0m7-2a2 2 0 1 1-4 0 2 2 0 0 1 4 0",
  trash: "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
  menu: "M3 6h18M3 12h12M3 18h16",
  plus: "M12 4v16M4 12h16",
  down: "m6 9 6 6 6-6",
  right: "m9 5 7 7-7 7",
  close: "m6 6 12 12M18 6 6 18",
  spark: "m12 2 2.8 7.2L22 12l-7.2 2.8L12 22l-2.8-7.2L2 12l7.2-2.8z",
  film: "M3 5h18v15H3z M3 10h18M6 5l4 5M13 5l4 5",
  pin: "m8 3 9 2-2 5 2 4-5-1-5 8 2-9-4-1 4-3z",
  folder: "M2 6h8l2 2h10v12H2z",
  check: "m4 12 5 5L20 6",
  play: "m7 4 13 8-13 8z",
  send: "M12 20V4m-7 7 7-7 7 7",
  stop: "M5 5h14v14H5z",
  wave: "M3 9v6m4-9v12m5-16v20m5-16v12m4-9v6",
  edit: "m3 17 13-13 4 4L7 21H3z",
  photo: "M3 4h18v16H3z M3 16l5-5 4 4 4-7 5 8",
  clock: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0z M12 6v6l4 2",
  dl: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  layers: "m3 7 9-5 9 5-9 5zM3 12l9 5 9-5M3 17l9 5 9-5",
  link: "m8 16-1 1a4 4 0 0 1-5-5l4-4q3-3 6 0m0 8q3 3 6 0l4-4a4 4 0 0 0-5-5l-1 1M8 15l8-7",
  redo: "M20 10a8 8 0 1 0-1 8M20 4v6h-6",
  gear: "M3 6h18M3 12h18M3 18h18M7 3v6m10 0v6m-8 0v6",
  branch: "M6 3v18m0-10c0 5 12 3 12-4V3",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  diamond: "m2 9 5-6h10l5 6-10 13zM2 9h20",
  mic: "M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0zM5 10v1a7 7 0 0 0 14 0v-1M12 18v4m-4 0h8",
};

const I = (n) =>
  `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="${ICONS[n] || ICONS.spark}"/></svg>`;

const B = (a, s, cl = "", v = "", label = "", extra = "") =>
  `<button type="button" data-a="${a}" data-v="${esc(v)}" class="${cl}" ${label ? `aria-label="${esc(label)}" title="${esc(label)}"` : ""} ${extra}>${s}</button>`;

const folderIcon = (i = 0) => {
  const hue = [43, 29, 158, 190, 223, 273, 205][i % 7];
  const sym = ["edit", "layers", "photo", "grid", "film", "play", "redo"][i % 7];
  return `<span class="folder-object" aria-hidden="true" style="--h:${hue}"><i></i><b>${I(sym)}</b></span>`;
};

const paperMark = () => '<span class="paper-mark" aria-hidden="true"><i></i><i></i><i></i></span>';

const TOOL_LABELS = {
  catalog_search: "检索参考设定",
  catalog_get: "读取参考详情",
  editing_presets: "查看后期方案",
  asset_list: "读取参考素材",
  reference_discover:"查找创作参考",
  image_search: "搜索参考图片",
  ask_user: "请你确认创作方向",
  reference_analyze:"拆解参考拍法",
  extract_style_frame: "原片画风抽帧",
  job_status: "查询后台进度",
  cancel_job:"取消后台任务",
  video_read: "检查画面与声音",
  extract_qc: "生成视觉对比图",
  plan_init: "整理创作方案",
  plan_patch: "更新方案与分镜",
  director_storyboard_a2a: "分镜师 · 设计分镜",
  run_sandbox_task: "剪辑师 · 处理素材",
  request_approval: "等待方案确认",
  run_generation: "生成视频画面",
  post_assemble: "后期合片",
  run_edit_script: "执行处理脚本",
};

const VERDICT_LABEL = {
  pass: "✓ 验收通过",
  warn: "⚠ 轻微瑕疵",
  fail: "✕ 建议返修",
};

const RATIO_OPTIONS = [
  ["16:9", "横屏"],
  ["9:16", "竖屏"],
  ["1:1", "方屏"],
  ["21:9", "宽银幕"],
];

const RES_OPTIONS = [
  ["480p", "480p 省点"],
  ["720p", "720p 标准"],
  ["1080p", "1080p 高清"],
];

const FREE_SHOT_COUNTS = [2, 4, 6];

const DEFAULT_PRESETS = [
  { preset_id: "edit_mv_beat_sync", name: "卡点音乐 MV", desc: "对齐原声节拍、紧凑切镜" },
  { preset_id: "edit_story_clean", name: "剧情叙事纯净", desc: "保留原声对白与自然转场" },
  { preset_id: "edit_douyin_hook_frame", name: "竖屏爆款钩子", desc: "9:16 顶部大字钩子标题" },
  { preset_id: "edit_cinema_scope", name: "宽银幕电影感", desc: "2.35:1 上下遮幅与胶片质感" },
  { preset_id: "edit_variety_punch", name: "轻综艺高能剪辑", desc: "动感字幕与情绪强化" },
  { preset_id: "edit_minimal_raw", name: "无字幕直出", desc: "无多余包装，原汁原味合片" },
];

/* ─── Embedded Homepage Art Harvest (Zero extra base64 weight!) ──────────── */
const HOME_ART = {};
function harvestHomepageArt() {
  const cards = [
    ["gold", '[data-testid="home-project-card-1"] img'],
    ["rail", '[data-testid="home-project-card-2"] img'],
    ["sky", '[data-testid="home-project-card-3"] img'],
    ["forest", '[data-testid="home-project-card-4"] img'],
    ["skill1", '[data-testid="home-skill-card-script-planning-optimizer-i2"] img'],
    ["skill2", '[data-testid="home-skill-card-updream-zx-script-to-asset-images-i7"] img'],
    ["skill3", '[data-testid="home-skill-card-updream-zx-douyin-script-to-storyboard-i4"] img'],
    ["skill4", '[data-testid="home-skill-card-updream-zx-seedance-prompt-director-i4"] img'],
    ["hero", "._heroPoster_733e29"],
  ];
  for (const [k, sel] of cards) {
    const img = $(sel);
    if (img && img.src) HOME_ART[k] = img.src;
  }
}

const mediaUrl = (ref, cid = activeTab()?.id) => {
  if (typeof ref !== "string") return "";
  if (ref.startsWith("workspace:") && cid) {
    return "./api/" + BackendAdapter.conversation(cid) + "/workspace-media?path=" + encodeURIComponent(ref.slice(10));
  }
  if (ref.startsWith("library:")) return "./api/studio/library?path=" + encodeURIComponent(ref.slice(8)) + (cid ? '&conversation_id='+encodeURIComponent(cid) : '');
  if (ref.startsWith("./api/")) return ref;
  return "";
};
const thumbUrl = (ref, w = 280, cid = activeTab()?.id) => mediaUrl(ref, cid);

const resolveImgSrc = (obj, w = 280, cid = activeTab()?.id) => {
  if (!obj) return "";
  if (obj.kind === "video" || obj.type === "video") return "";
  if (obj.data_url) return obj.data_url;
  if (obj.local_path) {
    if (String(obj.local_path).startsWith("data:") || String(obj.local_path).startsWith("blob:")) return obj.local_path;
    return thumbUrl(obj.local_path, w, cid);
  }
  if (obj.url) return obj.url;
  return "";
};
const resolveMediaSrc = (obj) => {
  if (!obj) return "";
  if (obj.data_url) return obj.data_url;
  if (obj.local_path) {
    if (String(obj.local_path).startsWith("data:") || String(obj.local_path).startsWith("blob:")) return obj.local_path;
    return mediaUrl(obj.local_path);
  }
  if (obj.url) return obj.url;
  return "";
};

function artifactThumbnail(obj) {
  const video = obj.kind === "video";
  const src = video ? resolveMediaSrc(obj) : resolveImgSrc(obj);
  if (!src) return "";
  return video
    ? `<video src="${esc(src)}" muted playsinline preload="metadata" aria-label="${esc(obj.label || '视频预览')}" style="pointer-events:none"></video>`
    : `<img src="${esc(src)}" alt="${esc(obj.label || '')}" loading="lazy" referrerpolicy="no-referrer">`;
}

/* ─── Backend Adapter (Live + Multi-Conversation Forward Seam) ───────────── */


/* ─── Unified Application State ──────────────────────────────────────────── */
const S = {
  mode: "live",
  sseConnected: false,
  sessionGen: 0,
  eventSource: null,

  availableModels: [{id: "deepseek", label: "DeepSeek", group: "小白导演"}],
  currentModel: "deepseek",

  presets: [...DEFAULT_PRESETS],
  runs: [],
  catalogLoaded: false,
  catalogCharacters: [],
  catalogBlueprints: [],
  catalogFilter: "all",
  catalogQuery: "",

  tabs: [],
  activeTabId: null,

  // Compose state
  inputText: "",
  refMode: null, // null | "input"
  stagedUploads: [],
  maxInputFiles: 8,
  browser: {request_timeout_ms: 15000, action_timeout_ms: 90000, action_poll_ms: 450, activity_poll_ms: 5000},
  citedRefs: [],

  // Active jobs & UI gates
  activeJobs: [],
  gateDrafts: new Map(), // gateId -> Scheme A interactive state
  expandedShotCustomize: new Set(), // gateId with custom shot list expanded

  // Modal layer
  modal: null, // null | { type: "cloud" | "preview" | "catalog" | "projects" | "settings" | "receipt", ... }
  folderOpen: "shots",
  cloudGrid: false,

  // Streaming in-place DOM reference (avoids resetting videos on token delta)
  liveAssistantEl: null,
  liveAssistantItem: null,
  pendingScrollBottom: false,
  lastRenderedTabId: null,
  planArrivedFlag: false,
  toastTimer: null,
};

const activeTab = () => S.tabs.find((t) => t.id === S.activeTabId) || S.tabs[0] || null;

function createTab(init = {}) {
  return {
    id: init.id || uid(),
    title: init.title || "新对话",
    runId: init.runId || null,
    selectedPresetId: "edit_mv_beat_sync",
    fallbackSource: true,
    postRes: "480p",
    hookTitle: "",

    phase: init.phase || "PLAN",
    busy: Boolean(init.busy),
    readyDot: Boolean(init.readyDot),
    planOpen: Boolean(init.planOpen),
    planSubTab: init.planSubTab || "overview", // "overview" | "shots" | "post"
    view: init.view || null,
    history: Array.isArray(init.history) ? init.history : [],
    pendingGates: Array.isArray(init.pendingGates) ? init.pendingGates : [],
    interactions: new Map(),
    interactionDrafts: new Map(),
    scrollTop: 0,
    cursor: 0,
    historyPending: false,
    replayRuns: new Set(),
    jobs: new Map(),
    jobOrigins: new Map(),
    turnOrigins: new Map(),
    approvalOrigins: new Map(),
    generationSubmissions: new Map(),
    generationReceipts: new Map(),
    followupWaits: new Map(),
    completedReviews: new Map(),
    reviewFollowups: new Map(),
    runViews: new Map(),
    runViewRequests: new Map(),
    pendingTurns: new Set(),
    stagedUploads: [],
    uploading: false,
    citedRefs: [],
    inputText: "",
    demoStep: init.demoStep || 0,
    ...init,
  };
}

function showToast(msg, duration = 2400) {
  const el = $("#toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("on");
  clearTimeout(S.toastTimer);
  S.toastTimer = setTimeout(() => el.classList.remove("on"), duration);
}

/* ─── Offline Interactive Showcase Fixtures (Zero Backend Required) ──────── */
function buildMockView(opts = {}) {
  const title = opts.title || "金线少年";
  const isTemplate = opts.isTemplate !== false;
  const aspect = opts.aspect_ratio || (isTemplate ? "16:9" : "9:16");
  const res = opts.resolution || "720p";
  const enableAudio = opts.enable_audio ?? true;
  const coverA = opts.cover || HOME_ART.gold || HOME_ART.hero || "";
  const coverB = HOME_ART.rail || coverA;
  const coverC = HOME_ART.sky || coverA;
  const coverD = HOME_ART.forest || coverA;

  const shots = isTemplate
    ? [
        {
          shot_id: "shot_01",
          index: 1,
          title: "剧院中央·金线收紧",
          duration_sec: 5,
          shot_state: "generate",
          can_reuse: true,
          is_hero_smoke_shot: true,
          status: "pending",
          status_label: "待试拍",
          mode_label: enableAudio ? "多图配干声重拍" : "定妆图生视频",
          actors: ["黑发少年"],
          ref_images_count: 2,
          visual: "幽暗虚空剧院中央，冷金光束自穹顶垂落，黑发少年被发光金线环绕，衣角随微风轻颤。",
          dialogue: enableAudio ? "这一次，线不再替我做决定。" : "",
          generated_local_path: null,
          source_clip_local: coverA,
          takes: [],
          active_take_index: 0,
          latest_qc_report: null,
        },
        {
          shot_id: "shot_02",
          index: 2,
          title: "侧脸抬眼·凝望虚空",
          duration_sec: 5,
          shot_state: "generate",
          can_reuse: true,
          is_hero_smoke_shot: false,
          status: "pending",
          status_label: "待续拍",
          mode_label: enableAudio ? "多图配干声重拍" : "定妆图生视频",
          actors: ["黑发少年"],
          ref_images_count: 2,
          visual: "镜头缓慢推近至少年侧脸，瞳孔映出金线折射的冷暖交替光线，神情由迟疑转为坚定。",
          dialogue: "",
          generated_local_path: null,
          source_clip_local: coverB,
          takes: [],
          active_take_index: 0,
          latest_qc_report: null,
        },
        {
          shot_id: "shot_03",
          index: 3,
          title: "宿命金线·指尖绷断",
          duration_sec: 4,
          shot_state: "reuse_clean",
          can_reuse: true,
          is_hero_smoke_shot: false,
          status: "reused",
          status_label: "复用参考片",
          mode_label: "复用干净原段",
          actors: [],
          ref_images_count: 1,
          visual: "特写：一根绷紧的金色丝线在高潮鼓点处迸出微光裂纹，光屑缓缓四散。",
          dialogue: "",
          generated_local_path: null,
          source_clip_local: coverC,
          takes: [],
          active_take_index: 0,
          latest_qc_report: null,
        },
        {
          shot_id: "shot_04",
          index: 4,
          title: "灯光熄灭·迈出第一步",
          duration_sec: 5,
          shot_state: "generate",
          can_reuse: true,
          is_hero_smoke_shot: false,
          status: "pending",
          status_label: "待续拍",
          mode_label: enableAudio ? "多图配干声重拍" : "定妆图生视频",
          actors: ["黑发少年"],
          ref_images_count: 2,
          visual: "舞台幕后灯光渐次熄灭，金线化作漫天尘埃，少年转身向远处海光迈步，镜头拉远定格。",
          dialogue: enableAudio ? "走吧，前面天快亮了。" : "",
          generated_local_path: null,
          source_clip_local: coverD,
          takes: [],
          active_take_index: 0,
          latest_qc_report: null,
        },
      ]
    : [
        {
          shot_id: "shot_01",
          index: 1,
          title: "开篇入画·确立氛围",
          duration_sec: 5,
          shot_state: "generate",
          can_reuse: false,
          is_hero_smoke_shot: true,
          status: "pending",
          status_label: "待试拍",
          mode_label: enableAudio ? "多图配干声重拍" : "定妆图生视频",
          actors: ["主角"],
          ref_images_count: 2,
          visual: `按你的创意展开第一幕：${opts.topic || title}，以电影感景深交代主场景与人物出场。`,
          dialogue: enableAudio ? "这一幕，从这里开始。" : "",
          generated_local_path: null,
          source_clip_local: coverA,
          takes: [],
          active_take_index: 0,
          latest_qc_report: null,
        },
        {
          shot_id: "shot_02",
          index: 2,
          title: "情绪转折·特写推进",
          duration_sec: 5,
          shot_state: "generate",
          can_reuse: false,
          is_hero_smoke_shot: false,
          status: "pending",
          status_label: "待续拍",
          mode_label: enableAudio ? "多图配干声重拍" : "定妆图生视频",
          actors: ["主角"],
          ref_images_count: 2,
          visual: "中近景跟随人物转身，光影在面部流转，带出故事的核心情绪转折与收尾留白。",
          dialogue: "",
          generated_local_path: null,
          source_clip_local: coverB,
          takes: [],
          active_take_index: 0,
          latest_qc_report: null,
        },
      ];

  const genCount = shots.filter((s) => s.shot_state === "generate").length;
  const reuseCount = shots.filter((s) => s.shot_state === "reuse_clean").length;
  const activeDur = shots.filter((s) => s.shot_state !== "skip").reduce((a, b) => a + b.duration_sec, 0);

  return {
    run_id: `demo_${Date.now().toString(36)}`,
    phase: "PLAN",
    overview: {
      title,
      topic: opts.topic || `${title} · 港风氛围短片`,
      aspect_ratio: aspect,
      resolution: res,
      editing_preset_id: isTemplate ? "edit_mv_beat_sync" : "edit_story_clean",
      blueprint_kind: isTemplate ? "reference_multi_shot" : "free_create",
      total_shots: shots.length,
      active_duration_sec: activeDur,
      recommended_editing_presets: isTemplate
        ? ["edit_mv_beat_sync", "edit_cinema_scope"]
        : ["edit_story_clean", "edit_douyin_hook_frame"],
      summary: {
        total_shots: shots.length,
        generate_shots: genCount,
        reuse_clean_shots: reuseCount,
        completed_generate_shots: 0,
        hero_smoke_shot_id: "shot_01",
      },
    },
    bound_characters: [
      {
        pack_id: "char_lead",
        canonical_name: isTemplate ? "黑发少年" : "主角设定",
        selected_view_id: "primary",
        selected_view_style_hint: "港风胶片主图",
        selected_view_local: coverA,
        available_views: [
          { view_id: "primary", is_primary: true, style_hint: "港风胶片主图" },
          { view_id: "alt_warm", is_primary: false, style_hint: "暖金侧颜" },
        ],
      },
      {
        pack_id: "scene_main",
        canonical_name: isTemplate ? "虚空剧院" : "主场景参考",
        selected_view_id: "primary",
        selected_view_style_hint: "统一画风补图",
        selected_view_local: coverB,
        available_views: [{ view_id: "primary", is_primary: true, style_hint: "统一画风补图" }],
      },
    ],
    readable_shots: shots,
    post_outputs: [],
    artifacts: [
      {
        id: "char:char_lead",
        folder: "characters",
        folder_label: "角色设定",
        kind: "image",
        label: isTemplate ? "黑发少年" : "主角设定",
        sub: "单图锁定 · 主设定",
        pack_id: "char_lead",
        local_path: coverA,
        status: "locked",
        visual: "全片唯一主参考图，保持面部与服饰连贯。",
      },
      {
        id: "ref:scene_main",
        folder: "refs",
        folder_label: "参考与抽帧",
        kind: "image",
        label: isTemplate ? "虚空剧院 · 画风参考" : "主场景参考图",
        sub: "统一画风补图",
        local_path: coverB,
        status: "confirmed",
        visual: "作为全能参考 ref2v 的场景风格基底。",
      },
    ],
  };
}

function recomputeMockViewSummary(view) {
  if (!view) return;
  const shots = view.readable_shots || [];
  const gen = shots.filter((s) => s.shot_state === "generate");
  const reuse = shots.filter((s) => s.shot_state === "reuse_clean");
  const active = shots.filter((s) => s.shot_state !== "skip");
  view.overview.total_shots = shots.length;
  view.overview.active_duration_sec = active.reduce((acc, s) => acc + (s.duration_sec || 5), 0);
  view.overview.summary = {
    ...(view.overview.summary || {}),
    total_shots: shots.length,
    generate_shots: gen.length,
    reuse_clean_shots: reuse.length,
    completed_generate_shots: gen.filter((s) => s.status === "completed").length,
    hero_smoke_shot_id: (gen[0] || shots[0])?.shot_id || "shot_01",
  };
}

const MOCK_CATALOG_ITEMS = [
  { entity_type: "character", title: "阿狸（国风狐狸）", aliases: ["ali"], visual_domain: "3D国漫", has_audio: true, summary: "灵动国风小狐狸，内置角色预装干声，支持多场景演绎。" },
  { entity_type: "character", title: "奶龙（治愈喜剧）", aliases: ["nailong"], visual_domain: "3D卡通", has_audio: true, summary: "圆滚滚黄色小恐龙，适合轻喜剧反转与日常吐槽。" },
  { entity_type: "character", title: "罗小黑（猫形/人形）", aliases: ["xiaohei"], visual_domain: "2D国漫", has_audio: true, summary: "清透 2D 线条风格，支持猫形与人形双形态切换。" },
  { entity_type: "character", title: "黑发少年（港风短片）", aliases: ["boy"], visual_domain: "氛围动画", has_audio: false, summary: "高反差冷暖光影氛围感少年设定。" },
  { entity_type: "blueprint", title: "高能节拍音乐短片", visual_domain: "多镜卡点", default_aspect_ratio: "16:9", summary: "多镜卡点节奏骨架，支持替换主角并保留干净空镜。" },
  { entity_type: "blueprint", title: "情绪氛围微电影", visual_domain: "叙事短片", default_aspect_ratio: "9:16", summary: "强光影与情绪留白的 2–4 镜竖屏短片方案。" },
  { entity_type: "blueprint", title: "反差萌日常剧场", visual_domain: "角色对话", default_aspect_ratio: "9:16", summary: "适合双人开口对白与反转笑点，支持预装干声直出。" },
];

/* ─── Scheme A Confirmation Gate Draft Helpers ───────────────────────────── */
function normalizeAspect(raw) {
  const s = String(raw || "16:9").trim().replace(/\s.*$/, "");
  if (["16:9", "9:16", "1:1", "21:9"].includes(s)) return s;
  if (s.includes("9:16") || s.includes("竖")) return "9:16";
  if (s.includes("21:9") || s.includes("宽")) return "21:9";
  if (s.includes("1:1") || s.includes("方")) return "1:1";
  return "16:9";
}

function normalizeRes(raw) {
  const s = String(raw || "720p").trim().toLowerCase();
  if (["480p", "720p", "1080p"].includes(s)) return s;
  return "720p";
}

function aspectLabel(ar) {
  return { "16:9": "横屏", "9:16": "竖屏", "1:1": "方屏", "21:9": "宽银幕" }[ar] || ar;
}

function ensureGateDraft(req, view) {
  if (S.gateDrafts.has(req.id)) return S.gateDrafts.get(req.id);
  const ov = view?.overview || {};
  const shots = view?.readable_shots || [];
  const gm = req.gateMeta || {};

  const ar = normalizeAspect(ov.aspect_ratio || gm.aspect_ratio || "16:9");
  const res = normalizeRes(ov.resolution || gm.resolution || "720p");
  const audioOn = shots.some(
    (s) =>
      s.enable_audio === true ||
      String(s.mode_label || "").includes("干声") ||
      String(s.mode_label || "").includes("对白") ||
      Boolean(s.dialogue),
  );
  const hasReusable = shots.some((s) => Boolean(s.can_reuse));
  const isTemplateMultiShot =
    hasReusable ||
    (ov.blueprint_kind && ov.blueprint_kind !== "free_create" && shots.length > 2) ||
    shots.length > 6;
  const hasAdaptiveShots = shots.some((s) => String(s.mode_label || "").includes("原片视觉换角"));

  const shotStates = {};
  for (const sh of shots) {
    shotStates[sh.shot_id] = sh.shot_state || "generate";
  }

  const draft = {
    open: false,
    aspect_ratio: ar,
    orig_aspect_ratio: ar,
    resolution: res,
    orig_resolution: res,
    enable_audio: audioOn,
    orig_enable_audio: audioOn,
    isTemplateMultiShot,
    hasAdaptiveShots,
    shotStrategy: "full", // "full" | "highlight" | "custom"
    shotStates: { ...shotStates },
    origShotStates: { ...shotStates },
    targetShotCount: shots.length || 2,
    origShotCount: shots.length || 2,
    submitting: false,
  };
  S.gateDrafts.set(req.id, draft);
  return draft;
}

function computeDraftMetrics(draft, view) {
  const shots = view?.readable_shots || [];
  if (!shots.length) {
    const count = draft.targetShotCount || 2;
    return { total: count, genCount: count, reuseCount: 0, skipCount: 0, durationSec: count * 5 };
  }
  if (!draft.isTemplateMultiShot && draft.targetShotCount !== draft.origShotCount) {
    return {
      total: draft.targetShotCount,
      genCount: draft.targetShotCount,
      reuseCount: 0,
      skipCount: 0,
      durationSec: draft.targetShotCount * 5,
    };
  }
  let genCount = 0;
  let reuseCount = 0;
  let skipCount = 0;
  let durationSec = 0;
  for (const sh of shots) {
    const st = draft.shotStates[sh.shot_id] || sh.shot_state || "generate";
    if (st === "generate") {
      genCount += 1;
      durationSec += sh.duration_sec || 5;
    } else if (st === "reuse_clean") {
      reuseCount += 1;
      durationSec += sh.duration_sec || 5;
    } else {
      skipCount += 1;
    }
  }
  return { total: genCount + reuseCount, genCount, reuseCount, skipCount, durationSec: Math.round(durationSec) };
}

const IMAGE_SETTING_OPTIONS = {
  aspect_ratio: ['1:1', '3:4', '4:3', '9:16', '16:9'],
  image_resolution: ['1K', '2K', '4K'],
  image_quality: ['medium', 'high'],
};

function readMediaGateDrafts(tab) {
  const raw = localStorage.getItem('xiaobai:image-settings:' + tab.id);
  if (raw && raw.length > 8192) throw Error('规格草稿超过上限');
  const saved = raw ? JSON.parse(raw) : {};
  if (!saved || typeof saved !== 'object' || Array.isArray(saved)) throw Error('无法读取规格草稿');
  return saved;
}

function mediaGateSettings(req, tab) {
  const draft = ensureGateDraft(req, tab.view);
  if (draft.mediaSettings) return draft.mediaSettings;
  const {items, domain, video_options} = req.quote;
  const image = domain === 'image';
  const options = image ? IMAGE_SETTING_OPTIONS : video_options || {};
  const common = values => new Set(values).size === 1 ? values[0] : null;
  const original = image ? Object.fromEntries(Object.keys(options).map(key =>
    [key, common(items.map(item => item.image_settings?.[key] ?? null))])) : {
      aspect_ratio:req.quote.aspect_ratio, resolution:req.quote.resolution,
      duration_sec:common(items.map(item => item.seconds)), enable_audio:common(items.map(item => item.enable_audio)),
    };
  const settings = {original, values: {...original}, request: null, options, image,
    available: items.length > 0 && (image ? items.every(item => item.image_settings) : Boolean(video_options)),
    qualitySupported: image && items.every(item => item.image_settings?.image_quality)};
  try {
    const saved = readMediaGateDrafts(tab)[req.id];
    if (saved) {
      for (const key of Object.keys(options)) {
        if (options[key].includes(saved.values?.[key])) settings.values[key] = saved.values[key];
      }
      if (saved.request) {
        const request = saved.request;
        if (typeof request.id !== 'string' || !/^[a-zA-Z0-9_-]{8,80}$/.test(request.id) ||
            typeof request.runId !== 'string' || request.runId.length > 128 ||
            !request.updates || Array.isArray(request.updates) ||
            !Object.keys(request.updates).length || Object.keys(request.updates).length > Object.keys(options).length ||
            Object.entries(request.updates).some(([key, value]) => !options[key]?.includes(value))) {
          throw Error('规格提交记录无法恢复，请刷新对话核对原操作');
        }
        settings.request = request;
      }
    }
  } catch (error) {
    settings.storageError = error.message || '无法读取规格草稿';
  }
  draft.mediaSettings = settings;
  return settings;
}

function saveMediaGateSettings(tab, req, settings) {
  const drafts = readMediaGateDrafts(tab);
  drafts[req.id] = {values: settings.values, request: settings.request};
  const serialized = JSON.stringify(drafts);
  if (serialized.length > 8192) throw Error('规格草稿较多，请先处理已有修改');
  localStorage.setItem('xiaobai:image-settings:' + tab.id, serialized);
}

function clearMediaGateSettings(tab, gateId) {
  try {
    const key = 'xiaobai:image-settings:' + tab.id;
    const drafts = readMediaGateDrafts(tab);
    if (!Object.hasOwn(drafts, gateId)) return;
    delete drafts[gateId];
    if (Object.keys(drafts).length) localStorage.setItem(key, JSON.stringify(drafts));
    else localStorage.removeItem(key);
  } catch { /* An accepted operation must never become an automatic resubmission. */ }
}

function mediaGateUpdates(settings) {
  return Object.fromEntries(Object.entries(settings.values).filter(([key, value]) =>
    settings.options[key]?.includes(value) && value !== settings.original[key]));
}

function renderMediaGateSettings(req, tab, draft) {
  const settings = mediaGateSettings(req, tab);
  if (!settings.available) return '';
  const blocked = draft.submitting || settings.request || settings.storageError || settings.completed;
  const labels = {aspect_ratio: '画幅', image_resolution: '分辨率', image_quality: '画质',
    duration_sec:'每镜时长', resolution:'分辨率', enable_audio:'声音'};
  const label = (key, value) => {
    if (key === 'duration_sec') return value + ' 秒';
    if (key === 'enable_audio') return value ? '开启' : '关闭';
    return value === 'high' ? '高清' : value === 'medium' ? '标准' : value;
  };
  const rows = Object.entries(settings.options).filter(([key]) => key !== 'image_quality' || settings.qualitySupported)
    .map(([key, values]) => {
      const original = settings.original[key];
      const choices = values.includes(original) ? values : [original, ...values];
      const buttons = choices.map(value => B(settings.image ? 'gatePickImageSetting' : 'gatePickVideoSetting',
        esc(value == null ? (settings.image ? '各图不同' : '各镜不同') : label(key,value)),
        settings.values[key] === value ? 'on' : '', `${req.id}|${key}|${value}`, '', blocked ? 'disabled' : '')).join('');
      return `<div class="format-row"><b>${labels[key]}</b><div class="seg">${buttons}</div></div>`;
    }).join('');
  const title = settings.image ? '图片设置' : '视频设置';
  const note = settings.image ? '修改仅作用于本卡列出的图片，保存后请确认新报价。' :
    '全片使用所选画幅和分辨率。时长和声音只修改本卡镜头。保存后请重新确认。';
  return `${B('toggleGateFormat', (draft.open ? '收起' : '修改') + title, 'decision-edit', req.id)}
    ${draft.open ? `<div class="format-controls">${rows}<p class="micro">${note}</p></div>` : ''}
    ${settings.storageError ? `<p role="alert">${esc(settings.storageError)}</p>` : ''}`;
}

function isDraftModified(draft) {
  if (draft.aspect_ratio !== draft.orig_aspect_ratio) return true;
  if (draft.resolution !== draft.orig_resolution) return true;
  if (draft.enable_audio !== draft.orig_enable_audio) return true;
  if (!draft.isTemplateMultiShot && draft.targetShotCount !== draft.origShotCount) return true;
  for (const [sid, st] of Object.entries(draft.shotStates)) {
    if (draft.origShotStates[sid] !== st) return true;
  }
  return false;
}

/* ─── Demo Tactile Components ────────────────────────────────────────────── */
function renderFilmObject(ratio, shotCount, durationSec, thumbSrc) {
  const norm = normalizeAspect(ratio);
  const [w, h] = norm.split(":").map(Number);
  const ticks = Math.max(1, Math.min(8, shotCount || 2));
  const cellW = w < h ? 16 : 32;
  const imgHtml = thumbSrc ? `<img src="${esc(thumbSrc)}" alt="" referrerpolicy="no-referrer">` : "";
  const label = `${norm}，${shotCount || 0} 镜，约 ${durationSec || 0} 秒`;
  return `<span class="film-object" role="img" aria-label="${esc(label)}" title="${esc(label)}"><span class="film-cell" style="aspect-ratio:${w}/${h};width:${cellW}px">${imgHtml}</span><span class="film-ticks">${"<i></i>".repeat(ticks)}</span><small class="runtime">${Math.max(1, Math.round(durationSec || shotCount * 5 || 5))}s</small></span>`;
}

function ratioShape(r) {
  const [w, h] = r.split(":").map(Number);
  return `<i class="ratio-frame" style="width:${w > h ? 30 : w === h ? 20 : 14}px;aspect-ratio:${w}/${h}"></i>`;
}

/* ─── Render: Header & Top Tabs (#top) ───────────────────────────────────── */
function renderHeaderBar() {
  const dot = $("#header-status-dot");
  const lbl = $("#header-model-label");
  const homeDot = $("#home-status-dot");
  const homeTxt = $("#home-mode-text");

  const curM = S.availableModels.find((m) => m.id === S.currentModel);
  const shortModel = (curM?.label || S.currentModel || "模型").replace(/\s*\([^)]*\)\s*/g, "").slice(0, 14);

  if (lbl) lbl.textContent = shortModel;
  if (dot) {
    if (S.mode === "offline") dot.className = "status-dot demo";
    else if (activeTab()?.busy || (activeTab()?.refreshPending && !activeTab()?.liveSyncError)) dot.className = "status-dot busy";
    else if (S.sseConnected || activeTab()?.liveStatusOk) dot.className = "status-dot ok";
    else dot.className = "status-dot err";
  }
  const chat = $("#chat");
  if (chat && !$("#conversation-connection")) {
    const status = document.createElement("div");
    status.id = "conversation-connection";
    status.className = "message-status";
    status.setAttribute("role", "status");
    status.hidden = true;
    chat.before(status);
  }
  const status = $("#conversation-connection");
  const duplicateStatuses = [...document.querySelectorAll("#conversation-connection")].slice(1);
  duplicateStatuses.forEach(node => node.remove());
  if (status) {
    const tab = activeTab();
    status.hidden = S.mode !== "live" || !tab || (!tab.viewSyncError && !tab.refreshPending && (S.sseConnected || tab.liveStatusOk));
    if (!status.hidden) {
      const time = tab.lastSyncedAt
        ? new Date(tab.lastSyncedAt).toLocaleTimeString("zh-CN", {hour12: false})
        : "尚未同步";
      const prefix="方案暂未刷新，已有内容已保留。";
      const detail=String(tab.viewSyncError||"").replaceAll(prefix,"");
      status.textContent = tab.viewSyncError ? prefix + detail :
        (tab.liveSyncError ? (tab.liveSyncDetail || "进度暂未同步，正在自动重试") + " · 最后更新 " : tab.refreshPending
          ? "正在刷新进度，已有内容已保留 · 最后更新 " : "连接已断开，正在重连 · 最后更新 ") + time;
    }
  }
  if (homeDot && homeTxt) {
    if (S.mode === "live") {
      homeDot.className = S.listSyncError ? "status-dot err" : S.conversationPaging ? "status-dot ok" : "status-dot busy";
      homeTxt.textContent = S.listSyncError ? "列表暂未刷新，稍后重试" : S.conversationPaging ? "在线工作室" : "正在连接";
    } else {
      homeDot.className = "status-dot demo";
      homeTxt.textContent = "视觉预览";
    }
  }
}

function renderTopTabs() {
  const top = $("#top");
  if (!top) return;
  const prevScroll = $(".chat-tabs", top)?.scrollLeft || 0;
  const cur = activeTab();

  const tabsHtml = S.tabs
    .map((t) => {
      const isAct = cur && t.id === cur.id;
      const dot = t.readyDot && !isAct
        ? '<i class="tab-ready" aria-label="有新结果"></i>'
        : t.busy ? '<i class="tab-busy"></i>' : "";
      const hasPlan = Boolean(t.view);
      const tabBtn = B("switchTab", dot + esc(t.title || "新对话"), "chat-tab", t.id, t.title, `role="tab" aria-selected="${isAct}"`);
      const planBtn = hasPlan
        ? B(
            "togglePlan",
            '<span class="plan-book" aria-hidden="true"><i></i></span>',
            `plan-trigger${isAct && S.planArrivedFlag ? " plan-arrived" : ""}`,
            t.id,
            `${isAct && t.planOpen ? "收起" : "查看"}导演手记`,
            `aria-expanded="${Boolean(isAct && t.planOpen)}"`,
          )
        : "";
      const delBtn = isAct ? B("requestResetTab", I("close"), "tab-delete", t.id, "清空或关闭当前对话") : "";
      return `<span class="tab-wrap" data-chat="${esc(t.id)}">${tabBtn}${planBtn}${delBtn}</span>`;
    })
    .join("");

  top.innerHTML =
    B("openProjects", I("menu"), "icon", "", "对话与历史方案") +
    `<nav class="chat-tabs" role="tablist" aria-label="导演对话">${tabsHtml}</nav>` +
    (cur?.view ? B("toggleArchive", folderIcon(0), "icon", "", "资产目录", `aria-controls="archive" aria-expanded="${!!cur.archiveExpanded}"`) : "") +
    B("newChat", I("plus"), "icon", "", "新建对话");

  S.planArrivedFlag = false;
  const nav = $(".chat-tabs", top);
  if (nav) {
    nav.scrollLeft = prevScroll;
    if (S.lastRenderedTabId !== cur?.id) {
      const actEl = $(".tab-wrap:has([aria-selected=true])", top);
      actEl?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }
}

/* ─── Render: Collapsible Director Plan Notebook (.conversation-plan) ────── */
function renderPlanNotebook() {
  const panel = $(".conversation-plan");
  const tab = activeTab();
  if (!panel) return;

  const open = Boolean(tab && tab.view && tab.planOpen);
  panel.hidden = !open;
  if (!open) {
    panel.innerHTML = "";
    return;
  }

  const view = tab.view;
  const ov = view.overview || {};
  const shots = view.readable_shots || [];
  const s = ov.summary || {};
  const phaseOrder = ["PLAN", "SMOKE", "BATCH", "POST"];
  const curIdx = Math.max(0, phaseOrder.indexOf(tab.phase || view.phase || "PLAN"));

  const stageRows = [
    { key: "PLAN", name: "方案与分镜", icon: "film", sub: `${ov.aspect_ratio || "16:9"} · ${ov.resolution || "720p"} · ${shots.length} 镜` },
    { key: "SMOKE", name: "首镜试拍", icon: "edit", sub: s.hero_smoke_shot_id ? `试拍 ${s.hero_smoke_shot_id} + 看片验收` : "单镜验证" },
    { key: "BATCH", name: "批量续拍", icon: "play", sub: `已完成 ${s.completed_generate_shots ?? 0}/${s.generate_shots ?? 0} 镜` },
    { key: "POST", name: "后期交付", icon: "layers", sub: (view.post_outputs || []).length ? `已出 ${(view.post_outputs || []).length} 版成片` : "✦0 随时重剪" },
  ]
    .map((st, i) => {
      const done = i < curIdx || (i === 3 && (view.post_outputs || []).length > 0 && curIdx === 3);
      const current = i === curIdx && !done;
      const statusTxt = done ? "已完成" : current ? (tab.busy ? "制作中" : "进行中") : "待开始";
      return `<li class="${done ? "done" : current ? "current" : "pending"}"><span class="plan-mark">${I(done ? "check" : st.icon)}</span><span class="plan-step"><b>${esc(st.name)}</b><small>${esc(st.sub)}</small></span><em>${statusTxt}</em></li>`;
    })
    .join("");

  const charsHtml = (view.bound_characters || [])
    .map((c) => {
      const src = resolveImgSrc({ local_path: c.selected_view_local, url: c.selected_view_url }, 100);
      const avail = Array.isArray(c.available_views) ? c.available_views : [];
      const selHtml =
        avail.length > 1
          ? `<select data-char-view="${esc(c.pack_id)}">${avail
              .map(
                (v) =>
                  `<option value="${esc(v.view_id)}" ${v.view_id === c.selected_view_id ? "selected" : ""}>${esc((v.is_primary ? "主图·" : "") + (v.style_hint || v.role_tag || v.view_id))}</option>`,
              )
              .join("")}</select>`
          : "";
      return `<div class="plan-char-pill">${src ? `<img src="${esc(src)}" alt="" data-a="previewChar" data-v="${esc(c.pack_id)}">` : ""}<span><b>${esc(c.canonical_name)}</b></span>${selHtml}</div>`;
    })
    .join("");

  let bodyHtml = "";
  if (tab.planSubTab === "overview") {
    bodyHtml = `<ol class="plan-stages">${stageRows}</ol>${charsHtml ? `<div class="plan-chars-strip">${charsHtml}</div>` : ""}`;
  } else if (tab.planSubTab === "shots") {
    bodyHtml = `<div class="sb-list">${shots
      .map((sh) => {
        const hasVid = Boolean(sh.generated_local_path || sh.result_url);
        const qc = sh.latest_qc_report;
        return `<div class="sb-card ${sh.shot_state === "skip" ? "is-skip" : ""}">
          <div class="sb-top">
            <div class="sb-title-wrap">
              <span class="sb-badge ${sh.is_hero_smoke_shot ? "smoke" : ""}">${String(sh.index).padStart(2, "0")}</span>
              <span class="sb-name">${esc(sh.title)}</span>
              <small>${sh.duration_sec}s</small>
            </div>
            <div class="sb-tri">
              <button type="button" class="${sh.shot_state === "generate" ? "on-gen" : ""}" data-a="setPlanShotState" data-v="${esc(sh.shot_id)}|generate">拍</button>
              <button type="button" class="${sh.shot_state === "reuse_clean" ? "on-reuse" : ""}" ${sh.can_reuse ? "" : "disabled"} data-a="setPlanShotState" data-v="${esc(sh.shot_id)}|reuse_clean">复</button>
              <button type="button" class="${sh.shot_state === "skip" ? "on-skip" : ""}" data-a="setPlanShotState" data-v="${esc(sh.shot_id)}|skip">跳</button>
            </div>
          </div>
          <div class="sb-visual">${esc(sh.visual)}</div>
          ${sh.dialogue ? `<div class="sb-dialogue">「${esc(sh.dialogue)}」</div>` : ""}
          <div class="sb-foot">
            <span>${esc(sh.status_label || sh.mode_label || "")}${sh.l0_tech_audit ? ` · ${esc(l0Status(sh.l0_tech_audit))}` : qc ? ` · 审片记录：${esc(VERDICT_LABEL[qc.verdict] || qc.verdict)}` : ""}</span>
            <span class="sb-mini-actions">
              ${hasVid ? B("previewShot", "预览", "mini-pill-btn solid", sh.shot_id) : ""}
              ${B("retakeShot", "改这镜", "mini-pill-btn", `${sh.shot_id}|第 ${String(sh.index).padStart(2, "0")} 镜「${sh.title}」`)}
            </span>
          </div>
        </div>`;
      })
      .join("")}</div>`;
  } else {
    const recSet = new Set(ov.recommended_editing_presets || []);
    const presetsHtml = S.presets
      .map(
        (p) =>
          `<button type="button" class="preset-card ${p.preset_id === tab.selectedPresetId ? "on" : ""}" data-a="pickPreset" data-v="${esc(p.preset_id)}"><b>${esc(p.name)}${recSet.has(p.preset_id) ? " · 推荐" : ""}</b><small>${esc(p.desc || p.description || "✦0 随时重剪")}</small></button>`,
      )
      .join("");
    bodyHtml = `<div class="post-presets-panel">
      <div class="preset-grid">${presetsHtml}</div>${pageControls(S.presetPaging,"presetListPage")}
      ${tab.selectedPresetId === "edit_douyin_hook_frame" ? `<input class="post-hook-input" id="plan-hook-input" value="${esc(tab.hookTitle || ov.hook_title || ov.title || "")}" placeholder="竖屏顶部大字钩子标题…">` : ""}
      <div class="post-opts-row">
        <label><input type="checkbox" id="plan-fallback-chk" ${tab.fallbackSource ? "checked" : ""}> 未拍镜用参考片占位</label>
        <select id="plan-post-res"><option value="480p" ${tab.postRes === "480p" ? "selected" : ""}>480p</option><option value="720p" ${tab.postRes === "720p" ? "selected" : ""}>720p</option></select>
      </div>
      ${B("assembleNow", `${I("play")} 合成成片 · ✦0`, "primary wide")}
    </div>`;
  }

  patchMarkup(panel, `
    <div class="plan-heading">
      <div class="plan-heading-main">
        <h3>导演手记</h3>
        <small>${esc(ov.title || tab.title)}</small>
      </div>
      ${B("togglePlan", I("close"), "icon", tab.id, "收起导演手记")}
    </div>
    <div class="plan-tabs-seg">
      ${B("planSubTab", "阶段进度", tab.planSubTab === "overview" ? "on" : "", "overview")}
      ${B("planSubTab", `分镜 (${shots.length})`, tab.planSubTab === "shots" ? "on" : "", "shots")}
      ${B("planSubTab", "后期 ✦0", tab.planSubTab === "post" ? "on" : "", "post")}
    </div>
    ${bodyHtml}
  `);
}

/* ─── Render: Top Archive Strip (#archive) ───────────────────────────────── */
let archiveIntroTimer;
function stopArchiveIntro() {
  clearTimeout(archiveIntroTimer);
  archiveIntroTimer = null;
  const tab = activeTab();
  if (tab) tab.archiveIntroPending = false;
}
function renderArchiveStrip() {
  const host = $("#archive");
  const tab = activeTab();
  clearTimeout(archiveIntroTimer);
  archiveIntroTimer = null;
  if (!host) return;
  if (!tab || !tab.view) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }

  clearTimeout(archiveIntroTimer);
  archiveIntroTimer = null;
  const hasAssets = (tab.view.artifacts || []).length > 0;
  if (!tab.archiveIntroSeen && hasAssets && !document.hidden && !S.modal) {
    let seen = [];
    try { const raw = sessionStorage.getItem('xiaobai:archive-intros') || '[]'; if (raw.length <= 16384) seen = JSON.parse(raw); } catch { /* In-memory fallback. */ }
    if (!Array.isArray(seen)) seen = [];
    tab.archiveIntroSeen = true;
    if (!seen.includes(tab.id)) {
      tab.archiveExpanded = true;
      tab.archiveIntroPending = true;
      try { sessionStorage.setItem('xiaobai:archive-intros', JSON.stringify([...seen.slice(-99), tab.id])); } catch { /* Optional hint. */ }
    }
  }
  host.hidden = !tab.archiveExpanded;
  host.onpointerdown = host.onwheel = host.onfocusin = stopArchiveIntro;
  if (tab.archiveIntroPending && !document.hidden && !S.modal) {
    tab.archiveIntroDeadline ||= Date.now() + 3000;
    archiveIntroTimer = setTimeout(() => {
      if (activeTab() !== tab || document.hidden || S.modal) { tab.archiveIntroDeadline = null; return; }
      tab.archiveExpanded = false;
      tab.archiveIntroPending = false;
      renderArchiveStrip();
      renderTopTabs();
    }, Math.max(0, tab.archiveIntroDeadline - Date.now()));
  } else if (tab.archiveIntroPending) tab.archiveIntroDeadline = null;
  const folder = document.querySelector('[data-a="toggleArchive"]');
  folder?.setAttribute('aria-expanded', String(!!tab.archiveExpanded));
  const prevScroll = $(".tokens", host)?.scrollLeft || 0;
  const view = tab.view;
  const ov = view.overview || {};
  const shots = view.readable_shots || [];
  const artifacts = (view.artifacts || []).filter((a) => a.folder !== "archive");

  const coverArt =
    artifacts.find((a) => resolveImgSrc(a)) ||
    (view.bound_characters?.[0] ? { local_path: view.bound_characters[0].selected_view_local, url: view.bound_characters[0].selected_view_url } : null);
  const coverSrc = resolveImgSrc(coverArt, 120) || HOME_ART.gold || "";

  const ar = normalizeAspect(ov.aspect_ratio || "16:9");
  const filmObj = renderFilmObject(ar, ov.total_shots ?? shots.length, ov.active_duration_sec ?? shots.length * 5, coverSrc);
  const formatBtn = B(
    "togglePlan",
    filmObj + `<span class="film-caption"><b>${esc(aspectLabel(ar))}短片</b><small>${ov.total_shots ?? shots.length} 镜 · ${esc(ov.resolution || "720p")}</small></span>`,
    "archive-format",
    tab.id,
    "展开导演手记",
  );

  // Polaroid shelf prints (characters, refs, generated shots)
  const prints = artifacts.slice(0, 12);
  const printsHtml = prints.length
    ? prints
        .map((a) => {
          const thumb = artifactThumbnail(a);
          const vidBadge = a.kind === "video" ? `<span class="shelf-vid-mark">${I("play")}</span>` : "";
          const qcDot = a.qc_verdict ? `<span class="shelf-qc ${esc(a.qc_verdict)}"></span>` : "";
          return B(
            "previewArtifact",
            (thumb || `<span style="display:grid;place-items:center;height:100%;font-size:11px;color:#a1a1a1">${a.kind === "video" ? "视频" : "图片"}</span>`) +
              vidBadge +
              qcDot +
              `<b>${esc(a.label)}</b>`,
            "shelf-print",
            a.id,
            `查看 ${a.label}`,
          );
        })
        .join("")
    : B("togglePlan", paperMark() + "剧本", "shelf-script", tab.id);

  const postOutputs = view.post_outputs || [];
  const finalChip = postOutputs.length
    ? B("previewArtifact", I("play") + `成片 v${postOutputs.length}`, "archive-look", `post:${postOutputs.length - 1}`)
    : "";

  const isRunningJob = S.activeJobs.some((j) => j.status === "running");

  patchMarkup(host, `<div class="bar has-format ${prints.length ? "has-prints" : ""}" aria-label="拍片档案条">
    <div class="tokens">${formatBtn}${printsHtml}${finalChip}</div>
    ${B(
      "openCloud",
      (isRunningJob ? '<i class="spin"></i>' : folderIcon(0)) +
        `查看全部${I("right")}`,
      "bar-toggle",
      "",
      `拍片档案（${artifacts.length} 项）`,
    )}
    ${B("toggleArchive", I("down"), "icon", "", "收起资产预览")}
  </div>`);

  const tokensEl = $(".tokens", host);
  if (tokensEl) tokensEl.scrollLeft = prevScroll;
}

/* ─── Render: Scheme A Confirmation Gate Card ────────────────────────────── */
const INVALID_QUOTE_REFERENCES = "参考素材信息不完整，请重新报价";

function directReferenceLabel(item) {
  // Keep attachment IDs out of the DOM. A missing reference for a paid edit must stay visible.
  const refs = item.references;
  const dual = item.mode === "dual_reference_to_video";
  const template = item.mode === "template_to_video";
  const sendsOriginalAudio = template || (dual && item.duration_sec === 5);
  if (!template && item.template_id !== undefined) return null;
  if (sendsOriginalAudio ? item.original_audio_sent !== true || item.preserve_original !== false :
      item.original_audio_sent !== undefined || item.preserve_original !== undefined) return null;
  if (item.mode === "batch_edit_image") {
    const parent = item.parent_design_id;
    return refs === undefined && item.reference_asset_id === undefined && typeof parent === "string" &&
      /^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$/.test(parent) && parent !== item.id
      ? "同批参考图（" + parent + " 交付后编辑）" : null;
  }
  if (item.parent_design_id !== undefined) return null;
  const design = item.mode === "design_to_video";
  const continuation = item.mode === "continuation_to_video";
  const video = template || item.mode === "reference_to_video" || item.mode === "image_to_video" || design || dual || continuation;
  const validId = id => typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
  if (refs === undefined) {
    if (video) return null;
    if (item.reference_asset_id !== undefined) return validId(item.reference_asset_id) ? "含参考图" : null;
    return item.mode === "edit_image" ? null : "";
  }
  if (!video || item.reference_asset_id !== undefined || !Array.isArray(refs) ||
      typeof item.enable_audio !== "boolean" || refs.length !== (item.enable_audio || dual || template ? 2 : 1)) return null;
  if (template) {
    return item.template_id === "bp_gesture_control_dance" && item.id === "shot_01" &&
      item.enable_audio === false && item.duration_sec === 5 && item.resolution === "720p" &&
      item.aspect_ratio === "9:16" && refs[0]?.kind === "image" && refs[1]?.kind === "video" &&
      validId(refs[0].asset_id) && validId(refs[1].asset_id) && refs[0].asset_id !== refs[1].asset_id
      ? "手势控舞（将向供应商发送角色图和含音轨的完整原片，输出静音）" : null;
  }
  if (continuation) {
    return !item.enable_audio && item.duration_sec === 5 && refs[0]?.kind === "video" && validId(refs[0].asset_id)
      ? "续拍首帧（来源镜头末帧）" : null;
  }
  if (dual) {
    if (item.enable_audio || ![2, 5].includes(item.duration_sec) ||
        item.resolution !== "480p" || item.aspect_ratio !== "16:9" ||
        refs[0]?.kind !== "image" || refs[1]?.kind !== "video" ||
        !refs.every(r => validId(r.asset_id)) || refs[0].asset_id === refs[1].asset_id) return null;
    return item.duration_sec === 5
      ? "画面参考（图片和原片，含音轨的原片将一并发送，输出静音）" : "画面参考（图片和原片）";
  }
  if (design) {
    return !item.enable_audio && item.duration_sec === 4 && refs[0]?.kind === "image" && validId(refs[0].asset_id)
      ? "画面参考（已确认的定妆原图）" : null;
  }
  const image = item.mode === "image_to_video";
  if (refs[0]?.kind !== (image ? "image" : "video") || !validId(refs[0].asset_id)) return null;
  const label = image ? "画面参考（图片）" : "画面参考（原片）";
  if (refs.length === 1) return label;
  if (refs[1]?.kind !== "audio" || !validId(refs[1].asset_id) || refs[0].asset_id === refs[1].asset_id) return null;
  return label + " · 声音参考（不保留原声）";
}

function quoteItemHtml(item, reference) {
  const details = [item.id];
  if (reference !== undefined) {
    details.push(item.aspect_ratio, item.resolution, item.quality, reference ?? INVALID_QUOTE_REFERENCES);
  }
  const seconds = item.seconds ?? item.duration_sec;
  if (seconds) {
    details.push(seconds + " 秒");
    if (typeof item.enable_audio === "boolean" && item.original_audio_sent !== true) details.push(item.enable_audio ? "有声" : "无声");
  }
  if (item.image_settings) {
    const settings = item.image_settings;
    details.push(settings.aspect_ratio, settings.image_resolution, {high:"高清", medium:"标准"}[settings.image_quality]);
  }
  details.push(item.credits + " 积分");
  return `<li><b>${esc(item.name || item.id)}</b> <small>${esc(details.filter(Boolean).join(" · "))}</small></li>`;
}

function renderGateCardHtml(req, tab) {
  const gm = req.gateMeta || {};
  const view = tab.view;
  const target = gm.target_phase || "SMOKE";

  if (req.quote?.domain) {
    const quote=req.quote, image=quote.domain==='image', post=quote.domain==='post';
    const title=post ? '后期合片确认' : image ? '图片生成确认' : '视频生成确认';
    const mediaSettings = post || quote.direct ? null : mediaGateSettings(req, tab);
    const modified = mediaSettings && Object.keys(mediaGateUpdates(mediaSettings)).length > 0;
    const sendsAudio = quote.direct && quote.items.some(item => item.original_audio_sent === true);
    const action=sendsAudio ? '同意发送原片音轨并生成' : post ? '确认合片' : mediaSettings?.completed ? '已保存，等待新确认' :
      mediaSettings?.request ? '重试原规格修改' : modified ? '保存并重新报价' : image ? '确认生成图片' :
      quote.phase==='repair' ? '确认视频返修' : '确认生成视频';
    const specs=[quote.direct && quote.provider,quote.model,quote.aspect_ratio,quote.resolution,
      quote.domain==='video' && !quote.direct ? (quote.enable_audio == null ? '声音按镜头设置' : quote.enable_audio ? '生成声音' : '不生成声音') : null].filter(Boolean).join(' · ');
    const references = quote.direct ? quote.items.map(directReferenceLabel) : [];
    const draft=ensureGateDraft(req,view);
    return `<article class="gate-card" id="gate-${esc(req.id)}" data-media-domain="${esc(quote.domain)}">
      <div class="card-head"><span class="eyebrow">${esc(title)}</span><h2>${esc(req.message || title)}</h2></div>
      <p class="lead">${esc(specs)}${specs ? ' · ' : ''}本次 ${quote.items.length} ${image ? '张图片' : post ? '部成片' : '个镜头'}</p>
      <ul class="gate-items">${quote.items.map((item, i) => quoteItemHtml(item, references[i])).join("")}</ul>
      <p>${quote.direct ? '下单冻结' : '预计'} ${esc(quote.estimated_credits)} 积分</p>
      ${quote.direct ? `<p class="micro">报价有效至 ${esc(new Date(quote.expires_at).toLocaleString('zh-CN', {hour12:false}))} · ${quote.supports_cancel ? '可申请取消，以供应商回执为准' : '供应商受理后无法取消'}。按交付结算，未交付的项目解冻积分。</p>` : ''}
      <p class="micro">${image ? '本次仅生成以上图片，视频需要另行确认。' : post ? '按当前镜头和后期设置合成成片。' : '本次仅生成以上视频镜头。'}</p>
      ${mediaSettings ? renderMediaGateSettings(req, tab, draft) : ''}
      <div class="decision-row">
        ${B('confirmGate',draft.submitting ? '正在提交…' : action,'primary shoot-button',req.id,'',draft.submitting || references.includes(null) || mediaSettings?.storageError || mediaSettings?.completed ? 'disabled' : '')}
        ${B('rejectGate','暂缓并修改','decision-edit',req.id,'',draft.submitting ? 'disabled' : '')}
      </div></article>`;
  }

  if (req.method === "select") {
    const opts = (req.options || []).map((o) => B("resolveSelect", esc(o), "chip", `${req.id}|${o}`)).join("");
    return `<article class="gate-card" id="gate-${esc(req.id)}">
      <div class="card-head"><span class="eyebrow">${I("film")}导演确认</span><h2>${esc(gm.title || req.title || "请选择一项")}</h2></div>
      ${req.message ? `<p class="lead">${esc(req.message)}</p>` : ""}
      <div class="cast">${opts}</div>
    </article>`;
  }

  if (req.method === "input") {
    return `<article class="gate-card" id="gate-${esc(req.id)}">
      <div class="card-head"><span class="eyebrow">${I("film")}导演询问</span><h2>${esc(gm.title || req.title || "请补充信息")}</h2></div>
      ${req.message ? `<p class="lead">${esc(req.message)}</p>` : ""}
      <div style="display:flex;gap:6px">
        <input id="gate-inp-${esc(req.id)}" style="flex:1" placeholder="${esc(req.placeholder || "输入内容…")}">
        ${B("resolveInput", "提交", "primary", req.id)}
      </div>
    </article>`;
  }

  // Scheme A Confirmation Gate (PLAN -> SMOKE & SMOKE -> BATCH)
  const draft = ensureGateDraft(req, view);
  const metrics = computeDraftMetrics(draft, view);
  const modified = isDraftModified(draft);
  const shots = view?.readable_shots || [];

  const thumbArt =
    gm.items?.find?.((x) => x.local_path || x.url) ||
    gm.characters?.find?.((c) => c.local_path || c.url) ||
    view?.artifacts?.find?.((a) => a.local_path || a.url);
  const thumbSrc = resolveImgSrc(thumbArt, 140) || HOME_ART.gold || "";

  const filmObj = renderFilmObject(draft.aspect_ratio, metrics.total, metrics.durationSec, thumbSrc);
  const summaryTitle =
    target === "BATCH"
      ? `续拍剩余 ${Math.max(1, gm.target_shots_count || metrics.genCount)} 镜 · ${draft.resolution}`
      : `${draft.aspect_ratio} ${aspectLabel(draft.aspect_ratio)} · ${draft.resolution} · 拍 ${metrics.genCount} 镜${metrics.reuseCount ? ` / 复 ${metrics.reuseCount}` : ""}`;
  const summaryCaption =
    `导演提案 · ${draft.enable_audio ? "人声对白" : "纯音乐"} · 约 ${metrics.durationSec} 秒` +
    (modified ? " · 已调整" : "");

  const summaryBtn = B(
    "toggleGateFormat",
    filmObj +
      `<span><b>${esc(summaryTitle)}</b><small>${esc(summaryCaption)}</small></span><em>${draft.open ? "收起" : "调整"}${I("down")}</em>`,
    `review-summary${draft.open ? " open" : ""}`,
    req.id,
    draft.open ? "收起规格调整" : "展开画幅、清晰度与分镜调整",
    `aria-expanded="${draft.open}"`,
  );

  // Collapsible Scheme A .format-controls
  let controlsHtml = "";
  if (draft.open) {
    const ratioPicks = RATIO_OPTIONS.map(([val, name]) => {
      const on = draft.aspect_ratio === val;
      return B("gatePickRatio", ratioShape(val) + `<b>${val}</b><small>${on ? "已选" : name}</small>`, `choice${on ? " on" : ""}`, `${req.id}|${val}`);
    }).join("");

    const resSeg = RES_OPTIONS.map(([val, label]) =>
      B("gatePickRes", label, draft.resolution === val ? "on" : "", `${req.id}|${val}`),
    ).join("");

    const audioPicks = [
      ["0", "纯音乐后期", "wave"],
      ["1", "人声对白", "mic"],
    ]
      .map(([flag, label, icon]) => {
        const on = draft.enable_audio === (flag === "1");
        return B("gatePickAudio", I(icon) + `<b>${label}</b><small>${on ? "已选" : "可切换"}</small>`, `choice${on ? " on" : ""}`, `${req.id}|${flag}`);
      })
      .join("");

    let shotControlHtml = "";
    if (draft.isTemplateMultiShot && shots.length > 0) {
      const strategySeg = [
        ["full", `完整 ${shots.length} 镜`],
        ["highlight", "精简高光"],
        ["custom", "逐镜微调"],
      ]
        .map(([k, txt]) => B("gatePickStrategy", txt, draft.shotStrategy === k ? "on" : "", `${req.id}|${k}`))
        .join("");

      const customList =
        draft.shotStrategy === "custom" || S.expandedShotCustomize.has(req.id)
          ? `<div class="shot-toggle-list">${shots
              .map((sh) => {
                const st = draft.shotStates[sh.shot_id] || sh.shot_state || "generate";
                return `<div class="shot-toggle-row ${st === "skip" ? "is-skip" : ""}">
                  <div class="shot-toggle-info"><b>第 ${String(sh.index).padStart(2, "0")} 镜 · ${esc(sh.title)}</b><small>${sh.duration_sec}s · ${esc(sh.mode_label || "")}</small></div>
                  <div class="sb-tri">
                    <button type="button" class="${st === "generate" ? "on-gen" : ""}" data-a="gateShotState" data-v="${esc(req.id)}|${esc(sh.shot_id)}|generate">拍</button>
                    <button type="button" class="${st === "reuse_clean" ? "on-reuse" : ""}" ${sh.can_reuse ? "" : "disabled"} data-a="gateShotState" data-v="${esc(req.id)}|${esc(sh.shot_id)}|reuse_clean">复</button>
                    <button type="button" class="${st === "skip" ? "on-skip" : ""}" data-a="gateShotState" data-v="${esc(req.id)}|${esc(sh.shot_id)}|skip">跳</button>
                  </div>
                </div>`;
              })
              .join("")}</div>`
          : "";

      shotControlHtml = `<label>分镜策略（保持参考片节拍）</label><div class="seg">${strategySeg}</div>${customList}`;
    } else {
      const countPicks = FREE_SHOT_COUNTS.map((cnt) => {
        const on = draft.targetShotCount === cnt;
        return B(
          "gatePickCount",
          `<i class="beats">${"<i></i>".repeat(cnt)}</i><b>${cnt} 镜</b><small>约 ${cnt * 5} 秒</small>`,
          `choice${on ? " on" : ""}`,
          `${req.id}|${cnt}`,
        );
      }).join("");
      const countChangedNote =
        draft.targetShotCount !== draft.origShotCount
          ? `<p class="adjust-note">${I("edit")}已选 ${draft.targetShotCount} 镜；点确认将自动请导演按 ${draft.targetShotCount} 镜重排分镜剧本。</p>`
          : "";
      shotControlHtml = `<label>分镜数与节奏</label><div class="picks">${countPicks}</div>${countChangedNote}`;
    }

    controlsHtml = `<section class="format-controls">
      <label>画幅比例</label>
      <div class="picks">${ratioPicks}</div>
      ${draft.hasAdaptiveShots ? '<p class="adaptive-hint">含原片视觉换角镜头默认跟随参考片比例，画幅调整作用于新拍镜头。</p>' : ""}
      <label>清晰度（Wan 3.0）</label>
      <div class="seg">${resSeg}</div>
      <label>声画模式</label>
      <div class="picks">${audioPicks}</div>
      ${shotControlHtml}
    </section>`;
  }

  // Character element fan stack (1:1 Demo .element-stack)
  const chars = gm.characters?.length
    ? gm.characters
    : (view?.bound_characters || []).map((c) => ({
        name: c.canonical_name,
        local_path: c.selected_view_local,
        url: c.selected_view_url,
      }));
  const stackHtml =
    chars.length > 0 && !draft.open
      ? `<div class="element-stack">${chars
          .slice(0, 4)
          .map((c, idx) => {
            const src = resolveImgSrc(c, 160);
            return `<div class="element-card" style="--tilt:${[-4, 2, -2, 4][idx % 4]}deg"><button type="button" class="element-face" data-a="previewRawImg" data-v="${esc(c.name)}|${esc(src)}">${src ? `<img src="${esc(src)}" alt="${esc(c.name)}" referrerpolicy="no-referrer">` : ""}<span><small>锁定设定</small><b>${esc(c.name)}</b></span></button></div>`;
          })
          .join("")}</div>`
      : "";

  const itemsHtml =
    Array.isArray(gm.items) && gm.items.length && !draft.open
      ? `<div class="gate-items-preview">${gm.items
          .slice(0, 3)
          .map((it) => {
            const src = resolveImgSrc(it, 100);
            return `<div class="gate-item-line">${src ? `<img src="${esc(src)}" alt="">` : ""}<div><b>${esc(it.label || "")}</b><small>${esc(it.visual || it.sub || "")}</small></div></div>`;
          })
          .join("")}</div>`
      : "";

  const countNeedsRewrite = !draft.isTemplateMultiShot && draft.targetShotCount !== draft.origShotCount;
  const changing = isDraftModified(draft);
  const primaryTitle = draft.submitting
    ? "正在同步规格…"
    : countNeedsRewrite
      ? `按 ${draft.targetShotCount} 镜重排并确认`
      : changing ? "保存规格并重新报价" : gm.primary_label || (target === "BATCH" ? "确认续拍" : "确认并开始试拍");
  const primarySub =
    target === "BATCH"
      ? "沿用首镜画风与动作节奏拍完余下镜头"
      : countNeedsRewrite
        ? "导演将同步更新剧本镜数后再发起扣费试拍"
        : "导演推荐 · 先试拍看片验收，满意再续拍全片";

  return `<article class="gate-card" id="gate-${esc(req.id)}" data-gate="${esc(target)}">
    <div class="card-head">
      <span class="eyebrow">${I("film")}${target === "BATCH" ? "导演提案 · 批量续拍确认" : "导演提案 · 开拍规格确认"}</span>
      <h2>${esc(gm.title || req.title || (target === "BATCH" ? "确认续拍剩余镜头" : "确认规格并首镜试拍"))}</h2>
    </div>
    ${summaryBtn}
    ${controlsHtml}
    ${!draft.open && req.message ? `<p class="lead">${esc(req.message)}</p>` : ""}
    ${stackHtml}
    ${itemsHtml}
    ${req.quote ? `<details class="thinking-box"><summary>预计 ${esc(req.quote.estimated_credits)} 积分${changing ? " · 保存后更新" : ""}</summary>
      <ul>${(req.quote.items || []).map(item => `<li>${esc(item.name)} ${esc(item.id)} · ${esc(item.credits)} 积分</li>`).join("")}</ul></details>` : ""}
    <div class="decision-row">
      ${B("confirmGate", `<b>${esc(primaryTitle)}</b><small>${esc(primarySub)}</small>`, "primary shoot-button", req.id, "", draft.submitting ? "disabled" : "")}
      ${B("rejectGate", I("edit") + "修改", "decision-edit", req.id, "暂缓并修改方案", draft.submitting ? "disabled" : "")}
    </div>
  </article>`;
}

/* ─── Render: Chat Stream (#chat) ────────────────────────────────────────── */
function renderEmptyWelcome(tab) {
  return `<div class="template-welcome">
    <span class="eyebrow">${I("film")}UpDream 视频创作工作室</span>
    <h1>说说你想拍什么</h1>
    <p>输入创意或上传参考图/参考片；方案对齐后在确认门调整画幅、清晰度与分镜，生成后自动做基础技术检查；有具体反馈时再定向审片。</p>
    ${
      S.mode === "offline"
        ? `<div class="preview-banner" style="margin-top:12px"><span><b>视觉预览模式</b> · 点下方卡片体验方案 A 确认门全流程</span>${B("runDemoScript", "体验首镜流程", "mini-pill-btn solid")}</div>`
        : ""
    }
    <div class="welcome-links" style="margin-top:14px">
      ${B("openCatalog", `${I("layers")}<span>浏览可用角色与参考方案</span>${I("right")}`, "open-link")}
      ${B("triggerUpload", `${I("photo")}<span>上传本地参考图 / 视频 / 音频</span>${I("right")}`, "open-link")}
    </div>
  </div>`;
}

function renderPlanCardHtml(it, tab) {
  const view = tab.runViews.get(it.run_id) || (it.run_id === tab.runId ? tab.view : null);
  const shots = view?.readable_shots || [];
  const title = view?.overview?.title || it.title || "视频创作方案";
  const planTarget = it.run_id ? `${tab.id}|${it.run_id}` : tab.id;
  const lines = shots.length
    ? shots
        .slice(0, 4)
        .map(
          (sh) =>
            `<span class="script-line"><small>第 ${sh.index} 镜</small>${esc(sh.title)}${sh.visual ? ` — ${esc(sh.visual.slice(0, 34))}${sh.visual.length > 34 ? "…" : ""}` : ""}</span>`,
        )
        .join("")
    : `<span class="script-line"><small>规格</small>${esc(it.aspect_ratio || "16:9")} · ${esc(it.resolution || "720p")} · 共 ${it.total_shots ?? 0} 镜（需拍 ${it.generate_shots ?? 0} 镜）</span>`;

  const chars = (it.characters || []).length
    ? it.characters
    : (view?.bound_characters || []).map((c) => ({ name: c.canonical_name, local_path: c.selected_view_local, url: c.selected_view_url }));

  const stackHtml = chars.length
    ? `<div class="element-stack">${chars
        .slice(0, 4)
        .map((c, idx) => {
          const src = resolveImgSrc(c, 160);
          return `<div class="element-card" style="--tilt:${[-4, 2, -2, 4][idx % 4]}deg"><button type="button" class="element-face" data-a="previewRawImg" data-v="${esc(c.name)}|${esc(src)}">${src ? `<img src="${esc(src)}" alt="${esc(c.name)}" referrerpolicy="no-referrer">` : ""}<span><small>锁定角色</small><b>${esc(c.name)}</b></span></button></div>`;
        })
        .join("")}</div>`
    : "";

  return `<article class="gate-card">
    <div class="card-head">
      <span class="eyebrow">${I("film")}创作方案已生成</span>
      <h2>${esc(title)}</h2>
    </div>
    ${B("openPlanShots", `<span class="paper-tab">完整分镜 · 共 ${it.total_shots ?? shots.length} 镜</span><strong>${esc(title)}</strong>${lines}`, "script-paper", planTarget, "展开导演手记查看全部镜头")}
    ${stackHtml}
    ${B("openPlanShots", `展开导演手记调整分镜与角色 ${I("right")}`, "detail-link", planTarget)}
  </article>`;
}

function renderVideoPlayer(src, {poster = "", autoplay = false} = {}) {
  return `<video controls playsinline preload="metadata"${autoplay ? ' autoplay' : ''} src="${esc(src)}"${poster ? ` poster="${esc(poster)}"` : ''}></video>`;
}

function renderMediaCardHtml(it) {
  const items = it.items || [];
  if (!it.jobStatus && !it.error && !it.report && !items.some((m) => resolveMediaSrc(m))) return "";
  const body = items
    .map((m, idx) => {
      const src = resolveMediaSrc(m);
      if (!src) return "";
      const download = downloadLink(src, m.label);
      let bust = src;
      if (it.imageRetries?.[idx]?.src===src && fileEndpoint(src)) {
        const retryUrl=new URL(src,location.href);retryUrl.searchParams.set('image_retry',it.imageRetries[idx].at);bust=retryUrl.href;
      }
      const key = `${it.id}|${idx}`;
      if (m.type === "video") {
        return `<div class="generated-preview" data-attachment-id="${esc(m.asset_id || '')}">
          <div class="video-box">${renderVideoPlayer(bust, {poster:m.poster})}</div>
          <p class="attachment-error" role="status" ${m.previewError ? '' : 'hidden'}>${esc(m.previewError || '')}</p></div>
          <div class="line"><b>${esc(m.label || "生成视频")}</b><span class="media-file-actions">${B("previewChatMedia", "全屏" + I("right"), "detail-link", key)}${B("citeChatMedia", "引用", "chip", key)}${download}</span></div>`;
      }
      if (m.type !== "image") {
        return renderChatAttachment({...m, url: src, kind: m.type, filename: m.label});
      }
      const picture=it.failedImages?.[idx]===src
        ? `<div class="image-load-error" role="status"><span>图片暂时未能加载</span>${B('retryChatImage','重新加载','chip',key)}</div>`
        : `<img class="media-card-img" loading="lazy" src="${esc(bust)}" alt="${esc(m.label || "参考图")}" data-image-entry="${esc(it.id)}" data-image-index="${idx}" data-image-source="${esc(src)}" data-a="previewChatMedia" data-v="${esc(key)}" referrerpolicy="no-referrer">`;
      return `${picture}
        <div class="line"><b>${esc(m.label || "视觉参考图")}</b><span class="media-file-actions">${B("previewChatMedia", "大图" + I("right"), "detail-link", key)}${B("citeChatMedia", "引用", "chip", key)}${download}</span></div>`;
    })
    .join("");

  const exec = it.execution;
  const report = it.report && Object.keys(it.report).length
    ? `<pre class="chat-text-preview">${esc(JSON.stringify(it.report, null, 2))}</pre>` : "";
  const steps = exec?.steps?.length
    ? `<ul>${exec.steps.map(step => `<li>${esc(progressText(step.stage))} · ${(step.elapsed_ms / 1000).toFixed(1)} 秒</li>`).join("")}</ul>` : "";
  const verification = exec?.verified_files?.length
    ? `<small>${exec.verified_files.length} 个文件已校验</small>` : "";
  return `<article class="gate-card" ${it.jobId ? `data-job-card="${esc(it.jobId)}"` : ""}>
    <div class="card-head"><span class="eyebrow">${I("film")}${esc(it.jobStatus || "步骤产出")}</span><h2>${esc(it.title || "媒体产出")}</h2></div>
    ${(it.queueWaitMs!=null || it.processingElapsedMs!=null) ? `<p class="micro">${it.queueWaitMs!=null?'系统排队 '+(it.queueWaitMs<1000?'不到1秒':fmtClock(it.queueWaitMs/1000)):''}${it.queueWaitMs!=null&&it.processingElapsedMs!=null?' · ':''}${it.processingElapsedMs!=null?'处理用时 '+fmtClock(it.processingElapsedMs/1000):''}</p>` : ''}
    ${it.error ? `<p role="alert">${esc(it.error)}</p>` : ""}
    ${it.note ? `<p>${esc(it.note)}</p>` : ""}
    ${it.text ? `<div class="chat-markdown">${renderMd(it.text)}</div>` : ""}
    ${body}
    ${report || steps || verification
      ? `<details><summary>执行报告${exec?.elapsed_ms ? " · " + (exec.elapsed_ms / 1000).toFixed(1) + " 秒" : ""}</summary>${steps}${verification}${report}</details>` : ""}
  </article>`;
}

function l0Status(audit) {
  return !audit ? '' : audit.tech_ok === true ? '基础技术检查通过' : audit.tech_ok === false ? '基础技术检查发现问题' : '基础技术检查未完成';
}
function renderL0Audit(audit) {
  if (!audit) return '';
  const notes = [...(audit.tech_blockers || []), ...(audit.tech_warnings || [])].slice(0, 12);
  return `<details data-render-key="l0-audit"><summary>${esc(l0Status(audit))}</summary>
    <p>仅检查文件技术指标，未验证内容、台词或口型。</p>
    ${notes.length ? '<ul>' + notes.map(note => '<li>' + esc(String(note).slice(0, 500)) + '</li>').join('') + '</ul>' : ''}</details>`;
}

function renderQcCardHtml(it) {
  const rep = it.report || it;
  if (!rep || !rep.verdict) return "";
  const aud = rep.audio_and_lipsync || {};
  const tech = rep.tech_checks || {};
  const issues = Array.isArray(rep.issues) ? rep.issues : [];
  const technicalOnly = rep.engine === 'L0' || rep.audit_scope?.semantic_review === false;
  const audioVerified = rep.audit_scope?.audio_evidence === 'asr';

  return `<article class="gate-card">
    <div class="line">
      <span class="eyebrow">${I("film")}${technicalOnly ? "基础技术检查" : "定向审片记录"}</span>
      <span class="qc-verdict-pill ${rep.verdict === "pass" ? "pass" : ""}">${esc(VERDICT_LABEL[rep.verdict] || rep.verdict)}</span>
    </div>
    <p class="lead">${esc(rep.summary || "检查记录")}</p>
    <div class="qc-kv-row">
      <div class="qc-kv-box"><small>客观体检</small>${tech.duration_sec != null ? `${tech.duration_sec}s` : "-"} · ${tech.width || "-"}×${tech.height || "-"} · ${tech.has_audio ? (tech.is_silent_audio ? "静音" : "有声") : "无音轨"}</div>
      <div class="qc-kv-box"><small>听到的台词 / 声音</small>${esc(audioVerified ? aud.heard_transcript || "转写核对记录" : "未听验台词或独立验证口型；音轨存在不代表内容正确")}</div>
    </div>
    ${
      issues.length
        ? `<ul class="qc-issues-list">${issues
            .slice(0, 5)
            .map(
              (iss) =>
                `<li class="${iss.severity === "blocker" ? "blocker" : ""}"><span class="qc-time-tag">${esc(iss.time_range || iss.category || "提示")}</span><span>${esc(iss.description || "")}</span></li>`,
            )
            .join("")}</ul>`
        : ""
    }
    <div class="cast">
      ${rep.shot_id ? B("previewShot", I("play") + "查看样片", "chip", rep.shot_id) : ""}
      ${rep.verdict !== "pass" && rep.shot_id ? B("qcRepair", I("redo") + "按建议返修", "chip", `${rep.shot_id}|${rep.repair_suggestion || issues[0]?.description || ""}`) : ""}
    </div>
  </article>`;
}

function renderReceiptHtml(rcp) {
  const thumbSrc = rcp.thumb_path ? resolveImgSrc({ local_path: rcp.thumb_path }, 96) : "";
  const left = thumbSrc ? `<img src="${esc(thumbSrc)}" alt="" referrerpolicy="no-referrer">` : paperMark();
  return B(
    "openReceipt",
    `${left}<span><small>我的选择 · ${esc(rcp.title || "方案确认")}</small><b>${esc(rcp.summary || (rcp.confirmed ? "已确认继续" : "继续调整"))}</b></span>${I("check")}`,
    "receipt",
    rcp.id || "",
  );
}

function renderProgressCardsHtml(tab, jobs) {
  const running = jobs.filter((job) => ["queued","running"].includes(job.status));
  if (!running.length) return "";
  const cover = resolveImgSrc(tab.view?.artifacts?.find?.((a) => a.local_path || a.url), 320, tab.id) || HOME_ART.gold || "";
  return running
    .map((job) => {
      const elapsed = Math.max(0, Math.floor((Date.now() - (job.started_at || Date.now())) / 1000));
      const shotsTag = job.shot_ids?.length ? ` · ${job.shot_ids.map(progressTarget).filter(Boolean).join("、")}` : "";
      const prog = job.total_count > 0 ? ` (${job.completed_count || 0}/${job.total_count})` : "";
      const previousLogs = (job.progress_log || []).filter((item) => item.phase !== job.currentProgressLogPhase);
      const logs = previousLogs.length
        ? `<ol class="progress-steps" aria-label="此前步骤">${previousLogs.map((p) => `<li><span>${esc(p.message)}</span>${p.at ? `<small>${new Date(p.at).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'})}</small>` : ''}</li>`).join("")}</ol>`
        : "";
      return `<div class="entry" data-render-key="job-${esc(job.job_id)}"><article class="gate-card progress" data-live-job="${esc(job.job_id)}" data-job-card="${esc(job.job_id)}">
        ${cover ? `<img src="${esc(cover)}" alt="" referrerpolicy="no-referrer">` : ""}
        <div class="progress-meta-row">
          <span class="eyebrow"><i class="spin"></i>${esc(mediaLabel(job.kind))}${esc(prog)}</span>
          <span class="progress-clock">${taskClock({queued_at:job.queued_at || job.started_at,processing_started_at:job.processing_started_at,queue_wait_ms:job.queue_wait_ms})}</span>
        </div>
        <h3>${esc(job.status==='queued'?'系统排队中':job.phase || "正在处理任务")}${esc(shotsTag)}</h3>
        ${job.activity?.reports?.length ? '' : `<p>${esc(job.latest_message || "任务已进入队列")}${job.stageAt
          ? `<small> · 本步骤 <span data-progress-since="${esc(job.stageAt)}">${fmtClock((Date.now() - job.stageAt) / 1000)}</span></small>` : ""}</p>
        `}
        ${job.generationSummary ? `<p class="micro">${esc(job.generationSummary)}</p>` : ''}
        ${renderTaskActivity(job, logs)}
        ${job.text ? `<div class="chat-markdown">${renderMd(job.text)}</div>` : ""}
        ${job.activity ? '' : logs}
        ${B("cancelJob", job.cannotCancel ? "已受理项无法取消" : job.cancelling ? "取消处理中…" : job.kind === "run_generation" ? "取消生成" : "取消任务",
            "outline wide", job.job_id, "", job.cancelling ? "disabled" : "")}
      </article></div>`;
    })
    .join("");
}

function renderGenerationSubmission(submission) {
  if (!submission) return "";
  const clock = submission.finished ? "" :
    `<span class="progress-clock" data-progress-since="${submission.startedAt}">${fmtClock((Date.now() - submission.startedAt) / 1000)}</span>`;
  return `<div class="entry"><article class="gate-card progress" data-generation-submission="${esc(submission.id)}">
    <div class="progress-meta-row">
      <span class="eyebrow" role="status">${esc(submission.message)}</span>${clock}
    </div>
    <h3>${esc(submission.title)}</h3>
  </article></div>`;
}

function followupWaitText(item, running = false) {
  if (item.source === "media") {
    if (item.status !== "completed") return running ? "主导演已接手，正在查看任务结果" : "任务已结束，等待主导演说明结果";
    if (item.kind === "run_generation") return running ? "主导演已接手，正在验收生成结果" : "画面已生成，等待主导演验收";
    if (item.kind === "video_read") return running ? "主导演已接手，正在整理验收结论" : "画面检查已完成，等待主导演整理结果";
    return running ? "主导演已接手，正在整理任务结果" : "任务已完成，等待主导演整理结果";
  }
  if (item.source === "studio") {
    if (item.action === "video_read") return running ? "主导演已接手，正在检查画面与声音" : "验收请求已提交，等待主导演接手";
    if (item.action === "post_assemble") return running ? "主导演已接手，正在安排成片交付" : "成片请求已提交，等待主导演接手";
    return running ? "主导演已接手，正在处理你的修改" : "修改已提交，等待主导演处理";
  }
  if (item.source === "copy") return running ? "主导演已接手，正在恢复复制的方案" : "复制方案已就绪，等待主导演接手";
  if (item.source === "approval") return running ? "主导演已接手，正在继续处理你的选择" : "已收到你的选择，等待主导演继续处理";
  return running ? "主导演已接手，正在继续处理" : "任务已进入系统队列，等待主导演接手";
}

function renderFollowupWait(item, runningTurn = null) {
  const waitingOnTurn = runningTurn && runningTurn !== item.turnId;
  return `<div class="message-status followup-wait" role="status"><i class="spin" aria-hidden="true"></i>
    <span>${esc(followupWaitText(item))}${waitingOnTurn ? '（等待本对话当前处理完成）' : ''}</span><span class="message-status-clock">${waitingOnTurn ? '等待前序处理' : '系统排队'}
      <span data-progress-since="${esc(item.queuedAt)}">${fmtClock(Math.max(0,(Date.now()-item.queuedAt)/1000))}</span></span></div>`;
}

function startGenerationSubmission(tab, gate, message) {
  const names = gate?.quote?.items?.map(item => item.name) || [];
  const title = names.includes("参考图") && !names.includes("视频镜头") ? "生成参考图" : "提交生成任务";
  const submission = {id: gate.id, title, message, startedAt: Date.now()};
  tab.generationSubmissions.set(gate.id, submission);
  return submission;
}

function taskClock(data, queueLabel = '系统排队') {
  const started=data.processing_started_at;
  if(started) return `${data.queue_wait_ms!=null ? '系统排队 '+(data.queue_wait_ms<1000?'不到1秒':fmtClock(data.queue_wait_ms/1000))+' · ' : ''}已处理 <span data-progress-since="${esc(started)}">${fmtClock(Math.max(0,(Date.now()-started)/1000))}</span>`;
  const queued=data.queued_at;
  return queued ? `${esc(queueLabel)} <span data-progress-since="${esc(queued)}">${fmtClock(Math.max(0,(Date.now()-queued)/1000))}</span>` : '';
}

function recordJobProgress(job, phase, message, at) {
  if (!message) return;
  job.progress_log ||= [];
  job.currentProgressLogPhase = phase;
  const existing = job.progress_log.find((entry) => entry.phase === phase);
  if (existing) {
    existing.message = message;
    job.progress_log = job.progress_log.filter((entry, index, entries) =>
      entry.phase !== phase || index === entries.findIndex((candidate) => candidate.phase === phase));
    return;
  }
  job.progress_log.push({phase, message, at: at || Date.now()});
  job.progress_log = job.progress_log.slice(-6);
}

function activityLabel(kind) {
  return {model:'剪辑师正在响应',execute:'正在执行操作',read:'正在读取内容',write:'正在整理内容'}[kind] || '正在执行任务';
}

function progressAge(at) {
  const seconds=Math.max(0,Math.floor((Date.now()-at)/1000));
  return seconds<10 ? '刚刚更新' : seconds<60 ? `${seconds}秒前更新` : seconds<3600 ? `${Math.floor(seconds/60)}分钟前更新` : `${Math.floor(seconds/3600)}小时前更新`;
}

function renderTaskActivity(job, logs='') {
  const activity=job.activity;
  const updated=job.lastProgressAt;
  const update=updated ? `<span data-progress-updated="${esc(updated)}">${progressAge(updated)}</span>` : '';
  if (!activity) return job.kind==='agent_edit' && job.status==='running' && !['agent_checking','publishing','archive_retry','sandbox_collecting','recovering'].includes(job.stage)
    ? `<p class="micro task-activity-fallback">${update}</p>` : '';
  const names={model:'剪辑师响应',execute:'执行操作',read:'读取内容',write:'整理内容'};
  const recent=(activity.recent || []).slice(-3).filter(item=>names[item.kind]);
  const reports=activity.reports || [], latest=reports.at(-1);
  const operations=Math.max(0,Math.min(10000,Number(activity.operations)||0));
  return `<div class="task-activity" aria-label="实时执行活动">
    ${latest ? `<div class="task-report" data-render-key="agent-report"><div class="task-report-meta"><span>剪辑师</span><small data-progress-updated="${esc(latest.at)}">${progressAge(latest.at)}</small></div><p>${esc(latest.text)}</p></div>` : ''}
    <details class="task-activity-details" data-render-key="activity-details"><summary>执行详情${latest ? '' : ` <small>${update}</small>`}</summary>
      ${reports.length>1 ? `<ol class="task-report-history">${reports.slice(0,-1).map(report=>`<li>${esc(report.text)}</li>`).join('')}</ol>` : ''}
      <p class="micro">已执行 ${operations} 次操作</p>
      ${recent.length ? `<ol class="task-activity-recent">${recent.map(item=>`<li><span>${esc(names[item.kind])}</span><small>用时 ${Number(item.duration_ms)<1000 ? '不到1秒' : fmtClock(Math.max(0,Number(item.duration_ms)||0)/1000)}</small></li>`).join('')}</ol>` : ''}
      ${logs}
    </details>
  </div>`;
}

function renderMessageStatus(item, progressUnavailable = false, runningTurn = null) {
  const delivery = item.delivery;
  if (!delivery || delivery === "done") return "";
  const failed = delivery === "failed";
  const settled = failed || delivery === "finished";
  const unsynced = progressUnavailable && ["queued", "running"].includes(delivery);
  const replied = delivery === "running" && item.replied && !unsynced;
  const waitingOnTurn = delivery === 'queued' && runningTurn && runningTurn !== item.id;
  const text = unsynced ? "已收到，进度暂未同步，正在自动重试" : {
    sending: "正在发送…",
    waiting: "等待空位中，内容已保存在此浏览器",
    queued: waitingOnTurn ? "已收到，等待本对话当前处理完成" : item.queueClass===1 ? "已收到，优先排队" : "已收到，正在排队",
    running: replied ? "已回复 · " + (item.stage && !item.stageDone ? item.stage : "仍在处理后续步骤") : item.stage || "主导演已接手",
    finished: "处理完成",
    failed: item.sendError || "发送失败",
  }[delivery];
  const elapsed = Math.max(0, Math.floor((Date.now() - item.sentAt) / 1000));
  const timeData={queued_at:item.queuedAt || item.sentAt,processing_started_at:item.processingStartedAt,queue_wait_ms:item.queueWaitMs};
  const timing=delivery==='running'||delivery==='queued' ? taskClock(timeData, waitingOnTurn ? '等待前序处理' : '系统排队') : `${delivery==='waiting'?'等待提交':'发送中'} <span data-progress-since="${esc(item.sentAt)}">${fmtClock(elapsed)}</span>`;
  const clock = !settled && !unsynced && item.sentAt ? `<span class="message-status-clock">${timing}
       ${delivery === "running" && item.stageAt && !item.stageDone ? `<span> · 本步骤已用 <span data-progress-since="${esc(item.stageAt)}">${fmtClock((Date.now() - item.stageAt) / 1000)}</span></span>` : ""}</span>` : "";
  const retry = failed ? B("retryMessage", "重试", "message-retry", item.requestId) :
    delivery === "waiting" ? B("cancelWaiting", "取消等待", "message-retry", item.requestId) : "";
  return `<div class="message-status${failed ? " failed" : ""}" role="status">
    ${settled || replied ? "" : '<i class="spin" aria-hidden="true"></i>'}
    <span>${esc(text)}</span>${clock}${retry}</div>`;
}

function attachmentPreviewKind(asset) {
  const name = asset.filename || asset.label || "";
  if (/\.(md|markdown|txt|json|csv|tsv|log|yaml|yml|xml|html?|svg|srt|vtt)$/i.test(name)) return "text";
  const kind=asset.kind || asset.type;
  return ["image", "video", "audio", "pdf", "text"].includes(kind) ? kind : "file";
}

function renderChatAttachment(asset) {
  const kind = attachmentPreviewKind(asset);
  const endpoint = fileEndpoint(asset.url || resolveMediaSrc(asset));
  const filename = asset.filename || asset.label || "附件";
  if (!endpoint) return `<small>${esc(filename)}</small>`;
  endpoint.searchParams.delete("download");
  const url = endpoint.href, id = asset.upload_id || asset.asset_id;
  const download = downloadLink(url, filename);
  const preview = kind === "pdf"
    ? `<a class="chip attachment-open" href="${esc(url)}" target="_blank" rel="noopener noreferrer">在线预览</a>`
    : kind !== "file" && id ? B("previewAttachment", kind === "video" || kind === "audio" ? "播放 / 全屏" : "打开预览", "chip attachment-open", id) : "";
  let body = "";
  if (kind === "image") {
    const image = new URL(url);image.searchParams.set("preview", "true");
    body = id ? B("previewAttachment", `<img src="${esc(image.href)}" alt="${esc(filename)}" loading="lazy">`, "attachment-thumbnail", id, "预览 " + filename)
      : `<img src="${esc(image.href)}" alt="${esc(filename)}" loading="lazy">`;
  } else if (kind === "video") {
    body = `<div class="video-box">${renderVideoPlayer(url, {poster:asset.poster})}</div>`;
  } else if (kind === "audio") {
    body = `<audio controls preload="none" src="${esc(url)}"></audio>`;
  }
  const hint = {image:"图片", video:"视频", audio:"音频", pdf:"PDF 文档", text:"文本预览", file:"此格式暂不支持在线预览，可下载查看"}[kind];
  return `<div class="chat-attachment attachment-card" data-attachment-id="${esc(id || "")}">${body}<p class="attachment-error" role="status" ${asset.previewError ? '' : 'hidden'}>${esc(asset.previewError || '')}</p>
    <div class="attachment-caption"><b title="${esc(filename)}">${esc(filename)}</b><small>${esc(hint)}</small></div>
    <div class="attachment-actions">${preview}${download}</div></div>`;
}

function findChatAttachment(tab, id) {
  if(!id)return null;
  return (tab?.historyView?.history || tab?.history || [])
    .flatMap(entry => [...(entry.attachments || []), ...(entry.items || [])])
    .find(item => (item.upload_id || item.asset_id) === id);
}

async function openTextAttachment(asset) {
  const endpoint = fileEndpoint(asset?.url);
  if (!endpoint) return;
  endpoint.searchParams.delete("download");
  S.textPreviewAbort?.abort();
  const controller = new AbortController();
  const preview = {type:"textAttachment", filename:asset.filename || asset.label, url:endpoint.href, abort:controller};
  S.textPreviewAbort=controller;S.modal=preview;renderLayer();
  const timer=setTimeout(()=>controller.abort(),S.browser.request_timeout_ms);
  let reader;
  try {
    const response=await request(preview.url,{headers:{Range:"bytes=0-65535"},signal:controller.signal,
      credentials:"same-origin",mode:"cors",redirect:"follow",referrerPolicy:"no-referrer",cache:"no-store"});
    const remote=response.redirected || response.url!==preview.url;
    if(remote && (new URL(response.url).origin!==S.bootstrapLimits?.boss_origin ||
        ![200,206].includes(response.status))){
      await response.body?.cancel().catch(()=>{});
      throw new Error("预览地址不可用，请重新打开或下载文件");
    }
    const empty=!remote && response.status===416 && response.headers.get("Content-Range")==="bytes */0";
    if(!response.ok && !empty)throw await responseError(response);
    if(!empty && ![200,206].includes(response.status))throw new Error("预览回执无效，请重新打开");
    const bytes=new Uint8Array(65536);let size=0,overflow=false;
    if(!empty){
      reader=response.body.getReader();
      while(size<65536){
        const {value,done}=await reader.read();if(done)break;
        const part=value.subarray(0,65536-size);bytes.set(part,size);size+=part.length;
        if(part.length<value.length){overflow=true;break;}
      }
    }
    const length=response.headers.get("Content-Length");
    if(!empty && length!==null && size!==Math.min(Number(length),65536))
      throw new Error("预览内容不完整，请重新打开或下载文件");
    preview.text=new TextDecoder().decode(bytes.subarray(0,size));
    preview.truncated=overflow || size===65536 || Number(response.headers.get("Content-Range")?.split("/").at(-1))>65536;
  } catch(error) {
    preview.error=controller.signal.aborted ? "预览读取超时或已关闭，请重新打开" :
      reader ? "预览内容读取中断，请重新打开或下载文件" : error.message;
  } finally {
    clearTimeout(timer);if(reader)await reader.cancel().catch(()=>{});
    if(S.textPreviewAbort===controller)S.textPreviewAbort=null;
  }
  if(S.modal===preview)renderLayer();
}

function originMessageId(tab, turnId) {
  return tab.turnOrigins.get(turnId) || turnId;
}

function renderChatStream(preserveScroll = false) {
  const chat = $("#chat");
  const tab = activeTab();
  if (!chat) return;
  if (!tab) { chat.replaceChildren(); return; }

  const prevScroll = chat.scrollTop;
  const nearBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 64;
  S.liveAssistantEl = null;
  S.liveAssistantItem = null;

  const visibleHistory=tab.historyView?.history || tab.history;
  const historyStatus = tab.historyPending
    ? '<div class="message-status" role="status"><i class="spin" aria-hidden="true"></i>正在加载对话记录</div>'
    : "";
  if (!visibleHistory.length && !tab.pendingGates.length && !S.activeJobs.some((j) => j.status === "running")) {
    chat.innerHTML = historyStatus || renderEmptyWelcome(tab);
    return;
  }

  const older=tab.historyView ? tab.historyView.more : tab.historyHasEarlier;
  const parts = [(older || tab.historyView) ? `<div id="history-pagination" class="line list-pages">${older ? B("historyOlder",tab.historyPageLoading?"加载中…":"更早消息","chip","","",tab.historyPageLoading?"disabled":"") : ""}
    ${tab.historyView ? B("historyNewer","稍后消息","chip")+B("historyLatest","回到最新消息","chip") : ""}</div>` : ""];
  const liveStatuses = historyStatus ? [historyStatus] : [];
  let hasRunningMessage = false;
  const pageCards = new Set(visibleHistory.filter(it => it.kind === 'interaction').map(it => it.gateId));
  const renderedCards = new Set();
  const displayedGates = new Set();
  const renderGate = (req) => {
    displayedGates.add(req.id);
    parts.push(`<div class="entry" id="entry-gate-${esc(req.id)}">${renderGateCardHtml(req, tab)}</div>`);
  };
  visibleHistory.forEach((it, idx) => {
    if (it.kind === "user") {
      const atts = (it.attachments || []).map(renderChatAttachment).join("");
      parts.push(`<div class="entry" id="entry-${esc(it.id || idx)}"><div class="user-bubble"><div class="chat-markdown">${renderMd(it.text)}</div>${atts}</div></div>`);
      if (it.queued && !it.delivery) liveStatuses.push('<div class="message-status" role="status">正在排队</div>');
      const status = renderMessageStatus(it, tab.liveSyncError, tab.runningTurn);
      if (it.delivery === "running" && it.activeTurnId === tab.runningTurn) hasRunningMessage = true;
      if (status) (["sending", "queued", "running"].includes(it.delivery) ? liveStatuses : parts).push(status);
    } else if (it.kind === "approval_gate") {
      const req = tab.pendingGates.find((gate) => gate.id === it.approvalId);
      if (req) renderGate(req);
    } else if (it.kind === 'interaction') {
      const cards = tab.historyView?.interactions || tab.interactions;
      const card = cards.get(it.gateId);
      if (!card || renderedCards.has(card.id)) return;
      const ids = card.member_ids;
      const members = card.question_group && Array.isArray(ids) && ids.length <= 4 && ids.includes(card.id)
        ? [...new Set(ids)].filter(id => pageCards.has(id) && !renderedCards.has(id))
          .map(id => cards.get(id)).filter(c => c?.question_group === card.question_group &&
            JSON.stringify(c.member_ids) === JSON.stringify(ids))
        : [card];
      const html = members.map(c => {
        renderedCards.add(c.id);
        return `<div class="entry" id="entry-interaction-${esc(c.id)}">${renderInteractionCard(tab,c,!!tab.historyView)}</div>`;
      }).join("");
      // Anchor the strip to its first card even before a second question
      // arrives. Adding the navigator must not detach an active textarea.
      if (members.length === 1 && !['clarify_choice','reference_select','catalog_assets','style_select'].includes(card.gate_type)) {
        parts.push(html);
        return;
      }
      const grouped = members.length > 1;
      const navigation = grouped ? members.map(c => {
        const draft = tab.interactionDrafts.get(c.id);
        const state = c.status === 'pending' ? (draft?.sending ? '提交中' : draft?.pending ? '待核对' : '待答') :
          ({refreshing:'换选中',answered:'已答',declined:'已跳过'}[c.status] || '已结束');
        const label = '问题 ' + (ids.indexOf(c.id) + 1) + ' · ' + state;
        return B('interactionJump', label, 'chip', c.id, label + ' ' + c.title,
          `aria-controls="entry-interaction-${esc(c.id)}" data-question-state="${esc(c.status)}"`);
      }).join('') : '';
      parts.push(`<div class="entry interaction-group" id="questions-${esc(members[0].id)}">${grouped ?
        '<nav class="interaction-jumps" aria-label="切换问题，每题单独提交">'+navigation+'</nav>' : ''}<div data-render-key="cards" ${grouped ?
          'class="interaction-strip" tabindex="0" role="group" aria-label="同组问题，左右方向键切换"' : ''}>${html}</div></div>`);
    } else if (it.kind === "assistant") {
      const continued = visibleHistory[idx - 1]?.kind === "assistant";
      const thinkHtml = it.thinking
        ? `<details class="thinking-box"><summary>${tab.busy && idx === visibleHistory.length - 1 && !it.text ? "思考中…" : "思考过程（展开）"}</summary><div class="thinking-body">${esc(it.thinking)}</div></details>`
        : "";
      parts.push(
        `<div class="entry${continued ? ' director-continuation' : ''}" id="entry-${esc(it.id || idx)}" data-ast-idx="${idx}"><div class="director-says">${continued ? '' : `<span class="director-icon">${I("film")}</span>`}<div class="director-body">${continued ? '' : '<small>主导演</small>'}${thinkHtml}<div class="chat-markdown">${renderMd(it.text || "")}</div>${(it.attachments || []).map(renderChatAttachment).join("")}</div></div></div>`,
      );
    } else if (it.kind === "system") {
      parts.push(`<div class="entry" id="entry-${esc(it.id || idx)}"><div class="system-pill">${esc(it.text)}</div></div>`);
    } else if (it.kind === "tool") {
      const label = TOOL_LABELS[it.toolName] || it.toolName;
      const elapsed = it.status === "running" && it.startedAt ? ` · ${fmtClock((Date.now() - it.startedAt) / 1000)}` : it.durationMs != null ? ` · ${(it.durationMs / 1000).toFixed(1)}s` : "";
      const prog = it.status === "running" && it.progressText ? ` · ${it.progressText.slice(0, 32)}` : "";
      const iconHtml = it.status === "running" ? '<i class="spin"></i>' : it.status === "error" ? I("close") : I("check");
      const detailTxt =
        it.status === "running" && it.progressLog?.length
          ? it.progressLog.join("\n")
          : it.result
            ? JSON.stringify(it.result, null, 2).slice(0, 1200)
            : "";
      parts.push(
        `<div class="entry" id="entry-tool-${esc(it.toolCallId || it.id || idx)}"><details class="tool-line ${esc(it.status || "done")}" data-tool-id="${esc(it.toolCallId || "")}"><summary>${iconHtml}<span class="tool-sum">${esc(label + elapsed + prog)}</span></summary>${detailTxt ? `<pre>${esc(detailTxt)}</pre>` : ""}</details></div>`,
      );
    } else if (it.kind === "plan_card") {
      parts.push(`<div class="entry" id="entry-${esc(it.id || idx)}">${renderPlanCardHtml(it, tab)}</div>`);
    } else if (it.kind === "media") {
      parts.push(`<div class="entry" id="entry-${esc(it.id)}">${renderMediaCardHtml(it)}</div>`);
    } else if (it.kind === "qc_report") {
      parts.push(`<div class="entry" id="entry-${esc(it.id || idx)}">${renderQcCardHtml(it)}</div>`);
    } else if (it.kind === "receipt") {
      parts.push(`<div class="entry" id="entry-${esc(it.id || idx)}">${renderReceiptHtml(it)}</div>`);
      const submission = (tab.historyView?.generationSubmissions || tab.generationSubmissions).get(it.approvalId);
      if (submission?.finished) parts.push(renderGenerationSubmission(submission));
    }
  });

  for (const req of tab.pendingGates) {
    if (!displayedGates.has(req.id)) renderGate(req);
  }

  if (tab.runningTurn && !hasRunningMessage) {
    const clock=tab.turnStageAt && !tab.turnStageDone ? `<small> · 本步骤已用 <span data-progress-since="${esc(tab.turnStageAt)}">${fmtClock((Date.now()-tab.turnStageAt)/1000)}</span></small>` : '';
    const replied = tab.history.some(it => it.kind === "assistant" && it.turnId === tab.runningTurn);
    const stage = replied ? "已回复 · " + (tab.turnStage && !tab.turnStageDone ? tab.turnStage : "仍在处理后续步骤") : tab.turnStage || "正在处理你的要求";
    liveStatuses.push(`<div class="message-status" role="status">${replied ? "" : '<i class="spin" aria-hidden="true"></i>'}<span>${esc(stage)}<small> · ${taskClock({processing_started_at:tab.processingStartedAt,queue_wait_ms:tab.queueWaitMs})}</small>${clock}</span></div>`);
  }
  for (const submission of tab.generationSubmissions.values()) {
    if (!submission.finished) liveStatuses.push(renderGenerationSubmission(submission));
  }
  for (const item of tab.followupWaits.values()) liveStatuses.push(renderFollowupWait(item, tab.liveSyncError ? null : tab.runningTurn));
  const jobStatuses = renderProgressCardsHtml(tab, [...tab.jobs.values()]);
  if (jobStatuses) liveStatuses.push(jobStatuses);
  if (liveStatuses.length) parts.push(`<div id="chat-active-status">${liveStatuses.join("")}</div>`);

  patchChat(chat, parts.join(""));

  // Rebind live assistant reference if currently streaming
  if (!tab.historyView && tab.busy && tab.history.length && tab.history.at(-1)?.kind === "assistant") {
    const lastIdx = tab.history.length - 1;
    S.liveAssistantItem = tab.history[lastIdx];
    S.liveAssistantEl = $(`[data-ast-idx="${lastIdx}"]`, chat);
  }

  if (S.pendingScrollBottom) {
    chat.scrollTop = chat.scrollHeight;
    S.pendingScrollBottom = false;
  } else if (preserveScroll) {
    chat.scrollTop = prevScroll;
  } else if (nearBottom) {
    chat.scrollTop = chat.scrollHeight;
  } else {
    chat.scrollTop = prevScroll;
  }
}

function patchChat(chat, markup) {
  patchMarkup(chat,markup);
}

function renderNodeKey(node) {
  if (node.nodeType!==Node.ELEMENT_NODE) return '';
  if (node.id) return node.tagName+'#'+node.id;
  if (node.matches('img,video,audio')) return node.tagName+':'+(node.getAttribute('src')||'');
  for (const key of ['data-render-key','data-live-job','data-generation-submission','data-job-card','data-tool-id']) {
    if (node.hasAttribute(key)) return node.tagName+':'+key+':'+node.getAttribute(key);
  }
  if (node.hasAttribute('data-a')) return node.tagName+':action:'+node.getAttribute('data-a')+':'+(node.getAttribute('data-v')||'');
  return node.classList.length ? node.tagName+':class:'+node.classList[0] : '';
}

function patchMarkup(host, markup) {
  const desired = document.createElement("template");
  desired.innerHTML = markup;
  patchRenderChildren(host,desired.content);
}

function releasePlayback(node) {
  const players = node.matches?.("audio,video") ? [node] : node.querySelectorAll?.("audio,video") || [];
  for (const player of players) {
    player.pause();
    player.removeAttribute("src");
    player.querySelectorAll("source").forEach(source => source.remove());
    player.load();
  }
}

function patchRenderChildren(host, desired) {
  const original=Array.from(host.childNodes),used=new Set();
  let cursor=host.firstChild;
  for (const next of Array.from(desired.childNodes)) {
    const key=renderNodeKey(next);
    const match=node=>!used.has(node)&&node.nodeType===next.nodeType&&node.nodeName===next.nodeName&&renderNodeKey(node)===key;
    let current=cursor && match(cursor) ? cursor : original.find(match);
    if (!current) {
      current=next;host.insertBefore(current,cursor);
    } else {
      // Keep an existing image/decoder connected on ordinary state updates.
      if (current!==cursor) host.insertBefore(current,cursor);
      if (!current.isEqualNode(next)) {
        if (current.nodeType===Node.TEXT_NODE || current.nodeType===Node.COMMENT_NODE) current.nodeValue=next.nodeValue;
        else {
          for (const attr of Array.from(current.attributes)) {
            if (current.tagName==='DETAILS' && attr.name==='open') continue;
            if (!next.hasAttribute(attr.name)) current.removeAttribute(attr.name);
          }
          for (const attr of Array.from(next.attributes)) {
            if (current.tagName==='DETAILS' && attr.name==='open') continue;
            if (current.getAttribute(attr.name)!==attr.value) current.setAttribute(attr.name,attr.value);
          }
          if (!current.matches('img,video,audio')) patchRenderChildren(current,next);
        }
      }
    }
    used.add(current);cursor=current.nextSibling;
  }
  for (const node of original) if (!used.has(node)) { releasePlayback(node); node.remove(); }
}

/* ─── Render: Bottom Composer (#compose) ─────────────────────────────────── */
function renderComposer() {
  const host = $("#compose");
  const tab = activeTab();
  if (!host) return;
  if (!tab) { host.replaceChildren(); return; }

  const blocked = tab.uploading || tab.uploadQueue?.length;

  const beltChips = [
    ...S.stagedUploads.map((u, idx) => {
      const src = u.kind === "image" ? resolveImgSrc(u, 64) : "";
      return B("removeUpload", (src ? `<img src="${esc(src)}" alt="">` : I("photo")) + esc((u.filename || "素材").slice(0, 16)) + I("close"), "ref", idx);
    }),
    ...S.citedRefs.map((r, idx) => {
      const src = r.thumbPath ? resolveImgSrc({ local_path: r.thumbPath }, 64) : "";
      const label = (src ? `<img src="${esc(src)}" alt="">` : I("link")) + `@${esc(r.label.slice(0, 16))}`;
      return `<span class="ref">${B("previewCite",label,"ref-action",idx,"预览 "+r.label)}${B("removeCite",I("close"),"ref-action",idx,"移除 "+r.label)}</span>`;
    }),
  ].join("");

  const attachmentCount = S.stagedUploads.length + (tab.uploadQueue?.length || 0) + S.citedRefs.filter((ref) => ref.asset_id).length;
  const refBarHtml = S.refMode
    ? `<div class="reference-bar">
        <label class="local-ref">${I("photo")}本地文件<input class="sr" type="file" id="file-picker" multiple ${blocked ? "disabled" : ""}></label>
        <span class="micro" aria-label="附件数量">${attachmentCount}/${S.maxInputFiles}</span>
        ${B("openCatalog", I("layers") + "素材参考", "ref-bar-btn")}
        <span style="flex:1"></span>
        ${B("toggleRefBar", I("close"), "ref-close", "", "收起")}
      </div>`
    : `<input class="sr" type="file" id="file-picker" multiple ${blocked ? "disabled" : ""}>`;

  const attachBtn = B(
    "toggleRefBar",
    `<span class="attachment-window" aria-hidden="true"><span class="attachment-strip">${I("gallery")}${I("chain")}</span></span>`,
    "attachment-button",
    "",
    "上传参考素材或浏览角色库",
    `aria-expanded="${Boolean(S.refMode)}"`,
  );

  const placeholder = tab.busy
    ? (tab.turnStage || "导演处理中") + "，可随时插话补充…"
    : tab.view
      ? "说说想怎么改，或附参考图…"
      : "描述你想拍的视频创意，或拖入参考图 / 参考片…";
  const activeTaskCount = tab.jobs.size + [...tab.generationSubmissions.values()].filter((item) => !item.finished).length;
  const taskLink = activeTaskCount ? B("showActiveTask", `查看任务 · ${activeTaskCount}`, "ref-bar-btn active-task-link") : "";
  const trialLink = tab.latestTrialResult ? B("showLatestTrial", "查看最新试拍", "ref-bar-btn active-task-link") : "";

  const filesLink = S.mode === "live" ? B("openConversationFiles", I("folder") + "对话文件", "ref-bar-btn active-task-link") : "";
  const ready = S.stagedUploads.length && !blocked
    ? '<div class="upload-ready" role="status">已上传，点击发送后小白才能收到</div>' : "";
  patchMarkup(host, `${taskLink}${trialLink}${filesLink}${beltChips ? `<div class="refbelt">${beltChips}</div>` : ""}${uploadRows(tab)}${ready}${refBarHtml}
    <form id="message">
      ${attachBtn}
      <textarea id="text" rows="1" placeholder="${esc(placeholder)}" aria-label="对导演说">${esc(S.inputText)}</textarea>
      ${tab.runningTurn ? B("stopReply", I("stop"), "send", tab.runningTurn, "停止回复",
          tab.stoppingTurn === tab.runningTurn ? "disabled" : "") : ""}
      <button type="submit" class="send" aria-label="发送" ${blocked ? "disabled" : ""}>${I("send")}</button>
    </form>`);

  const ta = $("#text", host);
  if (ta && ta.value !== S.inputText) ta.value = S.inputText;
}

/* ─── Render: Modal / Drawer Layer (#layer) ──────────────────────────────── */
function wrapSheet(title, body, tall = false) {
  return `<div class="shade" data-a="closeLayer"></div>
    <section class="sheet${tall ? " tall" : ""}" role="dialog" aria-label="${esc(title)}">
      <i class="handle"></i>
      <header><h2>${esc(title)}</h2>${B("closeLayer", I("close"), "icon", "", "关闭")}</header>
      <div class="sheet-scroll">${body}</div>
    </section>`;
}

function pageControls(info, action) {
  if (!info || !(info.page > 1 || info.has_more)) return "";
  return `<div class="line list-pages">${B(action, "上一页", "chip", info.page-1, "", info.page<=1 ? "disabled" : "")}
    <span>第 ${Number(info.page)} 页</span>${B(action, "下一页", "chip", info.page+1, "", !info.has_more ? "disabled" : "")}</div>`;
}

function hasUploadDraft(tab) {
  return tab.uploadQueue?.length || tab.stagedUploads.length ||
    [...tab.interactionDrafts.values()].some(draft => draft.uploadQueue?.length);
}

function conversationTab(row) {
  const tab = createTab({id: row.id, title: row.title, runId: row.active_run_id,
    historyPending: true, readyDot: Number(row.media_seq) > 0});
  try { tab.inputText = localStorage.getItem("xiaobai:draft:" + tab.id) || ""; }
  catch { /* local storage may be disabled */ }
  return tab;
}

function mergeConversationPage(result) {
  const old = new Map(S.tabs.map(tab => [tab.id,tab])), current = activeTab();
  S.conversationPaging = result;
  if(result.page===1)S.conversationCursors={1:''};
  if(result.next_cursor)S.conversationCursors={...S.conversationCursors,[result.page+1]:result.next_cursor};
  S.conversationPageIds = result.items.map(row => row.id);
  S.tabs = result.items.map(row => old.get(row.id) || conversationTab(row));
  for(const tab of old.values())if((tab===current || hasUploadDraft(tab) || tab.history.some(item=>['sending','waiting'].includes(item.delivery)))&&!S.tabs.some(value=>value.id===tab.id))S.tabs.push(tab);
  for (const row of result.items) {
    const tab = S.tabs.find(tab => tab.id===row.id);
    tab.title=row.title;tab.readyDot=tab.id!==S.activeTabId && Number(row.media_seq)>tab.cursor;
  }
}

async function loadConversationPage(page=1) {
  const request=S.conversationRequest=Symbol();
  try {
    const result=await BackendAdapter.listConversations(page);
    if (S.conversationRequest!==request) return;
    mergeConversationPage(result);S.listSyncError=null;
    hydrateHomepageProjects();renderTopTabs();renderHeaderBar();
    if (S.modal?.type==='projects') renderLayer();
  } catch(error) {
    if (S.conversationRequest !== request) return;
    S.listSyncError=error.message;showToast(error.message);renderHeaderBar();
  }
}

async function loadPresetPage(page=1) {
  try {
    const result=await BackendAdapter.listPresets(page);
    S.presetPaging=result;S.presets=result.items;
    renderPlanNotebook();
  } catch(error) {showToast(error.message);}
}

function renderLayer() {
  if (S.creditAbort && S.modal?.abort !== S.creditAbort) {
    S.creditAbort.abort();
    S.creditAbort = null;
  }
  if(S.textPreviewAbort && S.modal?.abort!==S.textPreviewAbort){S.textPreviewAbort.abort();S.textPreviewAbort=null;}
  const host = $("#layer");
  if (!host) return;
  if (S.modal?.type !== "preview") releasePlayback(host);
  if (!S.modal) {
    host.innerHTML = "";
    return;
  }

  const m = S.modal;
  const tab = activeTab();
  const view = tab?.view;

  if (m.type === 'credits') {
    CreditPanel.mount(host, m);
    return;
  }
  if (m.type === 'agentSettings') {
    AgentSettingsUI.mount(host, m.cid);
    return;
  }

  if (m.type === "diagnostics") {
    host.innerHTML = wrapSheet("请手动复制排查信息",
      `<textarea readonly rows="4" aria-label="排查信息">${esc(m.text)}</textarea>`);
    host.querySelector("textarea").select();
    return;
  }

  if (m.type === "textAttachment") {
    host.innerHTML = wrapSheet(m.filename, downloadLink(m.url, m.filename) + (m.error
      ? `<p class="lead">${esc(m.error)}</p>`
      : m.text === undefined ? '<p class="lead">正在载入预览…</p>'
      : `${m.truncated ? '<p class="micro">显示文件的前 64 KB</p>' : ""}
         ${/\.(md|markdown)$/i.test(m.filename) ? `<div class="chat-markdown">${renderMd(m.text)}</div>` : `<pre class="chat-text-preview">${esc(m.text)}</pre>`}`), true);
    return;
  }

  if (m.type === "conversationFiles") {
    const row = (name, size, url, reference) => `<div class="file-line conversation-file">
      <span title="${esc(name)}">${esc(name)} <small>${esc(size.toLocaleString("zh-CN"))} B</small></span>
      ${downloadLink(url, name)}${B("openFileTransfer", "外传", "chip", reference)}</div>`;
    const files = m.files;
    const content = m.error
      ? `<p role="alert">${esc(m.error)}</p>${B("openConversationFiles", "重试", "chip")}`
      : !files ? '<p role="status">正在读取文件清单…</p>'
      : `${B("openFileTransfer", "从链接导入", "chip")}
         <h3>附件与媒体产物</h3>${files.assets.map((file, i) => row(file.name, file.size_bytes, attachmentView(file, m.cid).url, "assets:" + i)).join("") || "<p class='micro'>暂无文件</p>"}
         <h3>工作区文件</h3>${files.workspace.map((file, i) => row(file.path, file.size_bytes, mediaUrl("workspace:" + file.path, m.cid), "workspace:" + i)).join("") || "<p class='micro'>暂无文件</p>"}${pageControls(files,"fileListPage")}`;
    host.innerHTML = wrapSheet("对话文件", content, true);
    return;
  }

  if (m.type === "fileTransfer") {
    const title = m.file ? "外传文件" : "从链接导入";
    const fields = `<label class="field">${m.file ? "HTTPS PUT 上传链接" : "HTTPS 下载链接"}
      <input id="transfer-url" type="url" autocomplete="off" value="${esc(m.url || "")}" ${m.pending ? "disabled" : ""}>
      </label>${m.file ? `<p>${esc(m.file.name || m.file.path)}</p>` : `<label class="field">文件名（可选）
      <input id="transfer-name" maxlength="140" value="${esc(m.name || "")}" ${m.pending ? "disabled" : ""}></label>`}`;
    host.innerHTML = wrapSheet(title, `${fields}${m.error ? `<p role="alert">${esc(m.error)}</p>` : ""}
      ${B("submitFileTransfer", m.pending ? "传输中…" : title, "chip", "", "", m.pending ? "disabled" : "")}`);
    return;
  }

  if (m.type === "cloud") {
    const ov = view?.overview || {};
    const arts = view?.artifacts || [];
    const folders = [
      ["characters", "01_角色设定（单图锁定）", 2],
      ["refs", "02_参考图与原片抽帧", 3],
      ["shots", "03_分镜视频", 4],
      ["scripts", "剧本", 1],
      ["audio", "音频", 2],
      ["qc", "04_检查记录", 1],
      ["outputs", "05_成片交付", 5],
      ["archive", "历史旧版（可恢复）", 6],
    ];
    const decGrid = `<div class="decision-grid">
      <div class="decision-box"><small>画幅</small><b>${esc(ov.aspect_ratio || "16:9")}</b></div>
      <div class="decision-box"><small>清晰度</small><b>${esc(ov.resolution || "720p")}</b></div>
      <div class="decision-box"><small>总镜数</small><b>${ov.total_shots ?? 0} 镜 · ${Math.round(ov.active_duration_sec || 0)}s</b></div>
    </div>`;

    const folderList = folders
      .map(([fk, label, hueIdx]) => {
        const items = arts.filter((a) => a.folder === fk);
        const isOpen = S.folderOpen === fk;
        const inner = isOpen
          ? items.length
            ? `<div class="file-list ${S.cloudGrid ? "tiles" : ""}">${items
                .map((a) => {
                  const face = artifactThumbnail(a) || paperMark();
                  const sub = a.qc_verdict ? VERDICT_LABEL[a.qc_verdict] : a.sub || a.status || "";
                  return `<div class="file-line">${B("previewArtifact", `${face}<span><b>${esc(a.label)}</b><small>${esc(sub)}</small></span>`, "file-face", a.id)}${B("citeArtifact", I("link"), "icon", a.id, "引用到对话")}</div>`;
                })
                .join("")}</div>`
            : '<p class="micro">这里还没有文件</p>'
          : "";
        return `<section class="folder">${B("toggleFolder", `${folderIcon(hueIdx)}<b>${esc(label)}</b><small>${items.length}</small>${I(isOpen ? "down" : "right")}`, "folder-head", fk)}${inner}</section>`;
      })
      .join("");

    host.innerHTML = wrapSheet(
      "拍片档案",
      `<div class="line faint"><span>${esc(ov.title || tab?.title || "当前创作")}</span><b>${esc(tab?.phase || "PLAN")} 阶段</b></div>
       ${decGrid}
       <div class="line mt"><h3>项目文件</h3>${B("openConversationFiles", "全部文件", "chip")}${B("toggleCloudGrid", I(S.cloudGrid ? "menu" : "grid"), "icon", "", S.cloudGrid ? "切换列表" : "切换网格")}</div>
       ${folderList}`,
      true,
    );
    return;
  }

  if (m.type === "preview") {
    const a = m.artifact || {};
    const takes = Array.isArray(a.takes) ? a.takes : [];
    const activeIdx = a.active_take_index ?? (takes.length ? takes.length - 1 : 0);
    const shownIdx = m.takeIdx != null && takes[m.takeIdx] ? m.takeIdx : activeIdx;
    const shownTake = takes[shownIdx] || null;
    const mediaObj = shownTake ? { local_path: shownTake.local_path, url: shownTake.result_url } : a;
    const src = resolveMediaSrc(mediaObj);
    const bust = src;
    const isShot = String(a.id || "").startsWith("shot:") || a.target_kind === "shot";
    const isDesign = String(a.id || "").startsWith("design:") || a.target_kind === "design";
    const isArchived = a.folder === "archive";
    const takeHistory = shownTake || a.take_history || null;
    const takePrompt = takeHistory?.submitted_prompt ?? takeHistory?.prompt;
    const qc = a.qc_report || null;

    const takesHtml =
      takes.length > 1
        ? `<div class="takes-row"><small>版本：</small>${takes
            .map((tk, idx) => B("switchPreviewTake", `v${tk.version || idx + 1}${idx === activeIdx ? "·当前" : ""}`, `take-chip${idx === shownIdx ? " on" : ""}`, idx))
            .join("")}${shownIdx !== activeIdx ? B("restoreTake", "恢复为当前", "mini-pill-btn solid", shownIdx) : ""}</div>`
        : "";

    patchMarkup(host, `<div class="fullpreview" role="dialog" aria-label="${esc(a.label || "素材预览")}">
      <header>
        ${B("openCloud", `${folderIcon(0)}档案`, "assist")}
        <b style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:center">${esc(a.label || "预览")}</b>
        ${B("closeLayer", I("close"), "icon", "", "关闭")}
      </header>
      <div class="preview-media">
        ${
          src
            ? (a.kind === "video" || a.kind === "audio")
              ? a.kind === "video" ? renderVideoPlayer(bust, {autoplay:true}) : `<audio controls autoplay src="${esc(bust)}"></audio>`
              : `<img src="${esc(bust)}" alt="${esc(a.label || "")}" referrerpolicy="no-referrer">`
            : `<p class="micro">该素材尚未生成文件（${esc(a.status || "待生成")}）</p>`
        }
      </div>
      <div class="preview-tools">
        <p class="attachment-error" role="status" ${m.mediaError ? '' : 'hidden'}>${esc(m.mediaError || '')}</p>
        ${takesHtml}
        <div class="cast" style="margin-top:8px">
          ${m.readOnly ? "" : B("citeCurrentPreview", I("link") + "引用到对话", "chip")}
          ${(isShot || isDesign) && a.target_id ? B("retakeCurrentPreview", I("redo") + (isShot ? "重拍这镜" : "重画此图"), "chip") : ""}
          ${isShot && a.target_id && src ? B("runVideoReadPreview", I("film") + "定向审片", "chip") : ""}
          ${isArchived && a.target_id != null && a.take_index != null ? B("restoreArchivedPreview", "恢复此旧版", "chip") : ""}
          ${downloadLink(src, a.label)}
        </div>
        ${
          qc
            ? `<details open><summary>审片记录 · ${esc(VERDICT_LABEL[qc.verdict] || qc.verdict)}</summary><p>${esc(qc.summary || "")}</p></details>`
            : ""
        }
        ${shownIdx === activeIdx ? renderL0Audit(a.l0_tech_audit) : ""}
        ${takeHistory ? `<details class="take-input-history"><summary>本版本生成记录</summary><p>生成模型：${esc(takeHistory.model || "原记录未保留")}</p><p>${takePrompt ? esc(takePrompt) : "原记录未保留生成提示词"}</p>${takeHistory.submitted_prompt && takeHistory.prompt && takeHistory.prompt !== takeHistory.submitted_prompt ? `<details><summary>分镜提示词</summary><p>${esc(takeHistory.prompt)}</p></details>` : ""}</details>` :
          a.visual || a.dialogue || a.prompt ? `<details><summary>画面与设定说明</summary><p>${esc([a.visual, a.dialogue ? `台词：「${a.dialogue}」` : "", a.prompt].filter(Boolean).join("\n\n"))}</p></details>` : ""}
      </div>
    </div>`);
    return;
  }

  if (m.type === "catalog") {
    const q = S.catalogQuery.trim().toLowerCase();
    const match = (it) =>
      S.mode === "live" || !q || [it.title, ...(it.aliases || []), it.summary || "", it.visual_domain || ""].join(" ").toLowerCase().includes(q);
    let chars = S.catalogCharacters.filter(match);
    let bps = S.catalogBlueprints.filter(match);
    if (S.catalogFilter === "with_audio") {
      chars = chars.filter((c) => Boolean(c.has_audio || c.has_local_audio));
      bps = [];
    }
    const showC = S.catalogFilter !== "blueprint";
    const showB = S.catalogFilter === "all" || S.catalogFilter === "blueprint";

    const renderList = (arr) =>
      arr
        .map((it) => {
          const shortN = String(it.title || "").replace(/[（(].*$/, "").trim() || it.title;
          const src = resolveImgSrc({ local_path: it.preview_local, url: it.preview_url }, 96, null);
          return `<div class="catalog-item">
            <div class="catalog-avatar">${src ? `<img src="${esc(src)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : esc(shortN.slice(0, 2))}</div>
            <div class="catalog-info">
              <b>${esc(it.title)}</b>
              <small>${esc([it.has_audio || it.has_local_audio ? "含干声" : "", it.visual_domain, it.summary].filter(Boolean).join(" · "))}</small>
            </div>
            ${B("useCatalogItem", "+ 用到对话", "mini-pill-btn", `${it.entity_type}|${encodeURIComponent(it.id || it.entity_id || it.title)}`)}
          </div>`;
        })
        .join("");

    const listBody =
      !S.catalogLoaded
        ? '<p class="micro">正在加载角色与参考方案…</p>'
        : (showC && chars.length ? `<div class="model-group-label">角色 &amp; 小队（${chars.length}）</div><div class="catalog-list">${renderList(chars)}</div>` : "") +
            (showB && bps.length ? `<div class="model-group-label">参考方案（${bps.length}）</div><div class="catalog-list">${renderList(bps)}</div>` : "") ||
          '<p class="micro">没有匹配项，可直接去对话描述任何创意。</p>';

    host.innerHTML = wrapSheet(
      "素材参考",
      `<input class="sheet-search" id="cat-search-input" value="${esc(S.catalogQuery)}" placeholder="搜索角色、小队或参考方案…">
       <div class="filter-bar">
         ${B("setCatFilter", "全部", S.catalogFilter === "all" ? "on" : "", "all")}
         ${B("setCatFilter", "角色", S.catalogFilter === "character" ? "on" : "", "character")}
         ${B("setCatFilter", "参考方案", S.catalogFilter === "blueprint" ? "on" : "", "blueprint")}
         ${B("setCatFilter", "含干声", S.catalogFilter === "with_audio" ? "on" : "", "with_audio")}
       </div>
       <div id="cat-results">${listBody}</div>${pageControls(S.catalogPaging,"catalogListPage")}`,
      true,
    );
    return;
  }

  if (m.type === "projects") {
    const deleteId = m.remove || null;
    const tabsList = S.tabs.filter(t => t.id === deleteId || !S.conversationPageIds || S.conversationPageIds.includes(t.id))
      .map((t) => {
        if (deleteId === t.id) {
          return `<div class="delete-line"><span>确认清空 / 移除「${esc(t.title)}」？</span>${B("cancelDeleteTab", "取消")}${B("confirmDeleteTab", "确认", "remove-chat", t.id)}</div>`;
        }
        return `<div class="manage-chat">${B("switchTabAndClose", `${t.id === tab?.id ? I("check") : I("film")}<span style="flex:1">${esc(t.title)}</span><small>${esc(t.phase)}</small>${I("right")}`, "listbtn", t.id)}${B("copyDiagnostics", I("link"), "icon", t.id, "复制排查信息")}${B("askDeleteTab", I("trash"), "icon", t.id, "删除")}</div>`;
      })
      .join("");

    const runsList =
      S.runs.length > 0
        ? `<div class="model-group-label">历史创作方案（${S.runs.length}）</div>` +
          S.runs
            .map((r) =>
              B(
                "loadHistoryRun",
                `${I("film")}<span style="flex:1">${esc(r.blueprint_title || r.run_id)}</span><small>${esc(r.phase || "")}</small>${I("right")}`,
                "listbtn",
                r.run_id,
              ),
            )
            .join("")
        : "";

    host.innerHTML = wrapSheet(
      "对话与方案",
      `${tabsList}${pageControls(S.conversationPaging,"conversationListPage")}${runsList}${pageControls(S.runPaging,"runListPage")}<div style="margin-top:12px">${B("newChat", I("plus") + " 新建对话", "primary wide")}</div>`,
      true,
    );
    return;
  }

  if (m.type === "settings") {
    const sandboxOptions = S.sandboxHarnesses || [];
    const sandboxHtml = sandboxOptions.length ? '<div class="model-group-label">后台沙箱 Harness</div>' +
      sandboxOptions.map(option => B("pickSandboxHarness", esc(option.label) + (S.sandboxHarness === option.id ? I("check") : ""),
        "model-row" + (S.sandboxHarness === option.id ? " on" : ""), option.id)).join("") : "";
    const modeInfo =
      S.mode === "live"
        ? `在线模式 · ${S.sseConnected || tab?.liveStatusOk ? "状态已同步" : "正在连接"}`
        : "离线视觉预览模式（未连接 127.0.0.1:3456，可完整交互体验 UI 与方案 A 确认门）";

    host.innerHTML = wrapSheet(
      "连接与工作台",
      `<p class="micro">${esc(modeInfo)}</p><p class="micro">固定导演模型：${esc(S.currentModel || "由服务配置")}</p>
       ${sandboxHtml}
       <div style="margin-top:12px;display:grid;gap:8px">
         ${S.mode === 'live' ? B('openCredits', '我的积分', 'outline wide') : ''}
         ${S.mode === 'live' && tab ? B('openAgentSettings', '模型与创作偏好', 'outline wide') : ''}
         ${B("newChat", I("redo") + " 新建对话", "outline wide")}
         ${tab ? B("copyDiagnostics", "复制排查信息", "outline wide", tab.id) : ""}
         ${tab?.runId ? B("copyChat", "复制当前方案", "outline wide") : ""}
         ${B("logout", "退出登录", "outline wide")}
       </div>`,
      true,
    );
    return;
  }

  if (m.type === "receipt") {
    const rcp = m.receipt || {};
    host.innerHTML = wrapSheet(
      "确认记录",
      `<p class="lead"><b>${esc(rcp.title || "方案确认")}</b></p>
       <p class="micro">${esc(rcp.summary || "")}</p>
       ${rcp.detail ? `<p class="read">${esc(rcp.detail)}</p>` : ""}
       <div style="margin-top:12px">${B("openCloud", folderIcon(0) + "查看拍片档案", "outline wide")}</div>`,
    );
  }
}

function renderStudio() {
  renderHeaderBar();
  renderTopTabs();
  renderPlanNotebook();
  renderArchiveStrip();
  renderChatStream();
  renderComposer();
  renderLayer();
  S.lastRenderedTabId = activeTab()?.id || null;
}

/* ─── Homepage Hydration & Interaction ───────────────────────────────────── */
function syncTabsFromServerConversations(conversations, activeConv) {
  if (!Array.isArray(conversations) || !conversations.length) return;
  const oldById = new Map(S.tabs.map((t) => [t.id, t]));
  S.tabs = conversations.map((c) => {
    const cid = c.conversation_id || c.id;
    const prev = oldById.get(cid);
    return createTab({
      ...(prev || {}),
      id: cid,
      title: c.title || prev?.title || "新对话",
      runId: c.active_run_id || prev?.runId || null,
      phase: c.phase || prev?.phase || "PLAN",
      messageCount: c.message_count ?? prev?.messageCount ?? 0,
      updatedAt: c.updated_at || null,
    });
  });
  const activeId = activeConv?.conversation_id || conversations.find((c) => c.is_active)?.conversation_id || S.tabs[0]?.id;
  if (activeId) S.activeTabId = activeId;
  hydrateHomepageProjects();
}

function hydrateHomepageProjects() {
  const grid = $("._projectGrid_733e29");
  if (!grid || S.mode !== "live") return;
  const fallbackCovers = [HOME_ART.gold, HOME_ART.rail, HOME_ART.sky, HOME_ART.forest].filter(Boolean);

  // Prefer isolated conversations when available, else fallback to runs
  const sourceCards =
    BackendAdapter.supportsConversations && S.tabs.length
      ? S.tabs.slice(0, 4).map((t) => ({
          kind: "conv",
          id: t.id,
          title: t.title || "新对话",
          sub: [t.phase || "PLAN", t.messageCount ? `${t.messageCount} 条对话` : "短片项目"].filter(Boolean).join(" · "),
          coverLocal: t.view?.artifacts?.find?.((a) => a.local_path)?.local_path || null,
        }))
      : S.runs.slice(0, 4).map((r) => ({
          kind: "run",
          id: r.run_id,
          title: r.blueprint_title || r.run_id,
          sub: [r.phase || "方案", r.total_shots ? `${r.total_shots} 镜` : "短片项目"].filter(Boolean).join(" · "),
          coverLocal: r.cover_local || null,
        }));

  if (!sourceCards.length) { grid.replaceChildren(); return; }
  if(!$('#browse-all-projects')) {
    const button=document.createElement('button');button.id='browse-all-projects';button.textContent='浏览全部项目';button.className='header-model-btn';
    button.onclick=()=>{openStudioDialog();void performAction('openProjects');};grid.after(button);
  }
  grid.innerHTML = sourceCards
    .map((item, i) => {
      const cover = item.coverLocal ? thumbUrl(item.coverLocal, 360, item.kind === "conv" ? item.id : activeTab()?.id) : fallbackCovers[i % fallbackCovers.length] || "";
      const dataAttr = item.kind === "conv" ? `data-conv-card="${esc(item.id)}"` : `data-run-card="${esc(item.id)}"`;
      return `<article role="button" tabindex="0" class="group relative border-none cursor-pointer flex flex-col transition-all duration-200 hover:scale-[1.02] text-left p-2.5 gap-2 rounded-2xl backdrop-blur-xs overflow-hidden bg-surface border border-regular h-[224px] _recentProjectCard_733e29" ${dataAttr}>
        <div class="w-full h-[124px] overflow-hidden rounded-xl bg-(--stroke-light) _projectMedia_733e29 ">
          ${cover ? `<img alt="${esc(item.title)}" class="w-full h-full object-cover" src="${esc(cover)}">` : ""}
        </div>
        <div class="_projectCopy_733e29">
          <h3 data-testid="home-project-name">${esc(item.title)}</h3>
          <p>${esc(item.sub)}</p>
        </div>
      </article>`;
    })
    .join("");
}

function openStudioDialog(refresh = true) {
  const dlg = $("#studio");
  if (!dlg) return;
  if (!dlg.open) dlg.showModal();
  if (S.mode === "live") connectLiveSse();
  if (refresh) renderStudio();
}

/* ─── Live Backend SSE & Run Sync ────────────────────────────────────────── */
async function loadRuns(preferRunId = null, page = 1) {
  if (S.mode !== "live") return;
  const tab = activeTab();
  if (!tab) return;
  const request = S.runListRequest = Symbol();
  try {
    const result = await BackendAdapter.listRuns(tab.id, page, S.runCursors?.[page]);
    if (S.runListRequest !== request || activeTab() !== tab) return;
    if (page === 1 || !S.runCursors) S.runCursors = {1: ""};
    if (result.next_cursor) S.runCursors[page + 1] = result.next_cursor;
    S.runPaging=result;S.runs=result.items;
    hydrateHomepageProjects();
    const target = preferRunId || tab.runId || null;
    if (target && S.runs.some((r) => r.run_id === target)) {
      await loadRunView(target, tab);
    }
  } catch (error) {
    if (S.runListRequest !== request || activeTab() !== tab) return;
    showToast(error.name === "TimeoutError" ? "历史方案读取超时，请稍后刷新" : error.message);
  }
}

async function loadRunView(runId, tab = activeTab(), { activate = true } = {}) {
  if (!runId || !tab || !S.tabs.includes(tab)) return;
  if (S.mode === "offline") {
    renderStudio();
    return;
  }
  const request = Symbol();
  tab.runViewRequests.set(runId, request);
  if (activate) tab.viewRequest = request;
  try {
    tab.viewReads ||= new AbortController();
    const view = await BackendAdapter.getRunView(runId, tab.id, tab.viewReads.signal);
    if (tab.runViewRequests.get(runId) !== request) return;
    tab.viewSyncError = null;
    renderHeaderBar();
    tab.runViews.set(runId, view);
    if (!activate || tab.viewRequest !== request) {
      if (activeTab() === tab) renderChatStream();
      return;
    }
    const hadView = Boolean(tab.view);
    tab.runId = runId;
    tab.view = view;
    if (view.overview?.title) tab.title = view.overview.title;
    if (view.phase) tab.phase = view.phase;
    if (view.overview?.editing_preset_id) tab.selectedPresetId = view.overview.editing_preset_id;
    if (activeTab() !== tab) return;
    if (!hadView) S.planArrivedFlag = true;
    renderTopTabs();
    renderPlanNotebook();
    renderArchiveStrip();
    renderChatStream();
  } catch (error) {
    if (tab.runViewRequests.get(runId) !== request) return;
    tab.viewSyncError = error.name === "TimeoutError" ? "读取方案超时，请稍后刷新" : error.message;
    renderHeaderBar();
  }
}

function appendStreamingDelta(kind, delta) {
  const tab = activeTab();
  if (!tab || !delta) return;
  const chat = $("#chat");
  const nearBottom = chat ? chat.scrollHeight - chat.scrollTop - chat.clientHeight < 72 : true;

  if (!S.liveAssistantItem) {
    S.liveAssistantItem = { kind: "assistant", id: uid(), thinking: "", text: "" };
    tab.history.push(S.liveAssistantItem);
    renderChatStream();
    S.liveAssistantEl = $(`[data-ast-idx="${tab.history.length - 1}"]`, chat);
  }

  if (kind === "thinking") {
    S.liveAssistantItem.thinking += delta;
    if (S.liveAssistantEl) {
      let box = $(".thinking-box", S.liveAssistantEl);
      if (!box) {
        box = document.createElement("details");
        box.className = "thinking-box";
        box.innerHTML = '<summary>思考中…</summary><div class="thinking-body"></div>';
        const body = $(".director-body", S.liveAssistantEl);
        body?.insertBefore(box, $(".chat-markdown", body));
      }
      $(".thinking-body", box).textContent = S.liveAssistantItem.thinking;
    }
  } else {
    S.liveAssistantItem.text += delta;
    if (S.liveAssistantEl) {
      const sum = $(".thinking-box summary", S.liveAssistantEl);
      if (sum && sum.textContent.includes("思考中")) sum.textContent = "思考过程（展开）";
      const p = $(".director-body .chat-markdown", S.liveAssistantEl);
      if (p) patchMarkup(p,renderMd(S.liveAssistantItem.text));
    }
  }
  if (chat && nearBottom) chat.scrollTop = chat.scrollHeight;
}

// A proxy may still hold the upstream lease after a client closes its stream.
// Allow one immediate replacement. Keep only close times across same-tab reloads.
const streamCloseKey = 'studio.streamCloses:' + location.pathname;
let recentStreamCloses = [];
let streamStorageAvailable = true;
function streamDrainUntil(recordClose = false) {
  const now = Date.now(), windowMs = S.browser.sse_retry_ms || 30000;
  let times = recentStreamCloses;
  try {
    const raw = streamStorageAvailable && sessionStorage.getItem(streamCloseKey);
    if (raw && raw.length <= 64) {
      const saved = JSON.parse(raw);
      if (Array.isArray(saved) && saved.length <= 2) times = saved;
    }
  } catch { /* Storage may be disabled. */ }
  times = times.filter(t => Number.isSafeInteger(t) && t <= now && t > now - windowMs);
  if (recordClose) times.push(now);
  recentStreamCloses = times.slice(-2);
  if (recordClose) {
    try { sessionStorage.setItem(streamCloseKey, JSON.stringify(recentStreamCloses)); }
    catch { streamStorageAvailable = false; }
  }
  return recentStreamCloses.length === 2 ? Math.min(...recentStreamCloses) + windowMs : 0;
}

// Two short-lived hints for the normal stream and its handoff. Other tabs may
// race or lack storage entirely. Only the server counts actual reservations.
const streamHintKeys = [0, 1].map(i => 'studio.streamHint:' + location.pathname + ':' + i);
let streamHint = null;

function reserveStreamHint(now) {
  const windowMs = S.browser.sse_retry_ms || 30000;
  let earliest = Infinity;
  try {
    for (const key of streamHintKeys) {
      const raw = localStorage.getItem(key);
      let until;
      if (raw && raw.length <= 96) {
        try { until = JSON.parse(raw)?.until; } catch { /* Replace an invalid hint. */ }
      }
      if (Number.isSafeInteger(until) && until > now && until <= now + windowMs) {
        earliest = Math.min(earliest, until);
        continue;
      }
      const value = JSON.stringify({nonce:uid(), until:now + windowMs});
      localStorage.setItem(key, value);
      streamHint = {key, value};
      return 0;
    }
    return earliest;
  } catch { return 0; }
}

function updateStreamHint(retain) {
  if (!streamHint) return;
  const {key, value} = streamHint;
  try {
    if (localStorage.getItem(key) !== value) return;
    if (!retain) {
      localStorage.removeItem(key);
      return;
    }
    const next = JSON.stringify({nonce:JSON.parse(value).nonce, until:Date.now() + (S.browser.sse_retry_ms || 30000)});
    localStorage.setItem(key, next);
    streamHint.value = next;
  } catch { /* Fall back to same-tab protection. */ }
}

function suspendLiveSse() {
  ++S.liveWatchGeneration;
  clearTimeout(S.liveWatchTimer);
  closeLiveSse({clientClosed: true});
}

function closeLiveSse({clientClosed = false} = {}) {
  if (clientClosed && S.eventSource) streamDrainUntil(true);
  updateStreamHint(clientClosed);
  streamHint = null;
  const tab = S.eventSource && S.tabs.find(item => item.id === S.openStreamId);
  if (tab) tab.sseRetryAt=Math.max(tab.sseRetryAt || 0,Date.now()+(S.browser.sse_reconnect_ms || 1000));
  S.eventSource?.close();
  S.eventSource = null;
  S.openStreamId = null;
  S.sseConnected = false;
  renderHeaderBar();
}

function releaseInactiveTabs() {
  const loaded=S.tabs.filter(tab=>tab.id!==S.activeTabId && (tab.history.length || tab.view)).sort((a,b)=>(b.lastOpenedAt || 0)-(a.lastOpenedAt || 0));
  const retain=Math.max(0,(S.browser.tab_cache_limit || 3)-1);
  for(const tab of loaded.slice(retain)) {
    if(tab.liveHistorySync || tab.history.some(item=>['sending','waiting'].includes(item.delivery)) || [...tab.interactionDrafts.values()].some(draft=>draft.sending || draft.uploading || draft.uploadQueue?.length))continue;
    const fresh=createTab({id:tab.id});
    for(const field of ['history','pendingGates','interactions','interactionDrafts','pendingTurns','jobs','jobOrigins','turnOrigins','approvalOrigins','generationSubmissions','generationReceipts','followupWaits','completedReviews','reviewFollowups','runViews','runViewRequests'])tab[field]=fresh[field];
    tab.view=null;tab.historyView=null;tab.historyInitialized=false;tab.historyPending=true;tab.cursor=0;tab.busy=false;tab.runningTurn=null;tab.recentEventSeqs=[];
  }
}

function pruneConversationMemory(tab) {
  const limit=S.browser.history_max_items || 400;
  if(tab.history.length>limit) {
    // Keep at most the four live interactions within the existing item cap.
    let excess=tab.history.length-limit, pinned=0;
    tab.history=tab.history.filter(item=>{
      if (!excess) return true;
      if (item.kind==='interaction' && pinned<Math.min(4,limit) &&
          ['pending','refreshing'].includes(tab.interactions.get(item.gateId)?.status)) {
        pinned++;
        return true;
      }
      if (pinned && Number.isSafeInteger(item.eventSeq)) {
        // The displaced event must remain reachable on the previous page.
        tab.historyFirstSeq=Math.max(tab.historyFirstSeq || 1,item.eventSeq+1);
        tab.historyHasEarlier=true;
      }
      excess--;
      return false;
    });
  }
  if(tab.recentEventSeqs?.length>limit) {
    tab.recentEventSeqs=tab.recentEventSeqs.slice(-limit);
    tab.historyFirstSeq=Math.max(tab.historyFirstSeq || 1,tab.recentEventSeqs[0]);tab.historyHasEarlier=true;
  }
  for(const name of ['turnOrigins','jobOrigins','approvalOrigins','interactions','interactionDrafts','generationReceipts','followupWaits','completedReviews','reviewFollowups','generationSubmissions','runViews','runViewRequests']) {
    const map=tab[name];if(!(map instanceof Map))continue;
    const budget=name.startsWith('runView') ? (S.browser.run_cache_limit || 4) : limit;
    for(const key of [...map.keys()]) {
      if(map.size<=budget)break;
      if((name.startsWith('runView')&&key===tab.runId)||tab.pendingTurns.has(key)||tab.jobs.has(key)||tab.pendingGates.some(gate=>gate.id===key)||['pending','refreshing'].includes(tab.interactions.get(key)?.status)||tab.interactionDrafts.get(key)?.sending)continue;
      map.delete(key);
    }
  }
}

function reduceHistoryPage(tab,page,batch) {
  const events=[...new Map([...(page.context || []),...page.events].map(event=>[event.seq,event])).values()].sort((a,b)=>a.seq-b.seq);
  for(const event of events)applyStudioEvent(tab,event,batch);
  return events;
}

async function recentHistoryPage(tab,batch) {
  const page=await BackendAdapter.json(BackendAdapter.conversation(tab.id)+'/history?tail=1');
  if (page.cursor !== undefined && page.cursor < tab.cursor) return;
  const pending=tab.history.filter(item=>['sending','waiting','failed'].includes(item.delivery)&&!item.acknowledged);
  const fresh=createTab({id:tab.id});
  for(const field of ['history','pendingGates','interactions','pendingTurns','jobs','jobOrigins','turnOrigins','approvalOrigins','generationSubmissions','generationReceipts','followupWaits','completedReviews','reviewFollowups'])tab[field]=fresh[field];
  tab.history=pending;tab.runningTurn=null;tab.recentEventSeqs=[];
  const events=reduceHistoryPage(tab,page,batch);
  tab.cursor=page.cursor ?? events.at(-1)?.seq ?? tab.cursor;
  tab.historyFirstSeq=page.first_seq ?? events[0]?.seq ?? 1;
  tab.historyHasEarlier=page.more_before || false;
  tab.historyInitialized=true;
  if(page.state) {
    tab.pendingTurns=new Set(page.state.turns.map(turn=>turn.id));
    tab.runningTurn=page.state.turns.find(turn=>turn.status==='running')?.id || null;
    const jobs=new Set(page.state.jobs.map(job=>job.id));
    for(const id of tab.jobs.keys())if(!jobs.has(id))tab.jobs.delete(id);
    for(const saved of page.state.jobs){const job=tab.jobs.get(saved.id);if(job)Object.assign(job,{status:saved.status,queued_at:saved.queued_at,processing_started_at:saved.processing_started_at,queue_wait_ms:saved.queue_wait_ms});}
    tab.pendingGates=tab.pendingGates.filter(gate=>page.state.approvals.includes(gate.id));
    for(const card of page.state.interactions || [])applyInteractionSnapshot(tab,card,tab.cursor);
    tab.busy=tab.pendingTurns.size>0;
  }
}

async function syncLiveHistory(tab) {
  if(tab.liveHistorySync)return tab.liveHistorySync;
  tab.liveHistorySync=(async()=>{
    const batch={runs:new Set(),changed:false,followSubmission:null};
    if(!tab.historyInitialized)await recentHistoryPage(tab,batch);
    else {
      for(let index=0;index<(S.browser.history_catchup_pages || 3);index++) {
        const page=await BackendAdapter.json(BackendAdapter.conversation(tab.id)+'/history?after='+tab.cursor);
        for(const event of page.events) {
          if(event.seq<=tab.cursor)continue;
          applyStudioEvent(tab,event,batch);tab.cursor=event.seq;
        }
        if(!page.more)break;
        if(index===(S.browser.history_catchup_pages || 3)-1)await recentHistoryPage(tab,batch);
      }
    }
    tab.historyPending=false;
    for(const run of tab.replayRuns)batch.runs.add(run);tab.replayRuns.clear();
    const latest=[...batch.runs].pop();
    if(latest)loadRunView(latest,tab);
    else if(tab.runId&&!tab.view)loadRunView(tab.runId,tab);
    pruneConversationMemory(tab);tab.lastSyncedAt=Date.now();renderStudioEvents(tab,batch.followSubmission,batch.preserveScroll===true);
  })();
  try{await tab.liveHistorySync;}finally{tab.liveHistorySync=null;releaseInactiveTabs();}
}

async function browseHistory(direction) {
  const tab=activeTab();if(!tab||tab.historyPageLoading)return;
  if(direction==='latest'){tab.historyView=null;renderChatStream();return;}
  const first=tab.historyView?.first || tab.historyFirstSeq || 1;
  const last=tab.historyView?.last || tab.cursor;
  if(direction==='newer'&&last>=tab.cursor){tab.historyView=null;renderChatStream();return;}
  tab.historyPageLoading=true;renderChatStream();
  try {
    const query=direction==='older'?'before='+first:'after='+last+'&window=1';
    const page=await BackendAdapter.json(BackendAdapter.conversation(tab.id)+'/history?'+query);
    if(direction==='newer'&&page.last_seq>=tab.cursor){tab.historyView=null;return;}
    const historical=createTab({id:tab.id});reduceHistoryPage(historical,page,{runs:new Set(),changed:false});
    const history=historical.history.map(item=>item.kind==='approval_gate'?
      {kind:'receipt',id:item.id,title:'当时的开拍确认',summary:'请回到最新消息查看当前确认状态'}:
      item.kind==='user'?{...item,queued:false,delivery:'done'}:
      item.kind==='tool'&&item.status==='running'?{...item,status:'done'}:item);
    tab.historyView={history,interactions:historical.interactions,generationSubmissions:historical.generationSubmissions,first:page.first_seq,last:page.last_seq,more:page.more_before};
  } catch(error){showToast(error.message);}
  finally{tab.historyPageLoading=false;renderChatStream();}
}

async function refreshForeground() {
  if (document.hidden || S.mode!=='live' || !S.activeTabId) return;
  if (S.foregroundRefresh) return S.foregroundRefresh;
  const tab=activeTab(), opened=$("#studio")?.open;
  S.foregroundRefresh=(async()=>{
    await Promise.allSettled([refreshConversationActivity(),opened && tab ? syncLiveHistory(tab) : Promise.resolve()]);
    if (!document.hidden && activeTab()===tab && $("#studio")?.open) connectLiveSse();
  })();
  try {await S.foregroundRefresh;} finally {S.foregroundRefresh=null;}
}

function deferLiveRefresh(tab, policy) {
  const base=Number(policy.retry_after_ms), limit=Number(policy.retry_limit), fallback=Number(policy.retry_fallback_ms);
  if (!Number.isInteger(base) || base<500 || base>10000 || !Number.isInteger(limit) || limit<0 || limit>5
      || !Number.isInteger(fallback) || fallback<5000 || fallback>300000) throw new Error('状态刷新响应不完整');
  tab.refreshAttempts=Math.min(limit+1,(tab.refreshAttempts || 0)+1);
  const delay=tab.refreshAttempts<=limit ? Math.min(fallback,base*2**(tab.refreshAttempts-1)) : fallback;
  tab.refreshRetryAt=Math.max(tab.refreshRetryAt || 0,Date.now()+delay*(1+Math.random()));
  tab.refreshPending=true;
  const wasUnsynced=tab.liveSyncError;
  tab.liveSyncError=false;tab.liveSyncDetail=null;
  renderHeaderBar();
  if (wasUnsynced) renderChatStream(true);
}

function confirmLiveRefresh(tab) {
  const changed=tab.refreshPending;
  tab.refreshPending=false;tab.sseRefreshPending=false;tab.refreshAttempts=0;tab.refreshRetryAt=0;
  if (changed && activeTab()===tab) renderHeaderBar();
}

function connectLiveSse() {
  const tab = activeTab();
  const generation = S.liveWatchGeneration = (S.liveWatchGeneration || 0) + 1;
  clearTimeout(S.liveWatchTimer);
  if (S.openStreamId !== tab?.id) closeLiveSse({clientClosed: true});
  if (!tab) return;
  const current = () => S.liveWatchGeneration === generation && activeTab() === tab;
  const check = async () => {
    let delay = S.browser.idle_poll_ms || 60000;
    try {
      if (!current()) return;
      if (document.hidden || navigator.onLine===false || !$("#studio")?.open) { suspendLiveSse(); return; }
      if (S.eventSource) return;
      if (Date.now()<(tab.refreshRetryAt || 0)) { delay=0; return; }
      if (tab.historyPending) await syncLiveHistory(tab);
      if (!current()) return;
      const state = await BackendAdapter.json(BackendAdapter.conversation(tab.id) + "/activity");
      if (!current()) return;
      if (state.state==='refreshing') { deferLiveRefresh(tab,state); delay=0; return; }
      if (!tab.sseRefreshPending || !state.running) confirmLiveRefresh(tab);
      tab.liveStatusOk = true;
      const wasUnsynced = tab.liveSyncError;
      tab.liveSyncError = false;
      tab.liveSyncDetail = null;
      renderHeaderBar();
      if (wasUnsynced) renderChatStream(true);
      if (state.cursor > tab.cursor) await syncLiveHistory(tab);
      if (!current() || document.hidden) return;
      if (state.running) {
        const now = Date.now(), retryAt = tab.sseRetryAt || 0;
        let drainUntil = streamDrainUntil();
        if (now >= Math.max(retryAt, drainUntil)) drainUntil = reserveStreamHint(now);
        if (now >= Math.max(retryAt, drainUntil)) {
          try { openLiveSse(); }
          catch (error) { closeLiveSse(); throw error; }
        }
        else if (retryAt >= drainUntil) delay = Math.max(1000, retryAt - now);
        else delay = Math.min(S.browser.queue_poll_ms || 15000, Math.max(1000, drainUntil - now));
      }
      if (state.queued) delay = S.browser.queue_poll_ms || 15000;
    } catch (error) {
      if (current()) {
        tab.refreshPending=false;tab.liveStatusOk=false;tab.liveSyncError=true;
        tab.liveSyncDetail=String(error.message || '无法读取任务进度，请稍后重试').slice(0,1200);
        renderHeaderBar();renderChatStream(true);
      }
      delay = Math.max(S.browser.queue_poll_ms || 15000, (error.retryAfter || 0) * 1000);
      if (current()) tab.refreshRetryAt=Date.now()+delay;
    } finally {
      if (current()) S.liveWatchTimer = setTimeout(check, Math.max(delay*(1+Math.random()),(tab.refreshRetryAt || 0)-Date.now()));
    }
  };
  void check();
}

function openLiveSse() {
  const tab = activeTab();
  if (S.openStreamId === tab?.id) return;
  S.eventSource?.close();
  S.eventSource = null;
  S.sseConnected = false;
  S.openStreamId = tab?.id;
  renderHeaderBar();
  if (!tab) return;

  const source = new EventSource("./api/" + BackendAdapter.conversation(tab.id) + "/events?after=" + tab.cursor);
  S.eventSource = source;
  const batch = { runs: new Set(), changed: false, followSubmission: null };
  let frame = null;
  function flush() {
    frame = null;
    if (tab.historyPending) {
      for (const runId of batch.runs) tab.replayRuns.add(runId);
    } else {
      const latestRun = [...batch.runs].pop();
      for (const runId of batch.runs) loadRunView(runId, tab, {activate: runId === latestRun});
    }
    batch.runs.clear();
    if (batch.changed) renderStudioEvents(tab, batch.followSubmission,batch.preserveScroll===true);
    batch.changed = false;
    batch.followSubmission = null;
    batch.preserveScroll = undefined;
  }
  function scheduleFlush() {
    if (frame === null) frame = requestAnimationFrame(flush);
  }

  source.onopen = () => {
    if (source !== S.eventSource) return;
    tab.lastSyncedAt = Date.now();
    S.sseConnected = true;
    tab.sseFailures = 0;
    renderHeaderBar();
  };
  source.addEventListener("heartbeat", () => {
    if (source !== S.eventSource) return;
    updateStreamHint(true);
    confirmLiveRefresh(tab);
    tab.lastSyncedAt = Date.now();
    if (!tab.historyPending) return;
    tab.historyPending = false;
    const currentRun = tab.runId;
    for (const runId of tab.replayRuns) batch.runs.add(runId);
    tab.replayRuns.clear();
    if (currentRun) {
      batch.runs.delete(currentRun);
      batch.runs.add(currentRun);
    }
    batch.changed = true;
    scheduleFlush();
  });
  source.onerror = () => {
    if (source !== S.eventSource) return;
    tab.refreshPending=false;
    tab.liveStatusOk = false;
    tab.sseFailures = Math.min(10,(tab.sseFailures || 0)+1);
    const base = S.browser.sse_retry_ms || 30000, maximum = S.browser.sse_retry_max_ms || 120000;
    tab.sseRetryAt = Date.now()+Math.min(maximum,base*2**(tab.sseFailures-1));
    closeLiveSse();
    connectLiveSse();
  };
  function unavailable(message, seconds) {
    tab.refreshPending=false;
    tab.liveStatusOk=false;
    tab.liveSyncError=true;
    tab.liveSyncDetail=message.slice(0,1200);
    const delay=Math.max(5,Math.min(300,seconds))*1000;
    tab.refreshRetryAt=Math.max(tab.refreshRetryAt || 0,Date.now()+delay*(1+Math.random()));
    closeLiveSse();
    renderHeaderBar();
    renderChatStream(true);
    connectLiveSse();
  }
  function receive(type, label, handle) {
    source.addEventListener(type, ({data}) => {
      if (source !== S.eventSource) return;
      try {
        const row=JSON.parse(data);
        if (!row || typeof row !== "object" || Array.isArray(row)) throw new Error();
        handle(row);
      } catch {
        if (source === S.eventSource) unavailable(label+"回执无效，已保留上次进度，稍后重新同步", (S.browser.sse_retry_ms || 30000)/1000);
      }
    });
  }
  receive("refresh_pending","进度刷新", policy => {
    deferLiveRefresh(tab,policy);
    tab.sseRefreshPending=true;
    closeLiveSse();
    connectLiveSse();
  });
  receive("retry_later","实时连接退避", policy => {
    const seconds=policy.retry_after;
    if (!Number.isInteger(seconds) || seconds<5 || seconds>300) throw new Error();
    tab.sseRetryAt=Date.now()+Math.max(S.browser.sse_retry_ms || 30000,seconds*1000);
    closeLiveSse();
    connectLiveSse();
  });
  receive("state_unavailable","进度服务异常", failure => {
    if (typeof failure.error?.message !== "string") throw new Error();
    unavailable(describeFailure(failure.error,"无法读取任务进度，请稍后重试"), Number(failure.retry_after) || 30);
  });
  receive("reconnect","实时连接轮换", policy => {
    const delay=policy.retry_after_ms;
    if (!Number.isInteger(delay) || delay<500 || delay>10000) throw new Error();
    tab.sseRetryAt=Date.now()+delay;
    closeLiveSse();
    connectLiveSse();
  });
  receive("activity","实时活动状态", state => {
    if (!validActivity(state)) throw new Error();
    confirmLiveRefresh(tab);
    if (!state.running && tab.cursor >= state.cursor) {
      if (frame !== null) { cancelAnimationFrame(frame); flush(); }
      closeLiveSse();
      connectLiveSse();
    }
  });
  receive("message","实时事件", event => {
    if (!validStudioEvent(event)) throw new Error();
    if (event.seq <= tab.cursor) return;
    applyStudioEvent(tab, event, batch);
    tab.cursor = event.seq;
    tab.lastSyncedAt = Date.now();
    confirmLiveRefresh(tab);
    scheduleFlush();
  });
}

function applyStudioEvent(tab, event, batch = null) {
  const row = event.payload;
  const reference = row.error?.reference || row.result?.error?.reference || row.reference;
  if (typeof reference === "string" && /^[a-f0-9]{32}$/i.test(reference) && event.seq > (tab.referenceSeq || 0)) {
    tab.lastReference = reference;
    tab.referenceSeq = event.seq;
  }
  const historyLength=tab.history.length;
  tab.recentEventSeqs ||= [];
  if(event.seq>(tab.recentEventSeqs.at(-1) || 0))tab.recentEventSeqs.push(event.seq);
  const terminal=row._turn_status && !['queued','running'].includes(row._turn_status);
  const id = tab.id + "-" + event.seq;
  let followSubmission;
  const refreshRun = (runId) => {
    if (batch) {
      batch.runs.delete(runId);
      batch.runs.add(runId);
    } else loadRunView(runId, tab);
  };
  switch (event.kind) {
    case 'interaction.required':
    case 'interaction.updated':
      applyInteractionEvent(tab, event);
      break;
    case 'script.confirmed':
    case 'script.invalidated':
      if (row.run_id) refreshRun(row.run_id);
      break;
    case "turn.queued":
      if(!terminal)tab.pendingTurns.add(event.turn_id);
      if (row.source === "user") {
        const item = tab.history.find((entry) => entry.id === event.turn_id ||
          (row.request_id && entry.requestId === row.request_id));
        if (item) {
          Object.assign(item, {id: event.turn_id, delivery: "queued", queued: true, acknowledged: true,queuedAt:row.queued_at,queueClass:row.queue_class || 0});
        } else {
          tab.history.push({kind: "user", id: event.turn_id, text: row.text, queued: true,
                            delivery: "queued",queueClass:row.queue_class || 0,queuedAt:row.queued_at,sentAt:row.queued_at || Date.now(),
                            attachments: (row.attachments || []).map(asset => attachmentView(asset, tab.id))});
        }
        if(terminal){const user=tab.history.find(item=>item.id===event.turn_id);if(user)Object.assign(user,{delivery:'done',queued:false});}
        else if(row._turn_status==='running'){const user=tab.history.find(item=>item.id===event.turn_id);if(user)Object.assign(user,{delivery:'running',queued:false,activeTurnId:event.turn_id});tab.runningTurn=event.turn_id;}
      } else {
        const parent = row.origin_turn_id || (row.source==='approval' ? tab.approvalOrigins.get(row.id) : tab.jobOrigins.get(row.job_id));
        if (parent) tab.turnOrigins.set(event.turn_id, originMessageId(tab, parent));
        const coveredApproval=row.source === "approval" && row.status === "approved" && tab.generationSubmissions.has(row.id);
        if (!terminal && !coveredApproval) {
          tab.followupWaits.set(event.turn_id,{turnId:event.turn_id,source:row.source,action:row.action,jobId:row.job_id,
            kind:row.kind,status:row.status,queuedAt:row.queued_at || row.at || Date.now()});
        }
        if (row.source === "media" && row.kind === "video_read") {
          const review = tab.completedReviews.get(row.job_id);
          if (review) tab.reviewFollowups.set(event.turn_id, review);
        }
        if (row.source === "approval" && row.status === "approved") {
          const submission = tab.generationSubmissions.get(row.id);
          // A restored receipt can precede the terminal event by a page.
          // Keep the link without creating a waiting card or restarting work.
          if (!submission) {
            const receipt = tab.history.find(item => item.kind === "receipt" && item.approvalId === row.id && item.confirmed);
            if (receipt) tab.generationReceipts.set(event.turn_id, {id: row.id, receiptId: receipt.id, restored: true});
          }
          if (submission) {
            tab.generationReceipts.set(event.turn_id, submission);
            submission.message = "已确认，等待提交";
          }
        }
      }
      break;
    case "turn.started": {
      if(terminal)break;
      tab.pendingTurns.add(event.turn_id);
      tab.processingStartedAt=row.processing_started_at || row.at;tab.queueWaitMs=row.queue_wait_ms;
      tab.runningTurn = event.turn_id;
      tab.turnStage=null;tab.turnStageAt=row.at;tab.turnStageKey=null;
      tab.turnStageDone=false;
      const followup=tab.followupWaits.get(event.turn_id);
      if(followup){tab.followupWaits.delete(event.turn_id);tab.turnStage=followupWaitText(followup,true);}
      const submission = tab.generationReceipts.get(event.turn_id);
      if (submission && tab.generationSubmissions.has(submission.id)) submission.message = "正在提交生成任务…";
      const item = tab.history.find((entry) => entry.kind === "user" && entry.id === originMessageId(tab, event.turn_id));
      if (item && row.source !== "media") {
        Object.assign(item, {queued: false, delivery: "running", stage: "", stageAt: row.at,
                             replied:false,stageKey:null,processingStartedAt:row.processing_started_at || row.at,queueWaitMs:row.queue_wait_ms,queuedAt:row.queued_at || item.queuedAt,activeTurnId:event.turn_id});
      }
      break;
    }
    case "turn.progress": {
      if(terminal)break;
      const item = tab.history.find((entry) => entry.kind === "user" && entry.id === originMessageId(tab, event.turn_id));
      const stage = row.message || (row.stage ? progressText(row.stage) : "");
      const phaseKey=row.file_read_id ? row.file_read_id+':'+(row.display_phase || row.phase || row.stage)
        : row.child_task_id ? JSON.stringify([row.child_task_id,row.child_revision,row.stage]) : stage;
      const phaseAt=row.display_phase_elapsed_ms!=null ? row.at-row.display_phase_elapsed_ms : row.phase_started_at || row.at;
      if (stage) {
        if (item?.activeTurnId === event.turn_id && item.stageKey !== phaseKey) {
          item.stageKey=phaseKey;item.stage = stage;
          item.stageAt = phaseAt;
        }
        if (item?.activeTurnId === event.turn_id) item.stageDone=row.stage_status==='completed' || row.stage_status==='failed';
        if (tab.runningTurn === event.turn_id) {
          if (tab.turnStageKey!==phaseKey) tab.turnStageAt=phaseAt;
          tab.turnStageKey=phaseKey;tab.turnStage=stage;
          tab.turnStageDone=row.stage_status==='completed' || row.stage_status==='failed';
        }
      }
      break;
    }
    case "turn.cancel_requested":
      tab.stoppingTurn = event.turn_id;
      break;
    case "turn.completed":
    case "turn.cancelled":
    case "turn.failed": {
      tab.pendingTurns.delete(event.turn_id);
      tab.followupWaits.delete(event.turn_id);
      const submission = tab.generationReceipts.get(event.turn_id);
      if (submission?.restored && event.kind !== "turn.completed") {
        submission.title = "提交生成任务";
        tab.generationSubmissions.set(submission.id, submission);
      }
      if (submission && tab.generationSubmissions.has(submission.id)) {
        submission.finished = true;
        submission.message = event.kind === "turn.completed" ? "尚未创建生成任务" :
          describeFailure(row.error, row.text || (event.kind === "turn.cancelled" ? "提交已取消" : "生成任务未能提交"));
      }
      if (tab.runningTurn === event.turn_id) tab.runningTurn = null;
      if (!tab.runningTurn) { tab.turnStage=null; tab.turnStageAt=null; tab.turnStageKey=null; tab.turnStageDone=false; }
      if (tab.stoppingTurn === event.turn_id) tab.stoppingTurn = null;
      const origin = originMessageId(tab, event.turn_id);
      const item = tab.history.find((entry) => entry.kind === "user" && entry.id === origin);
      if (item && (item.id === event.turn_id || item.activeTurnId === event.turn_id)) {
        const hasFollowup = tab.pendingGates.some((gate) => originMessageId(tab, gate.turnId) === origin) ||
          [...tab.jobs.values()].some((job) => originMessageId(tab, job.turnId) === origin);
        item.queued = false;
        item.delivery = event.kind === "turn.completed" && !item.replied && !hasFollowup ? "finished" : "done";
        item.activeTurnId = null;
      }
      if (event.kind !== "turn.completed") {
        tab.history.push({kind: "system", id, text: describeFailure(row.error, row.text)});
      }
      break;
    }
    case "assistant.message": {
      const item = tab.history.find((entry) => entry.kind === "user" && entry.id === originMessageId(tab, event.turn_id));
      if (item && (!item.activeTurnId || item.activeTurnId === event.turn_id)) item.replied = true;
      tab.history.push({kind: "assistant", id, turnId: event.turn_id, text: row.text,
        attachments: (Array.isArray(row.assets) ? row.assets.slice(0,20) : []).map(asset=>attachmentView(asset,tab.id,displayAssetName(asset.name)))});
      for (const gate of tab.pendingGates.filter((item) => item.turnId === event.turn_id)) {
        const index = tab.history.findIndex((entry) => entry.kind === "approval_gate" && entry.approvalId === gate.id);
        if (index >= 0 && !tab.history.slice(index + 1).some((entry) => entry.kind === "user")) {
          const [entry] = tab.history.splice(index, 1);
          tab.history.push(entry);
        }
      }
      break;
    }
    case "plan.updated":
      tab.runId = row.run_id;
      if (!tab.history.some((entry) => entry.kind === "plan_card" && entry.run_id === row.run_id)) {
        tab.history.push({kind: "plan_card", id, title: "创作方案", run_id: row.run_id});
      }
      refreshRun(row.run_id);
      break;
    case "approval.required":
      if(row._approval_status && row._approval_status!=='pending') {
        clearMediaGateSettings(tab, row.id);
        tab.history.push({kind:'receipt',id,approvalId:row.id,title:row.summary,confirmed:['approved','consumed'].includes(row._approval_status),summary:['invalidated','declined'].includes(row._approval_status)?'这份确认已结束':'这份确认已处理'});break;
      }
      if (tab.pendingGates.some((gate) => gate.id === row.id)) break;
      tab.approvalOrigins.set(row.id, originMessageId(tab, event.turn_id));
      tab.pendingGates.push({id: row.id, runId: row.run_id, turnId: event.turn_id, method: "confirm", message: row.summary, quote: row.quote,
                             gateMeta: {title: row.summary, target_phase: row.phase.toUpperCase(),
                                        estimated_cost: row.quote?.estimated_credits,
                                        target_shots_count: row.quote?.items?.length}});
      tab.history.push({kind: "approval_gate", id, approvalId: row.id});
      if (row.run_id) refreshRun(row.run_id);
      break;
    case "approval.decided":
    case "approval.invalidated": {
      const card = tab.pendingGates.find(gate => gate.id === row.id);
      tab.pendingGates = tab.pendingGates.filter(gate => gate.id !== row.id);
      tab.history = tab.history.filter((entry) => entry.kind !== "approval_gate" || entry.approvalId !== row.id);
      S.gateDrafts.delete(row.id);
      clearMediaGateSettings(tab, row.id);
      if (event.kind === "approval.decided" && card) {
        const confirmed = row.status === "approved";
        tab.history.push({kind: "receipt", id, approvalId: row.id, confirmed, title: card.message,
                          summary: confirmed ? "已确认继续" : "继续调整"});
        if (confirmed) {
          const submission = tab.generationSubmissions.get(row.id) ||
            startGenerationSubmission(tab, card, "已确认，等待提交");
          submission.receiptId = id;
          if (submission.fromClick) followSubmission = submission.id;
        } else {
          tab.generationSubmissions.delete(row.id);
        }
      } else if (event.kind === "approval.invalidated") {
        tab.generationSubmissions.delete(row.id);
      }
      break;
    }
    case "job.queued": {
      const submission = row.kind === "run_generation" && tab.generationReceipts.get(event.turn_id);
      if (submission) {
        tab.generationSubmissions.delete(submission.id);
        tab.generationReceipts.delete(event.turn_id);
      }
      tab.jobOrigins.set(row.job_id, originMessageId(tab, event.turn_id));
      tab.jobs.set(row.job_id, {job_id: row.job_id, status: "queued",queued_at:row.queued_at, phase: submission?.title === "生成参考图"
                                ? submission.title : row.title || mediaLabel(row.kind),
                                displayAnchor: submission?.receiptId,
                                kind: row.kind, harness: row.harness, latest_message: "任务已进入队列", turnId: event.turn_id,
                                currentProgressLogPhase:'queued',
                                progress_log:[{phase:'queued',message:'任务已进入队列',at:row.queued_at || row.at || Date.now()}],
                                started_at: row.queued_at || Date.now()});
      break;
    }
    case "job.started": {
      const job = tab.jobs.get(row.job_id);
      if (!job) break;
      const generation = job.kind === "run_generation";
      if (generation && (job.cancelling || job.stage)) break;
      const started = generation ? row.processing_started_at || row.at : row.processing_started_at;
      Object.assign(job, {status:"running", queued_at:generation ? row.queued_at ?? job.queued_at : row.queued_at,
        processing_started_at:started, queue_wait_ms:row.queue_wait_ms,
        latest_message:"已接手，正在准备处理", lastProgressAt:row.at});
      if (generation) job.stageAt = started;
      recordJobProgress(job, "started", "系统已接手，正在准备处理", row.at || started);
      break;
    }
    case "job.cancel_requested": {
      const job = tab.jobs.get(row.job_id);
      if (job && !job.cancelling) {
        job.cancelling = true;
        if (job.kind === "run_generation") {
          job.latest_message = "已收到取消请求，已提交的生成任务仍可能继续处理";
          job.stageAt = row.at;
          recordJobProgress(job, "cancelling", job.latest_message, row.at);
        } else job.latest_message = "正在取消任务";
      }
      break;
    }
    case "job.update_queued": {
      const job = tab.jobs.get(row.job_id);
      if (job) {
        job.pendingRevision = row.revision;
        job.text = "";
        job.latest_message = "已收到修改，等待当前步骤结束";
        recordJobProgress(job,'update:'+row.revision,job.latest_message,row.at);
      }
      break;
    }
    case "job.issue": {
      const job = tab.jobs.get(row.job_id);
      if (job) job.issues = [...(job.issues || []), row].slice(-30);
      break;
    }
    case "job.text": {
      const job = tab.jobs.get(row.job_id);
      if (job && (!job.pendingRevision || row.revision >= job.pendingRevision)) {
        if (job.textRevision !== row.revision) job.text = "";
        job.textRevision = row.revision;
        job.text = (job.text || "") + row.text;
      }
      break;
    }
    case "job.progress": {
      const job = tab.jobs.get(row.job_id);
      const notice = job?.kind === "run_generation" && row.stage === "provider_waiting" && row.cancel_notice === true;
      if (job && (!job.cancelling || notice) && ['queued','running'].includes(job.status)) {
        if (job.pendingRevision && (row.revision ?? -1) < job.pendingRevision) break;
        if(Number.isFinite(event.seq) && job.lastProgressSeq!=null && event.seq<job.lastProgressSeq)break;
        if(row.revision!=null && job.progressRevision!=null && row.revision<job.progressRevision)break;
        if (job.kind === "run_generation" && event.seq != null && event.seq === job.lastProgressSeq) break;
        if(row.stage==='agent_activity' && ['agent_checking','publishing','archive_retry','sandbox_collecting'].includes(job.stage)
          && (job.progressRevision==null || row.revision==null || row.revision<=job.progressRevision))break;
        if (row.revision === job.pendingRevision) job.pendingRevision = null;
        if(row.processing_started_at)Object.assign(job,{queued_at:row.queued_at,processing_started_at:row.processing_started_at,queue_wait_ms:row.queue_wait_ms});
        job.status='running';
        if(row.revision!=null && row.revision!==job.progressRevision) {
          job.progressRevision=row.revision;job.phaseTimes={};job.activity=null;job.activityKey=null;
          if (job.kind === "run_generation") {
            job.generationStages = new Map();
            job.generationSummary = "";
            job.stage = null;
          }
        }
        job.lastProgressSeq=event.seq;
        if(row.revision!=null && job.activityRevision!=null && row.revision<job.activityRevision)break;
        job.lastProgressAt=row.at || Date.now();
        if (job.kind === "run_generation") {
          applyGenerationProgress(job, row);
          break;
        }
        if(row.activity && row.stage==='agent_activity') {
          const activity=row.activity;
          const priorReports=job.activity?.reports || [];
          const reports=(Array.isArray(activity.reports)?activity.reports:[]).slice(-3).filter(report=>
            report && Number.isInteger(report.id) && report.id>=1 && report.id<=48 && typeof report.text==='string'
            && report.text.length<=320 && Number.isInteger(report.elapsed_ms) && report.elapsed_ms>=0 && report.elapsed_ms<=86400000)
            .map(report=>({id:report.id,text:report.text,at:priorReports.find(prior=>prior.id===report.id)?.at || job.lastProgressAt-report.elapsed_ms}));
          job.activity={operations:Math.max(0,Math.min(10000,Number(activity.operations)||0)),recent:Array.isArray(activity.recent)?activity.recent.slice(-3):[],reports};
          job.activityRevision=row.revision;
          const current=activity.current;
          if(current && ['model','execute','read','write'].includes(current.kind)) {
            const key=String(row.revision)+':'+current.id;
            if(job.activityKey!==key)job.stageAt=job.lastProgressAt-Math.max(0,Math.min(86400000,Number(current.elapsed_ms)||0));
            job.activityKey=key;job.latest_message=activityLabel(current.kind);
          } else {
            job.activityKey=null;job.stageAt=null;job.latest_message='上一步已结束，正在继续任务';
          }
          job.stage=row.stage;recordJobProgress(job,'executing','正在执行任务',row.at);
          break;
        }
        if(['agent_checking','publishing','archive_retry','sandbox_collecting','recovering'].includes(row.stage)) {
          job.activity=null;job.activityKey=null;
        }
        if (["provider_waiting", "provider_status_unavailable"].includes(job.stage) &&
            ["workspace_preparing", "processing_inputs"].includes(row.stage)) break;
        const phase=row.display_phase || (['agent_running','agent_activity'].includes(row.stage) ? 'executing' :
          row.stage==='provider_capacity_wait' ? 'waiting_capacity' : row.stage.startsWith('provider_') ? 'generating' : row.stage);
        job.phaseTimes ||= {};
        if (!(phase in job.phaseTimes)) job.phaseTimes[phase]=row.phase_started_at || row.at;
        if (job.progressPhase!==phase) job.stageAt=job.phaseTimes[phase];
        job.progressPhase=phase;
        job.stage = row.stage;
        job.latest_message = [progressTarget(row.item_id), row.message || progressText(row.stage),
                              row.percent == null ? "" : '当前画面 '+row.percent + "%"].filter(Boolean).join(" · ");
        recordJobProgress(job,phase+(row.item_id ? ':'+row.item_id : ''),job.latest_message,row.at);
      }
      break;
    }
    case "job.completed":
    case "job.cancelled":
    case "job.failed": {
      const liveJob = tab.jobs.get(row.job_id);
      tab.jobs.delete(row.job_id);
      const failed = event.kind === "job.failed";
      const cancelled = event.kind === "job.cancelled";
      const primary = failed || cancelled ? row.result?.error : null;
      const publication = failed || cancelled ? row.result?.publication_error : null;
      const reason = primary || failed ? describeFailure(primary, row.result?.message || "任务未完成") : null;
      const extra = publication && describeFailure(publication, "");
      const failure = [reason, extra && extra !== reason ? "产物发布异常 · " + extra : null].filter(Boolean).join(" · ");
      if (row.kind === "video_read" && row.result?.verdict) {
        const review = JSON.stringify([row.run_id, row.result.source, row.result.shot_id, row.result.mode]);
        tab.completedReviews.set(row.job_id, review);
        if (tab.reviewFollowups.get(event.turn_id) === review) break;
        tab.history.push({kind: "qc_report", id: id + "-qc", report: row.result});
      }
      const assets = row.assets || [];
      const {outputs, retained} = generationOutputAssets(row, assets);
      const items = outputs.map(asset => {
        const attached = attachmentView(asset, tab.id);
        return {type: attached.kind, label: displayAssetName(asset.name), url: attached.url, asset_id: asset.id};
      });
      if (items.length || failure || row.result?.execution_report || !(row.kind === "video_read" && row.result?.verdict)) {
        const trial = row.kind === "run_generation" && row.result?.phase === "smoke";
        const needsInput = event.kind === 'job.completed' && row.kind === 'reference_analyze' && row.result?.a2a_state === 'input-required';
        const partialSearch = event.kind === "job.completed" && ['reference_discover','image_search'].includes(row.kind)
          && row.result?.partial_result === true;
        const discoveryNotice = partialSearch ? searchNotice(row.result) : null;
        const planNotice = row.kind === "run_generation" && row.result?.plan_update === "unavailable"
          ? "已交付的文件保存在对话附件中，未能同步到拍摄方案，请勿重复生成。" : null;
        const status = failed ? (retained ? "任务失败 · 部分产物已保留" : "任务失败") :
          cancelled ? "已取消" : needsInput ? "需要补充素材" : partialSearch ? "已完成 · 检索不完整" : "已完成";
        tab.history.push({kind: "media", id, jobId: row.job_id,
                          jobStatus:status,queueWaitMs:row.queue_wait_ms,processingElapsedMs:row.processing_elapsed_ms,rootTurnId:row.root_turn_id,
                          title: trial ? "试拍结果" : row.result?.title || liveJob?.phase || mediaLabel(row.kind), items,
                          text: event.kind === "job.completed" ? liveJob?.text : null, issues: failure ? liveJob?.issues : null, error: failure,
                          note: event.kind === "job.cancelled" ? row.result?.message : planNotice || (needsInput ? '尚未取得可观看的原片，请补充视频文件或有效分享链接后继续解析。' : discoveryNotice),
                          report: row.result?.execution_report, execution: row.result?.execution});
        if (trial && items.some((item) => item.type === "video")) tab.latestTrialResult = id;
      }
      if (row.run_id) refreshRun(row.run_id);
      break;
    }
    default:
      return;
  }
  for(const entry of tab.history.slice(historyLength))entry.eventSeq=event.seq;
  tab.busy = tab.pendingTurns.size > 0;
  if (batch) {
    batch.changed = true;
    batch.preserveScroll = batch.preserveScroll!==false && (event.kind==='job.progress' || event.kind==='turn.progress');
    if (followSubmission) batch.followSubmission = followSubmission;
    return;
  }
  renderStudioEvents(tab, followSubmission, event.kind==='job.progress' || event.kind==='turn.progress');
}

function renderStudioEvents(tab, followSubmission, preserveScroll=false) {
  pruneConversationMemory(tab);
  if (activeTab() === tab) {
    S.activeJobs = [...tab.jobs.values()];
    renderHeaderBar();
    renderTopTabs();
    renderChatStream(preserveScroll);
    renderComposer();
    if (followSubmission) {
      $(`[data-generation-submission="${CSS.escape(followSubmission)}"]`, $("#chat"))?.scrollIntoView({block: "nearest"});
    }
  }
}

function searchNotice(result) {
  const message = typeof result.user_message === "string" && result.user_message.trim()
    ? result.user_message.slice(0,1200) : "部分检索未完成，不能据此判断没有匹配结果。";
  const warnings = Array.isArray(result.warnings) ? result.warnings.slice(0,30) : [];
  const references = [...new Set(warnings.map(w => w?.reference)
    .filter(ref => typeof ref === "string" && /^[a-f0-9]{32}$/i.test(ref)))].slice(0,3);
  return references.length ? message + " · 排查编号 " + references.join("、") : message;
}

function generationOutputAssets(row, assets) {
  if (row.kind !== "run_generation") return {outputs: assets, retained: false};
  const result = row.result || {};
  const rows = [result.video_results, result.design_results].filter(Array.isArray).flat();
  const exact = new Set(rows.filter(item => item?.status === "completed" && item.asset_id).map(item => item.asset_id));
  if (result.plan_update && exact.size) {
    const delivered = assets.filter(asset => exact.has(asset.id));
    return {outputs: delivered, retained: delivered.length > 0};
  }
  const filename = item => typeof item?.local_path === "string" ? item.local_path.split("/").at(-1)?.slice(0,120) : "";
  const outputs = new Set(rows.map(filename).filter(Boolean));
  const generated = assets.filter((asset) => outputs.has(displayAssetName(asset.name)));
  const completed = new Set(rows.filter(item => item?.status === "completed").map(filename).filter(Boolean));
  return {outputs: generated.length ? generated : assets,
          retained: generated.some(asset => completed.has(displayAssetName(asset.name)))};
}

function mediaLabel(kind) {
  return {agent_edit: "剪辑师 · 处理素材", run_generation: "生成镜头", video_read: "检查画面与声音", extract_qc: "画面对比检查",
          edit_script: "执行处理脚本", post_assemble: "成片交付", media_preprocess: "准备素材",
          reference_discover:"查找创作参考",reference_analyze:"拆解参考拍法",extract_style_frame:"提取画风参考"}[kind] || "处理任务";
}

// Legacy display_phase groups submissions, waits and refusals for every shot.
// Use only the server stage and public counters, never arbitrary diagnostic text.
const generationStageLabels = new Map([
  ["provider_capacity_wait", "正在等待生成名额"],
  ["provider_submitting", "正在提交生成请求，等待确认是否受理"],
  ["provider_waiting_response", "正在等待图片返回，结果尚未确认"],
  ["provider_accepted", "生成请求已受理"],
  ["provider_waiting", "正在等待生成结果"],
  ["provider_status_unavailable", "生成请求已受理，暂时查不到最新进度"],
  ["provider_unconfirmed", "生成结果尚未确认，请勿重复提交"],
  ["provider_rejected", "此项生成请求未受理"],
  ["provider_failed", "此项生成失败"],
  ["provider_cancelled", "此项生成已取消"],
  ["artifact_pending", "已生成，等待取回结果"],
  ["artifact_downloading", "正在下载生成结果"],
  ["artifact_verifying", "正在检查生成结果"],
]);

function applyGenerationProgress(job, row) {
  const stage = row.stage;
  const target = typeof row.item_id === "string" && row.item_id.length <= 128 ? row.item_id : "";
  const preparing = stage === "workspace_preparing" || stage === "processing_inputs";
  // A reclaimed worker may prepare its workspace again while awaiting the same request.
  if (preparing && !target && generationStageLabels.has(job.stage)) return;
  let message = generationStageLabels.get(stage);
  if (stage === "provider_waiting" && row.cancel_notice === true) {
    // History may restore only the latest progress, without the cancellation event.
    job.cancelling = true;
    job.cannotCancel = true;
    message = "供应商已受理，无法取消。生成将继续，按交付结果结算";
  }
  if (stage === "workspace_preparing") message = "正在准备生成所需的素材";
  if (stage === "processing_inputs") message = "正在读取所选素材";
  if (["publishing", "archive_retry", "recovering"].includes(stage)) message = progressText(stage);
  if (!message) return;
  if ((preparing || stage === "publishing") && typeof row.message === "string") {
    // Retain real file counters from the original public messages.
    const files = /（([0-9]{1,8})\/([0-9]{1,8})）$/.exec(row.message.slice(-20));
    if (files && +files[2] > 0 && +files[1] <= +files[2]) message += files[0];
  }

  // Remember one current stage per authorized target, plus the task-wide stage.
  // A newer sample of the same stage may restore an earlier, durable start.
  job.generationStages ||= new Map();
  const previous = job.generationStages.get(target);
  const timestamp = value => Number.isSafeInteger(value) && value > 0 ? value : null;
  const since = timestamp(row.stage_started_at);
  const observed = timestamp(row.observed_at) || timestamp(row.at);
  let startedAt = since || observed;
  if (previous?.stage === stage && previous.startedAt) {
    startedAt = since ? Math.min(previous.startedAt, since) : previous.startedAt;
  }
  if (previous || job.generationStages.size < 101) {
    job.generationStages.set(target, {stage, startedAt});
  }
  job.stage = stage;
  job.stageAt = ["provider_rejected", "provider_failed", "provider_cancelled"].includes(stage) ? null : startedAt;
  job.progressPhase = stage;
  const percent = stage === "provider_waiting" && Number.isFinite(row.percent) && row.percent >= 0 && row.percent <= 100
    ? "当前画面 " + row.percent + "%" : "";
  job.latest_message = [progressTarget(target), message, percent].filter(Boolean).join(" · ");
  recordJobProgress(job, `generating:${stage}:${target}:${startedAt}`, job.latest_message, startedAt);

  const summary = [];
  const valid = n => Number.isInteger(n) && n > 0 && n <= 100;
  for (const kind of ["image", "video"]) {
    const count = row.generation_counts?.[kind];
    if (!count) continue;
    const unit = kind === "video" ? "个镜头" : "张图片";
    if (valid(count.completed)) summary.push(`已生成 ${count.completed} ${unit}`);
    if (valid(count.pending)) {
      const unknown = valid(count.unconfirmed) ? Math.min(count.unconfirmed, count.pending) : 0;
      if (unknown) summary.push(`${unknown} ${unit}结果待确认`);
      if (count.pending > unknown) summary.push(`${count.pending - unknown} ${unit}仍在处理`);
    }
    if (valid(count.failed)) {
      const reasons = Array.isArray(count.reasons)
        ? count.reasons.slice(0, 100).filter(reason => typeof reason === "string" && reason.length <= 120).join("；") : "";
      summary.push(`${count.failed} ${unit}未完成：${reasons || "生成服务返回失败"}`);
    }
  }
  if (summary.length) job.generationSummary = "本次" + summary.join("，");
}

function progressText(stage) {
  return generationStageLabels.get(stage) || {
    agent_reading: "正在查看输入和要求",
    agent_writing: "正在准备执行方案",
    agent_running: "正在执行任务",
    agent_activity: "正在执行任务",
    agent_retrying: "执行方式需要调整，正在自动重试",
    agent_checking: "正在检查交付结果",
    agent_applying_update: "正在应用修改",
    initialization: "正在准备处理你的要求",
    session_restore: "正在接着上次的内容处理",
    working: "正在理解和整理你的要求",
    checkpoint: "正在保存本次结果",
    recovering: "正在恢复原任务，核对已提交的工作",
    workspace_preparing: "正在准备本次所需的输入",
    processing_inputs: "正在处理输入文件",
    reference_searching:"正在查找匹配的创作参考",
    reference_collecting:"正在整理候选参考素材",
    reference_analyzing:"正在理解参考内容并拆解拍法",
    editing: "正在准备执行任务",
    sandbox_allocating: "正在准备处理任务",
    sandbox_observation_retry: "正在重新确认任务进展",
    sandbox_allocation_checking: "正在确认任务是否就绪",
    sandbox_retrying: "准备时间较长，正在重新安排处理环境",
    sandbox_probing: "正在检查处理准备情况",
    sandbox_input_transfer: "正在准备需要使用的文件",
    sandbox_running: "正在执行任务",
    edit_analyzing: "正在分析输入文件",
    edit_transforming: "正在处理输入文件",
    edit_rendering: "正在制作成品",
    edit_checking: "正在检查处理结果",
    sandbox_collecting: "正在检查和整理交付文件",
    publishing: "正在保存并准备交付",
    archive_retry: "保存结果暂时遇到问题，正在继续尝试",
  }[stage] || "";
}

function progressTarget(value) {
  const shot=/^shot_(\d+)$/.exec(value || '');
  if (shot) return '第'+Number(shot[1])+'镜';
  const image=/^(?:ref_img|design)_(\d+)$/.exec(value || '');
  return image ? '第'+Number(image[1])+'张参考图' : '';
}

function displayAssetName(name) {
  return name.replace(/^([0-9a-f]{32}-|[0-9a-f]{8}-\d+-)/, "");
}

// Coalesce double clicks and retain the request id across a lost response.
const pendingCreations = new Map();
function createLiveTab(payload = {}) {
  const key = JSON.stringify(payload);
  const previous = pendingCreations.get(key);
  if (previous?.promise) return previous.promise;
  const entry = previous || {id: payload.request_id || uid()};
  entry.promise = openNewConversation({...payload, request_id: entry.id})
    .then(tab => { pendingCreations.delete(key); return tab; })
    .finally(() => { entry.promise = null; });
  pendingCreations.set(key, entry);
  for (const [oldKey, item] of pendingCreations) {
    if (pendingCreations.size <= 24) break;
    if (!item.promise) pendingCreations.delete(oldKey);
  }
  return entry.promise;
}

async function openNewConversation(payload) {
  const row = await BackendAdapter.createConversation(payload);
  const tab = S.tabs.find(t => t.id === row.id) || createTab({id: row.id, title: row.title});
  if (!S.tabs.includes(tab)) S.tabs.unshift(tab);
  hydrateHomepageProjects();
  await BackendAdapter.switchConversation(tab.id);
  S.tabs=S.tabs.filter((value,index)=>index<(S.conversationPaging?.page_size || 24)||value.id===S.activeTabId||hasUploadDraft(value)||value.history.some(item=>['sending','waiting'].includes(item.delivery)));
  return tab;
}

async function refreshConversationActivity() {
  if (document.hidden) return;
  const page=S.conversationPaging?.page || 1;
  const request = S.conversationRequest;
  try {
    const result=await BackendAdapter.listConversations(page);
    if (request !== S.conversationRequest || page !== (S.conversationPaging?.page || 1)) return;
    mergeConversationPage(result);S.listSyncError=null;
    renderTopTabs();renderHeaderBar();
  } catch (error) {
    if (request !== S.conversationRequest || page !== (S.conversationPaging?.page || 1)) return;
    S.listSyncError=error.message;renderHeaderBar();
  }
}


function runOfflineDirectorFlow(tab, userText, opts = {}) {
  const cleanTitle = opts.title || userText.replace(/[，。！？\s].*$/, "").slice(0, 12) || "新短片方案";
  const isFree = /自由|原创|2\s*镜|两镜|4\s*镜|四镜/.test(userText) && !opts.forceTemplate;
  const view = buildMockView({
    title: cleanTitle,
    topic: userText,
    isTemplate: !isFree,
    cover: opts.cover || HOME_ART.gold,
    aspect_ratio: /竖屏|9:16/.test(userText) ? "9:16" : /宽银幕|21:9/.test(userText) ? "21:9" : "16:9",
    resolution: /480/.test(userText) ? "480p" : /1080/.test(userText) ? "1080p" : "720p",
    enable_audio: !/纯音乐|不要对白|无对白/.test(userText),
  });

  tab.title = view.overview.title;
  tab.runId = view.run_id;
  tab.view = view;
  tab.phase = "PLAN";
  tab.busy = true;
  S.planArrivedFlag = true;

  tab.history.push({ kind: "user", id: uid(), text: userText, attachments: [...S.stagedUploads] });
  S.stagedUploads = [];
  S.citedRefs = [];
  S.pendingScrollBottom = true;
  renderStudio();

  setTimeout(() => {
    tab.busy = false;
    tab.history.push({
      kind: "tool",
      toolCallId: uid(),
      toolName: "plan_init",
      status: "done",
      durationMs: 620,
      result: { run_id: view.run_id, shots: view.readable_shots.length },
    });
    tab.history.push({
      kind: "assistant",
      id: uid(),
      text: `已为你整理好「${view.overview.title}」的创作方案与单图锁定设定。点击下方「调整 ▾」可直接修改画幅、清晰度、声画或分镜，确认后立即开始首镜试拍。`,
    });
    tab.history.push({
      kind: "plan_card",
      id: uid(),
      run_id: view.run_id,
      title: view.overview.title,
      aspect_ratio: view.overview.aspect_ratio,
      resolution: view.overview.resolution,
      total_shots: view.overview.total_shots,
      generate_shots: view.overview.summary.generate_shots,
      reuse_shots: view.overview.summary.reuse_clean_shots,
      characters: view.bound_characters.map((c) => ({ name: c.canonical_name, local_path: c.selected_view_local })),
    });
    tab.pendingGates = [
      {
        id: `gate-smoke-${uid()}`,
        method: "confirm",
        title: "确认开拍规格并首镜试拍",
        message: "首镜试拍完成后自动做基础技术检查；内容、台词和口型请先预览，有问题再定向审片。",
        gateMeta: {
          target_phase: "SMOKE",
          title: "确认开拍规格并首镜试拍",
          primary_label: "确认并开拍第 1 镜",
          characters: view.bound_characters.map((c) => ({ name: c.canonical_name, local_path: c.selected_view_local })),
          items: view.readable_shots.slice(0, 2).map((s) => ({
            label: `第 ${String(s.index).padStart(2, "0")} 镜 · ${s.title}`,
            sub: `${s.duration_sec}s · ${s.mode_label}`,
            visual: s.visual,
            local_path: s.source_clip_local,
          })),
        },
      },
    ];
    S.pendingScrollBottom = true;
    renderStudio();
  }, 520);
}

function advanceOfflineAfterGate(tab, req, draft, metrics) {
  const target = req.gateMeta?.target_phase || "SMOKE";
  const view = tab.view;
  if (!view) return;

  // Apply Scheme A selections to mock view
  view.overview.aspect_ratio = draft.aspect_ratio;
  view.overview.resolution = draft.resolution;
  for (const sh of view.readable_shots) {
    if (draft.shotStates[sh.shot_id]) {
      sh.shot_state = draft.shotStates[sh.shot_id];
      sh.status_label = sh.shot_state === "skip" ? "已跳过" : sh.shot_state === "reuse_clean" ? "复用参考片" : sh.status === "completed" ? "已完成" : "待拍摄";
    }
    if (sh.shot_state === "generate") {
      sh.mode_label = draft.enable_audio ? "多图配干声重拍" : "定妆图生视频";
    }
  }
  recomputeMockViewSummary(view);

  const summaryText =
    target === "BATCH"
      ? `续拍剩余 ${metrics.genCount} 镜 · ${draft.aspect_ratio} · ${draft.resolution}`
      : `${draft.aspect_ratio} ${aspectLabel(draft.aspect_ratio)} · ${draft.resolution} · 拍 ${metrics.genCount} 镜 · ${draft.enable_audio ? "人声对白" : "纯音乐"}`;

  tab.pendingGates = tab.pendingGates.filter((g) => g.id !== req.id);
  S.gateDrafts.delete(req.id);
  tab.history.push({
    kind: "receipt",
    id: `rcp-${uid()}`,
    title: req.gateMeta?.title || "规格确认",
    summary: summaryText,
    detail: `画幅 ${draft.aspect_ratio} · 清晰度 ${draft.resolution} · ${draft.enable_audio ? "人声对白" : "纯音乐"} · 约 ${metrics.durationSec} 秒`,
    confirmed: true,
    thumb_path: view.bound_characters?.[0]?.selected_view_local || null,
  });

  // Start simulated non-blocking background job
  const jobId = `job-${uid()}`;
  tab.phase = target;
  view.phase = target;
  S.activeJobs = [
    {
      job_id: jobId,
      phase: target === "BATCH" ? "批量续拍" : "首镜试拍",
      status: "running",
      started_at: Date.now(),
      shot_ids: target === "BATCH" ? view.readable_shots.filter((s) => s.shot_state === "generate" && s.status !== "completed").map((s) => s.shot_id) : ["shot_01"],
      completed_count: 0,
      total_count: target === "BATCH" ? Math.max(1, metrics.genCount - 1) : 1,
      latest_message: "已提交 Wan 3.0 全能参考（ref2v）渲染，正在合成动态画面…",
      progress_log: [{ message: "上传角色单图锁定参考与画风抽帧" }, { message: `应用规格：${draft.aspect_ratio} · ${draft.resolution} · ${draft.enable_audio ? "含干声" : "纯视觉"}` }],
    },
  ];
  S.pendingScrollBottom = true;
  renderStudio();

  setTimeout(() => {
    S.activeJobs = [];
    if (target === "SMOKE") {
      const sh1 = view.readable_shots[0];
      if (sh1) {
        sh1.status = "completed";
        sh1.status_label = "试拍完成";
        sh1.generated_local_path = HOME_ART.gold || HOME_ART.hero;
        sh1.takes = [
          { version: 1, local_path: HOME_ART.gold || HOME_ART.hero },
        ];
        sh1.latest_qc_report = {
          verdict: "pass",
          passed: true,
          shot_id: "shot_01",
          title: sh1.title,
          engine: "L0",
          audit_scope: { audio_evidence: "technical_only", semantic_review: false },
          summary: "演示技术检查：文件可读取、时长与尺寸符合示例；未检查内容、台词或口型。",
          tech_checks: { duration_sec: 5, width: draft.aspect_ratio === "9:16" ? 480 : 854, height: draft.aspect_ratio === "9:16" ? 854 : 480, has_audio: draft.enable_audio, is_silent_audio: false },
          issues: [],
        };
        view.artifacts.push({
          id: "shot:shot_01",
          folder: "shots",
          folder_label: "分镜视频",
          kind: "image",
          label: `第 01 镜 · ${sh1.title}`,
          sub: `${draft.aspect_ratio} · ${draft.resolution}`,
          target_kind: "shot",
          target_id: "shot_01",
          local_path: sh1.generated_local_path,
          status: "completed",
          qc_verdict: "pass",
          qc_report: sh1.latest_qc_report,
          visual: sh1.visual,
          dialogue: sh1.dialogue,
          takes: sh1.takes,
          active_take_index: 0,
        });
      }
      recomputeMockViewSummary(view);
      tab.history.push({
        kind: "media",
        id: uid(),
        title: "首镜试拍产出（shot_01 · Wan 3.0）",
        items: [{ type: "image", label: `第 01 镜样片 · ${draft.aspect_ratio} ${draft.resolution}`, local_path: HOME_ART.gold || HOME_ART.hero }],
      });
      tab.history.push({ kind: "qc_report", id: uid(), report: sh1.latest_qc_report });
      const remain = view.readable_shots.filter((s) => s.shot_state === "generate" && s.status !== "completed");
      if (remain.length) {
        tab.pendingGates = [
          {
            id: `gate-batch-${uid()}`,
            method: "confirm",
            title: `照这样拍完剩余 ${remain.length} 镜`,
            message: "首镜试拍基础技术检查已通过（演示），未验证内容、台词或口型；确认后续拍余下镜头。",
            gateMeta: {
              target_phase: "BATCH",
              title: `确认续拍剩余 ${remain.length} 镜`,
              primary_label: `照这样拍完剩余 ${remain.length} 镜`,
              target_shots_count: remain.length,
              items: remain.map((s) => ({ label: `第 ${String(s.index).padStart(2, "0")} 镜 · ${s.title}`, sub: `${s.duration_sec}s`, visual: s.visual, local_path: s.source_clip_local })),
            },
          },
        ];
      }
    } else {
      for (const sh of view.readable_shots) {
        if (sh.shot_state === "generate") {
          sh.status = "completed";
          sh.status_label = "已完成";
          sh.generated_local_path = sh.source_clip_local || HOME_ART.rail;
          if (!view.artifacts.some((a) => a.id === `shot:${sh.shot_id}`)) {
            view.artifacts.push({
              id: `shot:${sh.shot_id}`,
              folder: "shots",
              folder_label: "分镜视频",
              kind: "image",
              label: `第 ${String(sh.index).padStart(2, "0")} 镜 · ${sh.title}`,
              sub: `${draft.aspect_ratio} · ${draft.resolution}`,
              target_kind: "shot",
              target_id: sh.shot_id,
              local_path: sh.generated_local_path,
              status: "completed",
              visual: sh.visual,
            });
          }
        }
      }
      tab.phase = "POST";
      view.phase = "POST";
      view.post_outputs = [{ preset: tab.selectedPresetId, local_path: HOME_ART.hero || HOME_ART.gold }];
      view.artifacts.push({
        id: "post:0",
        folder: "outputs",
        folder_label: "成片交付",
        kind: "image",
        label: `${view.overview.title} · 成片 v1`,
        sub: `${draft.aspect_ratio} · ${draft.resolution} · ✦0 可随时重剪`,
        local_path: HOME_ART.hero || HOME_ART.gold,
        status: "completed",
      });
      recomputeMockViewSummary(view);
      tab.history.push({
        kind: "assistant",
        id: uid(),
        text: "全部镜头已拍完并完成后期合片！你可以在顶部「导演手记 → 后期 ✦0」里随时切换 6 套剪辑预设重剪，或直接点击拍片档案预览与导出。",
      });
      tab.history.push({
        kind: "media",
        id: uid(),
        title: "后期合片交付（✦0 随时重剪）",
        items: [{ type: "image", label: `${view.overview.title} · 成片 v1`, local_path: HOME_ART.hero || HOME_ART.gold }],
      });
    }
    S.pendingScrollBottom = true;
    renderStudio();
  }, 1600);
}

/* ─── Core User Actions (Dual Mode) ──────────────────────────────────────── */
async function sendMessage(rawText, tab = activeTab()) {
  const text = String(rawText ?? S.inputText).trim();
  if (!text && !tab?.stagedUploads.length && !tab?.citedRefs.length) return;
  tab ||= await createLiveTab();
  if (tab.uploading || tab.uploadQueue?.length) {
    showToast(tab.uploading ? "附件上传中，请稍候" : "请先移除未上传的文件");
    return;
  }
  const cites = tab.citedRefs.map(ref => ref.promptText).join("；");
  const message = (cites ? "[引用素材：" + cites + "]\n" : "") +
    (text || "我附上了参考素材，请帮我设计创作方案。");
  const attachments = [...tab.stagedUploads, ...tab.citedRefs.map(({asset_id,label}) => ({asset_id,label}))];
  const uploads = [...new Set(attachments.map(asset => asset.upload_id || asset.asset_id).filter(Boolean))];
  if (uploads.length > S.maxInputFiles) {
    showToast(`每条消息最多附带 ${S.maxInputFiles} 个文件`);
    return;
  }
  const requestId = uid();
  const item = {kind: "user", id: requestId, requestId, text: message, attachments,
                uploads, sandboxHarness: S.sandboxHarness || null, sentAt: Date.now(), delivery: "sending"};
  try {
    const key = "xiaobai:pending:" + tab.id;
    if (localStorage.getItem(key)) { showToast("请等待上一条消息提交完成"); return; }
    localStorage.setItem(key, JSON.stringify(item));
    localStorage.removeItem("xiaobai:draft:" + tab.id);
  } catch { showToast("浏览器无法保存草稿，请释放存储空间后重试"); return; }
  tab.history.push(item);
  tab.inputText = "";
  tab.stagedUploads.splice(0);
  tab.citedRefs.splice(0);
  if (activeTab() === tab) {
    S.inputText = "";
    S.pendingScrollBottom = true;
    renderStudio();
  }
  await deliverMessage(tab, item);
}

async function deliverMessage(tab, item) {
  const waiting=S.tabs.flatMap(value=>value.history).filter(value=>value!==item&&['sending','waiting'].includes(value.delivery)).length;
  if(waiting>=(S.browser.waiting_message_limit || 3)) {
    item.delivery='failed';item.sendError='等待提交的内容较多，请先处理已有等待，再点击重试';
    if(activeTab()===tab)renderChatStream();return;
  }
  const generation = item.sendGeneration = (item.sendGeneration || 0) + 1;
  item.waitCancelled = false;
  try { localStorage.setItem("xiaobai:pending:" + tab.id, JSON.stringify(item)); } catch { /* existing draft remains */ }
  item.delivery = "sending";
  if (activeTab() === tab) renderChatStream();
  try {
    const result = await BackendAdapter.sendPrompt(tab.id, item.text, item.uploads, item.requestId, item.sandboxHarness, () => {
      item.delivery = "waiting";
      if (activeTab() === tab) renderChatStream();
    }, () => !item.waitCancelled && item.sendGeneration === generation);
    if (result.waiting_cancelled) return;
    if (!item.acknowledged) {
      Object.assign(item, {id: result.turn_id, delivery: "queued", queued: true, acknowledged: true});
    }
    try{if(localStorage.getItem("xiaobai:entry-draft")===item.text)localStorage.removeItem("xiaobai:entry-draft");}catch{}
    try {
      const key = "xiaobai:pending:" + tab.id;
      if (JSON.parse(localStorage.getItem(key) || "null")?.requestId === item.requestId) localStorage.removeItem(key);
    } catch { showToast("消息已收到，但浏览器未能清理本地草稿，请勿重复发送"); }
  } catch (error) {
    if (!item.acknowledged) {
      item.delivery = "failed";
      item.sendError = error.name === "TimeoutError" ? "发送超时，请先核对原对话" :
        (error.sideEffectState === "none" ? "消息未受理：" : "发送未确认：") + error.message;
      try {
        const key = "xiaobai:pending:" + tab.id;
        if (JSON.parse(localStorage.getItem(key) || "null")?.requestId === item.requestId) {
          localStorage.setItem(key, JSON.stringify(item));
        }
      } catch { /* Keep the in-memory draft. */ }
    }
  } finally {
    if (activeTab() === tab) renderChatStream();
  }
}

async function confirmGateWithSchemeA(gateId) {
  const tab = activeTab();
  const req = tab?.pendingGates.find(gate => gate.id === gateId);
  if (!req) return;
  const draft = ensureGateDraft(req, tab.view);
  if (draft.submitting) return;
  draft.submitting = true;
  renderChatStream();
  try {
    if (req.quote?.domain) {
      if (req.quote.direct && req.quote.items.some(item => directReferenceLabel(item) === null)) {
        throw Error(INVALID_QUOTE_REFERENCES);
      }
      if (!req.quote.direct && ['image','video'].includes(req.quote.domain)) {
        const settings = mediaGateSettings(req, tab);
        if (settings.storageError) throw Error(settings.storageError);
        if (settings.completed) return;
        const updates = mediaGateUpdates(settings);
        if (settings.request || Object.keys(updates).length) {
          if (!settings.request) settings.request = {id: uid(), runId: req.runId || tab.runId, updates};
          saveMediaGateSettings(tab, req, settings);
          const request = settings.request;
          await BackendAdapter.action(tab.id, 'revise_approval', {
            run_id: request.runId, approval_id: req.id, updates: request.updates,
          }, request.id);
          settings.completed = true;
          clearMediaGateSettings(tab, req.id);
          showToast('规格已保存，请查看新的确认卡');
          return;
        }
      }
      const submission=startGenerationSubmission(tab,req,'正在发送确认…');
      submission.fromClick=true;
      await BackendAdapter.respondUi({id:req.id,confirmed:true},tab.id);
      return;
    }
    if (!draft.isTemplateMultiShot && draft.targetShotCount !== draft.origShotCount) {
      await BackendAdapter.respondUi({id: req.id, confirmed: false}, tab.id);
      await BackendAdapter.sendPrompt(tab.id, "请把当前方案重排为 " + draft.targetShotCount + " 镜，画幅 " +
        draft.aspect_ratio + "，分辨率 " + draft.resolution + "，" +
        (draft.enable_audio ? "人声对白" : "纯音乐") + "，完成后给我新的确认报价。", []);
      return;
    }
    const updates = {};
    for (const key of ["aspect_ratio", "resolution", "enable_audio"]) {
      if (draft[key] !== draft["orig_" + key]) updates[key] = draft[key];
    }
    const shots = Object.fromEntries(Object.entries(draft.shotStates)
      .filter(([id, state]) => draft.origShotStates[id] !== state));
    if (Object.keys(shots).length) updates.shot_states = shots;
    if (Object.keys(updates).length) {
      await BackendAdapter.action(tab.id, "revise_approval", {run_id: tab.runId, approval_id: req.id, updates});
      showToast("规格已保存，请确认新报价");
      return;
    }
    const submission = startGenerationSubmission(tab, req, "正在发送生成确认…");
    submission.fromClick = true;
    if (activeTab() === tab) renderChatStream();
    await BackendAdapter.respondUi({id: req.id, confirmed: true}, tab.id);
  } catch (error) {
    const submission = tab.generationSubmissions.get(req.id);
    if (submission && !submission.receiptId) tab.generationSubmissions.delete(req.id);
    showToast(error.message);
  } finally {
    draft.submitting = false;
    if (activeTab() === tab) renderChatStream();
  }
}

// Local files live only in this page, never in stored drafts.
window.addEventListener("beforeunload", event => {
  if (!S.tabs.some(hasUploadDraft)) return;
  event.preventDefault();
  event.returnValue = true;
});

function uploadRows(owner, cardId = "") {
  if (!owner.uploadQueue?.length) return "";
  return '<div class="upload-list">' + owner.uploadQueue.map(item => {
    const action = cardId ? "interactionUpload" : "upload";
    const value = cardId ? cardId + "|" + item.key : item.key;
    return `<div class="upload-item" data-render-key="${item.key}">
      <span class="upload-name" title="${esc(item.file.name)}">${esc(item.file.name)}</span>
      <span id="upload-${item.key}" class="upload-phase">${esc(item.phase)}</span>
      ${item.failed && item.canRetry ? B(action+"Retry", "继续上传", "chip", value) : ""}
      ${B(action+"Remove", item === owner.uploadQueue[0] && owner.uploading ? "取消" : "移除", "chip", value)}
      ${item.failed ? `<span role="alert">${esc(item.failed)}</span>` : ""}
    </div>`;
  }).join("") + '</div>';
}

function renderUploads(tab, owner) {
  if (activeTab() !== tab) return;
  if (owner === tab) renderComposer();
  else renderChatStream(true);
}

function uploadCurrent(tab, owner) {
  if (!S.tabs.includes(tab)) return false;
  if (owner === tab) return true;
  const card = tab.interactions.get(owner.id);
  return tab.interactionDrafts.get(owner.id) === owner && card?.status === "pending" &&
    card.revision === owner.uploadRevision && card.allow_upload;
}

function queueUploads(tab, owner, files) {
  if (!files.length || owner.uploadQueue?.length) return;
  if (!hasUploadDraft(tab) && S.tabs.filter(hasUploadDraft).length >= (S.browser.tab_cache_limit || 3)) {
    showToast("请先发送或移除其他对话中待发送的文件");
    return;
  }
  owner.uploadQueue = Array.from(files, file => ({file, key:uid(), phase:"等待上传",
    bossOrigin: S.bootstrapLimits?.direct_upload === true ? S.bootstrapLimits.boss_origin : null}));
  if (owner !== tab) owner.uploadRevision = owner.revision;
  return runUploads(tab, owner);
}

async function runUploads(tab, owner) {
  if (owner.uploading) return;
  owner.uploading = true;
  try {
    while (owner.uploadQueue.length && uploadCurrent(tab, owner)) {
      const item = owner.uploadQueue[0];
      item.phase = "准备上传";
      item.failed = "";
      item.controller = new AbortController();
      renderUploads(tab, owner);
      const progress = (phase, percent) => {
        if (!uploadCurrent(tab, owner) || owner.uploadQueue[0] !== item) {
          cancelAttachment(item);
          return;
        }
        const label = percent == null ? phase : phase + " " + percent + "%";
        if (item.phase === label) return;
        item.phase = label;
        if (activeTab() !== tab) return;
        const status = document.getElementById("upload-" + item.key);
        if (status) status.textContent = label;
      };
      try {
        const asset = await BackendAdapter.uploadFile(item.file, tab.id, item.controller.signal, progress, item);
        if (item.controller.signal.aborted || !uploadCurrent(tab, owner) || owner.uploadQueue[0] !== item) continue;
        if (owner === tab) tab.stagedUploads.push(asset);
        else {
          owner.assets.push(asset);
          try { saveInteractionDraft(tab, owner); }
          catch { owner.error = "文件已上传，草稿未保存，请保留此页面"; }
        }
        owner.uploadQueue.shift();
      } catch (error) {
        if (item.controller.signal.aborted) continue;
        item.phase = item.phase.replace(/ \d+%$/, "") + "未完成";
        const reason = error.name === "TimeoutError" ? "请求超时" :
          error instanceof SyntaxError ? "未收到有效回执" :
          error instanceof DOMException || error instanceof TypeError ? "浏览器无法完成文件上传" : error.message;
        item.canRetry = attachmentSessions.has(item) && ![401,403,404,409,410,413,422].includes(error.status);
        const guidance = item.canRetry ? "可在本页继续上传" : error.sideEffectState === "none" ? "请移除后重新选择文件" : "请先到对话文件核对，再移除本项";
        item.failed = reason + "。" + guidance;
        break;
      }
    }
  } finally {
    owner.uploading = false;
    if (!uploadCurrent(tab, owner)) {
      if (owner.uploadQueue.length) cancelAttachment(owner.uploadQueue[0]);
      owner.uploadQueue = [];
    }
    renderUploads(tab, owner);
  }
}

function retryQueuedUpload(tab, owner, key) {
  const item = owner.uploadQueue?.[0];
  if (!item?.failed || !item.canRetry || owner.uploading || item.key !== key || !uploadCurrent(tab, owner)) return;
  return runUploads(tab, owner);
}

function removeQueuedUpload(tab, owner, key) {
  const item = owner.uploadQueue?.find(row => row.key === key);
  if (!item) return;
  const first = item === owner.uploadQueue[0];
  owner.uploadQueue.splice(owner.uploadQueue.indexOf(item), 1);
  cancelAttachment(item);
  if (first && !owner.uploading && owner.uploadQueue.length) return runUploads(tab, owner);
  renderUploads(tab, owner);
}

async function handleSelectedFiles(files) {
  if (!files?.length) return;
  const tab = activeTab() || await createLiveTab();
  if (tab.uploading || tab.uploadQueue?.length) {
    showToast("请先完成或移除当前上传");
    return;
  }
  const selected = new Set([...tab.stagedUploads, ...tab.citedRefs]
    .map(asset => asset.upload_id || asset.asset_id).filter(Boolean));
  if (selected.size + files.length > S.maxInputFiles) {
    showToast(`每条消息最多附带 ${S.maxInputFiles} 个文件`);
    return;
  }
  S.refMode = null;
  return queueUploads(tab, tab, files);
}

async function loadCatalogPage(page=1) {
  const request=S.catalogRequest=Symbol();
  try {
    const data=await BackendAdapter.listCatalog(page,S.catalogQuery,S.catalogFilter);
    if(S.catalogRequest!==request)return;
    const items=data.results || data.items || [];
    S.catalogCharacters=items.filter(x=>x.entity_type==='character');
    S.catalogBlueprints=items.filter(x=>x.entity_type==='blueprint');
    S.catalogPaging={...data,page:data.page || page};S.catalogLoaded=true;
    if(S.modal?.type==='catalog')renderLayer();
  } catch(error){showToast(error.message);}
}

async function openCatalogSheet() {
  S.modal={type:'catalog'};renderLayer();
  if(S.mode==='live')await loadCatalogPage();
  else {
    S.catalogCharacters=MOCK_CATALOG_ITEMS.filter(x=>x.entity_type==='character');
    S.catalogBlueprints=MOCK_CATALOG_ITEMS.filter(x=>x.entity_type==='blueprint');S.catalogLoaded=true;renderLayer();
  }
}

function citeArtifact(artifact) {
  if (!artifact) return;
  const key = artifact.asset_id || artifact.local_path || artifact.id || artifact.label;
  const preview = {kind:artifact.kind || artifact.type || "image",label:artifact.label,
    local_path:artifact.local_path,url:artifact.url,asset_id:artifact.asset_id};
  if (!S.citedRefs.some((r) => r.key === key)) {
    S.citedRefs.push({
      asset_id: artifact.asset_id,
      key, preview,
      label: artifact.label || "参考素材",
      thumbPath: artifact.local_path || null,
      promptText: artifact.target_id ? `${artifact.label}（${artifact.target_id}）` : artifact.label || "参考素材",
    });
  }
  S.modal = null;
  renderComposer();
  renderLayer();
  $("#text")?.focus();
}

function prefillComposer(prefix) {
  S.inputText = prefix;
  renderComposer();
  const ta = $("#text");
  if (ta) {
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  }
}

/* ─── Unified Action Dispatcher ──────────────────────────────────────────── */
async function performAction(a, v = "") {
  const tab = activeTab();
  if (a.startsWith('interaction')) return interactionAction(a, v, tab);
  switch (a) {
    case "copyDiagnostics": {
      const target = S.tabs.find(item => item.id === v);
      if (!target || S.mode !== "live") return;
      const text = [["会话",target.id],["作品",target.runId],["排查编号",target.lastReference]]
        .filter(([,id]) => typeof id === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(id))
        .map(([label,id]) => label+" "+id).join("\n");
      const panel = S.modal;
      try { await navigator.clipboard.writeText(text); showToast("已复制排查信息"); }
      catch {
        if (activeTab() === tab && S.modal === panel && S.tabs.includes(target)) {
          S.modal = {type:"diagnostics",text}; renderLayer();
        }
      }
      return;
    }
    case 'openCredits':
      if (S.mode === 'live' && S.modal?.type !== 'credits') {
        S.modal = {type: 'credits', abort: new AbortController()};
        renderLayer();
      }
      return;
    case 'openAgentSettings':
      if (tab && S.mode === 'live') { S.modal = {type:'agentSettings', cid:tab.id}; renderLayer(); }
      return;
    case 'retryChatImage': {
      const [id,indexText]=v.split('|'),index=Number(indexText);
      const item=tab?.history.find(row=>row.id===id);
      if (!item || !item.items?.[index]) return;
      if (item.failedImages) delete item.failedImages[index];
      (item.imageRetries ||= {})[index]={src:resolveMediaSrc(item.items[index]),at:Date.now()};
      renderChatStream();
      return;
    }
    case "showActiveTask": {
      const cards = $$("#chat [data-live-job], #chat [data-generation-submission]");
      const card = cards.reverse().find((item) => item.dataset.liveJob ||
        !tab?.generationSubmissions.get(item.dataset.generationSubmission)?.finished);
      card?.scrollIntoView({block: "nearest"});
      return;
    }
    case "showLatestTrial": {
      const result = tab?.history.find((entry) => entry.id === tab.latestTrialResult);
      const index = result?.items.findIndex((item) => item.type === "video" && resolveMediaSrc(item));
      if (index >= 0) await performAction("previewChatMedia", `${result.id}|${index}`);
      return;
    }
    case "previewAttachment": {
      const asset=findChatAttachment(tab,v);if(!asset)return;
      const kind=attachmentPreviewKind(asset),endpoint=fileEndpoint(asset.url);
      if(!endpoint)return;
      if(kind==="text"){await openTextAttachment(asset);return;}
      if(!["image","video","audio"].includes(kind))return;
      endpoint.searchParams.delete("download");S.modal?.abort?.abort();
      S.modal={type:"preview",artifact:{kind,label:asset.filename || asset.label,url:endpoint.href,asset_id:asset.upload_id || asset.asset_id}};
      renderLayer();return;
    }
    case "previewTextAttachment": {
      const asset=findChatAttachment(tab,v);if(asset)await openTextAttachment(asset);return;
    }
    case "cancelWaiting": {
      const item = tab?.history.find(entry => entry.requestId === v && entry.delivery === "waiting");
      if (item) {
        item.waitCancelled = true;
        item.delivery = "failed";
        item.sendError = "已取消等待，内容保留，可重试";
        localStorage.removeItem("xiaobai:pending:" + tab.id);
        renderChatStream();
      }
      return;
    }
    case "retryMessage": {
      const item = tab?.history.find((entry) => entry.requestId === v && entry.delivery === "failed");
      const pending = JSON.parse(localStorage.getItem("xiaobai:pending:" + tab.id) || "null");
      if (pending && pending.requestId !== item?.requestId) { showToast("请等待上一条消息提交完成"); return; }
      if (item) await deliverMessage(tab, item);
      return;
    }
    case "historyOlder": await browseHistory("older");return;
    case "historyNewer": await browseHistory("newer");return;
    case "historyLatest": await browseHistory("latest");return;
    case "closeLayer":
      S.modal?.abort?.abort();
      S.modal = null;
      renderLayer();
      renderArchiveStrip();
      return;

    case "toggleArchive":
      if (!tab) return;
      stopArchiveIntro();
      tab.archiveExpanded = !tab.archiveExpanded;
      renderArchiveStrip();
      renderTopTabs();
      return;
    case "openCloud":
      S.modal = { type: "cloud" };
      renderLayer();
      return;

    case "openConversationFiles": {
      if (!tab) return;
      const panel = {type: "conversationFiles", cid: tab.id};
      S.modal = panel;
      renderLayer();
      try {
        panel.files = await BackendAdapter.listFiles(tab.id);
      } catch (error) {
        panel.error = error.message;
      }
      if (S.modal === panel) renderLayer();
      return;
    }

    case "openFileTransfer": {
      const panel = S.modal;
      if (panel?.type !== "conversationFiles") return;
      const [section, index] = v.split(":");
      const file = v ? panel.files?.[section]?.[Number(index)] : null;
      if (v && !file) return;
      S.modal = {type: "fileTransfer", cid: panel.cid, file};
      renderLayer();
      return;
    }

    case "submitFileTransfer": {
      const modal = S.modal;
      if (modal?.type !== "fileTransfer" || modal.pending) return;
      modal.url = $("#transfer-url")?.value.trim() || "";
      modal.name = $("#transfer-name")?.value.trim() || "";
      modal.error = "";
      if (!modal.url) {
        modal.error = "请输入文件链接";
        renderLayer();
        return;
      }
      modal.pending = true;
      renderLayer();
      try {
        await BackendAdapter.transferFile(modal.cid, modal.file, modal.url, modal.name);
        showToast(modal.file ? "文件已上传到目标链接" : "文件已导入当前对话");
        if (S.modal === modal && activeTab()?.id === modal.cid) await performAction("openConversationFiles");
      } catch (error) {
        modal.error = error.message;
      } finally {
        modal.pending = false;
        if (S.modal === modal) renderLayer();
      }
      return;
    }

    case "openCatalog":
      S.refMode = null;
      renderComposer();
      await openCatalogSheet();
      return;

    case "openProjects":
      S.modal = { type: "projects" };renderLayer();
      await Promise.all([loadConversationPage(S.conversationPaging?.page || 1),loadRuns()]);
      if (S.modal?.type==='projects') renderLayer();
      return;
    case "conversationListPage": await loadConversationPage(Number(v));return;
    case "runListPage": await loadRuns(null,Number(v));renderLayer();return;
    case "presetListPage": await loadPresetPage(Number(v));return;
    case "fileListPage": {
      const panel=S.modal;if(panel?.type!=='conversationFiles')return;
      try {const files=await BackendAdapter.listFiles(panel.cid,Number(v));if(S.modal===panel){panel.files=files;panel.error=null;renderLayer();}}
      catch(error){showToast(error.message);}return;
    }

    case "togglePlan": {
      const targetTab = S.tabs.find((t) => t.id === v) || tab;
      if (!targetTab || !targetTab.view) return;
      if (targetTab.id !== S.activeTabId) {
        S.activeTabId = targetTab.id;
        targetTab.planOpen = true;
      } else {
        targetTab.planOpen = !targetTab.planOpen;
      }
      renderTopTabs();
      renderPlanNotebook();
      return;
    }

    case "openPlanShots": {
      const [tabId, runId] = v.split("|");
      const targetTab = S.tabs.find((t) => t.id === tabId) || tab;
      if (targetTab && runId && targetTab.view?.run_id !== runId) await loadRunView(runId, targetTab);
      if (!targetTab || !targetTab.view) return;
      targetTab.planOpen = true;
      targetTab.planSubTab = "shots";
      renderTopTabs();
      renderPlanNotebook();
      return;
    }

    case "planSubTab":
      if (tab) {
        tab.planSubTab = v;
        renderPlanNotebook();
      }
      return;

    case "switchTab":
    case "switchTabAndClose": {
      if (tab) {
        tab.scrollTop = $("#chat")?.scrollTop || 0;
        tab.inputText = S.inputText;
      }
      const next = S.tabs.find((t) => t.id === v);
      if (!next) return;
      next.readyDot = false;
      if (a === "switchTabAndClose") S.modal = null;
      if (S.mode === "live" && BackendAdapter.supportsConversations) {
        await BackendAdapter.switchConversation(next.id).catch(() => {});
      }
      renderStudio();
      return;
    }

case "newChat": {
      try {
        if (tab) tab.inputText = S.inputText;
        S.modal = null;
        await createLiveTab();
        $("#text")?.focus();
      } catch (error) {
        showToast("新建失败：" + error.message);
      }
      return;
    }

    case "copyChat":
      try {
        S.modal = null;
        await createLiveTab({title: (tab.title + " · 对比").slice(0, 100), copy_from: tab.id});
      } catch (error) { showToast(error.message); }
      return;

    case "logout":
      try {
        await BackendAdapter.json("logout", {method: "POST", body: "{}"}, {
          status: 200, valid: row => row.ok === true, message: "退出结果尚未确认，请刷新核对登录状态",
        });
        loginPage();
      } catch (error) { showToast(error.name === "TimeoutError" ? "退出超时，请核对登录状态" : error.message); }
      return;

    case "requestResetTab":
      S.modal = { type: "projects", remove: v };
      renderLayer();
      return;

    case "askDeleteTab":
      S.modal = { type: "projects", remove: v };
      renderLayer();
      return;

    case "cancelDeleteTab":
      S.modal = { type: "projects" };
      renderLayer();
      return;

    case "confirmDeleteTab": {
      if (S.mode === "offline") {
        S.tabs = S.tabs.filter((t) => t.id !== v);
        if (!S.tabs.length) S.tabs.push(createTab({ title: "新对话" }));
        S.activeTabId = S.tabs[0].id;
        S.modal = null;
        renderStudio();
        showToast("已清空对话");
        return;
      }
      const target = S.tabs.find(item => item.id === v);
      if (!target || target.deleting) return;
      target.deleting = true;
      try {
        const result = await BackendAdapter.deleteConversation(v);
        S.modal = null;
        renderStudio();
        showToast(result?.creationError
          ? "对话已移除，新建失败，请点击“新建对话”重试：" + result.creationError
          : "已移除对话");
      } catch (e) {
        showToast(e.status >= 400 && e.status < 500
          ? "移除失败：" + e.message
          : "暂时无法确认是否已移除，请刷新核对：" + e.message);
      } finally {
        target.deleting = false;
      }
      return;
    }

    case "loadHistoryRun": {
      S.modal = null;
      await loadRunView(v);
      renderStudio();
      return;
    }

    /* ─── Scheme A Gate Interactive Controls ─── */
    case "toggleGateFormat": {
      const req = tab?.pendingGates.find((g) => g.id === v);
      if (!req) return;
      const draft = ensureGateDraft(req, tab.view);
      draft.open = !draft.open;
      renderChatStream();
      return;
    }

    case "gatePickRatio": {
      const [gid, ratio] = v.split("|");
      const req = tab?.pendingGates.find((g) => g.id === gid);
      if (!req) return;
      ensureGateDraft(req, tab.view).aspect_ratio = ratio;
      renderChatStream();
      return;
    }

    case 'gatePickImageSetting':
    case 'gatePickVideoSetting': {
      const [gid, key, raw] = v.split('|');
      const req = tab?.pendingGates.find(gate => gate.id === gid && !gate.quote?.direct && ['image','video'].includes(gate.quote?.domain));
      if (!req) return;
      const draft = ensureGateDraft(req, tab.view);
      const settings = mediaGateSettings(req, tab);
      if (!settings.available || !Object.hasOwn(settings.options,key)) return;
      const value = [settings.original[key], ...settings.options[key]].find(choice => String(choice) === raw);
      if (value === undefined) return;
      if (draft.submitting || settings.request || settings.storageError || settings.completed ||
          (key === 'image_quality' && !settings.qualitySupported)) return;
      const previous = settings.values[key];
      settings.values[key] = value;
      try { saveMediaGateSettings(tab, req, settings); }
      catch (error) { settings.values[key] = previous; showToast(error.message || '无法保存规格草稿，请释放浏览器存储后重试'); }
      renderChatStream();
      return;
    }

    case "gatePickRes": {
      const [gid, res] = v.split("|");
      const req = tab?.pendingGates.find((g) => g.id === gid);
      if (!req) return;
      ensureGateDraft(req, tab.view).resolution = res;
      renderChatStream();
      return;
    }

    case "gatePickAudio": {
      const [gid, flag] = v.split("|");
      const req = tab?.pendingGates.find((g) => g.id === gid);
      if (!req) return;
      ensureGateDraft(req, tab.view).enable_audio = flag === "1";
      renderChatStream();
      return;
    }

    case "gatePickStrategy": {
      const [gid, strat] = v.split("|");
      const req = tab?.pendingGates.find((g) => g.id === gid);
      if (!req || !tab.view) return;
      const draft = ensureGateDraft(req, tab.view);
      draft.shotStrategy = strat;
      const shots = tab.view.readable_shots || [];
      if (strat === "full") {
        S.expandedShotCustomize.delete(gid);
        draft.shotStates = { ...draft.origShotStates };
      } else if (strat === "highlight") {
        S.expandedShotCustomize.delete(gid);
        shots.forEach((sh, i) => {
          draft.shotStates[sh.shot_id] = i === 0 || sh.is_hero_smoke_shot ? "generate" : sh.can_reuse ? "reuse_clean" : i < 2 ? "generate" : "skip";
        });
      } else {
        S.expandedShotCustomize.add(gid);
      }
      renderChatStream();
      return;
    }

    case "gateShotState": {
      const [gid, sid, st] = v.split("|");
      const req = tab?.pendingGates.find((g) => g.id === gid);
      if (!req) return;
      const draft = ensureGateDraft(req, tab.view);
      draft.shotStrategy = "custom";
      draft.shotStates[sid] = st;
      renderChatStream();
      return;
    }

    case "gatePickCount": {
      const [gid, cnt] = v.split("|");
      const req = tab?.pendingGates.find((g) => g.id === gid);
      if (!req) return;
      ensureGateDraft(req, tab.view).targetShotCount = Number(cnt) || 2;
      renderChatStream();
      return;
    }

    case "confirmGate":
      await confirmGateWithSchemeA(v);
      return;

    case "rejectGate": {
      const req = tab?.pendingGates.find((g) => g.id === v);
      if (!req) return;
      if (S.mode === "live") {
        try { await BackendAdapter.respondUi({ id: req.id, confirmed: false }, tab.id); }
        catch (error) { showToast(error.message); return; }
        if (activeTab() !== tab) return;
      } else {
        tab.pendingGates = tab.pendingGates.filter((g) => g.id !== req.id);
        tab.history.push({ kind: "receipt", id: uid(), title: "暂缓开拍", summary: "先继续调整方案", confirmed: false });
      }
      S.gateDrafts.delete(req.id);
      renderChatStream();
      prefillComposer("先暂停一下，我想调整方案：");
      return;
    }

    case "resolveSelect": {
      const [gid, opt] = v.split("|");
      if (S.mode === "live") await BackendAdapter.respondUi({ id: gid, value: opt });
      tab.pendingGates = tab.pendingGates.filter((g) => g.id !== gid);
      renderChatStream();
      return;
    }

    case "resolveInput": {
      const val = $(`#gate-inp-${v}`)?.value || "";
      if (S.mode === "live") await BackendAdapter.respondUi({ id: v, value: val });
      tab.pendingGates = tab.pendingGates.filter((g) => g.id !== v);
      renderChatStream();
      return;
    }

    /* ─── Director Plan & Post Assembly Actions ─── */
    case "setPlanShotState": {
      const [sid, st] = v.split("|");
      if (!tab?.view) return;
      if (S.mode === "offline") {
        const sh = tab.view.readable_shots.find((x) => x.shot_id === sid);
        if (sh) {
          sh.shot_state = st;
          sh.status_label = st === "skip" ? "已跳过" : st === "reuse_clean" ? "复用参考片" : "待拍摄";
          recomputeMockViewSummary(tab.view);
          renderStudio();
        }
        return;
      }
      try {
        await BackendAdapter.patchRun(tab.runId, "shot_states", { updates: { [sid]: st } });
        await loadRunView(tab.runId, tab);
      } catch (e) {
        showToast(e.message);
      }
      return;
    }

    case "pickPreset":
      if (!tab) return;
      tab.selectedPresetId = v;
      renderPlanNotebook();
      return;

    case "assembleNow": {
      if (!tab?.view) return;
      const hookVal = $("#plan-hook-input")?.value?.trim() || "";
      tab.hookTitle = hookVal;
      tab.fallbackSource = Boolean($("#plan-fallback-chk")?.checked);
      tab.postRes = $("#plan-post-res")?.value || "480p";
      if (S.mode === "offline") {
        const pName = S.presets.find((p) => p.preset_id === tab.selectedPresetId)?.name || tab.selectedPresetId;
        tab.view.post_outputs = [...(tab.view.post_outputs || []), { preset: tab.selectedPresetId }];
        tab.planOpen = false;
        tab.history.push({
          kind: "media",
          id: uid(),
          title: `后期合片完成（${pName} · ✦0）`,
          items: [{ type: "image", label: `${tab.view.overview.title} · ${pName} · ${tab.postRes}`, local_path: HOME_ART.hero || HOME_ART.gold }],
        });
        S.pendingScrollBottom = true;
        renderStudio();
        showToast(`已按「${pName}」零积分重剪`);
        return;
      }
      try {
        showToast("正在合成成片…");
        const out = await BackendAdapter.assemble(tab.runId, {
          editing_preset_id: tab.selectedPresetId,
          hook_title: hookVal,
          resolution: tab.postRes,
          fallback_source: tab.fallbackSource,
        });
        await loadRunView(tab.runId, tab);
        const items = [];
        if (out.output_video) items.push({ type: "video", label: `${out.editing_preset_name || out.editing_preset_id} · ${out.final_duration_sec}s`, local_path: out.output_video });
        if (out.contact_sheet) items.push({ type: "image", label: "成片抽帧总览", local_path: out.contact_sheet });
        if (items.length) tab.history.push({ kind: "media", id: uid(), title: "后期合片交付", items });
        tab.planOpen = false;
        S.pendingScrollBottom = true;
        renderStudio();
      } catch (e) {
        showToast(`合片失败：${e.message}`);
      }
      return;
    }

    /* ─── Preview / Archive / Catalog / Model Actions ─── */
    case "toggleFolder":
      S.folderOpen = S.folderOpen === v ? "" : v;
      renderLayer();
      return;

    case "toggleCloudGrid":
      S.cloudGrid = !S.cloudGrid;
      renderLayer();
      return;

    case "previewArtifact": {
      const art = tab?.view?.artifacts?.find((x) => x.id === v);
      if (art) {
        S.modal = { type: "preview", artifact: art, takeIdx: null };
        renderLayer();
      }
      return;
    }

    case "previewShot": {
      const art = tab?.view?.artifacts?.find((x) => x.id === `shot:${v}`);
      if (art) {
        S.modal = { type: "preview", artifact: art, takeIdx: null };
        renderLayer();
      }
      return;
    }

    case "previewChar": {
      const art = tab?.view?.artifacts?.find((x) => x.pack_id === v);
      if (art) {
        S.modal = { type: "preview", artifact: art, takeIdx: null };
        renderLayer();
      }
      return;
    }

    case "previewRawImg": {
      const [label, src] = v.split("|");
      S.modal = { type: "preview", artifact: { kind: "image", label, data_url: src } };
      renderLayer();
      return;
    }

    case "previewChatMedia": {
      const [mid, idxStr] = v.split("|");
      const entry = (tab?.historyView?.history || tab?.history || []).find((x) => x.id === mid);
      const item = entry?.items?.[Number(idxStr)];
      if (item) {
        S.modal = { type: "preview", artifact: { kind: item.type === "video" ? "video" : "image", label: item.label, local_path: item.local_path, url: item.url, asset_id: item.asset_id } };
        renderLayer();
      }
      return;
    }

    case "citeChatMedia": {
      const [mid, idxStr] = v.split("|");
      const entry = (tab?.historyView?.history || tab?.history || []).find((x) => x.id === mid);
      const item = entry?.items?.[Number(idxStr)];
      if (item) citeArtifact({...item, id: `${mid}:${idxStr}`});
      return;
    }

    case "citeArtifact": {
      const art = tab?.view?.artifacts?.find((x) => x.id === v);
      if (art) citeArtifact(art);
      return;
    }

    case "previewCite": {
      const artifact = S.citedRefs[Number(v)]?.preview;
      if (artifact) { S.modal = {type:"preview", artifact, readOnly:true}; renderLayer(); }
      return;
    }
    case "citeCurrentPreview": {
      const art = S.modal?.artifact;
      const index = S.modal?.takeIdx ?? art?.active_take_index ?? (art?.takes?.length || 0)-1;
      const take = art?.takes?.[index];
      citeArtifact(take ? {...art, id:art.id+"@"+index, asset_id:take.asset_id,
        label:art.label+" v"+(take.version || index+1), local_path:take.local_path, url:take.result_url} : art);
      return;
    }

    case "retakeCurrentPreview": {
      const a = S.modal?.artifact;
      S.modal = null;
      renderLayer();
      if (a) prefillComposer(`我想修改 ${a.label}（${a.target_id}）：`);
      return;
    }

    case "retakeShot": {
      const [sid, label] = v.split("|");
      if (tab) tab.planOpen = false;
      renderTopTabs();
      renderPlanNotebook();
      prefillComposer(`我想调整 ${label}（${sid}）：`);
      return;
    }

    case "qcRepair": {
      const [sid, sug] = v.split("|");
      await sendMessage(`请针对 ${sid} 按 VideoRead 验收问题发起返修重拍：${sug || "修正发现的问题"}`);
      return;
    }

    case "switchPreviewTake":
      if (S.modal?.type === "preview") {
        S.modal.takeIdx = Number(v);
        renderLayer();
      }
      return;

    case "restoreTake":
    case "restoreArchivedPreview": {
      const art = S.modal?.artifact;
      if (!art || !tab?.runId) return;
      const takeIndex = a === "restoreTake" ? Number(v) : S.modal.takeIdx ?? art.take_index;
      if (S.mode === "live") {
        const isDesign = String(art.id || "").startsWith("design:") || art.target_kind === "design";
        await BackendAdapter.patchRun(tab.runId, "select_take", isDesign ? { design_id: art.target_id, take_index: takeIndex } : { shot_id: art.target_id, take_index: takeIndex });
        await loadRunView(tab.runId, tab);
      }
      S.modal = null;
      renderStudio();
      showToast("已恢复所选历史版本");
      return;
    }

    case "runVideoReadPreview": {
      const a = S.modal?.artifact;
      if (!a?.target_id || !tab?.runId) return;
      if (S.mode === "offline") {
        showToast("离线演示未执行审片，不能提供验收结论");
        return;
      }
      try {
        showToast("正在提交定向审片…");
        await BackendAdapter.videoRead(tab.runId, a.target_id);
        await loadRunView(tab.runId, tab);
        const updated = tab.view?.artifacts?.find((x) => x.id === a.id);
        if (updated) S.modal = { type: "preview", artifact: updated, takeIdx: null };
        renderLayer();
      } catch (e) {
        showToast(`验收失败：${e.message}`);
      }
      return;
    }

    case "openReceipt": {
      const rcp = tab?.history.find((x) => x.kind === "receipt" && x.id === v);
      if (rcp) {
        S.modal = { type: "receipt", receipt: rcp };
        renderLayer();
      }
      return;
    }

    case "stopReply":
      if (tab?.runningTurn === v) {
        try {
          const result = await BackendAdapter.stopReply(tab.id, v);
          if (activeTab() === tab) showToast(cancellationMessages[result.status]);
        } catch (error) {
          showToast(activeTab() === tab ? error.message : "此前对话的停止回复请求 · " + error.message, 6500);
        }
      }
      return;

    case "cancelJob":
      if (tab?.jobs.has(v)) {
        try {
          const job = tab.jobs.get(v);
          const result = await BackendAdapter.cancelJob(tab.id, v);
          if (activeTab() === tab) {
            if (result.status === "cancelling" && job.kind === "run_generation") {
              if (tab.jobs.get(v) === job && !job.cannotCancel) showToast("已收到取消请求，已提交的生成任务仍可能继续处理");
            } else showToast(cancellationMessages[result.status]);
          }
        } catch (error) {
          showToast(activeTab() === tab ? error.message : "此前对话的取消任务请求 · " + error.message, 6500);
        }
      }
      return;

    case "toggleRefBar":
      S.refMode = S.refMode ? null : "input";
      renderComposer();
      return;

    case "triggerUpload":
      $("#file-picker")?.click();
      return;

    case "uploadRetry":
      return retryQueuedUpload(tab, tab, v);

    case "uploadRemove":
      return removeQueuedUpload(tab, tab, v);

    case "removeUpload":
      S.stagedUploads.splice(Number(v), 1);
      renderComposer();
      return;

    case "removeCite":
      S.citedRefs.splice(Number(v), 1);
      renderComposer();
      return;

    case "catalogListPage": await loadCatalogPage(Number(v));return;
    case "setCatFilter":
      S.catalogFilter = v;
      if(S.mode==='live')await loadCatalogPage();else renderLayer();
      return;

    case "useCatalogItem": {
      const [etype, encoded] = v.split("|");
      const item = (etype === "character" ? S.catalogCharacters : S.catalogBlueprints)
        .find(it => it.entity_type === etype && String(it.id || it.entity_id || it.title) === decodeURIComponent(encoded));
      if (!item) { showToast("素材列表已更新，请重新选择"); return; }
      citeArtifact({id:etype+"|"+encoded, kind:"image",label:item.title,
        target_id:(etype === "character" ? "角色 " : "模板 ")+decodeURIComponent(encoded), local_path:item.preview_local, url:item.preview_url});
      return;
    }

    case "pickSandboxHarness": {
      if (!S.sandboxHarnesses?.some(option => option.id === v)) return;
      S.sandboxHarness = v;
      renderStudio();
      return;
    }

    case "runDemoScript":
      if (tab) {
        runOfflineDirectorFlow(tab, "少年被金线缠住，望着虚空。想要港风，16:9 横屏，带角色对白。", {
          title: "金线少年",
          cover: HOME_ART.gold,
          forceTemplate: true,
        });
      }
      return;
  }
}

/* ─── Global Event Bindings ──────────────────────────────────────────────── */
function mediaPreviewFailure(media) {
  if (media instanceof HTMLImageElement) return "图片未能加载，请重新打开预览。";
  const type = media instanceof HTMLAudioElement ? "音频" : "视频";
  return type + ({
    1: "加载中止，请重新打开预览。",
    2: "读取时发生网络错误，请检查网络后重新打开。",
    3: "解码失败，请尝试使用其他播放器。",
    4: "来源不可用或格式不受支持，请核对文件和播放格式。",
  }[media.error?.code] || "播放失败，请重新打开预览。");
}

function updatePreviewError(media, message) {
  const holder = media.closest('.attachment-card,.fullpreview,.generated-preview');
  const note = holder?.querySelector('.attachment-error');
  if (!note || !media.isConnected || (!message && note.hidden)) return;
  note.textContent = message;
  note.hidden = !message;
  const asset = findChatAttachment(activeTab(), holder.dataset.attachmentId);
  if (asset) asset.previewError = message;
  if (holder.classList.contains('fullpreview') && S.modal?.type === 'preview') S.modal.mediaError = message;
}

function bindEvents() {
  document.addEventListener('loadedmetadata', event => {
    const media = event.target;
    if (media instanceof HTMLMediaElement && !media.error) updatePreviewError(media, "");
  }, true);
  document.addEventListener('error',event=>{
    const media=event.target;
    if (media instanceof HTMLMediaElement || media instanceof HTMLImageElement) {
      updatePreviewError(media, mediaPreviewFailure(media));
    }
    const image=event.target;
    if (!(image instanceof HTMLImageElement) || !image.dataset.imageEntry || !image.isConnected) return;
    const item=activeTab()?.history.find(row=>row.id===image.dataset.imageEntry);
    if (!item || resolveMediaSrc(item.items?.[Number(image.dataset.imageIndex)])!==image.dataset.imageSource) return;
    (item.failedImages ||= {})[image.dataset.imageIndex]=image.dataset.imageSource;
    renderChatStream();
  },true);
  const studioDialog = $("#studio");
  const opening = $("#opening");
  const openingQuery = $("#opening-query");
  const openingSend = $("#opening-send");
  const homepage = $("#homepage");
  const homeScroll = $("#home-scroll");

  // Homepage top nav & scroll sync (1:1 Demo behavior)
  const navButtons = $$("nav button", homepage);
  navButtons.forEach((btn, i) => {
    btn.onclick = () => {
      const target = document.getElementById(["homepage", "projects", "skills"][i]);
      if (i && target) target.scrollIntoView({ block: "start" });
      else homeScroll?.scrollTo({ top: 0 });
    };
  });

  homeScroll?.addEventListener(
    "scroll",
    () => {
      const active = ["skills", "projects"].find((id) => (document.getElementById(id)?.getBoundingClientRect().top ?? 9999) < innerHeight * 0.5) || "home";
      navButtons.forEach((btn) => {
        const cur = btn.dataset.testid === `topnav-item-${active}`;
        btn.classList.toggle("_sideNavItemActive_100b0b", cur);
        if (cur) btn.setAttribute("aria-current", "page");
        else btn.removeAttribute("aria-current");
      });
      $("._nav_733e29", homepage)?.classList.toggle("_scrolled_733e29", homeScroll.scrollTop > 130);
    },
    { passive: true },
  );

  // Homepage badge -> enter studio directly
  $("#home-mode-badge")?.addEventListener("click", () => openStudioDialog());

  const openingStatus = document.createElement("p");
  openingStatus.className = "opening-status";
  openingStatus.setAttribute("role", "status");
  opening?.after(openingStatus);

  opening?.addEventListener("click", (e) => {
    if (e.target === opening) openingQuery?.focus();
  });
  openingQuery?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      opening.requestSubmit();
    }
  });
  opening?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = (openingQuery?.value || "").trim();
    if (S.mode === "offline") {
      openingQuery.value = "";
      openStudioDialog();
      if (q && activeTab()?.view) {
        const next = createTab({ title: q.slice(0, 10) });
        S.tabs.unshift(next);
        S.activeTabId = next.id;
      }
      if (q) await sendMessage(q);
      else if (!activeTab()?.history.length) performAction("runDemoScript");
      return;
    }
    if (!q || openingSend.disabled) return;
    openingSend.disabled = true;
    openingStatus.textContent = "正在新建会话…";
    try {
      await studioReady;
      if(!S.bootstrapReady){openingStatus.textContent="正在等待进入，输入内容会保留，请稍后再发送";return;}
      const tab = await createLiveTab();
      if (openingQuery.value.trim() === q) openingQuery.value = "";
      openingStatus.textContent = "";
      openStudioDialog();
      await sendMessage(q, tab);
    } catch (error) {
      openingStatus.textContent = "新建会话失败：" + error.message;
    } finally {
      openingSend.disabled = false;
    }
  });

  // Quick-create & Featured Skill cards on homepage
  $$("[data-testid^=home-quick-create-],[data-testid^=home-skill-card-]", homepage).forEach((btn) => {
    btn.onclick = () => {
      const label = $("._skillCardTitle_733e29", btn)?.textContent || btn.textContent.trim();
      const starters = {
        "3D预演台": "用 3D 电影质感镜头预演一段高燃追逐戏，16:9 横屏。",
        "创作剧本": "帮我创作一个 4 镜反转动画短片剧本，9:16 竖屏带对白。",
        "设计角色": "设计一位赛博国风少女主角并拍一条 2 镜氛围短片。",
        "拆分分镜": "按 4 镜节奏拆分一段雨夜车站重逢短片，港风胶片质感。",
      };
      openingQuery.value = starters[label] || `用「${label}」帮我策划并制作一条短片：`;
      opening.scrollIntoView({ block: "center" });
      openingQuery.focus({ preventScroll: true });
    };
  });

  // Homepage "我的项目" card clicks + keyboard activation (delegated so dynamic Live runs/conversations also work)
  const openProjectCard = async (card) => {
    if (!card) return;
    const convId = card.dataset.convCard;
    if (convId && S.mode === "live") {
      try {
        await BackendAdapter.switchConversation(convId);
        openStudioDialog(false);
      } catch (error) {
        showToast(error.message);
      }
      return;
    }
    const runId = card.dataset.runCard;
    if (runId && S.mode === "live") {
      openStudioDialog();
      await loadRunView(runId);
      return;
    }
    if (S.mode === "live") return;
    const name = $("h3", card)?.textContent?.trim() || "金线少年";
    const cover = $("img", card)?.src || HOME_ART.gold;
    const prompts = {
      金线少年: "少年被金线缠住，望着虚空。想要港风，16:9 横屏，带角色对白。",
      海上末班车: "海面上开来末班车，车窗里映着月光。拍成 9:16 竖屏纯音乐氛围短片。",
      午夜飞行: "少女骑着扫帚飞过午夜城镇，拍得轻盈梦幻，4 镜自由创作。",
      林间微光: "少年循着微光走进暮色森林，遇见戴白色面具的旅人。",
    };
    openStudioDialog();
    if (S.mode === "offline") {
      const existing = S.tabs.find((t) => t.title === name);
      if (existing) {
        S.activeTabId = existing.id;
        renderStudio();
      } else {
        const fresh = createTab({ title: name });
        S.tabs.unshift(fresh);
        S.activeTabId = fresh.id;
        runOfflineDirectorFlow(fresh, prompts[name] || name, { title: name, cover, forceTemplate: name === "金线少年" });
      }
    }
  };
  $("._projectGrid_733e29", homepage)?.addEventListener("click", (e) => openProjectCard(e.target.closest("article")));
  $("._projectGrid_733e29", homepage)?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      const card = e.target.closest("article");
      if (card) {
        e.preventDefault();
        openProjectCard(card);
      }
    }
  });

  // Studio header actions
  $("#exit-studio")?.addEventListener("click", () => studioDialog?.close());
  studioDialog?.addEventListener("close", suspendLiveSse);
  const closeCredits = () => {
    if (S.modal?.type === 'credits') {
      S.modal = null;
      renderLayer();
    }
  };
  studioDialog?.addEventListener("close", closeCredits);
  window.addEventListener('pagehide', closeCredits);
  window.addEventListener('pagehide', suspendLiveSse);
  window.addEventListener('offline', suspendLiveSse);
  window.addEventListener('online', () => void refreshForeground());
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) connectLiveSse();
    else void refreshForeground();
  });
  window.addEventListener('focus',()=>void refreshForeground());
  window.addEventListener('pageshow',event=>{if(event.persisted)void refreshForeground();});
  $("#btn-studio-settings")?.addEventListener("click", () => {
    S.modal = { type: "settings" };
    renderLayer();
  });

  // Escape closes #layer first before closing <dialog id="studio">
  studioDialog?.addEventListener("cancel", (e) => {
    if (S.modal) {
      e.preventDefault();
      S.modal = null;
      renderLayer();
    }
  });
  studioDialog?.addEventListener("close", () => {
    studioDialog.querySelectorAll("video,audio").forEach((m) => m.pause());
    openingQuery?.focus({ preventScroll: true });
  });

  // Delegated click handler inside #studio
  studioDialog?.addEventListener("click", (e) => {
    const el = e.target.closest("[data-a]");
    if (!el || el.disabled) return;
    if (el.dataset.a === "downloadFile") {
      e.preventDefault();
      startFileDownload(el);
      return;
    }
    performAction(el.dataset.a, el.dataset.v || "");
  });

  // Delegated input & change handlers inside #studio
  studioDialog?.addEventListener("input", (e) => {
    if (e.target.id === "text") {
      S.inputText = e.target.value;
      if (activeTab()) {
        activeTab().inputText = S.inputText;
        try { localStorage.setItem("xiaobai:draft:" + activeTab().id, S.inputText); } catch { /* input stays visible */ }
      }
    } else if (e.target.id === "cat-search-input") {
      S.catalogQuery = e.target.value || "";
      if(S.mode==='live'){clearTimeout(S.catalogSearchTimer);S.catalogSearchTimer=setTimeout(()=>loadCatalogPage(),250);return;}
      const pos = e.target.selectionStart;
      renderLayer();
      const next = $("#cat-search-input");
      if (next) {
        next.focus();
        next.setSelectionRange(pos, pos);
      }
    }
  });

  studioDialog?.addEventListener("change", async (e) => {
    if (e.target.id === "file-picker" && e.target.files?.length) {
      await handleSelectedFiles(e.target.files);
      e.target.value = "";
      return;
    }
    if (e.target.dataset?.charView) {
      const packId = e.target.dataset.charView;
      const viewId = e.target.value;
      const tab = activeTab();
      if (S.mode === "live" && tab?.runId) {
        try {
          await BackendAdapter.patchRun(tab.runId, "character_view", { pack_id: packId, view: viewId });
          await loadRunView(tab.runId, tab);
          showToast("已切换角色主设定视角");
        } catch (err) {
          showToast(`切换失败：${err.message}`);
        }
      } else if (tab?.view) {
        const c = tab.view.bound_characters.find((x) => x.pack_id === packId);
        if (c) c.selected_view_id = viewId;
        showToast("已切换角色视角（预览）");
      }
    }
  });

  // Composer form submit + Enter key + Paste image + Drag-and-drop
  studioDialog?.addEventListener("submit", async (e) => {
    if (e.target.id !== "message") return;
    e.preventDefault();
    const tab = activeTab();
    await sendMessage();
  });

  studioDialog?.addEventListener("keydown", (e) => {
    if (e.target.matches(".interaction-strip") && ["Home","End","ArrowLeft","ArrowRight"].includes(e.key)) {
      e.preventDefault();
      const strip = e.target, entries = [...strip.children];
      const nearest = entries.reduce((a,b) => Math.abs(a.offsetLeft-strip.scrollLeft) <= Math.abs(b.offsetLeft-strip.scrollLeft) ? a : b);
      const index = e.key === "Home" ? 0 : e.key === "End" ? entries.length-1 :
        entries.indexOf(nearest) + (e.key === "ArrowRight" ? 1 : -1);
      if (entries[index]) strip.scrollLeft = entries[index].offsetLeft;
      return;
    }
    if (e.target.id === "text" && e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      $("#message")?.requestSubmit();
    }
  });

  studioDialog?.addEventListener("paste", (e) => {
    if (e.target.id !== "text") return;
    const files = e.clipboardData?.files;
    if (files?.length) {
      e.preventDefault();
      handleSelectedFiles(files);
    }
  });

  studioDialog?.addEventListener("dragover", (e) => {
    const form = e.target.closest("#message");
    if (!form) return;
    e.preventDefault();
    form.classList.add("dragover");
  });
  studioDialog?.addEventListener("dragleave", (e) => {
    const form = e.target.closest("#message");
    if (form) form.classList.remove("dragover");
  });
  studioDialog?.addEventListener("drop", (e) => {
    const form = e.target.closest("#message");
    if (!form) return;
    e.preventDefault();
    form.classList.remove("dragover");
    if (e.dataTransfer?.files?.length) handleSelectedFiles(e.dataTransfer.files);
  });

  // Pull down #archive to open cloud sheet (1:1 Demo gesture)
  let touchStartY = 0;
  $("#archive")?.addEventListener("touchstart", (e) => (touchStartY = e.touches[0].clientY), { passive: true });
  $("#archive")?.addEventListener("touchend", (e) => {
    if (e.changedTouches[0].clientY - touchStartY > 38) {
      S.modal = { type: "cloud" };
      renderLayer();
    }
  });

  // Live 1s timer for running tool pills & background job clocks
  setInterval(() => {
    for (const clock of $$("[data-progress-since]")) {
      const since = Number(clock.dataset.progressSince);
      if (since) clock.textContent = fmtClock((Date.now() - since) / 1000);
    }
    for (const clock of $$("[data-progress-updated]")) {
      const updated=Number(clock.dataset.progressUpdated);
      if(updated)clock.textContent=progressAge(updated);
    }
  }, 1000);
}

function ensureEntryWait() {
  let page=$('#entry-wait');if(page)return page;
  page=document.createElement('section');page.id='entry-wait';page.className='entry-wait';page.hidden=true;page.setAttribute('role','dialog');page.setAttribute('aria-modal','true');page.setAttribute('aria-labelledby','entry-wait-title');
  page.innerHTML=`<div class="entry-wait__shell">
    <header class="entry-wait__header"><div class="entry-wait__brand"><svg viewBox="0 0 32 32" aria-hidden="true"><rect x="3" y="7" width="26" height="20" rx="5"/><path d="M3 13h26M10 7v6m12-6v6M11 20h10"/><path d="m7 3 4 4m8-4 4 4"/></svg><span>小白 · 视频工作室</span></div><span class="entry-wait__tag"><i></i>让每一个想法，都有好开场</span></header>
    <main class="entry-wait__main"><div class="entry-wait__copy"><p class="entry-wait__eyebrow">给灵感一点点时间</p>
      <h1 id="entry-wait-title" tabindex="-1">工作室有点热闹，<br><span>灵感先坐一会儿。</span></h1>
      <p class="entry-wait__intro">现在来创作的伙伴有点多。我们会自动帮你重试，你也可以先把想拍的故事记下来。</p>
      <div class="entry-wait__status" role="status"><span class="entry-wait__bars" aria-hidden="true"><i></i><i></i><i></i></span><span id="entry-wait-countdown" aria-live="off">正在等待进入…</span></div>
      <div class="entry-wait__buttons"><button id="entry-wait-write" class="entry-wait__primary" type="button">先记下我的灵感 ↗</button><button id="entry-wait-retry" class="entry-wait__retry" type="button">重新试试</button></div>
      <div class="entry-wait__note" id="entry-wait-note" hidden><label for="entry-wait-draft">灵感便签</label><textarea id="entry-wait-draft" maxlength="24000" rows="3" placeholder="想拍什么？先记下来，进入后接着创作…"></textarea><small id="entry-wait-saved">写在这里的想法会保存在当前浏览器</small></div>
    </div>
    <div class="entry-wait__visual" aria-hidden="true"><svg viewBox="0 0 440 385" fill="none">
      <defs><linearGradient id="entry-beam" x1="124" y1="255" x2="390" y2="138" gradientUnits="userSpaceOnUse"><stop stop-color="#c5e7d0" stop-opacity=".03"/><stop offset="1" stop-color="#c5e7d0" stop-opacity=".12"/></linearGradient><linearGradient id="entry-metal" x1="38" y1="185" x2="152" y2="294" gradientUnits="userSpaceOnUse"><stop stop-color="#414a40"/><stop offset="1" stop-color="#202720"/></linearGradient><linearGradient id="entry-frame-one" x1="245" y1="82" x2="370" y2="187" gradientUnits="userSpaceOnUse"><stop stop-color="#7d8068"/><stop offset="1" stop-color="#293b31"/></linearGradient><linearGradient id="entry-frame-two" x1="243" y1="151" x2="384" y2="257" gradientUnits="userSpaceOnUse"><stop stop-color="#59746b"/><stop offset="1" stop-color="#243f3e"/></linearGradient><linearGradient id="entry-frame-three" x1="236" y1="223" x2="364" y2="310" gradientUnits="userSpaceOnUse"><stop stop-color="#7b7777"/><stop offset="1" stop-color="#3d4049"/></linearGradient></defs>
      <ellipse cx="213" cy="327" rx="150" ry="15" fill="#000" opacity=".13"/><path d="M39 327h358" stroke="#768575" stroke-opacity=".16"/>
      <path class="entry-wait__beam" d="m125 252 265-181v244L125 267Z" fill="url(#entry-beam)"/>
      <path d="M110 290v36m-25 0h52" stroke="#788773" stroke-width="5" stroke-linecap="round"/>
      <rect x="48" y="226" width="105" height="64" rx="12" fill="url(#entry-metal)" stroke="#717f69" stroke-opacity=".45"/>
      <path d="m153 246 18-8v37l-18-7" fill="#58624f" stroke="#839079" stroke-opacity=".45"/>
      <rect x="60" y="239" width="58" height="3" rx="1.5" fill="#88967d" opacity=".5"/><path d="M61 251h31m-31 8h25m-25 8h31" stroke="#71806a" stroke-width="2" stroke-linecap="round" opacity=".5"/>
      <circle cx="134" cy="276" r="3" fill="#c9e3bc"/>
      <g class="entry-wait__reel"><circle cx="85" cy="193" r="35" fill="#293128" stroke="#85917a" stroke-opacity=".6"/><circle cx="85" cy="193" r="7" fill="#b3c0a3"/><circle cx="85" cy="173" r="8" fill="#171c17"/><circle cx="103" cy="202" r="8" fill="#171c17"/><circle cx="68" cy="203" r="8" fill="#171c17"/><circle cx="85" cy="193" r="29" stroke="#94a484" stroke-opacity=".15"/></g>
      <g class="entry-wait__reel" style="animation-direction:reverse"><circle cx="143" cy="210" r="24" fill="#293128" stroke="#85917a" stroke-opacity=".5"/><circle cx="143" cy="210" r="4" fill="#a0b18e"/><circle cx="143" cy="196" r="5" fill="#171c17"/><circle cx="155" cy="217" r="5" fill="#171c17"/><circle cx="131" cy="217" r="5" fill="#171c17"/></g>
      <g transform="rotate(-9 307 132)"><g class="entry-wait__film-one"><rect x="227" y="67" width="164" height="112" rx="10" fill="#292d27" stroke="#9da88b" stroke-opacity=".35"/><rect x="237" y="77" width="144" height="82" rx="5" fill="url(#entry-frame-one)"/><circle cx="341" cy="97" r="12" fill="#d7c69b" opacity=".6"/><path d="m237 150 36-34 27 22 31-30 50 42v9H237Z" fill="#192c26" opacity=".65"/><path d="M239 168h24m5 0h9m73 0h27" stroke="#b7bfa5" stroke-opacity=".5" stroke-linecap="round"/></g></g>
      <g transform="rotate(4 305 204)"><g class="entry-wait__film-two"><rect x="217" y="143" width="174" height="115" rx="10" fill="#29312c" stroke="#a5c6ad" stroke-opacity=".45"/><rect x="227" y="153" width="154" height="85" rx="5" fill="url(#entry-frame-two)"/><path d="m227 218 26-43 30 52 29-34 22 32 31-49 16 62H227Z" fill="#1d3830"/><path d="m241 226 46-8 46 8 48-10v22H227Z" fill="#6d9680" opacity=".25"/><path d="M229 247h24m6 0h9m79 0h28" stroke="#c0d8bd" stroke-opacity=".6" stroke-linecap="round"/></g></g>
      <g transform="rotate(10 310 281)"><g class="entry-wait__film-three"><rect x="237" y="223" width="152" height="105" rx="10" fill="#2c2f30" stroke="#b3b0ba" stroke-opacity=".35"/><rect x="247" y="233" width="132" height="75" rx="5" fill="url(#entry-frame-three)"/><path d="M247 281h132v27H247Z" fill="#333940"/><path d="M264 274h4m5 0h4m29 0h4m5 0h4m26 0h4" stroke="#c2bcaf" stroke-width="3" stroke-linecap="round" opacity=".55"/><path d="M249 317h22m6 0h8m69 0h20" stroke="#c0bfc5" stroke-opacity=".5" stroke-linecap="round"/></g></g>
      <path d="m211 66 2-7 2 7 7 2-7 2-2 7-2-7-7-2 7-2Z" fill="#b9c4ad" opacity=".65"/><circle cx="405" cy="207" r="2" fill="#899c87"/><circle cx="197" cy="298" r="2" fill="#899c87" opacity=".5"/>
    </svg><p class="entry-wait__visual-caption">每一个好故事，都从一点灵感开始</p></div></main>
    <footer class="entry-wait__footer"><span>不用反复刷新，我们会自动尝试带你进入。</span><span>灵感在这里，好故事也会在这里。</span></footer>
  </div>`;
  document.body.append(page);
  const draft=$('#entry-wait-draft'),home=$('#homepage textarea');
  try{draft.value=home?.value || localStorage.getItem('xiaobai:entry-draft') || '';}catch{draft.value=home?.value || '';}
  const save=()=>{if(home)home.value=draft.value;try{localStorage.setItem('xiaobai:entry-draft',draft.value);$('#entry-wait-saved').textContent='已为你保存在当前浏览器';}catch{$('#entry-wait-saved').textContent='暂时无法保存，请保留这个页面或先复制你的想法';}};
  draft.addEventListener('input',save);
  $('#entry-wait-write').onclick=()=>{$('#entry-wait-note').hidden=false;draft.focus();};
  $('#entry-wait-retry').onclick=()=>{if(Date.now()<(S.bootstrapManualAt || 0))return;clearTimeout(S.bootstrapRetryTimer);void init();};
  return page;
}

function showEntryWait() {
  const page=ensureEntryWait(),first=page.hidden;
  clearTimeout(S.entryWaitHideTimer);page.hidden=false;page.classList.remove('entry-wait--leaving');
  const home=$('#homepage');if(home)home.inert=true;
  if($('#studio')?.open)$('#studio').close();
  if(first)$('#entry-wait-title').focus({preventScroll:true});
  const update=()=>{
    const remaining=Math.max(0,Math.ceil(((S.bootstrapRetryAt || Date.now())-Date.now())/1000));
    $('#entry-wait-countdown').textContent=S.bootstrapChecking?'正在为你打开工作室…':navigator.onLine===false?'联网后，我们会继续为你尝试':remaining?remaining+' 秒后自动再试':'正在准备下一次尝试…';
    $('#entry-wait-retry').disabled=S.bootstrapChecking || Date.now()<(S.bootstrapManualAt || 0);
  };
  update();clearInterval(S.entryWaitTimer);S.entryWaitTimer=setInterval(update,1000);
}

function hideEntryWait() {
  const page=$('#entry-wait');clearInterval(S.entryWaitTimer);
  const home=$('#homepage');if(home)home.inert=false;
  let draft=$('#entry-wait-draft')?.value;
  if(draft===undefined){try{draft=localStorage.getItem('xiaobai:entry-draft') || '';}catch{draft='';}}
  const field=$('#homepage textarea');if(field&&draft&&!field.value)field.value=draft;
  if(draft && !S.inputText.trim()) {
    S.inputText=draft;if(activeTab())activeTab().inputText=draft;
    try{if(activeTab())localStorage.setItem('xiaobai:draft:'+activeTab().id,draft);}catch{}
    renderComposer();
  }
  if(!page||page.hidden)return;
  page.classList.add('entry-wait--leaving');S.entryWaitHideTimer=setTimeout(()=>{page.hidden=true;},240);
}

/* ─── Bootstrap ──────────────────────────────────────────────────────────── */
async function init() {
  clearTimeout(S.bootstrapRetryTimer);S.bootstrapChecking=true;
  if($('#entry-wait')&&!$('#entry-wait').hidden)showEntryWait();
  if(!S.uiBound){S.uiBound=true;
  const libraryLink=document.createElement('a');libraryLink.href='./library.html';libraryLink.className='header-model-btn';libraryLink.textContent='素材馆';document.querySelector('.studio-header-actions')?.prepend(libraryLink);
  harvestHomepageArt();
  bindEvents();
  }
  try {
    const limits=S.bootstrapLimits || await BackendAdapter.limits();
    S.bootstrapLimits=limits;Object.assign(S.browser,limits.browser || {});
    const collection=await BackendAdapter.listConversations();
    const rows=[...collection.items];S.conversationPaging=collection;S.conversationCursors={1:'',...(collection.next_cursor?{2:collection.next_cursor}:{})};S.conversationPageIds=rows.map(row=>row.id);
    S.maxInputFiles = limits.max_input_files;
    Object.assign(S.browser, limits.browser || {});
    S.sandboxHarnesses = limits.sandbox_harnesses || [];
    if(limits.director_model){S.currentModel=limits.director_model;S.availableModels=[{id:limits.director_model,label:limits.director_model,group:'小白导演'}];}
    S.sandboxHarness = S.sandboxHarnesses[0]?.id || null;
    const ids = [...new Set(new URLSearchParams(location.search).getAll("conversation"))];
    const requested = ids.length === 1 && /^[A-Za-z0-9_-]{1,128}$/.test(ids[0]) ? ids[0] : null;
    if (ids.length && !requested) showToast("会话链接冲突或无效，已忽略指定会话");
    if (requested && !rows.some(row=>row.id===requested)) {
      try {const row=await BackendAdapter.json('conversations/'+encodeURIComponent(requested));if(row?.id===requested)rows.push(row);}
      catch(error){showToast(error.message);}
    }
    S.tabs = rows.map(conversationTab);
    for (const tab of S.tabs) {
      try {
        const item = JSON.parse(localStorage.getItem("xiaobai:pending:" + tab.id) || "null");
        if (item) {
          tab.history.push(item);
          if (item.delivery !== "failed") void deliverMessage(tab, item);
        }
      } catch { /* malformed local draft cannot prevent loading accepted tasks */ }
    }
    hydrateHomepageProjects();
    if (S.tabs.length) await BackendAdapter.switchConversation(
      S.tabs.find(tab => tab.id === requested)?.id || S.tabs[0].id);
    else await createLiveTab();
    openStudioDialog();
    S.bootstrapReady=true;S.bootstrapFailures=0;S.bootstrapChecking=false;hideEntryWait();
    const waiting=$(".opening-status");if(waiting)waiting.textContent="";
    void loadPresetPage();
    const refresh = async () => {
      await refreshConversationActivity();
      window.setTimeout(refresh, S.browser.activity_poll_ms * (1 + Math.random()));
    };
    if(!S.listRefreshStarted){S.listRefreshStarted=true;window.setTimeout(refresh, S.browser.activity_poll_ms * (1 + Math.random()));}
  } catch (error) {
    S.bootstrapReady=false;S.bootstrapChecking=false;
    const transient=[429,503].includes(error.status)||!error.status;
    if(transient) {
      S.bootstrapFailures=Math.min(10,(S.bootstrapFailures || 0)+1);
      const base=S.browser.bootstrap_retry_ms || 30000,maximum=S.browser.bootstrap_retry_max_ms || 120000;
      const delay=Math.max((error.retryAfter || 0)*1000,Math.min(maximum,base*2**(S.bootstrapFailures-1)));
      const waiting=$('.opening-status');if(waiting)waiting.textContent='访问较多或连接暂不可用，正在等待进入。输入内容会保留。';
      const schedule=()=>{const wait=delay*(1+Math.random());S.bootstrapRetryAt=Date.now()+wait;S.bootstrapRetryTimer=setTimeout(retry,wait);};
      const retry=()=>{if(document.hidden||navigator.onLine===false){schedule();return;}void init();};
      S.bootstrapManualAt=Date.now()+Math.max(5,error.retryAfter || 30)*1000;schedule();showEntryWait();
    } else showToast(error.message);
  }
}

const studioReady = init();

// Intro time is visible time; backgrounding never consumes the three-second hint.
document.addEventListener("visibilitychange", () => {
  if (document.hidden && activeTab()?.archiveIntroPending) activeTab().archiveIntroDeadline = null;
  renderArchiveStrip();
});
