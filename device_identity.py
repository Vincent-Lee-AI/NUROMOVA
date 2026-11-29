"""从 BLE 广播的厂商数据里解码 Nuromova 设备序列号。

SDK 依据：packages/ble_core/lib/models/device_info.dart:207-301
Company ID 0x4E4C ("NL")，v3 厂商数据共 11 字节（不含 company id）：
    [0..1] 固件版本 BCD（15 64 -> 1.5.6.4）
    [2]    工厂字母 'A'..'Z'
    [3..6] 年/周/流水，每字节两位 BCD
    [7]    保留字节，必须为 0x00
    [8..9] 主机电压 mV，小端
    [10]   状态 ST，必须为 0x01 才代表 SN 有效
SN = "N1" + 工厂字母 + 4 组 BCD 两位数字（共 11 个字符）。
"""

from __future__ import annotations

COMPANY_ID = 0x4E4C
V3_PAYLOAD_LENGTH = 11


def _is_bcd(byte: int) -> bool:
    return (byte >> 4) <= 9 and (byte & 0x0F) <= 9


def parse_broadcast_sn(manufacturer_data: dict[int, bytes]) -> str | None:
    """解析广播 SN；任何校验失败都返回 None（fail-closed，与 SDK 一致）。"""
    data = manufacturer_data.get(COMPANY_ID)
    if data is None or len(data) != V3_PAYLOAD_LENGTH:
        return None
    if data[10] != 0x01 or data[7] != 0x00:
        return None
    factory = data[2]
    if not (0x41 <= factory <= 0x5A):
        return None
    if not all(_is_bcd(byte) for byte in data[3:7]):
        return None
    digits = "".join(f"{byte >> 4}{byte & 0x0F}" for byte in data[3:7])
    return f"N1{chr(factory)}{digits}"
