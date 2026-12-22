"""Reference containment and bounded, non-following directory scans."""
import os
import stat
from pathlib import Path


def resolved_zones(settings, levels):
    return [settings.path(z["path"]).resolve() for z in settings.policy.data_zones
            if z.get("level", "restricted") in levels]


def restricted_zones(settings):
    return resolved_zones(settings, {"restricted"})


def overlaps_restricted(path, settings):
    return overlaps_zone(Path(path).resolve(), restricted_zones(settings))


def check_reference_path(value, settings):
    path = Path(value).absolute()
    if not any(path.is_relative_to(settings.path(r)) for r in settings.runner.reference_roots if r):
        raise ValueError("outside runner.reference_roots")
    if overlaps_restricted(value, settings):
        raise ValueError("overlaps a restricted data zone")
    return value


def _is_link(entry: os.DirEntry) -> bool:
    """A symlink, or on Windows any reparse point: junctions and volume mount points are not symlinks there."""
    if entry.is_symlink():
        return True
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def overlaps_zone(path: Path, zones: list[Path]) -> bool:
    """The one judgement for a real path against resolved restricted zones: inside one, or holding one."""
    return any(_within(path, zone) or _within(zone, path) for zone in zones)


def scan_reference_dir(directory, zones, max_entries, max_depth):
    stack = [(directory, 0)]
    seen = 0
    try:
        while stack:
            folder, depth = stack.pop()
            with os.scandir(folder) as entries:
                for entry in entries:
                    seen += 1
                    if seen > max_entries:
                        return "reference entry limit exceeded"
                    if _is_link(entry):
                        target = Path(entry.path).resolve(strict=True)
                        if not target.is_relative_to(directory) or overlaps_zone(target, zones):
                            return "하위 링크가 참고 폴더 밖 또는 통제 구역을 가리킵니다"
                    elif entry.is_dir(follow_symlinks=False):
                        if depth >= max_depth:
                            return "reference depth limit exceeded"
                        if os.name != "nt" and os.path.ismount(entry.path):
                            return "mount inside reference directory"
                        stack.append((Path(entry.path), depth + 1))
    except (OSError, ValueError, RuntimeError):
        return "unreadable reference directory or link"
    return None
