# Call Status Webhook Consumer

Accepts telephony call-status webhooks, which can arrive duplicated and out of order, and returns the correct current
state of any call. Built with FastAPI and PostgreSQL (asyncpg, raw SQL).

## Setup

Requires Docker only. Nothing is installed on the host.

```bash
docker compose up --build          # API on http://localhost:8000, docs at /docs
docker compose run --rm tests      # test suite, run against the real Postgres in the stack
docker compose down                # stop; data lives on tmpfs, so nothing persists
```

## API

| Method | Path | Response |
|---|---|---|
| POST | `/webhooks/call-status` | 200 `{"duplicate": false\|true}`; 422 on invalid payload |
| GET | `/calls/{call_id}` | 200 `{call_id, status, status_at, status_history}`; 404 if unknown |
| GET | `/calls/{call_id}/events` | 200 raw events for the call, by timestamp |
| GET | `/health` | 200 `{"ok": true}` when the DB is reachable |

```bash
curl -XPOST localhost:8000/webhooks/call-status -H 'content-type: application/json' \
  -d '{"event_id":"evt_1","call_id":"call_1","status":"completed","timestamp":"2024-01-15T10:30:00Z","metadata":{}}'
curl localhost:8000/calls/call_1
```

## Key decisions

**Data model: one append-only table, state derived on read.** `call_events` stores every event, with `event_id` as
the primary key. Nothing is lost, and the log can be audited or replayed. There is no materialized `calls` row, so
concurrent writes have no shared mutable state to race on.

### How duplicates are handled

```sql
INSERT INTO call_events (...) VALUES (...) ON CONFLICT (event_id) DO NOTHING RETURNING event_id;
```

The database decides what counts as a duplicate, in one atomic statement. If no row is returned, the event was a
duplicate and the API responds `200 {"duplicate": true}`.
- No "SELECT, then INSERT if missing": two concurrent deliveries could both pass the SELECT.
- No 409 for duplicates: providers retry non-2xx responses, which turns a duplicate into a retry storm.
- Two *different* `event_id`s carrying the same status are both stored. That's harmless, because state is a max (below).

### How ordering is handled

Each status has a lifecycle rank: `initiated=0, ringing=1, in-progress=2, completed=3, failed=3`. The current state is
the event that is greatest by **(rank, provider timestamp, event_id)**.

- `max` doesn't depend on the order events arrive in, and duplicates don't change it, so every delivery order
  converges to the same state. `completed` before `in-progress` stays `completed`, and a late `ringing` can't move
  a call backwards.
- Timestamps alone aren't trusted: provider clocks skew, and second-level ties are common. They only break the tie
  between the two terminal states. If a call gets both `completed` and `failed`, the later one wins, then the higher
  `event_id`. That's deterministic in any arrival order.
- `failed` is valid from any state (for example, a ringing call that fails), and a terminal event can be the first
  one seen.
- The comparison runs in Python, not SQL `ORDER BY`, so the `event_id` tie-break doesn't depend on the database's
  collation.

### Other choices

- Raw SQL, no ORM: the atomic `ON CONFLICT` statement is the core of the design, and it should be visible.
- `schema.sql` is baked into the Postgres image and run by its init step, so every fresh database (data is on tmpfs,
  no volumes) starts with the table. Alembic would be overkill for one table.
- Timestamps must include a timezone (`AwareDatetime`), and unknown statuses return 422.

## One thing I'd do with more time

**Webhook signature verification (HMAC over the raw body, with a timestamp to block replays).** Right now anyone who
can reach the endpoint can mark any call `completed`. Because terminal states are sticky, one forged event permanently
corrupts a call's state, so this is a correctness hole as well as a security one. It matters more than scaling work
because the current design is already correct under concurrency.

## Known gaps

- No auth or signature verification (above).
- Unknown statuses (`busy`, `no-answer`, `canceled`) get a 422, so a provider would retry them indefinitely. Better:
  store them and leave the state unchanged.
- A repeated `event_id` with a *different* payload is treated as a duplicate without being flagged.
- Deriving state on read is fine at a handful of events per call. Listing or filtering calls by status at scale would
  need a materialized `calls` table, updated by an atomic upsert that compares the full (rank, timestamp, event_id)
  tuple in its `WHERE` clause.
- Ingest is synchronous. If provider timeouts become a problem: acknowledge fast and process through a queue
  partitioned by `call_id`.
- No retention policy for the event log, and no metrics. There's also no alert for calls that reached a terminal state
  with earlier states missing.
- No migrations: schema changes mean rebuilding the db image. Fine with no persistent data; add Alembic once data persists.

Design notes: [`docs/PROJECT.md`](docs/PROJECT.md).
