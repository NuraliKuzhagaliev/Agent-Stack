"""Deterministic benchmark of verify_citation (no LLM, no API key).

For every audited question we take both real wordings (older and newer revision) and ask verify_citation whether
each is still current. Ground truth comes from the current text served by law_as_of for today: a wording is
"current" iff it occurs verbatim in today's article text. We report how many stale quotes are caught and how many
current quotes are wrongly flagged.

Usage: python -m bench.verify_bench
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from tahrir.engine import Tahrir, TahrirError
from tahrir.models import normalize_text
from tahrir.sources.ecfr import ECFRSource
from tahrir.sources.lexuz import LexUzSource
from tahrir.store import SnapshotStore


async def main() -> None:
    qs = json.loads(Path("bench/questions.audited.json").read_text(encoding="utf-8"))
    eng = Tahrir(sources={"lexuz": LexUzSource(), "ecfr": ECFRSource()}, store=SnapshotStore())
    today = time.strftime("%Y-%m-%d")
    rows: list[dict[str, Any]] = []
    for q in qs:
        try:
            cur = await eng.as_of(q["source"], q["act_id"], today, q["article"])
            current_text = normalize_text(" ".join(p["text"] for p in cur["provisions"]))
        except TahrirError:
            current_text = ""  # article no longer exists today: any wording of it is stale
        for wording in q["options"]:
            truth_current = normalize_text(wording).lower() in current_text.lower()
            t0 = time.perf_counter()
            try:
                res = await eng.verify(q["source"], q["act_id"], wording, None)
                status = res["status"]
            except TahrirError as exc:
                status = f"error:{exc.code}"
            rows.append(
                {
                    "id": q["id"],
                    "truth_current": truth_current,
                    "status": status,
                    "seconds": round(time.perf_counter() - t0, 3),
                }
            )

    stale = [r for r in rows if not r["truth_current"]]
    fresh = [r for r in rows if r["truth_current"]]
    caught = sum(r["status"] in ("accurate_then_amended", "repealed", "wrong_date") for r in stale)
    false_flags = sum(r["status"] != "current" for r in fresh)
    errors = sum(r["status"].startswith("error") for r in rows)
    summary = {
        "quotes": len(rows),
        "stale_quotes": len(stale),
        "stale_caught": caught,
        "stale_recall": round(caught / len(stale), 3) if stale else None,
        "current_quotes": len(fresh),
        "current_wrongly_flagged": false_flags,
        "errors": errors,
        "median_seconds": sorted(r["seconds"] for r in rows)[len(rows) // 2] if rows else None,
    }
    out = Path("bench/results")
    out.mkdir(parents=True, exist_ok=True)
    (out / "verify_bench.json").write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
