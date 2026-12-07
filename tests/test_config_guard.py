"""本轮分辨率在打开已运行实例时保留，退订后还原用户设置。"""

import json

import pytest
from auto_mas_core import DeviceStatus, EmulatorExpect
from auto_mas_core.devices import DeviceInfo

from ldplayer_adapter.backend import LDPlayer14Manager
from ldplayer_adapter.config import LDPlayerDevice, LDPlayerGame
from ldplayer_adapter.control import Control


@pytest.mark.asyncio
async def test_open_keeps_task_resolution_until_release(tmp_path, monkeypatch):
    executable = tmp_path / "ldconsole.exe"
    executable.touch()
    path = tmp_path / "vms" / "config" / "leidian0.config"
    path.parent.mkdir(parents=True)
    resolution_key = "advancedSettings.resolution"
    original = {
        resolution_key: {"width": 1920, "height": 1080},
        "basicSettings.fps": 60,
    }
    path.write_text(json.dumps(original), encoding="utf-8")

    async def online(*args):
        return DeviceStatus.ONLINE

    async def list_devices(*args):
        return {"0": DeviceInfo("fixture", DeviceStatus.ONLINE, "127.0.0.1:5555")}

    monkeypatch.setattr(LDPlayer14Manager, "getStatus", online)
    monkeypatch.setattr(LDPlayer14Manager, "getInfo", list_devices)
    game = LDPlayerGame.build(info={"path": str(executable), "config_guard": True})
    await game.activate()
    device = game.devices.add(LDPlayerDevice, payload={"info": {"index": "0"}})
    await game.devices.commit()
    game.info.baselines = {str(device): original[resolution_key]}
    await game.commit()

    control = Control(config=game)
    ticket = await game.lock_s(cascade=False)
    try:
        handle = await control.subscribe_device(
            ticket, device, "test run", EmulatorExpect(1280, 720)
        )
        try:
            await handle.open()
            assert json.loads(path.read_text(encoding="utf-8")) == {
                **original,
                resolution_key: {"width": 1280, "height": 720},
            }
        finally:
            await handle.release()
    finally:
        await game.unlock(ticket)

    assert json.loads(path.read_text(encoding="utf-8")) == original
