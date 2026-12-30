"""The four hub calls this loader needs."""

import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx


class Hub:
    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(
            base_url=url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
            transport=transport or httpx.HTTPTransport(retries=2),
        )

    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        # Every request here is a read or a repeatable upsert, so a retry is safe.
        for attempt in range(4):
            response = self.http.request(method, path, **kwargs)
            if response.status_code not in {429, 500, 502, 503, 504} or attempt == 3:
                break
            time.sleep(2**attempt)
        response.raise_for_status()
        return response

    def files(self, prefix: str) -> list[str]:
        keys, cursor = [], None
        while True:
            params = {"prefix": prefix} | ({"cursor": cursor} if cursor else {})
            page = self._send("GET", "/v1/files", params=params).json()
            keys += [o["key"] for o in page["objects"]]
            cursor = page.get("cursor")
            if not cursor:
                return keys

    def download(self, key: str, path: Path) -> None:
        path.write_bytes(self._send("GET", f"/v1/files/{quote(key)}").content)

    def rows(self, table: str, columns: list[str]) -> list[dict]:
        body = {"table": table, "columns": columns, "since": "", "limit": 200}
        out = []
        while True:
            page = self._send("POST", "/v1/rows/pull", json=body).json()
            out += page["rows"]
            if page["next_cursor"] is None:
                return out
            body["after"] = page["next_cursor"]

    def upsert(self, table: str, rows: list[dict], size: int = 100) -> None:
        for i in range(0, len(rows), size):
            now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            batch = [{**r, "updated_at": now} for r in rows[i : i + size]]
            columns = sorted(batch[0])
            body = {"table": table, "columns": columns, "rows": batch}
            rejected = self._send("POST", "/v1/rows/push", json=body).json()["rejected"]
            # An update costs the hub more than a new row, so a batch can be over its budget.
            late = {r["id"] for r in rejected if r.get("rule") == "write-budget"}
            if len(late) < len(rejected) or (late and size == 1):
                raise RuntimeError(f"hub rejected {len(rejected)} rows of {table}: {rejected[:3]}")
            if late:
                self.upsert(table, [r for r in rows[i : i + size] if r["id"] in late], size // 2)
