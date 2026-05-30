# lb.py
# The load balancer: an asyncio HTTP server that forwards requests to backends,
# plus a background loop that health-checks backends concurrently.
import asyncio
import aiohttp
from aiohttp import web

import config
from strategy import Backend, RoundRobin, NoHealthyBackendError

# Shared state: the runtime backend objects and the chosen strategy.
backends = [Backend(host=h, port=p) for h, p in config.BACKENDS]
strategy = RoundRobin()   # <-- swap this one line in v2 to LeastConnections()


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
