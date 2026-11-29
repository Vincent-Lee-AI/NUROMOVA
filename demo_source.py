"""离线演示数据源：按真实协议生成合成 EEG/IMU 帧，再走同一套解析链路。

用于没有硬件时验证 UI 与解析器：python main.py --demo
"""

from __future__ import annotations

import math
import struct
import threading
import time

try:
    from PyQt6.QtCore import QObject, pyqtSignal
except ImportError:
    from PySide6.QtCore import QObject, pyqtSignal

try:
    from .protocol import (
        CMD_EEG, CMD_IMU, EEG_INTERVAL_US, IMU_INTERVAL_US,
        DeviceTimeUnwrapper, build_frame, parse_frame,
    )
except ImportError:
    from protocol import (
        CMD_EEG, CMD_IMU, EEG_INTERVAL_US, IMU_INTERVAL_US,
        DeviceTimeUnwrapper, build_frame, parse_frame,
    )

TWO_PI = 2 * math.pi


def _eeg_pair(t: float) -> tuple[float, float]:
    ch1 = 24.0 * math.sin(TWO_PI * 10.0 * t) + 6.0 * math.sin(TWO_PI * 41.0 * t)
    ch2 = 18.0 * math.sin(TWO_PI * 8.0 * t + 0.6) + 5.0 * math.sin(TWO_PI * 33.0 * t)
    return ch1, ch2


def _imu_values(t: float) -> tuple[float, ...]:
    return (
        1000.0 * math.sin(TWO_PI * 0.6 * t),
        800.0 * math.sin(TWO_PI * 0.8 * t + 1.0),
        1000.0 * math.cos(TWO_PI * 0.5 * t),
        1200.0 * math.sin(TWO_PI * 1.2 * t),
        900.0 * math.sin(TWO_PI * 0.9 * t + 0.4),
        700.0 * math.cos(TWO_PI * 1.5 * t),
    )


class DemoWorker(QObject):
    """信号接口与 BleWorker 完全一致，UI 无需区分。"""

    status = pyqtSignal(str, str)
    devices = pyqtSignal(object)
    samples = pyqtSignal(object)
    connected = pyqtSignal(str)
    stats = pyqtSignal(object)
    battery = pyqtSignal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.stop_flag = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.stop_flag.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="nuromova-demo")
        self._thread.start()

    def connect_to(self, _address: str) -> None:
        self.status.emit("info", "演示模式下无需连接真实设备")

    def stop(self, wait: bool = False) -> None:
        self.stop_flag.set()
        if wait and self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        self.status.emit("warn", "演示模式：使用合成信号，未连接真实硬件")
        self.devices.emit([("DEMO", "nuromova-DEMO (合成信号)", -40, "N1R26420015")])
        self.connected.emit("nuromova-DEMO (离线演示)")
        self.status.emit("ok", "合成数据流已启动：EEG 500 Hz / IMU 52 Hz")
        self.battery.emit({"device_mv": 4032, "dock_mv": 3732,
                           "device_pct": 83, "dock_pct": 45})

        clock = DeviceTimeUnwrapper()
        sequence = 0
        eeg_t = 0          # 下一个 EEG 采样的设备时间（uS）
        imu_t = 0          # 下一个 IMU 采样的设备时间（uS）
        wall_start = time.perf_counter()
        next_wall = wall_start
        stat_start = wall_start
        window = {"eeg": 0, "imu": 0}
        total = {"eeg": 0, "imu": 0}
        frames = 0

        while not self.stop_flag.is_set():
            # 按 20 ms 节拍推进；设备时间与墙钟解耦，只用于波形呈现
            next_wall += 0.02
            delay = next_wall - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.2:
                next_wall = time.perf_counter() + 0.02

            # EEG：每帧 10 点 @ 500 Hz
            payload = bytearray()
            for _ in range(10):
                t_sec = eeg_t / 1_000_000.0
                payload.extend(struct.pack("<2f", *_eeg_pair(t_sec)))
                eeg_t += EEG_INTERVAL_US
            sequence += 1
            wire = build_frame(CMD_EEG, bytes(payload), time_us=eeg_t - EEG_INTERVAL_US,
                               sequence=sequence)
            result = parse_frame(wire, clock)
            if result.ok and result.samples:
                self.samples.emit(result.samples)
                window["eeg"] += len(result.samples)
                total["eeg"] += len(result.samples)
                frames += 1

            # IMU：按 19230 uS 步长补齐到当前 EEG 时间
            imu_payload = bytearray()
            last_imu_t = imu_t
            while imu_t < eeg_t:
                imu_payload.extend(struct.pack("<6f", *_imu_values(imu_t / 1_000_000.0)))
                last_imu_t = imu_t
                imu_t += IMU_INTERVAL_US
            if imu_payload:
                sequence += 1
                wire = build_frame(CMD_IMU, bytes(imu_payload), time_us=last_imu_t,
                                   sequence=sequence)
                result = parse_frame(wire, clock)
                if result.ok and result.samples:
                    self.samples.emit(result.samples)
                    window["imu"] += len(result.samples)
                    total["imu"] += len(result.samples)
                    frames += 1

            now = time.perf_counter()
            if now - stat_start >= 1.0:
                elapsed = now - stat_start
                self.stats.emit({
                    "eeg_hz": window["eeg"] / elapsed,
                    "imu_hz": window["imu"] / elapsed,
                    "eeg_total": total["eeg"],
                    "imu_total": total["imu"],
                    "frames": frames,
                    "errors": 0,
                    "dropped": 0,
                })
                window = {"eeg": 0, "imu": 0}
                stat_start = now
