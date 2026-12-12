"""Regenerate the offline demo fixtures in web/mock/ from the saved lex.uz pages in tests/fixtures/.

The fixtures follow docs/api-contract.md. Everything is derived from the two real snapshots of
lex.uz document 4396428 (2019-10-01 and the current 2026-09-12 revision): provision texts,
hashes, diffs and the revision list. Revisions between those two dates are listed (dates and the
amending-law labels noted on lex.uz) but their texts are not part of the offline data.

Usage (from the repo root):  .venv/Scripts/python web/mock/generate_mock.py
Standard library only; does not import the tahrir package so it keeps working while it changes.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
OUT = Path(__file__).resolve().parent

DISCLAIMER = (
    "Informational text retrieved from a public source; not legal advice. "
    "Check the official publication before relying on it."
)
ATTRIBUTION = "Source: lex.uz — National Database of Legislation of the Republic of Uzbekistan"

ACT = {
    "source": "lexuz",
    "act_id": "4396428",
    "title": "О персональных данных",
    "lang": "ru",
    "url": "https://lex.uz/ru/docs/4396428",
    "official_status": "unofficial Russian translation (LexUz)",
}

# Revision dates from the lex.uz revision menu of the saved pages. Labels only where lex.uz notes name the act.
REVISIONS = [
    {"date": "2019-10-01", "label": "ЗРУ-547"},
    {"date": "2021-01-15", "label": ""},
    {"date": "2021-04-21", "label": ""},
    {"date": "2023-11-29", "label": ""},
    {"date": "2026-03-27", "label": "ЗРУ-1125"},
    {"date": "2026-07-25", "label": "ЗРУ-1158"},
    {"date": "2026-09-12", "label": "ЗРУ-1174"},
]

SNAPSHOTS = {
    "2019-10-01": ("lexuz_4396428_2019-10-01.html", "https://lex.uz/ru/docs/4396428?ONDATE=01.10.2019%2000"),
    "2026-09-12": ("lexuz_4396428_current.html", "https://lex.uz/ru/docs/4396428?ONDATE=12.09.2026%2002"),
}

SUP = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
KIND = {
    "ACT_FORM": "title",
    "ACT_TITLE": "title",
    "GRIF_PARLAMENT": "note",
    "TEXT_HEADER_DEFAULT": "heading",
    "CLAUSE_DEFAULT": "article",
    "ACT_TEXT": "paragraph",
    "BY_DEFAULT": "paragraph",
    "COMMENT": "note",
    "ACT_ESSENTIAL_ELEMENTS": "note",
    "ACT_ESSENTIAL_ELEMENTS_NUM": "note",
    "SIGNATURE": "note",
}


def normalize_text(text: str) -> str:
    """Same canonical form as tahrir.models.normalize_text."""
    t = unicodedata.normalize("NFC", text)
    t = t.replace(" ", " ").replace("’", "'").replace("ʼ", "'").replace("‘", "'")
    t = t.replace("–", "-").replace("—", "-").replace("«", '"').replace("»", '"')
    t = t.replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", t).strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


class _LexParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str | None]] = []
        self.items: list[dict[str, str]] = []
        self.cur: dict[str, str] | None = None
        self.cls: str | None = None
        self.in_sup = False
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        role = None
        if tag == "div":
            classes = a.get("class", "").split()
            if classes and classes[0] in KIND:
                self.cls = classes[0]
            if "lx_elem2" in classes:
                role = "skip"
                self.skip += 1
            idv = a.get("id", "")
            if self.cls and self.cur is None and re.fullmatch(r"(edi)?\d+", idv) and a.get("name") == idv:
                self.cur = {"anchor": idv, "cls": self.cls, "text": ""}
                role = "item"
        if tag == "sup":
            self.in_sup = True
        if tag == "br":
            if self.cur is not None:
                self.cur["text"] += " "
            return
        self.stack.append((tag, role))

    def handle_endtag(self, tag: str) -> None:
        if tag == "sup":
            self.in_sup = False
        while self.stack:
            t, role = self.stack.pop()
            if role == "skip":
                self.skip -= 1
            if role == "item" and self.cur is not None:
                self.cur["text"] = re.sub(r"\s+", " ", self.cur["text"]).strip()
                self.items.append(self.cur)
                self.cur, self.cls = None, None
            if t == tag:
                break

    def handle_data(self, data: str) -> None:
        if self.cur is not None and self.skip == 0:
            self.cur["text"] += data.strip().translate(SUP) if self.in_sup else data


def parse_snapshot(path: Path) -> list[dict[str, str | None]]:
    html = path.read_text(encoding="utf-8")
    parser = _LexParser()
    parser.feed(html[html.find('id="divCont"') - 5 :])
    provisions: list[dict[str, str | None]] = []
    article: str | None = None
    for item in parser.items:
        text, kind = item["text"], KIND[item["cls"]]
        if not text or (kind == "note" and text.startswith("См.")):
            continue  # drop empty nodes and lex.uz navigation notes ("see previous edition")
        if kind == "heading":
            article = None
        if kind == "article":
            m = re.match(r"^(Статья \S+?)\.", text)
            article = m.group(1) if m else text
        provisions.append({"anchor": item["anchor"], "kind": kind, "article": article, "text": text})
    return provisions


def word_segments(before: str, after: str) -> list[dict[str, str]]:
    tok = re.compile(r"\s*\S+")
    a, b = tok.findall(before), tok.findall(after)
    segs: list[dict[str, str]] = []

    def push(op: str, text: str) -> None:
        if not text:
            return
        if segs and segs[-1]["op"] == op:
            segs[-1]["text"] += text
        else:
            segs.append({"op": op, "text": text})

    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            push("equal", "".join(a[i1:i2]))
        else:
            push("delete", "".join(a[i1:i2]))
            push("insert", "".join(b[j1:j2]))
    return segs


def by_article(provisions: list[dict[str, str | None]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for p in provisions:
        if p["article"] and p["kind"] == "paragraph":
            out.setdefault(str(p["article"]), []).append(str(p["text"]))
        elif p["article"] and p["kind"] == "article":
            out.setdefault(str(p["article"]), [])
    return out


def article_titles(provisions: list[dict[str, str | None]]) -> dict[str, str]:
    return {str(p["article"]): str(p["text"]) for p in provisions if p["kind"] == "article"}


def diff_paragraphs(before: list[str], after: list[str]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    sm = difflib.SequenceMatcher(None, [normalize_text(x) for x in before], [normalize_text(x) for x in after])
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        olds, news = before[i1:i2], after[j1:j2]
        while olds and news:
            o, n = olds[0], news[0]
            if difflib.SequenceMatcher(None, o, n).ratio() >= 0.5:
                out.append({"op": "changed", "before": o, "after": n, "segments": word_segments(o, n)})
                olds, news = olds[1:], news[1:]
            elif len(olds) >= len(news):
                out.append({"op": "removed", "before": olds.pop(0)})
            else:
                out.append({"op": "added", "after": news.pop(0)})
        out += [{"op": "removed", "before": o} for o in olds]
        out += [{"op": "added", "after": n} for n in news]
    return out


def build_diff(old: list[dict[str, str | None]], new: list[dict[str, str | None]]) -> dict[str, object]:
    a, b = by_article(old), by_article(new)
    order = list(b)
    for i, art in enumerate(a):  # insert removed articles after their predecessor
        if art not in b:
            prev = list(a)[i - 1] if i else None
            order.insert(order.index(prev) + 1 if prev in order else 0, art)
    titles_a, titles_b = article_titles(old), article_titles(new)
    articles, summary = [], {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for art in order:
        if art not in a:  # a new article: its heading line is new text too
            status, paras = "added", [{"op": "added", "after": t} for t in [titles_b[art], *b[art]]]
        elif art not in b:
            status, paras = "removed", [{"op": "removed", "before": t} for t in [titles_a[art], *a[art]]]
        else:
            paras = diff_paragraphs(a[art], b[art])
            if titles_a.get(art) != titles_b.get(art):
                head_a, head_b = titles_a[art], titles_b[art]
                paras.insert(
                    0, {"op": "changed", "before": head_a, "after": head_b, "segments": word_segments(head_a, head_b)}
                )
            status = "changed" if paras else "unchanged"
        summary[status] += 1
        if status != "unchanged":
            articles.append({"article": art, "status": status, "paragraphs": paras})
    return {"summary": summary, "articles": articles}


def _find(quote: str, provisions: list[dict[str, str | None]]) -> tuple[dict[str, str | None] | None, float]:
    q = normalize_text(quote).lower()
    best, score = None, 0.0
    for p in provisions:
        if p["kind"] not in ("paragraph", "article"):
            continue
        t = normalize_text(str(p["text"])).lower()
        s = 1.0 if q in t else difflib.SequenceMatcher(None, q, t).ratio()
        if s > score:
            best, score = p, s
    return best, score


VERIFY_SAMPLES = {
    "verify_outdated.json": (
        "обработке персональных данных физическим лицом в личных, бытовых целях и не связанной "
        "с его профессиональной или коммерческой деятельностью;",
        None,
    ),
    "verify_current.json": (
        "Обязательному хранению на территории Республики Узбекистан подлежат следующие персональные данные:",
        None,
    ),
    "verify_never_matched.json": (
        "Персональные данные граждан Республики Узбекистан подлежат обязательному хранению исключительно "
        "на серверах, расположенных на территории Республики Узбекистан, с 1 января 2019 года.",
        "2020-01-01",
    ),
}


def build_verify(quote: str, claimed: str | None, snaps: dict[str, list[dict[str, str | None]]]) -> dict[str, object]:
    current_rev = max(snaps)
    hits = {rev: _find(quote, provs) for rev, provs in sorted(snaps.items())}
    matching = [rev for rev, (_, s) in hits.items() if s >= 0.9]
    base: dict[str, object] = {"act": ACT, "quote": quote, "claimed_date": claimed}
    tail = {"disclaimer": DISCLAIMER, "attribution": ATTRIBUTION}
    if not matching:
        best_rev, (best, score) = max(hits.items(), key=lambda kv: kv[1][1])
        return {
            **base,
            "status": "never_matched",
            "explanation": (
                f"Quote not found in the {len(snaps)} checked revisions; the closest provision "
                f"({best['article'] if best else 'none'}, {best_rev}) is only {score:.0%} similar."
            ),
            "matched": None,
            "matching_revisions": [],
            "current": None,
            "segments": [],
            **tail,
        }
    if current_rev in matching:
        p, s = hits[current_rev]
        assert p is not None
        return {
            **base,
            "status": "current",
            "explanation": f"Quote matches {p['article']} in the current revision ({current_rev}).",
            "matched": {
                "article": p["article"],
                "revision_date": current_rev,
                "similarity": round(s, 2),
                "text": p["text"],
            },
            "matching_revisions": matching,
            "current": {"revision_date": current_rev, "text": p["text"]},
            "segments": [{"op": "equal", "text": p["text"]}],
            **tail,
        }
    rev = matching[-1]
    p, s = hits[rev]
    assert p is not None
    same_article = [x for x in snaps[current_rev] if x["article"] == p["article"] and x["kind"] == "paragraph"]
    if not same_article:
        status, cur, segs = "repealed", None, []
        explanation = (
            f"Quote matches {p['article']} as of {rev}; that article is absent in the current revision ({current_rev})."
        )
    else:
        target = max(same_article, key=lambda x: difflib.SequenceMatcher(None, str(p["text"]), str(x["text"])).ratio())
        status, cur = "accurate_then_amended", {"revision_date": current_rev, "text": target["text"]}
        segs = word_segments(str(p["text"]), str(target["text"]))
        explanation = (
            f"Quote matches {p['article']} as of {rev}; the current revision ({current_rev}) words it differently. "
            "lex.uz notes this paragraph was restated by Law ЗРУ-1125 of 26.03.2026."
            if p["article"] == "Статья 3"
            else f"Quote matches {p['article']} as of {rev}; the current revision ({current_rev}) words it differently."
        )
    return {
        **base,
        "status": status,
        "explanation": explanation,
        "matched": {"article": p["article"], "revision_date": rev, "similarity": round(s, 2), "text": p["text"]},
        "matching_revisions": matching,
        "current": cur,
        "segments": segs,
        **tail,
    }


def dmy(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{d}.{m}.{y}"


def write(name: str, data: object) -> None:
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main() -> None:
    snaps: dict[str, list[dict[str, str | None]]] = {}
    for rev, (fname, url) in SNAPSHOTS.items():
        path = FIXTURES / fname
        provisions = parse_snapshot(path)
        snaps[rev] = provisions
        retrieved = datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(microsecond=0)
        write(
            f"as_of_{rev}.json",
            {
                "act": ACT,
                "requested_date": rev,
                "revision_date": rev,
                "article": None,
                "provisions": provisions,
                "truncated": False,
                "snapshot_sha256": sha256_text("\n".join(str(p["text"]) for p in provisions)),
                "source_url": url,
                "retrieved_at": retrieved.isoformat().replace("+00:00", "Z"),
                "later_revisions": [r for r in REVISIONS if r["date"] > rev],
                "pending_revisions": [],
                "citation": f"Закон РУз «О персональных данных», ред. от {dmy(rev)} (lex.uz, док. 4396428)",
                "disclaimer": DISCLAIMER,
                "attribution": ATTRIBUTION,
            },
        )

    write("acts.json", {"acts": [ACT]})
    write("revisions.json", {"act": ACT, "revisions": REVISIONS})

    old, new = snaps["2019-10-01"], snaps["2026-09-12"]
    diff = build_diff(old, new)
    write(
        "diff_2019-10-01_2026-09-12.json",
        {
            "act": ACT,
            "from": {"requested": "2019-10-01", "revision_date": "2019-10-01"},
            "to": {"requested": "2026-09-12", "revision_date": "2026-09-12"},
            **diff,
            "from_sha256": sha256_text("\n".join(str(p["text"]) for p in old)),
            "to_sha256": sha256_text("\n".join(str(p["text"]) for p in new)),
            "disclaimer": DISCLAIMER,
            "attribution": ATTRIBUTION,
        },
    )
    for name, (quote, claimed) in VERIFY_SAMPLES.items():
        result = build_verify(quote, claimed, snaps)
        write(name, result)
        print(name, result["status"])
    print("summary", diff["summary"])


if __name__ == "__main__":
    main()
