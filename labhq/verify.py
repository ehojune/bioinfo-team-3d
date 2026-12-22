"""Hash regular outputs through held directory handles. Never follow output links."""
import hashlib
import json
import os
from pathlib import Path
import sys

from .adapters.owned import HeldDir, is_link
from .evidence.wiki_contract import read_wiki_jsonl
from .test_guard import guard_test_path


def unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate manifest key")
        data[key] = value
    return data


def digest(stream):
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(block)
    return h.hexdigest()


def inventory(run, *, verify=False):
    run = Path(run)
    guard_test_path(run)
    if is_link(run):
        raise ValueError("Unsafe run directory")
    files = {}
    manifest = None
    calls = 0
    audit = None

    def visit(folder, prefix):
        nonlocal manifest, calls, audit
        for entry in folder.entries(sys.maxsize):
            name = prefix + entry.name
            if entry.kind == "dir":
                with folder.child(entry.name, entry.ident) as child:
                    visit(child, name + "/")
                continue
            if entry.kind != "file":
                raise ValueError(f"Unsafe output: {name}")
            with os.fdopen(folder.open_read_file(entry.name), "rb") as stream:
                if os.fstat(stream.fileno()).st_nlink != 1:
                    raise ValueError(f"Hard-linked output: {name}")
                if name == "manifest.json":
                    if verify:
                        manifest = json.load(stream, object_pairs_hook=unique_keys)
                    continue
                files[name] = digest(stream)
                if verify and name == "audit.json":
                    stream.seek(0)
                    audit = json.load(stream, object_pairs_hook=unique_keys)
                    if not isinstance(audit, dict) or audit.get("verdict") not in ("pass", "repair"):
                        raise ValueError("Invalid audit record")
                if verify and name == "wiki_queries.jsonl":
                    stream.seek(0)
                    calls = len(read_wiki_jsonl(stream.read().decode("utf-8")))

    with HeldDir.hold(run) as root, root.child("outputs") as outputs:
        visit(outputs, "")
    if verify:
        if manifest != {"sha256": files} or "RESULT.md" not in files:
            raise ValueError("Missing manifest, report or SHA-256 mismatch")
        if audit is not None and audit.get("sha256") != files["RESULT.md"]:
            raise ValueError("Audit refers to a different report")
        return dict(ok=True, files=len(files), wiki_calls=calls)
    return files


def verify_run(run_dir):
    return inventory(run_dir, verify=True)
