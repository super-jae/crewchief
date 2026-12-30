#!/usr/bin/env python3
"""Stand-in for the `claude` CLI so the engine can be tested without a model.

Per-step behaviour comes from $FAKE_STATE/behavior.json, e.g. {"S02": ["fail", "fail", "ok"]}.
Outcomes: ok (code + passing test, committed), fail (failing test), noop (no change),
tick (passing work that also ticks its own PLAN.md box), authfail (CLI signed out),
drop (local server dies mid-session). Default is ok.
Tool-less calls (triage, judge) answer from $FAKE_STATE/answers.json, keyed "triage" / "judge".
The screen reviewer answers from answers.json "screens": a list of verdicts used in turn (default: pass), and
records which screenshot files it was given and whether they exist.
Every call is logged to $FAKE_STATE/calls.jsonl.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

state = Path(os.environ["FAKE_STATE"])
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
model = args[args.index("--model") + 1]
disallowed = []
if "--disallowedTools" in args:
    disallowed = args[args.index("--disallowedTools") + 1:]
kind = "work"
if prompt.startswith("A coding session failed"):
    kind = "triage"
elif prompt.startswith("Decide whether"):
    kind = "judge"
elif prompt.startswith("Read SPEC.md"):
    kind = "plan"
elif prompt.startswith("Review the screens"):
    kind = "screens"
allowed = []
if "--allowedTools" in args:
    i = args.index("--allowedTools") + 1
    while i < len(args) and not args[i].startswith("--"):
        allowed.append(args[i])
        i += 1
with open(state / "calls.jsonl", "a") as f:
    f.write(json.dumps({"kind": kind, "model": model, "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
                        "system_append": args[args.index("--append-system-prompt") + 1] if "--append-system-prompt" in args else None,
                        "key": os.environ.get("OPENAI_API_KEY"), "disallowed": disallowed,
                        "tools_off": "--tools" in args, "allowed": allowed, "prompt": prompt,
                        "shots": [[p, os.path.getsize(p) if os.path.exists(p) else 0]
                                  for p in re.findall(r"(/\S+\.png)", prompt)]}) + "\n")


def done(msg, cost=0.0):
    print(json.dumps({"result": msg, "num_turns": 3, "total_cost_usd": cost, "is_error": False}))
    sys.exit(0)


answers = json.loads((state / "answers.json").read_text()) if (state / "answers.json").exists() else {}
if kind in ("triage", "judge"):
    done(json.dumps(answers.get(kind, {"action": "retry"} if kind == "triage" else
                                {"pass": True, "confident": True, "reason": "ok"})))

if kind == "screens":
    seq = answers.get("screens", [{"pass": True, "problems": []}])
    cp = state / "screens_count"
    k = int(cp.read_text()) if cp.exists() else 0
    cp.write_text(str(k + 1))
    done(json.dumps(seq[min(k, len(seq) - 1)]))

if kind == "plan":
    Path("PLAN.md").write_text("# Plan\n\n- [ ] S01: add one. Done when: test passes\n")
    done("planned")

sid = re.search(r"Your step: (S\d+):", prompt).group(1)
beh = json.loads((state / "behavior.json").read_text()) if (state / "behavior.json").exists() else {}
counts_p = state / "counts.json"
counts = json.loads(counts_p.read_text()) if counts_p.exists() else {}
n = counts.get(sid, 0)
counts[sid] = n + 1
counts_p.write_text(json.dumps(counts))
outcomes = beh.get(sid, ["ok"])
outcome = outcomes[min(n, len(outcomes) - 1)]
cost = float(answers.get("cost", 0))

if outcome == "noop":
    done("I thought about it", cost)
hidden = os.environ.get("FAKE_HIDDEN")
if hidden:
    with open(state / "hidden_modes.txt", "a") as f:
        f.write(oct(os.stat(hidden).st_mode & 0o777) + "\n")
if outcome == "nomodel":
    print(json.dumps({"result": "There's an issue with the selected model (openai/x). It may not exist or you may not have access to it. Run --model to pick a different model.", "is_error": True, "num_turns": 1}))
    print('[claude-code:unrecognized_model] {"model":"openai/x"}', file=sys.stderr)
    sys.exit(1)
if outcome == "authfail":
    print(json.dumps({"result": "Invalid API key · Please run /login", "is_error": True, "num_turns": 1}))
    sys.exit(1)
if outcome == "drop":  # the local server dies mid-session, leaving half-done work behind
    Path("half_done.py").write_text("x = 1\n")
    import time
    (state / "server_down").write_text(str(time.time() + 1.0))
    print(json.dumps({"result": "API Error: Connection error.", "is_error": True, "num_turns": 2}))
    sys.exit(1)
low = sid.lower()
Path(f"try_{low}.txt").write_text(str(n + 1))  # a real retry changes something
Path(f"m_{low}.py").write_text(f"def f():\n    return {'1' if outcome != 'fail' else '0'}\n")
Path(f"test_{low}.py").write_text(f"from m_{low} import f\n\ndef test_f():\n    assert f() == 1\n")
if "hidden acceptance checks" in prompt or (os.environ.get("FAKE_ONLY_SMART_FIXES") and model == "opus"):
    if not os.environ.get("FAKE_ONLY_SMART_FIXES") or model == "opus":
        Path("accept.txt").write_text("fixed\n")
if outcome == "tick":
    p = Path("PLAN.md")
    p.write_text(p.read_text().replace(f"- [ ] {sid}", f"- [x] {sid}"))
Path("HANDOFF.md").write_text(f"did {sid}\n")
subprocess.run(["git", "add", "-A"], capture_output=True)
subprocess.run(["git", "commit", "-q", "-m", f"{sid}: work"], capture_output=True)
done(f"{sid} {outcome}", cost)
