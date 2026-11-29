"""通过 LDPlayer 的 dnopengl 截图 ABI 读取实例帧。"""

import ctypes as C
from pathlib import Path

from PIL import Image


def capture_frame(
    root: Path, *, index: int, pid: int, width: int, height: int
) -> Image.Image:
    from _ctypes import FreeLibrary

    if pid <= 0 or min(width, height) <= 0 or width * height > 32 * 1024**2:
        raise ValueError("Invalid LDPlayer frame source")
    sdk = C.WinDLL(str(root / "ldopengl64.dll"))
    try:
        create = sdk.CreateScreenShotInstance
        create.argtypes = [C.c_uint, C.c_uint]
        create.restype = C.c_void_p
        handle = create(index, pid)
        if not handle:
            raise RuntimeError("LDPlayer renderer unavailable")
        # IScreenShotClass 的虚表依次为析构、cap、release（dnopengl.h）。
        capture = C.WINFUNCTYPE(C.c_void_p)(1, "cap")
        release = C.WINFUNCTYPE(None)(2, "release")
        try:
            pixels = capture(C.c_void_p(handle))
            if not pixels:
                raise RuntimeError("LDPlayer frame unavailable")
            data = C.string_at(pixels, width * height * 3)
            return Image.frombytes("RGB", (width, height), data, "raw", "BGR", 0, -1)
        finally:
            release(C.c_void_p(handle))
    finally:
        FreeLibrary(sdk._handle)
