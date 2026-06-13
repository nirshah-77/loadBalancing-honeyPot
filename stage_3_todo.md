# Stage 3 To-Do List: Redis Cache & Honeypot Deception

This document lists the high-level bullet points of what needs to be done to implement **Stage 3** of the Smart Load Balancer with Honeypot.

## 1. Environment & Dependencies Setup
* [ ] Install/Ensure Redis is running locally (using Memurai on native Windows, Redis in WSL2, or Redis Cloud).
* [ ] Install the `redis` Python package (`pip install redis`).
* [ ] Add `redis>=5` to [requirements.txt](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/requirements.txt).

## 2. Configuration Updates
* [ ] Append Stage 3 caching settings to [config.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/config.py):
    * `REDIS_URL` (default to `"redis://localhost:6379"`)
    * `LIVE_TTL` (caching lifetime for normal users, e.g., 30s)
    * `CACHE_KEY` (logical key for the catalog, `"products"`)

## 3. Cache Management Layer
* [ ] Create [cache.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/cache.py) to wrap `redis.asyncio` and define a `Cache` class handling two logically separate cache pools:
    * **Live Cache (`live:<key>`)**: Store data for normal clients with a finite TTL (`EX` option).
    * **Honeypot Snapshot (`honeypot:<key>`)**: Store data for blocked/suspicious clients with an infinite TTL (no expiry).
    * **Helper Methods**: Implement clear methods (`clear_live()`, `clear_snapshot()`) and a closing method (`close()`).

## 4. Deception Core (Honeypot Logic)
* [ ] Create [honeypot.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/honeypot.py) containing the `Honeypot` class.
* [ ] Implement **Lazy-Trigger & Eager-Fill** strategy:
    * When a flagged client makes their first request, check if the snapshot cache is empty.
    * If empty, eagerly pull the full catalog from a backend once, save it to the honeypot cache with infinite TTL, and serve it.
    * Subsequent flagged requests are served directly from the frozen snapshot.

## 5. Control Plane (Admin Routes)
* [ ] Create [admin.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/admin.py) containing `/admin/...` endpoints:
    * `POST /admin/refresh-honeypot`: Invalidates the honeypot snapshot and releases all flagged clients.
    * `POST /admin/clear-live`: Invalidates the live cache keys so real users see new data immediately.

## 6. Sticky Traffic Classification
* [ ] Modify `RateBasedClassifier` in [classifier.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/classifier.py):
    * Add support for `sticky` flagging.
    * Maintain a set of `flagged` client IDs that are permanently routed to the honeypot until manually reset by the admin endpoint.

## 7. Load Balancer Integration
* [ ] Modify [lb.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/lb.py) to integrate caches and classify client paths:
    * Instantiate the Redis `Cache` and the `Honeypot` wrapper.
    * Add `fetch_products()` helper to retrieve data from a healthy backend via the strategy.
    * Add `resolve_client_id(request)` supporting the `X-Client-Id` testing header (falling back to peer IP).
    * Update route mapping: restrict the data path to `GET /products` (specialized path) and register `/admin` routes.
    * Update request handler `handle()` to split traffic based on classifier verdict:
        * **SUSPICIOUS**: Serve from `Honeypot` snapshot with `X-Served: honeypot` response header.
        * **NORMAL**: Check live cache. Return `X-Cache: HIT` if hit. On miss, fetch from backend, write to live cache, and return `X-Cache: MISS`.
    * Handle Redis outages gracefully (try-except blocks) so the system degrades to uncached backend fetches rather than returning 500 errors.
    * Properly open/close resources in application lifecycle hooks (`on_startup` and `on_cleanup`).

## 8. Backend Updates Support
* [ ] Modify [backend.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/backend.py):
    * Add `PUT /products` route to allow catalog updates on backends at runtime.
* [ ] Create [update.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/update.py):
    * Script to push catalog updates to all backends simultaneously (simulating dynamic changes).

## 9. Testing & Validation Scripts
* [ ] Modify [attack.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/attack.py) to accept an optional third argument for custom `X-Client-Id` header so multiple clients can be simulated from one test machine.
