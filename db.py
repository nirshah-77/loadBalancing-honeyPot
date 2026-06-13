# db.py
# Dedicated in-memory "database" service. The ONE place canonical data lives.
# Backends read from it; the LB's admin write route writes to it.
import argparse
from aiohttp import web

# The canonical store — a plain dict held in this one process.
DATA = {
    "products": [
        {"id": 1, "name": "Keyboard", "price": 49.99},
        {"id": 2, "name": "Mouse", "price": 19.99},
        {"id": 3, "name": "Monitor", "price": 199.99},
    ]
}


def make_app() -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/products")
    async def get_products(request):
        return web.json_response({"products": DATA["products"]})

    @routes.put("/products")
    async def put_products(request):
        body = await request.json()
        DATA["products"] = body.get("products", DATA["products"])
        return web.json_response({"status": "db updated", "products": DATA["products"]})

    @routes.get("/products/{id}")
    async def get_product(request):
        try:
            pid = int(request.match_info["id"])
        except ValueError:
            return web.json_response({"error": "invalid product id format"}, status=400)
        item = next((p for p in DATA["products"] if p["id"] == pid), None)
        if item is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(item)

    @routes.put("/products/{id}")
    async def put_product(request):
        try:
            pid = int(request.match_info["id"])
        except ValueError:
            return web.json_response({"error": "invalid product id format"}, status=400)
        try:
            patch = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON body"}, status=400)
        for i, p in enumerate(DATA["products"]):
            if p["id"] == pid:
                DATA["products"][i] = {**p, **patch, "id": pid}
                return web.json_response({"status": "db updated", "product": DATA["products"][i]})
        return web.json_response({"error": "not found"}, status=404)

    app = web.Application()
    app.add_routes(routes)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    web.run_app(make_app(), host="0.0.0.0", port=args.port)
