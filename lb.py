# lb.py
# The load balancer: an asyncio HTTP server that forwards requests to backends,
# plus a background loop that health-checks backends concurrently.
import asyncio
import aiohttp
from aiohttp import web

import config
from strategy import Backend, RoundRobin, NoHealthyBackendError
from ratelimiter import FixedWindow, TokenBucket
from classifier import BehavioralClassifier, Verdict
from cache import Cache
from honeypot import Honeypot
from admin import make_admin_routes


# Shared state: the runtime backend objects and the chosen strategy.
backends = [Backend(host=h, port=p) for h, p in config.BACKENDS]
strategy = RoundRobin()   # <-- swap this one line in v2 to LeastConnections()

# Stage 2: build the limiter, wrap it in the classifier.
limiter = FixedWindow(config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW)
# To swap algorithms later, change ONLY this line:
# limiter = TokenBucket(config.BUCKET_CAPACITY, config.BUCKET_REFILL_RATE)
classifier = BehavioralClassifier(limiter, sticky=True)

# Stage 3: Caching & Honeypot setup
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


async def fetch_product(item_id: str):
    """Pull an individual product from a healthy backend. Returns status and payload."""
    healthy = [b for b in backends if b.healthy]
    backend = strategy.choose_backend(healthy)  # raises NoHealthyBackendError if none
    async with session.get(
        f"{backend.url}/products/{item_id}",
        timeout=aiohttp.ClientTimeout(total=config.FORWARD_TIMEOUT),
    ) as resp:
        return resp.status, await resp.json()


honeypot = Honeypot(cache, fetch_products)


def resolve_client_id(request):
    # X-Client-Id is a DEV/TEST convenience to simulate multiple clients from one machine.
    # In production we rely on the real peer IP.
    return request.headers.get("X-Client-Id") or request.remote


async def check_backend(session: aiohttp.ClientSession, b: Backend) -> None:
    try:
        async with session.get(
            f"{b.url}/health",
            timeout=aiohttp.ClientTimeout(total=config.HEALTH_TIMEOUT),
        ) as resp:
            ok = resp.status == 200
    except Exception:
        ok = False

    if ok:
        b.fails = 0
        b.successes += 1
        if b.successes >= config.RECOVER_THRESHOLD:
            b.healthy = True
    else:
        b.successes = 0
        b.fails += 1
        if b.fails >= config.FAIL_THRESHOLD:
            b.healthy = False


async def check_all(session: aiohttp.ClientSession) -> None:
    # Check every backend concurrently, not one after another.
    await asyncio.gather(*(check_backend(session, b) for b in backends))


async def health_check_loop(session: aiohttp.ClientSession) -> None:
    while True:
        await asyncio.sleep(config.HEALTH_INTERVAL)
        await check_all(session)


async def handle(request: web.Request) -> web.Response:
    client_id = resolve_client_id(request)

    # --- Stage 2 decision ---
    if classifier.classify(client_id, request) == Verdict.SUSPICIOUS:
        # --- honeypot path: frozen snapshot ---
        try:
            data = await honeypot.serve(config.CACHE_KEY)
        except NoHealthyBackendError:
            return web.json_response({"error": "no healthy backends"}, status=503)
        except Exception:
            # Redis is down -> degrade gracefully: fetch catalog directly from backend
            try:
                data = await fetch_products()
            except NoHealthyBackendError:
                return web.json_response({"error": "no healthy backends"}, status=503)
            except Exception:
                return web.json_response({"error": "backend request failed"}, status=502)
        return web.json_response(data, headers={"X-Served": "honeypot"})

    # NEW: only /products is a real endpoint. A NORMAL client on any other path = harmless 404.
    if request.path != "/products":
        return web.json_response({"error": "not found"}, status=404)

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


async def handle_item(request: web.Request) -> web.Response:
    client_id = resolve_client_id(request)
    item_id = request.match_info["id"]

    # --- Stage 2 decision ---
    if classifier.classify(client_id, request) == Verdict.SUSPICIOUS:
        # --- honeypot path: frozen snapshot ---
        try:
            data = await honeypot.serve(config.CACHE_KEY)
        except NoHealthyBackendError:
            return web.json_response({"error": "no healthy backends"}, status=503)
        except Exception:
            # Redis is down -> degrade gracefully: fetch from backend directly
            try:
                status, data = await fetch_product(item_id)
                if status != 200:
                    return web.json_response(data, status=status, headers={"X-Served": "honeypot"})
                return web.json_response(data, headers={"X-Served": "honeypot"})
            except NoHealthyBackendError:
                return web.json_response({"error": "no healthy backends"}, status=503)
            except Exception:
                return web.json_response({"error": "backend request failed"}, status=502)

        # Serve the product from the loaded frozen snapshot
        products = data.get("products", []) if isinstance(data, dict) else []
        try:
            pid = int(item_id)
            item = next((p for p in products if p["id"] == pid), None)
            if item is None:
                return web.json_response({"error": "not found"}, status=404, headers={"X-Served": "honeypot"})
            return web.json_response(item, headers={"X-Served": "honeypot"})
        except ValueError:
            return web.json_response({"error": "invalid product id format"}, status=400, headers={"X-Served": "honeypot"})

    # --- real-user path: live cache (cache-aside) ---
    try:
        cached = await cache.get_item(item_id)
    except Exception:
        cached = None  # Redis down -> degrade gracefully, fall through to backend
    if cached is not None:
        return web.json_response(cached, headers={"X-Cache": "HIT"})

    try:
        status, data = await fetch_product(item_id)
        if status != 200:
            return web.json_response(data, status=status)
    except NoHealthyBackendError:
        return web.json_response({"error": "no healthy backends"}, status=503)
    except Exception:
        return web.json_response({"error": "backend request failed"}, status=502)

    try:
        await cache.set_item(item_id, data, ttl=config.LIVE_TTL)
    except Exception:
        pass  # Redis down -> still serve the user fresh from the backend
    return web.json_response(data, headers={"X-Cache": "MISS"})


async def on_startup(app: web.Application) -> None:
    global session
    session = aiohttp.ClientSession()
    app["session"] = session
    await check_all(session)  # one accurate pass BEFORE we start serving
    app["health_task"] = asyncio.create_task(health_check_loop(session))


async def on_cleanup(app: web.Application) -> None:
    app["health_task"].cancel()
    await session.close()
    await cache.close()


async def write_item_to_db(item_id, item):
    """Canonical write: push a single product update to the DB service. Used by the admin write route."""
    async with session.put(
        f"{config.DB_URL}/products/{item_id}",
        json=item,
        timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
    ) as resp:
        return await resp.json()


def make_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/products", handle)  # specialized path for caching catalog list
    app.router.add_get("/products/{id}", handle_item)  # per-item cached path
    app.add_routes(make_admin_routes(cache, classifier, write_db_fn=write_item_to_db))
    app.router.add_route("*", "/{tail:.*}", handle)  # catch-all: every OTHER path -> classifier
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host=config.LB_HOST, port=config.LB_PORT)



# backends = [Backend(host=h, port=p) for h, p in config.BACKENDS]
# strategy = RoundRobin()

# Reads backend addresses from config.BACKENDS (e.g. [("localhost", 8001), ("localhost", 8002)]) and wraps each in a Backend object
# strategy = RoundRobin() — this one line controls how traffic is distributed.
# if in future needed to change then add new function in the strategy and import that and just change one line.

# check_backend() — Health Check for One Backend
# Hits the /health endpoint of a single backend. 
# The logic after that implements a threshold system — it doesn't flip healthy/unhealthy on a single result:

# check_all() — Concurrent Health Checks
# pythonasync def check_all(session):
#     await asyncio.gather(*(check_backend(session, b) for b in backends))
# asyncio.gather() runs all health checks at the same time, not one after another. 
# If you have 5 backends each with a 2s timeout, sequential checking takes up to 10s — concurrent checking takes just ~2s.

# health_check_loop() — Background Polling
# pythonasync def health_check_loop(session):
#     while True:
#         await asyncio.sleep(config.HEALTH_INTERVAL)
#         await check_all(session)
# An infinite loop that wakes up every HEALTH_INTERVAL seconds and re-checks all backends. 
# It runs as a background task so it never blocks request handling

# handle() — The Request Forwarder
# This is the core function — every incoming client request passes through here.
# pythonhealthy = [b for b in backends if b.healthy]
# backend = strategy.choose_backend(healthy)
# Filters to only healthy backends, then asks the strategy to pick one.
# returns 502 if backend dies mid-request and 503 if no health backends are available.

# make_app()
# pythonapp.router.add_route("*", "/{tail:.*}", handle)
# The wildcard * means all HTTP methods (GET, POST, PUT, DELETE...) and /{tail:.*} matches any path. 
# So the LB transparently forwards everything without needing to know what routes the backends have.

# Startup:
#   check_all() → 8001=healthy, 8002=healthy, 8003=unhealthy

# Request 1: GET /products
#   → RoundRobin picks 8001 → forwards → returns response

# Request 2: GET /products
#   → RoundRobin picks 8002 → forwards → returns response

# Background (every HEALTH_INTERVAL seconds):
#   → 8003 recovers → after RECOVER_THRESHOLD successes → marked healthy
#   → now all 3 are in rotation