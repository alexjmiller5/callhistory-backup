"""The one endpoint: load the newest snapshots now and answer with the counts."""

import hmac
import os
import threading

from fastapi import FastAPI, HTTPException, Request

from core.hub import Hub
from core.load import run


def web() -> FastAPI:
    # A Modal proxy token would open every app in the workspace; this token opens
    # only this endpoint. An unset token fails here, at start.
    expected = f"Bearer {os.environ['TRIGGER_TOKEN']}".encode()
    prefix = os.environ.get("ARCHIVE_PREFIX", "raw/call-history/")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    one_at_a_time = threading.Lock()

    @app.post("/")
    def load(request: Request) -> dict:
        given = request.headers.get("authorization", "").encode()
        if not hmac.compare_digest(given, expected):
            raise HTTPException(401)
        # Runs inside the request, so a failed load fails the caller's backup run
        # and its missing heartbeat raises the alert.
        with one_at_a_time:
            return run(Hub(os.environ["SOMA_HUB_URL"], os.environ["SOMA_HUB_TOKEN"]), prefix)

    return app
