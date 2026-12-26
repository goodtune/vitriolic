"""What test.sh hands to tox, with a stand-in for tox that prints it."""

import os
import subprocess
from pathlib import Path

HARNESS = Path(__file__).parent


def executable(path: Path, script: str):
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)


def passed_to_tox(tmp_path: Path) -> list[str]:
    """The names test.sh lets into the e2e environment."""
    fake = tmp_path / "bin"
    fake.mkdir()
    executable(fake / "pg_isready", "exit 0")
    # The first query asks whether the database exists, the second who owns it.
    executable(
        fake / "psql",
        f"case \"$*\" in *shobj*) echo '{HARNESS.parent}' ;; *) echo 1 ;; esac",
    )
    executable(fake / "tox", 'printf "%s\\n" "$@"')
    out = subprocess.run(
        ["bash", HARNESS / "test.sh", "scripttest", "e2e", "--", "e2e/test_x.py"],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "PATH": f"{fake}:{os.environ['PATH']}",
            "VITRIOLIC_PG_BIN": str(fake),
            "VITRIOLIC_HARNESS_VAR": str(tmp_path / "var"),
        },
    )
    prefix = "testenv:e2e.passenv="
    (line,) = [a for a in out.stdout.splitlines() if a.startswith(prefix)]
    return line.removeprefix(prefix).split(",")


def test_e2e_keeps_the_screenshot_directory(tmp_path):
    assert "SCREENSHOTS_DIR" in passed_to_tox(tmp_path)


def test_e2e_keeps_the_invented_host_name(tmp_path):
    # Its setenv is replaced, so the name tox.ini sets there does not apply.
    assert "VITRIOLIC_DEMO_HOSTNAME" in passed_to_tox(tmp_path)
