"""Merge call records into table rows and link them to people."""

import json
import re
from collections import defaultdict

from core.parse import iso

# Stores that log the call itself outrank Siri's note that one happened.
RANK = {"siri": 0, "whatsapp": 1, "apple": 1}
NEAR_SECONDS = 120
SAME_PERSON_SECONDS = 15
BASE = ("at", "duration", "type", "direction", "result", "handles", "is_group")


def _rank(call: dict) -> int:
    return max(RANK[s] for s in call["native"])


def merge(old: dict | None, new: dict) -> dict:
    """The newest record of the best store wins; every store's detail is kept."""
    if old is None:
        return new
    # Between two Siri notes the one with talk time says more.
    siri_only = _rank(new) == _rank(old) == 0
    keep_old = _rank(new) < _rank(old) or (siri_only and old["duration"] > new["duration"])
    best = old if keep_old else new
    native = {**old["native"], **new["native"]}
    if "siri" in native:
        native["siri"] = {**old["native"].get("siri", {}), **new["native"].get("siri", {})}
    return {
        "id": old["id"],
        **{k: best[k] for k in BASE},
        "native": native,
        "file": best["file"],
    }


def _same_call(siri: dict, other: dict) -> bool:
    """Siri writes some calls twice and can give a call another id than the app
    did. It is one call when the same person was called at the same moment, or,
    against an app's own log, the same kind of call the same way within minutes."""
    if siri["type"].split("_")[0] != other["type"].split("_")[0]:
        return False
    gap = abs(siri["at"] - other["at"])
    people = [{normalize(h) for h in c["handles"]} for c in (siri, other)]
    if gap < SAME_PERSON_SECONDS and people[0] & people[1]:
        return True
    return _rank(other) > 0 and siri["direction"] == other["direction"] and gap < NEAR_SECONDS


def collect(calls: dict[str, dict], batch: list[dict]) -> None:
    """Fold a snapshot into `calls`."""
    for call in batch:
        if _rank(call) > 0:
            calls[call["id"]] = merge(calls.get(call["id"]), call)
    slots = defaultdict(set)
    for c in calls.values():
        slots[c["at"] // NEAR_SECONDS].add(c["id"])
    for call in batch:
        if _rank(call) > 0:
            continue
        old, slot = calls.get(call["id"]), call["at"] // NEAR_SECONDS
        if old is None or _rank(old) == 0:
            ids = {i for s in (slot - 1, slot, slot + 1) for i in slots[s] if i in calls}
            near = [calls[i] for i in ids if i != call["id"] and _same_call(call, calls[i])]
            if old is not None:  # only an app's own log may take over an existing row
                near = [c for c in near if _rank(c) > 0]
            if near:
                twin = min(near, key=lambda c: (-_rank(c), abs(c["at"] - call["at"]), c["id"]))
                if old is not None:
                    call = merge(calls.pop(call["id"]), call)
                call = {**call, "id": twin["id"]}
        calls[call["id"]] = merge(calls.get(call["id"]), call)
        slots[slot].add(call["id"])


def normalize(handle: str) -> str:
    """One spelling per phone number or email, so the same caller compares equal."""
    handle = handle.strip()
    if "@" in handle:
        return handle.lower()
    digits = re.sub(r"\D", "", handle)
    if handle.startswith("+"):
        return "+" + digits
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return handle


def directory(phones: list[dict], emails: list[dict]) -> dict[str, str]:
    """Handle to person id. A handle two people share points at neither."""
    owners: dict[str, set[str]] = {}
    for row, col in [(r, "number") for r in phones] + [(r, "address") for r in emails]:
        if row.get(col) and row.get("person_id") and not row.get("deleted_at"):
            owners.setdefault(normalize(row[col]), set()).add(row["person_id"])
    return {h: next(iter(ids)) for h, ids in owners.items() if len(ids) == 1}


def to_row(call: dict, people: dict[str, str]) -> dict:
    handles = list(dict.fromkeys(normalize(h) for h in call["handles"]))
    persons = list(dict.fromkeys(people[h] for h in handles if h in people))
    return {
        "id": call["id"],
        "started_at": iso(call["at"]),
        "duration_minutes": round(call["duration"] / 60, 3),
        "type": call["type"],
        "direction": call["direction"],
        "result": call["result"],
        "person_ids": _json(persons),
        "handles": _json(handles),
        "is_group": int(call["is_group"]),
        "sources": _json(sorted(call["native"])),
        "source_file": call["file"],
        "details": _json(call["native"]),
    }


def from_row(row: dict) -> dict:
    """The call record a stored row came from, to merge with a newer snapshot."""
    from datetime import datetime

    return {
        "id": row["id"],
        "at": datetime.fromisoformat(row["started_at"]).timestamp(),
        "duration": row["duration_minutes"] * 60,
        "type": row["type"],
        "direction": row["direction"],
        "result": row["result"],
        "handles": json.loads(row["handles"]),
        "is_group": bool(row["is_group"]),
        "native": json.loads(row["details"]),
        "file": row["source_file"],
    }


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
