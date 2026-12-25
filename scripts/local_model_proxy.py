"""Loopback OpenAI non-streaming -> upstream streaming proxy for band-deduction grading.

SmarTAI's SafeRelayProvider sends non-streaming chat-completions requests, while
the domestic vLLM gateway (http://210.45.79.147:8000/v1) is reliable only with
stream=True and always emits reasoning tokens. This proxy listens on loopback
(allowlisted via SMARTAI_LOCAL_LLM_BASE_URLS) and converts requests.

Usage:
  set DEEPSEEK_API_KEY=...
  python scripts/local_model_proxy.py --port 18080
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_BASE = os.environ.get("UPSTREAM_BASE_URL", "http://210.45.79.147:8000/v1").rstrip("/")
UPSTREAM_MODEL = os.environ.get("UPSTREAM_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash-1214")
IDLE_TIMEOUT = float(os.environ.get("PROXY_IDLE_TIMEOUT", "120"))
WALL_TIMEOUT = float(os.environ.get("PROXY_WALL_TIMEOUT", "900"))


def call_upstream_stream(payload: dict) -> dict:
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    body = dict(payload)
    body["model"] = UPSTREAM_MODEL
    body["stream"] = True
    for k in ("reasoning_effort", "thinking", "service_tier", "stream_options"):
        body.pop(k, None)
    body.setdefault("max_tokens", 12000)
    body.setdefault("temperature", 0.0)
    last_err = None
    for attempt in range(1, 4):
        req = urllib.request.Request(
            UPSTREAM_BASE + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
            },
        )
        parts: list[str] = []
        finish_reason = None
        usage = {}
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=IDLE_TIMEOUT) as resp:
                for raw in resp:
                    if time.monotonic() - t0 > WALL_TIMEOUT:
                        raise TimeoutError(f"wall timeout {WALL_TIMEOUT}s")
                    if not raw.startswith(b"data:"):
                        continue
                    data = raw[5:].strip()
                    if data == b"[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except Exception:
                        continue
                    if obj.get("usage"):
                        usage = obj["usage"]
                    for ch in obj.get("choices", []):
                        if ch.get("finish_reason"):
                            finish_reason = ch["finish_reason"]
                        delta = ch.get("delta") or {}
                        c = delta.get("content") or ""
                        if c:
                            parts.append(c)
            text = "".join(parts)
            if text.strip():
                return {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": UPSTREAM_MODEL,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": finish_reason or "stop",
                    }],
                    "usage": usage,
                }
            last_err = RuntimeError(f"empty content after {time.monotonic() - t0:.0f}s")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(min(5 * attempt, 15))
    raise RuntimeError(f"upstream failed after 3 attempts: {last_err}")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.endswith("/models"):
            self._send_json(200, {
                "object": "list",
                "data": [{"id": UPSTREAM_MODEL, "object": "model", "created": 0, "owned_by": "local-proxy"}],
            })
        elif path.endswith("/health") or path == "/health":
            self._send_json(200, {"status": "ok"})
        else:
            self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if not path.endswith("/chat/completions"):
            self._send_json(404, {"error": {"message": "not found"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            result = call_upstream_stream(payload)
            self._send_json(200, result)
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": {"message": str(exc), "type": "upstream_error"}})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"band model proxy listening on http://{args.host}:{args.port}/v1 -> {UPSTREAM_BASE} ({UPSTREAM_MODEL})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
