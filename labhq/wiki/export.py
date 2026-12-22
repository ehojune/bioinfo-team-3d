"""Explicit local CLI write-back. Never registered as an MCP tool."""

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import yaml

from ..adapters.owned import is_link, read_owned, write_owned_bytes
from ..path_guard import overlaps_restricted
from ..private_paths import credential_path, resolve_private_paths
from ..test_guard import guard_test_path
from . import plain_root, walker
from .index import _frontmatter


def check_report_dir(settings, folder):
    guard_test_path(folder)
    folder = folder.resolve()
    if (credential_path(str(folder)) or overlaps_restricted(str(folder), settings)
            or any(folder.is_relative_to(p) or Path(p).is_relative_to(folder)
                   for p in resolve_private_paths(settings).paths)):
        raise ValueError("Report folder must be outside private and restricted paths")


def report_path(settings, source):
    path = Path(source).resolve(strict=True)
    guard_test_path(path)
    if not path.is_file() or credential_path(str(path)):
        raise ValueError("Report folder must be outside private and restricted paths")
    check_report_dir(settings, path.parent)
    return path


def _plain(path):
    if os.path.lexists(path) and (is_link(path) or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("Expected a plain file")
    return path.exists()


def _bullet(text, category, stem, title):
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    heading, link = f"## {category}", f"- [[{category}/{stem}]]"
    start = next((i + 1 for i, line in enumerate(lines) if line.rstrip() == heading), None)
    if start is None:
        lines.append(("" if not text or text.endswith("\n") else nl) + heading + nl)
        start = len(lines)
    end = start
    while end < len(lines) and not re.match(r"^#{1,2}\s", lines[end]):
        if lines[end].startswith(link):
            break
        end += 1
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += nl
    lines[end:end + int(end < len(lines) and lines[end].startswith(link))] = [f"{link} — {title}{nl}"]
    return "".join(lines)


def export_to_wiki(settings, source, *, title=None, subdir="notes", tags=(), force=False,
                   refresh_interests=False, question="", verdict=None, expected=None):
    if not settings.wiki.enabled or not settings.wiki.root or not source:
        raise ValueError("A connected wiki and a report are required")
    root = walker.root_path(settings)
    configured = Path(os.path.expandvars(settings.wiki.root)).expanduser()
    if (not plain_root(settings.base_dir() / configured) or walker.root_problem(settings)
            or not re.fullmatch(r"[\w-]+", subdir) or subdir.casefold() in {"papers", "sources"}):
        raise ValueError("Unsafe wiki root or category")
    for folder in (root / "wiki", root / "wiki" / subdir):
        if os.path.lexists(folder) and (is_link(folder) or not folder.is_dir()):
            raise ValueError("Unsafe wiki folder")
    source = Path(source)
    guard_test_path(source)
    run = source.is_dir()
    file = source / "outputs/RESULT.md" if run else source
    if file.suffix.lower() not in {".md", ".markdown"} or not _plain(file):
        raise ValueError("Expected Markdown or a run with outputs/RESULT.md")
    path = report_path(settings, file)
    if run and (is_link(file.parent) or path.parent != source.resolve() / "outputs"):
        raise ValueError("Unsafe run outputs")
    raw = path.read_bytes()
    body = raw.decode("utf-8")
    if not body.strip() or (expected is not None and body.replace("\r\n", "\n") != expected.replace("\r\n", "\n")):
        raise ValueError("Empty or changed report")
    digest = hashlib.sha256(raw).hexdigest()
    base = path.parent.parent if run or path.parent.name == "outputs" else path.parent

    def sidecar(name):
        if not _plain(base / name):
            return ""
        report_path(settings, base / name)
        return read_owned(base, name) or ""

    log = sidecar("outputs/wiki_queries.jsonl")
    if not verdict:
        audit = json.loads(sidecar("outputs/audit.json") or "{}")
        verdict = audit.get("verdict") if audit.get("sha256", digest) == digest else None
        verdict = verdict if verdict in ("pass", "repair") else "unknown"
    if run and not question:
        question = (json.loads(sidecar("harness_meta.json") or "{}").get("prompt")
                    or json.loads(sidecar("manifest.json") or "{}").get("task", {}).get("prompt", ""))
        if question.startswith("Read-only wiki hints ("):
            question = question.partition("\n\n")[2]
    title = " ".join((title or question or (base.name if run else path.stem)).split())[:160]
    slug = re.sub(r"[^\w-]+", "-", title.lower()).strip("-")[:80] or digest[:12]
    today = date.today().isoformat()
    note = root / "wiki" / subdir / f"{today}-{slug}.md"
    if _plain(note):
        old, _ = _frontmatter(note.read_text(encoding="utf-8").splitlines())
        if old.get("source_collection") != "labhq_research" or (not force and (
                old.get("title") != title or old.get("labhq_report_sha256") != digest)):
            raise ValueError("Refusing to overwrite a different note")
    meta = dict(title=title, date=today, category=[subdir], source_collection="labhq_research",
                tags=[t.strip() for group in tags for t in group.split(",") if t.strip()],
                labhq_report_sha256=digest, audit_verdict=verdict)
    links = {}
    for line in log.splitlines():
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("error"):
            continue
        for hit in row.get("hits", []):
            rel = str(hit.get("rel_path", "")) if isinstance(hit, dict) else ""
            if re.fullmatch(r"[\w ./()-]+\.md", rel) and not rel.startswith("/") and ".." not in rel:
                links[f"- [[{rel.removeprefix('wiki/')[:-3]}]]"] = None
    content = ("---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
               + f"---\n\n## Question\n\n{question or title}\n\n## Findings\n\n{body}\n\n"
               + f"## Audit & Provenance\n\nVerdict: {verdict}\n\nSHA256: {digest}\n\n## Related Pages\n\n"
               + "\n".join(links) + "\n")
    catalog = root / "index.md"
    updated = _bullet(catalog.read_bytes().decode(), subdir, note.stem, title) if _plain(catalog) else None
    write_owned_bytes(root, note.relative_to(root).as_posix(), content.encode())
    if updated is not None:
        write_owned_bytes(root, "index.md", updated.encode())
    script = root / "scan_interests.py"
    if refresh_interests and _plain(script):
        try:
            subprocess.run([sys.executable, "-I", str(script)], cwd=root, check=True, timeout=120)
        except subprocess.SubprocessError as exc:
            raise ValueError(f"Exported {note}, but scan_interests.py failed") from exc
    return note
