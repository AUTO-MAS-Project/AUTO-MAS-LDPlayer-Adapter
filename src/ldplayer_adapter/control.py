"""LDPlayer 实例控制、资源占用与配置恢复。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from pathlib import Path
from typing import BinaryIO
from uuid import NAMESPACE_URL, UUID, uuid5

from auto_mas_core import BackgroundTaskGroup, Config, LockTicket, config_manager
from auto_mas_core.adapters.game import (
    TRIGGER_TICKET,
    DeviceStatus,
    DeviceSubscribeError,
)
from auto_mas_core.devices import (
    DeviceInfo,
    DeviceRef,
    EmulatorExpect,
    InstanceSettings,
    ManagedEmulatorControl,
)
from auto_mas_core.utils import file_lock, get_logger
from PIL import Image

from .applaunch import build_adb_runner, launch_app
from .config import GAME_TYPE_KEY, LDPlayerDevice, LDPlayerGame
from .discovery import search_installations
from .driver import STORE_PACKAGE, LDPlayerDriver
from .master_mode import apply_host_mode
from .preview import capture_frame

logger = get_logger("LDPlayer 模拟器适配")


class Control(ManagedEmulatorControl[LDPlayerGame, LDPlayerDevice]):
    device_type = LDPlayerDevice

    def __init__(self, config: LDPlayerGame | None = None) -> None:
        super().__init__(config=config)
        self._driver: LDPlayerDriver | None = None
        self.background_tasks: BackgroundTaskGroup | None = None
        self._operation = asyncio.Lock()
        self._resources: dict[UUID, BinaryIO] = {}

    @property
    def busy(self) -> bool:
        return self._operation.locked()

    @property
    def driver(self) -> LDPlayerDriver:
        if self._driver is None:
            self._driver = LDPlayerDriver(self.config.info, self.background_tasks)
        return self._driver

    async def _refresh(self) -> None:
        devices = await self.driver.get_info()
        collection = self.config.devices
        async with config_manager.transaction():
            for existing in list(collection.values()):
                if existing.info.index not in devices:
                    collection.remove(existing.uid)
            await collection.commit()
            for index, info in devices.items():
                device = collection.get(index)
                if device is None:
                    collection.add(
                        self.device_type,
                        payload={
                            "info": {
                                "index": index,
                                "name": info.title,
                                "status": info.status,
                                "adb_address": info.adb_address,
                            }
                        },
                    )
                    await collection.commit()
                elif (
                    device.info.name,
                    device.info.status,
                    device.info.adb_address,
                ) != (info.title, info.status, info.adb_address):
                    device.info.name = info.title
                    device.info.status = info.status
                    device.info.adb_address = info.adb_address
                    await device.commit()
            current = list(collection.keys())
            ordered = sorted(current, key=lambda uid: int(collection[uid].info.index))
            if ordered != current:
                collection.set_order(ordered)
                await collection.commit()

    async def refresh(self) -> None:
        async with self.operation_scope(self._operation):
            await self._refresh()

    def _acquire_resource(self, uid: UUID) -> None:
        device = self.config.devices[uid]
        path = self.config.info.path
        if path is None:
            raise ValueError("尚未配置模拟器管理程序")
        identity = f"{GAME_TYPE_KEY}:{os.path.normcase(str(path.resolve()))}:{device.info.index}"
        key = hashlib.sha256(identity.encode()).hexdigest()
        directory = Path(tempfile.gettempdir()) / "AUTO-MAS" / "device-locks"
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / key).open("a+b")
        try:
            file_lock.acquire(handle)
        except OSError as error:
            handle.close()
            raise DeviceSubscribeError(
                "设备已被其他托管或 MAS 进程占用", usage="其他设备任务"
            ) from error
        self._resources[uid] = handle

    async def _retry_restore(self, uid: UUID) -> None:
        device = self.config.devices[uid]
        if device.session.backup:
            await self.driver.settings.restore(device.info.index, device.session.backup)
            device.session.backup = {}
            await device.commit()
            await config_manager.flush()

    async def _on_device_subscribed(
        self, device_uid: UUID, expect: object | None
    ) -> None:
        if expect is not None and not isinstance(expect, EmulatorExpect):
            raise TypeError("模拟器期望须为 EmulatorExpect")
        self._acquire_resource(device_uid)
        async with self.operation_scope(self._operation):
            device = self.config.devices[device_uid]
            try:
                await self._retry_restore(device_uid)
            except Exception as error:  # noqa: BLE001 - 保留未还原的备份
                logger.warning(f"上次配置仍未恢复，保留备份并继续本轮任务：{error}")
            await self._ensure(device_uid)
            if expect is not None:
                if not device.session.backup:
                    device.session.backup = await self.driver.settings.backup(
                        device.info.index
                    )
                    await device.commit()
                    await config_manager.flush()
                await self.driver.settings.apply_expect(device.info.index, expect)

    async def _on_device_unsubscribed(self, device_uid: UUID) -> None:
        if device_uid not in self._resources:
            return
        try:
            async with self.operation_scope(self._operation):
                await self._retry_restore(device_uid)
        finally:
            handle = self._resources.pop(device_uid, None)
            if handle is not None:
                try:
                    file_lock.release(handle)
                finally:
                    handle.close()

    async def _ensure(self, uid: UUID) -> None:
        """调用方已持有操作锁，直接写入驱动，避免重复获取锁。"""
        index = self.config.devices[uid].info.index
        settings = self.driver.settings
        if self.config.info.stable_mode:
            await settings.apply_stable_mode(index)
        if self.config.info.config_guard:
            changes = self.config.info.baselines.get(str(uid))
            if changes:
                await settings.write(index, changes)

    async def apply_stable_mode(self, uid: UUID, *, ticket: LockTicket) -> list[str]:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            return await self.driver.settings.apply_stable_mode(
                self.config.devices[uid].info.index
            )

    async def open(
        self, device_uid: UUID, package: str | None = None, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            if ticket is TRIGGER_TICKET and self.device_usage(device_uid) is None:
                await self._ensure(device_uid)
            settings = Config.setting.Function
            await self.set_block_ad(settings.IfBlockAd)
            await self.driver.open(
                self.config.devices[device_uid].info.index,
                package,
                silent=ticket is not TRIGGER_TICKET and settings.IfSilence,
                block_ads=settings.IfBlockAd,
            )
            await self._refresh()

    async def close(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.close(
                self.config.devices[device_uid].info.index,
                block_ads=Config.setting.Function.IfBlockAd,
            )
            if ticket is TRIGGER_TICKET and self.device_usage(device_uid) is None:
                await self._ensure(device_uid)
            await self._refresh()

    async def _visible(self, uid: UUID, ticket: LockTicket, visible: bool) -> None:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            index = self.config.devices[uid].info.index
            if await self.driver.cli.status(index) == DeviceStatus.ONLINE:
                await self.driver.windows.set_visible(index, visible)
            await self._refresh()

    async def show(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        await self._visible(device_uid, ticket, True)

    async def hide(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        await self._visible(device_uid, ticket, False)

    async def minimize(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.windows.resize(
                self.config.devices[device_uid].info.index, minimized=True
            )

    async def maximize(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            await self.driver.windows.resize(
                self.config.devices[device_uid].info.index, minimized=False
            )

    async def _launch(self, uid: UUID, package: str, *, store: bool = False) -> None:
        driver = self.driver
        index = self.config.devices[uid].info.index
        info = await self.device_info(uid)
        result = await launch_app(
            driver.cli, index, driver.adb.path, info.adb_address, package, store=store
        )
        if not result.ok:
            raise RuntimeError(f"应用启动失败：{result.reason}: {result.detail}")

    async def launch_app(
        self, device_uid: UUID, package: str, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        await self._launch(device_uid, package)

    async def open_store(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        await self._launch(device_uid, STORE_PACKAGE, store=True)

    async def create_instance(self, name: str | None = None) -> UUID:
        async with self.operation_scope(self._operation):
            index = await self.driver.cli.create_instance(name)
            await self._refresh()
            return self.config.devices[index].uid

    async def delete_instance(self, device_uid: UUID, *, ticket: LockTicket) -> None:
        self.check_subscription(device_uid, ticket)
        async with self.operation_scope(self._operation):
            index = self.config.devices[device_uid].info.index
            await self.driver.cli.delete_instance(index)
            await asyncio.to_thread(self.driver.settings.discard, index)
            self.config.devices.remove(device_uid)
            await self.config.devices.commit()

    async def install_app(
        self, device_uid: UUID, path: Path, *, ticket: LockTicket
    ) -> None:
        self.check_subscription(device_uid, ticket)
        info = await self.device_info(device_uid)
        if not info.adb_address:
            raise RuntimeError("模拟器尚未提供 ADB 地址")
        run = build_adb_runner(self.driver.adb.path, info.adb_address)
        code, output = await run(
            "install", "-r", str(path), timeout=self.config.info.max_wait_time
        )
        if code != 0 or "Success" not in output:
            raise RuntimeError(f"安装应用失败：{output}")

    async def overview_statuses(self) -> dict[str, DeviceStatus]:
        return {
            idx: device.status
            for idx, device in (await self.driver.cli.instances()).items()
        }

    def supports_preview(self, uid: UUID) -> bool:
        return (self.installation_root(uid) / "ldopengl64.dll").is_file()

    async def preview_frame(self, uid: UUID) -> Image.Image:
        instance = await self.driver.cli.instance(self.config.devices[uid].info.index)
        if instance.status != DeviceStatus.ONLINE:
            raise RuntimeError("雷电实例未在线")
        return await asyncio.to_thread(
            capture_frame,
            self.installation_root(uid),
            index=instance.index,
            pid=instance.pid,
            width=instance.width,
            height=instance.height,
        )

    async def device_info(self, uid: UUID) -> DeviceInfo:
        index = self.config.devices[uid].info.index
        return (await self.driver.get_info(index))[index]

    def resolve_device(self, uid: UUID) -> DeviceRef:
        return DeviceRef(
            GAME_TYPE_KEY,
            str(self.config.info.path),
            self.config.devices[uid].info.index,
        )

    def installation_root(self, uid: UUID) -> Path:
        path = self.config.info.path
        if path is None:
            raise ValueError("尚未配置模拟器安装路径")
        return path.parent

    def get_adb_path(self) -> Path | None:
        path = self.config.info.path
        if path is None:
            return None
        adb = path.parent / "adb.exe"
        return adb if adb.is_file() else None

    async def read_settings(self, uid: UUID) -> InstanceSettings:
        return await self.driver.settings.read(self.config.devices[uid].info.index)

    async def write_settings(
        self,
        uid: UUID,
        changes: dict[str, int],
        expected: dict[str, int | None] | None,
        *,
        ticket: LockTicket,
    ) -> dict[str, int]:
        self.check_subscription(uid, ticket)
        async with self.operation_scope(self._operation):
            return await self.driver.settings.write(
                self.config.devices[uid].info.index, changes, expected
            )

    async def save_settings(
        self,
        uid: UUID,
        changes: dict[str, int],
        expected: dict[str, int | None] | None,
        *,
        ticket: LockTicket,
    ) -> InstanceSettings:
        await self.write_settings(uid, changes, expected, ticket=ticket)
        baselines = dict(self.config.info.baselines)
        baselines[str(uid)] = {**baselines.get(str(uid), {}), **changes}
        self.config.info.baselines = baselines
        await self.config.commit()
        return await self.read_settings(uid)

    async def capture_baseline(
        self, uid: UUID, *, ticket: LockTicket
    ) -> dict[str, int]:
        self.check_subscription(uid, ticket)
        settings = await self.read_settings(uid)
        baseline = {
            key: field.value
            for key, field in settings.fields.items()
            if field.state == "saved" and field.value is not None
        }
        self.config.info.baselines = {**self.config.info.baselines, str(uid): baseline}
        await self.config.commit()
        return baseline

    async def restore_resources(self) -> None:
        for device in list(self.config.devices.values()):
            if device.session.backup:
                try:
                    self._acquire_resource(device.uid)
                except DeviceSubscribeError:
                    continue
                try:
                    await self._on_device_unsubscribed(device.uid)
                except Exception as error:  # noqa: BLE001 - 其余设备继续恢复
                    logger.warning(f"启动恢复失败，留待下次尝试：{error}")

    async def close_resources(self) -> None:
        if self._driver is not None:
            await self._driver.stop_observers()

    async def set_block_ad(self, enabled: bool) -> None:
        if self.config.info.path is not None:
            await asyncio.to_thread(apply_host_mode, self.config.info.path, enabled)


async def search() -> list[LDPlayerGame]:
    return [
        LDPlayerGame.build(
            uid=uuid5(NAMESPACE_URL, str(Path(path).resolve()).casefold()),
            info={"name": "雷电", "path": path},
        )
        for path in await asyncio.to_thread(search_installations)
    ]
