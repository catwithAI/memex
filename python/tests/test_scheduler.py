"""Unit tests for the LaunchAgent scheduler (no real launchctl is touched)."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

import pytest

import memex.scheduler as scheduler
from memex.config import Config, DigestionConfig
from memex.scheduler import (
    DEFAULT_L1_INTERVAL_SEC,
    DEFAULT_L2_HOUR,
    DEFAULT_L2_MINUTE,
    L1_LABEL,
    L2_LABEL,
    build_l1_plist,
    build_l2_plist,
    current_uid,
    get_schedule_status,
    install_schedules,
    plist_path,
    resolve_launch_agents_dir,
    resolve_memex_command,
    resolve_python_executable,
    uninstall_schedules,
)


# ------------------------------------------------------------------ utilities
def make_config(tmp_path: Path) -> Config:
    return Config(data_dir=tmp_path / "data")


def read_plist(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return plistlib.load(handle)


class FakeRunner:
    """Records commands and returns harmless CompletedProcess results."""

    def __init__(
        self,
        *,
        bootout_code: int = 113,
        bootstrap_code: int = 0,
        print_code: int = 0,
        stdout: str = "",
        stderr: str = "",
        error: OSError | None = None,
    ) -> None:
        self.bootout_code = bootout_code
        self.bootstrap_code = bootstrap_code
        self.print_code = print_code
        self.stdout = stdout
        self.stderr = stderr
        self.error = error
        self.calls: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, argv: Sequence[str], **kwargs: Any) -> Any:
        command = list(argv)
        self.calls.append(command)
        self.kwargs.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        if command[1] == "bootout":
            code = self.bootout_code
        elif command[1] == "bootstrap":
            code = self.bootstrap_code
        else:
            code = self.print_code
        return subprocess.CompletedProcess(
            command, code, stdout=self.stdout, stderr=self.stderr
        )

    def subcommands(self) -> list[str]:
        return [call[1] for call in self.calls]


# ------------------------------------------------------------------ constants
def test_constants_match_design_document() -> None:
    assert L1_LABEL == "com.memex.digest-l1"
    assert L2_LABEL == "com.memex.digest-l2"
    assert DEFAULT_L1_INTERVAL_SEC == 3600
    assert DEFAULT_L2_HOUR == 23
    assert DEFAULT_L2_MINUTE == 30


# --------------------------------------------------------------------- paths
def test_resolve_python_executable_prefers_current_interpreter() -> None:
    assert resolve_python_executable() == sys.executable
    assert resolve_python_executable("/opt/venv/bin/python") == "/opt/venv/bin/python"
    # An explicit empty value falls back to the running interpreter.
    assert resolve_python_executable("") == sys.executable


def test_resolve_memex_command_uses_module_invocation() -> None:
    assert resolve_memex_command("/opt/venv/bin/python") == [
        "/opt/venv/bin/python",
        "-m",
        "memex",
    ]


def test_resolve_launch_agents_dir_default_and_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert resolve_launch_agents_dir() == tmp_path / "home" / "Library" / "LaunchAgents"
    assert resolve_launch_agents_dir("~/agents") == tmp_path / "home" / "agents"
    assert resolve_launch_agents_dir(tmp_path / "custom") == tmp_path / "custom"


def test_plist_path(tmp_path: Path) -> None:
    assert plist_path(tmp_path, L1_LABEL) == tmp_path / f"{L1_LABEL}.plist"


# -------------------------------------------------------------- plist builders
def test_build_l1_plist_defaults(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    value = build_l1_plist(config, python_executable="/fake/python")

    assert value == {
        "Label": "com.memex.digest-l1",
        "ProgramArguments": ["/fake/python", "-m", "memex", "digest"],
        "StartInterval": 3600,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "RunAtLoad": False,
        "EnvironmentVariables": {"MEMEX_DATA_DIR": str(config.data_dir)},
        "StandardOutPath": str(config.data_dir / "digest-l1.log"),
        "StandardErrorPath": str(config.data_dir / "digest-l1.log"),
    }
    assert "StartCalendarInterval" not in value


def test_build_l1_plist_custom_interval(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    value = build_l1_plist(config, interval_sec=600, python_executable="/venv/python")
    assert value["StartInterval"] == 600
    assert value["ProgramArguments"][0] == "/venv/python"


def test_build_l2_plist_defaults(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    value = build_l2_plist(config, python_executable="/fake/python")

    assert value == {
        "Label": "com.memex.digest-l2",
        "ProgramArguments": ["/fake/python", "-m", "memex", "consolidate"],
        "StartCalendarInterval": {"Hour": 23, "Minute": 30},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "RunAtLoad": False,
        "EnvironmentVariables": {"MEMEX_DATA_DIR": str(config.data_dir)},
        "StandardOutPath": str(config.data_dir / "digest-l2.log"),
        "StandardErrorPath": str(config.data_dir / "digest-l2.log"),
    }
    assert "StartInterval" not in value


def test_build_l2_plist_custom_time(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    value = build_l2_plist(config, hour=7, minute=5, python_executable="/venv/python")
    assert value["StartCalendarInterval"] == {"Hour": 7, "Minute": 5}
    assert value["ProgramArguments"] == [
        "/venv/python",
        "-m",
        "memex",
        "consolidate",
    ]


def test_built_plists_are_serializable_by_plistlib(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    for value in (
        build_l1_plist(config, python_executable="/fake/python"),
        build_l2_plist(config, python_executable="/fake/python"),
    ):
        encoded = plistlib.dumps(value)
        assert plistlib.loads(encoded)["Label"] == value["Label"]


@pytest.mark.parametrize("interval", [0, -1])
def test_build_l1_rejects_non_positive_interval(
    tmp_path: Path, interval: int
) -> None:
    with pytest.raises(ValueError):
        build_l1_plist(make_config(tmp_path), interval_sec=interval)


@pytest.mark.parametrize(
    ("hour", "minute"),
    [(-1, 0), (24, 0), (23, 60), (23, -1)],
)
def test_build_l2_rejects_out_of_range_time(
    tmp_path: Path, hour: int, minute: int
) -> None:
    with pytest.raises(ValueError):
        build_l2_plist(make_config(tmp_path), hour=hour, minute=minute)


# -------------------------------------------------------------------- install
def test_install_writes_plists_and_loads_agents(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "LaunchAgents"
    runner = FakeRunner(bootout_code=113, bootstrap_code=0)

    result = install_schedules(
        config,
        launch_agents_dir=agents,
        digestion_config=DigestionConfig(),
        runner=runner,
    )

    l1_path = agents / f"{L1_LABEL}.plist"
    l2_path = agents / f"{L2_LABEL}.plist"
    assert l1_path.is_file()
    assert l2_path.is_file()
    assert config.data_dir.is_dir()

    assert read_plist(l1_path)["StartInterval"] == 3600
    assert read_plist(l2_path)["StartCalendarInterval"] == {
        "Hour": 23,
        "Minute": 30,
    }

    uid = current_uid()
    assert runner.calls == [
        ["launchctl", "bootout", f"gui/{uid}", str(l1_path)],
        ["launchctl", "bootstrap", f"gui/{uid}", str(l1_path)],
        ["launchctl", "bootout", f"gui/{uid}", str(l2_path)],
        ["launchctl", "bootstrap", f"gui/{uid}", str(l2_path)],
    ]
    assert all(
        item.get("capture_output") is True and item.get("text") is True
        for item in runner.kwargs
    )
    assert result["installed"] is True
    assert result["loaded"] is True
    assert result["loaded_labels"] == [L1_LABEL, L2_LABEL]
    assert result["l1_path"] == str(l1_path)
    assert result["l2_path"] == str(l2_path)
    assert result["plist_paths"] == {
        L1_LABEL: str(l1_path),
        L2_LABEL: str(l2_path),
    }
    assert result["errors"] == []


def test_install_honors_custom_digestion_config(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    runner = FakeRunner()
    digestion = DigestionConfig(l1_interval_sec=900, l2_hour=6, l2_minute=45)

    result = install_schedules(
        config,
        launch_agents_dir=agents,
        digestion_config=digestion,
        runner=runner,
    )

    assert read_plist(agents / f"{L1_LABEL}.plist")["StartInterval"] == 900
    assert read_plist(agents / f"{L2_LABEL}.plist")["StartCalendarInterval"] == {
        "Hour": 6,
        "Minute": 45,
    }
    assert result["interval_sec"] == 900
    assert result["l2_hour"] == 6
    assert result["l2_minute"] == 45


def test_install_without_load_only_writes_files(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    runner = FakeRunner()

    result = install_schedules(
        config,
        launch_agents_dir=agents,
        runner=runner,
        load=False,
    )

    assert runner.calls == []
    assert result["installed"] is True
    assert result["loaded"] is False
    assert result["loaded_labels"] == []
    assert (agents / f"{L1_LABEL}.plist").is_file()
    assert (agents / f"{L2_LABEL}.plist").is_file()


def test_install_ignores_bootout_failure_for_unloaded_agent(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    runner = FakeRunner(bootout_code=113, bootstrap_code=0)

    result = install_schedules(
        config,
        launch_agents_dir=tmp_path / "agents",
        runner=runner,
    )

    assert result["errors"] == []
    assert result["loaded"] is True
    assert runner.subcommands().count("bootout") == 2
    assert runner.subcommands().count("bootstrap") == 2


def test_install_reports_bootstrap_failure_but_keeps_plists(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    runner = FakeRunner(
        bootout_code=0,
        bootstrap_code=5,
        stderr="Bootstrap failed: 5: Input/output error",
    )

    result = install_schedules(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert result["installed"] is True
    assert result["loaded"] is False
    assert result["loaded_labels"] == []
    assert len(result["errors"]) == 2
    assert L1_LABEL in result["errors"][0]
    assert "bootstrap exited 5" in result["errors"][0]
    assert "Input/output error" in result["errors"][0]
    assert (agents / f"{L1_LABEL}.plist").is_file()
    assert (agents / f"{L2_LABEL}.plist").is_file()


def test_install_handles_missing_launchctl(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    runner = FakeRunner(error=FileNotFoundError("launchctl not found"))

    result = install_schedules(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert result["installed"] is True
    assert result["loaded"] is False
    assert len(result["errors"]) == 4  # bootout + bootstrap for each label
    assert all("launchctl not found" in error for error in result["errors"])
    assert (agents / f"{L1_LABEL}.plist").is_file()
    assert (agents / f"{L2_LABEL}.plist").is_file()


# --------------------------------------------------------------------- status
def test_status_before_install(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    runner = FakeRunner(print_code=113, stderr="Could not find service")

    status = get_schedule_status(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert status["installed"] is False
    assert status["installed_labels"] == []
    assert status["loaded"] is False
    assert status["supported"] is True
    assert status["data_dir"] == str(config.data_dir)
    assert set(status["schedules"]) == {L1_LABEL, L2_LABEL}
    assert status["l1"]["installed"] is False
    assert status["l1"]["interval_sec"] is None
    assert status["l2"]["hour"] is None
    assert runner.subcommands() == ["print", "print"]


def test_status_installed_and_loaded(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(
        config,
        launch_agents_dir=agents,
        digestion_config=DigestionConfig(l1_interval_sec=1800, l2_hour=22, l2_minute=15),
        runner=FakeRunner(),
    )
    runner = FakeRunner(print_code=0)

    status = get_schedule_status(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert status["installed"] is True
    assert status["installed_labels"] == [L1_LABEL, L2_LABEL]
    assert status["loaded"] is True
    assert status["loaded_labels"] == [L1_LABEL, L2_LABEL]
    assert status["l1"]["installed"] is True
    assert status["l1"]["loaded"] is True
    assert status["l1"]["interval_sec"] == 1800
    assert status["l1"]["cadence"] == "every 1800s"
    assert status["l2"]["hour"] == 22
    assert status["l2"]["minute"] == 15
    assert status["l2"]["cadence"] == "daily at 22:15"
    assert status["l1"]["path"] == str(agents / f"{L1_LABEL}.plist")

    uid = current_uid()
    assert runner.calls == [
        ["launchctl", "print", f"gui/{uid}/{L1_LABEL}"],
        ["launchctl", "print", f"gui/{uid}/{L2_LABEL}"],
    ]
    assert runner.calls[0] == status["l1"]["print_command"]


def test_status_reports_unloaded_agent(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    runner = FakeRunner(
        print_code=113,
        stderr=f'Could not find service "{L1_LABEL}" in domain for user gui: 501',
    )

    status = get_schedule_status(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert status["installed"] is True
    assert status["loaded"] is False
    assert status["loaded_labels"] == []
    assert status["supported"] is True
    assert status["l1"]["loaded"] is False
    assert "Could not find service" in status["l1"]["detail"]


def test_status_handles_corrupt_plist(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    (agents / f"{L1_LABEL}.plist").write_text("not a plist", encoding="utf-8")
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    # Re-corrupt after install wrote the valid plist.
    (agents / f"{L1_LABEL}.plist").write_text("not a plist", encoding="utf-8")

    status = get_schedule_status(
        config,
        launch_agents_dir=agents,
        runner=FakeRunner(print_code=0),
    )

    assert status["l1"]["installed"] is True
    assert "error" in status["l1"]
    assert status["l1"]["interval_sec"] is None
    assert status["l2"]["installed"] is True
    assert status["l2"]["hour"] == 23
    assert status["l2"]["minute"] == 30


def test_status_handles_missing_launchctl(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    runner = FakeRunner(error=FileNotFoundError("launchctl: not found"))

    status = get_schedule_status(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert status["installed"] is True
    assert status["loaded"] is False
    assert status["supported"] is False
    assert "launchctl: not found" in status["l1"]["detail"]
    assert "launchctl: not found" in status["l2"]["detail"]


def test_status_works_with_positional_only_runner(tmp_path: Path) -> None:
    """Simplified runners that only accept an argv list are supported too."""
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> Any:
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    status = get_schedule_status(
        config,
        launch_agents_dir=agents,
        runner=runner,
    )

    assert status["loaded"] is True
    assert len(calls) == 2


# ------------------------------------------------------------------- uninstall
def test_uninstall_unloads_and_removes_plists(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    runner = FakeRunner(bootout_code=0)

    result = uninstall_schedules(
        launch_agents_dir=agents,
        runner=runner,
    )

    uid = current_uid()
    assert runner.calls == [
        ["launchctl", "bootout", f"gui/{uid}/{L1_LABEL}"],
        ["launchctl", "bootout", f"gui/{uid}/{L2_LABEL}"],
    ]
    assert result["unloaded_labels"] == [L1_LABEL, L2_LABEL]
    assert set(result["removed"]) == {
        str(agents / f"{L1_LABEL}.plist"),
        str(agents / f"{L2_LABEL}.plist"),
    }
    assert result["missing"] == []
    assert result["installed"] is False
    assert result["loaded"] is False
    assert result["errors"] == []
    assert not (agents / f"{L1_LABEL}.plist").exists()
    assert not (agents / f"{L2_LABEL}.plist").exists()


def test_uninstall_without_unload_only_removes_files(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    runner = FakeRunner()

    result = uninstall_schedules(
        launch_agents_dir=agents,
        runner=runner,
        unload=False,
    )

    assert runner.calls == []
    assert result["unloaded_labels"] == []
    assert len(result["removed"]) == 2
    assert not (agents / f"{L1_LABEL}.plist").exists()


def test_uninstall_ignores_missing_files_and_nonzero_bootout(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    runner = FakeRunner(bootout_code=113)

    result = uninstall_schedules(
        launch_agents_dir=agents,
        runner=runner,
    )

    assert result["removed"] == []
    assert result["missing"] == [
        str(agents / f"{L1_LABEL}.plist"),
        str(agents / f"{L2_LABEL}.plist"),
    ]
    assert result["unloaded_labels"] == []
    assert result["errors"] == []
    assert result["installed"] is False


def test_uninstall_handles_missing_launchctl_but_still_removes_files(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    agents = tmp_path / "agents"
    install_schedules(config, launch_agents_dir=agents, runner=FakeRunner())
    runner = FakeRunner(error=FileNotFoundError("launchctl not found"))

    result = uninstall_schedules(
        launch_agents_dir=agents,
        runner=runner,
    )

    assert len(result["errors"]) == 2
    assert all("launchctl not found" in error for error in result["errors"])
    assert result["unloaded_labels"] == []
    assert len(result["removed"]) == 2
    assert not (agents / f"{L1_LABEL}.plist").exists()
    assert not (agents / f"{L2_LABEL}.plist").exists()


def test_default_uid_is_positive_int_on_posix() -> None:
    uid = current_uid()
    assert isinstance(uid, int)
    if hasattr(os, "getuid"):
        assert uid == os.getuid()