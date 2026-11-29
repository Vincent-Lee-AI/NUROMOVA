"""Nuromova N1 私有 GATT 帧协议的纯 Python 实现（无第三方依赖）。

依据 SDK 源码逐行还原：
- packages/ble_core/lib/services/data_parser.dart
- lib/src/frame_splitter.dart
- packages/ble_core/lib/models/{eeg_data,imu_data}.dart

线路格式: AB CMD LEN_H LEN_LO payload[L] CRC8 TimeSequence[4] Sequence[4] BA
总长 = L + 14。除首尾 AB/BA 外，AB/BA/55 均被转义：
    AB -> 55 54,  BA -> 55 45,  55 -> 55 AA
CRC8: poly=0x07, init=0x00, 覆盖 byte[1 .. 4+L)（含 CMD 与 LEN）。
EEG (CMD=0x01): 每 8 字节一点 = float32 LE ch1 + float32 LE ch2, 单位 uV。
IMU (CMD=0x02): 每 24 字节一点 = accX/Y/Z + gyroX/Y/Z（六个 float32 LE），
                acc 单位 mg（±8 g）, gyro 单位 mdps（±2000 dps）。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

HEADER = 0xAB
TAIL = 0xBA
ESCAPE = 0x55

CMD_EEG = 0x01
CMD_IMU = 0x02
CMD_BATTERY = 0x03
CMD_WEAR = 0xAA
CMD_NAMES = {
    CMD_EEG: "EEG",
    CMD_IMU: "IMU",
    CMD_BATTERY: "BATTERY",
    CMD_WEAR: "WEAR",
}

EEG_SAMPLE_BYTES = 8
IMU_SAMPLE_BYTES = 24
EEG_INTERVAL_US = 2_000            # 500 Hz
IMU_INTERVAL_US = 1_000_000 // 52   # 19230 us, 52 Hz（标称值）
UINT32_MOD = 1 << 32


class ProtocolError(ValueError):
    """帧校验失败。"""


@dataclass(frozen=True, slots=True)
class Sample:
    """一个采样点。kind='eeg' 时 values=(ch1_uV, ch2_uV)；
    kind='imu' 时 values=(accX,accY,accZ,gyroX,gyroY,gyroZ)（mg / mdps）。"""

    t_us: int          # 设备时钟展开到 int64 后的微秒（相对首个采样点）
    kind: str
    values: tuple[float, ...]
    device_seq: int


@dataclass(slots=True)
class ParseResult:
    cmd: int
    samples: list[Sample] = field(default_factory=list)
    device_time_us: int = 0
    sequence: int = 0
    battery_mv: tuple[int, int] | None = None  # (device_mV, dock_mV)
    battery_pct: tuple[int, int] | None = None  # (device_%, dock_%)，0-100 整数
    worn: bool | None = None
    recovered: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def crc8(data: bytes) -> int:
    """CRC-8: poly 0x07, init 0x00, 无反射、无 XOR 输出。"""
    crc = 0
    for byte in data:
        crc ^= byte & 0xFF
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


def escape(data: bytes) -> bytes:
    """对帧内部字节（不含首尾 AB/BA）做转义。"""
    out = bytearray()
    for byte in data:
        if byte == HEADER:
            out.extend((ESCAPE, 0x54))
        elif byte == TAIL:
            out.extend((ESCAPE, 0x45))
        elif byte == ESCAPE:
            out.extend((ESCAPE, 0xAA))
        else:
            out.append(byte)
    return bytes(out)


def unescape(data: bytes) -> bytes:
    """反转义；非法 0x55 对按 SDK 行为保留 0x55 原字节。"""
    out = bytearray()
    i = 0
    mapping = {0x54: HEADER, 0x45: TAIL, 0xAA: ESCAPE}
    while i < len(data):
        byte = data[i]
        if byte == ESCAPE and i + 1 < len(data) and data[i + 1] in mapping:
            out.append(mapping[data[i + 1]])
            i += 2
        else:
            out.append(byte)
            i += 1
    return bytes(out)


class FrameAssembler:
    """把（可能被拆开/粘连的）字节流切成完整的 AB ... BA 帧。"""

    def __init__(self, max_frame_length: int = 512) -> None:
        self.max_frame_length = max_frame_length
        self._buf = bytearray()
        self._in_frame = False

    def feed(self, chunk: bytes) -> list[bytes]:
        frames: list[bytes] = []
        for byte in chunk:
            if byte == HEADER:
                # 新 AB 总是重新开始：丢尾的残帧直接丢弃（与 SDK 一致）。
                self._buf = bytearray((HEADER,))
                self._in_frame = True
                continue
            if not self._in_frame:
                continue
            self._buf.append(byte)
            if byte == TAIL:
                frames.append(bytes(self._buf))
                self._buf.clear()
                self._in_frame = False
            elif len(self._buf) > self.max_frame_length:
                self._buf.clear()
                self._in_frame = False
        return frames

    def reset(self) -> None:
        self._buf.clear()
        self._in_frame = False


class DeviceTimeUnwrapper:
    """把 esp_timer_get_time() 的低 32 位 uS 展开为单调 int64 uS。"""

    def __init__(self) -> None:
        self.full: int | None = None

    def unwrap(self, low32: int) -> int:
        if self.full is None:
            self.full = low32 & 0xFFFFFFFF
            return self.full
        prev_low = self.full & 0xFFFFFFFF
        delta = ((low32 - prev_low + 0x80000000) & 0xFFFFFFFF) - 0x80000000
        self.full += delta
        return self.full

    def reset(self) -> None:
        self.full = None


def u32le(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _fail(cmd: int, reason: str) -> ParseResult:
    return ParseResult(cmd=cmd, error=reason)


def parse_frame(raw_frame: bytes, clock: DeviceTimeUnwrapper) -> ParseResult:
    """解析一整帧（线路原始字节）。永远返回结果对象，不抛异常。"""
    if len(raw_frame) < 5 or raw_frame[0] != HEADER or raw_frame[-1] != TAIL:
        return _fail(-1, "帧头/帧尾无效或帧过短")

    data = unescape(raw_frame)
    if len(data) < 5 or data[0] != HEADER or data[-1] != TAIL:
        return _fail(-1, "反转义后帧头/帧尾无效")
    cmd = data[1]

    if len(data) < 4:
        return _fail(cmd, "缺少长度字段")

    if cmd in (CMD_EEG, CMD_IMU):
        return _parse_signal_frame(data, cmd, clock)

    if cmd == CMD_BATTERY:
        return _parse_battery_frame(data)

    if cmd == CMD_WEAR:
        return _parse_wear_frame(data)

    return _fail(cmd, f"未知命令字 0x{cmd:02X}")


def _parse_signal_frame(data: bytes, cmd: int, clock: DeviceTimeUnwrapper) -> ParseResult:
    payload_len = (data[2] << 8) | data[3]
    expected = 14 + payload_len
    short_recovered = False

    if len(data) < expected:
        # SDK 的短包补救：序号字段被误当成转义对时恰好少 1 字节，
        # 但 payload/CRC/时间戳完好，CRC 通过即可救回数据。
        if len(data) == expected - 1 and data[-1] == TAIL and payload_len > 0:
            short_recovered = True
        else:
            return _fail(cmd, f"帧长不足：期望 {expected}，实际 {len(data)}")

    crc_index = 4 + payload_len
    if crc_index >= len(data) - 1:
        return _fail(cmd, "CRC 字段越界")
    calculated = crc8(data[1:crc_index])
    if data[crc_index] != calculated:
        return _fail(cmd, f"CRC 错误：期望 0x{calculated:02X}，实际 0x{data[crc_index]:02X}")

    time_index = crc_index + 1
    if time_index + 8 > len(data):
        return _fail(cmd, "时间戳/序号字段缺失")
    device_time = clock.unwrap(u32le(data, time_index))
    sequence = 0 if short_recovered else u32le(data, time_index + 4)
    payload = data[4:crc_index]

    sample_size = EEG_SAMPLE_BYTES if cmd == CMD_EEG else IMU_SAMPLE_BYTES
    step = EEG_INTERVAL_US if cmd == CMD_EEG else IMU_INTERVAL_US
    if payload_len == 0 or payload_len % sample_size != 0:
        return _fail(cmd, f"载荷长度 {payload_len} 不是 {sample_size} 的整数倍")
    count = payload_len // sample_size
    first_t = device_time - (count - 1) * step

    samples: list[Sample] = []
    for i in range(count):
        offset = i * sample_size
        values = struct.unpack_from("<" + "f" * (sample_size // 4), payload, offset)
        samples.append(
            Sample(t_us=first_t + i * step,
                   kind="eeg" if cmd == CMD_EEG else "imu",
                   values=values,
                   device_seq=sequence)
        )
    return ParseResult(cmd=cmd, samples=samples, device_time_us=device_time,
                       sequence=sequence, recovered=short_recovered)


# 设备电池 OCV-SoC 曲线（来自 SDK data_parser.dart，240mAh 电芯实测标定）
# 3.4V 为用户可见 0%，4.12V 为 100%；两点之间分段线性插值。
DEVICE_OCV_SOC_TABLE = (
    (3400, 0.000), (3450, 0.005), (3490, 0.052), (3530, 0.099),
    (3570, 0.146), (3620, 0.240), (3660, 0.334), (3690, 0.428),
    (3745, 0.522), (3810, 0.616), (3900, 0.710), (3965, 0.804),
    (4045, 0.898), (4110, 0.991), (4120, 1.000),
)


def map_battery_level_from_curve(mv: int) -> float:
    """按 SDK 实测 OCV 曲线把设备电压(mV)映射为 0.0~1.0 电量。"""
    table = DEVICE_OCV_SOC_TABLE
    if mv <= table[0][0]:
        return table[0][1]
    if mv >= table[-1][0]:
        return table[-1][1]
    for (v0, s0), (v1, s1) in zip(table, table[1:]):
        if v0 <= mv <= v1:
            return s0 + (mv - v0) / (v1 - v0) * (s1 - s0)
    return table[-1][1]


def _map_dock_battery_level(mv: int) -> float:
    """底座电池沿用 SDK 的线性映射 3300~4200 mV。"""
    return max(0.0, min(1.0, (mv - 3300) / (4200 - 3300)))


def _percent_byte_to_level(percent: int) -> float:
    if percent <= 0:
        return 0.0
    if percent >= 100:
        return 1.0
    return percent / 100.0


def _parse_battery_frame(data: bytes) -> ParseResult:
    payload_len = (data[2] << 8) | data[3]
    frame_len = 6 + payload_len
    if payload_len not in (8, 12) or len(data) < frame_len:
        return _fail(CMD_BATTERY, f"异常电量帧长 L={payload_len}")
    if data[frame_len - 1] != TAIL:
        return _fail(CMD_BATTERY, "电量帧尾错误")
    crc = data[frame_len - 2]
    if crc != crc8(data[1:4 + payload_len]):
        return _fail(CMD_BATTERY, "电量帧 CRC 错误")

    device_mv, dock_mv = u32le(data, 4), u32le(data, 8)
    if payload_len == 12:
        # 新版：device_pct / dock_pct 由固件算好；0xFF 表示无效，回退电压换算
        device_percent, dock_percent = data[12], data[13]
        device_level = (map_battery_level_from_curve(device_mv)
                        if device_percent == 0xFF
                        else _percent_byte_to_level(device_percent))
        dock_level = (_map_dock_battery_level(dock_mv)
                      if dock_percent == 0xFF
                      else _percent_byte_to_level(dock_percent))
    else:
        # 旧版 8 字节只有电压：设备用 OCV 曲线，底座用线性映射
        device_level = map_battery_level_from_curve(device_mv)
        dock_level = _map_dock_battery_level(dock_mv)

    return ParseResult(
        cmd=CMD_BATTERY,
        battery_mv=(device_mv, dock_mv),
        battery_pct=(round(device_level * 100), round(dock_level * 100)),
    )


def _parse_wear_frame(data: bytes) -> ParseResult:
    """佩戴帧无长度字段、无 CRC：按 12/9/5 字节依序试探。"""
    for length in (12, 9, 5):
        if len(data) != length or data[-1] != TAIL:
            continue
        if length == 12:
            status = data[2]
            return ParseResult(cmd=CMD_WEAR, worn=(status & 0x03) == 0)
        if length == 9:
            status = data[2]
            return ParseResult(cmd=CMD_WEAR, worn=(status & 0x03) == 0)
        positive, negative = data[2], data[3]
        return ParseResult(cmd=CMD_WEAR,
                           worn=(positive & 0x03) == 0 and (negative & 0x03) == 0)
    return _fail(CMD_WEAR, "无法识别佩戴帧长度")


def build_frame(cmd: int, payload: bytes, time_us: int = 0,
                sequence: int = 0, with_timing: bool = True) -> bytes:
    """构造合法线路帧（用于自检与 --demo 离线演示）。"""
    header = bytes((cmd, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF))
    body = header + payload
    body += bytes((crc8(body),))
    if with_timing:
        body += struct.pack("<I", time_us & 0xFFFFFFFF)
        body += struct.pack("<I", sequence & 0xFFFFFFFF)
    return bytes((HEADER,)) + escape(body) + bytes((TAIL,))
