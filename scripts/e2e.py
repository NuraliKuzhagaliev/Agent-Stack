"""End-to-end check through a real MCP client over Streamable HTTP: every tool, the resources and the prompt.

Usage: python scripts/e2e.py [url]   (default http://127.0.0.1:8000/mcp; exit code 1 when any check fails)
Uses live sources (lex.uz, eCFR) through the server; the server should serve at least the curated catalog.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from typing import Any

from mcp import Client

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp"
LEXUZ = {"source": "lexuz", "act_id": "4396428"}
ECFR = {"source": "ecfr", "act_id": "12:1026.52"}
STALE_QUOTE = (
    "обработке персональных данных физическим лицом в личных, бытовых целях и не связанной с его профессиональной "
    "или коммерческой деятельностью"
)
ANSWER = f"Согласно ст. 27¹ Закона оператор обязан хранить данные в Узбекистане. Статья 3 исключает «{STALE_QUOTE}»."
TOOLS = {
    "search_acts",
    "law_as_of",
    "law_diff",
    "changes_since",
    "cite",
    "verify_citation",
    "audit_answer",
    "verify_receipt",
}

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}{f' - {detail}' if detail else ''}")
    if not ok:
        failures.append(name)


async def call(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    if result.is_error:
        text = result.content[0].text if result.content else ""
        check(f"{tool} returns a result", False, text[:200])
        return {}
    return result.structured_content or {}


async def main() -> int:
    async with Client(URL) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        check("tools/list has all 8 tools", names >= TOOLS, ", ".join(sorted(TOOLS - names)))

        acts = await call(client, "search_acts", {"query": ""})
        check("search_acts lists the catalog", len(acts.get("acts", [])) >= 2)

        before = await call(client, "law_as_of", {**LEXUZ, "date": "2020-01-01", "article": "27-1"})
        check("law_as_of: art. 27-1 absent in 2020", before.get("article_status") == "not_yet_in_act")
        after = await call(client, "law_as_of", {**LEXUZ, "date": "2026-12-01", "article": "27-1"})
        check("law_as_of: art. 27-1 present in 2026", after.get("article_status") == "found")

        diff = await call(client, "law_diff", {**ECFR, "date_from": "2021-06-01", "date_to": "2024-06-01"})
        check("law_diff finds changed articles", bool(diff.get("changed") or diff.get("articles")))

        since = await call(client, "changes_since", {**LEXUZ, "date": "2020-01-01"})
        check("changes_since lists later revisions", len(since.get("changes", [])) >= 1)

        cited = await call(client, "cite", {**LEXUZ, "article": "3", "date": "2020-01-01"})
        receipt = cited.get("receipt")
        check("cite returns a signed receipt", isinstance(receipt, dict) and bool(receipt.get("signature")))

        verdict = await call(client, "verify_citation", {**LEXUZ, "quote": STALE_QUOTE, "claimed_date": "2020-01-01"})
        check("verify_citation flags the stale quote", verdict.get("status") == "accurate_then_amended")

        audit = await call(client, "audit_answer", {**LEXUZ, "answer": ANSWER, "as_of": "2020-01-01"})
        statuses = [f.get("status") for f in audit.get("findings", [])]
        check("audit_answer finds the issues", audit.get("verdict") == "issues_found", json.dumps(statuses))

        if receipt:
            valid = await call(client, "verify_receipt", {"receipt": receipt})
            check("verify_receipt accepts a genuine receipt", valid.get("valid") is True)
            forged = copy.deepcopy(receipt)
            forged["payload"]["status"] = "forged"
            invalid = await call(client, "verify_receipt", {"receipt": forged})
            check("verify_receipt rejects a tampered one", invalid.get("reason") == "bad_signature")

        templates = {t.uri_template for t in (await client.list_resource_templates()).resource_templates}
        check("resource templates listed", "tahrir://{source}/{act_id}@{date}" in templates)
        text = (await client.read_resource("tahrir://lexuz/4396428@2020-01-01")).contents[0]
        check("resource: act as of a date", "Snapshot sha256" in getattr(text, "text", ""))
        catalog = json.loads(getattr((await client.read_resource("tahrir://catalog")).contents[0], "text", "{}"))
        check("resource: catalog", len(catalog.get("acts", [])) >= 2)
        prompt = await client.get_prompt("verify-legal-answer", {"answer": ANSWER, **LEXUZ})
        check("prompt verify-legal-answer", len(prompt.messages) == 1)

    print(f"\n{len(failures)} failed" if failures else "\nall checks passed")
    return 1 if failures else 0


sys.exit(asyncio.run(main()))
