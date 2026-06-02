# lb.py
# The load balancer: an asyncio HTTP server that forwards requests to backends,
# plus a background loop that health-checks backends concurrently.
import asyncio
import aiohttp
from aiohttp import web

import config
from strategy import Backend, RoundRobin, NoHealthyBackendError
from ratelimiter import FixedWindow, TokenBucket
from classifier import RateBasedClassifier, Verdict


# Shared state: the runtime backend objects and the chosen strategy.
backends = [Backend(host=h, port=p) for h, p in config.BACKENDS]
strategy = RoundRobin()   # <-- swap this one line in v2 to LeastConnections()

# Stage 2: build the limiter, wrap it in the classifier.
limiter = FixedWindow(config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW)
# To swap algorithms later, change ONLY this line:
# limiter = TokenBucket(config.BUCKET_CAPACITY, config.BUCKET_REFILL_RATE)
classifier = RateBasedClassifier(limiter)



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
    client_id = request.remote  # the client's IP; we are the proxy so this is the real peer

    # --- Stage 2: classify before doing any work ---
    if classifier.classify(client_id, request) == Verdict.SUSPICIOUS:
        return web.json_response({"error": "rate limit exceeded"}, status=429)
        # v3: this line becomes "route to the honeypot" instead of 429.

    # --- Stage 1 path (unchanged) ---
    healthy = [b for b in backends if b.healthy]

    try:
        backend = strategy.choose_backend(healthy)
    except NoHealthyBackendError:
        return web.json_response({"error": "no healthy backends"}, status=503)

    session: aiohttp.ClientSession = request.app["session"]
    target = f"{backend.url}{request.rel_url}"
    backend.in_flight += 1
    try:
        async with session.request(
            request.method,
            target,
            timeout=aiohttp.ClientTimeout(total=config.FORWARD_TIMEOUT),
        ) as resp:
            body = await resp.read()
            return web.Response(body=body, status=resp.status, content_type=resp.content_type)
    except Exception:
        # Backend died mid-request, timed out, or refused the connection.
        return web.json_response({"error": "backend request failed", "backend": backend.url}, status=502)
    finally:
        backend.in_flight -= 1


async def on_startup(app: web.Application) -> None:
    app["session"] = aiohttp.ClientSession()
    await check_all(app["session"])  # one accurate pass BEFORE we start serving
    app["health_task"] = asyncio.create_task(health_check_loop(app["session"]))


async def on_cleanup(app: web.Application) -> None:
    app["health_task"].cancel()
    await app["session"].close()


def make_app() -> web.Application:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)  # forward ALL paths/methods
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