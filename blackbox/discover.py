"""Finding trace files, so nobody has to know a UUID.

Agent transcripts live at ``~/.claude/projects/<encoded-cwd>/<session-id>.jsonl``.
Nobody remembers the session id of the run they just finished, and requiring it
is the difference between a tool people try once and a tool people use.

The directory name is the working directory with every non-alphanumeric
character replaced by a hyphen. That rule is derived, not assumed: it was
checked against every project directory on the machine this was written on by
comparing each directory name to the ``cwd`` recorded inside its transcripts.
"""

from __future__ import annotations

import glob
import json
import os
import re
from dataclasses import dataclass

DEFAULT_ROOT = os.path.expanduser("~/.claude/projects")

# Other agents keep their transcripts elsewhere and encode the project
# differently -- Codex files record the working directory inside the file
# rather than in the path. Discovery handles both so "which agent wrote this"
# is never a question the user has to answer.
CODEX_ROOTS = (
    os.path.expanduser("~/.codex/sessions"),
    os.path.expanduser("~/.codex/archived_sessions"),
)


def all_roots() -> list[str]:
    """Every transcript root that exists on this machine."""
    roots = [DEFAULT_ROOT, *CODEX_ROOTS]
    return [r for r in roots if os.path.isdir(r)]

_NON_ALNUM = re.compile(r"[^A-Za-z0-9]")


def encode_cwd(path: str) -> str:
    """The project directory name a working directory maps to."""
    return _NON_ALNUM.sub("-", os.path.abspath(path))


@dataclass
class Session:
    path: str
    project: str
    modified: float
    size: int
    cwd: str | None = None

    @property
    def session_id(self) -> str:
        return os.path.splitext(os.path.basename(self.path))[0]

    @property
    def label(self) -> str:
        """A readable project name, however the vendor recorded it."""
        if self.cwd:
            return self.cwd
        return decode_project(self.project)


def _session(path: str) -> Session:
    stat = os.stat(path)
    return Session(
        path=path,
        project=os.path.basename(os.path.dirname(path)),
        modified=stat.st_mtime,
        size=stat.st_size,
        cwd=recorded_cwd(path),
    )


def recorded_cwd(path: str, max_lines: int = 40) -> str | None:
    """The working directory a transcript names inside itself, if it does.

    Codex records it in a header row instead of encoding it into the path.
    Only the first few lines are read, so this stays cheap enough to run
    across every transcript on the machine. The scan stops at the first row
    that names one, which is usually the third line; the limit is for the
    minority of transcripts that get there later.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for _ in range(max_lines):
                line = fh.readline()
                if not line:
                    return None
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    return None
                if not isinstance(row, dict):
                    return None
                payload = row.get("payload")
                if isinstance(payload, dict) and isinstance(payload.get("cwd"), str):
                    return payload["cwd"]
                if isinstance(row.get("cwd"), str):
                    return row["cwd"]
    except OSError:
        return None
    return None


def traces_in(path: str) -> list[str]:
    """Every trace under ``path``, which may be a file, a directory or a glob."""
    if os.path.isfile(path):
        return [path]
    if os.path.isdir(path):
        return sorted(glob.glob(os.path.join(path, "**", "*.jsonl"), recursive=True))
    return sorted(glob.glob(path, recursive=True))


def candidate_dirs(cwd: str | None = None, root: str | None = None) -> list[str]:
    """Every project directory this working directory could be recorded under.

    A path and its symlink-resolved form encode differently -- on macOS
    ``/tmp/x`` resolves to ``/private/tmp/x`` -- and the agent recorded
    whichever one it saw. Checking both is the difference between finding a
    session and reporting that none exists.
    """
    root = root or DEFAULT_ROOT
    base = cwd or os.getcwd()
    names = []
    for variant in (os.path.abspath(base), os.path.realpath(base)):
        name = encode_cwd(variant)
        if name not in names:
            names.append(name)
    return [os.path.join(root, name) for name in names]


def sessions_for_cwd(cwd: str | None = None, root: str | None = None) -> list[Session]:
    """Sessions recorded for one working directory, newest first."""
    found: dict[str, Session] = {}

    # Path-encoded projects (Claude Code).
    for directory in candidate_dirs(cwd, root or DEFAULT_ROOT):
        if not os.path.isdir(directory):
            continue
        for path in glob.glob(os.path.join(directory, "*.jsonl")):
            found.setdefault(os.path.realpath(path), _session(path))

    # Transcripts that record their working directory inside the file.
    if root is None:
        wanted = {os.path.abspath(cwd or os.getcwd()), os.path.realpath(cwd or os.getcwd())}
        for codex_root in CODEX_ROOTS:
            if not os.path.isdir(codex_root):
                continue
            for path in glob.glob(os.path.join(codex_root, "**", "*.jsonl"), recursive=True):
                real = os.path.realpath(path)
                if real in found:
                    continue
                recorded = recorded_cwd(path)
                if recorded and (
                    os.path.abspath(recorded) in wanted or os.path.realpath(recorded) in wanted
                ):
                    found[real] = _session(path)

    return sorted(found.values(), key=lambda s: s.modified, reverse=True)


def latest_for_cwd(cwd: str | None = None, root: str | None = None) -> Session | None:
    """The most recently written session for this working directory."""
    found = sessions_for_cwd(cwd, root)
    return found[0] if found else None


def recent_sessions(root: str | None = None, limit: int = 20) -> list[Session]:
    """The most recently written sessions across every project."""
    roots = [root] if root else all_roots()
    seen: dict[str, Session] = {}
    for base in roots:
        for path in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True):
            seen.setdefault(os.path.realpath(path), _session(path))
    found = sorted(seen.values(), key=lambda s: s.modified, reverse=True)
    return found[:limit]


def _encode_component(component: str) -> str:
    """How a path component appears once encoded into a directory name."""
    return re.sub(r"[^A-Za-z0-9]", "-", component)


def _resolve_encoded(name: str) -> str | None:
    """The real path an encoded project directory name came from.

    The encoding is lossy in one direction only: separators, spaces, dots and
    literal hyphens all become ``-``. Going back, the filesystem is the one
    thing that can say which was which, so walk the candidates a level at a
    time and keep the branch that exists. Returns None when nothing on disk
    matches, which includes every project that has since been moved.
    """
    if not name.startswith("-"):
        return None
    rest = name[1:]
    if not rest:
        return None

    def walk(prefix: str, remainder: str) -> str | None:
        try:
            entries = sorted(os.listdir(prefix or "/"))
        except OSError:
            return None
        # A whole component that matches wins over splitting the same text
        # across two directories, so a real ``untitled folder`` is preferred
        # to an ``untitled/folder`` that also happens to exist.
        for entry in entries:
            if remainder == _encode_component(entry):
                return f"{prefix}/{entry}"
        for entry in entries:
            encoded = _encode_component(entry)
            if remainder.startswith(f"{encoded}-"):
                found = walk(f"{prefix}/{entry}", remainder[len(encoded) + 1 :])
                if found:
                    return found
        return None

    return walk("", rest)


def decode_project(name: str) -> str:
    """A readable label for an encoded project directory name.

    Resolved against the filesystem where possible, because the encoding
    cannot be inverted on its own: ``-Users-me-agent-blackbox`` is both
    ``/Users/me/agent-blackbox`` and ``/Users/me/agent/blackbox``, and only
    the disk knows. When the directory is gone, fall back to the lossy
    expansion -- presentation only, never used to resolve a path.
    """
    resolved = _resolve_encoded(name)
    if resolved:
        return resolved
    decoded = name.replace("-", "/")
    if name.startswith("-"):
        return "/" + decoded.lstrip("/")
    return decoded or name
