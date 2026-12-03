"""Adapter for turn-level agent trajectories with published waste labels.

This reads the format of the dataset released with *How Do AI Agents Waste
Your Money?* (Zeng, Lu, Cai et al., 2026; arXiv 2611.07238;
``huiminz3/How_Do_AI_Agents_Waste_Your_Money`` on Hugging Face, CC BY 4.0).
Each line of a file is one trajectory::

    {"trace_id", "model", "harness", "benchmark", "domain", "task_id",
     "solved", "turns": [{"round", "received": {"role", "text"},
                          "reasoning", "visible", "action",
                          "output_tokens", "reasoning_tokens", "labels"}]}

It exists so Agent Black Box can be scored against waste someone else
labelled. The labels are read by :mod:`blackbox.bench`, never by this module:
the adapter's job is only to produce the same canonical events every other
adapter produces, so the detectors run on this data exactly as they run on a
Claude Code or Codex trace. That separation is what makes the benchmark fair
-- the detectors cannot see the answers.

What this format does not carry, and what that costs:

* **No timestamps.** The stall detector needs gaps between events, so it can
  never fire here. That is a limit of the data, not a finding.
* **No input or cache tokens.** Only output and reasoning tokens are recorded
  per turn, so ``context_bloat`` (which prices re-sent input) is inert and any
  dollar figure would be invented. Costs are not reported for this format.
* **One observation per turn.** ``received`` is the last message the model saw
  before the turn. When a turn makes several tool calls, only the last call's
  result survives; earlier calls in that turn get no result event rather than
  a guessed one.
* **Truncated text.** Observations and actions were clipped by the dataset's
  authors (1,500 and 8,000 characters). Two calls that differ only past the
  clip will look identical. Rare, and stated rather than hidden.

Tool names differ by harness. A shell call is normalised to the canonical
``Bash`` with a ``command`` key, and a ``str_replace_editor`` call to the
canonical multi-file operation list, so ``retry_loop``, ``error_cluster``,
``thrash`` and ``contradiction`` understand them. An unrecognised tool keeps
its own name and arguments: it can still repeat, it just cannot be read as a
file operation.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterator

from blackbox.adapters._linking import link_results_to_calls
from blackbox.adapters.base import Trace
from blackbox.events import (
    ASSISTANT_MESSAGE,
    TOOL_CALL,
    TOOL_RESULT,
    USER_MESSAGE,
    Event,
    Usage,
)
from blackbox.toolinfo import EDIT, MULTI_FILE_KEY, READ, WRITE

NAME = "labelled-turns"

#: Where a call starts: ``name(`` at the beginning of a line. Arguments are
#: JSON, which escapes its own newlines, so a new line that opens with a name
#: and a parenthesis is a new call.
_CALL_START = re.compile(r"^([A-Za-z_][\w.\-:/]*)\(", re.M)
_TRUNCATED = " ...[truncated]"

SHELL_NAMES = frozenset(
    {"bash", "execute_bash", "shell", "run_shell_command", "terminal", "run_command", "exec"}
)
_EDITOR_NAMES = frozenset({"str_replace_editor", "str_replace_based_edit_tool"})
_EDITOR_OPS = {"view": READ, "create": WRITE, "str_replace": EDIT, "insert": EDIT,
               "undo_edit": EDIT}

_RETURNCODE = re.compile(r"<returncode>\s*(-?\d+)\s*</returncode>", re.I)
_EXIT = re.compile(r"(?:exit code|exited with code|exit status)[:\s]+(-?\d+)", re.I)
_ERROR_START = re.compile(r"^\s*(error\b|error:|exception\b|traceback \(most recent call last\))",
                          re.I)


def sniff(path: str) -> bool:
    """True when the first line is a trajectory with labelled turns."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            line = fh.readline().strip()
    except OSError:
        return False
    if not line:
        return False
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(row, dict)
        and isinstance(row.get("turns"), list)
        and "trace_id" in row
    )


# --- actions -----------------------------------------------------------------


def split_action(action: str) -> list[tuple[str, dict[str, Any]]]:
    """Every call in an ``action`` string, as ``(name, arguments)``.

    The dataset renders a turn's tool calls as ``name(arguments)`` joined by
    newlines. Each call's arguments are decoded as JSON where they start, so a
    newline *inside* an argument cannot split a call in two; only when that
    fails (clipped or non-JSON arguments) does the text fall back to splitting
    on lines that open with ``name(``. Arguments that are not a JSON object
    are kept whole under ``raw`` so the call still has a stable identity for
    repeat detection.
    """
    if not action or not action.strip():
        return []
    text = action.strip()
    clipped = text.endswith(_TRUNCATED)
    if clipped:
        text = text[: -len(_TRUNCATED)]
    # strict=False: a provider may put a raw newline inside an argument string.
    decoder = json.JSONDecoder(strict=False)
    calls: list[tuple[str, dict[str, Any]]] = []
    pos = 0
    while pos < len(text):
        match = _CALL_START.match(text, pos)
        if not match:
            break
        name, args_at = match.group(1), match.end()
        try:
            if text[args_at:args_at + 1] == ")":
                value, end = {}, args_at
            else:
                value, end = decoder.raw_decode(text, args_at)
        except json.JSONDecodeError:
            break
        if text[end:end + 1] != ")":
            break
        rest = text[end + 1:]
        if rest and not rest.startswith("\n"):
            break
        args = value if isinstance(value, dict) else {"value": value}
        calls.append(_normalise(name, args))
        pos = end + 2
    if pos >= len(text):
        return calls
    return calls + _split_lines(text[pos:], clipped)


def _split_lines(text: str, clipped: bool) -> list[tuple[str, dict[str, Any]]]:
    """The fallback: one call per line that opens with ``name(``."""
    starts = [m.start() for m in _CALL_START.finditer(text)]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    calls = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        chunk = text[start:end].strip()
        match = _CALL_START.match(chunk)
        name = match.group(1) if match else "?"
        body = chunk[match.end():] if match else chunk
        last = i + 1 == len(starts)
        if body.endswith(")") and not (clipped and last):
            body = body[:-1]
        try:
            parsed = json.loads(body) if body.strip() else {}
            args: dict[str, Any] = parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            args = {"raw": body}
        if clipped and last:
            args = {**args, "_truncated": True}
        calls.append(_normalise(name, args))
    return calls


#: File tools by lower-cased name, across harnesses, and how each touches a file.
_FILE_TOOLS = {
    "read": READ, "read_file": READ, "readfile": READ, "view": READ,
    "write": WRITE, "write_file": WRITE, "writefile": WRITE, "create_file": WRITE,
    "edit": EDIT, "edit_file": EDIT, "strreplacefile": EDIT, "str_replace": EDIT,
    "apply_edit": EDIT, "multiedit": EDIT,
}
_PATH_ARGS = ("file_path", "filePath", "path", "filename")


def _normalise(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Map a harness's tool onto the canonical one the detectors understand."""
    lowered = name.lower()
    if lowered in SHELL_NAMES:
        command = args.get("command", args.get("cmd", args.get("raw")))
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        if isinstance(command, str):
            return "Bash", {"command": command}
        return "Bash", args
    path = next((args[k] for k in _PATH_ARGS if isinstance(args.get(k), str) and args[k]), None)
    if path is None:
        return name, args
    if lowered in _EDITOR_NAMES:
        op = _EDITOR_OPS.get(str(args.get("command", "")))
    else:
        op = _FILE_TOOLS.get(lowered)
    if op:
        return name, {**args, MULTI_FILE_KEY: [{"path": path, "op": op}]}
    return name, args


def result_ok(text: str) -> bool | None:
    """Whether a tool result reports success, or None when it does not say.

    Deliberately conservative: an explicit return code decides; otherwise only
    a result that *opens* as an error counts as one. Text that merely mentions
    an error somewhere (a grep hit, a log line) is not a failed call.
    """
    if not text:
        return None
    head = text[:1500]
    match = _RETURNCODE.search(head) or _EXIT.search(head)
    if match:
        return match.group(1) == "0"
    if _ERROR_START.match(head):
        return False
    return None


# --- records -----------------------------------------------------------------


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def ordered_turns(record: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """``(round, turn)`` pairs in round order; a missing round falls back to position."""
    turns = record.get("turns")
    if not isinstance(turns, list):
        return []
    pairs = []
    for position, turn in enumerate(turns):
        if not isinstance(turn, dict):
            continue
        rnd = turn.get("round")
        pairs.append((_int(rnd) if rnd is not None else position + 1, position, turn))
    pairs.sort(key=lambda item: (item[0], item[1]))
    return [(rnd, turn) for rnd, _, turn in pairs]


def round_of_uid(uid: str) -> int | None:
    """The round an event uid from this adapter belongs to.

    A tool result is attributed to the round of the call it answers: the waste
    of a repeated or failed call lives in the turn that made it.
    """
    found = re.findall(r":r(-?\d+):", uid)
    return int(found[-1]) if found else None


def parse_record(record: dict[str, Any], source: str = "") -> Trace:
    """One trajectory record as canonical events."""
    trace_id = str(record.get("trace_id") or "trace")
    model = record.get("model")
    model = str(model) if model else None
    events: list[Event] = []
    seq = 0
    previous_calls: list[Event] = []
    previous_round: int | None = None

    for rnd, turn in ordered_turns(record):
        prefix = f"{trace_id}:r{rnd}:"
        received = turn.get("received")
        if isinstance(received, dict):
            role = str(received.get("role") or "")
            text = _text(received.get("text"))
            if role == "tool" and previous_calls:
                call = previous_calls[-1]
                ok = result_ok(text)
                # Attributed to the call's round, not this one: see round_of_uid.
                events.append(Event(
                    uid=f"{trace_id}:r{previous_round}:result",
                    seq=seq, kind=TOOL_RESULT, parent_uid=call.uid,
                    tool_use_id=call.tool_use_id, tool_name=call.tool_name,
                    tool_ok=ok, tool_output=text, raw_type="received.tool",
                    source_line=rnd,
                ))
                seq += 1
            elif text and role != "tool":
                events.append(Event(
                    uid=f"{prefix}received", seq=seq, kind=USER_MESSAGE, text=text,
                    raw_type=f"received.{role or 'unknown'}", source_line=rnd,
                ))
                seq += 1

        message_uid = f"{prefix}assistant"
        reasoning = _text(turn.get("reasoning"))
        visible = _text(turn.get("visible"))
        events.append(Event(
            uid=message_uid, seq=seq, kind=ASSISTANT_MESSAGE, model=model,
            usage=Usage(
                output_tokens=_int(turn.get("output_tokens")),
                thinking_tokens=_int(turn.get("reasoning_tokens")),
            ),
            text="\n".join(part for part in (reasoning, visible) if part),
            raw_type="turn", source_line=rnd,
        ))
        seq += 1

        calls = []
        for index, (name, args) in enumerate(split_action(_text(turn.get("action")))):
            uid = f"{prefix}call{index}"
            call = Event(
                uid=uid, seq=seq, kind=TOOL_CALL, parent_uid=message_uid, model=model,
                tool_name=name, tool_use_id=uid, tool_input=args, raw_type="action",
                source_line=rnd,
            )
            events.append(call)
            calls.append(call)
            seq += 1
        previous_calls = calls
        previous_round = rnd

    meta = {
        key: record.get(key)
        for key in ("trace_id", "model", "harness", "benchmark", "domain", "task_id", "solved")
    }
    return Trace(events=link_results_to_calls(events), source=source or trace_id,
                 adapter=NAME, meta=meta)


def iter_records(path: str) -> Iterator[tuple[int, dict[str, Any] | None]]:
    """``(line number, record)`` for every line; ``None`` for an unreadable one."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                yield lineno, None
                continue
            yield lineno, row if isinstance(row, dict) and isinstance(row.get("turns"), list) else None


def parse(path: str) -> Trace:
    """The first trajectory in a file, so ``blackbox FILE`` works on one run.

    A file in this format usually holds a hundred trajectories; the benchmark
    (``blackbox bench``) reads all of them. Analysing one at a time from the
    command line is still useful for looking at a single run's findings.
    """
    skipped = 0
    for lineno, record in iter_records(path):
        if record is None:
            skipped += 1
            continue
        trace = parse_record(record, source=f"{path}#{lineno}")
        trace.skipped_lines = skipped
        return trace
    return Trace(events=[], source=path, adapter=NAME, skipped_lines=skipped)
