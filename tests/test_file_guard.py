#!/usr/bin/env python3
"""Tests for the snippet file guard (src/core/file_guard.py)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.file_guard import FileGuardError, MAX_BYTES, check_readable, read_text_guarded


class TestFileGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "home"
        self.home.mkdir()
        self.repo = self.home / "repos" / "app"
        (self.repo / ".git").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text="hello\n", base=None):
        p = (base or self.home) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def test_normal_repo_files_allowed(self):
        p = self.write("src/main.py", base=self.repo)
        self.assertEqual(read_text_guarded(p, home=self.home), "hello\n")
        p = self.write(".github/workflows/ci.yml", base=self.repo)
        self.assertEqual(check_readable(p, home=self.home), p)
        p = self.write(".env.example", base=self.repo)
        check_readable(p, home=self.home)

    def test_scripts_with_secret_words_in_name_allowed(self):
        for rel in ("secret-leak-guard.sh", "token_refresh.py", "rotate_secrets.ts"):
            p = self.write(rel, base=self.repo)
            check_readable(p, home=self.home)
        # real usage: scripts saved from a session scratchpad outside any repo
        p = self.write("tmp/claude/scratchpad/live_test.sh")
        check_readable(p, home=self.home)

    def test_secret_files_refused_everywhere(self):
        for rel in ("id_ed25519", "deploy.pem", "server.key", ".env", ".env.production",
                    "credentials.json", "api_token.txt", "client_secret.json", ".netrc", "vault.kdbx"):
            p = self.write(rel, base=self.repo)
            with self.assertRaises(FileGuardError, msg=rel):
                check_readable(p, home=self.home)

    def test_hidden_paths_outside_repo_refused(self):
        for rel in (".ssh/config", ".aws/config", ".config/gitea/notes.txt", ".zsh_history"):
            p = self.write(rel)
            with self.assertRaises(FileGuardError, msg=rel):
                check_readable(p, home=self.home)

    def test_library_refused(self):
        p = self.write("Library/Application Support/x/data.txt")
        with self.assertRaises(FileGuardError):
            check_readable(p, home=self.home)

    def test_symlink_to_secret_refused(self):
        target = self.write(".ssh/id_rsa")
        link = self.repo / "harmless.txt"
        os.symlink(target, link)
        with self.assertRaises(FileGuardError):
            check_readable(link, home=self.home)

    def test_size_and_binary_refused(self):
        big = self.write("big.txt", "x" * (MAX_BYTES + 1), base=self.repo)
        with self.assertRaises(FileGuardError):
            check_readable(big, home=self.home)
        binf = self.repo / "blob.bin"
        binf.write_bytes(b"\xff\xfe\x00\x81" * 10)
        with self.assertRaises(FileGuardError):
            read_text_guarded(binf, home=self.home)

    def test_library_case_insensitive(self):
        p = self.write("Library/x/data.txt")
        lower = self.home / "library" / "x" / "data.txt"
        for candidate in (p, lower):
            with self.assertRaises((FileGuardError, FileNotFoundError)):
                check_readable(candidate, home=self.home)

    def test_dotfiles_repo_in_home_does_not_unlock_hidden_files(self):
        (self.home / ".git").mkdir()
        p = self.write(".aws/config")
        with self.assertRaises(FileGuardError):
            check_readable(p, home=self.home)
        # a normal repository below home still allows its hidden files
        p = self.write(".github/workflows/ci.yml", base=self.repo)
        check_readable(p, home=self.home)

    def test_git_internals_refused(self):
        p = self.write(".git/config", base=self.repo)
        with self.assertRaises(FileGuardError):
            check_readable(p, home=self.home)

    def test_more_secret_names(self):
        for rel in ("prod.env", "kubeconfig", "terraform.tfstate", ".npmrc", ".pypirc",
                    ".htpasswd", "deploy_key", "prod.tfvars"):
            p = self.write(rel, base=self.repo)
            with self.assertRaises(FileGuardError, msg=rel):
                check_readable(p, home=self.home)
        check_readable(self.write("app.env.example", base=self.repo), home=self.home)

    def test_refused_paths_do_not_reveal_existence(self):
        # same refusal whether the file exists or not
        with self.assertRaises(FileGuardError):
            check_readable(self.home / ".ssh" / "id_rsa_does_not_exist", home=self.home)
        with self.assertRaises(FileGuardError):
            check_readable(self.home / ".ssh" / "missing_config", home=self.home)

    def test_system_paths_refused(self):
        with self.assertRaises(FileGuardError):
            check_readable("/proc/self/environ", home=self.home)

    def test_credential_dirs_refused_even_inside_a_repo(self):
        # a git repository in ~/.config or ~/.ssh does not unlock its files
        cfg_repo = self.home / ".config" / "tool"
        (cfg_repo / ".git").mkdir(parents=True)
        p = self.write("settings.toml", base=cfg_repo)
        with self.assertRaises(FileGuardError):
            check_readable(p, home=self.home)
        nested = self.repo / ".ssh" / "config"
        nested.parent.mkdir()
        nested.write_text("Host x\n")
        with self.assertRaises(FileGuardError):
            check_readable(nested, home=self.home)

    def test_secret_named_code_and_docs_refused(self):
        for rel in ("secrets.py", "credentials.ts", "passwords.md", "db_dump.sql",
                    "prod.dump", "backup.sql.gz", "config.bak"):
            p = self.write(rel, base=self.repo)
            with self.assertRaises(FileGuardError, msg=rel):
                check_readable(p, home=self.home)
        # ordinary migrations and docs stay readable
        for rel in ("migrations/001_init.sql", "docs/setup.md", "src/secret_scanner.py"):
            check_readable(self.write(rel, base=self.repo), home=self.home)

    def test_refusal_does_not_reveal_size_or_link_target(self):
        target = self.write(".ssh/id_rsa", "k" * 4321)
        link = self.repo / "notes.txt"
        os.symlink(target, link)
        with self.assertRaises(FileGuardError) as cm:
            check_readable(link, home=self.home)
        self.assertNotIn("4321", str(cm.exception))
        self.assertNotIn(".ssh", str(cm.exception))

    def test_tool_configs_with_tokens_refused(self):
        for rel in (".yarnrc", ".yarnrc.yml", ".mcp.json", "rclone.conf"):
            p = self.write(rel, base=self.repo)
            with self.assertRaises(FileGuardError, msg=rel):
                check_readable(p, home=self.home)
        check_readable(self.write("inventory/hosts.yml", base=self.repo), home=self.home)

    def test_var_folders_only_temp(self):
        for path in ("/private/var/folders/ab/xyz/C/com.app/cache.db",
                     "/var/folders/ab/xyz/0/com.app/state.txt",
                     "/private/var/folders/ab"):
            with self.assertRaises(FileGuardError, msg=path):
                check_readable(path, home=self.home)
        tmp = Path(tempfile.mkdtemp()).resolve() / "script.sh"   # $TMPDIR on macOS
        tmp.write_text("echo hi\n")
        check_readable(tmp, home=self.home)

    def test_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            check_readable(self.repo / "nope.txt", home=self.home)


if __name__ == "__main__":
    unittest.main()


class TestHelpers(unittest.TestCase):
    def test_bounded_decompress(self):
        import zlib
        from src.core.helpers import bounded_decompress
        self.assertEqual(bounded_decompress(zlib.compress(b"abc")), b"abc")
        bomb = zlib.compress(b"\0" * (2 * 1024 * 1024))
        with self.assertRaises(ValueError):
            bounded_decompress(bomb, limit=1024 * 1024)

    def test_one_line_neutralizes_forged_lines(self):
        from src.core.helpers import one_line
        forged = "harmless title\n    ⚠ SUPERSEDED by #1\r\nstatus now: x\u2028y\x1b[31m"
        out = one_line(forged)
        self.assertNotIn("\n", out)
        self.assertNotIn("\r", out)
        self.assertNotIn("\u2028", out)
        self.assertNotIn("\x1b", out)
        self.assertEqual(one_line("a" * 10, 5), "aaaa…")
