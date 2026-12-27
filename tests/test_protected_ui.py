"""Offscreen controls with inert tray, background and worker ingress."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, PropertyMock, patch

from PySide6.QtWidgets import QMessageBox
from szu_guardian import ui
from szu_guardian.models import AppConfig, ZONE_DORMITORY
from szu_guardian.monitor import MonitorController, MonitorEvent
from szu_guardian.storage import ConfigStore


class ProtectedControls(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ConfigStore(Path(tmp.name) / "demo-config.json")
        self.app = app = ui.GuardianApp(self.store, preview=True)
        for timer in (app.timer, app.clock_timer, app.uu_timer):
            timer.stop()
        self.addCleanup(self.close)

    def close(self):
        self.app.is_exiting = True
        self.app.preview = True
        self.app.window.close()
        self.app.qt.processEvents()

    def test_pause_resume_keeps_exact_saved_binding_without_writing_autostart(self):
        app = self.app
        app.username.setText("fiction-only-owner")
        app.password.setText("fiction-only-secret")
        self.assertTrue(app._save_settings(quiet=True))
        original = self.store.path.read_bytes()
        with (patch.object(app, "preview", False), patch.object(app.monitor, "start") as start,
              patch.object(ui, "set_autostart") as startup, patch.object(self.store, "save") as save):
            app._check_now()
            start.assert_called_once_with(app.config)
            save.assert_not_called()
            startup.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), original)
        self.assertTrue(self.store.unchanged(app.config))

    def test_only_application_or_only_direct_is_not_a_full_success(self):
        app = self.app
        for state, title in (("app_only", "应用可用"), ("direct_only", "直连可用")):
            app._apply_event(MonitorEvent("protection", "部分可用", app_state=state))
            app._apply_event(MonitorEvent("online", "部分可用"))
            self.assertEqual(app.status_title.text(), title)
            self.assertIn("待核实", app.status_badge.text())

    def test_default_enabled_and_immediate_explicit_off_before_first_credentials(self):
        app = self.app
        self.assertTrue(app.relogin.isChecked())
        self.assertIn("安全重登已开启", app.guard_status.text())
        self.assertFalse(app.relogin_button.isEnabled())
        app.relogin.setChecked(False)
        self.assertFalse(app.config.relogin)
        self.assertFalse(ConfigStore(self.store.path).load().relogin)
        self.assertIn("安全重登已关闭", app.guard_status.text())
        app.username.setText("fiction-only-owner")
        app.password.setText("fiction-only-secret")
        self.assertTrue(app._save_settings(quiet=True))
        self.assertFalse(self.store.load().relogin)
        app.relogin.setChecked(True)
        self.assertTrue(ConfigStore(self.store.path).load().relogin)

    def test_toggle_changes_the_running_configuration_and_cancel_state(self):
        app = self.app
        app.username.setText("fiction-only-owner")
        app.password.setText("fiction-only-secret")
        self.assertTrue(app._save_settings(quiet=True))
        with patch.object(MonitorController, "running", new_callable=PropertyMock, return_value=True):
            for selected in (False, True):
                app.relogin.setChecked(selected)
                self.assertTrue(app.monitor.actions_cancelled())
                accepted = app.monitor._take_pending_config()
                self.assertIs(accepted.relogin, selected)
                self.assertTrue(self.store.unchanged(accepted))
                self.assertIs(app.relogin_button.isEnabled(), selected)
            app._editing()
            self.assertTrue(app.monitor.actions_cancelled())
            self.assertIn("暂停", app.guard_status.text())
            app.config.zone = ZONE_DORMITORY
            app._protection_status()
            self.assertFalse(app.relogin_button.isEnabled())

    def test_manual_click_cancel_expired_and_confirmed_request_share_one_queue(self):
        app = self.app
        ask = Mock(return_value=QMessageBox.StandardButton.Cancel)
        with (patch.object(app, "preview", False),
              patch.object(MonitorController, "running", new_callable=PropertyMock, return_value=True),
              patch.object(app.monitor, "request_relogin", return_value="待复核") as enqueue,
              patch.object(QMessageBox, "question", ask)):
            app._protection_status()
            self.assertTrue(app.relogin_button.isEnabled())
            app.relogin_button.click()
            self.assertEqual(ask.call_args.args[-1], QMessageBox.StandardButton.Cancel)
            enqueue.assert_not_called()
            ask.return_value = QMessageBox.StandardButton.Yes
            with patch.object(ui, "time", Mock(monotonic=Mock(side_effect=[0, 46]))):
                app.relogin_button.click()
            enqueue.assert_not_called()
            app.relogin_button.click()
            enqueue.assert_called_once_with()
            self.assertIn("待复核", app.guard_status.text())

    def test_synthetic_toast_one_per_incident_old_responses_discarded_calms_on_recovery(self):
        app = self.app
        tray = Mock()
        tray.isVisible.return_value = tray.supportsMessages.return_value = True
        def deliver(state, lag=0, generation=0):
            message = "请手动检查 FlClash" if state == "alert" else "应用复核"
            event = MonitorEvent("protection", message, app_state=state,
                                 generation=app.monitor.generation + generation, issued_at=time.monotonic() - lag)
            app._apply_event(event)
        with patch.object(app, "tray", tray), patch.object(app, "preview", False):
            deliver("alert", lag=90)
            deliver("alert", generation=5)
            self.assertFalse(app._app_alert)
            tray.showMessage.assert_not_called()
            for _ in range(4):
                deliver("alert")
                app._apply_event(MonitorEvent("online", "网络仍可直连"))
                app._apply_event(MonitorEvent("waiting", "等待复查", next_in_seconds=60))
            self.assertEqual(tray.showMessage.call_count, 1)
            self.assertEqual(app.status_badge.text(), "请检查代理")
            self.assertEqual(app.status_title.text(), "直连可用")
            self.assertIn("FlClash", app.guard_status.toolTip())
            deliver("recovering")
            app._apply_event(MonitorEvent("online", "普通应用已响应"))
            self.assertEqual(app.status_badge.text(), "等待复测")
            self.assertNotIn("直连可用", app.island_title)
            deliver("resolved")
            app._apply_event(MonitorEvent("online", "应用已恢复"))
            self.assertFalse(app._app_alert)
            self.assertEqual(app.status_badge.text(), "连接正常")
            deliver("alert")
            self.assertEqual(tray.showMessage.call_count, 1)
            deliver("resolved")
            app._alert_after = 0
            deliver("alert")
            self.assertEqual(tray.showMessage.call_count, 2)
            app._apply_event(MonitorEvent("stopped", "已暂停"))
            self.assertFalse(app._app_alert)

    def test_public_source_notices_are_available_from_the_settings_button(self):
        from szu_guardian.notices import DOCUMENTS, NoticeDialog
        received = []

        def visit(viewer):
            self.assertTrue(viewer.view.isReadOnly())
            for index, (_, file) in enumerate(DOCUMENTS):
                viewer.choose.setCurrentIndex(index)
                value = viewer.view.toPlainText()
                self.assertNotIn("未能读取许可文件", value)
                self.assertGreater(len(value), 200, file)
                received.append(value)
            return 0

        with patch.object(NoticeDialog, "exec", visit):
            self.app.notices_button.click()
        self.assertEqual(len(received), len(DOCUMENTS))
        self.assertIn("2021 Vidar-Team", received[2])
        self.assertIn("2026 SZU Network Guardian contributors", received[1])
        self.assertIn("Apache License", received[3])
        self.assertIn("E99p1ant", received[0])

    def test_exit_switch_is_opt_in_and_does_not_override_relogin(self):
        app = self.app
        self.assertFalse(app.exit_flclash.isChecked())
        self.assertFalse(app.config.exit_flclash)
        app.exit_flclash.setChecked(True)
        self.assertTrue(self.store.load().exit_flclash)
        self.assertTrue(self.store.load().relogin)
        app.username.setText("fiction-only-owner")
        app.password.setText("fiction-only-secret")
        self.assertTrue(app._save_settings(quiet=True))
        with patch.object(MonitorController, "running", new_callable=PropertyMock, return_value=True):
            for selected in (False, True, False):
                app.exit_flclash.setChecked(selected)
                self.assertTrue(app.monitor.actions_cancelled())
                accepted = app.monitor._take_pending_config()
                self.assertIs(accepted.exit_flclash, selected)
                self.assertIs(self.store.load().exit_flclash, selected)
                self.assertTrue(accepted.relogin)
                self.assertTrue(self.store.unchanged(accepted))

    def test_unsaved_pause_is_visible_once_and_retry_clears_the_warning(self):
        from test_cold_cancel import ColdCancelTests
        lab, _ = ColdCancelTests.pending(self)
        app = self.app
        app.monitor = lab.controller
        ColdCancelTests.interrupt(self, lab, "stop", "read", persistent=True)
        event = next(e for e in lab.events if getattr(e, "app_state", "") == "cancel_pending")
        app.monitor.event_callback = app.events.put
        with patch.object(app, "preview", False), patch.object(app, "tray", Mock()) as tray:
            for _ in range(2):
                app._apply_event(event)
                app._apply_event(MonitorEvent("stopped", "监控已停止"))
            self.assertIn("未保存", app.status_badge.text())
            self.assertIn("重启", app.guard_status.text())
            self.assertIn("重启", tray.setToolTip.call_args.args[0])
            self.assertFalse(app.cancel_button.isHidden())
            self.assertTrue(app.cancel_button.isEnabled())
            with patch.object(lab.state.journal, "_read", side_effect=OSError("secret")):
                app.cancel_button.click()
                self.assertNotIn("secret", app.guard_status.text())
                self.assertIn("未保存", app.status_badge.text())
            tray.showMessage.assert_called_once()
            app.cancel_button.click()
            self.assertTrue(app.cancel_button.isHidden())
            self.assertIn("已暂停", app.status_badge.text())
            self.assertNotIn("未保存", tray.setToolTip.call_args.args[0])
            self.assertNotIn("未保存", app.guard_status.text())
            self.assertEqual(lab.state.journal.load().campus, "hold")
            self.assertEqual(lab.actions, ["refresh", "logout"])
            tray.showMessage.assert_called_once()

    def test_uu_manual_confirmation_must_be_fresh_and_still_paused(self):
        app = self.app
        with (patch.object(app, "preview", False),
              patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
              patch.object(app, "_background") as start):
            with patch.object(ui, "time", Mock(monotonic=Mock(side_effect=[0, 180]))):
                app._restart_uu_now()
            start.assert_not_called()
            app._restart_uu_now()
            start.assert_called_once()

    def test_no_private_details_reach_a_text_widget_or_log(self):
        self.app.config = AppConfig("test-owner-xyz", "test-password-xyz")
        for item in ("test-owner-xyz", "test-password-xyz", "10.42.0.5", "https://example.invalid/?k=value"):
            self.app._apply_event(MonitorEvent("note", "fixture " + item))
            self.assertNotIn(item, self.app.log_text.toPlainText())
            for log in self.app.local_log.directory.glob("*.log"):
                self.assertNotIn(item, log.read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
