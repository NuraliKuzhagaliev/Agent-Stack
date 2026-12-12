"""Generate ChronoLaw-Bench questions from real revision histories.

Each question asks which wording of a provision applied on a given date. The options are the actual wordings of
that provision in different revisions, so the ground truth comes from the source's own revision data and no hand
labelling is needed. A sample is spot-checked by hand (see bench/README.md).

Usage: python -m bench.generate --out bench/questions.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from tahrir.engine import Tahrir, TahrirError
from tahrir.sources.catalog import CATALOG
from tahrir.sources.ecfr import ECFRSource, changed_sections
from tahrir.sources.lexuz import LexUzSource
from tahrir.store import SnapshotStore

ECFR_PARTS: list[tuple[int, str]] = [(12, "1026"), (17, "240"), (21, "101"), (40, "52")]
MAX_PER_ACT = 4
MIN_LEN, MAX_LEN = 40, 600


def _midpoint(a: date, b: date) -> date:
    return a + timedelta(days=max(1, (b - a).days // 2))


def _pick_changed(diff: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(article, before, after) for changed paragraphs of reasonable length."""
    out = []
    for art in diff.get("articles", []):
        for p in art.get("paragraphs", []):
            if p.get("op") == "changed":
                b, a = p.get("before", ""), p.get("after", "")
                if MIN_LEN <= len(b) <= MAX_LEN and MIN_LEN <= len(a) <= MAX_LEN and b != a:
                    out.append((art["article"], b, a))
    return out


async def questions_for_act(eng: Tahrir, source: str, act_id: str, rng: random.Random) -> list[dict[str, Any]]:
    revs = (await eng.revisions(source, act_id))["revisions"]
    dates = [date.fromisoformat(r["date"]) for r in revs]
    qs: list[dict[str, Any]] = []
    for older, newer in zip(dates, dates[1:], strict=False):
        if len(qs) >= MAX_PER_ACT:
            break
        try:
            diff = await eng.diff(source, act_id, older.isoformat(), newer.isoformat())
        except TahrirError:
            continue
        changed = _pick_changed(diff)
        if not changed:
            continue
        article, before, after = rng.choice(changed)
        ask_old = rng.random() < 0.6  # most questions target the past, where models go stale
        asked = _midpoint(older, newer) if ask_old else newer + timedelta(days=1)
        correct = before if ask_old else after
        options = [before, after]
        rng.shuffle(options)
        qs.append(
            {
                "id": f"{source}:{act_id}:{article}:{asked.isoformat()}",
                "source": source,
                "act_id": act_id,
                "act_title": diff["act"]["title"],
                "article": article,
                "date": asked.isoformat(),
                "options": options,
                "answer": "AB"[options.index(correct)],
                "targets_past": ask_old,
                "revision_older": older.isoformat(),
                "revision_newer": newer.isoformat(),
            }
        )
    return qs


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="bench/questions.json")
    ap.add_argument("--seed", type=int, default=48)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    eng = Tahrir(sources={"lexuz": LexUzSource(), "ecfr": ECFRSource()}, store=SnapshotStore())

    targets: list[tuple[str, str]] = [("lexuz", a.act_id) for a in CATALOG]
    for title, part in ECFR_PARTS:
        try:
            for section, _revs in await changed_sections(title, part, since=date(2017, 1, 1), limit=8):
                targets.append(("ecfr", section if ":" in section else f"{title}:{section}"))
        except Exception as exc:  # upstream hiccup: skip the part, keep going
            print(f"skip eCFR {title}/{part}: {exc}")

    questions: list[dict[str, Any]] = []
    for source, act_id in targets:
        try:
            got = await questions_for_act(eng, source, act_id, rng)
        except TahrirError as exc:
            print(f"skip {source}:{act_id}: {exc}")
            continue
        print(f"{source}:{act_id}: {len(got)} questions")
        questions.extend(got)

    Path(args.out).write_text(json.dumps(questions, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {len(questions)} questions to {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
