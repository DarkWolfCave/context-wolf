"""
Approval of test commands - only commands approved on THIS machine run.

Test cases store a shell command in the database; ``cm test exec`` /
``run-suite`` execute it. Anyone able to write to the database (a GUI, a
direct SQL client, a network-exposed PostgreSQL) could otherwise swap in a
command that runs on the user's machine the next time tests are started.

An approval is an HMAC over (command, working directory) with a key that
lives in ``~/.context/test-approval.key`` (0600, at least 32 random bytes)
and never in the database, so a database writer cannot produce a valid one.

* Commands created or changed through ``cm`` are approved for exactly the
  values that were written.
* A command without a valid approval is shown to the user; after an explicit
  "y" the DISPLAYED values are approved (``approve_values``). If the database
  changed in the meantime, the stored values no longer match that approval
  and the runner refuses to execute them.
* The runner itself never approves anything.
"""

import hashlib
import hmac
import os
import secrets
from pathlib import Path
from typing import Optional

KEY_FILE = Path.home() / ".context" / "test-approval.key"
KEY_BYTES = 32


class ApprovalKeyError(RuntimeError):
    """The local approval key is missing or unusable."""


def _read_key() -> Optional[bytes]:
    if not KEY_FILE.exists():
        return None
    try:
        key = bytes.fromhex(KEY_FILE.read_text().strip())
    except (OSError, ValueError):
        key = b""
    if len(key) != KEY_BYTES:
        raise ApprovalKeyError(
            f"{KEY_FILE} is not a valid approval key (expected {KEY_BYTES} random bytes as hex). "
            f"Delete it to create a new one - all test commands then need approval again."
        )
    return key


def _key(create: bool = True) -> Optional[bytes]:
    key = _read_key()
    if key is not None or not create:
        return key
    KEY_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(KEY_FILE.parent, 0o700)
    key = secrets.token_bytes(KEY_BYTES)
    tmp = KEY_FILE.with_name(f".{KEY_FILE.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key.hex())
        f.flush()
        os.fsync(f.fileno())
    try:
        # atomic: another process either sees no key or a complete one
        os.link(tmp, KEY_FILE)
    except FileExistsError:
        pass  # created concurrently - use that one
    finally:
        tmp.unlink(missing_ok=True)
    return _read_key()


def _message(test_case_id: int, command: str, working_directory: Optional[str]) -> bytes:
    # the test case id is part of the message: an approval copied to another
    # test case does not verify there
    return f"v2\0{int(test_case_id)}\0{command}\0{working_directory or ''}".encode()


def approval_mac(command: str, working_directory: Optional[str], test_case_id: int) -> str:
    key = _key(create=True)
    return hmac.new(key, _message(test_case_id, command, working_directory), hashlib.sha256).hexdigest()


def is_approved(command: str, working_directory: Optional[str], stored_mac: Optional[str],
                test_case_id: int) -> bool:
    if not stored_mac:
        return False
    try:
        key = _key(create=False)
    except ApprovalKeyError:
        return False
    if key is None:
        return False
    expected = hmac.new(key, _message(test_case_id, command, working_directory), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, stored_mac)


class ApprovalConflict(RuntimeError):
    """The stored command changed between showing and approving it."""


def approve_values(db, test_case_id: int, command: str, working_directory: Optional[str]) -> None:
    """Store an approval for exactly these values (what the user saw / wrote).

    The UPDATE only succeeds while the row still holds these values; if it
    was changed in the meantime nothing is approved."""
    cur = db.conn.cursor()
    cur.execute(
        "UPDATE test_cases SET approval_mac = ? "
        "WHERE id = ? AND command = ? AND working_directory IS NOT DISTINCT FROM ?",
        (approval_mac(command, working_directory, test_case_id), test_case_id, command, working_directory),
    )
    db.commit()
    if cur.rowcount != 1:
        raise ApprovalConflict(
            f"Test case {test_case_id} changed while it was shown - nothing approved. Run the command again."
        )


def store_approval(db, test_case_id: int, command: str, working_directory: Optional[str]) -> bool:
    """Approve the values cm itself just wrote (create / update through cm)."""
    approve_values(db, test_case_id, command, working_directory)
    return True
