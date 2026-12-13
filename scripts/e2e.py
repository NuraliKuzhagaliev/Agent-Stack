"""End-to-end smoke test through a real MCP client over Streamable HTTP. Usage: python scripts/e2e.py [url]"""

import asyncio
import json
import sys

from mcp import Client

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp"
STALE_QUOTE = (
    "обработке персональных данных физическим лицом в личных, бытовых целях и не связанной с его профессиональной "
    "или коммерческой деятельностью"
)
BRIEF_KEYS = ("revision_date", "status", "summary", "explanation", "later_revisions")


async def main() -> None:
    async with Client(URL) as client:
        tools = await client.list_tools()
        print("tools:", [t.name for t in tools.tools])
        calls = [
            ("law_as_of", {"source": "lexuz", "act_id": "4396428", "date": "2020-01-01", "article": "27-1"}),
            ("law_as_of", {"source": "lexuz", "act_id": "4396428", "date": "2026-12-01", "article": "27-1"}),
            (
                "law_diff",
                {"source": "ecfr", "act_id": "12:1026.52", "date_from": "2021-06-01", "date_to": "2024-06-01"},
            ),
            (
                "verify_citation",
                {"source": "lexuz", "act_id": "4396428", "claimed_date": "2020-01-01", "quote": STALE_QUOTE},
            ),
        ]
        for name, args in calls:
            r = await client.call_tool(name, args)
            sc = r.structured_content or {}
            brief = {k: sc.get(k) for k in BRIEF_KEYS if k in sc}
            shown = json.dumps(brief, ensure_ascii=False)[:600] if sc else r.content[0].text[:400]
            print(f"\n== {name} isError={r.is_error}\n", shown)


asyncio.run(main())
