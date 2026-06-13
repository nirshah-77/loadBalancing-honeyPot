# STAGE 3 GUIDE — Redis Cache + Honeypot (the payoff)

> **Goal of this guide:** turn the "suspicious" verdict from Stage 2 into the project's
> headline behavior. Real users get fast, fresh-ish responses from a **live cache**;
> suspicious clients get silently trapped in a **frozen honeypot snapshot** that never
> updates — a dead end. The load balancer's backends are shielded by the cache.
>
> Prereq: [STAGE_1_GUIDE.md] and [STAGE_2_GUIDE.md] complete and passing. See [DECISIONS.md]
> for *why* each choice was made (esp. the two-cache design and lazy-trigger + eager-fill).
>
> **Docker is deferred**, so this guide runs locally — including Redis (section 2).

---

## 1. What you will build in Stage 3

Two caches in Redis and a fork in the request pipeline:

```
   client ──► LOAD BALANCER :8000
                  │  classify(client_id)  (from Stage 2)
            ┌─────┴───────────────────────────┐
         NORMAL                            SUSPICIOUS
            │                                  │
   ┌────────▼─────────┐              ┌─────────▼──────────────┐
   │ LIVE CACHE       │ hit ───────► │ HONEYPOT SNAPSHOT       │
   │ (finite TTL,     │              │ (TTL = ∞, frozen)       │
   │  cache-aside)    │              │ lazy-trigger+eager-fill │
   └────────┬─────────┘              └─────────┬──────────────┘
       miss │                          serve frozen copy
            ▼                          (identical every time)
     pick backend (strategy) ──► forward ──► store in live cache ──► return
```

- **Real users (NORMAL):** served from the live cache; on a miss, the LB fetches from a
  backend, caches it with a finite TTL, and returns it. Backends are hit only on misses.
- **Attackers (SUSPICIOUS):** served from the honeypot snapshot. The first time a flagged
  client arrives, the snapshot is empty, so we **eagerly load the full dataset once**
  (lazy-trigger + eager-fill) with **no expiry**. From then on every flagged request gets that
  same frozen copy — a believable but dead site.

> **Scope simplification for v3:** we specialize the data path to `GET /products` (the
> stale-tolerant catalog endpoint). That's the whole point of the project; you don't need to
> cache arbitrary paths.

---

## 2. Get Redis running (no Docker)

Pick **one**. Your code only needs `REDIS_URL` to point at it.

| Option | Best for | Setup | Resulting `REDIS_URL` |
|--------|----------|-------|------------------------|
| **Memurai** (recommended on Windows) | Windows, no WSL | Download the free installer from memurai.com; it runs as a service on port 6379 | `redis://localhost:6379` |
| **Redis in WSL2** | You already use WSL | `wsl --install` → in Ubuntu: `sudo apt update && sudo apt install redis-server` → `sudo service redis-server start` | `redis://localhost:6379` |
| **Redis Cloud (hosted)** | No local install at all | Free tier at redis.io; copy the connection string | `redis://default:<pass>@<host>:<port>` |
| **In-memory fallback** | Last resort if Redis is blocked | No install; use the optional `InMemoryCache` (section 9) | n/a |

Verify Redis is reachable (Memurai/WSL):
```powershell
# if you have redis-cli (Memurai ships one); otherwise skip -- the app will tell you
redis-cli ping        # expect: PONG
```

Install the Python client:
```powershell
pip install redis
```
Add to `requirements.txt`:
```
redis>=5
```

---

## 3. The files

New: `cache.py`, `honeypot.py`, `admin.py`. Edited: `config.py`, `lb.py`, `attack.py`.

### 3.1 `config.py` — add cache settings

Append:
```python
# --- Stage 3: caching + honeypot ---
import os  # (already imported at top; shown for clarity)

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
LIVE_TTL = 30          # seconds the real-user cache stays fresh (lower to 10 to test faster)
CACHE_KEY = "products" # single logical key for the catalog in this project
```

### 3.2 `cache.py` — the two caches over Redis (NEW)

```python
# cache.py
# Wraps Redis with two logical caches:
#   live:<key>     -> real users, FINITE ttl (set with EX)
#   honeypot:<key> -> attackers, INFINITE ttl (set with NO expiry) = frozen snapshot
import json
import redis.asyncio as aioredis


class Cache:
    def __init__(self, url: str) -> None:
        self.r = aioredis.from_url(url, decode_responses=True)

    # --- live cache (real users) ---
    async def get_live(self, key: str):
        val = await self.r.get(f"live:{key}")
        return json.loads(val) if val is not None else None

    async def set_live(self, key: str, value, ttl: int) -> None:
        await self.r.set(f"live:{key}", json.dumps(value), ex=ttl)  # EX = finite TTL

    async def clear_live(self) -> None:
        # Invalidate the live cache so the next real-user request re-fetches fresh from a backend.
        keys = await self.r.keys("live:*")
        if keys:
            await self.r.delete(*keys)

    # --- honeypot snapshot (attackers) ---
    async def get_snapshot(self, key: str):
        val = await self.r.get(f"honeypot:{key}")
        return json.loads(val) if val is not None else None

    async def warm_snapshot(self, key: str, value) -> None:
        # NO expiry -> frozen forever until manually cleared. This is the "TTL = inf" decision.
        await self.r.set(f"honeypot:{key}", json.dumps(value))

    async def clear_snapshot(self) -> None:
        # Small project: KEYS is fine. In production use SCAN to avoid blocking Redis.
        keys = await self.r.keys("honeypot:*")
        if keys:
            await self.r.delete(*keys)

    async def close(self) -> None:
        await self.r.aclose()
```

**What this does:** the *only* place Redis is touched. The two key prefixes (`live:` vs
`honeypot:`) keep the caches physically separate so the infinite-TTL logic can never freeze
real users — the exact bug the two-cache design exists to prevent.

### 3.3 `honeypot.py` — lazy-trigger + eager-fill (NEW)

```python
# honeypot.py
# Serves flagged clients from the frozen snapshot.
# Lazy TRIGGER: snapshot stays empty until the first malicious request arrives.
# Eager FILL: when triggered, load the whole dataset at once and freeze it (TTL=inf).
class Honeypot:
    def __init__(self, cache, fetch_fn) -> None:
        self.cache = cache
        self.fetch_fn = fetch_fn  # async callable returning the full dataset to freeze

    async def serve(self, key: str):
        snapshot = await self.cache.get_snapshot(key)
        if snapshot is None:
            data = await self.fetch_fn()          # eager fill, once
            await self.cache.warm_snapshot(key, data)
            snapshot = data
        return snapshot                            # identical every time (v1 realism; v4 adds variation)
```

**What this does:** implements exactly the strategy you specified — empty until the first
attacker, then a one-shot full load that never refreshes.
**How it talks to other files:** `lb.py` constructs it with the cache and a `fetch_fn` that
pulls the catalog from a backend. It only ever touches the snapshot side of the cache.

### 3.4 `admin.py` — manual reset control plane (NEW)

```python
# admin.py
# Control-plane routes: the "security engineer" manually manages the caches and the trap.
from aiohttp import web


def make_admin_routes(cache, classifier=None):
    async def refresh_honeypot(request):
        # Clears the frozen snapshot AND releases all sticky-flagged clients.
        try:
            await cache.clear_snapshot()
            if classifier is not None and hasattr(classifier, "flagged"):
                classifier.flagged.clear()
        except Exception:
            return web.json_response({"error": "cache unavailable"}, status=503)
        return web.json_response({"status": "honeypot snapshot cleared; flags reset"})

    async def clear_live(request):
        # Invalidate the live cache so real users immediately see updated backend data.
        try:
            await cache.clear_live()
        except Exception:
            return web.json_response({"error": "cache unavailable"}, status=503)
        return web.json_response({"status": "live cache cleared"})

    return [
        web.post("/admin/refresh-honeypot", refresh_honeypot),
        web.post("/admin/clear-live", clear_live),
    ]
```

**Why a separate route prefix (`/admin/...`):** it's obviously not part of the data path — a
clean control-plane vs data-plane separation you can point to.

### 3.5 `lb.py` — wire it all together (EDIT)

**(a) New imports:**
```python
from cache import Cache
from honeypot import Honeypot
from admin import make_admin_routes
```

**(b) Module-level objects** (near `strategy` / `classifier`):
```python
cache = Cache(config.REDIS_URL)
session: aiohttp.ClientSession = None  # set on startup; used by fetch + health


async def fetch_products():
    """Pull the catalog from a healthy backend. Used for cache misses AND honeypot warming."""
    healthy = [b for b in backends if b.healthy]
    backend = strategy.choose_backend(healthy)  # raises NoHealthyBackendError if none
    async with session.get(
        f"{backend.url}/products",
        timeout=aiohttp.ClientTimeout(total=config.FORWARD_TIMEOUT),
    ) as resp:
        return await resp.json()


honeypot = Honeypot(cache, fetch_products)


def resolve_client_id(request):
    # X-Client-Id is a DEV/TEST convenience to simulate multiple clients from one machine.
    # In production we rely on the real peer IP.
    return request.headers.get("X-Client-Id") or request.remote
```

**(c) The new `handle`** (replaces the Stage 2 version):
```python
async def handle(request: web.Request) -> web.Response:
    client_id = resolve_client_id(request)

    # --- Stage 2 decision ---
    if classifier.classify(client_id, request) == Verdict.SUSPICIOUS:
        # --- honeypot path: frozen snapshot ---
        try:
            data = await honeypot.serve(config.CACHE_KEY)
        except NoHealthyBackendError:
            return web.json_response({"error": "no healthy backends"}, status=503)
        return web.json_response(data, headers={"X-Served": "honeypot"})

    # --- real-user path: live cache (cache-aside) ---
    try:
        cached = await cache.get_live(config.CACHE_KEY)
    except Exception:
        cached = None  # Redis down -> degrade gracefully, fall through to backend
    if cached is not None:
        return web.json_response(cached, headers={"X-Cache": "HIT"})

    try:
        data = await fetch_products()
    except NoHealthyBackendError:
        return web.json_response({"error": "no healthy backends"}, status=503)
    except Exception:
        return web.json_response({"error": "backend request failed"}, status=502)

    try:
        await cache.set_live(config.CACHE_KEY, data, ttl=config.LIVE_TTL)
    except Exception:
        pass  # Redis down -> still serve the user fresh from the backend
    return web.json_response(data, headers={"X-Cache": "MISS"})
```

**(d) Routes + lifecycle** (replace the catch-all route registration):
```python
def make_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/products", handle)
    app.add_routes(make_admin_routes(cache))
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


async def on_startup(app):
    global session
    session = aiohttp.ClientSession()
    await check_all(session)                       # accurate health before serving
    app["health_task"] = asyncio.create_task(health_check_loop(session))


async def on_cleanup(app):
    app["health_task"].cancel()
    await session.close()
    await cache.close()
```
> Update `check_all` / `health_check_loop` / `check_backend` to use the module-level `session`
> instead of a passed-in one (or keep passing it — just be consistent).

### 3.6 `attack.py` — let it impersonate a client (EDIT)

Add an optional 3rd arg so the attacker has its own `X-Client-Id`:
```python
# usage: python attack.py 50 http://localhost:8000/products attacker
client_id = sys.argv[3] if len(sys.argv) > 3 else None
headers = {"X-Client-Id": client_id} if client_id else {}
# ...inside hit(): async with session.get(url, headers=headers) as r:
```

### 3.7 Sticky trap + runtime data updates (answers the "update" test)

These deltas make a flagged attacker stay trapped, and let you change the live data at runtime
so you can prove **real users see the new data while the attacker stays frozen**.

**(a) Make flagging sticky — edit `RateBasedClassifier` in `classifier.py`:**
```python
class RateBasedClassifier(ClientClassifier):
    def __init__(self, limiter, sticky=True):
        self.limiter = limiter
        self.sticky = sticky
        self.flagged = set()                 # client_ids permanently trapped (until reset)

    def classify(self, client_id, request):
        if self.sticky and client_id in self.flagged:
            return Verdict.SUSPICIOUS         # already caught -> stays in the dead end
        if self.limiter.allow(client_id):
            return Verdict.NORMAL
        if self.sticky:
            self.flagged.add(client_id)       # first breach -> trap permanently
        return Verdict.SUSPICIOUS
```

**(b) Turn sticky on and give the admin routes the classifier — edit `lb.py`:**
```python
classifier = RateBasedClassifier(limiter, sticky=True)   # once flagged, stays trapped
# ...
app.add_routes(make_admin_routes(cache, classifier))     # admin reset also releases flags
```

**(c) Let a backend update its catalog at runtime — add this route in `backend.py`:**
```python
@routes.put("/products")
async def update_products(request):
    global PRODUCTS
    body = await request.json()
    PRODUCTS = body.get("products", PRODUCTS)
    return web.json_response({"status": "updated", "served_by": port})
```

**(d) A helper to push new data to all backends — `update.py` (NEW):**
```python
# update.py  --  usage: python update.py 99.99
# Pushes a new product catalog (with the given Keyboard price) to ALL backends, so that
# whichever backend the live cache fetches from returns the updated data.
import asyncio
import sys
import aiohttp

PORTS = [8001, 8002, 8003]


async def main(price: float) -> None:
    products = [
        {"id": 1, "name": "Keyboard", "price": price},
        {"id": 2, "name": "Mouse", "price": 19.99},
        {"id": 3, "name": "Monitor", "price": 199.99},
    ]
    async with aiohttp.ClientSession() as s:
        for p in PORTS:
            async with s.put(f"http://localhost:{p}/products", json={"products": products}) as r:
                print(f"backend {p}:", (await r.json())["status"])


if __name__ == "__main__":
    price = float(sys.argv[1]) if len(sys.argv) > 1 else 49.99
    asyncio.run(main(price))
```

> **Why update *all* backends:** the live cache fetches from whichever backend round-robin
> picks, so all three must carry the new data for the real-user view to be consistent.
> **Why the honeypot ignores all this:** the snapshot was frozen with `warm_snapshot` (no
> expiry) and is never re-fetched — updating backends and clearing the live cache don't touch
> it. The attacker stays on the old data until you manually `POST /admin/refresh-honeypot`.

---

## 4. Run it

```powershell
# Redis already running (section 2)
python backend.py --port 8001   # terminal 1
python backend.py --port 8002   # terminal 2
python backend.py --port 8003   # terminal 3
python lb.py                    # terminal 4
```

---

## 5. Manual verification

### Check A — real users are cached (backends shielded)
```powershell
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products
```
- [ ] First response header shows `X-Cache: MISS`, the second `X-Cache: HIT`.
- [ ] Backend terminals log the request only on the MISS, not the HIT — the cache absorbed the
      second read.

### Check B — live cache refreshes after TTL
(Set `LIVE_TTL = 10` temporarily to test faster.)
```powershell
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products   # MISS
Start-Sleep -Seconds 11
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products   # MISS again (expired)
```
- [ ] After the TTL elapses, the next request is a MISS and re-fetches from a backend — proving
      the live cache stays fresh-ish.

### Check C — the honeypot trap (⭐ the money shot)
```powershell
# 1. A real user sees the live site:
curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products

# 2. An attacker hammers and gets flagged, then trapped:
python attack.py 60 http://localhost:8000/products attacker
curl.exe -s -i -H "X-Client-Id: attacker" http://localhost:8000/products
```
- [ ] The attacker's response carries `X-Served: honeypot` and returns the frozen snapshot.
- [ ] **Meanwhile** `realuser` still gets normal `X-Cache: HIT/MISS` responses — a *different*
      client is completely unaffected. This is the headline: attacker trapped, real users fine.

### Check D — the snapshot really is frozen
1. Edit `PRODUCTS` in a backend (change a price) and restart that backend.
2. Real user (after TTL) sees the new price; **the attacker keeps seeing the old frozen copy.**
- [ ] Attacker's response does not change even as the real data changes — it's a dead end.

### Check E — manual reset
```powershell
curl.exe -s -X POST http://localhost:8000/admin/refresh-honeypot
```
- [ ] Returns `{"status": "honeypot snapshot cleared; flags reset"}`. The next flagged request
      re-warms the snapshot with current data (lazy-trigger fires again), and any sticky-flagged
      clients are released.

### Check F — real user sees updated data, attacker stays frozen (⭐ the "update" test)
This is the full sequence you asked about — one machine, two simulated clients.
```powershell
# 1. Real user sees the current price (say Keyboard = 49.99)
curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products

# 2. Attacker gets flagged and trapped (sticky), warming the frozen snapshot at 49.99
python attack.py 60 http://localhost:8000/products attacker
curl.exe -s -i -H "X-Client-Id: attacker" http://localhost:8000/products   # X-Served: honeypot, 49.99

# 3. UPDATE the catalog on all backends (new Keyboard price = 99.99)
python update.py 99.99

# 4. Bust the live cache so the real user sees it immediately (instead of waiting for TTL)
curl.exe -s -X POST http://localhost:8000/admin/clear-live

# 5. Real user checks again -> NEW data
curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products       # price 99.99  ✅

# 6. Attacker checks again -> STILL the old frozen data
curl.exe -s -i -H "X-Client-Id: attacker" http://localhost:8000/products    # X-Served: honeypot, 49.99  ✅
```
- [ ] Step 5: the real user gets the **updated** price (99.99).
- [ ] Step 6: the attacker still gets the **old** price (49.99) from the frozen snapshot.
- [ ] (Optional) `POST /admin/refresh-honeypot` then re-check the attacker — it's released and
      its snapshot re-warms at the *current* price (99.99), proving the manual reset works.

> Without `python update.py`, you have no way to change the backend data at runtime, so this
> test is impossible — that's exactly why the runtime update route + helper were added.

---

## 6. Edge cases this stage must handle

| Edge case | How it's handled | How to test |
|-----------|------------------|-------------|
| **Snapshot not yet warmed** when the first attacker hits | Lazy-trigger: `honeypot.serve` detects an empty snapshot and eagerly fills it before serving. | Check C — the very first flagged request still returns data. |
| **Redis down** | Every cache call is wrapped in try/except; the real-user path degrades to hitting a backend directly instead of 500-ing the proxy. Admin route returns 503. | Stop Redis, hit `/products` — you still get data (uncached). |
| **Cache stampede / thundering herd** | When the TTL expires, many concurrent misses can all hit a backend at once. v3 accepts this; note it. Improvement: a single-flight `asyncio.Lock` per key so only one miss refetches. | Fire many concurrent requests right after TTL expiry; watch backend load spike. |
| **Two-cache contamination** | Separate key prefixes (`live:` vs `honeypot:`); live always uses `EX`, snapshot never does. The ∞-TTL logic can't touch real users. | Confirm `live:products` has a TTL in `redis-cli ttl live:products` and `honeypot:products` returns `-1` (no expiry). |
| **Sticky vs recoverable classification** | **Sticky is ON by default** (section 3.7): once flagged, a client stays trapped until `POST /admin/refresh-honeypot` releases it. This makes the trap permanent and the demo reproducible. Set `sticky=False` to restore TokenBucket's natural auto-recovery (flagged client returns to NORMAL once its bucket refills). | With sticky on: attack as `attacker`, wait, re-check — still honeypot. With `sticky=False`: it returns to the live path after refill. |
| **Stale live data after a backend update** | The live cache holds old data until its TTL expires. Use `POST /admin/clear-live` to invalidate immediately, or wait `LIVE_TTL`. The honeypot snapshot is unaffected either way. | Check F steps 3-6. |
| **Identical-response tell** (known limitation) | Snapshot responses are byte-identical; a sharp attacker could notice. Deferred to v4 (synthetic timestamps + latency jitter). | N/A — documented limitation. |

---

## 7. What you learned / what's next

**Concepts covered in Stage 3:** the cache-aside pattern, finite-TTL freshness vs frozen
snapshots, why two physically separate caches are needed, lazy-trigger + eager-fill (cache
warming), control-plane vs data-plane separation, graceful degradation when the cache is down,
cache stampede, and deception as a defense (trap vs block).

**Next stage (v4) — the depth:** replace rate-only detection with **behavioral / JA3
fingerprinting** behind the existing `ClientClassifier` interface (routing code untouched), and
add **honeypot realism** — synthetic `served_at` timestamps and small latency jitter so the
frozen snapshot looks "live" and resists fingerprinting. Note the architectural implication:
JA3 reads the TLS handshake, so the LB must terminate TLS to use it.

---

## 8. Where the project stands after Stage 3

This is a **complete, demoable system** — the recommended stopping point for placements if time
is tight. You can show, on one machine: a real user browsing a fast cached catalog while an
attacker is silently trapped in a frozen dead end, plus a one-command admin reset. A clean v3
with that demo + a complete DECISIONS.md beats an unfinished v4.

---

## 9. Optional: in-memory fallback (only if Redis is truly unavailable)

Same interface as `Cache`, so `lb.py` doesn't change — just construct this instead. You lose
the Redis learning, native TTL, persistence, and cross-process sharing, so prefer real Redis.

```python
# cache_memory.py
import time


class InMemoryCache:
    def __init__(self) -> None:
        self._live = {}      # key -> (value, expires_at)
        self._snapshot = {}  # key -> value (no expiry)

    async def get_live(self, key):
        item = self._live.get(key)
        if not item:
            return None
        value, expires_at = item
        if time.time() > expires_at:
            self._live.pop(key, None)
            return None
        return value

    async def set_live(self, key, value, ttl):
        self._live[key] = (value, time.time() + ttl)

    async def get_snapshot(self, key):
        return self._snapshot.get(key)

    async def warm_snapshot(self, key, value):
        self._snapshot[key] = value

    async def clear_snapshot(self):
        self._snapshot.clear()

    async def close(self):
        pass
```
