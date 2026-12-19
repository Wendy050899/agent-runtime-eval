"""Run the EvalOps pipeline through a local OpenAI-compatible HTTP model.

Starts scripts/fake_openai_server.py in-process, then invokes the normal CLI eval command with
LLM_MODE=openai so the real httpx client, retries, usage accounting and gate are exercised without
an external API key. This is a local compatibility model, not a real external LLM.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.fake_openai_server import create_server  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="EvalOps over local OpenAI-compatible HTTP model")
    parser.add_argument("--dataset", default="data/eval/baseline.jsonl")
    parser.add_argument("--policy-file", default="data/policies/policy-v1.json")
    parser.add_argument("--prompt-version", default="planner_v1")
    parser.add_argument("--out-dir", default="artifacts/eval_openai")
    parser.add_argument("--fail-first", type=int, default=0)
    parser.add_argument("--baseline", default="none")
    args = parser.parse_args()

    server = create_server(port=0, fail_first=args.fail_first)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}/v1"
    env = dict(os.environ)
    env.update(
        {
            "LLM_MODE": "openai",
            "OPENAI_API_KEY": "local-compatible-key",
            "OPENAI_BASE_URL": base_url,
            "OPENAI_MODEL": "local-openai-compatible",
            "LLM_MAX_RETRIES": "1",
            "LLM_RETRY_BACKOFF_SECONDS": "0.05",
            "PYTHONUTF8": "1",
        }
    )
    command = [
        sys.executable,
        "-m",
        "app.cli",
        "eval",
        "run",
        "--dataset",
        args.dataset,
        "--policy-file",
        args.policy_file,
        "--prompt-version",
        args.prompt_version,
        "--baseline",
        args.baseline,
        "--out-dir",
        args.out_dir,
    ]
    print(f"[eval-openai] server={base_url} fail_first={args.fail_first}", flush=True)
    print(f"[eval-openai] command={' '.join(command)}", flush=True)
    try:
        completed = subprocess.run(command, cwd=str(ROOT), env=env, check=False)
        requests = getattr(server.state, "requests", 0)
        failed = getattr(server.state, "failed", 0)
        print(f"[eval-openai] exit={completed.returncode} requests={requests} injected_failures={failed}")
        return completed.returncode
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
