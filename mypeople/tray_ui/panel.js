const $ = (q) => document.querySelector(q);
const tabs = document.querySelectorAll(".tabs button"),
  menu = $(".options");
const memberList = $("#members .scroll"),
  rows = $("#rows"),
  list = $("#duty .scroll");
const channel = $("select"),
  query = $("input"),
  filter = $(".filter");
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
  mode: "全部通知",
  contacts: [],
  channels: [],
  skill_versions: [],
  me: "",
  engine: "",
};
let expanded = null,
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
const elapsed = () =>
  list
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
function detail(turns) {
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
          "自动答复 · 用时 " + duration(t.events.at(-1)[0] - t.events[0][0]),
        ),
        node("div", "", t.reply),
      );
  }
  return box;
}
function duty() {
  const pos = list.scrollTop;
  const frag = document.createDocumentFragment();
  const threads = [...current.threads].sort(
    (a, b) => b.at(-1).id - a.at(-1).id,
  );
  const active = threads.filter((t) => !t.at(-1).done),
    finished = threads.filter((t) => t.at(-1).done).slice(0,100);
  $(".tabs em").textContent = active.length || "";
  if (!threads.length) frag.append(node("div", "empty", "暂无收到的提问"));
  for (const group of [active, finished]) {
    if (!group.length) continue;
    const heading = node(
      "div",
      "line",
      group === active ? "调查中 · " + group.length : "最近记录",
    );
    const replies = group.filter((t) => t.at(-1).reply).length;
    heading.append(
      node(
        "span",
        "push",
        group === active
          ? "已用时"
          : replies + " 已回复 · " + (group.length - replies) + " 未回复",
      ),
    );
    frag.append(heading);
    for (const turns of group) {
      const t = turns.at(-1),
        id = turns[0].id,
        name = names.get(t.sender) || t.sender;
      const item = node("button", "item"),
        row = node("div", "row"),
        clock = node("small", "push");
      if (t.done) {
        const at = t.events.at(-1)[0],
          date = new Date(at * 1000);
        clock.textContent =
          (date.toDateString() === new Date().toDateString()
            ? ""
            : date.getMonth() + 1 + "/" + date.getDate() + " ") + time(at);
      } else clock.dataset.start = t.events[0][0];
      row.append(
        avatar(name, t.sender),
        node("b", "", name),
        node(
          "small",
          "",
          t.channel + (t.number > 1 ? " · 第 " + t.number + " 轮" : ""),
        ),
        clock,
        node("small", "", expanded === id ? "⌃" : "⌄"),
      );
      item.title = "@" + t.sender + " · " + t.channel;
      const status = node(
        "div",
        "state " + (t.done ? (t.reply ? "ok" : "err") : ""),
      );
      status.append(
        t.done ? node("span", "", t.reply ? "✓" : "!") : node("span", "spin"),
        node(
          "span",
          "",
          (t.state === "failed" ? "未答复 · " : "") + t.events.at(-1)[1],
        ),
      );
      item.append(
        row,
        node("p", "", (t.image ? "[图片] " : "") + t.question),
        status,
      );
      if (expanded === id) item.append(detail(turns));
      item.setAttribute("aria-expanded", expanded === id);
      item.onclick = () => {
        expanded = expanded === id ? null : id;
        duty();
        const selected = list.querySelector("[aria-expanded=true]");
        if (selected) selected.scrollIntoView({ block: "nearest" });
      };
      frag.append(item);
    }
  }
  list.replaceChildren(frag);
  list.scrollTop = pos;
  elapsed();
}
function render() {
  const start = Math.max(0, Math.floor(memberList.scrollTop / 57) - 2);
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
        : !current.channels.length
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
    const versions =
      (m.skill_versions || []).map((v) => v || "未上报").join(", ") || "未上报";
    row.append(
      avatar(m.name, m.handle),
      identity,
      status,
      node("small", "version", versions),
    );
    rows.append(row);
  }
}
function search(resetScroll = true) {
  const term = query.value.trim().toLowerCase().replace(/^@/, "");
  const all = current.contacts.filter((m) =>
    m.channels.includes(channel.value),
  );
  if (channel.value)
    all.push({
      handle: current.me,
      name: "我",
      online: current.online || null,
      skill_versions: current.skill_versions,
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
memberList.onscroll = render;
function footer() {
  $("#engine").textContent = $("#members").hidden
    ? [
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
        .join(" · ")
    : "在线指设备已连接 Hub";
  $("#mode").textContent = current.mode + "  ⌃";
  for (const b of menu.querySelectorAll("button"))
    b.setAttribute("aria-pressed", b.textContent === current.mode);
}
tabs.forEach(
  (tab, i) =>
    (tab.onclick = () => {
      tabs.forEach((b) => b.setAttribute("aria-pressed", b === tab));
      $("#members").hidden = !i;
      $("#duty").hidden = !!i;
      footer();
      if (i) render();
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
  const { directory, ...data } = update;
  Object.assign(current, data);
  if (directory !== undefined) {
    stale = !directory;
    if (directory) {
      loaded = true;
      const previous = channel.value;
      Object.assign(current, directory);
      names.clear();
      for (const m of current.contacts) names.set(m.handle, m.name);
      channel.replaceChildren(...current.channels.map((c) => new Option(c, c)));
      if (current.channels.includes(previous)) channel.value = previous;
      else if (current.channels.includes("工作")) channel.value = "工作";
    }
  }
  $("#connection").classList.toggle("off", !current.online);
  $("#status").textContent = current.online ? "值守中" : "重连中";
  if (directory !== undefined || "online" in data) search(false);
  if (directory || data.threads) duty();
  footer();
};
if (windows)
  window.chrome.webview.addEventListener("message", (e) =>
    window.receive(e.data),
  );
else send("ready");
