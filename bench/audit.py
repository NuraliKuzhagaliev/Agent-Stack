"""Independent ground-truth audit: for every question, the correct option must appear in the article text served
for the question date, and the wrong option must not.

Usage: python -m bench.audit (writes bench/questions.audited.json)
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from tahrir.engine import Tahrir, TahrirError
from tahrir.models import normalize_text
from tahrir.sources.ecfr import ECFRSource
from tahrir.sources.lexuz import LexUzSource
from tahrir.store import SnapshotStore


async def main() -> None:
    qs = json.loads(Path("bench/questions.json").read_text(encoding="utf-8"))
    eng = Tahrir(sources={"lexuz": LexUzSource(), "ecfr": ECFRSource()}, store=SnapshotStore())
    ok, bad = 0, []
    for q in qs:
        try:
            res = await eng.as_of(q["source"], q["act_id"], q["date"], q["article"])
        except TahrirError as exc:
            bad.append((q["id"], f"error {exc}"))
            continue
        text = normalize_text(" ".join(p["text"] for p in res["provisions"]))
        right = normalize_text(q["options"]["AB".index(q["answer"])])
        wrong = normalize_text(q["options"][1 - "AB".index(q["answer"])])
        if right in text and wrong not in text:
            ok += 1
        else:
            bad.append((q["id"], f"right_in={right in text} wrong_in={wrong in text}"))
    print(f"audit: {ok}/{len(qs)} questions consistent")
    for b in bad:
        print("  inconsistent:", b)
    bad_ids = {b[0] for b in bad}
    kept = [q for q in qs if q["id"] not in bad_ids]
    Path("bench/questions.audited.json").write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {len(kept)} audited questions to bench/questions.audited.json")


if __name__ == "__main__":
    asyncio.run(main())
