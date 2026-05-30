# STAGE 1 GUIDE — Load Balancer + Backends + Health Checks

> **Goal of this guide:** a complete, reproducible walkthrough so that *anyone* — even
> someone new to async Python or load balancers — can build and run Stage 1 from scratch and
> understand every piece.
>
> See [DECISIONS.md] for *why* each choice was made, and [IMPLEMENTATION_GUIDE.md] for the
> full multi-stage plan. This file is **Stage 1 only**, in depth.
>
> **How to get the most out of this:** type the code out rather than copy-pasting, and read
> the "What this does / How it talks to other files" notes under each file. The point is to
> *understand* the proxy, not just run it.

---

## 1. What you will build in Stage 1

A **reverse-proxy load balancer**: a program that sits in front of several identical backend
servers, receives every client request, and forwards it to one of the backends. It spreads
traffic with **round-robin** and runs **active health checks** so it never sends a request to
a backend that's down.

There is **no** rate limiting, caching, or honeypot yet — those come in later stages. Stage 1
is the skeleton everything else attaches to.

```
   client (curl)                LOAD BALANCER (asyncio)            BACKENDS
   ────────────►  GET /products   :8000                          ┌──────────────┐
                                    │   round-robin pick    ┌────►│ backend :8001│
                                    ├───────────────────────┤     ├──────────────┤
                                    │                        ├────►│ backend :8002│
                                    │  every 5s: GET /health │     ├──────────────┤
                                    └────────────────────────┴────►│ backend :8003│
                                                                   └──────────────┘
```

- **LB** listens on port **8000**.
- **Backends** listen on **8001, 8002, 8003** (three identical copies of the same tiny API).

---

## 2. Prerequisites

| Need | Version | Check command |
|------|---------|---------------|
| Python | 3.10+ | `python --version` |
| pip | any recent | `pip --version` |
| Docker (for the container step) | any recent | `docker --version` |
| curl | bundled on Win10/11, macOS, Linux | `curl --version` |

> On Windows, use **`curl.exe`** in the verification steps below — plain `curl` in PowerShell
> is an alias for a different command and prints differently.

---

## 3. Project setup

Create a project folder and a virtual environment.

**Windows (PowerShell):**
```powershell
mkdir loadbalancer-honeypot
cd loadbalancer-honeypot
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install aiohttp
```

**macOS / Linux (bash):**
```bash
mkdir loadbalancer-honeypot && cd loadbalancer-honeypot
python3 -m venv venv
source venv/bin/activate
pip install aiohttp
```

`aiohttp` is the only dependency. It gives us **both** sides we need: a server (to receive
requests in the LB and the backends) and an HTTP client (for the LB to forward requests and
poll health) — one library, one mental model.

Create a `requirements.txt` so others can reproduce the environment:
```
aiohttp>=3.9
```
Install from it with `pip install -r requirements.txt`.

---

## 4. The files

You will create four Python files: `config.py`, `backend.py`, `strategy.py`, `lb.py`.
Build them in that order. Under each, read **What this does** and **How it talks to other
files** — that's the part that makes you understand the system rather than just copy it.

### 4.1 `config.py` — all the knobs in one place

```python
# config.py
# Single source of truth for tunable settings. No logic lives here.
import os


def _parse_backends(raw: str) -> list[tuple[str, int]]:
    # "host:port,host:port" -> [("host", port), ...]
    pairs = [p.strip() for p in raw.split(",") if p.strip()]
    return [(host, int(port)) for host, port in (p.split(":") for p in pairs)]


# Where the backends live. Overridable via env var so Docker can inject service names.
BACKENDS = _parse_backends(
    os.environ.get("LB_BACKENDS", "localhost:8001,localhost:8002,localhost:8003")
)

# Load balancer listen address
LB_HOST = "0.0.0.0"
LB_PORT = 8000

# Health checking
HEALTH_INTERVAL = 5      # seconds between health-check passes
HEALTH_TIMEOUT = 2       # seconds to wait for a /health reply before calling it a failure
FAIL_THRESHOLD = 2       # consecutive failures before a backend is marked DOWN
RECOVER_THRESHOLD = 1    # consecutive successes before a DOWN backend is marked UP again

# Forwarding
FORWARD_TIMEOUT = 5      # seconds to wait for a backend to answer a real request
```

**What this does:** holds every setting. Nothing here imports the other files.
**How it talks to other files:** every other file does `import config` and *reads* these
values. Centralizing them means tuning never requires hunting through the code — a real
practice you can point to in an interview.
**Why the `LB_BACKENDS` env var:** locally the backends are `localhost:800x`; inside Docker
they're reachable by *service name* (`backend1:8001`). The env var lets the same code work in
both without edits.

### 4.2 `backend.py` — the service being protected

```python
# backend.py
# A trivial product-catalog API. Run several copies on different ports.
import argparse
from aiohttp import web

# Hardcoded data — the content doesn't matter; the point is it's read-heavy & stale-tolerant.
PRODUCTS = [
    {"id": 1, "name": "Keyboard", "price": 49.99},
    {"id": 2, "name": "Mouse", "price": 19.99},
    {"id": 3, "name": "Monitor", "price": 199.99},
]


def make_app(port: int) -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/products")
    async def products(request):
        # "served_by" lets us SEE which backend answered — essential for verifying round-robin.
        return web.json_response({"served_by": port, "products": PRODUCTS})

    @routes.get("/health")
    async def health(request):
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.add_routes(routes)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    web.run_app(make_app(args.port), host="0.0.0.0", port=args.port)
```

**What this does:** serves `GET /products` (with a `served_by` field naming its own port) and
`GET /health`. You run three copies, one per port.
**How it talks to other files:** it doesn't. It's a standalone server that only ever
*receives* requests. It has no idea the load balancer exists — exactly how a real backend
behaves.

### 4.3 `strategy.py` — *which* backend gets the next request

```python
# strategy.py
# The load-balancing decision, isolated behind an interface so it can be swapped later.
from abc import ABC, abstractmethod
from dataclasses import dataclass


class NoHealthyBackendError(Exception):
    """Raised when there are no healthy backends to choose from."""


@dataclass
class Backend:
    host: str
    port: int
    healthy: bool = False     # starts unknown/false until the first health check proves it up
    fails: int = 0            # consecutive health-check failures
    successes: int = 0        # consecutive health-check successes
    in_flight: int = 0        # active requests (unused in v1; needed for LeastConnections in v2)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


class LoadBalanceStrategy(ABC):
    """Interface every LB algorithm implements. lb.py depends on THIS, not on a concrete class."""

    @abstractmethod
    def choose_backend(self, healthy_backends: list[Backend]) -> Backend:
        ...


class RoundRobin(LoadBalanceStrategy):
    def __init__(self) -> None:
        self._index = 0

    def choose_backend(self, healthy_backends: list[Backend]) -> Backend:
        if not healthy_backends:
            raise NoHealthyBackendError()
        # Modulo the CURRENT healthy count so the index is always valid even as the set changes.
        backend = healthy_backends[self._index % len(healthy_backends)]
        self._index += 1
        return backend
```

**What this does:** defines the `Backend` data object, the `LoadBalanceStrategy` interface,
and the `RoundRobin` implementation that rotates evenly.
**How it talks to other files:** `lb.py` imports `Backend`, `RoundRobin`, and
`NoHealthyBackendError`. `lb.py` owns the backend list and decides which are healthy, then
hands the **healthy subset** to `choose_backend()` and gets one back. The strategy does *no*
network I/O and knows nothing about HTTP — it's pure decision logic, which makes it trivial
to test and to swap. In v2 you add `LeastConnections` here and change **one line** in `lb.py`.
**Why `Backend` lives here (not in lb.py):** so `strategy.py` can type-hint it without
importing `lb.py` — that would be a circular import. `lb.py` imports `strategy.py`, never the
reverse.

### 4.4 `lb.py` — the orchestrator (entry point)

```python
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
```

**What this does:** the whole orchestration. It (1) builds `Backend` objects from config,
(2) on startup runs one health pass then launches the background `health_check_loop` as a
concurrent task, (3) for each request, filters to healthy backends, asks the strategy to pick
one, forwards the request, and returns the response.
**How it talks to other files:**
- `import config` → reads all settings.
- `from strategy import ...` → calls `strategy.choose_backend(healthy)` per request.
- → backends over HTTP via the shared `aiohttp.ClientSession` (forwarding + health polls).
- Note the direction: `lb.py` calls *out* to `strategy.py` and the backends. Nothing calls
  back into `lb.py`. This one-way dependency is what keeps components swappable.

**Two ideas worth pausing on (this is the async learning):**
- The health loop runs via `asyncio.create_task(...)` so it runs **concurrently** with
  serving traffic. If you instead `await`ed a blocking loop, the server would never serve
  anything. One stray blocking call anywhere stalls the whole event loop — that's the asyncio
  tradeoff in action.
- A single shared `ClientSession` is reused for all outbound calls (creating one per request
  is a classic performance bug).

---

## 5. Run it locally

Open **four** terminals (activate the venv in each). Start the three backends, then the LB.

**Windows (PowerShell):**
```powershell
# terminal 1
python backend.py --port 8001
# terminal 2
python backend.py --port 8002
# terminal 3
python backend.py --port 8003
# terminal 4
python lb.py
```

**macOS / Linux:** identical, using `python3` if needed.

You should see each backend print that it's running, and the LB start on `:8000`.

---

## 6. Manual verification (Definition of Done)

Run these and confirm each checkbox. This is how you *prove* Stage 1 works.

### Check A — round-robin distribution
**PowerShell:**
```powershell
for ($i=0; $i -lt 9; $i++) { curl.exe -s http://localhost:8000/products }
```
**bash:**
```bash
for i in $(seq 1 9); do curl -s http://localhost:8000/products; echo; done
```
- [ ] You see `served_by` cycle `8001 → 8002 → 8003`, repeated three times.

### Check B — a backend dying is handled gracefully
1. `Ctrl-C` the backend on **8002**.
2. Wait ~5 seconds (one health interval), then re-run the loop from Check A.
- [ ] Responses now only show `8001` and `8003`. **No errors reach the client.**

### Check C — automatic recovery
1. Restart backend 8002: `python backend.py --port 8002`.
2. Wait ~5 seconds, re-run the loop.
- [ ] `8002` rejoins the rotation automatically — you didn't touch the LB.

### Check D — total outage returns a clean 503
1. `Ctrl-C` **all three** backends.
2. Request once:
```powershell
curl.exe -s -i http://localhost:8000/products
```
- [ ] You get HTTP **503** with `{"error": "no healthy backends"}` — not a crash, not a hang.

---

## 7. Edge cases this code defends against (and how to test them)

These are the things that break naive load balancers. Each is handled above — try to break it
and watch it hold.

| Edge case | How it's handled | How to test |
|-----------|------------------|-------------|
| **Backend dies mid-request** | The forward call has `FORWARD_TIMEOUT`; failures are caught and return `502` instead of hanging. | Add `await asyncio.sleep(10)` in a backend's `/products`, then call it — LB returns 502 after 5s rather than hanging forever. |
| **All backends down** | `choose_backend([])` raises `NoHealthyBackendError` → `503`. We never index an empty list. | Check D above. |
| **Health-check flapping** | `FAIL_THRESHOLD=2` (two consecutive misses before ejecting), `RECOVER_THRESHOLD=1`. One blip won't eject a backend. | Briefly pause/resume a backend faster than one interval; it should stay in rotation. |
| **Slow / hung backend** | `HEALTH_TIMEOUT` on the poll and `FORWARD_TIMEOUT` on the forward prevent one stuck backend stalling everything. | Same sleep trick as row 1. |
| **Round-robin index vs changing set** | Index is taken modulo the *current* healthy length each pick, so it's always valid as backends come and go. | Kill/restart backends during the Check A loop; no `IndexError`. |
| **Startup race (serving before health is known)** | `on_startup` runs one `check_all` *before* the server accepts traffic, so the first request already has accurate state. | First request after boot is routed correctly, never to a dead backend. |

---

## 8. Containerize with Docker

Now make it reproducible with one command. Three new files.

### `Dockerfile`
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# No CMD here — docker-compose supplies the command per service.
```

### `docker-compose.yml`
```yaml
services:
  backend1:
    build: .
    command: python backend.py --port 8001
    expose: ["8001"]
  backend2:
    build: .
    command: python backend.py --port 8002
    expose: ["8002"]
  backend3:
    build: .
    command: python backend.py --port 8003
    expose: ["8003"]
  lb:
    build: .
    command: python lb.py
    environment:
      # Backends are reachable by SERVICE NAME on the compose network, not localhost.
      - LB_BACKENDS=backend1:8001,backend2:8002,backend3:8003
    ports:
      - "8000:8000"     # expose only the LB to your host
    depends_on:
      - backend1
      - backend2
      - backend3
```

**The key Docker lesson here:** inside the compose network, services find each other by
*name* (`backend1`), not `localhost`. That's why `config.py` reads `LB_BACKENDS` from the
environment — the compose file injects the service-name addresses without changing any code.

### Build and run
```bash
docker compose up --build
```

---

## 9. Verify in Docker (same checks, container-style)

In another terminal:
```bash
# Check A again — should round-robin across the three backend containers:
for i in $(seq 1 9); do curl -s http://localhost:8000/products; echo; done
```
- [ ] `served_by` rotates across all three.

Now kill a backend container and re-test:
```bash
docker compose stop backend2
# wait ~5s
for i in $(seq 1 9); do curl -s http://localhost:8000/products; echo; done   # only 8001/8003
docker compose start backend2
# wait ~5s
for i in $(seq 1 9); do curl -s http://localhost:8000/products; echo; done   # 8002 rejoins
```
- [ ] Same graceful drop-and-recover behavior as the local run.

Tear down when done:
```bash
docker compose down
```

---

## 10. Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `503 no healthy backends` immediately | Backends not started, or wrong ports | Start backends first; confirm `config.BACKENDS` matches the ports you launched. |
| `curl` prints HTML/odd output on Windows | Used `curl` (alias) not `curl.exe` | Use `curl.exe`. |
| Round-robin doesn't rotate | Forwarding to one backend / strategy not used | Confirm `handle` calls `strategy.choose_backend`, and you're reading `served_by`. |
| `Address already in use` | A previous process still holds the port | Stop it, or change the port in `config.py`. |
| Works locally, 503 in Docker | LB using `localhost` instead of service names | Confirm `LB_BACKENDS` env var is set in `docker-compose.yml`. |
| Health loop seems to block serving | Used a blocking loop instead of `create_task` | Ensure the loop runs via `asyncio.create_task` in `on_startup`. |

---

## 11. What you learned / what's next

**Concepts covered in Stage 1:** reverse proxying, round-robin load balancing behind a
swappable strategy interface, active health checking with failure/recovery thresholds,
asyncio concurrency (background task + non-blocking forwarding), graceful failure (502/503),
and containerizing a multi-service app with Docker Compose + service-name networking.

**Next stage (v2):** insert a **rate limiter** into `handle()` before the strategy call —
build `FixedWindow` first to *demonstrate its boundary-burst flaw*, then swap in
`TokenBucket` behind a `RateLimiter` interface, wrapped in a `ClientClassifier`. That produces
the "suspicious client" signal the honeypot will consume in v3.
