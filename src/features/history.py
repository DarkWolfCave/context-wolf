"""
Change history - undo for destructive tool calls.

Deleting an entry, note, host or service and overwriting a note or a Now
title used to be final. An assistant steered by injected text could wipe or
rewrite knowledge without a way back. Before such a change the previous
state is stored as JSON in ``change_history`` (migration 012, kept 90 days);
``cm history`` lists it and ``cm restore <id>`` brings it back.

Recording never raises: a failing history write must not block the action
the user asked for (it is logged instead).
"""

import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

RETENTION_DAYS = 90


def _q(column: str) -> str:
    """Quote a column name taken from a stored snapshot (e.g. reserved word \"user\")."""
    return '"' + str(column).replace('"', '""') + '"'


def _jsonable(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    return value


class HistoryManager:
    def __init__(self, db):
        self.db = db
        self._ok: Optional[bool] = None

    def available(self) -> bool:
        if self._ok is None:
            try:
                row = self.db.fetchone("SELECT to_regclass('public.change_history') IS NOT NULL AS ok")
                self._ok = bool(row and row["ok"])
            except Exception:
                self._ok = False
        return self._ok

    def record(self, kind: str, item_id: Optional[int], operation: str,
               snapshot: Dict[str, Any], source: Optional[str] = None) -> Optional[int]:
        """Store the previous state. Fails closed: if it cannot be stored the
        exception propagates and the caller does not delete/overwrite."""
        if not self.available():
            raise RuntimeError("change history unavailable (migration 012 missing) - change refused")
        try:
            data = json.dumps({k: _jsonable(v) for k, v in (snapshot or {}).items()}, default=str)
            row = self.db.fetchone(
                """
                INSERT INTO change_history (kind, item_id, operation, source, snapshot)
                VALUES (?, ?, ?, ?, ?) RETURNING id
                """,
                (kind, item_id, operation, source, data),
            )
            self.purge_expired()
            self.db.commit()
            return int(row["id"]) if row else None
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"change history not recorded ({kind} #{item_id}): {exc}")
            raise RuntimeError(f"change history not recorded - change refused: {exc}") from exc

    def purge_expired(self) -> int:
        """Delete snapshots older than RETENTION_DAYS (indexed, cheap; runs on
        every record and on every `cm history`)."""
        if not self.available():
            return 0
        cur = self.db.conn.cursor()
        cur.execute(
            "DELETE FROM change_history WHERE ts < EXTRACT(EPOCH FROM NOW() - (? || ' days')::INTERVAL)::BIGINT",
            (str(RETENTION_DAYS),),
        )
        self.db.commit()
        return cur.rowcount or 0

    def purge(self, history_id: Optional[int] = None) -> int:
        """Delete one snapshot, or all of them (history_id None)."""
        cur = self.db.conn.cursor()
        if history_id is None:
            cur.execute("DELETE FROM change_history")
        else:
            cur.execute("DELETE FROM change_history WHERE id = ?", (int(history_id),))
        self.db.commit()
        return cur.rowcount or 0

    @staticmethod
    def preview(row: Dict[str, Any]) -> str:
        """Metadata only - a label of the item and the snapshot size, never the
        stored content itself."""
        from ..core.helpers import one_line
        from ..core.framing import mask_secrets
        try:
            snap = json.loads(row.get("snapshot") or "{}")
        except ValueError:
            snap = {}
        if row.get("kind") == "infra_host" and isinstance(snap.get("host"), dict):
            label = snap["host"].get("hostname")
        else:
            label = (snap.get("title") or snap.get("name") or snap.get("hostname")
                     or snap.get("service_name") or snap.get("summary") or snap.get("project") or "")
        label = one_line(mask_secrets(str(label))[0], 60)
        return f"{label}  ({len(row.get('snapshot') or '')} bytes)"

    def list(self, kind: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        if not self.available():
            return []
        self.purge_expired()
        where, params = "", []
        if kind:
            where, params = "WHERE kind = ?", [kind]
        params.append(int(limit))
        rows = self.db.fetchall(
            f"""
            SELECT id, ts, kind, item_id, operation, source, restored_at, snapshot
            FROM change_history {where} ORDER BY id DESC LIMIT ?
            """,
            tuple(params),
        )
        return [dict(r) for r in rows]

    def restore(self, history_id: int) -> str:
        """Restore one recorded state. Returns a human-readable result."""
        row = self.db.fetchone("SELECT * FROM change_history WHERE id = ?", (int(history_id),))
        if not row:
            raise ValueError(f"History entry #{history_id} not found")
        if row["restored_at"]:
            raise ValueError(f"History entry #{history_id} was already restored")
        snap = json.loads(row["snapshot"])
        kind, op, item_id = row["kind"], row["operation"], row["item_id"]
        cur = self.db.conn.cursor()
        cur.execute("BEGIN")
        try:
            if kind == "note" and op == "edit":
                cur.execute("UPDATE notes SET title = ?, content = ?, tags = ?, updated_at = NOW() WHERE id = ?",
                            (snap["title"], snap["content"], snap.get("tags") or "", item_id))
                if cur.rowcount == 0:
                    raise ValueError(f"note #{item_id} no longer exists (restore its deletion first)")
                msg = f"note #{item_id} restored to the version of {snap.get('updated_at')}"
            elif kind == "note" and op == "delete":
                cur.execute(
                    "INSERT INTO notes (id, project_id, title, content, tags, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, NOW())",
                    (item_id, snap.get("project_id"), snap["title"], snap["content"],
                     snap.get("tags") or "", snap.get("created_at")),
                )
                msg = f"note #{item_id} restored"
            elif kind == "now_title":
                cur.execute("UPDATE now_items SET title = ?, updated_at = NOW() WHERE id = ?",
                            (snap["title"], item_id))
                if cur.rowcount == 0:
                    raise ValueError(f"Now item #{item_id} no longer exists")
                msg = f"now #{item_id} title restored: {snap['title']}"
            elif kind == "now_item" and op == "delete":
                cols = list(snap)
                cur.execute(
                    f"INSERT INTO now_items ({', '.join(_q(c) for c in cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    tuple(snap[c] for c in cols),
                )
                msg = f"now #{item_id} restored: {snap.get('title')}"
            elif kind == "action" and op == "delete":
                cur.execute(
                    "INSERT INTO actions (id, timestamp, type_id, project_id, session_id, summary, importance, metadata) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (item_id, snap["timestamp"], snap["type_id"], snap["project_id"], snap.get("session_id") or "",
                     snap.get("summary"), snap.get("importance") or 5, snap.get("metadata")),
                )
                cur.execute(
                    "INSERT INTO action_content (action_id, content, content_hash) VALUES (?, ?, ?)",
                    (item_id, snap.get("content"), snap.get("content_hash")),
                )
                for link in snap.get("supersedes", []):
                    cur.execute(
                        "INSERT INTO action_supersedes (old_id, new_id, created_at) "
                        "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM actions WHERE id = ?) "
                        "AND EXISTS (SELECT 1 FROM actions WHERE id = ?) ON CONFLICT DO NOTHING",
                        (link["old_id"], link["new_id"], link.get("created_at"), link["old_id"], link["new_id"]),
                    )
                if snap.get("todo"):
                    t = snap["todo"]
                    cur.execute(
                        "INSERT INTO todo_metadata (action_id, status, priority, category, completed_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (item_id, t.get("status") or "open", t.get("priority"), t.get("category"), t.get("completed_at")),
                    )
                msg = f"entry #{item_id} restored"
            elif kind in ("infra_host", "infra_service") and op == "edit":
                table = "infra_hosts" if kind == "infra_host" else "infra_services"
                cols = [c for c in snap if c != "id"]
                cur.execute(
                    f"UPDATE {table} SET {', '.join(_q(c) + ' = ?' for c in cols)} WHERE id = ?",
                    tuple(snap[c] for c in cols) + (item_id,),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"{kind} #{item_id} no longer exists")
                msg = f"{kind} #{item_id} restored to its previous values"
            elif kind == "action" and op == "move":
                cur.execute("UPDATE actions SET project_id = ? WHERE id = ?", (snap["project_id"], item_id))
                if cur.rowcount == 0:
                    raise ValueError(f"entry #{item_id} no longer exists")
                msg = f"entry #{item_id} moved back to its previous project"
            elif kind == "snippet" and op == "edit":
                cols = [c for c in snap["row"] if c != "id"]
                cur.execute(
                    f"UPDATE snippets SET {', '.join(_q(c) + ' = ?' for c in cols)} WHERE id = ?",
                    tuple(snap["row"][c] for c in cols) + (item_id,),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"snippet #{item_id} no longer exists")
                cur.execute("DELETE FROM snippet_content WHERE snippet_id = ?", (item_id,))
                if snap.get("content") is not None:
                    cur.execute("INSERT INTO snippet_content (snippet_id, content) VALUES (?, ?)",
                                (item_id, snap["content"]))
                msg = f"snippet #{item_id} restored to its previous version"
            elif kind == "infra_service" and op == "delete":
                cols = [c for c in snap if c not in ("id",)]
                cur.execute(
                    f"INSERT INTO infra_services ({', '.join(_q(c) for c in cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    tuple(snap[c] for c in cols),
                )
                msg = f"service {snap.get('service_name')} restored"
            elif kind == "infra_host" and op == "delete":
                host = snap["host"]
                cols = list(host)
                cur.execute(
                    f"INSERT INTO infra_hosts ({', '.join(_q(c) for c in cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    tuple(host[c] for c in cols),
                )
                for svc in snap.get("services", []):
                    scols = list(svc)
                    cur.execute(
                        f"INSERT INTO infra_services ({', '.join(_q(c) for c in scols)}) VALUES ({', '.join('?' for _ in scols)})",
                        tuple(svc[c] for c in scols),
                    )
                msg = f"host {host.get('hostname')} restored with {len(snap.get('services', []))} service(s)"
            elif kind == "supersede" and op == "unsupersede":
                cur.execute(
                    "INSERT INTO action_supersedes (old_id, new_id, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (snap["old_id"], snap["new_id"], snap.get("created_at")),
                )
                msg = f"link #{snap['old_id']} superseded by #{snap['new_id']} restored"
            else:
                raise ValueError(f"cannot restore {kind}/{op}")
            cur.execute("UPDATE change_history SET restored_at = EXTRACT(EPOCH FROM NOW())::BIGINT WHERE id = ?",
                        (int(history_id),))
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise
        return msg
