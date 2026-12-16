"""ADB 掉线可恢复，启动失败保留诊断。"""

import asyncio
from pathlib import Path

from auto_mas_core.utils import ProcessResult

from ldplayer_adapter import applaunch


def test_offline_device_recovers_with_default_cooldown(monkeypatch):
    failed = False
    recovered = False

    async def run_process(_program, *args, **_kwargs):
        nonlocal failed, recovered
        if args[0] == "disconnect":
            recovered = failed
            return ProcessResult("disconnected", "", 0)
        if args[0] == "connect":
            return ProcessResult("connected", "", 0)
        if recovered:
            return ProcessResult("1", "", 0)
        failed = True
        return ProcessResult("error: device offline", "", 1)

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.build_adb_runner(Path("adb.exe"), "127.0.0.1:16384")

    assert asyncio.run(runner("shell", "getprop", "sys.boot_completed")) == (0, "1")


def test_missing_android_command_is_not_retried(monkeypatch):
    calls = []

    async def run_process(_program, *args, **_kwargs):
        calls.append(args)
        return ProcessResult("sh: monkey: not found", "", 127)

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    runner = applaunch.build_adb_runner(Path("adb.exe"), "127.0.0.1:16384")

    result = asyncio.run(runner("shell", "monkey", "-p", "com.example.game", "1"))

    assert result == (127, "sh: monkey: not found")
    assert len(calls) == 1


def test_boot_timeout_reports_the_missing_adb_executable(monkeypatch):
    async def run_process(*_args, **_kwargs):
        raise FileNotFoundError("adb executable is missing")

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    cli = applaunch.LDPlayerCli(Path("ldconsole.exe"), timeout=0)

    result = asyncio.run(
        applaunch.launch_app(
            cli, "0", Path("adb.exe"), "emulator-5554", "com.example.game"
        )
    )

    assert not result.ok
    assert result.reason == "boot-timeout"
    assert "adb executable is missing" in result.detail


def test_launch_requires_foreground_even_when_console_accepts_command(monkeypatch):
    """控制台命令成功后仍须确认前台，重复调用时跳过已在前台的应用。"""
    package = "com.example.game"
    foreground = False
    launches = []

    async def run_process(_program, *args, **_kwargs):
        if args[0] == "runapp":
            launches.append(args)
            return ProcessResult("", "", 0)
        command = args[3]
        if command == "getprop":
            return ProcessResult("1", "", 0)
        if command == "pm":
            return ProcessResult("package:/data/app/game.apk", "", 0)
        if command == "dumpsys" and foreground:
            return ProcessResult(f"mResumedActivity: {package}/.Main", "", 0)
        return ProcessResult("", "", 1)

    monkeypatch.setattr(applaunch.ProcessRunner, "run_process", run_process)
    cli = applaunch.LDPlayerCli(Path("ldconsole.exe"), timeout=0)

    async def launch():
        return await applaunch.launch_app(
            cli, "1", Path("adb.exe"), "emulator-5556", package
        )

    assert asyncio.run(launch()).reason == "launch-timeout"
    foreground = True
    assert asyncio.run(launch()).reason == "already-running"
    assert launches == [("runapp", "--index", "1", "--packagename", package)]
