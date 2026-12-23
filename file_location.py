"""Locate and select a real video file through Windows Explorer's Shell API."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import stat
from typing import Callable


STATUS_REVEALED = "revealed"
STATUS_MISSING = "missing"
STATUS_UNAVAILABLE = "unavailable"
STATUS_FALLBACK = "fallback"
STATUS_FAILED = "failed"

# COM apartment model for the background worker thread.
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = 0x80010106


@dataclass(frozen=True)
class RevealResult:
    """Result of one locate attempt, ready to feed the existing Toast."""

    status: str
    message: str
    tone: str
    icon: str
    fallback_used: bool = False
    detail: str = ""
    target: Path | None = None

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_REVEALED, STATUS_FALLBACK)


def _reason(exc: BaseException) -> str:
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _missing(target: Path) -> RevealResult:
    return RevealResult(
        STATUS_MISSING, f"文件不存在或已被移动：{target.name}", "warning", "alertTriangle",
        target=target,
    )


def _unavailable(target: Path, exc: BaseException | None = None) -> RevealResult:
    detail = _reason(exc) if exc is not None else ""
    return RevealResult(
        STATUS_UNAVAILABLE, f"目录不可用：{target.parent}", "warning", "alertTriangle",
        detail=detail, target=target,
    )


def _hresult_error(action: str, hr: int) -> OSError:
    return OSError(f"{action} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})")


@lru_cache(maxsize=1)
def _windows_shell_functions():
    """Bind the stable Shell/COM exports once (no pywin32 dependency)."""

    if os.name != "nt":
        raise OSError("Windows Explorer Shell API is only available on Windows")
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)

    parse = shell32.SHParseDisplayName
    parse.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                      wintypes.ULONG, ctypes.c_void_p]
    parse.restype = ctypes.c_long
    last_id = shell32.ILFindLastID
    last_id.argtypes = [ctypes.c_void_p]
    last_id.restype = ctypes.c_void_p
    open_select = shell32.SHOpenFolderAndSelectItems
    open_select.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD]
    open_select.restype = ctypes.c_long
    free = shell32.ILFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    co_init = ole32.CoInitializeEx
    co_init.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    co_init.restype = ctypes.c_long
    co_uninit = ole32.CoUninitialize
    co_uninit.argtypes = []
    co_uninit.restype = None
    return parse, last_id, open_select, free, co_init, co_uninit


def _shell_open_folder_and_select(target: Path) -> None:
    """Call ``SHOpenFolderAndSelectItems(folder, 1, [child], 0)``.

    This is the native shell operation behind Explorer's "Show in folder":
    Explorer receives the folder plus the one intended child and selects it.
    The call is made by ``RevealLocationWorker`` off the UI thread.
    """

    parse, last_id, open_select, free, co_init, co_uninit = _windows_shell_functions()
    hr = int(co_init(None, _COINIT_APARTMENTTHREADED))
    uninit = hr in (0, 1)  # S_OK / S_FALSE both require a matching CoUninitialize.
    if hr < 0 and (hr & 0xFFFFFFFF) != _RPC_E_CHANGED_MODE:
        raise _hresult_error("CoInitializeEx", hr)
    folder_pidl = ctypes.c_void_p()
    item_pidl = ctypes.c_void_p()
    try:
        hr = int(parse(os.fspath(target.parent), None, ctypes.byref(folder_pidl), 0, None))
        if hr < 0:
            raise _hresult_error("SHParseDisplayName(folder)", hr)
        hr = int(parse(os.fspath(target), None, ctypes.byref(item_pidl), 0, None))
        if hr < 0:
            raise _hresult_error("SHParseDisplayName(file)", hr)
        child = last_id(item_pidl)
        if not child:
            raise OSError("ILFindLastID returned no child item")
        children = (ctypes.c_void_p * 1)(child)
        hr = int(open_select(folder_pidl, 1, children, 0))
        if hr < 0:
            raise _hresult_error("SHOpenFolderAndSelectItems", hr)
    finally:
        if folder_pidl.value:
            free(folder_pidl)
        if item_pidl.value:
            free(item_pidl)
        if uninit:
            co_uninit()


def _default_open_directory(parent: Path) -> bool:
    """Fallback: let Windows open just the parent folder, without waiting."""

    try:
        if os.name == "nt":
            os.startfile(os.fspath(parent))  # type: ignore[attr-defined]
            return True
        return False
    except OSError:
        return False


def reveal_in_explorer(
    video_path: str | os.PathLike[str],
    *,
    shell_open: Callable[[Path], object] | None = None,
    fallback_open: Callable[[Path], object] | None = None,
) -> RevealResult:
    """Locate the given actual file in Explorer without blocking the UI.

    ``video_path`` must be ``item.video`` (the current real path), never a
    pending normalized preview.  The Shell API invocation selects exactly that
    child item; on launch failure the containing directory is opened instead.
    This function is blocking and is therefore called from a background worker.
    """

    target = Path(os.path.abspath(os.fspath(video_path)))
    parent = target.parent
    try:
        parent_stat = os.stat(parent)
    except FileNotFoundError:
        return _missing(target)
    except OSError as exc:
        return _unavailable(target, exc)
    if not stat.S_ISDIR(parent_stat.st_mode):
        return _unavailable(target)
    try:
        target_stat = os.stat(target)
    except FileNotFoundError:
        return _missing(target)
    except OSError as exc:
        return _unavailable(target, exc)
    if not stat.S_ISREG(target_stat.st_mode):
        return _missing(target)
    # A readable directory is required for Explorer to display the selected
    # child.  Treat permission/access failures here as "directory unavailable".
    try:
        with os.scandir(parent) as entries:
            next(entries, None)
    except FileNotFoundError:
        return _missing(target)
    except OSError as exc:
        return _unavailable(target, exc)

    opener = shell_open or _shell_open_folder_and_select
    try:
        if opener(target) is False:
            raise OSError("Shell file locator returned failure")
    except Exception as exc:
        detail = _reason(exc)
        open_parent = fallback_open or _default_open_directory
        try:
            opened = bool(open_parent(parent))
        except Exception as fallback_exc:
            opened = False
            detail += "；" + _reason(fallback_exc)
        if opened:
            return RevealResult(
                STATUS_FALLBACK, "定位文件失败，已打开所在目录", "warning", "folderOpen",
                fallback_used=True, detail=detail, target=target,
            )
        return RevealResult(
            STATUS_FAILED, "定位文件失败，无法打开所在目录", "error", "alertTriangle",
            fallback_used=True, detail=detail, target=target,
        )

    return RevealResult(
        STATUS_REVEALED, "已在资源管理器中定位并选中该视频", "success", "folderOpen",
        target=target,
    )
