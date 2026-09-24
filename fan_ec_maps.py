#!/usr/bin/env python3
"""Per-barebone EC register maps for Uniwill/Tongfang embedded controllers.

Every manual fan-control write goes through the map selected by the barebone
ID at EC address 0x0740 (upstream reference: tuxedo-drivers
``src/uniwill_interfaces.h``, ``UW_EC_REG_BAREBONE_ID``). Offsets for
chassis that were not verified end-to-end MUST NOT be added on guesswork:
an unknown ID keeps the daemon in read-only mode with firmware automatic
control, and every write path refuses.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EcRegisterMap:
    """Per-barebone EC offsets.

    ``fan_rpm`` and ``pwm_write`` are keyed by fan index. RPM registers are
    read as hi byte at ``addr`` and lo byte at ``addr + 1``. The Clevo
    port-I/O backend reuses ``pwm_write`` as the per-fan SET_FAN command
    byte; ``manual_mode`` is ``None`` there because that EC protocol uses a
    command byte instead of a manual-mode register bit.

    ``pwm_release`` marks a raw value the EC reads as "return to firmware
    auto" rather than as a duty, so full speed stops one step short of it.
    Maps leave it ``None`` when every raw value up to ``pwm_max`` is a duty.
    """

    barebone_id: int
    chassis_name: str
    cpu_temp: int
    gpu_temp: int
    fan_rpm: dict
    manual_mode: int | None
    manual_bit: int
    pwm_write: dict
    pwm_max: int
    pwm_release: int | None = None


# Barebone IDs sourced from tuxedo-drivers/src/uniwill_interfaces.h
# (UW_EC_REG_BAREBONE_ID = 0x0740; values 0x09..0x18 documented upstream).
EC_MAPS = {
    0x10: EcRegisterMap(
        # Tongfang GK5NR0O — the only chassis verified end-to-end
        # (Gateway GWTN156-2BK): linear tach response, PWM 0-200 scale.
        barebone_id=0x10,
        chassis_name="Tongfang GK5NR0O (Gateway GWTN156-2BK)",
        cpu_temp=0x043E,
        gpu_temp=0x044F,
        fan_rpm={1: 0x0464, 2: 0x046C},
        manual_mode=0x0751,
        manual_bit=0x40,
        pwm_write={1: 0x1804, 2: 0x1809},
        pwm_max=200,
    ),
}

# Reference map used for harmless read-only access on chassis whose barebone
# ID is missing or unverified; every write path refuses in that case.
REFERENCE_EC_MAP = EC_MAPS[0x10]
