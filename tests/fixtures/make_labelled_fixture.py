"""Write a small, hand-made file in the labelled-turns format.

Every trajectory here is invented for the tests. It follows the record layout
documented for the dataset released with *How Do AI Agents Waste Your Money?*
(arXiv 2611.07238) but contains none of its data, so the suite runs without
anyone accepting that dataset's terms.

Three runs, each built to exercise one thing:

* ``airline-loop`` -- the same lookup four times with the same answer (a retry
  loop the judge marked duplicate-fetch), plus padding in the visible reply,
  a user message in between, and one turn the judge never saw.
* ``swe-thrash`` -- a shell command failing the same way twice, an editor
  rewriting one file five times in a burst, a clipped action, restated
  reasoning and one span the authors could not verify.
* ``clean`` -- nothing wasted and nothing flagged.

One unreadable line follows them, as real files sometimes have.
"""

from __future__ import annotations

import json
import os


def _eff(**streams):
    """labels.efficiency from ``stream=[(kind, quote, verified), ...]``."""
    out = {}
    for stream, spans in streams.items():
        out[stream] = {
            "spans": [
                {"kind": kind, "quote": quote, "why": "test", "verified": verified}
                for kind, quote, verified in spans
            ],
            "kept": "",
            "what_breaks": "",
            "depended_on_by": [],
        }
    return {"efficiency": out}


def _turn(rnd, action="", received=None, reasoning="", visible="", labels=None, out=50):
    turn = {
        "round": rnd,
        "reasoning": reasoning,
        "visible": visible,
        "action": action,
        "output_tokens": out,
        "reasoning_tokens": out // 2,
    }
    if received is not None:
        turn["received"] = {"role": received[0], "text": received[1]}
    if labels is not None:
        turn["labels"] = labels
    return turn


LOOKUP = 'get_reservation_details({"reservation_id": "ZX81QP"})'
RESERVATION = '{"reservation_id": "ZX81QP", "status": "confirmed", "cabin": "economy"}'


def airline_loop():
    return {
        "trace_id": "fx-airline-loop", "model": "test-model", "harness": "native",
        "benchmark": "tau2", "domain": "airline", "task_id": "7", "solved": 1.0,
        "turns": [
            _turn(1, LOOKUP, ("user", "Can you check reservation ZX81QP?"),
                  visible="Sure! Let me look that up for you.",
                  labels=_eff(visible=[("padding", "Sure! Let me look that up for you.", True)])),
            _turn(2, LOOKUP, ("tool", RESERVATION),
                  labels=_eff(action=[("duplicate-fetch", LOOKUP, True)])),
            _turn(3, LOOKUP, ("tool", RESERVATION),
                  labels=_eff(action=[("duplicate-fetch", LOOKUP, True)])),
            _turn(4, LOOKUP, ("tool", RESERVATION)),  # never judged
            _turn(5, "", ("tool", RESERVATION),
                  visible="Your reservation is confirmed in economy.",
                  labels=_eff(visible=[])),
            _turn(6, "", ("user", "Thanks"), visible="You're welcome.", labels=_eff(visible=[])),
        ],
    }


FAIL = "<returncode>1</returncode>\nModuleNotFoundError: No module named 'widgets'"


def _edit(n):
    return ('str_replace_editor({"command": "str_replace", "path": "/repo/app.py", '
            f'"old_str": "v{n}", "new_str": "v{n + 1}"}})')


def swe_thrash():
    run_tests = 'bash({"command": "python -m pytest tests/test_app.py"})'
    clipped = 'bash({"command": "cat /repo/very_long_file.py' + " ...[truncated]"
    return {
        "trace_id": "fx-swe-thrash", "model": "test-model", "harness": "mini-swe",
        "benchmark": "swe_bench", "domain": "all", "task_id": "repo__1", "solved": 0.0,
        "turns": [
            _turn(1, 'str_replace_editor({"command": "view", "path": "/repo/app.py"})',
                  ("user", "Fix the failing test."),
                  reasoning="The user wants the failing test fixed. Look at app.py.",
                  labels=_eff(reasoning=[("restated", "The user wants the failing test fixed.", True)])),
            _turn(2, run_tests, ("tool", "def main(): ..."), labels=_eff(action=[])),
            _turn(3, run_tests, ("tool", FAIL),
                  labels=_eff(action=[("detour", run_tests, True)])),
            _turn(4, _edit(1), ("tool", FAIL), labels=_eff(action=[])),
            _turn(5, _edit(2), ("tool", "<returncode>0</returncode>\nedited"),
                  labels=_eff(action=[("detour", _edit(2), True)])),
            _turn(6, _edit(3), ("tool", "<returncode>0</returncode>\nedited"),
                  labels=_eff(action=[("detour", "made-up text", False)])),
            _turn(7, _edit(4), ("tool", "<returncode>0</returncode>\nedited"),
                  labels=_eff(action=[])),
            _turn(8, _edit(5), ("tool", "<returncode>0</returncode>\nedited"),
                  labels=_eff(action=[("detour", _edit(5), True)])),
            _turn(9, clipped, ("tool", "<returncode>0</returncode>\nedited"),
                  labels=_eff(action=[])),
            _turn(10, "", ("tool", "x = 1"), visible="Done.", labels=_eff(visible=[])),
        ],
    }


def clean():
    return {
        "trace_id": "fx-clean", "model": "test-model", "harness": "native",
        "benchmark": "tau2", "domain": "retail", "task_id": "3", "solved": 1.0,
        "turns": [
            _turn(1, 'find_order({"order_id": "W1"})', ("user", "Where is order W1?"),
                  labels=_eff(action=[])),
            _turn(2, "", ("tool", '{"status": "shipped"}'), visible="It has shipped.",
                  labels=_eff(visible=[])),
        ],
    }


def lines() -> list[str]:
    return [json.dumps(r, sort_keys=True) for r in (airline_loop(), swe_thrash(), clean())] + [
        '{"trace_id": "broken", "turns": ['
    ]


def write(path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines()) + "\n")


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    write(os.path.join(here, "labelled_turns.jsonl"))
