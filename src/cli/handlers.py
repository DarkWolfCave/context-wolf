"""
Command Handlers
Implements all 22 command handlers, orchestrating managers.

Architecture: CLI Layer (depends on all lower layers)
"""

import sys
import json
from datetime import datetime
from pathlib import Path

# Import all managers we need to orchestrate
from ..core.database import Database
from ..core.config import Config
from ..domain.actions import ActionManager
from ..domain.search import SearchManager
from ..domain.session import SessionManager
from ..features.snippets import SnippetManager
from ..features.ai_instructions import AIInstructionManager
from ..features.indexing import IndexingManager
from ..features.stats import StatsManager
from ..features.cleanup import CleanupManager
from ..features.todos import TodoManager
from ..features.test_management import TestManager
from ..features.test_runner import TestRunner
from ..features.test_reporting import TestReporter
from ..features.infrastructure import InfrastructureManager
from ..features.now import NowManager, NowLimitExceeded
from ..features.pinned import PinnedManager
from ..domain.freshness import FreshnessManager, CLOSE_CHECK_MODES
from ..features.state_sync import StateSync
from ..core.helpers import one_line, visible
from ..features.test_approval import ApprovalConflict, ApprovalKeyError


class CommandHandlers:
    """
    Orchestrates all command handlers.

    Responsibility: Glue code between CLI args and business logic.
    Does NOT contain business logic itself.
    """

    def __init__(self, db: Database, config: Config):
        """
        Initialize all managers.

        Args:
            db: Database instance
            config: Config instance
        """
        self.db = db
        self.config = config

        # Initialize optional integrations
        self.duplicate_detector = self._init_duplicate_detector()
        self.git_integration = self._init_git_integration()

        # Initialize managers
        self.actions = ActionManager(db, self.duplicate_detector)
        self.search = SearchManager(db)
        self.session = SessionManager(db)
        self.snippets = SnippetManager(db)
        self.ai_instructions = AIInstructionManager(db)
        self.stats = StatsManager(db)
        self.cleanup = CleanupManager(db)
        self.todos = TodoManager(db)
        self.test_manager = TestManager(db)
        self.test_runner = TestRunner(db)
        self.test_reporter = TestReporter(db)
        self.infrastructure = InfrastructureManager(db)
        self.now = NowManager(db)
        self.pinned = PinnedManager(db)
        self.freshness = FreshnessManager(db)

        # Indexing needs save callback from actions
        self.indexing = IndexingManager(
            db,
            save_callback=self.actions.save,
            custom_keywords=config.get_keywords()
        )

    def _init_duplicate_detector(self):
        """Initialize DuplicateDetector if available"""
        try:
            from ..domain.duplicate_detection import DuplicateDetectionManager as DuplicateDetector
            detector = DuplicateDetector(self.db.conn)
            detector.create_relations_table()
            return detector
        except Exception as e:
            import sys
            print(f"⚠️  DuplicateDetector init failed: {e}", file=sys.stderr)
            return None

    def _init_git_integration(self):
        """Initialize GitIntegration if available"""
        try:
            from src.features.git_integration import GitIntegration
            return GitIntegration()
        except ImportError:
            return None

    # ==================== CORE COMMANDS ====================

    def handle_save(self, args):
        closes = []
        for raw in args.closes or []:
            closes.extend(x.strip() for x in raw.split(',') if x.strip())
        supersedes = [x.strip() for x in (args.supersedes or '').split(',') if x.strip()]
        now_updates = {}
        for raw in args.now_update or []:
            if '=' not in raw:
                print(f"❌ --now-update expects ID=TITLE, got: {raw}")
                sys.exit(1)
            key, title = raw.split('=', 1)
            now_updates[key.strip()] = title.strip()

        sync = StateSync(self.db, self.actions, self.now, self.todos, self.freshness)
        result = sync.save(
            content=args.content,
            type_=args.type or 'general',
            project=args.project or Path.cwd().name,
            supersedes=supersedes,
            closes=closes,
            now_updates=now_updates,
            style="cli",
            metadata=args.metadata,
        )
        action_id = result["saved_id"]
        if not action_id:
            for line in result["lines"]:
                print(line)
            if result["lines"] and result["lines"][0].startswith("NOT SAVED"):
                sys.exit(2)
            return

        print(f"✅ Saved (ID: {action_id})")
        for line in result["lines"][1:]:
            print(line)

        # Check for git hook
        if self.git_integration and not hasattr(self, '_git_check_done'):
            self._git_check_done = True
            try:
                self.git_integration.check_and_prompt()
            except Exception:
                pass

        # Warn once per day if the embedding worker looks stale
        try:
            from ..core.embedding_health import check_and_mark_warned
            stale_msg = check_and_mark_warned(self.db)
            if stale_msg:
                print(f"⚠️  {stale_msg}")
        except Exception:
            pass

    def handle_supersede(self, args):
        if args.undo:
            for old in args.old_ids:
                if self.freshness.unsupersede(old, args.new_id):
                    print(f"✅ #{old} is no longer marked as superseded by #{args.new_id}")
                else:
                    print(f"❌ #{old} is not marked as superseded by #{args.new_id}")
            return
        ok, errors = self.freshness.supersede(args.old_ids, args.new_id)
        if ok:
            print(f"✅ #{args.new_id} now supersedes " + ", ".join(f"#{i}" for i in ok))
        for err in errors:
            print(f"❌ {err}")

    def handle_refs_sync(self, args):
        import time as _time
        pending = self.freshness.pending_index()
        print(f"Entries to index: {pending}")
        t0 = _time.time()
        done = self.freshness.sync_refs(force=True, max_rows=None)
        print(f"✅ Indexed {done} entries in {_time.time() - t0:.1f}s"
              + ("" if done or not pending else " (another client is indexing right now - try again shortly)"))

    def handle_history(self, args):
        from ..features.history import HistoryManager
        hm = HistoryManager(self.db)
        if args.purge:
            if args.purge == "all":
                print(f"🗑️  {hm.purge()} recorded state(s) deleted")
            else:
                try:
                    print(f"🗑️  {hm.purge(int(args.purge))} recorded state(s) deleted")
                except ValueError:
                    print("❌ --purge expects an ID or 'all'")
                    sys.exit(1)
            return
        rows = hm.list(kind=args.kind, limit=args.limit)
        if not rows:
            print("No recorded changes")
            return
        for r in rows:
            when = datetime.fromtimestamp(r['ts']).strftime('%Y-%m-%d %H:%M')
            state = "  (restored)" if r['restored_at'] else ""
            preview = hm.preview(r)
            print(f"#{r['id']:>5} {when} {visible(r['kind']):<13} {visible(r['operation']):<11} item {r['item_id']}{state}  {preview}")
        print("\nRestore with: cm restore <id>")

    def handle_restore(self, args):
        from ..features.history import HistoryManager
        try:
            print("✅ " + HistoryManager(self.db).restore(args.history_id))
        except Exception as e:
            print(f"❌ Not restored: {e}")
            sys.exit(1)

    def handle_settings(self, args):
        if not args.key:
            print(f"close_check = {self.freshness.close_check_mode()}   "
                  f"(off | warn | enforce; default when unset: warn)")
            return
        if args.value is None:
            print(f"{args.key} = {self.freshness.close_check_mode()}")
            return
        try:
            mode = self.freshness.set_close_check_mode(args.value)
        except (ValueError, RuntimeError) as e:
            print(f"❌ {e}")
            sys.exit(1)
        print(f"✅ close_check = {mode}")

    def handle_hooks(self, args):
        from ..features.git_integration import find_repositories
        gi = self.git_integration
        repos = find_repositories(args.paths or ['.'], depth=args.depth)
        if not repos:
            print("No git repositories found")
            return
        counts = {}
        for repo in repos:
            state = gi.hook_state(repo)
            counts[state] = counts.get(state, 0) + 1
            action = ""
            if state in ('outdated', 'missing') and args.apply:
                ok = gi.install_hook(repo, quiet=True)
                action = " -> updated" if ok else " -> FAILED"
            elif state in ('outdated', 'missing'):
                action = " (would update)"
            elif state == 'foreign':
                action = " (other post-commit hook, left alone)"
            print(f"{state:<9} {repo}{action}")
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        print(f"\n{len(repos)} repositories: {summary}")
        if not args.apply and (counts.get('outdated') or counts.get('missing')):
            print("Run again with --apply to install/update the ContextWolf hook.")

    def handle_project_merge(self, args):
        import re as _re
        cursor = self.db.conn.cursor()
        projects = {r['name']: r['id'] for r in cursor.execute("SELECT id, name FROM projects").fetchall()}
        pairs = []
        if args.worktrees:
            for name in sorted(projects):
                m = _re.match(r'^(?P<base>.+?)-wt-.+$', name)
                if m and m.group('base') in projects:
                    pairs.append((name, m.group('base')))
            unmatched = sorted(
                n for n in projects
                if '-wt-' in n and not any(src == n for src, _ in pairs)
            )
        else:
            if not args.sources or not args.target:
                print("❌ Give source projects and --into <target>, or use --worktrees")
                sys.exit(1)
            missing = [n for n in args.sources if n not in projects]
            if missing:
                print(f"❌ Unknown project(s): {', '.join(missing)}")
                sys.exit(1)
            pairs = [(n, args.target) for n in args.sources if n != args.target]
            unmatched = []

        fk_cols = cursor.execute("""
            SELECT kcu.table_name, kcu.column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
            JOIN information_schema.constraint_column_usage ccu
              ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema
            WHERE tc.constraint_type = 'FOREIGN KEY' AND ccu.table_name = 'projects'
              AND ccu.column_name = 'id' AND tc.table_schema = 'public'
        """).fetchall()
        columns = sorted({(r['table_name'], r['column_name']) for r in fk_cols})
        # actions.project_id has no FK in older schemas - always include it
        if ('actions', 'project_id') not in columns:
            columns.append(('actions', 'project_id'))

        if not pairs:
            print("Nothing to merge")
        total = 0
        for src, dst in pairs:
            src_id = projects[src]
            counts = []
            for table, col in columns:
                n = cursor.execute(
                    f'SELECT COUNT(*) AS c FROM "{table}" WHERE "{col}" = ?', (src_id,)
                ).fetchone()['c']
                if n:
                    counts.append(f"{table}={n}")
                    total += n
            print(f"{'MERGE' if args.apply else 'would merge'}: {src} -> {dst}  ({', '.join(counts) or 'empty'})")
            if args.apply:
                dst_id = self.db.get_or_create_project(dst)
                cursor.execute("BEGIN")
                try:
                    for table, col in columns:
                        cursor.execute(f'UPDATE "{table}" SET "{col}" = ? WHERE "{col}" = ?', (dst_id, src_id))
                    cursor.execute("DELETE FROM projects WHERE id = ?", (src_id,))
                    cursor.execute("COMMIT")
                except Exception as e:
                    cursor.execute("ROLLBACK")
                    print(f"   ❌ rolled back: {e}")
        if unmatched:
            print(f"\nWorktree-like projects without a matching main project (merge manually with --into):")
            for n in unmatched:
                print(f"  {n}")
        if not args.apply and pairs:
            print(f"\nDry run: {len(pairs)} project(s), {total} rows. Run again with --apply to merge.")

    def handle_index(self, args):
        count = self.indexing.index_md_files(args.directory)
        print(f"\n✅ {count} MD files indexed")

    def handle_session(self, args):
        from datetime import datetime

        project_name = Path.cwd().name
        entries = self.session.get_session(args.id, args.verbose, project_name)

        if not entries:
            print("No entries in this session")
            return

        print(f"\n📅 Session: {args.id or datetime.now().strftime('%Y%m%d_%H')}\n")

        for entry in entries:
            timestamp = datetime.fromtimestamp(entry['timestamp']).strftime('%H:%M')
            print(f"[{timestamp}] [{entry['type']}] {entry['summary']}")

            if args.verbose and 'content' in entry:
                print(f"    {entry['content'][:200]}")
                print()

    def handle_stats(self, args):
        stats = self.stats.get_stats()

        print("\n📊 Context Manager Statistics\n")
        print(f"Backend:   {stats.get('backend', 'unknown').upper()}")
        print(f"Projects:  {stats['projects']}")
        print(f"Actions:   {stats['actions']}")
        print(f"Sessions:  {stats['sessions']}")
        print(f"Types:     {stats['types']}")

        if stats.get('total_tokens') and stats['total_tokens'] is not None:
            print(f"Tokens:    {stats['total_tokens']:,}")

        db_size_mb = stats['db_size'] / (1024 * 1024)
        print(f"DB Size:   {db_size_mb:.2f} MB")
        print()

        fs = self.freshness.event_stats(days=30)
        if fs.get("available"):
            k = fs["kinds"]
            print(f"🔎 Freshness (last 30 days, close_check={fs['close_check']}, recorded since {fs['since'] or '-'})")
            print(f"   Saves refused (enforce):   {k.get('refused', 0)}")
            print(f"   Saves warned (warn):       {k.get('warned', 0)}")
            print(f"   Related open items listed: {k.get('soft_hint', 0)}")
            print(f"   Items closed / renamed:    {k.get('closed', 0)} / {k.get('renamed', 0)}   (closes=none: {k.get('closes_none', 0)})")
            print(f"   Entries superseded:        {k.get('superseded', 0)}")
            print(f"   Read hints shown:          newer {k.get('hint_newer', 0)}, superseded {k.get('hint_superseded', 0)}, live status {k.get('hint_status', 0)}, note lines {k.get('hint_note_line', 0)}")
            print()

    def handle_tool_stats(self, args):
        """Handle tool-stats command for MCP tool usage analytics"""
        days = getattr(args, 'days', 30)
        export_format = getattr(args, 'export', None)

        stats = self.stats.get_mcp_tool_stats(days=days, export_format=export_format)

        # If export format is specified, print the export data
        if export_format:
            print(stats)
            return

        # Otherwise, pretty-print the stats
        print(f"\n📊 MCP Tool Usage Stats (Last {stats['time_range_days']} Days)\n")
        print(f"Total Calls:   {stats['total_calls']}")
        print(f"Unique Tools:  {stats['unique_tools']}")
        print()

        if stats['tools']:
            print("🔥 Tool Usage:")
            print(f"{'Tool Name':<30} {'Calls':<8} {'Avg Duration':<15} {'Avg Size':<12} {'Success %':<10}")
            print("-" * 85)
            for tool in stats['tools']:
                print(f"{tool['tool_name']:<30} {tool['calls']:<8} {tool['avg_duration_ms']:<15.2f} {tool['avg_response_kb']:<12.2f} {tool['success_rate']:<10.1f}")

        if stats['unused_tools']:
            print(f"\n❌ Unused Tools ({len(stats['unused_tools'])}):")
            for tool in stats['unused_tools']:
                print(f"  • {tool}")

            # Optimization suggestion
            token_savings = len(stats['unused_tools']) * 600  # Rough estimate
            print(f"\n💡 Optimization Tip:")
            print(f"   Remove {len(stats['unused_tools'])} unused tools to save ~{token_savings:,} tokens per session")

        print()

    def handle_search(self, args):
        from datetime import datetime

        # Handle --date shorthand
        date_from = args.date_from or args.date
        date_to = args.date_to or args.date

        # Handle --all flag
        project = None if args.all else (args.project or 'current')

        results = self.search.search(
            args.query,
            type_filter=args.type,
            limit=args.limit,
            days_back=args.days,
            project=project,
            date_from=date_from,
            date_to=date_to,
            order=args.order,
        )

        try:
            from ..features.notes import NotesManager
            notes = NotesManager(self.db).match_notes(args.query, project_name=project, limit=3)
        except Exception:
            notes = []

        if not results:
            print("No results found")
            for n in notes:
                print(f"   📝 note #{n['id']}: {one_line(n['title'], 150)} ({n['cov']}/{n['terms']} words)")
            return

        print(f"\n🔍 Found: {len(results)} entries\n")
        hints = self.freshness.annotate([e['id'] for e in results])
        self.freshness.log_hints(hints, "cm search")

        for entry in results:
            timestamp = datetime.fromtimestamp(entry['timestamp']).strftime('%Y-%m-%d %H:%M')
            print(f"#{entry['id']} | {timestamp} | [{entry['type']}] {entry['project']}")
            print(f"   {entry['snippet']}")
            for line in hints.get(entry['id'], []):
                print(f"   {line}")
            print()
        if notes:
            print("📝 Notes sharing the distinctive words (open them with the MCP tool note_show or in the GUI):")
            for n in notes:
                print(f"   note #{n['id']}: {one_line(n['title'], 150)} ({n['cov']}/{n['terms']} words)")
            print()

    def handle_smart_search(self, args):
        """Handle smart-search command - Universal search across all content types"""
        from ..features.smart_search import SmartSearchManager

        # Initialize SmartSearchManager
        smart_search = SmartSearchManager(
            database=self.db,
            ai_instruction_manager=self.ai_instructions,
            snippet_manager=self.snippets,
            search_manager=self.search
        )

        # Perform search
        results = smart_search.search(
            query=args.query,
            limit_per_type=args.per_type,
            total_limit=args.limit,
            include_types=args.types
        )

        counts = results['counts']

        if counts['total'] == 0:
            print("No results found")
            return

        # Show summary
        print(f"\n🔍 Universal Search: '{args.query}'")
        print(f"{'=' * 60}")
        print(f"📊 Results: {counts['instructions']} instructions, {counts['snippets']} snippets, {counts['actions']} actions")
        print(f"🎯 Top {counts['ranked_total']} ranked results:\n")

        # Display ranked results
        for i, result in enumerate(results['ranked_all'], 1):
            content_type = result['content_type']
            score = result['final_score']

            # Type icon
            type_icons = {
                'instruction': '📜',
                'snippet': '💾',
                'action': '📊'
            }
            icon = type_icons.get(content_type, '📄')

            # Display based on content type
            if content_type == 'instruction':
                priority_icon = {"must": "🔴", "should": "🟡", "nice": "🟢"}.get(result.get('priority'), "⚪")
                cat = f"[{result.get('category')}]" if result.get('category') else ""
                print(f"{i}. {icon} {priority_icon} Instruction #{result['id']} {cat} (score: {score:.1f})")
                print(f"   {result.get('instruction', '')[:100]}")

            elif content_type == 'snippet':
                print(f"{i}. {icon} Snippet: {result.get('name')} ({result.get('file_type', 'unknown')}) (score: {score:.1f})")
                print(f"   {result.get('description', 'No description')[:100]}")

            elif content_type == 'action':
                print(f"{i}. {icon} Action #{result['id']} [{result.get('type')}] (score: {score:.1f})")
                print(f"   {result.get('summary', result.get('snippet', ''))[:100]}")

            print()

    def handle_show(self, args):
        from datetime import datetime

        entry = self.actions.get_entry(args.entry_id)

        if not entry:
            print(f"❌ Entry #{args.entry_id} not found")
            return

        print(f"\n📋 Entry #{entry['id']}")
        print(f"{'=' * 50}")
        print(f"📅 Date:     {entry['created_at']}")
        print(f"📁 Project:  {entry['project']}")
        print(f"🏷️  Type:     [{entry['type']}]")
        print(f"📊 Session:  {entry['session_id']}")
        print(f"📝 Summary:  {entry['summary']}")
        for line in self.freshness.annotate([entry['id']], per_anchor=3).get(entry['id'], []):
            print(f"   {line}")
        older = self.freshness.supersedes_of(entry['id'])
        if older:
            print("   supersedes: " + ", ".join(f"#{o['id']}" for o in older[:8]))

        if entry['content']:
            print(f"\n💬 Full content:")
            print(f"{'─' * 50}")
            print(entry['content'])
            print(f"{'─' * 50}")

        print()

    def handle_projects(self, args):
        from datetime import datetime

        projects = self.search.list_projects()

        if not projects:
            print("No projects found")
            return

        print("\n📁 Projects:\n")

        for proj in projects:
            if proj['last_activity']:
                last_activity = datetime.fromtimestamp(proj['last_activity']).strftime('%Y-%m-%d')
            else:
                last_activity = "never"
            print(f"{proj['name']:30} | {proj['action_count']:4} actions | last: {last_activity}")

        print()

    def handle_vacuum(self, args):
        print("🧹 Optimizing database...")
        self.stats.vacuum()
        print("✅ Database optimized!")

    def handle_cleanup(self, args):
        if args.stats:
            stats = self.cleanup.get_file_tracking_stats()
            print("\n📊 File Tracking Statistics:\n")
            print(f"  Total indexed entries:     {stats['total']}")
            print(f"  With file tracking:        {stats['tracked']} ({stats['tracked_pct']:.1f}%)")
            print(f"  With hash:                 {stats['hashed']} ({stats['hashed_pct']:.1f}%)")
            print(f"  Orphaned (file deleted):   {stats['orphaned']}")
            print(f"  Legacy (no tracking):      {stats['legacy']}\n")
            return

        if args.legacy:
            entries = self.cleanup.find_legacy_entries()
            if not entries:
                print("✅ No legacy entries found - all indexed content has file tracking!")
                return

            print(f"\n📜 {len(entries)} Legacy Entries (without file tracking):\n")
            for entry in entries[:20]:
                print(f"  [{entry['id']}] {entry['action_type']}: {entry['summary'][:60]}...")

            if len(entries) > 20:
                print(f"\n  ... and {len(entries) - 20} more")
            print()
            return

        if args.orphaned:
            entries = self.cleanup.find_orphaned_entries()
            if not entries:
                print("✅ No orphaned entries found - all files still exist!")
                return

            print(f"\n🗑️  {len(entries)} Orphaned Entries (files deleted):\n")
            for entry in entries:
                print(f"  [{entry['id']}] {entry['project']}/{entry['action_type']}: {Path(entry['source_file']).name}")

            if not args.force:
                response = input(f"\n❓ Delete these {len(entries)} orphaned entries? (y/n): ")
                if response.lower() != 'y':
                    print("❌ Cancelled")
                    return

            deleted = self.cleanup.delete_entries([e['id'] for e in entries])
            print(f"✅ {deleted} orphaned entries deleted")
            print("\n💡 Run 'cm vacuum' to reclaim disk space")
            return

        if args.normalize_sessions:
            updated = self.cleanup.normalize_cross_project_sessions()
            if updated == 0:
                print("✅ No cross-project sessions detected")
            else:
                print(f"✅ Normalized {updated} session entries across projects")
            return

        if args.sessions:
            sessions = self.cleanup.find_cross_project_sessions()
            if not sessions:
                print("✅ No sessions spanning multiple projects found")
                return

            print(f"\n🧭 {len(sessions)} sessions span multiple projects:\n")
            for session in sessions[:20]:
                projects = ', '.join(session['projects'])
                print(
                    f"  Session {session['session_id']} → {projects} "
                    f"({session['action_count']} actions)"
                )

            if len(sessions) > 20:
                print(f"\n  ... and {len(sessions) - 20} more")
            print("\n💡 Run 'cm cleanup --normalize-sessions' to separate them per project")
            return

        # If no specific flag, show stats
        print("Usage: cm cleanup [--stats|--orphaned|--legacy|--sessions|--normalize-sessions]")
        print("  --stats                 Show file tracking statistics")
        print("  --orphaned              Remove entries whose files were deleted")
        print("  --legacy                List entries without file tracking")
        print("  --sessions              List sessions spanning multiple projects")
        print("  --normalize-sessions    Assign project-specific session IDs")

    # ==================== SNIPPET COMMANDS ====================

    def handle_snippet_add(self, args):
        """Handle snippet-add command"""
        try:
            snippet_id = self.snippets.add(
                args.file_path,
                name=args.name,
                description=args.desc,
                tags=args.tags,
                store_content=args.store
            )
            print(f"✅ Snippet saved (ID: {snippet_id})")
        except FileNotFoundError as e:
            print(f"❌ {e}")
            sys.exit(1)
        except ValueError as e:  # FileGuardError: secret / hidden / binary / too large
            print(f"❌ Snippet not added: {e}")
            sys.exit(1)

    def handle_snippet_search(self, args):
        """Handle snippet-search command"""
        results = self.snippets.search(
            query=args.query,
            file_type=args.type,
            tags=args.tags,
            limit=args.limit
        )

        if not results:
            print("No snippets found")
            return

        print(f"\n📦 Found: {len(results)} snippets\n")

        for snippet in results:
            tags_str = ', '.join(snippet['tags']) if snippet['tags'] else ''
            print(f"[{snippet['file_type']}] {snippet['name']}")
            if snippet['description']:
                print(f"    {snippet['description']}")
            if tags_str:
                print(f"    Tags: {tags_str}")
            print(f"    {snippet['line_count']} lines | {snippet['usage_count']} uses")
            print()

    def handle_snippet_show(self, args):
        """Handle snippet-show command"""
        from datetime import datetime

        snippet = self.snippets.get(args.name, full_content=args.cat)

        if not snippet:
            print(f"❌ Snippet '{args.name}' not found")
            return

        print(f"\n📦 Snippet: {snippet['name']}\n")
        print(f"Type:        {snippet['file_type']}")
        print(f"Path:        {snippet['file_path']}")

        if snippet['description']:
            print(f"Description: {snippet['description']}")

        if snippet['tags']:
            print(f"Tags:        {', '.join(snippet['tags'])}")

        print(f"Size:        {snippet['file_size']} bytes, {snippet['line_count']} lines")
        print(f"Usage:       {snippet['usage_count']} times")

        if snippet.get('last_used'):
            last_used = datetime.fromtimestamp(snippet['last_used']).strftime('%Y-%m-%d %H:%M')
            print(f"Last used:   {last_used}")

        if snippet.get('key_sections'):
            print(f"\nKey sections:")
            for name, line in snippet['key_sections'].items():
                print(f"  {name:30} {line}")

        if args.cat and snippet.get('content'):
            print(f"\n{'='*60}\n")
            print(snippet['content'])
            print(f"\n{'='*60}\n")

    def handle_snippet_list(self, args):
        """Handle snippet-list command"""
        snippets = self.snippets.list_all()

        if not snippets:
            print("No snippets found")
            return

        print(f"\n📦 {len(snippets)} snippets:\n")

        for snippet in snippets:
            print(f"[{snippet['file_type']:12}] {snippet['name']:30} ({snippet['line_count']} lines)")

        print()

    def handle_snippet_delete(self, args):
        """Handle snippet-delete command"""
        if not args.force:
            snippet = self.snippets.get(args.name)
            if snippet:
                print(f"Snippet: {snippet['name']} ({snippet['file_type']}, {snippet['line_count']} lines)")
                response = input("Really delete? (y/n): ")
                if response.lower() != 'y':
                    print("❌ Cancelled")
                    return

        if self.snippets.delete(args.name):
            print(f"✅ Snippet '{args.name}' deleted")
        else:
            print(f"❌ Snippet '{args.name}' not found")

    # ==================== PINNED COMMANDS ====================

    def handle_pinned(self, args):
        """Handle pinned command - read-only listing of GUI-curated items."""
        import json
        project = getattr(args, 'project', None)

        if getattr(args, 'json', False):
            items = self.pinned.list(project=project)
            print(json.dumps(items, indent=2, default=str))
            return

        output = self.pinned.export_markdown(project=project)
        print(output)

    # ==================== DELETE COMMANDS ====================

    def handle_delete(self, args):
        if not args.force:
            response = input(f"Really delete entry #{args.id}? (y/N) ")
            if response.lower() != 'y':
                print("Cancelled")
                return

        if self.actions.delete_entry(args.id):
            print("✅ Entry deleted")
        else:
            print(f"❌ Entry #{args.id} not found")

    def handle_project_delete(self, args):
        """Handle project-delete command"""
        if not args.force:
            response = input(f"Delete project '{args.name}' with ALL data? (y/N) ")
            if response.lower() != 'y':
                print("Cancelled")
                return

        result = self.actions.delete_project(args.name)

        if not result:
            print(f"❌ Project '{args.name}' not found")
        else:
            print("✅ Project deleted")

    def handle_related(self, args):
        related = self.actions.get_related_entries(args.id, args.limit)

        if not related:
            print(f"No related entries found for #{args.id}")
            return

        print(f"\n🔗 Related entries for #{args.id}:\n")

        for entry in related:
            similarity = f"{entry['similarity_score']:.0%}"
            print(f"#{entry['target_id']} ({similarity}) - {entry['relation_type']}")
            if 'content' in entry:
                print(f"   {entry['content'][:100]}")
            print()

    # ==================== GIT COMMANDS ====================

    def handle_git_init(self, args):
        """Handle git-init command"""
        if not self.git_integration:
            print("❌ GitIntegration not available")
            return

        try:
            if args.global_template:
                print("🔧 Installing Git hook into the global git template...")
                self.git_integration.setup_global_template()
            else:
                if self.git_integration.install_hook(force=args.force):
                    print("✅ Git hook installed!")
                else:
                    print("❌ Installation failed")
        except Exception as e:
            print(f"❌ Error: {e}")

    def handle_git_info(self, args):
        """Handle git-info command"""
        if not self.git_integration:
            print("❌ GitIntegration not available")
            return

        info = self.git_integration.get_git_info()

        if not info:
            print("❌ No Git repository found")
            return

        print(f"\n📚 Git Repository Info:\n")
        print(f"Branch:       {info['branch']}")
        print(f"Last Commit:  {info['last_commit']}")
        print(f"Repo Name:    {info['repo_name']}")
        print(f"Has Changes:  {'Yes' if info['has_changes'] else 'No'}")
        print()

    def handle_commit_info(self, args):
        """Handle commit-info command"""
        cursor = self.db.conn.cursor()

        if args.last:
            cursor.execute("""
                SELECT a.id, a.summary, a.metadata, a.timestamp
                FROM actions a
                JOIN action_types at ON a.type_id = at.id
                WHERE at.name = 'commit'
                ORDER BY a.timestamp DESC
                LIMIT ?
            """, (args.last,))

            commits = cursor.fetchall()
            if not commits:
                print("No commits found")
                return

            print(f"\n📚 Last {len(commits)} commits:\n")
            for commit in commits:
                metadata = json.loads(commit['metadata']) if commit['metadata'] else {}
                commit_hash = metadata.get('commit_hash', 'unknown')[:8]
                timestamp = datetime.fromtimestamp(commit['timestamp']).strftime('%Y-%m-%d %H:%M')
                message = commit['summary'].replace('Git commit: ', '')
                print(f"{commit_hash} - {timestamp}")
                print(f"  {message}\n")
            return

        if args.hash:
            cursor.execute("""
                SELECT a.id, a.summary, a.metadata, a.timestamp
                FROM actions a
                JOIN action_types at ON a.type_id = at.id
                WHERE at.name = 'commit'
                    AND json_extract(a.metadata, '$.commit_hash') LIKE ?
                ORDER BY a.timestamp DESC
                LIMIT 1
            """, (f"{args.hash}%",))
        elif args.id:
            cursor.execute("""
                SELECT a.id, a.summary, a.metadata, a.timestamp
                FROM actions a
                JOIN action_types at ON a.type_id = at.id
                WHERE a.id = ? AND at.name = 'commit'
            """, (args.id,))
        else:
            print("❌ Please specify --hash, --last or ID")
            return

        commit = cursor.fetchone()
        if not commit:
            print("❌ Commit not found")
            return

        metadata = json.loads(commit['metadata']) if commit['metadata'] else {}

        print(f"\n📚 Commit Details:\n")
        print(f"Entry ID:     #{commit['id']}")
        print(f"Hash:         {metadata.get('commit_hash', 'unknown')}")
        print(f"Branch:       {metadata.get('branch', 'unknown')}")
        print(f"Author:       {metadata.get('author', 'unknown')}")
        print(f"Timestamp:    {metadata.get('timestamp', 'unknown')}")
        print(f"\nMessage:      {commit['summary'].replace('Git commit: ', '')}")

        if metadata.get('message_body'):
            print(f"\nBody:\n{metadata['message_body']}\n")

        if metadata.get('files_changed'):
            files = metadata['files_changed'].split()
            print(f"Files changed: {len(files)}")
            for f in files[:10]:
                print(f"  - {f}")
            if len(files) > 10:
                print(f"  ... and {len(files) - 10} more")

        if metadata.get('stats'):
            print(f"\nStats: {metadata['stats']}")

        print()

    # ==================== AI COMMANDS ====================

    def handle_ai_prompt(self, args):
        """Handle ai-prompt command"""
        try:
            from ..features.ai_prompt import AIPromptManager

            # Initialize with proper dependency injection
            ai_prompt = AIPromptManager(
                search_manager=self.search,
                session_manager=SessionManager(self.db),
                snippet_manager=self.snippets,
                ai_instruction_manager=self.ai_instructions,
                git_integration=self.git_integration
            )

            if args.quick:
                prompt = ai_prompt.generate_quick_start(project=args.project)
            else:
                prompt = ai_prompt.generate_session_prompt(
                    project=args.project,
                    verbose=args.verbose,
                    smart=args.smart if hasattr(args, 'smart') else False,
                    hours=args.hours if hasattr(args, 'hours') else 24
                )

            print(prompt)
        except ImportError as e:
            print(f"❌ AIPromptManager not available: {e}")
        except Exception as e:
            import traceback
            print(f"❌ Error: {e}")
            traceback.print_exc()

    def handle_ai_instruction(self, args):
        """Handle ai-instruction command"""
        if args.show:
            instructions = self.ai_instructions.get(scope='all', project=args.project)
            inst = next((i for i in instructions if i['id'] == args.show), None)

            if not inst:
                print(f"❌ Instruction #{args.show} not found")
                return

            scope_icon = {'global': '🌍', 'project': '📁', 'session': '⏱️'}.get(inst['scope'], '')
            priority_icon = {'must': '🔴', 'should': '🟡', 'nice': '🟢'}.get(inst['priority'], '')
            status = "✅ Active" if inst['active'] else "❌ Inactive"

            print(f"\n🤖 AI Instruction #{inst['id']}\n")
            print(f"Status:     {status}")
            print(f"Scope:      {scope_icon} {inst['scope']}")
            print(f"Priority:   {priority_icon} {inst['priority']}")
            print(f"Category:   {inst['category'] or 'general'}")
            print(f"\nInstruction:\n{inst['instruction']}\n")

            if inst.get('rationale'):
                print(f"Rationale:\n{inst['rationale']}\n")

            if inst.get('examples'):
                import json
                try:
                    examples = json.loads(inst['examples'])
                    if examples.get('good'):
                        print(f"✅ Good Example: {examples['good']}")
                    if examples.get('bad'):
                        print(f"❌ Bad Example: {examples['bad']}")
                    print()
                except Exception:
                    pass

        elif args.list:
            instructions = self.ai_instructions.get(scope='all', project=args.project)

            if not instructions:
                print("No instructions found")
                return

            print(f"\n🤖 AI Instructions ({len(instructions)}):\n")

            for inst in instructions:
                scope_icon = {'global': '🌍', 'project': '📁', 'session': '⏱️'}.get(inst['scope'], '')
                priority_icon = {'must': '🔴', 'should': '🟡', 'nice': '🟢'}.get(inst['priority'], '')

                status = "✅" if inst['active'] else "❌"
                print(f"{status} #{inst['id']} {scope_icon} {priority_icon} [{inst['category'] or 'general'}]")
                print(f"   {inst['instruction'][:80]}")
                print()

        elif args.delete is not None:
            instruction = self.ai_instructions.get_by_id(args.delete)

            if not instruction:
                print(f"❌ Instruction #{args.delete} not found")
                return

            if not args.force:
                preview = instruction['instruction'][:80]
                try:
                    confirm = input(
                        f"⚠️  Really delete instruction #{args.delete}?\n   {preview}\n   Confirm with 'y': "
                    )
                except EOFError:
                    print("❌ Deletion cancelled (no input possible)")
                    return

                if confirm.lower() not in ('y', 'yes', 'j', 'ja'):
                    print("🚫 Deletion cancelled")
                    return

            if self.ai_instructions.delete(args.delete):
                print(f"🗑️  Instruction #{args.delete} deleted")
            else:
                print(f"❌ Deletion of instruction #{args.delete} failed")

        elif args.search:
            # Use advanced search with filters
            results = self.ai_instructions.search_filtered(
                query=args.search,
                category=getattr(args, 'search_category', None),
                priority=getattr(args, 'search_priority', None),
                scope=getattr(args, 'search_scope', None),
                project=args.project
            )

            if not results:
                print("No instructions found")
                return

            # Show applied filters
            filters = []
            if args.search:
                filters.append(f"query='{args.search}'")
            if getattr(args, 'search_category', None):
                filters.append(f"category={args.search_category}")
            if getattr(args, 'search_priority', None):
                filters.append(f"priority={args.search_priority}")
            if getattr(args, 'search_scope', None):
                filters.append(f"scope={args.search_scope}")

            filter_str = " | ".join(filters) if filters else "all"
            print(f"\n🔍 Found: {len(results)} instructions ({filter_str})\n")

            for inst in results:
                # Show category and scope
                cat = f"[{inst.get('category', 'N/A')}]" if inst.get('category') else ""
                scope_icon = {'global': '🌍', 'project': '📁', 'session': '⏱️'}.get(inst['scope'], '')

                print(f"#{inst['id']} {scope_icon} [{inst['priority']}] {cat} {inst['instruction'][:80]}")
                if 'snippet' in inst:
                    print(f"   {inst['snippet']}")
                print()

        elif args.toggle is not None:
            new_status = self.ai_instructions.toggle(args.toggle)
            status_str = "enabled" if new_status else "disabled"
            print(f"✅ Instruction #{args.toggle} {status_str}")

        elif args.instruction:
            examples = {}
            if args.example_good:
                examples['good'] = args.example_good
            if args.example_bad:
                examples['bad'] = args.example_bad

            inst_id = self.ai_instructions.save(
                args.instruction,
                scope=args.scope,
                priority=args.priority,
                category=args.category,
                rationale=args.rationale,
                examples=examples if examples else None,
                project=args.project
            )

            print(f"✅ Instruction saved (ID: {inst_id})")

        else:
            print("❌ No action specified (--list, --search, --delete, --toggle or instruction)")

    def handle_ai_instruction_update(self, args):
        """Handle ai-instruction-update command"""
        if args.toggle:
            new_status = self.ai_instructions.toggle(args.id)
            status_text = "enabled" if new_status else "disabled"
            print(f"✅ Instruction #{args.id} {status_text}")
        else:
            update_kwargs = {}

            if args.scope is not None:
                update_kwargs['scope'] = args.scope
            if args.priority is not None:
                update_kwargs['priority'] = args.priority
            if args.category is not None:
                update_kwargs['category'] = args.category
            if args.instruction is not None:
                update_kwargs['instruction'] = args.instruction
            if args.rationale is not None:
                update_kwargs['rationale'] = args.rationale
            if args.clear_rationale:
                update_kwargs['clear_rationale'] = True

            examples_payload = None

            if args.example_good is not None or args.example_bad is not None:
                instruction = self.ai_instructions.get_by_id(args.id)

                if not instruction:
                    print(f"❌ Instruction #{args.id} not found")
                    return

                current_examples = {}
                if instruction.get('examples'):
                    try:
                        current_examples = json.loads(instruction['examples']) or {}
                    except Exception:
                        current_examples = {}

                if args.example_good is not None:
                    if args.example_good == "":
                        current_examples.pop('good', None)
                    else:
                        current_examples['good'] = args.example_good

                if args.example_bad is not None:
                    if args.example_bad == "":
                        current_examples.pop('bad', None)
                    else:
                        current_examples['bad'] = args.example_bad

                examples_payload = current_examples if current_examples else None

            if examples_payload is not None:
                update_kwargs['examples'] = examples_payload

            if args.clear_examples:
                update_kwargs['clear_examples'] = True

            if not update_kwargs:
                print("❌ No updates specified")
                return

            if self.ai_instructions.update(args.id, **update_kwargs):
                print(f"✅ Instruction #{args.id} updated")
            else:
                print(f"❌ Update failed")

    # ==================== TODO COMMANDS ====================

    def handle_todo(self, args):
        """Handle todo command with subcommands"""
        if not args.todo_command:
            print("❌ No TODO subcommand specified")
            print("Available commands: add, list, done, start, reopen, cancel, delete, show, stats, stale, suggest")
            return

        todo_handlers = {
            'add': self.handle_todo_add,
            'list': self.handle_todo_list,
            'done': self.handle_todo_done,
            'start': self.handle_todo_start,
            'reopen': self.handle_todo_reopen,
            'cancel': self.handle_todo_cancel,
            'delete': self.handle_todo_delete,
            'show': self.handle_todo_show,
            'stats': self.handle_todo_stats,
            'stale': self.handle_todo_stale,
            'suggest': self.handle_todo_suggest,
        }

        handler = todo_handlers.get(args.todo_command)
        if handler:
            handler(args)
        else:
            print(f"❌ Unknown TODO command: {args.todo_command}")

    def handle_todo_add(self, args):
        """Add new TODO"""
        try:
            todo_id = self.todos.add_todo(
                summary=args.summary,
                content=args.content,
                priority=args.priority,
                category=args.category,
                due_date=args.due,
                tags=args.tags,
                project_name=args.project,
                depends_on=args.depends,
                assigned_to=args.assign
            )
            print(f"✅ TODO created (ID: {todo_id})")

            # Show priority indicator
            priority_icons = {'high': '🔴', 'normal': '🟡', 'low': '🟢'}
            print(f"   {priority_icons.get(args.priority, '')} Priority: {args.priority}")

            if args.category:
                print(f"   📁 Category: {args.category}")
            if args.due:
                print(f"   📅 Due: {args.due}")
            if args.assign:
                print(f"   👤 Assigned: {args.assign}")

        except Exception as e:
            print(f"❌ Error: {e}")

    def handle_todo_list(self, args):
        """List TODOs with filters"""
        if args.all_projects:
            project_filter = None
        else:
            project_filter = args.project or Path.cwd().name

        todos = self.todos.list_todos(
            status=args.status,
            project_name=project_filter,
            priority=args.priority,
            category=args.category,
            assigned_to=args.assigned,
            include_done=args.all,
            limit=args.limit
        )

        if not todos:
            print("No TODOs found")
            return

        scope = "all projects" if args.all_projects else project_filter
        print(f"\n📋 TODOs ({len(todos)} entries | Project: {scope}):\n")

        priority_icons = {'high': '🔴', 'normal': '🟡', 'low': '🟢'}
        status_icons = {
            'open': '⭕',
            'in_progress': '🔄',
            'done': '✅',
            'cancelled': '❌'
        }

        for todo in todos:
            # Header line
            status_icon = status_icons.get(todo['status'], '')
            priority_icon = priority_icons.get(todo['priority'], '')

            print(f"{status_icon} #{todo['id']} {priority_icon} {todo['summary']}")

            # Details
            details = []
            if todo['category']:
                details.append(f"[{todo['category']}]")
            if todo['due_date']:
                details.append(f"📅 {todo['due_date']}")
            if todo['assigned_to']:
                details.append(f"👤 {todo['assigned_to']}")
            if todo['status'] == 'done' and todo['completed_at']:
                details.append(f"✓ {todo['completed_at']}")

            if details:
                print(f"   {' | '.join(details)}")

            # Content is optional (not in v_todos view)
            if todo.get('content') and todo['content'] != todo['summary']:
                print(f"   {todo['content'][:100]}...")

            print()

    def handle_todo_done(self, args):
        """Mark TODOs as done"""
        result = self.todos.mark_done(args.ids, force=args.force)

        if result['success']:
            print(f"✅ Erledigt: {', '.join(map(str, result['success']))}")

        if result['failed']:
            print("\n❌ Failed:")
            for fail in result['failed']:
                print(f"   #{fail['id']}: {fail['error']}")

    def handle_todo_start(self, args):
        """Mark TODO as in_progress"""
        try:
            self.todos.update_status(args.id, 'in_progress')
            print(f"🔄 TODO #{args.id} in progress")
        except Exception as e:
            print(f"❌ Error: {e}")

    def handle_todo_reopen(self, args):
        """Reopen completed TODOs"""
        result = self.todos.reopen(args.ids)

        if result['success']:
            print(f"⭕ Reopened: {', '.join(map(str, result['success']))}")

        if result['failed']:
            print("\n❌ Failed:")
            for fail in result['failed']:
                print(f"   #{fail['id']}: {fail['error']}")

    def handle_todo_cancel(self, args):
        """Cancel TODOs"""
        success = []
        failed = []

        for todo_id in args.ids:
            try:
                self.todos.update_status(todo_id, 'cancelled')
                success.append(todo_id)
            except Exception as e:
                failed.append({'id': todo_id, 'error': str(e)})

        if success:
            print(f"❌ Cancelled: {', '.join(map(str, success))}")

        if failed:
            print("\n❌ Failed:")
            for fail in failed:
                print(f"   #{fail['id']}: {fail['error']}")

    def handle_todo_delete(self, args):
        """Delete TODOs permanently"""
        if not args.force:
            print(f"⚠️  Permanently delete TODOs: {', '.join(map(str, args.ids))}")
            response = input("Really delete? (y/n): ")
            if response.lower() != 'y':
                print("Cancelled")
                return

        deleted = self.todos.delete_todos(args.ids)
        print(f"🗑️  {deleted} TODO(s) deleted")

    def handle_todo_show(self, args):
        """Show TODO details"""
        todos = self.todos.list_todos(limit=1)

        # Find the specific TODO
        todo = None
        for t in self.todos.list_todos(include_done=True, limit=1000):
            if t['id'] == args.id:
                todo = t
                break

        if not todo:
            print(f"❌ TODO #{args.id} not found")
            return

        # Display details
        print(f"\n📋 TODO #{todo['id']}")
        print("=" * 50)
        print(f"Summary:     {todo['summary']}")
        print(f"Status:      {todo['status']}")
        print(f"Priority:    {todo['priority']}")

        if todo.get('category'):
            print(f"Category:    {todo['category']}")
        if todo.get('project'):
            print(f"Project:     {todo['project']}")
        if todo.get('assigned_to'):
            print(f"Assigned to: {todo['assigned_to']}")
        if todo.get('due_date'):
            print(f"Due date:    {todo['due_date']}")
        if todo.get('tags'):
            print(f"Tags:        {', '.join(todo['tags'])}")
        if todo.get('depends_on'):
            print(f"Depends on:  {', '.join(map(str, todo['depends_on']))}")

        print(f"\nCreated:     {todo['created_at']}")
        if todo.get('completed_at'):
            print(f"Completed:   {todo['completed_at']}")
        if todo.get('reopened_count'):
            print(f"Reopened:    {todo['reopened_count']} times")

        if todo.get('content'):
            print(f"\n📝 Details:")
            print("-" * 50)
            print(todo['content'])

    def handle_todo_stats(self, args):
        """Show TODO statistics"""
        stats = self.todos.get_todo_stats(project_name=args.project)

        print("\n📊 TODO Statistics")
        print("=" * 40)
        print(f"Total: {stats['total']}")

        if stats['by_status']:
            print("\nBy status:")
            for status, count in stats['by_status'].items():
                print(f"  {status}: {count}")

        if stats['by_priority']:
            print("\nBy priority:")
            for priority, count in stats['by_priority'].items():
                print(f"  {priority}: {count}")

        if stats['overdue'] > 0:
            print(f"\n⚠️  Overdue: {stats['overdue']}")

    def handle_todo_stale(self, args):
        """Show stale TODOs"""
        stale = self.todos.get_stale_todos(days=args.days)

        if not stale:
            print(f"No TODOs older than {args.days} days")
            return

        print(f"\n⏰ Stale TODOs (>{args.days} days):\n")

        for todo in stale:
            print(f"#{todo['id']} ({todo['days_old']} days) - {todo['summary']}")
            if todo['category']:
                print(f"   [{todo['category']}]")
            print()

    def handle_todo_suggest(self, args):
        """Suggest TODOs based on context"""
        suggestions = self.todos.suggest_todos(
            project_name=args.project,
            limit=args.limit
        )

        if not suggestions:
            print("No TODO suggestions found")
            return

        print(f"\n💡 TODO Suggestions:\n")

        for i, suggestion in enumerate(suggestions, 1):
            print(f"{i}. {suggestion['summary']}")
            if suggestion.get('category'):
                print(f"   Category: {suggestion['category']}")
            if suggestion.get('priority'):
                print(f"   Priority: {suggestion['priority']}")
            print()

    # ========== TEST MANAGEMENT HANDLERS ==========

    def handle_test(self, args):
        """Main test command dispatcher"""
        test_command_map = {
            'suite-add': self.handle_test_suite_add,
            'suite-list': self.handle_test_suite_list,
            'suite-update': self.handle_test_suite_update,
            'case-add': self.handle_test_case_add,
            'case-list': self.handle_test_case_list,
            'case-update': self.handle_test_case_update,
            'exec': self.handle_test_exec,
            'run-suite': self.handle_test_run_suite,
            'approve': self.handle_test_approve,
            'history': self.handle_test_history,
            'stats': self.handle_test_stats,
            'failures': self.handle_test_failures,
            'flaky': self.handle_test_flaky,
            'coverage': self.handle_test_coverage,
        }

        if not args.test_command:
            print("❌ No test subcommand specified")
            print("Available: suite-add, suite-list, suite-update, case-add, case-list, case-update, exec, run-suite, history, stats, failures, flaky, coverage")
            sys.exit(1)

        handler = test_command_map.get(args.test_command)
        if not handler:
            print(f"❌ Unknown test command: {args.test_command}")
            sys.exit(1)

        handler(args)

    def handle_test_suite_add(self, args):
        """Create new test suite"""
        try:
            project = args.project or self.config.project_name
            suite_id = self.test_manager.create_test_suite(
                name=args.name,
                project_name=project,
                description=args.desc,
                tags=args.tags
            )
            print(f"✅ Test Suite created: ID {suite_id}")
            print(f"   Name: {args.name}")
            print(f"   Project: {project}")
        except ValueError as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def handle_test_suite_list(self, args):
        """List test suites"""
        suites = self.test_manager.list_test_suites(
            project_name=args.project,
            active_only=not args.all
        )

        if not suites:
            print("No test suites found")
            return

        print(f"\n📋 Test Suites ({len(suites)}):\n")
        for suite in suites:
            status = "✅" if suite['active'] else "⏸️"
            print(f"{status} ID {suite['id']}: {suite['name']}")
            print(f"   Project: {suite['project_name']}")
            print(f"   Tests: {suite['test_count']}")
            if suite['description']:
                print(f"   {suite['description'][:80]}...")
            print()

    def handle_test_suite_update(self, args):
        """Update test suite"""
        try:
            # Build update dict from provided args
            updates = {}
            if hasattr(args, 'name') and args.name:
                updates['name'] = args.name
            if hasattr(args, 'desc') and args.desc:
                updates['description'] = args.desc
            if hasattr(args, 'tags') and args.tags:
                updates['tags'] = args.tags

            if not updates:
                print("❌ No updates specified")
                print("Available options: --name, --desc, --tags")
                sys.exit(1)

            success = self.test_manager.update_test_suite(
                suite_id=args.suite_id,
                **updates
            )

            if success:
                print(f"✅ Test Suite {args.suite_id} updated")
                for key, value in updates.items():
                    print(f"   {key}: {value}")
            else:
                print(f"❌ No changes made")

        except ValueError as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def handle_test_case_add(self, args):
        """Add test case to suite"""
        try:
            test_id = self.test_manager.add_test_case(
                suite_id=args.suite_id,
                name=args.name,
                command=args.test_command_line,
                description=args.desc,
                working_directory=args.cwd,
                timeout=args.timeout,
                expected_exit_code=args.exit_code,
                tags=args.tags,
                priority=args.priority
            )
            print(f"✅ Test Case created: ID {test_id}")
            print(f"   Name: {args.name}")
            print(f"   Command: {args.test_command_line}")
            print(f"   Timeout: {args.timeout}s")
            print(f"   Expected Exit Code: {args.exit_code}")
        except (ValueError, ApprovalConflict, ApprovalKeyError) as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def handle_test_case_list(self, args):
        """List test cases"""
        tests = self.test_manager.list_test_cases(
            suite_id=args.suite,
            active_only=not args.all,
            priority=args.priority
        )

        if not tests:
            print("No test cases found")
            return

        print(f"\n🧪 Test Cases ({len(tests)}):\n")
        for test in tests:
            status = "✅" if test['active'] else "⏸️"
            priority_icon = {"critical": "🔴", "high": "🟠", "normal": "🟡", "low": "⚪"}.get(test['priority'], "⚪")
            print(f"{status} {priority_icon} ID {test['id']}: {test['name']}")
            print(f"   Suite: {test['suite_name']}")
            print(f"   Command: {test['command'][:60]}...")
            if test['working_directory']:
                print(f"   Working Dir: {test['working_directory']}")
            print(f"   Timeout: {test['timeout']}s | Expected Exit: {test['expected_exit_code']}")
            print()

    def handle_test_case_update(self, args):
        """Update test case"""
        try:
            # Build update dict from provided args
            updates = {}
            if hasattr(args, 'name') and args.name:
                updates['name'] = args.name
            if getattr(args, 'test_command_line', None):
                updates['command'] = args.test_command_line
            if hasattr(args, 'desc') and args.desc:
                updates['description'] = args.desc
            if hasattr(args, 'cwd') and args.cwd:
                updates['working_directory'] = args.cwd
            if hasattr(args, 'timeout') and args.timeout:
                updates['timeout'] = args.timeout
            if hasattr(args, 'exit_code') and args.exit_code is not None:
                updates['expected_exit_code'] = args.exit_code
            if hasattr(args, 'priority') and args.priority:
                updates['priority'] = args.priority
            if hasattr(args, 'tags') and args.tags:
                updates['tags'] = args.tags

            if not updates:
                print("❌ No updates specified")
                print("Available options: --name, --command, --desc, --cwd, --timeout, --exit-code, --priority, --tags")
                sys.exit(1)

            success = self.test_manager.update_test_case(
                test_case_id=args.test_case_id,
                **updates
            )

            if success:
                print(f"✅ Test Case {args.test_case_id} updated")
                if getattr(self.test_manager, "last_update_needs_approval", False):
                    print(f"⚠️  Not approved: the other field was not approved before. Review it: cm test approve {args.test_case_id}")
                for key, value in updates.items():
                    if key == 'command' and len(str(value)) > 60:
                        print(f"   {key}: {str(value)[:60]}...")
                    else:
                        print(f"   {key}: {value}")
            else:
                print(f"❌ No changes made")

        except (ValueError, ApprovalConflict, ApprovalKeyError) as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def _confirm_test_commands(self, states, assume_yes: bool) -> bool:
        """Show the commands about to run and ask (default: no).

        Commands approved on this machine may skip the prompt with --yes;
        unapproved ones (changed outside cm, created elsewhere) always need an
        interactive "y" and are then approved.
        """
        unapproved = [s for s in states if not s["approved"]]
        print("Commands to run (control characters shown escaped):")
        for s in states:
            mark = "" if s["approved"] else "   ⚠ NOT APPROVED on this machine (new, or changed outside cm)"
            cwd = f"  (in {visible(s['working_directory'])})" if s.get("working_directory") else ""
            print(f"  #{s['id']} {visible(s['name'])}: {visible(s['command'])}{cwd}{mark}")
        if assume_yes and not unapproved:
            return True
        if not sys.stdin.isatty():
            print("❌ Not confirmed: no terminal to ask. Approved commands run with --yes; "
                  "unapproved ones need: cm test approve <id>")
            return False
        answer = input("Run these commands? [y/N]: ").strip().lower()
        if answer != "y":
            print("❌ Cancelled")
            return False
        from ..features.test_approval import ApprovalConflict
        for s in unapproved:
            try:
                self.test_runner.approve_values(s)  # exactly what was shown
            except ApprovalConflict as e:
                print(f"❌ {e}")
                return False
        return True

    def handle_test_approve(self, args):
        """Review a test command and approve it for this machine"""
        try:
            state = self.test_runner.approval_state(args.test_case_id)
        except ValueError as e:
            print(f"❌ {e}")
            sys.exit(1)
        if state["approved"]:
            print(f"✅ Test case {state['id']} is already approved on this machine:\n  {visible(state['command'])}")
            return
        if self._confirm_test_commands([state], assume_yes=False):
            print(f"✅ Test case {state['id']} approved")
        else:
            sys.exit(1)

    def handle_test_exec(self, args):
        """Execute a test case"""
        # Parse environment variables
        env = {}
        if args.env:
            for env_var in args.env:
                if '=' in env_var:
                    key, value = env_var.split('=', 1)
                    env[key] = value

        try:
            state = self.test_runner.approval_state(args.test_case_id)
            if not self._confirm_test_commands([state], assume_yes=args.yes):
                sys.exit(1)
            print(f"🧪 Executing test case {args.test_case_id}...")
            result = self.test_runner.execute_test_case(
                test_case_id=args.test_case_id,
                environment=env if env else None,
                save_full_output=args.save_output,
                expected=state,
            )

            # Display result
            status_icon = {"passed": "✅", "failed": "❌", "timeout": "⏱️", "error": "🚨"}.get(result.status, "❓")
            print(f"\n{status_icon} Test {result.status.upper()}")
            print(f"Duration: {result.duration_ms}ms")
            print(f"Exit Code: {result.exit_code}")

            if result.stdout:
                print(f"\n📤 STDOUT:\n{result.stdout[:500]}")
            if result.stderr:
                print(f"\n📛 STDERR:\n{result.stderr[:500]}")
            if result.error_message:
                print(f"\n⚠️  Error: {result.error_message}")

        except ValueError as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def handle_test_run_suite(self, args):
        """Run all tests in a suite"""
        # Get test cases
        tests = self.test_manager.list_test_cases(
            suite_id=args.suite_id,
            active_only=True,
            priority=args.priority
        )

        if not tests:
            print("No active test cases found in this suite")
            return

        states = [self.test_runner.approval_state(t['id']) for t in tests]
        if not self._confirm_test_commands(states, assume_yes=args.yes):
            sys.exit(1)
        shown = {s['id']: s for s in states}

        print(f"🚀 Running {len(tests)} tests...")

        passed = 0
        failed = 0
        errors = 0

        for test in tests:
            print(f"\n🧪 {visible(test['name'])}...", end=" ", flush=True)

            try:
                result = self.test_runner.execute_test_case(test['id'], expected=shown[test['id']])

                if result.status == 'passed':
                    print("✅")
                    passed += 1
                elif result.status == 'failed':
                    print(f"❌ (exit {result.exit_code})")
                    failed += 1
                    if args.stop_on_fail:
                        print("\n⏸️  Stopping on failure")
                        break
                else:
                    print(f"🚨 {result.status}")
                    errors += 1
                    if args.stop_on_fail:
                        print("\n⏸️  Stopping on error")
                        break
            except Exception as e:
                print(f"🚨 {e}")
                errors += 1
                if args.stop_on_fail:
                    break

        # Summary
        print(f"\n{'='*50}")
        print(f"Results: ✅ {passed} | ❌ {failed} | 🚨 {errors}")
        success_rate = (passed / len(tests) * 100) if tests else 0
        print(f"Success Rate: {success_rate:.1f}%")

    def handle_test_history(self, args):
        """Show test execution history"""
        history = self.test_runner.get_test_history(
            test_case_id=args.test_case_id,
            limit=args.limit
        )

        if not history:
            print("No execution history found")
            return

        print(f"\n📊 Execution History (last {len(history)}):\n")
        for entry in history:
            status_icon = {"passed": "✅", "failed": "❌", "timeout": "⏱️", "error": "🚨"}.get(entry['status'], "❓")
            timestamp = datetime.fromtimestamp(entry['executed_at']).strftime('%Y-%m-%d %H:%M:%S')
            print(f"{status_icon} {timestamp} | {entry['duration_ms']}ms | Exit: {entry['exit_code']}")
            if entry['stderr_preview']:
                print(f"   stderr: {entry['stderr_preview'][:60]}...")

    def handle_test_stats(self, args):
        """Show test statistics"""
        if args.case:
            # Test case stats
            stats = self.test_reporter.get_test_case_stats(
                test_case_id=args.case,
                days=args.days
            )
            if not stats:
                print("Test Case not found")
                return

            print(f"\n📊 Test Case Statistics ({args.days} days):\n")
            print(f"Test: {stats['test_case']['name']}")
            print(f"Suite: {stats['test_case']['suite_name']}")
            print(f"\nRuns: {stats['statistics']['total_runs']}")
            print(f"Passed: {stats['statistics']['passed']}")
            print(f"Failed: {stats['statistics']['failed']}")
            print(f"Success Rate: {stats['success_rate']}%")
            if stats['statistics']['avg_duration']:
                print(f"\nDuration (ms):")
                print(f"  Avg: {stats['statistics']['avg_duration']:.0f}")
                print(f"  Min: {stats['statistics']['min_duration']}")
                print(f"  Max: {stats['statistics']['max_duration']}")

        elif args.suite:
            # Suite stats
            stats = self.test_reporter.get_suite_summary(args.suite)
            if not stats:
                print("Test Suite not found")
                return

            print(f"\n📊 Test Suite Statistics:\n")
            print(f"Suite: {stats['suite']['name']}")
            print(f"Project: {stats['suite']['project_name']}")
            print(f"\nTests:")
            print(f"  Total: {stats['test_counts']['total']}")
            print(f"  Active: {stats['test_counts']['active']}")
            print(f"  Critical: {stats['test_counts']['critical']}")
            print(f"\nExecutions:")
            print(f"  Total: {stats['execution_stats']['total_executions']}")
            print(f"  Passed: {stats['execution_stats']['passed']}")
            print(f"  Failed: {stats['execution_stats']['failed']}")
            print(f"  Success Rate: {stats['success_rate']}%")

        elif args.project:
            # Project coverage
            stats = self.test_reporter.get_project_coverage(args.project)
            print(f"\n📊 Project Coverage: {args.project}\n")
            print(f"Suites: {stats['suites']['total']} (active: {stats['suites']['active_suites']})")
            print(f"Tests: {stats['tests']['total_tests']} (critical: {stats['tests']['critical_tests']})")
            print(f"\nLast 7 days:")
            print(f"  Executions: {stats['executions_last_7_days']['total_executions']}")
            print(f"  Success Rate: {stats['success_rate_7_days']}%")
        else:
            # No parameters - show usage
            print("\n❌ Please specify a parameter:")
            print("  --case <id>      Test Case Statistics")
            print("  --suite <id>     Test Suite Statistics")
            print("  --project <name> Project Coverage")
            print("\nExample: cm test stats --project context-manager")

    def handle_test_failures(self, args):
        """Show recent test failures"""
        failures = self.test_reporter.get_recent_failures(
            project_name=args.project,
            limit=args.limit
        )

        if not failures:
            print("✅ No failures found!")
            return

        print(f"\n❌ Recent failures ({len(failures)}):\n")
        for failure in failures:
            timestamp = datetime.fromtimestamp(failure['executed_at']).strftime('%Y-%m-%d %H:%M:%S')
            print(f"❌ {timestamp} | {failure['project_name']}/{failure['suite_name']}")
            print(f"   Test: {failure['test_name']}")
            print(f"   Status: {failure['status']} | Exit: {failure['exit_code']}")
            if failure['stderr_preview']:
                print(f"   Error: {failure['stderr_preview'][:80]}...")
            print()

    def handle_test_flaky(self, args):
        """Identify flaky tests"""
        flaky = self.test_reporter.get_flaky_tests(
            project_name=args.project,
            min_runs=args.min_runs
        )

        if not flaky:
            print("✅ No flaky tests found!")
            return

        print(f"\n⚠️  Potentially flaky tests ({len(flaky)}):\n")
        for test in flaky:
            print(f"⚠️  {test['project_name']}/{test['suite_name']}/{test['test_name']}")
            print(f"   Runs: {test['total_runs']} | Passed: {test['passed']} | Failed: {test['failed']}")
            print(f"   Failure Rate: {test['failure_rate']*100:.1f}%")
            print()

    def handle_test_coverage(self, args):
        """Show test coverage"""
        coverage = self.test_reporter.get_project_coverage(args.project)

        print(f"\n📊 Test Coverage: {args.project}\n")
        print(f"Test Suites: {coverage['suites']['active_suites']}/{coverage['suites']['total_suites']}")
        print(f"Test Cases: {coverage['tests']['active_tests']}/{coverage['tests']['total_tests']}")
        print(f"Critical Tests: {coverage['tests']['critical_tests']}")

        if coverage['coverage_by_component']:
            print(f"\n📈 Coverage by Component:\n")
            for comp in coverage['coverage_by_component']:
                last_tested = datetime.fromtimestamp(comp['last_tested']).strftime('%Y-%m-%d') if comp['last_tested'] else 'Never'
                print(f"  {comp['component_name']}: {comp['coverage_percentage']:.1f}% ({comp['test_count']} tests)")
                print(f"    Last tested: {last_tested}")


    def handle_infra(self, args):
        """Infrastructure management handler"""
        if not args.infra_command:
            print("❌ No subcommand specified")
            print("Available: add-host, list-hosts, show-host, edit-host, delete-host,")
            print("            add-service, list-services, edit-service, delete-service")
            return

        # Dispatch to subcommand handlers
        handlers = {
            'add-host': self._infra_add_host,
            'list-hosts': self._infra_list_hosts,
            'show-host': self._infra_show_host,
            'edit-host': self._infra_edit_host,
            'delete-host': self._infra_delete_host,
            'add-service': self._infra_add_service,
            'list-services': self._infra_list_services,
            'edit-service': self._infra_edit_service,
            'delete-service': self._infra_delete_service,
        }

        handler = handlers.get(args.infra_command)
        if handler:
            handler(args)
        else:
            print(f"❌ Unknown subcommand: {args.infra_command}")

    def _infra_add_host(self, args):
        """Add SSH host"""
        try:
            host_id = self.infrastructure.add_host(
                hostname=args.hostname,
                ip=args.ip,
                port=args.port,
                user=args.user,
                identity_file=args.identity_file,
                location=args.location,
                provider=args.provider,
                server_type=args.server_type,
                scope=args.scope,
                project_name=args.project,
                tags=args.tags,
                comment=args.comment
            )
            print(f"✅ Host '{args.hostname}' added (ID: {host_id})")
        except Exception as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def _infra_list_hosts(self, args):
        """List SSH hosts"""
        hosts = self.infrastructure.list_hosts(
            scope=args.scope,
            location=args.location,
            project_name=args.project,
            tags=args.tags,
            minimal=args.minimal
        )

        if not hosts:
            print("📭 No hosts found")
            return

        print(f"\n🖥️  SSH Hosts ({len(hosts)})\n")

        if args.minimal:
            # Minimal table
            print(f"{'HOSTNAME':<20} {'LOCATION':<10} {'TYPE':<12} {'PROVIDER':<12} {'TAGS'}")
            print("=" * 80)
            for h in hosts:
                tags_str = ','.join(h.get('tags', [])) if h.get('tags') else ''
                print(f"{h['hostname']:<20} {h.get('location', ''):<10} "
                      f"{h.get('server_type', ''):<12} {h.get('provider', ''):<12} {tags_str}")
        else:
            # Full table
            for h in hosts:
                print(f"🔹 {h['hostname']}")
                if h.get('ip'):
                    print(f"   IP:       {h['ip']}:{h.get('port', 22)}")
                if h.get('user'):
                    print(f"   User:     {h['user']}")
                if h.get('location'):
                    print(f"   Location: {h['location']}")
                if h.get('provider'):
                    print(f"   Provider: {h['provider']} ({h.get('server_type', 'N/A')})")
                if h.get('scope'):
                    scope_info = h['scope']
                    if h.get('project_name'):
                        scope_info += f" ({h['project_name']})"
                    print(f"   Scope:    {scope_info}")
                if h.get('tags'):
                    print(f"   Tags:     {', '.join(h['tags'])}")
                print()

    def _infra_show_host(self, args):
        """Show host details"""
        host = self.infrastructure.show_host(args.hostname)

        if not host:
            print(f"❌ Host '{args.hostname}' not found")
            return

        print(f"\n🖥️  Host: {host['hostname']}\n")
        print("━" * 60)
        print(f"SSH Config: ssh {host['hostname']}  (use this for SSH access)")
        print(f"\nConnection Details (informational):")
        if host.get('ip'):
            print(f"  IP:            {host['ip']}:{host.get('port', 22)}")
        if host.get('user'):
            print(f"  User:          {host['user']}")
        if host.get('identity_file'):
            print(f"  Identity:      {host['identity_file']}")

        print(f"\nInfo:")
        print(f"  Location:      {host.get('location', 'N/A')}")
        if host.get('provider'):
            print(f"  Provider:      {host['provider']}")
        if host.get('server_type'):
            print(f"  Type:          {host['server_type']}")
        print(f"  Scope:         {host['scope']}")
        if host.get('project_name'):
            print(f"  Project:       {host['project_name']}")

        if host.get('tags'):
            print(f"\nTags: {', '.join(host['tags'])}")

        if host.get('comment'):
            print(f"\nComment: {host['comment']}")

        # Services
        if host.get('services'):
            print(f"\n📦 Services ({len(host['services'])})")
            print("─" * 60)
            for svc in host['services']:
                env = f"[{svc['env']}]" if svc.get('env') else ''
                print(f"  • {svc['service_name']} {env}")
                if svc.get('app_path'):
                    print(f"    Path: {svc['app_path']}")
                if svc.get('service_type'):
                    print(f"    Type: {svc['service_type']}")
                if svc.get('deploy_method'):
                    print(f"    Deploy: {svc['deploy_method']}")
        print()

    def _infra_edit_host(self, args):
        """Edit host"""
        updated = self.infrastructure.edit_host(
            hostname=args.hostname,
            ip=args.ip,
            port=args.port,
            user=args.user,
            identity_file=args.identity_file,
            location=args.location,
            provider=args.provider,
            server_type=args.server_type,
            tags=args.tags,
            comment=args.comment
        )

        if updated:
            print(f"✅ Host '{args.hostname}' updated")
        else:
            print(f"❌ Host '{args.hostname}' not found or no changes")

    def _infra_delete_host(self, args):
        """Delete host"""
        success, message = self.infrastructure.delete_host(args.hostname, args.force)
        if success:
            print(f"✅ {message}")
        else:
            print(f"❌ {message}")
            sys.exit(1)

    def _infra_add_service(self, args):
        """Add service"""
        try:
            service_id = self.infrastructure.add_service(
                hostname=args.hostname,
                service_name=args.service_name,
                env=args.env,
                app_path=args.path,
                service_type=args.type,
                deploy_method=args.deploy_method,
                health_url=args.health_url,
                scope=args.scope,
                project_name=args.project,
                tags=args.tags,
                comment=args.comment
            )
            print(f"✅ Service '{args.service_name}' on '{args.hostname}' added (ID: {service_id})")
        except Exception as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def _infra_list_services(self, args):
        """List services"""
        services = self.infrastructure.list_services(
            hostname=args.host,
            env=args.env,
            scope=args.scope,
            project_name=args.project
        )

        if not services:
            print("📭 No services found")
            return

        print(f"\n📦 Services ({len(services)})\n")
        print(f"{'SERVICE':<25} {'ENV':<10} {'HOST':<20} {'PATH':<30}")
        print("=" * 100)

        for svc in services:
            env_str = svc.get('env') or ''
            path_str = svc.get('app_path') or ''
            if len(path_str) > 28:
                path_str = '...' + path_str[-25:]

            print(f"{svc['service_name']:<25} {env_str:<10} {svc['hostname']:<20} {path_str:<30}")

    def _infra_edit_service(self, args):
        """Edit service"""
        try:
            # Get the args, handling both --path and --deploy-method
            app_path = getattr(args, 'path', None)
            service_type = getattr(args, 'type', None)
            deploy_method = getattr(args, 'deploy_method', None)

            updated = self.infrastructure.edit_service(
                hostname=args.hostname,
                service_name=args.service_name,
                env=getattr(args, 'env', None),
                app_path=app_path,
                service_type=service_type,
                deploy_method=deploy_method,
                health_url=getattr(args, 'health_url', None),
                tags=getattr(args, 'tags', None),
                comment=getattr(args, 'comment', None)
            )

            if updated:
                print(f"✅ Service '{args.service_name}' on host '{args.hostname}' updated")
            else:
                print(f"❌ Service '{args.service_name}' on host '{args.hostname}' not found or no changes")
                sys.exit(1)
        except Exception as e:
            print(f"❌ Error: {e}")
            sys.exit(1)

    def _infra_delete_service(self, args):
        """Delete service"""
        success, message = self.infrastructure.delete_service(args.hostname, args.service_name)
        if success:
            print(f"✅ {message}")
        else:
            print(f"❌ {message}")
            sys.exit(1)

    # ==================== NOW COMMANDS ====================

    BUCKET_ICONS = {
        'today': '🔥',
        'week':  '📅',
        'later': '📥',
        'done':  '✅',
    }

    def handle_now(self, args):
        """Handle 'now' command with subcommands."""
        if not getattr(args, 'now_command', None):
            print("❌ No 'now' subcommand specified")
            print("Available: add, list, show, move, edit, done, remove, reorder, settings")
            return

        sub_handlers = {
            'add': self._now_add,
            'list': self._now_list,
            'show': self._now_show,
            'move': self._now_move,
            'edit': self._now_edit,
            'done': self._now_done,
            'remove': self._now_remove,
            'reorder': self._now_reorder,
            'settings': self._now_settings,
        }
        handler = sub_handlers.get(args.now_command)
        if not handler:
            print(f"❌ Unknown 'now' command: {args.now_command}")
            return
        handler(args)

    def _now_add(self, args):
        try:
            if args.link_type and args.link_id is None:
                print("❌ --link-id is required when --link-type is set")
                return
            item_id = self.now.add_item(
                title=args.title,
                bucket=args.bucket,
                project_name=args.project,
                linked_type=args.link_type,
                linked_id=args.link_id,
                status_ref=args.status_ref,
            )
            link_info = f" -> {args.link_type}#{args.link_id}" if args.link_type else ""
            project_info = f" [{args.project}]" if args.project else ""
            print(f"✅ Now item #{item_id} added to '{args.bucket}'{project_info}{link_info}")
        except NowLimitExceeded as e:
            print(f"❌ Bucket '{e.bucket}' is full ({e.current}/{e.limit}).")
            print("   Demote or remove an item before adding another.")
        except ValueError as e:
            print(f"❌ {e}")

    def _now_list(self, args):
        data = self.now.list_items(
            bucket=args.bucket,
            project_name=args.project,
            include_done=args.all,
        )
        if args.json:
            print(json.dumps(data, indent=2, default=str))
            return

        items = data['items']
        counts = data['counts']
        limits = data['limits']
        activity = self.freshness.now_activity(items) if items else {}

        if not items:
            print("No Now items")
        else:
            current_bucket = None
            for item in items:
                if item['bucket'] != current_bucket:
                    current_bucket = item['bucket']
                    icon = self.BUCKET_ICONS.get(current_bucket, '•')
                    if current_bucket in limits:
                        print(f"\n{icon} {current_bucket.upper()} "
                              f"({counts[current_bucket]}/{limits[current_bucket]})")
                    else:
                        print(f"\n{icon} {current_bucket.upper()} ({counts[current_bucket]})")
                    print("-" * 50)

                link = item.get('linked')
                link_str = ""
                if link:
                    if link.get('exists') is False:
                        link_str = f"  ⚠ {link['type']}#{link['id']} (deleted)"
                    else:
                        status = link.get('status') or ""
                        status_str = f" [{status}]" if status else ""
                        link_str = f"  → {link['type']}#{link['id']}{status_str}"

                project_str = f" [{item['project']}]" if item.get('project') else ""
                print(f"  #{item['id']:>4} {item['title']}{project_str}{link_str}")
                latest = activity.get(item['id'])
                if latest and latest.get('newer_than_item') and item['bucket'] != 'done':
                    print(f"         ↳ newer entry #{latest['id']} ({latest['at']}) mentions this item "
                          f"- title/status may be outdated: {latest['summary'][:80]}")

        print()
        cap_summary = ", ".join(
            f"{b}={counts[b]}/{limits[b]}" if b in limits else f"{b}={counts[b]}"
            for b in ('today', 'week', 'later', 'done')
        )
        print(f"Capacity: {cap_summary}")

    def _now_show(self, args):
        item = self.now.get_item(args.id)
        if not item:
            print(f"❌ Now item #{args.id} not found")
            return
        item['latest_entry'] = self.freshness.now_activity([item]).get(item['id'])
        print(json.dumps(item, indent=2, default=str))

    def _now_move(self, args):
        try:
            result = self.now.move_item(args.id, args.bucket)
            if result.get('moved'):
                print(f"✅ Now item #{args.id}: {result['from']} -> {result['bucket']}")
            else:
                print(f"ℹ️  Now item #{args.id} already in '{args.bucket}'")
        except NowLimitExceeded as e:
            print(f"❌ Bucket '{e.bucket}' is full ({e.current}/{e.limit})")
        except ValueError as e:
            print(f"❌ {e}")

    def _now_edit(self, args):
        if args.title is None and args.status_ref is None:
            print("❌ Give a new title and/or --status-ref")
            return
        try:
            if args.title is not None:
                result = self.now.edit_title(args.id, args.title)
                print(f"✅ Now item #{args.id} renamed: {result['title']}")
            if args.status_ref is not None:
                result = self.now.set_status_ref(args.id, args.status_ref)
                print(f"✅ Now item #{args.id} status document: {result['status_ref'] or '(cleared)'}")
        except ValueError as e:
            print(f"❌ {e}")
            return
        for line in self.freshness.followups_for_now([args.id]):
            print(f"   keep in sync: {line}")

    def _now_done(self, args):
        try:
            self.now.mark_done(args.id)
            print(f"✅ Now item #{args.id} marked done")
        except ValueError as e:
            print(f"❌ {e}")
            return
        for line in self.freshness.followups_for_now([args.id]):
            print(f"   keep in sync: {line}")

    def _now_remove(self, args):
        try:
            self.now.remove_item(args.id)
            print(f"🗑️  Now item #{args.id} removed")
        except ValueError as e:
            print(f"❌ {e}")

    def _now_reorder(self, args):
        try:
            count = self.now.reorder_bucket(args.bucket, list(args.ids))
            print(f"✅ Reordered {count} items in '{args.bucket}'")
        except ValueError as e:
            print(f"❌ {e}")

    def _now_settings(self, args):
        any_update = (args.today is not None or args.week is not None
                      or args.later is not None)
        try:
            if any_update:
                settings = self.now.update_settings(
                    today=args.today, week=args.week, later=args.later
                )
                print(f"✅ WIP limits updated")
            else:
                settings = self.now.get_settings()
            for bucket in ('today', 'week', 'later'):
                print(f"  {bucket}: {settings[bucket]}")
        except ValueError as e:
            print(f"❌ {e}")


def dispatch_command(args, handlers: CommandHandlers):
    """
    Dispatch command to appropriate handler.

    Args:
        args: Parsed arguments
        handlers: CommandHandlers instance

    This is the main dispatcher that routes commands to handlers.
    """
    command_map = {
        'save': handlers.handle_save,
        'index': handlers.handle_index,
        'session': handlers.handle_session,
        'stats': handlers.handle_stats,
        'tool-stats': handlers.handle_tool_stats,
        'search': handlers.handle_search,
        'smart-search': handlers.handle_smart_search,
        'show': handlers.handle_show,
        'projects': handlers.handle_projects,
        'vacuum': handlers.handle_vacuum,
        'cleanup': handlers.handle_cleanup,
        'snippet-add': handlers.handle_snippet_add,
        'snippet-search': handlers.handle_snippet_search,
        'snippet-show': handlers.handle_snippet_show,
        'snippet-list': handlers.handle_snippet_list,
        'snippet-delete': handlers.handle_snippet_delete,
        'delete': handlers.handle_delete,
        'project-delete': handlers.handle_project_delete,
        'related': handlers.handle_related,
        'git-init': handlers.handle_git_init,
        'git-info': handlers.handle_git_info,
        'commit-info': handlers.handle_commit_info,
        'ai-prompt': handlers.handle_ai_prompt,
        'ai-instruction': handlers.handle_ai_instruction,
        'ai-instruction-update': handlers.handle_ai_instruction_update,
        'todo': handlers.handle_todo,
        'test': handlers.handle_test,
        'infra': handlers.handle_infra,
        'now': handlers.handle_now,
        'pinned': handlers.handle_pinned,
        'supersede': handlers.handle_supersede,
        'settings': handlers.handle_settings,
        'refs-sync': handlers.handle_refs_sync,
        'history': handlers.handle_history,
        'restore': handlers.handle_restore,
        'hooks': handlers.handle_hooks,
        'project-merge': handlers.handle_project_merge,
    }

    if not args.command:
        print("❌ No command specified")
        sys.exit(1)

    handler = command_map.get(args.command)
    if not handler:
        print(f"❌ Unknown command: {args.command}")
        sys.exit(1)

    handler(args)
