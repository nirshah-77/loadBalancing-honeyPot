# Smart Load Balancer with a Built-in Honeypot

A reverse-proxy load balancer that does the usual job — spread traffic across healthy
backends, rate-limit abusive clients — but with one twist: instead of *blocking* clients it
flags as suspicious, it quietly **traps them in a frozen, stale copy of the data**. The
attacker thinks they're still getting real responses; they're actually talking to a honeypot
and learning nothing true about the system.

Built in Python (asyncio + aiohttp) and run locally. It's a learning project, built in stages,
with each decision written down and defended in [DECISIONS.md](DECISIONS.md).

---

## Why deception instead of blocking?

Blocking is a signal. The moment you return `403` to a scraper or a scanner, you've told them
their request was detected — so they rotate IPs, change tooling, and try again. Deception
removes that signal. A suspicious client keeps getting `200 OK` with plausible-looking data
that simply never updates. They have no feedback loop to optimise against, they waste time on
stale information, and your real backends never feel their load.

That's the whole idea the project is built around.

---

## Architecture

```
                                  ┌─────────────────────────────────────────────────┐
   client                         │              LOAD BALANCER  (:8000)             │
   (curl / browser / attacker)    │                                                 │
        │                         │   1. rate limit   token bucket, per client      │
        │  GET /products          │   2. classify     behavioral signals → verdict  │
        └────────────────────────►│   3. route by verdict                           │
                                  └──────┬───────────────────────────────┬──────────┘
                                  NORMAL │                     SUSPICIOUS │
                                         ▼                                ▼
                              ┌────────────────────┐         ┌──────────────────────────┐
                              │   live: cache      │         │   honeypot: cache         │
                              │   Redis, TTL = N   │         │   Redis, TTL = ∞ (frozen) │
                              └─────────┬──────────┘         └──────────────────────────┘
                                  miss  │                     served the stale snapshot
                                        ▼                       forever, never refreshed
                          ┌──────────────────────────────┐
              round-robin │   backends   :8001 :8002 :8003 │
            + healthchecks│   (stateless readers)          │
                          └───────────────┬────────────────┘
                                          │  read on each request
                                          ▼
                               ┌─────────────────────────┐
                               │   DB service   :9000     │   single source of truth
                               │   (in-memory store)      │   (in-memory)
                               └─────────────────────────┘
                                          ▲
                                          │  authenticated writes (HTTP Basic Auth)
                          admin ──────────┘  POST/PUT /admin/products/<id>
                                             then targeted cache invalidation
```

### Request lifecycle (the data plane)

1. A request hits the LB on `:8000`.
2. **Rate limit** — a per-client token bucket. Over budget → `429`.
3. **Classify** — a weighted behavioral classifier scores the client (see below) and assigns a
   verdict: `NORMAL` or `SUSPICIOUS`. The verdict is sticky once a client is flagged.
4. **Route** —
   - `NORMAL` → served from the **live cache** (finite TTL). On a miss, the LB fetches from a
     healthy backend (round-robin), caches the result, and returns it.
   - `SUSPICIOUS` → served from the **honeypot cache**: a frozen snapshot with no expiry. They
     keep seeing the same stale data no matter what changes underneath.
5. Backends are stateless — they read from the **DB service** on `:9000`, the single source of
   truth.

### Admin path (the control plane)

Inventory updates and honeypot-cache management go through `/admin/*` routes, protected by HTTP
Basic Auth. A write goes to the DB service, then **targeted cache invalidation** clears only the
affected keys (`live:product:<id>` + `live:products`) so hot, untouched items stay warm.

The split matters: **authentication separates the admin from an attacker** (identity), while the
**behavioral classifier judges the anonymous data plane** (behavior). They're different
questions answered in different places.

---

## How a client gets flagged

The classifier sums weighted signals; a total of **≥ 1.0** flips the verdict to `SUSPICIOUS`:

| Signal | Weight | What it catches |
|---|---|---|
| Rate-limit breach | 1.0 | Bursting past the bucket — instant flag on its own |
| Bad JA3 fingerprint (simulated) | 0.7 | Known bad-tool TLS fingerprints, passed via an `X-JA3` header |
| Bad User-Agent | 0.6 | Known scanner/tool UAs (`sqlmap`, `nikto`, ...) |
| Path scanning | 0.5 | Probing `/.env`, `/admin`, etc. |
| Fast cadence | 0.4 | Inter-request gaps too tight to be human |
| Empty User-Agent | 0.3 | Missing UA — weak signal, only matters combined |

No single weak signal trips the threshold; it takes a combination, or one strong signal (a rate
breach). Weights and the threshold live in `config.py` so the policy is tunable in one place.

---

## Tech stack

- **Python 3** with **asyncio** — a load balancer is I/O-bound (it spends its life waiting on the
  network), so a single-threaded event loop juggling thousands of connections is the right model.
- **aiohttp** — async HTTP server and client; one shared `ClientSession` for all upstream calls.
- **Redis** — the two caches (`live:` and `honeypot:`), using native TTL and key prefixes to keep
  them physically separate.

Four core pieces sit behind interfaces (Strategy pattern), so each is a one-line swap:
`LoadBalanceStrategy`, `RateLimiter`, `ClientClassifier`, and the cache layer.

---

## Running it locally

Requirements: Python 3 and a running Redis on `localhost:6379`.

```
# 1. start the DB service (source of truth)
python db.py --port 9000

# 2. start three backends
python backend.py --port 8001
python backend.py --port 8002
python backend.py --port 8003

# 3. start the load balancer
python lb.py

# 4. send traffic
curl.exe -s http://localhost:8000/products
```

Simulate different clients from one machine with the `X-Client-Id` header (a dev-only
affordance — see *Known limitations*):

```
curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products
curl.exe -s -H "X-Client-Id: attacker" -H "User-Agent: sqlmap" http://localhost:8000/products
```

Each stage guide (`STAGE_*_GUIDE.md`) has its own copy-paste verification checks.

---

## How it was built (stages)

| Stage | What it added |
|---|---|
| v1 | Reverse proxy, round-robin, active health checks |
| v2 | Rate limiting — fixed-window first (to show its boundary-burst flaw), then token bucket |
| v3 | Redis live cache + frozen honeypot snapshot — the deception payoff |
| v3.5 | Dedicated in-memory DB service; backends become stateless readers; write-through + invalidation |
| v4 | Weighted multi-signal behavioral classifier + honeypot realism (timestamps + latency jitter) |

---

## Project layout

| File | Role |
|---|---|
| `lb.py` | The load balancer — routing, rate-limit, classify, forward |
| `backend.py` | A backend instance (stateless reader) |
| `db.py` | In-memory DB service, the source of truth |
| `cache.py` | Redis wrapper — live + honeypot caches |
| `classifier.py` | Behavioral classifier and signals |
| `strategy.py` | Load-balancing strategy interface + round-robin |
| `ratelimiter.py` | Rate-limiter interface + fixed-window / token bucket |
| `honeypot.py` | Honeypot response dressing (timestamp + jitter) |
| `admin.py` | Authenticated admin routes |
| `config.py` | All tunables in one place |
| `attack.py` | A small script to simulate a misbehaving client |

---

## Design decisions & known limitations

- **[DECISIONS.md](DECISIONS.md)** — every non-obvious choice, the alternatives considered, and
  why. Read this to understand *why* the project looks the way it does.
- **[PRODUCTION_HARDENING.md](PRODUCTION_HARDENING.md)** — a deliberate audit of what would have
  to change for production (security / privacy / throughput).
- **[ERROR_CORRECTION.md](ERROR_CORRECTION.md)** — known problems, the file each lives in, the
  impact, and the fix.

Honest scope: this runs on a single machine. It does **not** stop distributed DDoS (that belongs
at the network/CDN edge, a different layer), the JA3 fingerprinting is **simulated** (real JA3
needs TLS termination at the proxy), and Basic Auth would need HTTPS in front of it. Those are
deliberate boundaries of a learning project, not oversights — the reasoning is written down in
the docs above.
