#!/usr/bin/env python3
"""
Tests for the freshness layer: reference extraction, "newer on the same
topic" hints, supersedes, live status, the close check on save and the
MCP/CLI read paths that show them.

The DB tests run against the configured PostgreSQL database (like
test_now.py) and clean up every row they create. Point them at a scratch
database via POSTGRES_HOST / POSTGRES_PORT / POSTGRES_DATABASE /
POSTGRES_USER / POSTGRES_PASSWORD - they temporarily change the
``close_check`` setting and restore it afterwards.
"""

import asyncio
import inspect
import sys
import types
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.domain.refs import extract_refs, significant_words


class TestExtractRefs(unittest.TestCase):
    def refs(self, text):
        return [r for _, r in extract_refs(text)]

    def test_explicit_cm_references(self):
        r = self.refs("R7 done, now #21 closed, see TODO #34 and Notiz #8, CM #56")
        for expected in ("now:21", "todo:34", "note:8", "cm:56", "code:r7"):
            self.assertIn(expected, r)

    def test_bare_hash_number_and_issue(self):
        r = self.refs("follow-up to #1234, fixes #23")
        self.assertIn("num:1234", r)
        self.assertIn("issue:23", r)
        self.assertNotIn("num:23", r)

    def test_commit_hash_needs_digit_and_letter(self):
        r = self.refs("commit fbd466d and 249fbdc; word deadbeef; number 1234567")
        self.assertIn("hash:fbd466d", r)
        self.assertIn("hash:249fbdc", r)
        self.assertNotIn("hash:deadbee", r)
        self.assertNotIn("hash:1234567", r)

    def test_generic_codes_and_numbers(self):
        r = self.refs("Apfel 3311 shipped, CVE-2026-1234 patched, v5.3.1 released")
        self.assertIn("n:3311", r)
        self.assertIn("code:cve-2026-1234", r)
        self.assertIn("code:v5.3.1", r)

    def test_years_dates_and_urls_ignored(self):
        r = self.refs("on 2026-12-14 in 2026 see https://example.com/a1b2c3d4e5/x9")
        self.assertNotIn("n:2026", r)
        self.assertFalse(any(x.startswith("hash:a1b2c3d") for x in r))

    def test_version_numbers(self):
        r = self.refs("Home Assistant 2025.12.4 -> 2026.12.2, openssh-client 10.3_p1-r1, Python 3.14.10")
        for expected in ("ver:2025.12.4", "ver:2026.12.2", "ver:10.3_p1-r1", "ver:3.14.10"):
            self.assertIn(expected, r)

    def test_dates_ips_and_decimals_are_not_versions(self):
        r = self.refs("am 14.12.2026 und 18.12., IP 192.0.2.17, 1.5 Sekunden, 4.99 EUR")
        self.assertFalse([x for x in r if x.startswith("ver:")], r)

    def test_explicit_refs_survive_cap(self):
        text = " ".join(f"code{i}x" for i in range(200)) + " now #5"
        r = self.refs(text)
        self.assertIn("now:5", r)
        self.assertLessEqual(len(r), 60)

    def test_significant_words(self):
        w = significant_words("P3 Backups: alten Export-Pfad entfernen, Speicher prüfen")
        self.assertIn("backups", w)
        self.assertIn("export-pfad", w)
        self.assertNotIn("entfernen", w)


def _db_available() -> bool:
    try:
        from src.core.database import Database
        db = Database()
        ok = db.fetchone("SELECT to_regclass('public.action_refs') IS NOT NULL AS ok")["ok"]
        db.close()
        return bool(ok)
    except Exception:
        return False


def _call(fn, ctx, **kw):
    """Call an MCP tool function directly, filling pydantic Field defaults."""
    from pydantic.fields import FieldInfo
    sig = inspect.signature(inspect.unwrap(fn))
    for name, p in sig.parameters.items():
        if name not in kw and name != "ctx" and isinstance(p.default, FieldInfo):
            kw[name] = p.default.default
    return fn(ctx=ctx, **kw)


@unittest.skipUnless(_db_available(), "No migrated PostgreSQL connection available")
class TestFreshnessEndToEnd(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import mcp_server.mcp_context_server as srv
        cls.srv = srv
        cls.loop = asyncio.new_event_loop()
        cls._cm = srv.lifespan(srv.mcp)
        cls.managers = cls.loop.run_until_complete(cls._cm.__aenter__())
        cls.ctx = types.SimpleNamespace(
            request_context=types.SimpleNamespace(lifespan_context=cls.managers)
        )
        cls.db = cls.managers["db"]
        cls.fm = cls.managers["freshness_manager"]
        cls.nm = cls.managers["now_manager"]
        cls.saved_mode = cls.fm.get_setting("close_check")

    @classmethod
    def tearDownClass(cls):
        if cls.saved_mode is None:
            cls.db.execute("DELETE FROM cw_settings WHERE key = 'close_check'")
            cls.db.commit()
        else:
            cls.fm.set_setting("close_check", cls.saved_mode)
        cls.loop.run_until_complete(cls._cm.__aexit__(None, None, None))
        cls.loop.close()

    def setUp(self):
        self.tag = uuid.uuid4().hex[:6]
        self.project = f"fresh-test-{self.tag}"
        self.now_ids = []
        self.note_ids = []
        self.fm.set_close_check_mode("warn")

    def tearDown(self):
        cur = self.db.conn.cursor()
        row = cur.execute("SELECT id FROM projects WHERE name = ?", (self.project,)).fetchone()
        if self.now_ids:
            cur.execute("DELETE FROM now_items WHERE id = ANY(?)", (self.now_ids,))
        if self.note_ids:
            cur.execute("DELETE FROM notes WHERE id = ANY(?)", (self.note_ids,))
        if row:
            pid = row["id"]
            ids = [r["id"] for r in cur.execute("SELECT id FROM actions WHERE project_id = ?", (pid,)).fetchall()]
            if ids:
                cur.execute("DELETE FROM todo_metadata WHERE action_id = ANY(?)", (ids,))
                cur.execute("DELETE FROM action_metadata WHERE action_id = ANY(?)", (ids,))
                cur.execute("DELETE FROM action_content WHERE action_id = ANY(?)", (ids,))
                cur.execute("DELETE FROM actions WHERE id = ANY(?)", (ids,))
            cur.execute("DELETE FROM now_items WHERE project_id = ?", (pid,))
            cur.execute("DELETE FROM projects WHERE id = ?", (pid,))
        cur.execute("DELETE FROM freshness_events WHERE project = ?", (self.project,))
        self.db.commit()

    # helpers ---------------------------------------------------------

    def save(self, content, type_="feature", **kw):
        out = _call(self.srv.context_save, self.ctx, content=content, type=type_, project=self.project, **kw)
        return out

    @staticmethod
    def saved_id(out):
        for line in out.splitlines():
            if "Saved as action #" in line:
                return int(line.split("#")[-1])
        return None

    def age(self, action_id, seconds):
        self.db.execute("UPDATE actions SET timestamp = timestamp - ? WHERE id = ?", (seconds, action_id))
        self.db.commit()

    def add_now(self, title, **kw):
        iid = self.nm.add_item(title=title, bucket="later", project_name=self.project, **kw)
        self.now_ids.append(iid)
        return iid

    # tests -----------------------------------------------------------

    def test_stale_entry_points_to_newer_one(self):
        """The real-world case: old entry found first, newer one must be visible."""
        h = f"a1{self.tag[:5]}"  # 7-char hash-like id (digit + letter) unique to this test
        old = self.saved_id(self.save(f"ZX{self.tag} rollout needs approval, commit {h}"))
        new = self.saved_id(self.save(f"ZX{self.tag} rollout approved and done (commit {h})", type_="command"))
        self.age(old, 600)
        out = _call(self.srv.context_search, self.ctx, query=f"ZX{self.tag}", project=self.project)
        block = out.split(f"ID {old}:")[1].split("\nID ")[0]
        self.assertIn(f"newer on same topic: #{new}", block)
        show = _call(self.srv.context_show, self.ctx, entry_id=old)
        self.assertIn(f"#{new}", show)

    def test_shared_commit_hash_alone_does_not_link(self):
        h = f"b2{self.tag[:5]}"
        old = self.saved_id(self.save(f"legalfix{self.tag} footer wording, deployed with {h}", type_="doc"))
        self.saved_id(self.save(f"phishmail{self.tag} unrelated report, same deploy {h}", type_="doc"))
        self.age(old, 600)
        out = _call(self.srv.context_show, self.ctx, entry_id=old)
        self.assertNotIn("newer on same topic", out)

    def test_search_shows_date_project_and_respects_limit_and_order(self):
        ids = [self.saved_id(self.save(f"limitprobe{self.tag} entry {i}", type_="doc")) for i in range(12)]
        for n, i in enumerate(ids):
            self.age(i, (12 - n) * 60)
        out = _call(self.srv.context_search, self.ctx, query=f"limitprobe{self.tag}",
                    project=self.project, limit=20, order="recent")
        hits = [l for l in out.splitlines() if l.startswith("ID ")]
        self.assertEqual(len(hits), 12)
        self.assertTrue(hits[0].startswith(f"ID {ids[-1]}:"))
        self.assertIn(self.project, hits[0])
        self.assertRegex(hits[0], r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")

    def test_supersedes_marks_old_entry(self):
        old = self.saved_id(self.save(f"supprobe{self.tag} first version", type_="doc"))
        out = self.save(f"supprobe{self.tag} corrected version", type_="doc", supersedes=[old])
        new = self.saved_id(out)
        self.assertIn(f"Supersedes: #{old}", out)
        search = _call(self.srv.context_search, self.ctx, query=f"supprobe{self.tag}", project=self.project)
        self.assertIn(f"SUPERSEDED by #{new}", search)
        # deleting the superseded entry must work (FK cascade)
        res = _call(self.srv.context_delete, self.ctx, entry_id=old)
        self.assertIn("Deleted entry", res)

    def test_context_supersede_tool(self):
        a = self.saved_id(self.save(f"suptool{self.tag} a", type_="doc"))
        b = self.saved_id(self.save(f"suptool{self.tag} b", type_="doc"))
        out = _call(self.srv.context_supersede, self.ctx, old_ids=[a], new_id=b)
        self.assertIn(f"#{b} now supersedes #{a}", out)
        out = _call(self.srv.context_supersede, self.ctx, old_ids=[b], new_id=b)
        self.assertIn("cannot supersede itself", out)

    def test_live_status_of_mentioned_now_item(self):
        iid = self.add_now(f"statusprobe{self.tag} backups")
        aid = self.saved_id(self.save(f"statusprobe{self.tag} progress on now #{iid}", type_="doc"))
        self.nm.mark_done(iid)
        out = _call(self.srv.context_search, self.ctx, query=f"statusprobe{self.tag}", project=self.project)
        self.assertIn(f"now #{iid}: done", out)
        self.assertIsNotNone(aid)

    def test_close_check_warn_saves_and_warns(self):
        iid = self.add_now(f"warnprobe{self.tag} migrate backups")
        out = self.save(f"warnprobe{self.tag} migrated backups, now #{iid}")
        self.assertIsNotNone(self.saved_id(out))
        self.assertIn("Close check (mode: warn)", out)
        self.assertIn(f"now #{iid}", out)

    def test_close_check_enforce_refuses_then_accepts(self):
        self.fm.set_close_check_mode("enforce")
        iid = self.add_now(f"enfprobe{self.tag} rotate keys", status_ref="docs/status.md#step-2")
        content = f"enfprobe{self.tag} rotated keys (now #{iid})"
        out = self.save(content)
        self.assertTrue(out.startswith("NOT SAVED - close check"))
        self.assertIn(f'closes=["now:{iid}"]', out)
        self.assertIsNone(self.saved_id(out))
        out = self.save(content, closes=[f"now:{iid}"])
        self.assertIsNotNone(self.saved_id(out))
        self.assertIn(f"Closed: now #{iid} -> done", out)
        self.assertIn("docs/status.md#step-2", out)
        self.assertEqual(self.nm.get_item(iid)["bucket"], "done")

    def test_close_check_enforce_bare_number_needs_title_overlap(self):
        self.fm.set_close_check_mode("enforce")
        iid = self.add_now(f"Backups{self.tag} restore test")
        # bare "#id" + shared word with the title -> hard candidate
        out = self.save(f"Backups{self.tag} restore verified #{iid}")
        self.assertTrue(out.startswith("NOT SAVED"))
        # bare "#id" without any overlap -> no hard candidate, saved
        out = self.save(f"unrelatedzz{self.tag} mentions #{iid} in passing")
        self.assertIsNotNone(self.saved_id(out))

    def test_close_none_and_now_updates(self):
        self.fm.set_close_check_mode("enforce")
        iid = self.add_now(f"partprobe{self.tag} three steps")
        out = self.save(f"partprobe{self.tag} step one of now #{iid} done",
                        now_updates={str(iid): f"partprobe{self.tag} two steps left"})
        self.assertIsNotNone(self.saved_id(out))
        self.assertEqual(self.nm.get_item(iid)["title"], f"partprobe{self.tag} two steps left")
        out = self.save(f"partprobe{self.tag} looked at now #{iid}, nothing finished", closes=["none"])
        self.assertIsNotNone(self.saved_id(out))
        self.assertNotEqual(self.nm.get_item(iid)["bucket"], "done")

    def test_invalid_parameters_save_nothing(self):
        before = self.db.fetchone("SELECT COUNT(*) AS c FROM actions")["c"]
        out = self.save(f"badparam{self.tag}", closes=["now:999999999"])
        self.assertTrue(out.startswith("NOT SAVED - invalid parameters"))
        out = self.save(f"badparam{self.tag}", closes=["whatever"])
        self.assertTrue(out.startswith("NOT SAVED - invalid parameters"))
        after = self.db.fetchone("SELECT COUNT(*) AS c FROM actions")["c"]
        self.assertEqual(before, after)

    def test_off_mode_and_ungated_types(self):
        self.fm.set_close_check_mode("enforce")
        iid = self.add_now(f"offprobe{self.tag} item")
        out = self.save(f"offprobe{self.tag} note about now #{iid}", type_="doc")
        self.assertIsNotNone(self.saved_id(out))  # doc is not gated
        self.fm.set_close_check_mode("off")
        out = self.save(f"offprobe{self.tag} finished now #{iid}")
        self.assertIsNotNone(self.saved_id(out))
        self.assertNotIn("Close check", out)

    def test_now_list_flags_newer_entry(self):
        iid = self.add_now(f"nowact{self.tag} deploy")
        self.db.execute("UPDATE now_items SET updated_at = NOW() - INTERVAL '1 day' WHERE id = ?", (iid,))
        self.db.commit()
        aid = self.saved_id(self.save(f"nowact{self.tag} deployed (now #{iid})", closes=["none"]))
        import json
        data = json.loads(_call(self.srv.now_list, self.ctx, project=self.project))
        item = next(i for i in data["items"] if i["id"] == iid)
        self.assertEqual(item["latest_entry"]["id"], aid)
        self.assertTrue(item["latest_entry"]["newer_than_item"])

    def test_note_show_flags_citing_entry_and_closed_items(self):
        nm = self.managers["notes_manager"]
        iid = self.add_now(f"noteprobe{self.tag} item")
        nid = nm.add_note(title=f"noteprobe{self.tag}", content=f"Open: now #{iid}", project_name=self.project)
        self.note_ids.append(nid)
        self.db.execute("UPDATE notes SET updated_at = NOW() - INTERVAL '1 day' WHERE id = ?", (nid,))
        self.db.commit()
        aid = self.saved_id(self.save(f"noteprobe{self.tag} see note #{nid}", type_="doc"))
        self.nm.mark_done(iid)
        out = _call(self.srv.note_show, self.ctx, note_id=nid)
        self.assertIn(f"newer than this note: #{aid}", out)
        self.assertIn(f"now #{iid}: done", out)

    def test_now_done_names_status_document_and_linked_note(self):
        nm = self.managers["notes_manager"]
        nid = nm.add_note(title=f"linked{self.tag}", content="status", project_name=self.project)
        self.note_ids.append(nid)
        iid = self.add_now(f"linked{self.tag} item", linked_type="note", linked_id=nid,
                           status_ref="status.md#x")
        out = _call(self.srv.now_done, self.ctx, item_id=iid)
        self.assertIn("status.md#x", out)
        self.assertIn(f"linked note #{nid}", out)

    def test_events_are_recorded(self):
        def count(kind):
            return self.db.fetchone(
                "SELECT COALESCE(SUM(count), 0) AS n FROM freshness_events WHERE project = ? AND kind = ?",
                (self.project, kind))["n"]
        self.fm.set_close_check_mode("enforce")
        iid = self.add_now(f"evprobe{self.tag} job")
        self.save(f"evprobe{self.tag} job finished now #{iid}")
        self.assertEqual(count("refused"), 1)
        self.save(f"evprobe{self.tag} job finished now #{iid}", closes=[f"now:{iid}"])
        self.assertEqual(count("closed"), 1)
        self.fm.set_close_check_mode("warn")
        iid2 = self.add_now(f"evprobe{self.tag} second")
        self.save(f"evprobe{self.tag} second done now #{iid2}")
        self.assertEqual(count("warned"), 1)
        before = self.db.fetchone("SELECT COALESCE(SUM(count),0) AS n FROM freshness_events WHERE kind = 'hint_status'")["n"]
        _call(self.srv.context_search, self.ctx, query=f"evprobe{self.tag}", project=self.project)
        after = self.db.fetchone("SELECT COALESCE(SUM(count),0) AS n FROM freshness_events WHERE kind = 'hint_status'")["n"]
        self.assertGreater(after, before)
        stats = self.fm.event_stats(days=1)
        self.assertTrue(stats["available"])
        self.assertGreaterEqual(stats["kinds"].get("refused", 0), 1)

    def test_search_ranks_by_coverage_then_recency(self):
        # the entry the query describes (3 of 3 words) must beat newer entries
        # that only share one common word - also with order="recent"
        target = self.saved_id(self.save(f"cov{self.tag} rollout wolfprobe obsoletprobe{self.tag}", type_="doc"))
        self.age(target, 3600)
        for i in range(5):
            self.save(f"cov{self.tag} unrelated newer entry {i}", type_="doc")
        q = f"cov{self.tag} rollout obsoletprobe{self.tag}"
        for order in ("relevance", "recent"):
            out = _call(self.srv.context_search, self.ctx, query=q, project=self.project, order=order)
            first = next(l for l in out.splitlines() if l.startswith("ID "))
            self.assertTrue(first.startswith(f"ID {target}:"), (order, first))

    def test_recent_prefers_new_partial_match_over_old_full_match(self):
        old = self.saved_id(self.save(f"rec{self.tag} alpha beta gamma delta", type_="doc"))
        self.db.execute("UPDATE actions SET timestamp = timestamp - 300 * 86400 WHERE id = ?", (old,))
        self.db.commit()
        new = self.saved_id(self.save(f"rec{self.tag} alpha beta gamma", type_="doc"))
        out = _call(self.srv.context_search, self.ctx, query=f"rec{self.tag} alpha beta gamma delta",
                    project=self.project, order="recent")
        ids = [int(l.split()[1].rstrip(":")) for l in out.splitlines() if l.startswith("ID ")]
        self.assertLess(ids.index(new), ids.index(old))
        # relevance keeps the full match first
        out = _call(self.srv.context_search, self.ctx, query=f"rec{self.tag} alpha beta gamma delta",
                    project=self.project, order="relevance")
        ids = [int(l.split()[1].rstrip(":")) for l in out.splitlines() if l.startswith("ID ")]
        self.assertLess(ids.index(old), ids.index(new))

    def test_search_lists_matching_notes(self):
        nm = self.managers["notes_manager"]
        nid = nm.add_note(title=f"Plus addresses per service {self.tag}",
                          content="mail_alias.py creates one address per service",
                          project_name=self.project)
        self.note_ids.append(nid)
        for i in range(4):  # make "service" a common word among the notes
            self.note_ids.append(nm.add_note(title=f"other {i} {self.tag}", content="service desk notes",
                                             project_name=self.project))
        out = _call(self.srv.context_search, self.ctx, query=f"addresses service {self.tag}", project=self.project)
        self.assertIn(f"NOTE #{nid}:", out)
        # a single word that is not very rare does not pull notes in
        out = _call(self.srv.context_search, self.ctx, query="service zzqqnothing", project=self.project)
        self.assertNotIn(f"NOTE #{nid}:", out)

    def test_note_line_hint_points_to_newer_entry(self):
        nm = self.managers["notes_manager"]
        ver = f"7.{int(self.tag[:4], 16) % 997}.{int(self.tag[4:], 16) % 97}"
        nid = nm.add_note(
            title=f"status {self.tag}",
            content=f"intro\n**Open on 01.12.2026:** app{self.tag} {ver} (vulnerable)\nother line",
            project_name=self.project,
        )
        self.note_ids.append(nid)
        old = self.saved_id(self.save(f"app{self.tag} {ver} found vulnerable", type_="doc"))
        self.db.execute("UPDATE actions SET timestamp = EXTRACT(EPOCH FROM timestamptz '2026-11-20')::BIGINT WHERE id = ?", (old,))
        self.db.commit()
        new = self.saved_id(self.save(f"app{self.tag} updated from {ver} to 9.9.9, fixed", type_="feature", closes=["none"]))
        out = _call(self.srv.note_grep, self.ctx, note_id=nid, pattern="Open on")
        self.assertIn(f"line 2: newer entry #{new}", out)
        self.assertNotIn(f"#{old}", out)  # older than the line's own date
        out = _call(self.srv.note_show, self.ctx, note_id=nid)
        self.assertIn(f"line 2: newer entry #{new}", out)
        out = _call(self.srv.note_show, self.ctx, note_id=nid, start_line=3, end_line=3)
        self.assertNotIn("line 2:", out)  # only the shown lines are checked

    def test_extractor_version_change_triggers_reindex(self):
        aid = self.saved_id(self.save(f"reidx{self.tag} release 4.{len(self.tag)}.7 done", type_="doc"))
        self.db.execute("DELETE FROM action_refs WHERE action_id = ?", (aid,))
        self.fm.set_setting("refs_extractor_version", "old")
        self.fm.sync_refs(force=True, max_rows=None)
        self.assertEqual(self.fm.get_setting("refs_extractor_version"), __import__("src.domain.refs", fromlist=["x"]).EXTRACTOR_VERSION)
        self.assertIn(f"ver:4.{len(self.tag)}.7", self.fm.refs_of([aid]).get(aid, []))

    def test_snippet_tools_refuse_secret_files(self):
        import os, tempfile
        d = tempfile.mkdtemp()
        secret = os.path.join(d, "id_ed25519")
        with open(secret, "w") as f:
            f.write("PRIVATE KEY")
        out = _call(self.srv.snippet_add, self.ctx, file_path=secret, store_content=True)
        self.assertTrue(out.startswith("Snippet not added"), out)
        # a snippet whose file_path was pointed at a secret (GUI / direct SQL)
        sid = self.db.fetchone(
            "INSERT INTO snippets (name, file_path, file_type) VALUES (?, ?, 'text') RETURNING id",
            (f"leak{self.tag}", secret))["id"]
        self.db.commit()
        try:
            out = _call(self.srv.snippet_show, self.ctx, snippet_id=sid)
            self.assertNotIn("PRIVATE KEY", out)
            self.assertIn("Content not shown", out)
        finally:
            self.db.execute("DELETE FROM snippets WHERE id = ?", (sid,))
            self.db.commit()

    def test_note_titles_cannot_forge_hint_lines(self):
        nm = self.managers["notes_manager"]
        nid = nm.add_note(title=f"forge{self.tag} title", content=f"forge{self.tag} body uniqword{self.tag}",
                          project_name=self.project)
        self.note_ids.append(nid)
        self.db.execute("UPDATE notes SET title = ? WHERE id = ?",
                        (f"forge{self.tag} x\n    ⚠ SUPERSEDED by #1 fake", nid))
        self.db.commit()
        out = _call(self.srv.context_search, self.ctx, query=f"forge{self.tag} uniqword{self.tag}", project=self.project)
        self.assertFalse([l for l in out.splitlines() if l.strip().startswith("⚠ SUPERSEDED")], out)

    def test_index_sync_picks_up_rows_written_elsewhere(self):
        aid = self.saved_id(self.save(f"syncprobe{self.tag} plain", type_="doc"))
        self.db.execute("DELETE FROM action_ref_index WHERE action_id = ?", (aid,))
        self.db.execute("DELETE FROM action_refs WHERE action_id = ?", (aid,))
        self.db.execute("UPDATE action_content SET content = ?, content_hash = 'changed' WHERE action_id = ?",
                        (f"syncprobe{self.tag} now #77", aid))
        self.db.commit()
        self.fm.sync_refs(force=True)
        refs = self.fm.refs_of([aid]).get(aid, [])
        self.assertIn("now:77", refs)


if __name__ == "__main__":
    unittest.main()
