"""Synthetic home + local HTTPS receiver for the actual weekly shell job."""

import gzip
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "callhistory-backup.sh"
SECRET_PATH = "/fixture-only-ping"


class WeeklyBackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.source = (
            self.home
            / "Library/Application Support/CallHistoryDB/CallHistory.storedata"
        )
        self.archive = (
            self.home
            / "Library/Application Support/callhistory-backup/snapshots"
            / date.today().isoformat()
        )
        self.whatsapp = (
            self.home / "Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
        )
        self.biome = (
            self.home / "Library/Biome/streams/restricted/Siri.Remembers.CallHistory"
        )
        self.logs = self.home / "Library/Logs/callhistory-backup.log"
        self.seen = []
        self.response_status = 204
        self.verified_backup_at_ping = None
        cert, key = self.home / "cert.pem", self.home / "key.pem"
        subprocess.run(
            [
                "/usr/bin/openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        fixture = self

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                content = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                fixture.seen.append((self.path, content))
                archive = fixture.archive / "callhistory.db.gz"
                try:
                    with gzip.open(archive, "rb") as stream:
                        fixture.verified_backup_at_ping = stream.read(16)
                except OSError:
                    fixture.verified_backup_at_ping = None
                self.send_response(fixture.response_status)
                self.end_headers()

            def log_message(self, *args):
                pass

        receiver = HTTPServer(("127.0.0.1", 0), Receiver)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        receiver.socket = ctx.wrap_socket(receiver.socket, server_side=True)
        worker = threading.Thread(
            target=receiver.serve_forever, kwargs={"poll_interval": 0.01}
        )
        worker.start()
        self.addCleanup(receiver.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(receiver.shutdown)
        supplier = self.home / "url-supplier"
        supplier.write_text(
            f"#!/bin/sh\nprintf '%s\\n' 'https://localhost:{receiver.server_port}{SECRET_PATH}'\n"
        )
        supplier.chmod(0o700)
        self.env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "CURL_CA_BUNDLE": str(cert),
            "CHB_HEALTHCHECK_URL_COMMAND": str(supplier),
        }

    def sql(self, source, statement):
        source.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(source) as db:
            db.executescript(statement)

    def apple(self):
        self.sql(
            self.source,
            "CREATE TABLE ZCALLRECORD(ZDATE); INSERT INTO ZCALLRECORD VALUES(1);",
        )

    def run_job(self):
        result = subprocess.run(
            ["/bin/zsh", str(SCRIPT)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        logs = self.logs.read_text()
        self.assertNotIn(SECRET_PATH, result.stdout + result.stderr + logs)
        return result, logs

    def test_fresh_backup_pings_after_writing_readable_gzip(self):
        self.apple()
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.seen, [(SECRET_PATH, b"")])
        self.assertEqual(self.verified_backup_at_ping, b"SQLite format 3\x00")
        self.assertIn(
            "coverage: apple=verified whatsapp=not-available biome=not-available", logs
        )

    def test_post_run_sees_the_snapshot_before_the_heartbeat(self):
        self.apple()
        self.env["CHB_BACKUP_DIR"] = str(self.home / "chosen")
        self.env["CHB_POST_RUN"] = f'ls "$CHB_BACKUP_DIR"/* > "{self.home}/seen"'
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertIn("callhistory.db.gz", (self.home / "seen").read_text())
        self.assertIn("post-run OK", logs)
        self.assertEqual(len(self.seen), 1)
        self.assertFalse(self.archive.exists())

    def test_failed_post_run_fails_the_run_and_withholds_the_heartbeat(self):
        self.apple()
        self.env["CHB_POST_RUN"] = "exit 3"
        result, logs = self.run_job()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("post-run failed", logs)
        self.assertFalse(self.seen)
        self.assertTrue((self.archive / "callhistory.db.gz").exists())

    def test_stale_gzip_cannot_hide_failed_backup(self):
        self.archive.mkdir(parents=True)
        stale = self.home / "stale-callhistory.db"
        self.sql(
            stale, "CREATE TABLE ZCALLRECORD(ZDATE); INSERT INTO ZCALLRECORD VALUES(2);"
        )
        compressed = self.archive / "callhistory.db.gz"
        compressed.write_bytes(gzip.compress(stale.read_bytes()))
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"unreadable source")
        result, _ = self.run_job()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.seen)
        self.assertEqual(gzip.decompress(compressed.read_bytes()), stale.read_bytes())

    def test_required_snapshot_without_calls_schema_does_not_ping(self):
        self.sql(self.source, "CREATE TABLE unrelated(x);")
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.seen)
        self.assertIn("apple=unverified", logs)

    def test_expected_whatsapp_unavailable_does_not_ping(self):
        self.apple()
        self.env["CHB_EXPECT_WHATSAPP"] = "1"
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.seen)
        self.assertIn("whatsapp=expected-unavailable", logs)

    def test_corrupt_optional_input_cannot_look_like_complete_capture(self):
        self.apple()
        self.whatsapp.mkdir(parents=True)
        (self.whatsapp / "CallHistory.sqlite").write_bytes(b"unreadable source")
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.seen)
        self.assertIn("whatsapp=partial", logs)

    def test_all_available_sources_are_explicitly_verified(self):
        self.apple()
        self.sql(
            self.whatsapp / "CallHistory.sqlite", "CREATE TABLE ZWACDCALLEVENT(ZDATE);"
        )
        self.sql(self.whatsapp / "LID.sqlite", "CREATE TABLE mapping(x);")
        self.biome.mkdir(parents=True)
        (self.biome / "fixture").write_bytes(b"synthetic stream")
        self.env["CHB_EXPECT_WHATSAPP"] = "1"
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.seen, [(SECRET_PATH, b"")])
        self.assertIn("coverage: apple=verified whatsapp=verified biome=verified", logs)

    def test_wal_mode_whatsapp_sources_verify(self):
        self.apple()
        self.sql(
            self.whatsapp / "CallHistory.sqlite",
            "PRAGMA journal_mode=WAL; CREATE TABLE ZWACDCALLEVENT(ZDATE);",
        )
        self.sql(
            self.whatsapp / "LID.sqlite",
            "PRAGMA journal_mode=WAL; CREATE TABLE mapping(x);",
        )
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertIn("whatsapp=verified", logs)

    def test_unreadable_biome_input_cannot_look_complete(self):
        self.apple()
        self.biome.mkdir(parents=True)
        private = self.biome / "fixture"
        private.write_bytes(b"synthetic stream")
        private.chmod(0)
        self.addCleanup(private.chmod, 0o600)
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.seen)
        self.assertIn("biome=partial", logs)

    def test_monitor_transport_failure_does_not_change_backup_exit(self):
        self.apple()
        self.response_status = 503
        result, logs = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.seen, [(SECRET_PATH, b"")])
        self.assertIn("heartbeat ping failed", logs)

    def test_manual_run_without_launchd_supplier_does_not_ping(self):
        self.apple()
        del self.env["CHB_HEALTHCHECK_URL_COMMAND"]
        result, _ = self.run_job()
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.seen)
