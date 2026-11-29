"""Qt adapter for the shared, UI-independent BLE client."""
from __future__ import annotations
import asyncio
import threading
try:
    from PyQt6.QtCore import QObject, pyqtSignal
except ImportError:
    from PySide6.QtCore import QObject, pyqtSignal
try:
    from .ble_core import NuromovaBleClient, is_supported_name
except ImportError:
    from ble_core import NuromovaBleClient, is_supported_name

class BleWorker(QObject):
    """在独立线程里跑 asyncio 的 Qt 封装。"""

    status = pyqtSignal(str, str)
    devices = pyqtSignal(object)
    samples = pyqtSignal(object)
    connected = pyqtSignal(str)
    stats = pyqtSignal(object)
    fatal = pyqtSignal(str)
    battery = pyqtSignal(object)

    def __init__(self, requested_address: str | None = None,
                 target_serial: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.client = NuromovaBleClient(
            on_status=lambda level, text: self.status.emit(level, text),
            on_devices=lambda devices: self.devices.emit(devices),
            on_samples=lambda samples: self.samples.emit(samples),
            on_connected=lambda name: self.connected.emit(name),
            on_stats=lambda stats: self.stats.emit(stats),
            on_fatal=lambda reason: self.fatal.emit(reason),
            on_battery=lambda info: self.battery.emit(info),
            requested_address=requested_address,
            target_serial=target_serial,
        )
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.client.stop_flag.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="nuromova-ble")
        self._thread.start()

    def _run(self) -> None:
        asyncio.run(self.client.run())

    def connect_to(self, address: str) -> None:
        self.client.requested_address = address or None
        self.client.disconnect_now()

    def stop(self, wait: bool = False) -> None:
        self.client.stop_flag.set()
        self.client.disconnect_now()
        if wait and self._thread is not None:
            self._thread.join(timeout=3.0)
