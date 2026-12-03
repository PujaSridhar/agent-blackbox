"""The live guardrail: same detectors, judged one call at a time."""

from __future__ import annotations

import json
import os

import pytest

from blackbox import guard, guard_cli
from blackbox.cli import main
from blackbox.detectors.base import Config
from tests.fixtures import make_guard_fixture


def _rows(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _write(path, rows) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    return str(path)


def _hook_input(row: dict, transcript: str, event: str = "PreToolUse", **extra) -> str:
    block = row["message"]["content"][0]
    payload = {
        "session_id": "s",
        "transcript_path": transcript,
        "cwd": "/repo",
        "hook_event_name": event,
        "tool_name": block["name"],
        "tool_input": block["input"],
        "tool_use_id": block["id"],
        **extra,
    }
    return json.dumps(payload)


def _call_rows(rows):
    return [i for i, r in enumerate(rows) if r.get("type") == "assistant"]


# --- the demo run, call by call ---------------------------------------------


def test_replay_warns_then_blocks_a_retry_loop(guard_fixture_path):
    result = guard.replay(guard_fixture_path)
    retries = [i for i in result.interventions if i.decision.detector == "retry_loop"]
    assert [(i.decision.action, i.decision.count) for i in retries] == [
        ("warn", 3),
        ("warn", 4),
        ("block", 5),
        # Blocked once; the same call straight after goes through, warned.
        # The blocked call did not run, so this is still the 5th that did.
        ("warn", 5),
    ]


def test_an_edit_resets_the_retry_streak(guard_fixture_path):
    """Nine identical test runs, each after an edit, are not a retry loop."""
    result = guard.replay(guard_fixture_path)
    last_retry = max(
        i.call.seq for i in result.interventions if i.decision.detector == "retry_loop"
    )
    first_thrash = min(i.call.seq for i in result.interventions if i.decision.detector == "thrash")
    assert last_retry < first_thrash
    assert not [
        i
        for i in result.interventions
        if i.decision.detector == "retry_loop" and i.call.seq > first_thrash
    ]


def test_replay_warns_then_blocks_file_thrash(guard_fixture_path):
    result = guard.replay(guard_fixture_path)
    thrash = [(i.decision.action, i.decision.count) for i in result.interventions
              if i.decision.detector == "thrash"]
    assert thrash == [
        ("warn", 5),
        ("warn", 6),
        ("warn", 7),
        ("block", 8),
        ("warn", 8),
        ("warn", 9),
    ]
    assert result.blocks == 2
    assert result.blocked_usd > 0
    assert result.after_first_word_usd >= result.blocked_usd


def test_the_reason_names_the_call_and_its_cost(guard_fixture_path):
    result = guard.replay(guard_fixture_path)
    block = next(i for i in result.interventions if i.decision.action == "block")
    message = block.decision.message
    assert message.startswith(guard.MARKER)
    assert "Blocked" in message
    assert "pytest tests/test_dates.py -x" in message
    assert "$" in message
    # The after-the-fact wording never claims a block happened.
    assert "Blocked" not in block.decision.notice


def test_policy_can_only_warn(guard_fixture_path):
    result = guard.replay(guard_fixture_path, policy=guard.Policy(block_at="never"))
    assert result.blocks == 0
    assert result.warnings > 0


def test_policy_rejects_unknown_severity():
    with pytest.raises(ValueError):
        guard.Policy(block_at="sometimes")


def test_quiet_on_polling_and_spread_out_edits(fixture_path):
    """The main fixture's planted negatives stay quiet; only real streaks speak."""
    result = guard.replay(fixture_path)
    assert result.blocks == 0
    subjects = {i.decision.subject for i in result.interventions}
    assert subjects == {"Bash: bun test", "Write: /repo/src/thrashed.py"}


def test_replay_is_deterministic_and_offline(guard_fixture_path, monkeypatch):
    import socket

    def deny(*args, **kwargs):
        raise AssertionError("the guard must never open a socket")

    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    first = guard.replay(guard_fixture_path)
    second = guard.replay(guard_fixture_path)
    assert [(i.call.uid, i.decision) for i in first.interventions] == [
        (i.call.uid, i.decision) for i in second.interventions
    ]


def test_fixture_is_current(tmp_path):
    """The checked-in demo run matches its generator."""
    fresh = make_guard_fixture.write(str(tmp_path / "g.jsonl"))
    here = os.path.join(os.path.dirname(make_guard_fixture.__file__), "guard_demo.jsonl")
    with open(fresh) as a, open(here) as b:
        assert a.read() == b.read()


# --- as a hook ----------------------------------------------------------------


@pytest.fixture()
def demo(guard_fixture_path):
    rows = _rows(guard_fixture_path)
    calls = _call_rows(rows)
    fifth_retry = calls[7]  # Read, test, Edit, then tests 1..5
    assert rows[fifth_retry]["message"]["content"][0]["input"]["command"].startswith("pytest")
    return rows, fifth_retry


def test_hook_denies_before_the_call_runs(demo, tmp_path):
    rows, index = demo
    # The transcript may not hold the current call yet: judge it from stdin.
    transcript = _write(tmp_path / "t.jsonl", rows[:index])
    out = json.loads(guard.run_hook(_hook_input(rows[index], transcript)))
    specific = out["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    assert specific["permissionDecision"] == "deny"
    assert "5th identical call" in specific["permissionDecisionReason"]


def test_hook_finds_the_call_when_the_transcript_has_it(demo, tmp_path):
    rows, index = demo
    transcript = _write(tmp_path / "t.jsonl", rows[: index + 1])
    out = json.loads(guard.run_hook(_hook_input(rows[index], transcript)))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_post_hook_warns_alongside_the_result(demo, tmp_path):
    rows, index = demo
    third = index - 4  # the 3rd identical run: two rows per call
    transcript = _write(tmp_path / "t.jsonl", rows[: third + 2])
    out = json.loads(guard.run_hook(_hook_input(rows[third], transcript, "PostToolUse")))
    specific = out["hookSpecificOutput"]
    assert specific["hookEventName"] == "PostToolUse"
    assert "3rd identical call" in specific["additionalContext"]
    # Before the call, a warning-level streak says nothing at all.
    assert guard.run_hook(_hook_input(rows[third], transcript, "PreToolUse")) == ""


def test_a_denied_call_does_not_count_and_uses_up_the_block(demo, tmp_path):
    rows, index = demo
    denied = json.loads(json.dumps(rows[index + 1]))
    denied["message"]["content"][0]["content"] = (
        "PreToolUse:Bash hook error: " + guard.MARKER + " Blocked. This would be..."
    )
    denied["message"]["content"][0]["is_error"] = True
    transcript = _write(tmp_path / "t.jsonl", rows[: index + 1] + [denied])
    sixth = json.loads(json.dumps(rows[index]))
    sixth["message"]["content"][0]["id"] = "tu-again"
    assert guard.run_hook(_hook_input(sixth, transcript, "PreToolUse")) == ""
    out = json.loads(guard.run_hook(_hook_input(sixth, transcript, "PostToolUse")))
    assert "5th identical call" in out["hookSpecificOutput"]["additionalContext"]


def test_hook_allows_a_subagent_call_it_cannot_place(demo, tmp_path):
    rows, index = demo
    transcript = _write(tmp_path / "t.jsonl", rows[:index])
    assert guard.run_hook(_hook_input(rows[index], transcript, agent_id="sub-1")) == ""


@pytest.mark.parametrize(
    "stdin",
    [
        "",
        "not json",
        "[]",
        json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash"}),
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "ls"},
                "transcript_path": "/nonexistent/x.jsonl",
            }
        ),
        json.dumps({"hook_event_name": "Stop"}),
    ],
)
def test_hook_fails_open(stdin):
    assert guard.run_hook(stdin) == ""


def test_hook_can_be_switched_off(demo, tmp_path, monkeypatch):
    rows, index = demo
    transcript = _write(tmp_path / "t.jsonl", rows[:index])
    monkeypatch.setenv("BLACKBOX_GUARD", "off")
    assert guard.run_hook(_hook_input(rows[index], transcript)) == ""


def test_hook_command_reads_stdin(demo, tmp_path, monkeypatch, capsys):
    import io

    rows, index = demo
    transcript = _write(tmp_path / "t.jsonl", rows[:index])
    monkeypatch.setattr("sys.stdin", io.StringIO(_hook_input(rows[index], transcript)))
    assert main(["guard", "hook"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_hook_flags_set_the_thresholds(demo, tmp_path, monkeypatch, capsys):
    import io

    rows, index = demo
    transcript = _write(tmp_path / "t.jsonl", rows[:index])
    monkeypatch.setattr("sys.stdin", io.StringIO(_hook_input(rows[index], transcript)))
    assert main(["guard", "hook", "--block-at", "never"]) == 0
    assert capsys.readouterr().out == ""


def test_tail_lines_match_the_file(guard_fixture_path, tmp_path):
    with open(guard_fixture_path, encoding="utf-8") as fh:
        whole = fh.read().split("\n")
    assert guard.tail_lines(guard_fixture_path) == whole
    assert guard.tail_lines(guard_fixture_path, max_lines=5) == whole[-5:]

    big = tmp_path / "big.jsonl"
    big.write_text("".join(f'{{"n": {n}, "pad": "{"x" * 900}"}}\n' for n in range(5000)))
    tail = guard.tail_lines(str(big), max_lines=3000)
    assert len(tail) == 3000
    assert tail[-1] == ""
    assert json.loads(tail[-2])["n"] == 4999
    assert json.loads(tail[0])["n"] == 2001


# --- install ------------------------------------------------------------------


def test_install_writes_both_events_once(tmp_path, capsys):
    assert main(["guard", "install", "--dir", str(tmp_path)]) == 0
    assert main(["guard", "install", "--dir", str(tmp_path)]) == 0
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    for event in ("PreToolUse", "PostToolUse"):
        groups = settings["hooks"][event]
        assert len(groups) == 1
        handler = groups[0]["hooks"][0]
        assert handler["type"] == "command"
        assert guard_cli.COMMAND_SIGNATURE in handler["command"]
        assert groups[0]["matcher"] == "*"


def test_install_keeps_other_settings_and_hooks(tmp_path, capsys):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    theirs = {"matcher": "Bash", "hooks": [{"type": "command", "command": "./lint.sh"}]}
    path.write_text(json.dumps({"model": "opus", "hooks": {"PreToolUse": [theirs]}}))

    assert main(["guard", "install", "--dir", str(tmp_path), "--block-at", "never"]) == 0
    settings = json.loads(path.read_text())
    assert settings["model"] == "opus"
    assert settings["hooks"]["PreToolUse"][0] == theirs
    assert "--block-at never" in settings["hooks"]["PreToolUse"][1]["hooks"][0]["command"]

    assert main(["guard", "uninstall", "--dir", str(tmp_path)]) == 0
    assert json.loads(path.read_text()) == {"model": "opus", "hooks": {"PreToolUse": [theirs]}}


def test_install_scopes(tmp_path):
    assert guard_cli.settings_path("local", str(tmp_path)).endswith(
        os.path.join(".claude", "settings.local.json")
    )
    assert guard_cli.settings_path("user").startswith(os.path.expanduser("~"))


def test_dry_run_writes_nothing(tmp_path, capsys):
    assert main(["guard", "install", "--dir", str(tmp_path), "--dry-run"]) == 0
    assert not (tmp_path / ".claude").exists()
    assert "PostToolUse" in capsys.readouterr().out


def test_install_refuses_a_broken_settings_file(tmp_path, capsys):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text("{ not json")
    assert main(["guard", "install", "--dir", str(tmp_path)]) == 1
    assert path.read_text() == "{ not json"


def test_uninstall_without_install(tmp_path, capsys):
    assert main(["guard", "uninstall", "--dir", str(tmp_path)]) == 0
    assert "nothing to do" in capsys.readouterr().out


def test_replay_command(guard_fixture_path, capsys):
    assert main(["guard", "replay", guard_fixture_path]) == 0
    out = capsys.readouterr().out
    assert "BLOCK" in out
    assert "2 block(s)" in out


def test_report_cli_is_unchanged_by_the_guard(fixture_path, capsys):
    assert main([fixture_path, "--quiet", "--verify"]) == 0
    assert "verify OK" in capsys.readouterr().out


def test_config_is_respected(guard_fixture_path):
    strict = guard.replay(guard_fixture_path, config=Config(retry_min_repeats=10))
    assert not [i for i in strict.interventions if i.decision.detector == "retry_loop"]


def test_never_means_never():
    quiet = guard.Policy(warn_at="never", block_at="never")
    assert quiet.action_for("high") == "allow"
    assert guard.Policy(block_at="never").action_for("high") == "warn"
    assert guard.Policy().action_for("high") == "block"
    assert guard.Policy().action_for("low") == "allow"
