// Checks that the browser scan matches find_broker_calls.py.
//   node web/tools/check_parity.js path/to/bot.py [more files]
const { execFileSync } = require("child_process");
const fs = require("fs"), path = require("path");
const root = path.resolve(__dirname, "../..");
const read = f => fs.readFileSync(path.join(root, "web/prototype", f), "utf8");
const mod = { exports: {} };
new Function("module", read("patterns.js") + read("scan.js"))(mod);
const { scanFiles } = mod.exports;
let bad = 0;
for (const file of process.argv.slice(2)) {
  const py = JSON.parse(execFileSync("python3", [path.join(root, ".claude/skills/migrate-bot-to-public/scripts/find_broker_calls.py"), file, "--json"]));
  const js = scanFiles([{ name: path.basename(file), text: fs.readFileSync(file, "utf8") }]);
  const flat = r => Object.entries(r).flatMap(([b, cats]) => Object.entries(cats).flatMap(([c, hs]) => hs.map(h => `${b} ${c} ${h.line}`))).sort();
  const same = JSON.stringify(flat(py.brokers)) === JSON.stringify(flat(js.found)) && JSON.stringify(py.detected) === JSON.stringify(js.detected);
  if (!same) bad++;
  console.log(same ? "same" : "DIFFERENT", js.detected.join(",") || "none", path.basename(file));
}
process.exit(bad ? 1 : 0);
