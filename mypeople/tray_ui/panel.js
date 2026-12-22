const $ = (q) => document.querySelector(q);
const tabs = document.querySelectorAll(".tabs button"),
  menu = $(".options");
const memberList = $("#members .scroll"),
  rows = $("#rows"),
  list = $("#duty .scroll"),
  records = $("#records"),
  sentList = $("#sent .scroll"),
  sentRecords = $("#sent-records");
const channel = $("select"),
  query = $("input"),
  filter = $(".filter");
const direct = "\u0001";
const windows = !!window.chrome?.webview;
document.body.classList.toggle("win", windows);
const send = (value) =>
  windows
    ? window.chrome.webview.postMessage(value)
    : window.webkit.messageHandlers.tray.postMessage(value);
const node = (tag, cls = "", text = "") => {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  return el;
};
const current = {
  threads: [],
  sent: [],
  mode: "全部通知",
  contacts: [],
  channels: [],
  me: "",
  engine: "",
};
let expanded = null,
  expandedSent = null,
  openGroups = new Set(),
  openSentGroups = new Set(),
  only = false,
  shown = [],
  stale = false,
  loaded = false;
const names = new Map();
const time = (at) =>
  new Date(at * 1000).toLocaleTimeString("zh-CN", {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
  });
const duration = (seconds) =>
  [Math.floor(seconds / 60), seconds % 60]
    .map((n) => String(n).padStart(2, "0"))
    .join(":");
const turnSeconds = (t) =>
  Math.max(0, t.events.at(-1)[0] - (t.started ?? t.events[0][0]));
const elapsed = () =>
  document
    .querySelectorAll("[data-start]")
    .forEach(
      (el) =>
        (el.textContent = duration(
          Math.max(0, Math.floor(Date.now() / 1000) - Number(el.dataset.start)),
        )),
    );
setInterval(elapsed, 1000);
function avatar(name, id) {
  return node(
    "span",
    "avatar" + (id.charCodeAt(0) % 2 ? " alt" : ""),
    Array.from(name)[0],
  );
}
const SENT_FAIL_STATES = new Set(["failed", "declined", "skipped"]);
const SENT_OK_STATES = new Set(["answered", "clarified"]);
function copyText(text, btn) {
  const show = (ok) => {
    const prev = btn.textContent;
    btn.textContent = ok ? "已复制" : "复制失败";
    btn.disabled = true;
    setTimeout(() => {
      btn.textContent = prev;
      btn.disabled = false;
    }, 1500);
  };
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    navigator.clipboard
      .writeText(text)
      .then(() => show(true))
      .catch(() => show(false));
    return;
  }
  show(fallbackCopy(text));
}
function fallbackCopy(text) {
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.append(area);
  area.focus();
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {}
  area.remove();
  return ok;
}
function makeTag(kind) {
  const isInform = kind === "inform";
  return node("span", "tag " + (isInform ? "inform" : "ask"), isInform ? "告知" : "提问");
}
function makeAction(label, cls, handler) {
  const btn = node("button", "act" + (cls ? " " + cls : ""), label);
  btn.onclick = (e) => {
    e.stopPropagation();
    handler(btn);
  };
  return btn;
}
function buildActions(turns, outgoing = false) {
  const last = turns.at(-1);
  const actions = node("div", "actions");
  if (!outgoing && last.kind === "inform") {
    actions.append(makeAction("复制内容", "", (b) => copyText(last.question, b)));
    if (last.unread)
      actions.append(makeAction("标记已读", "primary", () => send("read:" + last.id)));
  } else if (outgoing && last.kind === "inform") {
    actions.append(makeAction("复制内容", "", (b) => copyText(last.question, b)));
  } else if (last.reply) {
    actions.append(makeAction("复制答复", "", (b) => copyText(last.reply, b)));
    if (outgoing && SENT_OK_STATES.has(last.state)) {
      const name = names.get(last.recipient) || last.recipient;
      const snippet = last.reply.replace(/\s+/g, " ").slice(0, 60);
      const prompt = "继续追问 " + name + "（刚才回复：" + snippet + (last.reply.length > 60 ? "…" : "") + "）：";
      actions.append(makeAction("复制续问", "primary", (b) => copyText(prompt, b)));
    }
  } else {
    actions.append(makeAction("复制内容", "", (b) => copyText(last.question, b)));
  }
  return actions.childElementCount ? actions : null;
}
function detail(turns, outgoing = false) {
  const box = node("div", "detail");
  for (const t of turns) {
    if (turns.length > 1)
      box.append(
        node("small", "", "第 " + t.number + " 轮"),
        node("div", "", t.question),
      );
    for (const [at, label] of t.events) {
      const line = node("div");
      line.append(node("small", "", time(at)), node("span", "", label));
      box.append(line);
    }
    if (t.reply)
      box.append(
        node(
          "small",
          "ok",
          turns.length > 1
            ? (outgoing ? "对方答复" : "自动答复") + " · 用时 " + duration(turnSeconds(t))
            : outgoing ? "对方答复" : "自动答复",
        ),
        node("div", "", t.reply),
      );
  }
  return box;
}
function formatClock(at) {
  const date = new Date(at * 1000);
  return (
    (date.toDateString() === new Date().toDateString()
      ? ""
      : date.getMonth() + 1 + "/" + date.getDate() + " ") + time(at)
  );
}
function duty() {
  const pos = list.scrollTop;
  const frag = document.createDocumentFragment();
  const threads = [...current.threads].sort(
    (a, b) => b.at(-1).id - a.at(-1).id,
  );
  const unreadInforms = threads.filter((t) => t.at(-1).kind === "inform" && t.at(-1).unread),
    active = threads.filter((t) => !t.at(-1).done),
    finished = threads.filter((t) => t.at(-1).done && !(t.at(-1).kind === "inform" && t.at(-1).unread)).slice(0, 100),
    failed = finished.filter((t) => t.at(-1).state === "failed"),
    completed = finished.filter((t) => t.at(-1).state !== "failed");
  tabs[0].querySelector("em").textContent = active.length + unreadInforms.length || "";
  const sections = [];
  if (unreadInforms.length) sections.push([unreadInforms, "待阅告知", "unread"]);
  sections.push([active, "处理中", "active"], [failed, "失败", "failed"], [completed, "已完成", "completed"]);
  for (const [group, title, key] of sections) {
    if (!group.length && key !== "active") continue;
    const toggle = key === "failed" || key === "completed";
    const heading = node(toggle ? "button" : "div", "line", title + " · " + group.length);
    frag.append(heading);
    if (key === "active") {
      if (active.length) heading.append(node("span", "push", "已用时"));
      else frag.append(node("div", "idle", "暂无进行中的调查"));
    }
    if (key === "failed") heading.classList.add("err");
    if (toggle) {
      const open = openGroups.has(key);
      heading.classList.add("summary", key);
      heading.setAttribute("aria-expanded", open);
      heading.append(node("span", "push", open ? "收起" : "展开"), node("span", "chevron"));
      heading.onclick = () => {
        if (open) openGroups.delete(key);
        else openGroups.add(key);
        duty();
        list.querySelector("." + key).focus({preventScroll: true});
      };
      if (!open) continue;
    }
    for (const turns of group) {
      const t = turns.at(-1),
        id = turns[0].id,
        name = names.get(t.sender) || t.sender;
      const item = node("button", "item" + (t.unread ? " unread" : "")),
        row = node("div", "row"),
        clock = node("small", "push");
      if (t.done) clock.textContent = formatClock(t.events.at(-1)[0]);
      else clock.dataset.start = t.started ?? t.events[0][0];
      row.append(avatar(name, t.sender));
      if (t.unread) row.append(node("span", "unread-dot"));
      row.append(
        node("b", "", name),
        makeTag(t.kind),
        node(
          "small",
          "",
          t.channel + (t.number > 1 ? " · 第 " + t.number + " 轮" : ""),
        ),
        clock,
        node("small", "chevron"),
      );
      item.title = "@" + t.sender + " · " + t.channel;
      const isInform = t.kind === "inform";
      const okState = isInform || !!t.reply;
      const status = node(
        "div",
        "state " + (t.done ? (okState ? "ok" : "err") : ""),
      );
      status.append(
        t.done ? node("span", "", isInform && t.unread ? "•" : okState ? "✓" : "!") : node("span", "spin"),
        node(
          "span",
          "",
          isInform
            ? t.unread ? "待查看" : "已阅"
            : (t.state === "failed" ? "未答复 · " : "") + t.events.at(-1)[1],
        ),
      );
      if (t.done && !isInform) {
        const total = turns.reduce((sum, turn) => sum + turnSeconds(turn), 0);
        status.append(node("span", "push total", "总耗时 " + duration(total)));
      }
      item.append(
        row,
        node("p", "", (t.image ? "[图片] " : "") + t.question),
        status,
      );
      if (expanded === id) item.append(detail(turns, false));
      item.setAttribute("aria-expanded", expanded === id);
      item.onclick = () => {
        const wasOpen = expanded === id;
        expanded = wasOpen ? null : id;
        if (wasOpen && isInform && t.unread) send("read:" + t.id);
        duty();
        const selected = list.querySelector(".item[aria-expanded=true]");
        if (selected) {
          const tail = selected.nextElementSibling?.classList.contains("actions")
            ? selected.nextElementSibling
            : selected;
          tail.scrollIntoView({ block: "nearest" });
        }
      };
      frag.append(item);
      if (expanded === id) {
        const bar = buildActions(turns, false);
        if (bar) frag.append(bar);
      }
      if (t.state === "failed" && t.failure_seq) {
        const retry = node("button", "retry", "重新调查并回复");
        retry.onclick = () => {
          retry.disabled = true;
          send("retry:" + t.id + ":" + t.failure_seq);
        };
        frag.append(retry);
      }
    }
  }
  records.replaceChildren(frag);
  list.scrollTop = pos;
  elapsed();
  fitPanel();
}
function renderSent() {
  const pos = sentList.scrollTop;
  const frag = document.createDocumentFragment();
  const threads = [...(current.sent || [])].sort(
    (a, b) => b.at(-1).id - a.at(-1).id,
  );
  const waiting = threads.filter((t) => !t.at(-1).done),
    finished = threads.filter((t) => t.at(-1).done).slice(0, 100),
    failed = finished.filter((t) => SENT_FAIL_STATES.has(t.at(-1).state)),
    completed = finished.filter((t) => !SENT_FAIL_STATES.has(t.at(-1).state));
  tabs[1].querySelector("em").textContent = waiting.length || "";
  for (const [group, title, key] of [
    [waiting, "等待中", "waiting"],
    [failed, "失败", "failed"],
    [completed, "已完成", "completed"],
  ]) {
    if (!group.length && key !== "waiting") continue;
    const toggle = key !== "waiting";
    const heading = node(toggle ? "button" : "div", "line", title + " · " + group.length);
    frag.append(heading);
    if (key === "waiting") {
      if (waiting.length) heading.append(node("span", "push", "已用时"));
      else frag.append(node("div", "idle", "暂无进行中的发出"));
    }
    if (key === "failed") heading.classList.add("err");
    if (toggle) {
      const open = openSentGroups.has(key);
      heading.classList.add("summary", key);
      heading.setAttribute("aria-expanded", open);
      heading.append(node("span", "push", open ? "收起" : "展开"), node("span", "chevron"));
      heading.onclick = () => {
        if (open) openSentGroups.delete(key);
        else openSentGroups.add(key);
        renderSent();
        sentList.querySelector("." + key).focus({preventScroll: true});
      };
      if (!open) continue;
    }
    for (const turns of group) {
      const t = turns.at(-1),
        id = turns[0].id,
        name = names.get(t.recipient) || t.recipient;
      const item = node("button", "item"),
        row = node("div", "row"),
        clock = node("small", "push");
      if (t.done) clock.textContent = formatClock(t.events.at(-1)[0]);
      else clock.dataset.start = t.started ?? t.events[0][0];
      row.append(
        avatar(name, t.recipient),
        node("b", "", name),
        makeTag(t.kind),
        node(
          "small",
          "",
          t.channel + (t.number > 1 ? " · 第 " + t.number + " 轮" : ""),
        ),
        clock,
        node("small", "chevron"),
      );
      item.title = "发给 @" + t.recipient + " · " + t.channel;
      const isInform = t.kind === "inform";
      const okState = isInform || SENT_OK_STATES.has(t.state) || !!t.reply;
      const status = node(
        "div",
        "state " + (t.done ? (okState ? "ok" : "err") : ""),
      );
      status.append(
        t.done ? node("span", "", okState ? "✓" : "!") : node("span", "spin"),
        node("span", "", t.events.at(-1)[1]),
      );
      if (t.done && !isInform) {
        const total = turns.reduce((sum, turn) => sum + turnSeconds(turn), 0);
        status.append(node("span", "push total", "总耗时 " + duration(total)));
      }
      item.append(
        row,
        node("p", "", (t.image ? "[图片] " : "") + t.question),
        status,
      );
      if (expandedSent === id) item.append(detail(turns, true));
      item.setAttribute("aria-expanded", expandedSent === id);
      item.onclick = () => {
        expandedSent = expandedSent === id ? null : id;
        renderSent();
        const selected = sentList.querySelector(".item[aria-expanded=true]");
        if (selected) {
          const tail = selected.nextElementSibling?.classList.contains("actions")
            ? selected.nextElementSibling
            : selected;
          tail.scrollIntoView({ block: "nearest" });
        }
      };
      frag.append(item);
      if (expandedSent === id) {
        const bar = buildActions(turns, true);
        if (bar) frag.append(bar);
      }
    }
  }
  sentRecords.replaceChildren(frag);
  sentList.scrollTop = pos;
  elapsed();
  fitPanel();
}
let renderedStart;
function render(scrolling = false) {
  const start = Math.max(0, Math.floor(memberList.scrollTop / 57) - 2);
  if (scrolling && start === renderedStart) return;
  renderedStart = start;
  rows.style.height = shown.length * 57 + "px";
  rows.style.paddingTop = start * 57 + "px";
  rows.replaceChildren();
  if (!shown.length) {
    const box = node(
      "div",
      "empty",
      !loaded
        ? stale
          ? "暂时无法读取成员"
          : "正在读取成员…"
        : !current.channels.length && !current.contacts.length
          ? "尚未加入频道"
          : "没有匹配的成员",
    );
    if (query.value || only) {
      const clear = node("button", "ok", "清除筛选");
      clear.onclick = reset;
      box.append(node("br"), node("br"), clear);
    }
    rows.append(box);
  }
  for (const m of shown.slice(
    start,
    start + Math.ceil(memberList.clientHeight / 57) + 5,
  )) {
    const row = node("div", "person"),
      identity = node("div", "identity"),
      status = node("small");
    identity.append(node("b", "", m.name), node("small", "", "@" + m.handle));
    row.title = m.name + " @" + m.handle;
    const on = stale ? null : m.online;
    status.append(
      node("i", "dot" + (on ? "" : " offline")),
      on == null ? "未知" : on ? "在线" : "离线",
    );
    row.append(avatar(m.name, m.handle), identity, status);
    rows.append(row);
  }
}
function search(resetScroll = true) {
  const term = query.value.trim().toLowerCase().replace(/^@/, "");
  const all = current.contacts.filter((m) =>
    !channel.value || (channel.value === direct ? m.direct : m.channels.includes(channel.value)),
  );
  if (channel.value !== direct && (current.contacts.length || current.channels.length))
    all.push({
      handle: current.me,
      name: "我",
      online: current.online || null,
    });
  const online = all.filter((m) => m.online).length;
  shown = all
    .filter(
      (m) =>
        (!only || (!stale && m.online)) &&
        (m.name + " " + m.handle).toLowerCase().includes(term),
    )
    .sort((a, b) => Number(!!b.online) - Number(!!a.online));
  $("#total").textContent = stale
    ? "未能刷新在线状态"
    : term || only
      ? shown.length + " 个结果"
      : all.length.toLocaleString() + " 人 · " + online + " 在线";
  filter.setAttribute("aria-pressed", only);
  if (resetScroll) memberList.scrollTop = 0;
  render();
}
function reset() {
  only = false;
  query.value = "";
  search();
}
channel.onchange = reset;
query.oninput = () => search();
filter.onclick = () => {
  only = !only;
  search();
};
memberList.onscroll = () => render(true);
const examples = [
  "问 Alice，昨天测完了吗？",
  "问 Alice，为何这样设计？",
  "问 Alice，见过这报错吗？",
  "问 Alice，重点测什么？",
  "把截图发给 Alice 问原因",
  "追问一下，哪个版本？",
  "问 Alice，今天做了什么？",
  "查看工作频道的答复范围",
  "看看最近谁问过我什么问题",
];
const hint = $("#engine");
function footer() {
  if ($("#members").hidden) {
    hint.textContent = [
      current.me,
      {
        agy: "Antigravity",
        codex: "Codex",
        workbuddy: "WorkBuddy",
        claude: "Claude Code",
        dsh: "DSH",
      }[current.engine] || current.engine,
    ]
      .filter(Boolean)
      .join(" · ");
  } else {
    const index = ((current.openCount || 1) - 1) % examples.length;
    hint.textContent = "在 Agent 里问「" + examples[index] + "」";
  }
  $("#mode").textContent = current.mode;
  for (const b of menu.querySelectorAll("button"))
    b.setAttribute("aria-pressed", b.textContent === current.mode);
}
tabs.forEach(
  (tab, i) =>
    (tab.onclick = () => {
      tabs.forEach((b) => b.setAttribute("aria-pressed", b === tab));
      $("#duty").hidden = i !== 0;
      $("#sent").hidden = i !== 1;
      $("#members").hidden = i !== 2;
      footer();
      fitPanel();
      if (i === 1) renderSent();
      if (i === 2) render();
    }),
);
document.onclick = (e) => {
  menu.hidden = e.target.closest("#bell,#mode") ? !menu.hidden : true;
};
menu
  .querySelectorAll("button")
  .forEach((b) => (b.onclick = () => send(b.textContent)));
document.onkeydown = (e) => {
  if (e.key === "Escape") {
    if (!menu.hidden) menu.hidden = true;
    else send("close");
  }
};
window.receive = (update) => {
  const { directory, tab, ...data } = update;
  Object.assign(current, data);
  if (tab === "duty" && $("#duty").hidden) tabs[0].click();
  if (tab === "sent") {
    const newest = [...(current.sent || [])]
      .filter((t) => t.at(-1).done)
      .sort((a, b) => b.at(-1).id - a.at(-1).id)[0];
    if (newest)
      openSentGroups.add(
        SENT_FAIL_STATES.has(newest.at(-1).state) ? "failed" : "completed",
      );
    if ($("#sent").hidden) tabs[1].click();
    else renderSent();
  }
  let namesChanged = false;
  if (directory !== undefined) {
    stale = !directory;
    if (directory) {
      loaded = true;
      const previous = channel.value;
      Object.assign(current, directory);
      namesChanged = names.size !== current.contacts.length ||
        current.contacts.some((m) => names.get(m.handle) !== m.name);
      names.clear();
      for (const m of current.contacts) names.set(m.handle, m.name);
      const options = [new Option("全部", "")];
      for (const c of current.channels) {
        const label = ["私聊", "全部"].includes(c) ? c + "（频道）" : c;
        options.push(new Option(label, c));
      }
      if (current.contacts.some((m) => m.direct))
        options.push(new Option("私聊", direct));
      channel.replaceChildren(...options);
      if (options.some((o) => o.value === previous)) channel.value = previous;
    }
  }
  $("#connection").classList.toggle("off", !current.online);
  $("#status").textContent = current.online ? "值守中" : "重连中";
  if (directory !== undefined || "online" in data) search(false);
  if (namesChanged || data.threads) duty();
  if (namesChanged || data.sent) renderSent();
  footer();
};
if (windows)
  window.chrome.webview.addEventListener("message", (e) =>
    window.receive(e.data),
  );
document.addEventListener("contextmenu", (event) => event.preventDefault());
let lastHeight;
function fitPanel() {
  let height = 586;
  if (!$("#duty").hidden)
    height = innerHeight - list.getBoundingClientRect().height + records.getBoundingClientRect().height;
  else if (!$("#sent").hidden)
    height = innerHeight - sentList.getBoundingClientRect().height + sentRecords.getBoundingClientRect().height;
  const size = Math.ceil(Math.min(586, Math.max(220, height)));
  if (size === lastHeight) return;
  lastHeight = size;
  send("height:" + size);
}
window.onresize = () => {
  if (!$("#members").hidden) render();
};
send("ready");
