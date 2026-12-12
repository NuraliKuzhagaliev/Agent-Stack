"""Source adapter contract. Every jurisdiction implements this protocol."""

from __future__ import annotations

from datetime import date
from typing import Protocol

from tahrir.models import ActRef, Revision, Snapshot


class SourceError(Exception):
    """Upstream failure or unparseable page. Message is safe to show to an agent."""


class Source(Protocol):
    name: str  # "lexuz" | "ecfr"

    async def search(self, query: str, limit: int = 10) -> list[ActRef]:
        """Find acts by title/keywords. May return [] if the source has no search."""
        ...

    async def revisions(self, act_id: str) -> list[Revision]:
        """All dated revisions known for the act, ascending by date."""
        ...

    async def snapshot(self, act_id: str, on: date | None) -> Snapshot:
        """Text of the act in force on `on` (latest revision with date <= on); current text if on is None.

        Raises SourceError if `on` predates the first known revision or the act is unknown.
        """
        ...
