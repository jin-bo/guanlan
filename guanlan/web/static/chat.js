"use strict";
// 由原 app.js 按关注点拆分（经典脚本，共享全局作用域；非 ES module）。
// 载入顺序见 index.html；boot.js 最后载入。 问答/多轮会话/历史/SSE/斜杠命令/写回执。
// ── 问答 / 多轮会话（fetch 流式读 SSE）─────────────────────────────────────

let conversationId = null;
let chatLoadToken = 0; // 每次切换/新建自增；历史气泡异步回放回来若 token 已变则丢弃（防迟到覆盖）
let chatStreaming = false; // 一轮在飞时为 true：发送按钮切「停止」、回车不再发新轮
let pendingStop = false; // 首轮 id 未回时点了「停止」：标记待停，start 帧回填 id 后立即补发
let currentMode = "read-only"; // 当前会话姿态（P4.5）：徽标显示、/mode 切换更新
let defaultMode = "read-only"; // 进程 --mode 默认（启动 /api/info 拉取）：新会话开局姿态
let appProfile = null; // 进程级画像来源（P5.5.2）：/api/info 的 profile {source, path, warning}；无会话时据它显示标记
let sessionProfile = null; // 当前会话的画像状态（P5.5.2）：会话级 info.profile {state, path, warning}；未知为 null
let profileInfoToken = 0; // 会话切换时自增：迟到的 info 回包不覆盖新会话的标记
let readerMode = false; // 只读多会话部署（P4.9）：启动 /api/info 的 reader 字段；驱动隐藏写/历史/维护 chrome
                        // 与 ?c= 按-id 恢复（决策P4.9-9/12）。安全边界是端点 404，这只是 UX。

// 会话 id ↔ 浏览器 URL 同步：把当前会话写进 ?c=<id>，刷新即据此懒恢复续聊（startup 读取）。
// 用 replaceState（不入浏览器历史栈）——右栏 wiki 走自家 history 数组，与浏览器前进/后退互不干扰。
function syncConversationUrl() {
  const url = new URL(window.location.href);
  if (conversationId) url.searchParams.set("c", conversationId);
  else url.searchParams.delete("c");
  // 注意：wiki.js 有模块级 `let history = []`（右栏 wiki 视图栈）。经典脚本共享全局词法作用域，
  // 该 `let` 在本文件同样遮蔽 window.history，故这里必须显式走 window.history，否则
  // history.replaceState 落到那个数组上、抛 not a function。
  window.history.replaceState(null, "", url);
}

// 唯一改写 conversationId 的入口：改值即同步 URL（含置 null → 抹掉 ?c=）。
function setConversation(id) {
  const changed = id !== conversationId;
  conversationId = id;
  syncConversationUrl();
  if (changed) {
    sessionProfile = null; // 换了会话：先按进程级来源显示，再据该会话 info 校正
    renderProfileBadge();
  }
  // 会话级状态仍未知（新换的会话，或冷会话刚被首轮懒恢复——id 不变但 start/done 帧到来时已是活会话）
  // 都要再拉一次：否则续聊的冷会话一直停在进程级预示，看不到它真实的 active/failed/none。
  if (id && !readerMode && (changed || sessionProfile === null)) refreshSessionProfile(id);
}

// 问答画像标记（P5.5.2 决策W5）：会话级状态已知时按它显示；否则（新会话首轮前 / 冷会话）按进程级来源预示。
// 可写姿态下显示「画像（可写）」，提醒这一轮的写入也带着画像（决策W4）。reader 下恒隐藏。
function renderProfileBadge() {
  const el = $("#profile-badge");
  if (!el) return;
  const write = currentMode === "workspace-write";
  let state = null;
  let path = null;
  let warning = null;
  if (sessionProfile && sessionProfile.state) {
    ({ state, path, warning } = sessionProfile);
  } else if (appProfile && appProfile.source) {
    state = appProfile.warning ? "failed" : "pending"; // 新会话将读的那份此刻就读不了：如实标「未加载」
    path = appProfile.path;
    warning = appProfile.warning;
  }
  el.classList.remove("is-write", "is-off", "is-failed");
  if (readerMode || !state || state === "none") {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  // 可点开关（同 /profile on|off）：带着/将带上 → 点了关；已关 → 点了开。未加载开不了（服务端 409），不可点。
  el.disabled = state === "failed";
  if (state === "failed") el.removeAttribute("aria-pressed");
  else el.setAttribute("aria-pressed", state === "off" ? "false" : "true");
  if (state === "off") {
    setProfileBadgeContent(el, "i-user-off", t("profile.badgeOff"));
    el.title = t("profile.tipOff");
    el.classList.add("is-off");
  } else if (state === "failed") {
    setProfileBadgeContent(el, "i-user-alert", t("profile.badgeFailed"));
    el.title = t("profile.tipFailed", warning || "");
    el.classList.add("is-failed");
  } else if (state === "pending") {
    setProfileBadgeContent(el, "i-user", write ? t("profile.badgeWrite") : t("profile.badge"));
    el.title = t("profile.tipNew", path || "");
    if (write) el.classList.add("is-write");
  } else {
    setProfileBadgeContent(el, "i-user", write ? t("profile.badgeWrite") : t("profile.badge"));
    el.title = write ? t("profile.tipWrite", path || "") : t("profile.tip", path || "");
    if (write) el.classList.add("is-write");
  }
}

// 画像标记内容：只放线性人像图标，不显示文字；状态名进 aria-label，悬停 title 给全文说明（含「点击开关」）。
function setProfileBadgeContent(el, icon, label) {
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "ico");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(NS, "use");
  use.setAttribute("href", "#" + icon);
  svg.appendChild(use);
  el.replaceChildren(svg);
  el.setAttribute("aria-label", label);
}

function setSessionProfile(profile) {
  sessionProfile = profile || null;
  renderProfileBadge();
}

// 拉会话级 info 校正画像标记；冷会话（live:false）的 info 不含 profile，保持进程级预示。失败静默。
function refreshSessionProfile(id) {
  const tok = ++profileInfoToken;
  getJSON(`/api/chat/${encodeURIComponent(id)}/info`)
    .then((info) => {
      if (tok !== profileInfoToken || id !== conversationId || !info) return;
      if (info.profile) setSessionProfile(info.profile);
    })
    .catch(() => {});
}

// 姿态开关（P4.5 徽标改两段式）：随 /mode 或点击翻转更新；当前段 aria-pressed=true，可写段高亮橙色；
// 顺带同步输入框占位文案（只读 / 可写）。
function setModeBadge(mode) {
  currentMode = mode || "read-only";
  const el = $("#mode-badge");
  if (!el) return;
  el.querySelectorAll(".mode-seg").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.mode === currentMode)));
  el.title = currentMode === "workspace-write" ? t("mode.writeTip") : t("mode.readonlyTip");
  // 输入框占位文案随姿态走：原先恒写「只读」，切到可写后仍显示只读，与开关矛盾。
  const input = $("#chat-input");
  if (input) input.placeholder = currentMode === "workspace-write" ? t("composer.placeholderWrite") : t("composer.placeholder");
  renderProfileBadge(); // 画像标记随姿态显示「（可写）」
}

// 只读多会话部署（P4.9）：隐藏写 / 历史枚举 / 维护诊断 chrome——纯 UX（安全边界是端点 404、不是隐藏）。
// 保留：新会话 / 发送 / Wiki 导航 / 语言。用 inline display:none（稳胜 .btn 的 display 规则，
// [hidden] 属性会被 .btn 的 display 覆盖、未必生效）。决策P4.9-9/10/11/17。
function applyReaderMode() {
  const hideIds = [
    "history-btn",                                          // 枚举他人会话 → 破隔离（决策P4.9-3）
    "feed-btn", "ingest-btn", "backfill-btn", "staging-btn",  // 写端点（reader 下 404）；补全/审计入口在体检里，reader 下不渲染
    "attach-btn",                                           // 上传是写（404）
    // graph-btn 自 P4.27 起保留：图谱面板走只读 /api/graph（reader 下注册）；面板内「静态列表」链接
    // 指向写者专属的 /graph，reader 下由 graph_view.js 不渲染（决策P4.27-2，原决策P4.9-11 的死链顾虑随之消解）。
    "doctor-btn",                                           // 体检：维护诊断对只读读者无用（沿用决策P4.9-10；/api/doctor 只读、保留，P4.34）
    "mcp-btn",                                              // MCP 诊断：连接检查有外部副作用（404，决策P4.19-6）
    "tasks-btn",                                            // 后台任务中心：任务记录属写宿主（404，P4.33）
    "mode-badge",                                           // 姿态恒只读、/mode 整条禁用 → 冻结隐藏（决策P4.9-4 修订）
  ];
  for (const id of hideIds) {
    const el = document.getElementById(id);
    if (el) el.style.display = "none";
  }
  // 收掉顶栏分隔符，避免隐藏后留连续竖线。
  for (const el of document.querySelectorAll(".topbar .act-sep")) el.style.display = "none";
}

function startNewConversation() {
  // 仅清本地视图、开启新会话——**绝不** DELETE 旧会话：P4.2 起 DELETE 会级联删盘，删的是
  // 持久历史，普通"切换/新建"不该销毁记录。旧会话持久化开时已落盘、可从"历史会话"再开；
  // 持久化关时它仍是 live、列在历史里（进程退出即清）。要永久删除走历史列表的"删除"。
  chatLoadToken++; // 作废任何在飞的历史气泡回放（用户已开新会话）
  setConversation(null);
  $("#chat-log").innerHTML = "";
  clearPendingInteractions(); // P4.15：清掉旧会话残留的确认/提问气泡 + 其倒计时 setInterval（防泄漏）
  clearAttachments(); // 弃掉未发送的附件徽章（新会话不继承上一会话的待发附件）
  setModeBadge(defaultMode); // 新会话开局 = 进程默认姿态（决策P4.5-8）
  refreshAppProfile(); // 画像文件可能在启动后建好、改坏或修好：新会话按此刻的文件预示
}

// 重拉进程级画像来源（P5.5.2）：只在仍无会话时更新标记，迟到的回包不覆盖已开始的会话。失败静默。
function refreshAppProfile() {
  if (readerMode) return;
  getJSON("/api/info")
    .then((info) => {
      if (!info) return;
      appProfile = info.profile || null;
      if (conversationId === null) renderProfileBadge();
    })
    .catch(() => {});
}
$("#chat-new").addEventListener("click", startNewConversation);

// ── 历史会话（P4.2）：列出内存 ∪ 盘上会话，点开续聊、删除级联删盘 ────────────────
$("#history-btn").addEventListener("click", openHistory);

async function openHistory() {
  showOverlay("overlay.history", `<p class="muted">${escapeHtml(t("history.loading"))}</p>`);
  let conversations;
  try {
    ({ conversations } = await getJSON("/api/conversations"));
  } catch (e) {
    $("#overlay-body").innerHTML = `<p class="report-bad">${escapeHtml(t("history.loadFail", e.message))}</p>`;
    return;
  }
  renderHistory(conversations);
  overlayRepaint = () => renderHistory(conversations); // 语言切换纯重渲染（吃缓存 conversations）
}

// 纯渲染历史会话列表（标题是内容、按字面显示；空态/徽标/按钮是 chrome）。
function renderHistory(conversations) {
  const box = $("#overlay-body");
  box.innerHTML = "";
  if (!conversations.length) {
    box.innerHTML = `<p class="muted">${escapeHtml(t("history.empty"))}</p>`;
    return;
  }
  for (const c of conversations) {
    const row = document.createElement("div");
    row.className = "conv-row";
    const meta = document.createElement("div");
    meta.className = "conv-meta";
    const title = document.createElement("button"); // 标题即打开入口：点标题续聊，省去独立「打开」按钮
    title.className = "conv-title";
    title.textContent = c.title || t("history.untitled"); // textContent：标题按字面显示，无注入
    title.addEventListener("click", () => openConversation(c));
    const tag = document.createElement("span");
    tag.className = "conv-tag";
    // live 条目报真实轮次，冷条目报消息总数（list_sessions 给 message_count，非轮次）。
    const count = c.live ? t("history.turns", c.turns ?? 0) : t("history.messages", c.messages ?? 0);
    tag.textContent = c.live ? t("history.live", count) : t("history.cold", count);
    meta.append(title, tag);
    const del = document.createElement("button");
    del.className = "conv-del";
    del.textContent = "🗑"; // 图标化：删除该会话（图标不译，title 提示走 i18n）
    del.title = t("history.delete");
    del.setAttribute("aria-label", t("history.delete"));
    del.addEventListener("click", () => deleteConversation(c.id, row));
    row.append(meta, del);
    box.appendChild(row);
  }
}

async function openConversation(c) {
  $("#overlay").classList.add("hidden");
  // 点开自己正在的会话：不清屏、不误删、不重拉——否则会把当前可见的对话记录抹掉。
  if (c.id === conversationId) {
    $("#chat-input").focus();
    return;
  }
  await restoreConversation(c);
}

// 切到某会话并回放其历史气泡：仅切本地 id（下一条提问即触发后端透明 rebuild 懒恢复）。**绝不**
// DELETE 任何会话——它仍要留在历史里，普通切换不该销毁其持久记录（要永久删除走历史列表的"删除"）。
// 抽出供「历史会话」点开与启动时 ?c= 懒恢复共用。
async function restoreConversation(c) {
  const tok = ++chatLoadToken;
  setConversation(c.id);
  const log = $("#chat-log");
  log.innerHTML = "";
  clearPendingInteractions(); // P4.15：清掉上一会话残留的确认/提问气泡 + 倒计时（再据本会话 info.pending 重渲）
  $("#chat-input").focus();
  // 切会话即刷新姿态徽标（评审 P2）：否则徽标停留在上一个会话的姿态——一个 workspace-write 的 live
  // 会话切过去仍显 read-only（或反之），正是徽标该指示写能力时误导。先乐观置进程默认（冷会话恢复即
  // 此姿态），再据 /info 校正：live 会话报真实 _mode、冷会话报 default_mode（均含 mode 字段）。
  // 失败/已切走不阻断回放，徽标退回默认。
  setModeBadge(defaultMode);
  getJSON(`/api/chat/${encodeURIComponent(c.id)}/info`)
    .then((info) => {
      if (tok !== chatLoadToken || !info) return;
      if (info.mode) setModeBadge(info.mode);
      if (info.confirm_mode === "auto") showAutoModeNote(); // P4.15：本会话已自动放行（可恢复）
      rerenderPendingInteractions(info.pending); // P4.15：断线重连重渲染未决确认/提问气泡
    })
    .catch(() => {});
  // 回放历史气泡（user/assistant）：拉该会话的消息，逐条上屏。失败仅降级为一条提示、不阻断续聊。
  try {
    const { messages } = await getJSON(`/api/conversations/${encodeURIComponent(c.id)}/messages`);
    if (tok !== chatLoadToken) return; // 已切走（开了别的会话/新会话），丢弃迟到回放
    if (!messages.length) {
      addMsg("note", t("conv.loadedEmpty", c.title || t("history.untitled")));
      return;
    }
    for (const m of messages) {
      if (m.role === "user") {
        addMsg("user", m.content);
      } else {
        const el = addMsg("bot", "");
        if (m.html !== undefined) {  // 富排版（[[页]]→站内链）；缺则回退纯文本
          el.classList.add("rendered");
          el.innerHTML = m.html;
          enhanceContent(el); // 历史重渲：富渲染答案 ```mermaid→图 / ```X→高亮 / $…$→公式（决策P4.14-9，泛化 P4.13-8）
        } else {
          el.textContent = m.content;
        }
        appendCopyButton(el, m.content); // 历史气泡也挂「复制原始 Markdown」：复制答案源
      }
    }
  } catch (e) {
    if (tok !== chatLoadToken) return;
    addMsg("note", t("conv.loadedErr", c.title || t("history.untitled"), e.message));
  }
}

async function deleteConversation(id, row) {
  try {
    const res = await fetch(`/api/conversations/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!res.ok && res.status !== 404) throw new Error(`HTTP ${res.status}`);
    if (id === conversationId) setConversation(null); // 删的是当前会话则清掉本地引用（连带抹 ?c=）
    row.remove();
    if (!$("#overlay-body").querySelector(".conv-row")) {
      $("#overlay-body").innerHTML = `<p class="muted">${escapeHtml(t("history.empty"))}</p>`;
    }
  } catch (e) {
    // 经 textContent 赋值，浏览器自会转义；勿再 escapeHtml（否则显示字面 &lt; 实体）。
    row.querySelector(".conv-del").textContent = t("history.deleteFail", e.message);
  }
}

function submitChat(override) {
  // 一轮在飞时不重复发送：回车与「发送」共用此守卫，避免在同一会话上叠起并发轮次（服务端
  // conv.lock 会把第二轮挂住、前端则堆出空 bot 气泡）。停止只由按钮点击触发（见下），回车
  // 流式中一律按空操作处理——不让回车误把当前轮停掉。输入保留不清。
  // override（如「让 Agent 修复」发的 REPAIR_PROMPT）直接作消息发，不读输入框、不走斜杠解析。
  if (typeof override === "string" && override) {
    if (chatStreaming) return;
    sendChat(override);
    return;
  }
  const input = $("#chat-input");
  const msg = input.value.trim();
  const atts = pendingAttachments.slice(); // 快照本轮附件（仅已上传成功者在册）
  if (!msg && !atts.length) return; // 空消息且无附件 → 不发
  // 斜杠命令前置解析（决策P4.4-1）：以 `/` 开头**一律**本地处理、**绝不进 /api/chat**——不打 LLM、
  // 不占对话轮次、不入历史。**即便有待发附件**也走本地（绝不把斜杠命令当消息连同附件发给 LLM）；
  // 附件保留 pending、留给下一条真消息。**斜杠命令在流式中也可达**（评审 #10）：goal 续跑期
  // `chatStreaming=true`，须让 /goal pause·show·budget 等瞬时命令仍能输入（它们不发新 chat 轮；
  // /goal set·resume 则由服务端 is_busy 409 / sendGoalRun 的 chatStreaming 守卫兜住）。**但会撕毁在飞流的
  // 生命周期命令**（/new·/clear·/mode <值>）在 handleSlash 里按 chatStreaming 单独拦下（评审 #1）——故此处
  // 放行斜杠到 handleSlash 是安全的：危险副作用在命令层兜住，而非这里粗暴全拦（那会误杀 /goal pause）。
  if (msg.startsWith("/")) { input.value = ""; autoGrowInput(); handleSlash(msg); return; }
  if (chatStreaming) return; // 非斜杠新消息：一轮/一目标在飞时不重复发送
  input.value = "";
  autoGrowInput();
  // 附件已快照，清 composer 徽章行；不回收缩略图 blob URL（气泡回显沿用）。
  clearAttachments({ revoke: false });
  sendChat(msg, atts);
}

// ── 斜杠命令（P4.4）：镜像 agentao 交互 CLI 的 8 条只读命令，全部本地解析、不进 /api/chat ──
//
// 展示类（/help）纯客户端；生命周期类（/new /clear）复用既有逻辑；自省类（/status /context
// /skills /tools /mode）调只读端点（有会话 GET /api/chat/{id}/info，否则 app 级 GET /api/info），
// 按命令取字段渲染成 note 气泡。/compact 与未知命令一律本地「未知命令」提示（决策P4.4-5）。
// 需活动 agent 的命令（/tools·/skills·/context·/goal 设目标·/mode <值>）于无活动会话时经
// `ensureActiveConversation` 先开一个 warm 空会话并采纳为当前会话（决策P4.4-7 的 UX 反转），
// 不再生硬提示「先提一个问题」；/status·/mode（无参）仍 app 级如实作答、不强开。**reader 下不自动
// 开会话**（端点亦 reader 不注册，决策P4.9-2）：各命令回退到原 no-session 提示。`/goal` 的 show/pause/
// resume/clear/edit/budget 是对既有目标的操作，无会话即无目标 → 直接提示、不空建 agent。

// /help 列这 9 条（含 P4.16 的 /goal；**无** /compact，决策P4.4-5）。函数式：每次按当前语言取词（P4.7）。
// reader 下不列 /mode（只读部署姿态恒 read-only、端点不注册，决策P4.9-4 修订）。
function slashHelpLines() {
  return [
    t("slash.help.help"),
    t("slash.help.new"),
    t("slash.help.clear"),
    t("slash.help.status"),
    t("slash.help.context"),
    t("slash.help.skills"),
    t("slash.help.tools"),
    ...(readerMode ? [] : [t("slash.help.mode"), t("slash.help.model")]),
    t("slash.help.goal"),
    ...(readerMode ? [] : [t("slash.help.profile")]),
  ];
}

// 命令输出气泡：buildFn 用 textContent 填充各行/项（杜绝注入），落对话流、不开浮层（决策P4.4-2）。
function addNote(buildFn) {
  const div = document.createElement("div");
  div.className = "msg note";
  buildFn(div);
  const log = $("#chat-log");
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}

// 多行纯文本 note：每行一个 <div>（textContent，安全）。
function noteLines(lines) {
  return addNote((div) => {
    for (const ln of lines) {
      const p = document.createElement("div");
      p.textContent = ln;
      div.appendChild(p);
    }
  });
}

async function handleSlash(raw) {
  const body = raw.trim();
  const cmd = (body.slice(1).split(/\s+/)[0] || "").toLowerCase();
  addMsg("cmd", body); // 回显键入的命令（cmd 样式），与其只读输出 note 区分
  // 流式中（普通轮或 goal 续跑在飞，chatStreaming=true）拦下会**撕毁在飞流**的生命周期命令（评审 #1）：
  // /new·/clear 会清屏 + 置 conversationId=null（/clear 还 DELETE 这一在飞会话）、/mode <值> 会在 turn 中途
  // 翻姿态——任一都会把正在流式的这轮/这个 goal 撕成「半清屏半流式」的错乱态（旧 SSE 续往已脱离的气泡追
  // token、chatStreaming 滞留在 null 会话上）。一律先要求按停止结束当前轮再执行。只读自省（/help·/status·
  // /context·/skills·/tools·/mode 无参）与 goal 控制（/goal …；其中 set·resume 另由 sendGoalRun 的
  // chatStreaming 守卫 + 服务端 is_busy 兜住）**不**撕毁在飞流、仍放行（决策P4.4-1 斜杠流式中可达的本意）。
  if (chatStreaming) {
    const modeArg = body.slice(1).split(/\s+/)[1] || "";
    if (cmd === "new" || cmd === "clear" || ((cmd === "mode" || cmd === "model" || cmd === "profile") && modeArg && !readerMode)) { // reader 下 /mode 直接回「不可用」
      return noteLines([t("slash.busyLifecycle", cmd)]);
    }
  }
  switch (cmd) {
    case "help":
      return noteLines(slashHelpLines());
    case "new":
      startNewConversation();
      return noteLines([t("slash.newDone")]);
    case "clear":
      return slashClear();
    case "mode": {
      // reader：整条命令禁用（查询与切换都不提供；当前姿态见 /status——徽标在 reader 下已隐藏，决策P4.9-4 修订）。
      if (readerMode) return noteLines([t("slash.modeReaderDisabled")]);
      // 带参 → 切换姿态（POST /api/chat/{id}/mode）；不带参 → 报当前姿态（只读自省）。
      const arg = (body.slice(1).split(/\s+/)[1] || "").toLowerCase();
      if (arg) return slashSetMode(arg);
      return slashInfo(cmd);
    }
    case "model": {
      // P4.29：reader 整条禁用（端点不注册）。带参 → 切换（仅可写会话）；不带参 → 报当前 provider/model。
      if (readerMode) return noteLines([t("slash.modelReaderDisabled")]);
      // 取命令后的**全部**剩余文本（不只第一个词）：`/model alpha / m-1` 若只取首词会静默变成「仅 provider」。
      // 中间的空白交给服务端按 `/` 切分后各自去空白。
      const arg = body.slice(1).replace(/^\S+\s*/, "");
      if (arg) return slashSetModel(arg);
      return slashInfo(cmd);
    }
    case "status":
    case "context":
    case "skills":
    case "tools":
      return slashInfo(cmd);
    case "goal":  // P4.16 长任务目标续跑
      return slashGoal(body);
    case "profile": {  // P5.5.2 问答画像：无参查看；on/off 开关本会话
      if (readerMode) return noteLines([t("slash.profileReaderDisabled")]);
      const arg = (body.slice(1).split(/\s+/)[1] || "").toLowerCase();
      if (!arg) return slashProfileShow();
      if (arg !== "on" && arg !== "off") return noteLines([t("slash.profileInvalidArg", arg)]);
      return slashProfileToggle(arg === "on");
    }
    default:  // 含 /compact（决策P4.4-5）与一切未知命令
      return noteLines([t("slash.unknown", body)]);
  }
}

// /profile：有会话报该会话的画像状态，否则报进程级来源（新会话将带的那份）。不返回画像正文（决策W5）。
async function slashProfileShow() {
  let info;
  try {
    info = await getJSON(conversationId ? `/api/chat/${encodeURIComponent(conversationId)}/info` : "/api/info");
  } catch (e) {
    return noteLines([t("slash.infoFail", "profile", e.message)]);
  }
  const p = info && info.profile;
  const lines = [];
  if (p && p.state) {
    setSessionProfile(p);
    if (p.state === "active") lines.push(t("slash.profileActive", p.path));
    else if (p.state === "off") lines.push(t("slash.profileOff", p.path));
    else if (p.state === "failed") lines.push(t("slash.profileFailed", p.warning || ""));
    else lines.push(t("slash.profileNone"));
  } else if (p && p.source) {
    lines.push(t("slash.profileNew", p.path)); // 无会话 / 冷会话：进程级来源
  } else if (appProfile && appProfile.source) {
    lines.push(t("slash.profileNew", appProfile.path));
  } else {
    lines.push(t("slash.profileNone"));
  }
  lines.push(t("slash.profileHint"));
  return noteLines(lines);
}

// /profile on|off：POST /api/chat/{id}/profile（决策W6）。无会话先开一个空活会话（同 /mode）。
async function slashProfileToggle(enabled) {
  if (!conversationId) {
    if (!(await ensureActiveConversation())) return;
    if (chatStreaming) return noteLines([t("mode.busy")]);
  }
  let res;
  try {
    res = await fetch(`/api/chat/${encodeURIComponent(conversationId)}/profile`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
  } catch (e) {
    return noteLines([t("slash.profileFail", e.message)]);
  }
  if (res.status === 423) return noteLines([t("slash.profileBusy")]);
  if (res.status === 409) {
    let detail = "";
    try { ({ detail } = await res.json()); } catch { /* 响应体缺失：只给通用提示 */ }
    return noteLines([detail && !/会话未激活|not active/i.test(detail)
      ? t("slash.profileUnavailable", detail)
      : t("slash.profileInactive")]);
  }
  if (!res.ok) return noteLines([t("slash.profileFail", `HTTP ${res.status}`)]);
  let p;
  try {
    p = await res.json();
  } catch (e) {
    return noteLines([t("slash.profileFail", e.message)]);
  }
  setSessionProfile(p);
  return noteLines([p.state === "off" ? t("slash.profileOff", p.path) : t("slash.profileActive", p.path)]);
}

// /clear：有活动会话 → DELETE 级联删盘（== 删当前 + 新建）；无活动会话退化为 /new（决策P4.4-4）。
// **不**触 memory_manager（Web 无记忆 UI、越权，与 CLI /clear 清记忆刻意不对齐）。
async function slashClear() {
  if (!conversationId) {
    startNewConversation();
    return noteLines([t("slash.clearNoSession")]);
  }
  const id = conversationId;
  try {
    const res = await fetch(`/api/conversations/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!res.ok && res.status !== 404) throw new Error(`HTTP ${res.status}`);
  } catch (e) {
    return noteLines([t("slash.clearFail", e.message)]);
  }
  startNewConversation(); // 先清屏 + 置 conversationId=null，再把确认 note 落进新会话视图
  noteLines([t("slash.clearDone")]);
}

// /mode <值>：运行时翻姿态（P4.5 决策P4.5-5）。仅 read-only / workspace-write 合法；无活动会话
// 或冷会话先提示续聊（端点 404/409）。成功后更新徽标 + note 回报新姿态。
async function slashSetMode(arg) {
  if (arg !== "read-only" && arg !== "workspace-write") {
    return noteLines([t("slash.modeInvalidArg", arg)]);
  }
  return switchMode(arg);
}

// 切姿态的唯一实现：/mode <值> 与顶栏开关共用（开关点击见下方监听）。在飞标志与按钮禁用都在这里，
// 两条入口一起受防连点保护：切换未回时再来一次（点击或 /mode）落提示、不发第二个 POST。
let modeSwitching = false;
async function switchMode(arg) {
  if (modeSwitching) return noteLines([t("mode.switching")]);
  const segs = $("#mode-badge").querySelectorAll(".mode-seg");
  modeSwitching = true;
  segs.forEach((b) => { b.disabled = true; });
  try {
    return await switchModeInner(arg);
  } finally {
    modeSwitching = false;
    segs.forEach((b) => { b.disabled = false; });
  }
}

async function switchModeInner(arg) {
  if (!conversationId) {
    if (!(await ensureActiveConversation())) return; // 无会话先开一个空活会话再切姿态（决策P4.4-7 反转）
    // 开会话期间用户可能已发出一轮：此时再切会在 turn 中途翻姿态（生命周期守卫，评审 #1），先拒。
    if (chatStreaming) return noteLines([t("mode.busy")]);
  }
  let res;
  try {
    res = await fetch(`/api/chat/${encodeURIComponent(conversationId)}/mode`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: arg }),
    });
  } catch (e) {
    return noteLines([t("slash.modeFail", e.message)]);
  }
  if (res.status === 409) return noteLines([t("slash.modeInactive")]);
  if (res.status === 422) return noteLines([t("slash.modeIllegal")]);
  if (!res.ok) return noteLines([t("slash.modeFailHttp", res.status)]);
  let mode;
  try {
    ({ mode } = await res.json()); // 200 但响应体损坏（代理截断）：落提示，不抛未捕获 reject（开关点击路径无人兜）
  } catch (e) {
    return noteLines([t("slash.modeFail", e.message)]);
  }
  setModeBadge(mode);
  return noteLines([
    mode === "workspace-write" ? t("slash.modeToWrite") : t("slash.modeToRead"),
  ]);
}

// 顶栏姿态开关：点非当前段即切换，走 switchMode（与 /mode 同一路径、同一提示与防连点）。流式中拒绝
// （同 /mode 的生命周期守卫，评审 #1；提示说「切换姿态」而非 /mode，用户没敲命令）。reader 下开关整体隐藏（决策P4.9-4 修订）。
$("#mode-badge").addEventListener("click", (e) => {
  const seg = e.target.closest(".mode-seg");
  if (!seg || readerMode || modeSwitching || seg.dataset.mode === currentMode) return;
  if (chatStreaming) return noteLines([t("mode.busy")]);
  switchMode(seg.dataset.mode);
});

// 顶栏人像：点击开关本会话画像，走 slashProfileToggle（与 /profile on|off 同一路径、同一提示）。流式中拒绝
// （同姿态开关）；防连点。新会话首轮前点它会先开一个空活会话再关（同 /profile off）。
let profileSwitching = false;
$("#profile-badge").addEventListener("click", async () => {
  if (readerMode || profileSwitching || $("#profile-badge").disabled) return;
  if (chatStreaming) return noteLines([t("profile.busy")]);
  const off = sessionProfile?.state === "off"; // 严格布尔：无会话时 sessionProfile 为 null，不能把 null 发给服务端
  profileSwitching = true;
  try {
    await slashProfileToggle(off);
  } finally {
    profileSwitching = false;
  }
});

// /model <provider>[/<model>]：运行时切换模型（P4.29）；只给 provider 时服务端取该 provider 的 {P}_MODEL。只在 workspace-write 会话可切——前端先挡一道给出明确
// 提示，服务端仍按会话真实姿态判（409）。只把**名字**发给服务端，凭据由服务端从环境解析。
async function slashSetModel(arg) {
  if (!conversationId) {
    if (!(await ensureActiveConversation())) return;
  }
  if (currentMode !== "workspace-write") return noteLines([t("slash.modelNeedWrite")]);
  let res;
  try {
    res = await fetch(`/api/chat/${encodeURIComponent(conversationId)}/model`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: arg }),
    });
  } catch (e) {
    return noteLines([t("slash.modelFail", e.message)]);
  }
  if (!res.ok) {
    let detail = "";
    try { detail = (await res.json()).detail || ""; } catch { /* 非 JSON 体 */ }
    if (typeof detail !== "string") detail = ""; // 422 校验错误是数组 → 退回 HTTP 码
    return noteLines([t("slash.modelFail", detail || `HTTP ${res.status}`)]);
  }
  const { provider, model } = await res.json();
  return noteLines([t("slash.modelSwitched", `${provider}/${model}`)]);
}

let ensureSessionInflight = null; // 合并并发建会话调用：杜绝两条斜杠命令各 POST 一次、双建孤儿会话（评审）

// 无活动会话时先开一个 warm 空会话并**采纳为当前会话**（决策P4.4-7 的 UX 反转）：使需活动 agent 的
// 命令（/tools·/skills·/context·/goal·/mode <值>）不再生硬提示「先提一个问题」，而是按需开一个空活会话。
// POST /api/conversations 纯建会话（零 LLM、零盘写），成功即置 conversationId（连带写 ?c=，刷新可经
// 内存命中续）+ 据回报姿态置徽标。返回 true=已有/已开成功；false=开失败或 reader（已落一条提示或调用方
// 自处理，调用方应中止）。**不**清屏/不重置视图：调用时用户正键入命令、chat-log 已回显该命令，保留即可。
// **reader 闸**：匿名多用户部署里不自动开会话（端点亦 reader 下不注册，决策P4.9-2）——直接返回 false，
// 由调用方回退到各自的「先提一个问题」原提示。**并发合一**：多条命令在首个 POST 未回前争相调用，复用同
// 一在飞 Promise，只建一个会话。
async function ensureActiveConversation() {
  if (conversationId) return true;
  if (readerMode) return false; // reader 不自动开会话（调用方回退原 no-session 提示）
  if (ensureSessionInflight) return ensureSessionInflight; // 复用在飞调用，避免双建
  ensureSessionInflight = (async () => {
    let res;
    try {
      res = await fetch("/api/conversations", { method: "POST" });
    } catch (e) {
      noteLines([t("slash.openFail", e.message)]);
      return false;
    }
    if (res.status === 503) {
      noteLines([t("slash.openFull")]);
      return false;
    }
    if (!res.ok) {
      noteLines([t("slash.openFailHttp", res.status)]);
      return false;
    }
    let data;
    try {
      data = await res.json(); // 200 但响应体损坏/截断（代理）：当作开失败、落提示，不抛未捕获 reject
    } catch (e) {
      noteLines([t("slash.openFail", e.message)]);
      return false;
    }
    setConversation(data.conversation_id); // 采纳为当前会话（连带写 ?c=）：随后第一条真问题进同一会话
    setModeBadge(data.mode || defaultMode);
    return true;
  })();
  try {
    return await ensureSessionInflight;
  } finally {
    ensureSessionInflight = null;
  }
}

// 自省类：有会话取会话级 info、否则取 app 级 info，按命令渲染。tools/skills/context 是 agent 级事实，
// 无会话时（**非 reader**）先开一个 warm 空会话（采纳为当前会话）再取会话级 info——不再落到 app 级的
// 「需活动会话」提示（决策P4.4-7 的 UX 反转）。**reader 下不自动开会话**：落到 app 级 info →
// renderSlashInfo 的 `slash.needSession` 提示（与原 reader 行为一致，决策P4.9）。status/mode（无参）能
// app 级如实作答、不强开会话。冷会话（live:false）的 context/skills/tools 仍为 null → 维持「续聊一轮以
// 恢复」（决策P4.4-7，冷会话不自动重恢复）。
async function slashInfo(cmd) {
  const needsAgent = cmd === "tools" || cmd === "skills" || cmd === "context" || cmd === "model";
  if (!conversationId && needsAgent && !readerMode) {
    if (!(await ensureActiveConversation())) return; // 开失败：helper 已落提示
  }
  const url = conversationId
    ? `/api/chat/${encodeURIComponent(conversationId)}/info`
    : "/api/info";
  let info;
  try {
    info = await getJSON(url);
  } catch (e) {
    return noteLines([t("slash.infoFail", cmd, e.message)]);
  }
  renderSlashInfo(cmd, info);
}

function renderSlashInfo(cmd, info) {
  const appLevel = info.live === undefined; // /api/info 无 live 字段（无会话/无 agent）
  const cold = info.live === false;         // 盘上-only 冷会话（部分信息）

  if (cmd === "mode") {
    if (!appLevel && info.mode) setModeBadge(info.mode); // 会话级 info 同步徽标
    const hint = info.mode === "workspace-write" ? t("slash.modeHintWrite") : t("slash.modeHintRead");
    return noteLines([t("slash.modeLine", info.mode || "read-only", hint)]);
  }
  if (cmd === "status") {
    const lines = [];
    if (appLevel) {
      lines.push(t("slash.kb", info.kb_name));
      lines.push(t("slash.model", info.model || t("slash.modelUnspecified")));
      lines.push(t("slash.mode", info.mode));
      // reader 下 /api/info 移除 conversations/max_conversations（决策P4.9-9）：字段缺失则跳过本行，
      // 不渲染 `undefined/undefined`。非 reader 下二字段仍在、照常显示（不回归）。
      if (info.conversations !== undefined) {
        lines.push(t("slash.sessions", info.conversations, info.max_conversations));
      }
      lines.push(t("slash.noSessionHint"));
    } else {
      if (info.mode) setModeBadge(info.mode);
      const m = info.model || t("slash.modelUnknown");
      lines.push(t("slash.model", info.provider ? `${info.provider}/${m}` : m));
      lines.push(t("slash.mode", info.mode));
      lines.push(t("slash.turnsMessages", info.turns ?? "—", info.messages ?? "—"));
      if (info.context) {
        const c = info.context;
        lines.push(t("slash.contextLine", c.estimated_tokens, c.max_tokens, c.usage_percent));
      } else if (cold) {
        lines.push(t("slash.coldHint"));
      }
    }
    return noteLines(lines);
  }
  // context / skills / tools 是 agent 级事实：无会话 → 提示开会话；冷会话 → 提示续聊恢复。
  if (appLevel) {
    return noteLines([t("slash.needSession", cmd)]);
  }
  if (cold) {
    return noteLines([t("slash.coldNeedResume", cmd)]);
  }
  if (cmd === "context") return renderSlashContext(info.context);
  if (cmd === "model") {
    const lines = [t("slash.modelCurrent", `${info.provider || "?"}/${info.model || t("slash.modelUnknown")}`)];
    if (info.providers && info.providers.length) lines.push(t("slash.modelProviders", info.providers.join(", ")));
    lines.push(info.mode === "workspace-write" ? t("slash.modelUsage") : t("slash.modelNeedWrite"));
    return noteLines(lines);
  }
  if (cmd === "skills") return renderSlashSkills(info.skills);
  if (cmd === "tools") return renderSlashTools(info.tools);
}

function renderSlashContext(c) {
  if (!c) return noteLines([t("slash.noContext")]);
  const bd = c.token_breakdown || {};
  return noteLines([
    t("slash.ctxEstimate", c.estimated_tokens, c.max_tokens, c.usage_percent),
    t("slash.ctxBreakdown", bd.system ?? 0, bd.messages ?? 0, bd.tail ?? 0, bd.tools ?? 0, bd.total ?? 0),
  ]);
}

function renderSlashSkills(skills) {
  if (!skills) return noteLines([t("slash.noSkills")]);
  return addNote((div) => {
    const head = document.createElement("div");
    head.textContent = t("slash.skillsHead", skills.active.length, skills.available.length);
    div.appendChild(head);
    for (const s of skills.available) {
      const row = document.createElement("div");
      row.className = "slash-skill" + (s.active ? " active" : "");
      // 名/描述是后端内容、按字面显示；● / ○ 是标记。
      row.textContent = `${s.active ? "● " : "○ "}${s.name}${s.description ? " — " + s.description : ""}`;
      div.appendChild(row);
    }
  });
}

function renderSlashTools(tools) {
  if (!tools) return noteLines([t("slash.noTools")]);
  return addNote((div) => {
    const head = document.createElement("div");
    head.textContent = t("slash.toolsHead", tools.length);
    div.appendChild(head);
    for (const tool of tools) {
      const row = document.createElement("div");
      // blocked ∈ {true,false,"unknown"}：true=只读禁（灰显）、unknown=无法判定（标注）、false=可用。
      row.className = "slash-tool" + (tool.blocked === true ? " blocked" : "");
      let tag = "";
      if (tool.blocked === true) tag = t("slash.toolBlocked");
      else if (tool.blocked === "unknown") tag = t("slash.toolUnknown");
      row.textContent = `${tool.name}${tag ? " " + tag : ""}${tool.description ? " — " + tool.description : ""}`;
      div.appendChild(row);
    }
  });
}

// 发送/停止双态切换：流式中把 #chat-send 文案切「停止」、加 .stopping 样式；data-mode 供点击
// 处理分流。复位时清禁用，让按钮重新可点。
function setChatSending(sending) {
  const btn = $("#chat-send");
  chatStreaming = sending;
  if (!sending) pendingStop = false; // 流结束：清掉未消费的待停标志（防跨轮残留）
  btn.dataset.mode = sending ? "stop" : "send";
  // 发送↑ / 停止■ 的图标切换由 .stopping 类驱动（见 app.css .ico-send/.ico-stop），不改 innerHTML——
  // 否则会抹掉按钮内的 <svg> 图标。
  btn.setAttribute("aria-label", sending ? t("chat.stop") : t("chat.send"));
  btn.title = sending ? t("tip.stop") : t("tip.send");
  btn.classList.toggle("stopping", sending);
  btn.disabled = false;
  $("#attach-btn").disabled = sending; // 流式中禁上传（避免在飞轮里改附件）
  if (sending) refreshStagingIfOpen(); // 可写 turn 起跑：暂存区开着则重渲染、置灰宿主写动作（§7.3）
}

// 停止：POST /api/chat/{id}/stop 置位服务端取消令牌。不在此复位按钮——等流尾的 stopped/done
// 帧由 sendChat 的 finally 统一复位（避免与在飞流抢状态）。停止请求飞行中先禁用防重复点。
async function stopChat() {
  const btn = $("#chat-send");
  btn.disabled = true; // 停止请求飞行中先禁用防重复点（图标保持 ■，禁用态即反馈）
  // 正在等后台任务释放写锁：停止要等取得锁后才兑现（P4.33 §5），如实告诉用户。
  if (waitingTaskEl) {
    const text = waitingTaskEl.querySelector(".chat-wait-text");
    if (text) text.textContent = t("chat.waitStopRequested");
  }
  // 首轮 id 由 start 帧回填，可能尚未到：标记待停，start 处理处一拿到 id 就补发本请求，
  // 而不是静默放弃（否则用户点了停止却毫无反应）。按钮已显示「停止中…」给出反馈。
  if (!conversationId) { pendingStop = true; return; }
  try {
    await fetch(`/api/chat/${encodeURIComponent(conversationId)}/stop`, { method: "POST" });
  } catch (_e) {
    // 停止请求本身失败不致命：当前轮仍会自然跑完，按钮由流尾复位。
  }
}

$("#chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  submitChat();
});

// 「停止」态下点按钮 = 中断当前轮（而非发新轮）：拦掉默认 submit、直接 stopChat。
$("#chat-send").addEventListener("click", (e) => {
  if ($("#chat-send").dataset.mode === "stop") {
    e.preventDefault();
    stopChat();
  }
});

// 回车直接发送；Option(Alt)-Enter / Shift-Enter 插入换行。直接调 submitChat()，不走
// form.requestSubmit()——后者 Safari 16 前不存在，调用即抛、裸回车看似"没反应"（这正是
// Mac 上发不出去的根因）。e.isComposing / keyCode 229（中文输入法回车确认候选词）一律放行
// 默认行为，绝不误发。
$("#chat-input").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;
  if (e.altKey || e.shiftKey) {
    // 换行：手动在光标处插入 \n（裸回车已被我们接管，不能靠默认行为换行）。
    e.preventDefault();
    const ta = e.target;
    const { selectionStart: s, selectionEnd: t, value } = ta;
    ta.value = value.slice(0, s) + "\n" + value.slice(t);
    ta.selectionStart = ta.selectionEnd = s + 1;
    autoGrowInput(); // 换行后随内容增高
    return;
  }
  e.preventDefault();
  submitChat();
});
function addMsg(cls, text) {
  const div = document.createElement("div");
  div.className = `msg ${cls}`;
  div.textContent = text;
  const log = $("#chat-log");
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}

// 复制纯文本到剪贴板：优先 Clipboard API（http://127.0.0.1 浏览器视作安全上下文、可用），
// 失败回退隐藏 <textarea> + execCommand('copy')（老接口/非安全上下文兜底）。返回是否成功。
async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* 落到下方 legacy 兜底 */ }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-1000px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus(); // 部分浏览器 execCommand('copy') 要求选区元素先获焦（fixed 离屏，不滚动文档）
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

// 给输出气泡右下角挂「复制原始 Markdown」图标钮（决策：复制**源**而非渲染后文本——markdown 是唯一事实来源）。
// raw = 该轮答案的 markdown 源（done 用 payload.answer、历史用 m.content）。幂等；空源不挂。复制成功短暂回显「已复制」。
function appendCopyButton(botEl, raw) {
  if (!botEl || !raw) return;
  if (botEl.querySelector(".bubble-copy")) return; // 幂等：done 后又触发不重复挂
  botEl.classList.add("has-copy"); // 预留右下角空间，绝对定位的钮不压正文（见 app.css）
  const btn = document.createElement("button");
  btn.className = "bubble-copy";
  btn.type = "button";
  btn.title = t("chat.copy");
  btn.setAttribute("aria-label", t("chat.copy"));
  btn.innerHTML = `<svg class="ico"><use href="#i-copy"/></svg>`;
  btn.addEventListener("click", async () => {
    const ok = await copyText(raw);
    const use = btn.querySelector("use");
    btn.classList.add(ok ? "copied" : "copy-fail");
    if (use) use.setAttribute("href", ok ? "#i-check" : "#i-copy"); // 成功短暂换勾
    btn.title = ok ? t("chat.copied") : t("chat.copyFail"); // 字面 key（i18n linter 决策P4.7-8）
    clearTimeout(btn._t);
    btn._t = setTimeout(() => {
      btn.classList.remove("copied", "copy-fail");
      if (use) use.setAttribute("href", "#i-copy");
      btn.title = t("chat.copy");
    }, 1400);
  });
  botEl.appendChild(btn);
}

// 心跳指示器：作为气泡的**兄弟**节点（非子节点）插在其后——否则 token 的
// `botEl.textContent +=` 会把它的文本一并吞进答案、done 的 innerHTML 重渲也会冲突。
// 一来 token / 收尾即清；下一段静默间隙再触发会重建。
function clearHeartbeat(botEl) {
  if (!botEl) return;
  // 连带收掉压缩走表（见 handleCompaction）：每条退出路径都经这里，计时器不会泄漏。
  if (botEl._compactTimer) {
    clearInterval(botEl._compactTimer);
    botEl._compactTimer = null;
  }
  botEl._compactT0 = null;
  if (botEl._hb) {
    botEl._hb.remove();
    botEl._hb = null;
  }
}

// 心跳行（静默间隙的存活提示），对话流与 goal 续跑流共用。压缩进行中（_compactT0 有值）改说
// 「正在压缩上下文」，计时从压缩起点算，而非从流起点算。
function showHeartbeat(botEl, elapsed) {
  if (!botEl._hb) {
    botEl._hb = document.createElement("div");
    botEl._hb.className = "chat-hb";
    botEl.after(botEl._hb);
  }
  botEl._hb.textContent = botEl._compactT0
    ? t("chat.compacting", Math.floor((Date.now() - botEl._compactT0) / 1000))
    : t("chat.working", elapsed);
}

// 上下文压缩（`compaction` 帧，agentao 0.5.12 起）：摘要调用可长达一分钟、期间没有 token，
// 服务端心跳又 15s 才一拍，故 started → 心跳行改说「正在压缩上下文」并本地逐秒走表；
// settled → 收起，在气泡上方留一行结果。cancelled 不留行：本轮正在停止，stopped 帧自会交代。
function handleCompaction(botEl, payload) {
  if (!botEl) return;
  if (payload.phase === "started") {
    clearHeartbeat(botEl);
    botEl._compactT0 = Date.now();
    showHeartbeat(botEl, 0);
    botEl._compactTimer = setInterval(() => showHeartbeat(botEl, 0), 1000);
  } else if (payload.phase === "settled") {
    clearHeartbeat(botEl);
    const secs = Math.round((payload.duration_ms || 0) / 1000);
    let text = "";
    const counted = Number.isInteger(payload.pre_msgs) && Number.isInteger(payload.post_msgs);
    if (payload.status === "success" && counted) {
      text = t("chat.compacted", payload.pre_msgs, payload.post_msgs, secs);
    } else if (payload.status === "success") {
      text = t("chat.compactedNoCount", secs);
    } else if (payload.status === "failed") {
      text = t("chat.compactFailed", secs);
    }
    if (text) {
      const div = document.createElement("div");
      div.className = "chat-compact";
      div.textContent = text;
      botEl.before(div);
    }
  }
  const log = $("#chat-log");
  log.scrollTop = log.scrollHeight;
}

// 思考过程（`thinking` 帧，P4.25）：模型推理随流追加进当轮气泡**之前**的一个折叠块。对话流与 goal
// 续跑流共用本函数。四条规则（docs/P4.25 §3.2）：
//   · 只用 textContent，绝不渲染——推理里的 [[页]] 是「考虑过」不是「引用了」，也不给它答案同等的渲染权；
//   · 不计时：模型端不流式给推理时，上游在调用返回后才整段补发、可能晚于正文，没有可靠的「想完了」时刻；
//   · 只留尾部 THINKING_MAX 字（离答案最近的最有用），摘要报总字数；
//   · 偏好关掉时不建块，但调用方照样撤心跳（帧会重置服务端心跳等待，不撤则旧秒数冻屏）。
const THINKING_MAX = 64 * 1024; // 同 P4.20 块源上限
const THINKING_PREF_KEY = "guanlan.thinking"; // "off" = 不显示；其余（含读不到）= 显示

function thinkingEnabled() {
  try { return localStorage.getItem(THINKING_PREF_KEY) !== "off"; } catch { return true; }
}

function handleThinking(botEl, payload) {
  const text = payload && typeof payload.text === "string" ? payload.text : "";
  if (!botEl || !text || !thinkingEnabled()) return;
  let st = botEl._think;
  if (!st) {
    const el = document.createElement("details");
    el.className = "chat-think";
    const summary = document.createElement("summary");
    const elided = document.createElement("div");
    elided.className = "chat-think-elided";
    elided.hidden = true;
    const body = document.createElement("div");
    body.className = "chat-think-body";
    el.append(summary, elided, body);
    botEl.before(el);
    st = botEl._think = { el, summary, elided, body, text: "", dropped: 0 };
  }
  st.text += text;
  // 流式推理一字一帧：未超限时只追加文本节点（每帧整块重写是 O(n²)）；超限才裁尾、整块重写，
  // 裁剪点避开 UTF-16 代理对的后半，免得头部出乱码。
  if (st.text.length > THINKING_MAX) {
    let cut = st.text.length - THINKING_MAX;
    const c = st.text.charCodeAt(cut);
    if (c >= 0xdc00 && c <= 0xdfff) cut += 1;
    st.dropped += cut;
    st.text = st.text.slice(cut);
    st.elided.hidden = false;
    st.elided.textContent = t("thinking.elided", st.dropped);
    st.body.textContent = st.text;
  } else {
    st.body.append(text);
  }
  st.summary.textContent = t("thinking.title", st.dropped + st.text.length);
  if (st.el.open) st.body.scrollTop = st.body.scrollHeight;
  const log = $("#chat-log");
  log.scrollTop = log.scrollHeight;
}

// 顶栏开关：翻转偏好，并经 body 类即时隐藏/显出已有的块（关掉后不再建新块，见 handleThinking）。
function applyThinkingPref() {
  const on = thinkingEnabled();
  document.body.classList.toggle("hide-thinking", !on);
  const btn = document.getElementById("thinking-btn");
  if (btn) {
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

{
  const btn = document.getElementById("thinking-btn");
  if (btn) {
    btn.addEventListener("click", () => {
      const next = thinkingEnabled() ? "off" : "on";
      try { localStorage.setItem(THINKING_PREF_KEY, next); } catch { /* 隐私模式禁写：本页内不生效，忽略 */ }
      applyThinkingPref();
    });
  }
  applyThinkingPref();
}

// 子 Agent 进展（`subagent` 帧，P4.26）：每次子 Agent 运行在当轮气泡**之前**占一行，对话流与 goal 续跑流共用。
// 规则（docs/P4.26 §3.2）：
//   · 按帧里的 `id`（上游 child_task_id）配对，`botEl._subagents` 记「id → 运行中的那一行」；未登记的 id 一律忽略；
//   · 「第 n/max 轮 · 工具」是最近观测到的，不声称工具仍在跑；不计时，终态用上游给的耗时；
//   · 每气泡至多 SUBAGENT_MAX_ROWS 行，超限只计数；只用 textContent。
const SUBAGENT_MAX_ROWS = 20;

function handleSubagent(botEl, p) {
  if (!botEl || !p || typeof p.id !== "string") return;
  const map = botEl._subagents || (botEl._subagents = new Map());
  const seen = botEl._subagentSeen || (botEl._subagentSeen = new Set()); // 含超限只计数的 id，重复 start 不重计
  if (p.phase === "start") {
    if (seen.has(p.id)) return;
    seen.add(p.id);
    botEl._subagentRows = (botEl._subagentRows || 0) + 1;
    if (botEl._subagentRows > SUBAGENT_MAX_ROWS) {
      if (!botEl._subagentElided) {
        botEl._subagentElided = document.createElement("div");
        botEl._subagentElided.className = "chat-subagent";
        botEl.before(botEl._subagentElided);
      }
      botEl._subagentElided.textContent = t("subagent.elided", botEl._subagentRows - SUBAGENT_MAX_ROWS);
      return;
    }
    const row = document.createElement("div");
    row.className = "chat-subagent";
    const name = document.createElement("span");
    name.className = "chat-subagent-name";
    name.textContent = "⚙ " + (p.agent || "?");
    const info = document.createElement("span");
    info.textContent = " · " + t("subagent.running");
    row.append(name, info);
    botEl.before(row);
    map.set(p.id, info);
  } else if (p.phase === "tool") {
    const info = map.get(p.id);
    if (!info) return;
    info.textContent = " · " + t("subagent.running") + " · " + t("subagent.turn", p.turn, p.max_turns) + " · " + (p.tool || "");
  } else if (p.phase === "end") {
    const info = map.get(p.id);
    if (!info) return;
    map.delete(p.id);
    // t() 首参须为字面量（决策P4.7-8，test_web_i18n 扫描），故逐个写出；未知终态显示原值、不当成功。
    const parts = [
      p.state === "completed" ? t("subagent.done")
        : p.state === "failed" ? t("subagent.failed")
        : p.state === "cancelled" ? t("subagent.cancelled")
        : String(p.state || "?"),
    ];
    if (Number.isInteger(p.turns)) parts.push(t("subagent.turns", p.turns));
    if (Number.isInteger(p.tool_calls)) parts.push(t("subagent.tools", p.tool_calls));
    if (Number.isInteger(p.duration_ms)) parts.push(Math.round(p.duration_ms / 1000) + "s");
    info.textContent = " · " + parts.join(" · ");
  }
  const log = $("#chat-log");
  log.scrollTop = log.scrollHeight;
}

// 收尾（done / turn_done / stopped / error / 断流）：仍登记着的行标「未收到结束」，随即清空映射——
// 清空使收尾幂等，正常 done 之后 finally 再跑一遍不会改动任何行。
function finishSubagents(botEl) {
  const map = botEl && botEl._subagents;
  if (!map) return;
  for (const info of map.values()) info.textContent = " · " + t("subagent.noEnd");
  map.clear();
}

// 对话气泡里的 [[wikilink]] / raw 源链（来自渲染后的答案）点了切到右栏：wiki 单页 / 只读 raw 源。
// 左栏=对话、右栏=查看器（与既有 wikilink 行为一致，气泡滚动位置不丢；断链 span 无 data-* 不可点）。
$("#chat-log").addEventListener("click", (e) => {
  const a = e.target.closest("a.wikilink[data-page]");
  if (a) { e.preventDefault(); navigate({ kind: "page", path: a.dataset.page }); return; }
  const r = e.target.closest("a.rawlink[data-raw]");
  if (r) { e.preventDefault(); navigate({ kind: "raw", name: r.dataset.raw }); }
});

async function sendChat(message, attachments) {
  if (message) addMsg("user", message);
  if (attachments && attachments.length) addUserAttachments(attachments); // 用户气泡下回显附件徽章
  const botEl = addMsg("bot", "");
  botEl.dataset.question = message || ""; // 记住该轮用户问题，供气泡「沉淀」按钮预填（P4.8）
  setChatSending(true); // 按钮切「停止」、置 chatStreaming，整轮可中断
  try {
    const body = { message, conversation_id: conversationId };
    if (attachments && attachments.length) body.attachments = attachments.map((a) => a.rel);
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        handleSSE(frame, botEl);
      }
    }
  } catch (e) {
    clearHeartbeat(botEl);
    botEl.classList.replace("bot", "err");
    botEl.textContent = t("chat.fail", e.message);
  } finally {
    clearHeartbeat(botEl); // 兜底：任何退出路径都不留下「处理中」残影
    clearWaitingForTask(); // 同上：流结束不留等待提示（P4.33）
    clearBgAgents(); // 同上（P4.37）
    finishSubagents(botEl); // 断流也收：仍在跑的行标「未收到结束」
    setChatSending(false); // 复位：按钮切回「发送」、清 chatStreaming/禁用
  }
}

// P4.33（决策 D6）：可写 turn 取写锁前若锁被占，服务端推 `waiting_for_task {waiting:true, task}`，取得锁后推
// `{waiting:false}`。气泡下挂一行提示 + 「打开任务中心」；等待期间点停止只记待停、要等取得锁后才生效，
// 故 stopChat 把提示改成「已请求停止，等待后台任务结束」，不承诺即时停止。
let waitingTaskEl = null;

function handleWaitingForTask(botEl, payload) {
  if (!payload || !payload.waiting) {
    clearWaitingForTask();
    return;
  }
  clearWaitingForTask();
  const el = document.createElement("div");
  el.className = "chat-wait";
  const text = document.createElement("span");
  text.className = "chat-wait-text";
  text.textContent = payload.task ? t("chat.waitingTask", taskTitle(payload.task)) : t("chat.waitingWriter");
  const link = document.createElement("button");
  link.type = "button";
  link.className = "chat-wait-link";
  link.textContent = t("chat.waitingOpenTasks");
  link.addEventListener("click", openTaskList);
  el.append(text, link);
  botEl.after(el);
  waitingTaskEl = el;
  $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
}

function clearWaitingForTask() {
  if (waitingTaskEl) waitingTaskEl.remove();
  waitingTaskEl = null;
}

// P4.37：本轮后台子 Agent。服务端从派出起每秒看一次任务表，变化时推 `bg_agents {running, finished, stopping,
// tasks}`；收尾屏障也推同一帧。running 归零即收起。stopping = 停止后 30 秒仍没停完。气泡下挂一行，流结束一并清掉。
let bgAgentsEl = null;

function handleBgAgents(botEl, payload) {
  const n = payload && payload.running ? payload.running : 0;
  if (!n) {
    clearBgAgents();
    return;
  }
  if (!bgAgentsEl) {
    bgAgentsEl = document.createElement("div");
    bgAgentsEl.className = "chat-wait chat-bg";
    botEl.after(bgAgentsEl);
  }
  const head = document.createElement("span");
  head.textContent = payload.stopping
    ? t("chat.bgAgentsStopping", n)
    : t("chat.bgAgentsRunning", n, payload.finished || 0);
  const rows = (Array.isArray(payload.tasks) ? payload.tasks : []).map(bgAgentRow);
  bgAgentsEl.replaceChildren(head, ...rows);
  $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
}

// 每个后台子 Agent 一行：标签（任务行首【…】，没有则 ID）· 状态 · 工具次数 · 当前工具 · 已运行秒数（P4.37 §3.1）。
// 全部走 textContent：标签来自模型写的任务文字，不当 HTML。
function bgAgentRow(task) {
  const row = document.createElement("div");
  row.className = "chat-bg-row";
  const st = task.status;
  const parts = [task.label || task.id];
  parts.push(
    st === "completed" ? t("subagent.done")
      : st === "failed" ? t("subagent.failed")
        : st === "cancelled" ? t("subagent.cancelled")
          : t("subagent.running"),
  );
  if (Number.isInteger(task.tools)) parts.push(t("subagent.tools", task.tools));
  if (task.tool && (st === "running" || st === "pending")) parts.push(task.tool);
  if (typeof task.started_at === "number") {
    const end = typeof task.finished_at === "number" ? task.finished_at : Date.now() / 1000;
    parts.push(Math.max(0, Math.round(end - task.started_at)) + "s");
  }
  // 行首状态图标（P4.37 §3.1）：运行中 ◐（呼吸）、排队 ○、完成 ✓、失败 ✗、取消 ⊘；颜色与动效在 app.css。
  const icon = document.createElement("span");
  const kind = st === "completed" ? "done"
    : st === "failed" ? "failed"
      : st === "cancelled" ? "cancelled"
        : st === "pending" ? "pending" : "running";
  icon.className = "chat-bg-icon " + kind;
  icon.textContent = { done: "✓", failed: "✗", cancelled: "⊘", pending: "○", running: "◐" }[kind];
  icon.setAttribute("aria-hidden", "true");
  const text = document.createElement("span");
  text.textContent = parts.join(" · ");
  row.append(icon, text);
  row.title = task.id;
  return row;
}

function clearBgAgents() {
  if (bgAgentsEl) bgAgentsEl.remove();
  bgAgentsEl = null;
}

function handleSSE(frame, botEl) {
  // 解析归口到唯一的 `parseSSE`（与 goal 续跑流共用同一份，杜绝两份解析逻辑漂移，评审 #11）。
  // 坏帧 / 空帧 / JSON 解析失败 → event 为 null，跳过：绝不让单帧解析失败中断整条流、抹掉已上屏的答案。
  const { event, payload } = parseSSE(frame);
  if (!event) return;
  const log = $("#chat-log");
  if (event === "start") {
    // 服务端尽早回填会话 id：首轮请求里 id 为 null，拿到它「停止」按钮才能在首轮就生效。
    if (payload.conversation_id) setConversation(payload.conversation_id); // 连带写进 ?c=（刷新可恢复）
    if (pendingStop) { pendingStop = false; stopChat(); } // 首轮 id 未回时点过停止 → 现在补发
  } else if (event === "token") {
    clearHeartbeat(botEl); // 有内容流出了，撤掉「处理中」
    botEl.textContent += payload;
    log.scrollTop = log.scrollHeight;
  } else if (event === "heartbeat") {
    // 静默间隙（长工具调用 / 首 token 前思考）的存活提示，随 elapsed 刷新；token 一来即清。
    showHeartbeat(botEl, payload.elapsed || 0);
    log.scrollTop = log.scrollHeight;
  } else if (event === "thinking") {
    clearHeartbeat(botEl); // 同 token：有内容在流，撤「处理中」（再静默满一拍心跳会重建）
    handleThinking(botEl, payload);
  } else if (event === "subagent") {
    clearHeartbeat(botEl); // 同 thinking：帧会重置服务端心跳等待，不撤则旧秒数冻屏
    handleSubagent(botEl, payload);
  } else if (event === "compaction") {
    handleCompaction(botEl, payload);
  } else if (event === "waiting_for_task") {
    handleWaitingForTask(botEl, payload); // P4.33：可写 turn 在等写锁（多半是后台任务）
  } else if (event === "bg_agents") {
    // 同 subagent：帧会重置服务端心跳等待。但这帧与前台无关、随时可能到：前台正在压缩时不撤，
    // 否则连带停掉压缩走表（clearHeartbeat 会清 _compactTimer），「正在压缩」提示中途消失。
    if (!botEl._compactTimer) clearHeartbeat(botEl);
    handleBgAgents(botEl, payload); // P4.37：运行期轮询与收尾屏障都推这帧
  } else if (event === "stopped") {
    clearHeartbeat(botEl);
    finishSubagents(botEl);
    // 用户主动停止：保留已流出的纯文本（不再渲染 markdown），加一行轻提示。
    if (payload.conversation_id) setConversation(payload.conversation_id);
    const note = document.createElement("span");
    note.className = "stop-note";
    note.textContent = t("chat.stopped");
    botEl.appendChild(note);
    renderWritableReceipts(payload); // 可写 turn 被停也可能已写盘：照常出 check/撤销/告警
    appendBackfillButton(botEl); // 气泡尾部挂「沉淀」按钮：预填该轮问题（P4.8）
    refreshStagingIfOpen(); // 修订 turn 收尾：暂存区开着则重拉刷新池（决策P4.6-9）
    log.scrollTop = log.scrollHeight;
  } else if (event === "done") {
    clearHeartbeat(botEl);
    finishSubagents(botEl);
    setConversation(payload.conversation_id);
    // 收尾：用服务端渲染的安全 markdown HTML 替换流式纯文本（含 [[页]]→站内链接）。
    if (payload.answer_html !== undefined) {
      botEl.classList.add("rendered"); // 切到正常空白模型 + 富排版（见 app.css）
      botEl.innerHTML = payload.answer_html;
      enhanceContent(botEl); // 流式收尾：富渲染答案 ```mermaid→图 / ```X→高亮 / $…$→公式（决策P4.14-9，泛化 P4.13-8）
    } else if (payload.answer) {
      botEl.textContent = payload.answer;
    }
    appendCopyButton(botEl, payload.answer); // 右下角「复制原始 Markdown」：复制答案源（非渲染后文本）
    appendIncompleteNote(botEl, payload); // P4.23：本轮没答出来要说出来，不让 `[LLM API error…]` 冒充答案
    renderWritableReceipts(payload); // 可写 turn 收尾：check 回执 / 撤销 / immutable 告警
    appendBackfillButton(botEl); // 气泡尾部挂「沉淀」按钮：预填该轮问题（P4.8）
    refreshStagingIfOpen(); // 修订 turn 收尾：暂存区开着则重拉刷新池（决策P4.6-9）
    log.scrollTop = log.scrollHeight;
  } else if (event === "confirm_request") {
    // P4.15a：Agent 的 ASK 决策弹给人——审阅命令全文，点 允许/本会话起自动放行/拒绝（docs/P4.15）。
    clearHeartbeat(botEl); // 不是「思考中」，是「等你拍板」
    renderConfirmRequest(payload);
  } else if (event === "ask_request") {
    // P4.15b：Agent 主动提问，弹一帧（可带选项/自由文本），收回答案串。
    clearHeartbeat(botEl);
    renderAskRequest(payload);
  } else if (event === "interaction_resolved") {
    // 确认/提问落定（人点了 / 超时 / 停止）：收掉气泡、标记结局。
    resolveInteractionUI(payload);
  } else if (event === "error") {
    clearHeartbeat(botEl);
    finishSubagents(botEl);
    // 记下服务端已建会话（即便本轮失败）：否则首轮失败时下次又以 null 另起新会话，堆到 503。
    if (payload.conversation_id) setConversation(payload.conversation_id);
    botEl.classList.replace("bot", "err");
    botEl.textContent = t("chat.error", payload.message);
    renderWritableReceipts(payload); // 可写 turn 抛错前的写已被服务端收尾捕获
  }
}

// P4.23 §3.1：done / turn_done 帧带 `incomplete` = 本轮没拿到完整答案（模型服务失败、空输出、截断…）。
// agentao 把这些当普通字符串返回，不在气泡尾部标一句，用户会把错误占位当成知识库的回答。
//
// 文案按 `reason` 查**前端词表**，而**不用**服务端给的 `incomplete.message`：那句是中文
// （`chat_support.incomplete_message` 是给 IM 出站用的），英文界面直接显示它就成了中英混排
// （P4.7 双语的反例）。逐个 case 写死 `t("…")` 字面量：i18n 用例要求 t() 首参必为字面量（决策P4.7-8）。
// 表外的新 reason（上游扩了闭集）回落通用文案，绝不显示 undefined。
function incompleteReasonText(reason) {
  switch (reason) {
    case "no_output": return t("incomplete.no_output");
    case "reasoning_only": return t("incomplete.reasoning_only");
    case "length_truncated": return t("incomplete.length_truncated");
    case "doom_loop": return t("incomplete.doom_loop");
    case "max_iterations": return t("incomplete.max_iterations");
    case "llm_error": return t("incomplete.llm_error");
    default: return t("incomplete.fallback");
  }
}

function appendIncompleteNote(botEl, payload) {
  const inc = payload && payload.incomplete;
  if (!botEl || !inc || typeof inc !== "object") return;
  const note = document.createElement("div");
  note.className = "stop-note";
  note.textContent = t("chat.incomplete", incompleteReasonText(inc.reason));
  botEl.appendChild(note);
  // P4.25：只有推理、没有答案时，推理就是这轮唯一的产出——展开折叠块，让提示后面紧跟证据。
  if (inc.reason === "reasoning_only" && botEl._think) botEl._think.el.open = true;
}

// 可写 turn 收尾的三类回执，**各看各的字段、相互独立**（P4.5 §8 评审 Medium）：
//   · 撤销键看 undo.available（写日志非空，独立于 check）——SCHEMA-only / check 通过的 wiki 改都能撤销
//   · 修复键看 check.violations
//   · 告警看 immutable_mutated（AGENTAO.md 被旁路改、已自动还原）
function renderWritableReceipts(payload) {
  const { check, undo, immutable_mutated: mutated } = payload || {};
  if (!check && !undo && !mutated) return; // read-only turn：无这些字段
  let refreshed = false;
  // ① immutable 告警（最严重，置顶）：AGENTAO.md 被旁路改、已自动还原。
  if (Array.isArray(mutated) && mutated.length) {
    addNote((div) => {
      div.classList.add("receipt-alert");
      const p = document.createElement("div");
      p.textContent = t("receipt.mutated", mutated.join("、"));
      div.appendChild(p);
    });
  }
  // ② check 回执 + 「让 Agent 修复」。口径＝**本轮新增**（决策P4.5-4 修订）：ok = 本轮未新增、
  // violations 只装新增；库存量（total）只作旁注（拼进文案的全是数字，无注入面）。
  // **本轮无新增（check.ok）时不出回执**（用户要求）——只静默刷新右栏页面列表，不刷屏。
  if (check) {
    const legacyNote = (n) => (n > 0 ? t("receipt.legacy", n) : "");
    if (check.ok) {
      loadPages(); refreshed = true; // 写后静默刷新右栏 wiki 列表（无回执）
    } else {
      addNote((div) => {
        div.classList.add("receipt-bad");
        const head = document.createElement("div");
        head.innerHTML =
          `<span class="report-bad">${escapeHtml(t("receipt.checkBad", check.violations.length))}</span>` +
          escapeHtml(legacyNote(check.total - check.violations.length));
        div.appendChild(head);
        for (const v of check.violations.slice(0, 20)) {
          const li = document.createElement("div");
          li.className = "violation";
          li.textContent = `· [${v.kind}] ${v.page}: ${v.detail}`;
          div.appendChild(li);
        }
        if (check.repair_prompt) {
          const btn = document.createElement("button");
          btn.className = "receipt-btn";
          btn.textContent = t("receipt.repair");
          btn.addEventListener("click", () => {
            btn.disabled = true;
            submitChat(check.repair_prompt); // 以 REPAIR_PROMPT 作下一轮消息驱动修复
          });
          div.appendChild(btn);
        }
      });
    }
  }
  // ③ 撤销键（看 undo.available、不挂 check.violations 分支，评审 Medium）。
  if (undo && undo.available) {
    addNote((div) => {
      const p = document.createElement("div");
      p.textContent = t("receipt.undoInfo", undo.paths.length, undo.paths.join("、"));
      div.appendChild(p);
      const btn = document.createElement("button");
      btn.className = "receipt-btn";
      btn.textContent = t("receipt.undo");
      btn.addEventListener("click", () => undoTurn(undo.token, btn, div));
      div.appendChild(btn);
    });
  }
  if (refreshed === false && undo && undo.available) loadPages(); // 撤销可用＝有写，刷新列表
}

// 撤销本轮写（P4.5 决策P4.5-13）：POST /api/chat/{id}/undo。409＝某文件已被后续写改动（标红）。
async function undoTurn(token, btn, box) {
  btn.disabled = true;
  if (!conversationId) { box.classList.add("receipt-bad"); return; }
  let res;
  try {
    res = await fetch(`/api/chat/${encodeURIComponent(conversationId)}/undo`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
  } catch (e) {
    box.classList.add("receipt-bad");
    const p = document.createElement("div");
    p.textContent = t("undo.fail", e.message);
    box.appendChild(p);
    return;
  }
  let data = {};
  try { data = await res.json(); } catch { /* 空体 */ }
  const note = document.createElement("div");
  if (res.status === 409 && data.conflicts) {
    box.classList.add("receipt-bad");
    note.textContent = t("undo.partial", (data.conflicts || []).join("、"), (data.undone || []).join("、") || t("undo.none"));
  } else if (res.status === 409) {
    box.classList.add("receipt-bad");
    note.textContent = t("undo.stale");
  } else if (res.ok) {
    note.textContent = t("undo.done", (data.undone || []).join("、") || t("undo.none"));
  } else {
    box.classList.add("receipt-bad");
    note.textContent = t("undo.failHttp", res.status);
  }
  box.appendChild(note);
  loadPages(); // 撤销后刷新右栏 wiki 列表
}

// ── P4.15 工具确认 / ask_user 人在环（docs/P4.15）─────────────────────────────
// 服务端 SSE 推 confirm_request / ask_request → 渲染一个交互气泡（命令/问题用 textContent 字面
// 显示、绝不渲染或执行）；用户点选 → POST /confirm·/answer；interaction_resolved → 收掉气泡。
// 气泡端绝不取任何锁（端点瞬返），等待期间内层 turn 在服务端阻塞、持写锁（§4）。

const pendingInteractions = {}; // interaction_id -> { el }（供 interaction_resolved 找回气泡收尾）

// 切换/新建会话时调：停掉所有未决气泡的倒计时 setInterval 并清空登记表——否则切走后 interval
// 仍每秒在已脱离 DOM 的节点上空转、map 也越积越多（评审泄漏修复）。气泡 DOM 由调用方清 log 清掉。
function clearPendingInteractions() {
  for (const id of Object.keys(pendingInteractions)) {
    stopCountdown(pendingInteractions[id].el);
    delete pendingInteractions[id];
  }
}

// 交互气泡的 POST 归口：成功 onOk；409（陈旧/已超时/已停止/打错端点）或网络失败 → 标记气泡失效。
function interactionPost(path, body, box, onOk) {
  if (!conversationId) { markInteractionStale(box, 0); return; }
  return fetch(`/api/chat/${encodeURIComponent(conversationId)}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })
    .then((res) => {
      if (res.ok) { if (onOk) onOk(); }
      else markInteractionStale(box, res.status);
      return res;
    })
    .catch(() => markInteractionStale(box, 0));
}

function disableInteraction(div) {
  for (const b of div.querySelectorAll("button")) b.disabled = true;
  for (const inp of div.querySelectorAll("input")) inp.disabled = true;
}

function markInteractionStale(div, status) {
  disableInteraction(div);
  const note = document.createElement("div");
  note.className = "interaction-status stale";
  note.textContent = status === 409 ? t("interaction.expired") : t("interaction.failHttp", status || 0);
  div.appendChild(note);
}

// 倒计时（纯前端提示，到点服务端会自送 interaction_resolved{timeout}）。deadline_epoch 是墙钟秒。
function startCountdown(el, deadlineEpoch) {
  if (!deadlineEpoch) return;
  const tick = () => {
    const remain = Math.ceil((deadlineEpoch * 1000 - Date.now()) / 1000);
    el.textContent = t("interaction.countdown", Math.max(0, remain));
    if (remain <= 0 && el._cd) { clearInterval(el._cd); el._cd = null; }
  };
  tick();
  el._cd = setInterval(tick, 1000);
}

function stopCountdown(div) {
  const cd = div.querySelector(".interaction-cd");
  if (cd && cd._cd) { clearInterval(cd._cd); cd._cd = null; }
}

// 新建一个交互气泡骨架（head + 倒计时槽），登记进 pendingInteractions。
function newInteractionBubble(p, cls, title) {
  const div = addNote(() => {});
  div.classList.add("interaction", cls);
  div.dataset.iid = p.interaction_id;
  const head = document.createElement("div");
  head.className = "interaction-head";
  head.textContent = title;
  div.appendChild(head);
  pendingInteractions[p.interaction_id] = { el: div };
  return div;
}

function renderConfirmRequest(p) {
  const div = newInteractionBubble(p, "confirm", t("interaction.confirmTitle"));
  const toolLine = document.createElement("div");
  toolLine.className = "interaction-tool";
  toolLine.textContent = t("interaction.tool", p.tool || "");
  div.appendChild(toolLine);
  // 命令/参数全文，字面显示（不渲染、不执行）——这是「人在环」相对「静默放行」的全部信息增益。
  const cmd = p.args && p.args.command !== undefined ? p.args.command : p.args;
  const pre = document.createElement("pre");
  pre.className = "interaction-cmd";
  pre.textContent = typeof cmd === "string" ? cmd : JSON.stringify(cmd, null, 2);
  div.appendChild(pre);
  clampCmd(div, pre); // 超过 3 行则默认收起前三行，给「展开全文」钮（全文始终留在 DOM）
  // 受闸确认（P4.24 附录 B：远端 MCP 技能的激活等）：展示 agentao 给的说明。服务端文本，textContent 字面显示。
  if (p.gated) {
    const gate = document.createElement("div");
    gate.className = "interaction-gate";
    gate.textContent = t("interaction.gated") + (p.gate_note ? "\n" + p.gate_note : "");
    div.appendChild(gate);
  }
  const cd = document.createElement("div");
  cd.className = "interaction-cd";
  div.appendChild(cd);
  startCountdown(cd, p.deadline_epoch);
  const actions = document.createElement("div");
  actions.className = "interaction-actions";
  const mk = (label, btnCls, decision) => {
    const b = document.createElement("button");
    b.className = "interaction-btn " + btnCls;
    b.textContent = label;
    b.addEventListener("click", () => {
      disableInteraction(div);
      interactionPost("/confirm", { interaction_id: p.interaction_id, decision }, div);
    });
    return b;
  };
  // 受闸确认不出「本会话起自动放行」：答复只管这一次（后端 resolve_confirm 也不会据它翻模式——那才是闸，
  // 这里隐藏只是不给出一个不会兑现的选项）。
  actions.append(
    mk(t("interaction.allow"), "allow", "allow"),
    ...(p.gated ? [] : [mk(t("interaction.allowSession"), "allow-session", "allow_session")]),
    mk(t("interaction.deny"), "deny", "deny"),
  );
  div.appendChild(actions);
  $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
}

// 命令/参数块若渲染超过 3 行则默认折叠到前三行，并在框内右下角浮一枚「展开全文/收起」钮（仅折叠时出现）。
// 纯视觉收起（max-height + overflow:hidden）——全文始终留在 pre.textContent 里，复制/读取不受影响。
// pre 此刻已在 DOM 中（newInteractionBubble→addNote 已挂入 #chat-log），故可即时量高（钮在量高后才入框，不污染 scrollHeight）。
function clampCmd(div, pre) {
  const cs = getComputedStyle(pre);
  const lineH = parseFloat(cs.lineHeight);
  const padTop = parseFloat(cs.paddingTop) || 0;
  const padBot = parseFloat(cs.paddingBottom) || 0;
  const bTop = parseFloat(cs.borderTopWidth) || 0;
  const bBot = parseFloat(cs.borderBottomWidth) || 0;
  if (!(lineH > 0)) return; // line-height 解析失败（如祖先 display:none）：放过，显示全文
  const innerH = pre.scrollHeight - padTop - padBot; // 纯内容高度（scrollHeight 含内边距、不含边框）
  if (innerH <= lineH * 3 + 1) return; // 不足/恰好三行：无需折叠
  // 全局 box-sizing:border-box（app.css），max-height 量的是边框盒；且 overflow:hidden 裁在 padding box，
  // 故必须把 padTop+边框加回、但**不含 padBot**——否则底内边距区会透出第 4 行一截。配合 .clamped{padding-bottom:0}
  // 让 padding box 底正好落在第三行末尾：三行完整、零透出、底部齐平（见 docs 截图实测 B/D）。
  const three = lineH * 3 + padTop + bTop + bBot + "px";
  const clamp = () => { pre.classList.add("clamped"); pre.style.maxHeight = three; };
  clamp();
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "interaction-cmd-toggle";
  let open = false;
  const sync = () => { toggle.textContent = open ? t("interaction.cmdCollapse") : t("interaction.cmdExpand"); };
  sync();
  toggle.addEventListener("click", () => {
    open = !open;
    if (open) { pre.classList.remove("clamped"); pre.style.maxHeight = ""; }
    else clamp();
    sync();
  });
  pre.appendChild(toggle); // 浮在框内右下角（CSS：pre relative + 钮 absolute）
}

function renderAskRequest(p) {
  const div = newInteractionBubble(p, "ask", t("interaction.askTitle"));
  const q = document.createElement("div");
  q.className = "interaction-q";
  q.textContent = p.question || ""; // 问题是内容，字面显示
  div.appendChild(q);
  const cd = document.createElement("div");
  cd.className = "interaction-cd";
  div.appendChild(cd);
  startCountdown(cd, p.deadline_epoch);
  const opts = Array.isArray(p.options) ? p.options : [];
  const inputs = [];
  if (opts.length) {
    const inputType = p.multiple ? "checkbox" : "radio";
    const groupName = "ask-" + p.interaction_id;
    for (const opt of opts) {
      const lab = document.createElement("label");
      lab.className = "interaction-opt";
      const inp = document.createElement("input");
      inp.type = inputType;
      inp.name = groupName;
      inp.value = opt;
      const span = document.createElement("span");
      span.textContent = opt; // 选项是内容，字面显示
      lab.append(inp, span);
      div.appendChild(lab);
      inputs.push(inp);
    }
  }
  // 无选项、或允许自由文本时给输入框（答案最终是单串，base.py 契约）。
  let freeInput = null;
  if (!opts.length || p.allow_custom) {
    freeInput = document.createElement("input");
    freeInput.type = "text";
    freeInput.className = "interaction-free";
    freeInput.placeholder = t("interaction.answerPlaceholder");
    div.appendChild(freeInput);
  }
  const actions = document.createElement("div");
  actions.className = "interaction-actions";
  const submit = document.createElement("button");
  submit.className = "interaction-btn allow";
  submit.textContent = t("interaction.submit");
  submit.addEventListener("click", () => {
    const chosen = inputs.filter((inp) => inp.checked).map((inp) => inp.value);
    let answer = chosen.join(", ");
    if (freeInput && freeInput.value.trim()) {
      answer = answer ? answer + ", " + freeInput.value.trim() : freeInput.value.trim();
    }
    if (!answer) return; // 空答不提交
    disableInteraction(div);
    interactionPost("/answer", { interaction_id: p.interaction_id, answer }, div);
  });
  actions.appendChild(submit);
  div.appendChild(actions);
  $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
}

function resolveInteractionUI(p) {
  const rec = pendingInteractions[p.interaction_id];
  if (!rec) return;
  delete pendingInteractions[p.interaction_id];
  finalizeInteraction(rec.el, p.decision);
}

// 收尾一个已决气泡。
// confirm 气泡：用户的显式选择（allow/allow_session/deny）→ 在对应按钮前打勾（CSS ::before）、不另起状态行；
//   系统自决（timeout/stopped，无人点）→ 在「拒绝」钮后面内联一枚图标+文字。
// ask 气泡：仍用一行状态（答案已回传）。
function finalizeInteraction(div, decision) {
  stopCountdown(div);
  disableInteraction(div);
  if (div.classList.contains("confirm")) {
    const sel = { allow: ".allow", allow_session: ".allow-session", deny: ".deny" }[decision];
    if (sel) {
      const btn = div.querySelector(".interaction-btn" + sel);
      if (btn) btn.classList.add("chosen"); // 选中项：前打勾 + 取消置灰，标出最终选择
    } else {
      // timeout / stopped：拒绝钮后面内联图标+文字（不增加一行）
      const tag = document.createElement("span");
      tag.className = "interaction-status inline";
      tag.textContent = decision === "stopped" ? t("interaction.stopped")
        : decision === "timeout" ? t("interaction.timedOut") : decision;
      const deny = div.querySelector(".interaction-btn.deny");
      if (deny) deny.insertAdjacentElement("afterend", tag);
      else div.appendChild(tag);
    }
    if (decision === "allow_session") {
      // 翻 auto：把「恢复逐次确认」一键就近放进本框（置灰的「拒绝」钮前），安全提示文案也并入本框（不另起黄条）。
      const note = document.createElement("div");
      note.className = "interaction-automode-inline"; // 「仍只写 wiki/workspace，raw/ 与 AGENTAO.md 仍只读」就近提示
      note.textContent = t("interaction.autoNote");
      const restore = makeRestoreButton(div, (b) => {
        const tag = document.createElement("span");
        tag.className = "interaction-status inline";
        tag.textContent = t("interaction.restored"); // 「已恢复逐次确认」贴在钮后内联
        b.insertAdjacentElement("afterend", tag);
        note.remove(); // 已恢复逐次确认：撤掉已失真的「已自动放行」提示
        const sess = div.querySelector(".interaction-btn.allow-session");
        if (sess) sess.classList.remove("chosen"); // 自动放行已撤销：去掉「本会话起自动放行」前的 ✓
      });
      const deny = div.querySelector(".interaction-btn.deny");
      if (deny) deny.insertAdjacentElement("beforebegin", restore);
      else div.querySelector(".interaction-actions").appendChild(restore);
      div.appendChild(note);
    }
    $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
    return;
  }
  const status = document.createElement("div");
  status.className = "interaction-status";
  const labels = {
    allow: t("interaction.allowed"),
    allow_session: t("interaction.allowedSession"),
    deny: t("interaction.denied"),
    timeout: t("interaction.timedOut"),
    stopped: t("interaction.stopped"),
    answered: t("interaction.answeredOk"),
  };
  status.textContent = labels[decision] || decision;
  div.appendChild(status);
  $("#chat-log").scrollTop = $("#chat-log").scrollHeight;
}

// 「恢复逐次确认」按钮工厂（/confirm-mode {ask}）：点击即置灰自身、POST 成功后回调 onRestored(b) 落反馈。
// box 仅供失败时 markInteractionStale 归属。镜像 CLI 第 2 项的安全版：仅松「问不问」、姿态仍
// workspace-write、层①②③ 不动、可逆（§6）。
function makeRestoreButton(box, onRestored) {
  const b = document.createElement("button");
  b.className = "interaction-btn restore";
  b.textContent = t("interaction.restoreConfirm");
  b.addEventListener("click", () => {
    b.disabled = true;
    interactionPost("/confirm-mode", { confirm_mode: "ask" }, box, () => onRestored(b));
  });
  return b;
}

// 冷启刷新时已是 auto（无对应确认框可挂钮）：单独一条黄色提示带「恢复逐次确认」一键。翻 auto 的当场
// 走的是 finalizeInteraction——钮与文案都就近并进确认框，不来这里。
function showAutoModeNote() {
  return addNote((div) => {
    div.classList.add("interaction-automode");
    const p = document.createElement("div");
    p.textContent = t("interaction.autoNote");
    div.appendChild(p);
    div.appendChild(makeRestoreButton(div, () => {
      const done = document.createElement("div");
      done.textContent = t("interaction.restored");
      div.appendChild(done);
    }));
  });
}

// 断线重连重渲染（§5.3）：切到/恢复会话时若服务端报有未决 pending，按 envelope 重建气泡让用户决策。
function rerenderPendingInteractions(pending) {
  if (!Array.isArray(pending)) return;
  for (const p of pending) {
    if (p.kind === "confirm") renderConfirmRequest(p);
    else if (p.kind === "ask") renderAskRequest(p);
  }
}


// ───────────────────────── P4.16 长任务目标续跑（/goal） ─────────────────────────
//
// `/goal <objective> [--for 30m] [--turns 10] [--unbounded]` 设一个长任务目标，由宿主反复驱动
// 多轮直至 Agent 自报 complete/blocked、撞时间/轮数预算、或用户 /goal pause。设目标/恢复/复活
// limit_reached **驱动续跑 SSE 流**（POST /goal/run），把每内层轮渲成独立气泡 + 一个 goal 横幅
// （受控偏离 P4.4-1）；show/pause/clear/edit/budget(非复活) 瞬时端点 + note 气泡。命令分类镜像
// agentao `_classify`（无参子命令 vs objective）。confirm/ask 渲染**完全复用**（自动组合，§9）。

const GOAL_NOTICE_KEY = "guanlan.goal.noticed"; // 一次性默认上限提示（决策P4.16-17，存 localStorage）

// localStorage 读写包 try/catch（评审 #11）：Safari 隐私模式下抛异常（同 i18n_apply.js 的处理）。
function goalNoticeSeen() {
  try { return !!localStorage.getItem(GOAL_NOTICE_KEY); } catch { return false; }
}
function markGoalNoticeSeen() {
  try { localStorage.setItem(GOAL_NOTICE_KEY, "1"); } catch { /* 隐私模式禁写，忽略 */ }
}

// 首轮附件暂存（决策P4.16-18，评审 #9）：设 goal 时记下其首轮附件；首轮被中断（turns_used 仍 0）→
// /goal resume 据 info.goal.turns_used==0 **重附**。**同会话 best-effort**：页面刷新后丢失（v1）。
// **按 cid 作用域**（评审）：否则在会话 A 设带附件目标、首轮中断后切到会话 B 再 resume，B 会误收
// A 的附件。取用前校 `goalFirstImages.cid === conversationId`。
let goalFirstImages = { cid: null, atts: [] };

// 取本会话暂存的首轮附件（cid 不符则空）。
function takeGoalFirstImages() {
  return goalFirstImages.cid === conversationId ? goalFirstImages.atts : [];
}

// SSE 帧解析（与 handleSSE 同口径）：返回 {event, payload}；坏帧返回 {event:null}。
// SSE 帧解析的**唯一**实现（聊天流经 handleSSE、goal 续跑流经 sendGoalRun 共用，评审 #11）：按 SSE 规范
// 一个事件可有多条 data: 行、按 \n 拼接，每行剥去一个前导空格；坏帧 / 空帧 / JSON 解析失败一律回
// `{ event: null }`，由调用方据 `event` 为空跳过。改解析规则只动这一处，两条流自动一致。
function parseSSE(frame) {
  let event = null;
  const dataLines = [];
  for (const line of frame.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).replace(/^ /, ""));
  }
  if (!event || dataLines.length === 0) return { event: null };
  try {
    return { event, payload: JSON.parse(dataLines.join("\n")) };
  } catch {
    return { event: null };
  }
}

// flag 解析（镜像 agentao _parse_goal_flags）：--for <时长> / --turns <n> / --unbounded，其余 objective。
function parseGoalFlags(args) {
  const toks = args.split(/\s+/).filter(Boolean);
  const obj = [];
  let forDur = null;
  let turns = null;
  let unbounded = false;
  let err = null;
  // value 缺失判定：下个 token 不存在**或本身是 flag**（以 -- 开头）都算缺值——否则 `--for --turns 5`
  // 会把 `--turns` 当时长吞掉、再让服务端 parse_duration 抛出令人困惑的 400（评审 #15）。
  const missingValue = (i) => i + 1 >= toks.length || toks[i + 1].startsWith("--");
  for (let i = 0; i < toks.length; i++) {
    const tk = toks[i];
    if (tk === "--for") {
      if (missingValue(i)) { err = t("goal.errForArg"); break; }
      forDur = toks[++i];
    } else if (tk === "--turns") {
      if (missingValue(i)) { err = t("goal.errTurnsArg"); break; }
      const n = parseInt(toks[++i], 10);
      if (!(n > 0)) { err = t("goal.errTurnsInt"); break; }
      turns = n;
    } else if (tk === "--unbounded") {
      unbounded = true;
    } else {
      obj.push(tk);
    }
  }
  return { objective: obj.join(" ").trim(), forDur, turns, unbounded, err };
}

function goalApi(path, bodyObj) {
  return fetch(`/api/chat/${encodeURIComponent(conversationId)}/goal${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(bodyObj || {}),
  });
}

function goalStatusLabel(status) {
  const map = {
    active: t("goal.st.active"), paused: t("goal.st.paused"), blocked: t("goal.st.blocked"),
    complete: t("goal.st.complete"), limit_reached: t("goal.st.limit"),
  };
  return map[status] || status;
}

function fmtDur(s) {
  s = Math.floor(s || 0);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h) return m ? `${h}h${m}m` : `${h}h`;
  if (m) return sec ? `${m}m${sec}s` : `${m}m`;
  return `${sec}s`;
}

function goalBudgetSummary(g) {
  if (!g) return "";
  const parts = [];
  if (g.max_turns != null) parts.push(t("goal.turnsFmt", g.turns_used || 0, g.max_turns));
  if (g.time_budget_seconds != null) {
    parts.push(`${fmtDur(g.time_used_seconds)}/${fmtDur(g.time_budget_seconds)}`);
  }
  return parts.length ? parts.join(", ") : t("goal.unbounded");
}

async function slashGoal(body) {
  const rest = body.replace(/^\/goal\s*/, "");
  const sub = (rest.split(/\s+/)[0] || "").toLowerCase();
  const arg = rest.slice((rest.match(/^\s*\S*/) || [""])[0].length).trim();
  // 无会话时：只有「设新目标」（下方 dispatch 的 fallthrough = slashGoalSet）值得开一个空活会话；
  // show/pause/resume/clear/edit/budget 都是对**既有目标**的操作，无会话即无目标 → 直接提示、不空建
  // agent（评审：避免为只读/无操作命令白建一个 agent 占槽）。reader 一律不自动开会话（决策P4.9）。
  const existingGoalOp =
    rest === "" ||
    (sub === "show" && arg === "") ||
    (sub === "pause" && arg === "") ||
    (sub === "resume" && arg === "") ||
    (sub === "clear" && arg === "") ||
    sub === "edit" ||
    sub === "budget";
  if (!conversationId) {
    if (existingGoalOp || readerMode) return noteLines([t("goal.needSession")]);
    if (!(await ensureActiveConversation())) return; // 设目标前开一个空活会话（决策P4.4-7 反转）
  }
  // 无参子命令（show/pause/resume/clear）须**无尾随文本**——否则当 objective（镜像 agentao _classify）。
  if (rest === "" || (sub === "show" && arg === "")) return slashGoalShow();
  if (sub === "pause" && arg === "") return slashGoalPause();
  if (sub === "resume" && arg === "") return slashGoalResume();
  if (sub === "clear" && arg === "") return slashGoalClear();
  if (sub === "edit") return slashGoalEdit(arg);
  if (sub === "budget") return slashGoalBudget(arg);
  return slashGoalSet(rest); // 其余当新 objective
}

async function slashGoalShow() {
  let info;
  try {
    info = await (await fetch(`/api/chat/${encodeURIComponent(conversationId)}/info`)).json();
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  const g = info.goal;
  if (!g) return noteLines([t("goal.none")]);
  return noteLines([
    t("goal.showLine", goalStatusLabel(g.status), g.objective),
    t("goal.budgetLine", goalBudgetSummary(g)),
  ]);
}

async function slashGoalSet(rest) {
  const f = parseGoalFlags(rest);
  if (f.err) return noteLines([f.err]);
  if (!f.objective) return noteLines([t("goal.usage")]);
  const atts = pendingAttachments.slice(); // 首轮附件（决策P4.16-18）：随 /goal/run 发
  const bodyObj = { objective: f.objective };
  if (f.forDur) bodyObj.for = f.forDur;
  if (f.turns != null) bodyObj.turns = f.turns;
  if (f.unbounded) bodyObj.unbounded = true;
  let res;
  try {
    res = await goalApi("", bodyObj);
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  if (res.status === 403) return noteLines([t("goal.disabled")]);
  if (res.status === 409) return noteLines([t("goal.activeExists")]);
  if (res.status === 400) {
    const d = await res.json().catch(() => ({}));
    return noteLines([t("goal.badArg", d.detail || "")]);
  }
  if (!res.ok) return noteLines([t("goal.failHttp", res.status)]);
  const data = await res.json();
  // 一次性默认上限提示（决策P4.16-17）：仅未显式给 flag 且首次设 goal 时（localStorage 包 try/catch）。
  if (!f.forDur && f.turns == null && !f.unbounded && !goalNoticeSeen()) {
    markGoalNoticeSeen();
    noteLines([t("goal.defaultNotice")]);
  }
  noteLines([t("goal.set", data.goal.objective, goalBudgetSummary(data.goal))]);
  goalFirstImages = { cid: conversationId, atts }; // 按 cid 记首轮附件，供首轮被中断后 resume 重附（评审 #9）
  if (atts.length) clearAttachments({ revoke: false });
  sendGoalRun(atts);
}

async function slashGoalPause() {
  let res;
  try {
    res = await goalApi("/pause");
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  if (res.status === 404) return noteLines([t("goal.none")]);
  const d = await res.json();
  return noteLines([d.paused ? t("goal.paused") : t("goal.pauseFail")]);
}

async function slashGoalResume() {
  let res;
  try {
    res = await goalApi("/resume");
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  if (res.status === 403) return noteLines([t("goal.disabled")]);
  if (res.status === 409) return noteLines([t("goal.busy")]);
  if (res.status === 404) return noteLines([t("goal.none")]);
  const d = await res.json();
  if (d.active) {
    noteLines([t("goal.resumed")]);
    // 首轮被中断（turns_used 仍 0）→ 重附本会话首轮附件（决策P4.16-18，评审 #9）；否则纯文本续跑。
    const reattach = d.goal && d.goal.turns_used === 0 ? takeGoalFirstImages() : [];
    return sendGoalRun(reattach);
  }
  return noteLines([t("goal.resumeFail")]);
}

async function slashGoalClear() {
  let res;
  try {
    res = await goalApi("/clear");
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  if (res.status === 409) return noteLines([t("goal.clearActive")]);
  if (res.status === 404) return noteLines([t("goal.none")]);
  const d = await res.json();
  goalFirstImages = { cid: null, atts: [] }; // 目标清除：丢弃暂存的首轮附件（评审 #9）
  return noteLines([d.cleared ? t("goal.cleared") : t("goal.none")]);
}

async function slashGoalEdit(arg) {
  if (!arg) return noteLines([t("goal.editUsage")]);
  let res;
  try {
    res = await goalApi("/edit", { objective: arg });
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  if (res.status === 404) return noteLines([t("goal.none")]);
  if (!res.ok) return noteLines([t("goal.failHttp", res.status)]);
  return noteLines([t("goal.edited", arg)]);
}

async function slashGoalBudget(arg) {
  const f = parseGoalFlags(arg);
  if (f.err) return noteLines([f.err]);
  const bodyObj = {};
  if (/(^|\s)--clear(\s|$)/.test(arg)) bodyObj.clear = true;
  else {
    if (f.unbounded) bodyObj.unbounded = true;
    if (f.forDur) bodyObj.for = f.forDur;
    if (f.turns != null) bodyObj.turns = f.turns;
  }
  let res;
  try {
    res = await goalApi("/budget", bodyObj);
  } catch (e) {
    return noteLines([t("goal.fail", e.message)]);
  }
  if (res.status === 404) return noteLines([t("goal.none")]);
  if (res.status === 400) return noteLines([t("goal.budgetUsage")]);
  if (!res.ok) return noteLines([t("goal.failHttp", res.status)]);
  const d = await res.json();
  noteLines([t("goal.budgetUpdated", goalBudgetSummary(d.goal))]);
  if (d.revived) {
    noteLines([t("goal.resumed")]);
    // 复活后若仍停在首轮（罕见）→ 重附本会话首轮附件；否则纯文本续跑（评审 #9）。
    const reattach = d.goal && d.goal.turns_used === 0 ? takeGoalFirstImages() : [];
    return sendGoalRun(reattach);
  }
}

// 驱动续跑 SSE 流（POST /goal/run）：横幅 + 每内层轮独立气泡。复用 setChatSending（按钮切「停止」，
// 点击 → /stop 打断当前内层轮 → 整 goal 收为 paused）。
async function sendGoalRun(attachments) {
  if (chatStreaming) return; // 一轮/一目标在飞时不重复驱动
  setChatSending(true);
  const banner = renderGoalBanner();
  const ctx = { botEl: null, banner };
  try {
    const reqBody = {};
    if (attachments && attachments.length) reqBody.attachments = attachments.map((a) => a.rel);
    const res = await fetch(`/api/chat/${encodeURIComponent(conversationId)}/goal/run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reqBody),
    });
    if (res.status === 409) return setGoalBannerNote(banner, t("goal.runBusy"));
    if (res.status === 403) return setGoalBannerNote(banner, t("goal.disabled"));
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        handleGoalSSE(frame, ctx);
      }
    }
  } catch (e) {
    if (ctx.botEl) clearHeartbeat(ctx.botEl);
    setGoalBannerNote(banner, t("goal.fail", e.message));
  } finally {
    clearWaitingForTask(); // 断流也不留等待提示（P4.33）
    clearBgAgents(); // 同上（P4.37）
    if (ctx.botEl) {
      clearHeartbeat(ctx.botEl);
      finishSubagents(ctx.botEl);
    }
    setChatSending(false);
  }
}

function handleGoalSSE(frame, ctx) {
  const { event, payload } = parseSSE(frame);
  if (!event) return;
  const log = $("#chat-log");
  if (event === "goal_start") {
    updateGoalBanner(ctx.banner, payload);
  } else if (event === "turn_start") {
    const lab = document.createElement("div");
    lab.className = "goal-turn-label";
    lab.textContent = payload.kind === "wrap_up"
      ? t("goal.wrapUpLabel")
      : t("goal.turnLabel", (payload.idx || 0) + 1);
    log.appendChild(lab);
    ctx.botEl = addMsg("bot", "");
    if (payload.kind === "wrap_up") ctx.botEl.dataset.kind = "wrap_up";
  } else if (event === "token") {
    if (ctx.botEl) {
      clearHeartbeat(ctx.botEl);
      ctx.botEl.textContent += payload;
      log.scrollTop = log.scrollHeight;
    }
  } else if (event === "heartbeat") {
    if (ctx.botEl) {
      showHeartbeat(ctx.botEl, payload.elapsed || 0);
      log.scrollTop = log.scrollHeight;
    }
  } else if (event === "thinking") {
    if (ctx.botEl) {
      clearHeartbeat(ctx.botEl);
      handleThinking(ctx.botEl, payload);
    }
  } else if (event === "subagent") {
    if (ctx.botEl) {
      clearHeartbeat(ctx.botEl);
      handleSubagent(ctx.botEl, payload);
    }
  } else if (event === "compaction") {
    handleCompaction(ctx.botEl, payload);
  } else if (event === "waiting_for_task") {
    // 可写 goal 的每一轮同样复用 turn()，等写锁时也会推这帧（P4.33）：不接就是无声卡住。
    if (ctx.botEl) handleWaitingForTask(ctx.botEl, payload);
  } else if (event === "bg_agents") {
    // 可写 goal 的每一轮也经同一道收尾屏障（P4.37）。
    if (ctx.botEl) {
      if (!ctx.botEl._compactTimer) clearHeartbeat(ctx.botEl); // 同 handleSSE：压缩中不撤走表
      handleBgAgents(ctx.botEl, payload);
    }
  } else if (event === "turn_done") {
    clearWaitingForTask();
    clearBgAgents();
    const el = ctx.botEl;
    if (el) {
      clearHeartbeat(el);
      finishSubagents(el);
      if (payload.answer_html !== undefined) {
        el.classList.add("rendered");
        el.innerHTML = payload.answer_html;
        enhanceContent(el);
      } else if (payload.answer) {
        el.textContent = payload.answer;
      }
      appendCopyButton(el, payload.answer);
      appendIncompleteNote(el, payload); // P4.23：逐轮标出没答出来的轮
      renderWritableReceipts(payload); // 可写 goal 轮收尾：check/撤销/告警（逐轮）
      if (payload.stopped) {
        const note = document.createElement("span");
        note.className = "stop-note";
        note.textContent = t("chat.stopped");
        el.appendChild(note);
      }
    }
    refreshStagingIfOpen();
    log.scrollTop = log.scrollHeight;
  } else if (event === "goal_blocked") {
    // P4.23 §3.1：宿主因连续无进展收的 block（blocked_by="host"）。随后的 goal_done 只会说「受阻」，
    // 不单独说明就像是模型在等人补充信息——而这恰是本护栏要区分的那件事。
    addNote((div) => {
      div.textContent = t("goal.hostBlocked", payload.streak || 0, incompleteReasonText(payload.reason));
    });
  } else if (event === "goal_done") {
    finalizeGoalBanner(ctx.banner, payload);
    log.scrollTop = log.scrollHeight;
  } else if (event === "confirm_request") {
    if (ctx.botEl) clearHeartbeat(ctx.botEl);
    renderConfirmRequest(payload);
  } else if (event === "ask_request") {
    if (ctx.botEl) clearHeartbeat(ctx.botEl);
    renderAskRequest(payload);
  } else if (event === "interaction_resolved") {
    resolveInteractionUI(payload);
  } else if (event === "error") {
    if (ctx.botEl) {
      clearHeartbeat(ctx.botEl);
      finishSubagents(ctx.botEl);
      ctx.botEl.classList.replace("bot", "err");
      ctx.botEl.textContent = t("chat.error", payload.message);
    }
    renderWritableReceipts(payload);
    setGoalBannerNote(ctx.banner, t("chat.error", payload.message));
  }
}

// goal 横幅：落在对话流里的一块状态条（objective + status + 预算进度），随 goal_start/done 更新。
function renderGoalBanner() {
  const div = document.createElement("div");
  div.className = "goal-banner running";
  const title = document.createElement("div");
  title.className = "goal-banner-title";
  title.textContent = t("goal.banner.title");
  const obj = document.createElement("div");
  obj.className = "goal-banner-obj";
  const meta = document.createElement("div");
  meta.className = "goal-banner-meta";
  div.appendChild(title);
  div.appendChild(obj);
  div.appendChild(meta);
  div._obj = obj;
  div._meta = meta;
  const log = $("#chat-log");
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}

function updateGoalBanner(banner, g) {
  if (!banner || !g) return;
  banner._obj.textContent = g.objective || "";
  banner._meta.textContent = `${goalStatusLabel(g.status)} · ${goalBudgetSummary(g)}`;
}

function setGoalBannerNote(banner, text) {
  if (!banner) return;
  banner.classList.remove("running");
  banner._meta.textContent = text;
}

function finalizeGoalBanner(banner, payload) {
  if (!banner) return;
  banner.classList.remove("running");
  banner.classList.add("done");
  if (payload.status) banner.classList.add(`goal-${payload.status}`);
  banner._meta.textContent = `${goalStatusLabel(payload.status)} · ${payload.summary || ""}`;
}
