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
"""雷电控制台。list2 负责实例身份和状态，增删以重新枚举的结果为准。"""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from auto_mas_core.devices import DeviceStatus
from auto_mas_core.utils import ProcessResult, ProcessRunner, get_logger

logger = get_logger("雷电控制台")
_INSTANCE_MUTATION_RETRIES = 3
_INSTANCE_MUTATION_DELAY_SECONDS = 2.0


@dataclass(frozen=True)
class Instance:
    index: int
    title: str
    top_hwnd: int
    bind_hwnd: int
    in_android: int
    pid: int
    vbox_pid: int
    width: int
    height: int
    density: int

    @property
    def status(self) -> DeviceStatus:
        return {
            0: DeviceStatus.OFFLINE,
            1: DeviceStatus.ONLINE,
            2: DeviceStatus.STARTING,
        }.get(self.in_android, DeviceStatus.UNKNOWN)


class LDPlayerCli:
    def __init__(self, path: Path, timeout: int):
        self.path = path
        self.timeout = timeout

    async def run(self, *args: str) -> ProcessResult:
        return await ProcessRunner.run_process(
            self.path, *args, timeout=self.timeout, if_merge_std=True, breakaway=True
        )

    async def instances(self) -> dict[str, Instance]:
        result = await self.run("list2")
        if result.returncode:
            raise RuntimeError(f"雷电实例列表查询失败: {result.failure_detail()}")
        devices = {}
        for line in result.stdout.strip().splitlines():
            try:
                # 实例名称允许包含逗号，末尾八个数字字段固定。
                identity, *values = line.strip().rsplit(",", 8)
                index, title = identity.split(",", 1)
                if len(values) != 8 or not index.isdecimal() or index in devices:
                    raise ValueError("实例字段缺失或索引重复")
                devices[index] = Instance(int(index), title, *map(int, values))
            except ValueError as error:
                raise ValueError(
                    "雷电实例列表解析失败，不能将不完整列表用于设备同步"
                ) from error
        return devices

    async def instance(self, index: str) -> Instance:
        device = (await self.instances()).get(index)
        if device is None:
            raise RuntimeError(f"未找到雷电实例 {index}")
        return device

    async def status(self, index: str) -> DeviceStatus:
        try:
            return (await self.instance(index)).status
        except (RuntimeError, ValueError, OSError, TimeoutError) as error:
            logger.warning(f"查询雷电实例 {index} 失败: {error}")
            return DeviceStatus.ERROR

    async def create_instance(self, name: str | None = None) -> str:
        before = await self.instances()
        await self.run("add", *(["--name", name] if name else []))
        for _ in range(_INSTANCE_MUTATION_RETRIES):
            await asyncio.sleep(_INSTANCE_MUTATION_DELAY_SECONDS)
            created = (await self.instances()).keys() - before.keys()
            if created:
                return min(created, key=int)
        raise RuntimeError("新建雷电实例失败：list2 里没有出现新的实例")

    async def delete_instance(self, index: str) -> None:
        if await self.status(index) not in (
            DeviceStatus.OFFLINE,
            DeviceStatus.NOT_FOUND,
        ):
            raise RuntimeError(f"雷电实例 {index} 未关闭，无法删除")
        for _ in range(_INSTANCE_MUTATION_RETRIES):
            await self.run("remove", "--index", index)
            await asyncio.sleep(_INSTANCE_MUTATION_DELAY_SECONDS)
            if index not in await self.instances():
                return
        raise RuntimeError(f"删除雷电实例 {index} 失败：它仍然在列表中")
