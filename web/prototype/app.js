{
const NAMES = { schwab: "Schwab", ibkr: "IBKR", tastytrade: "tastytrade", alpaca: "Alpaca", tradier: "Tradier" };
const STEPS = [["start", "Your bot"], ["found", "Findings"], ["check", "Orders"], ["new-bot", "New bot"]];
const GROUPS = [["place", "Send an order"], ["replace", "Change an order"], ["cancel", "Cancel an order"], ["order_build", "Build an order"],
  ["orders_read", "Check an order"], ["reads", "Read prices or positions"], ["stream", "Live updates"], ["auth", "Sign in"]];
const MAX_BYTES = 2_000_000;
const $ = s => document.querySelector(s), view = $("#view");
const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
const inline = s => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
  .replace(/\[([^\]]+)\]\((https:[^)\s]+)\)/g, '<a href="$2">$1</a>');
const md = s => { const [head, ...rest] = s.split("\n");
  return inline(head) + (rest.length ? `<ul>${rest.map(r => `<li>${inline(r.replace(/^- /, ""))}</li>`).join("")}</ul>` : ""); };

// bot: what is being migrated. The person's own code stays in memory only and is gone on reload.
let bot = null, tab = "port", sayTimer;
const KEY = "bot-migration-review-v1";
let saved = {};
try { saved = JSON.parse(localStorage.getItem(KEY)) || {}; } catch {}
const review = () => { const obj = v => v && typeof v === "object" && !Array.isArray(v) ? v : {};
  const r = saved[bot.sample.id] = obj(saved[bot.sample.id]); r.ok = obj(r.ok); r.answers = obj(r.answers); return r; };
const keep = () => { try { saved.last = bot?.sample?.id; localStorage.setItem(KEY, JSON.stringify(saved)); } catch {} };

function say(text) { $("#say").textContent = text; clearTimeout(sayTimer); sayTimer = setTimeout(() => $("#say").textContent = "", 2600); }
function openSample(id) {
  const s = SAMPLES.find(x => x.id === id);
  bot = { sample: s, scan: scanFiles([{ name: s.file, text: s.source }]) }; keep();
}
function openOwn(files) { bot = { sample: null, files, scan: scanFiles(files) }; keep(); go("found"); }
async function readFiles(list) {
  const picked = [...list].filter(f => /\.(py|pyw|ipynb)$/.test(f.name));
  if (!picked.length) return say("Choose Python files (.py) or notebooks (.ipynb)");
  if (picked.reduce((n, f) => n + f.size, 0) > MAX_BYTES) return say("That's over 2 MB. Leave out data files and try again.");
  openOwn(await Promise.all(picked.map(async f => ({ name: f.webkitRelativePath || f.name, text: await f.text() }))));
}
async function copy(text, done) {
  try { await navigator.clipboard.writeText(text); say(done); } catch { say("Couldn't copy. Select the text instead."); }
}
function status() {
  const s = bot.sample, r = review();
  const ok = s.changes.filter((_, i) => r.ok[i]).length, answered = s.questions.filter((_, i) => r.answers[i]?.pick).length;
  const other = s.questions.filter((_, i) => r.answers[i]?.pick === "other").length;
  return { ok, answered, other, left: s.changes.length - ok + s.questions.length - answered };
}

const hits = list => list.map(h => `<div class="hit"><span>${esc(h.file)}:${h.line}</span><code>${esc(h.code)}</code></div>`).join("");

const VIEWS = {
  start: () => `<section class="band dark two"><div><h1>Bring your trading bot to Public</h1>
    <p>Works with bots for Schwab, IBKR, tastytrade, Alpaca and Tradier. You see every order side by side before you get the new bot, and nothing trades until you turn it on.</p>
    <p class="soft">You don't need to share a password or API key. We hide the ones we spot in your code, but we can miss some, so remove them first.</p></div>
    <div class="drop" id="drop"><h2>Add your bot</h2><p class="soft">Drop Python files here. In this prototype they stay in your browser.</p>
    <div class="row"><button data-do="pick">Choose files</button><input type="file" id="file" multiple accept=".py,.pyw,.ipynb" hidden></div>
    <p style="margin-top:18px"><label for="paste" style="min-height:0">Or paste the code</label><textarea id="paste" rows="5" spellcheck="false"></textarea></p>
    <button class="plain" data-do="paste" style="background:none;color:#fafafa;border-color:#6b7276">Scan pasted code</button></div></section>
    <section class="band"><h2>Or try a sample</h2><p class="soft">Each one shows a full migration, from the old bot to the new one.</p>
    <div class="samples">${SAMPLES.map(s => `<button data-sample="${s.id}"><b>${NAMES[s.id]}</b><span>${esc(s.title)}</span></button>`).join("")}</div></section>`,

  found() {
    const { scan, sample } = bot, broker = scan.detected[0];
    const n = c => new Set(scan.detected.flatMap(b => (scan.found[b][c] || []).map(h => h.file + ":" + h.line))).size;
    const names = scan.detected.map(b => NAMES[b]).join(" and ");
    const title = !broker ? "We couldn't tell which broker this uses" : `This is ${/^(I|A)/.test(names) ? "an" : "a"} ${names} bot`;
    return `<section class="band dark"><h1>${title}</h1>${sample ? `<p class="soft">Sample: ${esc(sample.file)}</p>` : ""}
      <p>${broker ? `We read ${plural(scan.lines, "line")} in ${plural(scan.files, "file")} and found the lines that talk to the broker. This is a text search, so it can miss some.`
        : "Add every file that talks to your broker, including your own helper files. We look for Schwab, IBKR, tastytrade, Alpaca and Tradier."}</p>
      ${broker ? `<dl class="nums">${[["place", "send an order"], ["replace", "change an order"], ["cancel", "cancel an order"], ["order_build", "build an order"]]
        .map(([c, t]) => `<div><dt>${n(c) === 1 ? "Line that may" : "Lines that may"} ${t}</dt><dd>${n(c)}</dd></div>`).join("")}</dl>` : ""}
      <div class="row" style="margin-top:26px">${broker ? `<a class="btn" href="#check">${sample ? "Check the orders" : "Move this bot"}</a>` : ""}<a href="#start">Start over</a></div></section>
      <section class="band two top"><div>${scan.secrets.length ? `<h2 class="warn">Your code has what looks like a password or key</h2><p>We hid it here. Replace it with a new one at your broker, and keep keys out of your code.</p>${hits(scan.secrets)}<br>` : ""}
      <h2>What works differently on Public</h2>${scan.headsUp.length ? `<ul class="list">${scan.headsUp.map(h => `<li><h3>${h.title}</h3>${h.text}<br><small>${esc(h.at[0].file)}:${h.at[0].line}${h.at.length > 1 ? ` and ${h.at.length - 1} more` : ""}</small></li>`).join("")}</ul>`
        : "<p>Nothing on our short list came up. This search can miss things, so check every order in the migration.</p>"}</div>
      <div><h2>Lines that talk to the broker</h2>${scan.detected.flatMap(b => GROUPS.filter(([c]) => scan.found[b][c]).map(([c, t]) =>
        `<details ${c === "place" ? "open" : ""}><summary>${t}${scan.detected.length > 1 ? `, ${NAMES[b]}` : ""} (${scan.found[b][c].length})</summary>${hits(scan.found[b][c])}</details>`)).join("") || '<p class="soft">None found.</p>'}</div></section>`;
  },

  check() {
    if (!bot.sample) return handoff();
    const s = bot.sample, r = review();
    return `<section class="band dark"><h1>Check that each order still means the same thing</h1>
      <p>These are the orders in your ${NAMES[s.id]} bot and what the new bot sends to Public.</p>
      <p class="soft">This sample was recorded on ${s.recorded}, so its dates count from that day.</p>
      <h2>Read this first</h2><ul class="list">${s.first.map(x => `<li>${md(x)}</li>`).join("")}</ul></section>
      <section class="band"><h2>Orders</h2>${s.orders.map(o => `<article class="order"><div><small>Old bot</small>${md(o.from)}</div><div><small>New bot</small>${md(o.to)}</div>${o.test ? `<div class="t">Test: ${md(o.test)}</div>` : ""}</article>`).join("")}
      ${s.kept.length ? `<h2 style="margin-top:32px">Risks your old bot already had</h2><p class="soft">The new bot keeps these.</p><ul class="list">${s.kept.map(x => `<li>${md(x)}</li>`).join("")}</ul>` : ""}
      ${s.refused.length ? `<details style="margin-top:20px"><summary>Not moved, or not confirmed (${s.refused.length})</summary><ul>${s.refused.map(x => `<li>${md(x)}</li>`).join("")}</ul></details>` : ""}</section>
      <section class="band two top" style="padding-top:0"><div><h2>Your decisions</h2><p class="soft">The new bot already uses the assumption in each question.</p>
      <div class="list">${s.questions.map((q, i) => { const a = r.answers[i] || {}; return `<fieldset class="q" style="border-top:1px solid var(--line);padding:14px 0"><legend style="float:left;width:100%">${md(q)}</legend><div style="clear:both" class="choices">
        <label><input type="radio" id="q${i}a" name="q${i}" value="keep" ${a.pick === "keep" ? "checked" : ""}>Keep as built</label>
        <label><input type="radio" id="q${i}b" name="q${i}" value="other" ${a.pick === "other" ? "checked" : ""}>Do something else</label></div>
        <textarea class="note" id="n${i}" data-note="${i}" rows="2" aria-label="What should it do instead?" placeholder="What should it do instead?" ${a.pick === "other" ? "" : "hidden"}>${esc(a.note || "")}</textarea></fieldset>`; }).join("")}</div></div>
      <div><h2>Changes to accept</h2><p class="soft">Tick each one you're OK with.</p>
      <ul class="list">${s.changes.map((c, i) => `<li><label><input type="checkbox" id="c${i}" data-ok="${i}" ${r.ok[i] ? "checked" : ""}><span>${md(c)}</span></label></li>`).join("")}</ul></div></section>
      <div class="band sticky row"><span id="left"></span><a class="btn" href="#new-bot" style="margin-left:auto">See the new bot</a></div>`;
  },

  "new-bot"() {
    if (!bot.sample) return handoff();
    const s = bot.sample, st = status(), ready = !st.left && !st.other;
    const why = st.left ? `${plural(st.left, "item")} left to review before you can copy it.` : `You asked for ${plural(st.other, "change")}. The bot needs another pass before you can copy it.`;
    return `<section class="band dark"><h1>${ready ? "Your new bot is ready to try without real orders" : "Your new bot is built, but not cleared yet"}</h1>
      <p>We ran it against simulated prices with real orders blocked. That shows what it sends, not how it will do in a live market.</p>
      <dl class="nums"><div><dt>Real orders sent</dt><dd>${s.verify.reduce((n, v) => n + v.writes, 0)}</dd></div><div><dt>Simulated orders in the fullest run</dt><dd>${Math.max(...s.verify.map(v => v.orders))}</dd></div><div><dt>Order tests passed</dt><dd>${s.tests}</dd></div><div><dt>Changes you accepted</dt><dd>${st.ok}/${s.changes.length}</dd></div></dl>
      <div class="row" style="margin-top:26px"><button data-do="copybot" ${ready ? "" : "disabled"}>Copy the new bot</button>${ready ? "" : `<span>${why} <a href="#check">Go to review</a></span>`}</div></section>
      <section class="band two top"><div><h2>Before you go live</h2><p class="soft">Going live is your decision. These steps run on your own computer.</p><ol><li style="margin-bottom:10px">Save the new bot as <code>${esc(s.portFile)}</code>, then install the kit: <code>${esc(INSTALL)}</code></li>${s.golive.map(g => `<li style="margin-bottom:10px">${md(g)}</li>`).join("")}</ol></div>
      <div><h2>Safety check</h2><ul class="list">${s.verify.map(v => `<li><b>Passed</b> <code>${esc(v.script)}</code><br><small>${plural(v.preflights, "order check")}, ${plural(v.orders, "simulated order")}, ${v.writes} sent to Public. ${v.reach}</small></li>`).join("")}</ul>
      ${st.other ? `<h2>Changes you asked for</h2><ul class="list">${s.questions.map((q, i) => review().answers[i]?.pick === "other" ? `<li>${inline(q.split("\n")[0].match(/\*\*(.+?)\*\*/)?.[1] || q.split(". ")[0])}<br><small>${esc(review().answers[i].note || "No details yet")}</small></li>` : "").join("")}</ul>` : ""}</div></section>
      <section class="band" style="padding-top:0"><div class="row tabs" style="margin-bottom:12px"><button data-tab="port" aria-pressed="${tab === "port"}">New: ${esc(s.portFile)}</button><button data-tab="source" aria-pressed="${tab === "source"}">Old: ${esc(s.file)}</button></div>
      <pre tabindex="0" aria-label="Code">${esc(s[tab])}</pre></section>`;
  },
};

const INSTALL = `pip install "public-bot-migrate @ git+https://github.com/mjf1288/public-bot-migrate@0e8f19e"`;
const SETUP = `git clone -b feat/migration-skill https://github.com/mjf1288/public-bot-migrate
cd public-bot-migrate
python3 -m venv .venv
.venv/bin/pip install -e . pytest
claude`;
const ASK = `/migrate-bot-to-public ~/path/to/my_bot.py
Put the new bot in a new folder next to mine. The kit is already installed in this folder's .venv, so use that.`;
function handoff() {
  if (!bot.scan.detected.length) return VIEWS.found();
  return `<section class="band dark"><h1>Finish this one with Claude Code</h1>
    <p>The prototype can scan your own bot but not rewrite it. The migration skill does the rewrite on your computer today. In the finished product, this step runs here.</p></section>
    <section class="band two top"><div><h2>Set it up once</h2><p class="soft">You need Python 3.10 or later, Git and Claude Code, on macOS or Linux.</p><pre class="cmd">${esc(SETUP)}</pre><br><button data-do="copysetup">Copy setup</button></div>
    <div><h2>Then ask for the migration</h2><p class="soft">Change the path to your bot's file or folder. Remove any passwords or keys from it first.</p><pre class="cmd">${esc(ASK)}</pre><br><button data-do="copyask">Copy request</button></div></section>
    <section class="band" style="padding-top:0"><h2>See how it ends</h2><p>Open a sample to see the order review and the finished bot.</p><a class="btn" href="#start">Choose a sample</a></section>`;
}

function go(name) { if (location.hash === "#" + name) draw(); else location.hash = name; }
function draw(focus = true) {
  let name = location.hash.slice(1);
  if (!VIEWS[name] || (!bot && name !== "start")) name = "start";
  const blocked = bot && !bot.scan.detected.length;
  $("#steps").innerHTML = STEPS.map(([id, t], i) => `<a href="#${id}" ${id === name ? 'aria-current="step"' : ""} ${i && (!bot || (blocked && i > 1) || (!bot.sample && i > 2)) ? 'aria-disabled="true" tabindex="-1"' : ""}>${t}</a>`).join("");
  view.innerHTML = VIEWS[name]();
  if (name === "check") left();
  if (focus) { scrollTo(0, 0); view.focus({ preventScroll: true }); }
}
function left() {
  const el = $("#left"); if (!el) return;
  const st = status();
  el.textContent = st.left ? `${plural(st.left, "item")} left to review` : st.other ? `All reviewed. You asked for ${plural(st.other, "change")}.` : "All reviewed";
}

document.addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.sample) { openSample(b.dataset.sample); tab = "port"; return go("found"); }
  if (b.dataset.tab) { tab = b.dataset.tab; const y = scrollY; draw(false); scrollTo(0, y); return $(`[data-tab=${tab}]`).focus({ preventScroll: true }); }
  const act = { pick: () => $("#file").click(),
    paste: () => { const text = $("#paste").value; text.trim() ? openOwn([{ name: "pasted.py", text }]) : say("Paste some code first"); },
    copybot: () => copy(bot.sample.port, "New bot copied"), copysetup: () => copy(SETUP, "Setup copied"), copyask: () => copy(ASK, "Request copied") }[b.dataset.do];
  act?.();
});
document.addEventListener("change", e => {
  const t = e.target;
  if (t.id === "file") { const files = [...t.files]; t.value = ""; return readFiles(files); }
  if (t.dataset.ok) review().ok[t.dataset.ok] = t.checked;
  else if (t.type === "radio") {
    const i = t.name.slice(1); (review().answers[i] ??= {}).pick = t.value;
    const note = $(`#n${i}`); note.hidden = t.value !== "other";
  } else return;
  keep(); left();
});
document.addEventListener("input", e => { const i = e.target.dataset.note; if (i !== undefined) { (review().answers[i] ??= {}).note = e.target.value; keep(); } });
for (const type of ["dragover", "dragleave", "drop"]) document.addEventListener(type, e => {
  e.preventDefault(); const d = $("#drop"); if (!d) return;
  d.classList.toggle("over", type === "dragover");
  if (type === "drop") readFiles(e.dataTransfer.files);
});
addEventListener("hashchange", () => draw());
if (SAMPLES.some(s => s.id === saved.last)) openSample(saved.last);
draw(false);
}
