"""协议自检：不需要蓝牙硬件，也不需要第三方依赖。

运行：python selftest.py   （或 python -m nuromova_monitor.selftest）
"""

from __future__ import annotations

import math
import struct
import unittest

try:
    from .device_identity import COMPANY_ID, parse_broadcast_sn
    from .protocol import (
        CMD_BATTERY, CMD_EEG, CMD_IMU, EEG_INTERVAL_US, IMU_INTERVAL_US,
        DeviceTimeUnwrapper, FrameAssembler, build_frame, crc8, escape,
        map_battery_level_from_curve, parse_frame, unescape,
    )
except ImportError:  # 直接运行脚本时
    from device_identity import COMPANY_ID, parse_broadcast_sn
    from protocol import (
        CMD_BATTERY, CMD_EEG, CMD_IMU, EEG_INTERVAL_US, IMU_INTERVAL_US,
        DeviceTimeUnwrapper, FrameAssembler, build_frame, crc8, escape,
        map_battery_level_from_curve, parse_frame, unescape,
    )


class ProtocolTests(unittest.TestCase):
    def test_crc8_known_vector(self) -> None:
        # CRC-8 (poly 0x07, init 0x00) 标准校验值
        self.assertEqual(crc8(b"123456789"), 0xF4)

    def test_escape_roundtrip(self) -> None:
        raw = bytes((0x00, 0xAB, 0xBA, 0x55, 0x01, 0xFF, 0xAB, 0x55))
        wire = escape(raw)
        self.assertEqual(unescape(wire), raw)
        self.assertNotIn(0xBA, wire[1:-1])  # 转义后帧内部不会出现裸帧尾
        self.assertNotIn(0xAB, wire[1:-1])

    def test_eeg_frame(self) -> None:
        payload = struct.pack("<4f", 12.5, -3.25, 8.0, 99.5)
        wire = build_frame(CMD_EEG, payload, time_us=1_000_000, sequence=42)
        result = parse_frame(wire, DeviceTimeUnwrapper())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(result.samples), 2)
        self.assertEqual(result.samples[0].kind, "eeg")
        self.assertEqual(result.samples[0].values, (12.5, -3.25))
        self.assertEqual(result.samples[1].values, (8.0, 99.5))
        self.assertEqual(result.samples[1].t_us - result.samples[0].t_us, EEG_INTERVAL_US)
        self.assertEqual(result.device_time_us, 1_000_000)
        self.assertEqual(result.sequence, 42)

    def test_imu_frame_byte_order_and_units(self) -> None:
        values = (1000.0, -1000.0, 50.0, 1234.0, -567.0, 89.0)
        values2 = (1010.0, -990.0, 60.0, 1240.0, -560.0, 90.0)
        payload = struct.pack("<12f", *(values + values2))
        wire = build_frame(CMD_IMU, payload, time_us=2_000_000, sequence=7)
        result = parse_frame(wire, DeviceTimeUnwrapper())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(result.samples), 2)
        sample = result.samples[0]
        self.assertEqual(sample.kind, "imu")
        for actual, expected in zip(sample.values, values):
            self.assertTrue(math.isclose(actual, expected, rel_tol=1e-6), (actual, expected))
        for actual, expected in zip(result.samples[1].values, values2):
            self.assertTrue(math.isclose(actual, expected, rel_tol=1e-6), (actual, expected))
        self.assertEqual(result.samples[1].t_us - sample.t_us, IMU_INTERVAL_US)

    def test_escape_stress_on_payload_time_and_sequence(self) -> None:
        # 强制 payload / 时间戳 / 序号里出现 AB、BA、55，验证不会切出错帧
        payload = struct.pack("<4f", 0xAB, 0xBA, 0x55, -1.0)
        wire = build_frame(CMD_EEG, payload, time_us=0xABBA0055, sequence=0x55ABBA55)
        frames = FrameAssembler().feed(wire)
        self.assertEqual(len(frames), 1, "转义字节导致误分帧")
        result = parse_frame(frames[0], DeviceTimeUnwrapper())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.sequence, 0x55ABBA55)
        self.assertEqual(result.device_time_us, 0xABBA0055)

    def test_split_and_concatenated_frames(self) -> None:
        eeg = build_frame(CMD_EEG, struct.pack("<2f", 1.0, 2.0), 1000, 1)
        imu = build_frame(CMD_IMU, struct.pack("<6f", *range(6)), 2000, 2)
        stream = eeg + imu
        assembler = FrameAssembler()
        frames: list[bytes] = []
        # 故意一个字节一个字节地喂，再粘连两帧
        for i in range(0, len(stream), 3):
            frames.extend(assembler.feed(stream[i:i + 3]))
        self.assertEqual(len(frames), 2)
        eeg_result = parse_frame(frames[0], DeviceTimeUnwrapper())
        imu_result = parse_frame(frames[1], DeviceTimeUnwrapper())
        self.assertTrue(eeg_result.ok and imu_result.ok)
        self.assertEqual(eeg_result.samples[0].values, (1.0, 2.0))
        self.assertEqual(len(imu_result.samples[0].values), 6)

    def test_timestamp_unwrap(self) -> None:
        clock = DeviceTimeUnwrapper()
        self.assertEqual(clock.unwrap(0xFFFFFFF0), 0xFFFFFFF0)
        self.assertEqual(clock.unwrap(0x00000010), 0x1_0000_0010)
        self.assertEqual(clock.unwrap(0x00000005), 0x1_0000_0005)  # 小幅倒退保留

    def test_bad_crc_rejected(self) -> None:
        wire = bytearray(build_frame(CMD_EEG, struct.pack("<2f", 1.0, 2.0), 1000, 1))
        # 找到反转义后的 CRC 位置：L=8 -> index 12；线路帧第 12 字节不是转义引导字节
        wire[12] ^= 0x01
        result = parse_frame(bytes(wire), DeviceTimeUnwrapper())
        self.assertFalse(result.ok)
        self.assertIn("CRC", result.error or "")

    def test_battery_frame(self) -> None:
        # 新版 12B payload：两个 mV + 两个百分比字节 + 两个标志字节
        payload = struct.pack("<IIBBBB", 3950, 3800, 80, 70, 0, 0)
        wire = build_frame(CMD_BATTERY, payload, with_timing=False)
        result = parse_frame(wire, DeviceTimeUnwrapper())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.battery_mv, (3950, 3800))
        self.assertEqual(result.battery_pct, (80, 70))

    def test_battery_0xff_falls_back_to_voltage_curve(self) -> None:
        payload = struct.pack("<IIBBBB", 4045, 3300, 0xFF, 0xFF, 0, 0)
        result = parse_frame(
            build_frame(CMD_BATTERY, payload, with_timing=False),
            DeviceTimeUnwrapper())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.battery_pct, (90, 0))  # 4045mV≈89.8%, 3300mV=0%

    def test_legacy_battery_frame_maps_voltage(self) -> None:
        # 旧版 8B payload 只有电压：设备走 OCV 曲线，底座走 3300~4200 线性映射
        payload = struct.pack("<II", 4045, 3750)
        result = parse_frame(
            build_frame(CMD_BATTERY, payload, with_timing=False),
            DeviceTimeUnwrapper())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.battery_pct, (90, 50))

    def test_device_ocv_curve_mapping(self) -> None:
        self.assertEqual(map_battery_level_from_curve(3300), 0.0)
        self.assertEqual(map_battery_level_from_curve(3400), 0.0)
        self.assertEqual(map_battery_level_from_curve(4120), 1.0)
        self.assertAlmostEqual(map_battery_level_from_curve(4045), 0.898, places=3)
        self.assertAlmostEqual(map_battery_level_from_curve(3900), 0.710, places=3)


class DeviceIdentityTests(unittest.TestCase):
    def _v3_data(self, **overrides) -> dict[int, bytes]:
        data = bytearray((0x15, 0x64, 0x52, 0x26, 0x42, 0x00, 0x15,
                          0x00, 0xEE, 0x0F, 0x01))
        for index, value in overrides.items():
            data[int(index)] = value
        return {COMPANY_ID: bytes(data)}

    def test_parse_target_serial(self) -> None:
        self.assertEqual(parse_broadcast_sn(self._v3_data()), "N1R26420015")

    def test_fail_closed(self) -> None:
        self.assertIsNone(parse_broadcast_sn(self._v3_data(**{"10": 0x00})))
        self.assertIsNone(parse_broadcast_sn(self._v3_data(**{"7": 0x01})))
        self.assertIsNone(parse_broadcast_sn(self._v3_data(**{"2": 0x31})))  # 非 A-Z
        self.assertIsNone(parse_broadcast_sn(self._v3_data(**{"5": 0x2A})))  # 非 BCD
        self.assertIsNone(parse_broadcast_sn({COMPANY_ID: b"\x15\x64"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
