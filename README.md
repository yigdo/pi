# pi-calc

A single-container, self-growing archive of the decimal digits of π. Includes
a calculation CLI, an incremental Chudnovsky worker, a memory-mapped search
engine, and a FastAPI service. No external database or message broker.

## Quick start on your server

Requires Docker and Docker Compose v2. The included configuration gives the
entire container a **2 CPU quota**, **16 GiB memory limit**, and a persistent
named volume. The worker uses one process and runs at reduced CPU scheduling
priority; this is not a guarantee that computation will use only idle resources.

```sh
cp .env.example .env
chmod 600 .env
python -c 'import secrets; print(secrets.token_urlsafe(32))'
# Put the generated secret in PI_AUTH_PASSWORD in .env before launching.
docker compose up -d --build
docker compose logs -f pi
```

The worker starts at one million fractional digits, doubles precision after
each generation, and stops at 100 million by default as a safety cap. The API
remains available when the worker reaches that cap. Increase
`PI_MAX_DIGITS=1000000000` in `.env` and run `docker compose up -d` when you
are ready to attempt one billion. Existing arithmetic checkpoints and digit
files persist. Monitor memory usage with `docker stats`; large runs are not
guaranteed to fit within any particular RAM budget.

The service is bound to localhost on the Docker host by default. Use an SSH
tunnel for private remote access:

```sh
ssh -L 8000:127.0.0.1:8000 YOUR_SERVER
```

Browse [http://localhost:8000/docs](http://localhost:8000/docs) for interactive
OpenAPI documentation.

```sh
curl -u admin http://localhost:8000/v1/progress
curl -u admin http://localhost:8000/v1/info
curl -u admin 'http://localhost:8000/v1/digits?offset=0&limit=100'
curl -u admin 'http://localhost:8000/v1/search?sequence=15062011&limit=10'
```

### Authentication and limits

Every route (including Swagger and OpenAPI) except the minimal `GET /health`
requires HTTP Basic authentication. Startup fails closed if no strong
password is configured. `curl -u admin ...` prompts for the password instead
of including it in shell history. Use the configured username if changed.
For a local non-Docker run you can instead set `PI_AUTH_PASSWORD_FILE` to
a readable credential file; never set both password variables. To rotate
the password, change the configuration and restart the service.

Basic authentication does not encrypt credentials. Keep the Docker port on
localhost and use an SSH tunnel or a TLS-enabled reverse proxy. Do not expose
plain HTTP over a network. For public access, also apply edge authentication
policy, IP rate limits, connection limits and bandwidth caps at the proxy.
Use a randomly generated password; the single account has both read and
worker-admin permissions. Docker administrators can inspect container env vars.

| Default token bucket | Burst capacity and refill per minute |
|---|---:|
| Authenticated requests (shared) | 120 |
| Search, count, statistics (shared) | 12 |
| Worker controls (shared) | 12 |
| Download requests (shared) | 3 |
| Failed authentication attempts (per peer IP) | 10 |

Limits are configurable in `.env` and return HTTP 429 with a Retry-After header.
There is also a one-scan-at-a-time limit, a maximum of two progress streams,
one simultaneous download and an HTTP concurrency cap. The token buckets are
in memory, reset on API restart, and are intended for a single API process.
Peer IP is derived from the socket; forwarded headers are disabled, so callers
behind a proxy may share the failed-auth bucket. Exhausting that bucket briefly
blocks even a correct login from that IP. A bounded LRU limits its memory use.
The service does not impose a download bandwidth cap or distributed rate
limiting; retain edge-level protection if exposing it.

### Start, pause, resume

```sh
curl -u admin -X POST -H 'X-Pi-Control: 1' http://localhost:8000/stop
curl -u admin http://localhost:8000/v1/progress
curl -u admin -X POST -H 'X-Pi-Control: 1' http://localhost:8000/start
```

These endpoints return **202 Accepted**; they persist the desired worker
state in SQLite, rather than claiming the process has already stopped.
The required custom header prevents ordinary cross-origin HTML form requests
from controlling a browser-authenticated service. The last accepted control
command wins. The worker handles a stop cooperatively, merges the completed
contiguous series prefix, atomically saves it, then releases its memory and
exits. If stopped during decimal conversion, unpublished output is discarded
and conversion restarts from the saved series; already published files remain
available. A start after an error retries from the durable checkpoint.
Polling `/v1/progress` reports requested state in `control.desired_running`
and actual state in `status` / `phase`. Wait until status is `paused` before
assuming computation has stopped. An in-flight large GMP operation or
checkpoint write can take time to reach a safe boundary.

### Docker lifecycle

`docker compose stop` sends SIGTERM to the supervisor, which asks the same
worker to pause using the exact same cooperative termination path as
`POST /stop`. It keeps the requested manual run/pause preference intact.
`docker compose start` (or restart after recreation) reloads the persisted
checkpoint and resumes automatically **if the worker was requested to run**.
If you previously called `POST /stop`, it stays paused until `POST /start`.
Shutdown gets up to 240 seconds for the worker, then reserves time to stop
the API within the five-minute Compose grace period. If the worker does not
respond, the supervisor force-stops it; the previous atomically committed
checkpoint remains intact. An abrupt kill, outage, OOM or timeout can lose
unfinished computation, and a very large calculation can still exceed the
resource limit. Checkpointing cannot substitute for backups.

## Local Python installation (macOS/Linux)

Python 3.11+ and GMP via gmpy2 are recommended. Use your preferred virtualenv
or uv; no Rust toolchain is needed.

```sh
uv sync --extra fast --extra test
uv run pi-calc calc 1000000 -o pi_digits.txt
uv run pi-calc search 14159265 -f pi_digits.txt --limit 10
uv run pi-calc search 12345 -f pi_digits.txt --count
```

Or:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[fast,test]'
pi-calc calc 1000000
```

The previous `pi-calc 1000000 -o pi_digits.txt` syntax still works. Raw ASCII
fractional digits (no leading `3.`, whitespace or trailing newline) are now the
default. Use `-w 100` to produce a wrapped file. CLI search detects ordinary
line wrapping and optional `3.` in the first 64 KiB and normalizes to a temporary
file; use `--wrapped` for unusual wrapping. Raw files must contain only ASCII
decimal digits. The API searches raw, worker-generated datasets only.

To operate the managed service locally with both the worker and the API:
```sh
export PI_AUTH_USER=admin
export PI_AUTH_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
# Save the generated credential securely to reuse it; a terminal restart loses it.
uv run pi-calc run --data-dir ./data --port 8000
```

Use `pi-calc serve` for a standalone read API (with authentication) and
`pi-calc worker` for separate manual computation. Start/stop HTTP controls
only work in the managed `pi-calc run` or Docker service, not in standalone serve
mode. CLI worker SIGINT and SIGTERM also request a cooperative pause.

`pi-calc worker --once` publishes one generation and exits;
`pi-calc status --data-dir ./data` displays persisted progress.
`--stdlib` enables the slower standard-library arithmetic backend for small
experiments or tests. The passive worker requires gmpy2 unless explicitly told
to use that fallback.

## REST API

| Endpoint | Parameters | Purpose |
|---|---|---|
| GET /health | — | Public health and dataset readiness |
| POST /start | X-Pi-Control: 1 | Resume/retry worker, 202 |
| POST /stop | X-Pi-Control: 1 | Persist pause request, 202 |
| GET /v1/info | generation? | Current fractional digit count and SHA-256 |
| GET /v1/progress | — | Worker phase, target, checkpoint and available digits |
| GET /v1/progress/stream | — | Server-sent progress events every 2 seconds |
| GET /v1/digits | offset=0, limit=100, generation? | Paginated digit reads |
| GET /v1/search | sequence, cursor=0, limit=100, generation? | Overlap-aware search |
| GET /v1/search/count | sequence, generation? | Count all overlapping matches |
| GET /v1/generations | cursor?, limit=20 | Published generation history |
| GET /v1/stats | generation? | Exact digit frequencies |
| GET /v1/download | generation? | Download raw ASCII digits |

The first decimal digit (1 after the decimal point) has **position 1** and
byte **offset 0**. Search sequences are strings, including leading zeros.

### Search pagination

Request:
```http
GET /v1/search?sequence=1&limit=2
```

Illustrative response for a published one-million-digit generation:
```json
{
  "generation": 1000000,
  "sequence": "1",
  "data": [{"position": 1}, {"position": 3}],
  "pagination": {
    "cursor": 0,
    "limit": 2,
    "next_cursor": 3,
    "has_more": true
  },
  "elapsed_ms": 0.5
}
```

Use the returned generation and cursor for your next request:
```http
GET /v1/search?sequence=1&limit=2&cursor=3&generation=1000000
```

Each cursor is the last returned one-based position, which is also the next
zero-based start offset. Overlaps such as `00` in `000` are retained. The
engine inspects one extra match to determine whether another page exists; it
does not count the entire file for every page.

For digit retrieval, pass the returned `next_offset` and `generation`.
Generation IDs are the published fractional digit counts. Pinning them keeps
pagination consistent even if a new generation is published between requests.
All published generations are retained for this purpose.

### Progress and publication

```json
{
  "status": "computing",
  "phase": "binary_splitting",
  "control": {"desired_running": true, "revision": 0, "draining": false},
  "available_digits": 1000000,
  "target_digits": 2000000,
  "terms_completed": 90000,
  "terms_total": 142860,
  "checkpoint_terms": 71430,
  "digits_written": 0,
  "progress_percent": 63.0
}
```

This is a representative example, not live data. The percentage describes
the **current phase**, not total wall-clock completion. During binary
splitting, leaf terms may have been evaluated before their large merges
finish; the checkpoint counter only advances after a completed, durable merge.
During certification the last phase percentage may stay at 100 while exact
integer arithmetic continues. During conversion `digits_written` advances
as ASCII is emitted. `available_digits` only increases after the entire
generation has been verified and published. There is no reliable individual
digit progress indicator during binary splitting.

Startup without a generation returns metadata and progress; digit/search
requests return 503 until the first generation is ready. A failed worker
leaves the prior generations available through the API.

## Implementation and storage

- Chudnovsky binary splitting stores an exact series prefix `(P,Q,T)`.
  Extension computes new terms and combines them with that saved prefix.
- Checkpoints are written atomically and include a SHA-256 integrity checksum.
  An interruption may lose the current unfinished block but not the prior
  complete checkpoint. A graceful stop can save a partially completed
  contiguous prefix of the current splitting block instead of discarding
  all its work. Checkpoints are local trusted data, not upload inputs.
- Consecutive alternating partial sums and an exact integer-square-root
  interval bound π; both bounds must truncate to the same scaled integer.
  This certifies the requested finite decimal prefix given a correct
  implementation. Every new dataset is compared with the entire previous
  published prefix. These checks are not an independent second algorithm.
- Decimal conversion recursively divides by powers of ten and writes small
  blocks rather than allocating a single enormous decimal string. Large
  integer arithmetic still needs substantial memory.
- Files are immutable once referenced by SQLite. After the file is flushed,
  fsynced and atomically renamed, a SQLite transaction publishes it. Searches
  open the selected generation with mmap. Unpublished partial files are never
  served. If a crash leaves an orphan final file before the database commit,
  the restarted worker writes it again.
- Searches use native Python bytes.find over bounded mmap slices with overlap
  for boundary correctness. This is a linear scan, not a suffix index; searches
  and counts can take appreciable time at billions of digits. Scan concurrency
  is intentionally limited to one by default.
- SQLite WAL mode stores only generation manifests and progress. Raw ASCII is
  one byte per digit and supports direct offsets without database overhead.

```text
/data/
  state.sqlite3
  state.sqlite3-wal         # transient/recoverable SQLite journal
  state.sqlite3-shm
  series.checkpoint
  worker.lock
  service.lock
  datasets/
    pi-1000000.txt
    pi-2000000.txt
    ...
```

The archive and checkpoint can use much more space than the latest file alone.
The worker retains old generations (roughly twice the latest digit storage
when precision doubles, plus temporary/checkpoint space). Never manually
delete a generation referenced by SQLite or change a published file in place.
Back up the volume with the service stopped. Do not run
`docker compose down -v` unless you intend to delete all computed data.

Computing a standalone text file with the CLI does not create an incremental
checkpoint or register it with the archive. The worker starts its own
calculation if no checkpoint exists; there is no existing-file import in
this release.

## Tests

```sh
uv run --extra test python -m unittest discover -s tests -v
```

Tests cover known π digits, streamed conversion, incremental arithmetic,
checkpoint integrity, wrapped CLI files, overlapping searches across chunk
boundaries, restart/publish, pinned pagination, REST routes, credential and
rate-limit behavior, and cooperative pause with a saved partial series. GMP tests run
when gmpy2 is installed. The project is a prototype: benchmark and validate
large GMP computations on your hardware before increasing the cap.
