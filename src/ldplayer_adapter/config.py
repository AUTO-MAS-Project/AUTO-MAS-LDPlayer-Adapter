"""雷电模拟器适配配置。"""

from auto_mas_core import DualKeyCollection, collection
from auto_mas_core.devices import ManagedEmulatorDevice, ManagedEmulatorEntry


class LDPlayerDevice(ManagedEmulatorDevice):
    pass


class LDPlayerGame(ManagedEmulatorEntry):
    devices: DualKeyCollection[LDPlayerDevice] = collection(  # pyright: ignore[reportIncompatibleVariableOverride]
        LDPlayerDevice, collection_type=DualKeyCollection
    )


@LDPlayerGame.connect(phase="runtime", group="info")
async def rebuild_on_configuration_change(sender, event):
    """驱动捕获的配置改变时重建，名称与设置策略变化沿用当前控制器。"""
    if (
        event.field in {"force_kill_on_close", "max_wait_time", "path"}
        and event.value != event.old_value
    ):
        from auto_mas_core.host.core import GameManager

        await GameManager.rebuild_control(sender)


GAME_TYPE_KEY = "ldplayer"
