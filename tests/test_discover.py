"""The encoded project directory name cannot be inverted on its own.

``-Users-me-agent-blackbox`` is both ``/Users/me/agent-blackbox`` and
``/Users/me/agent/blackbox``; every non-alphanumeric character encodes the
same way. These cases pin the two things that follow from that: resolve
against the filesystem when the directory is still there, and stay honest
about it being a guess when it is not.
"""

from __future__ import annotations

import json

from blackbox import discover


def _encoded(path: str) -> str:
    """The directory name a vendor would write for this working directory."""
    return "".join("-" + discover._encode_component(part) for part in path.strip("/").split("/"))


# --- decoding -------------------------------------------------------------

def test_hyphenated_directory_survives_the_round_trip(tmp_path):
    real = tmp_path / "agent-blackbox"
    real.mkdir()
    assert discover.decode_project(_encoded(str(real))) == str(real)


def test_space_in_directory_survives_the_round_trip(tmp_path):
    real = tmp_path / "New project 2"
    real.mkdir()
    assert discover.decode_project(_encoded(str(real))) == str(real)


def test_whole_component_beats_splitting_it_in_two(tmp_path):
    """Both readings exist on disk, so the tie-break has to be deliberate."""
    (tmp_path / "untitled folder").mkdir()
    (tmp_path / "untitled" / "folder").mkdir(parents=True)
    got = discover.decode_project(_encoded(str(tmp_path / "untitled folder")))
    assert got == str(tmp_path / "untitled folder")


def test_vanished_project_is_still_an_absolute_path(tmp_path):
    """The old bug: lstrip("/") made the fallback look like a relative path."""
    got = discover.decode_project(_encoded(str(tmp_path / "gone-for-good")))
    assert got.startswith("/")


def test_vanished_project_falls_back_to_the_lossy_expansion():
    assert discover.decode_project("-home-nobody-no-such-dir") == "/home/nobody/no/such/dir"


def test_name_without_the_leading_separator_is_left_alone():
    assert discover.decode_project("") == ""


# --- the recorded cwd, which is preferred over any of the above ------------

def _trace(path, cwd_at_line: int, cwd: str) -> None:
    rows = [{"type": "summary", "summary": "filler"} for _ in range(cwd_at_line - 1)]
    rows.append({"type": "user", "cwd": cwd, "message": {"role": "user", "content": "hi"}})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_recorded_cwd_is_found_past_the_first_few_lines(tmp_path):
    """A real transcript named its cwd on line 14 and fell through to the
    lossy decode, which is how the mangled label got on screen."""
    trace = tmp_path / "session.jsonl"
    _trace(trace, 14, "/Users/me/agent-blackbox")
    assert discover.recorded_cwd(str(trace)) == "/Users/me/agent-blackbox"


def test_label_prefers_the_recorded_cwd_over_the_directory_name(tmp_path):
    project = tmp_path / "-Users-me-agent-blackbox"
    project.mkdir()
    trace = project / "0123.jsonl"
    _trace(trace, 3, "/Users/me/agent-blackbox")
    session = discover._session(str(trace))
    assert session.label == "/Users/me/agent-blackbox"


def test_label_falls_back_to_decoding_when_nothing_is_recorded(tmp_path):
    project = tmp_path / "-Users-me-agent-blackbox"
    project.mkdir()
    trace = project / "0123.jsonl"
    trace.write_text(json.dumps({"type": "summary", "summary": "no cwd here"}) + "\n")
    session = discover._session(str(trace))
    assert session.cwd is None
    assert session.label.startswith("/")
