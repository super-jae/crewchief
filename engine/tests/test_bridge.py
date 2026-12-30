"""Tests for the Muse bridge, against tests/fake_muse.py and, when it's installed, real Claude Code."""
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import muse_bridge as mb  # noqa: E402
from fake_muse import FakeMuse  # noqa: E402


@pytest.fixture
def muse():
    m = FakeMuse()
    yield m
    m.stop()


@pytest.fixture
def bridge(muse):
    b = mb.Bridge(muse.url + "/v1", "glimmer_1_5").start()
    yield b
    b.stop()


def post(url, body, stream=False):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode()
    if not stream:
        return json.loads(raw)
    events = []
    name = None
    for line in raw.splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            events.append((name, json.loads(line[5:])))
    return events


TOOLS = [{"name": "add", "description": "Add", "input_schema": {"type": "object", "properties": {"a": {}, "b": {}}}}]


def test_request_translation_keeps_tool_turns_in_order_and_sets_reasoning():
    body = {"model": "glimmer_1_5@high", "max_tokens": 900, "system": [{"type": "text", "text": "Be brief."}],
            "tools": TOOLS, "tool_choice": {"type": "any"}, "stop_sequences": ["END"],
            "messages": [
                {"role": "user", "content": "add 2 and 3"},
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm", "signature": ""},
                                                  {"type": "text", "text": "Sure."},
                                                  {"type": "tool_use", "id": "toolu_1", "name": "add", "input": {"a": 2, "b": 3}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "5"}]},
                                             {"type": "text", "text": "and now explain"},
                                             {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_2", "name": "add", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_2", "content": "bad", "is_error": True}]}]}
    out = mb.to_openai(body, "glimmer_1_5")
    assert out["model"] == "glimmer_1_5" and out["max_tokens"] == 900 and out["stop"] == ["END"]
    assert out["tool_choice"] == "required"
    assert out["tools"][0]["function"]["name"] == "add"
    roles = [m["role"] for m in out["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "user", "assistant", "tool"]
    assert out["messages"][0]["content"] == "Be brief.\n\nReasoning strength: high"
    a = out["messages"][2]
    assert a["content"] == "Sure." and json.loads(a["tool_calls"][0]["function"]["arguments"]) == {"a": 2, "b": 3}
    assert out["messages"][3] == {"role": "tool", "tool_call_id": "toolu_1", "content": "5"}
    assert out["messages"][4]["content"][1]["image_url"]["url"] == "data:image/png;base64,AAA"
    assert out["messages"][6]["content"] == "Error: bad"
    assert "hmm" not in json.dumps(out)          # earlier thinking is not resent


def test_reasoning_level_comes_from_the_model_name():
    assert mb.split_level("glimmer_1_5@low") == ("glimmer_1_5", "low")
    assert mb.split_level("glimmer_1_5") == ("glimmer_1_5", "medium")
    assert mb.split_level("glimmer_1_5@turbo") == ("glimmer_1_5", "medium")


def test_streamed_tool_call_arrives_whole_and_in_order(bridge, muse):
    ev = post(bridge.url + "/v1/messages", {"model": "x@low", "max_tokens": 100, "stream": True, "tools": TOOLS,
                                            "messages": [{"role": "user", "content": "add"}]}, stream=True)
    names = [n for n, _ in ev]
    assert names[0] == "message_start" and names[-2:] == ["message_delta", "message_stop"]
    start = next(d for n, d in ev if n == "content_block_start")
    assert start["content_block"]["type"] == "tool_use" and start["content_block"]["name"] == "add"
    args = "".join(d["delta"]["partial_json"] for n, d in ev if n == "content_block_delta")
    assert json.loads(args) == {"a": 2, "b": 3}
    delta = next(d for n, d in ev if n == "message_delta")
    assert delta["delta"]["stop_reason"] == "tool_use"
    assert delta["usage"]["output_tokens"] == 42 and delta["usage"]["cache_read_input_tokens"] == 1000
    assert muse.requests[-1]["messages"][0]["content"].endswith("Reasoning strength: low")
    assert muse.requests[-1]["model"] == "glimmer_1_5"           # whatever name Claude Code sends
    assert not any(d.get("content_block", {}).get("type") == "thinking" for n, d in ev if n == "content_block_start")


def test_streamed_text_and_the_non_streamed_path(bridge):
    ev = post(bridge.url + "/v1/messages", {"model": "x", "max_tokens": 50, "stream": True,
                                            "messages": [{"role": "user", "content": "hi"}]}, stream=True)
    assert "".join(d["delta"]["text"] for n, d in ev if n == "content_block_delta") == "ok"
    assert next(d for n, d in ev if n == "message_delta")["delta"]["stop_reason"] == "end_turn"
    msg = post(bridge.url + "/v1/messages", {"model": "x", "max_tokens": 50, "tools": TOOLS,
                                             "messages": [{"role": "user", "content": "add"}]})
    assert msg["type"] == "message" and msg["stop_reason"] == "tool_use"
    assert msg["content"][0] == {"type": "tool_use", "id": "call_1", "name": "add", "input": {"a": 2, "b": 3}}
    assert msg["usage"] == {"input_tokens": 200, "output_tokens": 42, "cache_read_input_tokens": 1000,
                            "cache_creation_input_tokens": 0}


def test_errors_come_back_in_anthropic_shape(bridge, muse):
    muse.status = 404
    with pytest.raises(urllib.error.HTTPError) as e:
        post(bridge.url + "/v1/messages", {"model": "x", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
    err = json.loads(e.value.read())
    assert e.value.code == 404 and err["error"]["type"] == "not_found_error" and "glimmer_1_5" in err["error"]["message"]
    muse.status = 200
    muse.stop()
    with pytest.raises(urllib.error.HTTPError) as e:
        post(bridge.url + "/v1/messages", {"model": "x", "max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert e.value.code == 503 and json.loads(e.value.read())["error"]["type"] == "overloaded_error"
    with urllib.request.urlopen(bridge.url + "/metrics") as r:
        assert "muse_bridge_requests_failed_total 2" in r.read().decode()


def test_health_models_count_tokens_and_metrics(bridge):
    with urllib.request.urlopen(bridge.url + "/health") as r:
        assert json.loads(r.read())["status"] == "ok"
    with urllib.request.urlopen(bridge.url + "/v1/models") as r:
        assert json.loads(r.read())["data"][0]["id"] == "glimmer_1_5"
    n = post(bridge.url + "/v1/messages/count_tokens", {"model": "x", "messages": [{"role": "user", "content": "x" * 400}]})
    assert 90 < n["input_tokens"] < 140
    post(bridge.url + "/v1/messages", {"model": "x", "max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]}, stream=True)
    with urllib.request.urlopen(bridge.url + "/metrics") as r:
        text = r.read().decode()
    assert "muse_bridge_output_tokens_total 42" in text and "muse_bridge_requests_total 1" in text
    assert "muse_bridge_time_to_first_token_seconds_count 1" in text


def test_the_model_id_is_found_at_muse(muse):
    assert mb.upstream_model_id(muse.url + "/v1", "") == "glimmer_1_5"
    assert mb.upstream_model_id(muse.url + "/v1", "wrong") == "glimmer_1_5"
    assert mb.upstream_model_id("http://127.0.0.1:9/v1", "glimmer_1_5") == "glimmer_1_5"


def test_check_mode_reports_a_working_tool_call(muse):
    r = mb.check(muse.url + "/v1", "")
    assert r["ok"] and r["tool_call"] == {"name": "add", "input": {"a": 2, "b": 3}} and r["health"]
    muse.stop()
    assert not mb.check(muse.url + "/v1", "glimmer_1_5")["ok"]


@pytest.mark.skipif(not shutil.which("claude"), reason="Claude Code isn't installed")
def test_real_claude_code_uses_tools_through_the_bridge(bridge, muse, tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    env.update(ANTHROPIC_BASE_URL=bridge.url, ANTHROPIC_AUTH_TOKEN="local", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
               DISABLE_TELEMETRY="1", ANTHROPIC_DEFAULT_HAIKU_MODEL="glimmer_1_5@low",
               ANTHROPIC_DEFAULT_SONNET_MODEL="glimmer_1_5@low", ANTHROPIC_DEFAULT_OPUS_MODEL="glimmer_1_5@low",
               HOME=str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    r = subprocess.run(["claude", "-p", "Create hello.txt saying hi.", "--model", "glimmer_1_5@low",
                        "--output-format", "json", "--permission-mode", "acceptEdits", "--allowedTools", "Write",
                        "--max-turns", "4", "--no-session-persistence"],
                       cwd=work, env=env, capture_output=True, text=True, timeout=180)
    out = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    assert (work / "hello.txt").read_text() == "hi from glimmer\n", r.stdout[-800:] + r.stderr[-800:]
    assert out.get("result", "").strip() == "Done." and not out.get("is_error")
    assert any(any(m.get("role") == "tool" for m in q["messages"]) for q in muse.requests)
    assert all("Reasoning strength:" in q["messages"][0]["content"].splitlines()[-1] for q in muse.requests)


def test_the_shared_start_of_the_prompt_is_the_same_whatever_the_level():
    body = {"model": "g@low", "max_tokens": 10, "system": "Long shared instructions.", "messages": [{"role": "user", "content": "hi"}]}
    low = mb.to_openai(body, "g")["messages"][0]["content"]
    high = mb.to_openai({**body, "model": "g@high"}, "g")["messages"][0]["content"]
    assert low.startswith("Long shared instructions.") and high.startswith("Long shared instructions.")
    assert low != high and low.split("Reasoning")[0] == high.split("Reasoning")[0]


def test_claude_codes_per_session_billing_line_is_dropped_so_sessions_share_a_cached_start():
    def sys_for(h):
        body = {"model": "g@low", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
                "system": [{"type": "text", "text": f"x-anthropic-billing-header: cc_version=2.1.353.{h}; cc_entrypoint=cli;"},
                           {"type": "text", "text": "You are a Claude agent."}]}
        return mb.to_openai(body, "g")["messages"][0]["content"]
    a, b = sys_for("f7a"), sys_for("4ba")
    assert a == b and a.startswith("You are a Claude agent.") and "billing" not in a


def test_reminder_tags_are_written_in_brackets_everywhere():
    body = {"model": "g", "max_tokens": 10, "system": "S", "messages": [
        {"role": "user", "content": [{"type": "text", "text": "<system-reminder>\nbe careful\n</system-reminder>\n\nStep S01"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x\n<system-reminder>note</system-reminder>"}]}]}
    out = json.dumps(mb.to_openai(body, "g"))
    assert "system-reminder" not in out and "[reminder]\\nbe careful\\n[/reminder]" in out and "[reminder]note[/reminder]" in out


def test_plain_models_get_no_reasoning_line():
    """Any OpenAI-style server can sit behind the bridge; only Glimmer-style models get the reasoning line."""
    body = {"model": "any-model", "system": "Be brief.", "messages": [{"role": "user", "content": "hi"}]}
    out = mb.to_openai(body, "any-model")
    assert out["messages"][0] == {"role": "system", "content": "Be brief."}
    assert "Reasoning strength" not in json.dumps(out)
    glim = mb.to_openai({**body, "model": "glimmer_1_5@high"}, "glimmer_1_5")
    assert glim["messages"][0]["content"].endswith("Reasoning strength: high")
