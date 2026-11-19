"""雷电模拟器适配配置。"""

from auto_mas_core import ConfigCollection, collection
from auto_mas_core.devices import ManagedEmulatorDevice, ManagedEmulatorEntry


class LDPlayerDevice(ManagedEmulatorDevice):
    pass


class LDPlayerGame(ManagedEmulatorEntry):
    devices: ConfigCollection[LDPlayerDevice] = collection(LDPlayerDevice)  # type: ignore[assignment]  # pyright: ignore[reportIncompatibleVariableOverride]
