import json
import os
import sys
from pathlib import Path

import streamlit as st
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from sync.ozon_analytics import API_PATH, worker


async def ozon_analytics(request: Request) -> JSONResponse:
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or len(auth) != 50:
        return JSONResponse({}, status_code=401)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            return JSONResponse({}, status_code=413)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        return JSONResponse({}, status_code=400)
    if not isinstance(payload, dict) or payload.get("action") not in ("poll", "progress", "result"):
        return JSONResponse({}, status_code=400)
    result, status = await run_in_threadpool(worker, auth[7:], payload)
    return JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})


app = st.App(ROOT / "dashboard/app.py", routes=[Route(API_PATH, ozon_analytics, methods=["POST"])])

if __name__ == "__main__":
    app.run(config={"server.port": int(os.getenv("PORT", "8501")), "server.address": "0.0.0.0",
                    "server.headless": True})
