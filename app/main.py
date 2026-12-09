import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import asyncpg
from fastapi import FastAPI, HTTPException
from pydantic import AwareDatetime, BaseModel, Field

SCHEMA = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()

Status = Literal["initiated", "ringing", "in-progress", "completed", "failed"]

# Lifecycle position. completed/failed are both terminal, so they share the top rank.
RANK = {"initiated": 0, "ringing": 1, "in-progress": 2, "completed": 3, "failed": 3}


class CallEvent(BaseModel):
    event_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)
    status: Status  # unknown status -> 422
    timestamp: AwareDatetime  # naive timestamps are ambiguous -> 422
    metadata: dict = Field(default_factory=dict)


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], init=_init_conn)
    # ponytail: schema applied at startup, idempotent via IF NOT EXISTS. Single API process only;
    # move to a migration step if running several replicas.
    await app.state.pool.execute(SCHEMA)
    yield
    await app.state.pool.close()


app = FastAPI(title="Call status webhook consumer", lifespan=lifespan)


@app.post("/webhooks/call-status")
async def ingest(event: CallEvent) -> dict:
    # Postgres decides what a duplicate is: a single atomic statement, no check-then-insert race.
    # RETURNING yields a row only when this request actually inserted it.
    inserted = await app.state.pool.fetchval(
        """
        INSERT INTO call_events (event_id, call_id, status, occurred_at, metadata)
        VALUES ($1, $2, $3, $4, $5)
        ON CONFLICT (event_id) DO NOTHING
        RETURNING event_id
        """,
        event.event_id, event.call_id, event.status, event.timestamp, event.metadata,
    )
    # Duplicates are 200, not 409: providers retry non-2xx responses.
    return {"duplicate": inserted is None}


async def _events(call_id: str) -> list[asyncpg.Record]:
    rows = await app.state.pool.fetch(
        """
        SELECT event_id, status, occurred_at, received_at, metadata
        FROM call_events WHERE call_id = $1
        ORDER BY occurred_at, event_id
        """,
        call_id,
    )
    if not rows:
        raise HTTPException(404, f"unknown call_id {call_id!r}")
    return rows


@app.get("/calls/{call_id}")
async def get_call(call_id: str) -> dict:
    rows = await _events(call_id)
    # Current state = max over a total order: lifecycle rank, then provider timestamp,
    # then event_id. max() is order-independent and ignores duplicates, so any arrival
    # order converges. Timestamps alone are not trusted (clock skew, second-level ties);
    # they only break the completed-vs-failed tie.
    current = max(rows, key=lambda r: (RANK[r["status"]], r["occurred_at"], r["event_id"]))
    history: dict = {}
    for r in rows:  # rows are in occurred_at order, so the first one per status wins
        history.setdefault(r["status"], r["occurred_at"])
    return {
        "call_id": call_id,
        "status": current["status"],
        "status_at": current["occurred_at"],
        "status_history": history,
    }


@app.get("/calls/{call_id}/events")
async def get_call_events(call_id: str) -> list[dict]:
    return [dict(r) for r in await _events(call_id)]


@app.get("/health")
async def health() -> dict:
    await app.state.pool.fetchval("SELECT 1")
    return {"ok": True}
