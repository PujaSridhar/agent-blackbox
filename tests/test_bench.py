"""The labelled-turns adapter and the waste benchmark, on a hand-made file.

Every expected number below was worked out by hand from
``tests/fixtures/make_labelled_fixture.py`` before the code was run, so a
change that shifts a score has to explain itself.
"""

from __future__ import annotations

import json

import pytest

from blackbox import bench
from blackbox.adapters import labelled_turns as lt
from blackbox.adapters import registry
from blackbox.cli import main
from blackbox.events import ASSISTANT_MESSAGE, TOOL_CALL, TOOL_RESULT, USER_MESSAGE
from tests.fixtures import make_labelled_fixture


@pytest.fixture(scope="module")
def sample(tmp_path_factory) -> str:
    path = tmp_path_factory.mktemp("labelled") / "sample.jsonl"
    make_labelled_fixture.write(str(path))
    return str(path)


@pytest.fixture(scope="module")
def results(sample):
    return bench.run([sample])


# --- adapter -----------------------------------------------------------------


def test_sniff_and_registry_pick_the_format(sample):
    assert lt.sniff(sample)
    assert registry.load(sample).adapter == lt.NAME


def test_sniff_rejects_other_formats(fixture_path):
    assert not lt.sniff(fixture_path)


def test_split_action_reads_every_call():
    calls = lt.split_action('a({"x": 1})\nb({"y": "two\\nlines"})')
    assert calls == [("a", {"x": 1}), ("b", {"y": "two\nlines"})]


def test_split_action_survives_a_raw_newline_inside_arguments():
    assert lt.split_action('x({"q": "a\nb(c"})') == [("x", {"q": "a\nb(c"})]


def test_split_action_keeps_clipped_arguments_whole():
    calls = lt.split_action('search({"q": "abc" ...[truncated]')
    assert calls == [("search", {"raw": '{"q": "abc"', "_truncated": True})]


def test_split_action_handles_empty_and_unparseable():
    assert lt.split_action("") == []
    assert lt.split_action("not a call") == [("?", {"raw": "not a call"})]
    assert lt.split_action("ping()") == [("ping", {})]


def test_shell_calls_become_canonical_bash():
    assert lt.split_action('execute_bash({"command": "ls"})') == [("Bash", {"command": "ls"})]
    assert lt.split_action('bash({"cmd": ["git", "status"]})') == [
        ("Bash", {"command": "git status"})
    ]


def test_file_tools_become_file_operations():
    (_, view), = lt.split_action('str_replace_editor({"command": "view", "path": "/a.py"})')
    (_, edit), = lt.split_action(
        'str_replace_editor({"command": "str_replace", "path": "/a.py", "old_str": "x"})'
    )
    (_, write), = lt.split_action('write({"filePath": "/b.py", "content": ""})')
    assert view["files"] == [{"path": "/a.py", "op": "read"}]
    assert edit["files"] == [{"path": "/a.py", "op": "edit"}]
    assert write["files"] == [{"path": "/b.py", "op": "write"}]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("<returncode>0</returncode>\nok", True),
        ("<returncode>2</returncode>\nboom", False),
        ("Exit code 1\nsomething", False),
        ("Error: reservation not found", False),
        ("Traceback (most recent call last):\n  File x", False),
        ("grep found: error_handler.py", None),
        ("", None),
    ],
)
def test_result_ok_only_trusts_explicit_signals(text, expected):
    assert lt.result_ok(text) is expected


def test_parse_record_links_each_result_to_the_call_before_it():
    trace = lt.parse_record(make_labelled_fixture.airline_loop())
    kinds = [e.kind for e in trace.events]
    assert kinds[:3] == [USER_MESSAGE, ASSISTANT_MESSAGE, TOOL_CALL]
    results = [e for e in trace.events if e.kind == TOOL_RESULT]
    calls = {e.uid: e for e in trace.events if e.kind == TOOL_CALL}
    assert len(results) == 4
    for result in results:
        call = calls[result.parent_uid]
        # A result belongs to the round of the call it answers.
        assert lt.round_of_uid(result.uid) == lt.round_of_uid(call.uid)
    assert trace.meta["benchmark"] == "tau2"


def test_parse_record_keeps_usage_and_text():
    trace = lt.parse_record(make_labelled_fixture.airline_loop())
    first = next(e for e in trace.events if e.kind == ASSISTANT_MESSAGE)
    assert first.usage.output_tokens == 50
    assert first.usage.thinking_tokens == 25
    assert "look that up" in first.text


def test_round_of_uid_uses_the_last_marker():
    assert lt.round_of_uid("odd:r9:id:r3:call0") == 3
    assert lt.round_of_uid("no-round") is None


def test_command_line_analyses_one_trajectory(sample, capsys):
    assert main([sample, "--quiet", "--verify"]) == 0
    assert "verify OK" in capsys.readouterr().out


# --- labels ------------------------------------------------------------------


def test_unverified_spans_are_not_counted():
    turn = make_labelled_fixture.swe_thrash()["turns"][5]
    labels = bench.turn_labels(6, turn)
    assert labels.judged and not labels.wasteful


def test_turn_without_efficiency_verdict_is_unjudged():
    turn = make_labelled_fixture.airline_loop()["turns"][3]
    assert not bench.turn_labels(4, turn).judged


# --- scores ------------------------------------------------------------------


def test_totals(results):
    t = results["totals"]
    assert (t["trajectories"], t["turns"], t["judged_turns"]) == (3, 18, 17)
    assert t["wasteful_turns"] == 7
    assert t["kind_turns"] == {
        "duplicate-fetch": 2, "detour": 3, "restated": 1, "padding": 1, "unread": 0
    }
    assert results["dataset"]["unreadable_lines"] == 1


def test_combined_score(results):
    row = results["variants"]["default"]["detectors"][bench.COMBINED]
    assert row["flagged_turns"] == 8
    assert row["flagged_unjudged_turns"] == 1
    assert row["precision"] == 0.625
    assert row["lift_over_random"] == 1.52
    assert row["recall_turns"]["duplicate-fetch"] == 1.0
    assert row["recall_turns"]["detour"] == 1.0
    assert row["recall_turns"]["restated"] == 0.0
    assert row["recall_turns"]["padding"] == 0.0


def test_each_detector(results):
    rows = results["variants"]["default"]["detectors"]
    # The first lookup was reasonable; the repeats after it are not.
    assert rows["retry_loop"]["flagged_turns"] == 2
    assert rows["retry_loop"]["precision"] == 1.0
    # Five rewrites of app.py: the four after the first are flagged.
    assert rows["thrash"]["flagged_turns"] == 4
    assert rows["thrash"]["precision"] == 0.5
    # The same failure twice.
    assert rows["error_cluster"]["flagged_turns"] == 2
    assert rows["contradiction"]["flagged_turns"] == 0


def test_two_repeat_variant_catches_the_single_repeat(results):
    default = results["variants"]["default"]["detectors"]["retry_loop"]
    loose = results["variants"]["two_repeats"]["detectors"]["retry_loop"]
    assert loose["flagged_turns"] == default["flagged_turns"] + 1


def test_inert_detectors_are_named_not_scored(results):
    assert set(results["inert_detectors"]) == {"stall", "context_bloat"}
    assert "stall" not in results["variants"]["default"]["detectors"]
    assert results["model_calls"] == 0


def test_results_are_deterministic(sample, results):
    again = bench.run([sample])
    assert again["digest"] == results["digest"]
    assert bench.digest(again) == again["digest"]


def test_limit_stops_early(sample):
    assert bench.run([sample], limit=1)["totals"]["trajectories"] == 1


def test_jsonl_files_walks_folders(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "two.jsonl").write_text("")
    (tmp_path / "one.jsonl").write_text("")
    (tmp_path / "skip.txt").write_text("")
    found = bench.jsonl_files([str(tmp_path)])
    assert sorted(p.rsplit("/", 1)[-1] for p in found) == ["one.jsonl", "two.jsonl"]


# --- rendering and the command line -------------------------------------------


def test_markdown_carries_the_headline(results):
    text = bench.markdown(results)
    assert text.startswith("On 3 labelled trajectories (17 judged turns)")
    assert "62.5%" in text and "1.52x" in text
    assert results["digest"][:16] in text


def test_update_readme_replaces_only_the_block():
    readme = f"top\n{bench.README_START}\nold\n{bench.README_END}\nbottom\n"
    updated = bench.update_readme(readme, "new\n")
    assert updated == f"top\n{bench.README_START}\nnew\n{bench.README_END}\nbottom\n"
    with pytest.raises(ValueError):
        bench.update_readme("no markers", "x")


def test_cli_bench_writes_every_output(sample, tmp_path, capsys):
    readme = tmp_path / "README.md"
    readme.write_text(f"# x\n{bench.README_START}\n_pending_\n{bench.README_END}\n")
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"
    code = main(["bench", sample, "--json", str(out_json), "--markdown", str(out_md),
                 "--update-readme", str(readme)])
    assert code == 0
    payload = json.loads(out_json.read_text())
    assert payload["totals"]["trajectories"] == 3
    assert out_md.read_text() in readme.read_text()
    assert "_pending_" not in readme.read_text()


def test_cli_bench_fails_cleanly_without_data(tmp_path, capsys):
    assert main(["bench", str(tmp_path)]) == 1
    assert "no .jsonl files" in capsys.readouterr().err


def test_repo_readme_has_the_benchmark_block():
    import pathlib

    readme = (pathlib.Path(__file__).resolve().parent.parent / "README.md").read_text()
    assert bench.README_START in readme and bench.README_END in readme
