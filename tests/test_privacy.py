import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "check_no_hardware_addresses.py"


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (b":".join([b"ab"] * 6), 1),
        (b"-".join([b"cd"] * 6), 1),
        (b"-".join(b"a" * n for n in (8, 4, 4, 4, 12)), 1),
        (b"B" * 32, 1),
        (b"00001a10-0000-1000-8000-00805f9b34fb", 0),
        (b"55 AA 90 00 04 01 00 00 00 94", 0),
    ],
)
def test_hardware_address_gate_redacts_findings(payload, status):
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--stdin"],
        input=payload,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == status
    assert payload not in completed.stdout + completed.stderr


def test_hardware_address_gate_checks_the_index(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    file = tmp_path / "example.txt"
    file.write_bytes(b":".join([b"ac"] * 6))
    subprocess.run(["git", "add", "example.txt"], cwd=tmp_path, check=True)
    file.write_text("clean worktree")
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=tmp_path, capture_output=True, check=False
    )
    assert completed.returncode == 1
    assert b"example.txt" in completed.stderr
