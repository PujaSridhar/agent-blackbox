"""Build the run the guard demo and tests replay.

One agent, one failing test, and the two habits the guard exists to stop:

* re-running the same test command unchanged until it is blocked, then once
  more (which the guard lets through, with a warning: a streak is blocked once);
* rewriting the same file over and over, with a test run between edits --
  which is *not* a retry, because an edit came first.

Hand-written like the main fixture, so every path is ``/repo/...``. Run this
module to regenerate ``guard_demo.jsonl``.
"""

from __future__ import annotations

import json
import os

from tests.fixtures.make_fixture import Builder, _usage

TEST = {"command": "pytest tests/test_dates.py -x", "description": "run the date tests"}
FAIL = "FAILED tests/test_dates.py::test_iso_week - AssertionError: 52 != 53"
SOURCE = "/repo/src/dates.py"

# A long cached prefix, as a real session has by mid-task: most of each turn
# is cache reads, plus a little 1-hour cache write and the output itself.
TURN = _usage(out=700, read=90_000, write_1h=3_000)


def build() -> list[dict]:
    b = Builder()
    cursor = b.user("make the failing ISO week test pass")

    def step(tool: str, tool_input: dict, output: str, **kw) -> None:
        nonlocal cursor
        cursor = b.step(cursor, tool, tool_input, output, usage=TURN, **kw)
        b.tick(4)

    step("Read", {"file_path": SOURCE}, "def iso_week(d):\n    return d.isocalendar()[1] - 1\n")
    step("Bash", TEST, FAIL, is_error=True)
    step("Edit", {"file_path": SOURCE, "old_string": "[1] - 1", "new_string": "[1]"}, "ok")

    # Six identical runs, nothing written in between. The guard warns on the
    # 3rd and 4th, blocks the 5th, and lets the 6th through with a warning.
    for _ in range(6):
        step("Bash", TEST, FAIL, is_error=True)

    step("Read", {"file_path": "/repo/tests/test_dates.py"}, "assert iso_week(date(2026, 12, 31)) == 53")

    # Nine edits to one file, each followed by a test run. The test runs are
    # identical but never a retry -- an edit comes first every time. The
    # edits are thrash: warned from the 5th, blocked on the 8th.
    for n in range(9):
        step(
            "Edit",
            {"file_path": SOURCE, "old_string": f"attempt {n}", "new_string": f"attempt {n + 1}"},
            "ok",
        )
        step("Bash", TEST, FAIL if n < 8 else "1 passed", is_error=n < 8)

    return b.rows


def write(path: str | None = None) -> str:
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "guard_demo.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        for row in build():
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    return path


if __name__ == "__main__":
    print(write())
