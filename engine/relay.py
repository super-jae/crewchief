#!/usr/bin/env python3
"""Crew Chief engine: build a planned project as a relay of short, fresh coding sessions.

Each step in PLAN.md is routed to a model tier (local, low, frontier) chosen at plan time.
A step passes only when files changed, its own check passes and the full test suite passes.
Two failed attempts move a step up one tier. After the last step, hidden acceptance tests
(kept outside the project) decide whether the build is done.

State lives in files and git, not in any model's context:
  SPEC.md            what to build
  PLAN.md            numbered checkbox steps (the driver ticks them)
  HANDOFF.md         note each session leaves for the next
  DECISIONS.md       choices already made
  .relay/relay.json  models, tiers, limits
  .relay/plan.json   per-step tier, check command, verification type, checks covered
  .relay/status.json live progress for the app (written by this driver only)
  .relay/logs/       one JSON record per session, plus runs.jsonl and decisions.jsonl

Commands (run from the project folder, or pass --project):
  relay.py prepare        set up git, CLAUDE.md, HANDOFF.md, DECISIONS.md
  relay.py init           plan from SPEC.md with the planner model (terminal use)
  relay.py run            do the remaining steps, then the acceptance tests
  relay.py accept         run only the acceptance tests
  relay.py approve S05    mark a step that waits for a person as approved
  relay.py status         print progress
  relay.py review         final review by the reviewer model (writes REVIEW.md)
  relay.py screens        start the app and screenshot its review states in light and dark (.relay/ui/manual)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
STEP_RE = re.compile(r"^- \[( |x)\] (S\d+):\s*(.+)$")
CHECK_ID_RE = re.compile(r"test_(c\d+)", re.IGNORECASE)
TIERS = ["local", "low", "frontier"]
KEYCHAIN_SERVICE = "CrewChief"

ROOT = Path.cwd()
RELAY = ROOT / ".relay"
LOGS = RELAY / "logs"
# Where SPEC.md, PLAN.md, HANDOFF.md, DECISIONS.md and ACCEPTANCE.md live: the project root for a new project,
# a .crew-chief folder when changing an existing repo, so they never collide with the repo's own files.
DOCS = ROOT
DOC_NAMES = ("SPEC", "PLAN", "HANDOFF", "DECISIONS", "ACCEPTANCE")
CURRENT: dict = {"proc": None, "status": None}


class Stopped(Exception):
    pass


class ServerDropped(Exception):
    """The local server stopped answering mid-session; the attempt doesn't count."""


class Blocked(Exception):
    """Something outside the code stops the run (a local server is down, a CLI is signed out or out of quota).
    Retrying or escalating would only burn attempts or money, so the run pauses and says what to fix."""


def on_term(signum, frame):
    proc = CURRENT["proc"]
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    raise Stopped()


def set_root(path: Path) -> None:
    global ROOT, RELAY, LOGS, DOCS
    ROOT = path.resolve()
    RELAY = ROOT / ".relay"
    LOGS = RELAY / "logs"
    DOCS = ROOT


def set_docs(cfg: dict) -> None:
    global DOCS
    DOCS = ROOT / cfg["docs_dir"] if cfg.get("docs_dir") else ROOT
    DOCS.mkdir(parents=True, exist_ok=True)


def existing_repo(cfg: dict) -> bool:
    return cfg.get("mode") == "existing"


def docs_text(cfg: dict, text: str) -> str:
    """Point prompts at the docs folder: 'PLAN.md' becomes '.crew-chief/PLAN.md' in an existing repo."""
    d = cfg.get("docs_dir")
    if not d:
        return text
    return re.sub(r"(?<![\w./-])(" + "|".join(DOC_NAMES) + r")\.md", d + r"/\1.md", text)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- config ----------

DEFAULTS = {
    "tiers": {"local": "", "low": "", "frontier": ""},
    "planner": "", "reviewer": "", "triage": "",
    "attempts_per_tier": 2,
    "frontier_attempts": 1,
    "test_cmd": "python3 -m pytest -q",
    "test_timeout_s": 600,
    "max_turns": 80,
    "step_timeout_min": 40,
    "max_cost_usd": 10,
    "mode": "new", "docs_dir": "", "setup_cmd": "", "link_from": "", "link": [],
    "base_ref": "", "result_branch": "",
    "server_wait_min": 15, "server_poll_s": 15,
    "acceptance": {"dir": "", "cmd": "python3 -m pytest -q {dir}", "rounds": 1,
                   # Strict mode: run only the hidden tests for the checks a step covers. {k} is a pytest -k
                   # expression, {pattern} a regex for node --test-name-pattern.
                   "step_cmd": "python3 -m pytest -q -p no:cacheprovider {dir} -k {k}"},
    "strict_checks": False,
    # Screens: how to start the app and which states to photograph ({port} is filled in). See capture_screens.
    "ui": {}, "ui_review": True, "ui_frontier_attempts": 2,
    "allowed_tools": [
        "Read", "Edit", "Write", "Glob", "Grep",
        "Bash(python3 *)", "Bash(python *)", "Bash(pytest *)", "Bash(pip install *)", "Bash(pip3 install *)",
        "Bash(npm test *)", "Bash(npm test)", "Bash(npm install *)", "Bash(npx *)", "Bash(node *)",
        "Bash(git status *)", "Bash(git status)", "Bash(git diff *)", "Bash(git diff)", "Bash(git log *)",
        "Bash(git add *)", "Bash(git commit *)", "Bash(git show *)",
        "Bash(ls *)", "Bash(ls)", "Bash(wc *)", "Bash(mkdir *)"],
    "disallowed_tools": [
        "Edit(.relay/**)", "Write(.relay/**)",
        "Bash(git push *)", "Bash(git reset *)", "Bash(git checkout *)", "Bash(git rebase *)",
        "Bash(rm -rf *)", "WebSearch", "WebFetch", "Task"],
    "harnesses": {
        "codex": ["codex", "exec", "--model", "{model}", "--sandbox", "workspace-write",
                  "--skip-git-repo-check", "{prompt}"],
        "gemini": ["gemini", "--model", "{model}", "--yolo", "--prompt", "{prompt}"],
    },
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    user = json.loads((RELAY / "relay.json").read_text())
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    cfg.setdefault("models", {})
    return cfg


def resolve_secret(ref: str) -> str:
    """'keychain:openai' reads the macOS Keychain; 'env:NAME' reads the environment."""
    kind, _, name = ref.partition(":")
    if kind == "env":
        return os.environ.get(name, "")
    if kind == "keychain":
        try:
            r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
                               capture_output=True, text=True)
        except FileNotFoundError:
            raise RuntimeError("the macOS 'security' command is not available here")
        if r.returncode != 0:
            raise RuntimeError(f"no '{name}' key in the Keychain (service {KEYCHAIN_SERVICE})")
        return r.stdout.strip()
    raise RuntimeError(f"unknown secret reference '{ref}'")


def model_env(model: dict) -> dict:
    env = os.environ.copy()
    for k in list(env):
        if k.startswith("ANTHROPIC_") or k in ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "OPENAI_API_KEY", "GEMINI_API_KEY"):
            env.pop(k)
    env.update(model.get("env", {}))
    if model.get("harness") == "codex" and "CODEX_HOME" not in model.get("env", {}):
        # Keep builds out of the user's own Codex setup (their MCP servers, profiles, history).
        home = ENGINE.parent / "codex-home"
        home.mkdir(parents=True, exist_ok=True)
        env["CODEX_HOME"] = str(home)
    for var, ref in model.get("keys", {}).items():
        env[var] = resolve_secret(ref)
    return env


def claude_bin() -> str:
    return os.environ.get("RELAY_CLAUDE_BIN", "claude")


def tier_ladder(cfg: dict, start: str) -> list[str]:
    """Tiers to try, from the step's tier upward, skipping tiers with no model."""
    assigned = [t for t in TIERS if cfg["tiers"].get(t)]
    if not assigned:
        raise RuntimeError("no model is assigned to any tier in .relay/relay.json")
    i = TIERS.index(start) if start in TIERS else 0
    up = [t for t in TIERS[i:] if t in assigned]
    return up or [assigned[-1]]


# ---------- plan ----------

def read_plan() -> list[dict]:
    p = DOCS / "PLAN.md"
    if not p.exists():
        return []
    meta = {}
    pj = RELAY / "plan.json"
    if pj.exists():
        meta = {s["id"]: s for s in json.loads(pj.read_text()).get("steps", [])}
    steps = []
    for line in p.read_text().splitlines():
        m = STEP_RE.match(line.strip())
        if m:
            sid = m.group(2)
            info = meta.get(sid, {})
            steps.append({"id": sid, "done": m.group(1) == "x", "text": m.group(3).strip(),
                          "tier": info.get("tier", "local"), "check": info.get("check", ""),
                          "verify": info.get("verify", "tests"), "covers": info.get("covers", []),
                          "difficulty": info.get("difficulty", "medium")})
    return steps


def set_mark(step_id: str, done: bool) -> None:
    p = DOCS / "PLAN.md"
    lines = p.read_text().splitlines()
    for i, line in enumerate(lines):
        m = STEP_RE.match(line.strip())
        if m and m.group(2) == step_id:
            lines[i] = line.replace("- [ ]", "- [x]", 1) if done else line.replace("- [x]", "- [ ]", 1)
    p.write_text("\n".join(lines) + "\n")


# ---------- status for the app ----------

class Status:
    def __init__(self) -> None:
        self.data = {"state": "idle", "pid": os.getpid(), "started": now_iso(), "step": None, "tier": None,
                     "model": None, "attempt": 0, "cost_usd": 0.0, "steps": {}, "acceptance": None,
                     "message": "", "updated": now_iso()}
        old = RELAY / "status.json"
        if old.exists():
            try:
                prev = json.loads(old.read_text())
                self.data["steps"] = prev.get("steps", {})
                self.data["cost_usd"] = prev.get("cost_usd", 0.0)
            except Exception:
                pass

    def set(self, **kw) -> None:
        self.data.update(kw)
        self.data["updated"] = now_iso()
        RELAY.mkdir(exist_ok=True)
        tmp = RELAY / "status.json.tmp"
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(RELAY / "status.json")

    def step(self, sid: str, **kw) -> None:
        self.data["steps"].setdefault(sid, {}).update(kw)
        self.set()


# ---------- git and tests ----------

def sh(cmd, timeout: int = 900, shell: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout, shell=shell, env=env)


def git(*args: str) -> str:
    return sh(["git", *args]).stdout.strip()


IGNORE_EXISTING = [".relay/", "__pycache__/", "*.pyc", ".pytest_cache/"]


def ensure_git(cfg: dict | None = None) -> None:
    if cfg and existing_repo(cfg):
        # A worktree of the user's repo: never touch its .gitignore. Our ignores go in the repo's local exclude
        # file, which nothing commits.
        ex = Path(git("rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        ex.parent.mkdir(parents=True, exist_ok=True)
        have = ex.read_text().splitlines() if ex.exists() else []
        want = IGNORE_EXISTING + [f"/{n}" for n in cfg.get("link", [])]
        missing = [w for w in want if w not in have]
        if missing:
            ex.write_text("\n".join(have + ["# Crew Chief"] + missing) + "\n")
        return
    if not (ROOT / ".git").exists():
        sh(["git", "init", "-q"])
    gi = ROOT / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    want = [".relay/logs/", ".relay/ui/", ".relay/status.json", ".relay/status.json.tmp", ".relay/run.log", ".relay/review.log",
            ".relay/pid", ".env", "__pycache__/", "*.pyc", ".pytest_cache/", "node_modules/"]
    missing = [w for w in want if w not in lines]
    if missing:
        gi.write_text("\n".join(lines + missing) + "\n")
    if not git("rev-parse", "--verify", "-q", "HEAD"):
        sh(["git", "add", "-A"])
        sh(["git", "commit", "-q", "-m", "relay: initial state", "--allow-empty"])


def snapshot() -> str:
    """A fingerprint of the working tree's content (committed or not), ignoring commit history."""
    idx = Path(git("rev-parse", "--path-format=absolute", "--git-path", "relay-snapshot-index"))
    env = {**os.environ, "GIT_INDEX_FILE": str(idx)}
    subprocess.run(["git", "add", "-A"], cwd=ROOT, env=env, capture_output=True)
    tree = subprocess.run(["git", "write-tree"], cwd=ROOT, env=env, capture_output=True, text=True).stdout.strip()
    idx.unlink(missing_ok=True)
    return tree


def run_cmd(cmd: str, timeout: int, env: dict | None = None) -> tuple[bool, str]:
    try:
        r = sh(cmd, timeout=timeout, shell=True, env=env)
    except subprocess.TimeoutExpired:
        return False, f"command timed out: {cmd}"
    return r.returncode == 0, (r.stdout + r.stderr)[-4000:]


def restore(tree: str, head: str, plan_text: str) -> None:
    """Put the project back as it was before a session that didn't really run."""
    if git("rev-parse", "HEAD") != head:
        sh(["git", "reset", "-q", "--hard", head])
    sh(["git", "reset", "-q", "--hard", "HEAD"])
    sh(["git", "clean", "-qfd", "-e", ".relay"])
    (DOCS / "PLAN.md").write_text(plan_text)


def set_aside_unfinished(label: str) -> str:
    """Move uncommitted work left by an interrupted session into a git stash, so the next session starts from the
    last verified commit. Returns a note for the log, or '' if the tree was clean. Nothing is deleted."""
    dirty = sh(["git", "status", "--porcelain", "--", ".", ":(exclude).relay"]).stdout.strip()
    if not dirty:
        return ""
    r = sh(["git", "stash", "push", "-u", "-q", "-m", f"crew chief: unfinished {label}", "--", ".", ":(exclude).relay"])
    if r.returncode != 0:
        return ""
    n = len(dirty.splitlines())
    return (f"Set aside {n} changed file(s) from the interrupted {label} so it restarts clean. "
            f"They're in `git stash list` if you want them.")


def commit_all(msg: str) -> None:
    sh(["git", "add", "-A"])
    sh(["git", "commit", "-q", "-m", msg])


# ---------- sessions ----------

def hidden_rules(cfg: dict) -> list[str]:
    d = cfg["acceptance"].get("dir")
    if not d:
        return []
    p = str(Path(os.path.expanduser(d)).resolve())
    return [f"Read(/{p}/**)", f"Edit(/{p}/**)", f"Write(/{p}/**)"]


# ---------- Muse bridge ----------
# A model with a "bridge" block runs on Muse Inference (OpenAI-style) through engine/muse_bridge.py, which the
# engine starts on a background thread the first time a session needs it and keeps for the rest of the run.
BRIDGES: dict = {}


def with_bridge(model: dict) -> dict:
    b = model.get("bridge")
    if not b:
        return model
    up = b.get("upstream", "http://localhost:8010/v1").rstrip("/")
    if up not in BRIDGES:
        sys.path.insert(0, str(ENGINE))
        import muse_bridge
        BRIDGES[up] = muse_bridge.Bridge(up, b.get("model", ""), int(b.get("port", 8012))).start()
        print(f"   Muse bridge on {BRIDGES[up].url} for {BRIDGES[up].model} at {up}", flush=True)
    br = BRIDGES[up]
    name = model.get("model") or br.model
    env = {"ANTHROPIC_BASE_URL": br.url, "ANTHROPIC_AUTH_TOKEN": "local", "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
           "ANTHROPIC_DEFAULT_OPUS_MODEL": name, "ANTHROPIC_DEFAULT_SONNET_MODEL": name,
           "ANTHROPIC_DEFAULT_HAIKU_MODEL": name, "CLAUDE_CODE_SUBAGENT_MODEL": name,
           # A dense 30B model on a laptop is slow; give each API call plenty of time.
           "API_TIMEOUT_MS": "1800000", **model.get("env", {})}
    return {**model, "env": env}


def bridge_upstream_up(model: dict) -> bool:
    sys.path.insert(0, str(ENGINE))
    import muse_bridge
    up = model["bridge"].get("upstream", "http://localhost:8010/v1")
    return muse_bridge.upstream_ok(re.sub(r"/v1/?$", "", up))


def is_local_model(model: dict) -> bool:
    return bool(model.get("bridge") or local_base(model))


def local_up(model: dict) -> bool:
    return bridge_upstream_up(model) if model.get("bridge") else server_up(local_base(model))


REASONING = ("low", "medium", "high", "xhigh")


def model_variant(model: dict, step: dict, tier_try: int) -> tuple[dict, str]:
    """For a model that takes a reasoning level in its name (Glimmer through the bridge): pick the level from the
    step's difficulty, one level higher for each retry on the same tier, before the step escalates."""
    policy = model.get("reasoning")
    if not policy:
        return model, ""
    base = policy.get(step.get("difficulty", "medium"), "medium")
    i = min(len(REASONING) - 1, REASONING.index(base if base in REASONING else "medium") + max(0, tier_try - 1))
    level = REASONING[i]
    name = f"{model['model'].split('@')[0]}@{level}"
    env = {k: (name if k.startswith("ANTHROPIC_DEFAULT_") or k == "CLAUDE_CODE_SUBAGENT_MODEL" else v)
           for k, v in model.get("env", {}).items()}
    return {**model, "model": name, "env": env}, level


def session(cfg: dict, model_name: str, prompt: str, tag: str, tier: str = "", tools: bool = True,
            allowed: list[str] | None = None, variant: dict | None = None) -> dict:
    """One CLI session. allowed narrows the tools (the screen reviewer gets Read only). variant replaces the
    model's settings for this session (a reasoning level, say)."""
    prompt = docs_text(cfg, prompt)
    model = with_bridge(variant or cfg["models"][model_name])
    harness = model.get("harness", "claude")
    started = time.time()
    try:
        env = model_env(model)
    except RuntimeError as e:
        return log_session({"tag": tag, "tier": tier, "model": model.get("model"), "harness": harness,
                            "seconds": 0, "exit": None, "timed_out": False, "turns": None, "cost_usd": 0,
                            "is_error": True, "summary": "", "stderr": str(e)}, "")
    if harness == "claude":
        cmd = [claude_bin(), "-p", prompt, "--model", model["model"], "--output-format", "json",
               "--no-session-persistence", "--setting-sources", "project,local"]
        if model.get("system_append"):
            # A model-specific line for the system prompt, such as Muse Glimmer's "Reasoning strength: medium".
            cmd += ["--append-system-prompt", model["system_append"]]
        if allowed is not None:
            cmd += ["--max-turns", "30", "--permission-mode", "dontAsk", "--allowedTools", *allowed,
                    "--disallowedTools", "Edit", "Write", "Bash", "NotebookEdit", *cfg["disallowed_tools"],
                    *hidden_rules(cfg)]
        elif tools:
            cmd += ["--max-turns", str(cfg["max_turns"]), "--permission-mode", "dontAsk",
                    "--allowedTools", *cfg["allowed_tools"],
                    "--disallowedTools", *cfg["disallowed_tools"], *hidden_rules(cfg)]
        else:
            cmd += ["--max-turns", "1", "--tools", ""]
    else:
        template = cfg["harnesses"].get(harness)
        if not template:
            raise RuntimeError(f"no harness template for '{harness}'")
        cmd = [part.replace("{model}", model["model"]).replace("{prompt}", prompt) for part in template]
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
    except FileNotFoundError as e:
        return log_session({"tag": tag, "tier": tier, "model": model["model"], "harness": harness, "seconds": 0,
                            "exit": None, "timed_out": False, "turns": None, "cost_usd": 0, "is_error": True,
                            "summary": "", "stderr": f"cannot start {cmd[0]}: {e}"}, "")
    CURRENT["proc"] = proc
    try:
        out, err = proc.communicate(timeout=cfg["step_timeout_min"] * 60)
        timed_out = False
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        out, err = proc.communicate()
        timed_out = True
    finally:
        CURRENT["proc"] = None
    result = {}
    if harness == "claude":
        try:
            result = json.loads(out)
        except Exception:
            pass
    tokens = None
    if harness == "claude":
        cost = result.get("total_cost_usd") or 0
    else:
        # Codex and Gemini CLIs report tokens, not dollars: estimate from the model's price per million tokens.
        tokens = parse_tokens(out + "\n" + err)
        cost = round((tokens or 0) / 1e6 * float(model.get("usd_per_mtok", 0)), 4)
    rec = {"tag": tag, "tier": tier, "model": model["model"], "harness": harness, "tokens": tokens,
           "seconds": round(time.time() - started), "exit": proc.returncode, "timed_out": timed_out,
           "turns": result.get("num_turns"), "cost_usd": cost if model.get("paid", True) else 0,
           "is_error": result.get("is_error"), "summary": str(result.get("result", out))[-1500:],
           "stderr": err[-1500:]}
    return log_session(rec, out)


TOKENS_RE = re.compile(r"tokens used[:\s]*([\d,]+)", re.IGNORECASE)


def parse_tokens(text: str) -> int | None:
    """The last 'tokens used N' a CLI printed (Codex prints it at the end of a run)."""
    found = TOKENS_RE.findall(text or "")
    return int(found[-1].replace(",", "")) if found else None


def log_session(rec: dict, raw: str) -> dict:
    LOGS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (LOGS / f"{stamp}-{rec['tag']}.json").write_text(json.dumps({**rec, "raw": raw[-20000:]}, indent=2))
    with open(LOGS / "runs.jsonl", "a") as f:
        f.write(json.dumps({**rec, "at": now_iso()}) + "\n")
    return rec


def ask_json(cfg: dict, model_name: str, prompt: str, tag: str) -> dict | None:
    """One tool-less call that must answer with a JSON object; None when it doesn't."""
    rec = session(cfg, model_name, prompt, tag, tools=False)
    text = rec["summary"]
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def log_decision(kind: str, step: str, data: dict) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / "decisions.jsonl", "a") as f:
        f.write(json.dumps({"at": now_iso(), "kind": kind, "step": step, **data}) + "\n")


# ---------- prompts ----------

PLANNER = """Read SPEC.md. Write PLAN.md and .relay/plan.json for a relay of short coding sessions.
PLAN.md: 8 to 20 steps, one line each, exactly:
  - [ ] S01: <what to build>. Done when: <a concrete check>
Every step leaves the test suite passing. Early steps set up the skeleton and test command.
Under the steps add "Notes for every session" with spec details that are easy to get wrong.
.relay/plan.json: {"steps": [{"id": "S01", "difficulty": "low|medium|high", "reason": "<one line>",
  "tier": "local|low|frontier", "check": "<command that tests only this step>", "verify": "tests"}]}
Tier rubric: high (new algorithm or math, dates and time zones, concurrency, security, money, a
cross-cutting change, or a point you had to decide) -> frontier; medium (clear business rules) -> low;
low (wiring, boilerplate, docs, tests from given cases) -> local.
Also create DECISIONS.md with choices the spec leaves open. Do not write any code."""

WORKER = """You are one session in a relay. Earlier sessions did earlier steps; later sessions do later ones.
Start by reading CLAUDE.md, HANDOFF.md, the relevant parts of SPEC.md, and DECISIONS.md.

Your step: {sid}: {text}

Do only this step. Write the code and its tests. Fix bugs you find in code this step touches; do not
just describe them. Never put step ids like {sid} in code, comments or file names.
This step's own check: {check}
Full test command: {test_cmd}
Both must pass when you finish. Then overwrite HANDOFF.md (under 40 lines): what you did, files
touched, anything half-finished, and what the next session should know. Add any new choices to
DECISIONS.md. {commit} Then stop.
{screens}{retry}"""

SCREENS_NOTE = """After the tests pass, the driver starts the app and a reviewer judges screenshots of it, in light and dark
mode, against the UI section of SPEC.md. Follow that section exactly: layout, columns and their order, labels, colors
that read well in both modes, and every empty, error and partial state. Each review state must open from its address
alone, as the UI section lists it.
"""

COMMIT_SELF = 'Commit with message "{sid}: <short summary>".'
COMMIT_DRIVER = "Do not run git commit; the driver commits your work once it is verified."

RETRY = """
A previous attempt at this step did not succeed. The driver reported:
{why}
Look at the current files and git log before you change anything. Fix the cause; do not start over unless you must."""

ACCEPT_RETRY = """
All steps were done, but hidden acceptance checks that this step owns failed. You cannot see those tests.
Failing checks, in plain English:
{checks}
Test output (assertions only):
{output}
Change the code so these checks hold, without breaking the visible tests."""

TRIAGE = """A coding session failed one step of a planned build. Decide what the driver does next.
Step: {sid}: {text}
Tier: {tier}. Attempts left on this tier: {left}.
Failure report:
{why}
Answer with only JSON: {{"action": "retry" or "escalate", "reason": "<one line>"}}.
Choose "escalate" when the same model is likely to fail again (it misunderstood the task, looped,
or the problem needs harder reasoning). Choose "retry" for a small, local mistake."""

JUDGE = """Decide whether a coding step meets its check. You see the check and the diff.
Check: {check}
Diff:
{diff}
Answer with only JSON: {{"pass": true or false, "confident": true or false, "reason": "<one line>"}}."""

REVIEWER = """All steps in PLAN.md are done. Review the whole project against SPEC.md.
Run the tests. Write REVIEW.md: spec requirements that are missing or wrong (with file and line),
risky code, and test gaps, most serious first. Do not change any code."""


# ---------- one step ----------

def total_cost(st: Status) -> float:
    return round(st.data.get("cost_usd", 0.0), 4)


# Test output meaning the hidden test file couldn't load at all, as opposed to a check that ran and failed.
NOT_YET_RE = re.compile(r"errors? during collection|ERROR collecting|ImportError while importing test module|"
                        r"does not provide an export named|Cannot find module|ERR_MODULE_NOT_FOUND")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]", "0.0.0.0")
# Text a CLI prints when the problem is its sign-in, key or quota, not the code.
ACCOUNT_RE = re.compile(r"invalid api key|invalid_api_key|please run /login|not logged in|log ?in again|"
                        r"authentication_error|oauth token (has )?expired|401 unauthorized|status 401|"
                        r"credit balance is too low|usage limit|quota exceeded|insufficient_quota|"
                        r"status 429|rate limit", re.IGNORECASE)


def local_base(model: dict) -> str:
    """The address of a model served on this Mac (LM Studio, Ollama, llama.cpp and others), or '' for a hosted model."""
    base = model.get("env", {}).get("ANTHROPIC_BASE_URL", "")
    host = re.sub(r"^https?://", "", base).split("/")[0].rsplit(":", 1)[0] if base else ""
    return base.rstrip("/") if host in LOCAL_HOSTS else ""


def server_up(base: str) -> bool:
    import urllib.request
    for path in ("/v1/models", "/health", "/"):
        try:
            with urllib.request.urlopen(base + path, timeout=3) as r:
                if r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True
        except Exception:
            continue
    return False


def wait_for_server(cfg: dict, st: Status, model: dict) -> None:
    """Hold until a local model server answers. Raises Blocked if it stays down past server_wait_min."""
    base = model["bridge"].get("upstream", "") if model.get("bridge") else local_base(model)
    if not base or local_up(model):
        return
    limit = time.time() + cfg.get("server_wait_min", 15) * 60
    msg = f"The local model server at {base} isn't answering. Waiting for it; start it again and the run carries on."
    st.set(state="stalled", message=msg)
    print("   " + msg, flush=True)
    poll = cfg.get("server_poll_s", 15)
    while time.time() < limit:
        time.sleep(min(poll, max(0.05, limit - time.time())))
        if local_up(model):
            print(f"   {base} is back.", flush=True)
            return
    raise Blocked(f"The local model server at {base} stopped answering. Start it, then Resume.")


# The server answered but doesn't have the model asked for. Claude Code says "There's an issue with the selected
# model"; servers say model_not_found or not_found_error. (Claude Code also warns "unrecognized_model" on stderr for
# every non-Anthropic model name, even when the run works, so that word alone means nothing.)
MODEL_MISSING_RE = re.compile(r"issue with the selected model|model_not_found|not_found_error|"
                              r"model .{0,60}(does not exist|not found|isn't available)", re.IGNORECASE)


def model_missing(rec: dict) -> str:
    """The run failed because its model isn't on the server, local or hosted; '' otherwise."""
    if not (rec.get("is_error") or rec.get("exit")):
        return ""
    summary = rec.get("summary") or ""
    text = (summary if len(summary) < 400 else "") + "\n" + re.sub(r"\[claude-code:unrecognized_model\][^\n]*", "", rec.get("stderr") or "")
    m = MODEL_MISSING_RE.search(text)
    return (summary.strip() or text.strip()).splitlines()[0][:300] if m else ""


def account_problem(rec: dict, model: dict) -> str:
    """A sign-in, key or quota problem from a hosted model's CLI, or ''. Local servers don't have accounts."""
    if is_local_model(model) or not (rec.get("is_error") or rec.get("exit")):
        return ""
    # The CLI's own error is short; a long final message is the worker talking about the project, which may
    # well mention 401s or rate limits of its own.
    summary = rec.get("summary") or ""
    text = f"{summary if len(summary) < 400 else ''}\n{rec.get('stderr', '')}"
    m = ACCOUNT_RE.search(text)
    return text.strip().splitlines()[-1][:300] if m and text.strip() else ""


EXISTING_NOTE = """## This is an existing codebase
You are changing a real project that people already use, on its own branch. Follow the code's existing style,
structure and conventions; read nearby code before adding new code. Change only what your step needs: no
reformatting, renaming or tidying of code you weren't asked to touch. Its own tests must keep passing. Don't edit the
project's CLAUDE.md, README or CI files unless your step says to."""


def attempt(cfg: dict, st: Status, step: dict, tier: str, why: str | None, n: int, accept_note: str = "",
            tier_try: int = 1) -> tuple[bool, str]:
    model_name = cfg["tiers"][tier]
    plan_text = (DOCS / "PLAN.md").read_text()
    before_tree, before_head = snapshot(), git("rev-parse", "HEAD")
    check = step["check"] or cfg["test_cmd"]
    retry = (RETRY.format(why=why) if why else "") + accept_note
    harness = cfg["models"][model_name].get("harness", "claude")
    commit = COMMIT_SELF.format(sid=step["id"]) if harness == "claude" else COMMIT_DRIVER
    screens = SCREENS_NOTE if step["verify"] == "ui" and (cfg.get("ui") or {}).get("launch") else ""
    prompt = WORKER.format(sid=step["id"], text=step["text"], check=check, test_cmd=cfg["test_cmd"], retry=retry,
                           commit=commit, screens=screens)
    if existing_repo(cfg):
        prompt = (ENGINE / "templates" / "RULES.md").read_text() + "\n" + EXISTING_NOTE + "\n\n" + prompt
    st.set(state="running", step=step["id"], tier=tier, model=cfg["models"][model_name]["model"], attempt=n,
           message=f"{step['id']} try {n} on {tier}")
    model = cfg["models"][model_name]
    wait_for_server(cfg, st, model)
    st.set(state="running", message=f"{step['id']} try {n} on {tier}")
    variant, level = model_variant(cfg["models"][model_name], step, tier_try)
    if level:
        print(f"   {step['id']} try {n} on {tier}: reasoning {level}", flush=True)
    rec = session(cfg, model_name, prompt, f"{step['id']}-try{n}-{tier}", tier=tier, variant=variant)
    st.data["cost_usd"] = st.data.get("cost_usd", 0.0) + (rec["cost_usd"] or 0)
    if is_local_model(model) and not rec["timed_out"] and (rec["is_error"] or rec["exit"]) and not local_up(model):
        # The server went away during the session: undo whatever half-finished work it left and try again, uncounted.
        restore(before_tree, before_head, plan_text)
        raise ServerDropped()
    missing = model_missing(rec)
    if missing:
        # Retrying or escalating can't fix a model the server doesn't have; it only spends the next tier's money.
        restore(before_tree, before_head, plan_text)
        raise Blocked(f"{model.get('label', model['model'])} isn't available on its server: {missing} "
                      "Check the model name and the server (or proxy), then Resume.")
    problem = account_problem(rec, model)
    if problem:
        restore(before_tree, before_head, plan_text)
        raise Blocked(f"{model.get('label', model['model'])} can't run: {problem}. "
                      "Check its sign-in, key or usage limit, then Resume.")
    if (DOCS / "PLAN.md").read_text() != plan_text:
        (DOCS / "PLAN.md").write_text(plan_text)
        commit_all(f"relay: restore PLAN.md after {step['id']} session")
    if rec["is_error"] and rec["exit"] is None:
        return False, "Session could not start: " + rec["stderr"]
    if rec["timed_out"]:
        return False, f"Session hit the {cfg['step_timeout_min']} minute limit."
    if snapshot() == before_tree:
        return False, "Session changed no files.\nIts last message:\n" + (rec["summary"] or rec["stderr"])
    if step["check"]:
        ok, out = run_cmd(step["check"], cfg["test_timeout_s"])
        if not ok:
            return False, f"The step's own check failed: {step['check']}\n{out}"
    ok, out = run_cmd(cfg["test_cmd"], cfg["test_timeout_s"])
    if not ok:
        return False, "The full test suite fails after the session.\n" + out
    if cfg.get("strict_checks") and step["covers"]:
        ok, failed, out = run_acceptance(cfg, only=step["covers"])
        deferred = ok is False and bool(NOT_YET_RE.search(out))
        if deferred:
            # The hidden test file can't even load: it imports something a later step builds. That's a plan
            # ordering problem, not this step's failure; the final acceptance run checks it once everything exists.
            ok = None
        if ok is False:
            checks = load_checks()
            names = failed or step["covers"]
            return False, ("Hidden acceptance checks this step completes failed. You cannot see those tests; make the code "
                           "do what each check says.\n" + "\n".join(f"- {c}: {checks.get(c, '')}" for c in names)
                           + "\nTest output (assertions only):\n" + assertion_lines(out, hidden_dir(cfg)))
        print(f"{step['id']} strict checks {', '.join(step['covers'])}: "
              + ("passed" if ok else "can't run yet (the hidden tests import something a later step builds); "
                 "they run at the end instead" if deferred else "no matching hidden tests, skipped"), flush=True)
    if step["verify"] == "ui" and cfg.get("ui_review", True):
        ok, why = review_screens(cfg, st, step, n)
        if not ok:
            return False, why
    if step["verify"] == "judge":
        commit_all(f"relay: {step['id']} work")
        diff = git("diff", before_head, "HEAD")[-12000:]
        verdict = judge(cfg, step, diff)
        if not verdict.get("pass"):
            return False, "The judge rejected the step: " + verdict.get("reason", "")
    return True, ""


def judge(cfg: dict, step: dict, diff: str) -> dict:
    prompt = JUDGE.format(check=step["text"], diff=diff)
    verdict = None
    if cfg.get("triage"):
        verdict = ask_json(cfg, cfg["triage"], prompt, f"{step['id']}-judge")
        log_decision("judge", step["id"], {"by": "triage", "verdict": verdict})
    if not verdict or not verdict.get("confident"):
        if cfg.get("reviewer"):
            verdict = ask_json(cfg, cfg["reviewer"], prompt, f"{step['id']}-judge-frontier")
            log_decision("judge", step["id"], {"by": "reviewer", "verdict": verdict})
    return verdict or {"pass": False, "reason": "no usable verdict"}


def triage(cfg: dict, step: dict, tier: str, why: str, left: int) -> str:
    if not cfg.get("triage") or left <= 0:
        return "escalate" if left <= 0 else "retry"
    ans = ask_json(cfg, cfg["triage"], TRIAGE.format(sid=step["id"], text=step["text"], tier=tier, left=left,
                                                     why=why[-3000:]), f"{step['id']}-triage")
    action = (ans or {}).get("action")
    if action not in ("retry", "escalate"):
        action = "escalate"  # unsure: go up a tier, never down
    log_decision("triage", step["id"], {"tier": tier, "action": action, "reason": (ans or {}).get("reason")})
    return action


def do_step(cfg: dict, st: Status, step: dict, start_tier: str | None = None, accept_note: str = "") -> tuple[bool, str, str]:
    ladder = tier_ladder(cfg, start_tier or step["tier"])
    why, n, tier = None, 0, ladder[0]
    started = time.time()
    st.step(step["id"], state="running", planned_tier=step["tier"])
    for tier in ladder:
        tries = cfg["frontier_attempts"] if tier == "frontier" else cfg["attempts_per_tier"]
        if step["verify"] == "ui" and tier == "frontier":
            # A screen review is feedback to act on: give the frontier model at least one revision after it.
            tries = max(tries, int(cfg.get("ui_frontier_attempts", 2)))
        for k in range(tries):
            if cfg["max_cost_usd"] and total_cost(st) >= cfg["max_cost_usd"]:
                return False, f"Spending cap of ${cfg['max_cost_usd']} reached.", "cost"
            n += 1
            drops = 0
            while True:
                try:
                    ok, why = attempt(cfg, st, step, tier, why, n, accept_note, tier_try=k + 1)
                    break
                except ServerDropped:
                    drops += 1
                    print(f"   {step['id']} try {n}: the local server dropped mid-session; not counted", flush=True)
                    if drops >= 3:
                        st.step(step["id"], state="paused", attempts=n)
                        return False, "The local model server keeps dropping mid-session. Check it, then Resume.", "blocked"
                except Blocked as e:
                    st.step(step["id"], state="paused", attempts=n)
                    return False, str(e), "blocked"
            if ok:
                st.step(step["id"], state="done", tier=tier, attempts=n, seconds=round(time.time() - started))
                return True, tier, ""
            print(f"   {step['id']} try {n} on {tier} failed: {why.splitlines()[0]}", flush=True)
            if triage(cfg, step, tier, why, tries - k - 1) == "escalate":
                break
    st.step(step["id"], state="failed", tier=tier, attempts=n, seconds=round(time.time() - started))
    return False, why or "", "failed"


# ---------- screens: screenshots and visual review ----------
# Tests can't see a screen. For a step whose verify is "ui", the engine starts the app, opens each review state the
# spec lists in a headless browser, in light and in dark mode, and a frontier model judges the screenshots against
# the spec's UI section. Standard library only: a small Chrome DevTools client over a hand-rolled WebSocket.

BROWSERS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
]
SCHEMES = ("light", "dark")


class ScreensUnavailable(Exception):
    """No browser to take screenshots with: the review is skipped, not failed."""


def find_browser(cfg: dict) -> str:
    import shutil
    if os.environ.get("RELAY_BROWSER") == "none":  # for tests, and to turn screenshots off on a machine
        return ""
    for c in [os.environ.get("RELAY_BROWSER", ""), (cfg.get("ui") or {}).get("browser", "")] + BROWSERS:
        if not c:
            continue
        p = c if os.path.isabs(c) else shutil.which(c)
        if p and os.path.exists(p):
            return p
    return ""


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_get(url: str, timeout: float = 3, method: str = "GET") -> tuple[int, bytes]:
    import urllib.request
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return 0, b""


class WebSocket:
    """Just enough of RFC 6455 to talk to Chrome's DevTools endpoint on localhost: text frames, masked from us."""

    def __init__(self, url: str, timeout: float = 30):
        import base64
        import socket
        m = re.match(r"ws://([^/:]+):(\d+)(/.*)", url)
        if not m:
            raise ValueError(f"not a ws:// address: {url}")
        self.sock = socket.create_connection((m.group(1), int(m.group(2))), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {m.group(3)} HTTP/1.1\r\nHost: {m.group(1)}:{m.group(2)}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("the browser closed the connection during the handshake")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("the browser refused the DevTools connection")
        self.buf = head.split(b"\r\n\r\n", 1)[1]

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise ConnectionError("the browser closed the DevTools connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text: str) -> None:
        import struct
        data = text.encode()
        n = len(data)
        head = bytes([0x81])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        import struct
        parts = []
        while True:
            b0, b1 = self._read(2)
            op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b1 & 0x80 else b""
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 0x8:
                raise ConnectionError("the browser closed the DevTools connection")
            if op == 0x9:  # ping
                continue
            if op in (0x1, 0x0):
                parts.append(data)
                if b0 & 0x80:
                    return b"".join(parts).decode()

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


class DevTools:
    def __init__(self, ws_url: str):
        self.ws, self.n = WebSocket(ws_url), 0

    def call(self, method: str, **params) -> dict:
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result", {})

    def eval(self, expr: str):
        return self.call("Runtime.evaluate", expression=expr, returnByValue=True).get("result", {}).get("value")


def wait_until_up(url: str, timeout: float, proc: subprocess.Popen | None = None) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False
        code, _ = http_get(url, timeout=2)
        if code and code < 500:
            return True
        time.sleep(0.3)
    return False


def stop_group(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass


def settle(dt: DevTools, min_s: float, max_s: float) -> None:
    """Wait for the page to finish drawing: loaded, then its text unchanged for a few polls. Apps such as Streamlit
    draw after the load event, over a socket, so 'loaded' alone is too early."""
    start, last, same = time.time(), None, 0
    time.sleep(min(min_s, 0.5))
    while time.time() - start < max_s:
        try:
            v = dt.eval("document.readyState + '|' + (document.body ? document.body.innerText.length : 0) + '|' + "
                        "document.querySelectorAll('*').length")
        except Exception:
            v = None
        same = same + 1 if v == last and v and v.startswith("complete") else 0
        last = v
        if same >= 3 and time.time() - start >= min_s:
            return
        time.sleep(0.4)


def capture_screens(cfg: dict, out_dir: Path) -> tuple[list[dict], str]:
    """Start the app, open every review state in light and dark mode, save PNGs. Returns the shots and the app's
    own output. Raises ScreensUnavailable when there is no browser or nothing to review, RuntimeError when the app
    won't start (that is the step's fault)."""
    import tempfile
    ui = cfg.get("ui") or {}
    states = [s for s in ui.get("states", []) if isinstance(s, dict)] or [{"name": "home", "path": "/"}]
    if not ui.get("launch"):
        raise ScreensUnavailable("the spec gives no command that starts the app")
    browser = find_browser(cfg)
    if not browser:
        raise ScreensUnavailable("no Chrome, Chromium, Edge or Brave found to take screenshots with")
    out_dir.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base = ui.get("url", "http://127.0.0.1:{port}").replace("{port}", str(port)).rstrip("/")
    w, h = int(ui.get("width", 1400)), int(ui.get("height", 1000))
    app_log = out_dir / "app.log"
    app = chrome = None
    try:
        with open(app_log, "w") as log:
            app = subprocess.Popen(ui["launch"].replace("{port}", str(port)), shell=True, cwd=ROOT, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log, start_new_session=True)
        if not wait_until_up(base + "/", float(ui.get("start_timeout_s", 60)), app):
            raise RuntimeError("The app didn't start for the screen review.\nCommand: " + ui["launch"].replace("{port}", str(port))
                               + "\nIts output:\n" + app_log.read_text()[-2500:])
        dport = free_port()
        profile = tempfile.mkdtemp(prefix="crew-chief-chrome-")
        args = [browser, "--headless=new", f"--remote-debugging-port={dport}", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--hide-scrollbars",
                "--disable-extensions", "--mute-audio", f"--window-size={w},{h}", "about:blank"]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            args.insert(1, "--no-sandbox")
        chrome = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        if not wait_until_up(f"http://127.0.0.1:{dport}/json/version", 30, chrome):
            raise ScreensUnavailable(f"the browser ({browser}) didn't start in headless mode")
        _, body = http_get(f"http://127.0.0.1:{dport}/json/list")
        pages = [t for t in json.loads(body or b"[]") if t.get("type") == "page"]
        if not pages:
            _, body = http_get(f"http://127.0.0.1:{dport}/json/new?about:blank", method="PUT")
            pages = [json.loads(body or b"{}")]
        dt = DevTools(pages[0]["webSocketDebuggerUrl"])
        import base64
        dt.call("Page.enable")
        dt.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=False)
        shots = []
        for i, s in enumerate(states):
            path = str(s.get("path") or "/")
            url = path if re.match(r"https?://", path) else base + ("" if path.startswith("/") else "/") + path
            url = url.replace("{port}", str(port))
            for scheme in SCHEMES:
                dt.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": scheme}])
                dt.call("Page.navigate", url=url)
                settle(dt, float(ui.get("settle_s", 2)), float(ui.get("max_wait_s", 20)))
                png = base64.b64decode(dt.call("Page.captureScreenshot", format="png")["data"])
                name = re.sub(r"[^a-z0-9]+", "-", str(s.get("name") or f"state{i + 1}").lower()).strip("-") or f"state{i + 1}"
                f = out_dir / f"{i + 1:02d}-{name}-{scheme}.png"
                f.write_bytes(png)
                shots.append({"state": s.get("name") or name, "look_for": s.get("look_for", ""), "scheme": scheme,
                              "url": url, "file": str(f)})
        dt.ws.close()
        return shots, app_log.read_text()[-2500:]
    finally:
        stop_group(chrome)
        stop_group(app)


UI_REVIEW = """Review the screens of an app against its spec. You are the design reviewer; do not change any code.
First read SPEC.md, above all its UI section, and PLAN.md to see which steps are done. Then open every screenshot
listed below with the Read tool and look at it closely. Each review state was opened in a {w}x{h} browser window,
once in light mode and once in dark mode.

The step just built: {sid}: {text}

Screenshots (state, mode, address, what the spec says should show):
{shots}

Fail the screens for any of these:
- text that is hard to read in either mode (low contrast, light text on a light background, dark on dark);
- anything the UI section decides that is missing or different: layout, which columns show and in what order,
  labels, colors, badges, empty, error and partial-match states;
- content the spec says should show that is cut off, hidden or scrolled out of reach;
- an error page, a traceback, an empty screen, raw debug output, overlapping elements.
Do not fail for taste where the spec leaves a choice open, or for parts that steps still to come will build.
Answer with only JSON: {{"pass": true or false, "problems": ["<one concrete problem each: which state and mode, what is wrong, what the spec asks for>"]}}"""


def review_screens(cfg: dict, st: Status, step: dict, n: int) -> tuple[bool, str]:
    """Screenshot the app and have the reviewer model judge it. Returns (ok, why). A missing browser skips the
    review (ok) with a note in the log; an app that won't start fails the step."""
    st.set(state="running", message=f"{step['id']} screen review")
    out_dir = RELAY / "ui" / f"{step['id']}-try{n}"
    try:
        shots, _ = capture_screens(cfg, out_dir)
    except ScreensUnavailable as e:
        print(f"   {step['id']} screen review skipped: {e}", flush=True)
        log_decision("screens", step["id"], {"skipped": str(e)})
        return True, ""
    except RuntimeError as e:
        return False, str(e)
    reviewer = cfg.get("reviewer") or cfg["tiers"].get("frontier")
    if not reviewer:
        print(f"   {step['id']} screen review skipped: no reviewer model", flush=True)
        return True, ""
    ui = cfg.get("ui") or {}
    lines = "\n".join(f"- {s['state']}, {s['scheme']} mode, {s['url']}: {s['file']}"
                      + (f"\n  should show: {s['look_for']}" if s.get("look_for") else "") for s in shots)
    prompt = UI_REVIEW.format(sid=step["id"], text=step["text"], shots=lines,
                              w=int(ui.get("width", 1400)), h=int(ui.get("height", 1000)))
    model = cfg["models"][reviewer]
    rec = session(cfg, reviewer, prompt, f"{step['id']}-screens{n}", tier="frontier", allowed=["Read"])
    st.data["cost_usd"] = st.data.get("cost_usd", 0.0) + (rec["cost_usd"] or 0)
    problem = account_problem(rec, model)
    if problem:
        raise Blocked(f"{model.get('label', model['model'])} can't review the screens: {problem}. "
                      "Check its sign-in, key or usage limit, then Resume.")
    verdict = None
    m = re.search(r"\{.*\}", rec["summary"] or "", re.DOTALL)
    if m:
        try:
            verdict = json.loads(m.group(0))
        except json.JSONDecodeError:
            verdict = None
    log_decision("screens", step["id"], {"try": n, "shots": len(shots), "verdict": verdict})
    if not isinstance(verdict, dict) or "pass" not in verdict:
        # A reviewer that didn't answer usably shouldn't cost the worker an attempt.
        print(f"   {step['id']} screen review gave no usable verdict; not counted against the step", flush=True)
        return True, ""
    if verdict.get("pass"):
        print(f"   {step['id']} screens passed review ({len(shots)} screenshots)", flush=True)
        return True, ""
    probs = [str(p) for p in verdict.get("problems") or []] or ["(the reviewer gave no details)"]
    return False, ("The screen review failed. A reviewer looked at screenshots of the running app, in light and dark "
                   "mode, against the UI section of SPEC.md and found:\n" + "\n".join(f"- {p}" for p in probs[:15])
                   + "\nFix each one so the screens match the spec.")


# ---------- acceptance ----------

def run_acceptance(cfg: dict, only: list[str] | None = None) -> tuple[bool | None, list[str], str]:
    """Run the hidden tests: all of them, or (strict mode) only those for the given check ids."""
    acc = cfg["acceptance"]
    d = acc.get("dir")
    if not d:
        return None, [], "no acceptance tests configured"
    d = str(Path(os.path.expanduser(d)).resolve())
    if not Path(d).exists():
        return None, [], f"acceptance folder not found: {d}"
    with hidden_open(cfg):
        return _run_hidden(cfg, acc, d, only)


def _run_hidden(cfg: dict, acc: dict, d: str, only: list[str] | None) -> tuple[bool | None, list[str], str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "src"), os.environ.get("PYTHONPATH", "")]),
           "ACCEPT_ROOT": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    if only:
        ids = [c.lower() for c in only]
        cmd = (acc["step_cmd"].replace("{dir}", shlex.quote(d))
               .replace("{k}", shlex.quote(" or ".join(f"test_{c}" for c in ids)))
               .replace("{pattern}", shlex.quote("|".join(f"test_{c}" for c in ids))))
        try:
            r = sh(cmd, timeout=cfg["test_timeout_s"], shell=True, env=env)
        except subprocess.TimeoutExpired:
            return False, [c.upper() for c in ids], "hidden tests timed out"
        out = (r.stdout + r.stderr)[-4000:]
        if r.returncode == 5:  # pytest: no tests matched these checks
            return None, [], out
        ok = r.returncode == 0
    else:
        ok, out = run_cmd(acc["cmd"].replace("{dir}", shlex.quote(d)), cfg["test_timeout_s"], env=env)
    bad = ("FAILED", "ERROR", "not ok")
    failed = sorted({m.group(1).upper() for line in out.splitlines() if any(b in line for b in bad)
                     for m in CHECK_ID_RE.finditer(line)})
    return ok, failed, out


def set_hidden_mode(cfg: dict, mode: int) -> None:
    """Lock (0o000) or unlock (0o700) the hidden tests folder. Workers run as the same user, so a locked folder
    can't be listed or read by any tool they use: Read, python3 -c, cat or a Codex sandbox."""
    d = hidden_dir(cfg)
    if d and Path(d).is_dir():
        os.chmod(d, mode)


class hidden_open:
    """Unlock the hidden folder for the length of a test run, then lock it again if it was locked."""
    def __init__(self, cfg: dict):
        self.cfg, self.was_locked = cfg, False

    def __enter__(self):
        d = hidden_dir(self.cfg)
        if d and Path(d).is_dir():
            self.was_locked = (os.stat(d).st_mode & 0o777) == 0
            set_hidden_mode(self.cfg, 0o700)
        return self

    def __exit__(self, *exc):
        if self.was_locked:
            set_hidden_mode(self.cfg, 0o000)
        return False


def hidden_dir(cfg: dict) -> str:
    d = cfg["acceptance"].get("dir")
    return str(Path(os.path.expanduser(d)).resolve()) if d else ""


def load_checks() -> dict:
    pj = RELAY / "plan.json"
    if not pj.exists():
        return {}
    return {c["id"]: c.get("text", "") for c in json.loads(pj.read_text()).get("checks", [])}


def assertion_lines(out: str, hidden_dir: str = "") -> str:
    """Failure lines a worker may see: assertions and failing names, with every trace of where the tests live removed."""
    keep = [l for l in out.splitlines() if l.startswith("E ") or "assert" in l.lower() or "FAILED" in l]
    text = "\n".join(keep)
    if hidden_dir:
        text = text.replace(hidden_dir, "<hidden>")
    text = re.sub(r"\S*/acceptance/\S*", "<hidden test>", text)
    text = re.sub(r"[\w./<>-]*\.(py|mjs|js)\b(::)?", "", text)  # test file names and paths
    return text[-3000:]


def write_acceptance_report(ok: bool | None, failed: list[str], checks: dict) -> None:
    lines = ["# Acceptance", "", f"Run at {now_iso()}.", ""]
    if ok is None:
        lines.append("No acceptance tests were run.")
    else:
        lines += ["| Check | Result |", "| --- | --- |"]
        for cid, text in checks.items():
            lines.append(f"| {cid}: {text} | {'FAIL' if cid in failed else 'pass'} |")
        if not checks:
            lines.append(f"| all | {'pass' if ok else 'FAIL'} |")
    (DOCS / "ACCEPTANCE.md").write_text("\n".join(lines) + "\n")


def acceptance_phase(cfg: dict, st: Status) -> int:
    checks = load_checks()
    for rnd in range(cfg["acceptance"].get("rounds", 1) + 1):
        st.set(state="accepting", message="running hidden acceptance tests")
        ok, failed, out = run_acceptance(cfg)
        write_acceptance_report(ok, failed, checks)
        st.set(acceptance={"ok": ok, "failed": failed, "total": len(checks)})
        if ok is None or ok:
            commit_all("relay: acceptance report")
            deliver(cfg, st)
            st.set(state="done", message="all steps done" + ("" if ok is None else "; acceptance passed"))
            print("Acceptance: " + ("not configured" if ok is None else "passed"))
            return 0
        if rnd == cfg["acceptance"].get("rounds", 1):
            break
        owners = owners_of(failed)
        if not owners:
            break
        steps = {s["id"]: s for s in read_plan()}
        note = ACCEPT_RETRY.format(checks="\n".join(f"- {c}: {checks.get(c, '')}" for c in failed),
                                   output=assertion_lines(out, hidden_dir(cfg)))
        for sid in owners:
            print(f"Acceptance failed {', '.join(failed)}; reopening {sid} on frontier", flush=True)
            set_mark(sid, False)
            ok_step, _, kind = do_step(cfg, st, steps[sid], start_tier="frontier", accept_note=note)
            if ok_step:
                set_mark(sid, True)
                commit_all(f"relay: {sid} reworked for acceptance")
            else:
                set_mark(sid, True)
                commit_all(f"relay: {sid} rework failed")
    commit_all("relay: acceptance report")
    st.set(state="failed", message="acceptance checks failed: " + ", ".join(failed or ["see ACCEPTANCE.md"]))
    print("Acceptance failed. See ACCEPTANCE.md.")
    return 4


def owners_of(failed: list[str]) -> list[str]:
    owners = []
    steps = read_plan()
    for cid in failed:
        covering = [s["id"] for s in steps if cid in s["covers"]]
        if covering and covering[-1] not in owners:
            owners.append(covering[-1])
    return owners


# ---------- commands ----------

def cmd_prepare(cfg: dict | None = None) -> int:
    cfg = cfg or {}
    ensure_git(cfg)
    for name in ("HANDOFF.md", "DECISIONS.md"):
        if not (DOCS / name).exists():
            (DOCS / name).write_text(docs_text(cfg, (ENGINE / "templates" / name).read_text()))
    if not existing_repo(cfg) and not (ROOT / "CLAUDE.md").exists():
        (ROOT / "CLAUDE.md").write_text((ENGINE / "templates" / "RULES.md").read_text())
    if existing_repo(cfg):
        rc = prepare_existing(cfg)
        if rc:
            return rc
    commit_all("relay: prepare")
    return 0


def prepare_existing(cfg: dict) -> int:
    """Link the user's installed dependencies into this checkout, run any setup command, and make sure the
    project's own tests pass before anything changes: every step is judged against that suite."""
    src = Path(cfg.get("link_from") or "")
    for name in cfg.get("link", []):
        target, link = src / name, ROOT / name
        if cfg.get("link_from") and target.exists() and not link.exists() and not link.is_symlink():
            link.symlink_to(target)
            print(f"Linked {name} from {src}")
    if cfg.get("setup_cmd"):
        ok, out = run_cmd(cfg["setup_cmd"], cfg["test_timeout_s"])
        if not ok:
            print("The setup command failed:\n" + out[-3000:])
            return 5
    ok, out = run_cmd(cfg["test_cmd"], cfg["test_timeout_s"])
    RELAY.mkdir(exist_ok=True)
    (RELAY / "baseline.txt").write_text(out[-20000:])
    if not ok:
        print("The project's own tests don't pass before any change, so steps can't be judged by them.\n"
              "Fix them or narrow the test command, then start again.\n\n" + out[-3000:])
        return 4
    print("Baseline: the project's own tests pass.")
    return 0


def deliver(cfg: dict, st: Status) -> None:
    """Put the finished change on its own branch as one commit on top of where it started, without Crew Chief's
    working files, so it reads like any other change to review and merge."""
    base, branch = cfg.get("base_ref"), cfg.get("result_branch")
    if not (existing_repo(cfg) and base and branch):
        return
    idx = Path(git("rev-parse", "--path-format=absolute", "--git-path", "relay-deliver-index"))
    env = {**os.environ, "GIT_INDEX_FILE": str(idx)}

    def g(*a):
        return subprocess.run(["git", *a], cwd=ROOT, env=env, capture_output=True, text=True)

    g("read-tree", "HEAD")
    if cfg.get("docs_dir"):
        g("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", cfg["docs_dir"])
    tree = g("write-tree").stdout.strip()
    idx.unlink(missing_ok=True)
    title = ""
    spec = DOCS / "SPEC.md"
    if spec.exists():
        m = re.search(r"^#\s+(.+)$", spec.read_text(), re.MULTILINE)
        title = m.group(1).strip() if m else ""
    msg = (title or "Change built by Crew Chief") + "\n\n" + "\n".join(
        f"- {x['id']}: {x['text'].split('. Done when')[0][:150]}" for x in read_plan()) + "\n\nBuilt by Crew Chief.\n"
    commit = subprocess.run(["git", "commit-tree", tree, "-p", base, "-F", "-"], cwd=ROOT, input=msg,
                            capture_output=True, text=True).stdout.strip()
    if not commit:
        print("Couldn't make the result commit; the work is on this branch as it is.")
        return
    sh(["git", "branch", "-f", branch, commit])
    files = git("diff", "--name-only", base, commit).splitlines()
    st.set(result={"branch": branch, "commit": commit[:10], "base": base[:10], "files": len(files)})
    print(f"Result: branch {branch}, one commit on top of {base[:10]} changing {len(files)} file(s).")


def cmd_init(cfg: dict) -> int:
    if not (DOCS / "SPEC.md").exists():
        print("Write SPEC.md first.")
        return 1
    cmd_prepare(cfg)
    if not cfg.get("planner"):
        print("No planner model in .relay/relay.json.")
        return 1
    rec = session(cfg, cfg["planner"], PLANNER, "plan")
    if not read_plan():
        print("Planner did not produce a usable PLAN.md. See .relay/logs.")
        print(rec["summary"] or rec["stderr"])
        return 1
    commit_all("relay: plan")
    print(f"PLAN.md has {len(read_plan())} steps.")
    return 0


def cmd_run(cfg: dict, max_steps: int | None) -> int:
    ensure_git(cfg)
    st = Status()
    st.set(state="running", message="starting")
    (RELAY / "pid").write_text(str(os.getpid()))
    done_now = 0
    set_hidden_mode(cfg, 0o000)
    note = set_aside_unfinished(f"work from {st.data.get('step') or 'the last run'}")
    if note:
        print(note, flush=True)
    try:
        while True:
            steps = read_plan()
            todo = [s for s in steps if not s["done"]]
            if not todo:
                return acceptance_phase(cfg, st)
            if max_steps is not None and done_now >= max_steps:
                st.set(state="stopped", message=f"stopped after {done_now} step(s) as asked")
                return 0
            step = todo[0]
            print(f"\n== {step['id']} [{step['tier']}]: {step['text'][:90]}", flush=True)
            ok, info, kind = do_step(cfg, st, step)
            if not ok:
                if kind in ("cost", "blocked"):
                    st.set(state="paused", message=info)
                    print(info)
                    return 3
                (DOCS / "HANDOFF.md").write_text(
                    f"# Relay stopped at {step['id']}\n\nEvery attempt failed. Last reason:\n\n```\n{info[-3000:]}\n```\n")
                commit_all(f"relay: stopped at {step['id']}")
                st.set(state="failed", message=f"{step['id']} failed on every tier")
                print(f"Stopped: {step['id']} failed on every tier. See HANDOFF.md.")
                return 2
            if step["verify"] == "human":
                commit_all(f"relay: {step['id']} built, waiting for approval")
                st.step(step["id"], state="waiting")
                st.set(state="waiting", message=f"{step['id']} is built and waits for your approval")
                print(f"{step['id']} waits for approval: relay.py approve {step['id']}")
                return 5
            if git("status", "--porcelain"):  # work a worker left uncommitted (Codex, Gemini)
                commit_all(f"{step['id']}: {step['text'][:60]}")
            set_mark(step["id"], True)
            commit_all(f"relay: {step['id']} verified")
            done_now += 1
    except Stopped:
        note = set_aside_unfinished(f"{st.data.get('step') or 'step'} work from a stopped run")
        if note:
            print(note, flush=True)
        st.set(state="stopped", message="stopped by you; resume to continue from the current step")
        print("Stopped.")
        return 130
    except Exception as e:  # keep the app informed, then fail loudly
        st.set(state="error", message=f"{type(e).__name__}: {e}")
        raise
    finally:
        set_hidden_mode(cfg, 0o700)
        (RELAY / "pid").unlink(missing_ok=True)


def cmd_approve(step_id: str) -> int:
    set_mark(step_id, True)
    commit_all(f"relay: {step_id} approved by a person")
    st = Status()
    st.step(step_id, state="done")
    st.set(state="idle", message=f"{step_id} approved")
    return 0


def cmd_accept(cfg: dict) -> int:
    return acceptance_phase(cfg, Status())


def cmd_status() -> int:
    steps = read_plan()
    print(f"{sum(s['done'] for s in steps)}/{len(steps)} steps done")
    for s in steps:
        print(f"  [{'x' if s['done'] else ' '}] {s['id']} {s['tier']:<8} {s['text'][:70]}")
    sp = RELAY / "status.json"
    if sp.exists():
        d = json.loads(sp.read_text())
        print(f"\nState: {d['state']}  {d['message']}  cost ${d.get('cost_usd', 0):.2f}")
    return 0


def cmd_screens(cfg: dict) -> int:
    try:
        shots, _ = capture_screens(cfg, RELAY / "ui" / "manual")
    except ScreensUnavailable as e:
        print(f"No screenshots: {e}.")
        return 1
    except RuntimeError as e:
        print(str(e))
        return 2
    for s in shots:
        print(f"{s['state']} ({s['scheme']}): {s['file']}")
    return 0


def cmd_review(cfg: dict) -> int:
    if not cfg.get("reviewer"):
        print("No reviewer model in .relay/relay.json.")
        return 1
    rec = session(cfg, cfg["reviewer"], REVIEWER, "review")
    print("REVIEW.md written." if (ROOT / "REVIEW.md").exists() else "No REVIEW.md. " + rec["summary"])
    return 0


def detach(a) -> int:
    """Re-run this command in a new session so it outlives whatever started it (the app's shell)."""
    RELAY.mkdir(parents=True, exist_ok=True)
    log_name = "review.log" if a.command == "review" else "run.log"
    args = [sys.executable, str(Path(__file__).resolve()), a.command, "--project", str(ROOT)]
    if a.step:
        args.insert(3, a.step)
    if a.steps is not None:
        args += ["--steps", str(a.steps)]
    with open(RELAY / log_name, "a") as log:
        log.write(f"\n--- {now_iso()} {a.command} started\n")
        log.flush()
        child = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, close_fds=True)
    print(child.pid)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a planned project as a relay of short sessions.")
    ap.add_argument("command", choices=["prepare", "init", "run", "accept", "approve", "status", "review", "screens"])
    ap.add_argument("step", nargs="?", help="step id, for approve")
    ap.add_argument("--project", type=Path, help="project folder (default: current folder)")
    ap.add_argument("--steps", type=int, help="run at most this many steps, then stop")
    ap.add_argument("--detach", action="store_true",
                    help="start the command in its own session, logging to .relay/run.log, and return at once")
    a = ap.parse_args()
    if a.project:
        set_root(a.project)
        os.chdir(ROOT)
    if a.detach:
        return detach(a)
    signal.signal(signal.SIGTERM, on_term)
    if a.command == "status":
        return cmd_status()
    cfg = load_config() if (RELAY / "relay.json").exists() else None
    if cfg:
        set_docs(cfg)
        if existing_repo(cfg):
            # This checkout's code must win over an editable install of the user's main checkout in a venv.
            os.environ["PYTHONPATH"] = os.pathsep.join(
                p for p in [str(ROOT), str(ROOT / "src"), os.environ.get("PYTHONPATH", "")] if p)
    if a.command == "prepare":
        return cmd_prepare(cfg)
    if a.command == "approve":
        if not a.step:
            print("Which step? relay.py approve S05")
            return 1
        return cmd_approve(a.step)
    if cfg is None:
        print("No .relay/relay.json in this project.")
        return 1
    if a.command == "init":
        return cmd_init(cfg)
    if a.command == "run":
        return cmd_run(cfg, a.steps)
    if a.command == "accept":
        return cmd_accept(cfg)
    if a.command == "screens":
        return cmd_screens(cfg)
    return cmd_review(cfg)


if __name__ == "__main__":
    sys.exit(main())
