"""Tahrir MCP server: point-in-time law tools over MCP (stdio or Streamable HTTP) plus a REST API and demo page."""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from tahrir import __version__
from tahrir.engine import Tahrir, TahrirError
from tahrir.sources.ecfr import ECFRSource
from tahrir.sources.lexuz import LexUzSource
from tahrir.store import SnapshotStore


def _web_dir() -> Path:
    """Demo page location: $TAHRIR_WEB_DIR, ./web (installed package run from the repo), or the source checkout."""
    candidates = [os.environ.get("TAHRIR_WEB_DIR"), Path.cwd() / "web", Path(__file__).resolve().parent.parent / "web"]
    for c in candidates:
        if c and (Path(c) / "index.html").exists():
            return Path(c)
    return Path(__file__).resolve().parent.parent / "web"


WEB_DIR = _web_dir()

INSTRUCTIONS = (
    "Tahrir returns the text of a law as it stood on a given date, with the revision actually served, a content hash "
    "and a source URL. Use it whenever an answer depends on WHEN a rule applied, and before quoting law. "
    "Workflow: search_acts -> law_as_of (date = the date the question is about) -> cite. To check an existing answer, "
    "call verify_citation with the quoted sentence. Sources: lex.uz (Uzbekistan; Russian text is an unofficial "
    "translation) and eCFR (US; unofficial compilation, history from 2017-01-01). Results are not legal advice."
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

_engine: Tahrir | None = None


def engine() -> Tahrir:
    global _engine
    if _engine is None:
        _engine = Tahrir(sources={"lexuz": LexUzSource(), "ecfr": ECFRSource()}, store=SnapshotStore())
    return _engine


def _tool_error(exc: TahrirError) -> ToolError:
    return ToolError(f"{getattr(exc, 'code', 'error')}: {getattr(exc, 'message', str(exc))}")


mcp = MCPServer(
    name="tahrir",
    title="Tahrir - point-in-time law",
    description="Law as it stood on any date: as-of text, revision diffs, hashed citations, stale-quote checks.",
    instructions=INSTRUCTIONS,
    version=__version__,
)


@mcp.tool(annotations=READ_ONLY, structured_output=True)
async def search_acts(query: str = "", source: str | None = None) -> dict[str, Any]:
    """Find legal acts Tahrir can serve. Returns act ids to pass to the other tools.

    query: words from the act title (Russian, Uzbek or English); empty lists the curated catalog.
    source: optional "lexuz" (Uzbekistan) or "ecfr" (US).
    For eCFR an act id is "<title>:<section>", e.g. "17:240.10b-5".
    """
    try:
        return await engine().list_acts(query or None, source)
    except TahrirError as exc:
        raise _tool_error(exc) from exc


@mcp.tool(annotations=READ_ONLY, structured_output=True)
async def law_as_of(source: str, act_id: str, date: str, article: str | None = None) -> dict[str, Any]:
    """Text of an act exactly as it stood on `date` (YYYY-MM-DD), optionally one article (e.g. "Статья 27¹", "27-1").

    Returns the revision actually served, later revisions (the text changed after that date), pending revisions,
    a sha256 of the snapshot, the source URL that reproduces it, and a ready citation string. Use the date the
    question is about, not today, when the question concerns the past.
    """
    try:
        return await engine().as_of(source, act_id, date, article)
    except TahrirError as exc:
        raise _tool_error(exc) from exc


@mcp.tool(annotations=READ_ONLY, structured_output=True)
async def law_diff(
    source: str, act_id: str, date_from: str, date_to: str, article: str | None = None
) -> dict[str, Any]:
    """What changed in an act between two dates: articles added, removed or changed, with word-level segments."""
    try:
        return await engine().diff(source, act_id, date_from, date_to, article)
    except TahrirError as exc:
        raise _tool_error(exc) from exc


@mcp.tool(annotations=READ_ONLY, structured_output=True)
async def changes_since(source: str, act_id: str, date: str) -> dict[str, Any]:
    """Revisions of an act published after `date`, each with the list of articles it changed."""
    try:
        return await engine().changes_since(source, act_id, date)
    except TahrirError as exc:
        raise _tool_error(exc) from exc


@mcp.tool(annotations=READ_ONLY, structured_output=True)
async def cite(source: str, act_id: str, article: str, date: str) -> dict[str, Any]:
    """Verbatim quote of one article as of `date`, with citation string, source URL and sha256 hashes."""
    try:
        return await engine().cite(source, act_id, article, date)
    except TahrirError as exc:
        raise _tool_error(exc) from exc


@mcp.tool(annotations=READ_ONLY, structured_output=True)
async def verify_citation(source: str, act_id: str, quote: str, claimed_date: str | None = None) -> dict[str, Any]:
    """Check a legal quote (e.g. from an AI answer) against the act's revisions.

    status: "current" (still in force verbatim), "accurate_then_amended" (correct at claimed_date but changed since),
    "repealed" (its article no longer exists), "never_matched" (not found in any revision checked).
    """
    try:
        return await engine().verify(source, act_id, quote, claimed_date)
    except TahrirError as exc:
        raise _tool_error(exc) from exc


# ---------------------------------------------------------------- REST API for the demo page

_STATUS = {"not_found": 404, "bad_request": 400, "before_history": 422, "upstream": 502}


def _err(exc: TahrirError) -> JSONResponse:
    code = getattr(exc, "code", "bad_request")
    return JSONResponse(
        {"error": {"code": code, "message": getattr(exc, "message", str(exc))}}, status_code=_STATUS.get(code, 400)
    )


def _q(request: Request, key: str, required: bool = True) -> str | None:
    value = request.query_params.get(key)
    if required and not value:
        raise TahrirError("bad_request", f"missing query parameter '{key}'")
    return value


async def _run(coro_factory) -> Response:  # type: ignore[no-untyped-def]
    try:
        return JSONResponse(await coro_factory())
    except TahrirError as exc:
        return _err(exc)


@mcp.custom_route("/api/acts", methods=["GET"])
async def api_acts(request: Request) -> Response:
    return await _run(lambda: engine().list_acts(_q(request, "q", False), _q(request, "source", False)))


@mcp.custom_route("/api/revisions", methods=["GET"])
async def api_revisions(request: Request) -> Response:
    return await _run(lambda: engine().revisions(_q(request, "source"), _q(request, "act")))


@mcp.custom_route("/api/as_of", methods=["GET"])
async def api_as_of(request: Request) -> Response:
    return await _run(
        lambda: engine().as_of(
            _q(request, "source"), _q(request, "act"), _q(request, "date"), _q(request, "article", False)
        )
    )


@mcp.custom_route("/api/diff", methods=["GET"])
async def api_diff(request: Request) -> Response:
    return await _run(
        lambda: engine().diff(
            _q(request, "source"), _q(request, "act"), _q(request, "from"), _q(request, "to"),
            _q(request, "article", False),
        )
    )


@mcp.custom_route("/api/changes_since", methods=["GET"])
async def api_changes_since(request: Request) -> Response:
    return await _run(lambda: engine().changes_since(_q(request, "source"), _q(request, "act"), _q(request, "date")))


@mcp.custom_route("/api/cite", methods=["GET"])
async def api_cite(request: Request) -> Response:
    return await _run(
        lambda: engine().cite(_q(request, "source"), _q(request, "act"), _q(request, "article"), _q(request, "date"))
    )


@mcp.custom_route("/api/verify", methods=["POST"])
async def api_verify(request: Request) -> Response:
    try:
        raw = await request.body()
        if len(raw) > 16_384:
            raise TahrirError("bad_request", "request body too large (max 16 KB)")
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise TahrirError("bad_request", "body must be a JSON object")
    except (ValueError, TahrirError) as exc:
        return _err(exc if isinstance(exc, TahrirError) else TahrirError("bad_request", "invalid JSON body"))
    return await _run(
        lambda: engine().verify(body.get("source"), body.get("act"), body.get("quote"), body.get("date") or None)
    )


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> Response:
    return JSONResponse({"ok": True, "version": __version__})


# ---------------------------------------------------------------- per-IP rate limit (protects upstream sources)


class RateLimit:
    """Sliding-window limit per client IP for /api and /mcp. Public read-only data, so no auth; just fairness."""

    def __init__(self, app: ASGIApp, per_minute: int) -> None:
        self.app, self.per_minute = app, per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] == "http" and (path.startswith("/api") or path.startswith("/mcp")):
            headers = dict(scope.get("headers") or [])
            fwd = headers.get(b"x-forwarded-for", b"").decode().split(",")[0].strip()
            ip = fwd or (scope.get("client") or ("?", 0))[0]
            now, window = time.monotonic(), self.hits[ip]
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) >= self.per_minute:
                resp = JSONResponse(
                    {"error": {"code": "rate_limited", "message": "too many requests; retry in a minute"}},
                    status_code=429,
                )
                await resp(scope, receive, send)
                return
            window.append(now)
        await self.app(scope, receive, send)


def create_app() -> ASGIApp:
    app: Starlette = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    if WEB_DIR.is_dir():
        index = WEB_DIR / "index.html"
        app.router.routes.append(Mount("/", app=StaticFiles(directory=WEB_DIR, html=True), name="web"))
        if index.exists():
            app.add_route("/index.html", lambda request: FileResponse(index))
    return RateLimit(app, per_minute=int(os.environ.get("TAHRIR_RATE_PER_MIN", "60")))


def main() -> None:
    parser = argparse.ArgumentParser(prog="tahrir-mcp", description=__doc__)
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP + demo page instead of stdio")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()
    if args.http:
        import uvicorn

        uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*")
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
