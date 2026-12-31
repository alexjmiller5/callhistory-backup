import json

import httpx
import pytest

from core.hub import Hub


def test_a_batch_over_the_write_budget_goes_out_again_in_smaller_parts():
    sent = []

    def answer(request):
        rows = json.loads(request.content)["rows"]
        over = len(rows) > 3
        if not over:
            sent.extend(r["id"] for r in rows)
        rule = (
            [{"id": r["id"], "rule": "validation", "retryable": True} for r in rows] if over else []
        )
        return httpx.Response(200, json={"rejected": rule})

    hub = Hub("https://hub.test", "t", httpx.MockTransport(answer))
    hub.upsert("things", [{"id": str(i)} for i in range(25)], 10)
    assert sorted(sent, key=int) == [str(i) for i in range(25)]


def test_any_other_rejection_fails():
    answer = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"rejected": [{"id": "1", "rule": "type"}]})
    )
    with pytest.raises(RuntimeError):
        Hub("https://hub.test", "t", answer).upsert("things", [{"id": "1"}])
