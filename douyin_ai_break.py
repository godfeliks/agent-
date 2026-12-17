#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
AI 工作，抖音自动打开；AI 收工，抖音自动关闭。

默认监视 DeepSeek Harness（DSH）的本地会话缓存；也可以改为监视：
  * 一条 AI 命令是否正在运行（--wrap）
  * 指定 AI 应用程序进程是否存在（--process）
  * 一个由外部 AI 系统维护的状态文件（--status-file）
"""

from __future__ import annotations

import argparse
import ctypes
import json
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit


IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_URL = "https://www.douyin.com/"
DEFAULT_DSH_STALE_AFTER = 24 * 60 * 60
DEFAULT_AI_PROCESS = "DeepSeek Harness.exe"
DEFAULT_AI_WINDOW_TITLE = "DeepSeek Harness"

SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9

BUSY_WORDS = {
    "working", "busy", "running", "active", "start", "started", "on", "yes",
    "1", "true", "工作", "工作中", "正在工作", "忙碌", "运行", "运行中", "进行中",
}
IDLE_WORDS = {
    "idle", "done", "finished", "complete", "completed", "stop", "stopped",
    "off", "no", "0", "false", "空闲", "完成", "已完成", "结束", "已结束", "待机",
}


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _configure_stdio() -> None:
    """尽量以 UTF-8 输出，避免中文日志在重定向时出错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass


class ConfigError(RuntimeError):
    """配置或启动条件不满足。"""


def normalize_url(url: str) -> str:
    url = url.strip()
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", url):
        url = "https://" + url
    scheme = urlsplit(url).scheme.lower()
    if scheme not in {"http", "https", "about"}:
        raise ConfigError(f"不支持的网址协议：{scheme}")
    return url


def _run_capture(command: list[str], timeout: float = 5.0) -> Optional[str]:
    """运行一个辅助命令并返回文本；失败返回 None。"""
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    encoding = locale.getpreferredencoding(False) or "utf-8"
    return result.stdout.decode(encoding, errors="replace")


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False

    if IS_WINDOWS:
        return any(process_id == pid for process_id, _ in _windows_processes())

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


if IS_WINDOWS:
    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]


def _windows_processes() -> list[tuple[int, str]]:
    """用 Toolhelp API 列出 (PID, 可执行文件名小写)，避免依赖 tasklist。"""
    if not IS_WINDOWS:
        return []

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = ctypes.c_int
    kernel32.Process32NextW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    handle = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not handle or handle == invalid_handle:
        return []

    processes: list[tuple[int, str]] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(handle, ctypes.byref(entry)):
            return processes
        while True:
            processes.append((int(entry.th32ProcessID), entry.szExeFile.lower()))
            if not kernel32.Process32NextW(handle, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(handle)
    return processes


def _process_image_name(pid: int) -> Optional[str]:
    """返回进程可执行文件名（小写），用于避免 PID 复用时误杀其他程序。"""
    if IS_WINDOWS:
        for process_id, name in _windows_processes():
            if process_id == pid:
                return name
        return None

    output = _run_capture(["ps", "-p", str(pid), "-o", "comm="], timeout=5.0)
    if output:
        name = os.path.basename(output.strip())
        return name.lower() or None
    return None


def _windows_image_names() -> set[str]:
    if not IS_WINDOWS:
        return set()
    return {name for _, name in _windows_processes()}


if IS_WINDOWS:
    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_uint32),
            ("dwHighDateTime", ctypes.c_uint32),
        ]


def _windows_process_creation_time(pid: int) -> Optional[float]:
    """返回 Windows 进程创建时刻的 Unix 时间戳；失败返回 None。"""
    if not IS_WINDOWS:
        return None

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        creation = _FILETIME()
        exit_time = _FILETIME()
        kernel_time = _FILETIME()
        user_time = _FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


@dataclass
class TopWindow:
    hwnd: int
    pid: int
    title: str
    class_name: str
    width: int
    height: int
    iconic: bool


def _top_level_windows() -> list[TopWindow]:
    """列出所有可见、带标题的顶层窗口。"""
    if not IS_WINDOWS:
        return []

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.EnumWindows.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.EnumWindows.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_long * 4)]
    user32.GetWindowRect.restype = ctypes.c_int
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.IsIconic.restype = ctypes.c_int

    windows: list[TopWindow] = []

    def callback(hwnd: int, _lparam: int) -> int:
        if not user32.IsWindowVisible(hwnd):
            return 1
        title_length = user32.GetWindowTextLengthW(hwnd)
        if title_length <= 0:
            return 1

        title_buffer = ctypes.create_unicode_buffer(title_length + 1)
        user32.GetWindowTextW(hwnd, title_buffer, title_length + 1)
        class_buffer = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buffer, 256)

        pid = ctypes.c_uint32()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = (ctypes.c_long * 4)()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))

        windows.append(
            TopWindow(
                hwnd=int(hwnd),
                pid=int(pid.value),
                title=title_buffer.value,
                class_name=class_buffer.value,
                width=int(rect[2] - rect[0]),
                height=int(rect[3] - rect[1]),
                iconic=bool(user32.IsIconic(hwnd)),
            )
        )
        return 1

    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows(enum_proc(callback), None)
    return windows


class NoopAIWindow:
    """禁用 AI 窗口自动化时使用的空实现。"""

    def __init__(self) -> None:
        self.mode: Optional[str] = None

    def apply(self, target: str, force: bool = False) -> None:
        return

    def restore_if_minimized(self) -> None:
        return

    def describe(self) -> str:
        return "未启用"


class AIWindowController:
    """
    查找并控制 AI 窗口（默认是 DeepSeek Harness 的主窗口）。

    mode:
      * "minimized" —— AI 工作时，让抖音窗口留在屏幕上；
      * "maximized" —— 需要人工授权或 AI 完成工作时，让 AI 窗口出现在前台。
    """

    def __init__(
        self,
        process_names: Iterable[str] = (),
        title_substrings: Iterable[str] = (),
        dry_run: bool = False,
    ) -> None:
        self.process_names = {
            self._normalize_process_name(name)
            for name in process_names
            if name and name.strip()
        }
        self.title_substrings = [
            title.strip().lower() for title in title_substrings if title and title.strip()
        ]
        if not self.process_names and not self.title_substrings:
            raise ConfigError(
                "AI 窗口匹配条件为空：请至少提供 --ai-process 或 --ai-window-title。"
            )
        if not IS_WINDOWS and not dry_run:
            raise ConfigError("AI 窗口自动化只支持 Windows。")

        self.dry_run = dry_run
        self.mode: Optional[str] = None
        self._hwnd: Optional[int] = None
        self._last_attempt = 0.0
        self._last_target: Optional[str] = None
        self._warned: set[str] = set()
        self._foreground_warned = False

    @staticmethod
    def _normalize_process_name(name: str) -> str:
        normalized = name.strip().lower()
        if IS_WINDOWS and not normalized.endswith(".exe"):
            normalized += ".exe"
        return normalized

    def describe(self) -> str:
        parts: list[str] = []
        if self.process_names:
            parts.append("进程：" + " / ".join(sorted(self.process_names)))
        if self.title_substrings:
            suffix = "（进程找不到时回退）" if self.process_names else ""
            parts.append("标题包含：" + " / ".join(self.title_substrings) + suffix)
        return "；".join(parts)

    def _candidate_windows(self) -> list[TopWindow]:
        windows = _top_level_windows()
        candidates: list[TopWindow] = []

        if self.process_names:
            process_by_pid = {
                process_id: name for process_id, name in _windows_processes()
            }
            candidates = [
                window
                for window in windows
                if process_by_pid.get(window.pid) in self.process_names
            ]

        if not candidates and self.title_substrings:
            candidates = [
                window
                for window in windows
                if any(
                    substring in window.title.lower()
                    for substring in self.title_substrings
                )
            ]

        return candidates

    def _find_window(self) -> Optional[TopWindow]:
        candidates = self._candidate_windows()
        if not candidates:
            self._hwnd = None
            return None

        if self._hwnd is not None:
            for window in candidates:
                if window.hwnd == self._hwnd:
                    return window

        chosen = max(
            candidates,
            key=lambda window: max(1, window.width) * max(1, window.height),
        )
        self._hwnd = chosen.hwnd
        return chosen

    @staticmethod
    def _window_api() -> "ctypes.WinDLL":
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = ctypes.c_int
        user32.IsZoomed.argtypes = [ctypes.c_void_p]
        user32.IsZoomed.restype = ctypes.c_int
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
        user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
        user32.BringWindowToTop.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
        user32.AttachThreadInput.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_int,
        ]
        user32.AttachThreadInput.restype = ctypes.c_int
        user32.SetFocus.argtypes = [ctypes.c_void_p]
        user32.SetFocus.restype = ctypes.c_void_p
        return user32

    @staticmethod
    def _is_foreground(user32: "ctypes.WinDLL", hwnd: int) -> bool:
        return user32.GetForegroundWindow() == hwnd

    def _raise_window(self, user32: "ctypes.WinDLL", hwnd: int) -> bool:
        """把窗口切到前台；Windows 的前台锁可能阻止后台进程直接切窗口。"""
        if self._is_foreground(user32, hwnd):
            return True

        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if self._is_foreground(user32, hwnd):
            return True

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = ctypes.c_uint32
        current_thread = kernel32.GetCurrentThreadId()

        foreground = user32.GetForegroundWindow()
        foreground_thread = (
            user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        )
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        attached: list[int] = []
        for thread_id in (foreground_thread, target_thread):
            if thread_id and thread_id != current_thread and thread_id not in attached:
                if user32.AttachThreadInput(current_thread, thread_id, True):
                    attached.append(thread_id)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
        finally:
            for thread_id in attached:
                user32.AttachThreadInput(current_thread, thread_id, False)

        if self._is_foreground(user32, hwnd):
            return True

        try:
            switch_to_this_window = user32.SwitchToThisWindow
            switch_to_this_window.argtypes = [ctypes.c_void_p, ctypes.c_int]
            switch_to_this_window.restype = None
            switch_to_this_window(hwnd, True)
        except (AttributeError, OSError):
            pass
        return self._is_foreground(user32, hwnd)

    def _minimize(self, hwnd: int) -> bool:
        user32 = self._window_api()
        if not user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        return self._wait_until(lambda: bool(user32.IsIconic(hwnd)), timeout=1.5)

    @staticmethod
    def _wait_until(predicate, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.03)
        return True

    def _maximize_and_activate(self, hwnd: int) -> bool:
        user32 = self._window_api()
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.ShowWindow(hwnd, SW_MAXIMIZE)

        if not self._wait_until(lambda: bool(user32.IsZoomed(hwnd)), timeout=1.5):
            return False
        activated = self._raise_window(user32, hwnd)
        if not activated:
            activated = self._wait_until(
                lambda: self._is_foreground(user32, hwnd),
                timeout=0.5,
            )
        if not activated:
            # 最后手段：某些情况下 Windows 的前台锁会拒绝普通切换，
            # 先最小化再还原一次，通常可以让窗口真正出现在前台。
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            self._wait_until(lambda: bool(user32.IsIconic(hwnd)), timeout=1.0)
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
            self._wait_until(lambda: bool(user32.IsZoomed(hwnd)), timeout=1.0)
            activated = self._raise_window(user32, hwnd)
            if not activated:
                activated = self._wait_until(
                    lambda: self._is_foreground(user32, hwnd),
                    timeout=0.5,
                )
        if not activated:
            if not self._foreground_warned:
                log(
                    "AI 窗口已最大化，但未能自动切到前台；"
                    "请点击任务栏中的 AI 窗口。"
                )
                self._foreground_warned = True
        else:
            self._foreground_warned = False
        # 最大化本身已经完成；即使前台切换被 Windows 的前台锁挡住，
        # 也要把模式记录为 maximized，这样授权结束后才能正确再次最小化。
        return True

    def apply(self, target: str, force: bool = False) -> None:
        if target not in {"minimized", "maximized"}:
            raise ValueError(f"unsupported AI window mode: {target}")
        if target == self.mode and not force:
            return

        if self.dry_run:
            action = "最小化" if target == "minimized" else "最大化并置前"
            log(f"dry-run：本应{action} AI 窗口。")
            self.mode = target
            return

        now = time.monotonic()
        if (
            not force
            and target == self._last_target
            and now - self._last_attempt < 2.0
        ):
            return
        self._last_target = target
        self._last_attempt = now

        window = self._find_window()
        if window is None:
            if target not in self._warned:
                log(
                    "未找到 AI 窗口，请检查 --ai-process / --ai-window-title；"
                    f"当前条件：{self.describe()}"
                )
                self._warned.add(target)
            return

        if target == "minimized":
            success = self._minimize(window.hwnd)
            action = "最小化"
        else:
            success = self._maximize_and_activate(window.hwnd)
            action = "最大化并置前"

        if success:
            self.mode = target
            self._warned.discard(target)
            log(f"已{action} AI 窗口：{window.title}")
        elif target not in self._warned:
            log(f"AI 窗口暂时无法{action}，稍后重试。")
            self._warned.add(target)

    def restore_if_minimized(self) -> None:
        if self.mode == "minimized":
            self._last_target = None
            self.apply("maximized")


# ---------------------------------------------------------------------------
# 监视器
# ---------------------------------------------------------------------------


class Monitor:
    def is_busy(self) -> bool:
        raise NotImplementedError

    def approval_pending(self) -> bool:
        """是否正有需要人工处理的授权请求。"""
        return False

    def finished(self) -> bool:
        """是否已经结束且不再需要继续监视。"""
        return False

    def finish_message(self) -> Optional[str]:
        return None


def _session_cache_is_running(data: object) -> bool:
    """解析 DSH 的 session_projcache，判断该会话是否仍有一轮工作在进行。"""
    try:
        rows = data["record"]["rows"]  # type: ignore[index]
    except (KeyError, TypeError):
        return False
    if not isinstance(rows, dict):
        return False

    approval = rows.get("approvalState")
    if isinstance(approval, dict):
        value = approval.get("val")
        if isinstance(value, dict) and value.get("turnOpen") is True:
            return True

    boundary = rows.get("turnBoundary")
    if isinstance(boundary, dict):
        value = boundary.get("val")
        if isinstance(value, dict) and value.get("openTurnStartSeq") is not None:
            return True

    stats = rows.get("sessionStats")
    if isinstance(stats, dict):
        value = stats.get("val")
        if isinstance(value, dict):
            if value.get("openStep") is not None:
                return True
            pending = value.get("pendingCalls")
            if isinstance(pending, dict) and pending:
                return True

    return False


_APPROVAL_READER_JS = r"""
const fs = require('node:fs');
const zlib = require('node:zlib');
const files = process.argv.slice(1);
const results = [];
for (let index = 0; index < files.length; index += 1) {
  const file = files[index];
  try {
    const text = zlib.zstdDecompressSync(fs.readFileSync(file)).toString('utf8');
    const pending = new Set();
    for (const line of text.split('\n')) {
      const match = line.match(/^\s*\{\s*"type"\s*:\s*"([^"]+)"/);
      if (!match) continue;
      const type = match[1];
      if (type === 'turn/start' || type === 'turn/end') {
        pending.clear();
      } else if (type === 'approval/asked' || type === 'approval/decided') {
        let event;
        try {
          event = JSON.parse(line);
        } catch {
          continue;
        }
        const id = event && event.data && event.data.id;
        if (!id) continue;
        if (type === 'approval/asked') pending.add(id);
        else pending.delete(id);
      }
    }
    results.push({ index, pending: Array.from(pending) });
  } catch (error) {
    results.push({
      index,
      error: String(error && error.message ? error.message : error),
    });
  }
}
process.stdout.write(JSON.stringify({ results }));
"""


def _node_environment() -> dict[str, str]:
    environment = os.environ.copy()
    # 既支持独立 node.exe，也支持通过 DSH 的 Electron 可执行文件运行 Node。
    environment["ELECTRON_RUN_AS_NODE"] = "1"
    return environment


def _node_supports_zstd(node_exe: Path) -> bool:
    probe = (
        "const z = require('node:zlib');"
        "process.exit(typeof z.zstdDecompressSync === 'function' ? 0 : 3);"
    )
    try:
        result = subprocess.run(
            [str(node_exe), "-e", probe],
            env=_node_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _node_runtime_candidates() -> list[Path]:
    candidates: list[Path] = []
    seen: set[Path] = set()

    def add(path: Optional[Path | str]) -> None:
        if not path:
            return
        candidate = Path(path).expanduser()
        if not candidate.is_file():
            return
        resolved = candidate.resolve()
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)

    runtime_root = Path.home() / ".dsh" / "dsh-runtimes"
    if runtime_root.is_dir():
        for pattern in (
            "*/dependencies/node/bin/node.exe",
            "*/dependencies/node/bin/node",
        ):
            for candidate in sorted(runtime_root.glob(pattern)):
                add(candidate)

    add(shutil.which("node"))
    add(os.environ.get("DSH_NODE_EXECUTABLE"))

    if IS_WINDOWS:
        local_app_data = Path(
            os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        )
        add(local_app_data / "Programs" / "DeepSeek Harness" / "DeepSeek Harness.exe")
    elif IS_MACOS:
        add(Path("/Applications/DeepSeek Harness.app/Contents/MacOS/DeepSeek Harness"))

    return candidates


def find_node_runtime(explicit: Optional[str] = None) -> Optional[Path]:
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            found = shutil.which(explicit)
            if not found:
                raise ConfigError(f"找不到 --node-exe 指定的 Node：{explicit}")
            candidate = Path(found)
        candidate = candidate.resolve()
        if not _node_supports_zstd(candidate):
            raise ConfigError(
                f"指定的 Node 不支持 zstd 解压：{candidate}\n"
                "请使用 Node.js 22.15+ / 24+，或升级 DeepSeek Harness。"
            )
        return candidate

    for candidate in _node_runtime_candidates():
        if _node_supports_zstd(candidate):
            return candidate
    return None


class DSHApprovalReader:
    """
    从 DSH 的 session.v*.jsonl.zstd 审计日志中读取当前待处理的授权请求。

    DSH 会在同一个回合内成对写入 `approval/asked` 与 `approval/decided`；
    两者之间的状态就是“等待人工授权”。日志使用 zstd 压缩，因此这里调用
    DSH 自带的 Node 运行时解压（通常无需额外安装依赖）。
    """

    def __init__(self, sessions_dir: Path, node_exe: Path) -> None:
        self.sessions_dir = sessions_dir.expanduser()
        self.node_exe = node_exe
        self._log_paths: dict[str, Optional[Path]] = {}
        self._cache: dict[Path, tuple[int, int, bool]] = {}
        self._retry_after: dict[Path, float] = {}
        self._reported_errors: set[tuple[str, str]] = set()
        self._last_global_error = 0.0

    def _find_log(self, session_id: str) -> Optional[Path]:
        cached = self._log_paths.get(session_id)
        if cached is not None and cached.is_file():
            return cached

        self._log_paths.pop(session_id, None)
        if not self.sessions_dir.is_dir():
            return None

        patterns = (
            f"*/{session_id}/session.v*.jsonl.zstd",
            f"**/{session_id}/session.v*.jsonl.zstd",
        )
        candidates: list[Path] = []
        for pattern in patterns:
            candidates = list(self.sessions_dir.glob(pattern))
            if candidates:
                break
        if not candidates:
            return None

        def mtime(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        latest = max(candidates, key=mtime)
        self._log_paths[session_id] = latest
        return latest

    def _log_failure(self, path: Path, message: str) -> None:
        key = (str(path), message)
        if key not in self._reported_errors:
            self._reported_errors.add(key)
            log(f"读取授权状态失败（{path.name}）：{message}")

    def _scan(self, pending_logs: list[tuple[Path, tuple[int, int]]]) -> None:
        if not pending_logs:
            return
        now = time.monotonic()
        try:
            result = subprocess.run(
                [
                    str(self.node_exe),
                    "-e",
                    _APPROVAL_READER_JS,
                    *[str(path) for path, _ in pending_logs],
                ],
                env=_node_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
                check=False,
            )
            payload = json.loads(result.stdout.decode("utf-8", errors="replace"))
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            # 同一个错误短时间内不重复打印；下一轮会继续重试。
            if now - self._last_global_error > 10.0:
                log(f"读取授权状态失败：{error}")
                self._last_global_error = now
            for path, _ in pending_logs:
                self._retry_after[path] = now + 2.0
            return

        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            if now - self._last_global_error > 10.0:
                log("读取授权状态失败：Node 返回了无法识别的数据。")
                self._last_global_error = now
            for path, _ in pending_logs:
                self._retry_after[path] = now + 2.0
            return

        for item in results:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int) or not (0 <= index < len(pending_logs)):
                continue
            path, key = pending_logs[index]
            error = item.get("error")
            if error:
                self._log_failure(path, str(error))
                self._retry_after[path] = now + 2.0
                continue
            pending = item.get("pending")
            self._cache[path] = (key[0], key[1], bool(pending))
            self._retry_after.pop(path, None)

    def any_pending(self, session_ids: Iterable[str]) -> bool:
        logs: list[Path] = []
        for session_id in session_ids:
            log_path = self._find_log(session_id)
            if log_path is not None and log_path not in logs:
                logs.append(log_path)
        if not logs:
            return False

        now = time.monotonic()
        changed: list[tuple[Path, tuple[int, int]]] = []
        for path in logs:
            try:
                stat = path.stat()
            except OSError:
                continue
            key = (stat.st_mtime_ns, stat.st_size)
            previous = self._cache.get(path)
            if previous is not None and previous[0] == key[0] and previous[1] == key[1]:
                continue
            if now < self._retry_after.get(path, 0.0):
                continue
            changed.append((path, key))

        if changed:
            self._scan(changed)

        return any(self._cache.get(path, (0, 0, False))[2] for path in logs)


class DSHMonitor(Monitor):
    """读取 DeepSeek Harness 的本地会话投影缓存，判断是否有会话正在运行。"""

    def __init__(
        self,
        cache_dir: Path,
        session_id: Optional[str] = None,
        stale_after: float = DEFAULT_DSH_STALE_AFTER,
        approval_reader: Optional[DSHApprovalReader] = None,
    ) -> None:
        self.cache_dir = cache_dir.expanduser()
        self.session_id = session_id
        self.stale_after = max(0.0, stale_after)
        self._first_scan = True
        self._cache: dict[Path, tuple[int, int, bool]] = {}
        self._running_ids: set[str] = set()
        self.approval_reader = approval_reader

        if not self.cache_dir.is_dir():
            raise ConfigError(
                "找不到 DSH 会话缓存目录：\n"
                f"  {self.cache_dir}\n"
                "请先打开 DeepSeek Harness 并开始一个会话；如果缓存不在默认位置，"
                "请用 --dsh-cache-dir 指定。"
            )

    def is_busy(self) -> bool:
        files = list(self.cache_dir.glob("*.json"))
        busy = False
        running_ids: set[str] = set()
        now = time.time()
        stale_check = self._first_scan and self.stale_after > 0

        for path in files:
            if self.session_id and self.session_id not in path.stem:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue

            key = (stat.st_mtime_ns, stat.st_size)
            previous = self._cache.get(path)
            if previous is not None and previous[0] == key[0] and previous[1] == key[1]:
                running = previous[2]
            else:
                try:
                    with path.open("r", encoding="utf-8-sig") as stream:
                        data = json.load(stream)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    # 文件可能正好在写入；保留上一次结果，下一次轮询重试。
                    if previous is not None:
                        running = previous[2]
                    else:
                        continue
                else:
                    running = _session_cache_is_running(data)
                    self._cache[path] = (stat.st_mtime_ns, stat.st_size, running)

            if stale_check and running and now - stat.st_mtime > self.stale_after:
                # 程序启动时，忽略长时间没有更新却仍标记为 running 的旧缓存。
                running = False
                self._cache[path] = (stat.st_mtime_ns, stat.st_size, running)

            if running:
                busy = True
                running_ids.add(path.stem)

        self._running_ids = running_ids
        self._first_scan = False
        return busy

    @property
    def approval_detection_enabled(self) -> bool:
        return self.approval_reader is not None

    def approval_pending(self) -> bool:
        if self.approval_reader is None or not self._running_ids:
            return False
        try:
            return self.approval_reader.any_pending(self._running_ids)
        except Exception as error:  # 授权读取失败不应让整个监视循环退出
            log(f"读取授权状态时出错：{error}")
            return False


class WrapMonitor(Monitor):
    """把一条命令当作 AI 的工作任务：命令结束即视为工作完成。"""

    def __init__(self, command: str) -> None:
        self.command = command
        self._process = subprocess.Popen(command, shell=True)

    def is_busy(self) -> bool:
        return self._process.poll() is None

    def finished(self) -> bool:
        return self._process.poll() is not None

    def finish_message(self) -> Optional[str]:
        return_code = self._process.poll()
        if return_code is None:
            return None
        return f"被监视的命令已结束（退出码 {return_code}）"


class ProcessMonitor(Monitor):
    """只要指定的 AI 应用进程仍在运行，就认为 AI 正在工作。"""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = {name.strip().lower() for name in names if name.strip()}
        if not self.names:
            raise ConfigError("--process 至少需要一个进程名。")

        if IS_WINDOWS:
            self.names = {
                name if name.endswith(".exe") else f"{name}.exe"
                for name in self.names
            }

    def is_busy(self) -> bool:
        if IS_WINDOWS:
            running = _windows_image_names()
            return any(name in running for name in self.names)

        for name in self.names:
            try:
                result = subprocess.run(
                    ["pgrep", "-x", name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode == 0:
                return True
        return False


def _status_text_to_bool(text: str, previous: Optional[bool]) -> Optional[bool]:
    stripped = text.strip()
    if not stripped:
        return False

    word: Optional[str] = None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        word = stripped.lower()
    else:
        if isinstance(data, bool):
            return data
        if isinstance(data, str):
            word = data.strip().lower()
        elif isinstance(data, dict):
            for key in ("working", "busy", "running", "active"):
                if key in data:
                    return bool(data[key])
            for key in ("state", "status"):
                if key in data:
                    value = data[key]
                    word = str(value).strip().lower()
                    break

    if word in BUSY_WORDS:
        return True
    if word in IDLE_WORDS:
        return False
    return previous


class StatusFileMonitor(Monitor):
    """
    读取外部 AI 系统写出的状态文件。

    纯文本示例：working / idle / 工作 / 空闲
    JSON 示例：{"state": "working"} / {"working": true}
    """

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()
        self._last_state: Optional[bool] = None

    def is_busy(self) -> bool:
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            self._last_state = False
            return False
        except OSError:
            return self._last_state is True

        state = _status_text_to_bool(text, self._last_state)
        if state is None:
            return self._last_state is True
        self._last_state = state
        return state


# ---------------------------------------------------------------------------
# 浏览器窗口
# ---------------------------------------------------------------------------


def _browser_candidates(kind: str) -> list[Path]:
    """按平台返回 Edge / Chrome 的常见安装路径。"""
    candidates: list[Path] = []

    if IS_WINDOWS:
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        program_files_x86 = Path(
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        )
        local_app_data = Path(
            os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        )
        if kind == "edge":
            candidates += [
                program_files_x86 / "Microsoft/Edge/Application/msedge.exe",
                program_files / "Microsoft/Edge/Application/msedge.exe",
                local_app_data / "Microsoft/Edge/Application/msedge.exe",
            ]
        elif kind == "chrome":
            candidates += [
                program_files / "Google/Chrome/Application/chrome.exe",
                program_files_x86 / "Google/Chrome/Application/chrome.exe",
                local_app_data / "Google/Chrome/Application/chrome.exe",
            ]
    elif IS_MACOS:
        if kind == "edge":
            candidates += [
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path.home()
                / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        elif kind == "chrome":
            candidates += [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path.home()
                / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
    else:
        if kind == "edge":
            command_names = [
                "microsoft-edge",
                "microsoft-edge-stable",
                "microsoft-edge-beta",
            ]
            candidates += [
                Path("/usr/bin/microsoft-edge"),
                Path("/usr/bin/microsoft-edge-stable"),
                Path("/opt/microsoft/msedge/msedge"),
            ]
        elif kind == "chrome":
            command_names = [
                "google-chrome",
                "google-chrome-stable",
                "chromium",
                "chromium-browser",
            ]
            candidates += [
                Path("/usr/bin/google-chrome"),
                Path("/usr/bin/google-chrome-stable"),
                Path("/usr/bin/chromium"),
                Path("/usr/bin/chromium-browser"),
            ]
        else:
            command_names = []
        for command_name in command_names:
            found = shutil.which(command_name)
            if found:
                candidates.append(Path(found))

    if kind in {"edge", "chrome"} and not IS_WINDOWS and not IS_MACOS:
        found = shutil.which(kind)
        if found:
            candidates.append(Path(found))

    return candidates


def find_browser(kind: str, override: Optional[str] = None) -> Path:
    if override:
        expanded = Path(override).expanduser()
        if expanded.is_file():
            return expanded.resolve()
        found = shutil.which(override)
        if found:
            return Path(found).resolve()
        raise ConfigError(f"找不到 --browser-path 指定的浏览器：{override}")

    kinds = ["edge", "chrome"] if kind == "auto" else [kind]
    for candidate_kind in kinds:
        for candidate in _browser_candidates(candidate_kind):
            if candidate.is_file():
                return candidate.resolve()

    requested = "Edge 或 Chrome" if kind == "auto" else kind.capitalize()
    raise ConfigError(
        f"没有找到 {requested}。请安装 Edge/Chrome，或用 --browser-path 指定可执行文件。"
    )


def default_profile_dir() -> Path:
    if IS_WINDOWS:
        base = Path(
            os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        )
        return base / "DouyinAIBreak" / "browser-profile"
    if IS_MACOS:
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "DouyinAIBreak"
            / "browser-profile"
        )
    return (
        Path.home()
        / ".local"
        / "share"
        / "douyin-ai-break"
        / "browser-profile"
    )


class BrowserWindow:
    """
    使用独立的浏览器配置目录，启动一个 Chromium app 窗口。

    独立配置目录意味着：
      * 不会动你平时使用的浏览器标签页；
      * 第一次打开时登录抖音，之后会记住登录状态；
      * 关闭时只结束这个独立窗口，不影响其他浏览器窗口。
    """

    STATE_FILENAME = ".douyin_ai_break_state.json"

    def __init__(
        self,
        url: str,
        profile_dir: Path,
        browser_kind: str = "auto",
        browser_path: Optional[str] = None,
        mute_audio: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.url = url
        self.profile_dir = profile_dir.expanduser()
        self.state_file = self.profile_dir / self.STATE_FILENAME
        self.mute_audio = mute_audio
        self.dry_run = dry_run
        self._process: Optional[subprocess.Popen[bytes]] = None
        self._executable: Optional[Path] = None
        self._opened = False

        if not dry_run:
            self._executable = find_browser(browser_kind, browser_path)

    def _read_state(self) -> Optional[dict]:
        try:
            with self.state_file.open("r", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _write_state(self, pid: int) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        data = {
            "pid": pid,
            "exe": str(self._executable) if self._executable else "",
            "url": self.url,
            "started_at": time.time(),
        }
        temporary = self.state_file.with_name(self.state_file.name + ".tmp")
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, self.state_file)

    def _clear_state(self) -> None:
        try:
            self.state_file.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _live_pid(self) -> Optional[int]:
        """读取状态文件里的 PID；确认进程仍活着且确实是浏览器后才返回。"""
        data = self._read_state()
        if not data:
            return None

        pid = data.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            self._clear_state()
            return None
        if not _pid_is_alive(pid):
            self._clear_state()
            return None

        expected_name = None
        stored_exe = data.get("exe")
        if isinstance(stored_exe, str) and stored_exe:
            expected_name = Path(stored_exe).name.lower()
        elif self._executable is not None:
            expected_name = self._executable.name.lower()

        actual_name = _process_image_name(pid)
        if expected_name and actual_name and actual_name != expected_name:
            # PID 已被其他程序复用，不能把这个 PID 当成浏览器来关闭。
            self._clear_state()
            return None

        started_at = data.get("started_at")
        if IS_WINDOWS and isinstance(started_at, (int, float)):
            created_at = _windows_process_creation_time(pid)
            # 状态文件记录的是刚启动浏览器的时间，不会和进程创建时刻相差太多。
            # 如果相差很大，通常是 PID 被复用，不能误关用户的普通浏览器。
            if created_at is None or abs(created_at - float(started_at)) > 300:
                self._clear_state()
                return None

        return pid

    def _terminate(self, pid: int) -> None:
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and _pid_is_alive(pid):
                time.sleep(0.1)
            if _pid_is_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                time.sleep(0.3)
            return

        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _pid_is_alive(pid):
            time.sleep(0.1)
        if _pid_is_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    def close_stale(self) -> None:
        """关闭上一次运行可能遗留的抖音窗口。"""
        if self.dry_run:
            return
        pid = self._live_pid()
        if pid is not None:
            log(f"发现上次运行遗留的抖音窗口（PID {pid}），正在关闭……")
            self._terminate(pid)
        self._clear_state()

    def _wait_for_browser_window(self, timeout: float = 4.0) -> bool:
        """等待 Edge/Chrome 的窗口真正出现，再让调用方最小化 AI 窗口。"""
        if not IS_WINDOWS or self._process is None:
            return True

        deadline = time.monotonic() + timeout
        pid = self._process.pid
        while time.monotonic() < deadline:
            if any(window.pid == pid for window in _top_level_windows()):
                return True
            if self._process.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def open(self) -> None:
        self._opened = True
        if self.dry_run:
            log("dry-run：本应打开抖音窗口，但当前不启动浏览器。")
            return

        existing = self._live_pid()
        if existing is not None:
            log(f"检测到抖音窗口已经存在（PID {existing}），直接复用。")
            return

        if self._executable is None:
            raise ConfigError("浏览器路径尚未初始化。")

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        command = [
            str(self._executable),
            f"--app={self.url}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msEdgeFirstRunExperience",
            "--autoplay-policy=no-user-gesture-required",
            "--start-maximized",
        ]
        if self.mute_audio:
            command.append("--mute-audio")

        popen_kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if not IS_WINDOWS:
            popen_kwargs["start_new_session"] = True

        self._process = subprocess.Popen(command, **popen_kwargs)
        self._write_state(self._process.pid)
        log(
            f"已启动 {self._executable.name} 独立窗口（PID {self._process.pid}），"
            f"正在打开：{self.url}"
        )
        if not self._wait_for_browser_window():
            log("浏览器进程已启动，但 4 秒内没有检测到抖音窗口。")

    def close(self) -> None:
        if self.dry_run:
            if self._opened:
                log("dry-run：本应关闭抖音窗口，但当前不操作浏览器。")
            self._opened = False
            return

        pid = self._live_pid()
        if pid is not None:
            self._terminate(pid)
            if _pid_is_alive(pid):
                log(f"警告：浏览器进程（PID {pid}）仍未退出，请手动检查。")
            else:
                log(f"已关闭抖音窗口（PID {pid}）。")
        self._process = None
        self._opened = False
        self._clear_state()


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------


def default_dsh_cache_dir() -> Path:
    return Path.home() / ".dsh" / "storages" / "session_projcache" / "sessions"


def default_dsh_sessions_dir() -> Path:
    return Path.home() / ".dsh" / "sessions"


def describe_monitor(monitor: Monitor, args: argparse.Namespace) -> str:
    if isinstance(monitor, DSHMonitor):
        target = "全部会话" if not monitor.session_id else f"会话 {monitor.session_id}"
        return f"DeepSeek Harness（{target}，缓存目录：{monitor.cache_dir}）"
    if isinstance(monitor, WrapMonitor):
        return f"命令生命周期：{monitor.command}"
    if isinstance(monitor, ProcessMonitor):
        return f"进程是否存在：{', '.join(sorted(monitor.names))}"
    if isinstance(monitor, StatusFileMonitor):
        return f"状态文件：{monitor.path}"
    return type(monitor).__name__


def build_monitor(args: argparse.Namespace, quiet: bool = False) -> Monitor:
    if args.wrap:
        return WrapMonitor(args.wrap)
    if args.process:
        return ProcessMonitor(args.process)
    if args.status_file:
        return StatusFileMonitor(Path(args.status_file))

    approval_reader: Optional[DSHApprovalReader] = None
    sessions_dir = Path(args.dsh_sessions_dir).expanduser()
    if not sessions_dir.is_dir():
        if not quiet:
            log(
                f"提示：找不到 DSH 会话日志目录 {sessions_dir}，"
                "授权状态自动检测不可用。"
            )
    else:
        node_exe = find_node_runtime(args.node_exe)
        if node_exe is None:
            if not quiet:
                log(
                    "提示：未找到可用的 Node 运行时，无法自动检测人工授权；"
                    "其他窗口自动化仍然可用。可以用 --node-exe 手动指定 Node。"
                )
        else:
            approval_reader = DSHApprovalReader(sessions_dir, node_exe)
            if not quiet:
                log(f"授权状态检测：已启用（Node: {node_exe}）")

    return DSHMonitor(
        cache_dir=Path(args.dsh_cache_dir),
        session_id=args.session_id,
        stale_after=args.dsh_stale_after,
        approval_reader=approval_reader,
    )


def build_ai_window(args: argparse.Namespace) -> AIWindowController | NoopAIWindow:
    if args.no_ai_window:
        return NoopAIWindow()

    process_names = [
        name.strip() for name in (args.ai_process or []) if name and name.strip()
    ]
    title_substrings = [
        title.strip()
        for title in (args.ai_window_title or [])
        if title and title.strip()
    ]
    if not process_names and not title_substrings:
        process_names = [DEFAULT_AI_PROCESS]
        title_substrings = [DEFAULT_AI_WINDOW_TITLE]

    if args.dry_run:
        return AIWindowController(
            process_names=process_names,
            title_substrings=title_substrings,
            dry_run=True,
        )
    if not IS_WINDOWS:
        log("提示：AI 窗口自动化只支持 Windows，已跳过（仍可正常开关抖音）。")
        return NoopAIWindow()
    return AIWindowController(
        process_names=process_names,
        title_substrings=title_substrings,
    )


def monitor_loop(
    monitor: Monitor,
    browser: BrowserWindow,
    ai_window: AIWindowController | NoopAIWindow,
    start_delay: float,
    end_delay: float,
    poll_interval: float,
) -> None:
    browser_open = False
    busy_since: Optional[float] = None
    idle_since: Optional[float] = None
    approval_active = False

    while True:
        busy = monitor.is_busy()
        approval = bool(busy and monitor.approval_pending())
        now = time.monotonic()

        if approval and not approval_active:
            log("检测到 AI 正在等待人工授权。")
        elif approval_active and not approval:
            log(
                "人工授权已处理，AI 继续工作。"
                if busy
                else "人工授权已处理。"
            )
        approval_active = approval

        if busy:
            idle_since = None
            just_opened = False
            if busy_since is None:
                busy_since = now
                log("检测到 AI 开始工作。")
            if not browser_open and now - busy_since >= start_delay:
                log("打开抖音。")
                try:
                    browser.open()
                    just_opened = True
                except Exception as error:  # 不因浏览器启动失败而停止监视
                    log(f"打开抖音失败：{error}")
                browser_open = True

            if browser_open:
                # AI 在忙时把 AI 窗口收起，让抖音露出来；
                # 等待人工授权时则把 AI 窗口最大化并切到前台。
                # 如果浏览器刚弹出时授权请求仍未处理，需要重新把 AI 窗口置前，
                # 因为新弹出的 Edge 窗口会抢走前台焦点。
                ai_window.apply(
                    "maximized" if approval else "minimized",
                    force=bool(approval and just_opened),
                )
            elif approval:
                # 抖音窗口还没弹出时也需要立刻处理授权请求。
                ai_window.apply("maximized")
        else:
            busy_since = None
            if browser_open:
                if idle_since is None:
                    idle_since = now
                    log("检测到 AI 已完成工作，稍后关闭抖音。")
                if now - idle_since >= end_delay:
                    browser.close()
                    browser_open = False
                    idle_since = None
                    ai_window.apply("maximized")
                    if monitor.finished():
                        message = monitor.finish_message()
                        if message:
                            log(message)
                        return
            else:
                idle_since = None
                if ai_window.mode is not None:
                    ai_window.apply("maximized")
                if monitor.finished():
                    message = monitor.finish_message()
                    if message:
                        log(message)
                    return

        time.sleep(poll_interval)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "AI 工作时用 Edge 打开网页端抖音并最小化 AI 窗口；"
            "需要人工授权时最大化 AI 窗口；AI 完成后关闭抖音并最大化 AI 窗口。"
            "默认监视 DeepSeek Harness 会话。"
        )
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--wrap",
        metavar="COMMAND",
        help="把一条命令当作 AI 任务；命令运行期间开抖音，命令结束后关闭并退出。",
    )
    source.add_argument(
        "--process",
        metavar="NAME",
        action="append",
        help="监视指定进程是否存在，可重复使用，例如 --process ChatGPT.exe。",
    )
    source.add_argument(
        "--status-file",
        metavar="PATH",
        help="监视外部状态文件（内容为 working/idle，或 JSON）。",
    )

    parser.add_argument(
        "--session-id",
        help="只监视某一个 DSH 会话（可填 session-... 或其中的 UUID）。",
    )
    parser.add_argument(
        "--dsh-cache-dir",
        default=str(default_dsh_cache_dir()),
        help="DSH 会话投影缓存目录，默认：%(default)s",
    )
    parser.add_argument(
        "--dsh-sessions-dir",
        default=str(default_dsh_sessions_dir()),
        help="DSH 会话日志目录（用于检测人工授权），默认：%(default)s",
    )
    parser.add_argument(
        "--node-exe",
        help="手动指定用于读取 zstd 会话日志的 Node.js 可执行文件；一般无需设置。",
    )
    parser.add_argument(
        "--dsh-stale-after",
        type=float,
        default=DEFAULT_DSH_STALE_AFTER,
        metavar="SECONDS",
        help="启动时忽略超过该秒数未更新的旧 DSH 缓存，0 表示不检查；默认 %(default)s。",
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="要打开的抖音地址；默认 %(default)s")
    parser.add_argument(
        "--browser",
        choices=("auto", "edge", "chrome"),
        default="edge",
        help="使用哪个浏览器；默认 %(default)s。",
    )
    parser.add_argument("--browser-path", help="手动指定 Edge/Chrome/Chromium 可执行文件。")
    parser.add_argument(
        "--profile-dir",
        default=str(default_profile_dir()),
        help="浏览器独立配置目录（保留抖音登录状态）；默认：%(default)s",
    )
    parser.add_argument("--mute-audio", action="store_true", help="以静音方式打开抖音。")
    parser.add_argument(
        "--ai-process",
        metavar="NAME",
        action="append",
        help=(
            "AI 窗口所属的进程名，可重复使用；"
            f"默认 {DEFAULT_AI_PROCESS!r}。"
        ),
    )
    parser.add_argument(
        "--ai-window-title",
        metavar="TEXT",
        action="append",
        help=(
            "按标题包含的文字查找 AI 窗口，可重复使用；"
            f"默认 {DEFAULT_AI_WINDOW_TITLE!r}。"
            "进程匹配不到窗口时会回退到这个条件。"
        ),
    )
    parser.add_argument(
        "--no-ai-window",
        action="store_true",
        help="不自动最小化/最大化 AI 窗口，只控制抖音窗口。",
    )
    parser.add_argument(
        "--start-delay",
        type=float,
        default=0.5,
        metavar="SECONDS",
        help="AI 开始工作后等待多久再打开抖音；默认 %(default)s。",
    )
    parser.add_argument(
        "--end-delay",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="AI 完成后等待多久再关闭抖音；默认 %(default)s。",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=0.5,
        metavar="SECONDS",
        help="状态检查间隔；默认 %(default)s。",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查一次当前工作/授权状态并退出（不能与 --wrap 一起使用）。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印动作，不真正启动/关闭浏览器，也不操作 AI 窗口。",
    )
    parser.add_argument(
        "--keep-open-on-exit",
        action="store_true",
        help="本程序退出时保留已经打开的抖音窗口（默认会关闭）。",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _configure_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.start_delay < 0 or args.end_delay < 0 or args.poll <= 0:
        parser.error("--start-delay/--end-delay 不能为负数，--poll 必须大于 0。")
    if args.check and args.wrap:
        parser.error("--check 不能与 --wrap 一起使用。")

    try:
        url = normalize_url(args.url)
    except ConfigError as error:
        log(f"配置错误：{error}")
        return 2

    try:
        if args.check:
            monitor = build_monitor(args, quiet=True)
            busy = monitor.is_busy()
            if not busy:
                print("AI 空闲")
            elif monitor.approval_pending():
                print("AI 正在等待人工授权")
            else:
                print("AI 正在工作")
            return 0

        browser = BrowserWindow(
            url=url,
            profile_dir=Path(args.profile_dir),
            browser_kind=args.browser,
            browser_path=args.browser_path,
            mute_audio=args.mute_audio,
            dry_run=args.dry_run,
        )
        if not args.dry_run:
            browser.close_stale()

        monitor = build_monitor(args)
        ai_window = build_ai_window(args)
    except ConfigError as error:
        log(f"配置错误：{error}")
        return 2

    browser_description = (
        "dry-run（不启动浏览器）"
        if args.dry_run
        else f"{browser._executable}（独立配置目录：{browser.profile_dir}）"
    )
    log(f"监视来源：{describe_monitor(monitor, args)}")
    log(f"浏览器：{browser_description}")
    log(f"AI 窗口：{ai_window.describe()}")
    log(f"抖音地址：{url}")
    log("按 Ctrl+C 停止。")

    try:
        monitor_loop(
            monitor=monitor,
            browser=browser,
            ai_window=ai_window,
            start_delay=args.start_delay,
            end_delay=args.end_delay,
            poll_interval=args.poll,
        )
    except KeyboardInterrupt:
        log("收到停止信号。")
    finally:
        try:
            if not args.dry_run and not args.keep_open_on_exit:
                browser.close()
        finally:
            try:
                ai_window.restore_if_minimized()
            except Exception as error:
                log(f"恢复 AI 窗口失败：{error}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
