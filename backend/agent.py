"""
LinkScout Agent — Claude-powered backlink research assistant.
Uses tool-calling to interact with the backlink engine.
"""

import json
import os
from typing import AsyncGenerator

import anthropic

from engine import (
    crawl_and_store, get_stored, gap_analysis, list_crawls,
    enrich_majestic, enrich_tranco, validate_domain, DB_PATH,
)

TOOLS = [
    {
        "name": "crawl_backlinks",
        "description": "Crawl the Common Crawl hyperlink graph to find all domains linking to a target domain. Downloads ~18 GB on first run (cached). Takes several minutes per domain.",
        "input_schema": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "description": "Target domain to find backlinks for (e.g. 'example.com')"
                }
            },
            "required": ["domain"]
        }
    },
    {
        "name": "get_backlinks",
        "description": "Retrieve previously crawled backlinks for a domain from the local database. Fast — no network needed. Returns null if domain hasn't been crawled yet.",
        "input_schema": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "description": "Domain to look up stored backlinks for"
                }
            },
            "required": ["domain"]
        }
    },
    {
        "name": "find_backlink_gaps",
        "description": "Find domains linking to a competitor but NOT to the user's domain. Both domains must have been crawled first. Returns gaps sorted by authority.",
        "input_schema": {
            "type": "object",
            "properties": {
                "your_domain": {
                    "type": "string",
                    "description": "The user's domain"
                },
                "competitor_domain": {
                    "type": "string",
                    "description": "Competitor domain to compare against"
                }
            },
            "required": ["your_domain", "competitor_domain"]
        }
    },
    {
        "name": "list_stored_crawls",
        "description": "List all domains that have been crawled and stored in the database, with crawl dates and backlink counts.",
        "input_schema": {
            "type": "object",
            "properties": {},
        }
    },
    {
        "name": "enrich_with_majestic",
        "description": "Enrich all stored backlink domains with Majestic Million data (global rank, referring subnets, referring IPs). Downloads ~80 MB. Free, no API key needed.",
        "input_schema": {
            "type": "object",
            "properties": {},
        }
    },
    {
        "name": "enrich_with_tranco",
        "description": "Enrich all stored backlink domains with Tranco top-1M ranking. Downloads ~7 MB. Free, no API key needed.",
        "input_schema": {
            "type": "object",
            "properties": {},
        }
    },
    {
        "name": "filter_results",
        "description": "Filter a list of backlink results by minimum authority score, maximum rank, or keyword in domain name.",
        "input_schema": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "description": "Domain whose backlinks to filter"
                },
                "min_page_rank": {
                    "type": "number",
                    "description": "Minimum PageRank score (0-10)"
                },
                "max_majestic_rank": {
                    "type": "integer",
                    "description": "Maximum Majestic global rank (lower = better)"
                },
                "keyword": {
                    "type": "string",
                    "description": "Only include domains containing this keyword"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results to return (default 50)"
                }
            },
            "required": ["domain"]
        }
    },
]

SYSTEM_PROMPT = """You are LinkScout, an AI backlink research assistant. You help users find backlink opportunities by analyzing the Common Crawl hyperlink graph.

Your capabilities:
- Crawl backlinks for any domain (takes a few minutes per domain)
- Retrieve stored backlink data instantly
- Run gap analysis to find domains linking to competitors but not to the user
- Enrich domains with authority scores from Majestic Million and Tranco
- Filter and sort results by authority metrics

Guidelines:
- Always check stored data first before running a new crawl
- When doing gap analysis, make sure both domains have been crawled
- Proactively suggest enrichment after crawling
- Present results in clear, concise tables
- Focus on actionable insights — which domains to target for outreach
- Keep responses concise and professional
- When showing results, highlight the top opportunities and explain why they matter
- If a crawl hasn't been done yet, let the user know it will take several minutes"""


def _execute_tool(name: str, input_data: dict, db_path: str = DB_PATH) -> str:
    """Execute a tool and return the result as a JSON string."""
    try:
        if name == "crawl_backlinks":
            domain = validate_domain(input_data["domain"])
            results, crawl_id = crawl_and_store(domain, db_path=db_path)
            return json.dumps({
                "status": "success",
                "domain": domain,
                "crawl_id": crawl_id,
                "backlink_count": len(results),
                "top_10": results[:10],
            })

        elif name == "get_backlinks":
            domain = validate_domain(input_data["domain"])
            results = get_stored(domain, db_path=db_path)
            if results is None:
                return json.dumps({"status": "not_found", "domain": domain,
                                   "message": f"No stored data for {domain}. Run crawl_backlinks first."})
            return json.dumps({
                "status": "success",
                "domain": domain,
                "total": len(results),
                "top_20": results[:20],
            })

        elif name == "find_backlink_gaps":
            yours = validate_domain(input_data["your_domain"])
            competitor = validate_domain(input_data["competitor_domain"])
            gaps = gap_analysis(yours, competitor, db_path=db_path)
            return json.dumps({
                "status": "success",
                "your_domain": yours,
                "competitor": competitor,
                "gap_count": len(gaps),
                "top_20": gaps[:20],
            })

        elif name == "list_stored_crawls":
            crawls = list_crawls(db_path)
            return json.dumps({"status": "success", "crawls": crawls})

        elif name == "enrich_with_majestic":
            count = enrich_majestic(db_path)
            return json.dumps({"status": "success", "matched": count,
                               "source": "Majestic Million"})

        elif name == "enrich_with_tranco":
            count = enrich_tranco(db_path)
            return json.dumps({"status": "success", "matched": count,
                               "source": "Tranco top-1M"})

        elif name == "filter_results":
            domain = validate_domain(input_data["domain"])
            results = get_stored(domain, db_path=db_path)
            if results is None:
                return json.dumps({"status": "not_found", "domain": domain})

            min_pr = input_data.get("min_page_rank")
            max_maj = input_data.get("max_majestic_rank")
            keyword = input_data.get("keyword", "").lower()
            limit = input_data.get("limit", 50)

            filtered = results
            if min_pr is not None:
                filtered = [r for r in filtered if r.get("page_rank") and r["page_rank"] >= min_pr]
            if max_maj is not None:
                filtered = [r for r in filtered if r.get("majestic_rank") and r["majestic_rank"] <= max_maj]
            if keyword:
                filtered = [r for r in filtered if keyword in r["domain"]]

            return json.dumps({
                "status": "success",
                "domain": domain,
                "total_before_filter": len(results),
                "total_after_filter": len(filtered),
                "results": filtered[:limit],
            })

        else:
            return json.dumps({"status": "error", "message": f"Unknown tool: {name}"})

    except Exception as e:
        return json.dumps({"status": "error", "message": str(e)})


async def chat(messages: list[dict], db_path: str = DB_PATH) -> AsyncGenerator[dict, None]:
    """Run the agent loop. Yields events:
    - {"type": "text", "content": "..."} — streamed text chunks
    - {"type": "tool_use", "name": "...", "input": {...}} — tool being called
    - {"type": "tool_result", "name": "...", "summary": "..."} — tool completed
    - {"type": "done"} — conversation turn complete
    """
    client = anthropic.Anthropic()
    api_messages = [{"role": m["role"], "content": m["content"]} for m in messages]

    while True:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=api_messages,
        )

        # Process response content blocks
        assistant_content = []
        has_tool_use = False

        for block in response.content:
            if block.type == "text":
                yield {"type": "text", "content": block.text}
                assistant_content.append({"type": "text", "text": block.text})
            elif block.type == "tool_use":
                has_tool_use = True
                yield {"type": "tool_use", "name": block.name, "input": block.input}
                assistant_content.append({
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": block.input,
                })

                # Execute tool
                result = _execute_tool(block.name, block.input, db_path)
                result_data = json.loads(result)
                summary = result_data.get("message", f"{block.name}: {result_data.get('status', 'done')}")
                yield {"type": "tool_result", "name": block.name, "summary": summary}

                # Add assistant message + tool result to conversation
                api_messages.append({"role": "assistant", "content": assistant_content})
                api_messages.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    }],
                })
                assistant_content = []
                break  # Re-enter loop to get next response

        if not has_tool_use:
            # No more tool calls — done
            yield {"type": "done"}
            break
