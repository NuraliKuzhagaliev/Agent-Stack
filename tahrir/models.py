"""Core data model shared by sources, engine, server and benchmark."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Literal

ProvisionKind = Literal["title", "heading", "article", "paragraph", "note"]

DISCLAIMER = (
    "Informational text retrieved from a public source; not legal advice. "
    "Check the official publication before relying on it."
)


def normalize_text(text: str) -> str:
    """Canonical form used for hashing and quote matching (NFC, unified quotes/dashes, collapsed spaces)."""
    t = unicodedata.normalize("NFC", text)
    t = t.replace(" ", " ").replace("’", "'").replace("ʼ", "'").replace("‘", "'")
    t = t.replace("–", "-").replace("—", "-").replace("«", '"').replace("»", '"')
    t = t.replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", t).strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ActRef:
    """A legal act known to a source."""

    source: str  # "lexuz" | "ecfr"
    act_id: str  # source-specific stable id, e.g. "4396428" or "17:240.10b-5"
    title: str
    lang: str  # "ru" | "uz" | "en"
    url: str


@dataclass(frozen=True)
class Provision:
    """One addressable unit of an act in a given revision."""

    anchor: str  # stable id within the act (lex.uz element id, eCFR paragraph path); unique per snapshot
    kind: ProvisionKind
    text: str
    article: str | None = None  # article/section label this unit belongs to, e.g. "Статья 27¹" or "240.10b-5(a)"


@dataclass(frozen=True)
class Revision:
    """A dated consolidated version of an act as published by the source."""

    date: date  # date from which this consolidated text applies according to the source
    label: str = ""  # source label, e.g. amending act reference


@dataclass
class Snapshot:
    """Full text of an act as of one revision."""

    act: ActRef
    revision_date: date  # the revision actually served (<= requested date)
    requested_date: date | None
    provisions: list[Provision]
    revisions: list[Revision]  # all revisions known for the act, ascending
    source_url: str  # URL that reproduces this exact text
    retrieved_at: str  # ISO 8601 UTC
    official_status: str  # e.g. "official text" | "unofficial translation (LexUz)" | "unofficial compilation (eCFR)"
    notes: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in self.provisions)

    @property
    def sha256(self) -> str:
        return sha256_text(self.text)

    def later_revisions(self) -> list[Revision]:
        return [r for r in self.revisions if r.date > self.revision_date]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["revision_date"] = self.revision_date.isoformat()
        d["requested_date"] = self.requested_date.isoformat() if self.requested_date else None
        d["revisions"] = [{"date": r.date.isoformat(), "label": r.label} for r in self.revisions]
        d["sha256"] = self.sha256
        return d
