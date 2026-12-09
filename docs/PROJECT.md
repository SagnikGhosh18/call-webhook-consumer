# Bolna Call Status Webhook Consumer

## Brief

Telephony providers send call status webhooks. They can arrive **out of order** and **duplicated**.
This service accepts them and returns the correct current state of any call.

- Stack: Python, FastAPI, PostgreSQL (asyncpg, raw SQL, no ORM)
- Time box: ~4h. Anything beyond goes under "Known gaps".
- One command: `docker compose up`

## Event payload

```json
{
  "event_id": "evt_abc123",
  "call_id": "call_xyz",
  "status": "completed",
  "timestamp": "2024-01-15T10:30:00Z",
  "metadata": {}
}
```

Statuses: `initiated` → `ringing` → `in-progress` → `completed` / `failed`

## Design

### Data model: one append-only table

```sql
CREATE TABLE IF NOT EXISTS call_events (
    event_id    text        PRIMARY KEY,
    call_id     text        NOT NULL,
    status      text        NOT NULL CHECK (status IN ('initiated','ringing','in-progress','completed','failed')),
    occurred_at timestamptz NOT NULL,          -- provider timestamp
    metadata    jsonb       NOT NULL DEFAULT '{}',
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS call_events_call_id_idx ON call_events (call_id);
```

The service computes a call's state when it's read and doesn't store it. No shared row is ever updated, so concurrent
writes have nothing to race on.

### Duplicates

```sql
INSERT INTO call_events (...) VALUES (...)
ON CONFLICT (event_id) DO NOTHING
RETURNING event_id;
```

- No row returned → duplicate → respond **200** `{"duplicate": true}`.
- Never 409/5xx on duplicates: providers retry non-2xx and that causes a retry storm.
- No "SELECT then INSERT": that races under concurrent delivery. The PK is the arbiter.

### Ordering

Current state = the max event under a total order:

1. **status rank**: `initiated=0, ringing=1, in-progress=2, completed=3, failed=3`
2. then `occurred_at` (tie-break between the two terminal states)
3. then `event_id` (final deterministic tie-break)

Computed in the API from the call's events (one indexed query). Python compares `event_id` by code point, so the result
doesn't depend on the database collation:

```python
current = max(rows, key=lambda r: (RANK[r["status"]], r["occurred_at"], r["event_id"]))
```

Why this is correct: max over a total order is commutative and idempotent. Any arrival order, with any number of
duplicates, gives the same result.

Why not sort by timestamp alone: provider clocks skew, and second-granularity ties are common. The timestamp is only
a tie-breaker. The call lifecycle decides.

Edge cases:
- `completed` before `in-progress` → state is `completed`.
- Late `ringing` after `completed` → logged, state unchanged.
- `failed` from any state (e.g. ringing → failed) → valid, rank 3.
- Both `completed` and `failed` → later `occurred_at` wins, then `event_id`. Deterministic regardless of arrival.
- First event seen is terminal → fine, there's no requirement to see earlier states.

## API

| Method | Path | Response |
|---|---|---|
| POST | `/webhooks/call-status` | 200 `{"duplicate": false}` or `{"duplicate": true}`; 422 on invalid payload |
| GET | `/calls/{call_id}` | 200 `{call_id, status, status_at, status_history: {status: first_seen_at}}`; 404 if unknown |
| GET | `/calls/{call_id}/events` | 200 list of raw events, by `occurred_at` |
| GET | `/health` | 200 `{"ok": true}` (checks DB with `SELECT 1`) |

Validation (Pydantic): `status` is a `Literal` of the five statuses, `timestamp` is `AwareDatetime` (timezone required).

## Layout

```
schema.sql             # baked into the Postgres image, run by its init step (no migration tooling)
app/main.py            # FastAPI app, asyncpg pool, inline SQL
tests/test_events.py   # pytest against real Postgres
Dockerfile
docker-compose.yml     # postgres (tmpfs, healthcheck) + api (depends_on: service_healthy); no volumes
requirements.txt
README.md
```

## Tests (real Postgres, not SQLite: we're testing DB semantics)

1. Same event POSTed twice → 1 row, second response `duplicate: true`, state unchanged.
2. All 24 permutations of `initiated, ringing, in-progress, completed` → state `completed`.
3. `completed` before `in-progress` → `completed`.
4. Late `ringing` after `completed` → still `completed`.
5. `completed` + `failed` for one call, both orders → same final state.
6. 20 concurrent identical POSTs (`asyncio.gather`) → exactly 1 row, exactly 1 `duplicate: false`.

## Commit plan

1. `schema.sql`
2. Ingest endpoint
3. Query endpoints
4. Tests
5. Compose, Dockerfile, README

## Time box

| Phase | Time |
|---|---|
| Design + schema | 30m |
| Service | 1.5h |
| Tests incl. concurrency | 1.5h |
| README | 30m |

## README must answer

- **Duplicates:** `event_id` PK + `ON CONFLICT DO NOTHING`. Race-safe, 200 on repeat.
- **Ordering:** the state is the max over (rank, timestamp, event_id), computed when it's read. Converges regardless of arrival order.
- **With more time:** webhook signature verification (HMAC). Today anyone who can reach the endpoint can mark any call
  `completed`. That's a correctness hole, not only a security one.

## Known gaps

- No auth or signature verification on the webhook.
- Unknown statuses (`busy`, `no-answer`, `canceled`) get a 422 → providers retry them forever. Better: store them and leave the state unchanged.
- A repeated `event_id` with a different payload is treated as a duplicate and isn't flagged.
- No retention policy for the event log.
- No metrics or observability. Also no flag for calls that reached a terminal state without the earlier states.
- State is computed on read. Listing or filtering calls by status at scale would need a materialized `calls` table,
  updated with an atomic upsert that compares the full ordering tuple.
- No queue: ingest is synchronous. Ack-fast + a queue partitioned by `call_id` if ingest latency matters.
