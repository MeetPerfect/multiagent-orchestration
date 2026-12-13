"""把真实模型的一次输出录成 golden 样本，供离线回放使用。

用法：
    set -a && . ../.env && set +a
    PYTHONPATH=src python3 examples/record_live.py --repo ../targets/SimCRUD --shards 3

产物写到 fixtures/live-recordings/<repo>-<shard>.json，包含模型原文、usage、耗时。
录一次要花钱，但之后每次 CI 都能在不联网的情况下校验"编排链路有没有把真实输出弄坏"。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "live_scan", Path(__file__).resolve().parent / "live_scan.py"
)
_scan = importlib.util.module_from_spec(_spec)
sys.modules["live_scan"] = _scan
_spec.loader.exec_module(_scan)

from orchestra.errors import RetryableError
from orchestra.llm import OpenAICompatClient

OUT_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "live-recordings"


async def call_with_retry(client: OpenAICompatClient, messages, attempts: int = 4):
    last: Exception | None = None
    for i in range(attempts):
        try:
            return await client.complete(messages, max_tokens=2000)
        except RetryableError as exc:
            last = exc
            await asyncio.sleep(2.0 * (2**i))
    raise last  # type: ignore[misc]


async def main_async(args) -> int:
    repo = Path(args.repo).resolve()
    shards = _scan.split(repo, args.shards, args.char_budget)
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("缺少 OPENAI_API_KEY")
        return 2
    client = OpenAICompatClient(
        api_key=api_key,
        model=os.environ.get("OPENAI_MODEL", "gpt-5.6"),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        timeout=180,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for s in shards:
        body = s.render(repo)
        messages = [
            {"role": "system", "content": _scan.SYSTEM},
            {"role": "user", "content": f"仓库 {repo.name} 分片 {s.name}\n\n{body}"},
        ]
        started = time.monotonic()
        data = await call_with_retry(client, messages)
        elapsed = int((time.monotonic() - started) * 1000)
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage") or {}
        record = {
            "repo": repo.name,
            "shard": s.name,
            "model": client.model,
            "files": [str(f.relative_to(repo)) for f in s.files],
            "prompt_chars": len(body),
            "response": text,
            "usage": {
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            },
            "elapsed_ms": elapsed,
        }
        path = OUT_DIR / f"{repo.name}-{s.name}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{s.name}: {len(text)} 字符, {record['usage']['total_tokens']} token, {elapsed}ms -> {path.name}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--shards", type=int, default=3)
    ap.add_argument("--char-budget", type=int, default=60_000)
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()