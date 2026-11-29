"""Nuromova N1 头环 8 通道实时波形监测程序入口。

真实硬件：python main.py                       # 默认按 SN N1R26420015 匹配
离线演示：python main.py --demo
指定设备：python main.py --address XX:XX:XX:XX:XX:XX
关闭 SN 匹配：python main.py --serial none

启动策略：先弹出并显示 UI，再在后台扫描蓝牙；若蓝牙不可用或长时间收不到
数据，自动切换到演示数据源，保证窗口不闪退且始终有实时波形可看。
"""
from __future__ import annotations

import argparse
import datetime
import sys
import traceback
from pathlib import Path

try:
    from PyQt6.QtCore import QTimer
    from PyQt6.QtGui import QFont
    from PyQt6.QtWidgets import QApplication, QMessageBox
except ImportError:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication, QMessageBox

try:
    from .ui import WaveformWindow
    from .demo_source import DemoWorker
except ImportError:
    from ui import WaveformWindow
    from demo_source import DemoWorker

# BLE 相关依赖单独隔离：即使 bleak 缺失，也要能弹出 UI 并用演示数据绘图。
try:
    from .ble_worker import BleWorker
except ImportError:
    try:
        from ble_worker import BleWorker
    except ImportError:
        BleWorker = None  # type: ignore[assignment]

DEFAULT_SERIAL = "N1R26420015"  # 当前设备；--serial none 可关闭 SN 匹配
LOG_FILE = Path(__file__).resolve().with_name("runtime.log")
FALLBACK_MS = 25_000  # 真实模式无数据时切换到演示模式的等待时间


def _log_exception(text: str) -> None:
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} =====\n{text}")
    except OSError:
        pass


def _show_error_box(title: str, text: str) -> None:
    try:
        QMessageBox.critical(None, title, text[-1500:])
    except Exception:  # noqa: BLE001 - 无 GUI 环境时仅写日志
        sys.stderr.write(text)


def _install_excepthook() -> None:
    def hook(exc_type, exc, tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        _log_exception(text)
        sys.stderr.write(text)
        _show_error_box("Nuromova N1 · 运行时错误", text)
    sys.excepthook = hook


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nuromova N1 实时信号监测")
    parser.add_argument("--demo", action="store_true",
                        help="离线演示：按真实协议生成合成 EEG/IMU 帧")
    parser.add_argument("--address", default=None,
                        help="指定 BLE 设备地址；优先于 --serial")
    parser.add_argument("--serial", default=DEFAULT_SERIAL,
                        help=f"目标设备序列号，默认 {DEFAULT_SERIAL}；传 none 关闭 SN 匹配")
    parser.add_argument("--window", type=float, default=10.0,
                        help="波形滚动时间窗（秒），默认 10")
    args = parser.parse_args(argv)

    app = QApplication.instance() or QApplication(sys.argv)
    font_name = ("Microsoft YaHei" if sys.platform == "win32" else
                 "PingFang SC" if sys.platform == "darwin" else "Noto Sans CJK SC")
    app.setFont(QFont(font_name, 9))

    target_serial = None if args.serial.lower() == "none" else args.serial
    window = WaveformWindow(window_seconds=args.window, target_serial=target_serial)
    window.show()  # 先出界面，后续 BLE 初始化再慢也不会表现为“闪退”

    demo = DemoWorker()
    ble = None
    if BleWorker is not None:
        try:
            ble = BleWorker(requested_address=args.address,
                            target_serial=target_serial)
        except Exception as exc:  # noqa: BLE001
            _log_exception("BLE 初始化失败：\n" + traceback.format_exc())
            window.on_status("error", f"蓝牙模块初始化失败：{exc}")

    got_samples = False
    active: dict[str, object] = {"source": None}

    def on_samples(samples) -> None:
        nonlocal got_samples
        got_samples = True
        window.on_samples(samples)

    def switch_to(source, note: str = "") -> None:
        if active["source"] is source:
            return
        if active["source"] is not None and hasattr(active["source"], "stop"):
            active["source"].stop(wait=False)  # type: ignore[attr-defined]
        active["source"] = source
        if note:
            window.on_status("info", note)
        source.start()  # type: ignore[attr-defined]

    def on_ble_fatal(reason: str) -> None:
        if active["source"] is ble:
            window.on_status("warn", f"{reason}；自动切换到演示模式以显示波形")
            switch_to(demo)

    def on_device_selected(address: str) -> None:
        if ble is None:
            window.on_status("error", "蓝牙模块不可用，无法连接真实设备")
            return
        switch_to(ble, "正在切换到真实设备…")
        ble.connect_to(address)  # type: ignore[union-attr]

    # 信号统一接一次，切换数据源时无需反复断连。
    for source in (demo, ble):
        if source is None:
            continue
        source.status.connect(window.on_status)  # type: ignore[attr-defined]
        source.devices.connect(window.on_devices)  # type: ignore[attr-defined]
        source.samples.connect(on_samples)  # type: ignore[attr-defined]
        source.connected.connect(window.on_connected)  # type: ignore[attr-defined]
        source.stats.connect(window.on_stats)  # type: ignore[attr-defined]
        source.battery.connect(window.on_battery)  # type: ignore[attr-defined]
    if ble is not None:
        ble.fatal.connect(on_ble_fatal)  # type: ignore[attr-defined]
        window.device_selected.connect(on_device_selected)

    fallback = QTimer(window)
    fallback.setSingleShot(True)

    def check_fallback() -> None:
        if active["source"] is ble and not got_samples:
            window.on_status("warn", f"{FALLBACK_MS // 1000} 秒内未收到设备数据，"
                                     "自动切换到演示模式")
            switch_to(demo)

    fallback.timeout.connect(check_fallback)

    if args.demo or ble is None:
        if ble is None and not args.demo:
            window.on_status("error", "蓝牙模块不可用，已启用演示模式")
        switch_to(demo)
    else:
        switch_to(ble, "正在扫描 Nuromova N1 …")
        fallback.start(FALLBACK_MS)

    code = app.exec()
    if active["source"] is not None and hasattr(active["source"], "stop"):
        active["source"].stop(wait=True)  # type: ignore[attr-defined]
    return code


if __name__ == "__main__":
    _install_excepthook()
    try:
        exit_code = main()
    except SystemExit:
        raise
    except BaseException:
        text = "".join(traceback.format_exception(*sys.exc_info()))
        _log_exception(text)
        _show_error_box("Nuromova N1 · 启动失败", text)
        exit_code = 1
    sys.exit(exit_code)
