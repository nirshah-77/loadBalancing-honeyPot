# backend.py
# A trivial product-catalog API. Run several copies on different ports.
import argparse
from aiohttp import web

# Hardcoded data — the content doesn't matter; the point is it's read-heavy & stale-tolerant.
PRODUCTS = [
    {"id": 1, "name": "Keyboard", "price": 49.99},
    {"id": 2, "name": "Mouse", "price": 19.99},
    {"id": 3, "name": "Monitor", "price": 199.99},
]


def make_app(port: int) -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/products")
    async def products(request):
        # "served_by" lets us SEE which backend answered — essential for verifying round-robin.
        return web.json_response({"served_by": port, "products": PRODUCTS})

    @routes.get("/health")
    async def health(request):
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.add_routes(routes)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    web.run_app(make_app(args.port), host="0.0.0.0", port=args.port)

# entire explanation
# import argparse
# from aiohttp import web

# argparse — reads command-line arguments (specifically --port)
# aiohttp — an async HTTP framework for building web servers/APIs

# make_app(port) -> this function binds and returns an aiohttp web application.
# served by : port_number. what is that port number
# Without served_by, all 3 responses would look identical and you'd have no way to verify the load balancer is actually distributing traffic.
# understood from here.

# Route 2: /health
# python@routes.get("/health")
# async def health(request):
#     return web.json_response({"status": "ok"})
# A standard health check endpoint. Load balancers ping this to know if a backend is alive before sending real traffic to it.

# __main__ — Entry Point
# pythonparser = argparse.ArgumentParser()
# parser.add_argument("--port", type=int, required=True)
# args = parser.parse_args()
# web.run_app(make_app(args.port), host="0.0.0.0", port=args.port)
# When you run this script, it reads the --port flag and starts the server on that port. host="0.0.0.0" means it accepts connections from any network interface, not just localhost.