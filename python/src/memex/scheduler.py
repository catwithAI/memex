"""macOS LaunchAgent scheduling for the two cold-path digestion jobs.

``memex digest`` (L1) runs hourly and ``memex consolidate`` (L2) runs once a
day.  Both jobs are installed as tiny per-user LaunchAgents under
``~/Library/LaunchAgents`` and executed through the *current* Python
interpreter (``<python> -m memex ...``) so they keep working inside a uv
virtualenv without relying on ``PATH``.

The module is intentionally dependency-free (stdlib ``plistlib`` only) and
every ``launchctl`` interaction goes through an injectable command runner, so
tests can exercise the full flow without touching the real scheduler.
"""

from __future__ import annotations

import inspect
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .config import Config, DigestionConfig

L1_LABEL = "com.memex.digest-l1"
L2_LABEL = "com.memex.digest-l2"

DEFAULT_L1_INTERVAL_SEC = 3600
DEFAULT_L2_HOUR = 23
DEFAULT_L2_MINUTE = 30

L1_LOG_NAME = "digest-l1.log"
L2_LOG_NAME = "digest-l2.log"

# ``subprocess.run`` is the real implementation; tests inject a callable.
Runner = Callable[..., Any]


# --------------------------------------------------------------------- helpers
def current_uid() -> int:
    """Return the numeric uid of the current user (``0`` when unavailable)."""
    getuid = getattr(os, "getuid", None)
    if getuid is None:  # pragma: no cover - only on non-POSIX platforms
        return 0
    try:
        return int(getuid())
    except OSError:  # pragma: no cover - defensive
        return 0


def resolve_python_executable(
    python_executable: str | os.PathLike[str] | None = None,
) -> str:
    """Return the interpreter to embed in a plist.

    ``sys.executable`` is preferred over a bare ``python`` from ``PATH`` because
    LaunchAgents inherit a minimal environment and therefore cannot see the uv
    virtualenv.
    """
    if python_executable is not None:
        text = str(python_executable)
        if text:
            return text
    return sys.executable or "python3"


def resolve_memex_command(
    python_executable: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Return ``[python, "-m", "memex"]`` for use in ``ProgramArguments``."""
    return [resolve_python_executable(python_executable), "-m", "memex"]


def resolve_launch_agents_dir(
    launch_agents_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the per-user LaunchAgents directory, expanding ``~``."""
    if launch_agents_dir is None:
        return Path.home() / "Library" / "LaunchAgents"
    return Path(launch_agents_dir).expanduser()


def plist_path(launch_agents_dir: Path, label: str) -> Path:
    """Return the standard plist filename for ``label``."""
    return Path(launch_agents_dir) / f"{label}.plist"


def _bounded_int(
    value: Any,
    name: str,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if number < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return number


def _base_plist(
    *,
    label: str,
    arguments: Sequence[str],
    config: Config,
    log_name: str,
) -> dict[str, Any]:
    return {
        "Label": label,
        "ProgramArguments": list(arguments),
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "RunAtLoad": False,
        "EnvironmentVariables": {"MEMEX_DATA_DIR": str(config.data_dir)},
        "StandardOutPath": str(config.data_dir / log_name),
        "StandardErrorPath": str(config.data_dir / log_name),
    }


# -------------------------------------------------------------- plist builders
def build_l1_plist(
    config: Config,
    interval_sec: int = DEFAULT_L1_INTERVAL_SEC,
    python_executable: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Build the hourly L1 (``memex digest``) LaunchAgent plist."""
    interval = _bounded_int(interval_sec, "interval_sec", minimum=1)
    plist = _base_plist(
        label=L1_LABEL,
        arguments=resolve_memex_command(python_executable) + ["digest"],
        config=config,
        log_name=L1_LOG_NAME,
    )
    plist["StartInterval"] = interval
    return plist


def build_l2_plist(
    config: Config,
    hour: int = DEFAULT_L2_HOUR,
    minute: int = DEFAULT_L2_MINUTE,
    python_executable: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Build the daily L2 (``memex consolidate``) LaunchAgent plist."""
    safe_hour = _bounded_int(hour, "hour", minimum=0, maximum=23)
    safe_minute = _bounded_int(minute, "minute", minimum=0, maximum=59)
    plist = _base_plist(
        label=L2_LABEL,
        arguments=resolve_memex_command(python_executable) + ["consolidate"],
        config=config,
        log_name=L2_LOG_NAME,
    )
    plist["StartCalendarInterval"] = {"Hour": safe_hour, "Minute": safe_minute}
    return plist


# --------------------------------------------------------------- command utils
def _accepts_run_kwargs(runner: Runner) -> bool:
    """Whether ``runner`` understands the standard ``subprocess.run`` kwargs."""
    try:
        signature = inspect.signature(runner)
    except (TypeError, ValueError):  # builtins / C callables
        return True
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
    return "capture_output" in signature.parameters


def _run_command(runner: Runner, arguments: Sequence[str]) -> Any:
    argv = list(arguments)
    if _accepts_run_kwargs(runner):
        return runner(argv, capture_output=True, text=True, check=False)
    return runner(argv)


def _normalize_result(result: Any) -> tuple[int, str, str]:
    """Normalize a runner result to ``(returncode, stdout, stderr)``."""
    if result is None:
        return 0, "", ""
    if isinstance(result, bool):
        return int(result), "", ""
    if isinstance(result, int):
        return result, "", ""

    raw_code = getattr(result, "returncode", 0)
    try:
        code = int(raw_code) if raw_code is not None else 0
    except (TypeError, ValueError):
        code = 1

    def text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode("utf-8", "replace")
        return str(value)

    return (
        code,
        text(getattr(result, "stdout", "")),
        text(getattr(result, "stderr", "")),
    )


def _detail(stdout: str, stderr: str) -> str:
    return (stderr or stdout).strip()


def _write_plist(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        plistlib.dump(dict(value), handle, fmt=plistlib.FMT_XML)


def _read_plist(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        with path.open("rb") as handle:
            value = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        return None, str(exc)
    if not isinstance(value, dict):
        return None, "plist root is not a dictionary"
    return dict(value), None


# ------------------------------------------------------------------ operations
def install_schedules(
    config: Config,
    launch_agents_dir: str | os.PathLike[str] | None = None,
    digestion_config: DigestionConfig | None = None,
    runner: Runner | None = None,
    load: bool = True,
) -> dict[str, Any]:
    """Write both plists and (optionally) load them into launchd.

    A pre-existing agent is booted out first so a changed interval/calendar or
    interpreter takes effect; a missing/unloaded agent is reported by a
    non-zero status and deliberately ignored.
    """
    digestion = digestion_config or DigestionConfig()
    directory = resolve_launch_agents_dir(launch_agents_dir)
    directory.mkdir(parents=True, exist_ok=True)
    # launchd will create the log files, but not their parent directory.
    config.data_dir.mkdir(parents=True, exist_ok=True)

    l1_plist = build_l1_plist(
        config,
        interval_sec=digestion.l1_interval_sec,
    )
    l2_plist = build_l2_plist(
        config,
        hour=digestion.l2_hour,
        minute=digestion.l2_minute,
    )

    paths = {
        L1_LABEL: plist_path(directory, L1_LABEL),
        L2_LABEL: plist_path(directory, L2_LABEL),
    }
    _write_plist(paths[L1_LABEL], l1_plist)
    _write_plist(paths[L2_LABEL], l2_plist)

    active_runner: Runner = runner if runner is not None else subprocess.run
    uid = current_uid()
    errors: list[str] = []
    loaded: dict[str, bool] = {L1_LABEL: False, L2_LABEL: False}
    commands: list[list[str]] = []

    if load:
        for label in (L1_LABEL, L2_LABEL):
            path = paths[label]

            bootout = ["launchctl", "bootout", f"gui/{uid}", str(path)]
            commands.append(bootout)
            try:
                _run_command(active_runner, bootout)
            except OSError as exc:
                # Not being loaded is expected; a missing launchctl is not, but
                # the subsequent bootstrap records the actionable error.
                errors.append(f"{label}: bootout failed: {exc}")

            bootstrap = ["launchctl", "bootstrap", f"gui/{uid}", str(path)]
            commands.append(bootstrap)
            try:
                result = _run_command(active_runner, bootstrap)
            except OSError as exc:
                errors.append(f"{label}: bootstrap failed: {exc}")
                continue
            code, stdout, stderr = _normalize_result(result)
            if code == 0:
                loaded[label] = True
            else:
                detail = _detail(stdout, stderr)
                suffix = f": {detail}" if detail else ""
                errors.append(f"{label}: bootstrap exited {code}{suffix}")

    return {
        "labels": [L1_LABEL, L2_LABEL],
        "launch_agents_dir": str(directory),
        "l1_path": str(paths[L1_LABEL]),
        "l2_path": str(paths[L2_LABEL]),
        "plist_paths": {
            L1_LABEL: str(paths[L1_LABEL]),
            L2_LABEL: str(paths[L2_LABEL]),
        },
        "installed": True,
        "load": bool(load),
        "loaded": bool(load) and all(loaded.values()),
        "loaded_labels": [label for label, value in loaded.items() if value],
        "interval_sec": digestion.l1_interval_sec,
        "l2_hour": digestion.l2_hour,
        "l2_minute": digestion.l2_minute,
        "commands": commands,
        "errors": errors,
    }


def uninstall_schedules(
    launch_agents_dir: str | os.PathLike[str] | None = None,
    runner: Runner | None = None,
    unload: bool = True,
) -> dict[str, Any]:
    """Boot the agents out and delete their plist files when present."""
    directory = resolve_launch_agents_dir(launch_agents_dir)
    active_runner: Runner = runner if runner is not None else subprocess.run
    uid = current_uid()
    errors: list[str] = []
    commands: list[list[str]] = []
    unloaded: list[str] = []

    if unload:
        for label in (L1_LABEL, L2_LABEL):
            command = ["launchctl", "bootout", f"gui/{uid}/{label}"]
            commands.append(command)
            try:
                result = _run_command(active_runner, command)
            except OSError as exc:
                errors.append(f"{label}: bootout failed: {exc}")
                continue
            code, _stdout, _stderr = _normalize_result(result)
            if code == 0:
                unloaded.append(label)
            # A non-zero exit simply means the agent was not loaded.

    removed: list[str] = []
    missing: list[str] = []
    for label in (L1_LABEL, L2_LABEL):
        path = plist_path(directory, label)
        try:
            path.unlink()
        except FileNotFoundError:
            missing.append(str(path))
        except OSError as exc:
            errors.append(f"{label}: could not remove {path}: {exc}")
        else:
            removed.append(str(path))

    return {
        "labels": [L1_LABEL, L2_LABEL],
        "launch_agents_dir": str(directory),
        "unload": bool(unload),
        "unloaded_labels": unloaded,
        "removed": removed,
        "missing": missing,
        "installed": any(
            (directory / f"{label}.plist").exists()
            for label in (L1_LABEL, L2_LABEL)
        ),
        "loaded": False,
        "commands": commands,
        "errors": errors,
    }


def _calendar_schedule(value: Any) -> tuple[int | None, int | None]:
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, Mapping):
        return None, None
    hour = value.get("Hour")
    minute = value.get("Minute")
    try:
        safe_hour = int(hour) if hour is not None else None
    except (TypeError, ValueError):
        safe_hour = None
    try:
        safe_minute = int(minute) if minute is not None else None
    except (TypeError, ValueError):
        safe_minute = None
    return safe_hour, safe_minute


def get_schedule_status(
    config: Config,
    launch_agents_dir: str | os.PathLike[str] | None = None,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Inspect installed plists and query launchd for their loaded state.

    ``launchctl`` being unavailable (non-macOS, restricted sandbox) is treated
    as "not loaded" rather than an error; a corrupt plist is reported on the
    individual schedule entry without aborting the whole status call.
    """
    directory = resolve_launch_agents_dir(launch_agents_dir)
    active_runner: Runner = runner if runner is not None else subprocess.run
    uid = current_uid()
    supported = True
    schedules: dict[str, dict[str, Any]] = {}

    for label in (L1_LABEL, L2_LABEL):
        path = plist_path(directory, label)
        info: dict[str, Any] = {
            "label": label,
            "path": str(path),
            "installed": path.exists(),
            "loaded": False,
            "cadence": None,
            "interval_sec": None,
            "hour": None,
            "minute": None,
        }

        plist_value: dict[str, Any] | None = None
        if info["installed"]:
            plist_value, error = _read_plist(path)
            if error is not None:
                info["error"] = error
            elif plist_value is not None:
                info["label"] = str(plist_value.get("Label", label))
                if label == L1_LABEL:
                    interval = plist_value.get("StartInterval")
                    try:
                        info["interval_sec"] = (
                            int(interval) if interval is not None else None
                        )
                    except (TypeError, ValueError):
                        info["interval_sec"] = None
                    if info["interval_sec"] is not None:
                        info["cadence"] = f"every {info['interval_sec']}s"
                else:
                    hour, minute = _calendar_schedule(
                        plist_value.get("StartCalendarInterval")
                    )
                    info["hour"] = hour
                    info["minute"] = minute
                    if hour is not None and minute is not None:
                        info["cadence"] = f"daily at {hour:02d}:{minute:02d}"

        command = ["launchctl", "print", f"gui/{uid}/{label}"]
        info["print_command"] = list(command)
        try:
            result = _run_command(active_runner, command)
        except OSError as exc:
            supported = False
            info["detail"] = str(exc)
        else:
            code, stdout, stderr = _normalize_result(result)
            info["loaded"] = code == 0
            if code != 0:
                info["detail"] = _detail(stdout, stderr)

        schedules[label] = info

    installed_labels = [
        label for label, info in schedules.items() if info["installed"]
    ]
    loaded_labels = [label for label, info in schedules.items() if info["loaded"]]

    return {
        "data_dir": str(config.data_dir),
        "launch_agents_dir": str(directory),
        "labels": [L1_LABEL, L2_LABEL],
        "supported": supported,
        "installed": len(installed_labels) == 2,
        "installed_labels": installed_labels,
        "loaded": len(loaded_labels) == 2,
        "loaded_labels": loaded_labels,
        "schedules": schedules,
        "l1": schedules[L1_LABEL],
        "l2": schedules[L2_LABEL],
    }