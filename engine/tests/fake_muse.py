"""A stand-in for Muse Inference: OpenAI chat completions, streamed or not, with reasoning and tool calls.

Behaviour, so real Claude Code can drive it as a coding agent:
- With tools offered and no tool result yet: call Write (or the first tool) to create hello.txt in the working
  directory named in the system prompt. The call streams in pieces: name first, arguments in fragments.
- Once a tool result is in the conversation: answer "Done." in text.
- Without tools: answer "ok".
Every request is recorded in .requests for the tests to inspect. Set .status to make it fail with that code.
"""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeMuse:
    def __init__(self, model="glimmer_1_5"):
        self.model, self.requests, self.status = model, [], 200
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/health"):
                    return self._json(200, {"status": "ok"})
                if self.path.startswith("/v1/models"):
                    return self._json(200, {"object": "list", "data": [{"id": fake.model, "owned_by": "executorch"}]})
                self._json(404, {"detail": "Not Found"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
                fake.requests.append(body)
                if not self.path.startswith("/v1/chat/completions"):
                    return self._json(404, {"detail": "Not Found"})
                if fake.status != 200:
                    return self._json(fake.status, {"detail": "Not Found" if fake.status == 404 else "boom"})
                if body.get("model") != fake.model:
                    return self._json(404, {"detail": f"model {body.get('model')} not found"})
                plan = fake.reply(body)
                usage = {"prompt_tokens": 1200, "completion_tokens": 42, "prompt_tokens_details": {"cached_tokens": 1000},
                         "completion_tokens_details": {"reasoning_tokens": 12}}
                if not body.get("stream"):
                    msg = {"role": "assistant", "content": plan.get("text"), "reasoning_content": "thinking..."}
                    if plan.get("tool"):
                        name, args = plan["tool"]
                        msg["tool_calls"] = [{"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]
                    return self._json(200, {"id": "c1", "object": "chat.completion", "model": fake.model, "usage": usage,
                                            "choices": [{"index": 0, "message": msg,
                                                         "finish_reason": "tool_calls" if plan.get("tool") else "stop"}]})
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("connection", "close")
                self.end_headers()

                def send(obj):
                    self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
                    self.wfile.flush()

                base = {"id": "c1", "object": "chat.completion.chunk", "model": fake.model}
                for piece in ("Let me ", "think."):
                    send({**base, "choices": [{"index": 0, "delta": {"reasoning_content": piece}}]})
                if plan.get("text"):
                    for piece in re.findall(r".{1,3}", plan["text"], re.S):
                        send({**base, "choices": [{"index": 0, "delta": {"content": piece}}]})
                if plan.get("tool"):
                    name, args = plan["tool"]
                    raw = json.dumps(args)
                    send({**base, "choices": [{"index": 0, "delta": {"tool_calls": [
                        {"index": 0, "id": "call_abc", "type": "function", "function": {"name": name, "arguments": ""}}]}}]})
                    for k in range(0, len(raw), 7):
                        send({**base, "choices": [{"index": 0, "delta": {"tool_calls": [
                            {"index": 0, "function": {"arguments": raw[k:k + 7]}}]}}]})
                send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if plan.get("tool") else "stop"}]})
                if (body.get("stream_options") or {}).get("include_usage"):
                    send({**base, "choices": [], "usage": usage})
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, body: dict) -> dict:
        msgs = body.get("messages", [])
        tools = [t["function"]["name"] for t in body.get("tools") or []]
        if not tools:
            return {"text": "ok"}
        if any(m.get("role") == "tool" for m in msgs):
            return {"text": "Done."}
        system = next((m["content"] for m in msgs if m["role"] == "system"), "")
        m = re.search(r"(?:Working directory|Primary working directory|cwd):\s*(\S+)", str(system))
        where = m.group(1) if m else "."
        if "Write" in tools:
            return {"tool": ("Write", {"file_path": f"{where}/hello.txt", "content": "hi from glimmer\n"})}
        if "add" in tools:
            return {"tool": ("add", {"a": 2, "b": 3})}
        return {"tool": (tools[0], {})}

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
