# LinkScout — Architecture

Agentic backlink research SaaS built on open data.

## High-level

```
┌─────────────────────────────────────────────────────┐
│  User (browser)                                     │
│  ┌───────────────────────────────────────────────┐  │
│  │  Chat interface          Results panel        │  │
│  │  "Find backlink gaps     ┌──────────────────┐ │  │
│  │   for mysite.com vs      │ domain  PR  rank │ │  │
│  │   competitor.com"        │ ...     4.2  340 │ │  │
│  │                          └──────────────────┘ │  │
│  └───────────────────────────────────────────────┘  │
└──────────────────────┬──────────────────────────────┘
                       │ WebSocket / REST
                       ▼
┌─────────────────────────────────────────────────────┐
│  API Server (FastAPI)                               │
│  ├── /chat     — agent conversation endpoint        │
│  ├── /crawl    — trigger backlink crawl             │
│  ├── /enrich   — trigger enrichment                 │
│  ├── /results  — query stored results               │
│  └── /auth     — login / signup / billing           │
└──────────────────────┬──────────────────────────────┘
                       │
          ┌────────────┼────────────────┐
          ▼            ▼                ▼
┌──────────────┐ ┌───────────┐ ┌──────────────────┐
│ Agent (LLM)  │ │ CC Engine │ │ Enrichment APIs  │
│ Claude API   │ │ DuckDB    │ │ PageRank (API)   │
│ Tool-calling │ │ queries   │ │ Majestic (CSV)   │
│              │ │ pre-built │ │ Tranco (CSV)     │
└──────────────┘ │ indexes   │ └──────────────────┘
                 └─────┬─────┘
                       ▼
              ┌─────────────────┐
              │  PostgreSQL     │
              │  ├── users      │
              │  ├── crawls     │
              │  ├── backlinks  │
              │  ├── caches     │
              │  └── usage      │
              └─────────────────┘
              ┌─────────────────┐
              │  Object Storage │
              │  (R2 / S3)      │
              │  CC graph files │
              │  pre-indexed    │
              └─────────────────┘
```

## Stack decisions

| Layer | Choice | Why |
|-------|--------|-----|
| Frontend | Next.js (App Router) | SSR, fast, Vercel-native |
| API | FastAPI (Python) | Already have Python engine, async, fast |
| Agent | Claude API (tool-use) | Best tool-calling, our existing relationship |
| Database | PostgreSQL (Supabase) | Multi-tenant, managed, auth built-in |
| CC Data | Cloudflare R2 | S3-compatible, free egress, cheap storage |
| Hosting (API) | Railway or Fly.io | Easy Python deploys, autoscale |
| Hosting (Frontend) | Vercel | Free tier, edge CDN |
| Payments | Stripe | Standard, Checkout + Customer Portal |
| Auth | Supabase Auth | Comes with DB, social login |

## CC Data strategy

**Problem:** Each CC release is ~18 GB. Users can't download this.

**Solution:** Pre-process CC graph into a query-optimized format on the server.

```
Option A: Pre-built DuckDB file on R2
  - Convert CC TSV → DuckDB persistent DB
  - ~5 GB compressed, query in <10s
  - One file per release, shared across all users

Option B: Pre-built Parquet partitions
  - Partition edges by target domain hash (256 buckets)
  - Query only the relevant partition (~70 MB per query)
  - Fastest per-query, more engineering

Option C: PostgreSQL materialized
  - Import vertices + edges into PostgreSQL
  - ~100M rows for edges, needs beefy instance
  - Most flexible but most expensive
```

**Recommendation:** Start with Option A (DuckDB on R2). Simplest, works now.
Each query: download DuckDB file once to server cache → query → return results.

## Agent design

The LLM agent has these tools:

```python
tools = [
    crawl_backlinks(domain),        # Find who links to a domain
    get_stored(domain),             # Retrieve cached results
    gap_analysis(yours, competitor), # Find backlink gaps
    enrich_pagerank(domains),       # Get PageRank scores
    enrich_majestic(domains),       # Get Majestic data
    enrich_tranco(domains),         # Get Tranco ranking
    filter_results(criteria),       # Filter by industry/metrics
    export_csv(results),            # Export for download
]
```

Example conversation:
```
User: "I run a B2B SaaS for fleet management. Find backlink opportunities."
Agent: → crawl_backlinks("user-domain.com")
       → asks for 2-3 competitors
User: "samsara.com and motive.com"
Agent: → crawl_backlinks("samsara.com")
       → crawl_backlinks("motive.com")
       → gap_analysis("user-domain.com", "samsara.com")
       → gap_analysis("user-domain.com", "motive.com")
       → enrich_majestic() + enrich_tranco()
       → filter for fleet/logistics/transport domains
       → "Here are 47 high-authority domains linking to your
          competitors but not you. Top opportunities: ..."
```

## Pricing tiers

| Plan | Price | Limits |
|------|-------|--------|
| Free | $0 | 3 crawls/mo, 1 gap analysis, no enrichment |
| Pro | $29/mo | 50 crawls/mo, unlimited gaps, all enrichment, CSV export |
| Agency | $79/mo | 200 crawls/mo, multiple projects, API access, white-label reports |

Usage-based costs per crawl: ~$0.02 compute + ~$0.01 LLM = ~$0.03/query.
At $29/mo with 50 crawls: $1.50 COGS → 95% margin.

## Data freshness

- CC Hyperlink Graph: quarterly updates → auto-ingest new releases
- Majestic Million: daily updates → refresh cache weekly
- Tranco: daily updates → refresh cache weekly  
- PageRank: cached per domain, refresh monthly

## Security

- All user data isolated by user_id (RLS in Supabase)
- No raw CC data exposed to users
- API rate limiting per tier
- Agent sandboxed — can only call defined tools
- No shell access, no arbitrary queries

## MVP scope (Phase 1)

1. Landing page with waitlist → **build now**
2. Chat interface + agent with 3 tools (crawl, gap, enrich)
3. Auth (email + Google)
4. Stripe billing (free + Pro)
5. Pre-processed CC data on R2

## Phase 2

- Historical tracking ("alert me when I gain/lose backlinks")
- Outreach email templates
- Agency features (multiple projects, team)
- API access
- CC page-level data (anchor text, URL-level backlinks)
