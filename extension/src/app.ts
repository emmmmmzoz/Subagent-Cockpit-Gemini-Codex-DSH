import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

interface TokenStats {
  input?: number;
  cached?: number;
  output?: number;
  reasoning?: number;
  total?: number;
  calls?: number;
}

interface PlanStep {
  step_id: string;
  index: number;
  title: string;
  agent: string;
  status: string;
  note?: string;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
}

interface PlanState {
  plan_id: string;
  title: string;
  created_at?: string;
  updated_at?: string;
  steps: PlanStep[];
}

interface RunSummary {
  run_id: string;
  plan_id?: string;
  step_id?: string;
  agent: string;
  model: string;
  reasoning_effort?: string;
  task_title: string;
  status: string;
  pid?: number | null;
  started_at?: string | null;
  ended_at?: string | null;
  duration_sec?: number | null;
  duration_ms?: number | null;
  usage?: TokenStats;
  tokens?: TokenStats;
  session_id?: string;
  is_resumed?: boolean;
  inherited_run_ids?: string[];
  route_reason?: string;
  chain_id?: string;
  activity_count?: number;
  command_count?: number;
  failed_command_count?: number;
  has_final_markdown?: boolean;
  last_activity?: string;
}

interface RunActivity {
  id: string;
  kind: "phase" | "reasoning" | "command" | "message" | string;
  ts?: string;
  status?: "running" | "done" | "failed" | string;
  title?: string;
  command_text?: string;
  tool_name?: string;
  exit_code?: number | null;
  output_preview?: string;
  detail?: string;
}

interface RunDetail extends RunSummary {
  prompt?: string;
  final_markdown?: string;
  final_markdown_truncated?: boolean;
  error_message?: string;
  workspace?: string;
  mode?: string;
  activities?: RunActivity[];
}

interface TimelineItem {
  id: string;
  ts: string;
  kind: "run_started" | "message_sent" | "run_completed" | "run_failed" | string;
  run_id: string;
  plan_id?: string;
  step_id?: string;
  agent: string;
  task_title: string;
  duration_sec?: number | null;
  total_tokens?: number | null;
  text: string;
}

interface TelemetryEvent {
  ts: string;
  run_id: string;
  step_id: string;
  agent: string;
  model: string;
  event_type: string;
  summary: string;
}

interface QuotaWindow {
  label: string;
  used_percent: number;
  window_minutes?: number | null;
  resets_at?: number | null;
}

interface LedgerSummary {
  today: TokenStats;
  last_7_days: TokenStats;
  all_time: TokenStats;
}

interface SubagentSettings {
  codex_model: string;
  codex_doc_model?: string;
  codex_reasoning_effort: string;
  dsh_model: string;
  default_timeout: number;
  default_idle_timeout: number;
  quota_stop_5h_left_pct?: number;
  quota_stop_week_left_pct?: number;
  updated_at?: string;
}

interface SessionRecord {
  session_id: string;
  chain_id?: string;
  latest_run_id?: string;
  agent: string;
  model?: string;
  workspace?: string;
  task_title?: string;
  touched_files?: string[];
  rolling_summary?: string;
  turn_count?: number;
  last_active_at?: string;
  is_pinned?: boolean;
  is_busy?: boolean;
}

interface QuotaAlert {
  alert: boolean;
  reasons: string[];
  five_hour_left_pct?: number | null;
  weekly_left_pct?: number | null;
  threshold_5h?: number;
  threshold_week?: number;
}

interface ModelCatalog {
  codex_models: Array<{
    slug: string;
    display_name: string;
    default_reasoning_level: string;
    supported_reasoning_levels: string[];
  }>;
  codex_efforts: string[];
  dsh_models: Array<{
    value: string;
    provider: string;
    model: string;
    label: string;
  }>;
}

interface CockpitPayload {
  state: {
    updated_at?: string;
    session_started_at?: string;
    plan?: PlanState | null;
    agents?: Record<string, { status?: string; current_model?: string; session_tokens?: TokenStats }>;
    runs?: RunSummary[];
    timeline?: TimelineItem[];
  };
  events: TelemetryEvent[];
  ledger?: Record<string, LedgerSummary>;
  account_usage?: {
    updated_at?: string;
    codex?: {
      available?: boolean;
      source?: string;
      observed_at?: string | null;
      default_model?: string;
      last_model?: string;
      plan_type?: string | null;
      primary?: QuotaWindow | null;
      secondary?: QuotaWindow | null;
      credits?: { has_credits?: boolean; unlimited?: boolean; balance?: unknown } | null;
      note?: string;
      ledger?: LedgerSummary;
    };
    dsh?: {
      available?: boolean;
      provider?: string;
      base_url?: string;
      default_model?: string;
      balance_available?: boolean;
      balance?: {
        balance_infos?: Array<{ currency?: string; total_balance?: string }>;
      } | null;
      note?: string;
      ledger?: LedgerSummary;
    };
    antigravity?: {
      quota_api_available?: boolean;
      note?: string;
    };
  };
  settings?: SubagentSettings;
  catalog?: ModelCatalog;
  run_details?: Record<string, RunDetail>;
  active_run?: RunDetail | null;
  pinned_sessions?: Record<string, string>;
  recent_sessions?: SessionRecord[];
  quota_alert?: QuotaAlert;
  resumed_run_id?: string | null;
  resume_error?: string;
}

function buildRouteBadges(run: RunSummary | undefined, showNewOnFresh = false): string[] {
  if (!run) return [];
  const badges: string[] = [];
  const rr = run.route_reason || "";
  if (rr === "pinned") {
    badges.push(`<span class="mini-tag resumed" title="Cockpit 锚点续聊 (session_id: ${esc(run.session_id || "")})">锚点续聊</span>`);
  } else if (rr === "auto_resume") {
    badges.push(`<span class="mini-tag resumed" title="自动匹配续聊 (session_id: ${esc(run.session_id || "")})">自动续聊</span>`);
  } else if (run.is_resumed) {
    badges.push(`<span class="mini-tag resumed" title="沿用原会话续聊 (session_id: ${esc(run.session_id || "")})">续聊</span>`);
  }

  const inhIds = run.inherited_run_ids ?? [];
  if (rr === "auto_handoff") {
    const tip = inhIds.length ? `继承自: ${inhIds.join(", ")}` : "自动记忆交接";
    badges.push(`<span class="mini-tag inherited" title="${esc(tip)}">自动记忆交接</span>`);
  } else if (inhIds.length > 0) {
    badges.push(
      `<span class="mini-tag inherited" title="继承自: ${esc(inhIds.join(", "))}">继承自 ${inhIds.length} 条记忆</span>`
    );
  }

  if (showNewOnFresh && !run.is_resumed && inhIds.length === 0 && rr !== "auto_handoff") {
    badges.push(`<span class="mini-tag new-sess" title="全新独立会话">新会话</span>`);
  }
  return badges;
}

// Persistent UI state across live polls
let payload: CockpitPayload | null = null;
let selectedRunId = "";
let runCache: Record<string, RunDetail> = {};
const loadingRunDetails = new Set<string>();
let detailLoadError = "";
let resumeDraft = "";
let isResuming = false;
let resumeErrorMsg = "";
let usageDrawerOpen = false;
let settingsDrawerOpen = false;
let historyDrawerOpen = false;
let historyFilter = "";
let historyErrorMsg = "";
let historyResultsHtml = "";
let quotaControlsHtml = "";
let cockpitBodyHtml = "";
let settingsDeferredSync = false;
let settingsRevision = 0;
let pendingSettings: SubagentSettings | null = null;
let settingsSavedNotice = "";
let settingsNoticeTimer = 0;
let planStepsOpen = false;
let mainGroupOpen = true;
let debugOpen = false;
let detailAllGroupsOpen = true;
let detailPromptOpen = false;
let detailTokenOpen = false;
let collapsedDetailGroups = new Set<string>();
let expandedCmdIds = new Set<string>();
let copiedNotice = false;
let isRefreshingUsage = false;
let isResetting = false;
let inFlightPoll = false;
let lastRenderSig = "";
let transportMode: "mcp-app" | "web" = "web";
let mcpApp: App | null = null;

// --- Small SVG Icons ---
const SVG_CHEVRON = `<svg class="chev" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6l4 4 4-4"/></svg>`;
const SVG_CHEVRON_RIGHT = `<svg class="chev" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 4l4 4-4 4"/></svg>`;
const SVG_BACK = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M10.5 3.5L6 8l4.5 4.5"/></svg>`;
const SVG_TERM = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="12" height="10" rx="2"/><path d="M5 7l2 1.5L5 10"/><path d="M8.5 10h2.5"/></svg>`;
const SVG_MSG = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 12.5l1.2-2.4A5 5 0 1 1 8 13a5.2 5.2 0 0 1-2.1-.4L3.5 12.5z"/></svg>`;
const SVG_REFRESH = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M13.5 8a5.5 5.5 0 1 1-1.4-3.7"/><path d="M13.5 2.5v2.8h-2.8"/></svg>`;
const SVG_TRASH = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4.5h10"/><path d="M6 4.5V3h4v1.5"/><path d="M4.5 4.5l.6 8.5h5.8l.6-8.5"/></svg>`;
const SVG_COPY = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><rect x="5.5" y="5.5" width="7.5" height="8" rx="1.5"/><path d="M3.5 10.5H3a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1h6.5a1 1 0 0 1 1 1v.5"/></svg>`;
const SVG_SLIDERS = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 4.5h11"/><circle cx="6" cy="4.5" r="1.4" fill="currentColor"/><path d="M2.5 8h11"/><circle cx="10.5" cy="8" r="1.4" fill="currentColor"/><path d="M2.5 11.5h11"/><circle cx="5" cy="11.5" r="1.4" fill="currentColor"/></svg>`;
const SVG_HISTORY = `<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 7a5.6 5.6 0 1 1 1.3 4.7M2.5 3.5V7H6M8 4.9V8l2 1.3"/></svg>`;

function agentColor(agent: string, index = 0): string {
  if (agent === "codex") return ["#34c78d", "#22b8cf", "#3b82f6"][index % 3];
  if (agent === "dsh") return ["#a78bfa", "#8b5cf6", "#c084fc"][index % 3];
  return "#64748b";
}

function renderAgentGlyph(agent: string, running = false, index = 0): string {
  const color = agentColor(agent, index);
  const cls = `agent-ico${running ? " running" : ""}`;
  if (agent === "codex") {
    return `<span class="${cls}" style="color:${color}"><svg viewBox="0 0 16 16" width="14" height="14" fill="none"><circle cx="8" cy="8" r="6" fill="currentColor" fill-opacity="0.2" stroke="currentColor" stroke-width="1.4"/><circle cx="8" cy="8" r="2.2" fill="currentColor"/></svg></span>`;
  }
  return `<span class="${cls}" style="color:${color}"><svg viewBox="0 0 16 16" width="14" height="14" fill="none"><path d="M8 2.2l5.2 5.8L8 13.8 2.8 8 8 2.2z" fill="currentColor" fill-opacity="0.2" stroke="currentColor" stroke-width="1.4"/><circle cx="8" cy="8" r="1.8" fill="currentColor"/></svg></span>`;
}

function esc(val: unknown): string {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtTok(n?: number | null): string {
  if (n === undefined || n === null || Number.isNaN(n)) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

function fmtDurSec(sec?: number | null): string {
  if (sec === undefined || sec === null || sec < 0) return "";
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const m = Math.floor(sec / 60);
  const s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}

function fmtDurMs(ms?: number | null): string {
  if (ms === undefined || ms === null || ms < 0) return "";
  return fmtDurSec(ms / 1000);
}

function fmtTimeShort(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function fmtResetsIn(resetsAt?: number | null): string {
  if (!resetsAt || resetsAt <= 0) return "";
  const targetMs = resetsAt * 1000;
  const diffMs = targetMs - Date.now();
  const dt = new Date(targetMs);
  const clock = dt.toLocaleString([], { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  if (diffMs <= 0) return `Resetting soon (${clock})`;
  const totalMins = Math.floor(diffMs / 60000);
  const days = Math.floor(totalMins / 1440);
  const hours = Math.floor((totalMins % 1440) / 60);
  const mins = totalMins % 60;
  const rel = days > 0 ? `${days}d ${hours}h` : hours > 0 ? `${hours}h ${mins}m` : `${mins}m`;
  return `Resets in ${rel} · ${clock}`;
}

function leftRingClass(leftPct: number): string {
  if (leftPct <= 15) return "err";
  if (leftPct <= 40) return "warn";
  return "";
}

function renderRing(leftPct: number, size: "mini" | "md"): string {
  const clamped = Math.max(0, Math.min(100, leftPct));
  const r = size === "mini" ? 5.2 : 7.2;
  const vb = size === "mini" ? 14 : 18;
  const half = vb / 2;
  const c = 2 * Math.PI * r;
  const off = c * (1 - clamped / 100);
  const cls = leftRingClass(clamped);
  return `<svg class="ring-${size}" viewBox="0 0 ${vb} ${vb}" aria-hidden="true"><circle class="ring-bg" cx="${half}" cy="${half}" r="${r}"/><circle class="ring-fg ${cls}" cx="${half}" cy="${half}" r="${r}" stroke-dasharray="${c.toFixed(2)}" stroke-dashoffset="${off.toFixed(2)}"/></svg>`;
}

function shortModelName(raw?: string): string {
  if (!raw) return "—";
  const parts = raw.split("/");
  return parts[parts.length - 1] || raw;
}

// --- Lightweight, XSS-safe Markdown Renderer ---
function renderInlineMd(raw: string): string {
  const tokens: string[] = [];
  const withCodePlaceholders = raw.replace(/`([^`\n]+)`/g, (_m, code: string) => {
    const idx = tokens.length;
    tokens.push(`<code>${esc(code)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  let html = esc(withCodePlaceholders);
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
  html = html.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx: string) => tokens[Number(idx)] ?? "");
  return html;
}

function renderMarkdown(md: string): string {
  if (!md || !md.trim()) return "";
  const lines = md.replace(/\r\n/g, "\n").split("\n");
  const out: string[] = [];
  let inCode = false;
  let codeBuf: string[] = [];
  let listType: "ul" | "ol" | null = null;
  let paraBuf: string[] = [];

  const flushPara = () => {
    if (paraBuf.length) {
      out.push(`<p>${renderInlineMd(paraBuf.join("\n")).replace(/\n/g, "<br/>")}</p>`);
      paraBuf = [];
    }
  };
  const flushList = () => {
    if (listType) {
      out.push(`</${listType}>`);
      listType = null;
    }
  };

  for (const line of lines) {
    if (line.trim().startsWith("```")) {
      flushPara();
      flushList();
      if (!inCode) {
        inCode = true;
        codeBuf = [];
      } else {
        out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
        inCode = false;
        codeBuf = [];
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(line);
      continue;
    }

    const trimmed = line.trim();
    if (!trimmed) {
      flushPara();
      flushList();
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      flushPara();
      flushList();
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${renderInlineMd(hMatch[2])}</h${lvl}>`);
      continue;
    }

    const ulMatch = line.match(/^\s*[-*+]\s+(.+)$/);
    if (ulMatch) {
      flushPara();
      if (listType !== "ul") {
        flushList();
        listType = "ul";
        out.push("<ul>");
      }
      out.push(`<li>${renderInlineMd(ulMatch[1])}</li>`);
      continue;
    }

    const olMatch = line.match(/^\s*\d+\.\s+(.+)$/);
    if (olMatch) {
      flushPara();
      if (listType !== "ol") {
        flushList();
        listType = "ol";
        out.push("<ol>");
      }
      out.push(`<li>${renderInlineMd(olMatch[1])}</li>`);
      continue;
    }

    flushList();
    paraBuf.push(line);
  }

  if (inCode) {
    out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
  }
  flushPara();
  flushList();
  return out.join("\n");
}

// --- 1. Quota Bar and Drawers ---
const DEFAULT_DOC_MODEL = "gpt-6.1-sol";
const DEFAULT_QUOTA_5H = 8;
const DEFAULT_QUOTA_WEEK = 1;

function renderQuotaOptions(values: number[], recommended: number, selected: number): string {
  const options = values.includes(selected) ? values : [...values, selected].sort((a, b) => a - b);
  return options.map((value) => {
    const label = value === 0 ? "0 (关闭)" : `${value}%${value === recommended ? " (推荐)" : ""}`;
    return `<option value="${value}"${value === selected ? " selected" : ""}>${label}</option>`;
  }).join("");
}

interface SettingsViewModel {
  s: SubagentSettings;
  codexModelVal: string;
  codexModelOpts: string;
  codexModelSub: string;
  docModelVal: string;
  docModelOpts: string;
  effortVal: string;
  effortSub: string;
  effortBtns: string;
  dshModelVal: string;
  dshModelOpts: string;
  dshModelSub: string;
  idleVal: string;
  idleOpts: string;
  totalVal: string;
  totalOpts: string;
  quota5hVal: string;
  quota5hOpts: string;
  quotaWeekVal: string;
  quotaWeekOpts: string;
}

function buildSettingsViewModel(data: CockpitPayload): SettingsViewModel {
  const s: SubagentSettings = pendingSettings ?? data.settings ?? {
    codex_model: "",
    codex_reasoning_effort: "",
    dsh_model: "",
    default_timeout: 1800,
    default_idle_timeout: 300,
  };
  const cat = data.catalog;
  const codexModels = cat?.codex_models ?? [];
  const dshModels = cat?.dsh_models ?? [];

  // Determine supported efforts for selected codex model
  const activeCodexMeta = codexModels.find((m) => m.slug === s.codex_model);
  const efforts = activeCodexMeta?.supported_reasoning_levels ?? cat?.codex_efforts ?? [
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
  ];

  const codexModelVal = s.codex_model || "";
  const codexModelOpts = [
    `<option value=""${!codexModelVal ? " selected" : ""}>跟随桌面默认 (${esc(data.account_usage?.codex?.last_model || "gpt-6.2-sol")})</option>`,
    ...codexModels.map(
      (m) =>
        `<option value="${esc(m.slug)}"${codexModelVal === m.slug ? " selected" : ""}>${esc(m.display_name || m.slug)} (${esc(m.slug)})</option>`
    ),
  ].join("");

  const docModelVal = s.codex_doc_model ?? DEFAULT_DOC_MODEL;
  const docModels = new Map([
    ["", "跟随主模型 / 禁用分流"],
    [DEFAULT_DOC_MODEL, DEFAULT_DOC_MODEL],
    ["gpt-6.2-sol", "gpt-6.2-sol"],
  ]);
  for (const { slug, display_name } of codexModels) {
    if (!docModels.has(slug)) docModels.set(slug, display_name && display_name !== slug ? `${display_name} (${slug})` : slug);
  }
  if (!docModels.has(docModelVal)) docModels.set(docModelVal, docModelVal);
  const docModelOpts = Array.from(docModels, ([value, label]) =>
    `<option value="${esc(value)}"${docModelVal === value ? " selected" : ""}>${esc(label)}</option>`
  ).join("");

  const effortVal = s.codex_reasoning_effort || "";
  const effortBtns = [
    `<button type="button" class="effort-btn${!effortVal ? " active" : ""}" data-set-effort="">默认</button>`,
    ...efforts.map(
      (lv) =>
        `<button type="button" class="effort-btn${effortVal === lv ? " active" : ""}" data-set-effort="${esc(lv)}">${esc(lv)}</button>`
    ),
  ].join("");

  const dshModelVal = s.dsh_model || "";
  const dshModelOpts = [
    `<option value=""${!dshModelVal ? " selected" : ""}>跟随 headless 默认 (${esc(data.account_usage?.dsh?.provider || "deepseek-official")}/${esc(data.account_usage?.dsh?.default_model || "deepseek-chat")})</option>`,
    ...dshModels.map(
      (m) => `<option value="${esc(m.value)}"${dshModelVal === m.value ? " selected" : ""}>${esc(m.label)}</option>`
    ),
  ].join("");

  const idleVal = String(s.default_idle_timeout ?? 300);
  const idleOpts = [
    [180, "3 分钟无输出"],
    [300, "5 分钟无输出 (推荐)"],
    [600, "10 分钟无输出"],
    [0, "不限空闲时间"],
  ]
    .map(([v, lbl]) => `<option value="${v}"${String(v) === idleVal ? " selected" : ""}>${lbl}</option>`)
    .join("");

  const totalVal = String(s.default_timeout ?? 1800);
  const totalOpts = [
    [900, "15 分钟"],
    [1800, "30 分钟 (推荐)"],
    [3600, "60 分钟"],
    [0, "不限总时长 (仅看心跳)"],
  ]
    .map(([v, lbl]) => `<option value="${v}"${String(v) === totalVal ? " selected" : ""}>${lbl}</option>`)
    .join("");

  const quota5hNum = s.quota_stop_5h_left_pct ?? DEFAULT_QUOTA_5H;
  const quotaWeekNum = s.quota_stop_week_left_pct ?? DEFAULT_QUOTA_WEEK;

  return {
    s,
    codexModelVal,
    codexModelOpts,
    codexModelSub: codexModelVal || "默认",
    docModelVal,
    docModelOpts,
    effortVal,
    effortSub: effortVal || "模型默认",
    effortBtns,
    dshModelVal,
    dshModelOpts,
    dshModelSub: shortModelName(dshModelVal || data.account_usage?.dsh?.default_model),
    idleVal,
    idleOpts,
    totalVal,
    totalOpts,
    quota5hVal: String(quota5hNum),
    quota5hOpts: renderQuotaOptions([0, 5, 8, 10, 15, 20], DEFAULT_QUOTA_5H, quota5hNum),
    quotaWeekVal: String(quotaWeekNum),
    quotaWeekOpts: renderQuotaOptions([0, 1, 3, 5, 8, 10], DEFAULT_QUOTA_WEEK, quotaWeekNum),
  };
}

function renderSettingsDrawer(vm: SettingsViewModel): string {
  return `
    <div class="settings-drawer">
      <div class="field">
        <div class="field-label"><span>Codex 默认模型</span><span class="drawer-sub" id="sub-codex-model">${esc(vm.codexModelSub)}</span></div>
        <select id="set-codex-model">${vm.codexModelOpts}</select>
      </div>
      <div class="field">
        <div class="field-label"><span>Codex 思考难度 (Reasoning Effort)</span><span class="drawer-sub" id="sub-codex-effort">${esc(vm.effortSub)}</span></div>
        <div class="effort-group" id="settings-effort-group">${vm.effortBtns}</div>
      </div>
      <div class="field">
        <label class="field-label" for="select-codex-doc-model">Codex 文档专用模型 (Doc Prose Model)</label>
        <select id="select-codex-doc-model">${vm.docModelOpts}</select>
      </div>
      <div class="field">
        <div class="field-label"><span>DSH 默认模型 / 路由</span><span class="drawer-sub" id="sub-dsh-model">${esc(vm.dshModelSub)}</span></div>
        <select id="set-dsh-model">${vm.dshModelOpts}</select>
      </div>
      <div class="field">
        <div class="field-label"><span>超时保护（有输出即自动续命）</span></div>
        <div class="field-pair">
          <select id="set-idle-timeout" title="空闲心跳超时">${vm.idleOpts}</select>
          <select id="set-total-timeout" title="单次总时长上限">${vm.totalOpts}</select>
        </div>
      </div>
      <div class="field" role="group" aria-labelledby="quota-threshold-label">
        <div class="field-label" id="quota-threshold-label">额度停机预警阈值</div>
        <div class="field-pair">
          <label class="field">5h 窗口剩余 ≤
            <select id="select-quota-5h">${vm.quota5hOpts}</select>
          </label>
          <label class="field">周窗口剩余 ≤
            <select id="select-quota-week">${vm.quotaWeekOpts}</select>
          </label>
        </div>
      </div>
      <div class="drawer-foot">
        <span>优先级: 对话临时指定 &gt; 此处面板预设 &gt; 本地配置文件默认</span>
        <span id="settings-saved-notice" style="color:var(--ok)">${esc(settingsSavedNotice)}</span>
      </div>
    </div>
  `;
}

function renderHistorySessions(data: CockpitPayload): string {
  const query = historyFilter.trim().toLowerCase();
  const sessions = (data.recent_sessions ?? []).filter((session) =>
    !query || [session.task_title, session.rolling_summary, session.workspace, session.session_id, ...(session.touched_files ?? [])]
      .some((value) => value?.toLowerCase().includes(query))
  );
  if (!sessions.length) return `<p class="history-empty">${query ? "没有匹配的会话" : "暂无历史会话"}</p>`;

  return sessions.map((session) => {
    const sid = esc(session.session_id);
    const isPinned = session.is_pinned ?? (data.pinned_sessions?.[session.agent] === session.session_id);
    const workspace = session.workspace?.split(/[\\/]/).filter(Boolean).pop() || session.workspace;
    const lastActive = session.last_active_at ? new Date(session.last_active_at) : null;
    const dateLabel = lastActive && !Number.isNaN(lastActive.getTime())
      ? lastActive.toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })
      : session.last_active_at;
    const files = session.touched_files?.slice(0, 4) ?? [];

    return `
      <article class="history-card">
        <div class="history-card-head">
          <span title="${esc(session.agent)}">${renderAgentGlyph(session.agent, session.is_busy)}</span>
          <h3 class="history-title" title="${sid}">${esc(session.task_title || session.session_id)}</h3>
          ${isPinned ? '<span class="mini-tag resumed">已锁为锚点</span>' : ""}
          ${session.is_busy ? '<span class="mini-tag"><span class="status-dot running"></span>执行中</span>' : ""}
        </div>
        <div class="history-meta">
          ${session.turn_count != null ? `<span>${esc(session.turn_count)} 轮</span>` : ""}
          ${dateLabel ? `<time datetime="${esc(session.last_active_at)}">${esc(dateLabel)}</time>` : ""}
          ${workspace ? `<span title="${esc(session.workspace)}">${esc(workspace)}</span>` : ""}
        </div>
        ${session.rolling_summary ? `<p class="history-summary" title="${esc(session.rolling_summary)}">${esc(session.rolling_summary)}</p>` : ""}
        ${files.length ? `<div class="history-files">${files.map((file) => `<span class="history-file" title="${esc(file)}">${esc(file)}</span>`).join("")}</div>` : ""}
        <div class="history-actions">
          <button type="button" class="pin-btn${isPinned ? " active" : ""}" data-hist-pin-agent="${esc(session.agent)}" data-hist-pin-sid="${isPinned ? "" : sid}">${isPinned ? "取消锚点" : "设为锚点"}</button>
          <button type="button" class="resume-mini-btn" data-hist-resume-sid="${sid}"${session.is_busy || isResuming ? " disabled" : ""}>续聊</button>
          ${session.latest_run_id ? `<button type="button" class="pin-btn" data-open-run="${esc(session.latest_run_id)}">查看</button>` : ""}
        </div>
      </article>
    `;
  }).join("");
}

function renderTopQuotaBar(data: CockpitPayload): string {
  const codex = data.account_usage?.codex;
  const dsh = data.account_usage?.dsh;
  const settings = data.settings;
  const codexSessTok = data.state?.agents?.codex?.session_tokens?.total ?? 0;
  const dshTodayTok = (dsh?.ledger ?? data.ledger?.dsh)?.today?.total ?? 0;

  const weekLeft = codex?.secondary ? Math.max(0, Math.round(100 - codex.secondary.used_percent)) : null;
  const fiveLeft = codex?.primary ? Math.max(0, Math.round(100 - codex.primary.used_percent)) : null;
  const effortHint = settings?.codex_reasoning_effort ? ` · ${settings.codex_reasoning_effort}` : "";

  const codexSeg = codex?.available
    ? `<span class="qb-seg"><strong>Codex</strong>` +
      (weekLeft !== null ? ` 周 ${weekLeft}% ${renderRing(weekLeft, "mini")}` : "") +
      (fiveLeft !== null ? ` 5h ${fiveLeft}% ${renderRing(fiveLeft, "mini")}` : "") +
      (effortHint ? `<span class="qb-tok">${esc(effortHint)}</span>` : "") +
      (codexSessTok > 0 ? `<span class="qb-tok">${fmtTok(codexSessTok)}</span>` : "") +
      `</span>`
    : `<span class="qb-seg"><strong>Codex</strong> <span>${esc(shortModelName(settings?.codex_model || codex?.last_model || codex?.default_model))}${esc(effortHint)}</span></span>`;

  const dshModelLabel = shortModelName(settings?.dsh_model || dsh?.default_model);
  const dshSeg = `<span class="qb-seg"><strong>DSH</strong> <span>${esc(dshModelLabel)}</span> <span class="qb-tok">今日 ${fmtTok(dshTodayTok)}</span></span>`;

  let drawerHtml = "";
  if (usageDrawerOpen) {
    const codexLedger = codex?.ledger ?? data.ledger?.codex;
    const dshLedger = dsh?.ledger ?? data.ledger?.dsh;
    const weekRow = codex?.secondary
      ? `<div class="drawer-row">
           <div><div>Weekly limit</div><div class="drawer-reset">${esc(fmtResetsIn(codex.secondary.resets_at))}</div></div>
           <div class="drawer-right">${weekLeft}% left ${renderRing(weekLeft ?? 0, "md")}</div>
         </div>`
      : "";
    const fiveRow = codex?.primary
      ? `<div class="drawer-row">
           <div><div>5h limit</div><div class="drawer-reset">${esc(fmtResetsIn(codex.primary.resets_at))}</div></div>
           <div class="drawer-right">${fiveLeft}% left ${renderRing(fiveLeft ?? 0, "md")}</div>
         </div>`
      : "";

    const dshBalanceInfo =
      dsh?.balance_available && dsh.balance?.balance_infos?.length
        ? dsh.balance.balance_infos.map((b) => `${esc(b.currency || "CNY")} ${esc(b.total_balance || "0")}`).join(" · ")
        : `托管凭据（未暴露余额接口，本地账本追踪）`;

    drawerHtml = `
      <div class="quota-drawer">
        <div class="drawer-col">
          <div class="drawer-head">
            <span>Local Codex (GPT)${codex?.plan_type ? ` · ${esc(codex.plan_type.toUpperCase())}` : ""}</span>
            <span class="drawer-sub">${esc(settings?.codex_model || codex?.last_model || codex?.default_model || "—")}${esc(effortHint)}</span>
          </div>
          ${weekRow || '<div class="drawer-reset">暂无窗口数据</div>'}
          ${fiveRow}
          <div class="ledger-inline">
            <span>今日 <b>${fmtTok(codexLedger?.today?.total)}</b> (${codexLedger?.today?.calls ?? 0}次)</span>
            <span>7日 <b>${fmtTok(codexLedger?.last_7_days?.total)}</b></span>
            <span>累计 <b>${fmtTok(codexLedger?.all_time?.total)}</b></span>
          </div>
        </div>
        <div class="drawer-col">
          <div class="drawer-head">
            <span>Local DeepSeek Harness</span>
            <span class="drawer-sub">${esc(settings?.dsh_model || `${dsh?.provider || "dsh"}/${dsh?.default_model || "—"}`)}</span>
          </div>
          <div class="drawer-reset">${dshBalanceInfo}</div>
          <div class="drawer-reset">接口: ${esc(dsh?.base_url || "—")}</div>
          <div class="ledger-inline">
            <span>今日 <b>${fmtTok(dshLedger?.today?.total)}</b> (${dshLedger?.today?.calls ?? 0}次)</span>
            <span>7日 <b>${fmtTok(dshLedger?.last_7_days?.total)}</b></span>
            <span>累计 <b>${fmtTok(dshLedger?.all_time?.total)}</b></span>
          </div>
        </div>
        <div class="drawer-foot">
          <span>上次刷新: ${esc(fmtTimeShort(data.account_usage?.updated_at))}</span>
          <span>清空流程不清除长期 Token 账本 (usage_ledger.json)</span>
        </div>
      </div>
    `;
  }

  return `
      <div class="quota-bar">
        <div class="quota-bar-left" id="toggle-drawer" title="点击展开/收起额度与账本详情">
          ${codexSeg}
          <span class="qb-sep">|</span>
          ${dshSeg}
        </div>
        <div class="qb-actions">
          <button class="icon-btn${historyDrawerOpen ? " active" : ""}" id="btn-toggle-history" title="历史会话与锚点管理" aria-expanded="${historyDrawerOpen}" aria-controls="history-drawer">
            ${SVG_HISTORY}
          </button>
          <button class="icon-btn${settingsDrawerOpen ? " active" : ""}" id="btn-settings" title="模型、思考难度、超时与预警设置" aria-expanded="${settingsDrawerOpen}">
            ${SVG_SLIDERS}
          </button>
          <button class="icon-btn" id="btn-refresh" title="刷新额度（仅重读本地会话日志与账本，不向 Codex 发送探测请求）" ${isRefreshingUsage ? "disabled" : ""}>
            <span class="${isRefreshingUsage ? "spin" : ""}">${SVG_REFRESH}</span>
          </button>
          <button class="icon-btn" id="btn-reset" title="清空当前流程（保留长期账本）" ${isResetting ? "disabled" : ""}>
            ${SVG_TRASH}
          </button>
          <button class="icon-btn${usageDrawerOpen ? " active" : ""}" id="btn-drawer" title="${usageDrawerOpen ? "收起额度详情" : "展开额度详情"}" aria-expanded="${usageDrawerOpen}">
            <span style="display:inline-flex;transform:${usageDrawerOpen ? "rotate(180deg)" : "none"};transition:transform 0.15s">${SVG_CHEVRON}</span>
          </button>
        </div>
      </div>
      ${drawerHtml}
  `;
}

// --- 2. View 1: Main Flow View (Codex Narrative Timeline) ---
function computeTotalFlowDurationSec(data: CockpitPayload): number | null {
  const runs = data.state?.runs ?? [];
  const plan = data.state?.plan;
  const starts: number[] = [];
  const ends: number[] = [];

  if (plan?.created_at) {
    const t = Date.parse(plan.created_at);
    if (!Number.isNaN(t)) starts.push(t);
  }
  for (const r of runs) {
    if (r.started_at) {
      const s = Date.parse(r.started_at);
      if (!Number.isNaN(s)) starts.push(s);
    }
    if (r.ended_at) {
      const e = Date.parse(r.ended_at);
      if (!Number.isNaN(e)) ends.push(e);
    } else if (r.status === "running") {
      ends.push(Date.now());
    }
  }
  if (!starts.length) return null;
  const minS = Math.min(...starts);
  const maxE = ends.length ? Math.max(...ends) : Date.now();
  return Math.max(0, (maxE - minS) / 1000);
}

function renderMainFlowView(data: CockpitPayload): string {
  const plan = data.state?.plan;
  const runs = data.state?.runs ?? [];
  const timeline = data.state?.timeline ?? [];
  const events = data.events ?? [];

  if (!plan && !runs.length && !timeline.length) {
    return `
      <main class="canvas">
        <div class="empty-state">
          <div>当前没有进行中的多代理任务</div>
          <p>在 Antigravity 中下达任务，主代理委派 Codex / DeepSeek Harness 后，执行时间线将实时呈现在这里。点击右上角调节图标可随时切换默认模型与思考难度。</p>
        </div>
      </main>
    `;
  }

  const totalSec = computeTotalFlowDurationSec(data);
  const durLabel = totalSec !== null ? `用时 ${fmtDurSec(totalSec)}` : "执行计划";

  let planStepsHtml = "";
  if (planStepsOpen && plan?.steps?.length) {
    planStepsHtml = `
      <div class="plan-steps-box">
        ${plan.steps
          .map(
            (s) => `
          <div class="plan-step-row">
            <div class="plan-step-left">
              <span class="status-dot ${esc(s.status)}"></span>
              <span class="plan-step-title">${esc(s.index)}. ${esc(s.title)}</span>
              ${s.note ? `<span class="plan-step-note">— ${esc(s.note)}</span>` : ""}
            </div>
            <span class="tl-meta">${esc(s.agent)} ${s.duration_ms ? `· ${esc(fmtDurMs(s.duration_ms))}` : ""}</span>
          </div>`
          )
          .join("")}
      </div>
    `;
  }

  let leadSummary = "";
  if (plan) {
    const doneCnt = plan.steps.filter((s) => s.status === "done").length;
    const runningStep = plan.steps.find((s) => s.status === "running");
    const phaseNote = runningStep
      ? `正在执行第 ${runningStep.index} 步：${runningStep.title}`
      : doneCnt === plan.steps.length
        ? `全部 ${plan.steps.length} 个步骤已完成`
        : `已完成 ${doneCnt}/${plan.steps.length} 步`;
    leadSummary = `<div class="lead-text">${esc(plan.title)} — <span style="color:var(--fg-muted)">${esc(phaseNote)}</span></div>`;
  }

  const runMap = new Map<string, RunSummary>();
  const runIndexMap = new Map<string, number>();
  runs.forEach((r, idx) => {
    runMap.set(r.run_id, r);
    runIndexMap.set(r.run_id, idx);
  });

  let groupHtml = "";
  if (runs.length) {
    const anyRunning = runs.some((r) => r.status === "running");
    const anyFailed = runs.some((r) => r.status === "failed" || r.status === "cancelled");
    const iconsHtml = runs
      .slice(0, 6)
      .map((r, i) => renderAgentGlyph(r.agent, r.status === "running", i))
      .join("");
    const names = runs.map((r) => r.task_title || (r.agent === "codex" ? "Codex" : "DSH"));
    const namesStr =
      names.length <= 3
        ? names.join("、")
        : `${names.slice(0, 3).join("、")} 等 ${names.length} 个子代理`;
    const stateWord = anyRunning ? "进行中" : anyFailed ? "部分异常" : "已完成";

    const rowsSource: TimelineItem[] = timeline.length
      ? timeline
      : runs.flatMap((r) => {
          const list: TimelineItem[] = [
            {
              id: `${r.run_id}-s`,
              ts: r.started_at || "",
              kind: "run_started",
              run_id: r.run_id,
              agent: r.agent,
              task_title: r.task_title,
              text: `${r.task_title} 开始工作`,
            },
          ];
          if (r.status !== "running") {
            list.push({
              id: `${r.run_id}-e`,
              ts: r.ended_at || "",
              kind: r.status === "done" ? "run_completed" : "run_failed",
              run_id: r.run_id,
              agent: r.agent,
              task_title: r.task_title,
              duration_sec: r.duration_sec,
              total_tokens: r.usage?.total ?? r.tokens?.total ?? 0,
              text: `${r.task_title} ${r.status === "done" ? "已完成" : "执行失败"}`,
            });
          }
          return list;
        });

    const rowsHtml = rowsSource
      .map((item) => {
        const run = runMap.get(item.run_id);
        const rIdx = runIndexMap.get(item.run_id) ?? 0;
        const isMsg = item.kind === "message_sent";
        const isDone = item.kind === "run_completed";
        const isFail = item.kind === "run_failed";
        const isRunningRow = item.kind === "run_started" && run?.status === "running";

        const leftIco = isMsg
          ? `<span class="cmd-ico">${SVG_MSG}</span>`
          : renderAgentGlyph(item.agent, isRunningRow, rIdx);

        const metaParts: string[] = [];
        if (isDone || isFail) {
          const dur = item.duration_sec ?? run?.duration_sec;
          const tok = item.total_tokens ?? run?.usage?.total ?? run?.tokens?.total;
          if (dur !== undefined && dur !== null) metaParts.push(fmtDurSec(dur));
          if (tok && tok > 0) metaParts.push(fmtTok(tok));
        } else if (isRunningRow) {
          if (run?.command_count) metaParts.push(`${run.command_count} 条命令`);
          metaParts.push("运行中…");
        }

        const stopBtnHtml = isRunningRow
          ? `<button class="stop-btn" data-stop-run="${esc(item.run_id)}" title="停止该子代理">停止</button>`
          : "";
        const resumeMiniHtml =
          isFail && run?.session_id
            ? `<button class="resume-mini-btn" data-quick-resume="${esc(item.run_id)}" title="沿用原会话断点续跑">继续</button>`
            : "";

        const rightMeta = `<span class="tl-meta">${stopBtnHtml}${resumeMiniHtml}${esc(metaParts.join(" · "))}${SVG_CHEVRON_RIGHT}</span>`;
        const rowBadges =
          item.kind === "run_started" || isDone || isFail ? buildRouteBadges(run, false) : [];
        return `
          <div class="tl-row${isFail ? " failed" : ""}" data-open-run="${esc(item.run_id)}" title="点击进入子代理详情页">
            <div class="tl-row-main">
              ${leftIco}
              <span class="tl-text">${esc(item.text)}</span>
              ${rowBadges.join("")}
            </div>
            ${rightMeta}
          </div>
        `;
      })
      .join("");

    groupHtml = `
      <div class="group-block">
        <div class="group-header" id="toggle-main-group">
          <span class="icon-cluster">${iconsHtml}</span>
          <span>${esc(namesStr)} ${esc(stateWord)}</span>
          <span class="chev ${mainGroupOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
        </div>
        ${mainGroupOpen ? `<div class="guide-list">${rowsHtml}</div>` : ""}
      </div>
    `;
  }

  const debugHtml = events.length
    ? `
      <div class="debug-wrap">
        <div class="debug-toggle" id="toggle-debug">
          <span class="chev ${debugOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
          <span>查看原始事件流 (Debug · ${events.length})</span>
        </div>
        ${
          debugOpen
            ? `<div class="debug-list">${events
                .slice()
                .reverse()
                .map(
                  (e) =>
                    `<div class="debug-line">[${esc(fmtTimeShort(e.ts))}] ${esc(e.agent)} · ${esc(e.event_type)} · ${esc(e.summary)}</div>`
                )
                .join("")}</div>`
            : ""
        }
      </div>
    `
    : "";

  return `
    <main class="canvas">
      <div class="muted-toggle" id="toggle-plan-steps">
        <span>${esc(durLabel)}</span>
        <span class="chev ${planStepsOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
      </div>
      ${planStepsHtml}
      ${leadSummary}
      ${groupHtml}
      ${debugHtml}
    </main>
  `;
}

// --- 3. View 2: Subagent Detail View ---
interface ActivityGroup {
  id: string;
  kind: "commands" | "messages" | "phase_only";
  title: string;
  items: RunActivity[];
  running: boolean;
}

function groupActivities(activities: RunActivity[]): ActivityGroup[] {
  const groups: ActivityGroup[] = [];
  let pendingPhase: RunActivity | null = null;

  for (const act of activities) {
    if (act.kind === "phase" || act.kind === "reasoning") {
      if (pendingPhase) {
        groups.push({
          id: `grp-${pendingPhase.id}`,
          kind: "phase_only",
          title: pendingPhase.title || "思考阶段",
          items: [pendingPhase],
          running: pendingPhase.status === "running",
        });
      }
      pendingPhase = act;
      continue;
    }

    if (act.kind === "command") {
      if (pendingPhase) {
        groups.push({
          id: `grp-${pendingPhase.id}`,
          kind: "commands",
          title: pendingPhase.title || "运行了命令",
          items: [act],
          running: act.status === "running",
        });
        pendingPhase = null;
      } else {
        const last = groups[groups.length - 1];
        if (last && last.kind === "commands") {
          last.items.push(act);
          if (act.status === "running") last.running = true;
        } else {
          groups.push({
            id: `grp-cmd-${act.id}`,
            kind: "commands",
            title: "运行了命令",
            items: [act],
            running: act.status === "running",
          });
        }
      }
      continue;
    }

    if (act.kind === "message") {
      if (pendingPhase) {
        groups.push({
          id: `grp-${pendingPhase.id}`,
          kind: "phase_only",
          title: pendingPhase.title || "思考阶段",
          items: [pendingPhase],
          running: pendingPhase.status === "running",
        });
        pendingPhase = null;
      }
      const last = groups[groups.length - 1];
      if (last && last.kind === "messages") {
        last.items.push(act);
      } else {
        groups.push({
          id: `grp-msg-${act.id}`,
          kind: "messages",
          title: "代理消息更新",
          items: [act],
          running: false,
        });
      }
    }
  }

  if (pendingPhase) {
    groups.push({
      id: `grp-${pendingPhase.id}`,
      kind: "phase_only",
      title: pendingPhase.title || "思考阶段",
      items: [pendingPhase],
      running: pendingPhase.status === "running",
    });
  }

  return groups;
}

function renderDetailView(data: CockpitPayload, run: RunDetail): string {
  const runs = data.state?.runs ?? [];
  const rIdx = Math.max(0, runs.findIndex((r) => r.run_id === run.run_id));
  const isRunning = run.status === "running";
  const usage = run.usage ?? run.tokens ?? {};

  const liveSec =
    run.duration_sec !== undefined && run.duration_sec !== null
      ? run.duration_sec
      : run.started_at
        ? Math.max(0, (Date.now() - Date.parse(run.started_at)) / 1000)
        : 0;

  const modelLabel = run.reasoning_effort
    ? `${shortModelName(run.model)} · ${run.reasoning_effort}`
    : shortModelName(run.model);

  const groups = groupActivities(run.activities ?? []);

  const groupsHtml = groups
    .map((g) => {
      const isOpen = detailAllGroupsOpen && !collapsedDetailGroups.has(g.id);
      if (g.kind === "phase_only") {
        const p = g.items[0];
        return `
          <div class="group-block">
            <div class="group-header" data-toggle-grp="${esc(g.id)}">
              <span class="cmd-ico">${SVG_TERM}</span>
              <span>${esc(g.title)}</span>
              <span class="chev ${isOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
            </div>
            ${isOpen && p.detail ? `<div class="prompt-preview">${esc(p.detail)}</div>` : ""}
          </div>
        `;
      }

      if (g.kind === "messages") {
        return `
          <div class="group-block">
            <div class="group-header" data-toggle-grp="${esc(g.id)}">
              ${renderAgentGlyph(run.agent, false, rIdx)}
              <span>${g.items.length} 条代理消息</span>
              <span class="chev ${isOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
            </div>
            ${
              isOpen
                ? `<div class="guide-list">${g.items
                    .map(
                      (m) => `
                    <div class="cmd-row">
                      <div class="cmd-line">
                        <span class="cmd-ico">${SVG_MSG}</span>
                        <span>${esc(m.title || "已向父代理发送消息")}</span>
                      </div>
                    </div>`
                    )
                    .join("")}</div>`
                : ""
            }
          </div>
        `;
      }

      const countLabel = g.title === "运行了命令" && g.items.length > 1 ? `${g.title} (${g.items.length})` : g.title;
      const cmdRows = g.items
        .map((c) => {
          const isFailed =
            c.status === "failed" || (c.exit_code !== undefined && c.exit_code !== null && c.exit_code !== 0);
          const isCmdRunning = c.status === "running";
          const isExpanded = expandedCmdIds.has(c.id);
          const displayCmd = c.command_text || c.title || c.tool_name || "";
          const failPrefix = isFailed ? `<span class="cmd-fail-tag">命令执行失败</span>` : "";
          const runSuffix = isCmdRunning ? `<span class="tl-meta">运行中…</span>` : "";

          return `
            <div class="cmd-row" data-toggle-cmd="${esc(c.id)}" title="点击展开命令与输出预览">
              <div class="cmd-line">
                <span class="cmd-ico">${SVG_TERM}</span>
                ${failPrefix}
                <span class="cmd-text">${isFailed ? `(${esc(displayCmd)})` : esc(displayCmd)}</span>
                ${runSuffix}
              </div>
              ${
                isExpanded
                  ? `<div class="cmd-expand">
                       <div class="cmd-expand-label">完整命令${c.exit_code !== undefined && c.exit_code !== null ? ` · exit=${c.exit_code}` : ""}</div>
                       <div>${esc(displayCmd)}</div>
                       ${
                         c.output_preview
                           ? `<div class="cmd-expand-label" style="margin-top:8px;">输出预览</div><div>${esc(c.output_preview)}</div>`
                           : ""
                       }
                     </div>`
                  : ""
              }
            </div>
          `;
        })
        .join("");

      return `
        <div class="group-block">
          <div class="group-header" data-toggle-grp="${esc(g.id)}">
            <span class="cmd-ico">${SVG_TERM}</span>
            <span>${esc(countLabel)}</span>
            ${g.running ? `<span class="status-dot running"></span>` : ""}
            <span class="chev ${isOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
          </div>
          ${isOpen ? `<div class="guide-list">${cmdRows}</div>` : ""}
        </div>
      `;
    })
    .join("");

  const promptToggleHtml = run.prompt
    ? `
      <div class="group-block">
        <div class="muted-toggle" id="toggle-prompt">
          <span>已接收任务指令</span>
          <span class="chev ${detailPromptOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
        </div>
        ${detailPromptOpen ? `<div class="prompt-preview">${esc(run.prompt)}</div>` : ""}
      </div>
    `
    : "";

  const tokenPopoverHtml = detailTokenOpen
    ? `
      <div class="token-popover">
        <span>Input <b>${fmtTok(usage.input)}</b></span>
        <span>Cached <b>${fmtTok(usage.cached)}</b></span>
        <span>Output <b>${fmtTok(usage.output)}</b></span>
        ${usage.reasoning ? `<span>Reasoning <b>${fmtTok(usage.reasoning)}</b></span>` : ""}
        <span>Total <b>${fmtTok(usage.total)}</b></span>
      </div>
    `
    : "";

  const finalHtml = run.final_markdown
    ? `
      <article class="md-body">${renderMarkdown(run.final_markdown)}</article>
      ${run.final_markdown_truncated ? "" : `<div class="md-actions">
        <button class="copy-btn" id="btn-copy-md" title="复制完整回复">
          ${SVG_COPY}
          <span>${copiedNotice ? "已复制" : "复制全文"}</span>
        </button>
      </div>`}
    `
    : run.error_message
      ? `<div class="cmd-expand" style="color:var(--err);margin-left:0;margin-top:14px;">${esc(run.error_message)}</div>`
      : isRunning
        ? `<div class="muted-toggle" style="margin-top:12px;cursor:default;"><span class="status-dot running"></span> 正在执行中（${esc(run.last_activity || "等待输出")}）…</div>`
        : "";
  const detailNotice = detailLoadError || (loadingRunDetails.has(run.run_id) ? "正在加载完整详情…" : "");

  const resumeBarHtml =
    !isRunning && run.session_id
      ? `
      <div class="resume-bar">
        <input
          id="resume-input"
          class="resume-input"
          type="text"
          value="${esc(resumeDraft)}"
          placeholder="输入追问或留空直接点「继续执行」，将沿用原会话上下文续跑…"
          ${isResuming ? "disabled" : ""}
        />
        <button id="btn-resume-run" class="resume-btn" data-resume-run="${esc(run.run_id)}" ${isResuming ? "disabled" : ""}>
          ${isResuming ? "启动中…" : "继续执行"}
        </button>
      </div>
      ${resumeErrorMsg ? `<div class="footnote" style="color:var(--err);margin-top:4px;">${esc(resumeErrorMsg)}</div>` : ""}
    `
      : "";

  const detailBadges = buildRouteBadges(run, true);
  const isPinned = Boolean(run.session_id && payload?.pinned_sessions?.[run.agent] === run.session_id);
  const pinBtnHtml = run.session_id
    ? `<button class="pin-btn${isPinned ? " active" : ""}" id="btn-pin-session" data-pin-agent="${esc(run.agent)}" data-pin-sid="${esc(isPinned ? "" : run.session_id)}" title="${isPinned ? "点击取消该代理的默认续聊锚点" : "锁定为该代理后续自动续聊的优先锚点"}">${isPinned ? "已锁为续聊锚点" : "设为续聊锚点"}</button>`
    : "";

  return `
    <div class="detail-topbar">
      <div class="detail-topbar-left">
        <button class="icon-btn" id="btn-back" title="返回主流程">${SVG_BACK}</button>
        ${renderAgentGlyph(run.agent, isRunning, rIdx)}
        <span class="detail-title">${esc(run.task_title || run.run_id)}</span>
        ${detailBadges.join("")}
      </div>
      <div class="detail-topbar-right">
        ${pinBtnHtml}
        ${isRunning ? `<button class="stop-btn" data-stop-run="${esc(run.run_id)}">停止任务</button>` : ""}
        <span>${esc(modelLabel)}</span>
        <button class="detail-token-btn" id="btn-token-detail" title="点击查看 Input / Cached / Output 明细">
          ${fmtTok(usage.total)} tok
        </button>
      </div>
    </div>
    <main class="canvas">
      ${tokenPopoverHtml}
      <div class="muted-toggle" id="toggle-all-groups">
        <span>用时 ${esc(fmtDurSec(liveSec))}</span>
        <span class="chev ${detailAllGroupsOpen ? "" : "collapsed"}">${SVG_CHEVRON}</span>
      </div>
      ${promptToggleHtml}
      ${groupsHtml}
      ${finalHtml}
      ${detailNotice ? `<p class="detail-load-notice" role="status">${esc(detailNotice)}</p>` : ""}
      ${resumeBarHtml}
    </main>
  `;
}

// --- Render & Event Binding ---
function computeRenderSig(): string {
  const activeRun = selectedRunId ? runCache[selectedRunId] : undefined;
  return JSON.stringify({
    selectedRunId,
    usageDrawerOpen,
    settingsDrawerOpen,
    historyDrawerOpen,
    historyFilter,
    historyErrorMsg,
    settingsSavedNotice,
    planStepsOpen,
    mainGroupOpen,
    debugOpen,
    detailAllGroupsOpen,
    detailPromptOpen,
    detailTokenOpen,
    collapsedDetailGroups: Array.from(collapsedDetailGroups),
    expandedCmdIds: Array.from(expandedCmdIds),
    copiedNotice,
    isRefreshingUsage,
    isResetting,
    updatedAt: payload?.state?.updated_at,
    auUpdatedAt: payload?.account_usage?.updated_at,
    settings: pendingSettings ?? payload?.settings,
    pinnedSessions: payload?.pinned_sessions,
    quotaAlert: payload?.quota_alert,
    recentSessionsLen: payload?.recent_sessions?.length,
    recentSessions: historyDrawerOpen ? payload?.recent_sessions : undefined,
    runLen: payload?.state?.runs?.length,
    tlLen: payload?.state?.timeline?.length,
    evLen: payload?.events?.length,
    activeRunStatus: activeRun?.status,
    activeRunActs: activeRun?.activities?.length,
    activeRunMdLen: activeRun?.final_markdown?.length,
    activeRunMdTruncated: activeRun?.final_markdown_truncated,
    activeRunTok: activeRun?.usage?.total,
    detailLoading: loadingRunDetails.has(selectedRunId),
    detailLoadError,
    isResuming,
    resumeErrorMsg,
  });
}

function updateHistoryDrawer(slot: HTMLElement, data: CockpitPayload): void {
  if (!historyDrawerOpen) {
    if (slot.firstElementChild) slot.replaceChildren();
    return;
  }

  if (!slot.firstElementChild) {
    historyResultsHtml = "";
    slot.innerHTML = `
      <section class="history-drawer" id="history-drawer" aria-labelledby="history-heading">
        <header class="history-header">
          <h2 id="history-heading">历史会话与锚点管理</h2>
          <input id="history-filter-input" type="search" aria-label="搜索历史会话" placeholder="搜索会话、工作区或文件" value="${esc(historyFilter)}" />
        </header>
        <p class="history-error" role="status"></p>
        <div class="history-results"></div>
      </section>
    `;
    const input = slot.querySelector<HTMLInputElement>("#history-filter-input")!;
    const results = slot.querySelector<HTMLElement>(".history-results")!;
    input.addEventListener("input", () => {
      historyFilter = input.value;
      if (payload) updateHistoryResults(results, payload);
      results.scrollTop = 0;
    });
    results.addEventListener("click", (event) => {
      const button = (event.target as Element).closest<HTMLButtonElement>("button");
      if (!button || button.disabled) return;
      const { histPinAgent, histPinSid, histResumeSid, openRun } = button.dataset;
      if (histPinAgent) {
        void triggerPinSession(histPinAgent, histPinSid ?? "");
      } else if (histResumeSid) {
        void triggerResumeSession(histResumeSid);
      } else if (openRun) {
        historyDrawerOpen = false;
        void openRunDetail(openRun);
      }
    });
  }

  updateHistoryResults(slot.querySelector<HTMLElement>(".history-results")!, data);
  const error = slot.querySelector<HTMLElement>(".history-error")!;
  if (error.textContent !== historyErrorMsg) error.textContent = historyErrorMsg;
}

function updateHistoryResults(results: HTMLElement, data: CockpitPayload): void {
  const html = renderHistorySessions(data);
  if (html === historyResultsHtml) return;
  results.innerHTML = html;
  historyResultsHtml = html;
}

function updateSettingsDrawer(slot: HTMLElement, data: CockpitPayload): void {
  if (!settingsDrawerOpen) {
    if (slot.firstElementChild) slot.replaceChildren();
    settingsDeferredSync = false;
    return;
  }

  const vm = buildSettingsViewModel(data);
  if (!slot.firstElementChild) {
    slot.innerHTML = renderSettingsDrawer(vm);
    const initSelectSig = (id: string, opts: string) => {
      const el = slot.querySelector<HTMLSelectElement>(`#${id}`);
      if (el) el.dataset.optsSig = opts.replace(/ selected/g, "");
    };
    initSelectSig("set-codex-model", vm.codexModelOpts);
    initSelectSig("select-codex-doc-model", vm.docModelOpts);
    initSelectSig("set-dsh-model", vm.dshModelOpts);
    initSelectSig("set-idle-timeout", vm.idleOpts);
    initSelectSig("set-total-timeout", vm.totalOpts);
    initSelectSig("select-quota-5h", vm.quota5hOpts);
    initSelectSig("select-quota-week", vm.quotaWeekOpts);
    const effortGroup = slot.querySelector<HTMLElement>("#settings-effort-group");
    if (effortGroup) effortGroup.dataset.sig = vm.effortBtns;
    return;
  }

  // Update status/subtitle text and controls in-place so open <select> menus are never destroyed.
  const setText = (id: string, text: string) => {
    const el = slot.querySelector<HTMLElement>(`#${id}`);
    if (el && el.textContent !== text) el.textContent = text;
  };
  setText("sub-codex-model", vm.codexModelSub);
  setText("sub-codex-effort", vm.effortSub);
  setText("sub-dsh-model", vm.dshModelSub);
  setText("settings-saved-notice", settingsSavedNotice);

  const effortGroup = slot.querySelector<HTMLElement>("#settings-effort-group");
  if (effortGroup && effortGroup.dataset.sig !== vm.effortBtns) {
    effortGroup.innerHTML = vm.effortBtns;
    effortGroup.dataset.sig = vm.effortBtns;
  }

  const syncSelect = (id: string, optsHtml: string, value: string) => {
    const el = slot.querySelector<HTMLSelectElement>(`#${id}`);
    if (!el) return;
    const optsSig = optsHtml.replace(/ selected/g, "");
    if (document.activeElement === el) {
      if (el.dataset.optsSig !== optsSig) settingsDeferredSync = true;
      return;
    }
    if (el.dataset.optsSig !== optsSig) {
      el.innerHTML = optsHtml;
      el.dataset.optsSig = optsSig;
    }
    if (el.value !== value) el.value = value;
  };

  syncSelect("set-codex-model", vm.codexModelOpts, vm.codexModelVal);
  syncSelect("select-codex-doc-model", vm.docModelOpts, vm.docModelVal);
  syncSelect("set-dsh-model", vm.dshModelOpts, vm.dshModelVal);
  syncSelect("set-idle-timeout", vm.idleOpts, vm.idleVal);
  syncSelect("set-total-timeout", vm.totalOpts, vm.totalVal);
  syncSelect("select-quota-5h", vm.quota5hOpts, vm.quota5hVal);
  syncSelect("select-quota-week", vm.quotaWeekOpts, vm.quotaWeekVal);
}

function bindSettingsSlotEvents(slot: HTMLElement): void {
  slot.addEventListener("change", (ev) => {
    const target = ev.target;
    if (!(target instanceof HTMLSelectElement)) return;
    switch (target.id) {
      case "set-codex-model":
        void pushSettingsPatch({ codex_model: target.value });
        break;
      case "select-codex-doc-model":
        void pushSettingsPatch({ codex_doc_model: target.value });
        break;
      case "select-quota-5h":
        void pushSettingsPatch({ quota_stop_5h_left_pct: Number(target.value) });
        break;
      case "select-quota-week":
        void pushSettingsPatch({ quota_stop_week_left_pct: Number(target.value) });
        break;
      case "set-dsh-model":
        void pushSettingsPatch({ dsh_model: target.value });
        break;
      case "set-idle-timeout":
        void pushSettingsPatch({ default_idle_timeout: Number(target.value) });
        break;
      case "set-total-timeout":
        void pushSettingsPatch({ default_timeout: Number(target.value) });
        break;
    }
  });
  slot.addEventListener("click", (ev) => {
    const btn = (ev.target as Element | null)?.closest<HTMLButtonElement>("[data-set-effort]");
    if (!btn) return;
    void pushSettingsPatch({ codex_reasoning_effort: btn.dataset.setEffort ?? "" });
  });
  slot.addEventListener("focusout", (ev) => {
    if (!(ev.target instanceof HTMLSelectElement) && !settingsDeferredSync) return;
    window.setTimeout(() => {
      if (payload && settingsDrawerOpen) {
        settingsDeferredSync = false;
        updateSettingsDrawer(slot, payload);
      }
    }, 0);
  });
}

function render(force = false): void {
  const root = document.getElementById("root");
  if (!root) return;

  if (!payload) {
    quotaControlsHtml = "";
    cockpitBodyHtml = "";
    root.innerHTML = `<div class="app-shell"><main class="canvas"><div class="empty-state">正在连接 Subagent Cockpit…</div></main></div>`;
    return;
  }

  const sig = computeRenderSig();
  if (!force && sig === lastRenderSig) return;
  lastRenderSig = sig;

  let bodyHtml: string;
  if (selectedRunId) {
    const activeRun =
      runCache[selectedRunId] ?? payload.state?.runs?.find((r) => r.run_id === selectedRunId);
    if (activeRun) {
      bodyHtml = renderDetailView(payload, activeRun);
    } else {
      bodyHtml = `
        <div class="detail-topbar">
          <button class="icon-btn" id="btn-back" title="返回主流程">${SVG_BACK}</button>
        </div>
        <main class="canvas"><div class="empty-state" role="status">${esc(detailLoadError || "正在加载运行详情…")}</div></main>
      `;
    }
  } else {
    bodyHtml = renderMainFlowView(payload);
  }

  if (!root.querySelector("#cockpit-view")) {
    quotaControlsHtml = "";
    cockpitBodyHtml = "";
    root.innerHTML = `
      <div class="app-shell">
        <div class="quota-bar-wrap">
          <div id="quota-controls"></div>
          <div id="settings-slot"></div>
          <div id="history-slot"></div>
        </div>
        <div class="quota-alert-banner" role="status" hidden>
          <strong></strong><span>建议整理断点并切号，切号后可直接续聊原会话</span>
        </div>
        <div id="cockpit-view"></div>
      </div>
    `;
    bindSettingsSlotEvents(root.querySelector<HTMLElement>("#settings-slot")!);
  }

  const quotaEl = root.querySelector<HTMLElement>("#quota-controls")!;
  const nextQuotaHtml = renderTopQuotaBar(payload);
  if (nextQuotaHtml !== quotaControlsHtml) {
    quotaEl.innerHTML = nextQuotaHtml;
    quotaControlsHtml = nextQuotaHtml;
    bindQuotaBarEvents(quotaEl);
  }

  updateSettingsDrawer(root.querySelector<HTMLElement>("#settings-slot")!, payload);
  updateHistoryDrawer(root.querySelector<HTMLElement>("#history-slot")!, payload);
  const banner = root.querySelector<HTMLElement>(".quota-alert-banner")!;
  const alert = payload.quota_alert;
  const reasons = banner.querySelector("strong")!;
  const reasonText = alert?.alert ? alert.reasons.join(" · ") : "";
  if (reasons.textContent !== reasonText) reasons.textContent = reasonText;
  banner.hidden = !alert?.alert;

  const viewEl = root.querySelector<HTMLElement>("#cockpit-view")!;
  if (bodyHtml !== cockpitBodyHtml) {
    viewEl.innerHTML = bodyHtml;
    cockpitBodyHtml = bodyHtml;
    bindBodyEvents();
  }
}

function bindQuotaBarEvents(container: HTMLElement): void {
  const toggleDrawer = (drawer: "usage" | "settings" | "history") => {
    const open = !(drawer === "usage" ? usageDrawerOpen : drawer === "settings" ? settingsDrawerOpen : historyDrawerOpen);
    usageDrawerOpen = open && drawer === "usage";
    settingsDrawerOpen = open && drawer === "settings";
    historyDrawerOpen = open && drawer === "history";
    render(true);
    if (historyDrawerOpen) document.getElementById("history-filter-input")?.focus({ preventScroll: true });
  };
  container.querySelector("#toggle-drawer")?.addEventListener("click", () => toggleDrawer("usage"));
  container.querySelector("#btn-drawer")?.addEventListener("click", () => toggleDrawer("usage"));
  container.querySelector("#btn-settings")?.addEventListener("click", () => toggleDrawer("settings"));
  container.querySelector("#btn-toggle-history")?.addEventListener("click", () => toggleDrawer("history"));

  container.querySelector("#btn-refresh")?.addEventListener("click", () => {
    void triggerRefreshUsage();
  });
  container.querySelector("#btn-reset")?.addEventListener("click", () => {
    void triggerResetPanel();
  });
}

function bindBodyEvents(): void {

  // Stop running subagent button (works in both Main Flow and Detail View)
  document.querySelectorAll<HTMLButtonElement>("[data-stop-run]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const rid = btn.dataset.stopRun || "";
      if (rid) void triggerCancelRun(rid);
    });
  });

  // Quick resume button on failed rows in Main Flow
  document.querySelectorAll<HTMLButtonElement>("[data-quick-resume]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const rid = btn.dataset.quickResume || "";
      if (rid) void triggerResumeRun(rid, "");
    });
  });

  // Detail view resume input & button
  const resumeInput = document.getElementById("resume-input") as HTMLInputElement | null;
  resumeInput?.addEventListener("input", () => {
    resumeDraft = resumeInput.value;
  });
  resumeInput?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey && selectedRunId) {
      ev.preventDefault();
      void triggerResumeRun(selectedRunId, resumeDraft);
    }
  });
  document.getElementById("btn-resume-run")?.addEventListener("click", () => {
    const rid = document.getElementById("btn-resume-run")?.dataset.resumeRun || selectedRunId;
    if (rid) void triggerResumeRun(rid, resumeDraft);
  });

  // Main flow toggles
  document.getElementById("toggle-plan-steps")?.addEventListener("click", () => {
    planStepsOpen = !planStepsOpen;
    render(true);
  });
  document.getElementById("toggle-main-group")?.addEventListener("click", () => {
    mainGroupOpen = !mainGroupOpen;
    render(true);
  });
  document.getElementById("toggle-debug")?.addEventListener("click", () => {
    debugOpen = !debugOpen;
    render(true);
  });

  // Drill into View 2
  document.querySelectorAll<HTMLElement>("#cockpit-view [data-open-run]").forEach((el) => {
    el.addEventListener("click", () => {
      const rid = el.dataset.openRun || "";
      if (rid) void openRunDetail(rid);
    });
  });

  // Detail view controls
  document.getElementById("btn-back")?.addEventListener("click", () => {
    selectedRunId = "";
    detailTokenOpen = false;
    render(true);
  });
  document.getElementById("btn-pin-session")?.addEventListener("click", () => {
    const btn = document.getElementById("btn-pin-session") as HTMLButtonElement | null;
    const ag = btn?.dataset.pinAgent || "";
    const sid = btn?.dataset.pinSid ?? "";
    if (ag) void triggerPinSession(ag, sid);
  });
  document.getElementById("btn-token-detail")?.addEventListener("click", () => {
    detailTokenOpen = !detailTokenOpen;
    render(true);
  });
  document.getElementById("toggle-all-groups")?.addEventListener("click", () => {
    detailAllGroupsOpen = !detailAllGroupsOpen;
    if (detailAllGroupsOpen) collapsedDetailGroups.clear();
    render(true);
  });
  document.getElementById("toggle-prompt")?.addEventListener("click", () => {
    detailPromptOpen = !detailPromptOpen;
    render(true);
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-grp]").forEach((el) => {
    el.addEventListener("click", () => {
      const gid = el.dataset.toggleGrp || "";
      if (!gid) return;
      if (!detailAllGroupsOpen) detailAllGroupsOpen = true;
      if (collapsedDetailGroups.has(gid)) {
        collapsedDetailGroups.delete(gid);
      } else {
        collapsedDetailGroups.add(gid);
      }
      render(true);
    });
  });

  document.querySelectorAll<HTMLElement>("[data-toggle-cmd]").forEach((el) => {
    el.addEventListener("click", () => {
      const cid = el.dataset.toggleCmd || "";
      if (!cid) return;
      if (expandedCmdIds.has(cid)) {
        expandedCmdIds.delete(cid);
      } else {
        expandedCmdIds.add(cid);
      }
      render(true);
    });
  });

  document.getElementById("btn-copy-md")?.addEventListener("click", () => {
    const activeRun = runCache[selectedRunId] || payload?.active_run;
    const text = activeRun?.final_markdown || "";
    if (!text) return;
    navigator.clipboard?.writeText(text).catch(() => {});
    copiedNotice = true;
    render(true);
    window.setTimeout(() => {
      copiedNotice = false;
      render(true);
    }, 1500);
  });
}

function ingestRunDetails(sc: CockpitPayload): void {
  const selectedWasTruncated = runCache[selectedRunId]?.final_markdown_truncated;
  const details = Object.values(sc.run_details ?? {});
  if (sc.active_run) details.push(sc.active_run);
  for (const incoming of details) {
    if (!incoming?.run_id) continue;
    const existing = runCache[incoming.run_id];
    // A running detail can lack markdown until its completion snapshot arrives.
    if (existing?.final_markdown && !existing.final_markdown_truncated && incoming.final_markdown_truncated) continue;
    runCache[incoming.run_id] = incoming;
  }

  if (!selectedWasTruncated && runCache[selectedRunId]?.final_markdown_truncated) {
    void loadFullRunDetail(selectedRunId);
  }
}

async function pushSettingsPatch(patch: Partial<SubagentSettings>): Promise<void> {
  settingsRevision += 1;
  const previous = pendingSettings ?? payload?.settings;
  pendingSettings = {
    codex_model: previous?.codex_model ?? "",
    codex_doc_model: previous?.codex_doc_model ?? DEFAULT_DOC_MODEL,
    codex_reasoning_effort: previous?.codex_reasoning_effort ?? "",
    dsh_model: previous?.dsh_model ?? "",
    default_timeout: previous?.default_timeout ?? 1800,
    default_idle_timeout: previous?.default_idle_timeout ?? 300,
    quota_stop_5h_left_pct: previous?.quota_stop_5h_left_pct ?? DEFAULT_QUOTA_5H,
    quota_stop_week_left_pct: previous?.quota_stop_week_left_pct ?? DEFAULT_QUOTA_WEEK,
    ...patch,
  };
  if (settingsSavedNotice === "保存中…") {
    render(true);
    return;
  }
  window.clearTimeout(settingsNoticeTimer);
  settingsSavedNotice = "保存中…";
  render(true);

  try {
    while (pendingSettings) {
      const saving: SubagentSettings = pendingSettings;
      let sc: CockpitPayload | undefined;
      if (transportMode === "mcp-app" && mcpApp) {
        const res = await mcpApp.callServerTool({ name: "cockpit_save_settings", arguments: { ...saving } });
        if (!res.isError) sc = (res as { structuredContent?: CockpitPayload }).structuredContent;
      } else {
        const resp = await fetch("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(saving),
        });
        if (resp.ok) sc = (await resp.json()) as CockpitPayload;
      }
      if (!sc?.settings) throw new Error("Settings save failed");
      payload = sc;
      settingsRevision += 1;
      ingestRunDetails(sc);
      if (pendingSettings === saving) pendingSettings = null;
    }
    settingsSavedNotice = "已保存";
    render(true);
    settingsNoticeTimer = window.setTimeout(() => {
      settingsSavedNotice = "";
      render(true);
    }, 1500);
  } catch {
    pendingSettings = null;
    settingsSavedNotice = "保存失败（请重启 local-subagents MCP）";
    render(true);
  }
}

async function triggerCancelRun(runId: string): Promise<void> {
  try {
    if (transportMode === "mcp-app" && mcpApp) {
      const res = await mcpApp.callServerTool({
        name: "cockpit_cancel_run",
        arguments: { run_id: runId },
      });
      const sc = (res as { structuredContent?: CockpitPayload })?.structuredContent;
      if (sc) {
        payload = sc;
        ingestRunDetails(sc);
        render(true);
      }
    } else {
      const resp = await fetch("/api/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_id: runId }),
      });
      if (resp.ok) {
        const sc = (await resp.json()) as CockpitPayload;
        payload = sc;
        ingestRunDetails(sc);
        render(true);
      }
    }
  } catch {
    // Ignore
  }
}

async function triggerResumeRun(runId: string, prompt: string): Promise<void> {
  if (isResuming) return;
  isResuming = true;
  resumeErrorMsg = "";
  render(true);
  try {
    let sc: CockpitPayload | undefined;
    if (transportMode === "mcp-app" && mcpApp) {
      const res = await mcpApp.callServerTool({
        name: "cockpit_resume_run",
        arguments: { run_id: runId, prompt: prompt.trim() },
      });
      sc = (res as { structuredContent?: CockpitPayload })?.structuredContent;
    } else {
      const resp = await fetch("/api/resume", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_id: runId, prompt: prompt.trim() }),
      });
      if (resp.ok) sc = (await resp.json()) as CockpitPayload;
    }
    if (sc) {
      payload = sc;
      ingestRunDetails(sc);
      if (sc.resume_error) {
        resumeErrorMsg = sc.resume_error;
      } else if (sc.resumed_run_id) {
        resumeDraft = "";
        selectedRunId = sc.resumed_run_id;
        detailAllGroupsOpen = true;
        collapsedDetailGroups.clear();
        expandedCmdIds.clear();
      }
    }
  } catch {
    resumeErrorMsg = "续跑失败（请确认已重启 local-subagents MCP 到最新版）。";
  } finally {
    isResuming = false;
    render(true);
  }
}

async function triggerResumeSession(sid: string): Promise<void> {
  if (isResuming) return;
  isResuming = true;
  historyErrorMsg = "";
  render(true);
  const args = { session_id: sid };
  try {
    let sc: CockpitPayload | undefined;
    if (transportMode === "mcp-app" && mcpApp) {
      const res = await mcpApp.callServerTool({ name: "cockpit_resume_session", arguments: args });
      sc = (res as { structuredContent?: CockpitPayload }).structuredContent;
    } else {
      const resp = await fetch("/api/resume-session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(args),
      });
      if (resp.ok) sc = (await resp.json()) as CockpitPayload;
    }
    if (!sc) throw new Error("Session resume failed");
    payload = sc;
    ingestRunDetails(sc);
    if (sc.resume_error) {
      historyErrorMsg = sc.resume_error;
    } else if (sc.resumed_run_id) {
      historyDrawerOpen = false;
      resumeDraft = "";
      resumeErrorMsg = "";
      await openRunDetail(sc.resumed_run_id);
    } else {
      throw new Error("Missing resumed run ID");
    }
  } catch {
    historyErrorMsg = "续聊失败，请稍后重试。";
  } finally {
    isResuming = false;
    render(true);
  }
}

async function triggerPinSession(agent: string, sessionId: string): Promise<void> {
  historyErrorMsg = "";
  const args = { agent, session_id: sessionId };
  try {
    let sc: CockpitPayload | undefined;
    if (transportMode === "mcp-app" && mcpApp) {
      const res = await mcpApp.callServerTool({
        name: "cockpit_pin_session",
        arguments: args,
      });
      if (!res.isError) sc = (res as { structuredContent?: CockpitPayload }).structuredContent;
    } else {
      const resp = await fetch("/api/pin-session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(args),
      });
      if (resp.ok) sc = (await resp.json()) as CockpitPayload;
    }
    if (!sc) throw new Error("Session pin failed");
    payload = sc;
    ingestRunDetails(sc);
  } catch {
    historyErrorMsg = "更新锚点失败，请稍后重试。";
  }
  render(true);
}

async function openRunDetail(runId: string): Promise<void> {
  selectedRunId = runId;
  detailLoadError = "";
  detailAllGroupsOpen = true;
  detailPromptOpen = false;
  detailTokenOpen = false;
  collapsedDetailGroups.clear();
  expandedCmdIds.clear();
  const cached = runCache[runId];
  if (!cached || cached.final_markdown_truncated || (!cached.activities && !cached.final_markdown)) {
    await loadFullRunDetail(runId);
  } else {
    render(true);
  }
}

async function loadFullRunDetail(runId: string): Promise<void> {
  if (loadingRunDetails.has(runId)) {
    render();
    return;
  }
  loadingRunDetails.add(runId);
  render();
  try {
    let run: RunDetail | null | undefined;
    if (transportMode === "mcp-app" && mcpApp) {
      const res = await mcpApp.callServerTool({
        name: "cockpit_run_detail",
        arguments: { run_id: runId },
      });
      run = (res as { structuredContent?: { run?: RunDetail | null } }).structuredContent?.run;
    } else {
      const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}`);
      if (resp.ok) {
        const data = (await resp.json()) as { run?: RunDetail | null };
        run = data.run;
      }
    }
    if (!run || run.final_markdown_truncated) throw new Error("Full run detail unavailable");
    runCache[runId] = { ...run, final_markdown_truncated: false };
    if (selectedRunId === runId) detailLoadError = "";
  } catch {
    if (selectedRunId === runId) detailLoadError = "无法加载完整运行详情，请稍后重试。";
  } finally {
    loadingRunDetails.delete(runId);
    if (selectedRunId === runId) render();
  }
}

async function fetchSnapshot(refreshUsage = false): Promise<void> {
  if (inFlightPoll && !refreshUsage) return;
  inFlightPoll = true;
  const snapRev = settingsRevision;
  try {
    const applySnapshot = (sc: CockpitPayload) => {
      const merged =
        (pendingSettings !== null || snapRev !== settingsRevision) && payload?.settings
          ? { ...sc, settings: payload.settings }
          : sc;
      payload = merged;
      ingestRunDetails(merged);
      render();
    };
    if (transportMode === "mcp-app" && mcpApp) {
      let res: unknown;
      try {
        res = await mcpApp.callServerTool({
          name: "cockpit_snapshot",
          arguments: {
            refresh_usage: refreshUsage,
            active_run_id: selectedRunId,
          },
        });
      } catch {
        res = await mcpApp.callServerTool({
          name: "cockpit_snapshot",
          arguments: { refresh_usage: refreshUsage },
        });
      }
      const sc = (res as { structuredContent?: CockpitPayload })?.structuredContent;
      if (sc) applySnapshot(sc);
    } else {
      const qs = selectedRunId ? `?active_run_id=${encodeURIComponent(selectedRunId)}` : "";
      const url = refreshUsage ? `/api/refresh-usage${qs}` : `/api/snapshot${qs}`;
      const resp = await fetch(url, { method: refreshUsage ? "POST" : "GET" });
      if (resp.ok) {
        const sc = (await resp.json()) as CockpitPayload;
        applySnapshot(sc);
      }
    }
  } catch {
    // Keep last good state
  } finally {
    inFlightPoll = false;
  }
}

async function triggerRefreshUsage(): Promise<void> {
  if (isRefreshingUsage) return;
  isRefreshingUsage = true;
  render(true);
  try {
    await fetchSnapshot(true);
  } finally {
    isRefreshingUsage = false;
    render(true);
  }
}

async function triggerResetPanel(): Promise<void> {
  if (isResetting) return;
  isResetting = true;
  render(true);
  try {
    if (transportMode === "mcp-app" && mcpApp) {
      const res = await mcpApp.callServerTool({
        name: "cockpit_reset",
        arguments: {},
      });
      const sc = (res as { structuredContent?: CockpitPayload })?.structuredContent;
      if (sc) payload = sc;
    } else {
      const resp = await fetch("/api/reset", { method: "POST" });
      if (resp.ok) payload = (await resp.json()) as CockpitPayload;
    }
    selectedRunId = "";
    runCache = {};
  } finally {
    isResetting = false;
    render(true);
  }
}

function applyThemeAttr(theme?: string): void {
  if (theme === "light" || theme === "dark") {
    document.documentElement.setAttribute("data-theme", theme);
  }
}

async function boot(): Promise<void> {
  render(true);
  const isEmbedded = window.parent !== window;

  if (isEmbedded) {
    try {
      const app = new App({ name: "Subagent Cockpit", version: "2.1.0" }, {});
      mcpApp = app;

      app.ontoolresult = (result) => {
        const sc = (result as { structuredContent?: CockpitPayload })?.structuredContent;
        if (sc) {
          payload = sc;
          ingestRunDetails(sc);
          render(true);
        }
      };

      app.onhostcontextchanged = (ctx) => {
        if (ctx.theme) {
          applyDocumentTheme(ctx.theme);
          applyThemeAttr(ctx.theme);
        }
        if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
      };

      await app.connect();
      transportMode = "mcp-app";
      const ctx = app.getHostContext();
      if (ctx?.theme) {
        applyDocumentTheme(ctx.theme);
        applyThemeAttr(ctx.theme);
      }
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

      await fetchSnapshot(false);
      window.setInterval(() => {
        void fetchSnapshot(false);
      }, 1000);
      return;
    } catch {
      mcpApp = null;
    }
  }

  transportMode = "web";
  await fetchSnapshot(false);
  window.setInterval(() => {
    void fetchSnapshot(false);
  }, 1000);
}

void boot();
