"""Score the detectors against agent waste that someone else labelled.

The dataset released with *How Do AI Agents Waste Your Money?* (Zeng, Lu, Cai
et al., 2026; arXiv 2611.07238) marks, turn by turn, the spans of agent output
that could have been deleted, and names each one:

* ``duplicate-fetch`` -- a tool call that fetched what the agent already had.
* ``detour`` -- work that looked reasonable but the task did not need.
* ``restated`` -- prose repeating what is already in context.
* ``padding`` -- prose that does not advance the task (preambles, narration).
* ``unread`` -- output produced and never read.

The labels come from an LLM judge that read each whole trajectory. This module
asks a narrower question: of the turns Agent Black Box flags, with no model
and no network, how many did that judge also mark as waste, and how much of
the judge's waste do the flags reach?

How a flag becomes a turn, per detector:

* ``retry_loop`` -- every repeat *after the first* call in a cluster. The first
  call was a reasonable thing to do; the repeats are the waste. Clusters the
  tool itself calls polling or bookkeeping (``expected_repeat``) are not
  claimed as waste, so they are not counted.
* ``thrash`` -- every write in a burst after the first.
* ``error_cluster`` -- every failed call in a cluster of the same failure.
* ``contradiction`` -- reported on its own line. It flags a stale or blind
  view of a file, which is a correctness risk rather than a waste claim, so it
  is left out of the combined "waste detectors" row.
* ``stall`` and ``context_bloat`` cannot fire on this data at all: it has no
  timestamps and no input-token counts. They are listed as such, not scored.

The combined row uses the same three detectors :class:`blackbox.analysis.Analysis`
already treats as waste when it attributes cost, so the benchmark scores the
claim the tool makes rather than one invented for the occasion.

Everything here is a pure function of the files read: the scores, the counts
and their digest are identical on every run. Wall-clock time is reported
separately and kept out of the digest.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Iterable

from blackbox import detectors as detectors_mod
from blackbox import graph as graph_mod
from blackbox.adapters import labelled_turns
from blackbox.detectors.base import Config, Finding
from blackbox.events import TOOL_CALL, TOOL_RESULT

KINDS = ("duplicate-fetch", "detour", "restated", "padding", "unread")
#: The paper's "strict waste": wasted however the task went.
STRICT_KINDS = ("duplicate-fetch", "restated", "padding", "unread")
WASTE_DETECTORS = ("retry_loop", "thrash", "error_cluster")
SCORED_DETECTORS = ("retry_loop", "thrash", "error_cluster", "contradiction")
INERT_DETECTORS = {
    "stall": "needs timestamps; this data has none",
    "context_bloat": "needs input-token counts; this data records output tokens only",
}
COMBINED = "waste detectors (combined)"

README_START = "<!-- bench:start -->"
README_END = "<!-- bench:end -->"


# --- labels -------------------------------------------------------------------


@dataclass
class TurnLabels:
    """What the judge said about one turn."""

    round: int
    judged: bool
    #: kind -> characters of verified span text, across every stream.
    chars: dict[str, int] = field(default_factory=dict)
    #: The same, for spans in the ``action`` stream only (the tool calls).
    action_chars: dict[str, int] = field(default_factory=dict)

    @property
    def wasteful(self) -> bool:
        return bool(self.chars)

    @property
    def action_wasteful(self) -> bool:
        return bool(self.action_chars)


def turn_labels(rnd: int, turn: dict[str, Any]) -> TurnLabels:
    """The judge's verdict on a turn, reduced to characters per kind.

    Only verified spans count -- a quote the dataset's authors could not find
    in the text it claims to quote is a judge error, and counting it would
    score the detectors against a fabrication. A turn with no efficiency
    verdict was not judged and is left out of every denominator.
    """
    labels = turn.get("labels")
    efficiency = labels.get("efficiency") if isinstance(labels, dict) else None
    if not isinstance(efficiency, dict) or not efficiency:
        return TurnLabels(round=rnd, judged=False)
    chars: dict[str, int] = defaultdict(int)
    action_chars: dict[str, int] = defaultdict(int)
    for stream in sorted(efficiency):
        verdict = efficiency[stream]
        if not isinstance(verdict, dict) or verdict.get("error"):
            continue
        for span in verdict.get("spans") or ():
            if not isinstance(span, dict) or span.get("verified", True) is False:
                continue
            kind = str(span.get("kind") or "")
            quote = span.get("quote")
            length = len(quote) if isinstance(quote, str) else 0
            if not kind or length == 0:
                continue
            chars[kind] += length
            if stream == "action":
                action_chars[kind] += length
    return TurnLabels(round=rnd, judged=True, chars=dict(chars),
                      action_chars=dict(action_chars))


# --- flags --------------------------------------------------------------------


def flagged_rounds(findings: Iterable[Finding], graph: graph_mod.Graph) -> dict[str, set[int]]:
    """detector -> the rounds it marks as wasted work."""
    flagged: dict[str, set[int]] = {name: set() for name in SCORED_DETECTORS}
    for finding in findings:
        if finding.detector not in flagged:
            continue
        evidence = list(finding.evidence)
        if finding.detector == "retry_loop":
            if finding.metrics.get("kind") == "expected_repeat":
                continue
            evidence = evidence[1:]
        elif finding.detector == "thrash":
            evidence = evidence[1:]
        for uid in evidence:
            event = graph.by_uid.get(uid)
            if event is not None and event.kind == TOOL_RESULT and event.parent_uid:
                uid = event.parent_uid
            rnd = labelled_turns.round_of_uid(uid)
            if rnd is not None:
                flagged[finding.detector].add(rnd)
    flagged[COMBINED] = set().union(*(flagged[name] for name in WASTE_DETECTORS))
    return flagged


# --- tallies ------------------------------------------------------------------


@dataclass
class Tally:
    """Counts for one detector (or the combined row) over many turns."""

    flagged: int = 0
    flagged_wasteful: int = 0
    flagged_action_wasteful: int = 0
    flagged_unjudged: int = 0
    hit_turns: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    hit_chars: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    hit_action_chars: int = 0
    hit_all_chars: int = 0

    def add(self, labels: TurnLabels) -> None:
        if not labels.judged:
            self.flagged_unjudged += 1
            return
        self.flagged += 1
        self.flagged_wasteful += labels.wasteful
        self.flagged_action_wasteful += labels.action_wasteful
        for kind, n in labels.chars.items():
            self.hit_turns[kind] += 1
            self.hit_chars[kind] += n
            self.hit_all_chars += n
        self.hit_action_chars += sum(labels.action_chars.values())


@dataclass
class Totals:
    """What the judge labelled, over every judged turn."""

    trajectories: int = 0
    turns: int = 0
    judged_turns: int = 0
    wasteful_turns: int = 0
    action_wasteful_turns: int = 0
    kind_turns: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    kind_chars: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    action_chars: int = 0
    all_chars: int = 0
    tool_calls: int = 0

    def add(self, labels: TurnLabels) -> None:
        self.turns += 1
        if not labels.judged:
            return
        self.judged_turns += 1
        self.wasteful_turns += labels.wasteful
        self.action_wasteful_turns += labels.action_wasteful
        for kind, n in labels.chars.items():
            self.kind_turns[kind] += 1
            self.kind_chars[kind] += n
            self.all_chars += n
        self.action_chars += sum(labels.action_chars.values())


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _row(tally: Tally, totals: Totals) -> dict[str, Any]:
    base = _share(totals.wasteful_turns, totals.judged_turns)
    precision = _share(tally.flagged_wasteful, tally.flagged)
    return {
        "flagged_turns": tally.flagged,
        "flagged_unjudged_turns": tally.flagged_unjudged,
        "precision": precision,
        "precision_action_stream": _share(tally.flagged_action_wasteful, tally.flagged),
        "lift_over_random": round(precision / base, 2) if precision is not None and base else None,
        "recall_turns": {
            kind: _share(tally.hit_turns.get(kind, 0), totals.kind_turns.get(kind, 0))
            for kind in KINDS
        },
        "recall_chars": {
            kind: _share(tally.hit_chars.get(kind, 0), totals.kind_chars.get(kind, 0))
            for kind in KINDS
        },
        "share_of_all_waste_chars": _share(tally.hit_all_chars, totals.all_chars),
        "share_of_action_waste_chars": _share(tally.hit_action_chars, totals.action_chars),
    }


def _totals_dict(totals: Totals) -> dict[str, Any]:
    return {
        "trajectories": totals.trajectories,
        "turns": totals.turns,
        "judged_turns": totals.judged_turns,
        "tool_calls": totals.tool_calls,
        "wasteful_turns": totals.wasteful_turns,
        "wasteful_turn_rate": _share(totals.wasteful_turns, totals.judged_turns),
        "action_wasteful_turns": totals.action_wasteful_turns,
        "kind_turns": {k: totals.kind_turns.get(k, 0) for k in KINDS},
        "kind_chars": {k: totals.kind_chars.get(k, 0) for k in KINDS},
        "other_kinds": sorted(k for k in totals.kind_chars if k not in KINDS),
    }


# --- the run ------------------------------------------------------------------


VARIANTS = {
    # The tool as shipped.
    "default": {},
    # The dataset's duplicate-fetch needs only one repeat; the shipped retry
    # detector waits for two. This variant shows what that threshold costs.
    "two_repeats": {"retry_min_repeats": 2},
}


def jsonl_files(paths: Iterable[str]) -> list[str]:
    """Every ``.jsonl`` file under the given paths, in a stable order."""
    found: list[str] = []
    for path in paths:
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs.sort()
                found.extend(os.path.join(root, f) for f in sorted(files) if f.endswith(".jsonl"))
        elif os.path.isfile(path):
            found.append(path)
    return sorted(dict.fromkeys(found))


def _group_of(record: dict[str, Any]) -> str:
    bench = str(record.get("benchmark") or "?")
    domain = record.get("domain")
    if domain and domain not in ("all", bench):
        return f"{bench}-{domain}"
    return bench


def run(paths: Iterable[str], config: Config | None = None, limit: int | None = None) -> dict[str, Any]:
    """Score every trajectory under ``paths``. Returns the results payload."""
    base_config = config or Config()
    configs = {name: replace(base_config, **change) for name, change in VARIANTS.items()}
    files = jsonl_files(paths)
    started = time.perf_counter()

    totals = Totals()
    group_totals: dict[str, Totals] = defaultdict(Totals)
    tallies = {v: defaultdict(Tally) for v in configs}
    group_tallies = {v: defaultdict(Tally) for v in configs}
    unreadable = 0
    seen = 0

    for path in files:
        for _, record in labelled_turns.iter_records(path):
            if limit is not None and seen >= limit:
                break
            if record is None:
                unreadable += 1
                continue
            seen += 1
            group = _group_of(record)
            trace = labelled_turns.parse_record(record)
            graph = graph_mod.build(trace.events)
            labels = {rnd: turn_labels(rnd, turn) for rnd, turn in labelled_turns.ordered_turns(record)}

            totals.trajectories += 1
            group_totals[group].trajectories += 1
            calls = sum(1 for e in graph.events if e.kind == TOOL_CALL)
            totals.tool_calls += calls
            group_totals[group].tool_calls += calls
            for turn in labels.values():
                totals.add(turn)
                group_totals[group].add(turn)

            for variant, cfg in configs.items():
                flagged = flagged_rounds(detectors_mod.run_all(graph, cfg), graph)
                for detector, rounds in flagged.items():
                    for rnd in sorted(rounds):
                        turn = labels.get(rnd)
                        if turn is None:
                            continue
                        tallies[variant][detector].add(turn)
                        if detector == COMBINED:
                            group_tallies[variant][group].add(turn)
        if limit is not None and seen >= limit:
            break

    elapsed = time.perf_counter() - started
    rows = list(SCORED_DETECTORS) + [COMBINED]
    results = {
        "dataset": {
            "name": "How Do AI Agents Waste Your Money? (labelled trajectories)",
            "source": "huggingface.co/datasets/huiminz3/How_Do_AI_Agents_Waste_Your_Money",
            "paper": "arXiv:2611.07238",
            "license": "CC BY 4.0",
            "files": len(files),
            "unreadable_lines": unreadable,
        },
        "totals": _totals_dict(totals),
        "config": base_config.to_dict(),
        "variants": {
            variant: {
                "config_changes": VARIANTS[variant],
                "detectors": {name: _row(tallies[variant][name], totals) for name in rows},
                "by_group": {
                    group: {
                        "totals": _totals_dict(group_totals[group]),
                        "combined": _row(group_tallies[variant][group], group_totals[group]),
                    }
                    for group in sorted(group_totals)
                },
            }
            for variant in configs
        },
        "inert_detectors": INERT_DETECTORS,
        "model_calls": 0,
    }
    results["digest"] = digest(results)
    results["run"] = {
        "seconds": round(elapsed, 2),
        "trajectories_per_second": round(totals.trajectories / elapsed, 1) if elapsed else None,
    }
    return results


def digest(results: dict[str, Any]) -> str:
    """Hash of everything except the clock, so two runs can be compared."""
    stable = {k: v for k, v in results.items() if k not in ("digest", "run")}
    blob = json.dumps(stable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --- rendering ----------------------------------------------------------------


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def headline(results: dict[str, Any], variant: str = "default") -> str:
    totals = results["totals"]
    row = results["variants"][variant]["detectors"][COMBINED]
    seconds = results.get("run", {}).get("seconds")
    if seconds is None:
        timing = ""
    elif seconds < 1:
        timing = " in under a second"
    else:
        timing = f" in {seconds:g} seconds"
    lift = row["lift_over_random"]
    lift_text = f", {lift:g}x the rate for a turn picked at random" if lift else ""
    return (
        f"On {totals['trajectories']:,} labelled trajectories ({totals['judged_turns']:,} judged turns), "
        f"Agent Black Box flagged {row['flagged_turns']:,} turns as wasted work{timing}, "
        f"with no model calls. {_pct(row['precision'])} of them were also marked as waste "
        f"by the paper's judge (against {_pct(totals['wasteful_turn_rate'])} of all turns"
        f"{lift_text}). They reached "
        f"{_pct(row['recall_turns']['duplicate-fetch'])} of the turns labelled duplicate-fetch "
        f"and {_pct(row['recall_turns']['detour'])} of those labelled detour."
    )


def markdown(results: dict[str, Any]) -> str:
    """The README section, regenerated from a results payload."""
    totals = results["totals"]
    lines = [headline(results), ""]
    lines.append(
        "| detector | settings | turns flagged | also judged waste | lift | "
        "duplicate-fetch found | detour found | restated found | padding found |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for variant, block in results["variants"].items():
        label = "shipped" if variant == "default" else "retry at 2 repeats"
        for name, row in block["detectors"].items():
            if variant != "default" and name not in ("retry_loop", COMBINED):
                continue
            lift = "n/a" if row["lift_over_random"] is None else f"{row['lift_over_random']:g}x"
            rt = row["recall_turns"]
            lines.append(
                f"| {name} | {label} | {row['flagged_turns']:,} | {_pct(row['precision'])} | {lift} | "
                f"{_pct(rt['duplicate-fetch'])} | {_pct(rt['detour'])} | "
                f"{_pct(rt['restated'])} | {_pct(rt['padding'])} |"
            )
    lines.append("")
    lines.append(
        f"Judged turns: {totals['judged_turns']:,}. Turns with any labelled waste: "
        f"{totals['wasteful_turns']:,} ({_pct(totals['wasteful_turn_rate'])}). "
        "Labelled turns per kind: "
        + ", ".join(f"{k} {totals['kind_turns'][k]:,}" for k in KINDS)
        + "."
    )
    by_group = results["variants"]["default"]["by_group"]
    if by_group:
        lines += ["", "| benchmark | trajectories | turns flagged | also judged waste | detour found |",
                  "|---|---:|---:|---:|---:|"]
        for group, block in by_group.items():
            row = block["combined"]
            lines.append(
                f"| {group} | {block['totals']['trajectories']:,} | {row['flagged_turns']:,} | "
                f"{_pct(row['precision'])} | {_pct(row['recall_turns']['detour'])} |"
            )
    run_info = results.get("run", {})
    lines += [
        "",
        f"Model calls: {results['model_calls']}. Wall time: {run_info.get('seconds', 'n/a')} s "
        f"on one CPU core. Results digest: `{results['digest'][:16]}`.",
    ]
    return "\n".join(lines) + "\n"


def update_readme(readme: str, section: str) -> str:
    """Replace the text between the benchmark markers with ``section``."""
    start = readme.find(README_START)
    end = readme.find(README_END)
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"README has no {README_START} ... {README_END} block")
    return readme[: start + len(README_START)] + "\n" + section + readme[end:]
