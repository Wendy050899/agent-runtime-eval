"""Local OpenAI-compatible chat-completions server for EvalOps verification without an API key.

It wraps the deterministic MockLLMClient behind the real ``/v1/chat/completions`` HTTP protocol, so
``LLM_MODE=openai`` exercises the actual httpx client, retry/backoff, token accounting and EvalOps
pipeline. It is a local compatibility model, not a real external LLM.
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agents.llm import MockLLMClient  # noqa: E402
from app.domain.models import LLMMessage  # noqa: E402


class _State:
    def __init__(self, fail_first: int = 0, model: str = "local-openai-compatible") -> None:
        self.fail_first = fail_first
        self.model = model
        self.requests = 0
        self.failed = 0


def _handler(state: _State) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeOpenAI/1.0"

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path in {"/health", "/v1/health"}:
                self._send(200, {"status": "ok", "requests": state.requests, "failed": state.failed})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path not in {"/v1/chat/completions", "/chat/completions"}:
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError:
                self._send(400, {"error": "invalid json"})
                return
            state.requests += 1
            if state.requests <= state.fail_first:
                state.failed += 1
                self._send(503, {"error": {"message": "simulated upstream 503"}})
                return
            try:
                messages = [
                    LLMMessage(role=str(item.get("role", "user")), content=str(item.get("content", "")))
                    for item in body.get("messages", [])
                ]
                response = MockLLMClient().complete(messages)
                self._send(
                    200,
                    {
                        "id": f"chatcmpl-fake-{state.requests}",
                        "object": "chat.completion",
                        "model": state.model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": response.content},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": response.usage.prompt_tokens,
                            "completion_tokens": response.usage.completion_tokens,
                            "total_tokens": response.usage.prompt_tokens + response.usage.completion_tokens,
                        },
                    },
                )
            except Exception as exc:  # pragma: no cover - defensive server path
                self._send(500, {"error": {"message": str(exc)}})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return Handler


def create_server(
    host: str = "127.0.0.1", port: int = 18080, fail_first: int = 0
) -> ThreadingHTTPServer:
    state = _State(fail_first=fail_first)
    server = ThreadingHTTPServer((host, port), _handler(state))
    server.state = state  # type: ignore[attr-defined]
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Local OpenAI-compatible mock server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--fail-first", type=int, default=0)
    args = parser.parse_args()
    server = create_server(args.host, args.port, fail_first=args.fail_first)
    print(
        f"[fake-openai] listening on http://{args.host}:{args.port}/v1 "
        f"(fail_first={args.fail_first})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
