# backend.py  (Stage 3.5 version)
# A stateless product-catalog API that reads from a central DB service.
import argparse
import aiohttp
from aiohttp import web

import config


def make_app(port: int) -> web.Application:
    routes = web.RouteTableDef()

    @routes.get("/products")
    async def products(request):
        session = request.app["session"]
        async with session.get(
            f"{config.DB_URL}/products",
            timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
        ) as resp:
            data = await resp.json()
        # served_by proves which backend the LB picked; products come from the shared DB.
        return web.json_response({"served_by": port, "products": data["products"]})

    @routes.get("/products/{id}")
    async def product(request):
        session = request.app["session"]
        pid = request.match_info["id"]
        async with session.get(
            f"{config.DB_URL}/products/{pid}",
            timeout=aiohttp.ClientTimeout(total=config.DB_TIMEOUT),
        ) as resp:
            return web.json_response(await resp.json(), status=resp.status)

    @routes.get("/health")
    async def health(request):
        return web.json_response({"status": "ok"})

    async def on_startup(app):
        app["session"] = aiohttp.ClientSession()

    async def on_cleanup(app):
        await app["session"].close()

    app = web.Application()
    app.add_routes(routes)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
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