# -*- coding: utf-8 -*-
"""Unit tests for wiki_manager.py (Shared Wiki INDEX, MUSE_BRIEFING, broken links, search, Drive delta sync)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import wiki_manager as wm

JST = timezone(timedelta(hours=9))


class TestWikiManager(unittest.TestCase):
    def _seed_sample_wiki(self, root: Path) -> Path:
        wiki = root / "wiki"
        (wiki / "exchange-traps").mkdir(parents=True)
        (wiki / "factors").mkdir(parents=True)
        (wiki / "journal").mkdir(parents=True)

        (wiki / "exchange-traps" / "trap1.md").write_text(
            "---\n"
            "title: BingX marginType 100410 Trap\n"
            "category: exchange-traps\n"
            "updated: 2026-12-30\n"
            "status: mitigated\n"
            "tags: [bingx, 100410, cross-margin]\n"
            "summary: Rate limit trap on first-day batch marginType switch.\n"
            "---\n\n"
            "# Trap 1\nSee [OI Factor](../factors/oi.md).\n",
            encoding="utf-8",
        )
        (wiki / "factors" / "oi.md").write_text(
            "---\n"
            "title: OI28d Short Crowding\n"
            "category: factors\n"
            "updated: 2026-12-29\n"
            "status: candidate-v2\n"
            "tags: [oi28d, pit674]\n"
            "summary: 12/12 phase win when added to short leg.\n"
            "---\n\n"
            "# OI28d\nOrthogonal factor.\n",
            encoding="utf-8",
        )
        (wiki / "journal" / "2026-12-30.md").write_text(
            "---\n"
            "title: 2026-12-30 Log\n"
            "category: journal\n"
            "updated: 2026-12-30\n"
            "status: recorded\n"
            "tags: [live]\n"
            "summary: Started Bot #4 live.\n"
            "---\n\n"
            "# Day Log\nEverything logged.\n",
            encoding="utf-8",
        )
        return wiki

    def test_rebuild_generates_index_and_muse_briefing_and_detects_broken_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wiki = self._seed_sample_wiki(Path(td))
            now = datetime(2026, 12, 30, 21, 0, tzinfo=JST)
            res = wm.rebuild_wiki(wiki, now_jst=now)
            self.assertEqual(res["page_count"], 3)
            self.assertEqual(res["broken_links"], [])
            self.assertEqual(res["missing_summary"], [])

            idx_txt = (wiki / "INDEX.md").read_text(encoding="utf-8")
            muse_txt = (wiki / "MUSE_BRIEFING.md").read_text(encoding="utf-8")
            self.assertIn("BingX marginType 100410 Trap", idx_txt)
            self.assertIn("OI28d Short Crowding", idx_txt)
            self.assertIn("MUSE_BRIEFING.md", idx_txt)
            self.assertIn("12/12 phase win when added to short leg.", muse_txt)
            self.assertIn("Started Bot #4 live.", muse_txt)

            # Broken link detection invariant
            (wiki / "factors" / "oi.md").write_text(
                "---\ntitle: OI\ncategory: factors\nupdated: 2026-12-29\nsummary: test\n---\n[bad](../missing.md)\n",
                encoding="utf-8",
            )
            res2 = wm.rebuild_wiki(wiki, now_jst=now)
            self.assertEqual(len(res2["broken_links"]), 1)
            self.assertIn("../missing.md", res2["broken_links"][0])

    def test_search_wiki_ranks_metadata_and_body_matches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wiki = self._seed_sample_wiki(Path(td))
            hits = wm.search_wiki("100410 bingx", wiki)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["rel_path"], "exchange-traps/trap1.md")
            self.assertEqual(wm.search_wiki("nonexistent_xyz", wiki), [])

    def test_sync_wiki_to_drive_uses_sha256_delta_and_updates_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wiki = self._seed_sample_wiki(root)
            wm.rebuild_wiki(wiki)
            state_p = root / "sync_state.json"

            calls = []
            next_id = [100]

            def _fake_runner(args):
                calls.append(args)
                if args[:2] == ["readonly", "ls"]:
                    return "[]"
                if args[:2] == ["mutate", "mkdir"]:
                    next_id[0] += 1
                    return f"Created folder {args[2]} (ID: F{next_id[0]})"
                if args[:2] == ["mutate", "upload"]:
                    next_id[0] += 1
                    return f"Uploaded {Path(args[2]).name} (ID: D{next_id[0]})"
                if args[:2] == ["mutate", "update"]:
                    return f"Updated (ID: {args[2]})"
                raise AssertionError(f"Unexpected args: {args}")

            # 1st sync: uploads all 5 markdown files (3 pages + INDEX + MUSE_BRIEFING)
            r1 = wm.sync_wiki_to_drive(wiki, state_path=state_p, pace_sec=0.0, runner=_fake_runner)
            self.assertEqual(len(r1["uploaded"]), 5)
            self.assertEqual(len(r1["updated"]), 0)
            self.assertEqual(len(r1["skipped"]), 0)

            # 2nd sync without changes: skips all 5 files (zero Drive write calls!)
            calls.clear()
            r2 = wm.sync_wiki_to_drive(wiki, state_path=state_p, pace_sec=0.0, runner=_fake_runner)
            self.assertEqual(len(r2["uploaded"]), 0)
            self.assertEqual(len(r2["updated"]), 0)
            self.assertEqual(len(r2["skipped"]), 5)
            self.assertEqual(calls, [])

            # Modify 1 file -> 3rd sync updates ONLY that 1 file in place
            (wiki / "factors" / "oi.md").write_text(
                (wiki / "factors" / "oi.md").read_text(encoding="utf-8") + "\nExtra note.\n",
                encoding="utf-8",
            )
            r3 = wm.sync_wiki_to_drive(wiki, state_path=state_p, pace_sec=0.0, runner=_fake_runner)
            self.assertEqual(r3["updated"], ["factors/oi.md"])
            self.assertEqual(len(r3["skipped"]), 4)

    def test_live_repo_wiki_has_zero_broken_links(self) -> None:
        """Sanity check on the actual repository wiki/ directory."""
        pages = wm.scan_wiki_pages(wm.DEFAULT_WIKI_DIR)
        self.assertGreaterEqual(len(pages), 8)
        broken = wm.find_broken_links(wm.DEFAULT_WIKI_DIR, pages)
        self.assertEqual(broken, [], f"Broken links in repo wiki/: {broken}")
        for p in pages:
            self.assertTrue(p.summary.strip(), f"Missing summary in {p.rel_path}")


if __name__ == "__main__":
    unittest.main()
