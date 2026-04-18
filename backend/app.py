"""
LinkScout API — FastAPI server for the backlink research agent.

Run: uvicorn app:app --reload --port 8000
"""

import json
import os
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent import chat
from engine import list_crawls, get_stored, DB_PATH

# ── In-memory session store (swap for Redis/DB in production) ───────

sessions: dict[str, list[dict]] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    yield
    sessions.clear()


app = FastAPI(
    title="LinkScout API",
    description="AI-powered backlink research",
    version="0.1.0",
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

class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


class ChatResponse(BaseModel):
    session_id: str


# ── Routes ──────────────────────────────────────────────────────────

@app.get("/api/health")
async def health():
    crawls = list_crawls()
    return {"status": "ok", "crawls_stored": len(crawls)}


@app.get("/api/crawls")
async def get_crawls():
    return {"crawls": list_crawls()}


@app.get("/api/backlinks/{domain}")
async def get_domain_backlinks(domain: str, limit: int = 100):
    results = get_stored(domain)
    if results is None:
        raise HTTPException(404, f"No stored data for {domain}")
    return {
        "domain": domain,
        "total": len(results),
        "results": results[:limit],
    }


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest):
    """Chat with the LinkScout agent. Returns SSE stream."""
    session_id = req.session_id or str(uuid.uuid4())

    if session_id not in sessions:
        sessions[session_id] = []

    sessions[session_id].append({"role": "user", "content": req.message})

    async def event_stream():
        full_text = ""
        async for event in chat(sessions[session_id]):
            if event["type"] == "text":
                full_text += event["content"]
            yield f"data: {json.dumps(event)}\n\n"

        # Store assistant response in session
        if full_text:
            sessions[session_id].append({"role": "assistant", "content": full_text})

        yield f"data: {json.dumps({'type': 'session', 'session_id': session_id})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Session-Id": session_id,
        },
    )


@app.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str):
    if session_id in sessions:
        del sessions[session_id]
    return {"status": "ok"}
