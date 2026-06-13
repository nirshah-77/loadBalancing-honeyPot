# attack.py
# Fire N requests at a URL and report how many got each status code.
# Usage: python attack.py 50 http://localhost:8000/products
import asyncio
import sys
import aiohttp


async def main(n: int, url: str, client_id: str = None) -> None:
    counts: dict[int, int] = {}
    headers = {"X-Client-Id": client_id} if client_id else {}

    async with aiohttp.ClientSession() as session:
        async def hit():
            async with session.get(url, headers=headers) as r:
                counts[r.status] = counts.get(r.status, 0) + 1

        await asyncio.gather(*(hit() for _ in range(n)))

    print(f"Sent {n} requests to {url}")
    for status in sorted(counts):
        print(f"  HTTP {status}: {counts[status]}")


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    url = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000/products"
    client_id = sys.argv[3] if len(sys.argv) > 3 else None
    asyncio.run(main(n, url, client_id))
