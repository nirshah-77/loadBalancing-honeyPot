# Error Correction Log

For each known problem: **where it lives** (stage + file/line), **what the code does**, **the
problem it causes**, and **the correction**. This is the actionable companion to
`PRODUCTION_HARDENING.md` (which explains the findings); this file tracks what we *do* about them.

**Status legend:** ✅ decided — will implement · ⏳ pending decision · ◻ open (not yet decided)

The audit numbers (#1–#13) match the original cross-stage list in `PRODUCTION_HARDENING.md`.

---

## Stage 1 — Reverse proxy + round-robin

### #2 Backends reachable by anyone (LB bypass) — ✅ decided
- **File:** `backend.py:122` / `STAGE_1_GUIDE.md` (`web.run_app(..., host="0.0.0.0")`); also
  `config.py` `LB_HOST = "0.0.0.0"` at `STAGE_1_GUIDE.md:115`.
- **What the code does:** backends bind `0.0.0.0`, so they listen on every network interface.
- **Problem due to it:** anyone who can reach the host can hit a backend *directly*, skipping the
  LB — and therefore skipping rate-limiting, classification, and the honeypot. The LB stops being
  the only door in.
- **Correction:** **private interface** — bind the backends to a private/loopback interface so
  **only the LB can reach them**. Backends listen on `127.0.0.1` (or a private subnet); the LB is
  the sole public ingress on its port.

### #6 No retry when a backend errors — ✅ decided
- **File:** `lb.py` `handle()` (forward path) / `STAGE_1_GUIDE.md`.
- **What the code does:** on a backend connection failure it returns 502 immediately.
- **Problem due to it:** a single transient backend hiccup is surfaced to the user as an error,
  even though other healthy backends could have served the request.
- **Correction:** **limited retry to the next healthy backend** on connection failure — try a
  *different* backend, with a small bounded retry count (e.g. up to 2 alternates) to avoid
  amplifying load. Only retry idempotent/connection-level failures, not application 5xx by default.

### #1 Open-proxy catch-all forwarding — ◻ open
- **File:** `lb.py` (`add_route("*", "/{tail:.*}", handle)`).
- **What the code does:** forwards every path and method to a backend with no allow-list.
- **Problem due to it:** the LB can be abused as a relay to anything the backends can reach.
- **Correction:** explicit route + method allow-list; 404/405 anything unmatched. (Stage 4 already
  moved this direction with named routes + a catch-all that 404s unknown paths.)

### #3 Full response-body buffering — ◻ open
- **File:** `lb.py` (`body = await resp.read()`).
- **What the code does:** reads the entire upstream body into memory before replying.
- **Problem due to it:** large or many concurrent responses spike memory.
- **Correction:** stream via `web.StreamResponse` / chunked passthrough.

### #4 Header loss on forward — ◻ open
- **File:** `lb.py` (`web.Response(body=..., status=..., content_type=...)`).
- **What the code does:** rebuilds the response and keeps only status + content-type.
- **Problem due to it:** drops `Cache-Control`, `Set-Cookie`, security headers, etc.
- **Correction:** copy upstream headers through, stripping only hop-by-hop headers.

### #5 No `X-Forwarded-For` added — ✅ decided (documented, not deployed)
- **File:** `lb.py` forward path / `STAGE_2_GUIDE.md:243` note.
- **What the code does:** forwards without recording the real client IP.
- **Problem due to it:** backends/downstream tiers can't see who the client is.
- **Correction:** the LB appends the client IP to `X-Forwarded-For` (and sets `X-Real-IP`) when
  forwarding, so downstream tiers can identify the client. Part of the same env-gated identity
  model as #7/#10 below.
- **Note:** this project stays on a single machine and will **not** be deployed to prod; the
  change is documented (and codeable behind `IS_PROD`) for interview readiness, not for real use.

---

## Stage 2 — Rate limiting

### #8 Unbounded per-client memory — ✅ decided
- **File:** `ratelimiter.py` (per-client state dict) / `STAGE_2_GUIDE.md`.
- **What the code does:** stores one bucket per client_id and never removes them.
- **Problem due to it:** an attacker rotating IPs/IDs grows the dict without limit — the rate
  limiter itself becomes a memory-exhaustion (DoS) vector.
- **Correction:** **LRU + TTL eviction** — cap the number of tracked clients (LRU evicts the
  least-recently-seen) and expire idle buckets after a TTL, so memory stays bounded.

### #7 `client_id = request.remote` — ✅ decided (documented, not deployed)
- **File:** `lb.py` / `STAGE_2_GUIDE.md:223` (`client_id = request.remote`).
- **What the code does:** uses the socket peer IP as the client identity.
- **Problem due to it:** behind a proxy/CDN every client looks like the proxy (one shared bucket);
  naively trusting `X-Forwarded-For` instead lets anyone spoof their identity and evade limits.
- **Correction:** **env-gated identity** (shared with #10). Identity source is selected by
  `config.IS_PROD`, set from the `APP_ENV` environment variable (defaults to `dev`):
  - **dev** → read `X-Client-Id` (the tester sets `realuser` / `attacker`; needed because every
    request on one machine comes from `127.0.0.1` and is otherwise indistinguishable).
  - **prod** → read the trusted upstream header (`CF-Connecting-IP`, or the trusted-proxy segment
    of `X-Forwarded-For`), which only Cloudflare can set.
- **Why prod's header is trustworthy:** a **network lock** — the LB only accepts connections from
  Cloudflare's IP ranges (same "only the trusted thing can reach me" principle as #2). Without that
  lock, `CF-Connecting-IP` would be just as forgeable as `X-Client-Id`.
- **Note:** stays single-machine; the prod branch will **never actually run** here. Documented and
  codeable behind `IS_PROD` purely for interview readiness.

### #9 Per-process limiter state — ◻ open
- **File:** `ratelimiter.py`.
- **What the code does:** counters live in one process's memory.
- **Problem due to it:** with multiple LB instances a client gets N× their limit.
- **Correction:** shared counter store (Redis) so the limit is global.

---

## Stage 3 — Redis honeypot cache

### #10 `X-Client-Id` trusted unconditionally — ✅ decided (documented, not deployed)
- **File:** `lb.py` / `STAGE_3_GUIDE.md:235-238` (`resolve_client_id` returns
  `request.headers.get("X-Client-Id") or request.remote`).
- **What the code does:** takes identity straight from a client-supplied header.
- **Problem due to it:** on the open internet an attacker can set any `X-Client-Id` — shedding a
  "flagged" status or impersonating a trusted client.
- **Correction:** **env-gated identity** (same fix as #7). The `X-Client-Id` header is honored
  **only when `config.IS_PROD` is false**; in prod it is ignored and identity comes from the
  trusted Cloudflare header instead. The dev affordance survives; the spoofing risk disappears in
  prod because the "lie button" is disabled.

  ```python
  def resolve_client_id(request):
      if config.IS_PROD:
          return request.headers.get("CF-Connecting-IP") or request.remote
      return request.headers.get("X-Client-Id") or request.remote   # dev only
  ```
  with, in `config.py`:
  ```python
  APP_ENV = os.environ.get("APP_ENV", "dev")   # default dev (safe on a laptop)
  IS_PROD = APP_ENV == "prod"
  ```
- **Note:** single-machine project; the prod branch will **never actually run** here. Kept for
  interview readiness — answers "the header is a dev affordance gated behind a trust flag that's
  off by default, the same model real proxies use for `X-Forwarded-For`."

### #11 Redis `KEYS` blocks the server — ◻ open
- **File:** `cache.py` `clear_live` / `clear_snapshot` (`self.r.keys(...)`).
- **What the code does:** scans the whole keyspace with `KEYS`.
- **Problem due to it:** `KEYS` is O(N) and blocks *all* Redis clients while it runs.
- **Correction:** `SCAN` cursor iteration, or maintain key-tracking sets.

### #12 Cache stampede on expiry — ◻ open
- **File:** `cache.py` / `lb.py` read path.
- **What the code does:** on a miss every concurrent request hits the DB for the same key.
- **Problem due to it:** thundering herd on hot-key expiry.
- **Correction:** single-flight / per-key lock, or stale-while-revalidate.

---

## Stage 3.5 — In-memory DB tier

### #13 No auth on the DB tier (port 9000) — ✅ decided
- **File:** `db.py:178` / `STAGE_3_5_GUIDE.md` (`web.run_app(..., host="0.0.0.0", port=9000)`);
  write path in `update.py`.
- **What the code does:** the DB service accepts reads/writes from anyone who can reach port 9000.
- **Problem due to it:** the source of truth can be read or modified directly, bypassing the LB and
  the write-through invalidation path.
- **Correction:** **service auth between LB and DB tier** — only an authenticated caller (the LB,
  holding a shared service credential/token) may update the DB. Combine with binding the DB tier to
  a private interface so it isn't publicly reachable in the first place.

---

## Stage 4 — Behavioral detection + honeypot

Already audited and fixed in `STAGE_4_GUIDE.md` §8 (catch-all routing; admin Basic Auth).
Remaining noted limitations: Basic Auth needs HTTPS; JA3 is simulated; no app-layer DDoS defense.

---

## Decided this round (to implement)

| # | Stage | Correction |
|---|-------|-----------|
| #2 | 1 | Private interface — only the LB can reach the backends |
| #6 | 1 | Limited retry to the next healthy backend on connection failure |
| #8 | 2 | LRU + TTL eviction of per-client limiter state |
| #13 | 3.5 | Service auth between LB and DB tier for writes |
| #5 | 1 | LB sets `X-Forwarded-For` / `X-Real-IP` (documented, not deployed) |
| #7 | 2 | Env-gated identity — trusted Cloudflare header in prod (documented, not deployed) |
| #10 | 3 | Env-gated identity — `X-Client-Id` honored only in dev (documented, not deployed) |

**Single-machine caveat:** #5/#7/#10 describe a prod path that this project will **never run** —
it stays on one machine. They are documented (and codeable behind `IS_PROD`) purely so the
client-identity story is interview-ready.
