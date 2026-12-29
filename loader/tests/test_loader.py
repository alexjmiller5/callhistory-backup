"""Synthetic snapshots only: every number, name and id here is made up."""

import gzip
import json
import sqlite3
import struct
from datetime import date

import httpx
import pytest

from core import parse, rows
from core.hub import Hub
from core.load import TABLE, run

T = 1_798_000_000.0
C = T - parse.COCOA
ANN, BOB = "+12125550101", "+12125550102"


def field(n, value):
    if isinstance(value, float):
        return bytes([n << 3 | 1]) + struct.pack("<d", value)
    if isinstance(value, int):
        return bytes([n << 3]) + bytes([value])
    value = value.encode() if isinstance(value, str) else value
    size, head = len(value), b""
    while size > 127:
        head, size = head + bytes([size & 127 | 128]), size >> 7
    return bytes([n << 3 | 2]) + head + bytes([size]) + value


def siri(call_id, app="net.whatsapp.WhatsApp", at=T, duration=0.0, direction=1, handle=ANN):
    call = b"".join(
        [field(1, "int-1"), field(2, "INStartCallIntent"), field(4, app), field(6, direction)]
        + [field(8, at), field(9, duration), field(11, '{"isGroup":false}'), field(13, call_id)]
    )
    person = field(1, handle) + field(4, '{"name":"Ann Example"}')
    return field(1, call) + field(2, field(1, "contactHandles") + field(2, person))


def apple_db(path, calls):
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, Z_ENT, Z_OPT, ZUNIQUE_ID, ZDATE,"
        " ZDURATION, ZCALLTYPE, ZORIGINATED, ZANSWERED, ZADDRESS, ZLOCATION, ZIMAGEURL, ZGROUP BLOB);"
        "CREATE TABLE ZHANDLE (Z_PK INTEGER PRIMARY KEY, ZNORMALIZEDVALUE, ZVALUE);"
        "CREATE TABLE Z_2REMOTEPARTICIPANTHANDLES"
        " (Z_2REMOTEPARTICIPANTCALLS, Z_4REMOTEPARTICIPANTHANDLES);"
    )
    handle = 0
    for pk, (cid, at, dur, kind, out, ans, handles) in enumerate(calls, 1):
        db.execute(
            "INSERT INTO ZCALLRECORD VALUES (?,2,1,?,?,?,?,?,?,?,'New York, NY',NULL,x'0aff')",
            (pk, cid, at - parse.COCOA, dur, kind, out, ans, handles[0]),
        )
        for h in handles:
            handle += 1
            db.execute("INSERT INTO ZHANDLE VALUES (?,?,?)", (handle, h, h))
            db.execute("INSERT INTO Z_2REMOTEPARTICIPANTHANDLES VALUES (?,?)", (pk, handle))
    db.commit()
    db.close()


def whatsapp_db(path, calls):
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE ZWAAGGREGATECALLEVENT (Z_PK INTEGER PRIMARY KEY, ZINCOMING, ZMISSED,"
        " ZMISSEDREASON, ZVIDEO, ZFIRSTDATE, ZLINKTOKEN);"
        "CREATE TABLE ZWACDCALLEVENT (Z_PK INTEGER PRIMARY KEY, Z_ENT, Z_OPT, ZOUTCOME, Z1CALLEVENTS,"
        " ZDATE, ZDURATION, ZCALLIDSTRING, ZGROUPCALLCREATORUSERJIDSTRING, ZGROUPJIDSTRING);"
        "CREATE TABLE ZWACDCALLEVENTPARTICIPANT (Z_PK INTEGER PRIMARY KEY, Z_ENT, Z_OPT,"
        " ZOUTCOME, Z1PARTICIPANTS, ZJIDSTRING);"
    )
    for pk, (cid, at, dur, incoming, video, outcome, jid) in enumerate(calls, 1):
        cocoa = at - parse.COCOA
        db.execute(
            "INSERT INTO ZWAAGGREGATECALLEVENT VALUES (?,?,0,1,?,?,'')",
            (pk, incoming, video, cocoa),
        )
        db.execute(
            "INSERT INTO ZWACDCALLEVENT VALUES (?,2,1,?,?,?,?,?,NULL,NULL)",
            (pk, outcome, pk, cocoa, dur, cid),
        )
        db.execute("INSERT INTO ZWACDCALLEVENTPARTICIPANT VALUES (?,3,1,0,?,?)", (pk, pk, jid))
    db.commit()
    db.close()


def test_apple_call_results_and_every_native_field(tmp_path):
    apple_db(
        tmp_path / "a.db",
        [
            ("a1", T, 61.5, 1, 1, 0, [ANN]),
            ("a2", T, 0, 1, 1, 0, [ANN]),
            ("a3", T, 0, 8, 0, 0, [ANN]),
            ("a4", T, 9, 16, 0, 1, [ANN, "bob@example.com"]),
        ],
    )
    calls = parse.apple_calls(tmp_path / "a.db")
    assert [(c["type"], c["direction"], c["result"], c["is_group"]) for c in calls] == [
        ("phone", "outgoing", "answered", False),
        ("phone", "outgoing", "not_answered", False),
        ("facetime_video", "incoming", "missed", False),
        ("facetime_audio", "incoming", "answered", True),
    ]
    assert calls[3]["handles"] == [ANN, "bob@example.com"]
    native = calls[0]["native"]["apple"]
    assert native["ZLOCATION"] == "New York, NY" and native["ZGROUP"] == "0aff"
    assert "ZIMAGEURL" not in native and calls[0]["at"] == pytest.approx(T)


def test_whatsapp_ids_become_phone_numbers_and_legs_collapse(tmp_path):
    whatsapp_db(
        tmp_path / "w.db",
        [
            ("W1", T, 0, 1, 0, 1, "77@lid"),
            ("W2", T + 60, 30.0, 0, 1, 0, "77:3@lid"),
            ("W2", T + 5, 2.0, 0, 1, 0, "77@lid"),
            ("W3", T, 5.0, 0, 0, 0, "99@lid"),
            ("W4", T, 5.0, 0, 0, 0, "12125550102@s.whatsapp.net"),
        ],
    )
    calls = {c["id"]: c for c in parse.whatsapp_calls(tmp_path / "w.db", {"77": ANN})}
    assert (calls["W1"]["result"], calls["W1"]["direction"]) == ("missed", "incoming")
    assert (calls["W2"]["duration"], calls["W2"]["type"]) == (30.0, "whatsapp_video")
    assert len(calls["W2"]["native"]["whatsapp"]["legs"]) == 2
    assert calls["W2"]["handles"] == [ANN]
    assert calls["W3"]["handles"] == ["99@lid"]
    assert calls["W4"]["handles"] == [BOB]


def test_siri_record_fields():
    call = parse.siri_call(siri("abc", at=T, duration=12.0, direction=2))
    assert (call["id"], call["type"], call["direction"]) == ("ABC", "whatsapp", "incoming")
    assert (call["result"], call["duration"], call["handles"]) == ("answered", 12.0, [ANN])
    assert call["native"]["siri"]["int-1"]["names"] == ["Ann Example"]
    assert parse.siri_call(siri("abc"))["result"] is None


def record(source, cid, at=T, kind="whatsapp_audio", direction="outgoing", file="f"):
    return {
        "id": cid, "at": at, "duration": 1.0, "type": kind, "direction": direction,
        "result": None, "handles": [ANN], "is_group": False, "native": {source: {cid: file} if source == "siri" else {"v": file}},
        "file": file,
    }  # fmt: skip


def test_siri_joins_the_logged_call_but_never_replaces_it():
    calls = {}
    rows.collect(calls, [record("siri", "S1", T + 90, "whatsapp"), record("whatsapp", "W1")])
    assert list(calls) == ["W1"]
    assert calls["W1"]["type"] == "whatsapp_audio" and set(calls["W1"]["native"]) == {
        "siri",
        "whatsapp",
    }
    rows.collect(calls, [record("siri", "W1", kind="whatsapp", file="new")])
    assert calls["W1"]["type"] == "whatsapp_audio" and calls["W1"]["file"] == "f"
    for other in (
        record("siri", "S2", T + 121, "whatsapp"),
        record("siri", "S3", T, "phone"),
        record("siri", "S4", T + 60, "whatsapp", "incoming"),
    ):
        rows.collect(calls, [other])
    assert sorted(calls) == ["S2", "S3", "S4", "W1"]


def test_siri_repeats_become_one_call_and_nothing_is_dropped():
    calls = {}
    rows.collect(calls, [record("siri", "S1"), record("siri", "S2", T + 5, direction="incoming")])
    rows.collect(calls, [record("siri", "S2", T + 5), record("siri", "S3", T + 20)])
    assert sorted(calls) == ["S1", "S3"]
    assert sorted(calls["S1"]["native"]["siri"]) == ["S1", "S2"]
    rows.collect(calls, [record("siri", "S1"), record("whatsapp", "W1", T + 1)])
    assert sorted(calls) == ["S3", "W1"]
    assert sorted(calls["W1"]["native"]["siri"]) == ["S1", "S2"]


def test_people_match_only_when_a_handle_has_one_owner():
    phones = [
        {"person_id": "ann", "number": "(212) 555-0101"},
        {"person_id": "bob", "number": BOB},
        {"person_id": "cat", "number": "212-555-0102"},
        {"person_id": "dan", "number": "+442071234567", "deleted_at": "x"},
    ]
    people = rows.directory(phones, [{"person_id": "eve", "address": "Eve@Example.com"}])
    assert people == {ANN: "ann", "eve@example.com": "eve"}
    assert rows.normalize("311") == "311"


def test_row_round_trip():
    row = rows.to_row(record("apple", "A1"), {ANN: "ann"})
    assert row["person_ids"] == '["ann"]' and row["started_at"].endswith("Z")
    assert rows.to_row(rows.from_row(row), {ANN: "ann"}) == row


class FakeHub:
    """Just enough of the hub to run the loader end to end."""

    def __init__(self, files):
        self.files, self.calls, self.pushes = files, {}, 0
        self.phones = [{"person_id": "ann", "number": ANN, "deleted_at": None}]

    def __call__(self, request):
        path = request.url.path
        if path == "/v1/files":
            return httpx.Response(200, json={"objects": [{"key": k} for k in self.files]})
        if path.startswith("/v1/files/"):
            return httpx.Response(200, content=self.files[path.removeprefix("/v1/files/")])
        body = json.loads(request.content)
        if path == "/v1/rows/pull":
            table = {TABLE: list(self.calls.values()), "person_phones": self.phones}
            return httpx.Response(
                200, json={"rows": table.get(body["table"], []), "next_cursor": None}
            )
        assert path == "/v1/rows/push" and body["table"] == TABLE
        for r in body["rows"]:
            assert sorted(r) == body["columns"]
            self.pushes += 1
            self.calls[r["id"]] = {"deleted_at": None, **self.calls.get(r["id"], {}), **r}
        return httpx.Response(200, json={"upserted": len(body["rows"]), "rejected": []})


def test_run_is_idempotent_and_keeps_calls_that_left_the_log(tmp_path):
    def snapshot(name, calls):
        apple_db(tmp_path / name, calls)
        return gzip.compress((tmp_path / name).read_bytes())

    a1, a2 = ("a1", T, 60, 1, 1, 0, [ANN]), ("a2", T + 999, 5, 1, 0, 1, [BOB])
    fake = FakeHub(
        {
            "raw/x/2026-12-20/callhistory.db.gz": snapshot("1", [a1]),
            "raw/x/2026-12-27/callhistory.db.gz": snapshot("2", [a2]),
        }
    )
    hub = Hub("https://hub.test", "t", httpx.MockTransport(fake))
    day = date(2026, 12, 28)
    assert run(hub, "raw/x/", days=None) == {"snapshots": 2, "calls": 2, "written": 2, "joined": 0}
    assert run(hub, "raw/x/", today=day)["written"] == 0
    assert run(hub, "raw/x/", days=3, today=day) == {
        "snapshots": 1,
        "calls": 2,
        "written": 0,
        "joined": 0,
    }
    assert fake.calls["A2"]["person_ids"] == "[]"
    fake.phones.append({"person_id": "bob", "number": BOB, "deleted_at": None})
    assert run(hub, "raw/x/", today=day)["written"] == 1
    assert fake.calls["A2"]["person_ids"] == '["bob"]'
    fake.calls["A1"] |= {"deleted_at": "x", "result": "edited"}
    assert run(hub, "raw/x/", days=None)["written"] == 0
    with pytest.raises(RuntimeError, match="no snapshot"):
        run(hub, "raw/x/", days=3, today=date(2027, 2, 1))


def test_rejected_rows_fail_the_run():
    reply = httpx.MockTransport(lambda _: httpx.Response(200, json={"rejected": [{"id": "a"}]}))
    with pytest.raises(RuntimeError, match="rejected 1"):
        Hub("https://hub.test", "t", reply).upsert(TABLE, [{"id": "a"}])
