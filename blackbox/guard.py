"""The live guardrail: the same detectors, run while the agent is still working.

Everything else in this package reads a run after it ends. That is the right
place to find out what went wrong, and the wrong place to stop it. A retry
loop costs money on every turn it lasts; a report on it the next morning
saves none of that money.

This module runs as a Claude Code hook. Before each tool call (``PreToolUse``)
and after it (``PostToolUse``) Claude Code hands the hook the session's
transcript path and the call. The guard parses the transcript with the normal
adapter, puts the call on the end, and asks two detectors one question:
*does this call extend a streak?*

* ``retry_loop`` -- the same acting call, with identical input, again.
* ``thrash``     -- another write to a file just written several times.

What happens next is set by severity, using the detectors' own scale:

* **warn** (default: medium) -- after the call runs, the agent is told what it
  is repeating and what the repeats have cost so far.
* **block** (default: high) -- before the call runs, it is denied, with the
  same explanation as the reason. The call never happens, so neither does the
  turn that would have followed it.

Three rules keep it from getting in the way of ordinary work, each one a case
where blocking would be wrong:

* **An edit resets a retry streak.** Running the tests, editing the code and
  running the tests again is the loop working as intended. Identical calls
  only count as retries while nothing has been written in between.
* **A streak is blocked once.** If the agent makes the same call again right
  after being blocked, it goes through with a warning. The agent has been
  told; a guard that can trap an agent is worse than no guard.
* **Calls it cannot place are allowed.** A subagent call that is not in the
  transcript yet cannot be put on the right branch, so it is not judged.

Nothing here makes a model call or opens a socket, and the decision is a pure
function of the transcript and the call -- the same input always gets the
same answer, which is what makes :func:`replay` an honest demo.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from typing import Any

from blackbox import cost as cost_mod
from blackbox import graph as graph_mod
from blackbox import toolinfo
from blackbox.describe import describe
from blackbox.detectors import retry_loops, thrash
from blackbox.detectors.base import HIGH, LOW, MEDIUM, Config, Finding
from blackbox.events import MAIN_BRANCH, TOOL_CALL, Event

# Every message the guard writes starts with this, so a call it denied can be
# recognised in the transcript afterwards and kept out of the counts.
MARKER = "[agent-blackbox guard]"

ALLOW = "allow"
WARN = "warn"
BLOCK = "block"

NEVER = "never"
_RANK = {HIGH: 0, MEDIUM: 1, LOW: 2, NEVER: 99}

GUARDED_DETECTORS = (retry_loops.NAME, thrash.NAME)


@dataclass(frozen=True)
class Policy:
    """Which severity earns a warning, and which earns a block.

    The defaults follow the detectors' own scale. A retry loop is medium at
    3 identical calls and high at 5; thrash is medium at 5 writes to one file
    and high at 8. So by default the agent hears about a retry on the 3rd
    attempt and is stopped on the 5th, and hears about a file on the 5th
    write and is stopped on the 8th.
    """

    warn_at: str = MEDIUM
    block_at: str = HIGH

    def __post_init__(self) -> None:
        for name in ("warn_at", "block_at"):
            value = getattr(self, name)
            if value not in _RANK:
                raise ValueError(f"{name} must be one of high, medium, low, never; got {value!r}")

    def action_for(self, severity: str) -> str:
        rank = _RANK.get(severity, _RANK[NEVER])
        if self.block_at != NEVER and rank <= _RANK[self.block_at]:
            return BLOCK
        if self.warn_at != NEVER and rank <= _RANK[self.warn_at]:
            return WARN
        return ALLOW


@dataclass(frozen=True)
class Decision:
    action: str
    detector: str | None = None
    severity: str | None = None
    count: int = 0
    span: int = 0
    usd: float = 0.0
    subject: str = ""
    message: str = ""
    notice: str = ""
    streak_key: str = ""

    @property
    def speaks(self) -> bool:
        return self.action != ALLOW


ALLOWED = Decision(action=ALLOW)


# --- core ------------------------------------------------------------------


def was_blocked(result: Event | None) -> bool:
    """True when a call's result is the guard's own denial."""
    return result is not None and MARKER in result.tool_output[:2000]


def check(
    calls: list[Event],
    pending: Event,
    by_uid: dict[str, Event],
    *,
    blocked: set[str] | frozenset[str] = frozenset(),
    config: Config | None = None,
    policy: Policy | None = None,
) -> Decision:
    """Judge ``pending`` against the calls before it on the same branch.

    ``calls`` are the branch's earlier tool calls in order. ``blocked`` holds
    the uids of calls the guard already denied: they did not run, so they do
    not count towards a streak, but they do mean that streak has had its one
    block. ``by_uid`` is used only to price the turns behind a streak.
    """
    config = config or Config()
    policy = policy or Policy()

    executed = [c for c in calls if c.uid not in blocked]
    events = executed + [pending]
    branch = graph_mod.Branch(name=pending.branch, root_uid=None)
    g = graph_mod.Graph(events=events, by_uid=by_uid, branches=[branch])

    candidates: list[tuple[Finding, list[Event]]] = []

    for finding in retry_loops.run(g, config):
        if pending.uid not in finding.evidence or finding.metrics.get("kind") != "retry_loop":
            continue
        streak = _since_last_write(finding, events)
        if len(streak) < config.retry_min_repeats:
            continue
        severity = HIGH if len(streak) >= 5 else MEDIUM
        candidates.append((replace(finding, severity=severity, count=len(streak)), streak))

    for finding in thrash.run(g, config):
        if pending.uid not in finding.evidence:
            continue
        members = [e for e in events if e.uid in set(finding.evidence)]
        candidates.append((finding, members))

    if not candidates:
        return ALLOWED

    finding, streak = min(candidates, key=lambda pair: pair[0].sort_key())
    action = policy.action_for(finding.severity)
    if action == ALLOW:
        return ALLOWED

    streak_key = _streak_key(finding, pending)
    if action == BLOCK and _already_blocked(streak_key, streak, calls, blocked):
        action = WARN

    index = {c.uid: i for i, c in enumerate(events)}
    span_calls = index[streak[-1].uid] - index[streak[0].uid] + 1
    earlier = [e for e in streak if e.uid != pending.uid]
    usd = _turns_usd(earlier, by_uid)
    subject = describe(pending)

    decision = Decision(
        action=action,
        detector=finding.detector,
        severity=finding.severity,
        count=len(streak),
        span=span_calls,
        usd=round(usd, 6),
        subject=subject,
        streak_key=streak_key,
    )
    # ``notice`` is the after-the-fact wording: what a PostToolUse hook says
    # when the call has already run, whatever the action would have been.
    return replace(
        decision,
        message=_message(decision, pending),
        notice=_message(replace(decision, action=WARN), pending),
    )


def _since_last_write(finding: Finding, events: list[Event]) -> list[Event]:
    """The members of a retry cluster that came after the last write.

    Identical calls only mean "nothing changed" if nothing changed. An edit
    to any file between two test runs makes the second run a new experiment,
    not a retry.
    """
    members = set(finding.evidence)
    streak: list[Event] = []
    for call in events:
        if call.uid in members:
            streak.append(call)
            continue
        kinds = {kind for _, kind in toolinfo.file_operations(call.tool_name, call.tool_input)}
        if kinds & {toolinfo.WRITE, toolinfo.EDIT}:
            streak = []
    return streak


def _streak_key(finding: Finding, pending: Event) -> str:
    if finding.detector == thrash.NAME:
        return f"thrash:{finding.metrics.get('path')}"
    return f"retry:{pending.tool_name}:{pending.input_digest()}"


def _already_blocked(
    streak_key: str, streak: list[Event], calls: list[Event], blocked: set[str] | frozenset[str]
) -> bool:
    """Has the guard already denied a call belonging to this streak?"""
    if not blocked or not streak:
        return False
    first = streak[0].seq
    for call in calls:
        if call.uid not in blocked or call.seq < first:
            continue
        if _key_of(call, streak_key) == streak_key:
            return True
    return False


def _key_of(call: Event, like: str) -> str:
    if like.startswith("thrash:"):
        for path, kind in toolinfo.file_operations(call.tool_name, call.tool_input):
            if kind in (toolinfo.WRITE, toolinfo.EDIT) and like == f"thrash:{path}":
                return like
        return ""
    return f"retry:{call.tool_name}:{call.input_digest()}"


def _turns_usd(calls: list[Event], by_uid: dict[str, Event]) -> float:
    """What the model turns that issued these calls cost, each turn once."""
    turns: dict[str, Event] = {}
    for call in calls:
        parent = by_uid.get(call.parent_uid) if call.parent_uid else None
        if parent is not None and not parent.usage.is_empty():
            turns[parent.uid] = parent
    return sum(cost_mod.event_usd(turns[uid]) for uid in sorted(turns))


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _money(usd: float) -> str:
    if usd <= 0:
        return ""
    return f" The earlier ones cost about ${usd:.2f}." if usd >= 0.01 else " The earlier ones cost under a cent."


def _message(d: Decision, pending: Event) -> str:
    what = d.subject
    if d.detector == thrash.NAME:
        path = toolinfo.target_path(pending.tool_name, pending.tool_input) or "this file"
        head = (
            f"{MARKER} This is the {_ordinal(d.count)} write to {path} in the last "
            f"{d.span} tool calls.{_money(d.usd)}"
        )
        why = (
            " Edits packed that tightly usually mean each one is fixing the last. "
            "Re-read the whole file and decide what it should contain before changing it again."
        )
    else:
        head = (
            f"{MARKER} This is the {_ordinal(d.count)} identical call in the last "
            f"{d.span} tool calls, with nothing written in between: {what}.{_money(d.usd)}"
        )
        why = (
            " Identical input will give the same result. Read the last output, change "
            "something, or try a different approach before running it again."
        )

    if d.action == BLOCK:
        return (
            head.replace(f"{MARKER} This is", f"{MARKER} Blocked. This would be", 1)
            + why
            + " (If you make this call again unchanged, it will be allowed.)"
        )
    return head + why


# --- reading a Claude Code session ---------------------------------------


# How much of a long session the hook reads. A streak is found within a
# window of a few dozen tool calls, so the last few thousand rows hold any
# streak that matters; reading them keeps the hook well under a second on a
# session of any length, where reading the whole file would not.
TAIL_LINES = 4_000
TAIL_BYTES = 24 * 1024 * 1024


def tail_lines(path: str, max_lines: int = TAIL_LINES, max_bytes: int = TAIL_BYTES) -> list[str]:
    """The last ``max_lines`` complete lines of a file, reading from the end."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        position = end
        chunks: list[bytes] = []
        newlines = 0
        while position > 0 and newlines <= max_lines and end - position < max_bytes:
            step = min(1024 * 1024, position)
            position -= step
            fh.seek(position)
            chunk = fh.read(step)
            chunks.append(chunk)
            newlines += chunk.count(b"\n")
    data = b"".join(reversed(chunks))
    lines = data.decode("utf-8", errors="replace").split("\n")
    if position > 0:
        lines = lines[1:]  # the first line was cut part-way through
    return lines[-max_lines:]


def _load(transcript_path: str | None) -> graph_mod.Graph:
    from blackbox.adapters import claude_code

    if not transcript_path or not os.path.isfile(transcript_path):
        return graph_mod.build([])
    trace = claude_code.parse_lines(tail_lines(transcript_path), source=transcript_path)
    return graph_mod.build(trace.events)


def _blocked_uids(g: graph_mod.Graph) -> set[str]:
    return {call.uid for call in g.tool_calls() if was_blocked(g.result_for(call))}


def from_hook(
    payload: dict[str, Any],
    *,
    config: Config | None = None,
    policy: Policy | None = None,
) -> Decision:
    """Judge the call described by a Claude Code hook's stdin."""
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        return ALLOWED
    tool_input = payload.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    tool_use_id = payload.get("tool_use_id")

    g = _load(payload.get("transcript_path"))
    calls = g.tool_calls()

    # The transcript is written asynchronously and may not hold this call
    # yet. When it does, judge it in place; when not, append it.
    position = next(
        (i for i, c in enumerate(calls) if tool_use_id and c.tool_use_id == tool_use_id), None
    )
    if position is not None:
        pending = calls[position]
        earlier = [c for c in calls[:position] if c.branch == pending.branch]
    else:
        if payload.get("agent_id"):
            # A subagent's call we cannot see cannot be put on its branch.
            return ALLOWED
        pending = Event(
            uid=f"pending:{tool_use_id or 'call'}",
            seq=(g.events[-1].seq + 1) if g.events else 0,
            kind=TOOL_CALL,
            parent_uid=None,
            branch=MAIN_BRANCH,
            tool_name=tool_name,
            tool_use_id=tool_use_id if isinstance(tool_use_id, str) else None,
            tool_input=tool_input,
        )
        earlier = [c for c in calls if c.branch == MAIN_BRANCH]

    return check(
        earlier,
        pending,
        g.by_uid,
        blocked=_blocked_uids(g),
        config=config,
        policy=policy,
    )


def hook_response(event_name: str, decision: Decision) -> dict[str, Any] | None:
    """The JSON a hook prints for ``decision``, or ``None`` to stay silent.

    ``PreToolUse`` only ever denies: a warning before the call would be
    noise, and saying "allow" would skip the user's own permission prompt.
    ``PostToolUse`` only ever warns: the call has run, so the agent is told
    alongside its result.
    """
    if event_name == "PreToolUse" and decision.action == BLOCK:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": decision.message,
            }
        }
    if event_name == "PostToolUse" and decision.action in (WARN, BLOCK):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": decision.notice,
            }
        }
    return None


def run_hook(
    stdin_text: str, *, config: Config | None = None, policy: Policy | None = None
) -> str:
    """Hook entry point: stdin in, stdout out. Never raises.

    A guard that crashes must not take the agent down with it, so any
    failure here means "say nothing" and the call proceeds as if the hook
    were not installed.
    """
    if os.environ.get("BLACKBOX_GUARD", "").lower() in ("0", "off", "false", "no"):
        return ""
    try:
        payload = json.loads(stdin_text)
        if not isinstance(payload, dict):
            return ""
        event_name = str(payload.get("hook_event_name") or "")
        if event_name not in ("PreToolUse", "PostToolUse"):
            return ""
        decision = from_hook(payload, config=config, policy=policy)
        response = hook_response(event_name, decision)
        return json.dumps(response) if response else ""
    except Exception:  # noqa: BLE001 -- a guard must fail open
        return ""


# --- replay: what the guard would have done on a finished run --------------


@dataclass(frozen=True)
class Intervention:
    call: Event
    decision: Decision


@dataclass(frozen=True)
class ReplayResult:
    source: str
    tool_calls: int
    total_usd: float
    interventions: list[Intervention]
    blocked_usd: float
    after_first_word_usd: float

    @property
    def warnings(self) -> int:
        return sum(1 for i in self.interventions if i.decision.action == WARN)

    @property
    def blocks(self) -> int:
        return sum(1 for i in self.interventions if i.decision.action == BLOCK)


def replay(
    path: str, *, config: Config | None = None, policy: Policy | None = None
) -> ReplayResult:
    """Walk a finished run call by call, as if the guard had been installed.

    A call the guard would have blocked is treated as blocked from then on:
    it does not count towards later streaks, and it uses up that streak's one
    block. What the agent would have done instead cannot be known, so the run
    is otherwise left as it happened.
    """
    from blackbox.adapters import registry

    config = config or Config()
    policy = policy or Policy()
    trace = registry.load(path)
    g = graph_mod.build(trace.events)
    total = cost_mod.compute(g.events).total_usd

    blocked: set[str] = set()
    interventions: list[Intervention] = []
    by_branch: dict[str, list[Event]] = {}
    spoken_streaks: set[str] = set()
    after_word: list[Event] = []
    blocked_calls: list[Event] = []

    for call in g.tool_calls():
        earlier = by_branch.setdefault(call.branch, [])
        decision = check(earlier, call, g.by_uid, blocked=blocked, config=config, policy=policy)
        if decision.speaks:
            interventions.append(Intervention(call=call, decision=decision))
            if decision.streak_key in spoken_streaks or decision.action == BLOCK:
                after_word.append(call)
            spoken_streaks.add(decision.streak_key)
            if decision.action == BLOCK:
                blocked.add(call.uid)
                blocked_calls.append(call)
        earlier.append(call)

    return ReplayResult(
        source=trace.source,
        tool_calls=len(g.tool_calls()),
        total_usd=total,
        interventions=interventions,
        blocked_usd=round(_turns_usd(blocked_calls, g.by_uid), 6),
        after_first_word_usd=round(_turns_usd(after_word, g.by_uid), 6),
    )
