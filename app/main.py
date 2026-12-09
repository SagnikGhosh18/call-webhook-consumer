import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import asyncpg
from fastapi import FastAPI
from pydantic import AwareDatetime, BaseModel, Field

SCHEMA = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()

Status = Literal["initiated", "ringing", "in-progress", "completed", "failed"]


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


@app.get("/health")
async def health() -> dict:
    await app.state.pool.fetchval("SELECT 1")
    return {"ok": True}
