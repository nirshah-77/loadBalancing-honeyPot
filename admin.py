# admin.py
# Control-plane routes: the "security engineer" manually manages the caches and the trap.
import base64
import logging
from aiohttp import web
from redis.exceptions import RedisError

import config

log = logging.getLogger("admin")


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


def make_admin_routes(cache, classifier=None, write_db_fn=None):
    async def refresh_honeypot(request):
        # Clears the frozen snapshot AND releases all sticky-flagged clients.
        try:
            await cache.clear_snapshot()
            if classifier is not None and hasattr(classifier, "flagged"):
                classifier.flagged.clear()
        except Exception:
            return web.json_response({"error": "cache unavailable"}, status=503)
        return web.json_response({"status": "honeypot snapshot cleared; flags reset"})

    async def clear_live(request):
        # Invalidate the live cache so real users immediately see updated backend data.
        try:
            await cache.clear_live()
        except Exception:
            return web.json_response({"error": "cache unavailable"}, status=503)
        return web.json_response({"status": "live cache cleared"})

    async def update_product(request):
        item_id = request.match_info["id"]

        # 1. Read the patch from the request body. Reject malformed JSON early.
        try:
            item = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON body"}, status=400)

        # 2. Write to the DB FIRST — the source of truth. If this fails, nothing was
        #    invalidated, so the cache is still coherent with the (unchanged) DB.
        if write_db_fn is not None:
            try:
                db_result = await write_db_fn(item_id, item)
            except Exception as e:
                log.error("write-through: DB write failed for item %s: %s", item_id, e)
                return web.json_response(
                    {"error": "db write failed", "detail": str(e)}, status=502
                )
            if db_result.get("error"):                      # e.g. DB returned 404 not-found
                return web.json_response(db_result, status=404)
        else:
            return web.json_response({"error": "write-through callback is not configured"}, status=500)

        # 3. Targeted invalidation: drop only live:product:<id> + the live:products list blob.
        #    Other hot items survive. Policy: if this fails, the DB is already updated but
        #    the cache is stale -> HARD ERROR so the operator retries.
        try:
            await cache.invalidate_item(item_id)
        except RedisError as e:
            log.error("write-through: invalidation failed for item %s: %s", item_id, e)
            return web.json_response(
                {
                    "error": "cache invalidation failed after DB write",
                    "detail": str(e),
                    "hint": "DB is updated; retry this request to re-invalidate the cache",
                    "item_id": item_id,
                },
                status=502,
            )
        except Exception as e:
            log.error("write-through: general invalidation exception for item %s: %s", item_id, e)
            return web.json_response(
                {
                    "error": "cache invalidation failed after DB write due to unexpected error",
                    "detail": str(e),
                    "hint": "DB is updated; retry this request to re-invalidate the cache",
                    "item_id": item_id,
                },
                status=502,
            )

        # 4. Honeypot snapshot is never touched here — it stays frozen by design.
        # 5. Success.
        return web.json_response({"status": "updated", "product": db_result.get("product")})

    return [
        web.post("/admin/refresh-honeypot", admin_only(refresh_honeypot)),
        web.post("/admin/clear-live", admin_only(clear_live)),
        web.put("/admin/products/{id}", admin_only(update_product)),
    ]
