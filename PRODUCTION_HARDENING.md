# Production Hardening — Cross-Stage Audit

This document is a deliberate audit of every stage guide, looking for things that are
**fine for the local learning project** but would compromise **security**, **privacy**, or
**throughput** in a production deployment.

It exists for the same reason Stage 4 keeps its "problems faced" section: in an interview,
the strongest answer to *"what's wrong with this?"* is to have already found the answers
yourself. None of these are bugs in the learning project — they are conscious simplifications
whose production cost is documented here.

Each finding follows the same shape used for Stage 4's two issues:
**Problem → Why it's fine here → Production-grade fix.**

---

## Cross-cutting theme: client identity

Three separate findings (#5, #7, #10) are really one question wearing three hats:

> **When you sit behind other proxies, how do you know who the client actually is — and why
> can you never trust what the client tells you?**

- The socket peer (`request.remote`) is the *nearest hop*, which behind a CDN/ingress is a
  proxy, not the user.
- `X-Forwarded-For` carries the real chain, but anyone can prepend fake entries, so you can
  only trust the segment of the chain you control (your own trusted proxies).
- Any client-supplied identity header (`X-Client-Id`) is fully attacker-controlled on the
  open internet.

This single thread ties Stages 1, 2, and 3 together and is the most interview-worthy idea in
the whole project.

---

## Stage 1 — Reverse proxy + round-robin

### 1.1 Open-proxy catch-all forwarding *(security)*
- **Problem:** The LB registers `add_route("*", "/{tail:.*}", handle)` and forwards every
  path and method to a backend with no allow-list.
- **Why it's fine here:** Backends are local toys; there is nothing to relay to.
- **Production fix:** Explicit route + method allow-list; reject anything not matched. (Stage 4
  already moved toward this with named routes + a catch-all that 404s unknown paths.)

### 1.2 Backends bind `0.0.0.0` *(security)*
- **Problem:** `web.run_app(..., host="0.0.0.0")` makes the backends directly reachable,
  bypassing the LB — and therefore bypassing rate-limiting, classification, and the honeypot.
- **Why it's fine here:** Single machine, single operator; the open port is on localhost.
- **Production fix:** Bind backends to a private interface / `127.0.0.1`, or enforce a network
  policy so only the LB can reach them. The LB must be the *only* ingress.

### 1.3 Full response-body buffering *(throughput)*
- **Problem:** `body = await resp.read()` loads the entire upstream response into memory before
  replying to the client.
- **Why it's fine here:** Responses are small JSON blobs.
- **Production fix:** Stream the response (`web.StreamResponse` / chunked passthrough) so memory
  stays flat regardless of body size.

### 1.4 Header loss on forward *(security + correctness)*
- **Problem:** `web.Response(body=body, status=..., content_type=...)` rebuilds the response and
  drops every other upstream header — `Cache-Control`, `Set-Cookie`, security headers like
  `Strict-Transport-Security`, etc.
- **Why it's fine here:** The toy backends don't set those headers.
- **Production fix:** Copy upstream headers through, stripping only hop-by-hop headers
  (`Connection`, `Transfer-Encoding`, `Keep-Alive`, ...).

### 1.5 No `X-Forwarded-For` added *(observability)*
- **Problem:** The LB forwards without recording the real client IP, so backends are blind to
  who the client is.
- **Why it's fine here:** Backends don't make per-client decisions.
- **Production fix:** Append the client IP to `X-Forwarded-For` (and set `X-Real-IP`) so
  downstream tiers can log and rate-limit correctly. Ties into #7.

### 1.6 No retry on backend 502 *(availability)*
- **Problem:** If the chosen backend errors, the request fails instead of retrying a different
  healthy backend.
- **Why it's fine here:** Health checks already exclude dead backends; transient errors are rare.
- **Production fix:** Bounded retry to the *next* backend on connection failure / 5xx, with a
  cap to avoid amplification.

---

## Stage 2 — Rate limiting

### 2.1 `client_id = request.remote` *(security / privacy — the big one)*
- **Problem:** Behind a proxy/CDN/ingress, `request.remote` is the *proxy's* IP. Every client
  collapses into one bucket (mass false-positive throttling). The naive fix — trusting
  `X-Forwarded-For` — lets anyone spoof the header and evade the limiter entirely.
- **Why it's fine here:** No proxy in front; the socket peer *is* the client.
- **Production fix:** Parse `X-Forwarded-For` but trust only the hops you control (configured
  trusted-proxy list); take the client IP as the left-most untrusted entry.

### 2.2 Unbounded per-client memory *(throughput → DoS)*
- **Problem:** The limiter's state dict grows one entry per unique client_id and never evicts.
  An attacker rotating IPs/IDs grows it without bound — the limiter becomes the DoS vector.
- **Why it's fine here:** A handful of test clients. (The Stage 2 edge-case table already flags
  this as "a real leak.")
- **Production fix:** TTL/LRU eviction of idle buckets, or a shared store with native expiry.

### 2.3 Per-process limiter state *(correctness at scale)*
- **Problem:** Counters live in one process's memory. Run two LB instances and a client gets
  N× their intended limit.
- **Why it's fine here:** Single process.
- **Production fix:** Shared counter store (Redis) so the limit is global across instances.

---

## Stage 3 — Redis honeypot cache

### 3.1 `X-Client-Id` trusted unconditionally *(security)*
- **Problem:** `resolve_client_id` reads the `X-Client-Id` header with no verification. On the
  open internet that lets an attacker pick any identity — shedding a "flagged" status or
  impersonating a known-good client.
- **Why it's fine here:** It's a deliberate dev affordance to make testing classification easy.
- **Production fix:** Derive identity server-side (trusted IP from #2.1, or an authenticated
  session/token). Never trust a client-supplied identity header from untrusted networks.

### 3.2 Redis `KEYS` in `clear_live` / `clear_snapshot` *(throughput)*
- **Problem:** `self.r.keys(...)` is O(N) over the whole keyspace and **blocks the entire Redis
  server** while it runs, stalling every other request.
- **Why it's fine here:** Tiny keyspace; the §3.2 comment already says "use SCAN in production."
- **Production fix:** `SCAN` cursor iteration, or maintain key-tracking sets so you delete by
  membership instead of scanning.

### 3.3 Cache stampede on expiry *(throughput)*
- **Problem:** When a hot key expires, all concurrent misses hit the DB for the same key at once.
- **Why it's fine here:** Low concurrency; the DB tier is in-memory and instant.
- **Production fix:** Single-flight / per-key lock so one request refills while others wait, or
  stale-while-revalidate.

---

## Stage 3.5 — In-memory DB tier

### 3.5.1 No auth on the DB tier (port 9000) *(security)*
- **Problem:** Same shape as Stage 4's admin gap, one layer down — anything that reaches port
  9000 can read or write the source of truth directly, bypassing the LB and the write-through
  invalidation path.
- **Why it's fine here:** Localhost-only, single operator.
- **Production fix:** Network isolation (private subnet) plus service-to-service auth between the
  LB and the DB tier; never expose port 9000 publicly.

---

## Stage 4 — Behavioral detection + honeypot (already audited)

The two issues found during Stage 4 testing — **catch-all routing** (the path-scanning signal
was dead code) and **missing admin authentication** — are documented and fixed in
`STAGE_4_GUIDE.md` §8. Remaining honest limitations already noted there:

- **Basic Auth must run over HTTPS** — credentials are base64-encoded, not encrypted; over plain
  HTTP they are trivially sniffed.
- **JA3 is simulated** via an `X-JA3` header — real JA3 fingerprinting requires TLS termination
  at the proxy, which this project doesn't do.
- **No app-layer DDoS protection** — per-client detection cannot stop distributed sources; that
  belongs at the network/CDN edge, a different layer.

---

## Priority view (if you only fix a few)

| # | Finding | Class | Severity |
|---|---------|-------|----------|
| 2.1 | `request.remote` identity behind proxy | security/privacy | High |
| 3.1 | `X-Client-Id` trusted unconditionally | security | High |
| 1.2 | Backends bind `0.0.0.0` (LB bypass) | security | High |
| 3.5.1 | No auth on DB tier | security | High |
| 1.1 | Open-proxy catch-all forwarding | security | Medium |
| 2.2 | Unbounded per-client memory | throughput/DoS | Medium |
| 3.2 | Redis `KEYS` blocking | throughput | Medium |
| 1.3 | Full-body buffering | throughput | Medium |
| 1.4 | Header loss on forward | security/correctness | Medium |
| 3.3 | Cache stampede | throughput | Low |
| 2.3 | Per-process limiter state | correctness | Low |
| 1.6 | No retry on 502 | availability | Low |
| 1.5 | No `X-Forwarded-For` | observability | Low |
