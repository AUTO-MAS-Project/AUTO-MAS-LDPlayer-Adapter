"""只有雷电确认删除或返回完整列表时，才同步设备记录。"""

import pytest
import pytest_asyncio
from auto_mas_core import TRIGGER_TICKET
from auto_mas_core.utils import ProcessResult, ProcessRunner

from ldplayer_adapter import backend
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
    monkeypatch.setattr(backend, "_INSTANCE_MUTATION_DELAY_SECONDS", 0)

    with pytest.raises(RuntimeError, match="仍然在列表中"):
        await control.delete_instance(selected, ticket=TRIGGER_TICKET)

    assert set(game.devices.keys()) == {kept, selected}

    console.removal_confirmed = True
    await control.delete_instance(selected, ticket=TRIGGER_TICKET)

    assert set(console.rows) == {0}
    assert set(game.devices.keys()) == {kept}
