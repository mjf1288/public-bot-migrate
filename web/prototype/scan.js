// Static scan of a bot's source, in the browser. It never runs the code and never sends it anywhere.
// The rules come from patterns.js, generated from the skill's find_broker_calls.py.
const CATEGORIES = ["auth", "order_build", "place", "cancel", "replace", "orders_read", "reads", "stream"];

const compiled = Object.fromEntries(Object.entries(BROKER_PATTERNS).map(([broker, cats]) =>
  [broker, Object.fromEntries(Object.entries(cats).map(([cat, list]) => [cat, list.map(p => new RegExp(p))]))]));

// Things worth telling a trader early, because Public handles them differently.
const HEADS_UP = [
  [/TRAILING_STOP|TrailingStop|trailingPercent|trail_(percent|price)|['"]TRAIL/, "Trailing stop",
    "The bot has to move this stop itself. If the bot is off, the stop stays where it was."],
  [/one_cancels_other|first_triggers_second|\b(OCO|OTO|OTOCO|BRACKET|oco|oto|otoco|bracket)\b|ocaGroup|parentId|NewComplexOrder/, "Linked exits",
    "Public can hold a take-profit and a stop for a single stock or option. They end when the entry order's time limit ends, so exits on a day order stop at the close. For a spread, the bot has to manage them."],
  [/GOOD_TILL_CANCEL|\bGTC\b|['"]gtc['"]/, "Good-till-cancelled orders",
    "These get an end date on Public, 90 days away at most or when the option expires."],
  [/paper\s*=\s*True|paper-api\.|sandbox\.tradier|is_test\s*=\s*True|\b(7497|4002)\b|api\.cert\.tasty(works|trade)|CertificationSession|PaperSession/, "Paper or sandbox account",
    "Public has no paper account. The new bot simulates its orders until you turn on live trading."],
  [/['"](pre|post)['"]|Session\.(AM|PM)\b|outsideRth|extended_hours/, "Trading outside regular hours",
    "Stocks can trade in Public's extended session. Pre-market-only and post-market-only orders can't be copied."],
  [/['"$](SPX|NDX)['"]/, "SPX or NDX options",
    "Morning-settled contracts become the afternoon-settled SPXW or NDXP. Settlement changes."],
  [/\b(Future|FuturesOption|ContFuture|Forex|CFD|Crypto)\s*\(|secType\s*=\s*['"](FUT|FOP|CASH|CFD|CRYPTO)['"]|InstrumentType\.(FUTURE|CRYPTO)|['"](BTC|ETH|SOL|DOGE)\/USD/, "Futures, currencies or crypto",
    "This kit doesn't move these."],
];

function linesOf(file) {
  const split = t => { const a = t.split(/\r\n|\r|\n/); if (a.at(-1) === "") a.pop(); return a; };
  if (!file.name.endsWith(".ipynb")) return split(file.text);
  try {
    return JSON.parse(file.text).cells.filter(c => c.cell_type === "code")
      .map(c => (Array.isArray(c.source) ? c.source.join("") : String(c.source ?? ""))).flatMap(split);
  } catch { return split(file.text); }
}

// Hiding keys. These rules catch common cases and miss others: a server needs a real secret scanner.
const DOTS = "••••••••";
const NAMED = /(\w*(?:password|passwd|pwd)\w*["']?\s*\]?(?:\s*:\s*[\w.\[\]| ]+)?\s*[:=]\s*[fbru]{0,2}["'])([^"'\s]{4,})(["'])/gi;
const KEYED = /((?:(?:api|app|client|consumer|access|refresh|private|provider|remember)[_-]?(?:key|secret|token)|secret[_-]?key|secret|token)["']?\s*\]?(?:\s*:\s*[\w.\[\]| ]+)?\s*[:=]\s*[fbru]{0,2}["'])([^"'\s]{10,})(["'])/gi;
const UNQUOTED = /^((?:export\s+)?\w*(?:API|APP|CLIENT|ACCESS|SECRET)_?(?:KEY|SECRET|TOKEN)=)([A-Za-z0-9_+\/=-]{12,})$/;
const FALLBACK = /((?:getenv|environ\.get)\(\s*["'][^"']*(?:key|secret|token|pass)[^"']*["']\s*,\s*["'])([^"']{6,})(["'])/gi;
const BEARER = /(Bearer\s+)([A-Za-z0-9._~+\/-]{16,})/g;
const JWT = /()(eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+)/g;
const LOGIN = /\b(Session|easy_client|client_from_\w+|TradingClient|REST|login)\s*\(\s*["'\w]/;
const LONG = /(["'])([A-Za-z0-9_+=-]{18,})(\1)/g;
const OPTION_SYMBOL = /^[A-Z]{1,6}_*\d{6}[CP]\d{8}$/;
const plain = v => /^https?:|[\/]|\.(json|txt|ya?ml|env|pickle)$|@/i.test(v) || OPTION_SYMBOL.test(v)
  || /^[A-Z]+(_[A-Z]+)+$/.test(v) || /^(YOUR|<|\{)/i.test(v);              // paths, symbols, NAMES_LIKE_THIS, placeholders
const wordy = v => { const p = v.split(/[_-]/); return p.length > 2 && p.every(x => x.length <= 8); };  // iron_condor_45dte
const random = v => /\d/.test(v) && /[a-z]/i.test(v);
function mask(line) {
  const hide = ok => (all, a, v, c) => ok(v) ? a + DOTS + (typeof c === "string" ? c : "") : all;
  const any = v => !plain(v), likely = v => !plain(v) && (random(v) || v.length >= 20);
  let out = line.replace(NAMED, hide(any)).replace(KEYED, hide(likely)).replace(UNQUOTED, hide(random))
    .replace(FALLBACK, hide(any)).replace(BEARER, hide(random)).replace(JWT, hide(() => true))
    .replace(LONG, hide(v => any(v) && random(v) && !wordy(v) && /\d.*\d.*\d/.test(v)));
  const login = LOGIN.exec(out);
  if (login) out = out.slice(0, login.index) + out.slice(login.index).replace(/(["'])([^"'\s]{8,})(\1)/g, hide(any));
  return out;
}

function scanFiles(files) {
  const found = {}, secrets = [], headsUp = new Map();
  let lines = 0;
  for (const file of files) linesOf(file).forEach((full, i) => {
    lines++;
    const raw = full.slice(0, 2000);              // keeps very long lines, such as embedded data, from freezing the page
    const code = raw.trim();
    const safe = mask(code);
    const at = { file: file.name, line: i + 1, code: safe.slice(0, 160) };
    if (safe !== code) secrets.push(at);          // a key in a comment is still a leaked key
    if (!code || code.startsWith("#")) return;
    for (const [broker, cats] of Object.entries(compiled)) for (const [cat, list] of Object.entries(cats))
      if (list.some(re => re.test(raw))) ((found[broker] ??= {})[cat] ??= []).push(at);
    for (const [re, title, text] of HEADS_UP) if (re.test(raw)) {
      if (!headsUp.has(title)) headsUp.set(title, { title, text, at: [] });
      headsUp.get(title).at.push(at);
    }
  });
  const detected = Object.keys(found).filter(b => found[b].identify).sort();
  return { detected, found, secrets, headsUp: [...headsUp.values()], lines, files: files.length };
}

if (typeof module !== "undefined") module.exports = { scanFiles, mask };
