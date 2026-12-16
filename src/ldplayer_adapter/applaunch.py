#   AUTO-MAS: A Multi-Script, Multi-Config Management and Automation Software
#   Copyright © 2025-2026 AUTO-MAS Team

#   This file is part of AUTO-MAS.

#   AUTO-MAS is free software: you can redistribute it and/or modify
#   it under the terms of the GNU Affero General Public License as
#   published by the Free Software Foundation, either version 3 of
#   the License, or (at your option) any later version.

#   AUTO-MAS is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty
#   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
#   the GNU Affero General Public License for more details.

#   You should have received a copy of the GNU Affero General Public License
#   along with AUTO-MAS. If not, see <https://www.gnu.org/licenses/>.

#   Contact: DLmaster_361@163.com

"""雷电实例在线后单独启动应用。已运行的实例会忽略 launch 的包名参数。

部分镜像没有 monkey，am start 又依赖解析出的组件名。并行发送可用的启动命令，
最终以应用进入前台为准，避免把控制台接受命令当作启动成功。
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from auto_mas_core.utils import ProcessRunner, get_logger

from .cli import LDPlayerCli

logger = get_logger("雷电应用启动")

#: 单条 adb 命令的超时。dumpsys / pm 都是设备本地查询, 卡住基本只会是 adb 自己没起来。
_ADB_TIMEOUT = 20.0

#: 连接失效后，断开旧连接和重新连接分别使用此超时。
_ADB_CONNECT_TIMEOUT = 20.0

#: 轮询间隔。等的是「开机完成」和「应用到前台」, 秒级足够。
_POLL_SECONDS = 1.0

#: 等 Android 起完的上限。``MaxWaitTime`` 默认 300 秒、可以设到 9999, 那是留给
#: 「模拟器进程起没起来」的; 实例报在线之后系统 boot 通常几十秒内完成, 真等不到多半是
#: adb 根本连不上, 再按用户设的上限死等只会白白拖住整条代理流程。
_BOOT_TIMEOUT_CAP = 120.0

#: 等应用进前台的上限。理由同上, Activity 恢复是秒级的事。
_LAUNCH_TIMEOUT_CAP = 45.0

#: 界面上「打开游戏中心」一次点击最多等多久。实测两家都是 1 秒内到前台; 等这么久还没到,
#: 多半是商店被禁用了（此时 ``pm path`` 仍有路径, 三路启动都不会报错, 只会等到超时）。
_STORE_LAUNCH_TIMEOUT = 10.0

#: adb 输出里表示「这条连接已经不可用」的几种写法, 见到就要重连而不是继续等。
#: 实测两台 MuMu 共用 5037 时: 一个版本的 adb 会把另一个版本的 server 顶掉,
#: server 里留着的旧条目让 ``connect`` 直接回成功, 之后每条命令都报 offline。
#:
#: 只认 adb 自己的连接错误, **不能用裸 ``not found``**: 雷电 14 的镜像里没有
#: ``monkey``, 正常连着的设备执行它只会打出 ``/system/bin/sh: monkey: not found``,
#: 按裸串判就会把一条好连接断开重连、还把命令重复执行一次。
_STALE_CONNECTION_PATTERNS = (
    re.compile(r"device offline"),
    # 掉线时 adb 打的是 ``device '127.0.0.1:16384' not found``——中间插了地址,
    # 写成 ``device not found`` 一条都匹配不上, 实测就是这样漏判的。
    re.compile(r"device '[^']*' not found"),
    re.compile(r"device not found"),
    re.compile(r"cannot connect"),
    re.compile(r"failed to connect"),
    re.compile(r"connection refused"),
    re.compile(r"no devices"),
)

#: 两次重连之间的最小间隔。等开机是每秒轮询, 不加限制会把 disconnect/connect 刷成
#: 每秒一轮, 反而搅乱同一台机器上其它实例的连接。
_RECONNECT_COOLDOWN = 5.0

#: ``dumpsys activity activities`` 里表示「这个 Activity 正在前台」的几种写法。
#: 不同 Android 版本用词不一样, 全都要认——只认一种会在某些镜像上永远判成没起来。
_FOREGROUND_MARKERS = (
    "topResumedActivity=",
    "ResumedActivity:",
    "mResumedActivity:",
    "mCurrentFocus=",
)

#: 结果的原因码。调用方只需要 ``ok``, 日志和排查要看这个。
#: ``already-running`` 本来就在前台；``resumed`` 进程本来就在、只是在后台，这次切回了前台；
#: ``launched`` 进程原本不在，这次是冷启动。三者都是成功（``ok`` 为真）。
LaunchReason = Literal[
    "already-running",
    "resumed",
    "launched",
    "not-installed",
    "no-adb",
    "boot-timeout",
    "launch-timeout",
]

#: 执行一条 adb 命令的回调: ``await run(*args, timeout=...) -> (返回码, 合并输出)``。
#: 约定**永不抛异常**——执行不了就返回一个非 0 返回码, 让上层照常走超时逻辑。
AdbRunner = Callable[..., Awaitable[tuple[int, str]]]


@dataclass(frozen=True)
class AppLaunchResult:
    """一次「把应用拉起来」的结果。"""

    ok: bool
    """应用是否已经在前台。"""

    reason: LaunchReason
    """走到哪一步结束的。"""

    detail: str = ""
    """给日志看的补充信息, 通常是最后一条 adb 命令的输出。"""


# ---- 纯解析 ---------------------------------------------------------------


def is_package_foreground(dumpsys_output: str, package_name: str) -> bool:
    """从 ``dumpsys activity activities`` 的输出里判断某个包是否在前台。

    判据是同一行里既出现 ``<包名>/``, 又出现任意一个前台标记——只匹配包名会把
    「最近任务里有它」也算成在前台。
    """
    component_prefix = f"{package_name}/"
    return any(
        component_prefix in line
        and any(marker in line for marker in _FOREGROUND_MARKERS)
        for line in (dumpsys_output or "").splitlines()
    )


def is_package_missing(pm_path_output: str) -> bool:
    """缺包与掉线都可能返回 1，只有 pm path 输出为空时才能判断缺包。"""
    return not (pm_path_output or "").strip()


def is_package_present(pm_path_output: str) -> bool:
    """只认 package: 行，避免把掉线时的错误信息当作已安装的证据。"""
    return any(
        line.strip().startswith("package:")
        for line in (pm_path_output or "").splitlines()
    )


def is_stale_connection(output: str) -> bool:
    """从 adb 输出判断这条连接是否已经不可用（要重连, 而不是继续等）。

    ``device offline`` 和 ``device '...' not found`` 都不代表安卓没起来: 前者是 server
    里留着的旧连接, 后者是地址对不上。两种都只能靠重新 ``connect`` 恢复,
    靠「再多等几秒」永远等不到。
    """
    text = (output or "").lower()
    return any(pattern.search(text) for pattern in _STALE_CONNECTION_PATTERNS)


def describe_adb_failure(output: str) -> str:
    """把「等不到开机完成」的最后一手 adb 输出翻译成能照做的提示。

    连接过期时重试多少次都没用: 同一台机器上两个模拟器各自带一个 adb, 后启动的会把
    5037 的 server 顶掉, 顶掉之后旧连接记录就成了僵尸——``connect`` 回成功, 每条命令
    却都报 offline。这不是「安卓起得慢」, 提示里直接说清该动什么。
    """
    if not is_stale_connection(output):
        return ""
    return (
        "。adb 连接已失效且重连无效, 通常是同一台机器上另一个模拟器带的 adb 顶掉了"
        " 5037 的 server, 请先关掉其它模拟器再重试, 或在模拟器设置里换一个端口"
    )


def is_process_running(pidof_output: str) -> bool:
    """从 ``pidof <包名>`` 的输出里判断这个包的主进程是否活着。

    只认数字 pid：没跑时 ``pidof`` 输出为空（返回码 1），设备掉线时是一句 adb 报错，
    两者都不算活着。``pidof`` 按进程名精确匹配，``包名:push`` 这类子进程不算。
    """
    return any(token.isdigit() for token in (pidof_output or "").split())


def parse_launch_component(resolve_output: str, package_name: str) -> str | None:
    """从 ``cmd package resolve-activity --brief <包名>`` 的输出里取启动组件。

    ``--brief`` 会在最后一行给出 ``包名/Activity``, 前面还可能有一行
    ``priority=... isDefault=true``。取不到返回 ``None``, **不猜组件名**。
    """
    component_prefix = f"{package_name}/"
    for line in reversed((resolve_output or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith(component_prefix):
            return stripped
    return None


# ---- adb 执行器 -----------------------------------------------------------


def build_adb_runner(adb_path: Path | None, adb_address: str) -> AdbRunner:
    """仅在发现连接失效时断开重试，避免清除正常连接上的 adb forward。

    TCP 地址需要主动重连，原生序列号由 adb server 重新发现。命令异常转换为
    返回码和诊断文本，交给上层轮询处理。
    """
    program: Path | str = adb_path if adb_path is not None else "adb"
    tcp_address = ":" in adb_address
    failed_once = False
    reconnect_lock = asyncio.Lock()
    last_reconnect = float("-inf")

    async def reconnect() -> None:
        """断开后重连。僵尸连接只有先 ``disconnect`` 才能清掉, 连不上照旧吞掉。"""
        nonlocal last_reconnect
        async with reconnect_lock:
            now = time.monotonic()
            if now - last_reconnect < _RECONNECT_COOLDOWN:
                return
            last_reconnect = now
            with suppress(Exception):
                await ProcessRunner.run_process(
                    program,
                    "disconnect",
                    adb_address,
                    timeout=_ADB_CONNECT_TIMEOUT,
                    if_merge_std=True,
                )
                if tcp_address:
                    await ProcessRunner.run_process(
                        program,
                        "connect",
                        adb_address,
                        timeout=_ADB_CONNECT_TIMEOUT,
                        if_merge_std=True,
                    )

    async def run(*args: str, timeout: float = _ADB_TIMEOUT) -> tuple[int, str]:
        nonlocal failed_once
        for retried in (False, True):
            try:
                result = await ProcessRunner.run_process(
                    program,
                    "-s",
                    adb_address,
                    *args,
                    timeout=timeout,
                    if_merge_std=True,
                )
            except Exception as e:  # noqa: BLE001 - 见 docstring: 转成返回码, 不抛
                # 只记第一次: adb 路径失效这类连子进程都没起来的失败没有别的日志可查,
                # 而这里是每秒轮询, 全记会把日志刷满
                if not failed_once:
                    failed_once = True
                    logger.warning(f"adb 命令执行失败，期间不再重复记录: {e}")
                return -1, str(e)
            if not retried and is_stale_connection(result.stdout):
                # 连接已失效: 重建一次再试; 还是不行就把这次的输出原样交给上层
                await reconnect()
                continue
            return result.returncode, result.stdout.strip()
        return -1, ""

    return run


# ---- 编排 -----------------------------------------------------------------


async def _wait_boot_completed(run_adb: AdbRunner, deadline: float) -> tuple[bool, str]:
    """等 Android 起完, 返回 (是否起完, 最后一次 adb 的「返回码 输出」)。

    模拟器进程在线不等于系统可用: 各家原生 ``launch`` 一返回就报在线, 此时 adb 常常
    还连不上。这里等 ``sys.boot_completed`` 变成 ``1``, 顺带把「adb 通了没」一起等了。

    超时要把最后一次 adb 返回带出去: 「系统还没起完」和「adb 命令根本执行不了」
    (路径失效之类) 都会走到这里, 只报一句超时分不出是哪种。
    """
    while True:
        code, output = await run_adb("shell", "getprop", "sys.boot_completed")
        if code == 0 and output.strip() == "1":
            return True, f"{code} {output.strip()}"
        if time.monotonic() >= deadline:
            return False, f"{code} {output.strip()}"
        await asyncio.sleep(_POLL_SECONDS)


async def _wait_foreground(
    run_adb: AdbRunner, package_name: str, deadline: float
) -> tuple[bool, str]:
    """轮询到应用出现在前台为止, 返回 (是否到前台, 最后一次输出)。"""
    output = ""
    while True:
        code, output = await run_adb("shell", "dumpsys", "activity", "activities")
        if code == 0 and is_package_foreground(output, package_name):
            return True, output
        if time.monotonic() >= deadline:
            return False, output
        await asyncio.sleep(_POLL_SECONDS)


async def launch_app(
    cli: LDPlayerCli,
    index: str,
    adb_path: Path | None,
    address: str | None,
    package_name: str,
    *,
    store: bool = False,
) -> AppLaunchResult:
    if not address:
        return AppLaunchResult(False, "no-adb")
    run_adb = build_adb_runner(adb_path, address)
    boot_timeout = min(cli.timeout, _BOOT_TIMEOUT_CAP)
    launch_timeout = (
        _STORE_LAUNCH_TIMEOUT if store else min(cli.timeout, _LAUNCH_TIMEOUT_CAP)
    )
    prefix = f"雷电实例 #{index} "

    booted, boot_detail = await _wait_boot_completed(
        run_adb, time.monotonic() + boot_timeout
    )
    if not booted:
        hint = describe_adb_failure(boot_detail)
        logger.warning(
            f"{prefix}等待系统启动完成超时，跳过启动 {package_name}"
            f"（最后一次 adb 返回: {boot_detail}）{hint}"
        )
        return AppLaunchResult(False, "boot-timeout", f"{boot_detail}{hint}")

    # 没装就别白试一轮 monkey 再等一轮前台，直接给出能照做的结论。
    # 判据见 is_package_missing：只认「输出为空」，返回码分不开没装和掉线。
    _, output = await run_adb("shell", "pm", "path", package_name)
    if is_package_missing(output):
        logger.warning(f"{prefix}未安装 {package_name}，不再尝试启动")
        return AppLaunchResult(False, "not-installed")

    code, output = await run_adb("shell", "dumpsys", "activity", "activities")
    if code == 0 and is_package_foreground(output, package_name):
        logger.info(f"{prefix}{package_name} 已在前台，无需启动")
        return AppLaunchResult(True, "already-running")

    # 进程活着只是在后台（比如按过 Home）：下面同样发拉起命令，Android 只是把已有任务
    # 提回前台，不是冷启动。调用方要分清两者（冷启动还在加载，切回前台的早就加载完了）。
    _, pids = await run_adb("shell", "pidof", package_name)
    was_running = is_process_running(pids)

    # am start 要组件名，先问一次；问不到就少发这一路，不猜组件名
    _, resolved = await run_adb(
        "shell", "cmd", "package", "resolve-activity", "--brief", package_name
    )
    component = parse_launch_component(resolved, package_name)

    attempts: list[Awaitable[object]] = [
        cli.run("runapp", "--index", index, "--packagename", package_name),
        run_adb(
            "shell",
            "monkey",
            "-p",
            package_name,
            "-c",
            "android.intent.category.LAUNCHER",
            "1",
        ),
    ]
    if component is not None:
        attempts.append(run_adb("shell", "am", "start", "-n", component))

    logger.info(
        f"{prefix}模拟器已就绪，{len(attempts)} 路并发"
        f"{'切回' if was_running else '启动'} {package_name}"
        f"{'（进程已在后台）' if was_running else ''}"
        f"{'' if component else '（解析不出启动组件，跳过 am start）'}"
    )
    # 一起发再统一等：三条都是同一个 LAUNCHER 意图，Android 会归并成一个任务
    await asyncio.gather(*attempts, return_exceptions=True)

    arrived, detail = await _wait_foreground(
        run_adb, package_name, time.monotonic() + launch_timeout
    )
    if arrived:
        if was_running:
            logger.info(f"{prefix}{package_name} 已切回前台")
            return AppLaunchResult(True, "resumed")
        logger.info(f"{prefix}{package_name} 已启动")
        return AppLaunchResult(True, "launched")

    logger.warning(f"{prefix}启动 {package_name} 超时，应用未进入前台")
    return AppLaunchResult(False, "launch-timeout", detail)
