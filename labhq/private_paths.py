"""Private path defaults, aliases and credential detection."""
from __future__ import annotations

import ntpath
import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from .settings import Settings

# Relative to the runner account's home. Protect these paths even before they exist.
DEFAULT_HOME_ENTRIES = (
    ".ssh", ".aws", ".azure", ".gnupg", ".docker", ".kube", ".config/gh", ".config/gcloud",
    ".git-credentials", ".netrc", ".claude", ".claude.json", ".codex", ".gemini", ".env",
    "AppData/Local/Google/Chrome/User Data", "AppData/Local/Microsoft/Edge/User Data",
    "AppData/Roaming/Mozilla/Firefox",
    ".config/google-chrome", ".config/microsoft-edge", ".mozilla",
)
CONFIG_LABEL = "labhq 설정 파일"
STATE_LABEL = "labhq 상태 폴더"
OUTSIDE_HOME_LABEL = "홈 밖 개인 경로"
# Variables a shell can spell a home path with; each is replaced by its value before matching.
_PATH_VARS = ("USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME")
_HOME_MARK = "\x00home"
_NAME_CHARS = frozenset("._-")


def host_home() -> str:
    """The runner account's home on this host (tests point it at an empty folder)."""
    return os.path.expanduser("~")


@dataclass(frozen=True)
class PrivatePaths:
    paths: tuple[str, ...] = ()    # active paths plus their real path when a link/junction differs
    labels: tuple[str, ...] = ()   # one `~` or role label per active entry; never an absolute path
    skipped: tuple[str, ...] = ()  # labels of entries that contain or equal a work folder
    enabled: bool = True           # False when policy.private_paths is an explicit empty list
    open_reads: tuple[str, ...] = ()  # folders this task may read even inside a path above (never write)


def _expand(raw: str, home: str) -> str:
    if raw == "~" or raw.startswith(("~/", "~\\")):
        raw = home + raw[1:]
    raw = os.path.expandvars(raw)
    return os.path.normpath(raw) if os.path.isabs(raw) else raw


def _host_windows() -> bool:
    return os.name == "nt"


def _case_insensitive(path: str) -> bool:
    """Whether `path` names the same entry in any case: a Windows spelling or host, or a case-insensitive POSIX
    volume (macOS default). A POSIX path that does not exist keeps its case."""
    if _host_windows() or re.match(r"^[A-Za-z]:(?:[/\\]|$)|^[/\\]{2}", path):
        return True
    from .adapters.owned import case_sensitive_directory

    try:
        return os.path.lexists(path) and not case_sensitive_directory(Path(path))
    except (OSError, ValueError):
        return False


def _fold(p: str, fold: bool = True) -> str:
    """Forward slashes, no repeated or trailing separator, case-folded when `fold`: lexical only."""
    s = re.sub(r"/{2,}", "/", p.replace("\\", "/"))
    if fold:
        s = s.casefold()
    return s.rstrip("/") or s


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _label(path: str, home: str) -> str:
    fold = _case_insensitive(path)
    folded, home_folded = _fold(path, fold), _fold(home, fold)
    if _under(folded, home_folded) and folded != home_folded:
        tail = re.sub(r"/{2,}", "/", path.replace("\\", "/")).rstrip("/")[len(home_folded):]
        return "~" + tail
    # Only the last component, so staff know which folder to avoid without the PI's layout going in a report.
    name = re.sub(r"/{2,}", "/", path.replace("\\", "/")).rstrip("/").rsplit("/", 1)[-1]
    return f"{OUTSIDE_HOME_LABEL} …/{name}" if name and not name.endswith(":") else OUTSIDE_HOME_LABEL


def _labhq_entries(settings, home):
    entries = [(settings.config_path, CONFIG_LABEL)] if settings.config_path else []
    for root in {settings.runner.state_dir, settings.harness.state_dir}:
        state = _expand(root, home)
        entries.append((state if os.path.isabs(state) else str(settings.path(state)), STATE_LABEL))
    for raw in settings._legacy_private:
        path = _expand(raw, home)
        if not os.path.isabs(path):
            path = str(settings.path(path))
        entries.append((path, _label(path, home)))
    return entries


def inside_any(path: str, roots: Iterable[str]) -> bool:
    """Whether `path` is one of `roots` or below one, lexically, case-folded where the volume is."""
    for root in roots:
        fold = _case_insensitive(root)
        if _under(_fold(path, fold), _fold(root, fold)):
            return True
    return False


def configured_staff_codex_home(settings: Settings, cwd: Path) -> Path | None:
    """The explicitly configured staff CODEX_HOME, resolved as Codex resolves it against its working folder."""

    raw = os.path.expandvars(settings.codex.env.get("CODEX_HOME", os.getenv("CODEX_HOME", ""))).strip()
    if not raw:
        return None  # the default ~/.codex is already in DEFAULT_HOME_ENTRIES
    path = Path(os.path.expanduser(raw))
    return path if path.is_absolute() else cwd / path


def configured_private_paths(settings: Settings, home: str | None = None,
                             cwd: str | os.PathLike | None = None) -> list[tuple[str, str]]:
    """(absolute path, label) for every configured entry, before existence and work-folder checks."""
    home = home or host_home()
    raw = settings.policy.private_paths
    if raw is None:
        entries = [(os.path.join(home, *entry.split("/")), "~/" + entry) for entry in DEFAULT_HOME_ENTRIES]
        entries += _labhq_entries(settings, home)
        codex = configured_staff_codex_home(
            settings, Path(cwd) if cwd is not None else settings.path(settings.runner.workspace_root))
        if codex:
            entries.append((str(codex), _label(str(codex), home)))
        return entries
    out = []
    for item in raw:
        if not item or not item.strip():
            continue
        path = _expand(item.strip(), home)
        if not os.path.isabs(path):
            path = str(settings.path(path))
        out.append((path, _label(path, home)))
    return out


def _forms(path: str) -> set[str]:
    """The path as written (absolute) and its real path, with case kept; callers fold where the volume does."""
    forms = {_fold(os.path.abspath(path), False)}
    try:
        forms.add(_fold(os.path.realpath(path), False))
    except (OSError, ValueError):
        pass
    return forms


def _short_name(path: str) -> str | None:
    """Windows 8.3 spelling of an existing path (`C:\\Users\\pi\\SSH~1`), or None off Windows or without one."""
    if os.name != "nt":
        return None
    import ctypes

    try:
        size = ctypes.windll.kernel32.GetShortPathNameW(path, None, 0)
        if not size:
            return None
        buf = ctypes.create_unicode_buffer(size)
        if not ctypes.windll.kernel32.GetShortPathNameW(path, buf, size):
            return None
    except (OSError, AttributeError, ValueError):
        return None
    return buf.value if _fold(buf.value) != _fold(path) else None


def short_spellings(path: str) -> list[str]:
    """8.3 spellings Claude's deny rules compare literally: the whole path short, and the long parent with a
    short last component (`~/SSH~1`). Mixed spellings deeper in the path are not listed."""
    short = _short_name(path)
    if not short:
        return []
    out = [short]
    parent, name = os.path.split(path)
    short_last = os.path.basename(short)
    if short_last.casefold() != name.casefold():
        out.append(os.path.join(parent, short_last))
    return list(dict.fromkeys(out))


def resolve_private_paths(settings: Settings, home: str | None = None) -> PrivatePaths:
    """Include both configured and real paths, even before a protected file exists."""
    if settings.policy.private_paths == []:
        return PrivatePaths(enabled=False)
    paths = []
    labels = []
    for path, label in configured_private_paths(settings, home):
        labels.append(label)
        for spelling in (path, os.path.realpath(path)):
            paths.append(spelling)
            paths.extend(short_spellings(spelling))
    return PrivatePaths(tuple(dict.fromkeys(paths)), tuple(dict.fromkeys(labels)))


def resolved_read_path(path: str) -> str:
    """Resolve each segment before consuming '..', including Windows junctions."""
    if not os.path.isabs(path):
        return path
    current = Path(Path(path).anchor)
    for part in Path(path).parts[1:]:
        current = current.parent if part == '..' else Path(os.path.realpath(current / part))
    return str(current)


def credential_path(path: str) -> bool:
    """Credential-like entries never inherit a managed-folder read grant."""
    parts = path.replace('\\', '/').rstrip('/').split('/')
    if any(part.casefold() in {'.ssh', '.aws', '.azure', '.gnupg', '.docker', '.kube'} for part in parts):
        return True
    return bool(re.search(r'(?:^|[._-])(?:credentials?|auth|oauth|tokens?)(?:[._-]|$)', parts[-1], re.I) or
                re.fullmatch(r'\.env(?:\..*)?|\.netrc|\.git-credentials|id_(?:rsa|ed25519)|'
                             r'\.claude\.json|history\.jsonl', parts[-1], re.I))


def local_drive_text(text: str, environ: Mapping[str, str] | None = None) -> str:
    """`\\\\?\\C:\\x`, `\\\\?\\UNC\\localhost\\C$\\x` and `\\\\localhost\\C$\\x` (also 127.0.0.1, ::1 and this
    computer's name) spelled as `C:\\x`: the same file under another name."""
    environ = os.environ if environ is None else environ
    hosts = ["localhost", r"127\.0\.0\.1", r"\[?::1\]?", r"0:0:0:0:0:0:0:1"]
    computer = {k.casefold(): v for k, v in environ.items()}.get("computername")
    if computer:
        hosts.append(re.escape(computer))
    sep = r"[\\/]"
    t = re.sub(rf"{sep}{{2}}[?.]{sep}unc{sep}", r"\\\\", text, flags=re.I)
    t = re.sub(rf"{sep}{{2}}[?.]{sep}(?=[a-z]:)", "", t, flags=re.I)
    return re.sub(rf"{sep}{{2}}(?:{'|'.join(hosts)}){sep}([a-z])\$(?={sep}|$|[\s'\"])", r"\1:", t, flags=re.I)


def _canonical_text(text: str, home: str, environ: Mapping[str, str], fold: bool = True) -> str:
    """Shell text with every home spelling replaced by one marker: variables, `~`, Git Bash and WSL drives.

    Quotes are dropped (`"$HOME"/.ssh`, `Chrome/"User Data"`), `/./` and `seg/../` are resolved lexically, and
    the local admin share (`\\\\localhost\\C$\\`) and `\\\\?\\` prefix are read as the drive path. Without `fold`
    (a case-sensitive POSIX path) the text and the variable names keep their case."""
    t = re.sub(r"\\(?=[ \t])", "", text)  # `User\ Data` → `User Data`
    t = local_drive_text(t, environ)
    t = re.sub(r"/{2,}", "/", t.replace("\\", "/"))
    if fold:
        t = t.casefold()
    key = str.casefold if fold else (lambda name: name)
    home_folded = _fold(home, fold)
    lookup = {key(k): v for k, v in environ.items()}
    values = {key("USERPROFILE"): home_folded, key("HOME"): home_folded}
    for name in _PATH_VARS:
        value = lookup.get(key(name))
        if value:
            values[key(name)] = _fold(value, fold)
    values_seq = sorted(values.items(), key=lambda kv: len(kv[0]), reverse=True)
    for name, value in values_seq:
        n = re.escape(name)
        t = re.sub(rf"%{n}%|\$\{{(?:env:)?{n}\}}|\$(?:env:)?{n}(?![\w])", lambda _m, v=value: v, t)
    t = re.sub(r"%homedrive%%homepath%|\$\{?env:homedrive\}?\$\{?env:homepath\}?", lambda _m: home_folded, t,
               flags=re.I)
    t = t.replace('"', "").replace("'", "")
    while (resolved := re.sub(r"/\.(?=/|$|\s)", "", t)) != t:
        t = resolved
    while (resolved := re.sub(r"(?<![^/\s=:,;|&<>(])(?!\.\.?/|~/)[^/\s]+/\.\.(?:/|(?=\s|$))", "", t)) != t:
        t = resolved
    spellings = {home_folded}
    drive = re.match(r"^([a-z]):/(.*)$", home_folded, re.I)
    if drive:
        letter, rest = drive.group(1).lower(), drive.group(2)
        spellings |= {f"/{letter}/{rest}", f"/mnt/{letter}/{rest}", f"/cygdrive/{letter}/{rest}"}
    for spelling in sorted(spellings, key=len, reverse=True):
        t = re.sub(re.escape(spelling) + r"(?=/|$|[^\w.\-])", _HOME_MARK, t)
    return re.sub(r"(?:^|(?<=[\s'\"=(:,;|&<>`]))~(?=/|$|[\s'\"`;|&)])", _HOME_MARK, t)


def _targets(path: str, home: str, fold: bool = True) -> list[str]:
    folded, home_folded = _fold(path, fold), _fold(home, fold)
    if _under(folded, home_folded) and folded != home_folded:
        return [_HOME_MARK + folded[len(home_folded):]]
    drive = re.match(r"^([a-z]):/(.*)$", folded, re.I)
    if drive:
        letter, rest = drive.group(1).lower(), drive.group(2)
        return [folded, f"/{letter}/{rest}", f"/mnt/{letter}/{rest}", f"/cygdrive/{letter}/{rest}"]
    return [folded]


def _found(text: str, target: str) -> bool:
    start = 0
    while (start := text.find(target, start)) != -1:
        end = start + len(target)
        before_ok = target.startswith(_HOME_MARK) or start == 0 or not (
            text[start - 1].isalnum() or text[start - 1] in _NAME_CHARS)
        after_ok = end == len(text) or not (text[end].isalnum() or text[end] in _NAME_CHARS)
        if before_ok and after_ok:
            return True
        start += 1
    return False


def mentions_workspace_path(text: str, settings: Settings) -> bool:
    """Publication treats a configured workspace as personal regardless of its directory name."""
    raw = settings.runner.workspace_root
    path = settings.path(raw)
    paths = [str(path), str(path.resolve())]
    if posixpath.isabs(raw) or ntpath.isabs(raw) or raw.startswith(("~", "$", "%")):
        paths.append(raw)
    else:
        # A relative root is a path only with a child separator and a path-start boundary.
        # Resolve those mentions against the config, without treating prose or URL segments as paths.
        fold = _case_insensitive(str(path))
        text = _canonical_text(text, host_home(), os.environ, fold)
        relative = posixpath.normpath(_fold(raw, fold))
        text = re.sub(rf"(?<![\w./:~-])(?:\./)?{re.escape(relative)}(?=/)",
                      lambda _m: str(path), text)
    return bool(mentioned_private_path(text, paths))


def mentioned_private_path(text: str, paths: Iterable[str], home: str | None = None,
                           environ: Mapping[str, str] | None = None) -> str | None:
    """The first private path `text` names in any common spelling, case-insensitively where the volume is
    (`_case_insensitive`); None otherwise.

    Lexical, like the zone guard: globs and paths built at run time are not seen. The gate adds `cd` targets
    (`shell_cd_bases`) for `cd ~ && cat .ssh/x`."""
    paths = [p for p in paths if p]
    if not paths or not text:
        return None
    home = home or host_home()
    environ = os.environ if environ is None else environ
    canonical: dict[bool, str] = {}
    for path in paths:
        fold = _case_insensitive(path)
        if fold not in canonical:
            canonical[fold] = _canonical_text(text, home, environ, fold)
        if any(_found(canonical[fold], target) for target in _targets(path, home, fold)):
            return path
    return None
