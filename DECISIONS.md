# DECISIONS.md — Smart Load Balancer with Honeypot

> This is the design log / interview script for the project. Every decision here was
> made deliberately, with the alternatives considered and the reason for the choice.
> If an interviewer asks "why did you do X and not Y?", the answer is in this file.

**Project in one line:** A reverse-proxy load balancer that distributes traffic across
backend servers, rate-limits clients, and — instead of blocking attackers — silently
routes them into a honeypot that serves a frozen, stale snapshot, so they waste effort
on a dead end while real users are never affected.

**Application being protected:** A read-heavy **product catalog API** (`GET /products`).
Chosen because it is (1) read-heavy → justifies caching, (2) stale-tolerant → justifies
serving slightly-old data, (3) a realistic scraping/attack target → makes the honeypot
scenario believable.

---

## Why deception instead of just blocking?

Primary honest reason: this is a **learning project**, and the goal was specifically to
learn **honeypot design** and **caching**. Blocking is a one-line `return 403` and teaches
nothing.

Defensible technical reasons (have these ready):
1. **Blocking is a feedback signal** — a 403/reset tells the attacker they're detected, so
   they rotate IPs and adapt. Deception tells them nothing; they keep hammering a dead end.
2. **It flips the resource economics** — attacker gets cheap stale-cache responses (we spend
   ~nothing on a cache hit) while they burn time/bandwidth/botnet capacity for garbage.
3. **Intelligence gathering** — a honeypot lets us observe attacker behavior; a block ends
   the conversation.
4. **Graceful degradation on false positives** — if we misclassify a real user, they get
   slightly-stale data (nearly invisible) instead of a broken site (blocking fails hard).

When we WOULD block instead (the limits of this design):
- Known-bad signatures / exploit attempts → just block, no value in deceiving.
- Volumetric DDoS → drop at the edge; per-connection honeypot state can itself be the
  bottleneck.
- Legal/compliance contexts where serving fake responses isn't allowed.

---

## Decision Log

### 1. Concurrency model — **asyncio**
- **Chosen:** asyncio (single-threaded event loop).
- **Alternatives:** threading (thread-per-request), multiprocessing.
- **Why:** A load balancer is **I/O-bound** — it spends ~95% of its life *waiting* on the
  network (forwarding to backends, awaiting responses), not computing. asyncio lets one
  thread juggle thousands of concurrent connections by switching to other work during each
  wait.
- **Why not threading:** Works for I/O (the GIL releases during I/O waits), but costs
  memory + context-switching per thread; thousands of threads is wasteful here.
- **Why not multiprocessing:** True multi-core parallelism solves a CPU-bound problem we
  don't have, and sharing rate-limit/cache state across processes is painful.
- **Answer to "why Python for a load balancer?":** *The work is I/O-bound, not CPU-bound,
  so the GIL isn't the bottleneck — the network is. asyncio handles thousands of concurrent
  connections on one thread, which is the right model for a proxy regardless of language.*
- **Owned con:** async is contagious (`async`/`await` everywhere) and one stray blocking
  call stalls the whole loop. For a learning project that's more learning, not less.

### 2. Load balancing algorithm — **Round-robin → Least-connections (swappable)**
- **Chosen:** Round-robin for v1; Least-connections added in v2, behind a `LoadBalanceStrategy`
  interface so swapping is a one-line change.
- **Alternatives:** weighted round-robin.
- **Why:** Round-robin is the simplest correct starting point when all backends are
  identical. Least-connections is the next step to learn live request-count management.
- **Why the interface:** Strategy pattern — the LB depends on the abstraction, not the
  concrete algorithm, so future algorithms drop in without touching routing code.

### 3. Health checks — **Active polling**
- **Chosen:** LB polls each backend's `GET /health` every 5s; marks dead backends down and
  excludes them; re-includes them when they recover.
- **Alternatives:** passive (detect failure only on a real request), hybrid.
- **Why:** The LB knows a backend is dead *before* routing a user to it, so users don't eat
  the failure. Small background traffic cost is acceptable. Most common in production.

### 4. Rate limiter — **Fixed-window (show the flaw) → Token bucket (swappable)**
- **Chosen:** Implement Fixed-window counter first to *demonstrate its boundary-burst flaw*,
  then swap in Token bucket behind a `RateLimiter` interface.
- **Alternatives:** sliding window log.
- **Why fixed-window first:** Trivial to write, tiny memory — good naive baseline, and the
  boundary-burst flaw makes a great "here's why I upgraded" story.
- **Fixed-window flaw:** A client can send the full quota at 11:00:59 and again at 11:01:00
  — double the allowed rate across the reset boundary, never flagged.
- **Why token bucket as the real one:** Allows short bursts (real users burst — bucket
  absorbs it) while capping sustained rate (attacker drains the bucket and stays empty).
  Constant memory per client (token count + last-refill timestamp). Industry standard.
- **Why not sliding window log:** Most accurate, but stores a timestamp per request — memory
  grows with traffic, which is the worst-case profile under the exact hammering attack we're
  defending against.

### 5. Cache store — **Redis**
- **Chosen:** Redis from the start.
- **Alternative:** in-memory dict.
- **Why:** Explicit learning goal. Redis gives native TTL + eviction, survives restarts, and
  is shared across processes/containers — real caching behavior instead of a hand-rolled map.

### 6. Honeypot data source — **Frozen point-in-time snapshot (two-cache design)**
- **Chosen:** Two separate caches:
  - **Live cache** (real users): **finite TTL** (e.g. 30s), refreshes from backends so users
    get fresh-ish data and backends stay shielded.
  - **Honeypot snapshot** (attackers): **TTL = infinite**, reset **manually** by an admin /
    "security engineer" action. A frozen dead end.
- **Fill strategy:** **Lazy trigger + eager fill** — the honeypot cache stays empty until the
  *first malicious request* arrives (lazy trigger), then loads the whole snapshot at once
  (eager fill / cache warming). Afterwards everything is served from that frozen copy.
- **Why two caches:** A single TTL=∞ cache would freeze *real users* too and starve the
  backends of real traffic. Real users need finite TTL; the honeypot needs frozen. Opposite
  requirements → two caches.
- **Why manual reset:** Treated as a control-plane / admin action (e.g. `POST /admin/refresh-
  honeypot`) — a deliberate operator decision, not automatic.

### 7. Client classification (normal vs suspicious) — **Rate breach now, behind a `ClientClassifier` interface; JA3 later**
- **Chosen:** v2–v3 classify purely on rate-limit breach. A thin `ClientClassifier`
  abstraction wraps this so v4 behavioral fingerprinting (e.g. JA3 / TLS fingerprinting,
  user-agent analysis) slots in without editing routing code.
- **Sticky flagging (v3, default ON):** once a client trips the limiter it is added to a
  `flagged` set and stays SUSPICIOUS until a manual `POST /admin/refresh-honeypot` reset,
  rather than auto-recovering when its token bucket refills. **Why:** an attacker, once caught,
  should stay in the dead end (matches the honeypot mental model), and it makes the trap
  reproducibly demonstrable from a single machine. `sticky=False` restores auto-recovery.
- **Runtime data updates (testing/control plane):** backends expose `PUT /products` to mutate
  their catalog at runtime, and the LB exposes `POST /admin/clear-live` to invalidate the live
  cache on demand. This lets a real user see updated data immediately while the frozen honeypot
  snapshot stays on the old data — proving the two caches are truly independent. The honeypot
  snapshot only changes via the manual `refresh-honeypot` reset.
- **Why the interface:** Same swappable-strategy instinct — keep detection decoupled from
  routing so the signal can evolve.
- **v4 — LOCKED: weighted multi-signal `BehavioralClassifier` (HTTP-layer + simulated JA3).**
  Detection moves from the single rate-breach signal to a **weighted score over five signals**:
  rate breach (weight 1.0, still trips alone — preserves v2/v3 behavior), bad User-Agent (0.6),
  empty UA (0.3), path scanning (0.5), fast request cadence (0.4), simulated JA3 (0.7). Flag when
  the sum ≥ `SUSPICION_THRESHOLD` (1.0). **Why weighted:** no single *weak* signal trips (low
  false positives), but combinations catch the **low-and-slow attacker who stays under the rate
  limit** — the whole reason behavioral detection exists. Sticky flagging carries over.
- **v4 — JA3 is SIMULATED (honest limitation).** Real JA3 needs the raw TLS ClientHello, i.e. the
  LB must **terminate TLS** and parse handshake bytes before OpenSSL — heavy/brittle plumbing that
  isn't the learning goal. So the client sends an `X-JA3` header (dev affordance, like
  `X-Client-Id`) checked against a denylist; the *classification* logic is real, only the
  fingerprint *source* is stubbed. Real JA3/TLS termination is documented as future work. Swap is
  one line in `lb.py` (`RateBasedClassifier` → `BehavioralClassifier`). Spec + code in
  STAGE_4_GUIDE.md.
- **v4 — two problems found during testing, both fixed:**
  1. **Path signal was dead code.** `handle()` was only registered for `GET /products`, so the
     classifier never saw any other path and `signal_path_scanning` could never fire. **Fix:**
     `handle()` is now a **catch-all** (`add_route("*", "/{tail:.*}", handle)`) registered *after*
     the specific routes, with a 404 branch for a NORMAL client on an unknown path. Every request
     now passes the classifier; `/products` and `/admin/*` still match their own handlers first.
  2. **Control plane had no authentication.** Behavior can't separate a real admin from an
     attacker — *identity* must. **Fix:** a single operator **id/password (HTTP Basic Auth)** via
     an `admin_only` wrapper guards all `/admin/*` routes (inventory write, honeypot reset, live
     clear). Authenticated admins bypass the classifier; the `/admin` recon signal only fires on
     the anonymous data plane. **Limitation:** Basic Auth needs HTTPS (base64 ≠ encryption); plain
     HTTP is a documented stub. Creds via `ADMIN_USER`/`ADMIN_PASS` env (default `change-me-please`).

### 8. Honeypot response realism — **Identical in v1–v3; LOCKED for v4: synthetic timestamp + latency jitter**
- **v1–v3:** Serve the frozen snapshot as-is, byte-identical every time.
- **Limitation that drove the v4 fix:** A sophisticated attacker could fingerprint the lack of
  variation (identical bytes, constant/instant latency, frozen timestamps) and realize it's a trap.
- **v4 — LOCKED:** every honeypot read gets a fresh synthetic `served_at` timestamp **and** a
  small random **latency jitter** (`HONEYPOT_JITTER_MIN`..`MAX`), so the dead end looks "live."
  The **product data stays frozen** — only the *envelope* varies — and the cached snapshot is
  never mutated (decorate a shallow copy on the way out). **Rejected:** jittering the data itself
  (e.g. stock counts), because impossible values are a *worse* tell than static data. Code in
  STAGE_4_GUIDE.md §3.4.

### 9. Containerization — **Deferred (Docker not installed on the dev machine)**
- **Chosen:** Run everything **locally with multiple terminals/processes** for now. Docker /
  docker-compose is **not used**.
- **Why:** Docker isn't installed on the current machine, and it's a convenience/reproducibility
  layer — not required to build or learn any stage. All concepts (LB, rate limiting, caching,
  honeypot) work fine as local processes.
- **What this costs:** the one-command `docker compose up` convenience and the "I containerized
  a multi-service app + service-name networking" talking point. Mitigation: we still *understand*
  the concept and can add it later (see Appendix).
- **v3 implication:** Redis was going to come via `docker run redis`. Without Docker, use one of:
  Memurai (native Windows), Redis in WSL2, a free hosted Redis (Redis Cloud), or a temporary
  in-memory fallback. Decision deferred to the start of v3.

### 10. Data tier — **Dedicated in-memory DB service + write-through-then-invalidate (v3.5)**
- **Chosen:** Introduce one shared **in-memory database service** (its own process, port 9000,
  a plain dict) as the single source of truth. Backends become **stateless readers** of it.
- **Read topology on a cache miss:** **LB → backend → DB.** The backend stays in the read path
  so the load balancer keeps its purpose (balancing + health checks), with backends acting as
  the "application tier" that would hold business logic/auth in a real system. The DB sits
  behind the backends.
- **Why a dedicated service (not Redis-as-DB or SQLite):** keeps "cache vs database" distinct
  (a learning goal); backends are separate processes so a shared store must be its own process;
  in-memory keeps it simple while still being a real data tier.
- **Write path:** **admin-only per-item `PUT /admin/products/{id}` through the LB.** Writes are
  an operator action, so they bypass the rate limiter/honeypot and live on the control plane.
- **Write policy — write-through, then *targeted* invalidate:** a write (1) updates the DB, then
  (2) invalidates only the changed item's cache keys so the next read repopulates fresh from the
  DB. **Order matters:** DB first, then invalidate — never invalidate before the DB write
  succeeds, or the cache could repopulate stale data. If invalidation fails (Redis down), the DB
  is correct and the cache is stale until TTL — acceptable, surfaced in the response.
- **Cache granularity — per-item keys (the invalidation fix):** items are cached individually
  under `live:product:<id>`, with the full list under `live:products`. A write to one item
  invalidates **only** `live:product:<id>` **+** `live:products` (the list blob contains that
  item, so it must refresh once) — every *other* hot item survives. **Why:** caching the whole
  catalog under a single key meant any single write forced a full cache wipe, evicting unrelated
  hot items and causing a needless cache-miss storm + DB load. Spec in STAGE_3_5_GUIDE.md §3.6.
- **Honeypot on writes:** **stays frozen.** Writes touch DB + live cache only, never the
  snapshot. The snapshot changes only via the manual `refresh-honeypot` reset.
- **Retires the Stage-3 `update.py` fan-out hack** and the backend's `PUT /products`: with one
  source of truth there's no per-backend divergence to patch.
- **Invalidation-failure policy — (b) hard error:** if the DB write succeeds but cache
  invalidation fails (Redis down), return `502` rather than success-with-warning, so the operator
  knows the cache is stale and retries. The DB write is idempotent (same `{id: patch}`), so a
  retry is safe. Never invalidate before the DB write succeeds.
- **Note:** the write-through orchestration body is now **implemented** (per-item, targeted
  invalidation, hard-error policy) in STAGE_3_5_GUIDE.md §3.6. §3.5 keeps the whole-list skeleton
  only as a superseded teaching reference.

---

## Cross-cutting design principle: program to interfaces (Strategy pattern)

Four things are intentionally swappable, each behind an abstract base class so a swap is a
one-line change at the instantiation site and never touches consuming code:

| Interface              | v1 / current impl     | Future impl                     |
|------------------------|-----------------------|---------------------------------|
| `LoadBalanceStrategy`  | `RoundRobin`          | `LeastConnections`              |
| `RateLimiter`          | `FixedWindow`         | `TokenBucket`                   |
| `ClientClassifier`     | `RateBasedClassifier` | behavioral / JA3 classifier     |
| `Cache`                | `RedisCache`          | (could swap backing store)      |

---

## Locked stage arc

- **v1** — LB + backends + active health checks (skeleton; traffic flows, dead backends drop)
- **v2** — Fixed-window rate limiter → token bucket (the gate; clients get classified)
- **v3** — Redis live cache + honeypot frozen snapshot (the payoff; attackers trapped)
- **v3.5** — Dedicated in-memory DB service + write-through; backends become stateless readers
- **v4** — Weighted multi-signal behavioral detection (HTTP-layer + simulated JA3) + honeypot realism (the depth) — speccd in STAGE_4_GUIDE.md

---

## Cross-stage production-hardening audit

A deliberate pass over **all** stage guides, cataloguing simplifications that are fine for the
local learning project but compromise **security / privacy / throughput** in production —
written in the same Problem / Why-it's-fine-here / Production-fix shape as Stage 4's two
found issues. See **PRODUCTION_HARDENING.md**.

Headline thread: **client identity** — `request.remote` (Stage 2), `X-Client-Id` (Stage 3),
and the missing `X-Forwarded-For` (Stage 1) are three faces of one question: *behind other
proxies, how do you know who the client is, and why can't you trust what they tell you?*
Highest-severity items: proxy-aware client identity (2.1), unverified `X-Client-Id` (3.1),
backends binding `0.0.0.0` / LB bypass (1.2), and the unauthenticated DB tier (3.5.1).

---

## Appendix: Adding Docker later (what would need to change)

Docker is deferred (decision 9). If/when it's installed and you want to containerize as a
final polish step, **none of the application logic changes** — only packaging/wiring is added:

1. **Add `requirements.txt`** (if not already present): list `aiohttp`, and from v3 `redis`.
2. **Add a `Dockerfile`** — one image used by both the LB and the backends:
   ```dockerfile
   FROM python:3.12-slim
   WORKDIR /app
   COPY requirements.txt .
   RUN pip install --no-cache-dir -r requirements.txt
   COPY . .
   # command supplied per-service by docker-compose
   ```
3. **Add a `docker-compose.yml`** — one service per process: `backend1/2/3`, `lb`, and (from
   v3) `redis`. The LB exposes port 8000 to the host; backends use `expose` only.
4. **Switch addresses from `localhost` to service names.** This is the only "gotcha": inside
   the compose network, services reach each other by name (`backend1:8001`), not `localhost`.
   Our `config.py` already reads `LB_BACKENDS` from an env var, so compose just injects:
   `LB_BACKENDS=backend1:8001,backend2:8002,backend3:8003`. Likewise the v3 `REDIS_URL` would
   point at the `redis` service name instead of `localhost`.
5. **Re-run the same verification checks** inside Docker, killing a *container*
   (`docker compose stop backend2`) instead of a terminal.

Because configuration is already env-var driven, the code is "Docker-ready" without edits —
adding Docker is purely additive.
