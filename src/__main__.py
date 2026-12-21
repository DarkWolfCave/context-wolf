"""
ContextWolf - Main Entry Point

Usage:
    python3 -m src save "Implemented feature X"
    python3 -m src search "database"
    python3 -m src ai --quick
"""

import sys

from .core.database import Database
from .core.config import Config
from .cli.parser import create_parser
from .cli.handlers import CommandHandlers, dispatch_command


class _MaskingStream:
    """Text stream wrapper that masks credentials in everything written.

    The CLI prints stored content; an AI assistant that runs ``cm`` through a
    shell reads that output just like MCP tool output, so the same masking
    applies. Output is masked in whole lines:
    - writes are collected up to the last line break (print("password:",
      value) and json.dump() write in pieces);
    - a line that ends in ":", "=" or "=>" is held back (with blank lines
      after it) until a non-blank line arrives, so "DB_PASSWORD=" printed on
      its own line and the value on a later line are masked together;
    - from a "BEGIN ... PRIVATE KEY" line on, everything is suppressed up to
      the END line - to the end of the output if there is none - even when
      the block is printed one line per print().
    flush() (also on exit and before input()) masks and writes what is left.
    ``--raw`` turns it off.
    """

    _MAX_PENDING = 1 << 20   # never hold more than 1 MB back
    _OPEN_ASSIGNMENT = None

    def __init__(self, stream):
        import re
        self._stream = stream
        self._pending = ""
        self._in_key = False
        self._key_dropped = 0
        if _MaskingStream._OPEN_ASSIGNMENT is None:
            _MaskingStream._OPEN_ASSIGNMENT = re.compile(r"(?:=>|[:=])[ \t]*[\"']?[ \t]*\r?\n?\Z")

    def _emit(self, text):
        from .core.framing import _KEY_BEGIN_RE, _KEY_END_RE, mask_secrets
        out = []
        while text:
            if self._in_key:
                end = _KEY_END_RE.search(text)
                if end:
                    text = text[end.end():]
                    self._in_key = False
                    continue
                # no END line yet: keep suppressing, up to the end of the
                # output if need be - a lost display beats a leaked key
                self._key_dropped += len(text)
                return self._write_out(out)
            begin = _KEY_BEGIN_RE.search(text)
            if begin and not _KEY_END_RE.search(text, begin.end()):
                # block continues in later writes: mask what came before it,
                # then drop everything up to its END line
                out.append(mask_secrets(text[:begin.start()])[0])
                out.append("[masked private key]\n")
                self._in_key, self._key_dropped = True, 0
                text = text[begin.end():]
                continue
            out.append(mask_secrets(text)[0])
            break
        self._write_out(out)

    def finish(self):
        """At exit: flush, and say so when a key block without END line
        swallowed the rest of the output."""
        self.flush()
        if self._in_key:
            try:
                self._stream.write(
                    f"[{self._key_dropped} characters suppressed after a private key header "
                    "without END line - use --raw to see them]\n")
                self._stream.flush()
            except (ValueError, OSError):
                pass

    def _write_out(self, parts):
        data = "".join(parts)
        if data:
            self._stream.write(data)

    def write(self, text):
        if not isinstance(text, str):
            return self._stream.write(text)
        self._pending += text
        cut = self._pending.rfind("\n")
        if cut >= 0 and len(self._pending) <= self._MAX_PENDING:
            # hold back the last non-blank complete line (and blank lines
            # after it) when it ends in an assignment: its value follows
            line_end = cut
            while line_end >= 0:
                start = self._pending.rfind("\n", 0, line_end) + 1
                line = self._pending[start:line_end + 1]
                if line.strip():
                    if self._OPEN_ASSIGNMENT.search(line):
                        cut = start - 1
                    break
                line_end = start - 1
        if cut >= 0 or len(self._pending) > self._MAX_PENDING:
            end = cut + 1 if cut >= 0 else len(self._pending)
            chunk, self._pending = self._pending[:end], self._pending[end:]
            self._emit(chunk)
        return len(text)

    def flush(self):
        chunk, self._pending = self._pending, ""
        try:
            self._emit(chunk)
            self._stream.flush()
        except (ValueError, OSError):
            pass  # stream already closed (interpreter shutdown, closed pipe)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _install_masking(argv) -> bool:
    """Remove --raw from argv (any position); mask stdout/stderr unless given.
    Returns True when output stays raw."""
    # only whole arguments count, and nothing after "--" (cm save -- --raw
    # saves the text "--raw")
    end = argv.index("--") if "--" in argv else len(argv)
    raw = "--raw" in argv[1:end]
    if raw:
        argv[1:end] = [a for a in argv[1:end] if a != "--raw"]
    else:
        import atexit
        sys.stdout = _MaskingStream(sys.stdout)
        sys.stderr = _MaskingStream(sys.stderr)
        atexit.register(sys.stdout.finish)
        atexit.register(sys.stderr.finish)
    return raw


def main():
    """
    Main entry point for ContextWolf.

    Architecture:
    1. Parse arguments
    2. Initialize database and config
    3. Create all managers
    4. Dispatch command to handler

    Clean dependency flow:
    CLI → Features → Domain → Core
    """
    _install_masking(sys.argv)
    parser = create_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Commit hook commands manage their own (short-timeout) connection and
    # must never fail a commit - they run before the regular DB init.
    if args.command in ('hook-commit', 'hook-flush'):
        from pathlib import Path
        from .features.git_integration import hook_commit, flush_queue
        if args.command == 'hook-commit':
            sys.exit(hook_commit(Path(args.repo_dir)))
        stats = flush_queue(quiet=args.quiet)
        sys.exit(1 if stats["failed"] else 0)

    # Setup commands run WITHOUT database connection
    if args.command in ('init', 'doctor', 'setup-mcp'):
        from .cli.setup_commands import cmd_init, cmd_doctor, cmd_setup_mcp
        commands = {'init': cmd_init, 'doctor': cmd_doctor, 'setup-mcp': cmd_setup_mcp}
        commands[args.command](args)
        sys.exit(0)

    try:
        # Initialize infrastructure
        config = Config()
        db = Database()

        # Create handlers (which initialize all managers)
        handlers = CommandHandlers(db, config)

        # Dispatch to appropriate handler
        dispatch_command(args, handlers)

    except KeyboardInterrupt:
        print("\n\n⚠️  Aborted")
        sys.exit(130)
    except Exception as e:
        print(f"\n❌ Error: {e}")
        if '--debug' in sys.argv:
            raise
        sys.exit(1)
    finally:
        # Clean up database connection
        try:
            db.close()
        except Exception:
            pass


if __name__ == '__main__':
    main()