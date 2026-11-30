"""不完整的厂商列表不能用于判断实例已删除。"""

import pytest
from auto_mas_core.devices import EmulatorRuntimePolicy
from auto_mas_core.utils import ProcessResult, ProcessRunner
from ldplayer_adapter.driver import LDManager
from ldplayer_adapter.installation import InstallationConfig, InstallationInfo


@pytest.mark.asyncio
async def test_invalid_instance_aborts_full_enumeration(tmp_path, monkeypatch):
    executable = tmp_path / "ldconsole.exe"
    executable.touch()
    backend = LDManager(
        InstallationConfig(InstallationInfo(Path=executable, Type="ldplayer")),
        runtime_policy=EmulatorRuntimePolicy(
            silence_enabled=lambda: False,
            block_ads_enabled=lambda: False,
            resource_path=tmp_path,
        ),
    )

    async def run_process(*args, **kwargs):
        return ProcessResult(
            "0,kept,0,0,0,0,0,1280,720,240\n1,other,0,0,0,broken,0,1280,720,240", "", 0
        )

    monkeypatch.setattr(ProcessRunner, "run_process", run_process)
    with pytest.raises(ValueError, match="不完整列表"):
        await backend.getInfo(None)
