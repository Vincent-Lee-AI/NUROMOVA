"""主动扫描 / 连接 Nuromova N1、订阅 FF01 通知并实时解析的后台线程。

Qt 信号把状态、设备列表、采样点和统计送回 GUI 线程。
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time

try:
    from PyQt6.QtCore import QObject, pyqtSignal
except ImportError:  # PySide6 同样可用
    from PySide6.QtCore import QObject, pyqtSignal

from bleak import BleakClient, BleakScanner

try:
    from .device_identity import parse_broadcast_sn
    from .protocol import (
        DeviceTimeUnwrapper, FrameAssembler, parse_frame,
    )
except ImportError:
    from device_identity import parse_broadcast_sn
    from protocol import DeviceTimeUnwrapper, FrameAssembler, parse_frame

SUPPORTED_PREFIXES = ("nuromova", "bj_")
START_COMMAND = b"start_send"
STOP_COMMAND = b"stop_send"


def is_supported_name(name: str) -> bool:
    lower = (name or "").strip().lower()
    return lower.startswith(SUPPORTED_PREFIXES)


def ensure_bluetooth_powered() -> list[str]:
    """尽力主动开启蓝牙适配器，返回给用户看的状态说明。

    Windows 需要管理员权限才能启用被禁用的适配器；macOS 不允许程序改开关，
    只能提示用户手动开启。Linux 尝试 bluetoothctl power on。
    """
    notes: list[str] = []
    if sys.platform.startswith("linux"):
        try:
            proc = subprocess.run(
                ["bluetoothctl", "power", "on"],
                capture_output=True, text=True, timeout=8,
            )
            notes.append("info|已尝试通过 bluetoothctl 开启蓝牙"
                         if proc.returncode == 0 else
                         "warn|bluetoothctl 开启失败，请检查蓝牙服务与权限")
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"warn|无法调用 bluetoothctl：{exc}")
    elif sys.platform == "win32":
        try:
            ps = (
                "$d = Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue "
                "| Where-Object { $_.Status -ne 'OK' }; "
                "if ($d) { $d | Enable-PnpDevice -Confirm:$false -ErrorAction Stop; "
                "'enabled' } else { 'ready' }"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=15,
            )
            if proc.returncode == 0 and "enabled" in proc.stdout:
                notes.append("info|已尝试启用 Windows 蓝牙适配器（可能需要管理员权限）")
            elif proc.returncode != 0:
                notes.append("warn|蓝牙适配器可能处于禁用状态，请在系统设置中开启")
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"warn|无法检查 Windows 蓝牙适配器：{exc}")
    else:
        notes.append("info|请在系统设置中确认蓝牙已开启（系统不允许程序自动开启）")
    return notes


class NuromovaBleClient:
    """纯 asyncio 实现，可通过回调接入任意 UI。"""

    def __init__(self, on_status, on_devices, on_samples, on_connected,
                 on_stats, on_fatal=None, on_battery=None,
                 requested_address: str | None = None,
                 target_serial: str | None = None) -> None:
        self.on_fatal = on_fatal or (lambda reason: None)
        self.on_battery = on_battery or (lambda info: None)
        self.on_status = on_status
        self.on_devices = on_devices
        self.on_samples = on_samples
        self.on_connected = on_connected
        self.on_stats = on_stats
        self.requested_address = requested_address
        self.target_serial = (target_serial or "").strip().upper() or None
        self.stop_flag = threading.Event()
        self._serial_warned = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: BleakClient | None = None
        self._char = None
        self._assembler = FrameAssembler()
        self._clock = DeviceTimeUnwrapper()

        self.frames = 0
        self.frame_errors = 0
        self.sample_count = {"eeg": 0, "imu": 0}
        self.dropped = 0
        self._last_seq: int | None = None
        self._window = {"eeg": 0, "imu": 0}
        self._last_stat_time = 0.0

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        for note in ensure_bluetooth_powered():
            level, _, text = note.partition("|")
            self.on_status(level, text)

        scan_round = 0
        scan_failures = 0
        connect_failures = 0
        empty_rounds = 0
        while not self.stop_flag.is_set():
            scan_round += 1
            try:
                devices = await self._discover()
            except Exception as exc:  # noqa: BLE001 - 扫描失败需要继续重试
                scan_failures += 1
                self.on_status("error", f"蓝牙扫描失败：{exc}；请检查开关与权限")
                if scan_failures >= 2:
                    self.on_fatal(f"蓝牙扫描连续失败：{exc}")
                    return
                await asyncio.sleep(2.5)
                continue
            scan_failures = 0

            self.on_devices(devices)
            if self.requested_address:
                key = self.requested_address.lower()
                target = next((d for d in devices if d[0].lower() == key), None)
                if target is None:
                    # 广播名可能为空，仍按地址直连
                    target = (self.requested_address, "", -999, "")
            elif self.target_serial:
                exact = next((d for d in devices
                              if d[3] and d[3].upper() == self.target_serial), None)
                fallback = next((d for d in devices
                                 if is_supported_name(d[1])), None)
                target = exact or fallback
                if target is not None and exact is None and not self._serial_warned:
                    self.on_status(
                        "warn",
                        f"广播中未发现序列号 {self.target_serial}；"
                        "旧固件可能不广播 SN，暂连接兼容设备继续采集",
                    )
                    self._serial_warned = True
            else:
                target = next((d for d in devices if is_supported_name(d[1])), None)

            if target is not None and len(target) > 3 and target[3] \
                    and self.target_serial and target[3].upper() != self.target_serial:
                self.on_status("warn",
                               f"注意：所选设备 SN={target[3]}，与期望 {self.target_serial} 不一致")
            if target is None:
                empty_rounds += 1
                if scan_round == 1:
                    self.on_status("info", "未发现设备，持续扫描中（名称前缀 nuromova / bj_）")
                if empty_rounds >= 3:
                    self.on_fatal("连续 3 轮未发现 nuromova / bj_ 设备")
                    return
                await asyncio.sleep(1.5)
                continue
            empty_rounds = 0

            try:
                await self._stream(target)
                connect_failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 断链后自动重连
                connect_failures += 1
                self.on_status("error", f"连接/订阅失败：{exc}")
                if connect_failures >= 3:
                    self.on_fatal(f"连续 3 次连接设备失败：{exc}")
                    return
            finally:
                await self._disconnect_async()

            if not self.stop_flag.is_set():
                self.on_status("warn", "数据流中断，2 秒后重连…")
                await asyncio.sleep(2)

    async def _discover(self) -> list[tuple[str, str, int, str]]:
        raw = await BleakScanner.discover(timeout=4.0, return_adv=True)
        found: list[tuple[str, str, int, str]] = []
        for address, (device, adv) in raw.items():
            name = (adv.local_name or device.name or "").strip()
            serial = parse_broadcast_sn(adv.manufacturer_data) or ""
            found.append((address, name, int(adv.rssi), serial))
        found.sort(key=lambda item: (
            -int(bool(item[3]) and item[3].upper() == self.target_serial),
            -int(is_supported_name(item[1])),
            -item[2],
        ))
        return found

    async def _stream(self, target: tuple[str, str, int, str]) -> None:
        address, name, _, serial = target
        display = f"{serial} · {name or address}" if serial else (name or address)
        self.on_status("info", f"正在连接 {display} …")
        client = BleakClient(address, timeout=10.0)
        await client.connect()
        self._client = client
        self._assembler.reset()
        self._clock.reset()

        char = await self._find_data_characteristic(client)
        if char is None:
            raise RuntimeError("未找到 FF00 服务下的 FF01 通知特征")
        self._char = char
        await client.start_notify(char, self._on_notify)
        self.on_status("ok", f"已连接 {display}，订阅 FF01 成功")
        self.on_connected(f"{display} ({address})")

        await self._write_command(client, char, START_COMMAND)
        self.on_status("ok", "已发送 start_send，开始实时采集")

        self._last_stat_time = time.monotonic()
        while not self.stop_flag.is_set() and client.is_connected:
            await asyncio.sleep(0.5)

    @staticmethod
    async def _write_command(client: BleakClient, char, command: bytes) -> None:
        """兼容 bleak 0.x（client.write）与 bleak >=1（write_gatt_char）。"""
        writer = getattr(client, "write_gatt_char", None)
        if writer is None:
            writer = client.write
        try:
            await writer(char, command, response=True)
        except TypeError:
            await writer(char, command)
        except Exception:  # noqa: BLE001 - 某些固件/平台只支持 without response
            await writer(char, command, response=False)

    @staticmethod
    async def _find_data_characteristic(client: BleakClient):
        # bleak >=1 在 connect() 内已完成服务发现；旧版本需要显式调用。
        get_services = getattr(client, "get_services", None)
        services = await get_services() if get_services else client.services
        fallback = None
        for service in services:
            su = str(service.uuid).replace("-", "").lower()
            # 16-bit UUID 位于 128-bit 形式的第 5~8 位：
            #   000000ff-0000-1000-8000-00805f9b34fb -> "00ff"
            #   0000ff01-0000-1000-8000-00805f9b34fb -> "ff01"
            # 旧实现用 endswith("ff00") 会漏掉真实的 00FF 服务。
            service16 = su[4:8] if len(su) >= 8 else su
            for char in service.characteristics:
                cu = str(char.uuid).replace("-", "").lower()
                char16 = cu[4:8] if len(cu) >= 8 else cu
                props = {p.lower() for p in char.properties}
                if "notify" not in props:
                    continue
                if char16 == "ff01" and service16 in ("00ff", "ff00"):
                    return char
                if char16 == "ff01":
                    fallback = char
        return fallback

    def _on_notify(self, _sender, data: bytearray) -> None:
        raw = bytes(data)
        if not raw:
            return
        if raw[0] != 0xAB:
            text = raw.decode("utf-8", errors="ignore").strip()
            if text:
                self.on_status("info", f"设备消息：{text}")
            return

        for frame in self._assembler.feed(raw):
            self.frames += 1
            result = parse_frame(frame, self._clock)
            if not result.ok:
                self.frame_errors += 1
                continue
            if result.sequence and self._last_seq is not None:
                gap = ((result.sequence - self._last_seq - 1) & 0xFFFFFFFF)
                if gap < 1000:
                    self.dropped += gap
            if result.sequence:
                self._last_seq = result.sequence
            if result.battery_mv:
                pct = result.battery_pct or (0, 0)
                self.on_status(
                    "info",
                    f"电池：主机 {result.battery_mv[0]} mV ({pct[0]}%) "
                    f"/ 底座 {result.battery_mv[1]} mV ({pct[1]}%)",
                )
                self.on_battery({
                    "device_mv": result.battery_mv[0],
                    "dock_mv": result.battery_mv[1],
                    "device_pct": pct[0],
                    "dock_pct": pct[1],
                })
            if result.samples:
                self.sample_count[result.samples[0].kind] += len(result.samples)
                self._window[result.samples[0].kind] += len(result.samples)
                self.on_samples(result.samples)

        now = time.monotonic()
        if now - self._last_stat_time >= 1.0:
            elapsed = now - self._last_stat_time
            self.on_stats({
                "eeg_hz": self._window["eeg"] / elapsed,
                "imu_hz": self._window["imu"] / elapsed,
                "eeg_total": self.sample_count["eeg"],
                "imu_total": self.sample_count["imu"],
                "frames": self.frames,
                "errors": self.frame_errors,
                "dropped": self.dropped,
            })
            self._window = {"eeg": 0, "imu": 0}
            self._last_stat_time = now

    async def _disconnect_async(self) -> None:
        client = self._client
        char = self._char
        self._client = None
        self._char = None
        if client is None:
            return
        if client.is_connected and char is not None:
            try:
                await self._write_command(client, char, STOP_COMMAND)
            except Exception:  # noqa: BLE001
                pass
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    def disconnect_now(self) -> None:
        """从其它线程请求断开当前连接（不结束扫描循环）。"""
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._disconnect_async(), self._loop)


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
