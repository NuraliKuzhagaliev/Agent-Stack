"""SQLite snapshot cache.

Past revisions of an act are immutable, so snapshots are cached forever by (source, act_id, revision_date).
The revision list of an act can grow, so it is cached with a TTL (6 hours by default).
All sqlite3 work runs in a worker thread (asyncio.to_thread) with a short-lived connection per call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from tahrir.models import ActRef, Provision, Revision, Snapshot

log = logging.getLogger(__name__)

DEFAULT_DB_PATH = "data/tahrir.sqlite"
REVISIONS_TTL_SECONDS = 6 * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    source TEXT NOT NULL,
    act_id TEXT NOT NULL,
    revision_date TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    json TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    PRIMARY KEY (source, act_id, revision_date)
);
CREATE TABLE IF NOT EXISTS revisions (
    source TEXT NOT NULL,
    act_id TEXT NOT NULL,
    json TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (source, act_id)
);
"""


# ---------------------------------------------------------------- (de)serialisation


def snapshot_to_json(snapshot: Snapshot) -> str:
    data: dict[str, Any] = {
        "act": {
            "source": snapshot.act.source,
            "act_id": snapshot.act.act_id,
            "title": snapshot.act.title,
            "lang": snapshot.act.lang,
            "url": snapshot.act.url,
        },
        "revision_date": snapshot.revision_date.isoformat(),
        "requested_date": snapshot.requested_date.isoformat() if snapshot.requested_date else None,
        "provisions": [
            {"anchor": p.anchor, "kind": p.kind, "text": p.text, "article": p.article} for p in snapshot.provisions
        ],
        "revisions": revisions_to_list(snapshot.revisions),
        "source_url": snapshot.source_url,
        "retrieved_at": snapshot.retrieved_at,
        "official_status": snapshot.official_status,
        "notes": list(snapshot.notes),
    }
    return json.dumps(data, ensure_ascii=False)


def snapshot_from_json(raw: str) -> Snapshot:
    data = json.loads(raw)
    requested = data.get("requested_date")
    return Snapshot(
        act=ActRef(**data["act"]),
        revision_date=date.fromisoformat(data["revision_date"]),
        requested_date=date.fromisoformat(requested) if requested else None,
        provisions=[Provision(**p) for p in data["provisions"]],
        revisions=revisions_from_list(data["revisions"]),
        source_url=data["source_url"],
        retrieved_at=data["retrieved_at"],
        official_status=data["official_status"],
        notes=list(data.get("notes", [])),
    )


def revisions_to_list(revisions: list[Revision]) -> list[dict[str, str]]:
    return [{"date": r.date.isoformat(), "label": r.label} for r in revisions]


def revisions_from_list(items: list[dict[str, str]]) -> list[Revision]:
    return [Revision(date=date.fromisoformat(r["date"]), label=r.get("label", "")) for r in items]


# ---------------------------------------------------------------- store


class SnapshotStore:
    """Async facade over a small SQLite database."""

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        revisions_ttl: float = REVISIONS_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path if path is not None else os.environ.get("TAHRIR_DB") or DEFAULT_DB_PATH)
        self.revisions_ttl = revisions_ttl
        self._clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Short-lived connection: commits on success, rolls back on error, always closes."""
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # snapshots ---------------------------------------------------------

    async def get_snapshot(self, source: str, act_id: str, revision_date: date) -> Snapshot | None:
        return await asyncio.to_thread(self._get_snapshot, source, act_id, revision_date)

    def _get_snapshot(self, source: str, act_id: str, revision_date: date) -> Snapshot | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT json FROM snapshots WHERE source = ? AND act_id = ? AND revision_date = ?",
                (source, act_id, revision_date.isoformat()),
            ).fetchone()
        if row is None:
            return None
        try:
            return snapshot_from_json(row[0])
        except (ValueError, KeyError, TypeError):
            log.warning("corrupt snapshot cache row for %s/%s@%s; ignoring", source, act_id, revision_date)
            return None

    async def put_snapshot(self, snapshot: Snapshot) -> None:
        await asyncio.to_thread(self._put_snapshot, snapshot)

    def _put_snapshot(self, snapshot: Snapshot) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO snapshots (source, act_id, revision_date, sha256, json, retrieved_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    snapshot.act.source,
                    snapshot.act.act_id,
                    snapshot.revision_date.isoformat(),
                    snapshot.sha256,
                    snapshot_to_json(snapshot),
                    snapshot.retrieved_at,
                ),
            )

    # revisions ---------------------------------------------------------

    async def get_revisions(self, source: str, act_id: str) -> list[Revision] | None:
        """Cached revision list, or None when missing or older than the TTL."""
        return await asyncio.to_thread(self._get_revisions, source, act_id)

    def _get_revisions(self, source: str, act_id: str) -> list[Revision] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT json, fetched_at FROM revisions WHERE source = ? AND act_id = ?", (source, act_id)
            ).fetchone()
        if row is None or self._clock() - float(row[1]) > self.revisions_ttl:
            return None
        try:
            return revisions_from_list(json.loads(row[0]))
        except (ValueError, KeyError, TypeError):
            log.warning("corrupt revisions cache row for %s/%s; ignoring", source, act_id)
            return None

    async def put_revisions(self, source: str, act_id: str, revisions: list[Revision]) -> None:
        await asyncio.to_thread(self._put_revisions, source, act_id, revisions)

    def _put_revisions(self, source: str, act_id: str, revisions: list[Revision]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO revisions (source, act_id, json, fetched_at) VALUES (?, ?, ?, ?)",
                (source, act_id, json.dumps(revisions_to_list(revisions), ensure_ascii=False), self._clock()),
            )
