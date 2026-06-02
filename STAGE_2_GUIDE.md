# STAGE 2 GUIDE — Rate Limiter + Client Classifier

> **Goal of this guide:** building on the working Stage 1 load balancer, add a layer that
> measures how fast each client is making requests and decides whether the client is
> **NORMAL** or **SUSPICIOUS**. We build the naive **Fixed-Window** limiter first, *prove its
> flaw*, then swap in a **Token-Bucket** limiter — all behind interfaces so nothing else has
> to change.
>
> Prereq: you have completed [STAGE_1_GUIDE.md] and all its checks pass. See [DECISIONS.md]
> for *why* these choices were made.
>
> **Note on Docker:** deferred (not installed) — everything below runs locally with terminals,
> exactly like Stage 1.

---

## 1. What you will build in Stage 2

A **classification layer** that sits at the very front of the request pipeline, before the
load-balancing decision. Every request first asks: *"is this client behaving normally?"*

- If **NORMAL** → continue to the Stage 1 path (pick a backend, forward).
- If **SUSPICIOUS** → for now, return **HTTP 429 (Too Many Requests)**.

> Why 429 and not the honeypot? The honeypot arrives in **v3**. In v2 we just need the
> *decision* working and observable. In v3 we replace `return 429` with "route to honeypot" —
> and because the decision is already isolated, that's a tiny change.

```
   client ──► LOAD BALANCER :8000
                  │
                  │  (NEW) classifier.classify(client_id)
                  │
            ┌─────┴─────────────────┐
            │                       │
         NORMAL                 SUSPICIOUS
            │                       │
   strategy.choose_backend()   return 429   ◄── becomes "honeypot" in v3
            │
        forward to backend
```

**New idea this stage:** the pipeline now has a *decision point*. Everything about
load-balancing from Stage 1 stays exactly the same — we're only adding a gate in front of it.

---

## 2. The two-step plan (this is the whole point of Stage 2)

1. **Build `FixedWindow` first** and watch it work for normal traffic.
2. **Demonstrate its boundary-burst flaw** — show an attacker can send ~2× the allowed rate
   undetected by straddling the window reset.
3. **Build `TokenBucket`** and swap it in by changing **one line**. Show it tolerates real-user
   bursts but blocks sustained hammering.

This "naive version → here's how it breaks → here's the fix" arc is the most valuable story
in the whole project for interviews. Don't skip step 2.

---

## 3. The files

You will create two new files (`ratelimiter.py`, `classifier.py`), edit two existing ones
(`config.py`, `lb.py`), and add one optional helper (`attack.py`) to generate load.

### 3.1 `config.py` — add the rate-limit knobs

Append these to your existing `config.py`:

```python
# --- Stage 2: rate limiting ---

# Fixed-window limiter
RATE_LIMIT_MAX = 10        # max requests allowed per window
RATE_LIMIT_WINDOW = 10     # window length in seconds

# Token-bucket limiter (used after the swap)
BUCKET_CAPACITY = 10       # max burst size (tokens the bucket can hold)
BUCKET_REFILL_RATE = 1.0   # tokens added per second (the sustained allowed rate)
```

**What this does:** adds the tunables for both limiters. Keeping them here (not hardcoded in
the limiter) means you can tune behavior without touching logic.

### 3.2 `ratelimiter.py` — measure the request rate (NEW)

```python
# ratelimiter.py
# Tracks per-client request rate and answers "is this client under the limit right now?"
# Pure accounting — no routing decisions, no HTTP. That belongs to the classifier.
import time
from abc import ABC, abstractmethod


class RateLimiter(ABC):
    """Interface every rate-limiting algorithm implements."""

    @abstractmethod
    def allow(self, client_id: str) -> bool:
        """Return True if the client is under the limit, False if over."""
        ...


class FixedWindow(RateLimiter):
    """
    Counts requests per fixed clock-aligned window (e.g. each 10s block).
    Simple, tiny memory — but has the boundary-burst flaw (see Stage 2 guide section 6).
    """

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max = max_requests
        self.window = window_seconds
        self.counters: dict[str, dict] = {}  # client_id -> {"window": int, "count": int}

    def allow(self, client_id: str) -> bool:
        now = time.time()
        current_window = int(now // self.window)  # which clock-aligned window we're in
        entry = self.counters.get(client_id)
        if entry is None or entry["window"] != current_window:
            entry = {"window": current_window, "count": 0}
            self.counters[client_id] = entry
        entry["count"] += 1
        return entry["count"] <= self.max


class TokenBucket(RateLimiter):
    """
    Each client has a bucket of tokens that refills at a steady rate; each request spends one.
    Allows short bursts (up to capacity) but caps the sustained rate at refill_rate.
    Constant memory per client (just tokens + last-seen time).
    """

    def __init__(self, capacity: int, refill_rate: float) -> None:
        self.capacity = capacity
        self.refill_rate = refill_rate  # tokens per second
        self.buckets: dict[str, dict] = {}  # client_id -> {"tokens": float, "last": float}

    def allow(self, client_id: str) -> bool:
        now = time.time()
        b = self.buckets.get(client_id)
        if b is None:
            b = {"tokens": float(self.capacity), "last": now}
            self.buckets[client_id] = b

        # Refill based on how much time passed since we last saw this client.
        elapsed = now - b["last"]
        b["tokens"] = min(self.capacity, b["tokens"] + elapsed * self.refill_rate)
        b["last"] = now

        if b["tokens"] >= 1:
            b["tokens"] -= 1
            return True
        return False
```

**What this does:** two interchangeable implementations of "is this client over the limit?"
**How it talks to other files:** it does **not** talk to `lb.py` directly. It is used *by*
`classifier.py`. This separation keeps "how we measure rate" independent from "what we conclude
about the client" — so later you could measure differently without rewriting the verdict logic.

### 3.3 `classifier.py` — turn the measurement into a verdict (NEW)

```python
# classifier.py
# Turns signals into a verdict: NORMAL vs SUSPICIOUS.
# In v2 the only signal is the rate limiter. In v4 this gets behavioral/JA3 logic --
# same interface, so lb.py never changes.
from abc import ABC, abstractmethod
from enum import Enum

from ratelimiter import RateLimiter


class Verdict(Enum):
    NORMAL = "normal"
    SUSPICIOUS = "suspicious"


class ClientClassifier(ABC):
    @abstractmethod
    def classify(self, client_id: str, request) -> Verdict:
        ...


class RateBasedClassifier(ClientClassifier):
    def __init__(self, limiter: RateLimiter) -> None:
        self.limiter = limiter

    def classify(self, client_id: str, request) -> Verdict:
        if self.limiter.allow(client_id):
            return Verdict.NORMAL
        return Verdict.SUSPICIOUS
```

**What this does:** wraps a `RateLimiter` and produces a `Verdict`.
**How it talks to other files:** `lb.py` calls `classify(client_id, request)` once per request
and branches on the result. This is the **single decision point** the honeypot will hang off in
v3. Note `classify` takes the `request` too (unused in v2) — that's deliberate, so v4 behavioral
logic (user-agent, headers) has access without changing the signature.

### 3.4 `lb.py` — wire the classifier into the pipeline (EDIT)

Three small changes to your Stage 1 `lb.py`.

**(a) New imports** near the top:
```python
from ratelimiter import FixedWindow, TokenBucket
from classifier import RateBasedClassifier, Verdict
```

**(b) Instantiate the classifier** next to where you create `strategy`:
```python
# Stage 2: build the limiter, wrap it in the classifier.
limiter = FixedWindow(config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW)
# To swap algorithms later, change ONLY this line:
# limiter = TokenBucket(config.BUCKET_CAPACITY, config.BUCKET_REFILL_RATE)
classifier = RateBasedClassifier(limiter)
```

**(c) Add the gate at the top of `handle`** — before the strategy pick:
```python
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
    # ... rest of forwarding logic unchanged ...
```

**How it talks to other files:** `lb.py` now imports from `classifier.py` and `ratelimiter.py`
and calls `classifier.classify(...)`. The dependency direction is still one-way: `lb.py` calls
out; the limiter/classifier never import `lb.py`.
**Why `request.remote` as `client_id`:** the load balancer *is* the proxy the client connects
to, so the peer IP is the genuine client address (no untrusted `X-Forwarded-For` to worry about
in this setup).

### 3.5 `attack.py` — a simple traffic generator (NEW, optional but recommended)

You need a way to *be the attacker*. This sends many requests fast and tallies the status codes.

```python
# attack.py
# Fire N requests at a URL and report how many got each status code.
# Usage: python attack.py 50 http://localhost:8000/products
import asyncio
import sys
import aiohttp


async def main(n: int, url: str) -> None:
    counts: dict[int, int] = {}

    async with aiohttp.ClientSession() as session:
        async def hit():
            async with session.get(url) as r:
                counts[r.status] = counts.get(r.status, 0) + 1

        await asyncio.gather(*(hit() for _ in range(n)))

    print(f"Sent {n} requests to {url}")
    for status in sorted(counts):
        print(f"  HTTP {status}: {counts[status]}")


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    url = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000/products"
    asyncio.run(main(n, url))
```

**What this does:** simulates a hammering client and reports the 200/429 split, so you can
*see* the limiter working.

---

## 4. Run it

Same as Stage 1 — three backends + the LB. With the FixedWindow limiter active:

```powershell
# terminals 1-3
python backend.py --port 8001
python backend.py --port 8002
python backend.py --port 8003
# terminal 4
python lb.py
```

---

## 5. Manual verification — Part A (FixedWindow works for normal traffic)

With defaults `RATE_LIMIT_MAX = 10`, `RATE_LIMIT_WINDOW = 10`:

### Check A1 — under the limit succeeds
```powershell
for ($i=0; $i -lt 5; $i++) { curl.exe -s -o NUL -w "%{http_code}`n" http://localhost:8000/products }
```
*(bash: `for i in $(seq 1 5); do curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8000/products; done`)*
- [ ] All 5 return `200`.

### Check A2 — over the limit is blocked
Fire 30 requests fast with the attacker script:
```powershell
python attack.py 30 http://localhost:8000/products
```
- [ ] You see ~10 × `HTTP 200` and ~20 × `HTTP 429`. (The first 10 in the window pass; the rest
      are blocked.)

---

## 6. Manual verification — Part B (DEMONSTRATE the FixedWindow flaw) ⭐

This is the most important step in Stage 2. We show an attacker beating the limiter by
straddling the window boundary.

**The idea:** with `MAX=10` per `10s` window, an attacker who sends 10 requests at the *end* of
one window and 10 more at the *start* of the next sends **20 requests in a couple of seconds** —
double the intended rate — and **none are blocked**, because the counter reset at the boundary.

**How to observe it:**
1. Watch your clock. Windows are aligned to 10-second blocks (…:00, :10, :20…).
2. A second or two **before** a 10s boundary, fire 10 requests:
   ```powershell
   python attack.py 10 http://localhost:8000/products
   ```
   - [ ] All ~10 return `200` (you filled the current window).
3. **Immediately after** the boundary ticks over, fire 10 more:
   ```powershell
   python attack.py 10 http://localhost:8000/products
   ```
   - [ ] All ~10 return `200` again — even though you just sent 20 requests in ~2 seconds.

**Conclusion to record in DECISIONS.md:** *FixedWindow allowed 2× the configured rate across a
boundary. This is the boundary-burst flaw, and the reason we switch to TokenBucket.*

> Timing this by hand is fiddly — that's fine, even one clean observation proves the point. If
> you want it exact, lower `RATE_LIMIT_WINDOW` to make boundaries come more often.

---

## 7. The swap — TokenBucket

Change the **one line** in `lb.py`:

```python
# limiter = FixedWindow(config.RATE_LIMIT_MAX, config.RATE_LIMIT_WINDOW)
limiter = TokenBucket(config.BUCKET_CAPACITY, config.BUCKET_REFILL_RATE)
```

Nothing else changes — that's the payoff of the `RateLimiter` interface. Restart `lb.py`.

### Manual verification — Part C (TokenBucket behaves better)

With `BUCKET_CAPACITY = 10`, `BUCKET_REFILL_RATE = 1.0`:

### Check C1 — a real-user burst is tolerated
```powershell
python attack.py 10 http://localhost:8000/products
```
- [ ] All ~10 return `200` — the bucket absorbs a burst up to its capacity (normal user clicking
      around fast).

### Check C2 — sustained hammering is capped
```powershell
python attack.py 50 http://localhost:8000/products
```
- [ ] ~10 return `200` (drains the bucket), the rest `429`. The bucket only refills at 1/sec, so
      sustained flooding can't get through.

### Check C3 — the bucket refills over time
```powershell
python attack.py 50 http://localhost:8000/products   # drains it, many 429s
Start-Sleep -Seconds 5                                 # wait ~5s -> ~5 tokens refill
python attack.py 5 http://localhost:8000/products      # should mostly pass
```
*(bash: `sleep 5`)*
- [ ] After waiting, a few requests pass again — proving the steady refill. Contrast with
      FixedWindow's hard reset.

---

## 8. Edge cases this stage must handle

| Edge case | How it's handled / what to watch | How to test |
|-----------|----------------------------------|-------------|
| **FixedWindow boundary burst** | The flaw we *demonstrate* (section 6), then fix by switching to TokenBucket. | Section 6 steps. |
| **Per-client memory growth** | Both limiters store one entry per client_id. Under a wide attack (many IPs) this grows unbounded — a real leak. For v2 it's acceptable; note it and plan periodic cleanup of idle entries. | Hit from many fake IPs (hard locally); mainly a design note. |
| **Token-bucket time math** | Refill = `elapsed * refill_rate`, capped at capacity; never exceed `capacity`. Off-by-one or missing cap = wrong limits. | Check C1–C3 confirm burst, cap, and refill all behave. |
| **Normal user wrongly flagged (false positive)** | Tune `BUCKET_CAPACITY` (burst tolerance) vs `BUCKET_REFILL_RATE` (sustained rate). Too low = real users hit 429. | Browse normally; you should never see 429. Lower capacity to see false positives appear. |
| **Classifier runs before expensive work** | The gate is the **first** thing in `handle`, so blocked requests never touch a backend — the limiter protects the backends, not just the response. | Confirm backend logs show no hits for 429'd requests. |

---

## 9. What you learned / what's next

**Concepts covered in Stage 2:** rate limiting (fixed-window vs token-bucket), the
boundary-burst flaw and why it matters, burst-vs-sustained traffic shaping, the Strategy
pattern applied a second time (swap the limiter via one line), separating *measurement*
(`RateLimiter`) from *decision* (`ClientClassifier`), and placing a gate early in the pipeline
to protect downstream resources.

**Next stage (v3) — the payoff:** replace `return 429` with the **honeypot**. Add **Redis** with
two caches — a finite-TTL **live cache** for real users (so backends are shielded) and a
frozen, TTL=∞ **honeypot snapshot** that suspicious clients get trapped in (lazy-trigger +
eager-fill, manual reset). That's where "attacker trapped while real users sail through" becomes
a live demo.

> v3 needs Redis. Since Docker is deferred, pick one at the start of v3: **Memurai** (native
> Windows), **Redis in WSL2**, **hosted Redis Cloud**, or a temporary in-memory fallback.
