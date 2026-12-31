#!/bin/zsh
# Weekly snapshot of the macOS call history database (phone + FaceTime calls,
# synced from the iPhone via iCloud). Apple retains only a limited window in
# CallHistoryDB; these snapshots are what preserve long-term history.
# Triggered by the com.alexmiller.callhistory-backup LaunchAgent.
# Requires Full Disk Access for the executing code identity.

set -euo pipefail

BACKUP_DIR="${CHB_BACKUP_DIR:-$HOME/Library/Application Support/callhistory-backup/snapshots}"
SOURCE_DB="$HOME/Library/Application Support/CallHistoryDB/CallHistory.storedata"
LOG_FILE="$HOME/Library/Logs/callhistory-backup.log"
DATE="$(/bin/date +%Y-%m-%d)"
RUN_DIR="$BACKUP_DIR/${DATE}"
DEST="$RUN_DIR/callhistory.db"

mkdir -p "$RUN_DIR" "$(/usr/bin/dirname "$LOG_FILE")"

log() { print -r -- "[$(/bin/date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG_FILE"; }

# No -readonly: a WAL-mode copy has no -shm yet and cannot be opened read-only.
sqlite_integrity_ok() {
  local check
  check="$(/usr/bin/sqlite3 "$1" 'PRAGMA quick_check;' 2>/dev/null)" &&
    [[ "$check" == ok ]]
}

ping_heartbeat() {
  local url status_code
  if ! url="$("$CHB_HEALTHCHECK_URL_COMMAND" 2>/dev/null)" ||
    [[ ! "$url" =~ '^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9_/-]+$' ]]; then
    log "heartbeat URL unavailable"
    return 0
  fi
  if ! status_code="$(print -r -- "url = \"$url\"" | /usr/bin/curl --disable --silent \
      --proto '=https' --request POST --max-time 30 --output /dev/null \
      --write-out '%{http_code}' --config - 2>/dev/null)" ||
    [[ "$status_code" != 2[0-9][0-9] ]]; then
    log "heartbeat ping failed"
  fi
}

log "=== run start ==="

if [[ ! -r "$SOURCE_DB" ]]; then
  log "ERROR: cannot read $SOURCE_DB — grant Full Disk Access to the app bundle (see README)."
  exit 1
fi

# Online consistent snapshot of the live SQLite DB (handles WAL correctly).
apple_status=verified
if /usr/bin/sqlite3 "$SOURCE_DB" ".backup '$DEST'"; then
  # Check the snapshot's schema even if there have been no calls.
  STATS=$(/usr/bin/sqlite3 "$DEST" \
    "SELECT count(*) || ' calls, ' || date(min(ZDATE)+978307200,'unixepoch') || ' -> ' || date(max(ZDATE)+978307200,'unixepoch') FROM ZCALLRECORD;" 2>/dev/null) || {
    STATS="(stats query failed)"
    apple_status=unverified
  }
  sqlite_integrity_ok "$DEST" || apple_status=unverified
  # Sidecar cleanup AFTER the stats query — opening the DB recreates -wal/-shm.
  /bin/rm -f "${DEST}-wal" "${DEST}-shm"
  /usr/bin/gzip -f "$DEST"
  /usr/bin/gzip -t "${DEST}.gz" 2>/dev/null || apple_status=unverified
  SIZE=$(/usr/bin/du -h "${DEST}.gz" | /usr/bin/awk '{print $1}')
  log "backup OK: ${DEST}.gz (${SIZE}; ${STATS})"
else
  log "ERROR: sqlite3 .backup failed for CallHistoryDB"
  exit 1
fi

# WhatsApp desktop's own call log — the only store anywhere with third-party
# call DURATIONS and outcomes (Apple's CallHistoryDB only ever syncs phone +
# FaceTime; WhatsApp entries never leave the iPhone). Requires WhatsApp
# installed and linked on this machine, and running so it stays synced —
# warn-skips otherwise. LID.sqlite rides along to resolve the anonymized
# @lid peer IDs in the call log.
WA_DIR="$HOME/Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
whatsapp_status=not-available
if [[ -r "$WA_DIR/CallHistory.sqlite" ]]; then
  whatsapp_status=verified
  for DB in CallHistory LID; do
    SRC="$WA_DIR/$DB.sqlite"
    if [[ ! -r "$SRC" ]]; then
      log "WARN: WhatsApp $DB.sqlite not readable — skipping"
      whatsapp_status=partial
      continue
    fi
    DST="$RUN_DIR/whatsapp-${(L)DB}.db"
    if /usr/bin/sqlite3 "$SRC" ".backup '$DST'"; then
      STATS=""
      if [[ "$DB" == "CallHistory" ]]; then
        STATS=$(/usr/bin/sqlite3 "$DST" \
          "SELECT '; ' || count(*) || ' events, ' || date(min(ZDATE)+978307200,'unixepoch') || ' -> ' || date(max(ZDATE)+978307200,'unixepoch') FROM ZWACDCALLEVENT;" 2>/dev/null) || {
            STATS="; (stats query failed)"
            whatsapp_status=partial
          }
      fi
      sqlite_integrity_ok "$DST" || whatsapp_status=partial
      /bin/rm -f "${DST}-wal" "${DST}-shm"
      /usr/bin/gzip -f "$DST"
      /usr/bin/gzip -t "${DST}.gz" 2>/dev/null || whatsapp_status=partial
      SIZE=$(/usr/bin/du -h "${DST}.gz" | /usr/bin/awk '{print $1}')
      log "backup OK: ${DST}.gz (${SIZE}${STATS})"
    else
      log "ERROR: sqlite3 .backup failed for WhatsApp $DB"
      whatsapp_status=partial
    fi
  done
else
  log "WARN: WhatsApp CallHistory.sqlite not found (WhatsApp not installed/linked here) — skipping"
  if [[ "${CHB_EXPECT_WHATSAPP:-0}" == 1 ]]; then
    whatsapp_status=expected-unavailable
  fi
fi

# Siri.Remembers.CallHistory Biome stream — the only Mac-side record of
# third-party CallKit calls (WhatsApp etc.), synced from the iPhone under
# remote/<device-uuid>/. CallHistoryDB itself only ever gets phone + FaceTime.
# Deliberate scope: ONLY this Siri.Remembers stream; the others
# (MessageHistory, AudioHistory, ...) stay excluded for privacy.
BIOME="$HOME/Library/Biome/streams/restricted"
biome_status=not-available
if [[ -d "$BIOME/Siri.Remembers.CallHistory" ]]; then
  OUT="$RUN_DIR/siri-callhistory.tar.gz"
  if /usr/bin/tar -czf "$OUT" -C "$BIOME" Siri.Remembers.CallHistory 2>/dev/null; then
    biome_status=verified
    /usr/bin/tar -tzf "$OUT" >/dev/null 2>&1 || biome_status=partial
    SIZE=$(/usr/bin/du -h "$OUT" | /usr/bin/awk '{print $1}')
    log "backup OK: $OUT (${SIZE})"
  else
    log "ERROR: tar failed for Siri.Remembers.CallHistory stream"
    biome_status=partial
  fi
else
  log "WARN: Siri.Remembers.CallHistory stream not found, skipping"
fi

# Optional hook (CHB_POST_RUN): a command run once the snapshot is written, with
# CHB_BACKUP_DIR set - e.g. one that uploads the files and removes the local copies.
post_run_status=ok
if [[ -n "${CHB_POST_RUN:-}" ]]; then
  if CHB_BACKUP_DIR="$BACKUP_DIR" /bin/sh -c "$CHB_POST_RUN" >> "$LOG_FILE" 2>&1; then
    log "post-run OK"
  else
    log "ERROR: post-run failed (rc=$?)"
    post_run_status=failed
  fi
fi

log "coverage: apple=$apple_status whatsapp=$whatsapp_status biome=$biome_status"
if [[ -n "${CHB_HEALTHCHECK_URL_COMMAND:-}" && "$apple_status" == verified &&
  "$post_run_status" == ok &&
  "$whatsapp_status" != partial && "$whatsapp_status" != expected-unavailable &&
  "$biome_status" != partial ]]; then
  ping_heartbeat
fi

log "=== run end ==="
[[ "$post_run_status" == ok ]]
