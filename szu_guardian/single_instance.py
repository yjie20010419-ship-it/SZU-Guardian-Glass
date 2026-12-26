"""Keep one guardian per user: a second launch wakes the first one instead."""

from __future__ import annotations

import getpass
import os
import re
from typing import Callable

from PySide6.QtNetwork import QLocalServer, QLocalSocket

MESSAGE_SHOW = b"show"
MESSAGE_AUTOSTART = b"autostart"


def default_key() -> str:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - any lookup failure falls back to a fixed key
        user = "user"
    return "SZUNetworkGuardian-" + re.sub(r"[^A-Za-z0-9_.-]", "_", user)


class SingleInstance:
    def __init__(self, key: str | None = None):
        self.key = key or default_key()
        self.server: QLocalServer | None = None
        self._startup_handle = None

    def claim_startup(self) -> bool:
        """Serialize simultaneous launches before cache cleanup and Qt listen."""
        if os.name != "nt":
            return True
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        ctypes.set_last_error(0)
        handle = kernel.CreateMutexW(None, False, "Local\\" + self.key + "-startup")
        if not handle:
            return False
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel.CloseHandle(handle)
            return False
        # A process-lifetime kernel handle: Windows also releases it on a crash.
        self._startup_handle = handle
        return True

    def notify_existing(self, message: bytes = MESSAGE_SHOW, timeout_ms: int = 600) -> bool:
        """Tell an already-running guardian about this launch.

        Returns True when one answered, meaning this process should exit.
        """
        socket = QLocalSocket()
        socket.connectToServer(self.key)
        if not socket.waitForConnected(timeout_ms):
            return False
        socket.write(message)
        socket.flush()
        socket.waitForBytesWritten(timeout_ms)
        socket.disconnectFromServer()
        return True

    def listen(self, on_message: Callable[[bytes], None]) -> bool:
        server = QLocalServer()
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self.key):
            # A crashed instance can leave a stale endpoint behind.
            QLocalServer.removeServer(self.key)
            if not server.listen(self.key):
                return False

        def accept() -> None:
            while server.hasPendingConnections():
                connection = server.nextPendingConnection()
                buffer = bytearray()
                state = {"done": False}

                def collect(connection=connection, buffer=buffer) -> None:
                    buffer.extend(bytes(connection.readAll().data()))

                def finish(connection=connection, buffer=buffer, state=state) -> None:
                    if state["done"]:
                        return
                    state["done"] = True
                    collect()
                    connection.deleteLater()
                    message = bytes(buffer).strip()
                    if message:
                        on_message(message)

                connection.readyRead.connect(collect)
                connection.disconnected.connect(finish)
                # The sender may already have written and hung up.
                collect()
                if connection.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                    finish()

        server.newConnection.connect(accept)
        self.server = server
        return True
