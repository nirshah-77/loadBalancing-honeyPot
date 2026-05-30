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
- **Why the interface:** Same swappable-strategy instinct — keep detection decoupled from
  routing so the signal can evolve.
- **v4 note:** JA3 operates on the TLS handshake, which has an architectural implication
  (the LB must terminate TLS to see it). Tool choice deferred until v4 — by then we'll
  understand our own traffic well enough to pick the right one.

### 8. Honeypot response realism — **Identical responses in v1**
- **Chosen:** Serve the frozen snapshot as-is, byte-identical every time, in v1.
- **Limitation (documented on purpose):** A sophisticated attacker could fingerprint the
  lack of variation (identical bytes, constant/instant latency, frozen timestamps) and
  realize it's a trap.
- **Future work:** Inject synthetic `served_at` timestamps and small latency jitter to make
  the frozen snapshot look "live." Deferred to v4+.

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
- **v4** — Behavioral detection / JA3 + honeypot realism (the depth)
