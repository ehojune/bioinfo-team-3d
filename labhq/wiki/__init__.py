"""Local LLM-wiki reference with provenance (#827): a read-only folder, an incremental index and explicit CLI export."""

from pathlib import Path

import yaml

from ..adapters.owned import is_link
from ..settings import _load_config
from ..util import atomic_write_text
from . import index, walker


def plain_root(path):
    return ".." not in path.parts and not any(is_link(p) for p in (path, *path.parents))


def _connect(settings, target, allow):
    if not settings.config_path:
        raise ValueError("connect --apply requires -c or LABHQ_CONFIG")
    path = Path(settings.config_path)
    data = _load_config(path.read_text(encoding="utf-8")) or {}
    root = Path(target).expanduser().absolute()
    if not plain_root(root) or settings.path(str(root)) != root:
        raise ValueError("Expected a plain wiki folder")
    probe = settings.model_copy(deep=True)
    roots = probe.runner.reference_roots
    if not any(root.is_relative_to(settings.path(r)) for r in roots if r):
        roots.append(str(root))
    updates = dict(enabled=True, root=str(root), external_model_allowed=allow)
    probe.wiki = probe.wiki.model_copy(update=updates)
    if problem := walker.root_problem(probe):
        raise ValueError(problem)
    data.setdefault("runner", {})["reference_roots"] = roots
    data.setdefault("wiki", {}).update(updates)
    atomic_write_text(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    print(index.reindex(probe))


def cli_main(settings, action, target, parser, args=None) -> int:
    def need_connected() -> None:
        if not (settings.wiki.enabled and settings.wiki.root):
            parser.exit(2, "labhq: wiki가 꺼져 있습니다. 먼저 `labhq wiki connect <폴더>`로 확인하고 설정에 wiki 블록을 넣으세요.\n")

    try:
        if action == "connect":
            if not target:
                parser.exit(2, "labhq: connect에는 wiki 폴더가 필요합니다.\n")
            if args and args.apply:
                _connect(settings, target, args.allow_model)
                return 0
            probe = settings.model_copy(deep=True)
            root = Path(target).expanduser().absolute()
            if not plain_root(root):
                raise ValueError("Expected a plain wiki folder")
            if not probe.runner.reference_roots:
                probe.runner.reference_roots.append(str(root))
            probe.wiki = settings.wiki.model_copy(update={"enabled": True, "root": str(root)})
            files, skipped = walker.list_files(probe)
            print(f"연결할 수 있습니다: {target}\n  색인 대상 {len(files)}개"
                  + (f", 건너뜀 {dict(skipped)}" if skipped else ""))

            block = yaml.safe_dump({"runner": {"reference_roots": probe.runner.reference_roots},
                                    "wiki": {"enabled": True, "root": str(root), "external_model_allowed": False}},
                                   allow_unicode=True, sort_keys=False, default_flow_style=False)
            print("설정 파일에 다음을 넣은 뒤 `labhq wiki reindex`를 실행하세요(wiki 폴더는 읽기만 합니다):" + chr(10) + block.rstrip())
        elif action == "export":
            from .export import export_to_wiki

            need_connected()
            if not target:
                raise ValueError("export requires a workdir or Markdown file")
            print(export_to_wiki(settings, target, title=args.title, subdir=args.subdir,
                                 tags=args.tags, force=args.force, refresh_interests=args.refresh_interests))
        elif action == "status":
            info = index.status(settings)
            print(f"wiki: {'켜짐' if info['enabled'] else '꺼짐'} root={info['root'] or '-'}")
            print(f"  색인 {'있음' if info['available'] else '없음'}: 문서 {info['docs']}, 조각 {info['chunks']}, "
                  f"출처 {info['origins']}, 오래됨 {info['stale']}"
                  + (f", 마지막 갱신 {int(__import__('time').time() - info['last_reindex'])}초 전"
                     if info['last_reindex'] else ""))
            if info["skipped"]:
                print(f"  건너뜀: {info['skipped']}")
            if info["root_problem"]:
                print(f"  연결 문제: {info['root_problem']}")
        elif action == "reindex":
            need_connected()
            stats = index.reindex(settings)
            print(f"색인 갱신: 파일 {stats['files']}개 — 추가 {stats['added']}, 수정 {stats['updated']}, "
                  f"시각만 변경 {stats['touched']}, 그대로 {stats['unchanged']}, 삭제 {stats['removed']}"
                  + (f", 읽지 못함 {stats['unreadable']}" if stats["unreadable"] else "")
                  + (f", 건너뜀 {stats['skipped']}" if stats["skipped"] else ""))
        elif action == "search":
            need_connected()
            if not target:
                parser.exit(2, "labhq: search에는 검색어가 필요합니다.\n")
            for hit in index.search(settings, target):
                origin = next(iter(hit["origin"].items()), None) if hit["origin"] else None
                print(f"{hit['rel_path']}:{hit['line_start']}-{hit['line_end']} [{hit['freshness']}] "
                      f"{hit['title']} · {hit['heading'] or '-'} · sha256 {hit['sha256'][:12]}"
                      + (f" · {origin[0]}:{origin[1]}" if origin else "") + f"\n  {hit['snippet'][:160]!r}")
        elif action == "disconnect":
            print("색인을 지웠습니다. wiki 폴더는 건드리지 않았습니다. 설정의 wiki 블록은 직접 지우거나 enabled: false로 두세요."
                  if index.disconnect(settings) else "지울 색인이 없습니다.")
    except (ValueError, OSError, RuntimeError, yaml.YAMLError) as error:
        parser.exit(2, f"labhq: wiki: {error}\n")
    return 0
