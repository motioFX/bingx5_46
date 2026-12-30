# -*- coding: utf-8 -*-
"""Shared Wiki & Journal manager for bingx5_46 (Hibiki Aikawa / LLM Wiki pattern).

Features:
  - `rebuild`: Deterministically regenerates `wiki/INDEX.md` and `wiki/MUSE_BRIEFING.md`,
               validating frontmatter metadata and checking for broken internal links.
  - `search <query>`: Fast local search across titles, tags, summaries, and page bodies.
  - `sync-drive`: SHA-256 delta sync of `wiki/**/*.md` to Google Drive
                  `アンチグラビティ/wiki/` (parent ID: 1cEJuXaSRu5ZBxI0N4YBPAAXPZBo4kNUV)
                  using bare `gdrive` CLI with subfolder mirroring and rate-limit retry.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_WIKI_DIR = ROOT_DIR / "wiki"
DEFAULT_SYNC_STATE = ROOT_DIR / "Data" / "wiki_drive_sync_state.json"
DEFAULT_DRIVE_PARENT_ID = "1cEJuXaSRu5ZBxI0N4YBPAAXPZBo4kNUV"  # アンチグラビティ
JST = timezone(timedelta(hours=9))

GENERATED_FILES = {"INDEX.md", "MUSE_BRIEFING.md"}
CATEGORY_ORDER = [
    ("bots", "ボット現行仕様 (bots/)"),
    ("exchange-traps", "実取引所トラップ・インシデント教訓 (exchange-traps/)"),
    ("factors", "戦略・因子検証 (factors/)"),
    ("graveyard", "不採用墓場・再探索防止 (graveyard/)"),
    ("journal", "日次ジャーナル (journal/)"),
]
CATEGORY_LABELS = dict(CATEGORY_ORDER)


@dataclass
class WikiPage:
    rel_path: str  # posix relative to wiki_dir, e.g. "factors/oi28d-crowding-short.md"
    abs_path: Path
    title: str
    category: str
    updated: str
    status: str
    tags: List[str]
    summary: str
    body: str


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse lightweight YAML-like frontmatter delimited by `---`."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not norm.startswith("---\n"):
        return {}, norm
    end_idx = norm.find("\n---\n", 4)
    if end_idx == -1:
        return {}, norm
    fm_block = norm[4:end_idx]
    body = norm[end_idx + 5 :].lstrip("\n")
    meta: Dict[str, Any] = {}
    for line in fm_block.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if val.startswith("[") and val.endswith("]"):
            items = [x.strip().strip("'\"") for x in val[1:-1].split(",") if x.strip()]
            meta[key] = items
        else:
            meta[key] = val.strip("'\"")
    return meta, body


def scan_wiki_pages(wiki_dir: Path = DEFAULT_WIKI_DIR) -> List[WikiPage]:
    """Scan all non-generated Markdown pages under wiki_dir."""
    pages: List[WikiPage] = []
    if not wiki_dir.exists():
        return pages
    for md in sorted(wiki_dir.rglob("*.md")):
        rel = md.relative_to(wiki_dir).as_posix()
        if rel in GENERATED_FILES or md.name.startswith("."):
            continue
        raw = md.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw)
        top_dir = rel.split("/", 1)[0] if "/" in rel else "misc"
        title = str(meta.get("title") or md.stem)
        category = str(meta.get("category") or top_dir).lower()
        updated = str(meta.get("updated") or "1970-01-01")
        status = str(meta.get("status") or "active")
        raw_tags = meta.get("tags")
        if isinstance(raw_tags, list):
            tags = [str(t) for t in raw_tags]
        elif isinstance(raw_tags, str) and raw_tags:
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        else:
            tags = []
        summary = str(meta.get("summary") or "")
        pages.append(
            WikiPage(
                rel_path=rel,
                abs_path=md,
                title=title,
                category=category,
                updated=updated,
                status=status,
                tags=tags,
                summary=summary,
                body=body,
            )
        )
    return pages


def find_broken_links(wiki_dir: Path, pages: Sequence[WikiPage]) -> List[str]:
    """Detect broken relative `.md` links inside wiki pages."""
    broken: List[str] = []
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    for page in pages:
        for m in link_re.finditer(page.body):
            target = m.group(1).strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "#", "file://")):
                continue
            target_no_anchor = target.split("#", 1)[0]
            if not target_no_anchor.endswith(".md"):
                continue
            resolved = (page.abs_path.parent / target_no_anchor).resolve()
            if not resolved.exists():
                broken.append(f"{page.rel_path} -> {target}")
    return broken


def render_index_md(pages: Sequence[WikiPage], now_jst: Optional[datetime] = None) -> str:
    """Render compact, agent-first `wiki/INDEX.md`."""
    ts_str = (now_jst or datetime.now(JST)).strftime("%Y-%m-%d %H:%M JST")
    lines: List[str] = [
        "# bingx5_46 共有 Wiki インデックス (`wiki/INDEX.md`)",
        "",
        f"> **自動生成ファイル**（更新: `{ts_str}` / ページ数: `{len(pages)}`）  ",
        "> **運用鉄則（あいかわひびき氏スタイル）**: 全 AI エージェント（Antigravity / Muse 等）は、戦略検証・取引所 API 改修・本番変更の **着手前に必ず本インデックスを確認** し、完了後に該当トピックページと `journal/YYYY-MM-DD.md` を更新して `python wiki_manager.py rebuild` を実行すること。",
        "> - Muse（あんこ）共有用 1 枚サマリー: [`MUSE_BRIEFING.md`](MUSE_BRIEFING.md)",
        "",
    ]

    by_cat: Dict[str, List[WikiPage]] = {}
    for p in pages:
        by_cat.setdefault(p.category, []).append(p)

    ordered_cats = [c for c, _ in CATEGORY_ORDER] + [c for c in sorted(by_cat.keys()) if c not in CATEGORY_LABELS]
    for cat in ordered_cats:
        cat_pages = by_cat.get(cat) or []
        if not cat_pages:
            continue
        label = CATEGORY_LABELS.get(cat, cat)
        # Journal newest-first; topic pages updated-desc then path-asc
        if cat == "journal":
            cat_pages = sorted(cat_pages, key=lambda x: (x.updated, x.rel_path), reverse=True)
        else:
            cat_pages = sorted(cat_pages, key=lambda x: (x.rel_path,))
        lines.append(f"## {label}")
        lines.append("| 更新日 | ページ | 状態 | 1行要約 | タグ |")
        lines.append("|---|---|---|---|---|")
        for p in cat_pages:
            tag_str = ", ".join(f"`{t}`" for t in p.tags[:5])
            lines.append(f"| `{p.updated}` | [{p.title}]({p.rel_path}) | `{p.status}` | {p.summary} | {tag_str} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_muse_briefing_md(pages: Sequence[WikiPage], now_jst: Optional[datetime] = None, max_journals: int = 5) -> str:
    """Render single-file copy-pasteable / Drive-readable executive summary for Muse (あんこ)."""
    ts_str = (now_jst or datetime.now(JST)).strftime("%Y-%m-%d %H:%M JST")
    by_cat: Dict[str, List[WikiPage]] = {}
    for p in pages:
        by_cat.setdefault(p.category, []).append(p)

    lines: List[str] = [
        "# Muse（あんこ）向け bingx5_46 最新サマリー (`MUSE_BRIEFING.md`)",
        "",
        f"**自動更新**: `{ts_str}` / **共有 Wiki 総ページ数**: `{len(pages)}`  ",
        "*(このファイル 1 枚を Muse へ渡すだけで、現行稼働仕様・最新の取引所トラップ・検証済み因子・不採用墓場・直近の経緯を漏れなく共有できます)*",
        "",
        "---",
        "",
    ]

    def _emit_section(heading: str, cat_key: str, limit: Optional[int] = None, newest_first: bool = False) -> None:
        items = list(by_cat.get(cat_key) or [])
        if not items:
            return
        items.sort(key=lambda x: (x.updated, x.rel_path), reverse=newest_first)
        if limit is not None:
            items = items[:limit]
        lines.append(f"## {heading}")
        for p in items:
            lines.append(f"- **[{p.title}]({p.rel_path})** (`{p.updated}` / `{p.status}`)")
            if p.summary:
                lines.append(f"  - {p.summary}")
        lines.append("")

    _emit_section("1. 現行稼働ボット仕様", "bots")
    _emit_section("2. 実取引所トラップ・インシデント教訓（再発防止必須）", "exchange-traps", newest_first=True)
    _emit_section("3. 検証済み戦略・因子（採用・次期候補）", "factors", newest_first=True)
    _emit_section("4. 不採用墓場（再探索禁止ライン）", "graveyard")
    _emit_section(f"5. 直近の日次ジャーナル（最新 {max_journals} 件）", "journal", limit=max_journals, newest_first=True)

    return "\n".join(lines).rstrip() + "\n"


def rebuild_wiki(wiki_dir: Path = DEFAULT_WIKI_DIR, now_jst: Optional[datetime] = None) -> Dict[str, Any]:
    """Rebuild INDEX.md and MUSE_BRIEFING.md and return audit summary."""
    pages = scan_wiki_pages(wiki_dir)
    broken = find_broken_links(wiki_dir, pages)
    missing_summary = [p.rel_path for p in pages if not p.summary.strip()]

    index_md = render_index_md(pages, now_jst=now_jst)
    muse_md = render_muse_briefing_md(pages, now_jst=now_jst)

    (wiki_dir / "INDEX.md").write_text(index_md, encoding="utf-8")
    (wiki_dir / "MUSE_BRIEFING.md").write_text(muse_md, encoding="utf-8")
    return {
        "page_count": len(pages),
        "broken_links": broken,
        "missing_summary": missing_summary,
        "index_path": str(wiki_dir / "INDEX.md"),
        "muse_path": str(wiki_dir / "MUSE_BRIEFING.md"),
    }


def search_wiki(query: str, wiki_dir: Path = DEFAULT_WIKI_DIR) -> List[Dict[str, Any]]:
    """Search wiki pages by space-separated keywords (AND match across title/tags/summary/body)."""
    terms = [t.strip().lower() for t in query.split() if t.strip()]
    if not terms:
        return []
    pages = scan_wiki_pages(wiki_dir)
    hits: List[Tuple[int, Dict[str, Any]]] = []
    for p in pages:
        hay_meta = f"{p.title} {' '.join(p.tags)} {p.summary} {p.rel_path}".lower()
        hay_all = f"{hay_meta}\n{p.body.lower()}"
        if not all(t in hay_all for t in terms):
            continue
        score = sum(3 for t in terms if t in hay_meta) + sum(1 for t in terms if t in p.body.lower())
        hits.append(
            (
                score,
                {
                    "rel_path": p.rel_path,
                    "title": p.title,
                    "updated": p.updated,
                    "status": p.status,
                    "summary": p.summary,
                    "score": score,
                },
            )
        )
    hits.sort(key=lambda x: (-x[0], x[1]["rel_path"]))
    return [h[1] for h in hits]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _run_gdrive_cmd(args: List[str], retries: int = 3) -> str:
    """Invoke bare `gdrive` CLI with retry on transient 403 rateLimitExceeded."""
    last_err = ""
    for attempt in range(1, retries + 1):
        proc = subprocess.run(["gdrive", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode == 0:
            return proc.stdout.strip()
        last_err = (proc.stderr or proc.stdout or "").strip()
        if "rateLimitExceeded" in last_err or "RATE_LIMIT_EXCEEDED" in last_err or "403" in last_err:
            wait_s = 12.0 * attempt
            print(f"[Drive] Rate limit hit on `gdrive {' '.join(args[:2])}`, waiting {wait_s:.0f}s (try {attempt}/{retries})...", flush=True)
            time.sleep(wait_s)
            continue
        raise RuntimeError(f"gdrive {' '.join(args[:2])} failed: {last_err[:300]}")
    raise RuntimeError(f"gdrive {' '.join(args[:2])} exhausted retries: {last_err[:300]}")


def _extract_drive_id(output: str) -> str:
    """Extract Drive ID from gdrive CLI output (`(ID: xxx)` or JSON)."""
    m = re.search(r"\(ID:\s*([A-Za-z0-9_-]+)\)", output)
    if m:
        return m.group(1)
    try:
        parsed = json.loads(output)
        if isinstance(parsed, dict) and parsed.get("id"):
            return str(parsed["id"])
    except Exception:
        pass
    raise RuntimeError(f"Could not parse Drive ID from output: {output[:200]}")


def _find_child_folder(parent_id: str, name: str, runner: Callable[[List[str]], str]) -> Optional[str]:
    out = runner(["readonly", "ls", parent_id, "--json"])
    if not out:
        return None
    try:
        items = json.loads(out)
    except Exception:
        return None
    if isinstance(items, dict):
        items = items.get("files") or items.get("items") or []
    for it in items:
        if isinstance(it, dict) and it.get("name") == name and "folder" in str(it.get("mimeType", "")):
            return str(it["id"])
    return None


def sync_wiki_to_drive(
    wiki_dir: Path = DEFAULT_WIKI_DIR,
    state_path: Path = DEFAULT_SYNC_STATE,
    parent_folder_id: str = DEFAULT_DRIVE_PARENT_ID,
    drive_folder_name: str = "wiki",
    force: bool = False,
    pace_sec: float = 0.6,
    runner: Callable[[List[str]], str] = _run_gdrive_cmd,
) -> Dict[str, Any]:
    """Mirror `wiki/**/*.md` (including INDEX.md & MUSE_BRIEFING.md) into Drive `アンチグラビティ/wiki/`."""
    state: Dict[str, Any] = {"folders": {}, "files": {}}
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state["folders"] = dict(loaded.get("folders") or {})
                state["files"] = dict(loaded.get("files") or {})
        except Exception:
            pass

    def _save_state() -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state["updated_utc"] = datetime.now(timezone.utc).isoformat()
        state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    # 1. Ensure root `wiki` folder under アンチグラビティ
    root_folder_id = state["folders"].get("")
    if not root_folder_id:
        root_folder_id = _find_child_folder(parent_folder_id, drive_folder_name, runner)
        if not root_folder_id:
            out = runner(["mutate", "mkdir", drive_folder_name, "--parent", parent_folder_id])
            root_folder_id = _extract_drive_id(out)
            if pace_sec > 0:
                time.sleep(pace_sec)
        state["folders"][""] = root_folder_id
        _save_state()

    def _ensure_subdir(rel_dir: str) -> str:
        if not rel_dir or rel_dir == ".":
            return root_folder_id
        if rel_dir in state["folders"]:
            return state["folders"][rel_dir]
        parts = rel_dir.split("/")
        cur_parent = root_folder_id
        built = ""
        for part in parts:
            built = f"{built}/{part}" if built else part
            if built in state["folders"]:
                cur_parent = state["folders"][built]
                continue
            existing = _find_child_folder(cur_parent, part, runner)
            if existing:
                fid = existing
            else:
                out = runner(["mutate", "mkdir", part, "--parent", cur_parent])
                fid = _extract_drive_id(out)
                if pace_sec > 0:
                    time.sleep(pace_sec)
            state["folders"][built] = fid
            _save_state()
            cur_parent = fid
        return cur_parent

    # 2. Collect all markdown files (INDEX.md & MUSE_BRIEFING.md first for priority)
    all_mds = sorted(wiki_dir.rglob("*.md"), key=lambda p: (0 if p.name in GENERATED_FILES else 1, p.relative_to(wiki_dir).as_posix()))
    uploaded, updated, skipped = [], [], []

    for md in all_mds:
        if md.name.startswith("."):
            continue
        rel = md.relative_to(wiki_dir).as_posix()
        rel_dir = md.parent.relative_to(wiki_dir).as_posix()
        sha = _sha256_file(md)
        prev = state["files"].get(rel) or {}

        if (not force) and prev.get("id") and prev.get("sha256") == sha:
            skipped.append(rel)
            continue

        target_parent = _ensure_subdir("" if rel_dir == "." else rel_dir)
        if prev.get("id"):
            runner(["mutate", "update", str(prev["id"]), str(md)])
            fid = str(prev["id"])
            updated.append(rel)
        else:
            out = runner(["mutate", "upload", str(md), "--parent", target_parent])
            fid = _extract_drive_id(out)
            uploaded.append(rel)

        state["files"][rel] = {"id": fid, "sha256": sha, "updated_utc": datetime.now(timezone.utc).isoformat()}
        _save_state()
        if pace_sec > 0:
            time.sleep(pace_sec)

    return {
        "root_folder_id": root_folder_id,
        "uploaded": uploaded,
        "updated": updated,
        "skipped": skipped,
        "total": len(uploaded) + len(updated) + len(skipped),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Shared Wiki & Journal manager for bingx5_46.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_reb = sub.add_parser("rebuild", help="Regenerate wiki/INDEX.md and wiki/MUSE_BRIEFING.md")
    p_reb.add_argument("--wiki-dir", type=Path, default=DEFAULT_WIKI_DIR)

    p_src = sub.add_parser("search", help="Search wiki pages")
    p_src.add_argument("query", nargs="+", help="Search keywords")
    p_src.add_argument("--wiki-dir", type=Path, default=DEFAULT_WIKI_DIR)

    p_syn = sub.add_parser("sync-drive", help="Rebuild and delta-sync wiki/ to Google Drive アンチグラビティ/wiki/")
    p_syn.add_argument("--wiki-dir", type=Path, default=DEFAULT_WIKI_DIR)
    p_syn.add_argument("--state-path", type=Path, default=DEFAULT_SYNC_STATE)
    p_syn.add_argument("--force", action="store_true", help="Re-upload/update all files regardless of SHA-256")
    p_syn.add_argument("--no-rebuild", action="store_true", help="Skip rebuild step before syncing")

    args = parser.parse_args(argv)

    if args.cmd == "rebuild":
        res = rebuild_wiki(args.wiki_dir)
        print(f"Rebuilt wiki: {res['page_count']} pages -> INDEX.md & MUSE_BRIEFING.md")
        if res["broken_links"]:
            print(f"[WARN] Broken links ({len(res['broken_links'])}): {res['broken_links']}", file=sys.stderr)
            return 2
        if res["missing_summary"]:
            print(f"[WARN] Missing summary: {res['missing_summary']}", file=sys.stderr)
        return 0

    if args.cmd == "search":
        q = " ".join(args.query)
        hits = search_wiki(q, args.wiki_dir)
        if not hits:
            print(f"No wiki matches for: {q}")
            return 0
        for h in hits:
            print(f"[{h['updated']}] {h['rel_path']} | {h['title']} ({h['status']})")
            if h["summary"]:
                print(f"    {h['summary']}")
        return 0

    if args.cmd == "sync-drive":
        if not args.no_rebuild:
            r = rebuild_wiki(args.wiki_dir)
            if r["broken_links"]:
                print(f"[ERROR] Aborting Drive sync due to broken links: {r['broken_links']}", file=sys.stderr)
                return 2
            print(f"Rebuilt wiki ({r['page_count']} pages) before Drive sync.")
        sync_res = sync_wiki_to_drive(args.wiki_dir, state_path=args.state_path, force=args.force)
        print(
            f"Drive sync complete (folder_id={sync_res['root_folder_id']}): "
            f"uploaded={len(sync_res['uploaded'])}, updated={len(sync_res['updated'])}, skipped={len(sync_res['skipped'])}"
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
