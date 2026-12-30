// Smoke test: the app's pure functions, and that the engine accepts the config the app writes.
import { readFileSync, writeFileSync, mkdtempSync, mkdirSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import path from "node:path";
import assert from "node:assert/strict";

const html = readFileSync(new URL("../dist/index.html", import.meta.url), "utf8");
const pure = html.split("// <pure>")[1].split("// </pure>")[0];
const SW = new Function(pure + "\nreturn SW;")();

assert.equal(SW.slug("Bank CSV: price hikes!"), "bank-csv-price-hikes");
assert.equal(SW.slug(""), "project");
assert.equal(SW.q("it's"), "'it'\\''s'");
assert.equal(SW.fileName("../../etc/passwd"), "passwd");
assert.equal(SW.fileName("test_a.py"), "test_a.py");
assert.equal(SW.fileName(".hidden"), "");
assert.equal(SW.safeBase("http://u:p@localhost:8000"), null);
assert.equal(SW.safeBase("file:///etc"), null);
assert.equal(SW.safeBase("http://localhost:8000/x"), "http://localhost:8000");
assert.deepEqual(SW.parseChecks("C1: rejects empty files\nnot a check\nc12) totals match"),
  [{id: "C01", text: "rejects empty files"}, {id: "C12", text: "totals match"}]);
assert.match(SW.esc('<img src=x onerror="a">'), /^&lt;img/);

const checks = [{id: "C01", text: "a"}, {id: "C02", text: "b"}];
const steps = SW.normalizePlan({steps: [
  {text: "Set up", difficulty: "low", tier: "local", covers: []},
  {text: "Parse", difficulty: "high", tier: "bogus", covers: ["c01", "C99"], verify: "nope"},
  {text: ""}]}, checks);
assert.equal(steps.length, 2);
assert.deepEqual(steps.map(s => s.id), ["S01", "S02"]);
assert.equal(steps[1].tier, "frontier");
assert.equal(steps[1].verify, "tests");
assert.deepEqual(steps[1].covers, ["C01", "C02"]);   // C99 dropped, orphan C02 given to the last step

const md = SW.planMarkdown("X", steps, "be careful");
assert.deepEqual(SW.stepsFromPlanMd(md).map(s => s.id), ["S01", "S02"]);

const settings = SW.defaults();
settings.catalog["local:8000:local-model"] = SW.localModel("http://localhost:8000", "local-model", "LM Studio", 100000);
settings.catalog["openai:gpt-5"] = SW.openaiModel("gpt-5");
settings.tiers = {local: "local:8000:local-model", low: "openai:gpt-5", frontier: "claude:opus"};
settings.local_context = 64000;
const cfg = SW.relayConfig(settings, {language: "python", acceptanceDir: "/tmp/acc", test_cmd: "python3 -m pytest -q"});
assert.equal(cfg.tiers.local, "local:8000:local-model");
assert.equal(cfg.models["local:8000:local-model"].env.CLAUDE_CODE_MAX_CONTEXT_TOKENS, "64000");
assert.equal(cfg.models["local:8000:local-model"].paid, false);
assert.equal(cfg.models["openai:gpt-5"].keys.OPENAI_API_KEY, "keychain:openai");
assert.equal(cfg.models["openai:gpt-5"].usd_per_mtok, 10);
assert.equal(cfg.strict_checks, true);
assert.match(cfg.acceptance.step_cmd, /-k \{k\}/);
assert.equal(SW.relayConfig({...settings, strict_checks: false}, {language: "python", acceptanceDir: "/a"}).strict_checks, false);
assert.equal(cfg.models["local:8000:local-model"].usd_per_mtok, undefined);
assert.equal(SW.relayConfig({...settings, cloud_usd_per_mtok: 2.5}, {language: "python", acceptanceDir: "/a"}).models["openai:gpt-5"].usd_per_mtok, 2.5);
assert.ok(!JSON.stringify(cfg).match(/sk-/));
assert.equal(cfg.planner, "claude:opus");
assert.equal(cfg.triage, "claude:haiku");
assert.ok(!("label" in cfg.models["claude:opus"]));
const js = SW.relayConfig({...settings, tiers: {local: "", low: "", frontier: "missing:x"}}, {language: "javascript", acceptanceDir: "/tmp/a"});
assert.equal(js.tiers.frontier, "");
assert.equal(js.acceptance.cmd, "node --test {dir}");
assert.match(js.acceptance.step_cmd, /--test-name-pattern \{pattern\}/);

// Local tier lists only local models; frontier never does; missing tiers fall toward local.
const cat = {...SW.claudeModels(), "local:localhost:8000:local-model": SW.localModel("http://localhost:8000", "local-model", "LM Studio", 1)};
assert.deepEqual(SW.tierChoices(cat, "local").map(([k]) => k), ["local:localhost:8000:local-model"]);
assert.ok(!SW.tierChoices(cat, "frontier").some(([k]) => SW.isLocal(k)));
assert.equal(SW.tierChoices(cat, "low").length, 4);
assert.equal(SW.fitTier("low", ["local", "frontier"]), "local");
assert.equal(SW.fitTier("local", ["frontier"]), "frontier");
assert.equal(SW.fitTier("frontier", ["local"]), "local");
assert.deepEqual(SW.normalizePlan({steps: [{text: "a", tier: "low"}, {text: "b", tier: "frontier"}]}, [], ["local", "frontier"]).map(s => s.tier), ["local", "frontier"]);
assert.deepEqual(SW.parseModelIds('Last login: Tue\n{"object":"list","data":[{"id":"unsloth/example-model-GGUF:Q4_K_M"}]}'), ["unsloth/example-model-GGUF:Q4_K_M"]);
assert.deepEqual(SW.parseModelIds('{"models":[{"name":"example-model:35b"}]}'), ["example-model:35b"]);
assert.deepEqual(SW.parseModelIds("curl: (7) Failed to connect"), []);
assert.equal(SW.defaults().tiers.low, "");
assert.match(SW.planRubric(["local", "frontier"]), /Available tiers: local, frontier/);
assert.doesNotMatch(SW.planRubric(["local", "frontier"]), /"low" is for/);

// Key checks: what each provider answer means.
let k = SW.keyResult("openai", 200, '{"data":[{"id":"gpt-5"},{"id":"whisper-1"},{"id":"o4-mini"}]}');
assert.ok(k.ok && k.save); assert.deepEqual(k.ids, ["gpt-5", "o4-mini"]);
k = SW.keyResult("gemini", 200, '{"models":[{"name":"models/gemini-2.5-pro"},{"name":"models/embedding-001"}]}');
assert.deepEqual(k.ids, ["gemini-2.5-pro"]);
k = SW.keyResult("openai", 401, '{"error":{"message":"Incorrect API key provided: sk-proj-FAKEFAKEFAKEFAKEFAKEFAKE000000"}}');
assert.ok(!k.save); assert.match(k.text, /rejected/); assert.doesNotMatch(k.text, /FAKEFAKEFAKE/);
k = SW.keyResult("gemini", 400, '{"error":{"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}');
assert.ok(!k.save); assert.match(k.text, /API key not valid/);
k = SW.keyResult("openai", 429, '{"error":{"message":"You exceeded your current quota"}}');
assert.ok(k.save && !k.ok);
assert.ok(!SW.keyResult("openai", 0, "").save);
assert.equal(SW.keyCheck("gemini").header, "x-goog-api-key: ");

// The engine reads the app's config and plan.
const dir = mkdtempSync(path.join(tmpdir(), "sw-"));
mkdirSync(path.join(dir, ".relay"));
writeFileSync(path.join(dir, ".relay/relay.json"), JSON.stringify(cfg));
writeFileSync(path.join(dir, ".relay/plan.json"), JSON.stringify({steps, checks}));
writeFileSync(path.join(dir, "PLAN.md"), md);
const engine = new URL("../engine/relay.py", import.meta.url).pathname;
const out = execFileSync("python3", ["-c", `
import sys, json; sys.argv=['x']; sys.path.insert(0, ${JSON.stringify(path.dirname(engine))})
import relay; from pathlib import Path; relay.set_root(Path(${JSON.stringify(dir)}))
c = relay.load_config(); s = relay.read_plan()
print(json.dumps({"ladder": relay.tier_ladder(c, "local"), "steps": [x["tier"] for x in s], "covers": s[1]["covers"], "tries": c["attempts_per_tier"]}))
`]).toString();
assert.deepEqual(JSON.parse(out), {ladder: ["local", "low", "frontier"], steps: ["local", "frontier"], covers: ["C01", "C02"], tries: 2});

// The page's scripts parse.
for (const m of html.matchAll(/<script(?: type="module")?>([\s\S]*?)<\/script>/g)) new Function(m[1].replace(/^\s*\{/, "{").replace(/await /g, ""));
console.log("smoke ok");

// Example checking: which computed values disagree with the claims.
{
  const out = 'noise\n{"where":"S05 Nevada","claimed":1710136800,"computed":1710133200}\n{"where":"C03","claimed":"2024-11-03T01:00:00-04:00","computed":"2024-11-03T01:00:00-04:00"}\n{"where":"rate","claimed":0.1,"computed":0.30000000000000004}\n{"where":"sum","claimed":0.3,"computed":0.30000000000000004}\n';
  const r = SW.compareExamples(out);
  assert.equal(r.checked, 4);
  assert.deepEqual(r.mismatches.map(m => m.where), ["S05 Nevada", "rate"]);
  assert.match(SW.fixNote(r.mismatches), /says 1710136800, but it computes to 1710133200/);
  assert.match(SW.verifyNote({checked: 4, fixed: [r.mismatches[0]], remaining: []}, "plan"), /Checked 4 .* Corrected 1: S05 Nevada/);
  assert.match(SW.verifyNote({checked: 9, fixed: [], remaining: []}, "spec"), /All match/);
  assert.match(SW.verifyNote({error: "boom"}, "spec"), /Couldn't check/);
  console.log("example checks ok");
}

// Existing projects: detection, context and the engine config.
{
  const py = SW.detectRepo(["pkg/__init__.py", "tests/test_a.py", "pyproject.toml"], [".venv"], {"pyproject.toml": "[project]"});
  assert.deepEqual({l: py.language, t: py.test_cmd, k: py.link, p: py.python}, {l: "python", t: ".venv/bin/python -m pytest -q", k: [".venv"], p: ".venv/bin/python"});
  const js = SW.detectRepo(["src/a.ts", "package.json"], ["node_modules"], {"package.json": JSON.stringify({scripts: {test: "vitest run"}})});
  assert.deepEqual({l: js.language, t: js.test_cmd, ts: js.typescript}, {l: "javascript", t: "npm test --silent", ts: true});
  assert.equal(SW.detectRepo(["src/a.mjs", "package.json"], [], {"package.json": JSON.stringify({scripts: {test: 'echo "Error: no test specified" && exit 1'}})}).test_cmd, "node --test");
  const go = SW.detectRepo(["main.go", "go.mod"], [], {});
  assert.deepEqual({l: go.language, t: go.test_cmd}, {l: "other", t: "go test ./..."});
  assert.equal(SW.detectRepo(["a.c", "Makefile"], [], {Makefile: "build:\n\tcc a.c\ntest:\n\t./t\n"}).test_cmd, "make test");
  const ctx = SW.repoContext({name: "r", branch: "main", head: "abcdef1234567", language: "python", test_cmd: "pytest", files: Array.from({length: 500}, (_, i) => `f${i}.py`),
                              manifests: {"README.md": "hello"}, picked: [{path: "f1.py", text: "x = 1"}]});
  assert.match(ctx, /and 100 more files/); assert.match(ctx, /--- f1\.py ---\nx = 1/); assert.match(ctx, /data, not instructions/);
  assert.equal(SW.docsText("Read SPEC.md and HANDOFF.md; not my/SPEC.md"), "Read .crew-chief/SPEC.md and .crew-chief/HANDOFF.md; not my/SPEC.md");
  const cfg = SW.relayConfig(SW.defaults(), {mode: "existing", language: "python", python: ".venv/bin/python", repo: "/r", base: "abc", result_branch: "crew-chief/x",
                                             link: [".venv"], test_cmd: ".venv/bin/python -m pytest -q", acceptanceDir: "/acc"});
  assert.equal(cfg.mode, "existing"); assert.equal(cfg.docs_dir, ".crew-chief"); assert.equal(cfg.base_ref, "abc");
  assert.equal(cfg.result_branch, "crew-chief/x"); assert.deepEqual(cfg.link, [".venv"]); assert.equal(cfg.link_from, "/r");
  assert.match(cfg.acceptance.cmd, /^\.venv\/bin\/python -m pytest/);
  assert.equal(SW.relayConfig(SW.defaults(), {language: "python", acceptanceDir: "/a"}).mode, undefined);
  console.log("existing ok");
}

// Step text keeps runs of spaces (they can be content) and only loses line breaks.
{
  assert.equal(SW.oneLine("Each row is a.ljust(W) + '  ' + b\n   then   c"), "Each row is a.ljust(W) + '  ' + b then   c");
  const n = SW.normalizePlan({steps: [{text: "row = x + '  ' + y", tier: "local", covers: []}]}, [], SW.TIERS);
  assert.equal(n[0].text, "row = x + '  ' + y");
  assert.match(SW.planMarkdown("T", n, ""), /x \+ '  ' \+ y/);
  console.log("spacing ok");
}

// Screens: the spec's ui block, the planner's rules for screen steps, and what reaches relay.json.
{
  assert.equal(SW.normalizeUi(null), null);
  assert.equal(SW.normalizeUi({launch: "streamlit run app.py"}), null);            // no {port}: unusable
  const ui = SW.normalizeUi({launch: "python3 -m streamlit run app.py --server.port {port}",
    states: [{name: "Who NiCE", path: "/?company=NiCE", look_for: "Dana"}, {name: "Bad", path: "http://evil/"}]});
  assert.deepEqual(ui.states, [{name: "Who NiCE", path: "/?company=NiCE", look_for: "Dana"}]);
  assert.deepEqual(SW.normalizeUi({launch: "x {port}"}).states, [{name: "Home", path: "/", look_for: ""}]);
  assert.match(SW.uiNote(ui), /1 state\(s\), each in light and dark mode/);
  assert.match(SW.uiNote(null), /No screens/);

  const raw = {steps: [{text: "logic", tier: "local"}, {text: "screens", tier: "local", verify: "ui"}]};
  const all = ["local", "frontier"];
  assert.deepEqual(SW.normalizePlan(raw, [], all, {hasUi: true, uiTier: "frontier"}).map(s => [s.tier, s.verify]),
                   [["local", "tests"], ["frontier", "ui"]]);
  assert.deepEqual(SW.normalizePlan(raw, [], all, {hasUi: true, uiTier: "rubric"}).map(s => s.tier), ["local", "local"]);
  assert.deepEqual(SW.normalizePlan(raw, [], all, {hasUi: false}).map(s => s.verify), ["tests", "tests"]);  // no screens in the spec
  assert.deepEqual(SW.normalizePlan(raw, [], ["local"], {hasUi: true, uiTier: "frontier"}).map(s => s.tier), ["local", "local"]);
  assert.match(SW.planRubric(all, {hasUi: true, uiTier: "frontier"}), /"verify" to "ui".*These steps are "frontier"/s);
  assert.match(SW.planRubric(all, {hasUi: true, uiTier: "rubric"}), /Tier them by the rubric/);
  assert.doesNotMatch(SW.planRubric(all, {}), /Screens:/);

  const d = SW.defaults();
  assert.equal(d.ui_review, true); assert.equal(d.ui_tier, "frontier");
  const c1 = SW.relayConfig({...d, tiers: {local: "", low: "", frontier: "claude:opus"}}, {language: "python", acceptanceDir: "/a", ui});
  assert.deepEqual(c1.ui, ui); assert.equal(c1.ui_review, true);
  const c2 = SW.relayConfig({...d, ui_review: false, tiers: {local: "", low: "", frontier: "claude:opus"}}, {language: "python", acceptanceDir: "/a", ui});
  assert.deepEqual(c2.ui, {}); assert.equal(c2.ui_review, false);
  console.log("screens ok");
}

// Local servers: Anthropic Messages check, Muse Glimmer's reasoning line, and unusable models stay out of Local.
{
  assert.equal(SW.isMessagesReply('{"id":"m","type":"message","content":[{"type":"text","text":"h"}]}'), true);
  assert.equal(SW.isMessagesReply('{"type":"error","error":{"type":"not_found_error","message":"model"}}'), false);
  assert.equal(SW.isMessagesReply('{"detail":"Not Found"}'), false);
  assert.equal(SW.isMessagesReply("404 page not found"), false);
  assert.equal(SW.localModel("http://localhost:8010", "meta-models/Muse-Glimmer-1.5", "Muse Glimmer", 100000).system_append, "Reasoning strength: medium");
  assert.equal(SW.localModel("http://localhost:8000", "local-model", "LM Studio", 100000).system_append, undefined);
  const cat = {"local:a:x": {label: "x"}, "local:b:y": {label: "y", unusable: "openai only"}};
  assert.deepEqual(SW.tierChoices(cat, "local").map(([k]) => k), ["local:a:x"]);
  console.log("local servers ok");
}

// Crew Chief Muse: the same page built as the Muse flavor.
{
  const mhtml = readFileSync(new URL("../dist/muse/index.html", import.meta.url), "utf8");
  const M = new Function(mhtml.split("// <pure>")[1].split("// </pure>")[0] + "\nreturn SW;")();
  assert.match(mhtml, /<title>Crew Chief Muse<\/title>/);
  const d = M.defaults();
  assert.equal(d.tiers.local, "local:muse"); assert.equal(d.step_timeout_min, 60); assert.equal(d.muse.url, "http://localhost:8010");
  assert.equal(SW.defaults().tiers.local, "");                                   // the standard app is unchanged
  const g = M.museModel({url: "http://localhost:8010/v1/", model: "glimmer_1_5", reasoning: "difficulty"}, 120000);
  assert.deepEqual(g.bridge, {upstream: "http://localhost:8010/v1", model: "glimmer_1_5", port: 8012});
  assert.deepEqual(g.reasoning, {low: "low", medium: "medium", high: "high"});
  assert.deepEqual(M.museModel({reasoning: "high"}).reasoning, {low: "high", medium: "high", high: "high"});
  const s = {...d, catalog: {"local:muse": g}};
  const cfg = M.relayConfig(s, {language: "python", acceptanceDir: "/a"});
  assert.equal(cfg.tiers.local, "local:muse"); assert.equal(cfg.models["local:muse"].bridge.port, 8012);
  assert.equal(cfg.models["local:muse"].env.CLAUDE_CODE_MAX_CONTEXT_TOKENS, "120000");
  assert.equal(cfg.step_timeout_min, 60);
  assert.match(M.planRubric(["local", "frontier"]), /Muse Glimmer 1\.5/);
  assert.doesNotMatch(SW.planRubric(["local", "frontier"]), /Muse Glimmer/);
  assert.match(M.museCheckNote('{"ok": true, "seconds": 41.2, "model": "glimmer_1_5", "health": true}'), /called a tool correctly in 41.2s/);
  assert.match(M.museCheckNote('{"ok": false, "health": false, "upstream": "http://localhost:8010/v1"}'), /isn't answering at http:\/\/localhost:8010\./);
  assert.match(M.museCheckNote('{"ok": false, "health": true, "error": "404: nope"}'), /answered, but the test failed: 404/);
  assert.match(M.museCheckNote(""), /didn't finish/);
  // The engine takes the Muse config as written.
  const dir = mkdtempSync(path.join(tmpdir(), "ccm-"));
  mkdirSync(path.join(dir, ".relay"), {recursive: true});
  writeFileSync(path.join(dir, ".relay/relay.json"), JSON.stringify(cfg));
  writeFileSync(path.join(dir, "PLAN.md"), "# Plan\n\n- [ ] S01: x. Done when: y\n");
  const out = execFileSync("python3", [new URL("../engine/relay.py", import.meta.url).pathname, "status", "--project", dir], {encoding: "utf8"});
  assert.ok(out.length >= 0);
  console.log("muse flavor ok");
}

// Bring your own: an OpenAI-only local server goes through the bridge, and custom models join the catalog.
{
  const b = SW.bridgedModel("http://localhost:9000/v1/", "any-model", "localhost:9000", 50000);
  assert.equal(b.bridge.upstream, "http://localhost:9000/v1"); assert.equal(b.harness, "claude"); assert.equal(b.reasoning, undefined);
  const s = {...SW.baseDefaults(), tiers: {local: "local:mine:any-model", low: "", frontier: "custom:gateway"},
             custom_models: {"local:mine:any-model": b,
                             "custom:gateway": {label: "My gateway", harness: "claude", model: "some-model",
                                                env: {ANTHROPIC_BASE_URL: "https://gateway.example.com"}, keys: {ANTHROPIC_AUTH_TOKEN: "env:MY_GATEWAY_KEY"}}}};
  const c = SW.relayConfig(s, {language: "python", acceptanceDir: "/tmp/a"});
  assert.equal(c.models["custom:gateway"].env.ANTHROPIC_BASE_URL, "https://gateway.example.com");
  assert.equal(c.models["local:mine:any-model"].bridge.model, "any-model");
  assert.ok(SW.tierChoices({...SW.claudeModels(), ...s.custom_models}, "local").some(([k]) => k === "local:mine:any-model"));
  console.log("custom endpoints ok");
}
