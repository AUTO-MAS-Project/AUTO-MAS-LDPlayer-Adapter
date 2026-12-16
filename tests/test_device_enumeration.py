"""雷电设备枚举、身份保持、静默启动与 ADB 地址归属。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from auto_mas_core import TRIGGER_TICKET
from auto_mas_core.devices import DeviceInfo, DeviceStatus
from auto_mas_core.services import BackgroundTaskManager
from auto_mas_core.utils import ProcessResult, ProcessRunner

from ldplayer_adapter import cli, driver
from ldplayer_adapter.applaunch import AppLaunchResult
from ldplayer_adapter.config import LDPlayerGame
from ldplayer_adapter.control import Control


class Console:
    def __init__(self):
        self.rows: dict[int | str, str] = {0: "已保留", 1: "待操作"}
        self.removal_confirmed = False

    async def run(self, _program, command, *args, **kwargs):
        if command == "remove":
            flag, index = args
            assert flag == "--index"
            if self.removal_confirmed:
                self.rows.pop(int(index))
            return ProcessResult("", "", 0)
        if command == "list2":
            return ProcessResult(
                "\n".join(
                    f"{index},{name},0,0,0,-1,-1,1280,720,240"
                    for index, name in self.rows.items()
                ),
                "",
                0,
            )
        pytest.fail(f"意外的雷电命令 {command}")


@pytest_asyncio.fixture
async def adapter(tmp_path, monkeypatch):
    executable = tmp_path / "ldconsole.exe"
    executable.touch()
    game = LDPlayerGame.build(info={"path": str(executable)})
    await game.activate()
    console = Console()
    monkeypatch.setattr(ProcessRunner, "run_process", console.run)
    control = Control(config=game)
    await control.refresh()
    return game, control, console


@pytest_asyncio.fixture
async def silent_driver(adapter, monkeypatch):
    _, control, _ = adapter
    ld = control.driver
    monkeypatch.setattr(driver, "IS_WINDOWS", True)
    ld.group = BackgroundTaskManager.register_group(
        "test-ld-launch", max_running=2, max_retained=2
    )
    try:
        yield ld
    finally:
        await BackgroundTaskManager.unregister_group(ld.group, timeout=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True], ids=["manual-start", "recovery"])
async def test_silent_takeover_only_hides_and_mutes_its_own_launch(
    silent_driver, monkeypatch, recover
):
    """手动启动只等上线；若确认虚拟机故障，自愈重新启动才进入静默。"""
    ld = silent_driver
    state = 2
    actions = []

    async def run(command, *args):
        nonlocal state
        if command == "list2":
            await asyncio.sleep(0)
            row = f"1,雷电,0,0,{state},10,11,1280,720,240"
            if state == 2:
                state = 1
            return ProcessResult(row, "", 0)
        if command == "launch":
            assert state == 0
            actions.append("launch")
            state = 1
        return ProcessResult("", "", 0)

    async def repair(*args):
        nonlocal state
        actions.append("recover")
        state = 0

    async def hide(index):
        actions.append("hide")
        await asyncio.Event().wait()

    def mute(record):
        actions.append("mute")

    monkeypatch.setattr(driver.vbox, "ensure_runtime", AsyncMock())
    monkeypatch.setattr(
        driver.vbox, "vm_missing", AsyncMock(side_effect=[recover, False])
    )
    monkeypatch.setattr(driver.vbox, "recover", repair)
    monkeypatch.setattr(ld.cli, "run", run)
    monkeypatch.setattr(ld.windows, "keep_hidden", hide)
    monkeypatch.setattr(driver.LaunchAudio, "start", mute)
    await ld.open("1", None, silent=True, block_ads=False)
    assert actions == (["recover", "launch", "hide", "mute"] if recover else [])
    assert await ld.group.drain(1)


@pytest.mark.asyncio
async def test_popup_query_timeout_does_not_block_game_launch(
    silent_driver, monkeypatch
):
    """实例已通过启动和归属检查，接管弹窗超时仍应启动游戏。"""
    ld = silent_driver
    info = DeviceInfo("雷电", DeviceStatus.ONLINE, "emulator-5556")
    monkeypatch.setattr(
        ld, "_boot_with_recovery", AsyncMock(return_value=(info, False))
    )
    monkeypatch.setattr(ld.cli, "run", AsyncMock(return_value=ProcessResult("", "", 0)))
    monkeypatch.setattr(ld.cli, "instance", AsyncMock(side_effect=TimeoutError))
    launch = AsyncMock(return_value=AppLaunchResult(True, "launched"))
    monkeypatch.setattr(driver, "launch_app", launch)
    result = await ld.open("1", "com.example.game", silent=True, block_ads=False)
    assert result.app_launch == "launched"


@pytest.mark.asyncio
async def test_incomplete_refresh_keeps_existing_instances(adapter):
    game, control, console = adapter
    selected = game.devices["1"].uid
    original = await game.devices.to_dict()
    console.rows = {0: "新名称", "bad-index": "无效实例"}

    with pytest.raises(ValueError, match="不完整列表"):
        await control.refresh()

    assert await game.devices.to_dict() == original

    console.rows = {0: "新名称"}
    await control.refresh()
    assert selected not in game.devices
    assert game.devices["0"].info.name == "新名称"

    console.rows[1] = "重新创建的实例"
    await control.refresh()
    assert game.devices[selected].info.name == "重新创建的实例"


@pytest.mark.asyncio
async def test_remove_waits_for_vendor_to_confirm_selected_instance_is_gone(
    adapter, monkeypatch
):
    game, control, console = adapter
    kept = game.devices["0"].uid
    selected = game.devices["1"].uid
    monkeypatch.setattr(cli, "_INSTANCE_MUTATION_DELAY_SECONDS", 0)

    with pytest.raises(RuntimeError, match="仍然在列表中"):
        await control.delete_instance(selected, ticket=TRIGGER_TICKET)

    assert set(game.devices.keys()) == {kept, selected}

    console.removal_confirmed = True
    await control.delete_instance(selected, ticket=TRIGGER_TICKET)

    assert set(console.rows) == {0}
    assert set(game.devices.keys()) == {kept}


@pytest.mark.asyncio
async def test_refresh_keeps_identity_in_numeric_index_order(adapter):
    game, control, console = adapter
    kept = game.devices["1"].uid
    console.rows = {10: "十", 2: "二", 1: "一"}
    await control.refresh()

    assert [d.info.index for d in game.devices.values()] == ["1", "2", "10"]
    assert game.devices["1"].uid == kept


@pytest.mark.asyncio
async def test_online_instance_never_claims_another_emulators_adb(
    tmp_path, monkeypatch
):
    """MuMu 占用雷电 0 号的回环端口时保留在线状态，但不返回指向 MuMu 的地址。"""
    executable = tmp_path / "ldconsole.exe"
    executable.touch()
    (tmp_path / "adb.exe").touch()

    async def run(_program, command, *args, **kwargs):
        if command == "list2":
            return ProcessResult("0,雷电,0,0,1,10,11,1280,720,240", "", 0)
        if command == "devices":
            return ProcessResult("emulator-5554\tdevice", "", 0)
        if command == "-s" and args == (
            "emulator-5554",
            "shell",
            "pm",
            "path",
            "com.mumu.store",
        ):
            return ProcessResult("package:/data/app/store.apk", "", 0)
        pytest.fail(f"意外的命令 {command} {args}")

    monkeypatch.setattr(ProcessRunner, "run_process", run)
    game = LDPlayerGame.build(info={"path": str(executable)})
    await game.activate()
    control = Control(config=game)
    await control.refresh()
    device = game.devices["0"]
    assert device.info.status == DeviceStatus.ONLINE
    assert not device.info.adb_address
    assert not (await control.device_info(device.uid)).adb_address
