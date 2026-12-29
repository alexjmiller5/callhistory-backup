# callhistory-backup

Weekly snapshots of the macOS call history database — **phone and FaceTime
calls**, synced from the iPhone via iCloud — run by a `launchd` LaunchAgent.
Sibling of [screentime-backup](https://github.com/alexjmiller5/screentime-backup),
same mechanism.

Apple retains only a limited window of call history in
`~/Library/Application Support/CallHistoryDB/CallHistory.storedata`; these
snapshots are what preserve long-term history.

Each run lands in `~/Library/Application Support/callhistory-backup/snapshots/<YYYY-MM-DD>/`
(`backupDir`, env `CHB_BACKUP_DIR`):

- `callhistory.db.gz` — consistent SQLite snapshot (via `sqlite3 .backup`,
  WAL-safe) of CallHistoryDB, with a self-check log line (call count + date
  range). **Phone + FaceTime only** — Apple never syncs third-party calls here.
- `siri-callhistory.tar.gz` — the `Siri.Remembers.CallHistory` Biome stream,
  the only Mac-side record of **third-party CallKit calls (WhatsApp, etc.)**
  synced from the iPhone (`remote/<device-uuid>/` subdirs). SEGB-encoded;
  parse with [ccl-segb](https://github.com/cclgroupltd/ccl-segb) — records are
  `INStartCallIntent` payloads carrying app bundle ID, handle, and timestamp
  (call *attempts* only, no durations). Scope is deliberately just this one
  Siri.Remembers stream.
- `whatsapp-callhistory.db.gz` + `whatsapp-lid.db.gz` — WhatsApp desktop's own
  call log, the only store anywhere with third-party call **durations**,
  direction, missed/connected, and audio/video (table `ZWACDCALLEVENT`;
  `ZOUTCOME` 0 = connected). Peers are anonymized `@lid` IDs — LID.sqlite maps
  them. Captured only where WhatsApp is installed, linked, and running
  (warn-skipped elsewhere); on the mini a keep-alive agent in nix-config keeps
  WhatsApp open so the log stays synced.

`postRun` (env `CHB_POST_RUN`) runs a command after each snapshot with
`CHB_BACKUP_DIR` set, e.g. to upload the files and remove the local copies. A
failure fails the run and withholds the heartbeat.

The run log is `~/Library/Logs/callhistory-backup.log`.

## Layout

```
callhistory-backup/
├── callhistory-backup.sh   # the backup logic (source of truth)
├── bundle/Info.plist       # template for the .app bundle
├── nix/darwin.nix          # nix-darwin module (the installer)
├── flake.nix               # exposes darwinModules.default
├── justfile                # run / status / logs
└── README.md
```

## Install (nix-darwin)

The repo is a flake exposing `darwinModules.default`. Consumed by
[nix-config](https://github.com/alexjmiller5/nix-config) as a flake input;
`darwin-rebuild switch` does the rest:

```nix
# flake input
callhistory-backup.url = "github:alexjmiller5/callhistory-backup";

# module config
services.callhistory-backup = {
  enable = true;
  user = "alexmiller";
  # weekday = 0; hour = 5; minute = 5;   # defaults: Sunday 05:05
  # Install WhatsApp (cask) + keep it running as a linked companion device,
  # so its call log — the only store with third-party call durations — stays
  # synced for the snapshot. One-time manual step: link via QR.
  installWhatsApp = true;
};
```

Activation builds an `.app` whose main executable is the backup script,
installs it at `/Applications/CallHistoryBackup.app`, and signs it with a
stable self-signed cert it creates once (idempotently) in the System keychain.
TCC keys Full Disk Access on code identity, and the cert keeps that identity
stable — so the one manual grant below survives every rebuild.

## Manual step: grant Full Disk Access (once)

`CallHistory.storedata` is TCC-protected, and FDA cannot be granted
programmatically (Apple blocks it):

1. Open **System Settings → Privacy & Security → Full Disk Access**.
2. Click **+**, add `/Applications/CallHistoryBackup.app`, toggle it **on**.
3. Verify: `just run && just logs` — a healthy run logs a `backup OK` line with
   a call count and date range.

## Schedule

`StartCalendarInterval` — every **Sunday at 05:05** by default (offset from
screentime-backup's 05:00 on the same machine). Wall-clock anchored: a slot
missed while the machine is asleep/off fires once on the next wake instead of
drifting. Change via the module's `weekday`/`hour`/`minute` options.

For monitoring, set `services.callhistory-backup.healthcheckUrlCommand` to the
argv of a secure supplier for this job's own private HTTPS endpoint. Keep its
value out of Nix and command arguments. Only the launchd job receives the
supplier. The check reports a fresh, readable and integrity-checked Apple
snapshot. The backup log also reports WhatsApp and Biome coverage. An expected
but unavailable WhatsApp database (`installWhatsApp = true`), or a partial or
failed capture of an available auxiliary source, suppresses the signal.
Optional sources that are genuinely absent are logged as unavailable. This
does not establish source iCloud freshness or a remote restore. A ping or
supplier failure leaves the backup intact and does not change its exit status.
Use `python3 -B -m unittest discover -s tests` to exercise the weekly path
with synthetic SQLite files and a local HTTPS receiver on macOS.

## Reading a snapshot

```sh
gunzip -k -c ~/Library/Application\ Support/callhistory-backup/snapshots/<date>/callhistory.db.gz > /tmp/ch.db
sqlite3 /tmp/ch.db "SELECT datetime(ZDATE+978307200,'unixepoch','localtime') AS at,
                           ZADDRESS, ZDURATION, ZANSWERED, ZCALLTYPE
                    FROM ZCALLRECORD ORDER BY ZDATE DESC LIMIT 20;"
```

`ZDATE` is Mac Absolute Time (seconds since 2001-01-01 UTC) — add `978307200`
for Unix epoch. `ZCALLTYPE`: 1 = phone, 8 = FaceTime video, 16 = FaceTime audio.

## Loader

`loader/` turns the archived snapshots into one row per call in a soma `calls`
table. It merges Apple's, WhatsApp's and Siri's records of the same call by call
id, links each call to People by number or email, and keeps every filled native
field in `details`. Reruns write only rows that changed. A row deleted in soma stays deleted.

It runs on Modal and has no schedule. `loader/app.py` is one endpoint: a `POST`
with `Authorization: Bearer <TRIGGER_TOKEN>` loads the snapshots of the last 21
days and answers with the counts, or fails. Call it from `postRun` after the
upload, so a failed load fails the backup run and its heartbeat goes missing. A
missed call is made up by the next one. For older snapshots, call
`core.load.run(hub, prefix, days=None)` once.

Settings come from the environment: `SOMA_HUB_URL`, `SOMA_HUB_TOKEN` (reads the
snapshot prefix, `person_phones` and `person_emails`; reads and writes `calls`),
`TRIGGER_TOKEN`, and optionally `ARCHIVE_PREFIX`. Pushing to main deploys.

```bash
cd loader && uv run pytest && uv run ruff check .
```
