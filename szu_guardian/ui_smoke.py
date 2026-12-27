import time
from pathlib import Path
from .storage import ConfigStore
from .monitor import MonitorEvent


def _settle(app, seconds: float = 0.8) -> None:
    """Let page fades and spring animations finish before a screenshot."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.qt.processEvents()
        time.sleep(0.01)


def render(destination: Path) -> None:
    """Render demo screenshots (fake account, example data) into ``destination``."""
    from .ui import GuardianApp
    destination.mkdir(parents=True, exist_ok=True)
    app = GuardianApp(ConfigStore(destination / 'demo-config.json'), preview=True)
    app.username.setText('演示账号')
    app.password.setText('demonstration')
    app.interval.setValue(3)
    app.active_interval = 3
    app.uu_status.setText('完整重启：主程序 + 后台服务（已授权）')
    app.authorize_button.setText('取消授权')
    app._set_running_buttons(True)
    # Preview is inert even when enabled. Show the running layout without
    # starting any monitor, single-instance channel or control process.
    app.relogin_button.setEnabled(True)
    app.events.put(('uu-conn', 5))
    app._poll()
    app._apply_event(MonitorEvent('online', '网络检测正常（3/3 个探针通过）'))
    app._apply_event(MonitorEvent('waiting', '下次检测', next_in_seconds=45))
    app.next_check = time.time() + 39
    app._update_countdown()
    app.window.show()
    _settle(app, 1.2)
    for index, name in [(0, '状态页'), (1, '记录页'), (2, '设置页')]:
        app._select_page(index)
        _settle(app)
        if not app.window.grab().save(str(destination / (name + '.png'))):
            raise OSError('截图写入失败')
    settings = app.pages.widget(2)
    settings.ensureWidgetVisible(app.exit_flclash, 0, 175)
    _settle(app, 0.3)
    app.window.grab().save(str(destination / '安全重登.png'))
    # Fail the packaged preview if a notice was omitted from the archive.
    from .notices import DOCUMENTS, read
    if not all(read(index).strip() for index in range(len(DOCUMENTS))):
        raise OSError("缺少许可文件")
    app._select_page(0)
    alert = "国内直连可用，应用代理持续异常。请手动暂停 FlClash 复测，检查节点或虚拟网卡"
    app._apply_event(MonitorEvent("protection", alert, app_state="alert"))
    app.relogin_button.setEnabled(True)
    app._apply_event(MonitorEvent("online", alert))
    app._apply_event(MonitorEvent("waiting", "应用复查", next_in_seconds=45))
    _settle(app)
    app.window.grab().save(str(destination / '代理提醒.png'))
    app._apply_event(MonitorEvent("protection", "国内直连和应用访问均已连续复测通过", app_state="resolved"))
    app._apply_event(MonitorEvent("online", "校园网已连接"))
    app._apply_event(MonitorEvent("waiting", "下次检测", next_in_seconds=45))
    app.island.expand()
    _settle(app, 1.0)
    app.window.grab().save(str(destination / '灵动岛展开.png'))
    app.island.collapse()
    app._apply_event(MonitorEvent('protection', '校园网认证已失效，等待普通登录复查'))
    app._apply_event(MonitorEvent('offline', '校园网认证已失效', 'warning'))
    app._apply_event(MonitorEvent('waiting', '重试', next_in_seconds=30))
    _settle(app, 1.2)
    app.window.grab().save(str(destination / '掉线.png'))
    app._apply_theme('#ADE5D1')
    app._apply_event(MonitorEvent('protection', '国内直连和应用访问均已复测通过'))
    app._apply_event(MonitorEvent('online', '恢复'))
    _settle(app, 1.2)
    app.window.grab().save(str(destination / '薄荷绿.png'))
    app.timer.stop()
    app.clock_timer.stop()
    app.is_exiting = True
    app.window.close()
