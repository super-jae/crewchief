"""Tests for the Crew Chief engine, using tests/fake_claude.py in place of Claude Code."""
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).resolve().parent / "fake_claude.py"

PLAN = ("# Plan\n\n- [ ] S01: wiring. Done when: test passes\n"
        "- [ ] S02: rules. Done when: test passes\n"
        "- [ ] S03: date math. Done when: test passes\n")
PLAN_JSON = {"steps": [{"id": "S01", "tier": "local"}, {"id": "S02", "tier": "low"},
                       {"id": "S03", "tier": "frontier", "covers": ["C01"]}],
             "checks": [{"id": "C01", "text": "an accept file exists"}]}


def start_fake_server(state):
    """A stand-in local model server. It answers 503 while $state/server_down exists; a number in that file is the
    time it comes back up."""
    flag = state / "server_down"

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            down = flag.exists()
            if down:
                txt = flag.read_text().strip()
                if txt and time.time() >= float(txt):
                    flag.unlink(missing_ok=True)
                    down = False
            self.send_response(503 if down else 200)
            self.end_headers()
            self.wfile.write(b'{"data":[]}')

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def base_config(tmp_path, base="http://localhost:8000"):
    return {
        "server_poll_s": 0.2,
        "models": {
            "local-llm": {"model": "local-model", "paid": False, "env": {"ANTHROPIC_BASE_URL": base}},
            "sonnet": {"model": "sonnet"},
            "opus": {"model": "opus"},
            "haiku": {"model": "haiku"},
        },
        "tiers": {"local": "local-llm", "low": "sonnet", "frontier": "opus"},
        "planner": "opus", "reviewer": "opus", "triage": "",
        "test_cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider",
        "test_timeout_s": 60,
    }


@pytest.fixture
def project(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".relay").mkdir(parents=True)
    (proj / "SPEC.md").write_text("Build three functions.\n")
    (proj / "PLAN.md").write_text(PLAN)
    (proj / ".relay" / "plan.json").write_text(json.dumps(PLAN_JSON))
    state = tmp_path / "state"
    state.mkdir()
    srv = start_fake_server(state)
    server = f"http://127.0.0.1:{srv.server_address[1]}"
    cfg = base_config(tmp_path, server)
    shim = tmp_path / "claude"
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    shim.chmod(0o755)
    env = {**os.environ, "RELAY_CLAUDE_BIN": str(shim), "FAKE_STATE": str(state), "HOME": str(tmp_path),
           "PYTHONDONTWRITEBYTECODE": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    env.pop("ANTHROPIC_BASE_URL", None)
    site = str(Path(pytest.__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [site, env.get("PYTHONPATH")]))

    class P:
        root = proj
        base = server
        flags = state

        def config(self, **kw):
            c = {**cfg, **kw}
            (proj / ".relay" / "relay.json").write_text(json.dumps(c))

        def relay(self, *a, extra_env=None):
            return subprocess.run([sys.executable, str(ENGINE / "relay.py"), *a, "--project", str(proj)],
                                  env={**env, **(extra_env or {})}, capture_output=True, text=True, timeout=300)

        def calls(self, kind="work"):
            p = state / "calls.jsonl"
            rows = [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []
            return [r for r in rows if kind is None or r["kind"] == kind]

        def behave(self, b):
            (state / "behavior.json").write_text(json.dumps(b))

        def answer(self, a):
            (state / "answers.json").write_text(json.dumps(a))

        def marks(self):
            return [l[:5] for l in (proj / "PLAN.md").read_text().splitlines() if l.startswith("- [")]

        def status(self):
            return json.loads((proj / ".relay" / "status.json").read_text())

    p = P()
    p.config()
    assert p.relay("prepare").returncode == 0
    yield p
    srv.shutdown()


def test_each_step_runs_on_its_planned_tier(project):
    r = project.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert project.marks() == ["- [x]"] * 3
    assert [c["model"] for c in project.calls()] == ["local-model", "sonnet", "opus"]
    assert project.calls()[0]["base_url"] == project.base
    assert project.calls()[1]["base_url"] is None
    st = project.status()
    assert st["state"] == "done"
    assert {k: v["tier"] for k, v in st["steps"].items()} == {"S01": "local", "S02": "low", "S03": "frontier"}


def test_unassigned_tier_falls_through_to_the_next_one_up(project):
    project.config(tiers={"local": "local-llm", "low": "", "frontier": "opus"})
    project.relay("run")
    assert [c["model"] for c in project.calls()] == ["local-model", "opus", "opus"]


def test_two_failures_move_a_step_up_one_tier(project):
    project.behave({"S01": ["fail", "noop", "ok"]})
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [c["model"] for c in project.calls()] == ["local-model", "local-model", "sonnet"]
    assert project.status()["steps"]["S01"] == {**project.status()["steps"]["S01"], "tier": "low", "attempts": 3}


def test_failure_on_every_tier_stops_the_run(project):
    project.behave({"S01": ["fail"]})
    r = project.relay("run")
    assert r.returncode == 2
    assert [c["model"] for c in project.calls()] == ["local-model", "local-model", "sonnet", "sonnet", "opus"]
    assert project.status()["state"] == "failed"
    assert "Relay stopped at S01" in (project.root / "HANDOFF.md").read_text()


def test_triage_can_escalate_after_one_failure(project):
    project.config(triage="haiku")
    project.answer({"triage": {"action": "escalate", "reason": "misread the task"}})
    project.behave({"S01": ["fail", "ok"]})
    project.relay("run", "--steps", "1")
    assert [c["model"] for c in project.calls()] == ["local-model", "sonnet"]
    tri = project.calls("triage")
    assert len(tri) == 1 and tri[0]["model"] == "haiku" and tri[0]["tools_off"]
    log = (project.root / ".relay" / "logs" / "decisions.jsonl").read_text()
    assert "misread the task" in log


def test_unclear_triage_answer_escalates(project):
    project.config(triage="haiku")
    project.answer({"triage": {"action": "maybe"}})
    project.behave({"S01": ["fail", "ok"]})
    project.relay("run", "--steps", "1")
    assert [c["model"] for c in project.calls()] == ["local-model", "sonnet"]


def test_step_check_failure_counts_as_a_failed_attempt(project):
    pj = json.loads(json.dumps(PLAN_JSON))
    pj["steps"][0]["check"] = "test -f must_exist.txt"
    (project.root / ".relay" / "plan.json").write_text(json.dumps(pj))
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 2
    assert "S01 try 1 on local failed: The step's own check failed" in r.stdout


def test_driver_owns_plan_md(project):
    project.behave({"S01": ["tick"]})
    project.relay("run", "--steps", "1")
    assert project.marks() == ["- [x]", "- [ ]", "- [ ]"]


def test_hidden_acceptance_failure_reopens_the_owning_step_on_frontier(project, tmp_path):
    acc = tmp_path / "acceptance" / "proj"
    acc.mkdir(parents=True)
    (acc / "test_hidden.py").write_text(
        "import os\nfrom pathlib import Path\n\n"
        "def test_c01_accept_file():\n    assert (Path(os.environ['ACCEPT_ROOT']) / 'accept.txt').exists()\n")
    project.config(acceptance={"dir": str(acc), "cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}}"})
    r = project.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    work = project.calls()
    assert [c["model"] for c in work] == ["local-model", "sonnet", "opus", "opus"]
    assert "hidden acceptance checks" in work[-1]["prompt"]
    assert str(acc) not in work[-1]["prompt"]
    st = project.status()
    assert st["state"] == "done" and st["acceptance"]["ok"] is True
    assert "| C01: an accept file exists | pass |" in (project.root / "ACCEPTANCE.md").read_text()
    # Workers are told not to read the hidden folder.
    assert any(str(acc.resolve()) in rule for rule in work[0]["disallowed"])


def test_acceptance_that_keeps_failing_ends_as_failed(project, tmp_path):
    acc = tmp_path / "acc"
    acc.mkdir()
    (acc / "test_hidden.py").write_text("def test_c01_never():\n    assert False\n")
    project.config(acceptance={"dir": str(acc), "cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}}"})
    r = project.relay("run")
    assert r.returncode == 4
    assert project.status()["state"] == "failed"
    assert "| C01: an accept file exists | FAIL |" in (project.root / "ACCEPTANCE.md").read_text()


def test_spending_cap_pauses_the_run(project):
    project.config(max_cost_usd=0.5)
    project.answer({"cost": 0.6})
    r = project.relay("run")
    assert r.returncode == 3
    st = project.status()
    assert st["state"] == "paused" and "cap" in st["message"]
    # The local model is free; S02 on a paid model reaches the cap, so S03 never starts.
    assert len(project.calls()) == 2 and project.marks() == ["- [x]", "- [x]", "- [ ]"]


def test_human_step_waits_until_approved(project):
    pj = json.loads(json.dumps(PLAN_JSON))
    pj["steps"][1]["verify"] = "human"
    (project.root / ".relay" / "plan.json").write_text(json.dumps(pj))
    r = project.relay("run")
    assert r.returncode == 5
    assert project.status()["state"] == "waiting"
    assert project.marks() == ["- [x]", "- [ ]", "- [ ]"]
    assert project.relay("approve", "S02").returncode == 0
    r = project.relay("run")
    assert r.returncode == 0
    assert project.marks() == ["- [x]"] * 3


def test_judge_step_falls_back_to_reviewer_when_not_confident(project):
    pj = json.loads(json.dumps(PLAN_JSON))
    pj["steps"][0]["verify"] = "judge"
    (project.root / ".relay" / "plan.json").write_text(json.dumps(pj))
    project.config(triage="haiku")
    project.answer({"judge": {"pass": True, "confident": False}})
    project.relay("run", "--steps", "1")
    judges = project.calls("judge")
    assert [j["model"] for j in judges] == ["haiku", "opus"]


def test_keys_come_from_the_named_source_and_only_reach_that_worker(project):
    cfg = base_config(None, project.base)
    cfg["models"]["local-llm"]["keys"] = {"OPENAI_API_KEY": "env:SW_TEST_KEY"}
    project.config(models=cfg["models"])
    project.relay("run", "--steps", "2", extra_env={"SW_TEST_KEY": "sk-test-123"})
    calls = project.calls()
    assert calls[0]["key"] == "sk-test-123"
    assert calls[1]["key"] is None
    logs = "".join(p.read_text() for p in (project.root / ".relay" / "logs").glob("*"))
    assert "sk-test-123" not in logs


def test_missing_keychain_key_fails_the_attempt_cleanly(project):
    cfg = base_config(None, project.base)
    cfg["models"]["local-llm"]["keys"] = {"OPENAI_API_KEY": "keychain:nope"}
    cfg["tiers"] = {"local": "local-llm", "low": "", "frontier": ""}
    project.config(models=cfg["models"], tiers=cfg["tiers"])
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 2
    assert project.calls() == []
    assert "could not start" in (project.root / "HANDOFF.md").read_text()


def test_stop_signal_ends_the_worker_and_marks_the_run_stopped(project, tmp_path):
    slow = tmp_path / "slow_claude"
    slow.write_text("#!/bin/sh\necho 'half = 1' > half_done.py\necho started > " + str(tmp_path / "slow.txt")
                    + "\nexec sleep 60\n")
    slow.chmod(0o755)
    import signal as sig
    import time as t
    env = {**os.environ, "RELAY_CLAUDE_BIN": str(slow), "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    p = subprocess.Popen([sys.executable, str(ENGINE / "relay.py"), "run", "--project", str(project.root)],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(100):
        if (tmp_path / "slow.txt").exists():
            break
        t.sleep(0.1)
    p.send_signal(sig.SIGTERM)
    assert p.wait(timeout=20) == 130
    assert project.status()["state"] == "stopped"
    assert not (project.root / ".relay" / "pid").exists()
    # The stopped session's half-done work is set aside, not left for the next session to trip over.
    assert "Set aside 1 changed file" in p.stdout.read()
    assert not (project.root / "half_done.py").exists()
    stash = subprocess.run(["git", "stash", "list"], cwd=project.root, capture_output=True, text=True).stdout
    assert "crew chief: unfinished" in stash
    r = project.relay("run")                  # Resume
    assert r.returncode == 0, r.stdout + r.stderr
    assert project.marks() == ["- [x]"] * 3


def test_leftover_work_from_a_killed_run_is_set_aside_at_resume(project):
    (project.root / "stray.py").write_text("x = 1\n")
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Set aside 1 changed file" in r.stdout
    assert not (project.root / "stray.py").exists()


def test_detach_returns_at_once_and_the_run_continues_on_its_own(project):
    import time as t
    r = project.relay("run", "--detach")
    assert r.returncode == 0 and r.stdout.strip().isdigit()
    for _ in range(150):
        sp = project.root / ".relay" / "status.json"
        if sp.exists() and json.loads(sp.read_text())["state"] == "done":
            break
        t.sleep(0.2)
    assert project.status()["state"] == "done"
    assert project.marks() == ["- [x]"] * 3
    assert "run started" in (project.root / ".relay" / "run.log").read_text()


def test_detached_run_survives_its_launcher_being_killed(project, tmp_path):
    """The desktop app ends everything its shell started; a detached run must not go with it."""
    import signal as sig
    import time as t
    proj = project.root
    out = tmp_path / "launch.out"
    cmd = f'{sys.executable} {ENGINE / "relay.py"} run --detach --project {proj} > {out}; sleep 30'
    env = {**os.environ, "RELAY_CLAUDE_BIN": str(tmp_path / "claude"), "FAKE_STATE": str(tmp_path / "state"),
           "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "PYTHONPATH": str(Path(pytest.__file__).resolve().parents[1])}
    launcher = subprocess.Popen(["/bin/sh", "-c", cmd], env=env, start_new_session=True)
    for _ in range(100):
        if out.exists() and out.read_text().strip():
            break
        t.sleep(0.1)
    os.killpg(launcher.pid, sig.SIGKILL)
    launcher.wait()
    for _ in range(150):
        sp = proj / ".relay" / "status.json"
        if sp.exists() and json.loads(sp.read_text())["state"] in ("done", "failed", "error"):
            break
        t.sleep(0.2)
    assert project.status()["state"] == "done"


def test_prepare_ignores_build_clutter(project):
    gi = (project.root / ".gitignore").read_text().splitlines()
    for want in ("__pycache__/", "*.pyc", ".pytest_cache/", "node_modules/", ".relay/pid"):
        assert want in gi


def test_codex_worker_cost_is_estimated_and_driver_commits_its_work(project, tmp_path):
    cfg = base_config(None, project.base)
    cfg["models"]["gpt"] = {"model": "gpt-x", "harness": "codex", "usd_per_mtok": 4.0,
                            "keys": {"OPENAI_API_KEY": "env:SW_TEST_KEY"}}
    cfg["tiers"] = {"local": "local-llm", "low": "gpt", "frontier": "opus"}
    fake = Path(__file__).resolve().parent / "fake_codex.py"
    project.config(models=cfg["models"], tiers=cfg["tiers"],
                   harnesses={"codex": [sys.executable, str(fake), "--model", "{model}", "{prompt}"]})
    r = project.relay("run", "--steps", "2", extra_env={"SW_TEST_KEY": "sk-x"})
    assert r.returncode == 0, r.stdout + r.stderr
    codex = project.calls("codex")
    assert len(codex) == 1 and codex[0]["model"] == "gpt-x" and codex[0]["key"] == "sk-x"
    assert codex[0]["codex_home"] == str(ENGINE.parent / "codex-home")
    assert "Do not run git commit" in codex[0]["prompt"]
    assert "Commit with message" in project.calls()[0]["prompt"]      # Claude Code workers still commit
    assert project.status()["cost_usd"] == 1.0                         # 250,000 tokens at $4 per million
    log = subprocess.run(["git", "log", "--format=%s"], cwd=project.root, capture_output=True, text=True).stdout
    assert "S02: rules. Done when: test passes" in log
    assert not subprocess.run(["git", "status", "--porcelain"], cwd=project.root, capture_output=True, text=True).stdout.strip()


def test_parse_tokens_takes_the_last_count():
    sys.path.insert(0, str(ENGINE))
    import relay
    assert relay.parse_tokens("tokens used\n1,234\n...\ntokens used: 92,570") == 92570
    assert relay.parse_tokens("no count here") is None


def test_strict_checks_fail_a_step_on_its_hidden_check_and_escalate(project, tmp_path):
    """S03 covers C01; only the frontier model satisfies it, so local fails twice and the step escalates."""
    acc = tmp_path / "acc"
    acc.mkdir()
    (acc / "test_hidden.py").write_text(
        "import os\nfrom pathlib import Path\n\n"
        "def test_c01_accept_file():\n    assert (Path(os.environ['ACCEPT_ROOT']) / 'accept.txt').exists(), 'accept file missing'\n"
        "def test_c02_other():\n    assert False, 'never selected'\n")
    pj = json.loads(json.dumps(PLAN_JSON))
    pj["steps"][1]["tier"] = "local"
    pj["steps"][2]["tier"] = "local"
    (project.root / ".relay" / "plan.json").write_text(json.dumps(pj))
    project.config(tiers={"local": "local-llm", "low": "", "frontier": "opus"}, strict_checks=True,
                   acceptance={"dir": str(acc), "cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}} -k c01",
                               "step_cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}} -k {{k}}"})
    r = project.relay("run", extra_env={"FAKE_ONLY_SMART_FIXES": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    work = project.calls()
    assert [c["model"] for c in work] == ["local-model", "local-model", "local-model", "local-model", "opus"]
    retry = work[3]["prompt"]
    assert "C01: an accept file exists" in retry and "accept file missing" in retry
    assert str(acc) not in retry and "test_hidden" not in retry          # the tests themselves stay hidden
    st = project.status()
    assert st["steps"]["S03"]["tier"] == "frontier" and st["steps"]["S03"]["attempts"] == 3
    assert st["state"] == "done" and st["acceptance"]["ok"] is True
    assert "S03 try 1 on local failed: Hidden acceptance checks" in r.stdout
    assert re.search(r"S03 strict checks [C0-9, ]+: passed", r.stdout)


def test_strict_checks_skip_steps_whose_checks_have_no_tests(project, tmp_path):
    acc = tmp_path / "acc2"
    acc.mkdir()
    (acc / "test_other.py").write_text("def test_c09_x():\n    pass\n")
    project.config(strict_checks=True, acceptance={"dir": str(acc), "cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}}",
                   "step_cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}} -k {{k}}"})
    r = project.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [c["model"] for c in project.calls()] == ["local-model", "sonnet", "opus"]
    assert "strict checks" in r.stdout and "skipped" in r.stdout


# ---------- outside problems: hidden folder, local server, sign-in ----------

def test_hidden_tests_are_locked_while_workers_run_and_unlocked_for_checks(project, tmp_path):
    acc = tmp_path / "acceptance"
    acc.mkdir()
    (acc / "test_hidden.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "def test_c01_accept():\n    assert Path(os.environ['ACCEPT_ROOT'], 'accept.txt').exists() or True\n")
    project.config(acceptance={"dir": str(acc), "cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}}",
                               "rounds": 0})
    r = project.relay("run", extra_env={"FAKE_HIDDEN": str(acc)})
    assert r.returncode == 0, r.stdout + r.stderr
    modes = (project.flags / "hidden_modes.txt").read_text().split()
    assert modes == ["0o0"] * 3, modes          # every worker session saw a locked folder
    assert oct(acc.stat().st_mode & 0o777) == "0o700"   # unlocked again when the run ends
    assert "Acceptance: passed" in r.stdout      # the driver could still run the hidden tests


def test_local_server_down_at_start_waits_then_carries_on(project):
    (project.flags / "server_down").write_text(str(time.time() + 1.5))
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "isn't answering" in r.stdout and "is back" in r.stdout
    assert [c["model"] for c in project.calls()] == ["local-model"]
    assert project.status()["steps"]["S01"]["attempts"] == 1


def test_local_server_that_stays_down_pauses_without_spending_attempts(project):
    (project.flags / "server_down").write_text("")
    project.config(server_wait_min=0.01)
    r = project.relay("run")
    assert r.returncode == 3, r.stdout + r.stderr
    st = project.status()
    assert st["state"] == "paused" and "stopped answering" in st["message"]
    assert project.calls() == []               # nothing escalated to a paid model
    assert project.marks()[0] == "- [ ]"


def test_server_dropping_mid_session_is_retried_uncounted_and_cleaned_up(project):
    project.behave({"S01": ["drop", "ok"]})
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "not counted" in r.stdout
    assert [c["model"] for c in project.calls()] == ["local-model", "local-model"]   # same tier, no escalation
    assert project.status()["steps"]["S01"]["attempts"] == 1
    assert not (project.root / "half_done.py").exists()


def test_signed_out_cli_pauses_instead_of_escalating(project):
    project.behave({"S02": ["authfail"]})
    r = project.relay("run")
    assert r.returncode == 3, r.stdout + r.stderr
    st = project.status()
    assert st["state"] == "paused" and "Please run /login" in st["message"]
    assert [c["model"] for c in project.calls()] == ["local-model", "sonnet"]   # no Opus call
    assert project.marks() == ["- [x]", "- [ ]", "- [ ]"]


def test_worker_talking_about_401s_is_not_mistaken_for_a_sign_in_problem():
    import importlib.util
    spec = importlib.util.spec_from_file_location("relay", ENGINE / "relay.py")
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    hosted = {"model": "opus"}
    long_msg = "I added retry handling for status 401 and rate limit responses. " * 10
    assert relay.account_problem({"is_error": True, "exit": 1, "summary": long_msg, "stderr": ""}, hosted) == ""
    assert relay.account_problem({"is_error": True, "exit": 1, "summary": "Invalid API key · Please run /login",
                                  "stderr": ""}, hosted)
    local = {"model": "q", "env": {"ANTHROPIC_BASE_URL": "http://localhost:8000"}}
    assert relay.account_problem({"is_error": True, "exit": 1, "summary": "Invalid API key", "stderr": ""}, local) == ""
    assert relay.local_base(local) == "http://localhost:8000"
    assert relay.local_base({"env": {"ANTHROPIC_BASE_URL": "https://api.example.com"}}) == ""


# ---------- changing an existing repo ----------

@pytest.fixture
def existing(tmp_path):
    """A user's repo with its own code, tests, CLAUDE.md and PLAN.md, and a Crew Chief worktree of it."""
    genv = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(tmp_path)}
    g = lambda cwd, *a: subprocess.run(["git", *a], cwd=cwd, env=genv, capture_output=True, text=True, check=True)
    repo = tmp_path / "myrepo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pkg" / "__init__.py").write_text("def hello():\n    return 'hi'\n")
    (repo / "tests" / "test_hello.py").write_text("from pkg import hello\n\ndef test_hello():\n    assert hello() == 'hi'\n")
    (repo / "CLAUDE.md").write_text("# Team rules\nUse tabs.\n")
    (repo / "PLAN.md").write_text("# Our roadmap\n")
    (repo / ".gitignore").write_text("*.log\n")
    (repo / ".venv").mkdir()
    g(repo, "init", "-q", "-b", "main")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "user's work")
    base = g(repo, "rev-parse", "HEAD").stdout.strip()
    wt = tmp_path / "projects" / "change"
    g(repo, "worktree", "add", "-q", "-b", "crew-chief/change-work", str(wt), base)
    docs = wt / ".crew-chief"
    (wt / ".relay").mkdir()
    docs.mkdir()
    (docs / "SPEC.md").write_text("# Add three functions\n\nChange the package.\n")
    (docs / "PLAN.md").write_text(PLAN)
    (wt / ".relay" / "plan.json").write_text(json.dumps(PLAN_JSON))
    state = tmp_path / "state"
    state.mkdir()
    srv = start_fake_server(state)
    cfg = base_config(tmp_path, f"http://127.0.0.1:{srv.server_address[1]}")
    cfg.update(mode="existing", docs_dir=".crew-chief", base_ref=base, result_branch="crew-chief/change",
               link_from=str(repo), link=[".venv"])
    shim = tmp_path / "claude"
    shim.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    shim.chmod(0o755)
    env = {**genv, "RELAY_CLAUDE_BIN": str(shim), "FAKE_STATE": str(state), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("ANTHROPIC_BASE_URL", None)
    site = str(Path(pytest.__file__).resolve().parents[1])
    env["PYTHONPATH"] = site

    class E:
        root, user, flags, base_sha = wt, repo, state, base

        def config(self, **kw):
            (wt / ".relay" / "relay.json").write_text(json.dumps({**cfg, **kw}))

        def relay(self, *a):
            return subprocess.run([sys.executable, str(ENGINE / "relay.py"), *a, "--project", str(wt)],
                                  env=env, capture_output=True, text=True, timeout=300)

        def git(self, cwd, *a):
            return g(cwd, *a).stdout.strip()

        def calls(self):
            p = state / "calls.jsonl"
            return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    e = E()
    e.config()
    yield e
    srv.shutdown()


def test_existing_repo_is_changed_on_its_own_branch_and_delivered_as_one_commit(existing):
    r = existing.relay("prepare")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Baseline: the project's own tests pass" in r.stdout
    assert (existing.root / ".venv").is_symlink()
    r = existing.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    wt, user = existing.root, existing.user
    # The repo's own files are untouched, ours live in .crew-chief, and nothing of ours is committed to .gitignore.
    assert (wt / "CLAUDE.md").read_text() == "# Team rules\nUse tabs.\n"
    assert (wt / "PLAN.md").read_text() == "# Our roadmap\n"
    assert (wt / ".gitignore").read_text() == "*.log\n"
    assert all(l.startswith("- [x]") for l in (wt / ".crew-chief" / "PLAN.md").read_text().splitlines() if l.startswith("- ["))
    # Workers were told the rules, that this is an existing codebase, and where the docs are.
    prompt = existing.calls()[0]["prompt"]
    assert "This is an existing codebase" in prompt and ".crew-chief/HANDOFF.md" in prompt
    assert " PLAN.md" not in prompt.replace(".crew-chief/PLAN.md", "")
    # The result: one commit on top of where the user's branch was, without Crew Chief's files.
    res = json.loads((wt / ".relay" / "status.json").read_text())["result"]
    assert res["branch"] == "crew-chief/change"
    assert existing.git(user, "rev-parse", "crew-chief/change^") == existing.base_sha
    changed = existing.git(user, "diff", "--name-only", existing.base_sha, "crew-chief/change").splitlines()
    assert changed and not any(c.startswith((".crew-chief", ".relay", ".venv")) for c in changed)
    # The user's own checkout and branch haven't moved.
    assert existing.git(user, "rev-parse", "main") == existing.base_sha
    assert existing.git(user, "status", "--porcelain") == ""


def test_existing_repo_with_failing_tests_is_refused_before_any_work(existing):
    (existing.root / "tests" / "test_broken.py").write_text("def test_broken():\n    assert False\n")
    r = existing.relay("prepare")
    assert r.returncode == 4
    assert "don't pass before any change" in r.stdout
    assert existing.calls() == []


def test_strict_check_whose_file_imports_later_work_is_deferred_not_failed(project, tmp_path):
    acc = tmp_path / "acc3"
    acc.mkdir()
    (acc / "test_all.py").write_text("from not_built_yet import thing\n\ndef test_c01_x():\n    assert thing\n")
    project.config(strict_checks=True, acceptance={"dir": str(acc), "rounds": 0,
                   "cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}}",
                   "step_cmd": f"{sys.executable} -m pytest -q -p no:cacheprovider {{dir}} -k {{k}}"})
    r = project.relay("run")
    assert "can't run yet" in r.stdout
    assert [c["model"] for c in project.calls()] == ["local-model", "sonnet", "opus"]   # no retries, no escalation
    assert project.marks() == ["- [x]"] * 3
    assert "Acceptance failed" in r.stdout      # still caught at the end


# ---------- screens ----------

PAGE = """<!doctype html><style>body{background:#fff;color:#111}
@media (prefers-color-scheme: dark){body{background:#111;color:#eee}}</style>
<h1 id=h>Loading</h1><script>setTimeout(()=>{h.textContent='Company: '+(new URLSearchParams(location.search).get('company')||'none')},300)</script>"""
UI = {"launch": f"{sys.executable} -m http.server {{port}} --bind 127.0.0.1",
      "states": [{"name": "Home", "path": "/index.html"},
                 {"name": "Who NiCE", "path": "/index.html?company=NiCE", "look_for": "Company: NiCE"}],
      "width": 600, "height": 300, "settle_s": 0.5}
HAS_BROWSER = any(shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser", "google-chrome-stable")) or \
    Path("/Applications/Google Chrome.app").exists()
needs_browser = pytest.mark.skipif(not HAS_BROWSER, reason="no Chrome or Chromium here")


def ui_plan(p, tier="local"):
    (p.root / "PLAN.md").write_text("# Plan\n\n- [ ] S01: the screens. Done when: test passes\n")
    (p.root / ".relay" / "plan.json").write_text(json.dumps(
        {"steps": [{"id": "S01", "tier": tier, "verify": "ui"}], "checks": []}))
    (p.root / "index.html").write_text(PAGE)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "add", "-A"], cwd=p.root, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "ui plan"], cwd=p.root, check=True, env=env)


@needs_browser
def test_ui_step_is_screenshotted_in_both_modes_and_review_problems_go_back_to_the_worker(project):
    ui_plan(project)
    project.config(ui=UI)
    project.answer({"screens": [{"pass": False, "problems": ["Who NiCE, dark mode: table text is unreadable"]},
                                {"pass": True, "problems": []}]})
    r = project.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    reviews = project.calls("screens")
    assert len(reviews) == 2
    for rv in reviews:
        assert rv["model"] == "opus" and rv["allowed"] == ["Read"]
        assert "Bash" in rv["disallowed"] and "Edit" in rv["disallowed"]
        names = sorted(Path(f).name for f, _ in rv["shots"])
        assert names == ["01-home-dark.png", "01-home-light.png", "02-who-nice-dark.png", "02-who-nice-light.png"]
        assert all(size > 1000 for _, size in rv["shots"])
    work = project.calls()
    assert len(work) == 2 and work[0]["model"] == "local-model" and work[1]["model"] == "local-model"
    assert "UI section of SPEC.md" in work[0]["prompt"]
    assert "table text is unreadable" in work[1]["prompt"] and "screen review failed" in work[1]["prompt"]
    assert "?company=NiCE" in reviews[0]["prompt"] and "should show: Company: NiCE" in reviews[0]["prompt"]
    assert ".relay/ui/" in (project.root / ".gitignore").read_text()


def test_no_browser_skips_the_screen_review_and_the_step_passes(project):
    ui_plan(project)
    project.config(ui=UI)
    r = project.relay("run", extra_env={"RELAY_BROWSER": "none"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "screen review skipped" in r.stdout
    assert project.calls("screens") == []
    dec = [json.loads(l) for l in (project.root / ".relay/logs/decisions.jsonl").read_text().splitlines()]
    assert any(d["kind"] == "screens" and "skipped" in d for d in dec)


@needs_browser
def test_app_that_will_not_start_fails_the_step_with_its_output(project):
    ui_plan(project)
    project.config(ui={**UI, "launch": "echo boom-no-app >&2; exit 3", "start_timeout_s": 5})
    r = project.relay("run")
    assert r.returncode == 2
    work = project.calls()
    assert "The app didn't start" in work[1]["prompt"] and "boom-no-app" in work[1]["prompt"]
    assert project.calls("screens") == []


@needs_browser
def test_ui_step_on_frontier_gets_a_revision_after_a_failed_review(project):
    ui_plan(project, tier="frontier")
    project.config(ui=UI)
    project.answer({"screens": [{"pass": False, "problems": ["columns cut off"]}, {"pass": True}]})
    r = project.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [c["model"] for c in project.calls()] == ["opus", "opus"]


def test_steps_without_ui_verify_never_start_the_app(project):
    project.config(ui={**UI, "launch": "touch started.flag; sleep 30"})
    r = project.relay("run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (project.root / "started.flag").exists()
    assert project.calls("screens") == []


def test_a_model_can_add_a_line_to_the_system_prompt(project):
    cfg = json.loads((project.root / ".relay" / "relay.json").read_text())
    cfg["models"]["local-llm"]["system_append"] = "Reasoning strength: medium"
    (project.root / ".relay" / "relay.json").write_text(json.dumps(cfg))
    r = project.relay("run", "--steps", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert project.calls()[0]["system_append"] == "Reasoning strength: medium"


def test_a_model_missing_from_its_server_pauses_instead_of_escalating(project):
    project.behave({"S01": ["nomodel"]})
    r = project.relay("run")
    assert r.returncode == 3, r.stdout + r.stderr
    st = project.status()
    assert st["state"] == "paused" and "isn't available on its server" in st["message"]
    assert [c["model"] for c in project.calls()] == ["local-model"]      # no triage, no Opus
    assert project.marks()[0] == "- [ ]"


def test_the_unrecognized_model_warning_alone_is_not_a_missing_model():
    import importlib.util
    spec = importlib.util.spec_from_file_location("relay", ENGINE / "relay.py")
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    warn = '[claude-code:unrecognized_model] {"model":"unsloth/ExampleModel"}'
    assert relay.model_missing({"is_error": False, "exit": 0, "summary": "done", "stderr": warn}) == ""
    assert relay.model_missing({"is_error": True, "exit": 1, "summary": "Tests failed in parse.py", "stderr": warn}) == ""
    assert relay.model_missing({"is_error": True, "exit": 1, "stderr": "",
                                "summary": "There's an issue with the selected model (m). It may not exist"})


# ---------- Glimmer through the Muse bridge ----------

def _glimmer(muse_url):
    return {"label": "Glimmer 1.5", "harness": "claude", "model": "glimmer_1_5", "paid": False,
            "bridge": {"upstream": muse_url + "/v1", "model": "glimmer_1_5", "port": 0},
            "reasoning": {"low": "low", "medium": "medium", "high": "high"}}


def test_glimmer_runs_through_the_bridge_with_reasoning_by_difficulty_and_retry(project):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fake_muse import FakeMuse
    muse = FakeMuse()
    try:
        cfg = json.loads((project.root / ".relay" / "relay.json").read_text())
        cfg["models"]["glimmer"] = _glimmer(muse.url)
        cfg["tiers"]["local"] = "glimmer"
        (project.root / ".relay" / "relay.json").write_text(json.dumps(cfg))
        pj = json.loads((project.root / ".relay" / "plan.json").read_text())
        pj["steps"][0].update(tier="local", difficulty="low")
        pj["steps"][1].update(tier="local", difficulty="high")
        (project.root / ".relay" / "plan.json").write_text(json.dumps(pj))
        project.behave({"S02": ["fail", "ok"]})
        r = project.relay("run", "--steps", "2")
        assert r.returncode == 0, r.stdout + r.stderr
        calls = project.calls()
        assert [c["model"] for c in calls] == ["glimmer_1_5@low", "glimmer_1_5@high", "glimmer_1_5@xhigh"]
        assert all(re.match(r"http://127\.0\.0\.1:\d+$", c["base_url"]) for c in calls)
        assert "Muse bridge on http://127.0.0.1:" in r.stdout and "reasoning xhigh" in r.stdout
    finally:
        muse.stop()


def test_glimmer_down_waits_on_muse_not_on_the_bridge(project):
    cfg = json.loads((project.root / ".relay" / "relay.json").read_text())
    cfg["models"]["glimmer"] = _glimmer("http://127.0.0.1:9")      # nothing listens on port 9
    cfg["tiers"]["local"] = "glimmer"
    cfg["server_wait_min"] = 0.01
    (project.root / ".relay" / "relay.json").write_text(json.dumps(cfg))
    r = project.relay("run")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "stopped answering" in project.status()["message"]
    assert project.calls() == []


@pytest.mark.skipif(not shutil.which("claude"), reason="Claude Code isn't installed")
def test_a_real_claude_code_step_on_glimmer_through_the_bridge(project, tmp_path):
    """The whole path for real: engine -> Claude Code -> bridge -> (fake) Muse, which writes hello.txt with Write."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fake_muse import FakeMuse
    muse = FakeMuse()
    try:
        (project.root / "PLAN.md").write_text("# Plan\n\n- [ ] S01: Create hello.txt. Done when: it exists\n")
        (project.root / ".relay" / "plan.json").write_text(json.dumps(
            {"steps": [{"id": "S01", "tier": "local", "difficulty": "low", "check": "test -f hello.txt"}], "checks": []}))
        cfg = json.loads((project.root / ".relay" / "relay.json").read_text())
        cfg["models"] = {"glimmer": _glimmer(muse.url)}
        cfg["tiers"] = {"local": "glimmer", "low": "", "frontier": ""}
        cfg["triage"] = ""
        cfg["test_cmd"] = "true"
        (project.root / ".relay" / "relay.json").write_text(json.dumps(cfg))
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "plan"], cwd=project.root)
        home = tmp_path / "chome"
        home.mkdir()
        r = project.relay("run", extra_env={"RELAY_CLAUDE_BIN": shutil.which("claude"), "HOME": str(home),
                                            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1"})
        assert (project.root / "hello.txt").read_text() == "hi from glimmer\n", r.stdout[-1500:] + r.stderr[-1500:]
        assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]
        assert project.marks() == ["- [x]"]
        assert any(m.get("role") == "tool" for q in muse.requests for m in q["messages"])
        assert muse.requests[0]["messages"][0]["content"].endswith("Reasoning strength: low")
    finally:
        muse.stop()
