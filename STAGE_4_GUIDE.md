# STAGE 4 GUIDE — Behavioral / Fingerprint Detection + Honeypot Realism

> **Goal of this guide:** make the trap *smart* and *believable*. Two independent upgrades:
>
> 1. **Detection (the brain).** Replace the single rate-breach signal with a **weighted
>    multi-signal classifier** that also reads HTTP-layer behavior (User-Agent, request path,
>    request cadence) and a **simulated JA3 fingerprint**. A score crosses a threshold → the
>    client is flagged and routed to the honeypot. This catches the **low-and-slow** attacker who
>    stays *under* the rate limit but betrays himself through *how* he behaves.
> 2. **Realism (the disguise).** The frozen honeypot snapshot stops being byte-identical: every
>    read gets a **synthetic `served_at` timestamp** and a little **latency jitter**, so the dead
>    end looks like a live site.
>
> Prereq: [STAGE_3_GUIDE.md] (honeypot + sticky classifier) and ideally [STAGE_3_5_GUIDE.md]
> complete. Builds directly on the `ClientClassifier` interface from Stage 2. See [DECISIONS.md]
> decisions 7 (classifier) and 8 (honeypot realism). **Docker is deferred** — everything runs
> locally.
>
> **Honest scope note (no sugar-coating):** *real* JA3 is computed from the raw TLS ClientHello,
> which requires the LB to terminate TLS and parse handshake bytes before OpenSSL consumes them —
> heavy, brittle network plumbing that isn't the learning goal. So v4 ships a **simulated JA3**
> (client sends an `X-JA3` header, just like the `X-Client-Id` dev affordance) and documents real
> JA3 as future work in §7. Everything else here is real and runs today over plain HTTP.

---

## 1. What changes (and what stays the same)

**Stays exactly the same:** the entire request topology, the live cache, the honeypot's
lazy-trigger + eager-fill, sticky flagging, rate limiting, health checks, the DB tier. Most
importantly, **`lb.py`'s `handle()` does not change** — the gate line
`classifier.classify(client_id, request)` is untouched. That's the payoff of programming to the
`ClientClassifier` interface back in Stage 2.

**Changes:** two files get smarter, and one line in `lb.py` swaps the classifier.

```
   BEFORE (Stage 3):  classify = "did this client breach the rate limit?"  (1 signal)

   AFTER  (Stage 4):  classify = weighted sum of {rate breach, bad UA, path scanning,
                                 fast cadence, bad JA3}  >=  threshold      (5 signals)

   BEFORE (Stage 3):  honeypot returns the frozen snapshot, byte-identical every time
   AFTER  (Stage 4):  honeypot returns the same frozen DATA, but with a fresh served_at
                       timestamp + random latency each read  ->  looks "live"
```

The single decision point and the single honeypot serve path are exactly where Stages 2 and 3
left them — we're only making each one cleverer.

```
        client ─► LOAD BALANCER :8000
                       │
                       │  classifier.classify(client_id, request)   ← now multi-signal
                       │      score = Σ weights(signals)  ≥  THRESHOLD ?
                  ┌────┴───────────────┐
            NORMAL│                    │SUSPICIOUS
                  ▼                    ▼
            live cache            honeypot.serve()  ← now adds served_at + latency jitter
            (Stage 3/3.5)         (frozen DATA, live-looking envelope)
```

---

## 2. The signals (what we detect, and why each one matters)

| Signal | What it catches | Spoofable? | Default weight |
|--------|-----------------|-----------|----------------|
| **Rate breach** (existing) | Floods / brute force | n/a | **1.0** (trips alone — preserves Stage 2/3 behavior) |
| **Bad User-Agent** | Lazy tools (`sqlmap`, `nikto`, `curl`, `python-requests`) | Easily | 0.6 |
| **Empty User-Agent** | Hand-rolled clients that omit a UA | Easily | 0.3 |
| **Path scanning** | Recon for `/.env`, `/admin`, `/.git`, `/wp-login.php` | Hard (intent shows) | 0.5 |
| **Fast cadence** | Machine-speed, flat-interval request timing | Moderately | 0.4 |
| **Bad JA3** (simulated) | Known-bad TLS stack / tooling fingerprint | Hard (real JA3) | 0.7 |

**Threshold = 1.0.** Design consequences you can defend in an interview:

- **No single *weak* signal trips it.** A lone `sqlmap` UA (0.6) or a lone bad JA3 (0.7) is
  *not* enough → low false-positive rate. Real browsers that happen to look slightly odd aren't
  punished.
- **Combinations trip it.** `sqlmap` UA (0.6) **+** bad JA3 (0.7) = 1.3 → flagged. Bad UA (0.6)
  **+** path scanning (0.5) = 1.1 → flagged. This is the **whole point of weighted scoring**:
  several weak signals together are damning even when each alone is tolerated.
- **Rate breach still trips alone (weight 1.0).** Your Stage 2/3 flood demo still works
  unchanged — the rate limiter is now simply *the heaviest signal among several*, not the only
  one.
- **The stealthy attacker is the new catch.** Someone who stays *under* the rate limit (no
  breach) but uses a tool UA + bad JA3 now gets trapped — exactly the low-and-slow adversary the
  rate limiter alone missed. ⭐

> **Tuning is the lesson.** The weights and threshold are knobs. Raise the threshold → fewer
> false positives, more misses. Lower it → the reverse. This is the precision/recall trade-off at
> the heart of every anomaly-detection system; the values above are a sane starting point.

---

## 3. The files

New code goes into **`classifier.py`** (signal functions + a `BehavioralClassifier`) and
**`honeypot.py`** (realism). **`config.py`** gains the weights/threshold/lists. **`lb.py`**
changes exactly **one line** (the classifier instantiation). Nothing else moves.

### 3.1 `config.py` — weights, threshold, and signal data (ADD)

```python
# --- Stage 4: weighted behavioral classification ---
# Each signal adds to a per-client score; score >= threshold => SUSPICIOUS.
SUSPICION_THRESHOLD = 1.0

# Signal weights (tune to trade precision vs recall).
W_RATE_BREACH      = 1.0   # heaviest: a rate breach alone still trips (Stage 2/3 behavior)
W_BAD_JA3          = 0.7   # simulated JA3 hash on the denylist
W_BAD_USER_AGENT   = 0.6   # UA matches a known scanner/tool
W_PATH_SCANNING    = 0.5   # request path is a recon target
W_FAST_CADENCE     = 0.4   # machine-speed inter-arrival timing
W_EMPTY_USER_AGENT = 0.3   # missing/blank UA

# Known scanner/tool User-Agent substrings (matched case-insensitively).
SCANNER_UAS = ["sqlmap", "nikto", "nmap", "masscan", "curl", "python-requests",
               "httpx", "wpscan", "dirbuster", "gobuster", "zgrab", "go-http-client"]

# Recon paths a scanner probes but a normal catalog client never would.
SUSPICIOUS_PATHS = ["/.env", "/admin", "/wp-login.php", "/.git", "/config",
                    "/phpmyadmin", "/shell", "/backup", "/.aws"]

# Cadence: measure the mean gap between a client's recent requests. Below the floor = a script.
CADENCE_WINDOW  = 5      # number of recent request timestamps to keep per client
CADENCE_MIN_GAP = 0.20   # seconds; mean gap below this => FAST_CADENCE signal

# Simulated-JA3 denylist. Client sends X-JA3 in dev (like X-Client-Id); production would
# compute this from the TLS ClientHello (see §7 — real JA3 needs TLS termination).
BAD_JA3_HASHES = {
    "e7d705a3286e19ea42f587b344ee6865",   # example: default python-ssl stack
    "a0e9f5d64349fb13191bc781f81f42e1",   # example: known bot/scanner stack
}

# --- Stage 4: honeypot realism ---
HONEYPOT_JITTER_MIN = 0.05   # seconds of synthetic response latency (lower bound)
HONEYPOT_JITTER_MAX = 0.40   # seconds (upper bound) — makes the dead end feel "live"

# --- Stage 4: control-plane authentication (single operator id/password) ---
# Identity is how we separate a real admin from an attacker (NOT behavior). Override via env;
# the defaults are a learning stub — never ship a hardcoded password.
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "change-me-please")
```

> Note: `curl` and `python-requests` are in `SCANNER_UAS` *on purpose* so your own test commands
> demonstrate the UA signal. In a real deployment you'd be more careful — plenty of legitimate
> automation uses those — which is exactly why UA is a *weak* (0.6) signal that needs corroboration.

### 3.2 `classifier.py` — signal functions + the weighted classifier (ADD)

Keep the existing `Verdict`, `ClientClassifier` ABC, and `RateBasedClassifier` from Stage 2/3.
**Add** the signal functions and the new classifier below them. Each signal is a small, pure,
independently testable unit — adding a future signal (e.g. real JA3) means writing one function
and adding one line to `score()`; no other code changes.

```python
# classifier.py  (Stage 4 additions — append to the Stage 2/3 file)
import time
from collections import defaultdict, deque

import config


# --- per-request signal functions: each returns a weight contribution (0.0 if not tripped) ---

def signal_user_agent(request) -> float:
    ua = (request.headers.get("User-Agent") or "").strip().lower()
    if not ua:
        return config.W_EMPTY_USER_AGENT
    if any(tool in ua for tool in config.SCANNER_UAS):
        return config.W_BAD_USER_AGENT
    return 0.0


def signal_path_scanning(request) -> float:
    path = request.path
    if any(path.startswith(p) for p in config.SUSPICIOUS_PATHS):
        return config.W_PATH_SCANNING
    return 0.0


def signal_bad_ja3(request) -> float:
    # SIMULATED JA3: the client supplies the hash via header (dev affordance, like X-Client-Id).
    # Real JA3 is computed from the TLS ClientHello and needs TLS termination — see §7.
    ja3 = request.headers.get("X-JA3")
    if ja3 and ja3 in config.BAD_JA3_HASHES:
        return config.W_BAD_JA3
    return 0.0


class BehavioralClassifier(ClientClassifier):
    """
    Weighted multi-signal classifier behind the SAME ClientClassifier interface.
    Combines: rate breach + User-Agent + path scanning + request cadence + (simulated) JA3.
    score >= SUSPICION_THRESHOLD  ->  SUSPICIOUS. Sticky: once flagged, stays flagged.
    """
    def __init__(self, limiter, sticky: bool = True):
        self.limiter = limiter
        self.sticky = sticky
        self.flagged = set()                                   # same attr admin reset clears
        self._recent = defaultdict(lambda: deque(maxlen=config.CADENCE_WINDOW))

    # --- stateful signals (need per-client history) ---

    def _signal_rate_breach(self, client_id: str) -> float:
        # limiter.allow() records this request; over-limit => breach.
        return 0.0 if self.limiter.allow(client_id) else config.W_RATE_BREACH

    def _signal_fast_cadence(self, client_id: str) -> float:
        now = time.monotonic()
        dq = self._recent[client_id]
        dq.append(now)
        if len(dq) < 2:
            return 0.0
        stamps = list(dq)
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        mean_gap = sum(gaps) / len(gaps)
        return config.W_FAST_CADENCE if mean_gap < config.CADENCE_MIN_GAP else 0.0

    # --- combine everything ---

    def score(self, client_id: str, request) -> float:
        return (
            self._signal_rate_breach(client_id)
            + self._signal_fast_cadence(client_id)
            + signal_user_agent(request)
            + signal_path_scanning(request)
            + signal_bad_ja3(request)
        )

    def classify(self, client_id: str, request) -> Verdict:
        if self.sticky and client_id in self.flagged:
            return Verdict.SUSPICIOUS                          # already caught -> stays trapped
        total = self.score(client_id, request)
        if total >= config.SUSPICION_THRESHOLD:
            if self.sticky:
                self.flagged.add(client_id)
            return Verdict.SUSPICIOUS
        return Verdict.NORMAL
```

**What this does:** computes a per-request suspicion score from independent signals and applies
the same sticky-flag logic Stage 3 introduced. It exposes the **same `.flagged` set** the admin
`refresh-honeypot` route already clears — so the control plane keeps working with no edits.
**How it talks to other files:** `lb.py` calls `classify(client_id, request)` exactly as before;
it reads signals off the `request` object that was *always* passed in (Stage 2 deliberately put
`request` in the signature for this moment). It never imports `lb.py`.

### 3.3 `lb.py` — the one-line classifier swap (EDIT)

The detection upgrade itself is **one line** — swap the classifier. (Routing + a small `handle()`
branch also change, but those belong to the two test-found fixes in §3.5–§3.6, not to detection.)

```python
# Stage 2/3:  classifier = RateBasedClassifier(limiter, sticky=True)
# Stage 4: swap to the multi-signal behavioral classifier — same interface.
from classifier import BehavioralClassifier      # add to imports
classifier = BehavioralClassifier(limiter, sticky=True)
```

**Why this is the headline of the stage:** you upgraded detection from 1 signal to 5, and the
forwarding/cache/honeypot code didn't move. That's the Strategy pattern paying rent — exactly the
"program to interfaces" decision from DECISIONS.md. Swapping back is one line.

### 3.4 `honeypot.py` — realism: live-looking envelope, frozen data (EDIT)

The frozen snapshot's **product data stays frozen** (the deception must be consistent), but we
dress each response so it isn't byte-identical: a fresh `served_at` timestamp and a little random
latency. Crucially, we **never mutate the cached snapshot** — we decorate a shallow copy on the
way out, so the next read re-dresses from the same frozen base.

```python
# honeypot.py  (Stage 4 version)
import asyncio
import random
import time

import config


class Honeypot:
    def __init__(self, cache, fetch_fn) -> None:
        self.cache = cache
        self.fetch_fn = fetch_fn

    async def serve(self, key: str):
        snapshot = await self.cache.get_snapshot(key)
        if snapshot is None:
            data = await self.fetch_fn()              # eager fill, once
            await self.cache.warm_snapshot(key, data)
            snapshot = data
        return await self._dress(snapshot)            # v4: live-looking envelope

    async def _dress(self, snapshot):
        # 1. Latency jitter: a real backend never answers in a flat, identical time.
        await asyncio.sleep(random.uniform(config.HONEYPOT_JITTER_MIN,
                                           config.HONEYPOT_JITTER_MAX))
        # 2. Synthetic served_at advances every read, so responses aren't byte-identical —
        #    WITHOUT touching the frozen product data (the lie stays consistent).
        dressed = dict(snapshot)                      # shallow copy; never mutate the snapshot
        dressed["served_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return dressed
```

**What this does:** keeps the catalog frozen (prices, names, ids never change for a trapped
attacker) while making the *envelope* look alive. **How it talks to other files:** unchanged —
`lb.py` still calls `honeypot.serve(config.CACHE_KEY)` and wraps the result with the
`X-Served: honeypot` header. The realism is fully contained inside `Honeypot`.

> **Why not jitter the data too?** You chose timestamps + latency only (DECISIONS.md decision 8).
> Varying product numbers risks the attacker spotting impossible values (stock that changes but
> never sells) — a *worse* tell than static data. Timestamp + latency is the safe realism.

### 3.5 `lb.py` — catch-all routing so the path signal actually works (Problem 1 fix) (EDIT)

**Problem (found during testing):** `handle()` was registered only for `GET /products`, so the
classifier never saw any other path — a scanner probing `/.env` got a plain 404 and was never
scored, leaving `signal_path_scanning` as dead code. **Fix:** make `handle()` a **catch-all**,
registered *after* the specific routes, and give it a small branch for non-`/products` paths.

**(a) Route registration — specific first, catch-all last:**
```python
def make_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/products", handle)                  # 1. specific: real data endpoint
    app.add_routes(make_admin_routes(cache, classifier, write_db_fn=write_item_to_db))  # 2. control plane
    app.router.add_route("*", "/{tail:.*}", handle)          # 3. catch-all: every OTHER path → classifier
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app
```
aiohttp returns the **first matching route**, so order is what keeps this correct:
`GET /products` → route #1; `PUT /admin/products/1` → route #2 (its own handler, never the
catch-all); anything else (e.g. `/.env`, `/admin`) → route #3 → `handle()` → classifier.

**(b) `handle()` — one new branch** (everything else is the Stage 3 body, unchanged):
```python
async def handle(request: web.Request) -> web.Response:
    client_id = resolve_client_id(request)

    # Single decision point — now sees ALL paths thanks to the catch-all.
    if classifier.classify(client_id, request) == Verdict.SUSPICIOUS:
        try:
            data = await honeypot.serve(config.CACHE_KEY)
        except NoHealthyBackendError:
            return web.json_response({"error": "no healthy backends"}, status=503)
        return web.json_response(data, headers={"X-Served": "honeypot"})

    # NEW: only /products is a real endpoint. A NORMAL client on any other path = harmless 404.
    if request.path != "/products":
        return web.json_response({"error": "not found"}, status=404)

    # ... unchanged Stage 3 real-user live-cache path below ...
```
So a flagged probe is sent to the honeypot (scored via the path signal); an innocent typo on an
unknown path just gets a 404 — but **either way it passed the classifier first**, which is the
whole point.

### 3.6 `admin.py` — authenticate the control plane with one id/password (Problem 2 fix) (EDIT)

**Problem (found during testing):** behavior can't tell a real admin from an attacker, and the
`/admin/*` routes had **no auth** — anyone who knew the URL could change inventory or clear the
honeypot. **Fix:** require a single operator **id/password** (HTTP Basic Auth) on every admin
route. Identity (credentials) is what authorizes an admin; the behavioral classifier only judges
the anonymous data plane.

```python
# admin.py  (Stage 4 additions)
import base64
import config
from aiohttp import web


def _unauthorized():
    return web.json_response(
        {"error": "unauthorized"},
        status=401,
        headers={"WWW-Authenticate": 'Basic realm="control-plane"'},
    )


def admin_only(handler):
    """Wrap an admin handler so it requires the operator id/password (HTTP Basic Auth)."""
    async def wrapper(request):
        header = request.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                user, _, password = base64.b64decode(header[6:]).decode().partition(":")
            except Exception:
                return _unauthorized()
            if user == config.ADMIN_USER and password == config.ADMIN_PASS:
                return await handler(request)        # authorized -> run the real handler
        return _unauthorized()
    return wrapper
```

Apply it to **every** control-plane route — inventory writes, honeypot reset, live-cache clear:
```python
    routes = [
        web.post("/admin/refresh-honeypot", admin_only(refresh_honeypot)),
        web.post("/admin/clear-live",       admin_only(clear_live)),
        web.put("/admin/products/{id}",     admin_only(update_product)),   # write-through, now guarded
    ]
    return routes
```

**Why this cleanly separates admin from attacker:**
- A **real admin** sends the id/password → authorized → their delete/update runs, and they
  **never touch the classifier** (admin routes aren't `handle()`).
- An **attacker** probing `/admin/...` without creds → `401`; probing some *other* unknown path
  → falls to the catch-all → scored as recon. The `/admin` entry in `SUSPICIOUS_PATHS` now only
  ever fires on the anonymous data plane, never on a legitimate authenticated operator.

> **Honest limitation:** Basic Auth sends the password base64-encoded, *not encrypted* — it's only
> safe over **HTTPS**. On plain HTTP (our current setup) anyone sniffing the wire can read it. It's
> a real, simple auth mechanism for the learning project; production needs TLS + hashed/stored
> secrets (or a token/OIDC). Recorded in §7.

---

## 4. Run it

No new processes. Same as Stage 3.5 (or Stage 3 if you skipped the DB tier):

```powershell
# Redis running (Stage 3, §2). DB only if you did Stage 3.5.
python db.py --port 9000          # terminal 0  (Stage 3.5 only)
python backend.py --port 8001     # terminal 1
python backend.py --port 8002     # terminal 2
python backend.py --port 8003     # terminal 3

# OPTIONAL: set your own admin password before starting the LB (else it's "change-me-please").
$env:ADMIN_USER = "admin"; $env:ADMIN_PASS = "s3cret"
python lb.py                      # terminal 4  (BehavioralClassifier + catch-all + admin auth)
```

---

## 5. Manual verification

> Use a **fresh `X-Client-Id` per check** so a sticky flag from one test doesn't bleed into the
> next (or call `POST /admin/refresh-honeypot` between checks to reset flags).

### Check A — a normal user is NOT flagged (low false positives)
```powershell
curl.exe -s -i -H "X-Client-Id: realuser" -A "Mozilla/5.0 (Windows NT 10.0)" http://localhost:8000/products
```
- [ ] `X-Cache: MISS` then `HIT` on a repeat — served the **live** path. A browser-like UA, a
      normal path, no bad JA3, under the rate limit → score 0 → `NORMAL`.

### Check B — a single weak signal is tolerated (score below threshold)
```powershell
# Bad UA alone = 0.6 < 1.0
curl.exe -s -i -H "X-Client-Id: weak1" -A "sqlmap/1.5" http://localhost:8000/products
# Bad JA3 alone = 0.7 < 1.0
curl.exe -s -i -H "X-Client-Id: weak2" -H "X-JA3: e7d705a3286e19ea42f587b344ee6865" http://localhost:8000/products
```
- [ ] **Both still served the live path** (`X-Cache` header present, no `X-Served: honeypot`).
      One weak signal isn't enough — this is the false-positive protection.

### Check C — combined weak signals trip the trap ⭐ (the stealthy attacker)
```powershell
# Bad UA (0.6) + bad JA3 (0.7) = 1.3 >= 1.0  — in ONE request, never breaching the rate limit
curl.exe -s -i -H "X-Client-Id: stealthy" -A "sqlmap/1.5" -H "X-JA3: e7d705a3286e19ea42f587b344ee6865" http://localhost:8000/products
```
- [ ] Response carries **`X-Served: honeypot`**. A low-and-slow attacker who *never* tripped the
      rate limiter got caught by the *combination* of signals — the entire reason v4 exists.
- [ ] (Alt combo) UA (0.6) + a recon path (0.5) = 1.1 also trips:
      `curl.exe -s -i -H "X-Client-Id: stealthy2" -A "nikto" http://localhost:8000/.env`
      (`/.env` reaches the classifier via the §3.5 catch-all; the path signal adds 0.5.)

### Check D — honeypot realism: live-looking, but frozen data
```powershell
# stealthy is already trapped (sticky). Read 3 times, ~1s apart:
curl.exe -s -H "X-Client-Id: stealthy" -A "sqlmap/1.5" -H "X-JA3: e7d705a3286e19ea42f587b344ee6865" http://localhost:8000/products
curl.exe -s -H "X-Client-Id: stealthy" -A "sqlmap/1.5" -H "X-JA3: e7d705a3286e19ea42f587b344ee6865" http://localhost:8000/products
curl.exe -s -H "X-Client-Id: stealthy" -A "sqlmap/1.5" -H "X-JA3: e7d705a3286e19ea42f587b344ee6865" http://localhost:8000/products
```
- [ ] `served_at` is **different** on each response (the envelope looks live)...
- [ ] ...but the **products are identical** every time (prices/names/ids frozen — the lie holds).
- [ ] Responses don't all return instantly — the **latency varies** (jitter). Eyeball it, or time
      it: `Measure-Command { curl.exe -s -H "X-Client-Id: stealthy" -A "sqlmap/1.5" -H "X-JA3: e7d705a3286e19ea42f587b344ee6865" http://localhost:8000/products }` run a few times shows differing durations.

### Check E — the rate-breach flood still works (backward compatibility)
```powershell
python attack.py 60 http://localhost:8000/products flooder      # hammers => rate breach (1.0) alone trips
curl.exe -s -i -H "X-Client-Id: flooder" http://localhost:8000/products
```
- [ ] `X-Served: honeypot`. A pure flood (no bad UA/JA3) still trips on the rate-breach signal
      alone — Stage 2/3 behavior preserved, now as just one signal among five.

### Check F — sticky + admin reset still work (now requires the admin password)
```powershell
# Admin routes now need -u user:pass (HTTP Basic Auth):
curl.exe -s -u admin:change-me-please -X POST http://localhost:8000/admin/refresh-honeypot
curl.exe -s -i -H "X-Client-Id: stealthy" -A "sqlmap/1.5" http://localhost:8000/products
```
- [ ] After reset, `stealthy` with only the UA signal (0.6) is **released to the live path** —
      the `.flagged` set was cleared by the admin route, proving the classifier plugs into the
      control plane unchanged. (Use your `ADMIN_PASS` if you overrode the default.)

### Check G — recon paths are now scored (Problem 1 fix verified)
```powershell
# Bad UA (0.6) + recon path (0.5) = 1.1 — the path signal can finally fire thanks to the catch-all
curl.exe -s -i -H "X-Client-Id: probe" -A "nikto" http://localhost:8000/.env
# A normal user typo'ing an unknown path is NOT trapped — just a 404 (passed the classifier, scored 0):
curl.exe -s -i -H "X-Client-Id: realuser" -A "Mozilla/5.0" http://localhost:8000/nope
```
- [ ] The `nikto` + `/.env` request gets **`X-Served: honeypot`** (path signal now reachable).
- [ ] The normal `/nope` request returns a plain **404**, no honeypot — proving the catch-all
      scores everyone but only traps the suspicious.

### Check H — the control plane requires the admin password (Problem 2 fix verified)
```powershell
# No credentials -> rejected:
curl.exe -s -i -X PUT http://localhost:8000/admin/products/1 -H "Content-Type: application/json" -d "{\"price\":9.99}"
# Wrong credentials -> rejected:
curl.exe -s -i -u admin:wrong -X POST http://localhost:8000/admin/clear-live
# Correct credentials -> allowed:
curl.exe -s -i -u admin:change-me-please -X POST http://localhost:8000/admin/clear-live
```
- [ ] First two return **`401 Unauthorized`** (with a `WWW-Authenticate` header).
- [ ] The third succeeds — only the holder of the id/password can change inventory or clear the
      caches. An attacker who knows the URL but not the password is locked out.

### Check I — `handle()`'s data logic never changed (the interface payoff)
- [ ] Compare to your Stage 3 `lb.py`: the live-cache / forwarding / honeypot **logic** is
      byte-identical. The only `lb.py` changes are the classifier swap (§3.3) and the routing +
      one `handle()` branch from the Problem-1 fix (§3.5). The Strategy pattern still earned its keep.

---

## 6. Edge cases this stage must handle

| Edge case | How it's handled | How to test |
|-----------|------------------|-------------|
| **False positive on an odd-but-real client** | No single weak signal trips the threshold; it takes corroborating signals (weights sum ≥ 1.0). Tune `SUSPICION_THRESHOLD`/weights to move the precision/recall line. | Check B — one weak signal stays NORMAL. |
| **Spoofed User-Agent** | UA is intentionally a *weak* (0.6) signal — easily faked, so it can't flag alone. JA3 and cadence are harder to spoof and corroborate it. | Set a browser UA on an otherwise-malicious request; it needs another signal to trip. |
| **Sticky flag bleed across tests** | Once flagged, a client stays flagged (sticky). Use a fresh `X-Client-Id` per check or `POST /admin/refresh-honeypot`. | Check F resets; Check D relies on the prior sticky flag. |
| **Cadence cold start** | The first request from a client has no prior timestamp, so `_signal_fast_cadence` returns 0 (needs ≥2). It only contributes once history exists. | First-ever request is never flagged on cadence alone. |
| **Cadence memory growth** | `_recent` keeps a bounded `deque(maxlen=CADENCE_WINDOW)` per client; entries for idle clients persist. For this project that's fine; note an LRU/TTL eviction would bound it in production. | Conceptual — note it; not a runtime failure. |
| **Snapshot mutation bug (avoid!)** | `_dress` shallow-copies before adding `served_at`; it never writes back to Redis. The frozen data must stay frozen across reads. | Check D — products identical, `served_at` differs. |
| **Realism gives the trap away** | Only the envelope varies (timestamp + latency); product numbers stay fixed. Varying the data risks impossible values — a worse tell. | Check D — data frozen. |
| **Real JA3 not implemented** | Documented limitation: JA3 is *simulated* via `X-JA3`. Real JA3 needs TLS termination (§7). The classification logic is real; only the fingerprint *source* is stubbed. | N/A — design note. |
| **Catch-all swallows real routes** | aiohttp matches the **first** route registered; specific routes (`/products`, `/admin/*`) are added *before* the `"/{tail:.*}"` catch-all, so they always win. The catch-all only receives genuinely unmatched paths. | Check G — `/products` and `/admin/...` still hit their own handlers; `/.env` hits the catch-all. |
| **Unauthenticated admin call** | Every `/admin/*` route is wrapped in `admin_only`; missing/wrong credentials return `401`. Identity, not behavior, gates the control plane. | Check H — no/wrong creds → 401, correct creds → 200. |
| **Admin password on plain HTTP** | Basic Auth base64-encodes (does not encrypt) the password — only safe over HTTPS. On plain HTTP it's sniffable; documented as a stub pending TLS. | §3.6 note; §7 limitation. |

---

## 7. What you learned / what's next

**Concepts covered in Stage 4:**
- **Weighted multi-signal anomaly detection** — combining independent weak signals into a
  confident verdict, and the **precision/recall trade-off** you tune with weights + threshold.
- **HTTP-layer fingerprinting** — User-Agent, path-based recon detection, and request-cadence
  timing as behavioral signals (the L7 cousin of JA3).
- **The value of programming to an interface** — upgrading detection from 1 signal to 5 changed
  one line of `lb.py`; the data path never moved.
- **Deception realism** — making a static, frozen response look live without breaking the lie
  (dynamic envelope, frozen payload).

**Honest limitations (state these in interviews — they're strengths):**
- **JA3 is simulated.** Real JA3 reads the TLS ClientHello, so the LB would have to **terminate
  TLS** and parse handshake bytes before OpenSSL — a thin TCP pre-parser + self-signed cert +
  asyncio TLS plumbing. The *classification* logic here is real; only the fingerprint *source* is
  a header stub. Wiring real JA3 is the natural follow-up.
- **Signals are heuristic.** UA and cadence are spoofable; that's *why* they're weighted low and
  require corroboration. A determined attacker mimicking a browser at human cadence with a clean
  JA3 would evade — which is the honest ceiling of behavioral detection.
- **Auth is Basic Auth over plain HTTP.** A single id/password protects the control plane, but
  Basic Auth only base64-encodes the password — it must run over **HTTPS** to be safe. Production
  needs TLS + hashed/stored secrets (or tokens/OIDC) and likely per-operator accounts, not one
  shared password.

**Where this project could go next (beyond v4):**
- **Real JA3 / JA4** via a TLS-terminating front (the plumbing above).
- **Persistent + shared classifier state** (move `flagged`/cadence into Redis) so detection
  survives restarts and works across multiple LB instances.
- **Per-client score decay** so a one-off oddity ages out instead of accumulating forever.
- **Metrics/observability** — counts of NORMAL vs SUSPICIOUS, per-signal trip rates, a tiny
  dashboard — to *show* the detector working.
- **Docker** (DECISIONS.md decision 9) — containerize the whole stack once Docker is installed;
  the appendix in DECISIONS.md lists what changes.

> This is the last planned stage of the core project. With v4 done you have: a load balancer with
> health checks (v1), rate limiting + classification (v2), a Redis live cache + deceptive honeypot
> (v3), a single-source-of-truth DB with write-through + targeted invalidation (v3.5), and a
> smart, believable trap (v4). That's a complete, defensible system-design story.

---

## 8. Problems faced during testing (and how we resolved them)

These two issues were *found while testing Stage 4*, not designed up front. Both are now fixed in
the code above (§3.5 and §3.6).

### Problem 1 — the path-scanning signal never fired
- **The problem:** no matter what path we probed, `signal_path_scanning` never triggered. The LB
  registered `handle()` only for `GET /products`, so that was the *only* path the classifier ever
  saw (`request.path` was always `/products`). A scanner hitting `/.env` or `/admin` got a plain
  404 straight from aiohttp and was never scored — the signal was effectively dead code.
- **The approach we used:** make `handle()` a **catch-all** route
  (`app.router.add_route("*", "/{tail:.*}", handle)`) registered *after* the specific routes, plus
  one branch in `handle()` that 404s a *normal* client on an unknown path. Route order guarantees
  `/products` and `/admin/*` still hit their own handlers; only leftover paths fall through.
- **What we have now:** every request passes the classifier. A scanner probing `/.env` (with a
  corroborating signal) is scored and trapped in the honeypot; an innocent typo on an unknown path
  just gets a 404 — but both were inspected first. The path signal is finally live (Check G).

### Problem 2 — nothing separated a real admin from an attacker
- **The problem:** behavior alone can't tell a legitimate admin from an attacker, and the
  `/admin/*` control plane had **no authentication** — anyone who knew the URL could change
  inventory or clear the honeypot. Worse, `/admin` was both a recon signal *and* our real
  control-plane prefix, conflating the two.
- **The approach we used:** authenticate by **identity, not behavior**. We added a single operator
  **id/password** (HTTP Basic Auth) via an `admin_only` wrapper on every control-plane route
  (`update_product`, `refresh_honeypot`, `clear_live`). The classifier is left to judge only the
  anonymous data plane.
- **What we have now:** admin actions require the password — no/wrong credentials get `401`, only
  the correct id/password can write inventory or clear caches (Check H). An authenticated admin
  never touches the classifier; an unauthenticated `/admin` probe is rejected, and probes of other
  unknown paths are scored as recon. *Known limitation:* Basic Auth needs HTTPS to be safe (§7).
