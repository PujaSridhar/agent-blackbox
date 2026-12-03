"""``blackbox guard``: install, run and replay the live guardrail.

    blackbox guard install            # add the hook to .claude/settings.json
    blackbox guard install --scope local
    blackbox guard uninstall
    blackbox guard replay run.jsonl   # what it would have done on a finished run
    blackbox guard hook               # what Claude Code runs (reads stdin)

Nothing is written anywhere unless you run ``install``, and ``install
--dry-run`` shows the change without making it.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Any

from blackbox import guard
from blackbox.detectors.base import Config

# Any hook command containing this is ours; install replaces it and
# uninstall removes it, without touching anyone else's hooks.
COMMAND_SIGNATURE = "blackbox guard hook"
EVENTS = ("PreToolUse", "PostToolUse")
SEVERITIES = ("high", "medium", "low", "never")


def _add_policy_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--warn-at",
        choices=SEVERITIES,
        default=guard.Policy.warn_at,
        help="severity at which the agent is told (default medium)",
    )
    parser.add_argument(
        "--block-at",
        choices=SEVERITIES,
        default=guard.Policy.block_at,
        help="severity at which the call is denied (default high; 'never' only warns)",
    )
    parser.add_argument("--retry-min-repeats", type=int, default=Config.retry_min_repeats)
    parser.add_argument("--retry-window", type=int, default=Config.retry_window)
    parser.add_argument("--thrash-min-edits", type=int, default=Config.thrash_min_edits)
    parser.add_argument("--thrash-window", type=int, default=Config.thrash_window)


def _config(args: argparse.Namespace) -> Config:
    return Config(
        retry_min_repeats=args.retry_min_repeats,
        retry_window=args.retry_window,
        thrash_min_edits=args.thrash_min_edits,
        thrash_window=args.thrash_window,
    )


def _policy(args: argparse.Namespace) -> guard.Policy:
    return guard.Policy(warn_at=args.warn_at, block_at=args.block_at)


def _policy_argv(args: argparse.Namespace) -> list[str]:
    """Flags to bake into the installed command: only the non-defaults."""
    defaults = {
        "warn_at": guard.Policy.warn_at,
        "block_at": guard.Policy.block_at,
        "retry_min_repeats": Config.retry_min_repeats,
        "retry_window": Config.retry_window,
        "thrash_min_edits": Config.thrash_min_edits,
        "thrash_window": Config.thrash_window,
    }
    out: list[str] = []
    for name, default in defaults.items():
        value = getattr(args, name)
        if value != default:
            out += [f"--{name.replace('_', '-')}", str(value)]
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blackbox guard",
        description=(
            "Stop retry loops and file thrash while a Claude Code agent is running. "
            "Same detectors as the report, run as a hook. Offline, no model calls."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    hook = sub.add_parser("hook", help="run as a Claude Code hook (reads the event on stdin)")
    _add_policy_flags(hook)

    install = sub.add_parser("install", help="add the hook to a Claude Code settings file")
    _add_policy_flags(install)
    install.add_argument(
        "--scope",
        choices=("project", "local", "user"),
        default="project",
        help=(
            "project: .claude/settings.json (shared through git); "
            "local: .claude/settings.local.json (just you); "
            "user: ~/.claude/settings.json (every project)"
        ),
    )
    install.add_argument("--dir", default=".", help="project directory (default: here)")
    install.add_argument("--dry-run", action="store_true", help="print the result, write nothing")

    uninstall = sub.add_parser("uninstall", help="remove the hook from a settings file")
    uninstall.add_argument("--scope", choices=("project", "local", "user"), default="project")
    uninstall.add_argument("--dir", default=".")

    rep = sub.add_parser("replay", help="show what the guard would have done on a finished run")
    rep.add_argument("trace", help="a Claude Code or Codex trace file")
    _add_policy_flags(rep)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "hook":
        out = guard.run_hook(sys.stdin.read(), config=_config(args), policy=_policy(args))
        if out:
            sys.stdout.write(out + "\n")
        return 0
    if args.command == "install":
        return _install(args)
    if args.command == "uninstall":
        return _uninstall(args)
    if args.command == "replay":
        return _replay(args)
    return 2


# --- settings files ----------------------------------------------------------


def settings_path(scope: str, directory: str = ".") -> str:
    if scope == "user":
        return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    name = "settings.local.json" if scope == "local" else "settings.json"
    return os.path.join(os.path.abspath(directory), ".claude", name)


def hook_command(extra: list[str] | None = None) -> str:
    """The command Claude Code will run.

    ``blackbox`` when it is on PATH, which is what a shared settings file
    wants. Otherwise this interpreter, so an install made with ``uvx`` or
    from a virtualenv still points at something that exists.
    """
    base = "blackbox" if shutil.which("blackbox") else f'"{sys.executable}" -m blackbox'
    return " ".join([base, "guard", "hook", *(extra or [])])


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and COMMAND_SIGNATURE in str(handler.get("command", ""))


def _without_ours(groups: Any) -> list[Any]:
    """Drop our handlers from a list of matcher groups, keeping everyone else's."""
    kept = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            kept.append(group)
            continue
        handlers = group.get("hooks")
        if not isinstance(handlers, list):
            kept.append(group)
            continue
        remaining = [h for h in handlers if not _is_ours(h)]
        if remaining:
            kept.append({**group, "hooks": remaining})
        elif not any(_is_ours(h) for h in handlers):
            kept.append(group)
    return kept


def install_into(settings: dict[str, Any], command: str) -> dict[str, Any]:
    """Return ``settings`` with the guard registered once on both events."""
    out = dict(settings)
    hooks = dict(out.get("hooks") or {})
    for event in EVENTS:
        groups = _without_ours(hooks.get(event))
        groups.append(
            {"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": 10}]}
        )
        hooks[event] = groups
    out["hooks"] = hooks
    return out


def uninstall_from(settings: dict[str, Any]) -> dict[str, Any]:
    out = dict(settings)
    hooks = dict(out.get("hooks") or {})
    for event in list(hooks):
        groups = _without_ours(hooks[event])
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if hooks:
        out["hooks"] = hooks
    else:
        out.pop("hooks", None)
    return out


def _read_settings(path: str) -> dict[str, Any] | None:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: could not read {path}: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        print(f"error: {path} is not a JSON object", file=sys.stderr)
        return None
    return data


def _write_settings(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")


def _install(args: argparse.Namespace) -> int:
    path = settings_path(args.scope, args.dir)
    current = _read_settings(path)
    if current is None:
        return 1
    command = hook_command(_policy_argv(args))
    updated = install_into(current, command)
    if args.dry_run:
        print(f"would write {path}:")
        print(json.dumps(updated, indent=2))
        return 0
    _write_settings(path, updated)
    print(f"guard installed in {path}")
    print(f"  command  {command}")
    print(
        f"  warns at {args.warn_at}, blocks at {args.block_at}. "
        "Takes effect in new Claude Code sessions."
    )
    print("  turn it off for one session with BLACKBOX_GUARD=off, or run 'blackbox guard uninstall'")
    if args.scope == "project" and not command.startswith("blackbox "):
        print(
            "  note: 'blackbox' is not on PATH, so the command names this machine's Python.\n"
            "        .claude/settings.json is shared through git; consider --scope local."
        )
    return 0


def _uninstall(args: argparse.Namespace) -> int:
    path = settings_path(args.scope, args.dir)
    if not os.path.exists(path):
        print(f"nothing to do: {path} does not exist")
        return 0
    current = _read_settings(path)
    if current is None:
        return 1
    updated = uninstall_from(current)
    if updated == current:
        print(f"nothing to do: the guard is not in {path}")
        return 0
    _write_settings(path, updated)
    print(f"guard removed from {path}")
    return 0


# --- replay --------------------------------------------------------------------


def _replay(args: argparse.Namespace) -> int:
    from blackbox.adapters.registry import NoAdapterError

    if not os.path.exists(args.trace):
        print(f"error: no such file: {args.trace}", file=sys.stderr)
        return 1
    try:
        result = guard.replay(args.trace, config=_config(args), policy=_policy(args))
    except NoAdapterError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(render_replay(result, _policy(args)))
    return 0


def render_replay(result: guard.ReplayResult, policy: guard.Policy) -> str:
    lines = [
        f"AGENT BLACK BOX   guard replay of {os.path.basename(result.source)}",
        f"  {result.tool_calls} tool calls · ${result.total_usd:.2f} run cost · "
        f"warns at {policy.warn_at}, blocks at {policy.block_at}",
        "",
    ]
    if not result.interventions:
        lines.append("  the guard would have stayed quiet on this run")
        return "\n".join(lines)

    for item in result.interventions:
        d = item.decision
        label = "BLOCK" if d.action == guard.BLOCK else "warn "
        if d.detector == "thrash":
            what = f"{_ordinal(d.count)} write in {d.span} calls  {d.subject}"
        else:
            what = f"{_ordinal(d.count)} identical call  {d.subject}"
        spent = f"   ${d.usd:.2f} so far" if d.usd >= 0.01 else ""
        lines.append(f"  line {item.call.source_line:<5} {label}  {d.detector:<10} {_cut(what, 70)}{spent}")

    first_block = next((i for i in result.interventions if i.decision.action == guard.BLOCK), None)
    if first_block is not None:
        lines += ["", "  what the agent would have read instead of running that call:", ""]
        lines += ["    " + chunk for chunk in _wrap(first_block.decision.message, 74)]

    lines += [
        "",
        f"  {result.blocks} block(s), {result.warnings} warning(s)",
        f"  the calls it would have blocked were issued by turns costing ${result.blocked_usd:.2f};",
        f"  turns that kept a streak going after the guard first spoke cost ${result.after_first_word_usd:.2f}",
        "  (what the agent would have done instead is unknown, so these are what the",
        "  guard stood in front of, not a promised saving)",
    ]
    return "\n".join(lines)


def _ordinal(n: int) -> str:
    return guard._ordinal(n)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _wrap(text: str, width: int) -> list[str]:
    words, lines, current = text.split(), [], ""
    for word in words:
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines
