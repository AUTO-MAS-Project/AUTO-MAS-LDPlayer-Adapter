#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025 MoeSnowyFox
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
"""一套雷电安装的实例状态、启停和应用操作。"""

import asyncio
import time
from contextlib import AsyncExitStack
from dataclasses import replace

from auto_mas_core import BackgroundTaskGroup
from auto_mas_core.devices import DeviceInfo, DeviceStatus
from auto_mas_core.utils import IS_WINDOWS, get_logger

from . import vbox
from .adb import AdbDevices, candidate_serial
from .applaunch import launch_app
from .cli import LDPlayerCli
from .config import LDPlayerGame
from .master_mode import ldplayer_clean_mode_args
from .process import LaunchAudio, Windows
from .settings import LDPlayerSettings

logger = get_logger("雷电模拟器")
STORE_PACKAGE = "com.android.flysilkworm"


class LDPlayerDriver:
    def __init__(self, info: LDPlayerGame.Info, group: BackgroundTaskGroup | None):
        if info.path is None or not info.path.is_file():
            raise FileNotFoundError("尚未配置有效的雷电控制台路径")
        self.cli = LDPlayerCli(info.path, info.max_wait_time)
        self.adb = AdbDevices(info.path.parent)
        self.settings = LDPlayerSettings(info.path.parent)
        self.windows = Windows(self.cli)
        self.group = group
        self.audio: dict[str, LaunchAudio] = {}

    async def get_info(self, index: str | None = None) -> dict[str, DeviceInfo]:
        # 单台查询也取一次完整 list2，防止把其他实例占有的 ADB 序列号分给目标。
        devices = await self.cli.instances()
        if index is not None and index not in devices:
            raise RuntimeError(f"未找到雷电实例 {index}")
        targets = devices if index is None else {index: devices[index]}
        serials = (
            await self.adb.serials()
            if any(d.status == DeviceStatus.ONLINE for d in targets.values())
            else []
        )
        result = {}
        for idx, device in targets.items():
            address = candidate_serial(idx)
            if device.status == DeviceStatus.ONLINE and serials:
                address = await self.adb.address(
                    idx, serials, [i for i in devices if i != idx]
                )
            result[idx] = DeviceInfo(
                title=device.title,
                status=device.status,
                adb_address=address,
                process_id=device.pid if device.pid > 0 else None,
            )
        return result

    async def _wait(self, index: str, *states: DeviceStatus) -> DeviceStatus:
        deadline = time.monotonic() + self.cli.timeout
        while True:
            status = await self.cli.status(index)
            if status in states:
                return status
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"等待雷电实例 {index} 超时，当前状态：{status.name}"
                )
            await asyncio.sleep(0.1)

    async def _boot(
        self, index: str, block_ads: bool, observers: AsyncExitStack | None
    ) -> tuple[DeviceInfo, bool]:
        status = await self._wait(index, DeviceStatus.ONLINE, DeviceStatus.OFFLINE)
        launched = status == DeviceStatus.OFFLINE
        if launched:
            await self.settings.before_launch(index, block_ads)
            # 只跟随本次 launch。用户已经启动的实例即使还在启动中，也只等它上线。
            if observers is not None and self.group is not None:
                watch = self.group.spawn(
                    lambda: self.windows.keep_hidden(index), retain_result=False
                )
                if watch is not None:
                    observers.push_async_callback(watch.wait_done)
                    observers.callback(watch.cancel)
            result = await self.cli.run("launch", "--index", index)
            if result.returncode:
                raise RuntimeError(
                    f"启动雷电实例 {index} 失败: {result.failure_detail()}"
                )
            await self._wait(index, DeviceStatus.ONLINE)
            await asyncio.sleep(3)  # list2 报告上线早于安卓服务就绪。
        return (await self.get_info(index))[index], launched

    async def _boot_with_recovery(
        self, index: str, block_ads: bool, observers: AsyncExitStack | None
    ) -> tuple[DeviceInfo, bool]:
        # list2 偶尔报告已开机但实际没有虚拟机。仅确认故障后尝试一次恢复。
        await vbox.ensure_runtime(self.cli, index)
        try:
            result = await self._boot(index, block_ads, observers)
        except RuntimeError as error:
            if not await vbox.vm_missing(self.cli, self.adb, index):
                raise
            reason = str(error)
        else:
            if not await vbox.vm_missing(self.cli, self.adb, index):
                return result
            reason = "Android 已启动，但没有虚拟机进程，ADB 也看不到它"
        # 自愈会替换实例进程，先结束上一次启动的窗口观察。
        if observers is not None:
            await observers.aclose()
        await vbox.recover(self.cli, self.adb, index, reason)
        result = await self._boot(index, block_ads, observers)
        if await vbox.vm_missing(self.cli, self.adb, index):
            raise RuntimeError(
                f"雷电实例 {index} 自动恢复失败，请关闭所有实例后运行雷电修复工具 dnrepairer.exe"
            )
        return result

    async def open(
        self, index: str, package: str | None, *, silent: bool, block_ads: bool
    ) -> DeviceInfo:
        async with self.settings.lock(index), AsyncExitStack() as observers:
            try:
                result = await self.cli.run(*ldplayer_clean_mode_args(block_ads))
                if result.returncode:
                    logger.warning(f"设置雷电去广告失败: {result.failure_detail()}")
            except Exception as error:  # noqa: BLE001 - 可选功能失败不拦启动
                logger.warning(f"设置雷电去广告失败: {error}")

            silent = silent and IS_WINDOWS and self.group is not None
            info, launched = await self._boot_with_recovery(
                index, block_ads, observers if silent else None
            )
            if silent and launched:
                await self._mute(index)
            elif silent:
                # 已在线的实例只接管本来就隐藏的窗口所属的弹窗。
                try:
                    instance = await self.cli.instance(index)
                    self.windows.guard_popups(index, instance.top_hwnd)
                except (OSError, RuntimeError, ValueError) as error:
                    logger.warning(f"跳过雷电实例 {index} 的弹窗接管: {error}")
            if package:
                launch = await launch_app(
                    self.cli, index, self.adb.path, info.adb_address, package
                )
                if launch.reason == "boot-timeout":
                    raise RuntimeError(
                        f"实例 {index} 已在线，但等待安卓系统启动完成超时（ADB {info.adb_address}）: {launch.detail}"
                    )
                info = replace(info, app_launch=launch.reason)
            return info

    async def _mute(self, index: str) -> None:
        if self.group is None:
            return
        try:
            await self._restore_audio(index)
            device = await self.cli.instance(index)
            pids = {pid for pid in (device.pid, device.vbox_pid) if pid > 0}
            if pids:
                record = LaunchAudio(self.group, pids)
                self.audio[index] = record
                record.start()
        except Exception as error:  # noqa: BLE001 - 音频辅助步骤不影响启动
            logger.warning(f"雷电实例 {index} 静音失败: {error}")

    async def _restore_audio(self, index: str) -> None:
        record = self.audio.pop(index, None)
        if record is not None:
            try:
                await record.restore()
            except Exception as error:  # noqa: BLE001 - 实例进程退出后可能没有音频会话
                logger.warning(f"雷电实例 {index} 音频还原失败: {error}")

    async def close(self, index: str, *, block_ads: bool) -> None:
        async with self.settings.lock(index):
            await self._restore_audio(index)
            status = await self.cli.status(index)
            if status in (DeviceStatus.ONLINE, DeviceStatus.STARTING):
                result = await self.cli.run("quit", "--index", index)
                if result.returncode:
                    raise RuntimeError(
                        f"关闭雷电实例 {index} 失败: {result.failure_detail()}"
                    )
                status = await self._wait(index, DeviceStatus.OFFLINE)
            if status == DeviceStatus.OFFLINE:
                await self.settings.after_close(index, block_ads)

    async def stop_observers(self) -> None:
        self.windows.stop()
        for index in tuple(self.audio):
            await self._restore_audio(index)
