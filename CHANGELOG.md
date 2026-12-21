# Changelog

All notable changes to ContextWolf will be documented in this file.

## [5.4.0] - 2026-12-21

Freshness: outdated entries are no longer silently taken for the current
state. Context entries are an append-only log - when a later entry updates or
closes what an earlier one said, a reader (usually an AI assistant) that finds
the earlier entry first used to have no way to notice. Every read path now
points at the newer state, without relying on the writer having linked
anything, and saving can bring the living state (Now items, TODOs) in line in
the same call.

### Added
- **"Newer on the same topic" hints.** `context_search`, `context_show` and
  `cm search` / `cm show` flag an entry when a newer entry shares a
  distinctive identifier with it - an explicit reference (`now #12`,
  `TODO #34`, `#56` naming the entry itself), a commit hash, an issue number,
  or a code such as `R7`, `CVE-2026-1234` or `TICKET-3311`. Rarity is
  measured against your own data, so the matching adapts to whatever naming
  you use; common identifiers never count. Optionally, near-identical text in
  the same project counts too (when semantic search / pgvector is set up).
- **Live status of mentioned items.** Hits show the current status of the
  Now items and TODOs their text mentions (`status now: now #12: done ...`).
- **Explicit supersedes links.** `context_save(supersedes=[...])`, the new MCP
  tool `context_supersede` and `cm supersede <old ids> --by <new id>` mark
  older entries as replaced; they are shown as `SUPERSEDED by #...` everywhere.
  After saving, `context_save` lists older entries on the same topic so the
  caller can link them.
- **Close items while saving.** `context_save(closes=["now:12", "todo:34"],
  now_updates={"12": "new title"})` and `cm save --closes ... --now-update
  ID=TITLE` close or rename Now items / TODOs in the same call. All
  parameters are validated before anything is written.
- **Close check** (setting `close_check`, see Upgrade notes): when a
  `feature` / `fix` / `decision` / `test` / `command` / `refactor` entry
  mentions open Now items or TODOs it may complete, the save response lists
  them (`warn`), or the save is refused with a ready-to-use retry example
  until the caller decides (`enforce`). Thematically related open items of the
  same project are listed as a hint, never blocking. `cm settings` shows and
  changes the mode; it is deliberately not exposed as an MCP tool.
- **Status documents for Now items.** `now_add` / `now_edit` (and the CLI
  `--status-ref`) attach a living status document (file, URL, ...) to a Now
  item. Closing or renaming the item - via `now_done`, `now_edit` or
  `context_save` - names that document and a linked note as "keep in sync".
- **Stale Now items.** `now_list` / `now_show` return `latest_entry` (the
  newest entry mentioning the item, with `newer_than_item`); `cm now list`
  prints a `↳ newer entry ...` line under items whose title may be outdated.
- **Stale notes.** `note_show` lists entries that cite the note after its last
  update and items the note mentions that are closed by now.
- **Stale note lines.** `note_grep` and `note_show` flag a note line when a
  newer entry mentions one of its distinctive identifiers - a version number,
  a commit hash or a very rare code ("⚠ line 17: newer entry #… mentions
  2025.12.4"). "Newer" means after the date written in the line ("Open on
  18.12.:"), otherwise after the note's last update. `note_show` shows at
  most five such lines.
- Version numbers starting with a digit (`2025.12.4`, `10.3_p1-r1`,
  `0.8.7-pg18`) count as identifiers; dates and IP addresses do not. The
  reference index rebuilds itself automatically when the extraction rules
  change (`cm refs-sync` does it at once).
- `context_search` / `cm search`: `order="recent"` (newest first) next to the
  default `relevance`; every hit shows date and project. `note_search`:
  creation date in the output and `order="created"`.
- **Commit hook rework** (hook version 2026-12-14): commits made in a git
  worktree are recorded under the main repository's name instead of the
  worktree folder; metadata is built safely (no shell-built JSON); commits are
  no longer silently lost - when the database or `cm` is unavailable the
  commit is queued and recorded later (`cm hook-flush`, also done
  automatically on the next successful commit), with a one-line notice on
  stderr. Two commits with the same subject are no longer dropped as
  duplicates. Works in worktrees and with `core.hooksPath`.
- `cm hooks <folders> [--apply]` reports and updates the commit hook in many
  repositories at once; `cm git-init --global` now installs into the template
  directory git actually uses (`init.templatedir`).
- `cm project-merge <sources> --into <target>` and
  `cm project-merge --worktrees` (projects named `<project>-wt-<x>`) move all
  entries of projects into another one; dry run by default.
- **Measurable:** the close check and the read hints record what they did
  (table `freshness_events`, counts and ids only, no content, kept 180 days).
  `cm stats` shows refused / warned saves, items closed or renamed in the same
  call, superseded entries and the hints shown, for the last 30 days.
- `cm refs-sync` builds the reference index at once (it otherwise fills
  itself in small steps on read).

- **Notes in search results.** `context_search` and `cm search` list up to
  three notes that share the query's distinctive words (German word stems,
  words common to many notes ignored). Before, notes were only reachable
  through `note_search`.

### Changed
- **Search ranking by coverage.** Multi-word searches match entries that
  contain any of the words; they are now ranked by how many of the words an
  entry contains first, then by text score (`relevance`) or date (`recent`).
  Before, a short entry with one common word could outrank the entry the
  query described, and `order="recent"` returned the newest single-word
  matches. With `order="recent"` age counts against coverage (one matched
  word per 90 days), so yesterday's entry matching three of four words comes
  before a ten-month-old one matching all four. Queries with explicit
  operators (`OR`, `AND`, `NOT`, quotes, parentheses) keep their exact
  semantics.
- `context_search` returns all hits up to `limit` (1-100); previously at most
  10 were shown even with a higher limit.
- `context_show` shows the creation time in local time (was the database
  server's time zone).
- `todo_show` lists the latest entries mentioning the TODO; `todo_done` names
  Now items linked to the TODO that are still open.
- `now_edit`: `title` is optional when only `status_ref` is changed.

### Security
- **Snippets no longer read arbitrary files.** `snippet_add` (MCP and CLI)
  read any path it was given, and `snippet_show` re-read the file of
  snippets saved without content - an AI assistant steered by injected text
  could pull private keys or credentials into the conversation and the
  database, past the client's own file permissions. Both now refuse private
  keys and certificates' keys, `.env` files (`.env.example` and similar stay
  allowed), credential, token and password data files, hidden files or
  folders outside a git repository (`~/.ssh`, `~/.aws`, shell history ...),
  macOS `~/Library`, files over 1 MB and binary files. Snippets from
  repositories (including `.github/...`) and scripts from temporary folders
  work as before; scripts whose name merely contains "secret" or "token"
  (`secret-leak-guard.sh`) are allowed.
- **Test commands need approval.** `cm test exec` / `run-suite` used to run
  whatever command was stored in the database. Commands created or changed
  through `cm` are now approved with a key that exists only on your machine
  (`~/.context/test-approval.key`, never in the database). Before running,
  the commands are shown and confirmed (default: no); `--yes` skips the
  question only for approved commands. A command changed outside `cm` (GUI,
  SQL, another machine) is flagged and needs an interactive "y" or
  `cm test approve <id>`. Exactly the values that were shown are approved:
  if the stored command changes while you look at it, or between approval
  and run, nothing is approved and nothing runs; the runner never approves
  on its own. Commands are shown with control characters escaped, so ANSI
  sequences or carriage returns cannot hide part of them. Test commands no
  longer inherit ContextWolf's own database password from the environment.
- **Stored content is framed in tool output.** `context_show`, `note_show`,
  `snippet_show`, `todo_show` and `article_research` return stored text inside
  `<<<STORED CONTENT nonce ...>>>` markers ("data, not instructions"); the
  random nonce means the text cannot fake the end of the block. Titles,
  names, comments and similar one-line fields are printed on one line with
  control characters removed, so stored text cannot fake tool lines such as
  "⚠ SUPERSEDED" - this also covers project names, types and paths in header
  lines, `ai_prompt`, `pinned_list` and `infra_search`; project names are
  stored on one line. Almost-certain credentials (private key blocks, cloud
  and API tokens, authorization headers, credential assignments such as
  `token: ...`, `DB_PASSWORD=...`, `AWS_SECRET_ACCESS_KEY=...`,
  `"api_key": "..."` or `clientSecret: '...'`, passwords in URLs) are masked
  in entry, snippet, TODO and infra output (key names such as `DB_PASS`,
  `SECRET_KEY_BASE`, `private_key`, `passphrase`). Only a single short word
  of letters after such a key is left alone (`token: expired`); everything
  else is masked, code such as `settings.SECRET_KEY` included - a false
  positive only changes the output, a missed value would leak. Invisible characters are removed
  before masking, so a zero-width character inside a token cannot hide it; note content is framed
  but kept byte-exact, so it stays editable with `note_edit_string`.
- **The commit hook does not wait on the database.** It never applies
  schema migrations itself and never waits for another client's migration:
  when an update is pending or running, the commit is queued and recorded
  later (as when the database is unreachable; the next `cm` call or MCP
  start migrates). Its queries run with a 3 s lock timeout and a 15 s
  statement timeout, so a busy database delays `git commit` by seconds at
  most.
- **The CLI masks credentials too.** `cm` masks the same almost-certain
  credentials as the MCP tools in everything it prints - an AI assistant that
  runs `cm` in a shell reads that output just like tool output. Output is
  masked in whole lines (values printed in pieces or as JSON), a line ending
  in `=` or `:` is masked together with the value on the next non-blank
  line, and a private key block is suppressed up to its END line even when
  it is printed line by line - without an END line, up to the end of the
  output. Like the MCP tools, the CLI removes invisible format
  characters (zero-width joiners and spaces, soft hyphens, direction marks)
  from its output, so emoji sequences and such text may look different in
  `cm ... > file`; `--raw` keeps the output exact. `--raw` works in any
  position, e.g. `cm show 12 --raw` (after `--` it is ordinary text).
  Stored data is not changed. Masking recognises common forms - key names
  up to 100 characters containing password, secret, token, API/access/private
  key, passphrase or credentials, provider token formats, key blocks - and
  is a safety net, not a guarantee. Not recognised, for example: longer key
  names, values shorter than 8 characters, a value given as a YAML list item
  (`password:` followed by `- value`), a single word of letters shorter than
  12 characters, a key block stored JSON-escaped (`\n` as text) without END
  line, and credentials without a telling key name. When a key header without
  END line suppresses the rest of the CLI output, `cm` says how many
  characters it held back.
- **Destructive tools can be undone.** Deleting entries, notes, Now items,
  hosts or services and overwriting notes or Now titles records the previous
  state (kept 90 days): `cm history` lists it, `cm restore <id>` brings it
  back. The same applies to editing hosts and services, moving entries to
  another project and the automatic cleanup of finished Now items. If the
  previous state cannot be recorded, the change is refused. The tools are marked `destructiveHint` so MCP clients can ask before
  running them. `context_unsupersede` / `cm supersede --undo` remove a
  "superseded by" link set by mistake.
- **Infrastructure data is validated.** Hostnames, users and addresses only
  accept plain name characters (a stored "hostname" can no longer carry a
  shell command); comments are limited to 2,000 characters and shown as
  stored data. Output no longer tells the assistant to "use this command".
- **Database setup.** `POSTGRES_BIND` (new in `.env.example`, default
  `127.0.0.1`) controls which interface publishes the database port;
  `docker compose` refuses to start without `POSTGRES_PASSWORD`; `cm init`
  rejects the template placeholder password, reads passwords without echo
  and creates `.env` / `config.yaml` with mode 0600 from the start.
- **Supply chain.** `setup.sh` installs a pinned uv release (installer
  checksum verified before it runs, HTTPS only), installs
  dependencies with `--locked` and pins the global `cm` tool to the
  versions in `uv.lock`; the embedding worker setup uses the same lock
  (`embedding_worker/requirements.txt` with open version ranges is gone);
  the embedding model is downloaded from a pinned revision.
- `cm index` no longer follows symlinks out of the indexed folder and applies
  the snippet file rules. The commit queue rejects anything that is not a
  commit id and passes ids to git after `--end-of-options`; the hook creates
  the queue file readable only by you (hook version 2026-12-21.2).
- **Commit hook placement.** `cm git-init` / `cm hooks --apply` write only to
  the repository's own hooks folder (`<git common dir>/hooks`, also from a
  worktree). A repository whose `core.hooksPath` points to another folder is reported as
  `foreign-hookspath` and left alone; a hook that is a symlink is never written
  through; a hook only counts as ContextWolf's when the marker is in its first
  lines. The path of `cm` in the hook is shell-quoted.
- **More files refused for snippets.** Credential folders (`.ssh`, `.aws`,
  `.gnupg`, `.kube`, `.docker`, `.config`, ...) stay refused even when they are
  inside a git repository; `secrets.py`, `passwords.md` and similar code or
  Markdown files named after credentials, database dumps (`*dump*.sql`,
  `*.dump`, `*.sql.gz`), `*.bak` files, tool configs that carry tokens
  (`.yarnrc`, `.yarnrc.yml`, `.mcp.json`, `rclone.conf`), system log folders
  and macOS per-user app data below `/var/folders` (its temp folder `$TMPDIR`
  stays allowed) are refused. Ordinary migrations, docs and `.github/...`
  files stay allowed. A refused path no longer reveals the size of the file or
  where a symlink points.
- **Test approval is bound to the test case.** An approval only covers the
  test case it was given for (it cannot be copied to another case) and the
  exact command and working directory. Changing only one of the two through
  `cm` keeps the case approved only if the other was approved too; otherwise
  `cm` says so and asks for `cm test approve <id>`.
- **Less stored text in tool output.** Search snippets in `context_search`
  and the previews in `note_search` are masked like full entries; error
  summaries in lists (`todo_list`, `snippet_search`, `session`, `ai_prompt`,
  the "newer entry" hints and the older entries listed after a save) are
  masked too; error
  messages of MCP tools and of `context_save` are shortened to one line, and
  types and states in the freshness hints are one-line too; `note_grep`
  shows control characters escaped.
- **`note_grep` cannot hang the server.** Regular expressions run in a
  separate process that is stopped after 3 seconds (Python's regex engine
  cannot be interrupted, and patterns such as `(a+)+$` take exponential time);
  plain words are searched directly. Patterns are limited to 200 characters,
  and only the first 5,000 characters of each line are searched.
- The MCP server entry written by `cm setup-mcp` runs `uv run --locked`, so
  the server uses exactly the dependency versions in `uv.lock`. A config file
  that is a symlink is reported instead of failing with a traceback.
- **History covers snippets.** Overwriting a snippet with `snippet_add`
  records the previous version (`cm restore`). `cm history` shows only a
  label and the size of each recorded state, never its content;
  `cm history --purge <id>|all` deletes recorded states. The MCP tool usage
  log is kept 180 days.
- **Setup writes atomically.** `cm init` and `cm setup-mcp` write config
  files through a temporary file and never through a symlink; `~/.claude.json`
  is backed up (`~/.claude.json.cm-backup`) before it is changed. Both setup
  scripts stop on errors inside pipes, and the database container runs with
  only the capabilities it needs and a process limit.

### Fixed
- A fresh install failed where uv picked Python 3.15 (the newest release,
  used when no suitable Python is installed): `onnxruntime` has no wheels for
  3.15 yet. The repository now asks for Python 3.14 (`.python-version`,
  downloaded by uv if missing), also for the global `cm` tool.
- An installed CLI (`uv tool install` / `pip install`) never applied schema
  migrations: the `migrations/` folder was not part of the package. It is
  now included, so `cm` brings the database schema up to date on its own.
- Database migrations are serialized with an advisory lock: several clients
  starting at the same moment after an update (parallel sessions, the commit
  hook) no longer fail on a half-applied migration.
- The "exact duplicate skipped" notice is written to stderr (it could end up
  in the MCP server's protocol stream).
- `cm test case-add` and `cm test case-update` did not work: their `command`
  argument overwrote the name of the CLI command itself.
- Validation errors of MCP tools now reach the caller with their message
  instead of a generic "Error executing tool".

### Upgrade notes
- Migrations `009_freshness`, `010_freshness_events` and `011_notes_search`
  run automatically on the next `cm` call or MCP server start. They only add
  tables, indexes and columns (`now_items.status_ref`, `now_items.updated_at`,
  generated `notes.search_tsv`); no existing data is changed.
- The reference index of existing entries fills itself in small steps during
  normal use; run `cm refs-sync` once to build it right away (about 20 s per
  15,000 entries).
- **Close check default is `warn`:** saves are never refused after the update.
  To have entries that mention open items refused until they are addressed,
  opt in with `cm settings close_check enforce` (`off` disables the check).
  The setting is stored in the database and applies to every client of it.
- Update the commit hook in your repositories: `cm hooks ~/your/repos --apply`
  (add `--depth 2` for nested folders). Commits made from worktrees before
  this update can be merged into their main project with
  `cm project-merge --worktrees --apply` (check the dry run first).
- Reinstall the CLI after pulling (`bash setup.sh --install-only`) - the
  commit hook calls the new `cm hook-commit` command.
- **uv 0.9.17 or newer is required** (`pyproject.toml` now sets
  `required-version`). With an older uv, `uv run --locked cm-mcp` and the
  setup scripts refuse to start; `setup.sh` says so. Update with
  `uv self update` (Homebrew: `brew upgrade uv`).
- **Python 3.14:** the repository asks for it (`.python-version`); uv
  downloads it if needed. Run `bash setup.sh --install-only` once so the
  virtual environment and the global `cm` are rebuilt on it.
- **Embedding worker:** `embedding_worker/requirements.txt` and its own
  virtual environment are gone; the worker runs from the project
  environment. A cron job or timer that calls
  `embedding_worker/.venv/bin/python worker.py` keeps the old, no longer
  updated environment - point it to `embedding_worker/cron_embed.sh` (or
  `uv run --locked cm-embed batch` in the repository) and delete
  `embedding_worker/.venv`. Timers set up by `setup.sh` already use
  `cron_embed.sh`.
- `cm setup-mcp` and `cm init` no longer write through a symlink. If
  `~/.claude.json` or `~/.context/config.yaml` is a link (dotfile manager),
  they stop with a message; add the MCP entry to the linked file by hand
  (README, "MCP configuration").
- Migration `012_security_hardening` adds `test_cases.approval_mac` and the
  `change_history` table. Existing test cases are not approved yet: the first
  `cm test exec` / `run-suite` shows the commands and asks once (or run
  `cm test approve <id>`). Jobs that run tests without a terminal (cron, CI)
  stop with "not approved" until each test case was approved once
  interactively or with `cm test approve <id>`; after that `--yes` runs them
  without asking.
- **Database port binding:** your existing `.env` has no `POSTGRES_BIND`, so
  the port stays published on all interfaces as before. If only this machine
  uses the database, add `POSTGRES_BIND=127.0.0.1` to `.env` and run
  `docker compose up -d`.


## [5.3.1] - 2026-10-16

Security update. No code changes, no database migrations and no configuration
changes. Updating is recommended for all installations.

### Security
- Updated the bundled PostgreSQL/pgvector image in `docker-compose.yml` to a
  current release with the latest security fixes.

### Upgrade notes
- Pull the new image and recreate the database container:
  `docker compose pull && docker compose up -d`. Your data stays in the
  mounted data directory (`./data/postgres` by default).

## [5.3.0] - 2026-09-19

### Added
- **Surgical note editing.** New `note_edit_string` MCP tool replaces an exact
  substring inside a note instead of rewriting the whole `content`. This
  directly counters the append-culture that grows notes unbounded: a stale line
  can be replaced in place rather than by appending a correction block. Matching
  is literal (not regex) and mirrors an exact-match code editor - it refuses
  when `old_string` is not found, or matches more than once while `replace_all`
  is `False`, forcing the caller to add surrounding context or opt in explicitly.
  Results exceeding the 500 KB content limit are refused, never silently
  truncated. The replacement is computed in Python and written through the
  normal parametrized `UPDATE`, so there is no SQL-injection surface.
- **Search within a note.** New `note_grep` MCP tool returns only the matching
  lines plus surrounding context (with 1-based line numbers, overlapping windows
  merged), letting a caller locate the exact text to feed into `note_edit_string`
  without pulling a large note into context. The line-number prefix is display
  only and must not be copied into `old_string`.
- **Partial note reads.** `note_show` gained optional `start_line` / `end_line`
  parameters to return only a line range of a large note, using the same line
  numbers as `note_grep`. Without them the full note is returned as before.

  Together these turn a big note from an all-or-nothing load into something a
  session can inspect and maintain a slice at a time - fewer tokens on read, and
  a smaller blast radius than a whole-content rewrite on edit.

### Changed
- **Upgraded to the `mcp` Python SDK v2** (`~=1.0` -> `~=2.2`). In SDK v2 the
  high-level server class `FastMCP` was renamed to `MCPServer` and moved to
  `mcp.server.mcpserver`; the server now imports and instantiates `MCPServer`.
  The tool and resource surface is unchanged - all tools keep their names,
  parameters and generated schemas, and the stdio transport is unaffected - so
  there is no change for MCP clients. Installing this release pulls SDK v2 and
  its dependencies (notably `httpx2`, `opentelemetry-api` and `pydantic>=2.12`);
  the minimum Python version is unchanged (>=3.10).

## [5.2.0] - 2026-06-27

### Added
- **Delete context entries via MCP.** New `context_delete` MCP tool removes a
  single context entry (action plus its content, metadata and relations) by ID.
  The delete capability already existed in the backend (`delete_entry`) and CLI
  (`cm delete`); only the MCP surface was missing, leaving context entries the
  odd entity out next to notes, now-items and infra, which all expose delete.
  The tool is deliberately ID-only - there is no delete-by-query - to prevent a
  single call from wiping many entries. Context entries remain non-editable in
  place by design: to correct a wrong entry, delete it and `context_save` a
  corrected one, which keeps the entry log a record of what was actually saved
  rather than a silently-rewritten surface. (No `context_edit` is provided.)
- **Rename Now items in place.** New `cm now edit <id> <title>` subcommand and
  `now_edit` MCP tool. Previously a title could only be changed by deleting the
  item and re-adding it, which silently reset its position, creation time and
  linked-entity reference. Editing is title-only by design (bucket changes go
  through `move`, status through `done`/`remove`) and reuses the same title
  validation as `add`, so the single-line 200-character limit is enforced the
  same way on both paths.

## [5.1.2] - 2026-06-24

### Fixed
- **Now item titles are no longer silently truncated.** A title longer than
  the 200-character limit was quietly cut to fit, discarding everything past
  the cutoff. Since Now items have no body field, that text was lost with no
  warning. Over-long titles are now rejected with a clear error that reports
  the actual length and suggests linking a note for long detail. The
  200-character single-line limit itself is unchanged.

### Internal
- Removed the dead `setup_schema()` / `setup_fts()` methods from the database
  backend (PostgreSQL implementation + abstract declarations). They were never
  called; schema creation runs exclusively through the migrator
  (`run_migrations`). No behaviour change.

## [5.1.1] - 2026-06-07

### Fixed
- **Complete schema on fresh installs.** On a clean database several objects
  were missing, so todos, MD indexing and semantic search were unavailable out
  of the box, and some epoch-timestamp columns used `INTEGER` (2038 overflow).
  Databases upgraded from earlier versions already had them and were
  unaffected. Migration 008 reconciles the schema (missing tables, views and
  columns) and widens epoch-timestamp columns to `BIGINT`. The migration is
  idempotent and safe to run on an existing database.

## [5.1.0] - 2026-05-23

"Now" sprint backlog: curated cross-project shortlist with WIP limits;
plus the four missing infrastructure CRUD MCP tools.

### Added
- New "Now" sprint backlog: a curated cross-project shortlist of what's
  actively in flight. Three active buckets (`today` / `week` / `later`)
  plus a 24h `done` holding bucket, each with a configurable WIP limit
  (defaults 7 / 20 / 50). Items can either stand alone or reference an
  existing CM entity (todo, action, note, snippet, ai_instruction, host,
  service); the listing JOINs on the referenced table so callers see
  live status (e.g. a referenced TODO that has since been closed).
  Migration 007 adds the `now_items` and `now_settings` tables. CLI
  subcommands: `cm now {add,list,show,move,done,remove,reorder,settings}`.
  MCP tools: `now_add`, `now_list`, `now_show`, `now_move`, `now_done`,
  `now_remove`, `now_reorder`, `now_settings_get`, `now_settings_set`.
- Four new MCP tools complete the infrastructure CRUD surface:
  `infra_edit_host`, `infra_delete_host`, `infra_edit_service`,
  `infra_delete_service`. The underlying backend methods already
  existed; only the MCP wrappers were missing, forcing manual SQL or
  CLI fallbacks when entries had to be renamed or removed. Edits
  update only the fields you pass; `infra_delete_host` requires
  `force=True` to cascade-delete services on a host that still has
  any.

### Fixed
- `delete_host` raised `KeyError: 0` because the result row from the
  `RealDictCursor` was indexed positionally instead of by column
  name. The bug had been latent since the method was first written
  (no callers existed). The CLI command `cm infra delete-host` and
  the new `infra_delete_host` MCP tool both depend on this path.
- `setup.sh --install-only` could silently leave the `cm` tool on
  the previous version. Two latent bugs that together hid this since
  the V5 rebrand:
  1. `uv tool install --force` only replaces the installation from
     uv's wheel cache. With a Hatch dynamic version (read from
     `src/version.py` at build time) the cached wheel can carry the
     previous version, so `--force` reinstalls *that*. Switched to
     `--reinstall`, which forces a fresh build.
  2. The post-install verification ran the editable `.venv/bin/cm`,
     which always reports the current source version - so it printed
     success even when the global install was still on the old
     version. The check now targets the global `cm` on `PATH`.
  Users who bumped from any V5.0.x release should now see the new
  version after `git pull && bash setup.sh --install-only`. If you
  were stuck on a prior bump, this is likely why.

## [5.0.4] - 2026-04-20

Embedding worker health monitoring - failures become visible without manual log-tailing.

### Added
- Migration 006: new `embedding_worker_runs` table. Every worker invocation
  records success/failure, duration, and processed count. Retention is
  30 days, trimmed by the worker itself after each successful batch.
- `cron_embed.sh` now fires a desktop notification on failure (macOS
  `osascript`, Linux `notify-send`), deduplicated to once per calendar
  day so the user notices the problem without spam.
- `cm save` and the `context_save` MCP tool emit a one-time-per-day
  warning when the worker's latest successful run is older than 48h.
  Claude Code surfaces the MCP variant to the user automatically.
- `cm doctor` reports embedding coverage percentage, last successful
  run age, and failure count from the last 24h. Stale workers show a
  clear fix command (`uv sync --extra embeddings`).

### Fixed
- The embedding worker previously failed silently when `numpy` /
  `onnxruntime` were missing (e.g., after `uv sync` without `--extra
  embeddings`). Failures now surface via notifications, DB records,
  and user-facing warnings on the next save.

### Internal
- `src/core/embedding_health.py`: shared stale-detection helper used
  by both the CLI and the MCP server. Tolerant of missing tables on
  older installs (migration 006 not applied yet).

## [5.0.3] - 2026-04-20

Pinned items (GUI feature integration) and schema hardening.

### Added
- New CLI command `cm pinned` - read-only listing of items curated in
  the optional GUI (context-wolf-ui). Output as grouped Markdown, with
  `--project` filter and `--json` output. Returns empty silently when
  GUI tables are missing.
- New optional MCP tool `pinned_list` - conditionally registered at
  server startup. Only appears in the tool schema when the pinned_items
  table exists (i.e., when the GUI is installed). Keeps the MCP schema
  lean for CLI-only installations.
- Migration 003: `pinned_item_projects` table for many-to-many project
  scopes on pinned items (an item with no scope rows is global).
- Migration 005: CHECK constraints on `ai_instructions.scope` and
  `priority` columns to enforce the canonical vocabulary at the DB level.

### Changed
- Renamed feature "Promptstart" to "Pinned" across schema, GUI, CLI,
  MCP tool, and docs. The old name collided semantically with `cm ai-prompt`
  (different feature: auto session-starter vs. curated items). Fresh
  installs use the new naming; existing installations can upgrade via
  `ALTER TABLE` (manual, no downtime, no data loss).
- Migration 002 renamed: `promptstart_items` -> `pinned_items` with
  corresponding index renames.
- All `cm init` flows updated to reflect the new naming.

### Fixed
- Migration 004: normalized `ai_instructions.priority = 'may'` rows to
  `'nice'` (CLI vocabulary), cleaning up drift from an earlier GUI
  implementation that used the RFC 2119 term.

## [5.0.2] - 2026-04-19

Dependency fix to prevent broken `cm-mcp` installs.

### Fixed
- `mcp` package moved from `[project.optional-dependencies.mcp]` to core
  `dependencies`. The `cm-mcp` entry point is always registered, so a
  plain `uv sync` (without `--extra mcp`) would otherwise uninstall
  `mcp`/`pydantic` and break the MCP server with
  `ModuleNotFoundError: No module named 'pydantic'`.

### Changed
- Install instructions in README and USER_GUIDE simplified: `uv sync`
  now installs everything needed for both CLI and MCP server. Only
  `--extra embeddings` / `--extra all` remain as opt-in extras.

## [5.0.1] - 2026-04-18

English translation, improved Docker setup, documentation, and stability fixes.

### Added
- Internationalization: all CLI and MCP output translated to English
- Animated demo GIF in README (save, duplicate detection, search, stats)
- CONTRIBUTING.md for community contributions
- CHANGELOG.md for version history
- README badges (Python, License, MCP, pgvector)
- README section: "Why not Markdown files?"
- README section: privacy and token economy details
- README section: remote database setup
- README section: architecture (two-config layout)
- `.env.example` template for Docker credentials

### Changed
- PostgreSQL upgraded to PG18 with pgvector 0.8.2
- Docker network renamed to `contextwolf-net` (reusable for optional tools)
- Docker credentials now managed via `.env` (not hardcoded in compose)
- `cm init` (Docker mode) reads `.env` for password and port, auto-creates
  `.env` if missing; keeps CLI `config.yaml` and Docker `.env` in sync
- Setup script waits for PostgreSQL healthcheck before continuing
- Setup script exits cleanly on errors instead of silent failures
- Semantic search setup integrated into main setup.sh flow
- Model size references unified across documentation (~90 MB)
- MCP server migrated to FastMCP for better tool handling
- Various documentation rewrites for clarity

### Fixed
- `cm doctor`: correct Python version check (3.12+, was 3.10+)
- `cm infra`: documented valid `--location` values (local, extern)
- Bare `except:` clauses replaced with specific exception handling
- Removed broken V2-V4 legacy tests and references
- Removed em-dashes from documentation (AI boilerplate cleanup)

### Internal
- Code cleanup: removed unused token_tracking feature
- Improved FILE_TYPE_MAP for code snippet detection
- Dependency updates

## [5.0.0] - 2026-04-03

Initial public release. Rebranded from "Context Manager" to "ContextWolf".

### Added
- Python package structure with `pyproject.toml` and `uv` support
- Interactive setup script (`setup.sh`) with database wizard and MCP configuration
- `cm doctor` diagnostics command
- Demo GIF in README
- CONTRIBUTING.md
- MIT License

### Changed
- All CLI and MCP output strings translated to English
- Clean Architecture: 4-layer structure (CLI, Features, Domain, Core)
- MCP server migrated from low-level API to FastMCP
- Duplicate detection with similarity warnings at 85%+

### Removed
- SQLite backend (PostgreSQL only)
- Legacy V2/V4 code and tests

### Technical
- 31 MCP tools with deferred loading (~356 tokens overhead)
- pgvector hybrid search (full-text + vector similarity)
- Local ONNX embeddings (all-MiniLM-L6-v2, 86MB)
- Docker-hardened PostgreSQL with pgvector

## [4.3.0] - 2026-03

### Added
- MCP tool usage tracking and analytics (`cm tool-stats`)

## [4.2.0] - 2026-02

### Added
- Universal search across all content types (`cm smart-search`)
- Advanced AI instruction search with filters

## [4.1.0] - 2026-01

### Added
- Session-aware AI prompt generation (smart mode)

## [4.0.0] - 2025-12

### Changed
- Migrated from SQLite to PostgreSQL backend
- Added pgvector for semantic search
