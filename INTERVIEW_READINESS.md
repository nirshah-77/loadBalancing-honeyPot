# Interview Readiness — Smart Load Balancer + Honeypot

A single document to get interview-ready: your honest standing, the mistakes you repeated, how
to practice, and model answers to every question in the drill.

---

## 1. Overall learning score

**Raw average across the 17 questions drilled: ~2.9 / 5 (≈ 58%).**

But that number *undersells* you, and here's the honest why:

- Your raw understanding is **strong**. Every question about a decision you actually built and
  debugged scored a **4** (Q9 stateless backends, Q14 health checks, Q15 cache invalidation), and
  when you re-did the flagship "walk me through a request" question after one round of feedback,
  you went from **2 → 5**. You didn't learn anything new in those minutes — you just *retrieved*
  it cleanly. That's the whole story.
- Your gaps are **retrieval and formal vocabulary**, not comprehension. The lower scores
  (Q4 1.5, Q5 2.5, Q6 3, Q8 0, Q11 3, Q12 1.5) were all *named-concept* questions where you knew
  the shape but fumbled the exact mechanism, number, or term.

**Translation:** you are roughly **60% interview-ready today**, but the remaining 40% is the
*fast* kind of work — rehearsal and flashcards on top of understanding you already have — not the
slow kind (re-learning). A focused month closes most of it.

### The one pattern that explains everything

> **You score high when you speak from experience, low when you're asked to recite a concept.**

| Question type | Examples | Score |
|---|---|---|
| A decision you built & debugged | Q9, Q14, Q15, Q10-redo | 4–5 |
| A named concept / exact spec | Q4, Q5, Q6, Q8, Q11, Q12 | 0–3 |

Your understanding is **experiential, not yet formalized.** Closing the gap = attaching textbook
words and exact numbers to things you already understand in your hands.

---

## 2. Points you forgot more than once (review these first)

These are the mistakes that repeated across questions. Fix these six and your average jumps.

### A. You buried the headline — the deception/honeypot — *(Q1, Q2)*
Twice you opened by describing a generic "load balancer with rate limiting" and left out the one
thing that makes the project memorable.
> **Fix:** The honeypot/deception idea goes in the **first 20 seconds**, every time. "Instead of
> blocking suspicious clients, it traps them in a frozen, stale copy of the data so they get no
> signal they were caught."

### B. The DDoS overclaim — *(Q1, Q2)*
Twice you framed the threat as "requests that overwhelm the backends and make them unavailable" —
that's volumetric DDoS, which your system does **not** stop, and it walks you straight into your
weakest spot.
> **Fix:** Say "clients behaving **abusively** — scrapers, scanners, automated tools." It's
> **per-client misbehavior**, not flooding. (If asked about DDoS directly: see Q20 below.)

### C. You answered "why" but skipped the downside / the alternative — *(Q7, Q12, Q13)*
Three times a question had two halves ("why AND what's the cost", "why not the obvious
alternative") and you only did one half.
> **Fix:** Every design choice has a cost. **Always volunteer it.** Train the reflex: after you
> justify a decision, add "...the trade-off is..." or "...the alternative would be X, but I
> rejected it because...". Interviewers specifically probe whether you see your own downsides.

### D. Cache-tier confusion — *(Q9 tail, Q10 first attempt)*
You twice put the cache "on the backend." It isn't.
> **Fix, memorize as a hard rule:** *The cache is **Redis at the LB tier**. Backends are
> **stateless** — they hold no cache, they read the DB on every request.* (You fixed this in the
> Q10 redo — keep it fixed.)

### E. Named-concept mechanisms were fuzzy — *(Q5, Q6, Q11)*
Threads vs multiprocessing inverted; token bucket described as a rolling window; classifier
weights wrong and signals conflated.
> **Fix:** Flashcard the three mechanism cards below (Section 4). These are pure memorization.

### F. You claimed features that aren't actually implemented — *(Q13, Q17)*
"Removed manually by the security team", "the env-gated fix which I have implemented" — both
describe things that are **designed/documented, not deployed.**
> **Fix:** Say **"I designed and documented it"** or **"in production you'd want..."**. Never imply
> running code that doesn't exist — the follow-up "show me" will expose it. Honest scoping reads as
> *maturity*, not weakness.

---

## 3. How to practice (you're tired — here's the low-effort, high-return plan)

**Week 1 — Retrieval, not re-reading.**
- Read this document's model answers once.
- Then close it. Out loud, answer the **six recurring-mistake fixes** (Section 2) from memory.
- Do the **"walk me through a request"** flow (Q10 model below) out loud once a day until it comes
  out ordered on the first try. This single answer anchors half the interview.

**Week 2 — Flashcard the mechanism cards (Section 4).** Three cards. Five minutes a day.

**Week 3 — Full mock.** Have a friend ask all 28 in random order. No notes. Score yourself on the
two habits: (1) did I lead with deception / avoid the DDoS overclaim, (2) did I give the downside.

**Week 4 — Polish + repo.** Make sure it's a clean GitHub repo (README is done). Rehearse the
2-minute and 30-second pitches (already written in your notes) until automatic.

**The golden rule:** your problem is *saying it cold*, not *knowing it*. So practice = **speaking
out loud from memory**, never silent re-reading.

---

## 4. The three mechanism flashcards (memorize verbatim-ish)

**Card 1 — asyncio vs threads vs multiprocessing**
- LB is **I/O-bound** → "Python is slow" doesn't apply (that's CPU; the network dominates).
- **asyncio:** one thread, thousands of cheap concurrent connections, switches during I/O waits.
- **Threads:** work for I/O (GIL releases on I/O) but cost memory + context-switches → wasteful at
  thousands of connections.
- **Multiprocessing:** for CPU parallelism you don't have; also makes shared state (counters,
  cache) painful across processes.

**Card 2 — token bucket (and why it beats fixed-window)**
- Fixed-window flaw: **boundary burst** — 10 requests at the end of one window + 10 at the start of
  the next = 20 in ~2s, but each window sees only 10. Slips through.
- Token bucket: bucket holds up to **N tokens (capacity = burst tolerance)**, **refills at a steady
  rate (= sustained rate)**, each request spends one token, empty → throttle.
- Why it fixes the flaw: **no window edges to game** — refill is continuous, you can't reset your
  allowance by crossing a boundary.

**Card 3 — the six classifier signals (threshold = 1.0)**
| Signal | Weight |
|---|---|
| Rate-limit breach | 1.0 (alone = flag) |
| Bad JA3 fingerprint | 0.7 |
| Bad User-Agent (scanner tool, e.g. sqlmap) | 0.6 |
| Path scanning (`/.env`, `/admin`) | 0.5 |
| Fast cadence (inhuman gaps) | 0.4 |
| Empty User-Agent | 0.3 |
- One-liner: "No single weak signal trips it — only a **combination**, or one strong signal (rate
  breach). Weights = strength of evidence. The threshold is the **false-positive dial.**"

---

## 5. Model answer bank (all 28 questions)

### Tier 1 — Opener

**Q1 — Tell me about the project (1 min).**
> A reverse-proxy load balancer with a built-in honeypot. It does the usual — spreads traffic
> across healthy backends with health checks, rate-limits clients — but the twist is: instead of
> *blocking* clients it flags as suspicious, it traps them in a **frozen, stale copy of the data**
> served from Redis. They keep getting `200 OK` with plausible data that never updates, so they get
> no signal they were detected and waste time on stale info, while my real backends never feel
> their load. Three tiers — load balancer, stateless backends, a single-source-of-truth DB — built
> in asyncio because a load balancer is I/O-bound. I built it to learn how real systems make
> trade-offs, and the main pieces sit behind interfaces so they're swappable.

**Q2 — What problem does it solve? Who'd use it?**
> It shields backends from abusive clients — scrapers, scanners, automated tools — without giving
> them the feedback signal a block would. Primary reason for deception over blocking: a `403` tells
> the attacker they were caught, so they adapt; stale `200`s give them nothing to optimize against.
> Secondary benefit: you can study their behavior. Who'd use it: any web service that wants an
> inline protective reverse-proxy; the deception layer is the differentiator.

**Q3 — Why honeypot instead of blocking?** *(you scored 4 — keep it)*
> Three reasons. **One (core):** blocking is a signal — the attacker learns they were detected and
> rotates IP/tooling; deception removes that feedback loop. **Two:** you can collect intel on
> attacker behavior. **Three:** false positives — a wrongly-flagged real user isn't hard-denied;
> they still get served data, just stale, so they're never fully cut off.

### Tier 2 — Trade-offs

**Q4 — Why Python + asyncio? Isn't Python slow?**
> For CPU-bound work, yes — but a load balancer is **I/O-bound**: it spends ~95% of its life
> waiting on the network, not computing, so the GIL/raw speed isn't the bottleneck, the network is.
> asyncio handles thousands of concurrent connections on one thread, which is the right model for a
> proxy in any language. Pragmatically, I'm fluent in Python, so I could focus on the systems
> concepts rather than fighting the language.

**Q5 — Why asyncio, not threads/multiprocessing?** → *Card 1.*

**Q6 — Why fixed-window → token bucket?** → *Card 2.*

**Q7 — Why two caches, not one with a flag?**
> Mainly **isolation/safety**. The two have conflicting lifecycle rules — live must expire, the
> honeypot must never expire. Separate key prefixes (`live:` vs `honeypot:`) make it *impossible*
> for the never-expire logic, or a wildcard clear, to contaminate real users' data. Also, the
> honeypot is a **frozen point-in-time snapshot** — different data lineage, not the same entry
> served two ways. You *could* do one cache with a per-key flag, but then one bug can cross-
> contaminate both populations; physical separation rules that out by construction.

**Q8 — Why interfaces for strategy/limiter/classifier?**
> It's the **Strategy pattern** — program to the abstraction, not the implementation. It buys
> **one-line swappability** without touching routing code — which is exactly how I migrated
> fixed-window → token bucket (both implement the same `RateLimiter` interface). Plus open/closed
> principle, easy mocking for tests, and clean separation of concerns. Four interfaces:
> `LoadBalanceStrategy`, `RateLimiter`, `ClientClassifier`, cache layer.

**Q9 — Why stateless backends + DB service?** *(you scored 4 — keep it)*
> Originally each backend held its own data. Two problems: (1) **write fan-out** — updates had to
> hit every backend; (2) **inconsistency on partial failure** — if one update failed, that backend
> served stale data while others served fresh, so the answer depended on which backend you hit.
> Statelessness fixes both: **one place to write, every backend sees identical data instantly
> (consistency by construction)**, and backends can be **added/removed/restarted/scaled freely**
> because they hold no state. The cache with TTLs lives in **Redis at the LB**, not the backends.

### Tier 3 — Internals

**Q10 — Walk me through a `GET /products` request.** *(your redo scored 5 — this is the gold version)*
> 1. Request hits the **LB** on `:8000` (dev: `X-Client-Id` identifies the client).
> 2. **Rate limit** — token bucket. No token → `429`. A breach also feeds the classifier.
> 3. **Classify** — sum behavioral signals → `NORMAL` or `SUSPICIOUS` (sticky).
> 4. **Route:**
>    - **NORMAL → check live cache (Redis at LB).** HIT → return immediately, no backend touched.
>      MISS → pick a healthy backend round-robin → backend reads the **DB service (:9000)** → LB
>      stores result in Redis with **finite TTL** → return.
>    - **SUSPICIOUS → honeypot cache.** First hit → snapshot current data at **TTL ∞**
>      (lazy-trigger, eager-fill). Thereafter → frozen snapshot + latency jitter + `served_at`
>      dressing. Because the flag is **sticky**, every later request routes straight here.

**Q11 — How does classification score work?** → *Card 3.*

**Q12 — Why no single weak signal flags? Why weighted threshold?**
> Because any single weak signal is **ambiguous** — plenty of legit users have an empty User-Agent
> or hit `/admin` once. Flagging on one would trap real users in the honeypot. The threshold
> requires **corroboration** — several weak signals together, or one strong one (rate breach) — so
> I only act when confidence is high. Weights reflect how strongly each signal indicates malice;
> the threshold is the dial between catching attackers and false-positiving real users.

**Q13 — Does it stay flagged? Why, and the downside?**
> Yes — sticky. **Primary reason: evasion prevention** — if the flag decayed, an attacker could
> slow down, wait it out, and resume; stickiness makes revealing yourself a one-way door.
> Secondary: it preserves consistent deception and lets you study them. **Downside:** false
> positives become **permanent** — a wrongly-flagged real user is stuck with no automatic recovery,
> so in production you'd need a manual review-and-unflag path. Right now the flag just persists in
> an in-memory set — not auto-expired, not yet manually clearable in code.

### Tier 4 — Security

**Q14 — How does active health checking work, why active?** *(you scored 4 — keep it)*
> The LB polls each backend's `/health` on an interval. After a **FAIL threshold** of consecutive
> misses it's marked down and removed from the healthy pool; after a **RECOVER threshold** of
> successes it automatically rejoins — no manual intervention. Thresholds (not single failures)
> avoid **flapping** on a transient blip. Active beats passive because failure is detected *before*
> a real user is routed to the dead backend — passive would make the user eat the error. Cost is a
> little background traffic, which is fine.

**Q15 — What happens to caches on admin update? Why targeted?** *(you scored 4 — keep it)*
> Write to the DB, then invalidate **both** the item key `live:product:<id>` **and** the list key
> `live:products` (the list embeds a copy of the item, so it'd stay stale otherwise). Next request
> for that item misses, re-fetches from DB, repopulates. Targeted beats `clear_all()` because
> clearing everything evicts **hot, unchanged items too** — they all miss at once and **stampede**
> the DB. Targeted invalidation pays one re-fetch for the one thing that changed and keeps the rest
> warm.

**Q16 — Admin vs attacker, both hit `/admin`?**
> **Identity separates the admin from the attacker; behavior judges the anonymous data plane** —
> two questions, two places. The admin proves *who they are* via HTTP Basic Auth on the `/admin/*`
> routes (a separate **control plane** that never touches the classifier); no credentials → `401`,
> never reaches admin logic. An attacker has no credentials, so they're rejected *and* their `/admin`
> probing is scored as **path scanning** on the data plane. Identity is the thing an attacker can't
> fake; behavior is what you judge when there's no identity.

**Q17 — What's wrong with `X-Client-Id` in prod, and the fix?**
> It's client-supplied, so an attacker can set any value, shed their flag, or impersonate someone.
> Fix: **env-gated identity** behind an `IS_PROD` flag. Dev trusts `X-Client-Id` (I need it to
> simulate clients on one machine). Prod **ignores it** and reads the trusted upstream header
> (`CF-Connecting-IP`). The reason I can trust *that* is a **network lock** — the LB only accepts
> connections from Cloudflare's IPs, so only Cloudflare can set it; without that lock it'd be just
> as forgeable. I've **designed and documented** this; it's not deployed since the project stays
> single-machine.

**Q18 — Behind Cloudflare, how do you know the real client IP, and why can't you trust the header?**
> Cloudflare puts the real client IP in `CF-Connecting-IP` (and prepends to `X-Forwarded-For`). I
> read that — but only because of the **network lock**: the LB is configured to accept connections
> **only from Cloudflare's IP ranges** (or a Cloudflare Tunnel / authenticated origin pull). That's
> what makes the header trustworthy — a direct attacker can't reach the LB to forge it. The general
> rule: **never trust a forwarded header unless you control the hop that set it.** With
> `X-Forwarded-For` you only trust the right-most entries you know are your own proxies, and treat
> the left-most untrusted entry as the client.

**Q19 — JA3 is simulated. What is JA3, and what would real JA3 take here?**
> JA3 is a **fingerprint of the TLS Client Hello** — it hashes the ordered set of TLS parameters
> (version, cipher suites, extensions, elliptic curves) a client offers when starting an HTTPS
> handshake. Different tools/libraries produce different, recognizable hashes, so you can fingerprint
> *the client software* even without decrypting traffic — great for spotting bots/scanners that
> share a library. In my project it's **simulated** via an `X-JA3` header because I don't terminate
> TLS. Real JA3 would require the proxy to **terminate TLS itself** (be the HTTPS endpoint), capture
> the raw Client Hello before the handshake completes, and compute the hash — which means a TLS-aware
> layer, not plain HTTP. Honest limitation: a header is trivially spoofable; real JA3 is observed,
> not claimed.

**Q20 — Will it stop a DDoS? Be honest.**
> **No — and that's by design, it's the wrong layer.** My detection is **per-client**: it watches a
> single client's rate, paths, cadence, fingerprint. A DDoS is **distributed** — thousands of
> sources each sending a little, so no single client trips a threshold, and the sheer volume can
> exhaust the LB itself before any logic runs. DDoS defense belongs at the **network/CDN edge**
> (Cloudflare, scrubbing centers, anycast, SYN-flood protection, L3/L4 rate limiting) — upstream of
> an application-layer proxy like mine. What mine *does* stop is **per-client application-layer
> abuse**: scrapers, scanners, credential-stuffers. Knowing which layer owns which threat is the
> point.

**Q21 — One LB process holds rate-limit state in memory. What breaks with 3 LBs? Fix?**
> State is **per-process**, so with three LBs a client's requests get spread across them and each
> sees only a third of the traffic — effectively **3× the intended limit**, and a client flagged on
> one LB isn't flagged on the others. Fix: move shared state to a **shared store (Redis)** —
> rate-limit counters and the flagged set live there so all LB instances agree. (The cache is
> already in Redis, so that part already scales.) Then put a front-end distributor (DNS round-robin,
> anycast, or an L4 balancer) ahead of the LB fleet.

**Q22 — The per-client rate-limit dict never shrinks. Problem and fix?**
> It grows one entry per unique client and never evicts, so an attacker **rotating IPs/IDs grows it
> without bound** — the rate limiter itself becomes a **memory-exhaustion (DoS) vector.** Fix:
> bound it — **LRU eviction** (cap the number of tracked clients, drop least-recently-seen) plus
> **TTL expiry** of idle buckets. Or push the state into Redis with native key expiry, which also
> solves the multi-instance problem from Q21.

**Q23 — Why is Redis `KEYS` a problem? What instead?**
> `KEYS` is **O(N) over the entire keyspace and blocks the whole Redis server** while it runs —
> Redis is single-threaded, so every other client stalls until it finishes. On a large keyspace
> that's a latency spike or an outage. Use **`SCAN`** instead — a cursor that iterates in small
> non-blocking batches — or, better, **maintain a tracking set** of the keys you care about so you
> delete by membership instead of scanning at all.

**Q24 — What happens on a cache stampede, and how do you prevent it?**
> When a hot key expires, **many concurrent requests all miss at once and hammer the DB/backend for
> the same key simultaneously** — a thundering herd that can overload the origin right when the
> cache should be protecting it. Prevention: **single-flight / per-key lock** (an `asyncio.Lock`
> per key so only one request refetches while the rest wait for it), or **stale-while-revalidate**
> (serve the slightly-stale value while one background task refreshes it), or proactively refresh
> hot keys before expiry.

### Tier 6 — Brutal follow-ups

**Q25 — Weakest part of the project? What would you redo?**
> Honestly, the **client-identity model** and the **lack of real validation**. Identity leans on a
> spoofable header (dev affordance) and the project runs single-machine, untested, no load
> benchmarks — so my "production-like" claims are unproven. If I redid it: shared Redis state from
> day one (so it's multi-instance ready), an `IS_PROD` identity path built in (not just documented),
> a handful of tests, and a crude load benchmark so I can say "sustained X req/s, honeypot adds Y
> ms" with numbers. I'd also make the flagged set bounded and clearable. *(Framing it as a
> deeply-understood learning system, not a finished product, is the honest and stronger pitch.)*

**Q26 — The attacker realizes they're in the honeypot (data never changes). What do they do, and
how does your design hold up?**
> They'd try to **get a fresh identity** — rotate IP, change `X-Client-Id`/User-Agent — to escape
> the sticky flag and land back on live data. That's exactly where my **identity weakness bites**:
> if identity is forgeable, sticky flagging is escapable. So the design holds up *only as well as
> the identity layer underneath it* — which is why Q17/Q18 (trusted, unforgeable identity behind a
> network lock) matter so much. Defense-in-depth answer: tie the flag to something harder to rotate
> (real JA3, authenticated session, network-derived IP), and add detection for **identity-churn
> itself** (many fresh identities from one network = suspicious). Honest version: against a
> determined attacker who can cheaply rotate identity, per-client deception degrades — it's most
> effective against unsophisticated or cost-sensitive attackers.

**Q27 — A legit user is wrongly flagged and trapped. How would they ever know, and how do you
handle false positives?**
> They probably **wouldn't know** — that's the dark side of deception: a hard block at least tells
> them something's wrong, but stale `200`s look normal, so a false-positive user silently gets
> wrong data. That's the cost of stickiness (Q13). Handling: **(1)** tune the weighted threshold to
> minimize false positives in the first place (the threshold is exactly that dial); **(2)** add a
> manual **review-and-unflag** path and surface flagged clients to an operator; **(3)** consider a
> **decay/appeal** mechanism for borderline cases (vs permanent sticky for high-confidence ones);
> **(4)** log enough that a flagged-user complaint can be audited. It's a genuine
> detection-vs-user-experience trade-off with no free answer.

**Q28 — One more week — what would you add, and why that over something flashier?**
> Not a new feature — **proof it works.** I'd add (1) a clean GitHub repo polish + a load benchmark
> with real numbers, and (2) shared Redis state so it's genuinely multi-instance ready. Why over
> something flashier: my biggest credibility gap isn't *more features*, it's that nothing is
> **measured or validated** — a benchmark and a multi-instance story turn "I think it scales" into
> "here's the number." In an interview, one concrete metric beats one more half-built feature every
> time.

---

## 6. The bottom line

You understand this system *for real* — that's the hard part, and it's done. What's left is
**making it come out of your mouth cold:** lead with deception, never overclaim DDoS or
unimplemented features, always volunteer the downside, and memorize the three mechanism cards.
That's a month of *rehearsal*, not study. Your Q10 redo proved you can do it in minutes. Go be
ready.
