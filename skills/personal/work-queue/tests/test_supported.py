from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

PERSONAL = Path(__file__).parents[2]
COMMANDS = [
    PERSONAL / "work-queue" / "scripts" / "work_queue.py",
    PERSONAL / "work-ticket" / "scripts" / "ticket.py",
]


@pytest.mark.parametrize("command", COMMANDS, ids=lambda p: p.stem)
class TestOldPython:
    def test_the_message_comes_before_anything_an_old_python_cannot_run(
        self, command: Path
    ) -> None:
        old = (
            "import collections, runpy, sys\n"
            "V = collections.namedtuple('V', 'major minor micro releaselevel serial')\n"
            "sys.path.insert(0, sys.argv[1].rsplit('/', 1)[0])\n"
            "sys.version_info = V(3, 9, 6, 'final', 0)\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", old, str(command)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert "needs Python 3.11 or newer" in result.stderr
        assert "Traceback" not in result.stderr

    def test_an_old_python_can_read_the_command(self, command: Path) -> None:
        for node in ast.walk(ast.parse(command.read_text())):
            assert not isinstance(node, ast.Match | ast.TryStar), node.lineno
