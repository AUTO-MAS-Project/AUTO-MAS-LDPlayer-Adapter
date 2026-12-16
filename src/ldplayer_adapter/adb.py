#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025-2026 AUTO-MAS Team

#   This file is part of AUTO-MAS.

#   AUTO-MAS is free software: you can redistribute it and/or modify
#   it under the terms of the GNU Affero General Public License as
#   published by the Free Software Foundation, either version 3 of
#   the License, or (at your option) any later version.

#   AUTO-MAS is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
#   the GNU Affero General Public License for more details.

#   You should have received a copy of the GNU Affero General Public License
#   along with AUTO-MAS. If not, see <https://www.gnu.org/licenses/>.

#   Contact: DLmaster_361@163.com

"""按实例序号匹配雷电 ADB 序列号，并排除其他模拟器占用的地址。"""

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from auto_mas_core.utils import ProcessRunner, get_logger

from .applaunch import is_package_missing, is_package_present

#: 解析结果的来历。界面和日志要能区分「核过的」和「只是按公式推的」。
SerialSource = Literal["verified", "recovered", "formula"]

#: ``adb devices`` 的行：``emulator-5562\tdevice``。
#: 只收 ``device`` 状态——``offline`` / ``unauthorized`` 的连不上，认了也没用。
_DEVICE_LINE = re.compile(r"^(\S+)\s+device\s*$")

#: 雷电实例在 ``adb devices`` 里只会是 ``emulator-NNNN``：adb 自己扫回环上的模拟器端口
#: 认出来的。``host:port`` 形态的是别人 ``adb connect`` 进来的设备——MuMu 的
#: ``127.0.0.1:16384`` 就是——无论如何都不可能是雷电的实例。
_LD_SERIAL = re.compile(r"^emulator-\d+$")


def candidate_serial(native_index: str | int) -> str:
    """按雷电的约定推一个候选序列号。"""
    return f"emulator-{5554 + int(native_index) * 2}"


def looks_like_ld_serial(serial: str) -> bool:
    """这个序列号有没有可能是一台雷电实例。"""
    return bool(_LD_SERIAL.match(serial))


def parse_adb_devices(output: str) -> list[str]:
    """从 ``adb devices`` 的输出里取出在线设备的序列号。"""
    serials: list[str] = []
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or line.lower().startswith("list of devices"):
            continue
        match = _DEVICE_LINE.match(line)
        if match:
            serials.append(match.group(1))
    return serials


@dataclass(frozen=True)
class SerialResolution:
    serial: str
    source: SerialSource


def resolve_serial(
    native_index: str | int,
    serials: list[str],
    other_indexes: list[str] | None = None,
) -> SerialResolution:
    """解析某个原生索引对应的 ADB 序列号。

    三条路，优先级从高到低：

    1. **核对通过**：公式推出来的那个就在 ``adb devices`` 里 —— 绝大多数情况走这条
    2. **认领回来**：公式那个不在，但排掉其他实例各自的候选之后，正好只剩一个没人认领的
       **雷电形态**（``emulator-NNNN``）设备 —— 那它只能是我们要找的。这条是为
       「两条安装撞号」和「端口被占走」准备的。``host:port`` 形态的一概不认领：
       那是 ``adb connect`` 进来的别家设备，2026-09-18 生产上 MuMu 的 ``127.0.0.1:16384``
       就这样被认给了一台正在冷启动的雷电实例，随后被判外来、地址置空，MAA 直接连接失败
    3. **只能按公式**：设备列表是空的（adb 没起来 / 实例没开完），或者剩下不止一个、
       无法确定是哪个 —— 这时**照样返回公式值，但标明没核过**，不去猜

    第 3 条里两种情况有意合并：调用方只需要知道「这个值没核过」，
    至于是没设备还是分不清，日志里说得清就够了。
    """
    candidate = candidate_serial(native_index)

    if candidate in serials:
        return SerialResolution(candidate, "verified")

    if not serials:
        return SerialResolution(candidate, "formula")

    # 其他实例各自的候选先排掉，剩下的才是可能属于我们的
    claimed = {candidate_serial(other) for other in (other_indexes or [])}
    unclaimed = [
        serial
        for serial in serials
        if serial not in claimed and looks_like_ld_serial(serial)
    ]

    if len(unclaimed) == 1:
        return SerialResolution(unclaimed[0], "recovered")

    return SerialResolution(candidate, "formula")


logger = get_logger("雷电 ADB")
_ADB_CACHE_SECONDS = 5.0
_ADB_QUERY_TIMEOUT = 10
_OWNERSHIP_CACHE_SECONDS = 30.0
_FOREIGN_MARKER_PACKAGES = ("com.mumu.store", "com.netease.mumu.cloner")


class AdbDevices:
    def __init__(self, directory: Path):
        path = directory / "adb.exe"
        self.path = path if path.is_file() else None
        self._cache: tuple[list[str], float] = ([], 0)
        self._ownership_cache: dict[str, tuple[bool, float]] = {}

    async def serials(self, *, fresh: bool = False) -> list[str]:
        if self.path is None:
            return []
        cached, expires = self._cache
        if not fresh and time.monotonic() < expires:
            return cached
        try:
            result = await ProcessRunner.run_process(
                self.path, "devices", timeout=_ADB_QUERY_TIMEOUT, if_merge_std=True
            )
        except (OSError, RuntimeError, TimeoutError) as error:
            logger.debug(f"查询 ADB 设备失败: {error}")
            return []
        serials = parse_adb_devices(result.stdout)
        self._cache = (serials, time.monotonic() + _ADB_CACHE_SECONDS)
        return serials

    async def address(self, index: str, serials: list[str], others: list[str]) -> str:
        outcome = resolve_serial(index, serials, others)
        if await self._is_foreign_serial(outcome.serial):
            return candidate_serial(index) if outcome.source == "recovered" else ""
        return outcome.serial

    async def _is_foreign_serial(self, serial: str) -> bool:
        """这个序列号背后连的是不是别家的模拟器。

        **为什么需要这一步。** ``emulator-NNNN`` 是 adb 的全局别名，谁占住回环上的
        ``5554 + 2N`` 端口就归谁。实测 MuMu 6 除了自己的 ``127.0.0.1:16384``，
        还会绑 ``127.0.0.1:5555``——正好是雷电 0 号的端口；而雷电绑的是
        ``0.0.0.0:5555``，Windows 上更具体的绑定赢，回环流量因此进了 MuMu。
        归属取决于两家的启动顺序，两个方向都实测到过，此时
        :func:`~.adb.resolve_serial` 照样会把它标成「核对通过」。

        判据用「认出别人」而不是「认出自己」，理由见 :data:`_FOREIGN_MARKER_PACKAGES`。
        查不动（没有 adb、命令失败、设备掉线）时一律返回 ``False`` **且不缓存**：
        拿不准就维持原样，不要凭一次查询失败把一台好设备判死。只有 ``pm path``
        真打出 ``package:`` 行才算「装着别家的包」。
        """
        now = time.monotonic()
        cached = self._ownership_cache.get(serial)
        if cached is not None and now < cached[1]:
            return cached[0]

        adb_path = self.path
        if adb_path is None:
            return False

        foreign = False
        marker = ""
        for package in _FOREIGN_MARKER_PACKAGES:
            try:
                result = await ProcessRunner.run_process(
                    adb_path,
                    "-s",
                    serial,
                    "shell",
                    "pm",
                    "path",
                    package,
                    timeout=_ADB_QUERY_TIMEOUT,
                    if_merge_std=True,
                )
            except Exception as e:  # noqa: BLE001 - 查不动就不下结论, 见 docstring
                logger.debug(f"核对 {serial} 的归属失败: {e}")
                return False
            output = result.stdout
            if is_package_present(output):
                foreign = True
                marker = package
                break
            if not is_package_missing(output):
                # 「device not found」「offline」这类：设备根本没连上，判不了归属，
                # 也不能把这个结论缓存起来——它可能几秒后就上线了
                logger.debug(f"核对 {serial} 的归属无结论: {output.strip()[:120]}")
                return False

        self._ownership_cache[serial] = (foreign, now + _OWNERSHIP_CACHE_SECONDS)
        if foreign:
            # 只在缓存未命中时说一次：getInfo 会被状态接口反复轮询，
            # 每轮都记一条会把日志刷满
            logger.warning(
                f"ADB 序列号 {serial} 实际连到的是别家模拟器（装着 {marker}），"
                f"不能当作雷电实例使用。MuMu 开着时就会这样：它的 127.0.0.1:16384 会出现在"
                f" adb 设备列表里，还会占用回环 5555 端口（雷电 0 号的端口）；"
                f"跑雷电任务时请避免同时开着 MuMu，0 号实例改用 1 号及以后的"
            )
        return foreign
