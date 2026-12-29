"""Load call-history snapshots from the archive into the calls table."""

import gzip
import shutil
import tempfile
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from core import parse, rows
from core.hub import Hub

TABLE = "calls"
COLUMNS = [
    "id", "started_at", "duration_minutes", "type", "direction", "result", "person_ids", "handles",
    "is_group", "sources", "source_file", "details",
]  # fmt: skip


def snapshots(keys: list[str], prefix: str) -> dict[str, dict[str, str]]:
    """{folder: {file name: key}}, oldest folder first."""
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for key in keys:
        folder, _, name = key.removeprefix(prefix).partition("/")
        if name:
            out[folder][name] = key
    return dict(sorted(out.items()))


def parse_snapshot(hub: Hub, files: dict[str, str]) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:

        def fetch(name: str) -> Path | None:
            if name not in files:
                return None
            packed = Path(tmp) / name
            hub.download(files[name], packed)
            if not name.endswith(".db.gz"):
                return packed
            plain = packed.with_suffix("")
            with gzip.open(packed) as src, plain.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            return plain

        calls = []

        def add(name: str, found: list[dict]) -> None:
            calls.extend({**c, "file": files[name]} for c in found)

        if db := fetch("callhistory.db.gz"):
            add("callhistory.db.gz", parse.apple_calls(db))
        lid = fetch("whatsapp-lid.db.gz")
        if db := fetch("whatsapp-callhistory.db.gz"):
            phones = parse.lid_phones(lid) if lid else {}
            add("whatsapp-callhistory.db.gz", parse.whatsapp_calls(db, phones))
        if tar := fetch("siri-callhistory.tar.gz"):
            add("siri-callhistory.tar.gz", parse.siri_calls(tar))
        return calls


def _differs(old: dict, new: dict) -> bool:
    # Each week's file repeats old calls; a new file name alone is no change.
    return any(old.get(k) != v for k, v in new.items() if k != "source_file")


def run(hub: Hub, prefix: str, days: int | None = 21, today: date | None = None) -> dict:
    """Load snapshots of the last `days` days (None: all), then relink people on
    every row, because a caller can be added to People after the call."""
    found = snapshots(hub.files(prefix), prefix)
    if days is not None:
        since = ((today or datetime.now(UTC).date()) - timedelta(days=days)).isoformat()
        found = {folder: files for folder, files in found.items() if folder[:10] >= since}
        if not found:
            raise RuntimeError(f"no snapshot since {since}")
    stored = {r["id"]: r for r in hub.rows(TABLE, [*COLUMNS, "deleted_at"])}
    # A deleted row stays deleted: a snapshot must not bring it back.
    deleted = {i for i, r in stored.items() if r["deleted_at"]}
    calls = {i: rows.from_row(r) for i, r in stored.items()}
    for files in found.values():
        rows.collect(calls, parse_snapshot(hub, files))
    people = rows.directory(
        hub.rows("person_phones", ["person_id", "number", "deleted_at"]),
        hub.rows("person_emails", ["person_id", "address", "deleted_at"]),
    )
    fresh = [rows.to_row(c, people) for c in calls.values()]
    changed = [
        r
        for r in fresh
        if r["id"] not in deleted and (r["id"] not in stored or _differs(stored[r["id"]], r))
    ]
    hub.upsert(TABLE, changed)
    # Siri-only rows whose call later showed up in an app's own log.
    joined = [i for i in stored if i not in calls and i not in deleted]
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    hub.upsert(TABLE, [{"id": i, "deleted_at": now} for i in joined])
    return {
        "snapshots": len(found),
        "calls": len(calls),
        "written": len(changed),
        "joined": len(joined),
    }
