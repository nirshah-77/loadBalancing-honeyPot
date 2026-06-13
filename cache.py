# cache.py
# Wraps Redis with two logical caches:
#   live:<key>     -> real users, FINITE ttl (set with EX)
#   honeypot:<key> -> attackers, INFINITE ttl (set with NO expiry) = frozen snapshot
import json
import redis.asyncio as aioredis


class Cache:
    def __init__(self, url: str) -> None:
        self.r = aioredis.from_url(url, decode_responses=True)

    # --- live cache (real users) ---
    async def get_live(self, key: str):
        val = await self.r.get(f"live:{key}")
        return json.loads(val) if val is not None else None

    async def set_live(self, key: str, value, ttl: int) -> None:
        await self.r.set(f"live:{key}", json.dumps(value), ex=ttl)  # EX = finite TTL

    async def clear_live(self) -> None:
        # Invalidate the live cache so the next real-user request re-fetches fresh from a backend.
        keys = await self.r.keys("live:*")
        if keys:
            await self.r.delete(*keys)

    # --- honeypot snapshot (attackers) ---
    async def get_snapshot(self, key: str):
        val = await self.r.get(f"honeypot:{key}")
        return json.loads(val) if val is not None else None

    async def warm_snapshot(self, key: str, value) -> None:
        # NO expiry -> frozen forever until manually cleared. This is the "TTL = inf" decision.
        await self.r.set(f"honeypot:{key}", json.dumps(value))

    async def clear_snapshot(self) -> None:
        # Small project: KEYS is fine. In production use SCAN to avoid blocking Redis.
        keys = await self.r.keys("honeypot:*")
        if keys:
            await self.r.delete(*keys)

    # --- per-item cache granularity ---
    async def get_item(self, item_id):
        val = await self.r.get(f"live:product:{item_id}")
        return json.loads(val) if val is not None else None

    async def set_item(self, item_id, value, ttl: int) -> None:
        await self.r.set(f"live:product:{item_id}", json.dumps(value), ex=ttl)

    async def invalidate_item(self, item_id) -> None:
        # Targeted: drop just this item and the list blob; leave all other items hot.
        await self.r.delete(f"live:product:{item_id}", "live:products")

    async def close(self) -> None:
        await self.r.aclose()
