# honeypot.py
# Serves flagged clients from the frozen snapshot.
# Lazy TRIGGER: snapshot stays empty until the first malicious request arrives.
# Eager FILL: when triggered, load the whole dataset at once and freeze it (TTL=inf).
import asyncio
import random
import time

import config


class Honeypot:
    def __init__(self, cache, fetch_fn) -> None:
        self.cache = cache
        self.fetch_fn = fetch_fn  # async callable returning the full dataset to freeze

    async def serve(self, key: str):
        snapshot = await self.cache.get_snapshot(key)
        if snapshot is None:
            data = await self.fetch_fn()          # eager fill, once
            await self.cache.warm_snapshot(key, data)
            snapshot = data
        return await self._dress(snapshot)         # v4: live-looking envelope

    async def _dress(self, snapshot):
        # 1. Latency jitter: a real backend never answers in a flat, identical time.
        await asyncio.sleep(random.uniform(config.HONEYPOT_JITTER_MIN,
                                           config.HONEYPOT_JITTER_MAX))
        # 2. Synthetic served_at advances every read, so responses aren't byte-identical —
        #    WITHOUT touching the frozen product data (the lie stays consistent).
        dressed = dict(snapshot)                      # shallow copy; never mutate the snapshot
        dressed["served_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return dressed
