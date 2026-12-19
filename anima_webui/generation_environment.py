"""Verify the current loopback listener separately from its durable storage identity."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import image_location


class EnvironmentUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Listener:
    pid: int
    started: int
    executable: str
    command: tuple[str, ...]


def _linux_listener(port: int) -> Listener:
    # Match the actual socket inode. A process with the right command but no
    # listener on this port is not evidence of ownership.
    sockets = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not table.exists():
            continue
        for row in table.read_text().splitlines()[1:]:
            fields = row.split()
            address, number = fields[1].split(":")
            if fields[3] == "0A" and int(number, 16) == port and address in {
                "00000000", "0100007F", "0" * 32, "0" * 24 + "01000000",
            }:
                sockets.add(f"socket:[{fields[9]}]")
    owners = []
    if sockets:
        for process in Path("/proc").glob("[0-9]*"):
            try:
                links = {os.readlink(fd) for fd in (process / "fd").iterdir()}
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            if sockets <= links:
                owners.append(process)
    if len(owners) != 1:
        raise EnvironmentUnavailable("无法确认生成环境的本机监听进程。")
    process = owners[0]
    started = int((process / "stat").read_text().rsplit(")", 1)[1].split()[19])
    command = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    return Listener(int(process.name), started, os.readlink(process / "exe"), tuple(map(os.fsdecode, command)))


def _listener(port: int) -> Listener:
    if sys.platform == "linux":
        return _linux_listener(port)
    if sys.platform == "win32":
        processes = image_location._listening_processes(port)
        if len(processes) == 1:
            process = processes[0]
            return Listener(process["ProcessId"], process["CreationTime"], process["ExecutablePath"],
                            tuple(image_location._command_line_args(process["CommandLine"])))
    raise EnvironmentUnavailable("无法唯一确认本机 ComfyUI 监听进程。")


def _directory(value: str) -> Path:
    if sys.platform == "win32":
        return Path(image_location._absolute_windows_path(value))
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise EnvironmentUnavailable("生成环境的目录必须是可核实的绝对路径。")
    return path


def _roots(argv: list[str], expected_root: Path | None) -> tuple[Path, ...]:
    main = Path(argv[0])
    if main.name.lower() != "main.py":
        raise EnvironmentUnavailable("监听进程没有运行 ComfyUI 入口。")
    # A relative main.py is only admissible with the launcher's independent
    # process proof and its installation-directory check via /internal/folder_paths.
    if main.is_absolute():
        root = _directory(argv[0]).parent
    elif expected_root is not None:
        root = expected_root
    else:
        raise EnvironmentUnavailable("请使用 main.py 的绝对路径启动，或通过启动器核实 ComfyUI 目录。")
    if expected_root is not None and not root.samefile(expected_root):
        raise EnvironmentUnavailable("工作台与启动器所选的 ComfyUI 目录不符。")
    if not (root / "main.py").is_file() or not (root / "folder_paths.py").is_file():
        raise EnvironmentUnavailable("无法确认 ComfyUI 安装目录。")
    flags = {"--base-directory", "--output-directory"}
    overrides = {}
    args = iter(argv[1:])
    for raw in args:
        flag, separator, value = raw.partition("=")
        if flag in flags:
            overrides[flag] = _directory(value if separator else next(args, ""))
        elif flag.startswith("--") and any(name.startswith(flag) for name in flags):
            raise EnvironmentUnavailable("无法确认缩写目录参数，请使用完整参数名。")
    base = overrides.get("--base-directory", root)
    return root, base, overrides.get("--output-directory", base / "output")


def _fingerprint(roots: tuple[Path, ...]) -> str:
    # No marker in ComfyUI. A new directory at the same textual path must
    # invalidate old records. POSIX ctime changes on every file creation.
    keys = []
    for directory in roots:
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
            raise EnvironmentUnavailable("无法确认生成环境目录的持久身份。")
        birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else None)
        keys.append((info.st_dev, info.st_ino, birth))
    return "comfy-v1:" + hashlib.sha256(json.dumps(keys, separators=(",", ":")).encode()).hexdigest()


_PROBE_ERRORS = (OSError, ValueError, IndexError, image_location.ImageLocationError)


class GenerationEnvironment:
    """Pin a single process incarnation. A restart needs fresh negotiation."""
    def __init__(self, url: str, *, root: str | None = None, pid: int | None = None, started: int | None = None):
        parsed = urlsplit(url)
        if parsed.path.strip("/") or not 1 <= (parsed.port or 80) <= 65535:
            raise EnvironmentUnavailable("请提供直连本地 ComfyUI 的地址。")
        self.port = parsed.port or 80
        self.expected_root = _directory(root) if root else None
        if any(value is not None for value in (root, pid, started)) and not (root and pid and started):
            raise EnvironmentUnavailable("启动器提供的生成环境进程身份不完整。")
        self.expected_process = (pid, started) if root else None
        self.listener: Listener | None = None
        self.roots: tuple[Path, ...] = ()
        self.identity: str | None = None

    def _inspect(self) -> Listener:
        current = _listener(self.port)
        if (self.expected_process and (current.pid, current.started) != self.expected_process
                or self.listener is not None and current != self.listener):
            raise EnvironmentUnavailable("生成环境监听进程已变化，请在启动器重新核对连接。")
        return current

    def check_request(self, *, probe: bool) -> None:
        try:
            process = self._inspect()
            if self.identity is not None:
                if self.identity != _fingerprint(self.roots):
                    raise EnvironmentUnavailable("生成环境或输出目录已被更换，已停止使用原连接。")
            elif not probe:
                raise EnvironmentUnavailable("生成环境身份尚未核实。")
            self.listener = process
        except _PROBE_ERRORS as error:
            raise EnvironmentUnavailable("无法核实本机生成环境或输出目录。") from error

    def confirm(self, stats: dict[str, Any]) -> str:
        try:
            process = self._inspect()
            system = stats.get("system")
            if not isinstance(system, dict) or system.get("os") != sys.platform:
                raise EnvironmentUnavailable("当前监听进程未提供可信的本机 ComfyUI 状态。")
            argv = system.get("argv")
            if not isinstance(argv, list) or not argv or len(argv) > 512 or any(
                    not isinstance(item, str) or "\0" in item for item in argv):
                raise EnvironmentUnavailable("无法确认 ComfyUI 启动参数。")
            flags = {"-u", "-B", "-E", "-I", "-s", "-S", "-O", "-OO"}
            command = process.command
            if (not re.fullmatch(r"python(?:w|[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?", Path(process.executable).name, re.I)
                    or len(command) <= len(argv) or command[-len(argv):] != tuple(argv)
                    or any(arg not in flags for arg in command[1:-len(argv)])):
                raise EnvironmentUnavailable("ComfyUI 启动参数与实际监听进程不一致。")
            roots = _roots(argv, self.expected_root)
            identity = _fingerprint(roots)
            if self.identity and self.identity != identity:
                raise EnvironmentUnavailable("生成环境或输出目录已被更换。")
            self.roots, self.identity = roots, identity
            return identity
        except _PROBE_ERRORS as error:
            raise EnvironmentUnavailable("无法核实生成环境来源，请检查启动目录和输出目录。") from error
