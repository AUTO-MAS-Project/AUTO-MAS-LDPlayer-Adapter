"""雷电静默启动、音频还原和主窗口所属弹窗管理。"""

import asyncio
import time
from dataclasses import dataclass, field

from auto_mas_core import BackgroundTaskGroup, BackgroundTaskHandle
from auto_mas_core.utils import IS_WINDOWS, get_logger
from auto_mas_core.utils import window as platform_window

from .cli import LDPlayerCli

logger = get_logger("雷电窗口")
_EARLY_HIDE_INTERVAL = 0.1
_OWNED_POPUP_INTERVAL = 0.5


@dataclass
class LaunchAudio:
    """仅跟随本次启动的进程，记录已静音的会话以便关闭或卸载时还原。"""

    group: BackgroundTaskGroup
    pending: set[int]
    states: dict[int, bool] = field(default_factory=dict)
    task: BackgroundTaskHandle[None] | None = None
    timer: asyncio.TimerHandle | None = None
    deadline: float = field(default_factory=lambda: time.monotonic() + 600)

    def start(self) -> None:
        # 等待首次发声期间不占用插件后台名额，也不阻塞宿主重载预检。
        if self.group.closing:
            return
        if time.monotonic() >= self.deadline:
            logger.warning(f"等待模拟器音频会话超时：{sorted(self.pending)}")
            return
        self.task = self.group.spawn(self._mute, retain_result=False)
        if self.task is None:
            self.timer = asyncio.get_running_loop().call_later(5, self.start)

    async def _mute(self) -> None:
        try:
            from auto_mas_core.host.utils import audio
        except ImportError:
            logger.warning("音频静音组件不可用，跳过静音")
            return

        # 音频枚举在线程里执行。即使宿主取消本次检查，也要收回已经修改的原值。
        async with asyncio.TaskGroup() as group:
            sample = group.create_task(audio.mute_once(self.pending))
            try:
                self.states.update(await asyncio.shield(sample))
            except asyncio.CancelledError:
                self.states.update(await sample)
                raise
        self.pending.difference_update(self.states)
        if self.pending:
            self.timer = asyncio.get_running_loop().call_later(5, self.start)

    async def restore(self) -> None:
        if self.task is not None:
            await self.task.wait_done()
        if self.timer is not None:
            self.timer.cancel()
        if self.states:
            from auto_mas_core.host.utils import audio

            await audio.restore_processes(self.states)


class Windows:
    """只跟踪本安装隐藏过的弹窗，显示主窗口或卸载插件时还原。"""

    def __init__(self, cli: LDPlayerCli):
        self.cli = cli
        self._popup_guards: dict[int, asyncio.TimerHandle] = {}
        self._hidden_popups: dict[int, set[int]] = {}

    def stop(self) -> None:
        for owner in tuple(self._popup_guards):
            self.show_popups(owner)
        for owner in tuple(self._hidden_popups):
            self.show_popups(owner)

    def show_popups(self, owner: int) -> None:
        timer = self._popup_guards.pop(owner, None)
        if timer:
            timer.cancel()
        try:
            self._restore_owned_popups(owner)
        except Exception as error:  # noqa: BLE001 - 单个已关闭的弹窗不影响其余实例
            logger.warning(f"还原雷电弹窗失败: {error}")

    def guard_popups(self, idx: str, owner: int) -> None:
        if owner <= 0 or owner in self._popup_guards:
            return
        if not platform_window.is_window(owner):
            self._hidden_popups.pop(owner, None)
            return
        if platform_window.is_visible(owner):
            self.show_popups(owner)
            return
        try:
            self._hide_owned_popups(idx, owner)
        except Exception as error:  # noqa: BLE001 - 单次枚举失败下轮再试
            logger.debug(f"隐藏雷电弹窗失败: {error}")
        # 枚举只读窗口句柄，不让长时间隐藏的实例持续占用插件后台名额。
        self._popup_guards[owner] = asyncio.get_running_loop().call_later(
            _OWNED_POPUP_INTERVAL, self._poll, idx, owner
        )

    def _poll(self, idx: str, owner: int) -> None:
        self._popup_guards.pop(owner, None)
        self.guard_popups(idx, owner)

    async def keep_hidden(self, idx: str) -> None:
        """冷启动期间主窗口会反复显示，直到启动流程结束。"""
        hwnd = 0
        hidden = warned = False
        while True:
            if hwnd <= 0 or not platform_window.is_window(hwnd):
                try:
                    hwnd = (await self.cli.instance(idx)).top_hwnd
                except Exception:  # noqa: BLE001 - 读不到就下一轮再读, 不影响启动
                    hwnd = 0
            if hwnd > 0 and platform_window.is_visible(hwnd):
                try:
                    platform_window.hide_window(hwnd)
                except Exception as e:  # noqa: BLE001 - 同上
                    if not warned:
                        logger.warning(f"静默模式隐藏雷电实例 {idx} 窗口失败: {e}")
                        warned = True
                else:
                    if not hidden:
                        logger.info(f"静默模式: 雷电实例 {idx} 的窗口已在启动途中隐藏")
                        hidden = True
            if hwnd > 0 and not platform_window.is_visible(hwnd):
                self.guard_popups(idx, hwnd)
            await asyncio.sleep(_EARLY_HIDE_INTERVAL)

    def _hide_owned_popups(self, idx: str, owner: int) -> None:
        """藏起 ``owner`` 名下正显示着的弹窗，记下来等主窗口显示时还原。

        异步隐藏要等 dnplayer 处理完消息才生效，它卡着的时候下一轮还会看到同一个窗口，
        所以日志只在第一次藏它时记。
        """
        hidden = self._hidden_popups.setdefault(owner, set())
        for hwnd in platform_window.visible_owned_windows(owner):
            platform_window.set_window_visible_async(hwnd, visible=False)
            if hwnd in hidden:
                continue
            hidden.add(hwnd)
            logger.info(
                f"静默模式: 已隐藏雷电实例 {idx} 主窗口名下的弹窗 "
                f"hwnd={hwnd} 类名={platform_window.get_window_class(hwnd)!r} "
                f"标题={platform_window.get_window_text(hwnd)!r}"
            )

    def _restore_owned_popups(self, owner: int) -> None:
        """把巡检藏起来、至今还在 ``owner`` 名下的弹窗重新显示出来。

        不还原的话，被藏的若是模态对话框，主窗口显示出来后一直是禁用的，看着像卡死。
        """
        for hwnd in self._hidden_popups.pop(owner, set()):
            try:
                if platform_window.get_window_owner(hwnd) != owner:
                    continue
            except platform_window.WindowError:  # 已销毁
                continue
            platform_window.set_window_visible_async(hwnd, visible=True)
            logger.info(f"已还原雷电主窗口 {owner} 名下的弹窗 hwnd={hwnd}")

    async def set_visible(self, idx: str, visible: bool) -> None:
        if not IS_WINDOWS:
            raise RuntimeError("切换模拟器窗口可见性仅支持 Windows 平台")
        deadline = time.monotonic() + self.cli.timeout
        while time.monotonic() < deadline:
            hwnd = (await self.cli.instance(idx)).top_hwnd
            if hwnd > 0 and platform_window.is_window(hwnd):
                if platform_window.is_visible(hwnd) == visible:
                    if visible:
                        self.show_popups(hwnd)
                    else:
                        self.guard_popups(idx, hwnd)
                    return
                try:
                    if visible:
                        platform_window.show_window(hwnd)
                    else:
                        platform_window.hide_window(hwnd)
                except Exception as error:  # noqa: BLE001 - 窗口切换期间允许重试
                    logger.warning(f"切换雷电实例 {idx} 窗口失败: {error}")
            await asyncio.sleep(0.5)
        raise RuntimeError(f"切换雷电实例 {idx} 窗口可见性超时")

    async def resize(self, idx: str, *, minimized: bool) -> None:
        import win32con
        import win32gui

        hwnd = (await self.cli.instance(idx)).top_hwnd
        if hwnd <= 0 or not platform_window.is_window(hwnd):
            raise RuntimeError("雷电主窗口不可用")
        win32gui.ShowWindow(
            hwnd, win32con.SW_MINIMIZE if minimized else win32con.SW_MAXIMIZE
        )
        expected = win32con.SW_SHOWMINIMIZED if minimized else win32con.SW_SHOWMAXIMIZED
        if win32gui.GetWindowPlacement(hwnd)[1] != expected:
            raise RuntimeError("模拟器窗口操作失败")
