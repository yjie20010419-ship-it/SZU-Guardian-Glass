"""Restart NetEase UU Remote (UU 远程 / GameViewer) after a campus reconnect.

UU Remote consists of two layers:

* ``GameViewer.exe`` - the tray/main program, running as the logged-in user.
* ``GameViewerService`` - a LocalSystem Windows service which spawns
  ``GameViewerServer.exe`` and ``GameViewerHealthd.exe``.

The main program can always be restarted.  Restarting the service needs
administrator rights, so it only happens when the guardian itself is elevated
or after the user has authorised a one-off elevated scheduled task.  That task
only runs fixed System32 commands, so moving or replacing the guardian EXE can
neither break it nor be used to run something else with elevated rights.
"""

from __future__ import annotations

import csv
import ctypes
import ipaddress
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape


SERVICE_NAME = "GameViewerService"
CLIENT_IMAGE = "GameViewer.exe"
SERVICE_IMAGES = (
    "GameViewerService.exe",
    "GameViewerServer.exe",
    "GameViewerHealthd.exe",
)
RUN_VALUE_NAME = "GameViewer"
UNINSTALL_DISPLAY_NAME = "UU远程"
CLIENT_AUTO_RUN_ARGUMENT = "--auto-run"
ELEVATED_TASK_NAME = "SZUNetworkGuardian-UURemoteRestart"

SERVICE_RESTART_TIMEOUT_SECONDS = 60.0
CLIENT_START_TIMEOUT_SECONDS = 15.0
POLL_SECONDS = 0.5

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
_SERVICE_KEY = rf"SYSTEM\CurrentControlSet\Services\{SERVICE_NAME}"

_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
# Leave the guardian's job object, so UU keeps running even if whatever
# started the guardian ends its whole process tree (e.g. an app update).
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_SC_MANAGER_CONNECT = 0x0001
_SERVICE_QUERY_STATUS = 0x0004
_SC_STATUS_PROCESS_INFO = 0
_SERVICE_RUNNING = 4

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_ERROR_CANCELLED = 1223
_TASKKILL_NOT_FOUND = 128

ProgressCallback = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class RestartResult:
    success: bool
    message: str
    level: str = "success"


@dataclass(frozen=True, slots=True)
class ServiceState:
    state: int
    pid: int

    @property
    def running(self) -> bool:
        return self.state == _SERVICE_RUNNING


# --------------------------------------------------------------------------
# Low-level helpers.  Every side effect goes through _run() or _launch(), so
# the tests can replace exactly these two and never touch the real machine.
# --------------------------------------------------------------------------


def _system_tool(name: str) -> str:
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return str(Path(root) / "System32" / name)


def _run(arguments: list[str], timeout: float = 90.0) -> tuple[int, str]:
    """Run a console tool hidden; return ``(exit code, combined output)``."""
    try:
        completed = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="oem" if os.name == "nt" else None,
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, type(exc).__name__
    return completed.returncode, completed.stdout or ""


def _launch(command: list[str]) -> None:
    """Start the UU Remote main program detached from the guardian."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("_PYI_", "_MEIPASS"))
    }
    # A PyInstaller one-file EXE points the DLL search directory at its
    # temporary unpack folder, and child processes inherit that.  Reset it
    # while spawning so UU Remote loads its own DLLs.
    bundle_directory = getattr(sys, "_MEIPASS", None)
    kernel32 = ctypes.windll.kernel32
    if bundle_directory:
        kernel32.SetDllDirectoryW(None)
    flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
    try:
        for extra in (_CREATE_BREAKAWAY_FROM_JOB, 0):
            try:
                subprocess.Popen(
                    command,
                    cwd=str(Path(command[0]).parent),
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags | extra,
                )
                return
            except PermissionError:
                # The job forbids breaking away: start UU normally instead.
                if not extra:
                    raise
    finally:
        if bundle_directory:
            kernel32.SetDllDirectoryW(str(bundle_directory))


def is_elevated() -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


# --------------------------------------------------------------------------
# Locating UU Remote.
# --------------------------------------------------------------------------


def _split_command_line(command: str) -> list[str]:
    """Split a registry command line into ``[executable, *arguments]``."""
    command = command.strip()
    if command.startswith('"'):
        end = command.find('"', 1)
        if end < 0:
            return []
        return [command[1:end], *command[end + 1 :].split()]
    end = command.lower().find(".exe")
    if end < 0:
        return []
    return [command[: end + 4], *command[end + 4 :].split()]


def _read_registry_string(root: int, key_path: str, value_name: str) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(root, key_path, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
    except OSError:
        return None
    return value if isinstance(value, str) and value else None


def _uninstall_entry_icon() -> str | None:
    import winreg

    views = (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY)
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in views:
            try:
                parent = winreg.OpenKey(
                    root, _UNINSTALL_KEY, 0, winreg.KEY_READ | view
                )
            except OSError:
                continue
            with parent:
                index = 0
                while True:
                    try:
                        name = winreg.EnumKey(parent, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(parent, name) as entry:
                            display, _ = winreg.QueryValueEx(entry, "DisplayName")
                            if display != UNINSTALL_DISPLAY_NAME:
                                continue
                            icon, _ = winreg.QueryValueEx(entry, "DisplayIcon")
                    except OSError:
                        continue
                    if isinstance(icon, str) and icon:
                        return icon
    return None


def _launch_command_candidates() -> list[list[str]]:
    import winreg

    candidates: list[list[str]] = []

    # 1. UU Remote's own auto-start entry: the exact command it uses at logon.
    run_command = _read_registry_string(
        winreg.HKEY_CURRENT_USER, _RUN_KEY, RUN_VALUE_NAME
    )
    if run_command:
        candidates.append(_split_command_line(run_command))

    # 2. The launcher sits next to the service executable.
    service_command = _read_registry_string(
        winreg.HKEY_LOCAL_MACHINE, _SERVICE_KEY, "ImagePath"
    )
    if service_command:
        parts = _split_command_line(service_command)
        if parts:
            candidates.append(
                [str(Path(parts[0]).with_name(CLIENT_IMAGE)), CLIENT_AUTO_RUN_ARGUMENT]
            )

    # 3. The "Apps & features" entry.
    icon = _uninstall_entry_icon()
    if icon:
        parts = _split_command_line(icon.split(",")[0])
        if parts:
            candidates.append([parts[0], CLIENT_AUTO_RUN_ARGUMENT])

    # 4. Default install locations.
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            candidates.append(
                [
                    str(Path(base) / "Netease" / "GameViewer" / CLIENT_IMAGE),
                    CLIENT_AUTO_RUN_ARGUMENT,
                ]
            )
    return candidates


def find_launch_command() -> list[str] | None:
    """Return the command that starts UU Remote, or ``None`` if not installed."""
    if sys.platform != "win32":
        return None
    for candidate in _launch_command_candidates():
        if candidate and Path(candidate[0]).is_file():
            return candidate
    return None


# --------------------------------------------------------------------------
# Service state (read-only; available to non-elevated users).
# --------------------------------------------------------------------------


def query_service(name: str = SERVICE_NAME) -> ServiceState | None:
    """Return the service state, or ``None`` when the service does not exist."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    class ServiceStatusProcess(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD),
            ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD),
            ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD),
            ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
            ("dwProcessId", wintypes.DWORD),
            ("dwServiceFlags", wintypes.DWORD),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenSCManagerW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    advapi32.OpenSCManagerW.restype = ctypes.c_void_p
    advapi32.OpenServiceW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    advapi32.OpenServiceW.restype = ctypes.c_void_p
    advapi32.QueryServiceStatusEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.QueryServiceStatusEx.restype = wintypes.BOOL
    advapi32.CloseServiceHandle.argtypes = [ctypes.c_void_p]
    advapi32.CloseServiceHandle.restype = wintypes.BOOL

    manager = advapi32.OpenSCManagerW(None, None, _SC_MANAGER_CONNECT)
    if not manager:
        return None
    try:
        service = advapi32.OpenServiceW(manager, name, _SERVICE_QUERY_STATUS)
        if not service:
            return None
        try:
            status = ServiceStatusProcess()
            needed = wintypes.DWORD()
            ok = advapi32.QueryServiceStatusEx(
                service,
                _SC_STATUS_PROCESS_INFO,
                ctypes.byref(status),
                ctypes.sizeof(status),
                ctypes.byref(needed),
            )
            if not ok:
                return None
            return ServiceState(int(status.dwCurrentState), int(status.dwProcessId))
        finally:
            advapi32.CloseServiceHandle(service)
    finally:
        advapi32.CloseServiceHandle(manager)


# --------------------------------------------------------------------------
# The elevated scheduled task ("完整重启" authorisation).
# --------------------------------------------------------------------------


def _service_restart_script() -> str:
    """One cmd.exe line that restarts the service; needs administrator rights."""
    net = _system_tool("net.exe")
    taskkill = _system_tool("taskkill.exe")
    images = " ".join(f"/IM {image}" for image in SERVICE_IMAGES)
    return (
        f"{net} stop {SERVICE_NAME} & "
        f"{taskkill} /F {images} & "
        f"{net} start {SERVICE_NAME}"
    )


def _task_xml(user_id: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>SZU 网络守护：校园网重连后重启 UU 远程后台服务</Description>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user_id)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(_system_tool("cmd.exe"))}</Command>
      <Arguments>{escape(f'/d /c "{_service_restart_script()}"')}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def elevated_task_exists() -> bool:
    if sys.platform != "win32":
        return False
    code, _ = _run([_system_tool("schtasks.exe"), "/Query", "/TN", ELEVATED_TASK_NAME])
    return code == 0


def _run_as_administrator(executable: str, parameters: str) -> int:
    """Run a program elevated (one UAC prompt) and return its exit code."""
    if is_elevated():
        code, _ = _run([executable, *_split_parameters(parameters)])
        return code

    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    info = ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = _SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = executable
    info.lpParameters = parameters
    info.nShow = 0  # SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == _ERROR_CANCELLED:
            raise PermissionError("已取消管理员授权")
        raise ctypes.WinError(error)
    if not info.hProcess:
        raise OSError("无法获取提权进程的执行结果")
    try:
        kernel32.WaitForSingleObject(info.hProcess, 60_000)
        exit_code = wintypes.DWORD(1)
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
        return int(exit_code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


def _split_parameters(parameters: str) -> list[str]:
    result: list[str] = []
    current = ""
    quoted = False
    for character in parameters:
        if character == '"':
            quoted = not quoted
        elif character == " " and not quoted:
            if current:
                result.append(current)
                current = ""
        else:
            current += character
    if current:
        result.append(current)
    return result


def register_elevated_task() -> None:
    """Create the elevated restart task.  Shows one UAC prompt."""
    if sys.platform != "win32":
        raise OSError("完整重启授权仅支持 Windows")
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if not user:
        raise OSError("无法确定当前 Windows 用户")
    user_id = f"{domain}\\{user}" if domain else user

    handle, temporary_name = tempfile.mkstemp(suffix=".xml", prefix="szu-guardian-")
    os.close(handle)
    temporary = Path(temporary_name)
    try:
        temporary.write_text(_task_xml(user_id), encoding="utf-16")
        code = _run_as_administrator(
            _system_tool("schtasks.exe"),
            f'/Create /TN "{ELEVATED_TASK_NAME}" /XML "{temporary}" /F',
        )
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass
    if code != 0 or not elevated_task_exists():
        raise OSError(f"创建计划任务失败（schtasks 返回 {code}）")


def unregister_elevated_task() -> None:
    """Remove the elevated restart task.  Shows one UAC prompt."""
    if not elevated_task_exists():
        return
    code = _run_as_administrator(
        _system_tool("schtasks.exe"),
        f'/Delete /TN "{ELEVATED_TASK_NAME}" /F',
    )
    if code != 0 or elevated_task_exists():
        raise OSError(f"删除计划任务失败（schtasks 返回 {code}）")


def describe_status() -> str:
    """One line for the settings UI describing what a restart will cover."""
    if sys.platform != "win32":
        return "仅支持 Windows"
    if find_launch_command() is None and query_service() is None:
        return "未检测到 UU 远程"
    if query_service() is None:
        return "将重启主程序（未发现后台服务）"
    if is_elevated():
        return "完整重启：主程序 + 后台服务（当前已是管理员）"
    if elevated_task_exists():
        return "完整重启：主程序 + 后台服务（已授权）"
    return "仅重启主程序；后台服务需先授权完整重启"


# --------------------------------------------------------------------------
# The restart itself.
# --------------------------------------------------------------------------


def _kill_image(image: str) -> bool:
    """Force-stop every process with this image name.  True if none remain."""
    code, _ = _run([_system_tool("taskkill.exe"), "/F", "/T", "/IM", image])
    return code in (0, _TASKKILL_NOT_FOUND)


def _image_running(image: str) -> bool:
    code, output = _run(
        [
            _system_tool("tasklist.exe"),
            "/FI",
            f"IMAGENAME eq {image}",
            "/FO",
            "CSV",
            "/NH",
        ]
    )
    return code == 0 and image.lower() in output.lower()


def _wait_until(
    condition: Callable[[], bool],
    timeout: float,
    sleeper: Callable[[float], None],
) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if condition():
            return True
        if time.monotonic() >= deadline:
            return False
        sleeper(POLL_SECONDS)


def _restart_service(
    service: ServiceState | None,
    sleeper: Callable[[float], None],
    before_service: Callable[[], bool] | None = None,
) -> tuple[str, str]:
    """Restart the background service.

    Returns ``(status, detail)`` with status ``restarted``, ``skipped`` or
    ``failed``.
    """
    if service is None:
        return "skipped", "未发现后台服务"

    def restarted() -> bool:
        current = query_service()
        return bool(current and current.running and current.pid != service.pid)

    if is_elevated():
        if before_service and not before_service():
            return "failed", "空闲、服务身份或取消状态变化，已保留后台服务"
        _run([_system_tool("cmd.exe"), "/d", "/c", _service_restart_script()])
        if _wait_until(restarted, 10.0, sleeper):
            return "restarted", ""
        return "failed", "后台服务未能重新启动"

    if not elevated_task_exists():
        return "skipped", "未授权完整重启"

    # Task existence checks may block. Recheck after them, at the actual
    # service action, never on the evidence that authorized the client stop.
    if before_service and not before_service():
        return "failed", "空闲、服务身份或取消状态变化，已保留后台服务"
    code, _ = _run([_system_tool("schtasks.exe"), "/Run", "/TN", ELEVATED_TASK_NAME])
    if code != 0:
        return "failed", "无法触发已授权的重启任务，请重新授权完整重启"
    if _wait_until(restarted, SERVICE_RESTART_TIMEOUT_SECONDS, sleeper):
        return "restarted", ""
    return (
        "failed",
        f"后台服务未在 {SERVICE_RESTART_TIMEOUT_SECONDS:g} 秒内完成重启",
    )


def restart_uu_remote(
    progress_callback: ProgressCallback | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    *,
    before_stop: Callable[[], bool] | None = None,
    service_guard: Callable[[ServiceState], bool] | None = None,
    frontend_absent: Callable[[], bool] | None = None,
) -> RestartResult:
    """Stop UU Remote and start it again.  Never raises for expected failures."""
    if sys.platform != "win32":
        return RestartResult(False, "重启 UU 远程仅支持 Windows", "warning")

    command = find_launch_command()
    service = query_service()
    if command is None and service is None:
        return RestartResult(False, "未检测到 UU 远程，已跳过重启", "warning")

    if progress_callback:
        progress_callback("正在重启 UU 远程…")

    # The automatic path revalidates after lookup, progress delivery and
    # service queries. The manual path is separately confirmed in the UI.
    if before_stop and (not command or not before_stop()):
        return RestartResult(False, "操作前复核未确认空闲，保留 UU 远程", "warning")
    began = time.monotonic()
    try:
        client_stopped = _kill_image(CLIENT_IMAGE)
    except (OSError, subprocess.TimeoutExpired):
        client_stopped = False

    def allow_service() -> bool:
        return bool(service_guard and service and 0 <= time.monotonic() - began <= 5
                    and service_guard(service) and 0 <= time.monotonic() - began <= 5)

    service_status, service_detail = "failed", "未确认主程序正常退出，保留后台服务"
    if client_stopped:
        if before_stop is None:
            service_status, service_detail = _restart_service(service, sleeper)
        elif frontend_absent and frontend_absent():
            try:
                service_status, service_detail = _restart_service(service, sleeper, allow_service)
            except (OSError, subprocess.TimeoutExpired):
                service_status, service_detail = "failed", "未能复核后台服务，已停止后续操作"

    if command is None:
        return RestartResult(
            False,
            "已结束 UU 远程，但未找到主程序路径，无法重新启动",
            "warning",
        )
    if not before_stop and not client_stopped and _image_running(CLIENT_IMAGE):
        return RestartResult(
            False,
            "无法结束 UU 远程主程序（可能以管理员身份运行），未执行重启",
            "warning",
        )

    sleeper(1.0)
    # Even if cancelled or the stop result was lost, restore a definitely
    # absent frontend once. Never duplicate a surviving or replaced client.
    if before_stop and (not frontend_absent or not frontend_absent()):
        return RestartResult(False, "主程序仍在运行或无法确认退出，未重复启动，请检查 UU 远程", "warning")
    try:
        _launch(command)
    except OSError as exc:
        return RestartResult(False, f"UU 远程主程序启动失败（{type(exc).__name__}）", "warning")
    if not _wait_until(
        lambda: _image_running(CLIENT_IMAGE),
        CLIENT_START_TIMEOUT_SECONDS,
        sleeper,
    ):
        return RestartResult(
            False,
            "已发出启动命令，但未检测到 UU 远程主程序运行",
            "warning",
        )

    if service_status == "restarted":
        return RestartResult(True, "UU 远程已重启（主程序 + 后台服务）")
    if service_status == "failed":
        return RestartResult(
            False,
            f"UU 远程主程序已重启，但后台服务重启失败：{service_detail}",
            "warning",
        )
    return RestartResult(
        True,
        f"UU 远程主程序已重启（{service_detail}，后台服务未重启）",
    )


# --- Online check -----------------------------------------------------------
# UU Remote exposes no status API.  When it is online, GameViewerServer.exe
# keeps TLS connections to NetEase servers (seen as several ESTABLISHED TCP
# connections to port 443).  "No such connection for a minute after a
# restart" is therefore used as the sign that it did not come back.
ONLINE_IMAGE = "GameViewerServer.exe"
ONLINE_TIMEOUT_SECONDS = 60.0
ONLINE_POLL_SECONDS = 3.0


def _is_external(address: str) -> bool:
    host = address.rsplit(":", 1)[0].strip("[]")
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        return False
    if parsed.is_loopback or parsed.is_unspecified or parsed.is_link_local:
        return False
    # 198.18.0.0/15 is a proxy's fake-IP range: traffic still leaves the PC.
    if parsed in ipaddress.ip_network("198.18.0.0/15"):
        return True
    return not parsed.is_private


def _image_pids(image: str) -> set[int] | None:
    """Only an explicit 'no tasks' response represents an empty PID set."""
    try:
        code, output = _run(
            [_system_tool("tasklist.exe"), "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
            timeout=8,
        )
        if code or not output or "\ufffd" in output:
            return None
        if output.strip().casefold() in {
            "info: no tasks are running which match the specified criteria.",
            "信息: 没有运行的任务匹配指定标准。",
        }:
            return set()
        pids = set()
        for row in csv.reader(output.splitlines(), strict=True):
            if (len(row) != 5 or row[0].casefold() != image.casefold()
                    or not row[1].isascii() or not row[1].isdigit()
                    or not row[3].isdigit() or not row[4].strip()):
                return None
            pid = int(row[1])
            if not 0 < pid <= 0xFFFFFFFF or pid in pids:
                return None
            pids.add(pid)
        return pids or None
    except (OSError, subprocess.TimeoutExpired, csv.Error, ValueError):
        return None


def _uu_processes() -> dict[str, set[int]] | None:
    snapshot = {}
    known = set()
    for image in (ONLINE_IMAGE, CLIENT_IMAGE, SERVICE_IMAGES[0], SERVICE_IMAGES[2]):
        pids = _image_pids(image)
        if pids is None or (image == ONLINE_IMAGE and not pids) or known.intersection(pids):
            return None
        known.update(pids)
        snapshot[image] = pids
    return snapshot


def _endpoint(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    host, port = value.rsplit(":", 1)
    if not port.isascii() or not port.isdigit() or len(port) > 5 or not 0 <= int(port) <= 65535:
        raise ValueError("invalid port")
    if host.startswith("[") and host.endswith("]"):
        return ipaddress.IPv6Address(host[1:-1])
    return ipaddress.IPv4Address(host)


# netstat -ano prints Windows TCP state tokens even on Chinese Windows.
# A truncated state can otherwise make a real wildcard listener disappear.
_TCP_STATES = frozenset({
    "CLOSED", "LISTENING", "SYN_SENT", "SYN_RECEIVED", "SYN_RCVD", "ESTABLISHED",
    "FIN_WAIT1", "FIN_WAIT2", "FIN_WAIT_1", "FIN_WAIT_2", "CLOSE_WAIT", "CLOSING",
    "LAST_ACK", "TIME_WAIT", "DELETE_TCB", "BOUND",
})


def _socket_rows(output: str) -> list[list[str]] | None:
    """A truncated row, including a missing PID, may hide a live session."""
    if not output or "\ufffd" in output:
        return None
    rows = []
    for raw in output.splitlines():
        fields = raw.split()
        if not fields or raw.strip() in ("活动连接", "Active Connections"):
            continue
        if fields[0] in ("Proto", "协议") and fields[-1] == "PID":
            continue
        tcp = fields[0] == "TCP"
        if ((not tcp and fields[0] != "UDP") or len(fields) != (5 if tcp else 4)
                or not fields[-1].isascii() or not fields[-1].isdigit()):
            return None
        try:
            if int(fields[-1]) > 0xFFFFFFFF:
                return None
            local = _endpoint(fields[1])
            if tcp:
                peer = _endpoint(fields[2])
                if fields[3] not in _TCP_STATES or peer.version != local.version:
                    return None
                if fields[3] == "LISTENING" and (
                    not peer.is_unspecified or int(fields[2].rsplit(":", 1)[1])
                    or not int(fields[1].rsplit(":", 1)[1]) or not int(fields[-1])
                ):
                    return None
            elif fields[2] != "*:*":
                _endpoint(fields[2])
        except ValueError:
            return None
        rows.append(fields)
    return rows or None


def parse_established(netstat_output: str, pids: set[int]) -> int:
    """Count ESTABLISHED TCP connections to outside hosts owned by ``pids``."""
    count = 0
    for line in netstat_output.splitlines():
        fields = line.split()
        if len(fields) != 5 or fields[0].upper() != "TCP" or fields[3].upper() != "ESTABLISHED":
            continue
        try:
            pid = int(fields[4])
        except ValueError:
            continue
        if pid in pids and _is_external(fields[2]):
            count += 1
    return count


def online_connections() -> int | None:
    """External connections of UU's server process; None when it isn't running."""
    pids = _image_pids(ONLINE_IMAGE)
    if not pids:
        return None
    code, output = _run([_system_tool("netstat.exe"), "-ano", "-p", "TCP"])
    if code != 0 or _socket_rows(output) is None:
        return None
    return parse_established(output, pids)


_Processes = dict[str, set[int]]
_Generations = frozenset[tuple[str, int, int]]
_MAX_INVENTORY_AGE = 3.0
_FINAL_SOCKET_BUDGET = 0.5


def _uu_generations(processes: _Processes) -> _Generations | None:
    """Confirm image membership and PID lifetimes without opening UU services.

    The Windows SystemBasicProcessInformation snapshot has a unique sequence
    number for each process, including elevated services. Unsupported systems
    or an incomplete snapshot cannot authorize an automatic restart.
    """
    if sys.platform != "win32":
        return None
    from ctypes import wintypes as w

    class BasicProcess(ctypes.Structure):
        # SYSTEM_BASICPROCESS_INFORMATION with inline UNICODE_STRING fields.
        _fields_ = [
            ("next", w.ULONG), ("pid", w.HANDLE), ("parent", w.HANDLE),
            ("sequence", ctypes.c_uint64), ("length", w.USHORT),
            ("maximum", w.USHORT), ("name", ctypes.c_void_p),
        ]

    try:
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        query.argtypes = [w.ULONG, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
        query.restype = w.ULONG
        data = ctypes.create_string_buffer(1024 * 1024)
        used = w.ULONG()
        if (query(252, data, len(data), ctypes.byref(used)) != 0
                or not 0 < used.value <= len(data)):
            return None
        names = {image.casefold(): image for image in processes}
        sizes = {2 * len(image) for image in names}
        expected = {(image, pid) for image, pids in processes.items() for pid in pids}
        result = set()
        offset = 0
        while True:
            header_end = offset + ctypes.sizeof(BasicProcess)
            if header_end > used.value:
                return None
            row = BasicProcess.from_buffer(data, offset)
            end = offset + row.next if row.next else used.value
            if (end < header_end or end > used.value or row.length % 2
                    or row.length > row.maximum):
                return None
            if row.length:
                start = (row.name or 0) - ctypes.addressof(data)
                if not header_end <= start <= end - row.length:
                    return None
                if row.length in sizes:
                    name = data[start:start + row.length].decode("utf-16-le").casefold()
                    if name in names:
                        key = (names[name], row.pid)
                        if key not in expected or not row.sequence:
                            return None
                        expected.remove(key)
                        result.add((*key, row.sequence))
            if not row.next:
                break
            offset = end
        return frozenset(result) if result and not expected else None
    except (AttributeError, OSError, ctypes.ArgumentError, ValueError):
        return None


def _listener_overlap(row, listeners) -> bool:
    """An active local TCP endpoint can belong to a wildcard listener.

    Match actual address family and port. Keep unrelated owners, passive
    listeners and already closed sockets out of the remote-session veto.
    """
    if row[0] != "TCP" or row[3] in ("LISTENING", "TIME_WAIT", "CLOSED", "CLOSE_WAIT", "DELETE_TCB"):
        return False

    def local(value):
        address = _endpoint(value)
        return getattr(address, "ipv4_mapped", None) or address, int(value.rsplit(":", 1)[1])

    actual, port = local(row[1])
    for listener in listeners:
        bound, number = local(listener[1])
        if (number == port and bound.version == actual.version
                and (bound.is_unspecified or bound == actual)):
            return True
    return False


def _connection_state(processes: _Processes, timeout: float, listeners=None) -> int | None:
    """A complete socket table for the already identified processes."""
    code, output = _run([_system_tool("netstat.exe"), "-ano"], timeout=timeout)
    rows = _socket_rows(output) if code == 0 else None
    if not rows:
        return None
    pids = set().union(*processes.values())
    if listeners is not None:
        observed = tuple(sorted(tuple(row) for row in rows if int(row[-1]) in pids
                                and row[0] == "TCP" and row[3] == "LISTENING"))
        if not observed or observed != listeners:
            return None
        # A process may have disappeared in the gap between the last full
        # sample and this final netstat reading. Only re-read the inventory
        # for an active overlap outside the already known UU PIDs.
        conflicts = {int(row[-1]) for row in rows if int(row[-1]) not in pids
                     and _listener_overlap(row, observed)}
        if conflicts:
            from . import windows_state as win
            owners = win.processes()
            if 0 in conflicts or any(pid not in owners for pid in conflicts):
                return None
    # A loopback socket can be a real remote session through a forwarder.
    # Require the exact reverse socket, owned by this same UU inventory.
    peers = {}
    for row in rows:
        if row[0] == "TCP" and row[3] == "ESTABLISHED":
            peers.setdefault((row[1], row[2]), []).append(int(row[-1]))
    seen = set()
    uncertain = False
    for fields in rows:
        pid = int(fields[-1])
        if pid not in pids:
            continue
        seen.add(pid)
        if fields[0] == "TCP":
            if fields[3] in ("LISTENING", "TIME_WAIT", "CLOSED"):
                continue
            endpoint = fields[2]
            if _endpoint(endpoint).is_loopback:
                opposite = peers.get((fields[2], fields[1]), [])
                if (fields[3] != "ESTABLISHED" or len(opposite) != 1 or opposite[0] not in pids
                        or not _endpoint(fields[1]).is_loopback):
                    return None
                continue
        else:
            if fields[2] != "*:*":
                return None if _endpoint(fields[2]).is_loopback else 1
            # A UDP bind does not identify the application on the other
            # end. This includes a loopback bind used with a local relay.
            uncertain = True
            continue
        address = _endpoint(endpoint)
        if not address.is_loopback:
            if fields[0] == "TCP" and fields[3] == "ESTABLISHED":
                return 1
            uncertain = True
    return 0 if processes[ONLINE_IMAGE] <= seen and not uncertain else None


def _verified_probe() -> tuple[int | None, _Processes | None]:
    """Bracket each ordinary sample with independent process inventories."""
    try:
        processes = _uu_processes()
        if processes is not None:
            start = time.monotonic()
            state = _connection_state(processes, timeout=10)
            if (state is not None and processes == _uu_processes()
                    and 0 <= time.monotonic() - start <= _MAX_INVENTORY_AGE):
                return state, processes
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return None, None


def automatic_restart_probe() -> int | None:
    """Zero requires a known server, no live remote TCP and no ambiguous UDP."""
    return _verified_probe()[0]


def _final_idle(
    processes: _Processes, generations: _Generations, cancelled: Callable[[], bool], listeners=None,
) -> bool:
    """Last sample before stop. No tasklist, launch lookup or HTTP after it."""
    try:
        start = time.monotonic()
        if (not generations or cancelled() or _uu_generations(processes) != generations
                or not 0 <= time.monotonic() - start < _FINAL_SOCKET_BUDGET):
            return False
        # tasklist can take several seconds. Read the sockets again *after*
        # all four lookups, then use only the fast kernel identity snapshot,
        # cancellation / adapter check and the clock. This is not atomic.
        return (
            _connection_state(processes, timeout=_FINAL_SOCKET_BUDGET, listeners=listeners) == 0
            and _uu_generations(processes) == generations
            and not cancelled()
            and 0 <= time.monotonic() - start <= _FINAL_SOCKET_BUDGET
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def _restart_guard():
    from .remote_guard import RestartGuard
    return RestartGuard(time.monotonic)


def recover_if_offline(
    progress: ProgressCallback,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    network_ready: Callable[[], bool] = lambda: True,
    sleeper: Callable[[float], None] = time.sleep,
    probe: Callable[[], int | None] | None = None,
    restarter: Callable[..., RestartResult] | None = None,
    waiter: Callable[..., int | None] | None = None,
) -> RestartResult:
    """Automatic path only. Manual restarts retain explicit user confirmation."""
    waiter = waiter or wait_until_online
    guard = _restart_guard() if probe is None and restarter is None else None
    processes = None
    generations = None

    def sample() -> int | None:
        nonlocal processes, generations
        if probe is not None:
            return probe()
        count, current = _verified_probe()
        if count != 0 or not current:
            return count
        identity = _uu_generations(current)
        if not identity or (generations is not None and identity != generations):
            return None
        processes, generations = current, identity
        return 0

    def still_idle() -> bool:
        # Checking for cancellation on both sides also covers a notification
        # delivered while tasklist/netstat is executing.
        return not cancelled() and sample() == 0 and not cancelled()

    def before_stop() -> bool:
        # The final network recheck and all slow process lookups finish
        # before the time-bounded, generation-checked connection sample.
        return (
            still_idle() and processes is not None and generations is not None
            and network_ready() and guard is not None and guard.final()
            and _final_idle(processes, generations, cancelled, guard.listeners())
            and guard.fresh_signals()
        )

    for delay in (0, 10, 10):
        if delay:
            sleeper(delay)
        if cancelled():
            return RestartResult(False, "监控或网络已变化，未重启 UU 远程", "warning")
        count = sample()
        if count:
            return RestartResult(True, "UU 远程已有连接，保留当前进程，未重启")
        if count is None or guard is not None and not guard.remember():
            return RestartResult(False, "不能排除正在使用的远程连接，未重启 UU 远程", "warning")
    if (cancelled() or not find_launch_command() or cancelled()
            or not network_ready() or not still_idle()):
        return RestartResult(False, "无法确认可安全启动，未重启 UU 远程", "warning")
    if restarter is None:
        result = restart_uu_remote(
            progress, sleeper, before_stop=before_stop,
            service_guard=lambda service: (not cancelled() and guard.after_frontend(service, cancelled)),
            frontend_absent=guard.frontend_absent if guard else None,
        )
    else:
        result = restarter(progress, sleeper)
    if not result.success:
        return RestartResult(False, "UU 远程重启未完成，已停止自动操作", "warning")
    if waiter(sleeper):
        return RestartResult(True, "UU 远程已重启并确认上线")
    return RestartResult(False, "未确认 UU 远程上线，本轮不重复重启", "warning")


def wait_until_online(
    sleeper: Callable[[float], None] = time.sleep,
    timeout: float = ONLINE_TIMEOUT_SECONDS,
    probe: Callable[[], int | None] = online_connections,
) -> int | None:
    """Wait for UU to reach its servers; return the connection count (0 = not
    online in time, None = cannot tell because the process never appeared)."""
    deadline = time.monotonic() + timeout
    seen_process = False
    while True:
        count = probe()
        if count:
            return count
        seen_process = seen_process or count is not None
        if time.monotonic() >= deadline:
            return 0 if seen_process else None
        sleeper(ONLINE_POLL_SECONDS)


def restart_and_verify(
    progress_callback: ProgressCallback | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    restarter: Callable[..., RestartResult] | None = None,
    waiter: Callable[..., int | None] | None = None,
) -> RestartResult:
    """Restart UU Remote, confirm it is online, and retry once if it is not."""
    require_fresh_guard = restarter is None
    restarter = restarter or restart_uu_remote
    waiter = waiter or wait_until_online
    result = restarter(progress_callback, sleeper)
    for attempt in (1, 2):
        if not result.success:
            return result
        if progress_callback:
            progress_callback("正在确认 UU 远程是否已上线…")
        connections = waiter(sleeper)
        if connections:
            suffix = "，已确认上线" if attempt == 1 else "，第二次重启后已确认上线"
            return RestartResult(True, f"{result.message}{suffix}（{connections} 条服务器连接）")
        if connections is None:
            return RestartResult(True, f"{result.message}（未找到 {ONLINE_IMAGE}，无法确认是否上线）", "warning")
        if attempt == 1:
            if require_fresh_guard:
                # One manual confirmation applies only to the first stop.
                # Retrying after a minute requires all automatic idle checks.
                report = progress_callback or (lambda _: None)
                report("UU 远程尚未上线，重新核实是否空闲，未确认时不再重启")
                return recover_if_offline(report, sleeper=sleeper, waiter=waiter)
            if progress_callback:
                progress_callback(f"UU 远程 {ONLINE_TIMEOUT_SECONDS:g} 秒内没有连上服务器，再重启一次…")
            result = restarter(progress_callback, sleeper)
    return RestartResult(
        False,
        f"UU 远程重启两次后仍未连上服务器，请手动检查（{result.message}）",
        "warning",
    )
