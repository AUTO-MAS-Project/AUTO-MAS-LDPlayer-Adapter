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

"""雷电实例设置、启动前快照和托管临时设置的恢复。"""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from auto_mas_core.devices import (
    EmulatorExpect,
    FieldValue,
    InstanceSettings,
    SettingsConflictError,
)
from auto_mas_core.utils import get_logger

#: 对外字段名 → 实例配置里的路径。
#:
#: **雷电的配置是平铺的，键名自带点号**，不是嵌套对象：顶层就是
#: ``"advancedSettings.resolutionDpi": 240`` 这样的键。唯一的例外是
#: ``advancedSettings.resolution``，它的值才是个 ``{"width":…, "height":…}``。
#:
#: 这点必须照着实测的文件结构来。按"点号=嵌套"去写会在配置里造出一个
#: 雷电根本不认识的 ``advancedSettings`` 对象——文件写进去了，回读也自洽，
#: 但**模拟器一个字都不会读**。
_FIELD_PATHS: dict[str, tuple[str, ...]] = {
    "width": ("advancedSettings.resolution", "width"),
    "height": ("advancedSettings.resolution", "height"),
    "dpi": ("advancedSettings.resolutionDpi",),
    "cpu": ("advancedSettings.cpuCount",),
    "memoryMb": ("advancedSettings.memorySize",),
    "fps": ("basicSettings.fps",),
}

FIELDS: tuple[str, ...] = tuple(_FIELD_PATHS)

#: 合法区间。**这是防呆边界，不是雷电真正接受的取值集合**——
#: 实测只覆盖了 CPU 2→1、内存 2048、960×540、DPI 160 这一组，
#: 边界值与雷电的静默纠正行为都没测过。所以这里只拦明显离谱的输入，
#: 落在区间内也不保证雷电照单全收。
_RANGES: dict[str, tuple[int, int]] = {
    "width": (160, 4096),
    "height": (160, 4096),
    "dpi": (80, 640),
    "cpu": (1, 64),
    "memoryMb": (512, 65536),
    "fps": (1, 240),
}

#: 只有这两项在 ``.vbox`` 里被证实是「雷电默认值」的来源。
#: 分辨率 / DPI / 帧率没有验证过同样的回落关系，宁可报「未设置」也不猜。
_VBOX_PATTERNS: dict[str, re.Pattern[str]] = {
    "cpu": re.compile(r'<CPU\b[^>]*\bcount="(\d+)"'),
    "memoryMb": re.compile(r'<Memory\b[^>]*\bRAMSize="(\d+)"'),
}


def _dig(data: dict, path: tuple[str, ...]) -> Any:
    cursor: Any = data
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            return None
        cursor = cursor[key]
    return cursor


def _as_int(raw: Any) -> int | None:
    """只认真正的整数值。

    ``bool`` 是 ``int`` 的子类，得单独挡掉；浮点只在恰好是整数时接受
    （雷电偶尔把内存写成 ``2048.0``）。
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return None


def read_saved(config: dict | None) -> dict[str, int]:
    """从实例配置取用户保存过的字段。缺的键不出现在结果里。"""
    if not isinstance(config, dict):
        return {}
    found: dict[str, int] = {}
    for name, path in _FIELD_PATHS.items():
        value = _as_int(_dig(config, path))
        if value is not None:
            found[name] = value
    return found


def read_vbox_defaults(xml_text: str | None) -> dict[str, int]:
    """从 ``leidian.vbox`` 取雷电默认的 CPU / 内存。

    只有这两项有实测依据：28 键的实例配置里没有 ``cpuCount`` / ``memorySize``，
    而 ``.vbox`` 里是 ``CPU count="6"`` / ``RAMSize="6144"``。
    """
    if not xml_text:
        return {}
    found: dict[str, int] = {}
    for name, pattern in _VBOX_PATTERNS.items():
        match = pattern.search(xml_text)
        if match:
            found[name] = int(match.group(1))
    return found


def build_settings(
    config: dict | None, vbox_text: str | None, readable: bool = True
) -> InstanceSettings:
    """把三层来源合成四态字段表。"""
    if not readable:
        return InstanceSettings(
            fields={name: FieldValue(None, "unreadable") for name in FIELDS}
        )

    saved = read_saved(config)
    defaults = read_vbox_defaults(vbox_text)

    fields: dict[str, FieldValue] = {}
    for name in FIELDS:
        if name in saved:
            fields[name] = FieldValue(saved[name], "saved")
        elif name in defaults:
            fields[name] = FieldValue(defaults[name], "default")
        else:
            fields[name] = FieldValue(None, "unset")
    return InstanceSettings(fields=fields)


def validate_changes(changes: dict[str, Any]) -> dict[str, int]:
    """校验并归一化一批改动。非法输入直接抛，带上人能读的原因。"""
    if not changes:
        raise ValueError("没有要修改的设置项")

    cleaned: dict[str, int] = {}
    for name, raw in changes.items():
        if name not in _FIELD_PATHS:
            raise ValueError(f"未知的设置项: {name}")
        value = _as_int(raw)
        if value is None:
            raise ValueError(f"设置项 {name} 需要一个整数")
        low, high = _RANGES[name]
        if not low <= value <= high:
            raise ValueError(f"设置项 {name} 超出可接受范围 {low}~{high}: {value}")
        cleaned[name] = value

    # 宽高必须成对：只写一半会让雷电按另一半的旧值算比例，出来的分辨率不是用户要的
    if ("width" in cleaned) != ("height" in cleaned):
        raise ValueError("分辨率的宽和高必须同时提供")

    return cleaned


def detect_conflicts(
    current: InstanceSettings, expected: dict[str, Any], changing: list[str]
) -> list[str]:
    """比对「表单打开时看到的值」和「现在文件里的值」，只看要改的字段。

    ``expected`` 里没有的字段不参与比对——批量设置就是这么绕过冲突检查的：
    用户明确要求把所有实例设成同一组值，本来就是覆盖。
    """
    now = current.values()
    changed: list[str] = []
    for name in changing:
        if name not in expected:
            continue
        if now.get(name) != _as_int(expected[name]):
            changed.append(name)
    return changed


def apply_changes(config: dict, changes: dict[str, int]) -> dict:
    """把改动 merge 进一份配置，返回新字典。

    只碰 :data:`_FIELD_PATHS` 里那几个键，其余原样保留——
    28 键的实例保存后仍应是 28 键加上新写的那几个，不能被我们写成一份精简配置。
    """
    merged = {
        key: (dict(value) if isinstance(value, dict) else value)
        for key, value in config.items()
    }
    for name, value in changes.items():
        path = _FIELD_PATHS[name]
        cursor = merged
        for key in path[:-1]:
            existing = cursor.get(key)
            cursor[key] = dict(existing) if isinstance(existing, dict) else {}
            cursor = cursor[key]
        cursor[path[-1]] = value
    return merged


logger = get_logger("雷电实例设置")

# 同一安装可由多条配置引用，关闭后的快照恢复必须与写设置共用锁。
_LOCKS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, Path], asyncio.Lock] = (
    WeakValueDictionary()
)
# 雷电开启去广告时会覆盖实例配置，这份短期快照和托管订阅的持久备份用途不同。
_SNAPSHOTS: dict[Path, bytes] = {}
_STABLE_FIELDS = {
    "high_frame_rate": ("highFrameRate", "basicSettings.heightFrameRate"),
    "vertical_sync": ("verticalSync", "basicSettings.verticalSync"),
    "display_fps": ("displayFps", "basicSettings.displayFps"),
    "auto_rotate": ("autoRotate", "basicSettings.autoRotate"),
}


class LDPlayerSettings:
    def __init__(self, directory: Path):
        self.root = directory.resolve() / "vms"

    def _path(self, index: str) -> Path:
        if not index.isdecimal():
            raise ValueError(f"无效的雷电实例索引：{index}")
        return self.root / "config" / f"leidian{index}.config"

    def lock(self, index: str) -> asyncio.Lock:
        key = (asyncio.get_running_loop(), self._path(index))
        return _LOCKS.setdefault(key, asyncio.Lock())

    def _read(self, index: str) -> dict:
        data = json.loads(self._path(index).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError(f"雷电实例 {index} 配置格式错误")
        return data

    def _view(self, index: str, config: dict) -> InstanceSettings:
        try:
            vbox = (self.root / f"leidian{index}" / "leidian.vbox").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            vbox = None
        return build_settings(config, vbox)

    def _replace(self, index: str, data: dict) -> None:
        path = self._path(index)
        temp = path.with_suffix(".config.tmp")
        temp.write_text(
            json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8"
        )
        if path.exists():
            shutil.copy2(path, path.with_suffix(".config.bak"))
        os.replace(temp, path)
        # 设置保存或任务恢复后，旧的开机快照不得覆盖这些改动。
        _SNAPSHOTS.pop(path, None)

    async def read(self, index: str) -> InstanceSettings:
        try:
            config = await asyncio.to_thread(self._read, index)
        except (OSError, TypeError, ValueError) as error:
            logger.warning(f"读取雷电实例 {index} 配置失败: {error}")
            return build_settings(None, None, readable=False)
        return await asyncio.to_thread(self._view, index, config)

    async def write(
        self,
        index: str,
        changes: dict[str, int],
        expected: dict[str, int | None] | None = None,
    ) -> dict[str, int]:
        cleaned = validate_changes(changes)
        async with self.lock(index):
            raw = await asyncio.to_thread(self._read, index)
            if expected:
                current = await asyncio.to_thread(self._view, index, raw)
                conflicts = detect_conflicts(current, expected, list(cleaned))
                if conflicts:
                    raise SettingsConflictError(conflicts)
            await asyncio.to_thread(self._replace, index, apply_changes(raw, cleaned))
        return cleaned

    async def apply_stable_mode(self, index: str) -> list[str]:
        async with self.lock(index):
            raw = await asyncio.to_thread(self._read, index)
            changed = []
            for field, key in _STABLE_FIELDS.values():
                if str(raw.get(key)).strip().casefold() != "false":
                    raw[key] = False
                    changed.append(field)
            if changed:
                await asyncio.to_thread(self._replace, index, raw)
            return changed

    async def backup(self, index: str) -> dict:
        async with self.lock(index):
            data = await asyncio.to_thread(self._read, index)
            if not data:
                raise RuntimeError(f"雷电实例 {index} 设置为空，不能生成可恢复的备份")
            return data

    async def apply_expect(self, index: str, expect: EmulatorExpect) -> None:
        changes = {"width": expect.width, "height": expect.height}
        if expect.dpi is not None:
            changes["dpi"] = expect.dpi
        async with self.lock(index):
            raw = await asyncio.to_thread(self._read, index)
            merged = apply_changes(raw, validate_changes(changes))
            for attr, (_, key) in _STABLE_FIELDS.items():
                value = getattr(expect, attr)
                if value is not None:
                    merged[key] = value
            await asyncio.to_thread(self._replace, index, merged)

    async def restore(self, index: str, backup: dict) -> None:
        async with self.lock(index):
            await asyncio.to_thread(self._replace, index, backup)

    async def before_launch(self, index: str, enabled: bool) -> None:
        """调用方持有实例锁。仅在去广告启用时保留原始文件。"""
        path = self._path(index)
        if not enabled:
            _SNAPSHOTS.pop(path, None)
        elif path not in _SNAPSHOTS:
            try:
                _SNAPSHOTS[path] = await asyncio.to_thread(path.read_bytes)
            except OSError as error:
                logger.warning(f"读取雷电实例 {index} 启动前快照失败: {error}")

    async def after_close(self, index: str, enabled: bool) -> None:
        """调用方持有实例锁。等雷电回写完成再校验，失败则保留快照。"""
        path = self._path(index)
        if not enabled:
            _SNAPSHOTS.pop(path, None)
            return
        snapshot = _SNAPSHOTS.get(path)
        if snapshot is None:
            return
        await asyncio.sleep(3)
        try:
            try:
                current = await asyncio.to_thread(path.read_bytes)
            except FileNotFoundError:
                current = None
            if current != snapshot:
                temp = path.with_suffix(".config.tmp")
                await asyncio.to_thread(temp.write_bytes, snapshot)
                await asyncio.to_thread(os.replace, temp, path)
        except OSError as error:
            logger.warning(f"恢复雷电实例 {index} 配置快照失败: {error}")
            return
        _SNAPSHOTS.pop(path, None)

    def discard(self, index: str) -> None:
        path = self._path(index)
        _SNAPSHOTS.pop(path, None)
        for suffix in (".config.bak", ".config.tmp"):
            try:
                path.with_suffix(suffix).unlink(missing_ok=True)
            except OSError as error:
                logger.warning(f"清理雷电实例 {index} 设置备份失败: {error}")
