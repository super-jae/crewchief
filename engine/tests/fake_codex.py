#!/usr/bin/env python3
"""Stand-in for `codex exec`: does the step's work without committing, then prints a token count like Codex."""
import json, os, re, sys
from pathlib import Path
prompt = sys.argv[-1]
state = Path(os.environ["FAKE_STATE"])
with open(state / "calls.jsonl", "a") as f:
    f.write(json.dumps({"kind": "codex", "model": sys.argv[sys.argv.index("--model") + 1], "key": os.environ.get("OPENAI_API_KEY"), "codex_home": os.environ.get("CODEX_HOME"), "prompt": prompt}) + "\n")
sid = re.search(r"Your step: (S\d+):", prompt).group(1).lower()
Path(f"m_{sid}.py").write_text("def f():\n    return 1\n")
Path(f"test_{sid}.py").write_text(f"from m_{sid} import f\n\ndef test_f():\n    assert f() == 1\n")
print("codex\nDone.\ntokens used\n250,000")
