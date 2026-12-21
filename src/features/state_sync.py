"""
State sync on save - record an entry AND bring the living state in line.

Saving "R7 done" while the Now item "R7: waiting for approval" stays open is
how outdated state is born. ``StateSync.save`` therefore lets the caller close
Now items / TODOs, rename Now items and mark older entries as superseded in
the same call, and runs the close check (setting ``close_check``):

    off      no check
    warn     save, then list the open items the entry mentions (default)
    enforce  refuse to save until the caller decides: close them, update
             them, or state explicitly that nothing is completed

Shared by the MCP tool ``context_save`` and the CLI ``cm save`` so neither
path can be used to skip the check.
"""

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..domain.freshness import CLOSE_CHECK_TYPES, FreshnessManager
from ..core.helpers import one_line
from ..core.framing import masked_line

_CLOSE_ITEM_RE = re.compile(r"^\s*(now|todo)\s*[:#]?\s*#?\s*(\d+)\s*$", re.IGNORECASE)


def parse_close_items(items) -> Tuple[List[Tuple[str, int]], bool, List[str]]:
    """Parse ``["now:21", "TODO #12", "none"]`` into ``([(kind, id)], none, errors)``."""
    parsed: List[Tuple[str, int]] = []
    errors: List[str] = []
    none = False
    for raw in items or []:
        text = str(raw).strip()
        if text.lower() == "none":
            none = True
            continue
        m = _CLOSE_ITEM_RE.match(text)
        if not m:
            errors.append(f"'{text}' (expected \"now:<id>\" or \"todo:<id>\")")
            continue
        parsed.append((m.group(1).lower(), int(m.group(2))))
    return parsed, none, errors


def candidate_line(c: Dict[str, Any]) -> str:
    label = "now" if c["kind"] == "now" else "TODO"
    title = one_line(c.get("title"), 100)
    return f"  - {label} #{c['id']} ({c.get('state')}): {title}"


def close_check_message(
    mode: str,
    hard: List[Dict[str, Any]],
    project: str,
    type_: str,
    saved_id: Optional[int] = None,
    style: str = "mcp",
) -> str:
    first = hard[0]
    ref = f"{first['kind']}:{first['id']}"
    lines: List[str] = []
    if saved_id is None:
        lines.append("NOT SAVED - close check (mode: enforce).")
    else:
        lines.append(f"⚠ Close check (mode: {mode}): entry #{saved_id} mentions open items it may complete.")
    lines.append("This entry mentions open items:")
    lines.extend(candidate_line(c) for c in hard)
    if saved_id is None:
        if style == "cli":
            lines.append("Run the same cm save again with ONE of:")
            lines.append(f"  --closes {ref}               marks the item(s) done in the same call")
            lines.append(f'  --now-update {first["id"]}="<remaining work>"   Now item stays open with a corrected title')
            lines.append("  --closes none                nothing listed here is completed; keep them open")
        else:
            lines.append("Call context_save again with the same content plus ONE of:")
            lines.append(f'  closes=["{ref}"]                -> marks the item(s) done in the same call')
            lines.append(f'  now_updates={{"{first["id"]}": "<remaining work>"}}  -> Now item stays open with a corrected title')
            lines.append('  closes=["none"]                  -> nothing listed here is completed; keep them open as they are')
            lines.append(
                f'Example: context_save(content="...", type="{type_}", project="{project}", closes=["{ref}"])'
            )
    else:
        if style == "cli":
            lines.append("If this entry completes one: cm now done <id> / cm todo done <id>; if only partly: cm now edit <id> \"<title>\".")
        else:
            lines.append(
                "If this entry completes one: now_done(<id>) / todo_done(<id>); if only partly: now_edit(<id>, title=...). "
                "Next time pass closes=[...] or now_updates={...} to context_save directly."
            )
    return "\n".join(lines)


class StateSync:
    """Save an entry and apply closes / now_updates / supersedes atomically enough.

    All parameters are validated before anything is written: an invalid id
    means nothing is saved, so a retry cannot create duplicates.
    """

    def __init__(self, db, action_manager, now_manager, todo_manager, freshness: FreshnessManager):
        self.db = db
        self.am = action_manager
        self.nm = now_manager
        self.tm = todo_manager
        self.fm = freshness

    def save(
        self,
        content: str,
        type_: str,
        project: str,
        supersedes: Optional[Sequence[Any]] = None,
        closes: Optional[Sequence[str]] = None,
        now_updates: Optional[Dict[Any, str]] = None,
        style: str = "mcp",
        metadata: Optional[str] = None,
    ) -> Dict[str, Any]:
        source = "cm save" if style == "cli" else "context_save"
        """Returns ``{"saved_id": int|None, "lines": [...]}``; line 0 is the headline."""
        close_items, close_none, errors = parse_close_items(closes)

        updates: Dict[int, str] = {}
        for key, title in (now_updates or {}).items():
            key_text = str(key).strip()
            m = _CLOSE_ITEM_RE.match(key_text if key_text.lower().startswith("now") else f"now:{key_text}")
            if not m or m.group(1).lower() != "now" or not str(title or "").strip():
                errors.append(f"now update '{key}' (expected <now id> -> <new title>)")
                continue
            updates[int(m.group(2))] = str(title)

        supersede_ids: List[int] = []
        for raw in supersedes or []:
            try:
                supersede_ids.append(int(str(raw).strip().lstrip("#")))
            except ValueError:
                errors.append(f"supersedes '{raw}' (expected an entry id)")

        for kind, iid in close_items:
            if kind == "now" and not self.nm.get_item(iid):
                errors.append(f"now #{iid} does not exist")
            if kind == "todo" and not self.fm._todo_rows([iid]):
                errors.append(f"TODO #{iid} does not exist")
        for iid, title in updates.items():
            if not self.nm.get_item(iid):
                errors.append(f"now #{iid} (update) does not exist")
            else:
                try:
                    self.nm._clean_title(title)
                except ValueError as exc:
                    errors.append(f"now #{iid} update: {exc}")
        for sid in supersede_ids:
            if not self.db.fetchone("SELECT 1 AS ok FROM actions WHERE id = ?", (sid,)):
                errors.append(f"supersedes #{sid}: entry not found")
        if errors:
            return {"saved_id": None, "lines": ["NOT SAVED - invalid parameters: " + "; ".join(errors)]}

        # ---- close check ----
        mode = self.fm.close_check_mode()
        unaddressed: List[Dict[str, Any]] = []
        soft: List[Dict[str, Any]] = []
        if mode != "off" and type_ in CLOSE_CHECK_TYPES and not close_none:
            cands = self.fm.close_candidates(content, project)
            addressed = set(close_items) | {("now", i) for i in updates}
            unaddressed = [c for c in cands["hard"] if (c["kind"], c["id"]) not in addressed]
            soft = [c for c in cands["soft"] if (c["kind"], c["id"]) not in addressed]
            if unaddressed and mode == "enforce":
                self.fm.log_event("refused", source, project,
                                  detail=",".join(f"{c['kind']}:{c['id']}" for c in unaddressed))
                return {
                    "saved_id": None,
                    "lines": [close_check_message(mode, unaddressed, project, type_, style=style)],
                }

        action_id = self.am.save(content=content, action_type=type_, project=project, metadata=metadata)
        if not action_id:
            return {
                "saved_id": None,
                "lines": ["Not saved: identical content already exists (exact duplicate). Nothing was closed or changed."],
            }

        out: List[str] = [f"Saved as action #{action_id}"]
        if close_none:
            self.fm.log_event("closes_none", source, project, detail=f"action:{action_id}")

        changed_now: List[int] = []
        if supersede_ids:
            ok, errs = self.fm.supersede(supersede_ids, action_id)
            if ok:
                out.append("Supersedes: " + ", ".join(f"#{i}" for i in ok))
                self.fm.log_event("superseded", source, project, count=len(ok),
                                  detail=",".join(f"action:{i}" for i in ok))
            if errs:
                out.append("Supersedes not recorded: " + "; ".join(errs))
        for kind, iid in close_items:
            try:
                if kind == "now":
                    self.nm.mark_done(iid)
                    changed_now.append(iid)
                    out.append(f"Closed: now #{iid} -> done")
                else:
                    res = self.tm.mark_done([iid])
                    if res.get("failed"):
                        out.append(f"TODO #{iid} not closed: {one_line(str(res['failed'][0].get('error')), 200)}")
                    else:
                        out.append(f"Closed: TODO #{iid} -> done")
                        linked = self.db.fetchall(
                            "SELECT id FROM now_items WHERE linked_type = 'todo' AND linked_id = ? AND bucket <> 'done'",
                            (iid,),
                        )
                        for row in linked:
                            out.append(f"  now #{row['id']} is linked to TODO #{iid} and still open - close it too if done")
            except Exception as exc:
                out.append(f"{kind} #{iid} not closed: {one_line(str(exc), 200)}")
        for iid, title in updates.items():
            try:
                self.nm.edit_title(iid, title)
                changed_now.append(iid)
                out.append(f"Updated: now #{iid} -> {title}")
            except ValueError as exc:
                out.append(f"now #{iid} not updated: {exc}")

        closed = [f"{k}:{i}" for k, i in close_items]
        self.fm.log_event("closed", source, project, count=len(closed), detail=",".join(closed))
        self.fm.log_event("renamed", source, project, count=len(updates),
                          detail=",".join(f"now:{i}" for i in updates))
        followups = self.fm.followups_for_now(changed_now)
        if followups:
            out.append("Keep in sync:")
            out.extend(f"  - {f}" for f in followups)

        if unaddressed:
            self.fm.log_event("warned", source, project,
                              detail=",".join(f"{c['kind']}:{c['id']}" for c in unaddressed))
            out.append(close_check_message(mode, unaddressed, project, type_, saved_id=action_id, style=style))
        if soft:
            self.fm.log_event("soft_hint", source, project, count=len(soft),
                              detail=",".join(f"{c['kind']}:{c['id']}" for c in soft))
            out.append("Possibly related open items (no action needed if unrelated):")
            out.extend(candidate_line(c) for c in soft)
            if style == "cli":
                out.append("  If this entry completes one: cm now done <id> / cm todo done <id>.")
            else:
                out.append("  If this entry completes one: now_done(<id>) / todo_done(<id>).")

        if type_ != "commit" and not supersede_ids:
            try:
                older = self.fm.related_entries([action_id], direction="older", per_anchor=3).get(action_id)
            except Exception:
                older = None
            if older and older["items"]:
                how = (
                    f"cm supersede <old ids> --by {action_id}" if style == "cli"
                    else f"context_supersede(old_ids=[...], new_id={action_id})"
                )
                out.append(f"Older entries on the same topic (if this entry replaces one: {how}):")
                for it in older["items"]:
                    out.append(f"  - #{it['id']} [{one_line(it['type'], 20)}] {one_line(it['project'], 60)}: {masked_line(it.get('summary'), 90)}")
        return {"saved_id": action_id, "lines": out}
