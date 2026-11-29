"""8 通道实时滚动波形界面（PyQt6/PySide6 + pyqtgraph）。

通道：EEG ch1、EEG ch2、ACC x/y/z、GYRO x/y/z。
横轴为设备时钟展开后的秒数（相对首包），纵轴保持 SDK 原生单位：
EEG = µV，ACC = mg，GYRO = mdps。
"""

from __future__ import annotations

import math
from collections import deque

try:
    from PyQt6.QtCore import Qt, QTimer, pyqtSignal
    from PyQt6.QtWidgets import (
        QApplication, QComboBox, QHBoxLayout, QLabel, QMainWindow,
        QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
    )
except ImportError:
    from PySide6.QtCore import Qt, QTimer, pyqtSignal
    from PySide6.QtWidgets import (
        QApplication, QComboBox, QHBoxLayout, QLabel, QMainWindow,
        QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
    )

import pyqtgraph as pg

try:
    from .ble_worker import is_supported_name
except ImportError:
    try:
        from ble_worker import is_supported_name
    except ImportError:
        # bleak 未安装时 UI 仍要能启动，这里给出等价的本地实现
        def is_supported_name(name: str) -> bool:
            lower = (name or "").strip().lower()
            return lower.startswith(("nuromova", "bj_"))

CHANNELS = [
    # (kind, index, 标题, 单位, 颜色, 默认纵轴范围)
    ("eeg", 0, "EEG 通道 1", "µV", "#57c7ff", (-100.0, 100.0)),
    ("eeg", 1, "EEG 通道 2", "µV", "#7ee0a1", (-100.0, 100.0)),
    ("imu", 0, "加速度 X", "mg", "#ff6b6b", (-1500.0, 1500.0)),
    ("imu", 1, "加速度 Y", "mg", "#ffc371", (-1500.0, 1500.0)),
    ("imu", 2, "加速度 Z", "mg", "#c792ea", (-1500.0, 1500.0)),
    ("imu", 3, "角速度 X", "mdps", "#4dd0e1", (-800.0, 800.0)),
    ("imu", 4, "角速度 Y", "mdps", "#f06292", (-800.0, 800.0)),
    ("imu", 5, "角速度 Z", "mdps", "#b0be80", (-800.0, 800.0)),
]
MIN_SPAN = {"eeg": 20.0, "imu": 200.0}


class TimeSeriesBuffer:
    """按设备时间排序的单通道环形缓冲。"""

    def __init__(self, maxlen: int = 300_000) -> None:
        self.xs: deque[float] = deque(maxlen=maxlen)
        self.ys: deque[float] = deque(maxlen=maxlen)
        self.last_t = -math.inf

    def append(self, t: float, value: float) -> None:
        if t <= self.last_t:  # 丢掉跨模态交织导致的轻微倒序点
            return
        self.xs.append(t)
        self.ys.append(value)
        self.last_t = t

    def prune(self, t_min: float) -> None:
        while self.xs and self.xs[0] < t_min:
            self.xs.popleft()
            self.ys.popleft()

    def clear(self) -> None:
        self.xs.clear()
        self.ys.clear()
        self.last_t = -math.inf


class WaveformWindow(QMainWindow):
    device_selected = pyqtSignal(str)

    def __init__(self, window_seconds: float = 10.0,
                 target_serial: str | None = None) -> None:
        super().__init__()
        self.window_seconds = float(window_seconds)
        self.target_serial = (target_serial or "").strip().upper() or None
        self.origin_us: int | None = None
        self.latest_t = 0.0
        self.paused = False
        self.buffers = {(kind, index): TimeSeriesBuffer()
                        for kind, index, *_ in CHANNELS}

        self.setWindowTitle("Nuromova N1 · 实时信号监测（8 通道）")
        self.resize(1280, 900)

        pg.setConfigOptions(antialias=True, background="#111722",
                            foreground="#cdd6e4")
        self._build_ui()
        self._build_plots()

        self.timer = QTimer(self)
        self.timer.setInterval(40)  # 25 fps 刷新
        self.timer.timeout.connect(self._refresh_plots)
        self.timer.start()

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        toolbar = QHBoxLayout()
        self.battery_label = QLabel("电量 --%")
        self.battery_label.setStyleSheet("color:#8b97a8;font-weight:bold;")
        self.battery_label.setToolTip("设备电池电量（主机）")
        toolbar.addWidget(self.battery_label)
        toolbar.addWidget(QLabel("设备："))
        self.device_combo = QComboBox()
        self.device_combo.setMinimumWidth(320)
        self.device_combo.setEditable(False)
        toolbar.addWidget(self.device_combo, stretch=1)

        self.connect_button = QPushButton("连接所选设备")
        self.connect_button.clicked.connect(self._emit_selected_device)
        toolbar.addWidget(self.connect_button)
        self.pause_button = QPushButton("暂停显示")
        self.pause_button.setCheckable(True)
        self.pause_button.toggled.connect(self._on_pause)
        toolbar.addWidget(self.pause_button)
        self.reset_button = QPushButton("清空波形")
        self.reset_button.clicked.connect(self.reset_buffers)
        toolbar.addWidget(self.reset_button)

        toolbar.addWidget(QLabel("时间窗："))
        self.window_combo = QComboBox()
        self.window_combo.addItems(["5 秒", "10 秒", "20 秒", "30 秒"])
        self.window_combo.setCurrentText(f"{int(self.window_seconds)} 秒")
        self.window_combo.currentTextChanged.connect(self._on_window_changed)
        toolbar.addWidget(self.window_combo)
        root.addLayout(toolbar)

        self.plot_widget = pg.GraphicsLayoutWidget()
        root.addWidget(self.plot_widget, stretch=1)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(96)
        self.log.setPlaceholderText("连接状态与事件日志")
        root.addWidget(self.log)

        self.statusBar().showMessage("正在初始化…")

    def _build_plots(self) -> None:
        self.plots: list = []
        self.curves: dict[tuple[str, int], object] = {}
        for i, (kind, index, title, unit, color, default_range) in enumerate(CHANNELS):
            row, col = divmod(i, 2)
            plot = self.plot_widget.addPlot(row=row, col=col)
            plot.setTitle(f"<span style='color:{color}'>{title}</span> "
                          f"<span style='color:#8b97a8;font-size:10px'>({unit})</span>")
            plot.setLabel("left", unit)
            plot.showGrid(x=True, y=True, alpha=0.22)
            plot.setMouseEnabled(x=True, y=True)
            plot.enableAutoRange(axis=pg.ViewBox.YAxis, enable=False)
            plot.setYRange(*default_range, padding=0)
            plot.showAxis("bottom", show=(row >= 2))
            if i > 0:
                plot.setXLink(self.plots[0][0])
            curve = plot.plot([], [], pen=pg.mkPen(color=color, width=1))
            self.plots.append((plot, default_range))
            self.curves[(kind, index)] = curve
        # 不同 pyqtgraph 版本内部容器属性可能不同，缺失时不影响绘图
        try:
            self.plot_widget.ci.setSpacing(8)
        except AttributeError:
            pass

    def _emit_selected_device(self) -> None:
        address = self.device_combo.currentData()
        if address:
            self.device_selected.emit(str(address))

    def _on_pause(self, checked: bool) -> None:
        self.paused = checked
        self.pause_button.setText("继续显示" if checked else "暂停显示")
        self.statusBar().showMessage("显示已暂停（数据仍在接收）" if checked
                                     else "实时显示中")

    def _on_window_changed(self, text: str) -> None:
        self.window_seconds = float(text.split()[0])
        self.statusBar().showMessage(f"时间窗设为 {text}")

    # ---- 数据来源回调（由 BleWorker / DemoWorker 信号触发） ----
    def on_samples(self, samples) -> None:
        if self.paused:
            return
        for sample in samples:
            if self.origin_us is None:
                self.origin_us = sample.t_us
            t = (sample.t_us - self.origin_us) / 1_000_000.0
            self.latest_t = max(self.latest_t, t)
            for index, value in enumerate(sample.values):
                buffer = self.buffers.get((sample.kind, index))
                if buffer is not None:
                    buffer.append(t, value)

    def on_status(self, level: str, text: str) -> None:
        colors = {"ok": "#7ee0a1", "warn": "#ffc371", "error": "#ff6b6b",
                  "info": "#9fb3c8"}
        color = colors.get(level, "#9fb3c8")
        self.log.appendHtml(f"<span style='color:{color}'>{text}</span>")
        self.statusBar().showMessage(text)

    def on_devices(self, devices) -> None:
        current = self.device_combo.currentData()
        self.device_combo.clear()
        best_index = 0
        for i, device in enumerate(devices):
            address, name, rssi = device[0], device[1], device[2]
            serial = device[3] if len(device) > 3 else ""
            label = f"{name or '(未命名)'}  [{address}]  {rssi} dBm"
            if serial:
                label = f"SN {serial} · " + label
            if self.target_serial and serial.upper() == self.target_serial:
                label = "● 目标 " + label
                best_index = i
            elif is_supported_name(name):
                label = "★ " + label
            self.device_combo.addItem(label, address)
        if current is not None:
            index = self.device_combo.findData(current)
            if index >= 0:
                self.device_combo.setCurrentIndex(index)
        elif devices:
            self.device_combo.setCurrentIndex(best_index)

    def on_battery(self, info: dict) -> None:
        """电量帧回调：顶栏只显示主机百分比，详情放悬浮提示。"""
        device_pct = int(info.get("device_pct", 0))
        dock_pct = int(info.get("dock_pct", 0))
        color = ("#2e7d32" if device_pct >= 50 else
                 "#b26a00" if device_pct >= 20 else "#c62828")
        self.battery_label.setText(f"电量 {device_pct}%")
        self.battery_label.setStyleSheet(f"color:{color};font-weight:bold;")
        self.battery_label.setToolTip(
            f"主机 {int(info.get('device_mv', 0))} mV ({device_pct}%)；"
            f"底座 {int(info.get('dock_mv', 0))} mV ({dock_pct}%)"
        )

    def on_connected(self, name: str) -> None:
        self.setWindowTitle(f"Nuromova N1 · 实时信号监测 · {name}")
        self.on_status("ok", f"已连接：{name}")

    def on_stats(self, stats: dict) -> None:
        self.setWindowTitle(
            "Nuromova N1 · 实时信号监测 "
            f"· EEG {stats.get('eeg_hz', 0):.0f} Hz "
            f"· IMU {stats.get('imu_hz', 0):.0f} Hz"
        )
        self.statusBar().showMessage(
            f"EEG {stats.get('eeg_hz', 0):.0f} Hz / IMU {stats.get('imu_hz', 0):.0f} Hz "
            f"| 帧 {stats.get('frames', 0)} | 校验错 {stats.get('errors', 0)} "
            f"| 丢帧估计 {stats.get('dropped', 0)}"
        )

    def reset_buffers(self) -> None:
        for buffer in self.buffers.values():
            buffer.clear()
        self.origin_us = None
        self.latest_t = 0.0
        self.on_status("info", "波形缓冲已清空")

    def _refresh_plots(self) -> None:
        t_min = self.latest_t - self.window_seconds
        for kind, index, *_ in CHANNELS:
            buffer = self.buffers[(kind, index)]
            buffer.prune(t_min)
            self.curves[(kind, index)].setData(list(buffer.xs), list(buffer.ys))
        if self.origin_us is not None:
            plot, _ = self.plots[0]
            plot.setXRange(self.latest_t - self.window_seconds,
                           max(self.latest_t, self.window_seconds * 0.05),
                           padding=0)
        for (kind, index), (plot, _default_range) in zip(self.curves.keys(), self.plots):
            buffer = self.buffers[(kind, index)]
            if not buffer.ys:
                continue
            low, high = min(buffer.ys), max(buffer.ys)
            min_span = MIN_SPAN[kind]
            if high - low < min_span:
                center = (low + high) / 2
                low, high = center - min_span / 2, center + min_span / 2
            pad = max((high - low) * 0.12, min_span * 0.05)
            plot.setYRange(low - pad, high + pad, padding=0)

    def closeEvent(self, event) -> None:
        self.timer.stop()
        super().closeEvent(event)
