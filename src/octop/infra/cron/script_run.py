"""Run one cron script strictly inside the agent's execution backend."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any

from octop.infra.backend.resolver import backend_spec_can_execute_script
from octop.infra.utils.ulid import new_ulid

SCRIPT_TIMEOUT_SECONDS = 120
_OUTPUT_LIMIT = 100_000
_SUFFIX = {"python": ".py", "bash": ".sh", "powershell": ".ps1"}
_EMPTY_SHELL_SENTINEL = "<no output>"


class ScriptRunError(Exception):
    """A script could not be started.

    ``code`` is ``backend_unsupported``, ``interpreter_missing``, ``timeout``,
    or ``unreadable``.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ScriptRunResult:
    exit_code: int
    stdout: str
    stderr: str


def _clip(text: str) -> str:
    if len(text) <= _OUTPUT_LIMIT:
        return text
    return text[:_OUTPUT_LIMIT]


def _sandbox_command(lang: str, path: str) -> str:
    quoted = shlex.quote(path)
    if lang == "python":
        return f"python3 {quoted}"
    if lang == "bash":
        return f"bash {quoted}"
    return (
        "if command -v pwsh >/dev/null 2>&1; then "
        f"pwsh -NoProfile -File {quoted}; "
        "elif command -v powershell >/dev/null 2>&1; then "
        f"powershell -NoProfile -File {quoted}; "
        "else exit 127; fi"
    )


def _windows_bash_path(interpreter: str, path: str) -> str:
    """转换 Windows Bash 路径；相对路径仍由执行 backend 的工作目录解析。"""
    normalized = interpreter.replace("/", "\\").lower()
    if normalized.endswith("\\windows\\system32\\bash.exe") and PureWindowsPath(path).is_absolute():
        result: subprocess.CompletedProcess[str] | None
        try:
            result = subprocess.run(
                [interpreter, "-c", f"wslpath -a -u -- {shlex.quote(path)}"],
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        drive, separator, tail = path.partition(":")
        if len(drive) == 1 and separator:
            return f"/mnt/{drive.lower()}{tail.replace(chr(92), '/')}"
    return path.replace("\\", "/")


def _windows_cmd_arg(value: str) -> str:
    """强制引用 cmd 参数；拒绝引号、变量扩展和控制字符，避免二次解释。"""
    if any(char in value for char in '"%!') or any(ord(char) < 32 for char in value):
        raise ScriptRunError("unreadable", value)
    # 保留 CRT 参数解析中的尾部反斜杠，不让它转义闭合引号。
    trailing = len(value) - len(value.rstrip("\\"))
    return '"' + value + "\\" * trailing + '"'


def _windows_local_shell_command(lang: str, path: str) -> str:
    """构造 Windows LocalShell 命令，不替代 backend 执行或提供宿主回退。"""
    # 在 WSL 路径探测前也验证原始路径；cmd 在双引号内仍会扩展 % 和 !。
    _windows_cmd_arg(path)
    win_path = str(PureWindowsPath(path))
    if lang == "python":
        argv = [sys.executable, win_path]
    elif lang == "bash":
        found = shutil.which("bash") or shutil.which("sh")
        if not found:
            raise ScriptRunError("interpreter_missing", "bash")
        argv = [found, _windows_bash_path(found, path)]
    else:
        found = shutil.which("pwsh") or shutil.which("powershell")
        if not found:
            raise ScriptRunError("interpreter_missing", "powershell")
        argv = [found, "-NoProfile", "-File", win_path]
    # 批处理解释器会触发 cmd 二次解析，不能沿用原生可执行文件的引用规则。
    if PureWindowsPath(argv[0]).suffix.lower() in {".bat", ".cmd"}:
        raise ScriptRunError("interpreter_missing", lang)
    return " ".join(_windows_cmd_arg(arg) for arg in argv)


def _is_windows_local_shell(exec_backend: Any) -> bool:
    if os.name != "nt":
        return False
    from deepagents.backends import LocalShellBackend

    return isinstance(exec_backend, LocalShellBackend)


def _resolve_sandbox_execute(backend: Any) -> tuple[Any, Any] | None:
    """Return ``(exec_backend, execute_fn)`` when *backend* genuinely supports execution.

    ``CompositeBackend`` defines an ``execute`` method even when its ``default``
    is a non-executing ``FilesystemBackend``; unwrap ``default`` first so pure
    storage or stopped-sandbox fallbacks are never mistaken for sandboxes.
    """
    if backend is None:
        return None
    from deepagents.backends import CompositeBackend
    from deepagents.backends.protocol import SandboxBackendProtocol

    current = backend
    while isinstance(current, CompositeBackend):
        current = current.default
    if isinstance(current, SandboxBackendProtocol):
        return current, current.execute
    execute = getattr(current, "execute", None)
    if callable(execute):
        return current, execute
    return None


async def run_cron_script(
    *,
    lang: str,
    source: str,
    body: str,
    path: str | None,
    workspace: Any,
    backend_spec: Any = None,
) -> ScriptRunResult:
    """Execute one script inside the agent's execution backend.

    Pure storage backends (``filesystem``, object storage, ``postgres``) and
    stopped remote sandboxes have no host fallback and raise
    ``ScriptRunError('backend_unsupported')``.
    """
    resolved = _resolve_sandbox_execute(getattr(workspace, "backend", None))
    if resolved is None or (
        backend_spec is not None and not backend_spec_can_execute_script(backend_spec)
    ):
        raise ScriptRunError("backend_unsupported")
    exec_backend, execute = resolved
    return await _run_via_execute(
        workspace,
        exec_backend,
        execute,
        lang=lang,
        source=source,
        body=body,
        path=path,
    )


async def _run_via_execute(
    workspace: Any,
    exec_backend: Any,
    execute: Any,
    *,
    lang: str,
    source: str,
    body: str,
    path: str | None,
) -> ScriptRunResult:
    cleanup: str | None = None
    if source == "file":
        target = path or ""
        exists = getattr(workspace, "aexists", None)
        if callable(exists) and not await exists(target):
            raise ScriptRunError("unreadable", target)
    else:
        target = f".octop/cron-scripts/{new_ulid()}{_SUFFIX.get(lang, '.txt')}"
        mkdir = getattr(workspace, "amkdir", None)
        if callable(mkdir):
            await mkdir(".octop/cron-scripts")
        await workspace.awrite_text(target, body)
        cleanup = target
    try:
        # Windows 路径转换可能调用 wslpath，避免阻塞事件循环。
        command = (
            await asyncio.to_thread(_windows_local_shell_command, lang, target)
            if _is_windows_local_shell(exec_backend)
            else _sandbox_command(lang, target)
        )
        result = await asyncio.to_thread(execute, command, timeout=SCRIPT_TIMEOUT_SECONDS)
    finally:
        if cleanup:
            delete = getattr(workspace, "adelete", None)
            if callable(delete):
                with contextlib.suppress(Exception):
                    await delete(cleanup)
    raw_code = getattr(result, "exit_code", None)
    exit_code = 0 if raw_code is None else int(raw_code)
    raw_output = str(getattr(result, "output", "") or "")
    if exit_code == 0 and raw_output.strip() == _EMPTY_SHELL_SENTINEL:
        raw_output = ""
    output = _clip(raw_output)
    if exit_code == 124:
        raise ScriptRunError("timeout", str(SCRIPT_TIMEOUT_SECONDS))
    if exit_code == 127:
        raise ScriptRunError("interpreter_missing", lang)
    return ScriptRunResult(exit_code=exit_code, stdout=output, stderr="")
