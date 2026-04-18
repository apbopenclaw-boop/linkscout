"""
LinkScout API — backlink research, no LLM needed.

Run: uvicorn app:app --reload --port 8000
"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from engine import (
    list_crawls, get_stored, gap_analysis, validate_domain,
    crawl_and_store, enrich_pagerank, enrich_majestic, enrich_tranco,
    DB_PATH,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    yield


app = FastAPI(
    title="LinkScout API",
    description="Backlink research built on open data",
    version="0.2.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Lock down in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Models ──────────────────────────────────────────────────────────

class CrawlRequest(BaseModel):
    domain: str

class GapRequest(BaseModel):
    your_domain: str
    competitor_domain: str


# ── Routes ──────────────────────────────────────────────────────────

@app.get("/api/health")
async def health():
    crawls = list_crawls()
    return {"status": "ok", "crawls_stored": len(crawls)}


@app.get("/api/crawls")
async def get_crawls():
    return {"crawls": list_crawls()}


@app.get("/api/backlinks/{domain}")
async def get_backlinks(domain: str, limit: int = Query(default=200, le=1000)):
    domain = validate_domain(domain)
    results = get_stored(domain)
    if results is None:
        raise HTTPException(404, f"No stored data for {domain}. Run a crawl first.")
    return {
        "domain": domain,
        "total": len(results),
        "results": results[:limit],
    }


@app.post("/api/crawl")
async def crawl(req: CrawlRequest):
    """Crawl CC hyperlink graph for a domain. Slow (~minutes)."""
    domain = validate_domain(req.domain)
    results, crawl_id = crawl_and_store(domain)
    return {
        "domain": domain,
        "crawl_id": crawl_id,
        "backlink_count": len(results),
        "top_20": results[:20],
    }


@app.post("/api/gap")
async def gap(req: GapRequest):
    """Find domains linking to competitor but not you."""
    yours = validate_domain(req.your_domain)
    competitor = validate_domain(req.competitor_domain)
    gaps = gap_analysis(yours, competitor)
    return {
        "your_domain": yours,
        "competitor": competitor,
        "gap_count": len(gaps),
        "results": gaps[:200],
    }


@app.post("/api/enrich/pagerank")
async def enrich_pr(api_key: str = Query(..., alias="key")):
    """Enrich all stored backlink domains with PageRank scores."""
    count = enrich_pagerank(api_key)
    return {"matched": count, "source": "Open PageRank"}


@app.post("/api/enrich/majestic")
async def enrich_maj():
    """Enrich with Majestic Million (free, ~80 MB download)."""
    count = enrich_majestic()
    return {"matched": count, "source": "Majestic Million"}


@app.post("/api/enrich/tranco")
async def enrich_tra():
    """Enrich with Tranco top-1M (free, ~7 MB download)."""
    count = enrich_tranco()
    return {"matched": count, "source": "Tranco top-1M"}


# Serve static frontend
static_dir = os.environ.get("STATIC_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static"))
if os.path.isdir(static_dir):
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
