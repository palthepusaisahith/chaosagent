"""R1/F06: the disposable-PostgreSQL helper scripts cannot affect unrelated directories.

Every case runs against an isolated temporary HOME plus a "victim" directory that must stay
byte-identical. No case reaches PostgreSQL binaries or starts a server: all refusals happen in
the scripts' safety checks, which run before binary detection.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = {
    "main": (ROOT / "docs/engineering/stage0/wsl-disposable-postgres.sh", ".chaosagent-stage0-pg"),
    "video": (
        ROOT / "docs/engineering/stage0/wsl-video-verify-postgres.sh",
        ".local/share/chaosagent-stage1-s0verify",
    ),
}


def _bash() -> str | None:
    if sys.platform == "win32":
        # Never System32\bash.exe: that launcher would run inside WSL, outside the fixture.
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        ):
            if candidate.is_file():
                return str(candidate)
        return None
    return shutil.which("bash")


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="a POSIX bash is not available")


def _posix(path: Path) -> str:
    if sys.platform != "win32":
        return str(path)
    resolved = path.resolve()
    return "/" + resolved.drive[0].lower() + resolved.as_posix()[2:]


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(item.relative_to(directory)): item.read_bytes()
        for item in sorted(directory.rglob("*"))
        if item.is_file()
    }


def _run(
    script: Path, home: Path, *args: str, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("CHAOSAGENT_")}
    env.update(extra_env)
    env["HOME"] = _posix(home)
    assert BASH is not None
    return subprocess.run(
        [BASH, "--noprofile", "--norc", _posix(script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def victim(tmp_path: Path) -> Path:
    directory = tmp_path / "victim"
    (directory / "data").mkdir(parents=True)
    (directory / "data" / "PG_VERSION").write_text("14\n")
    (directory / "precious.txt").write_text("must survive\n")
    return directory


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_no_destructive_subcommand_exists(name: str, tmp_path: Path, victim: Path) -> None:
    script, _ = SCRIPTS[name]
    before = _snapshot(victim)
    result = _run(script, tmp_path / "home", "destroy")
    assert result.returncode == 2 and "no destructive subcommands" in result.stderr
    assert "rm -rf" not in script.read_text("utf-8")
    assert _snapshot(victim) == before


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_unmarked_existing_directory_is_refused_and_untouched(name: str, tmp_path: Path) -> None:
    script, relative = SCRIPTS[name]
    home = tmp_path / "home"
    target = home / relative
    (target / "data").mkdir(parents=True)
    (target / "data" / "PG_VERSION").write_text("14\n")
    (target / "someone-elses-file").write_text("keep\n")
    before = _snapshot(home)
    for command in ("start", "stop"):
        result = _run(script, home, command)
        assert result.returncode == 3, result.stderr
        assert "not created by this script" in result.stderr
    assert _snapshot(home) == before


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_environment_overrides_cannot_redirect_the_scripts(
    name: str, tmp_path: Path, victim: Path
) -> None:
    script, _ = SCRIPTS[name]
    home = tmp_path / "home"
    home.mkdir()
    before = _snapshot(victim)
    result = _run(
        script,
        home,
        "stop",
        CHAOSAGENT_PG_ROOT=_posix(victim),
        CHAOSAGENT_PG_PORT="5432",
        PG_BIN=_posix(victim),
    )
    assert result.returncode == 3 and "no disposable cluster exists" in result.stderr
    assert _snapshot(victim) == before
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_unsafe_home_values_are_refused(name: str, tmp_path: Path) -> None:
    script, _ = SCRIPTS[name]
    assert BASH is not None
    for home in ("relative/home", "/"):
        env = {key: value for key, value in os.environ.items() if not key.startswith("CHAOSAGENT_")}
        env["HOME"] = home
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", _posix(script), "stop"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 3, (home, result.stderr)


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_symlinked_root_is_refused(name: str, tmp_path: Path, victim: Path) -> None:
    script, relative = SCRIPTS[name]
    home = tmp_path / "home"
    link = home / relative
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(victim, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")
    (victim / ".chaosagent-disposable-cluster").write_text("forged\n")
    before = _snapshot(victim)
    result = _run(script, home, "stop")
    if "is a symlink" not in result.stderr and result.returncode != 3:
        pytest.fail(result.stderr)
    assert result.returncode == 3
    assert _snapshot(victim) == before


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_symlinked_data_directory_inside_a_marked_root_is_refused(
    name: str, tmp_path: Path, victim: Path
) -> None:
    script, relative = SCRIPTS[name]
    root = tmp_path / "home" / relative
    root.mkdir(parents=True)
    (root / ".chaosagent-disposable-cluster").write_text("marker\n")
    try:
        (root / "data").symlink_to(victim / "data", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")
    before = _snapshot(victim)
    result = _run(script, tmp_path / "home", "stop")
    assert result.returncode == 3 and "is a symlink" in result.stderr
    assert _snapshot(victim) == before
