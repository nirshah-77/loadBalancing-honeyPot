# STAGE 3.5 GUIDE — In-Memory DB as Single Source of Truth + Write-Through

> **Goal of this guide:** replace the per-backend hardcoded data (and the `update.py` fan-out
> hack) with **one shared in-memory database service**. Backends become **stateless readers**
> of it. Writes go through an **admin-only route on the LB** using a **write-through policy**:
> update the DB, then invalidate the live cache so the next read repopulates fresh. The
> **honeypot snapshot stays frozen** through all of this.
>
> Prereq: [STAGE_3_GUIDE.md] complete and passing. Builds directly on it. See [DECISIONS.md]
> for *why* (decision 10). **Docker is deferred** — everything runs locally.
>
> **Note on the write-through route:** §3.5 shows it first as a numbered skeleton (the
> whole-list version) for teaching; §3.6 then supersedes it with the **finished** per-item
> implementation (targeted invalidation, hard-error failure policy). Use §3.6 — it's complete.

---

## 1. What changes (and what stays the same)

**Stays exactly the same:** the live cache (cache-aside), the honeypot, sticky classification,
rate limiting, health checks, round-robin. Most reads are still served straight from the live
cache and never touch anything downstream.

**Changes:** what sits at the *bottom* of the read path as the source of truth.

```
   BEFORE (Stage 3):  LB ─► live cache ─►(miss)─► backend (its own hardcoded dict)

   AFTER (Stage 3.5): LB ─► live cache ─►(miss)─► backend ─► DB SERVICE  (one shared store)
```

Full topology:
```
        WRITE (operator)                                READ
  PUT /admin/products                            GET /products
        │                                              │
        ▼                                              ▼
  ┌─────────────────── LOAD BALANCER :8000 ───────────────────┐
  │  write-through:                          classify ─► live  │
  │   1. PUT to DB service                   cache (Redis)     │
  │   2. invalidate live cache                 │ hit ─► return │
  │   3. leave honeypot frozen                 │ miss          │
  └────────────────────────┬───────────────────┼──────────────┘
                            │                    ▼
                            │             backend (round-robin)   ◄─ LB still balances + health-checks
                            │                    │
                            ▼                    ▼
                     DB SERVICE :9000  ◄─────────┘  (backend reads from DB on each call)
                  (in-memory dict = single source of truth)
```

Why keep backends in the read path: the LB still load-balances and health-checks across them
(the whole point of Stages 1-2), and the backends represent the "application tier" that, in a
real system, would hold business logic/auth between the DB and the response.

---

## 2. New port

| Component | Port |
|-----------|------|
| DB service | **9000** |
| (unchanged) LB 8000, backends 8001-8003, Redis 6379 | |

---

## 3. The files

New: `db.py`. Edited: `backend.py` (becomes a reader), `config.py`, `admin.py` (add write
route), `lb.py` (DB write helper + wire admin). Retired: `update.py` and the backend's
`PUT /products` (no longer needed — there's one source of truth now).

### 3.1 `config.py` — add the DB address

```python
# --- Stage 3.5: shared database ---
DB_URL = os.environ.get("DB_URL", "http://localhost:9000")
DB_TIMEOUT = 3   # seconds for a backend (or the LB) to reach the DB
```

### 3.2 `db.py` — the single source of truth (NEW)

```python
# db.py
# Dedicated in-memory "database" service. The ONE place canonical data lives.
# Backends read from it; the LB's admin write route writes to it.
import argparse
from aiohttp import web

# The canonical store — a plain dict held in this one process.
DATA = {
    "products": [
        {"id": 1, "name": "Keyboard", "price": 49.99},
        {"id": 2, "name": "Mouse", "price": 19.99},
        {"id": 3, "name": "Monitor", "price": 199.99},
    ]
}


def make_app() -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/products")
    async def get_products(request):
        return web.json_response({"products": DATA["products"]})

    @routes.put("/products")
    async def put_products(request):
        body = await request.json()
        DATA["products"] = body.get("products", DATA["products"])
        return web.json_response({"status": "db updated", "products": DATA["products"]})

    app = web.Application()
    app.add_routes(routes)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    web.run_app(make_app(), host="0.0.0.0", port=args.port)
```

**What this does:** holds the data in one place; serves reads and accepts writes.
**How it talks to other files:** backends `GET` it on a cache miss; the LB's write-through
route `PUT`s it. It knows nothing about caches, the LB, or the honeypot.

### 3.3 `backend.py` — now a stateless reader (EDIT)

Remove the hardcoded `PRODUCTS` and the Stage-3 `PUT /products` route. The backend now fetches
from the DB on each call. It still stamps `served_by` so you can see the LB balancing.

```python
# backend.py  (Stage 3.5 version)
import argparse
import aiohttp
from aiohttp import web

import config


def make_app(port: int) -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/products")
    async def products(request):
        session = request.app["session"]
        async with session.get(
            f"{config.DB_URL}/products",
            timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
        ) as resp:
            data = await resp.json()
        # served_by proves which backend the LB picked; products come from the shared DB.
        return web.json_response({"served_by": port, "products": data["products"]})

    @routes.get("/health")
    async def health(request):
        return web.json_response({"status": "ok"})

    async def on_startup(app):
        app["session"] = aiohttp.ClientSession()

    async def on_cleanup(app):
        await app["session"].close()

    app = web.Application()
    app.add_routes(routes)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    web.run_app(make_app(args.port), host="0.0.0.0", port=args.port)
```

**Key consequence:** there's now exactly **one** copy of the data. Killing/restarting a backend
loses nothing; you never fan out updates to every backend again.

### 3.4 `lb.py` — DB write helper + read path (mostly unchanged) (EDIT)

**The read path needs NO change.** `fetch_products()` still round-robins to a backend; the
backend now reads the DB internally. That's the whole elegance — the LB→backend hop is intact.

Add a small helper the admin write route will use to write to the DB:
```python
async def write_products_to_db(products):
    """Canonical write: push new products to the DB service. Used by the admin write route."""
    async with session.put(
        f"{config.DB_URL}/products",
        json={"products": products},
        timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
    ) as resp:
        return await resp.json()
```

And pass it (plus the cache) into the admin routes:
```python
app.add_routes(make_admin_routes(cache, classifier, write_db_fn=write_products_to_db))
```

### 3.5 `admin.py` — the write-through route ← WE IMPLEMENT THIS TOGETHER

Add a `PUT /admin/products` route. The body is a **spec**, not finished code — this is the
write-through logic you wanted to build together. Fill in the numbered steps:

```python
def make_admin_routes(cache, classifier=None, write_db_fn=None):
    # ... existing refresh_honeypot and clear_live routes stay ...

    async def update_products(request):
        # ============ WRITE-THROUGH LOGIC (implement together) ============
        # 1. Read the new products from the request body.
        # 2. Write them to the DB (await write_db_fn(products)) -> canonical source updated.
        # 3. Invalidate the live cache (await cache.clear_live()) so the next read is a
        #    miss that repopulates fresh from the DB. (Policy you chose: update-DB-then-invalidate.)
        # 4. DO NOT touch the honeypot snapshot -- it must stay frozen.
        # 5. Decide ordering + failure handling: write DB FIRST, then invalidate. If the
        #    invalidate fails (Redis down), data is correct in the DB but the cache is stale
        #    until TTL -- acceptable, but log/return that.
        # 6. Return a status JSON.
        raise NotImplementedError("write-through: implement steps 1-6")
        # ==================================================================

    routes = [
        web.post("/admin/refresh-honeypot", refresh_honeypot),
        web.post("/admin/clear-live", clear_live),
        web.put("/admin/products", update_products),   # NEW
    ]
    return routes
```

**Why this route is admin-only and not classified:** writes are an operator action, not client
traffic, so they bypass the rate limiter/honeypot (your decision: "through LB, admin-only
route"). Keep it under `/admin/` to stay on the control plane.

**This replaces `POST /admin/clear-live` + `update.py` for the update demo** — a single write
now does both the DB update and the cache invalidation. (`clear-live` can stay as a manual
utility, but you won't need it for the update flow anymore.)

> **⚠ Revised by §3.6.** The whole-list write above wipes the entire live cache on any change.
> Section 3.6 upgrades this to **per-item granularity** so a write only invalidates the changed
> item (+ the list blob). Use the §3.6 versions — they supersede the whole-list `write_db_fn`
> and `PUT /admin/products` route shown in §3.4–§3.5.

---

### 3.6 Per-item cache granularity + targeted invalidation (the invalidation fix)

**Problem this solves:** caching the whole catalog under one key (`live:products`) means *any*
single write forces a full cache wipe, evicting unrelated **hot** items and causing a needless
cache-miss storm + DB load. Fix: cache items **individually** and invalidate only what changed.

**Cache key scheme:**
- `live:product:<id>` → one item (populated by `GET /products/{id}`)
- `live:products` → the full list blob (populated by `GET /products`)

**On a write to item `<id>`:** invalidate `live:product:<id>` **and** `live:products` (the list
blob contains that item, so it must refresh once). Every *other* `live:product:*` entry survives
— the 3 hot items stay hot.

**`cache.py` additions:**
```python
    async def get_item(self, item_id):
        val = await self.r.get(f"live:product:{item_id}")
        return json.loads(val) if val is not None else None

    async def set_item(self, item_id, value, ttl):
        await self.r.set(f"live:product:{item_id}", json.dumps(value), ex=ttl)

    async def invalidate_item(self, item_id):
        # Targeted: drop just this item and the list blob; leave all other items hot.
        await self.r.delete(f"live:product:{item_id}", "live:products")
```

**`db.py` — add per-item routes:**
```python
    @routes.get("/products/{id}")
    async def get_product(request):
        pid = int(request.match_info["id"])
        item = next((p for p in DATA["products"] if p["id"] == pid), None)
        if item is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(item)

    @routes.put("/products/{id}")
    async def put_product(request):
        pid = int(request.match_info["id"])
        patch = await request.json()
        for i, p in enumerate(DATA["products"]):
            if p["id"] == pid:
                DATA["products"][i] = {**p, **patch, "id": pid}
                return web.json_response({"status": "db updated", "product": DATA["products"][i]})
        return web.json_response({"error": "not found"}, status=404)
```

**`backend.py` — add the per-item read** (same proxy pattern as the list read):
```python
    @routes.get("/products/{id}")
    async def product(request):
        session = request.app["session"]
        pid = request.match_info["id"]
        async with session.get(
            f"{config.DB_URL}/products/{pid}",
            timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
        ) as resp:
            return web.json_response(await resp.json(), status=resp.status)
```

**`lb.py` — add a per-item read handler** mirroring the list handler but using
`cache.get_item/set_item` and fetching `/products/{id}` from the chosen backend (the list
handler is unchanged). And switch the write helper to per item:
```python
async def write_item_to_db(item_id, item):
    async with session.put(
        f"{config.DB_URL}/products/{item_id}", json=item,
        timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
    ) as resp:
        return await resp.json()
# wire: app.add_routes(make_admin_routes(cache, classifier, write_db_fn=write_item_to_db))
```

**Revised write-through route (`admin.py`)** — per item, fully implemented. Failure policy:
**hard error** — if cache invalidation fails after the DB write, return `502` so the operator
knows the cache wasn't invalidated and can retry (the DB is already correct; a retry re-writes
the same value and re-invalidates, so it's idempotent).

```python
import logging
from aiohttp import web
from redis.exceptions import RedisError   # cache.py uses redis.asyncio

log = logging.getLogger("admin")

    async def update_product(request):
        item_id = request.match_info["id"]

        # 1. Read the patch from the request body. Reject malformed JSON early.
        try:
            item = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON body"}, status=400)

        # 2. Write to the DB FIRST — the source of truth. If this fails, nothing was
        #    invalidated, so the cache is still coherent with the (unchanged) DB.
        try:
            db_result = await write_db_fn(item_id, item)
        except Exception as e:
            log.error("write-through: DB write failed for item %s: %s", item_id, e)
            return web.json_response(
                {"error": "db write failed", "detail": str(e)}, status=502
            )
        if db_result.get("error"):                      # e.g. DB returned 404 not-found
            return web.json_response(db_result, status=404)

        # 3. Targeted invalidation: drop only live:product:<id> + the live:products list blob.
        #    Other hot items survive. Policy (b): if this fails, the DB is already updated but
        #    the cache is stale -> HARD ERROR so the operator retries.
        try:
            await cache.invalidate_item(item_id)
        except RedisError as e:
            log.error("write-through: invalidation failed for item %s: %s", item_id, e)
            return web.json_response(
                {
                    "error": "cache invalidation failed after DB write",
                    "detail": str(e),
                    "hint": "DB is updated; retry this request to re-invalidate the cache",
                    "item_id": item_id,
                },
                status=502,
            )

        # 4. Honeypot snapshot is never touched here — it stays frozen by design.
        # 5. Success.
        return web.json_response({"status": "updated", "product": db_result.get("product")})

    # route: web.put("/admin/products/{id}", update_product)
```

**Why DB-first + hard-error is coherent:**
- If **step 2 (DB)** fails → nothing invalidated, cache still matches the old DB value → consistent, just no change applied. Operator retries.
- If **step 3 (invalidate)** fails → DB has the new value but the cache still serves the old one until TTL. Returning `502` makes that visible instead of silently lying that the write "succeeded." Because the DB write is idempotent (same `{id: patch}` produces the same row), the operator just retries the exact same request — the second DB write is a harmless no-op and the invalidation runs again.
- We never invalidate *before* the DB write, which would let a concurrent read repopulate the cache with stale data.

> The honeypot is unaffected by granularity — it's still a single whole-catalog frozen snapshot,
> reset only via `refresh-honeypot`.

---

## 4. Run it

```powershell
# Redis already running (Stage 3, section 2)
python db.py --port 9000          # terminal 0  (NEW: the database)
python backend.py --port 8001     # terminal 1  (now a reader)
python backend.py --port 8002     # terminal 2
python backend.py --port 8003     # terminal 3
python lb.py                      # terminal 4
```

---

## 5. Manual verification

### Check A — reads still work, served from cache, data comes from the DB
```powershell
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products
```
- [ ] First = `X-Cache: MISS`, second = `X-Cache: HIT`.
- [ ] On the MISS, a *backend* terminal logs a request, and the *DB* terminal logs a read —
      proving the LB → backend → DB chain. On the HIT, neither is touched.

### Check B — one source of truth (no per-backend divergence)
```powershell
# Hit several times; served_by rotates across backends but products are identical every time.
for ($i=0; $i -lt 6; $i++) { curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products }
```
- [ ] `served_by` rotates 8001/8002/8003 but the product data is always the same — because all
      backends read the same DB. (Contrast Stage 3, where you had to update each backend.)

### Check C — per-item write-through (after you implement section 3.6)
```powershell
# 1. Current data:
curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products/1       # price 49.99

# 2. Write ONE item through the LB admin route (targeted PUT, new price):
curl.exe -s -X PUT http://localhost:8000/admin/products/1 -H "Content-Type: application/json" -d "{\"price\":99.99}"

# 3. Real user reads again -> NEW data immediately (item + list invalidated):
curl.exe -s -H "X-Client-Id: realuser" http://localhost:8000/products/1       # price 99.99  ✅
```
- [ ] Step 3 shows the new price with **no** `clear-live` call and **no** `update.py` — the
      write-through did the DB update + targeted cache invalidation in one operation.

### Check D — attacker still frozen through a write
```powershell
python attack.py 60 http://localhost:8000/products attacker                   # trap attacker (snapshot warms)
curl.exe -s -i -H "X-Client-Id: attacker" http://localhost:8000/products      # honeypot, current price
# now write a new price via /admin/products/1, then:
curl.exe -s -i -H "X-Client-Id: attacker" http://localhost:8000/products      # STILL old frozen price ✅
```
- [ ] The write updates the DB and the live cache, but the attacker keeps the frozen snapshot —
      confirming the honeypot is untouched by writes.

### Check E — targeted invalidation keeps hot items warm
```powershell
# 1. Warm items 1, 2, 3 individually (each becomes its own live:product:<id> key):
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/1    # MISS, then warm
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/2    # MISS, then warm
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/3    # MISS, then warm
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/1    # HIT (proves it's cached)

# 2. Update a DIFFERENT item (item 4 — or item 1 if you only have 3):
curl.exe -s -X PUT http://localhost:8000/admin/products/4 -H "Content-Type: application/json" -d "{\"price\":12.34}"

# 3. Re-read the untouched hot items -> STILL HIT; only the written item went cold:
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/2    # HIT ✅ (survived)
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/3    # HIT ✅ (survived)
curl.exe -s -i -H "X-Client-Id: realuser" http://localhost:8000/products/4    # MISS, then fresh value
```
- [ ] Items 2 and 3 stay `X-Cache: HIT` across the write — proof that invalidating item 4 did
      **not** wipe unrelated hot items (the whole point of the §3.6 fix). Only `live:product:4`
      and the `live:products` list blob went cold.

---

## 6. Edge cases this stage must handle

| Edge case | How to handle / what to watch | How to test |
|-----------|-------------------------------|-------------|
| **DB service down** | Backends can't read → their `/products` call fails → LB returns 502 on a miss. But live-cache HITs still succeed (cache shields even a DB outage for cached keys). Decide whether to surface 503. | Stop `db.py`, request an uncached key → error; a cached key → still served. |
| **Write order / partial failure** | Write DB **first**, then invalidate cache. If invalidation fails (Redis down), the DB is correct but the cache is stale until TTL — policy **(b) hard error**: return `502` so the operator retries (the DB write is idempotent, so retrying is safe). Never invalidate before the DB write succeeds (would repopulate stale data). | §3.6 `update_product`; simulate by stopping Redis, then `PUT /admin/products/1` → expect `502` with the "retry" hint. |
| **Concurrent writes** | The DB is a single asyncio process; a dict replacement is effectively atomic between awaits. Fine for this project; note that a real DB needs transactions. | Fire two writes; last-writer-wins, no corruption. |
| **Honeypot refreshed by a write (BUG to avoid)** | The write-through must touch only DB + live cache, never the snapshot. | Check D. |
| **Backend per-call DB latency** | Every cache miss now adds an extra hop (backend→DB). The live cache makes this rare, which is the point. | Observe DB logs only fire on misses. |

---

## 7. What you learned / what's next

**Concepts covered in Stage 3.5:** separating a data tier from the app tier, single source of
truth vs duplicated state, stateless application servers, the **write-through-then-invalidate**
caching pattern and why write order + failure handling matter, and keeping a cache (and a
honeypot) coherent across writes.

**Next stage (v4) — the depth:** behavioral / JA3 detection behind the existing
`ClientClassifier` interface, and honeypot realism (synthetic timestamps + latency jitter).
JA3 reads the TLS handshake, so the LB must terminate TLS — plan for that.

> **Status:** the write-through route is now **fully implemented** in §3.6 (per-item, targeted
> invalidation, **hard-error** failure policy). The §3.5 whole-list version remains only as the
> superseded reference. Run Check C, D, and E to verify.
