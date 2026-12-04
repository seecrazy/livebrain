/* 播控大脑运营控制台前端（原生 JS，800ms 轮询，无构建链） */
"use strict";

const $ = (id) => document.getElementById(id);
let lastState = null;
const TOKEN = new URLSearchParams(location.search).get("token") || "";

/* ---------- API ---------- */
async function fetchState() {
  const res = await fetch("/api/state?token=" + encodeURIComponent(TOKEN),
                          { cache: "no-store" });
  if (!res.ok) throw new Error("state " + res.status);
  return res.json();
}

/* 控制指令的人话名（toast 用），未登记的按原样显示 */
const ACTION_LABEL = {
  takeover: "接管真人",
  rehandoff: "交回 AI",
  persona_switch: "切换人设",
  switch_product: "切换商品",
  human_ops: "人工动作",
  record_toggle: "录制控制",
  demo_schedule: "应用演示排班",
  resume: "确认恢复",
};

async function postControl(action, params = {}) {
  try {
    const res = await fetch("/api/control", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-LiveBrain-Token": TOKEN,
      },
      body: JSON.stringify({ action, params }),
    });
    const data = await res.json();
    const label = ACTION_LABEL[action] || action;
    showToast(data.ok ? "已执行：" + label
              : "指令被拒绝：" + (data.detail || data.error || "未知错误"),
              !!data.ok);
  } catch (err) {
    console.error("control error:", err);
    showToast("指令发送失败（连接异常）", false);
  }
  refresh();                      // 立即拉一次状态
}

function takeover() {
  if (confirm("确认接管？AI 将静默并切换真人画面。")) {
    postControl("takeover", { reason: "console_hotkey" });
  }
}

function applyDemoSchedule() {
  postControl("demo_schedule", {
    segments: [
      { duration_s: 25, mode: "ai", label: "AI 讲解段" },
      { duration_s: 20, mode: "human", label: "真人主推段" },
      { duration_s: 25, mode: "ai", label: "AI 返场段" },
    ],
  });
}

/* ---------- 渲染 ---------- */
const INTENT_TAG = {
  price_stock: ["fast", "价格/库存"],
  product_consult: ["mid", "咨询"],
  interact: ["interact", "互动"],
  sensitive: ["sensitive", "敏感"],
  action_request: ["action", "诱导"],
  song_request: ["mid", "点歌"],
  joke_request: ["interact", "段子"],
  noise: ["noise", "噪音"],
  injection: ["inject", "注入"],
};
const TRACK_TAG = {
  fast: ["fast", "快轨"],
  mid: ["mid", "中轨"],
  template: ["template", "模板"],
  fallback: ["fallback", "兜底"],
};

function chip(text, cls) {
  return `<span class="chip ${cls || ""}">${text}</span>`;
}

/* 渲染去抖：同一区块载荷没变就跳过重渲，避免 800ms 轮询引发的
   整屏闪烁与动画重放（值守大屏的第一美德是"安静稳定"）。 */
const _memoSig = {};
function memo(name, data, renderFn) {
  const sig = JSON.stringify(data);
  if (_memoSig[name] === sig) return;
  _memoSig[name] = sig;
  renderFn();
}

/* 流式列表增量同步：新条目从顶部滑入，旧条目原样保留
   （不整块重写 innerHTML，滚动位置与已完成动画都不受打扰）。 */
function syncStream(box, items, buildNode, emptyText) {
  const existing = box._keys || [];          // 当前 DOM 里的 key（新的在前）
  const seen = new Set();                    // 入口去重：重复 key 只留最新一条
  items = items.filter((i) => !seen.has(i.key) && seen.add(i.key));
  const incoming = items.map((i) => i.key);
  if (existing.length && existing.join() === incoming.join()) return;
  const has = new Set(existing);
  const fresh = items.filter((i) => !has.has(i.key));
  for (const node of [...box.children]) {
    if (node.dataset.k && !incoming.includes(node.dataset.k)) node.remove();
  }
  if (items.length && !existing.length) {
    const e = box.querySelector(".empty");
    if (e) e.remove();
  }
  for (let i = fresh.length - 1; i >= 0; i--) {   // 逆序插入，最新在顶
    box.insertBefore(buildNode(fresh[i]), box.firstChild);
  }
  if (!items.length && existing.length) {
    box.innerHTML = `<div class="empty">${emptyText}</div>`;
  }
  box._keys = incoming;
}

function renderTopbar(s) {
  memo("status-chips", {
    format: s.format_name || s.format, stage: s.stage_name || s.stage,
    persona: s.persona_name, mode: s.mode, sku: s.current_sku,
    llm: s.providers.llm,
  }, () => {
    $("status-chips").innerHTML = [
      chip(`<b>${escapeHtml(s.format_name || s.format || "电商带货")}</b>`, ""),
      chip(`阶段 <b>${escapeHtml(s.stage_name || s.stage)}</b>`, "stage"),
      chip(`人设 <b>${escapeHtml(s.persona_name)}</b>`, "persona"),
      chip(s.mode === "human" ? "<b>真人在场</b>" : "<b>AI 主播</b>",
           s.mode === "human" ? "mode-human" : "mode-ai"),
      chip(`品 <b>${escapeHtml(s.current_sku)}</b>`, ""),
      chip(`LLM <b>${escapeHtml(s.providers.llm)}</b>`, ""),
    ].join("");
  });
  const m = $("metric-chips");
  if (m) {
    memo("metric-chips", [s.online, s.stats.danmu_last_min,
                          s.stats.replies_last_min, s.rtmp, s.rtmp_status],
         () => {
      m.innerHTML = [
        chip(`在线 <b>${s.online}</b>`, "online"),
        chip(`弹幕/分 <b>${s.stats.danmu_last_min ?? "-"}</b>`, ""),
        chip(`回复/分 <b>${s.stats.replies_last_min ?? "-"}</b>`, ""),
        s.rtmp ? chip(`推流 <b>${s.rtmp_status === "alive" ? "✓" : "✗"}</b>`,
                      s.rtmp_status === "alive" ? "mode-ai" : "rtmp-dead") : "",
      ].join("");
    });
  }
  const recPath = $("record-path");
  const copyBtn = $("btn-copy-rec");
  if (recPath && copyBtn) {
    const rec = s.recording || {};
    if (rec.active) {
      recPath.textContent = "录制中 → " + rec.path + "（" + rec.events + " 条）";
      copyBtn.hidden = false;
    } else {
      recPath.textContent = "";
      copyBtn.hidden = true;
    }
  }
  const audit = $("audit-badge");
  audit.textContent = s.audit.verified
    ? `审计链 ✓ ${s.audit.count} 条` : `审计链 ✗ 异常`;
  audit.className = "audit" + (s.audit.verified ? "" : " bad");

  const esc = $("escalation");
  esc.hidden = !s.escalation.active;
  if (s.escalation.active) $("escalation-reason").textContent = s.escalation.reason;
}

function renderStage(s) {
  const human = s.visual_source === "human";
  $("avatar-orb").style.opacity = human ? 0.15 : 1;
  $("human-cam").hidden = !human;
  const badgeOff = s.visual_source === "human" && s.compliance.policy === "ai_content_only";
  $("ai-badge").classList.toggle("off", badgeOff);
  const speaking = s.speech.length > 0 && !s.speech[0].interrupted;
  $("avatar-orb").classList.toggle("speaking", speaking && !human);
  const sub = $("stage-sub");
  if (sub) {
    sub.textContent = human ? "真人画面 · AI 静默值守中"
      : (s.speech[0] ? s.speech[0].text : "");
  }
  $("stage-meta").textContent =
    `画面源 ${s.visual_source} · 标识策略 ${s.compliance.policy || "-"}` +
    (s.compliance.armed ? "" : " · △标识未武装");
}

function renderOps(s) {
  $("btn-takeover").disabled = s.mode === "human";
  $("btn-rehandoff").disabled = s.mode !== "human";
  $("persona-buttons").innerHTML = (s.personas || [])
    .map((p) => `<button class="btn sm" onclick="postControl('persona_switch',{persona_id:'${escapeHtml(p.id)}'})">${escapeHtml(p.name)}</button>`)
    .join(" ");
  const rec = s.recording || {};
  const btn = $("btn-record");
  if (btn) {
    btn.innerHTML = rec.active
      ? `<span class="rec-dot"></span>停止录制（${rec.events}）`
      : "录制本场";
    btn.classList.toggle("danger", !!rec.active);
  }
}

function renderFormatView(s) {
  const view = s.format_view || {};
  const legend = $("format-legend");
  const box = $("format-view");
  if (legend) legend.textContent = s.format_name || "";
  if (!box) return;
  const keys = Object.keys(view);
  box.innerHTML = keys.length
    ? keys.map((k) => `<div>${escapeHtml(k)}<b>${escapeHtml(view[k])}</b></div>`).join("")
    : '<div class="empty">—</div>';
}

function renderSpeech(s) {
  syncStream($("speech"), s.speech.map((u) => ({ ...u, key: u.ts + "|" + u.text })), (u) => {
    const [cls, name] = TRACK_TAG[u.track] || ["noise", u.track];
    const hhmmss = u.ts ? new Date(u.ts * 1000).toTimeString().slice(0, 8) : "";
    const div = document.createElement("div");
    div.className = "item fresh";
    div.dataset.k = u.key;
    div.innerHTML = `
      <div class="meta">
        <span class="tag ${cls}">${name}</span>
        <span class="origin num">${hhmmss}</span>
        <span class="origin mono">${escapeHtml(u.source)}</span>
        <span class="origin mono">${escapeHtml(u.emotion)}</span>
        ${u.interrupted ? '<span class="tag interrupted">被打断</span>' : ""}
      </div>
      <div>${escapeHtml(u.text)}</div>
      ${u.origin ? `<div class="origin">↳ ${escapeHtml(u.origin)}</div>` : ""}`;
    return div;
  }, "等待开播…");
  $("speech-stats").textContent =
    `共 ${s.stats.utterances} 条 · 打断 ${s.stats.interrupted} 次`;
}

function renderDanmu(s) {
  syncStream($("danmu"), s.danmu_feed.map((d) => ({ ...d, key: d.ts + "|" + d.text + "|" + d.user })), (d) => {
    const [cls, name] = INTENT_TAG[d.intent] || ["noise", d.intent];
    const div = document.createElement("div");
    div.className = "item fresh" + (d.quarantined ? " quarantined" : "");
    div.dataset.k = d.key;
    div.innerHTML = `
      <div class="meta">
        <span class="tag ${cls}">${d.quarantined ? "已隔离" : name}</span>
        <span class="origin">${escapeHtml(d.user)}</span>
      </div>
      <div class="text">${escapeHtml(d.text)}</div>`;
    return div;
  }, "等待弹幕…");
}

/* 告警串人话化：原始码（TYPE:detail）→ 运营能直接读懂的句子 */
const ALERT_TEXT = {
  COMPLIANCE_GATE_BLOCKED: "合规门禁未通过，开播动作被拦截",
  GIFT_THANKS_BLOCKED: "礼物感谢话术未过审，已拦截",
  FORMAT_INTENT_BLOCKED: "场景不匹配的请求已礼貌婉拒",
  FAST_TRACK_BLOCKED: "快轨回复被拦截（预算或判罚限制）",
};

function humanizeAlert(raw) {
  const s = String(raw);
  if (ALERT_TEXT[s]) return ALERT_TEXT[s];
  let m = s.match(/^platform_banned_word:(.+)$/);
  if (m) return `平台违禁词判罚：触发词「${m[1]}」，AI 已降级保守模板`;
  m = s.match(/^promise_expired:(.+)$/);
  if (m) return `承诺超时未核销（${m[1]}），请人工跟进`;
  m = s.match(/^JUDGMENT:(\w+):(.+)$/);
  if (m) return `平台判罚（${m[1]}）：${m[2].replace(/_/g, " ")}`;
  m = s.match(/^HUMAN_TAKEOVER:(.+)$/);
  if (m) return `人工接管（${m[1]}）`;
  m = s.match(/^(\w+?):(.+)$/);
  if (m) return `${m[1].replace(/_/g, " ")}：${m[2]}`;
  return s;
}

const PROMISE_TEXT = {
  link_up: (p) => "上链接",
  coupon: (p) => p.amount != null ? `发 ¥${p.amount} 券` : "发券",
  price_change: (p) => p.price != null ? `改价 ¥${p.price}` : "改价",
};

function renderLists(s) {
  $("promises").innerHTML = s.promises.length
    ? s.promises.map((p) => {
        const desc = (PROMISE_TEXT[p.action] || ((q) => q.action))(p.params || {});
        const status = { pending: "待核销", fulfilled: "已核销", expired: "已超时" }[p.status] || p.status;
        return `<div class="item">
        <div class="meta">
          <span class="tag ${p.status === "fulfilled" ? "mid" : "fallback"}">${status}</span>
          ${p.status === "pending" ? `<span class="tag ${p.remain_s <= 10 ? "interrupted" : "noise"}">${p.remain_s}s 内</span>` : ""}
          ${p.failures ? `<span class="tag interrupted">重试 ${p.failures}</span>` : ""}
        </div>
        <div>${desc} · ${escapeHtml(p.id)}</div>
      </div>`;
      }).join("")
    : '<div class="empty">暂无</div>';

  const alerts = [
    ...s.judgments.map((j) => ({ text: humanizeAlert(j.reason || ""), warn: true })),
    ...s.alerts.map((a) => ({ text: humanizeAlert(a), warn: /expired|error|blocked/i.test(a) })),
  ].slice(-8);
  $("alerts").innerHTML = alerts.length
    ? alerts.map((a) => `<div class="item${a.warn ? " item-alert" : ""}"><div title="${escapeHtml(a.text)}">${escapeHtml(a.text)}</div></div>`).join("")
    : '<div class="empty">一切正常</div>';

  $("runtime-stats").innerHTML = [
    ["话术总数", s.stats.utterances],
    ["注入隔离", s.audit.quarantined],
    ["生成拦截", s.audit.generation_rejected],
    ["承诺拦截", s.audit.promise_blocks],
    ["LLM 切换", s.providers.llm_switches],
    ["审计条目", s.audit.count],
    ["排班段", s.mixed.segments.length ? `${s.mixed.pos + 1}/${s.mixed.segments.length}` : "未启用"],
    ["排班模式", s.mixed.segments.length ? s.mixed.current_mode : "-"],
  ].map(([k, v]) => {
    const numeric = typeof v === "number" || /^\d+\/\d+$/.test(v);
    return `<div>${k}<b class="${numeric ? "" : "muted"}">${escapeHtml(v)}</b></div>`;
  }).join("");
}

function copyRecordPath() {
  const rec = (lastState && lastState.recording) || {};
  if (rec.path && navigator.clipboard) {
    navigator.clipboard.writeText(rec.path);
    showToast("已复制：" + rec.path);
  }
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

function render(s) {
  lastState = s;
  renderTopbar(s);
  memo("stage", [s.visual_source, s.compliance, s.speech[0] && s.speech[0].text,
                 s.speech.length > 0 && !s.speech[0].interrupted],
       () => renderStage(s));
  memo("ops", [s.mode, s.personas, s.recording], () => renderOps(s));
  renderSpeech(s);
  renderDanmu(s);
  memo("lists", [s.promises, s.judgments, s.alerts, s.stats.utterances,
                 s.stats.interrupted, s.audit, s.providers.llm_switches, s.mixed],
       () => renderLists(s));
  memo("format-view", [s.format_name, s.format_view], () => renderFormatView(s));
}

async function refresh() {
  try {
    render(await fetchState());
  } catch (err) {
    console.error("refresh error:", err);
  }
}

/* 快捷键：T=接管 R=交回（带修饰键的组合留给浏览器/系统快捷键，避免误触） */
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { closeSetup(); return; }   // 抽屉内输入时也可关
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") return;
  if (e.key === "t" || e.key === "T") takeover();
  if ((e.key === "r" || e.key === "R") && lastState && lastState.mode === "human") {
    postControl("rehandoff");
  }
});

/* ---------- 开播设置抽屉（零参数启动，一切在页面上配）---------- */
const FORMAT_DESC = {
  ecommerce: "商品讲解 / 快轨价格 / 逼单原子，内置演示商品",
  chat: "话题库冷场自动接续，礼物感谢陪伴风",
  music: "点歌入队 + 版权白名单（未授权婉拒）",
  standup: "段子库轮转，被打断的段子回炉重讲",
  crosstalk: "A 逗哏 / B 捧哏对词轮转",
};
let setupTpl = "";        // 当前 textarea 里的模板串（未被用户改过时随场景切换）
let setupTemplates = {};  // 服务端下发的各场景模板

function setDrawer(open) {
  $("drawer-mask").hidden = !open;
  $("setup-drawer").hidden = !open;
}

function closeSetup() {
  if (!$("setup-drawer").hidden) setDrawer(false);
}

async function openSetup() {
  setDrawer(true);
  const errBox = $("su-err");
  errBox.hidden = true;
  try {
    const res = await fetch("/api/setup?token=" + encodeURIComponent(TOKEN),
                            { cache: "no-store" });
    if (!res.ok) throw new Error("setup " + res.status);
    fillSetup(await res.json());
  } catch (err) {
    errBox.textContent = "配置读取失败（连接异常）";
    errBox.hidden = false;
  }
}

function fillSetup(view) {
  const cur = view.current || {};
  setupTemplates = view.templates || {};
  const sel = $("su-format");
  sel.innerHTML = (view.formats || []).map((f) =>
    `<option value="${escapeHtml(f.id)}">${escapeHtml(f.name)}</option>`).join("");
  sel.value = cur.format_id || "ecommerce";
  $("su-format-desc").textContent = FORMAT_DESC[sel.value] || "";
  const data = cur.data && Object.keys(cur.data).length
    ? JSON.stringify(cur.data, null, 2)
    : JSON.stringify(setupTemplates[sel.value] || {}, null, 2);
  const box = $("su-data");
  box.value = data;
  setupTpl = data;
  const llm = cur.llm || {};
  $("su-llm-on").checked = !!llm.enabled;
  $("su-llm-url").value = llm.base_url || "";
  $("su-llm-model").value = llm.model || "";
  $("su-llm-key").value = "";
  $("su-llm-key").placeholder = llm.has_key ? "已保存（留空保持不变）" : "API Key（仅保存在本机）";
  $("su-rtmp").value = cur.rtmp || "";
}

$("su-format")?.addEventListener("change", () => {
  const fid = $("su-format").value;
  $("su-format-desc").textContent = FORMAT_DESC[fid] || "";
  const box = $("su-data");
  if (box.value === setupTpl) {                       // 用户没改过才跟场景换模板
    const next = JSON.stringify(setupTemplates[fid] || {}, null, 2);
    box.value = next;
    setupTpl = next;
  }
});
$("su-data")?.addEventListener("input", () => {
  $("su-data-err").hidden = true;                     // 一改就把上次的校验错收掉
});

async function applySetup() {
  const dataErr = $("su-data-err");
  const errBox = $("su-err");
  dataErr.hidden = true;
  errBox.hidden = true;
  let data = $("su-data").value.trim();
  if (data && data === setupTpl.trim()) data = "";    // 模板原样未改 = 不提交内容
  if (data) {
    try { JSON.parse(data); }
    catch (err) {
      dataErr.textContent = "JSON 语法错误：" + err.message;
      dataErr.hidden = false;
      return;
    }
  }
  const btn = $("su-apply");
  btn.disabled = true;
  btn.textContent = "应用中…";
  try {
    const res = await fetch("/api/setup", {
      method: "POST",
      headers: { "Content-Type": "application/json",
                 "X-LiveBrain-Token": TOKEN },
      body: JSON.stringify({
        format_id: $("su-format").value,
        data: data || null,
        rtmp: $("su-rtmp").value.trim(),
        llm: {
          enabled: $("su-llm-on").checked,
          base_url: $("su-llm-url").value.trim(),
          model: $("su-llm-model").value.trim(),
          api_key: $("su-llm-key").value,             // 留空=服务端保持上次
        },
      }),
    });
    const result = await res.json();
    if (result.ok) {
      showToast(result.detail || "配置已应用");
      closeSetup();
      refresh();
    } else {
      errBox.textContent = result.detail || result.error || "未知错误";
      errBox.hidden = false;
    }
  } catch (err) {
    errBox.textContent = "应用失败（连接异常）";
    errBox.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = "应用并重启编排";
  }
}

/* 连接与心跳监测（批1 可靠性） */
let failCount = 0;
async function guardedRefresh() {
  try {
    await refresh();
    failCount = 0;
    $("disconnect").hidden = true;
    const hb = lastState && lastState.heartbeat;
    if (hb && hb.age_s > 3) {
      $("disconnect").hidden = false;
      $("disconnect").textContent = "✕ 编排器心跳超时（" + hb.age_s.toFixed(1) + "s）—— 检查运行日志";
    }
  } catch (err) {
    failCount += 1;
    if (failCount >= 2) $("disconnect").hidden = false;
  }
}

/* toast（批2 易用性） */
function showToast(text, ok = true) {
  let host = $("toast-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "toast-host";
    document.body.appendChild(host);
  }
  const item = document.createElement("div");
  item.className = "toast" + (ok ? "" : " toast-bad");
  item.textContent = text;
  host.appendChild(item);
  setTimeout(() => item.remove(), 2600);
}

refresh();
setInterval(guardedRefresh, 800);
