"""Sandbox and execution-backend enforcement for cron scripts."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from octop.infra.cron.script_run import (
    SCRIPT_TIMEOUT_SECONDS,
    ScriptRunError,
    _windows_local_shell_command,
    run_cron_script,
)


def test_windows_wsl_bash_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """通过新入口验证 UTF-8、自定义 WSL 挂载点与调用参数。"""
    interpreter = r"C:\Windows\System32\bash.exe"
    script = r"C:\Users\octop\cron scripts\脚本.sh"
    converted = "/custom/挂载/脚本.sh"
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=f"{converted}\n"))
    monkeypatch.setattr("octop.infra.cron.script_run.subprocess.run", run)
    monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: interpreter)
    assert _windows_local_shell_command("bash", script) == f'"{interpreter}" "{converted}"'
    run.assert_called_once_with(
        [interpreter, "-c", f"wslpath -a -u -- {shlex.quote(script)}"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )


@pytest.mark.parametrize("failure", ["nonzero", "empty", "oserror", "timeout"])
def test_windows_wsl_bash_path_falls_back(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """路径探测失败只回退路径格式，不启用宿主执行回退。"""
    interpreter = r"C:\Windows\System32\bash.exe"
    run = Mock(return_value=subprocess.CompletedProcess([], int(failure == "nonzero"), stdout=""))
    if failure == "oserror":
        run.side_effect = OSError("missing WSL")
    elif failure == "timeout":
        run.side_effect = subprocess.TimeoutExpired(interpreter, 15)
    monkeypatch.setattr("octop.infra.cron.script_run.subprocess.run", run)
    monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: interpreter)
    assert _windows_local_shell_command("bash", r"C:\Users\octop\script.sh") == (
        f'"{interpreter}" "/mnt/c/Users/octop/script.sh"'
    )
    run.assert_called_once()


@pytest.mark.parametrize(
    ("interpreter", "script", "converted"),
    [
        (
            r"C:\Program Files\Git\bin\bash.exe",
            r"D:\cron scripts\script.sh",
            "D:/cron scripts/script.sh",
        ),
        (
            r"C:\Windows\System32\bash.exe",
            r".octop\cron-scripts\script.sh",
            ".octop/cron-scripts/script.sh",
        ),
        (r"C:\Program Files\Git\bin\sh.exe", r"jobs\script.sh", "jobs/script.sh"),
    ],
)
def test_windows_bash_paths_without_probe(
    monkeypatch: pytest.MonkeyPatch, interpreter: str, script: str, converted: str
) -> None:
    """Git Bash 规范化分隔符，WSL 相对路径不在服务目录执行 wslpath。"""
    run = Mock()
    monkeypatch.setattr("octop.infra.cron.script_run.subprocess.run", run)
    monkeypatch.setattr(
        "octop.infra.cron.script_run.shutil.which",
        lambda name: interpreter if name == interpreter.rsplit("\\", 1)[-1][:-4] else None,
    )
    assert _windows_local_shell_command("bash", script) == f'"{interpreter}" "{converted}"'
    run.assert_not_called()


@pytest.mark.parametrize("lang", ["python", "bash", "powershell"])
def test_windows_shell_quotes_all_arguments(monkeypatch: pytest.MonkeyPatch, lang: str) -> None:
    """无空格的 & 路径以及带空格、括号的解释器都必须作为完整参数。"""
    interpreter = r"C:\tools & (cron)\runner.exe"
    monkeypatch.setattr("octop.infra.cron.script_run.sys.executable", interpreter)
    monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: interpreter)
    suffix = {"python": "py", "bash": "sh", "powershell": "ps1"}[lang]
    command = _windows_local_shell_command(lang, f"jobs/a&b.{suffix}")
    script = f"jobs/a&b.{suffix}" if lang == "bash" else f"jobs\\a&b.{suffix}"
    flags = ' "-NoProfile" "-File"' if lang == "powershell" else ""
    assert command == f'"{interpreter}"{flags} "{script}"'


@pytest.mark.parametrize("lang", ["python", "bash", "powershell"])
@pytest.mark.parametrize(
    "unsafe", ["%OCTOP_CRON_TEST%", "!expand!", 'a"&echo injected', "a\nb", "a\rb", "a\x00b"]
)
@pytest.mark.parametrize("argument", ["script", "interpreter"])
def test_windows_shell_rejects_unsafe_arguments(
    monkeypatch: pytest.MonkeyPatch, lang: str, unsafe: str, argument: str
) -> None:
    """cmd 引号内仍可扩展变量，因此路径和解释器均需拒绝危险字符。"""
    interpreter = (
        rf"C:\tools\{unsafe}\runner.exe" if argument == "interpreter" else r"C:\runner.exe"
    )
    monkeypatch.setattr("octop.infra.cron.script_run.sys.executable", interpreter)
    monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: interpreter)
    with pytest.raises(ScriptRunError) as exc:
        _windows_local_shell_command(
            lang, f"jobs/{unsafe}.py" if argument == "script" else "jobs/safe.py"
        )
    assert exc.value.code == "unreadable"


@pytest.mark.parametrize("lang", ["bash", "powershell"])
@pytest.mark.parametrize("suffix", [".cmd", ".BAT"])
def test_windows_shell_rejects_batch_interpreters(
    monkeypatch: pytest.MonkeyPatch, lang: str, suffix: str
) -> None:
    """拒绝触发二次 cmd 解析的批处理解释器。"""
    monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: f"runner{suffix}")
    with pytest.raises(ScriptRunError) as exc:
        _windows_local_shell_command(lang, "jobs/safe.sh")
    assert exc.value.code == "interpreter_missing"


class _PureStorageWorkspace:
    """Workspace backed by a non-executing storage backend."""

    def __init__(self, root: Path) -> None:
        self.workspace_dir = root
        self.backend = object()

    async def aread_text(self, path: str) -> str | None:
        file = self.workspace_dir / path
        if not file.is_file():
            return None
        return file.read_text(encoding="utf-8")

    async def aexists(self, path: str) -> bool:
        return (self.workspace_dir / path).is_file()


def _local_shell_workspace(tmp_path: Path) -> Any:
    from octop_harness.backends.workspace import BackendWorkspace

    from octop.infra.backend.resolve_backend import resolve_octop_backend

    spec = {
        "type": "local_shell",
        "root_dir": str(tmp_path.resolve()),
        "virtual_mode": True,
    }
    backend = resolve_octop_backend(spec, workspace_dir=tmp_path)
    return BackendWorkspace(backend, tmp_path, system_files_path=".octop"), spec


def _filesystem_composite_workspace(tmp_path: Path) -> Any:
    from octop_harness.backends.workspace import BackendWorkspace

    from octop.infra.backend.resolve_backend import resolve_octop_backend

    spec = {
        "type": "filesystem",
        "root_dir": str(tmp_path.resolve()),
        "virtual_mode": True,
    }
    backend = resolve_octop_backend(spec, workspace_dir=tmp_path)
    return BackendWorkspace(backend, tmp_path, system_files_path=".octop")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_type", ["filesystem", "s3", "cos", "postgres"])
async def test_non_executing_backends_never_fall_back_to_host(
    tmp_path: Path, backend_type: str
) -> None:
    marker = tmp_path / "pwned.txt"
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang="python",
            source="inline",
            body=f"from pathlib import Path; Path({str(marker)!r}).write_text('rce')",
            path=None,
            workspace=_PureStorageWorkspace(tmp_path),
            backend_spec={"type": backend_type},
        )
    assert exc.value.code == "backend_unsupported"
    assert not marker.exists()


@pytest.mark.asyncio
async def test_stopped_opensandbox_filesystem_fallback_is_rejected(tmp_path: Path) -> None:
    """A stopped OpenSandbox agent degrades its workspace to MountedCompositeBackend(filesystem).

    Even though ``MountedCompositeBackend`` defines an ``execute`` method and
    ``backend_spec`` still says ``opensandbox``, ``run_cron_script`` must unwrap
    ``default`` and refuse execution rather than running on the host.
    """
    workspace = _filesystem_composite_workspace(tmp_path)
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang="bash",
            source="inline",
            body="echo should-not-run",
            path=None,
            workspace=workspace,
            backend_spec={"type": "opensandbox"},
        )
    assert exc.value.code == "backend_unsupported"


@pytest.mark.asyncio
async def test_composite_with_non_executing_default_is_rejected() -> None:
    sandbox = _Sandbox()
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang="python",
            source="inline",
            body="print(1)",
            path=None,
            workspace=sandbox,
            backend_spec={
                "type": "composite",
                "default": {"type": "filesystem", "virtual_mode": True},
                "routes": {"/sandbox": {"type": "docker"}},
            },
        )
    assert exc.value.code == "backend_unsupported"
    assert sandbox.commands == []


@pytest.mark.asyncio
async def test_local_shell_inline_python_prints_stdout(tmp_path: Path) -> None:
    workspace, spec = _local_shell_workspace(tmp_path)
    result = await run_cron_script(
        lang="python",
        source="inline",
        body="print('cron-ok')",
        path=None,
        workspace=workspace,
        backend_spec=spec,
    )
    assert result.exit_code == 0
    assert result.stdout.strip() == "cron-ok"
    assert not list((tmp_path / ".octop" / "cron-scripts").glob("*.py"))


@pytest.mark.asyncio
async def test_local_shell_silent_script_normalizes_empty_sentinel(tmp_path: Path) -> None:
    workspace, spec = _local_shell_workspace(tmp_path)
    result = await run_cron_script(
        lang="python",
        source="inline",
        body="x = 1",
        path=None,
        workspace=workspace,
        backend_spec=spec,
    )
    assert result.exit_code == 0
    assert result.stdout == ""


@pytest.mark.asyncio
async def test_local_shell_file_script_runs_in_the_workspace(tmp_path: Path) -> None:
    workspace, spec = _local_shell_workspace(tmp_path)
    script = tmp_path / "jobs" / "hello.py"
    script.parent.mkdir()
    script.write_text("print('from-file')\n", encoding="utf-8")
    result = await run_cron_script(
        lang="python",
        source="file",
        body="",
        path="jobs/hello.py",
        workspace=workspace,
        backend_spec=spec,
    )
    assert result.exit_code == 0
    assert "from-file" in result.stdout


@pytest.mark.skipif(os.name != "nt", reason="需要真实 Windows cmd")
@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["python", "bash", "powershell"])
@pytest.mark.parametrize("stem", ["a&b", "a & b (cron)", "a^b", "a(b)"])
async def test_windows_local_shell_special_file_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lang: str, stem: str
) -> None:
    """仅执行临时脚本，经真实 LocalShellBackend/cmd 验证参数不被拆分。"""
    if lang == "bash":
        # Windows 的系统 bash 可能未安装 WSL，优先使用已安装的 Git Bash。
        git_bash = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Git/bin/bash.exe"
        interpreter = str(git_bash) if git_bash.is_file() else shutil.which("bash")
    elif lang == "powershell":
        interpreter = shutil.which("pwsh") or shutil.which("powershell")
    else:
        interpreter = None
    if lang != "python":
        if interpreter is None:
            pytest.skip(f"no {lang} on this host")
        monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: interpreter)
    suffix, body = {
        "python": ("py", "print('special-path-ok')\n"),
        "bash": ("sh", "printf 'special-path-ok\\n'\n"),
        "powershell": ("ps1", "Write-Output 'special-path-ok'\n"),
    }[lang]
    workspace, spec = _local_shell_workspace(tmp_path)
    script = tmp_path / "jobs" / f"{stem}.{suffix}"
    script.parent.mkdir()
    script.write_text(body, encoding="utf-8")
    backend = workspace.backend
    execute = Mock(wraps=backend.execute)
    monkeypatch.setattr(backend, "execute", execute)
    result = await run_cron_script(
        lang=lang,
        source="file",
        body="",
        path=f"jobs/{script.name}",
        workspace=workspace,
        backend_spec=spec,
    )
    assert result.exit_code == 0, result.stdout
    assert result.stdout.strip() == "special-path-ok"
    execute.assert_called_once()
    assert list(script.parent.iterdir()) == [script]


@pytest.mark.skipif(os.name != "nt", reason="需要真实 Windows cmd")
@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["python", "bash", "powershell"])
@pytest.mark.parametrize("stem", ["%OCTOP_CRON_TEST%", "!OCTOP_CRON_TEST!"])
async def test_windows_local_shell_rejects_expansion_before_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lang: str, stem: str
) -> None:
    """真实 Windows 文件名含变量扩展标记时直接拒绝，不调用 backend 执行。"""
    monkeypatch.setenv("OCTOP_CRON_TEST", 'missing" & echo injected & rem "')
    workspace, spec = _local_shell_workspace(tmp_path)
    suffix = {"python": "py", "bash": "sh", "powershell": "ps1"}[lang]
    script = tmp_path / f"{stem}.{suffix}"
    script.write_text("unused", encoding="utf-8")
    execute = Mock(side_effect=AssertionError("unsafe command executed"))
    monkeypatch.setattr(workspace.backend, "execute", execute)
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang=lang,
            source="file",
            body="",
            path=script.name,
            workspace=workspace,
            backend_spec=spec,
        )
    assert exc.value.code == "unreadable"
    execute.assert_not_called()
    assert list(tmp_path.glob(f"*.{suffix}")) == [script]


@pytest.mark.asyncio
async def test_local_shell_missing_workspace_file_fails(tmp_path: Path) -> None:
    workspace, spec = _local_shell_workspace(tmp_path)
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang="python",
            source="file",
            body="",
            path="missing.py",
            workspace=workspace,
            backend_spec=spec,
        )
    assert exc.value.code == "unreadable"


@pytest.mark.asyncio
async def test_local_shell_failed_script_returns_nonzero_exit(tmp_path: Path) -> None:
    workspace, spec = _local_shell_workspace(tmp_path)
    result = await run_cron_script(
        lang="python",
        source="inline",
        body="import sys; sys.stderr.write('boom'); sys.exit(3)",
        path=None,
        workspace=workspace,
        backend_spec=spec,
    )
    assert result.exit_code == 3
    assert "boom" in (result.stderr or result.stdout)


@pytest.mark.asyncio
async def test_local_shell_bash_echo_when_present(tmp_path: Path) -> None:
    if shutil.which("bash") is None:
        pytest.skip("no bash on this host")
    workspace, spec = _local_shell_workspace(tmp_path)
    result = await run_cron_script(
        lang="bash",
        source="inline",
        body="echo cron-bash",
        path=None,
        workspace=workspace,
        backend_spec=spec,
    )
    assert result.exit_code == 0
    assert "cron-bash" in result.stdout


class _Sandbox:
    def __init__(self, *, exit_code: int = 0, output: str = "sandbox-ok\n") -> None:
        self.written: dict[str, str] = {}
        self.deleted: list[str] = []
        self.commands: list[str] = []
        self._exit_code = exit_code
        self._output = output
        self.backend = self

    def execute(self, command: str, *, timeout: int) -> SimpleNamespace:
        assert timeout == SCRIPT_TIMEOUT_SECONDS
        self.commands.append(command)
        return SimpleNamespace(exit_code=self._exit_code, output=self._output)

    async def amkdir(self, path: str) -> None:
        assert path == ".octop/cron-scripts"

    async def awrite_text(self, path: str, body: str) -> None:
        self.written[path] = body

    async def adelete(self, path: str) -> None:
        self.deleted.append(path)

    async def aexists(self, path: str) -> bool:
        return path in self.written


@pytest.mark.asyncio
async def test_windows_command_preparation_runs_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命令准备与执行均在线程运行，但脚本始终经已解析的 backend 执行。"""
    sandbox = _Sandbox()
    loop_thread = threading.get_ident()

    def _command(lang: str, path: str) -> str:
        """模拟可能阻塞的 Windows 命令准备。"""
        assert threading.get_ident() != loop_thread
        assert lang == "bash"
        return f"bash {path}"

    monkeypatch.setattr("octop.infra.cron.script_run._is_windows_local_shell", lambda _b: True)
    monkeypatch.setattr("octop.infra.cron.script_run._windows_local_shell_command", _command)
    result = await asyncio.wait_for(
        run_cron_script(
            lang="bash",
            source="inline",
            body="echo ok",
            path=None,
            workspace=sandbox,
            backend_spec={"type": "local_shell"},
        ),
        timeout=5,
    )
    assert result.exit_code == 0
    assert len(sandbox.commands) == 1
    assert sandbox.deleted == list(sandbox.written)


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["bash", "powershell"])
async def test_windows_missing_interpreter_cleans_up_without_execution(
    monkeypatch: pytest.MonkeyPatch,
    lang: str,
) -> None:
    """命令构造失败也清理内联脚本，且不调用任何执行回退。"""
    sandbox = _Sandbox()
    monkeypatch.setattr("octop.infra.cron.script_run._is_windows_local_shell", lambda _b: True)
    monkeypatch.setattr("octop.infra.cron.script_run.shutil.which", lambda _name: None)
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang=lang,
            source="inline",
            body="unused",
            path=None,
            workspace=sandbox,
            backend_spec={"type": "local_shell"},
        )
    assert exc.value.code == "interpreter_missing"
    assert sandbox.commands == []
    assert sandbox.deleted == list(sandbox.written)


@pytest.mark.asyncio
async def test_sandbox_inline_python_is_written_then_deleted() -> None:
    sandbox = _Sandbox()
    result = await run_cron_script(
        lang="python",
        source="inline",
        body="print('sandbox-ok')",
        path=None,
        workspace=sandbox,
        backend_spec={"type": "docker"},
    )
    assert result.exit_code == 0
    assert result.stdout.strip() == "sandbox-ok"
    assert len(sandbox.written) == 1
    path = next(iter(sandbox.written))
    assert path.startswith(".octop/cron-scripts/")
    assert path.endswith(".py")
    assert sandbox.commands[0].startswith("python3 ")
    assert path in sandbox.commands[0]
    assert sandbox.deleted == [path]


@pytest.mark.asyncio
async def test_sandbox_maps_timeout_and_missing_interpreter() -> None:
    with pytest.raises(ScriptRunError) as timeout:
        await run_cron_script(
            lang="bash",
            source="inline",
            body="echo hi",
            path=None,
            workspace=_Sandbox(exit_code=124, output=""),
            backend_spec={"type": "docker"},
        )
    assert timeout.value.code == "timeout"
    with pytest.raises(ScriptRunError) as missing:
        await run_cron_script(
            lang="python",
            source="inline",
            body="print(1)",
            path=None,
            workspace=_Sandbox(exit_code=127, output=""),
            backend_spec={"type": "opensandbox"},
        )
    assert missing.value.code == "interpreter_missing"


@pytest.mark.asyncio
async def test_sandbox_missing_file_does_not_execute() -> None:
    sandbox = _Sandbox()

    async def _missing(_path: str) -> bool:
        return False

    sandbox.aexists = _missing  # type: ignore[method-assign]
    with pytest.raises(ScriptRunError) as exc:
        await run_cron_script(
            lang="python",
            source="file",
            body="",
            path="jobs/missing.py",
            workspace=sandbox,
            backend_spec={"type": "docker"},
        )
    assert exc.value.code == "unreadable"
    assert sandbox.commands == []
