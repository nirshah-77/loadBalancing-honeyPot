# Stage 3 Implementation Steps: Redis Cache & Honeypot Deception

This document outlines the step-by-step instructions to implement **Stage 3** of the Smart Load Balancer project.

---

## Step 1: Run Redis & Install Dependencies
1. **Choose and start a Redis Instance**:
   * **Option A (Memurai - Windows)**: Download from `memurai.com` and run it (default port `6379`).
   * **Option B (WSL2 Redis)**: Run `sudo service redis-server start` inside your WSL2 environment.
   * **Option C (Redis Cloud)**: Create a free database on `redis.com` and get the connection string.
2. **Install the Redis client for Python**:
   Run the following command in your virtual environment:
   ```powershell
   pip install redis
   ```
3. **Update requirements**:
   Add `redis>=5` to [requirements.txt](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/requirements.txt).

---

## Step 2: Update Configuration Settings
Open [config.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/config.py) and append the cache configuration constants:
```python
# --- Stage 3: caching + honeypot ---
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
LIVE_TTL = 30          # seconds the real-user cache stays fresh (lower to 10 for faster testing)
CACHE_KEY = "products" # single logical key for the catalog
```

---

## Step 3: Create the Redis Cache Wrapper
Create a new file [cache.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/cache.py) with the following structure to handle two distinct logical cache pools (live and honeypot):
```python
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
        await self.r.set(f"live:{key}", json.dumps(value), ex=ttl)  # Finite TTL

    async def clear_live(self) -> None:
        keys = await self.r.keys("live:*")
        if keys:
            await self.r.delete(*keys)

    # --- honeypot snapshot (attackers) ---
    async def get_snapshot(self, key: str):
        val = await self.r.get(f"honeypot:{key}")
        return json.loads(val) if val is not None else None

    async def warm_snapshot(self, key: str, value) -> None:
        await self.r.set(f"honeypot:{key}", json.dumps(value))  # Infinite TTL / Frozen

    async def clear_snapshot(self) -> None:
        keys = await self.r.keys("honeypot:*")
        if keys:
            await self.r.delete(*keys)

    async def close(self) -> None:
        await self.r.aclose()
```

---

## Step 4: Create the Honeypot Handler
Create [honeypot.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/honeypot.py) to implement the "lazy-trigger + eager-fill" deception logic:
```python
class Honeypot:
    def __init__(self, cache, fetch_fn) -> None:
        self.cache = cache
        self.fetch_fn = fetch_fn  # async callable that pulls full dataset to freeze

    async def serve(self, key: str):
        snapshot = await self.cache.get_snapshot(key)
        if snapshot is None:
            # First malicious request triggers the eager-fill logic
            data = await self.fetch_fn()
            await self.cache.warm_snapshot(key, data)
            snapshot = data
        return snapshot  # Serves the frozen snapshot indefinitely
```

---

## Step 5: Implement Admin Control Plane
Create [admin.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/admin.py) to handle admin-triggered Cache Invalidation and Flag Reset operations:
```python
from aiohttp import web

def make_admin_routes(cache, classifier=None):
    async def refresh_honeypot(request):
        # Clears frozen snapshot and releases sticky-flagged client IDs
        try:
            await cache.clear_snapshot()
            if classifier is not None and hasattr(classifier, "flagged"):
                classifier.flagged.clear()
        except Exception:
            return web.json_response({"error": "cache unavailable"}, status=503)
        return web.json_response({"status": "honeypot snapshot cleared; flags reset"})

    async def clear_live(request):
        # Clears live cache so real users immediately query backends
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

---

## Step 6: Make Attacker Flags Sticky
Open [classifier.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/classifier.py) and modify `RateBasedClassifier` to ensure a client remains trapped in the honeypot once flagged:
```python
class RateBasedClassifier(ClientClassifier):
    def __init__(self, limiter, sticky=True):
        self.limiter = limiter
        self.sticky = sticky
        self.flagged = set()  # client_ids permanently trapped until reset

    def classify(self, client_id, request):
        if self.sticky and client_id in self.flagged:
            return Verdict.SUSPICIOUS  # Alredy caught -> stays trapped
        if self.limiter.allow(client_id):
            return Verdict.NORMAL
        if self.sticky:
            self.flagged.add(client_id)  # First breach -> trap permanently
        return Verdict.SUSPICIOUS
```

---

## Step 7: Update Backends to Allow Catalog Mutation
Open [backend.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/backend.py) and add a `PUT /products` route so the catalog can be updated dynamically at runtime for testing:
```python
# Insert this route under the existing routes:
@routes.put("/products")
async def update_products(request):
    global PRODUCTS
    body = await request.json()
    PRODUCTS = body.get("products", PRODUCTS)
    return web.json_response({"status": "updated", "served_by": port})
```

Create a new file [update.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/update.py) to easily broadcast updates to all backends:
```python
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

---

## Step 8: Wire Everything into the Load Balancer
Open [lb.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/lb.py) and update it to route traffic through either the **Live Cache** or the **Honeypot Snapshot**:

1. **Add new imports**:
   ```python
   from cache import Cache
   from honeypot import Honeypot
   from admin import make_admin_routes
   ```
2. **Define module-level cache and fetch helpers**:
   ```python
   cache = Cache(config.REDIS_URL)
   session: aiohttp.ClientSession = None  # Instantiated on startup

   async def fetch_products():
       """Fetches product catalog from a healthy backend."""
       healthy = [b for b in backends if b.healthy]
       backend = strategy.choose_backend(healthy)  # Chooses via strategy
       async with session.get(
           f"{backend.url}/products",
           timeout=aiohttp.ClientTimeout(total=config.FORWARD_TIMEOUT),
       ) as resp:
           return await resp.json()

   honeypot = Honeypot(cache, fetch_products)

   def resolve_client_id(request):
       # Allows X-Client-Id header override for testing multiple clients
       return request.headers.get("X-Client-Id") or request.remote
   ```
3. **Update the classifier instantiation**:
   ```python
   classifier = RateBasedClassifier(limiter, sticky=True)
   ```
4. **Rewrite `handle` function**:
   ```python
   async def handle(request: web.Request) -> web.Response:
       client_id = resolve_client_id(request)

       # --- Traffic Routing Fork ---
       if classifier.classify(client_id, request) == Verdict.SUSPICIOUS:
           # Attacker path: serve frozen honeypot snapshot
           try:
               data = await honeypot.serve(config.CACHE_KEY)
           except NoHealthyBackendError:
               return web.json_response({"error": "no healthy backends"}, status=503)
           return web.json_response(data, headers={"X-Served": "honeypot"})

       # Normal user path: live cache (cache-aside)
       try:
           cached = await cache.get_live(config.CACHE_KEY)
       except Exception:
           cached = None  # Redis outage: gracefully fall through to backend
       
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
           pass  # Redis outage: serve the fresh data directly
           
       return web.json_response(data, headers={"X-Cache": "MISS"})
   ```
5. **Update routes mapping and application lifecycle**:
   ```python
   def make_app() -> web.Application:
       app = web.Application()
       app.router.add_get("/products", handle)  # Specialized catalog endpoint
       app.add_routes(make_admin_routes(cache, classifier))
       app.on_startup.append(on_startup)
       app.on_cleanup.append(on_cleanup)
       return app

   async def on_startup(app):
       global session
       session = aiohttp.ClientSession()
       await check_all(session)
       app["health_task"] = asyncio.create_task(health_check_loop(session))

   async def on_cleanup(app):
       app["health_task"].cancel()
       await session.close()
       await cache.close()
   ```

---

## Step 9: Update Test Attacker script
Open [attack.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement Prep/LoadBalancer_HoneyPot/attack.py) and allow configuring `X-Client-Id` via command line arguments for local testing:
```python
# Accept an optional 3rd argument for client simulation
client_id = sys.argv[3] if len(sys.argv) > 3 else None
headers = {"X-Client-Id": client_id} if client_id else {}

# Inside the hit() function, pass the headers:
async with session.get(url, headers=headers) as r:
```

---

## Step 10: Run and Verify
1. **Start all servers**:
   ```powershell
   python backend.py --port 8001
   python backend.py --port 8002
   python backend.py --port 8003
   python lb.py
   ```
2. **Verify Normal Caching**:
   Run `curl.exe -s -i -H "X-Client-Id: user1" http://localhost:8000/products` twice. The first response should have header `X-Cache: MISS` and hit the backends. The second should have `X-Cache: HIT` and not hit the backends.
3. **Verify Honeypot Trigger & Freeze**:
   * Flag an IP using `python attack.py 60 http://localhost:8000/products attacker`.
   * Check the attacker view: `curl.exe -s -i -H "X-Client-Id: attacker" http://localhost:8000/products`. It must show `X-Served: honeypot`.
   * Update the backend prices via `python update.py 99.99` and run `curl.exe -s -X POST http://localhost:8000/admin/clear-live` (clear live cache).
   * Verify normal user gets the new `99.99` price.
   * Verify attacker still sees the original `49.99` price.
