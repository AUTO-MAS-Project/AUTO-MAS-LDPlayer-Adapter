"""手动添加和编辑都应定位同一份雷电安装的控制台。"""

from ldplayer_adapter.config import LDPlayerGame


def test_resolve_ldplayer_console(tmp_path, monkeypatch):
    root = tmp_path / "LDPlayer 14"
    root.mkdir()
    console = root / "ldconsole.exe"
    player = root / "dnplayer.exe"
    alternate = root / "dnconsole.exe"
    for file in (console, player, alternate):
        file.touch()

    monkeypatch.setenv("LD_TEST_ROOT", str(root))
    for path in (root, console, player, alternate, "$LD_TEST_ROOT/dnplayer.exe"):
        game = LDPlayerGame.model_validate({"info": {"path": str(path)}})
        assert game.info.path == console
    assert LDPlayerGame.Info(path="").path is None
    assert LDPlayerGame.Info(path=root / "missing.exe").path is None
