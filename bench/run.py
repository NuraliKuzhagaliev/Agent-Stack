"""Run ChronoLaw-Bench: the same questions under three conditions.

  none     - the model answers from memory.
  current  - the model has a tool returning only the CURRENT text of the article (what a typical legal MCP gives).
  tahrir   - the model has Tahrir's law_as_of / law_diff / changes_since tools.

Usage: ANTHROPIC_API_KEY=... python -m bench.run --models claude-haiku-5-5 claude-sonnet-5-5 --repeats 1
Writes bench/results/<timestamp>.json and prints a summary table.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any

from anthropic import AsyncAnthropic

from tahrir.engine import Tahrir, TahrirError
from tahrir.sources.ecfr import ECFRSource
from tahrir.sources.lexuz import LexUzSource
from tahrir.store import SnapshotStore

SYSTEM = (
    "You answer questions about the wording of laws and regulations on a specific date. "
    "Finish with a line 'ANSWER: A' or 'ANSWER: B'."
)
MAX_STEPS = 6


def _prompt(q: dict[str, Any]) -> str:
    return (
        f"Act: {q['act_title']} (source: {q['source']}, act id: {q['act_id']}).\n"
        f"Provision: {q['article']}.\n"
        f"Which wording of this provision applied on {q['date']}?\n\n"
        f"A) {q['options'][0]}\n\nB) {q['options'][1]}"
    )


def _schema(props: dict[str, str], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {k: {"type": "string", "description": v} for k, v in props.items()},
        "required": required,
    }


TAHRIR_TOOLS = [
    {
        "name": "law_as_of",
        "description": "Text of an act as it stood on a date (YYYY-MM-DD), optionally one article.",
        "input_schema": _schema(
            {"source": "lexuz or ecfr", "act_id": "act id", "date": "YYYY-MM-DD", "article": "article label"},
            ["source", "act_id", "date"],
        ),
    },
    {
        "name": "law_diff",
        "description": "Changes in an act between two dates.",
        "input_schema": _schema(
            {"source": "", "act_id": "", "date_from": "", "date_to": "", "article": ""},
            ["source", "act_id", "date_from", "date_to"],
        ),
    },
    {
        "name": "changes_since",
        "description": "Revisions published after a date and the articles they changed.",
        "input_schema": _schema({"source": "", "act_id": "", "date": ""}, ["source", "act_id", "date"]),
    },
]
CURRENT_TOOLS = [
    {
        "name": "get_law_text",
        "description": "Current text of an act, optionally one article.",
        "input_schema": _schema(
            {"source": "lexuz or ecfr", "act_id": "act id", "article": "article label"}, ["source", "act_id"]
        ),
    },
]


def _compact(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False)[:12000]


async def _call_tool(eng: Tahrir, name: str, args: dict[str, Any]) -> str:
    try:
        if name == "law_as_of":
            return _compact(await eng.as_of(args["source"], args["act_id"], args["date"], args.get("article")))
        if name == "law_diff":
            return _compact(
                await eng.diff(args["source"], args["act_id"], args["date_from"], args["date_to"], args.get("article"))
            )
        if name == "changes_since":
            return _compact(await eng.changes_since(args["source"], args["act_id"], args["date"]))
        if name == "get_law_text":
            res = await eng.as_of(args["source"], args["act_id"], time.strftime("%Y-%m-%d"), args.get("article"))
            # strip every temporal hint: this baseline only knows the current text
            return _compact({"act": res["act"], "provisions": res["provisions"]})
        return f"unknown tool {name}"
    except (TahrirError, KeyError) as exc:
        return f"error: {exc}"


def load_dotenv(path: Path = Path(".env"), keys: tuple[str, ...] = ("ANTHROPIC_API_KEY",)) -> None:
    """Load selected keys from a local .env without printing them; existing environment wins."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name in keys and not os.environ.get(name):
            os.environ[name] = value.strip().strip('"').strip("'")


async def ask_safe(client: AsyncAnthropic, eng: Tahrir, model: str, cond: str, q: dict[str, Any]) -> dict[str, Any]:
    """ask() with retries; a persistent failure becomes an error row instead of aborting the run."""
    last = ""
    for attempt in range(4):
        try:
            return await ask(client, eng, model, cond, q)
        except Exception as exc:  # API overload, rate limit, network
            last = f"{type(exc).__name__}: {str(exc)[:200]}"
            await asyncio.sleep(2**attempt * 3)
    return {
        "id": q["id"],
        "model": model,
        "condition": cond,
        "picked": None,
        "correct": False,
        "targets_past": q["targets_past"],
        "steps": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "error": last,
    }


async def ask(client: AsyncAnthropic, eng: Tahrir, model: str, cond: str, q: dict[str, Any]) -> dict[str, Any]:
    tools = {"none": [], "current": CURRENT_TOOLS, "tahrir": TAHRIR_TOOLS}[cond]
    messages: list[dict[str, Any]] = [{"role": "user", "content": _prompt(q)}]
    steps, usage_in, usage_out, text = 0, 0, 0, ""
    while steps < MAX_STEPS:
        steps += 1
        kwargs: dict[str, Any] = {"model": model, "max_tokens": 1024, "system": SYSTEM, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        resp = await client.messages.create(**kwargs)
        usage_in += resp.usage.input_tokens
        usage_out += resp.usage.output_tokens
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [b for b in resp.content if b.type == "tool_use"]
        if not calls:
            break
        messages.append({"role": "assistant", "content": resp.content})
        results = [
            {"type": "tool_result", "tool_use_id": c.id, "content": await _call_tool(eng, c.name, c.input)}
            for c in calls
        ]
        messages.append({"role": "user", "content": results})
    m = re.search(r"ANSWER:\s*([AB])", text)
    picked = m.group(1) if m else None
    return {
        "id": q["id"],
        "model": model,
        "condition": cond,
        "picked": picked,
        "correct": picked == q["answer"],
        "targets_past": q["targets_past"],
        "steps": steps,
        "input_tokens": usage_in,
        "output_tokens": usage_out,
    }


def _bootstrap_ci(xs: list[bool], n: int = 2000, seed: int = 0) -> tuple[float, float]:
    rng = random.Random(seed)
    if not xs:
        return (0.0, 0.0)
    means = sorted(sum(rng.choice(xs) for _ in xs) / len(xs) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n)]


def summarize(rows: list[dict[str, Any]]) -> str:
    lines = [
        "| model | condition | accuracy | 95% CI | past-date accuracy | no answer | avg steps | n |",
        "|---|---|---|---|---|---|---|---|",
    ]
    keys = sorted({(r["model"], r["condition"]) for r in rows})
    for model, cond in keys:
        rs = [r for r in rows if r["model"] == model and r["condition"] == cond]
        acc = [r["correct"] for r in rs]
        past = [r["correct"] for r in rs if r["targets_past"]]
        lo, hi = _bootstrap_ci(acc)
        past_acc = sum(past) / len(past) if past else 0.0
        avg_steps = sum(r["steps"] for r in rs) / len(rs)
        lines.append(
            f"| {model} | {cond} | {sum(acc) / len(acc):.0%} | {lo:.0%}–{hi:.0%} | "
            f"{past_acc:.0%} | {sum(r['picked'] is None for r in rs)} | {avg_steps:.1f} | {len(rs)} |"
        )
    return "\n".join(lines)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", default="bench/questions.audited.json")
    ap.add_argument("--models", nargs="+", default=["claude-haiku-5-5", "claude-sonnet-5-5"])
    ap.add_argument("--conditions", nargs="+", default=["none", "current", "tahrir"])
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()

    qs = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    if args.limit:
        qs = qs[: args.limit]
    load_dotenv()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("ANTHROPIC_API_KEY is not set (environment or .env)")
    client = AsyncAnthropic()
    eng = Tahrir(sources={"lexuz": LexUzSource(), "ecfr": ECFRSource()}, store=SnapshotStore())
    sem = asyncio.Semaphore(args.concurrency)
    out = Path("bench/results")
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    partial = out / f"{stamp}.partial.jsonl"
    rows: list[dict[str, Any]] = []

    async def one(model: str, cond: str, q: dict[str, Any]) -> None:
        async with sem:
            row = await ask_safe(client, eng, model, cond, q)
        rows.append(row)
        with partial.open("a", encoding="utf-8") as fh:  # incremental: a crash keeps finished rows
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if len(rows) % 20 == 0:
            print(f"{len(rows)} done", flush=True)

    jobs = [one(m, c, q) for _ in range(args.repeats) for m in args.models for c in args.conditions for q in qs]
    await asyncio.gather(*jobs)
    errors = [r for r in rows if r.get("error")]
    if errors:
        print(f"{len(errors)} rows failed after retries (excluded from the table): {errors[0]['error']}")
    rows_ok = [r for r in rows if not r.get("error")]
    (out / f"{stamp}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    table = summarize(rows_ok)
    (out / f"{stamp}.md").write_text(table + "\n", encoding="utf-8")
    print(table)


if __name__ == "__main__":
    asyncio.run(main())
