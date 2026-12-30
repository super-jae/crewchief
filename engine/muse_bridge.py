#!/usr/bin/env python3
"""Bridge: lets Claude Code use any server that speaks the OpenAI chat API. Built first for Muse Inference (Glimmer 1.5).

Claude Code speaks the Anthropic Messages API; Muse Inference serves OpenAI-style chat completions. This bridge
translates between them, standard library only, so Crew Chief needs no proxy installed:

  Claude Code --/v1/messages--> bridge --/v1/chat/completions--> Muse Inference

What it does beyond plain translation:
- Reasoning strength. Glimmer reads its effort from a "Reasoning strength: <level>" line in the system prompt. The
  level comes from the model name Claude Code sends: "glimmer_1_5@high" asks for high. No suffix means medium. The
  line goes at the end of the system prompt, so the shared start of every session stays cacheable.
- Thinking stays out of Claude Code's history. Glimmer's reasoning is counted but not sent back as thinking
  blocks, so each later turn resends less and the server's prompt cache stays warm.
- Keep-alives. A dense 30B model on a laptop can take minutes for a long turn; the bridge sends pings so the
  stream never looks dead.
- /metrics in Prometheus text, so a monitor (TokenTach) can show live tokens per second.

Run standalone:  python3 muse_bridge.py --upstream http://localhost:8010/v1 --port 8012
Check the path:  python3 muse_bridge.py --check --upstream http://localhost:8010/v1
"""
from __future__ import annotations

import argparse
import json
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LEVELS = ("low", "medium", "high", "xhigh")
DEFAULT_LEVEL = "medium"
PING_EVERY_S = 10
UPSTREAM_TIMEOUT_S = 1800


def split_level(model: str) -> tuple[str, str]:
    """'glimmer_1_5@high' -> ('glimmer_1_5', 'high'). Unknown or missing levels become the default."""
    name, _, level = (model or "").partition("@")
    return name, level if level in LEVELS else DEFAULT_LEVEL


# ---------- Anthropic request -> OpenAI request ----------

def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(b.get("text", ""))
    return "\n".join(out)


def _image_part(block: dict) -> dict | None:
    src = block.get("source") or {}
    if src.get("type") == "base64":
        return {"type": "image_url", "image_url": {"url": f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}"}}
    if src.get("type") == "url":
        return {"type": "image_url", "image_url": {"url": src.get("url", "")}}
    return None


def _user_parts(blocks: list) -> list | str:
    parts = []
    for b in blocks:
        t = b.get("type")
        if t == "text":
            parts.append({"type": "text", "text": b.get("text", "")})
        elif t == "image":
            p = _image_part(b)
            if p:
                parts.append(p)
    if all(p["type"] == "text" for p in parts):
        return "\n".join(p["text"] for p in parts)
    return parts


def _tool_result_text(block: dict) -> str:
    c = block.get("content")
    text = c if isinstance(c, str) else "\n".join(
        x.get("text", "") if x.get("type") == "text" else "[image]" for x in (c or []) if isinstance(x, dict))
    return ("Error: " + text) if block.get("is_error") else text


BILLING_HEADER_RE = re.compile(r"^x-anthropic-billing-header:[^\n]*\n?", re.M)


def _strip_billing_header(system: str) -> str:
    """Drop Claude Code's "x-anthropic-billing-header: cc_version=...;" line.

    It is metadata for Anthropic's own API, means nothing to Glimmer, and its hash changes with every session. It sits
    on the first line of the system prompt, so leaving it in makes every new session miss Muse Inference's prompt cache
    and re-read the whole system prompt and tool list."""
    return BILLING_HEADER_RE.sub("", system).lstrip("\n")


REMINDER_TAGS = (("<system-reminder>", "[reminder]"), ("</system-reminder>", "[/reminder]"))


def _soften_reminder_tags(msg: dict) -> dict:
    """Write Claude Code's <system-reminder> tags as [reminder] in messages.

    Tested against Muse Inference: when a session's messages carry these tags, the next session can reuse only the
    first few dozen tokens of its cache, so every step re-reads the whole system prompt and tool list. With the tags
    written in brackets, it reuses everything up to the step's own instructions. The reminder text itself is kept."""
    def fix(t: str) -> str:
        for old, new in REMINDER_TAGS:
            t = t.replace(old, new)
        return t
    c = msg.get("content")
    if isinstance(c, str):
        return {**msg, "content": fix(c)}
    if isinstance(c, list):
        return {**msg, "content": [{**p, "text": fix(p["text"])} if p.get("type") == "text" and isinstance(p.get("text"), str) else p
                                   for p in c]}
    return msg


def to_openai(body: dict, upstream_model: str) -> dict:
    name, level = split_level(body.get("model", ""))
    system = _strip_billing_header(_text_of(body.get("system") or ""))
    # The level goes last. Muse Inference caches prompts by prefix, and every session starts with the same long
    # instructions and tool list; a line that changes between steps at the very start would make each session
    # re-read all of it instead of reusing the cache.
    # Only models that read a reasoning line get one: a name with an explicit @level, or a Glimmer or Muse model.
    wants_level = "@" in (body.get("model") or "") or re.search(r"glimmer|muse", f"{name} {upstream_model}", re.I)
    if wants_level:
        sys_text = (f"{system}\n\n" if system else "") + f"Reasoning strength: {level}"
    else:
        sys_text = system
    messages = [{"role": "system", "content": sys_text}] if sys_text else []
    for m in body.get("messages", []):
        role, content = m.get("role"), m.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        blocks = [b for b in content or [] if isinstance(b, dict)]
        if role == "assistant":
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            calls = [{"id": b.get("id") or f"call_{uuid.uuid4().hex[:12]}", "type": "function",
                      "function": {"name": b.get("name", ""), "arguments": json.dumps(b.get("input") or {})}}
                     for b in blocks if b.get("type") == "tool_use"]
            msg = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            if text or calls:
                messages.append(msg)
        else:
            # Tool results must directly follow the assistant turn that called them, before any new user text.
            for b in blocks:
                if b.get("type") == "tool_result":
                    messages.append({"role": "tool", "tool_call_id": b.get("tool_use_id", ""), "content": _tool_result_text(b)})
            rest = [b for b in blocks if b.get("type") in ("text", "image")]
            if rest:
                messages.append({"role": "user", "content": _user_parts(rest)})
    messages = [_soften_reminder_tags(m) for m in messages]
    out = {"model": upstream_model, "messages": messages, "max_tokens": body.get("max_tokens", 4096)}
    if body.get("tools"):
        out["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                          "parameters": t.get("input_schema") or {"type": "object"}}}
                        for t in body["tools"] if t.get("name")]
        tc = body.get("tool_choice") or {}
        if tc.get("type") == "any":
            out["tool_choice"] = "required"
        elif tc.get("type") == "tool":
            out["tool_choice"] = {"type": "function", "function": {"name": tc.get("name", "")}}
        elif tc.get("type") == "none":
            out["tool_choice"] = "none"
    for a, b in (("temperature", "temperature"), ("top_p", "top_p"), ("stop_sequences", "stop")):
        if body.get(a) is not None:
            out[b] = body[a]
    return out


# ---------- OpenAI response -> Anthropic response ----------

STOP = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use", "function_call": "tool_use"}


def _usage(u: dict | None) -> dict:
    u = u or {}
    prompt = int(u.get("prompt_tokens") or 0)
    cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return {"input_tokens": max(0, prompt - cached), "output_tokens": int(u.get("completion_tokens") or 0),
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}


def _reasoning_of(d: dict) -> str:
    return d.get("reasoning_content") or d.get("reasoning") or ""


def _parse_args(raw: str) -> dict:
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {"value": v}
    except json.JSONDecodeError:
        return {"_raw_arguments": raw}


def from_openai(resp: dict, client_model: str) -> dict:
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = []
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    for c in msg.get("tool_calls") or []:
        fn = c.get("function") or {}
        content.append({"type": "tool_use", "id": c.get("id") or f"toolu_{uuid.uuid4().hex[:20]}",
                        "name": fn.get("name", ""), "input": _parse_args(fn.get("arguments", ""))})
    stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else STOP.get(choice.get("finish_reason"), "end_turn")
    return {"id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant", "model": client_model,
            "content": content, "stop_reason": stop, "stop_sequence": None, "usage": _usage(resp.get("usage"))}


# ---------- metrics ----------

class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = self.failed = self.active = 0
        self.output_tokens = self.reasoning_tokens = self.prompt_tokens = self.cached_tokens = 0
        self.ttft_sum = 0.0
        self.ttft_count = 0
        self.gen_seconds = 0.0

    def add(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, getattr(self, k) + v)

    def text(self) -> str:
        with self.lock:
            rows = [("muse_bridge_requests_total", "counter", self.requests),
                    ("muse_bridge_requests_failed_total", "counter", self.failed),
                    ("muse_bridge_requests_active", "gauge", self.active),
                    ("muse_bridge_output_tokens_total", "counter", self.output_tokens),
                    ("muse_bridge_reasoning_tokens_total", "counter", self.reasoning_tokens),
                    ("muse_bridge_prompt_tokens_total", "counter", self.prompt_tokens),
                    ("muse_bridge_cached_prompt_tokens_total", "counter", self.cached_tokens),
                    ("muse_bridge_generation_seconds_total", "counter", round(self.gen_seconds, 3)),
                    ("muse_bridge_time_to_first_token_seconds_sum", "counter", round(self.ttft_sum, 3)),
                    ("muse_bridge_time_to_first_token_seconds_count", "counter", self.ttft_count)]
        return "".join(f"# TYPE {n} {t}\n{n} {v}\n" for n, t, v in rows)


# ---------- the server ----------

def make_handler(upstream: str, upstream_model: str, metrics: Metrics, log=None):
    upstream = upstream.rstrip("/")
    root = re.sub(r"/v1$", "", upstream)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            if log:
                log(self.address_string() + " " + (a[0] % a[1:]))

        def _send(self, code: int, obj, ctype="application/json"):
            data = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _error(self, code: int, kind: str, message: str):
            self._send(code, {"type": "error", "error": {"type": kind, "message": message}})

        def do_GET(self):
            path = self.path.split("?")[0].rstrip("/")
            if path == "/metrics":
                return self._send(200, metrics.text(), "text/plain; version=0.0.4")
            if path in ("/health", ""):
                ok = upstream_ok(root)
                return self._send(200 if ok else 503, {"status": "ok" if ok else "upstream down", "upstream": upstream})
            if path == "/v1/models":
                return self._send(200, {"data": [{"type": "model", "id": upstream_model, "display_name": upstream_model}],
                                        "has_more": False})
            self._error(404, "not_found_error", f"no route {path}")

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        def do_POST(self):
            path = self.path.split("?")[0].rstrip("/")
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
            except json.JSONDecodeError:
                return self._error(400, "invalid_request_error", "body is not JSON")
            if path == "/v1/messages/count_tokens":
                # Muse has no tokenizer endpoint; about four characters a token is close enough for Claude Code's
                # context bookkeeping.
                return self._send(200, {"input_tokens": max(1, len(json.dumps(body)) // 4)})
            if path != "/v1/messages":
                return self._error(404, "not_found_error", f"no route {path}")
            req = to_openai(body, upstream_model)
            metrics.add(requests=1, active=1)
            try:
                if body.get("stream"):
                    self._stream(body, req)
                else:
                    self._once(body, req)
            finally:
                metrics.add(active=-1)

        def _upstream(self, req: dict, stream: bool):
            data = dict(req, stream=stream)
            if stream:
                data["stream_options"] = {"include_usage": True}
            r = urllib.request.Request(upstream + "/chat/completions", json.dumps(data).encode(),
                                       {"content-type": "application/json", "authorization": "Bearer local"})
            return urllib.request.urlopen(r, timeout=UPSTREAM_TIMEOUT_S)

        def _fail(self, e: Exception) -> tuple[int, str, str]:
            metrics.add(failed=1)
            if isinstance(e, urllib.error.HTTPError):
                detail = e.read().decode(errors="replace")[:500]
                kind = {400: "invalid_request_error", 404: "not_found_error", 401: "authentication_error"}.get(e.code, "api_error")
                if e.code == 404:
                    detail = f"model {upstream_model} not found at {upstream} ({detail})"
                return (e.code if e.code < 500 else 502), kind, f"Muse Inference said {e.code}: {detail}"
            return 503, "overloaded_error", f"Muse Inference at {upstream} isn't answering: {e}"

        def _once(self, body: dict, req: dict):
            t0 = time.time()
            try:
                with self._upstream(req, False) as r:
                    resp = json.loads(r.read())
            except Exception as e:  # noqa: BLE001 - every upstream failure becomes an Anthropic error
                return self._error(*self._fail(e))
            out = from_openai(resp, body.get("model", upstream_model))
            u = resp.get("usage") or {}
            metrics.add(output_tokens=out["usage"]["output_tokens"], prompt_tokens=int(u.get("prompt_tokens") or 0),
                        cached_tokens=out["usage"]["cache_read_input_tokens"], gen_seconds=time.time() - t0,
                        reasoning_tokens=int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0))
            self._send(200, out)

        # Streaming: read Muse's SSE in a thread and turn it into Anthropic events, with pings while it's quiet.
        def _stream(self, body: dict, req: dict):
            t0 = time.time()
            try:
                up = self._upstream(req, True)
            except Exception as e:  # noqa: BLE001
                return self._error(*self._fail(e))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True

            def ev(name: str, data: dict):
                self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()

            q: queue.Queue = queue.Queue()

            def reader():
                try:
                    with up:
                        for raw in up:
                            line = raw.decode(errors="replace").strip()
                            if line.startswith("data:"):
                                payload = line[5:].strip()
                                if payload == "[DONE]":
                                    break
                                try:
                                    q.put(("chunk", json.loads(payload)))
                                except json.JSONDecodeError:
                                    continue
                    q.put(("end", None))
                except Exception as e:  # noqa: BLE001
                    q.put(("error", e))

            threading.Thread(target=reader, daemon=True).start()
            model = body.get("model", upstream_model)
            ev("message_start", {"type": "message_start", "message": {
                "id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant", "model": model,
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0}}})
            state = {"index": -1, "open": None, "tools": {}, "pending": {}, "usage": None, "finish": None,
                     "first": None, "pieces": 0, "reasoning_pieces": 0, "any_tool": False}

            def close_block():
                if state["open"] is not None:
                    ev("content_block_stop", {"type": "content_block_stop", "index": state["index"]})
                    state["open"] = None

            def open_block(kind: str, block: dict):
                close_block()
                state["index"] += 1
                state["open"] = kind
                ev("content_block_start", {"type": "content_block_start", "index": state["index"], "content_block": block})

            def start_tool(i: int, tid: str, name: str):
                open_block(f"tool{i}", {"type": "tool_use", "id": tid or f"toolu_{uuid.uuid4().hex[:20]}", "name": name, "input": {}})
                state["tools"][i] = True
                state["any_tool"] = True

            error = None
            last = time.time()
            while True:
                try:
                    kind, item = q.get(timeout=PING_EVERY_S)
                except queue.Empty:
                    ev("ping", {"type": "ping"})
                    continue
                if kind == "end":
                    break
                if kind == "error":
                    error = item
                    break
                chunk = item
                if chunk.get("usage"):
                    state["usage"] = chunk["usage"]
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or {}
                    if _reasoning_of(d):
                        state["reasoning_pieces"] += 1
                        state["first"] = state["first"] or time.time()
                    if d.get("content"):
                        state["first"] = state["first"] or time.time()
                        state["pieces"] += 1
                        if state["open"] != "text":
                            open_block("text", {"type": "text", "text": ""})
                        ev("content_block_delta", {"type": "content_block_delta", "index": state["index"],
                                                   "delta": {"type": "text_delta", "text": d["content"]}})
                    for tc in d.get("tool_calls") or []:
                        state["first"] = state["first"] or time.time()
                        i = tc.get("index", 0)
                        fn = tc.get("function") or {}
                        p = state["pending"].setdefault(i, {"id": "", "name": "", "args": ""})
                        p["id"] = p["id"] or tc.get("id") or ""
                        p["name"] = p["name"] or fn.get("name") or ""
                        if i not in state["tools"]:
                            p["args"] += fn.get("arguments") or ""
                            if p["name"]:
                                start_tool(i, p["id"], p["name"])
                                if p["args"]:
                                    ev("content_block_delta", {"type": "content_block_delta", "index": state["index"],
                                                               "delta": {"type": "input_json_delta", "partial_json": p["args"]}})
                        elif fn.get("arguments"):
                            if state["open"] != f"tool{i}":
                                # A server interleaving two calls' arguments; Anthropic streams one block at a
                                # time, so finish the rest of this call in one piece at the end.
                                p["args"] += fn["arguments"]
                                p["late"] = True
                            else:
                                ev("content_block_delta", {"type": "content_block_delta", "index": state["index"],
                                                           "delta": {"type": "input_json_delta", "partial_json": fn["arguments"]}})
                    if ch.get("finish_reason"):
                        state["finish"] = ch["finish_reason"]
                last = time.time()
            # Calls whose name never arrived, or whose arguments came interleaved, are sent whole at the end.
            for i, p in sorted(state["pending"].items()):
                if i not in state["tools"] and p["name"]:
                    start_tool(i, p["id"], p["name"])
                    if p["args"]:
                        ev("content_block_delta", {"type": "content_block_delta", "index": state["index"],
                                                   "delta": {"type": "input_json_delta", "partial_json": p["args"]}})
            close_block()
            if error is not None and state["index"] < 0:
                code, kind, msg = self._fail(error)
                ev("error", {"type": "error", "error": {"type": kind, "message": msg}})
                return
            usage = _usage(state["usage"]) if state["usage"] else {
                "input_tokens": 0, "output_tokens": state["pieces"] + state["reasoning_pieces"], "cache_read_input_tokens": 0}
            stop = "tool_use" if state["any_tool"] else STOP.get(state["finish"], "end_turn")
            ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                 "usage": {"output_tokens": usage["output_tokens"], "input_tokens": usage["input_tokens"],
                                           "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0)}})
            ev("message_stop", {"type": "message_stop"})
            u = state["usage"] or {}
            metrics.add(output_tokens=usage["output_tokens"], prompt_tokens=int(u.get("prompt_tokens") or 0),
                        cached_tokens=usage.get("cache_read_input_tokens", 0), gen_seconds=last - t0,
                        reasoning_tokens=int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
                        or state["reasoning_pieces"])
            if state["first"]:
                metrics.add(ttft_sum=state["first"] - t0, ttft_count=1)

    return H


def upstream_ok(root: str) -> bool:
    for path in ("/health", "/v1/models"):
        try:
            with urllib.request.urlopen(root.rstrip("/") + path, timeout=3) as r:
                if r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500 and path != "/health":
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def upstream_model_id(upstream: str, wanted: str = "") -> str:
    """The model to call: the wanted id if Muse lists it, else the first Glimmer it lists, else the wanted id."""
    try:
        with urllib.request.urlopen(upstream.rstrip("/") + "/models", timeout=5) as r:
            ids = [m.get("id", "") for m in json.loads(r.read()).get("data", [])]
    except Exception:  # noqa: BLE001
        return wanted
    if wanted and wanted in ids:
        return wanted
    return next((i for i in ids if "glimmer" in i.lower()), ids[0] if ids else wanted)


class Bridge:
    """A bridge running on a background thread, for the engine to start and stop around a build."""

    def __init__(self, upstream: str, model: str = "", port: int = 0, host: str = "127.0.0.1"):
        self.upstream = upstream.rstrip("/")
        self.model = upstream_model_id(self.upstream, model) or model
        self.metrics = Metrics()
        handler = make_handler(self.upstream, self.model, self.metrics)
        try:
            self.server = ThreadingHTTPServer((host, port), handler)
        except OSError:
            self.server = ThreadingHTTPServer((host, 0), handler)   # the usual port is busy: take any free one
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://{host}:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "Bridge":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def check(upstream: str, model: str) -> dict:
    """End-to-end check: a streamed Anthropic request with a tool, through a bridge, to Muse. Prints JSON."""
    b = Bridge(upstream, model).start()
    res = {"upstream": upstream, "model": b.model, "health": upstream_ok(re.sub(r"/v1/?$", "", upstream))}
    try:
        body = {"model": b.model + "@low", "max_tokens": 512, "stream": True,
                "messages": [{"role": "user", "content": "Call the add tool to add 2 and 3."}],
                "tools": [{"name": "add", "description": "Add two numbers",
                           "input_schema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                                            "required": ["a", "b"]}}]}
        r = urllib.request.Request(b.url + "/v1/messages", json.dumps(body).encode(), {"content-type": "application/json"})
        t0 = time.time()
        events, tool, text = [], None, ""
        with urllib.request.urlopen(r, timeout=600) as resp:
            name = None
            for raw in resp:
                line = raw.decode().strip()
                if line.startswith("event:"):
                    name = line[6:].strip()
                    events.append(name)
                elif line.startswith("data:") and name == "content_block_start":
                    blk = json.loads(line[5:])["content_block"]
                    if blk["type"] == "tool_use":
                        tool = {"name": blk["name"], "args": ""}
                elif line.startswith("data:") and name == "content_block_delta":
                    d = json.loads(line[5:])["delta"]
                    if d["type"] == "input_json_delta" and tool is not None:
                        tool["args"] += d["partial_json"]
                    elif d["type"] == "text_delta":
                        text += d["text"]
                elif line.startswith("data:") and name == "error":
                    res["error"] = json.loads(line[5:])["error"]["message"]
        res.update(seconds=round(time.time() - t0, 1), events=sorted(set(events)), text=text[:200])
        if tool:
            res["tool_call"] = {"name": tool["name"], "input": _parse_args(tool["args"])}
        res["ok"] = bool(tool) and tool["name"] == "add" and "error" not in res
    except urllib.error.HTTPError as e:
        res.update(ok=False, error=f"{e.code}: {e.read().decode(errors='replace')[:300]}")
    except Exception as e:  # noqa: BLE001
        res.update(ok=False, error=str(e))
    finally:
        b.stop()
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--upstream", default="http://localhost:8010/v1", help="Muse Inference's OpenAI base URL")
    ap.add_argument("--model", default="", help="model id at Muse Inference (default: the Glimmer it lists)")
    ap.add_argument("--port", type=int, default=8012)
    ap.add_argument("--check", action="store_true", help="send one test request through and print the result")
    a = ap.parse_args(argv)
    if a.check:
        r = check(a.upstream, a.model)
        print(json.dumps(r))
        return 0 if r.get("ok") else 1
    b = Bridge(a.upstream, a.model, a.port)
    print(f"Muse bridge on {b.url} -> {b.upstream} (model {b.model})", flush=True)
    try:
        b.server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
