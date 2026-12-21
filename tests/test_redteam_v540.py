"""Regression tests for the red-team review of v5.4.0 (v5.3.1..37144dd)."""

import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.framing import frame, mask_secrets, masked_line  # noqa: E402

VALUE = "Probe7Value-" + "x" * 8          # recognisable, not provider-shaped
PW = "pass" + "word"


class TestCredentialKeys(unittest.TestCase):
    def assertMasked(self, text):
        out, n = mask_secrets(text)
        self.assertGreaterEqual(n, 1, msg=f"not masked: {text.replace(VALUE, '<VALUE>')}")
        self.assertNotIn("Probe7Value", out)

    def test_prefixed_and_suffixed_keys(self):
        for key in ("DB_" + PW.upper(), "GITHUB_TOKEN", "SECRET_KEY", "AWS_SECRET_ACCESS_KEY",
                    "my-api-key", "auth_token", PW, PW.upper(), "api_key"):
            self.assertMasked(f"export {key}={VALUE}")

    def test_quoted_json_and_camel_case_keys(self):
        self.assertMasked(json.dumps({PW: VALUE}))
        self.assertMasked('{"api_key":"' + VALUE + '"}')
        self.assertMasked(f"clientSecret: '{VALUE}'")
        self.assertMasked(f"'{PW}' => '{VALUE}'".replace("=>", ":"))

    def test_more_key_forms(self):
        for key in ("SECRET_KEY_BASE", "DB_PASS", "private_key", "ACCESS_KEY", "passphrase",
                    "credentials", "SECRET_KEY_ID", "TOKEN_FILE", "secretKeyBase",
                    "spring.datasource." + PW):
            self.assertMasked(f"{key}={VALUE}")
        self.assertMasked(f"{PW} => '{VALUE}'")

    def test_key_name_length_limit(self):
        # key names up to 100 characters before the signal word are covered
        self.assertMasked("A" * 99 + "_" + PW.upper() + "=" + VALUE)
        self.assertMasked("A" * 41 + "_" + PW.upper() + "=" + VALUE)

    def test_values_with_dots_or_constant_shape_are_masked(self):
        # regression of a8ea4b6: these looked like "code" and leaked
        jwt_like = "eyJ" + "hbGciOiJ.eyJ" + "zdWIiOiJ4.abcdefgh"
        for text in (f"token={jwt_like}", f"{PW}=correcthorse.batterystaple",
                     f"DB_{PW.upper()}=HUNTER2_HUNTER2_XYZ", "api_key=" + "sk.live." + "hunter2xyzab",
                     f"{PW}=ALLCAPS_SECRET_VALUE", f"{PW}=correcthorsebattery"):
            out, n = mask_secrets(text)
            self.assertGreaterEqual(n, 1, msg=text.split("=")[0])
            self.assertEqual(out.split("=", 1)[1], "[masked credential]", msg=text.split("=")[0])

    def test_code_values_are_masked_too(self):
        # deliberate: a false positive only changes output (--raw), a false
        # negative leaks - code on the right-hand side is masked as well
        for text in ("secret_key=settings.SECRET_KEY", "api_key = os.environ.get('API_KEY')"):
            self.assertEqual(mask_secrets(text)[1], 1, msg=text)

    def test_no_false_positives(self):
        for text in ("bypass_cache=enabled", "passport_no: XY1234567",
                     "compass_heading=12345678", "author: Peter Muster 2026",
                     "tokenizer_config: bert-base-uncased-v2",
                     "secret-leak-guard: blocked 12 commands",
                     f"{PW}_hint: favourite colour 1234",
                     "token: abgelaufen", "secret: rotated",
                     "token_refresh(interval=3600)"):
            self.assertEqual(mask_secrets(text), (text, 0), msg=text)

    def test_zero_width_inside_key_or_value_is_masked(self):
        for text in (f"pass\u200bword={VALUE}", f"{PW}=Probe7\u200dValue-xxxxxxxx"):
            out, n = mask_secrets(text)
            self.assertEqual(n, 1)
            self.assertNotIn("Probe7", out)
            for wrapped in (frame(text, "t"), masked_line(text)):
                self.assertNotIn("Probe7", wrapped)
                self.assertNotIn("\u200b", wrapped)

    def test_long_word_runs_stay_fast(self):
        import time
        start = time.monotonic()
        mask_secrets("a" * 200_000 + " " + "b_" * 100_000)
        self.assertLess(time.monotonic() - start, 2)


class TestCliStream(unittest.TestCase):
    def setUp(self):
        import src.__main__ as cli_main
        self.cli = cli_main
        self.buf = io.StringIO()
        self.stream = cli_main._MaskingStream(self.buf)

    def test_print_in_pieces(self):
        print(f"{PW}:", VALUE, file=self.stream)
        self.stream.flush()
        self.assertNotIn("Probe7Value", self.buf.getvalue())

    def test_json_dump(self):
        json.dump({"user": "a", PW: VALUE}, self.stream, indent=2)
        self.stream.write("\n")
        self.assertNotIn("Probe7Value", self.buf.getvalue())

    def test_key_block_printed_line_by_line(self):
        begin = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
        end = "-----END OPENSSH " + "PRIVATE KEY-----"
        body = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAAB"
        for line in (begin, body, body, end, "after the key"):
            print(line, file=self.stream)          # one print() per line
        self.stream.flush()
        out = self.buf.getvalue()
        self.assertNotIn(body, out)
        self.assertIn("[masked private key]", out)
        self.assertIn("after the key", out)         # output resumes after END

    def test_key_block_in_one_write(self):
        begin = "-----BEGIN RSA " + "PRIVATE KEY-----"
        end = "-----END RSA " + "PRIVATE KEY-----"
        body = "MIIEowIBAAKCAQEAprobeprobeprobeprobeprobeprobeprobe"
        self.stream.write(f"x\n{begin}\n{body}\n{end}\ny\n")
        out = self.buf.getvalue()
        self.assertNotIn(body, out)
        self.assertTrue(out.startswith("x\n") and out.endswith("y\n"))

    def test_key_block_without_end_is_suppressed_to_the_end(self):
        begin = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
        print("before", file=self.stream)
        print(begin, file=self.stream)
        for i in range(800):                        # > 20000 characters, no END
            print("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo" + str(i % 10), file=self.stream)
        self.stream.flush()
        out = self.buf.getvalue()
        self.assertIn("before", out)
        self.assertNotIn("QUJDREVGR0hJSktM", out)

    def test_pgp_private_key_block(self):
        begin = "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----"
        end = "-----END PGP " + "PRIVATE KEY BLOCK-----"
        body = "lQOYBGVwcm9iZXByb2JlcHJvYmVwcm9iZXByb2JlcHJvYmU"
        text = f"a\n{begin}\n\n{body}\n{body}\n{end}\nb"
        out, n = mask_secrets(text)                  # MCP path
        self.assertEqual(n, 1)
        self.assertNotIn(body, out)
        self.assertTrue(out.startswith("a\n") and out.endswith("b"))
        for line in text.split("\n"):                # CLI, one print per line
            print(line, file=self.stream)
        self.stream.finish()
        self.assertNotIn(body, self.buf.getvalue())
        self.assertNotIn("suppressed", self.buf.getvalue())   # END found

    def test_end_less_key_reports_suppressed_output(self):
        print("-----BEGIN RSA " + "PRIVATE KEY-----", file=self.stream)
        print("only mentioned in a note, the note goes on", file=self.stream)
        self.stream.finish()
        out = self.buf.getvalue()
        self.assertNotIn("note goes on", out)
        self.assertIn("characters suppressed after a private key header", out)

    def test_crlf_assignment_line_is_held(self):
        self.stream.write("DB_" + PW.upper() + "=\r\n")
        self.stream.write(VALUE + "\r\n")
        self.stream.flush()
        self.assertNotIn("Probe7Value", self.buf.getvalue())

    def test_blank_lines_between_assignment_and_value(self):
        print("DB_" + PW.upper() + "=", file=self.stream)
        print("", file=self.stream)
        print("   ", file=self.stream)
        print(VALUE, file=self.stream)
        self.stream.flush()
        self.assertNotIn("Probe7Value", self.buf.getvalue())

    def test_assignment_and_value_on_separate_lines(self):
        print("DB_" + PW.upper() + "=", file=self.stream)
        print(VALUE, file=self.stream)
        print("next", file=self.stream)
        self.stream.flush()
        self.assertNotIn("Probe7Value", self.buf.getvalue())
        self.assertIn("next", self.buf.getvalue())

    def test_partial_line_waits_for_flush(self):
        self.stream.write("no newline yet")
        self.assertEqual(self.buf.getvalue(), "")
        self.stream.flush()
        self.assertEqual(self.buf.getvalue(), "no newline yet")

    def test_raw_after_double_dash_is_data(self):
        argv = ["cm", "save", "--", "--raw"]
        orig = sys.stdout, sys.stderr
        try:
            self.assertFalse(self.cli._install_masking(argv))
        finally:
            sys.stdout, sys.stderr = orig
        self.assertEqual(argv, ["cm", "save", "--", "--raw"])


def _db_available() -> bool:
    try:
        from src.core.database import Database
        Database().close()
        return True
    except Exception:
        return False


@unittest.skipUnless(_db_available(), "No PostgreSQL connection available")
class TestHookDoesNotWaitForMigrations(unittest.TestCase):
    def test_busy_migration_lock_raises_instead_of_waiting(self):
        import time
        from src.core.database import Database
        from src.core.migrator import MIGRATION_LOCK_KEY, MigrationBusy
        holder = Database()
        holder.backend.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        try:
            start = time.monotonic()
            with self.assertRaises(MigrationBusy):
                Database(wait_for_migrations=False)
            self.assertLess(time.monotonic() - start, 5)
        finally:
            holder.backend.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
            holder.close()
        Database(wait_for_migrations=False).close()   # lock free: works

    def test_no_wait_connection_has_timeouts(self):
        from src.core.database import Database
        db = Database(wait_for_migrations=False)
        try:
            self.assertEqual(db.backend.fetchone("SHOW lock_timeout")["lock_timeout"], "3s")
            self.assertEqual(db.backend.fetchone("SHOW statement_timeout")["statement_timeout"], "15s")
        finally:
            db.close()

    def test_pending_migration_is_not_applied_from_the_hook(self):
        from src.core.database import Database
        from src.core.migrator import MigrationBusy
        db = Database()
        row = db.backend.fetchone("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1")
        db.backend.execute("DELETE FROM schema_migrations WHERE version = %s", (row["version"],))
        try:
            with self.assertRaises(MigrationBusy):
                Database(wait_for_migrations=False)
            left = db.backend.fetchone("SELECT count(*) AS c FROM schema_migrations WHERE version = %s",
                                       (row["version"],))["c"]
            self.assertEqual(left, 0)                     # nothing applied by the hook path
        finally:
            db.backend.execute("INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING",
                               (row["version"],))
            db.close()

    def test_hook_queues_commit_while_migrating(self):
        import subprocess
        import tempfile
        import src.features.git_integration as gi
        from src.core.database import Database
        from src.core.migrator import MIGRATION_LOCK_KEY
        repo = Path(tempfile.mkdtemp()).resolve()
        subprocess.run(["git", "init", "-q", "--template=", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org",
                        "commit", "-q", "--allow-empty", "-m", "probe"], check=True)
        queue = Path(tempfile.mkdtemp()) / "queue"
        old_queue = gi.QUEUE_FILE
        gi.QUEUE_FILE = queue
        holder = Database()
        holder.backend.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        try:
            self.assertEqual(gi.hook_commit(repo), 0)
            self.assertTrue(queue.exists() and queue.read_text().strip())
        finally:
            holder.backend.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
            holder.close()
            gi.QUEUE_FILE = old_queue


class TestSetupUvVersion(unittest.TestCase):
    def test_version_ge(self):
        import re
        import subprocess
        script = (Path(__file__).parent.parent / "setup.sh").read_text()
        fn = re.search(r"^version_ge\(\) \{.*?^\}", script, re.S | re.M).group(0)
        cases = {("0.9.17", "0.9.17"): 0, ("0.13.8", "0.9.17"): 0, ("0.10.0", "0.9.17"): 0,
                 ("0.9.16", "0.9.17"): 1, ("0.9", "0.9.17"): 1, ("0.8.99", "0.9.17"): 1}
        for (a, b), want in cases.items():
            rc = subprocess.run(["bash", "-c", f'{fn}\nversion_ge "$1" "$2"', "x", a, b]).returncode
            self.assertEqual(rc, want, (a, b))
        self.assertIn('UV_MIN_VERSION="0.9.17"', script)
        pyproject = (Path(__file__).parent.parent / "pyproject.toml").read_text()
        self.assertIn('required-version = ">=0.9.17"', pyproject)   # keep both in step


if __name__ == "__main__":
    unittest.main()
