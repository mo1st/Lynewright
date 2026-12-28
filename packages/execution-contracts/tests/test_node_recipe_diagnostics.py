"""Exercise the actual embedded recipe functions without running source builds."""
import ast
import io
import json
import os
import signal
import stat
import subprocess

import pytest

from execution_contracts.node_recipe import BUILD_SCRIPT


@pytest.mark.parametrize("returncode", [2, -9])
def test_recipe_retains_command_status_and_log(tmp_path, monkeypatch, capsys, returncode):
    class Process:
        pid = 4321
        stdout = io.BytesIO(b"compiler diagnostic\n")

        def wait(self):
            return returncode

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(os, "killpg", lambda *a: None, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(os, "O_NOFOLLOW", getattr(os, "O_NOFOLLOW", 0), raising=False)
    functions = [node for node in ast.parse(BUILD_SCRIPT).body
                 if isinstance(node, ast.FunctionDef) and node.name in {"run", "report_failure"}]
    namespace = dict(os=os, signal=signal, stat=stat, subprocess=subprocess, json=json,
                     work=tmp_path, cwd=tmp_path, environment={}, log_bytes=0)
    exec(compile(ast.Module(body=functions, type_ignores=[]), "recipe-functions", "exec"), namespace)
    # The reporter uses its production absolute path; redirect only that read.
    original_open = os.open
    monkeypatch.setattr(os, "open", lambda path, flags: original_open(tmp_path / "build.log", flags))
    with pytest.raises(subprocess.CalledProcessError) as caught:
        namespace["run"](["npm", "run", "build"])
    namespace["report_failure"](type(caught.value), caught.value, None)
    report = json.loads(capsys.readouterr().out)
    assert report["command_returncode"] == returncode
    assert report["command_signal"] == (9 if returncode == -9 else None)
    assert report["command"] == ["npm", "run", "build"]
    assert report["bounded_log"] == "compiler diagnostic\n"
    assert report["error_message"]


def runtime_installer(tmp_path, run):
    inputs = {"package.json": b'{"name":"fixture"}', "package-lock.json": b'{"lockfileVersion":3}'}
    for name, content in inputs.items():
        (tmp_path / name).write_bytes(content)
    function = next(node for node in ast.parse(BUILD_SCRIPT).body
                    if isinstance(node, ast.FunctionDef) and node.name == "install_runtime_dependencies")
    namespace = dict(cwd=tmp_path, package_inputs=inputs, run=run)
    exec(compile(ast.Module(body=[function], type_ignores=[]), "runtime-installer", "exec"), namespace)
    return namespace["install_runtime_dependencies"]


def test_runtime_install_uses_pinned_offline_production_dependencies(tmp_path):
    commands = []
    install = runtime_installer(tmp_path, commands.append)
    install()
    assert len(commands) == 1
    command = commands[0]
    assert command[:2] == ["npm", "ci"]
    assert {"--offline", "--ignore-scripts", "--engine-strict", "--omit=dev",
            "--include=optional", "--include=peer", "--no-audit", "--no-fund"} <= set(command)
    assert "--include=dev" not in command


@pytest.mark.parametrize("name", ["package.json", "package-lock.json"])
def test_runtime_install_rejects_build_mutated_dependency_metadata(tmp_path, name):
    commands = []
    install = runtime_installer(tmp_path, commands.append)
    (tmp_path / name).write_text("{}")
    with pytest.raises(RuntimeError, match="source_build_dependency_metadata_changed"):
        install()
    assert commands == []
