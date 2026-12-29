"""Turn one call-history snapshot (three native stores) into call records.

A record is one call, keyed by the id the phone gave it. The same id appears in
Apple's call log, WhatsApp's call log and Siri's call log, so the stores merge.
"""

import json
import sqlite3
import struct
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from ccl_segb import read_segb_file

COCOA = 978307200
APPLE_TYPES = {1: "phone", 8: "facetime_video", 16: "facetime_audio"}
# Lower case: the phone and the Mac capitalize FaceTime's id differently.
SIRI_TYPES = {
    "com.apple.incallservice": "phone",
    "com.apple.facetime": "facetime",
    "net.whatsapp.whatsapp": "whatsapp",
}


def iso(unix: float) -> str:
    return (
        datetime.fromtimestamp(unix, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def _value(v):
    return v.hex() if isinstance(v, bytes) else v


def _native(row: sqlite3.Row) -> dict:
    """Every filled native field, so no detail of the source is lost."""
    skip = {"Z_PK", "Z_ENT", "Z_OPT"}
    return {
        k: _value(row[k])
        for k in row.keys()  # noqa: SIM118 - iterating a Row gives values
        if k not in skip and row[k] is not None and row[k] != ""
    }


def _open(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    return db


def _call(call_id, at, duration, kind, outgoing, answered, handles, is_group, source, native):
    if answered is None:
        result = None
    elif answered:
        result = "answered"
    else:
        result = "not_answered" if outgoing else "missed"
    return {
        "id": call_id.upper(),
        "at": at,
        "duration": duration or 0.0,
        "type": kind,
        "direction": None if outgoing is None else "outgoing" if outgoing else "incoming",
        "result": result,
        "handles": list(dict.fromkeys(h for h in handles if h)),
        "is_group": is_group,
        "native": {source: native},
    }


def apple_calls(path: Path) -> list[dict]:
    db = _open(path)
    people: dict[int, list[str]] = {}
    for call, value in db.execute(
        "SELECT j.Z_2REMOTEPARTICIPANTCALLS, coalesce(h.ZNORMALIZEDVALUE, h.ZVALUE)"
        " FROM Z_2REMOTEPARTICIPANTHANDLES j JOIN ZHANDLE h ON h.Z_PK = j.Z_4REMOTEPARTICIPANTHANDLES"
        " ORDER BY h.Z_PK"
    ):
        people.setdefault(call, []).append(value)
    out = []
    for r in db.execute("SELECT * FROM ZCALLRECORD"):
        outgoing = bool(r["ZORIGINATED"])
        handles = people.get(r["Z_PK"]) or [r["ZADDRESS"]]
        # Outgoing calls never set ZANSWERED: talk time is the only sign of an answer.
        answered = bool(r["ZDURATION"]) if outgoing else bool(r["ZANSWERED"])
        native = _native(r) | {"participants": handles}
        kind = APPLE_TYPES.get(r["ZCALLTYPE"], "other")
        out.append(
            _call(
                r["ZUNIQUE_ID"], r["ZDATE"] + COCOA, r["ZDURATION"], kind, outgoing, answered,
                handles, len(handles) > 1, "apple", native,
            )
        )  # fmt: skip
    return out


def lid_phones(path: Path) -> dict[str, str]:
    """WhatsApp's anonymous ids mapped to phone numbers."""
    rows = _open(path).execute(
        "SELECT ZLID, ZPHONENUMBER FROM ZWAPHONENUMBERLIDPAIR"
        " WHERE ZLID IS NOT NULL AND ZPHONENUMBER IS NOT NULL ORDER BY ZTIMESTAMP"
    )
    return {_bare(lid): "+" + _bare(phone).lstrip("+") for lid, phone in rows}


def _bare(jid: str) -> str:
    return jid.split("@")[0].split(":")[0]


def whatsapp_handle(jid: str | None, phones: dict[str, str]) -> str | None:
    if not jid:
        return None
    bare = _bare(jid)
    if jid.endswith("@s.whatsapp.net"):
        return "+" + bare
    return phones.get(bare, jid)


def whatsapp_calls(path: Path, phones: dict[str, str]) -> list[dict]:
    db = _open(path)
    people: dict[int, list[dict]] = {}
    for p in db.execute("SELECT * FROM ZWACDCALLEVENTPARTICIPANT ORDER BY Z_PK"):
        people.setdefault(p["Z1PARTICIPANTS"], []).append(_native(p))
    out: dict[str, dict] = {}
    for r in db.execute(
        "SELECT c.*, a.ZINCOMING, a.ZMISSED, a.ZMISSEDREASON, a.ZVIDEO, a.ZFIRSTDATE, a.ZLINKTOKEN"
        " FROM ZWACDCALLEVENT c LEFT JOIN ZWAAGGREGATECALLEVENT a ON a.Z_PK = c.Z1CALLEVENTS"
        " ORDER BY c.ZDURATION"
    ):
        if not r["ZCALLIDSTRING"]:
            continue
        members = people.get(r["Z_PK"], [])
        jids = [m.get("ZJIDSTRING") for m in members] or [r["ZGROUPCALLCREATORUSERJIDSTRING"]]
        outgoing = None if r["ZINCOMING"] is None else not r["ZINCOMING"]
        call = _call(
            r["ZCALLIDSTRING"], r["ZDATE"] + COCOA, r["ZDURATION"],
            "whatsapp_video" if r["ZVIDEO"] else "whatsapp_audio",
            outgoing, r["ZOUTCOME"] == 0, [whatsapp_handle(j, phones) for j in jids],
            bool(r["ZGROUPJIDSTRING"]) or len(members) > 1,
            "whatsapp", _native(r) | {"participants": members},
        )  # fmt: skip
        # A rejoined call has one row per leg; the longest leg (last) stands for it.
        legs = out.get(call["id"], {}).get("native", {}).get("whatsapp", {}).get("legs", [])
        call["native"]["whatsapp"]["legs"] = [*legs, _native(r)]
        out[call["id"]] = call
    for call in out.values():
        if len(call["native"]["whatsapp"]["legs"]) == 1:
            del call["native"]["whatsapp"]["legs"]
    return list(out.values())


def _varint(b: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while True:
        byte = b[i]
        i += 1
        value |= (byte & 127) << shift
        shift += 7
        if byte < 128:
            return value, i


def protobuf(b: bytes) -> dict[int, list]:
    """Decode one protobuf message level; nested messages stay bytes."""
    out: dict[int, list] = {}
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        wire = key & 7
        if wire == 0:
            value, i = _varint(b, i)
        elif wire in (1, 2, 5):
            size = {1: 8, 5: 4}.get(wire)
            if size is None:
                size, i = _varint(b, i)
            value = b[i : i + size]
            if len(value) != size:
                raise ValueError("truncated protobuf")
            i += size
            if wire == 1:
                value = struct.unpack("<d", value)[0]
        else:
            raise ValueError(f"unexpected protobuf wire type {wire}")
        out.setdefault(key >> 3, []).append(value)
    return out


def siri_call(data: bytes) -> dict | None:
    """One Siri call record: interaction in field 1, named people lists in field 2."""
    record = protobuf(data)
    m = {k: v[0] for k, v in protobuf(record[1][0]).items()}
    call_id = m.get(13) or m.get(1)
    if not call_id or 8 not in m:
        return None
    app = m.get(4, b"").decode()
    extra = json.loads(m.get(11) or b"{}")
    handles, names = [], []
    for group in record.get(2, []):
        fields = protobuf(group)
        kind = fields[1][0].decode()
        for item in fields.get(2, []):
            person = protobuf(item)
            meta = json.loads(person.get(4, [b"{}"])[0] or b"{}")
            if meta.get("name"):
                names.append(meta["name"])
            if kind == "contactHandles":
                handles.append(person[1][0].decode())
    native = {
        "app": app,
        "intent": m.get(2, b"").decode(),
        "interaction_id": m.get(1, b"").decode(),
        "conversation": m.get(12, b"").decode(),
        "started_at": iso(m[8]),
        "seconds": m.get(9),
        "direction": m.get(6),
        "names": list(dict.fromkeys(names)),
        "participants": handles,
        **extra,
    }
    outgoing = {1: True, 2: False}.get(m.get(6))
    # Siri has no missed flag: talk time proves an answer, its absence proves nothing.
    return _call(
        call_id.decode(), m[8], m.get(9), SIRI_TYPES.get(app.lower(), "other"), outgoing,
        True if m.get(9) else None, handles, bool(extra.get("isGroup")), "siri",
        {native["interaction_id"]: {k: v for k, v in native.items() if v not in (None, "", [])}},
    )  # fmt: skip


def siri_calls(path: Path) -> list[dict]:
    out = []
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(path) as tar:
        tar.extractall(tmp, filter="data")
        for f in sorted(Path(tmp).rglob("*")):
            # "._" files are the attributes macOS tar stores beside each file.
            if not f.is_file() or f.name == "lock" or f.name.startswith("._"):
                continue
            if "tombstone" in f.parts:
                continue
            for record in read_segb_file(str(f)):
                if record.data and record.state.name == "Written" and (c := siri_call(record.data)):
                    for note in c["native"]["siri"].values():
                        note["device"] = f.parent.name
                    out.append(c)
    return out
