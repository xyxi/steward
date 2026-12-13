"""Narrow HTTP binding for DSH's receipt preflight and operator stop."""
import secrets
from urllib.parse import quote

from starlette.responses import JSONResponse
from starlette.routing import Route

from roboscript.contracts.errors import InfraError, ToolError


def operator_routes(provider):
    # The native Ego client has a base URL but no bearer option. Use a fresh
    # random capability path on the loopback episode server, valid for its lifetime.
    prefix = "/operator/" + secrets.token_urlsafe(32)

    async def receipt(request):
        prediction = request.query_params.get("id")
        if not prediction:
            return JSONResponse({"error": "Missing receipt ID"}, status_code=400)
        try:
            response = await provider.request("GET", "/ego/receipt?id=" + quote(prediction, safe=""))
        except (InfraError, ToolError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse(response.json())

    async def stop(request):
        try:
            response = await provider.request("POST", "/skill/stop", {})
        except (InfraError, ToolError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        return JSONResponse(response.json())

    return prefix, [
        Route(prefix + "/ego/receipt", receipt),
        Route(prefix + "/skill/stop", stop, methods=["POST"]),
    ]
