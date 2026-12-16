"""本轮分辨率在打开已运行实例时保留，退订后还原用户设置。"""

import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from auto_mas_core import (
    TRIGGER_TICKET,
    BackgroundTaskGroup,
    Config,
    ConfigCollection,
    DeviceStatus,
    EmulatorExpect,
)
from auto_mas_core.devices import DeviceInfo
from auto_mas_core.host import utils
from auto_mas_core.host.core import GameManager
from auto_mas_core.utils import ProcessResult, ProcessRunner

from ldplayer_adapter import driver, process, vbox
from ldplayer_adapter.cli import LDPlayerCli
from ldplayer_adapter.config import LDPlayerDevice, LDPlayerGame
from ldplayer_adapter.control import Control
from ldplayer_adapter.driver import LDPlayerDriver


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
        "basicSettings.autoRotate": True,
    }
    path.write_text(json.dumps(original), encoding="utf-8")

    async def online(*args):
        return DeviceStatus.ONLINE

    async def list_devices(*args):
        return {"0": DeviceInfo("fixture", DeviceStatus.ONLINE, "127.0.0.1:5555")}

    monkeypatch.setattr(vbox, "ensure_runtime", AsyncMock())
    monkeypatch.setattr(vbox, "vm_missing", AsyncMock(return_value=False))
    monkeypatch.setattr(
        LDPlayerCli, "run", AsyncMock(return_value=ProcessResult("", "", 0))
    )
    monkeypatch.setattr(LDPlayerCli, "status", online)
    monkeypatch.setattr(LDPlayerDriver, "get_info", list_devices)
    games = ConfigCollection.build([LDPlayerGame])
    monkeypatch.setattr(Config, "GameConfig", games)
    await games.activate()
    game_uid = games.add(
        LDPlayerGame, payload={"info": {"path": str(executable), "config_guard": True}}
    )
    await games.commit()
    game = games[game_uid]
    device = game.devices.add(LDPlayerDevice, payload={"info": {"index": "0"}})
    await game.devices.commit()
    game.info.baselines = {str(device): original[resolution_key]}
    await game.commit()

    GameManager.create_control(config=game, control_class=Control)
    control, ticket = await GameManager.subscribe(game.uid, subscriber_id=uuid4())
    try:
        handle = await control.subscribe_device(
            ticket, device, "test run", EmulatorExpect(1280, 720, auto_rotate=False)
        )
        try:
            await handle.open()
            assert json.loads(path.read_text(encoding="utf-8")) == {
                **original,
                "basicSettings.autoRotate": False,
                resolution_key: {"width": 1280, "height": 720},
            }
        finally:
            await handle.release()
    finally:
        await GameManager.unsubscribe(ticket)

    assert json.loads(path.read_text(encoding="utf-8")) == original


@pytest.mark.asyncio
async def test_manual_open_stays_visible_and_only_task_launch_mutes(
    tmp_path, monkeypatch
):
    """全局静默开启时，手动启动不隐藏、不静音，托管启动在停用时还原声音。"""
    executable = tmp_path / "ldconsole.exe"
    executable.touch()
    games = ConfigCollection.build([LDPlayerGame])
    monkeypatch.setattr(Config, "GameConfig", games)
    monkeypatch.setattr(Config.setting.Function, "IfSilence", True)
    monkeypatch.setattr(Config.setting.Function, "IfBlockAd", False)
    await games.activate()
    uid = games.add(LDPlayerGame, payload={"info": {"path": str(executable)}})
    await games.commit()
    game = games[uid]
    GameManager.create_control(config=game, control_class=Control)
    control = game._control
    group = BackgroundTaskGroup(
        Mock(),
        "test-ld",
        max_running=3,
        max_retained=3,
        execution_timeout=None,
        result_ttl=30,
    )
    control.background_tasks = group
    online = False

    async def console(_program, command, *args, **kwargs):
        nonlocal online
        if command == "list2":
            return ProcessResult(
                f"0,雷电,123,0,{int(online)},10,11,1280,720,240", "", 0
            )
        if command == "launch":
            online = True
        elif command == "quit":
            online = False
        else:
            assert command == "globalsetting"
        return ProcessResult("", "", 0)

    window = Mock()
    window.is_window.return_value = True
    window.is_visible.return_value = True
    audio = Mock(
        mute_once=AsyncMock(return_value={10: False, 11: True}),
        restore_processes=AsyncMock(),
    )
    monkeypatch.setattr(driver, "IS_WINDOWS", True)
    monkeypatch.setattr(process, "platform_window", window)
    monkeypatch.setitem(vars(utils), "audio", audio)
    monkeypatch.setattr(ProcessRunner, "run_process", console)
    monkeypatch.setattr(vbox, "ensure_runtime", AsyncMock())
    monkeypatch.setattr(vbox, "live_vm_pids", lambda: [11])
    await control.refresh()
    device = game.devices["0"].uid
    await control.open(device, ticket=TRIGGER_TICKET)
    window.hide_window.assert_not_called()
    audio.mute_once.assert_not_called()

    _, ticket = await GameManager.subscribe(uid, subscriber_id=uuid4())
    try:
        handle = await control.subscribe_device(ticket, device, "test run", None)
        try:
            # 托管接手已打开的实例时也应保留用户窗口。
            await handle.open()
            window.hide_window.assert_not_called()
            audio.mute_once.assert_not_called()
            await handle.close()
            await handle.open()
            assert await group.drain(timeout=1)
            window.hide_window.assert_called_with(123)
            audio.mute_once.assert_awaited_once()
        finally:
            await handle.release()
    finally:
        await GameManager.unsubscribe(ticket)
        await control.close_resources()
    audio.restore_processes.assert_awaited_once_with({10: False, 11: True})
