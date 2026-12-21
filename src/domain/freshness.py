"""
Freshness - make outdated entries visible at the moment they are read.

Context entries form an append-only log. When a later entry updates, closes
or contradicts an earlier one, a reader (usually an AI assistant) that finds
the earlier entry first has no way to notice - and acts on a stale state.
This module gives every read path the means to point at the newer state,
without relying on the writer having linked anything:

* **Reference index** - identifiers each entry mentions (``refs.py``),
  extracted in Python from the full content (long content is stored
  compressed and invisible to SQL). Kept in sync lazily.
* **Newer on the same topic** - for any entry, newer entries that share a
  distinctive identifier with it. Rarity is measured against the user's own
  data, so the same logic works for "R7", "TICKET-3311" or a commit hash.
* **Explicit supersedes** - ``entry Y supersedes entry X`` links set by the
  writer; always shown first.
* **Live status** - the current status of Now items / TODOs an entry mentions.
* **Close check** - when saving, open Now items / TODOs the new entry likely
  completes; configurable as off / warn / enforce (setting ``close_check``).

All public methods degrade gracefully: if the freshness tables are missing
(database not migrated yet) they return empty results instead of raising,
so read tools never break because of this layer.
"""

import hashlib
import logging
import random
import re
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..core.database import Database
from ..core.helpers import ContentCompressor
from ..core.helpers import one_line
from ..core.framing import masked_line
from .refs import EXTRACTOR_VERSION, extract_refs, significant_words

logger = logging.getLogger(__name__)

CLOSE_CHECK_MODES = ("off", "warn", "enforce")
# Without an explicit setting the check only warns - existing installations
# never get a save refused after an update (opt in to "enforce").
DEFAULT_CLOSE_CHECK = "warn"
# Entry types that usually report finished work and are therefore checked.
CLOSE_CHECK_TYPES = ("feature", "fix", "decision", "test", "command", "refactor")

# Minimum score for "newer on the same topic" (see _weight).
LINK_THRESHOLD = 2.0
# Near-duplicate threshold for the optional embedding signal (same project).
EMBEDDING_NEAR_DUP = 0.85

_SYNC_INTERVAL_SECONDS = 30
_SYNC_BATCH = 500
# Per read call: bounded, so the one-time backfill of a large existing
# database (~1.5 s per 1000 entries) never blocks a single tool call for long.
_SYNC_MAX_PER_CALL = 1500
# Advisory lock key: one client at a time runs the sync.
_SYNC_LOCK_KEY = 7_316_402_120


def _fmt_ts(epoch: Optional[int]) -> str:
    if not epoch:
        return "?"
    return datetime.fromtimestamp(int(epoch)).strftime("%Y-%m-%d %H:%M")


def _fmt_delta(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"+{max(1, seconds // 60)} min"
    if seconds < 86400 * 2:
        return f"+{seconds // 3600} h"
    return f"+{seconds // 86400} d"


def _short(text: Optional[str], n: int = 90) -> str:
    return masked_line(text, n)


def _display_ref(ref: str) -> str:
    kind, _, value = ref.partition(":")
    if kind in ("code", "hash", "n", "ver"):
        return value
    if kind == "num":
        return f"#{value}"
    if kind == "issue":
        return f"issue #{value}"
    if kind == "cm":
        return f"CM #{value}"
    return f"{kind} #{value}"


class FreshnessManager:
    """Reference index, staleness hints, supersedes links and the close check."""

    def __init__(self, db: Database):
        self.db = db
        self._available: Optional[bool] = None
        self._has_embeddings: Optional[bool] = None
        self._last_sync = 0.0
        self._total_cache: Tuple[float, int] = (0.0, 0)

    # ------------------------------------------------------------------
    # infrastructure
    # ------------------------------------------------------------------

    def _cursor(self):
        return self.db.conn.cursor()

    def available(self) -> bool:
        """True when migration 009 is applied (tables exist)."""
        if self._available is None:
            try:
                row = self.db.fetchone(
                    "SELECT to_regclass('public.action_refs') IS NOT NULL AS ok"
                )
                self._available = bool(row and row["ok"])
            except Exception:
                self._available = False
        return self._available

    def _embeddings(self) -> bool:
        if self._has_embeddings is None:
            try:
                row = self.db.fetchone(
                    "SELECT 1 AS ok FROM information_schema.columns "
                    "WHERE table_name = 'actions' AND column_name = 'embedding'"
                )
                self._has_embeddings = bool(row)
            except Exception:
                self._has_embeddings = False
        return self._has_embeddings

    def _total_entries(self) -> int:
        ts, total = self._total_cache
        if time.time() - ts < 300 and total:
            return total
        row = self.db.fetchone("SELECT COUNT(*) AS c FROM actions")
        total = int(row["c"]) if row else 0
        self._total_cache = (time.time(), total)
        return total

    def _rare_limit(self) -> int:
        """Max document frequency for an identifier to count as distinctive."""
        return max(3, int(0.005 * self._total_entries()))

    # ------------------------------------------------------------------
    # events (measurability)
    # ------------------------------------------------------------------

    _events_ok: Optional[bool] = None

    def _events_available(self) -> bool:
        if self._events_ok is None:
            try:
                row = self.db.fetchone("SELECT to_regclass('public.freshness_events') IS NOT NULL AS ok")
                self._events_ok = bool(row and row["ok"])
            except Exception:
                self._events_ok = False
        return self._events_ok

    def log_event(self, kind: str, source: Optional[str] = None, project: Optional[str] = None,
                  count: int = 1, detail: Optional[str] = None) -> None:
        """Record one freshness event. Never raises - measuring must not break tools."""
        if count <= 0 or not self._events_available():
            return
        try:
            self.db.execute(
                "INSERT INTO freshness_events (kind, source, project, count, detail) VALUES (?, ?, ?, ?, ?)",
                (kind, source, project, int(count), (detail or None) and str(detail)[:500]),
            )
            if random.random() < 0.01:  # occasional retention cleanup
                self.db.execute(
                    "DELETE FROM freshness_events WHERE ts < EXTRACT(EPOCH FROM NOW() - INTERVAL '180 days')::BIGINT"
                )
            self.db.commit()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"freshness event not recorded: {exc}")

    def log_hints(self, hints: Dict[int, List[str]], source: str) -> None:
        """Count the hint lines a read tool is about to show."""
        newer = sup = status = 0
        for lines in hints.values():
            for line in lines:
                if line.startswith("⚠ SUPERSEDED"):
                    sup += 1
                elif line.startswith("⚠ newer"):
                    newer += 1
                elif line.startswith("status now:"):
                    status += 1
        self.log_event("hint_newer", source, count=newer)
        self.log_event("hint_superseded", source, count=sup)
        self.log_event("hint_status", source, count=status)

    def event_stats(self, days: int = 30) -> Dict[str, Any]:
        """Aggregated freshness events of the last ``days`` days."""
        if not self._events_available():
            return {"available": False}
        rows = self.db.fetchall(
            """
            SELECT kind, SUM(count) AS n, COUNT(*) AS events
            FROM freshness_events
            WHERE ts > EXTRACT(EPOCH FROM NOW() - (? || ' days')::INTERVAL)::BIGINT
            GROUP BY kind ORDER BY kind
            """,
            (str(int(days)),),
        )
        since = self.db.fetchone("SELECT MIN(ts) AS t FROM freshness_events")
        return {
            "available": True,
            "days": days,
            "since": _fmt_ts(since["t"]) if since and since["t"] else None,
            "kinds": {r["kind"]: int(r["n"]) for r in rows},
            "close_check": self.close_check_mode(),
        }

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        if not self.available():
            return default
        try:
            row = self.db.fetchone("SELECT value FROM cw_settings WHERE key = ?", (key,))
            return row["value"] if row else default
        except Exception:
            return default

    def set_setting(self, key: str, value: str) -> None:
        if not self.available():
            raise RuntimeError("Database not migrated yet (migration 009 missing)")
        self.db.execute(
            """
            INSERT INTO cw_settings (key, value, updated_at) VALUES (?, ?, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (key, value),
        )
        self.db.commit()

    def close_check_mode(self) -> str:
        mode = (self.get_setting("close_check", DEFAULT_CLOSE_CHECK) or "").strip().lower()
        return mode if mode in CLOSE_CHECK_MODES else DEFAULT_CLOSE_CHECK

    def set_close_check_mode(self, mode: str) -> str:
        mode = (mode or "").strip().lower()
        if mode not in CLOSE_CHECK_MODES:
            raise ValueError(f"close_check must be one of {', '.join(CLOSE_CHECK_MODES)}")
        self.set_setting("close_check", mode)
        return mode

    # ------------------------------------------------------------------
    # reference index
    # ------------------------------------------------------------------

    @staticmethod
    def _text_for_index(content: Optional[str], metadata: Optional[str]) -> str:
        # commit entries keep their own hash in metadata - index it, so a later
        # entry that names the commit links back to it
        return f"{content or ''}\n{metadata or ''}"

    def index_action(
        self,
        action_id: int,
        content: Optional[str],
        metadata: Optional[str] = None,
        content_hash: Optional[str] = None,
    ) -> int:
        """(Re-)index one entry. Never raises - indexing must not break saving."""
        if not self.available():
            return 0
        try:
            return self._index_many([(action_id, content, metadata, content_hash)])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Reference indexing failed for #{action_id}: {exc}")
            return 0

    def _index_many(self, entries: Sequence[Tuple[int, Optional[str], Optional[str], Optional[str]]]) -> int:
        """Index a batch with a constant number of statements (one round trip
        each), so a remote database is not hit once per identifier."""
        ids: List[int] = []
        ref_ids: List[int] = []
        ref_vals: List[str] = []
        hashes: List[Optional[str]] = []
        total = 0
        for action_id, content, metadata, content_hash in entries:
            ids.append(int(action_id))
            hashes.append(content_hash)
            for _kind, ref in extract_refs(self._text_for_index(content, metadata)):
                ref_ids.append(int(action_id))
                ref_vals.append(ref)
                total += 1
        if not ids:
            return 0
        cur = self._cursor()
        cur.execute("BEGIN")
        try:
            cur.execute("DELETE FROM action_refs WHERE action_id = ANY(?)", (ids,))
            if ref_ids:
                cur.execute(
                    """
                    INSERT INTO action_refs (action_id, ref)
                    SELECT * FROM unnest(?::bigint[], ?::text[])
                    ON CONFLICT DO NOTHING
                    """,
                    (ref_ids, ref_vals),
                )
            cur.execute(
                """
                INSERT INTO action_ref_index (action_id, content_hash, indexed_at)
                SELECT i, h, EXTRACT(EPOCH FROM NOW())::BIGINT
                FROM unnest(?::bigint[], ?::text[]) AS t(i, h)
                ON CONFLICT (action_id) DO UPDATE
                    SET content_hash = EXCLUDED.content_hash, indexed_at = EXCLUDED.indexed_at
                """,
                (ids, hashes),
            )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return total

    def sync_refs(self, force: bool = False, batch: int = _SYNC_BATCH,
                  max_rows: Optional[int] = _SYNC_MAX_PER_CALL) -> int:
        """Index entries that are new or whose content changed since indexing.

        Cheap when nothing is pending (one anti-join). Runs at most every 30 s
        per process unless ``force``, handles at most ``max_rows`` entries per
        call (the initial backfill of a large database is spread over several
        read calls instead of blocking one; ``cm refs-sync`` does it at once),
        and only one client syncs at a time (advisory lock) - parallel
        sessions skip instead of doing the same work. Entries written by
        other clients (GUI, older CLI versions, direct SQL) are picked up here.
        """
        if not self.available():
            return 0
        if not force and time.time() - self._last_sync < _SYNC_INTERVAL_SECONDS:
            return 0
        self._last_sync = time.time()
        try:
            got = self.db.fetchone("SELECT pg_try_advisory_lock(?) AS ok", (_SYNC_LOCK_KEY,))
        except Exception:
            return 0
        if not got or not got["ok"]:
            return 0
        done = 0
        try:
            if self.get_setting("refs_extractor_version") != EXTRACTOR_VERSION:
                # extraction rules changed: mark every entry for re-indexing
                # (picked up below and by later calls in bounded steps)
                # (stored references stay usable until each entry is redone)
                self.db.execute("DELETE FROM action_ref_index")
                self.set_setting("refs_extractor_version", EXTRACTOR_VERSION)
            while max_rows is None or done < max_rows:
                limit = batch if max_rows is None else min(batch, max_rows - done)
                rows = self.db.fetchall(
                    """
                    SELECT a.id, a.metadata, ac.content, ac.content_compressed, ac.content_hash
                    FROM actions a
                    LEFT JOIN action_content ac ON ac.action_id = a.id
                    LEFT JOIN action_ref_index ri ON ri.action_id = a.id
                    WHERE ri.action_id IS NULL
                       OR ri.content_hash IS DISTINCT FROM ac.content_hash
                    ORDER BY a.id DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
                if not rows:
                    break
                batch_entries = []
                for r in rows:
                    content = r["content"]
                    if not content and r["content_compressed"]:
                        try:
                            content = ContentCompressor.decompress(None, r["content_compressed"])
                        except Exception:
                            content = ""
                    batch_entries.append((r["id"], content, r["metadata"], r["content_hash"]))
                self._index_many(batch_entries)
                done += len(batch_entries)
                if len(rows) < limit:
                    break
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Reference sync failed: {exc}")
        finally:
            try:
                self.db.execute("SELECT pg_advisory_unlock(?)", (_SYNC_LOCK_KEY,))
            except Exception:
                pass
        if done:
            self._total_cache = (0.0, 0)
        return done

    def pending_index(self) -> int:
        """Entries not (or no longer) covered by the reference index."""
        if not self.available():
            return 0
        row = self.db.fetchone(
            """
            SELECT COUNT(*) AS c FROM actions a
            LEFT JOIN action_content ac ON ac.action_id = a.id
            LEFT JOIN action_ref_index ri ON ri.action_id = a.id
            WHERE ri.action_id IS NULL OR ri.content_hash IS DISTINCT FROM ac.content_hash
            """
        )
        return int(row["c"]) if row else 0

    def refs_of(self, action_ids: Sequence[int]) -> Dict[int, List[str]]:
        if not action_ids or not self.available():
            return {}
        rows = self.db.fetchall(
            "SELECT action_id, ref FROM action_refs WHERE action_id = ANY(?)",
            (list(action_ids),),
        )
        out: Dict[int, List[str]] = {}
        for r in rows:
            out.setdefault(int(r["action_id"]), []).append(r["ref"])
        return out

    def _doc_freq(self, refs: Iterable[str]) -> Dict[str, int]:
        refs = list(set(refs))
        if not refs:
            return {}
        rows = self.db.fetchall(
            "SELECT ref, COUNT(*) AS c FROM action_refs WHERE ref = ANY(?) GROUP BY ref",
            (refs,),
        )
        return {r["ref"]: int(r["c"]) for r in rows}

    @staticmethod
    def _weight(ref: str, df: int, same_project: bool, rare: int) -> float:
        """How strongly one shared identifier ties two entries together.

        Calibrated on a real 14k-entry database: a single shared work-item
        reference is enough; a project-local issue number is enough within
        that project; a commit hash or a code ("R7") needs a second signal -
        unrelated entries regularly cite the same commit, and
        because the same short code means different things in different
        projects. Common identifiers (more frequent than ``rare``) never count.
        """
        if df < 2 or df > rare:
            return 0.0
        kind = ref.split(":", 1)[0]
        if kind in ("now", "todo", "action"):
            return 3.0
        if kind == "hash":
            return 1.5
        if kind in ("num", "issue"):
            return 2.0 if same_project else 0.0
        if kind in ("code", "ver"):
            if same_project:
                return 1.5 if df <= 3 else 1.0
            return 1.0 if df <= 3 else 0.5
        # n, cm, note: shared citations of a reference document or a number
        # are weak on their own
        return 0.5

    # ------------------------------------------------------------------
    # supersedes
    # ------------------------------------------------------------------

    def supersede(self, old_ids: Sequence[int], new_id: int) -> Tuple[List[int], List[str]]:
        """Record that ``new_id`` supersedes each of ``old_ids``."""
        ok: List[int] = []
        errors: List[str] = []
        if not self.available():
            return ok, ["database not migrated yet (migration 009 missing)"]
        new_row = self.db.fetchone("SELECT id, timestamp FROM actions WHERE id = ?", (new_id,))
        if not new_row:
            return ok, [f"entry #{new_id} not found"]
        for old in old_ids:
            old = int(old)
            if old == new_id:
                errors.append(f"#{old}: an entry cannot supersede itself")
                continue
            row = self.db.fetchone("SELECT id FROM actions WHERE id = ?", (old,))
            if not row:
                errors.append(f"#{old}: not found")
                continue
            self.db.execute(
                "INSERT INTO action_supersedes (old_id, new_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (old, new_id),
            )
            ok.append(old)
        self.db.commit()
        return ok, errors

    def unsupersede(self, old_id: int, new_id: int) -> bool:
        """Remove a supersedes link (kept in change_history for `cm restore`)."""
        if not self.available():
            return False
        row = self.db.fetchone(
            "SELECT old_id, new_id, created_at FROM action_supersedes WHERE old_id = ? AND new_id = ?",
            (int(old_id), int(new_id)),
        )
        if not row:
            return False
        from ..features.history import HistoryManager
        HistoryManager(self.db).record("supersede", int(old_id), "unsupersede", dict(row))
        self.db.execute("DELETE FROM action_supersedes WHERE old_id = ? AND new_id = ?", (int(old_id), int(new_id)))
        self.db.commit()
        return True

    def superseded_by(self, action_ids: Sequence[int]) -> Dict[int, List[Dict[str, Any]]]:
        if not action_ids or not self.available():
            return {}
        rows = self.db.fetchall(
            """
            SELECT s.old_id, a.id, a.timestamp, a.summary, at.name AS type, p.name AS project
            FROM action_supersedes s
            JOIN actions a ON a.id = s.new_id
            JOIN action_types at ON at.id = a.type_id
            JOIN projects p ON p.id = a.project_id
            WHERE s.old_id = ANY(?)
            ORDER BY a.timestamp DESC
            """,
            (list(action_ids),),
        )
        out: Dict[int, List[Dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(int(r["old_id"]), []).append(dict(r))
        return out

    def supersedes_of(self, action_id: int) -> List[Dict[str, Any]]:
        if not self.available():
            return []
        rows = self.db.fetchall(
            """
            SELECT a.id, a.timestamp, a.summary
            FROM action_supersedes s JOIN actions a ON a.id = s.old_id
            WHERE s.new_id = ? ORDER BY a.timestamp DESC
            """,
            (action_id,),
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # newer entries on the same topic
    # ------------------------------------------------------------------

    def _anchor_rows(self, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT id, timestamp, project_id FROM actions WHERE id = ANY(?)",
            (list(ids),),
        )
        return {int(r["id"]): dict(r) for r in rows}

    def related_entries(
        self,
        action_ids: Sequence[int],
        direction: str = "newer",
        per_anchor: int = 2,
    ) -> Dict[int, Dict[str, Any]]:
        """Entries newer (or older) than each anchor that are on the same topic.

        Returns ``{anchor_id: {"items": [...], "more": n}}`` - only anchors
        with at least one hit are present. Each item: id, timestamp, type,
        project, summary, via (display identifiers), score.
        """
        if not action_ids or not self.available():
            return {}
        self.sync_refs()
        anchors = self._anchor_rows(action_ids)
        if not anchors:
            return {}
        anchor_refs = self.refs_of(list(anchors))
        df = self._doc_freq(r for refs in anchor_refs.values() for r in refs)
        rare = self._rare_limit()
        newer = direction == "newer"
        cmp = ">" if newer else "<"
        out: Dict[int, Dict[str, Any]] = {}

        for aid, anchor in anchors.items():
            scores: Dict[int, float] = {}
            via: Dict[int, List[str]] = {}
            info: Dict[int, Dict[str, Any]] = {}

            refs = [r for r in anchor_refs.get(aid, []) if 2 <= df.get(r, 0) <= rare]
            if refs:
                rows = self.db.fetchall(
                    f"""
                    SELECT r.ref, a.id, a.timestamp, a.project_id
                    FROM action_refs r JOIN actions a ON a.id = r.action_id
                    WHERE r.ref = ANY(?) AND a.id <> ? AND a.timestamp {cmp} ?
                    """,
                    (refs, aid, anchor["timestamp"]),
                )
                for r in rows:
                    same = r["project_id"] == anchor["project_id"]
                    w = self._weight(r["ref"], df.get(r["ref"], 0), same, rare)
                    if w <= 0:
                        continue
                    cid = int(r["id"])
                    scores[cid] = scores.get(cid, 0.0) + w
                    via.setdefault(cid, []).append(r["ref"])
                    info[cid] = {"timestamp": r["timestamp"]}

            if newer:
                # a newer entry that names this entry's own id ("follow-up to #123")
                rows = self.db.fetchall(
                    """
                    SELECT a.id, a.timestamp FROM action_refs r JOIN actions a ON a.id = r.action_id
                    WHERE r.ref = ANY(?) AND a.id <> ? AND a.timestamp > ?
                    """,
                    ([f"action:{aid}", f"cm:{aid}", f"num:{aid}"], aid, anchor["timestamp"]),
                )
                for r in rows:
                    cid = int(r["id"])
                    scores[cid] = scores.get(cid, 0.0) + 3.0
                    via.setdefault(cid, []).append(f"action:{aid}")
                    info[cid] = {"timestamp": r["timestamp"]}

            if self._embeddings():
                try:
                    rows = self.db.fetchall(
                        f"""
                        SELECT a.id, a.timestamp,
                               1 - (a.embedding <=> (SELECT embedding FROM actions WHERE id = ?)) AS sim
                        FROM actions a
                        WHERE a.project_id = ? AND a.id <> ? AND a.timestamp {cmp} ?
                          AND a.embedding IS NOT NULL
                          AND (SELECT embedding FROM actions WHERE id = ?) IS NOT NULL
                        ORDER BY a.embedding <=> (SELECT embedding FROM actions WHERE id = ?)
                        LIMIT 3
                        """,
                        (aid, anchor["project_id"], aid, anchor["timestamp"], aid, aid),
                    )
                    for r in rows:
                        if r["sim"] is not None and float(r["sim"]) >= EMBEDDING_NEAR_DUP:
                            cid = int(r["id"])
                            scores[cid] = scores.get(cid, 0.0) + 2.0
                            via.setdefault(cid, []).append("similar text")
                            info[cid] = {"timestamp": r["timestamp"]}
                except Exception:
                    pass

            hits = [cid for cid, s in scores.items() if s >= LINK_THRESHOLD]
            if not hits:
                continue
            hits.sort(key=lambda c: (-scores[c], -int(info[c]["timestamp"])))
            top = hits[:per_anchor]
            details = self.db.fetchall(
                """
                SELECT a.id, a.timestamp, a.summary, at.name AS type, p.name AS project
                FROM actions a JOIN action_types at ON at.id = a.type_id
                JOIN projects p ON p.id = a.project_id
                WHERE a.id = ANY(?)
                """,
                (top,),
            )
            by_id = {int(d["id"]): dict(d) for d in details}
            items = []
            for cid in top:
                d = by_id.get(cid)
                if not d:
                    continue
                seen: List[str] = []
                for ref in via[cid]:
                    disp = "names this entry" if ref == f"action:{aid}" else (
                        ref if ref == "similar text" else _display_ref(ref)
                    )
                    if disp not in seen:
                        seen.append(disp)
                d["via"] = seen[:4]
                d["score"] = scores[cid]
                items.append(d)
            out[aid] = {"items": items, "more": max(0, len(hits) - len(top))}
        return out

    # ------------------------------------------------------------------
    # live status of mentioned Now items / TODOs
    # ------------------------------------------------------------------

    def _now_rows(self, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        if not ids:
            return {}
        rows = self.db.fetchall(
            "SELECT id, bucket, title, done_at FROM now_items WHERE id = ANY(?)",
            (list(ids),),
        )
        return {int(r["id"]): dict(r) for r in rows}

    def _todo_rows(self, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        if not ids:
            return {}
        rows = self.db.fetchall(
            """
            SELECT a.id, a.summary, tm.status, tm.completed_at, p.name AS project
            FROM todo_metadata tm JOIN actions a ON a.id = tm.action_id
            JOIN projects p ON p.id = a.project_id
            WHERE tm.action_id = ANY(?)
            """,
            (list(ids),),
        )
        return {int(r["id"]): dict(r) for r in rows}

    def status_of_refs(self, refs: Iterable[str], limit: int = 4) -> List[str]:
        """Human-readable live status for mentioned Now items and TODOs.

        Explicit references ("now #21", "TODO #12") always resolve. A bare
        "#21" is resolved when a Now item or TODO with that id exists and is
        labelled as such, so the reader sees what it would be if it was meant.
        """
        refs = list(refs)
        now_ids: Set[int] = set()
        todo_ids: Set[int] = set()
        bare: Set[int] = set()
        for ref in refs:
            kind, _, val = ref.partition(":")
            if not val.isdigit():
                continue
            if kind == "now":
                now_ids.add(int(val))
            elif kind == "todo":
                todo_ids.add(int(val))
            elif kind == "num":
                bare.add(int(val))
        if len(bare) > 3:
            bare = set()  # number lists (issues, ports, ...) - resolving them is noise
        if not (now_ids or todo_ids or bare):
            return []
        try:
            nows = self._now_rows(list(now_ids | bare))
            todos = self._todo_rows(list(todo_ids | bare))
        except Exception:
            return []

        lines: List[str] = []

        def now_line(i: int, bare_ref: bool) -> str:
            n = nows[i]
            if n["bucket"] == "done":
                state = f"done {n['done_at']:%Y-%m-%d %H:%M}" if n.get("done_at") else "done"
            else:
                state = f"open ({one_line(n['bucket'], 20)})"
            prefix = f"#{i} -> " if bare_ref else ""
            return f"{prefix}now #{i}: {state}"

        def todo_line(i: int, bare_ref: bool) -> str:
            t = todos[i]
            state = one_line(t.get("status"), 20) or "?"
            if state == "done" and t.get("completed_at"):
                state = f"done {_fmt_ts(t['completed_at'])}"
            prefix = f"#{i} -> " if bare_ref else ""
            return f"{prefix}TODO #{i}: {state}"

        for i in sorted(now_ids):
            if i in nows:
                lines.append(now_line(i, False))
            else:
                lines.append(f"now #{i}: no longer exists (probably finished - done items are purged 24 h after completion - or removed)")
        for i in sorted(todo_ids):
            if i in todos:
                lines.append(todo_line(i, False))
        for i in sorted(bare - now_ids - todo_ids):
            if i in nows:
                lines.append(now_line(i, True))
            if i in todos:
                lines.append(todo_line(i, True))
        return lines[:limit]

    def status_for_actions(self, action_ids: Sequence[int]) -> Dict[int, List[str]]:
        if not action_ids or not self.available():
            return {}
        self.sync_refs()
        out = {}
        for aid, refs in self.refs_of(action_ids).items():
            lines = self.status_of_refs(refs)
            if lines:
                out[aid] = lines
        return out

    # ------------------------------------------------------------------
    # read-path annotation (shared by MCP tools and CLI)
    # ------------------------------------------------------------------

    def annotate(self, action_ids: Sequence[int], per_anchor: int = 2) -> Dict[int, List[str]]:
        """Indented hint lines per entry: superseded / newer on topic / live status."""
        if not action_ids or not self.available():
            return {}
        try:
            sup = self.superseded_by(action_ids)
            newer = self.related_entries(action_ids, "newer", per_anchor=per_anchor)
            status = self.status_for_actions(action_ids)
        except Exception as exc:
            logger.warning(f"Freshness annotation failed: {exc}")
            return {}
        anchors = self._anchor_rows(action_ids) if (sup or newer) else {}
        out: Dict[int, List[str]] = {}
        for aid in action_ids:
            lines: List[str] = []
            base_ts = anchors.get(aid, {}).get("timestamp")
            for s in sup.get(aid, [])[:per_anchor]:
                lines.append(
                    f"⚠ SUPERSEDED by #{s['id']} [{one_line(s['type'], 20)}] {_fmt_ts(s['timestamp'])}: "
                    f"{_short(s['summary'])}"
                )
            shown = {s["id"] for s in sup.get(aid, [])}
            rel = newer.get(aid)
            if rel:
                for it in rel["items"]:
                    if it["id"] in shown:
                        continue
                    delta = f" ({_fmt_delta(it['timestamp'] - base_ts)})" if base_ts else ""
                    proj = f" {one_line(it['project'], 60)}" if it.get("project") else ""
                    lines.append(
                        f"⚠ newer on same topic: #{it['id']} [{one_line(it['type'], 20)}]{proj} "
                        f"{_fmt_ts(it['timestamp'])}{delta} via {', '.join(it['via'])}: "
                        f"{_short(it['summary'])}"
                    )
                if rel["more"]:
                    lines.append(f"  (+{rel['more']} more newer entries on this topic)")
            if status.get(aid):
                lines.append("status now: " + " · ".join(status[aid]))
            if lines:
                out[aid] = lines
        return out

    # ------------------------------------------------------------------
    # mentions of notes / TODOs written after a point in time
    # ------------------------------------------------------------------

    def latest_mentions(
        self, refs: Sequence[str], after_epoch: Optional[int] = None, limit: int = 3
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Newest entries that mention any of ``refs`` (optionally after a time)."""
        if not refs or not self.available():
            return [], 0
        self.sync_refs()
        params: List[Any] = [list(refs)]
        where = "r.ref = ANY(?)"
        if after_epoch:
            where += " AND a.timestamp > ?"
            params.append(int(after_epoch))
        rows = self.db.fetchall(
            f"""
            SELECT DISTINCT a.id, a.timestamp, a.summary, at.name AS type, p.name AS project
            FROM action_refs r JOIN actions a ON a.id = r.action_id
            JOIN action_types at ON at.id = a.type_id JOIN projects p ON p.id = a.project_id
            WHERE {where}
            ORDER BY a.timestamp DESC
            LIMIT 50
            """,
            tuple(params),
        )
        rows = [dict(r) for r in rows]
        return rows[:limit], max(0, len(rows) - limit)

    # Identifier kinds that tie a single note line to later entries. Explicit
    # now/TODO references are covered by their live status instead; CM ids
    # and bare numbers say nothing about the topic of a line.
    # Versions and commit hashes are specific enough on their own; codes
    # ("R7", "erecht24") only when they are very rare and not tiny.
    _LINE_KINDS = ("ver", "hash", "code")
    _LINE_CODE_MAX_DF = 3
    _LINE_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?!\d)")

    def _line_cutoff(self, text: str, fallback: Optional[datetime]) -> Optional[int]:
        """End of the first date written in the line ("Offen am 18.12.:"), else
        the note's last update. Entries after that moment are "newer"."""
        m = self._LINE_DATE_RE.search(text or "")
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year_txt = m.group(3)
            if 1 <= day <= 31 and 1 <= month <= 12:
                if year_txt:
                    year = int(year_txt) + (2000 if len(year_txt) == 2 else 0)
                else:
                    year = (fallback or datetime.now()).year
                    # "18.12." read in January belongs to the previous year
                    if fallback and month > fallback.month + 1:
                        year -= 1
                try:
                    return int(datetime(year, month, day, 23, 59, 59).timestamp())
                except ValueError:
                    pass
        if fallback is not None and hasattr(fallback, "timestamp"):
            return int(fallback.timestamp())
        return None

    def line_hints(
        self,
        lines: Sequence[Tuple[int, str]],
        note_updated_at=None,
        max_lines: int = 8,
        per_line: int = 2,
    ) -> List[str]:
        """Newer entries that mention a distinctive identifier of a note line.

        A note line like "Open on 18.12.: app 2025.12.4 (vulnerable)" goes
        stale when a later entry says "app 2025.12.4 -> 2026.12.2 live".
        For every given line, its identifiers (versions, codes, hashes, issue
        numbers, long numbers) that are distinctive in this database are
        looked up in entries written after the line's own date (or after the
        note's last update). One query for all lines.
        """
        if not lines or not self.available():
            return []
        try:
            self.sync_refs()
            per_line_refs: List[Tuple[int, str, List[str], Optional[int]]] = []
            all_refs: Set[str] = set()
            for n, text in lines:
                refs = [r for k, r in extract_refs(text or "") if k in self._LINE_KINDS]
                if not refs:
                    continue
                cutoff = self._line_cutoff(text, note_updated_at)
                if cutoff is None:
                    continue
                per_line_refs.append((n, text, refs, cutoff))
                all_refs.update(refs)
            if not per_line_refs:
                return []
            df = self._doc_freq(all_refs)
            rare = self._rare_limit()
            usable = {
                r for r in all_refs
                if 1 <= df.get(r, 0) <= rare
                and (not r.startswith("code:")
                     or (df[r] <= self._LINE_CODE_MAX_DF and len(r) - 5 >= 3))
            }
            if not usable:
                return []
            min_cut = min(c for _, _, _, c in per_line_refs)
            rows = self.db.fetchall(
                """
                SELECT r.ref, a.id, a.timestamp, a.summary, at.name AS type
                FROM action_refs r JOIN actions a ON a.id = r.action_id
                JOIN action_types at ON at.id = a.type_id
                WHERE r.ref = ANY(?) AND a.timestamp > ?
                ORDER BY a.timestamp DESC
                """,
                (list(usable), min_cut),
            )
            by_ref: Dict[str, List[Dict[str, Any]]] = {}
            for r in rows:
                by_ref.setdefault(r["ref"], []).append(dict(r))
            out: List[str] = []
            shown_lines = 0
            for n, text, refs, cutoff in per_line_refs:
                hits: Dict[int, Dict[str, Any]] = {}
                for ref in refs:
                    for r in by_ref.get(ref, []):
                        if r["timestamp"] > cutoff:
                            h = hits.setdefault(r["id"], dict(r, via=[]))
                            if _display_ref(ref) not in h["via"]:
                                h["via"].append(_display_ref(ref))
                if not hits:
                    continue
                shown_lines += 1
                if shown_lines > max_lines:
                    continue
                newest = sorted(hits.values(), key=lambda h: -int(h["timestamp"]))[:per_line]
                for h in newest:
                    out.append(
                        f"⚠ line {n}: newer entry #{h['id']} [{one_line(h['type'], 20)}] {_fmt_ts(h['timestamp'])} "
                        f"mentions {', '.join(h['via'][:3])}: {_short(h['summary'])}"
                    )
            if shown_lines > max_lines:
                out.append(f"  (+{shown_lines - max_lines} more lines with newer entries)")
            return out
        except Exception as exc:
            logger.warning(f"line hints failed: {exc}")
            return []

    def note_hints(self, note_id: int, content: str, updated_at) -> List[str]:
        """Freshness lines for a note: newer entries citing it, closed items it lists as open."""
        if not self.available():
            return []
        lines: List[str] = []
        try:
            after = int(updated_at.timestamp()) if hasattr(updated_at, "timestamp") else None
            rows, more = self.latest_mentions([f"note:{note_id}", f"cm:{note_id}"], after, limit=3)
            for r in rows:
                lines.append(
                    f"⚠ newer than this note: #{r['id']} [{one_line(r['type'], 20)}] {one_line(r['project'], 60)} "
                    f"{_fmt_ts(r['timestamp'])} cites it: {_short(r['summary'])}"
                )
            if more:
                lines.append(f"  (+{more} more entries citing this note since its last update)")
            refs = [r for _, r in extract_refs(content or "") if r.startswith(("now:", "todo:"))]
            closed = [
                s for s in self.status_of_refs(refs, limit=50)
                if ": done" in s or "cancelled" in s or "not found" in s
            ]
            if closed:
                lines.append("items mentioned here that are closed now: " + " · ".join(closed[:8]))
        except Exception as exc:
            logger.warning(f"note hints failed for #{note_id}: {exc}")
        return lines

    # ------------------------------------------------------------------
    # close check (used by context_save)
    # ------------------------------------------------------------------

    def close_candidates(self, content: str, project: Optional[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Open Now items / TODOs that the given entry text likely completes.

        ``hard``: explicitly referenced ("now #21", "TODO #12"), or a bare
        "#21" that matches an open item whose title shares a word with the
        entry. ``soft``: open items of the same project whose title overlaps
        clearly with the entry (shown as a hint, never blocking).
        """
        result: Dict[str, List[Dict[str, Any]]] = {"hard": [], "soft": []}
        if not self.available():
            return result
        refs = extract_refs(content or "")
        ref_set = {r for _, r in refs}
        words = significant_words(content)
        codes = {r for r in ref_set if r.startswith(("code:", "hash:", "n:"))}

        def ids(kind: str) -> Set[int]:
            return {int(r.split(":", 1)[1]) for r in ref_set if r.startswith(kind + ":")}

        explicit_now, explicit_todo, bare = ids("now"), ids("todo"), ids("num")
        if len(bare) > 3:
            bare = set()  # a list of issue numbers - a single "#N" is no statement about item N

        try:
            nows = self._now_rows(list(explicit_now | bare))
            todos = self._todo_rows(list(explicit_todo | bare))
        except Exception:
            return result

        def overlaps(title: str) -> bool:
            t_refs = {r for _, r in extract_refs(title or "")}
            return bool(significant_words(title) & words) or bool(t_refs & codes)


        hard_keys: Set[Tuple[str, int]] = set()
        for i, n in nows.items():
            if n["bucket"] == "done":
                continue
            if i in explicit_now or (i in bare and overlaps(n["title"])):
                result["hard"].append({"kind": "now", "id": i, "title": n["title"], "state": n["bucket"]})
                hard_keys.add(("now", i))
        for i, t in todos.items():
            if t.get("status") not in ("open", "in_progress"):
                continue
            if i in explicit_todo or (i in bare and overlaps(t["summary"])):
                result["hard"].append({"kind": "todo", "id": i, "title": t["summary"], "state": t["status"]})
                hard_keys.add(("todo", i))

        # soft: thematic overlap within the project (or project-less Now items)
        if project:
            try:
                now_rows = self.db.fetchall(
                    """
                    SELECT n.id, n.title, n.bucket FROM now_items n
                    LEFT JOIN projects p ON p.id = n.project_id
                    WHERE n.bucket <> 'done' AND (p.name = ? OR n.project_id IS NULL)
                    """,
                    (project,),
                )
                todo_rows = self.db.fetchall(
                    """
                    SELECT a.id, a.summary, tm.status FROM todo_metadata tm
                    JOIN actions a ON a.id = tm.action_id JOIN projects p ON p.id = a.project_id
                    WHERE tm.status IN ('open', 'in_progress') AND p.name = ?
                    """,
                    (project,),
                )
            except Exception:
                now_rows, todo_rows = [], []

            def soft_score(title: str) -> int:
                t_refs = {r for _, r in extract_refs(title or "")}
                shared_codes = len(t_refs & codes)
                shared_words = len(significant_words(title) & words)
                return shared_codes * 2 + shared_words

            soft = []
            for n in now_rows:
                if ("now", int(n["id"])) in hard_keys:
                    continue
                s = soft_score(n["title"])
                if s >= 3:
                    soft.append((s, {"kind": "now", "id": int(n["id"]), "title": n["title"], "state": n["bucket"]}))
            for t in todo_rows:
                if ("todo", int(t["id"])) in hard_keys:
                    continue
                s = soft_score(t["summary"])
                if s >= 3:
                    soft.append((s, {"kind": "todo", "id": int(t["id"]), "title": t["summary"], "state": t["status"]}))
            soft.sort(key=lambda x: -x[0])
            result["soft"] = [c for _, c in soft[:5]]
        return result

    # ------------------------------------------------------------------
    # living documents attached to Now items (shown when they change)
    # ------------------------------------------------------------------

    def followups_for_now(self, item_ids: Sequence[int]) -> List[str]:
        """Status documents to keep in sync after Now items changed."""
        if not item_ids:
            return []
        try:
            cols = "n.id, n.title, n.linked_type, n.linked_id"
            if self.available():
                cols += ", n.status_ref"
            rows = self.db.fetchall(
                f"SELECT {cols} FROM now_items n WHERE n.id = ANY(?)", (list(item_ids),)
            )
        except Exception:
            return []
        lines = []
        for r in rows:
            if r.get("status_ref"):
                lines.append(f"now #{r['id']}: status document on file (stored data): {one_line(r['status_ref'], 200)} - check whether it reflects the change")
            if r.get("linked_type") == "note" and r.get("linked_id"):
                note = self.db.fetchone(
                    "SELECT id, title, updated_at FROM notes WHERE id = ?", (r["linked_id"],)
                )
                if note:
                    lines.append(
                        f"now #{r['id']}: linked note #{note['id']} \"{_short(note['title'], 60)}\" "
                        f"(last updated {note['updated_at']:%Y-%m-%d %H:%M}) - check it reflects the new state"
                    )
            if r.get("linked_type") == "todo" and r.get("linked_id"):
                t = self._todo_rows([int(r["linked_id"])]).get(int(r["linked_id"]))
                if t and t.get("status") in ("open", "in_progress"):
                    lines.append(f"now #{r['id']}: linked TODO #{t['id']} is still {one_line(t['status'], 20)}")
        return lines

    def now_activity(self, items: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
        """Newest entry mentioning each Now item, and whether it is newer than the item.

        An entry mentions an item when it names it explicitly ("now #21"),
        names its linked TODO, or uses the bare "#21" while sharing a word or
        code with the item title - unless the entry lists many bare numbers
        (issue lists), where a single "#21" says nothing. Entries the title
        already cites ("... (CM #4711)") count as acknowledged.
        """
        if not items or not self.available():
            return {}
        self.sync_refs()
        has_updated = self._now_has_updated_at()
        out: Dict[int, Dict[str, Any]] = {}
        for it in items:
            iid = int(it["id"])
            refs = [f"now:{iid}", f"num:{iid}"]
            linked = it.get("linked") or {}
            if linked.get("type") == "todo" and linked.get("id"):
                refs.append(f"todo:{linked['id']}")
            try:
                rows = self.db.fetchall(
                    """
                    SELECT a.id, a.timestamp, a.summary, r.ref,
                           (SELECT COUNT(*) FROM action_refs x
                             WHERE x.action_id = a.id AND x.ref LIKE 'num:%%') AS bare_count
                    FROM action_refs r JOIN actions a ON a.id = r.action_id
                    WHERE r.ref = ANY(?)
                    ORDER BY a.timestamp DESC LIMIT 10
                    """,
                    (refs,),
                )
            except Exception:
                continue
            title = it.get("title") or ""
            title_words = significant_words(title)
            title_refs = {r for _, r in extract_refs(title)}
            title_codes = {r for r in title_refs if r.startswith(("code:", "hash:"))}
            cited = {int(r.split(":", 1)[1]) for r in title_refs
                     if r.split(":", 1)[0] in ("num", "cm", "action") and r.split(":", 1)[1].isdigit()}
            pick = None
            for r in rows:
                if int(r["id"]) in cited:
                    break  # the title already reflects this entry (and anything older)
                if r["ref"] == f"num:{iid}":
                    if int(r["bare_count"] or 0) > 3:
                        continue
                    entry_refs = {x for _, x in extract_refs(r["summary"] or "")}
                    if not (significant_words(r["summary"] or "") & title_words) and not (entry_refs & title_codes):
                        continue
                pick = r
                break
            if not pick:
                continue
            col = "COALESCE(updated_at, moved_to_bucket_at, created_at)" if has_updated \
                else "COALESCE(moved_to_bucket_at, created_at)"
            row = self.db.fetchone(
                f"SELECT EXTRACT(EPOCH FROM {col})::BIGINT AS t FROM now_items WHERE id = ?", (iid,)
            )
            item_ts = int(row["t"]) if row and row["t"] is not None else 0
            out[iid] = {
                "id": int(pick["id"]),
                "at": _fmt_ts(pick["timestamp"]),
                "summary": _short(pick["summary"], 120),
                "newer_than_item": int(pick["timestamp"]) > item_ts,
            }
        return out

    _now_updated_at: Optional[bool] = None

    def _now_has_updated_at(self) -> bool:
        if self._now_updated_at is None:
            try:
                row = self.db.fetchone(
                    "SELECT 1 AS ok FROM information_schema.columns "
                    "WHERE table_name = 'now_items' AND column_name = 'updated_at'"
                )
                self._now_updated_at = bool(row)
            except Exception:
                self._now_updated_at = False
        return self._now_updated_at


def content_hash_of(content: str) -> str:
    """Same hash ActionManager stores in action_content.content_hash."""
    return hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()
