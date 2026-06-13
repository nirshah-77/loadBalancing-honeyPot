# update.py  --  usage: python update.py 99.99
# Pushes a new product catalog (with the given Keyboard price) to ALL backends, so that
# whichever backend the live cache fetches from returns the updated data.
import asyncio
import sys
import aiohttp

PORTS = [8001, 8002, 8003]


async def main(price: float) -> None:
    products = [
        {"id": 1, "name": "Keyboard", "price": price},
        {"id": 2, "name": "Mouse", "price": 19.99},
        {"id": 3, "name": "Monitor", "price": 199.99},
    ]
    async with aiohttp.ClientSession() as s:
        for p in PORTS:
            try:
                async with s.put(f"http://localhost:{p}/products", json={"products": products}) as r:
                    print(f"backend {p}:", (await r.json())["status"])
            except Exception as e:
                print(f"backend {p} failed to update: {e}")


if __name__ == "__main__":
    price = float(sys.argv[1]) if len(sys.argv) > 1 else 49.99
    asyncio.run(main(price))
