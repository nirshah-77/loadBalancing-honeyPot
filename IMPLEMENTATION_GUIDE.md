# IMPLEMENTATION_GUIDE.md — Smart Load Balancer with Honeypot

> Companion to [DECISIONS.md]. That file records **what** we chose and **why**.
> This file records **how** to build it: the files, each file's responsibility, how files
> talk to each other, manual verification steps, edge cases to defend against, and the
> stage-by-stage plan.
>
> **Rule of the project:** You write the core logic yourself (that's the learning). This
> guide gives you responsibilities, interfaces, and the seams between files — not the
> algorithm bodies. Where you get stuck on a specific wall, that's when to ask for help.

---

## 0. How to use this guide

For **every stage** run the same 7-step workflow:

1. **Design pass** — update DECISIONS.md for the stage before coding.
2. **Interface first** — write the abstract base class, then one implementation.
3. **Write the core logic yourself.**
4. **Test locally** against the stage's "Definition of done".
5. **Containerize, then re-test** the same criteria inside Docker.
6. **Review pass** — defend each decision; note anything you couldn't answer.
7. **Capture a short demo** for the visible stages (especially v3).

---

## 1. Target project structure

You will build this incrementally — do **not** create all files in v1. The table shows
which stage introduces each file.

```
loadbalancer-honeypot/
├── config.py            # [v1] central config: backend list, ports, TTLs, thresholds
├── backend.py           # [v1] the protected product-catalog service (run N instances)
├── strategy.py          # [v1] LoadBalanceStrategy ABC + RoundRobin (+ LeastConnections v2)
├── lb.py                # [v1] the load balancer: asyncio server + health-poll loop (entry point)
├── ratelimiter.py       # [v2] RateLimiter ABC + FixedWindow (+ TokenBucket)
├── classifier.py        # [v2] ClientClassifier ABC + RateBasedClassifier
├── cache.py             # [v3] Cache wrapper over Redis: live cache + honeypot snapshot
├── honeypot.py          # [v3] honeypot handler: lazy-trigger + eager-fill, serves frozen snapshot
├── admin.py             # [v3] control-plane route: manual honeypot reset
├── requirements.txt     # aiohttp, redis
├── Dockerfile           # [v1] one image for lb + backend (selected via command)
└── docker-compose.yml   # [v1] lb + 3 backends (+ redis from v3)
```

---

## 2. File-by-file responsibilities & the seams between them

This section is the heart of "how files communicate". The golden rule: **lb.py is the
orchestrator; everything else is a component it calls through a narrow, well-defined
interface.** Components never call back into `lb.py` and never call each other directly —
that keeps each one swappable and testable in isolation.

### `config.py` [v1]
- **Responsibility:** Single source of truth for all tunables. No logic.
- **Holds:** list of backend addresses (host+port), LB listen port, health-poll interval,
  health timeout + failure threshold, (v2) rate-limit window/quota + token-bucket size/refill,
  (v3) Redis URL, live-cache TTL, honeypot TTL (= infinite).
- **Communication:** Imported read-only by every other file. Nothing imports *from* the
  others into here. Keeping config centralized means tuning never means hunting through code.

### `backend.py` [v1]
- **Responsibility:** The service being protected. A trivial aiohttp server.
- **Routes:**
  - `GET /products` → returns a hardcoded JSON product list **plus** a `served_by` field set
    to its own port (so you can *see* which backend answered — essential for verifying
    round-robin).
  - `GET /health` → returns `200 OK`.
- **Args:** takes `--port` so you can launch several instances.
- **Communication:** Pure server. Knows nothing about the LB. Only ever *receives* requests.

### `strategy.py` [v1]
- **Responsibility:** Decide which backend handles the next request. Pure decision logic, no
  network I/O.
- **Interface (write this first):**
  ```python
  class LoadBalanceStrategy(ABC):
      @abstractmethod
      def choose_backend(self, healthy_backends: list[Backend]) -> Backend: ...
  ```
- **v1 impl:** `RoundRobin` — keeps a rotating index over the healthy set.
- **v2 impl:** `LeastConnections` — picks the backend with the fewest in-flight requests
  (requires lb.py to report live connection counts; see seam below).
- **Communication / seam:** `lb.py` instantiates **one** strategy object and calls
  `choose_backend(healthy_backends)` per request. `lb.py` owns the backend list and which
  ones are healthy; the strategy is handed only the healthy ones and returns one. Swapping
  algorithm = change the single line where the strategy is instantiated.

### `lb.py` [v1] — the orchestrator / entry point
- **Responsibility:** (a) run the asyncio HTTP server on the LB port; (b) for each incoming
  request, run the pipeline; (c) run the background health-poll loop maintaining the
  up/down state of backends.
- **The per-request pipeline (grows each stage):**
  - v1: `choose backend (strategy) → forward request → return response`
  - v2: `classify client → if suspicious, (v3) honeypot, else → strategy → forward`
  - v3: `… real users served via live cache (cache-aside) → backends on miss`
- **The background loop:** an `asyncio` task started at boot that every `interval` seconds
  calls `GET /health` on each backend with a timeout, and updates a shared healthy/unhealthy
  set. Must run **concurrently** with serving traffic (`asyncio.create_task`), never block it.
- **Owns shared state:** the `Backend` objects (address, healthy flag, in-flight count).
- **Communication / seams:**
  - → `strategy.py`: calls `choose_backend(healthy_backends)`.
  - → `ratelimiter.py` / `classifier.py` (v2): calls `classifier.classify(client_id)`.
  - → `cache.py` / `honeypot.py` (v3): reads live cache for real users; routes suspicious
    clients to the honeypot handler.
  - It calls *out* to components; components never import `lb.py`.

### `ratelimiter.py` [v2]
- **Responsibility:** Track request rate per client and answer "is this client over the
  limit right now?" Pure accounting, no routing decisions.
- **Interface:**
  ```python
  class RateLimiter(ABC):
      @abstractmethod
      def allow(self, client_id: str) -> bool: ...   # True = under limit, False = over
  ```
- **Impls:** `FixedWindow` (first, to demonstrate the boundary-burst flaw), then `TokenBucket`.
- **Communication / seam:** Used *by* `classifier.py`, not directly by `lb.py`. Keeps the
  "how we measure rate" separate from "what we conclude about the client".

### `classifier.py` [v2]
- **Responsibility:** Turn signals into a verdict: is this client `NORMAL` or `SUSPICIOUS`?
- **Interface:**
  ```python
  class ClientClassifier(ABC):
      @abstractmethod
      def classify(self, client_id: str, request) -> Verdict: ...
  ```
- **v2 impl:** `RateBasedClassifier` — wraps a `RateLimiter`; verdict is `SUSPICIOUS` iff
  `allow()` returns False.
- **v4 impl:** behavioral / JA3 classifier — same interface, richer logic.
- **Communication / seam:** `lb.py` calls `classify()` once per request and branches on the
  verdict. This is the single decision point the honeypot hangs off. Swapping detection
  logic = swap the classifier; routing code is untouched.

### `cache.py` [v3]
- **Responsibility:** Wrap Redis with two logical caches:
  - **live cache** — finite TTL, used for real users (cache-aside).
  - **honeypot snapshot** — TTL = infinite, frozen.
- **Interface (sketch):** `get_live(key)`, `set_live(key, value, ttl)`,
  `get_snapshot(key)`, `warm_snapshot(all_data)`, `clear_snapshot()`.
- **Communication / seam:** `lb.py` uses the live cache on the real-user path;
  `honeypot.py` uses the snapshot side. Both go through this one module so Redis access is
  in exactly one place.

### `honeypot.py` [v3]
- **Responsibility:** Serve flagged clients. Implements **lazy-trigger + eager-fill**: on the
  first suspicious request, if the snapshot is empty, fetch the full dataset once and warm
  the snapshot (TTL=∞); thereafter always serve from the frozen snapshot. Responses are
  identical (v1 realism).
- **Communication / seam:** Called by `lb.py` when the classifier returns `SUSPICIOUS`. Reads/
  writes only the snapshot side of `cache.py`. Never touches the live cache or the strategy.

### `admin.py` [v3]
- **Responsibility:** Control-plane route, e.g. `POST /admin/refresh-honeypot`, that calls
  `cache.clear_snapshot()` — the manual reset by the "security engineer".
- **Communication / seam:** Mounted on the LB server; calls into `cache.py`. Keep it on a
  separate route prefix so it's obviously not part of the data path.

---

## 3. Stage-by-stage plan

Each stage lists: **scope (per our trade-off answers)**, **files touched**, **manual
verification (definition of done)**, and **edge cases to handle**. v1 is the most detailed;
v2–v4 firm up further at the start of each stage.

---

### STAGE v1 — Load Balancer + Backends + Active Health Checks

**Scope:** Traffic flows through the LB to multiple backends via **round-robin** (behind the
`LoadBalanceStrategy` interface), with **active health polling** dropping dead backends.
**No** rate limiter, cache, or honeypot yet. Concurrency = **asyncio**.

**Ports:** LB `:8000`; backends `:8001`, `:8002`, `:8003`.

**Files:** `config.py`, `backend.py`, `strategy.py`, `lb.py`, `requirements.txt`,
`Dockerfile`, `docker-compose.yml`.

**Build order:** `backend.py` → `strategy.py` (interface then `RoundRobin`) → `lb.py`.

**Setup (PowerShell):**
```powershell
cd C:\work
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install aiohttp
```

**Local run:**
```powershell
# 3 terminals:
python backend.py --port 8001
python backend.py --port 8002
python backend.py --port 8003
# 4th terminal:
python lb.py
```

**Manual verification (definition of done):**
```powershell
# Round-robin: 9 requests should rotate 8001 -> 8002 -> 8003, three times
for ($i=0; $i -lt 9; $i++) { curl http://localhost:8000/products }
```
- [ ] Responses' `served_by` rotates evenly across all three backends.
- [ ] Ctrl-C backend-2 → within ~5s, requests show only 8001/8003, **no errors to client**.
- [ ] Restart backend-2 → within ~5s it rejoins the rotation automatically.
- [ ] Stop **all** backends → client gets a clean `503`, not a crash/hang.

**Edge cases to handle (these are what break naive versions):**
- **Backend dies mid-request** (not just between health polls): the forward call must have a
  timeout; on failure, return a clean error (or retry once on another backend) rather than
  hanging the client.
- **Backend is slow/hangs:** both the forward and the health check need explicit timeouts, or
  one stuck backend stalls things.
- **All backends down:** `choose_backend` is handed an empty healthy list — return `503`
  deliberately, don't index into an empty list.
- **Health flapping:** consider requiring **N consecutive failures** before marking down (and
  N successes before marking up) so one blip doesn't eject a backend.
- **Round-robin index vs changing set size:** the healthy set shrinks/grows as backends die/
  recover; the rotating index must not go out of range (e.g. modulo the *current* healthy
  length, computed fresh each pick).
- **500 from backend ≠ unhealthy:** a request-level 500 is a different signal from a failed
  health check — don't conflate them in v1.

**Then containerize & re-test:** one `Dockerfile`; `docker-compose.yml` with services
`lb`, `backend1/2/3`. In compose, backends are addressed by **service name**
(`http://backend1:8001`), not `localhost`. Re-run the verification, killing a container
(`docker compose stop backend2`) instead of a terminal.

---

### STAGE v2 — Rate Limiter + Client Classifier

**Scope:** Insert classification in front of the strategy. Build **`FixedWindow` first and
demonstrate its boundary-burst flaw**, then swap in **`TokenBucket`** behind the
`RateLimiter` interface. Wrap it in a **`ClientClassifier`** so v4 detection slots in later.
(No honeypot yet — for now an over-limit client can just get a `429`, which we *replace*
with the honeypot in v3.)

**Files:** add `ratelimiter.py`, `classifier.py`; edit `lb.py` (add classify step to the
pipeline) and `config.py` (window/quota, bucket size/refill).

**Client identity:** use the connection's peer IP as `client_id` (we are the proxy, so no
`X-Forwarded-For` trust issues in this setup).

**Manual verification:**
- [ ] Under the limit: steady requests all succeed (served by backends).
- [ ] Over the limit (hammer with a loop or `hey`): excess requests are flagged (`429` in v2).
- [ ] **Demonstrate the FixedWindow flaw on purpose:** send the full quota just before a
      window boundary and the full quota just after — observe ~2x the allowed rate slips
      through unflagged. Record this; it's the justification for token bucket.
- [ ] After swapping to TokenBucket: a short burst within bucket size is allowed (real-user
      behavior), but sustained hammering is flagged once the bucket drains.

**Edge cases:**
- **Fixed-window boundary burst** — the flaw to *demonstrate*, then fix.
- **Memory growth** — per-client state accumulates; add cleanup/expiry of idle clients or
  the limiter itself becomes a memory leak under attack.
- **Token-bucket time math** — refill is computed from elapsed wall-clock time since last
  request; get the arithmetic and the "never exceed bucket size" cap right.
- **Burst vs sustained** — tune bucket size (burst tolerance) vs refill rate (sustained cap)
  so normal users aren't flagged.

---

### STAGE v3 — Redis Cache + Honeypot (the payoff)

**Scope:** Two caches in **Redis**. Real users served from a **live cache** (finite TTL,
cache-aside, shields backends). Suspicious clients (from the v2 classifier) routed to the
**honeypot**, which uses **lazy-trigger + eager-fill** to warm a **frozen snapshot**
(TTL=∞) on the first malicious hit and serves **identical** responses thereafter. Manual
reset via an admin route.

**Files:** add `cache.py`, `honeypot.py`, `admin.py`; edit `lb.py` (real-user path reads
live cache; suspicious path → honeypot) and `config.py` (Redis URL, TTLs). Add `redis` to
requirements and a `redis` service to `docker-compose.yml`.

**Setup additions:**
```powershell
pip install redis
# Redis via Docker (you know Docker):
docker run -d --name lb-redis -p 6379:6379 redis
```

**Manual verification:**
- [ ] **Real user, cache hit:** repeated `GET /products` from a normal client returns
      quickly; backend logs show it's *not* hit on every request (live cache absorbs reads).
- [ ] **Live cache freshness:** after the live TTL expires, the next request refreshes from a
      backend (change a backend's data to observe the update propagate within ~TTL).
- [ ] **Honeypot trigger:** hammer from one client until flagged → that client now gets
      stale snapshot responses; **a different, normal client still gets fresh live data.**
      This is the money-shot demo: real users unaffected, attacker trapped.
- [ ] **Frozen snapshot:** the attacker's responses do **not** change even when backend data
      changes (it's frozen).
- [ ] **Manual reset:** `POST /admin/refresh-honeypot` clears the snapshot; next malicious
      hit re-warms it.

**Edge cases:**
- **Snapshot not yet warmed** when the first attacker arrives — lazy-trigger must warm it on
  that first hit before serving (don't serve an empty snapshot).
- **Redis down** — decide and implement a fallback (e.g. live path falls back to hitting
  backends; don't 500 the whole proxy because the cache is unavailable).
- **Cache stampede / thundering herd** — when the live TTL expires, many concurrent misses
  could all hit a backend at once; consider a single-flight refresh.
- **Two-cache contamination** — never let the honeypot's TTL=∞ logic touch the live cache, or
  real users freeze (the exact bug the two-cache design exists to prevent).
- **Sticky classification** — decide whether a flagged client stays flagged or can return to
  normal as its rate drops (sliding behavior). Document the choice.
- **Identical-response tell** (known limitation) — note it; deferred to v4.

---

### STAGE v4 — Behavioral Detection + Honeypot Realism (the depth)

**Scope:** Replace/augment the `RateBasedClassifier` with **behavioral fingerprinting**
(e.g. JA3 / TLS fingerprinting, user-agent and request-pattern analysis) behind the same
`ClientClassifier` interface. Add honeypot **realism** (synthetic `served_at` timestamps,
small latency jitter) so the frozen snapshot looks live.

**Files:** add a new classifier impl; edit `honeypot.py` for response variation. Routing
code stays untouched (that's the payoff of the interface).

**Architectural note:** JA3 reads the TLS handshake → the LB must **terminate TLS** to see
it. Plan for that before committing to JA3. Exact tool chosen at stage start.

**Manual verification:**
- [ ] A client that stays under the rate limit but exhibits bot-like behavior (odd UA,
      non-human endpoint ordering, no static-asset fetches) is still flagged.
- [ ] Honeypot responses now carry varying timestamps / latency — harder to fingerprint as a
      static trap.

**Edge cases:**
- **False positives** — behavioral signals are noisier than rate; ensure real users aren't
  swept in (and recall: misclassification only degrades them to stale data, not a block).
- **TLS termination correctness** — required for JA3; verify the handshake data is actually
  captured.

---

## 4. Definition of "project done" (for placements)

- A **finished, demoable v3** (LB + rate limiter + honeypot) with the money-shot demo:
  attacker trapped on stale snapshot while a real user sails through on fresh data.
- `DECISIONS.md` complete enough to answer "why X and not Y?" for every choice.
- A 30–60s terminal recording of the trap in action.
- v4 only if time allows. **A clean v3 beats an abandoned v5.**
