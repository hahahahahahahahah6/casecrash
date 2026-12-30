"""Detect checkout hazards in a Git index or bare repository HEAD tree.

Paths remain bytes and are decoded with surrogateescape for display.
"""

from __future__ import annotations

import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass, field


class NotAGitRepo(Exception):
    """Raised when the target directory is not inside a git repository."""


class GitNotFound(Exception):
    """Raised when the git executable cannot be found."""


GITLINK_MODE = b"160000"


@dataclass
class IndexEntry:
    name: bytes
    mode: bytes
    sha: bytes
    stage: bytes


@dataclass
class Collision:
    kind: str  # "case" | "normalization" | "exact-duplicate"
    names: list[bytes] = field(default_factory=list)

    detail: str = ""

    @property
    def platforms(self) -> list[str]:
        if self.kind == "windows-incompatible":
            return ["Windows"]
        if self.kind in ("case", "case+normalization", "directory-case", "directory-case+normalization", "path-too-long"):
            return ["macOS", "Windows"]
        if self.kind in ("normalization", "directory-normalization"):
            return ["macOS"]
        return ["macOS", "Windows", "Linux"]


@dataclass
class ScanResult:
    repo_root: str
    files_scanned: int
    gitlinks_skipped: int
    collisions: list[Collision] = field(default_factory=list)

    @property
    def has_collisions(self) -> bool:
        return bool(self.collisions)


# ---------------------------------------------------------------------------
# display helpers
# ---------------------------------------------------------------------------

def _safe_char(ch: str) -> str:
    code = ord(ch)
    if 0xDC80 <= code <= 0xDCFF:  # surrogateescape byte
        return "\\x%02x" % (code - 0xDC00)
    return ch


def safe_display(raw: bytes) -> str:
    """Lossless-ish printable form of a raw filename.

    Undecodable bytes become ``\\xNN`` escapes; everything else passes
    through unchanged.
    """
    return "".join(_safe_char(c) for c in raw.decode("utf-8", "surrogateescape"))


def escaped_display(raw: bytes) -> str:
    """Like :func:`safe_display` but renders every non-ASCII char as \\uXXXX.

    Makes NFC-vs-NFD differences visible in reports.
    """
    out = []
    for ch in raw.decode("utf-8", "surrogateescape"):
        code = ord(ch)
        if 0xDC80 <= code <= 0xDCFF:
            out.append("\\x%02x" % (code - 0xDC00))
        elif code > 0x7E or code < 0x20:
            out.append("\\u%04x" % code)
        else:
            out.append(ch)
    return "".join(out)


def normalization_form(raw: bytes) -> str:
    """Best-effort NFC/NFD label for a filename, '' when not applicable."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    nfc = unicodedata.normalize("NFC", text)
    nfd = unicodedata.normalize("NFD", text)
    if text == nfc and text != nfd:
        return "NFC"
    if text == nfd and text != nfc:
        return "NFD"
    if text != nfc and text != nfd:
        return "mixed"
    return ""  # pure ASCII, form is irrelevant


# ---------------------------------------------------------------------------
# index reading
# ---------------------------------------------------------------------------

def _run_git(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git"] + args,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={k: v for k, v in os.environ.items() if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX"}},
        )
    except FileNotFoundError as exc:
        raise GitNotFound(
            "the 'git' executable was not found on PATH; "
            "casecrash needs git to read the index"
        ) from exc


def repo_root(path: str) -> str:
    """Return the worktree root or bare repository directory."""
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise NotAGitRepo("%r does not exist" % path)
    if os.path.isfile(path):
        path = os.path.dirname(path)
    bare = _run_git(["rev-parse", "--is-bare-repository"], cwd=path)
    if bare.returncode:
        raise NotAGitRepo("%r is not inside a git repository" % path)
    option = "--absolute-git-dir" if bare.stdout.strip() == b"true" else "--show-toplevel"
    proc = _run_git(["rev-parse", option], cwd=path)
    if proc.returncode:
        raise NotAGitRepo("%r is not inside a git repository" % path)
    return proc.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n")


def _read_root(root: str) -> tuple[list[IndexEntry], int]:
    bare = _run_git(["rev-parse", "--is-bare-repository"], cwd=root)
    is_bare = bare.stdout.strip() == b"true"
    if is_bare:
        head = _run_git(["rev-parse", "--verify", "HEAD"], cwd=root)
        if head.returncode:
            # An unborn HEAD is empty; other broken references are errors.
            symbolic = _run_git(["symbolic-ref", "-q", "HEAD"], cwd=root)
            if symbolic.returncode == 0:
                return [], 0
            raise NotAGitRepo("could not read HEAD of %r" % root)
        proc = _run_git(["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd=root)
    else:
        proc = _run_git(["ls-files", "-s", "-z", "--full-name"], cwd=root)
    if proc.returncode:
        raise NotAGitRepo("could not read repository %r: %s" % (root, proc.stderr.decode("utf-8", "replace").strip()))
    entries = []
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        head, _, name = record.partition(b"\t")
        parts = head.split(b" ")
        if len(parts) < 3 or not name:
            continue
        mode, sha, stage = (parts[0], parts[2], b"0") if is_bare else parts[:3]
        entries.append(IndexEntry(name, mode, sha, stage))
    return entries, sum(e.mode == GITLINK_MODE for e in entries)


def read_index(path: str) -> tuple[list[IndexEntry], int]:
    """Read index entries (or a bare repository's HEAD), including gitlinks."""
    return _read_root(repo_root(path))


# ---------------------------------------------------------------------------
# collision detection
# ---------------------------------------------------------------------------

def _simple_fold(text: str) -> str:
    return "".join(folded if len(folded) == 1 else ch
                   for ch in text for folded in [ch.casefold()])


def _collision_key(raw: bytes) -> tuple[str, object]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ("raw", raw.lower())
    return ("text", unicodedata.normalize("NFC", _simple_fold(text)))


def _pair_kind(a: bytes, b: bytes) -> str:
    fa = _simple_fold(a.decode("utf-8", "surrogateescape"))
    fb = _simple_fold(b.decode("utf-8", "surrogateescape"))
    return "case" if fa == fb else "normalization"


def _classify(names: list[bytes]) -> str:
    kinds = {_pair_kind(a, b) for i, a in enumerate(names) for b in names[i + 1:]}
    return "case+normalization" if len(kinds) > 1 else next(iter(kinds))


def _component_issues(component: bytes) -> tuple[list[str], bool]:
    text = component.decode("utf-8", "surrogateescape")
    stem = text.split(".", 1)[0].rstrip(" .").upper()
    reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    reserved.update(prefix + n for prefix in ("COM", "LPT") for n in "0123456789¹²³")
    reasons = []
    if stem in reserved:
        reasons.append("reserved device name")
    if any(c in '<>:"|?*' or ord(c) < 32 for c in text):
        reasons.append("invalid character")
    if text.endswith((".", " ")):
        reasons.append("trailing dot or space")
    if text in ("", ".", ".."):
        reasons.append("empty or relative component")
    if "\\" in text:
        reasons.append("backslash separator")
    lower = text.lower()
    protected = lower.rstrip(" .") == ".git" or lower.startswith(".git:") or lower == "git~1"
    return reasons, protected


def find_collisions(entries: list[IndexEntry]) -> list[Collision]:
    collisions: list[Collision] = []
    seen: dict[tuple[bytes, bytes, bytes], int] = {}
    nodes: dict[bytes, set[str]] = {}
    examples: dict[bytes, set[bytes]] = {}
    for entry in entries:
        key = (entry.name, entry.mode, entry.sha)
        seen[key] = seen.get(key, 0) + 1
        parts = entry.name.split(b"/")
        for i in range(len(parts)):
            prefix = b"/".join(parts[:i + 1])
            node_type = "directory" if i < len(parts) - 1 or entry.mode == GITLINK_MODE else "file"
            nodes.setdefault(prefix, set()).add(node_type)
            examples.setdefault(prefix, set()).add(entry.name)
    for (name, _, _), count in seen.items():
        if count > 1:
            collisions.append(Collision("exact-duplicate", [name, name]))
    groups: dict[tuple[str, object], list[bytes]] = {}
    for name in nodes:
        groups.setdefault(_collision_key(name), []).append(name)
    suppressed: list[set[bytes]] = []
    for names in sorted(groups.values(), key=lambda ns: (min(n.count(b"/") for n in ns), sorted(ns))):
        names = sorted(names)
        dirs = [n for n in names if "directory" in nodes[n]]
        files = [n for n in names if "file" in nodes[n]]
        if len(files) > 1:
            collisions.append(Collision(_classify(files), files))
        involved = sorted(set(dirs + files))
        has_file_dir = bool(dirs and files and (len(involved) > 1 or any(len(nodes[n]) > 1 for n in involved)))
        if not has_file_dir and len(dirs) < 2:
            continue
        if any(all(any(n.startswith(p + b"/") for p in parent) for n in involved) for parent in suppressed):
            continue
        kind = "file-directory" if has_file_dir else "directory-" + _classify(dirs)
        affected = sorted({e for n in involved for e in examples[n]})
        detail = "Example affected paths: " + ", ".join(escaped_display(e) for e in affected)
        collisions.append(Collision(kind, involved, detail))
        suppressed.append(set(involved))
    for prefix in sorted(nodes):
        component = prefix.split(b"/")[-1]
        reasons, protected = _component_issues(component)
        example = escaped_display(sorted(examples[prefix])[0])
        if reasons:
            collisions.append(Collision("windows-incompatible", [prefix], ", ".join(reasons) + "; example: " + example))
        if protected:
            collisions.append(Collision("protected-path", [prefix], "Protected .git path; example: " + example))
        if len(component) > 255:
            collisions.append(Collision("path-too-long", [prefix], "Component is %d bytes; example: %s" % (len(component), example)))
    order = {"exact-duplicate": 0, "normalization": 1, "case": 2}
    collisions.sort(key=lambda c: (order.get(c.kind, 3), c.names[0], c.kind, c.names))
    return collisions


def scan(path: str = ".") -> ScanResult:
    """Scan the index, or the HEAD tree of a bare repository."""
    root = repo_root(path)
    entries, gitlinks = _read_root(root)
    return ScanResult(root, len({e.name for e in entries if e.mode != GITLINK_MODE}), gitlinks, find_collisions(entries))
