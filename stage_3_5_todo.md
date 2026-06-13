# Stage 3.5 Overview: Shared In-Memory DB & Write-Through Caching

Stage 3.5 moves the application from independent, stateful backend catalog stores to a **single source of truth** architecture with a **write-through-then-invalidate** cache policy.

---

## The Problem in Stage 3
In Stage 3, each backend server maintains its own copy of the products list in memory. To update data, we had to run `update.py` to broadcast (fan-out) the changes to all three backends on ports 8001, 8002, and 8003. This is an anti-pattern:
* If one backend fails to update, users will see inconsistent data (different prices on round-robin routing).
* The application servers are **stateful**, meaning restarting them wipes mutations, and they don't share data.

---

## The Solution in Stage 3.5 (Architecture)

We will introduce a **dedicated in-memory database service** on port 9000 as the single source of truth:

```
        WRITE (operator)                                READ
  PUT /admin/products                            GET /products
        │                                              │
        ▼                                              ▼
  ┌─────────────────── LOAD BALANCER :8000 ───────────────────┐
  │  write-through:                          classify ─► live  │
  │   1. PUT to DB service                   cache (Redis)     │
  │   2. invalidate live cache                 │ hit ─► return │
  │   3. leave honeypot frozen                 │ miss          │
  └────────────────────────┬───────────────────┼──────────────┘
                             │                    ▼
                             │             backend (round-robin)
                             │                    │
                             ▼                    ▼
                      DB SERVICE :9000  ◄─────────┘  (stateless read from DB)
```

1. **DB Service (`db.py` on Port 9000)**: Runs as its own process. Holds the canonical catalog list in memory.
2. **Stateless Backends (`backend.py`)**: Backends no longer store their own hardcoded `PRODUCTS` list. On a cache miss, when the load balancer forwards to a backend, the backend does a `GET` request to the DB service on port 9000 to fetch the current catalog, stamps it with `served_by`, and returns it.
3. **Write-Through Orchestration on the Load Balancer**: Admin updates go through a single entry point on the LB: `PUT /admin/products`. The load balancer coordinates the write-through cache policy:
   * **Step 1:** Writes the new catalog data to the Database Service.
   * **Step 2:** Invalidates the live cache in Redis (`clear_live()`).
   * **Step 3:** The honeypot snapshot is **not** touched (stays frozen on the old version).

---

## Detailed Task Breakdown

### 1. Configuration Changes
* Add `DB_URL` (default `"http://localhost:9000"`) and `DB_TIMEOUT` (default `3`) to [config.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/config.py).

### 2. Create the Database Service
* Create [db.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/db.py):
  * Holds `DATA = {"products": [...]}`.
  * Exposes `GET /products`.
  * Exposes `PUT /products`.

### 3. Make Backends Stateless
* Modify [backend.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/backend.py):
  * Remove local hardcoded `PRODUCTS`.
  * Remove `PUT /products` endpoint (retire `update.py` since fan-out is no longer needed).
  * Implement `GET /products` to internally fetch from the DB service (`config.DB_URL`).

### 4. Implement Write-Through in the Load Balancer
* Modify [lb.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/lb.py):
  * Implement `write_products_to_db(products)` helper to push JSON catalog data to the DB.
  * Pass this helper function into the admin routes creation function.
* Modify [admin.py](file:///C:/Users/nirsh/OneDrive/Documents/Placement%20Prep/LoadBalancer_HoneyPot/admin.py):
  * Add a `PUT /admin/products` endpoint.
  * Implement the write-through logic inside:
    1. Read new products from request body.
    2. Write them to the DB.
    3. Invalidate Redis live cache.
    4. **Ensure the honeypot snapshot remains frozen.**
    5. Handle partial failures (e.g. if writing to the DB succeeds but Redis is down, return a status indicating the live cache invalidation failed, but DB is updated).

### 5. Retiring Legacy Files
* Delete `update.py` (optional, since updating is now handled cleanly through the LB's admin API).
