"""Windows account encryption and the durable action interlock, using dummy data."""
import json
import math
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from guard_lab import Lab
from szu_guardian import safety
from szu_guardian.local_log import safe_line
from szu_guardian.models import AppConfig, ZONE_AUTO, ZONE_OFFICE
from szu_guardian.safety import COOLDOWN, Journal, ProtectionError, Record
from szu_guardian.storage import ConfigStore, protect_secret


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "saved.json"
        self.store = ConfigStore(self.path)

    def test_new_and_previously_missing_enabled_explicit_off_preserved_after_upgrade(self):
        self.assertTrue(self.store.load().relogin)
        cipher = protect_secret("fiction-only")
        for version in (1, 2, 3):
            for selected in (None, False, True):
                with self.subTest(version=version, selected=selected):
                    raw = dict(schema_version=version, username="fictional-owner", password_dpapi=cipher,
                               zone=ZONE_OFFICE, autostart=True, restart_uu_remote=False,
                               interval_minutes=7, direct_mode=True, start_on_launch=False)
                    if selected is not None:
                        raw["relogin"] = selected
                    self.path.write_text(json.dumps(raw), encoding="utf-8")
                    old = self.store.load()
                    self.assertIs(old.relogin, selected is not False)
                    self.assertFalse(self.store.problem)
                    self.assertTrue(self.store.unchanged(old))
                    self.assertEqual(old.interval_minutes, 7)
                    self.assertTrue(old.autostart)
                    self.assertFalse(old.start_on_launch or old.restart_uu_remote)
                    self.assertEqual(old.zone, ZONE_AUTO if version == 1 else ZONE_OFFICE)
                    self.assertNotIn("fictional-owner", repr(old))
                    self.store.save(old)
                    data = self.path.read_text(encoding="utf-8")
                    self.assertNotIn("fictional-owner", data)
                    self.assertNotIn("fiction-only", data)
                    self.assertEqual(json.loads(data)["schema_version"], 4)
                    self.assertEqual(ConfigStore(self.path).load(), old)
                    self.assertTrue(self.store.unchanged(old))

    def test_broken_switch_or_unknown_schema_never_become_new_installation(self):
        for raw in ('[]', 'x', '{"relogin":0}', '{"relogin":"false"}', '{"relogin":null}',
                    '{"relogin":false,"relogin":true}', '{"RELOGIN":true}',
                    '{"schema_version":4}', '{"schema_version":90}', '{"direct_mode":"yes"}',
                    '{"username":"fake","password_dpapi":"not a valid blob"}'):
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                config = self.store.load()
                self.assertFalse(config.start_on_launch or config.relogin)
                self.assertTrue(self.store.problem)
                self.assertFalse(self.store.unchanged(config))
                with self.assertRaises(ValueError):
                    self.store.save(config, options_only=True)
                self.assertEqual(self.path.read_text(encoding="utf-8"), raw)

    def test_unchanged_only_if_settings_file_matches_and_revision_only_changes_with_credentials(self):
        cfg = AppConfig("owner-example", "synthetic")
        self.store.save(cfg)
        first = cfg.credential_revision
        cfg.relogin = False
        self.assertFalse(self.store.unchanged(cfg))
        self.store.save(cfg)
        self.assertEqual(first, cfg.credential_revision)
        cfg.password = "new-value"
        self.store.save(cfg)
        self.assertNotEqual(first, cfg.credential_revision)
        self.path.write_bytes(self.path.read_bytes() + b" ")
        self.assertFalse(self.store.unchanged(cfg))
        with self.assertRaises(ValueError):
            self.store.save(cfg)

    def test_no_credential_or_location_is_a_log_message(self):
        for data in ("fixture-id", "fiction-only", "https://host.invalid/a?z=masked", "ip=private",
                     "10.42.0.121", "2001:db8::1", "00-11-22-33-44-55", "C:\\dummy\\test",
                     "x?password=unknown", "user_account=a", "access_token=any", "x&info=anything"):
            self.assertNotIn(data, safe_line("failed " + data, ("fixture-id", "fiction-only")))
        self.assertIn("复核", safe_line("登录前再次复核"))


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "actions.json"
        self.wall = 1900000000.0
        self.book = Journal(self.path, lambda: self.wall)
        self.book.load()

    def test_stale_writers_clock_rollback_and_restart_never_unlock(self):
        stale = Journal(self.path, lambda: self.wall)
        stale.load()
        self.book.update(campus="logout", campus_until=self.wall + COOLDOWN)
        with self.assertRaises(ProtectionError):
            stale.update(campus="ready")
        self.wall += 5
        self.book.load()
        self.wall -= 3
        with self.assertRaises(ProtectionError):
            self.book.load()
        self.wall -= 10
        with self.assertRaises(ProtectionError):
            Journal(self.path, lambda: self.wall).load()
        self.wall += 18
        restored = Journal(self.path, lambda: self.wall).load()
        self.assertEqual(restored.campus, "logout")
        self.assertGreater(restored.campus_until, self.wall)

    def test_lost_ledger_corrupt_marker_and_corrupt_record(self):
        saved = self.path.read_bytes()
        self.path.unlink()
        with self.assertRaises(ProtectionError):
            Journal(self.path).load()
        for invalid in (b"", b"{", saved + b" ", saved.replace(b"ready", b"login"),
                        b'{"state":"{}","state":"{}"}', b"x" * 8193):
            self.path.write_bytes(invalid)
            with self.assertRaises(ProtectionError):
                Journal(self.path, lambda: self.wall).load()
        self.path.write_bytes(saved)
        self.path.with_suffix(".lock").unlink()
        with self.assertRaises(ProtectionError):
            Journal(self.path, lambda: self.wall).load()

    def test_malformed_checksummed_values_cannot_unlock_or_replay(self):
        for change in (dict(serial=True), dict(stamp=-1), dict(failures=3.5),
                       dict(next_login=self.wall + COOLDOWN + 2), dict(campus="typo"),
                       dict(campus="offline", campus_until=self.wall + 50),
                       dict(prepares=3), dict(ticket="broken"), dict(logins=[self.wall] * 5),
                       dict(refreshes=[self.wall]), dict(all_refreshes=[self.wall + 10])):
            with self.subTest(change=change):
                self.path.write_bytes(safety._encode(replace(self.book.record, **change)))
                with self.assertRaises(ProtectionError):
                    Journal(self.path, lambda: self.wall).load()

    def test_existing_os_lock_blocks_a_concurrent_commit_and_crash_releases_it(self):
        with safety._exclusive(self.path):
            with self.assertRaises(ProtectionError):
                Journal(self.path, lambda: self.wall).update(campus_until=self.wall + 30)
        self.assertEqual(self.book.load().campus_until, 0)

    def test_write_rollback_including_a_failed_prelogout_reservation(self):
        lab = Lab(self)
        lab.arm()
        previous = lab.disk.read_bytes()
        with patch.object(safety, "atomic_save", side_effect=OSError("synthetic write failure")):
            result = lab.tick()
        self.assertFalse(result.connected)
        self.assertNotIn("synthetic write failure", lab.summary())
        self.assertEqual(lab.disk.read_bytes(), previous)
        self.assertEqual(lab.actions, ["refresh"])
        lab.restart()
        lab.run(4)
        self.assertEqual(lab.actions, ["refresh"])

    def test_no_actions_on_nonfinite_or_backward_clock(self):
        for value in (math.inf, -math.inf, math.nan, -1):
            with self.subTest(value=value), self.assertRaises(ProtectionError):
                Journal(self.path, lambda: value).load()

    def test_original_six_hour_logout_cooldown_survives_restart_and_new_failure(self):
        lab = Lab(self)
        lab.run(5)
        self.assertEqual(lab.actions, ["refresh", "logout", "login"])
        lab.restart()
        lab.direct = lab.app = "timeout"
        lab.clock.sleep(700)
        lab.run(8)
        self.assertEqual(lab.actions.count("logout"), 1)
        self.assertGreater(lab.state.journal.load().campus_until, lab.wall())
        self.assertIn("6 小时冷却", lab.summary())


if __name__ == "__main__":
    unittest.main()
