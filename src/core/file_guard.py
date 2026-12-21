"""
File guard for snippets - which files ContextWolf may read on request.

``snippet_add`` reads a file named by the caller (often an AI assistant)
and can store its content; ``snippet_show`` re-reads files of snippets that
were saved without content. Without limits, a prompt-injected assistant
could read ``~/.ssh/id_ed25519`` through these tools, past the client's own
file permissions and secret hooks.

The guard refuses, after resolving symlinks:
- secret files anywhere: private keys, certificates' keys, ``.env`` files
  (except .env.example/.sample/.template), credential and token files,
  password databases, ``.netrc`` / ``.pgpass``
- hidden files or folders (".ssh", ".aws", ".config", ".zsh_history", ...)
  unless they are inside a git work tree (".github/workflows/ci.yml" in a
  repository is fine)
- macOS ``~/Library`` (keychains, browser and mail data)
- files larger than ``MAX_BYTES`` and files that are not UTF-8 text
"""

import fnmatch
from pathlib import Path
from typing import Optional

MAX_BYTES = 1024 * 1024

_SECRET_NAME_PATTERNS = (
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.pem", "*.key", "*.p12",
    "*.pfx", "*.jks", "*.keystore", "*.kdbx", "*.gpg", "*.asc", ".netrc", "_netrc",
    ".pgpass", ".git-credentials", "credentials", "credentials.*", "*credentials*.json",
    "*.ovpn", "known_hosts", "authorized_keys", "shadow",
    "*.env", "*.env.*", "kubeconfig", "*.kubeconfig", "*.tfstate", "*.tfstate.*", "*.tfvars",
    ".npmrc", ".pypirc", ".htpasswd", ".dockercfg", "deploy_key*", "*_deploy_key*",
    "service-account*.json", "*service_account*.json", "ssh_host_*_key", "ssh_host_*_key.pub",
    "*dump*.sql", "*.dump", "*.sql.gz", "*.bak",
    ".yarnrc", ".yarnrc.yml", ".mcp.json", "mcp.json", "rclone.conf",
    "*.p8", "*.ppk", "*.keytab", "*.tfvars.json", ".boto", ".s3cfg",
)
# Source files whose NAME says they hold secrets ("secrets.py", "passwords.sh")
_SECRET_CODE_STEMS = ("secret", "secrets", "password", "passwords", "credential", "credentials",
                      "token", "tokens", "apikey", "apikeys", "api_key", "api_keys")
# Folders that hold credentials / tokens for other tools: never readable,
# also not inside a repository
_SECRET_DIRS = (".ssh", ".aws", ".gnupg", ".kube", ".docker", ".config", ".azure", ".gcloud",
                ".password-store", ".terraform.d", ".vault-token", ".netrc.d", ".context")
_SECRET_NAME_EXCEPTIONS = ("*.env.example", "*.env.sample", "*.env.template", "*.env.dist")
# Words that mark secret DATA files ("api_token.txt", "client_secret.json").
# Not applied to source code: "secret-leak-guard.sh" or "token_refresh.py"
# are ordinary scripts worth keeping as snippets.
_SECRET_WORD_PATTERNS = ("*secret*", "*token*", "*passwor*", "*apikey*", "*api_key*")
_CODE_SUFFIXES = {
    ".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue",
    ".go", ".rs", ".rb", ".php", ".java", ".kt", ".swift", ".c", ".h", ".cpp", ".cs",
    ".html", ".css", ".scss", ".lua", ".pl", ".ps1",
}
_ENV_ALLOWED = (".env.example", ".env.sample", ".env.template", ".env.dist")


class FileGuardError(ValueError):
    """The file may not be read through ContextWolf."""


def _low_parts(path: Path):
    return [p.lower() for p in path.parts]


def _inside_git_work_tree(path: Path, home: Path) -> bool:
    """True when ``path`` is inside a regular git work tree: not the home
    directory itself or above it (a dotfiles repository in ~ must not unlock
    every hidden file under ~), and not a repository that is itself hidden
    or lies inside a hidden folder (``~/.config`` as a git repository).
    Compared case-insensitively, because macOS accepts /USERS/<u>."""
    home_low = _low_parts(home)
    for parent in path.parents:
        if (parent / ".git").exists():
            parent_low = _low_parts(parent)
            if home_low[: len(parent_low)] == parent_low:
                return False  # repository root at home or above it
            if any(part.startswith(".") for part in parent.parts):
                return False  # the repository itself is hidden
            return True
    return False


def _secret_reason(name: str) -> Optional[str]:
    low = name.lower()
    if low.startswith(".env") and low not in _ENV_ALLOWED:
        return "environment file (.env)"
    if any(fnmatch.fnmatch(low, p) for p in _SECRET_NAME_EXCEPTIONS):
        return None
    for pattern in _SECRET_NAME_PATTERNS:
        if fnmatch.fnmatch(low, pattern):
            return f"looks like a secret ({pattern})"
    path_low = Path(low)
    if path_low.suffix in _CODE_SUFFIXES and path_low.stem in _SECRET_CODE_STEMS:
        return "source file named like a secret store"
    if path_low.suffix not in _CODE_SUFFIXES:
        for pattern in _SECRET_WORD_PATTERNS:
            if fnmatch.fnmatch(low, pattern):
                return f"looks like a secret ({pattern})"
    return None


# System trees that expose process memory, environment or devices.
_SYSTEM_ROOTS = ("/proc", "/sys", "/dev", "/etc", "/private/etc", "/var/db", "/private/var/db",
                 "/var/log", "/private/var/log", "/var/root", "/private/var/root")


def _refusal(candidate: Path, home: Path) -> Optional[str]:
    """Why ``candidate`` may not be read, or None. Pure path rules - they are
    applied before checking existence, so a refused path never reveals
    whether it exists."""
    reason = _secret_reason(candidate.name)
    if reason:
        return reason
    text = str(candidate).lower()
    for root in _SYSTEM_ROOTS:
        if text == root or text.startswith(root + "/"):
            return f"system path ({root})"
    # macOS per-user folders: only the temp folder (.../T/, $TMPDIR) is
    # readable, not caches and other app data next to it
    for root in ("/var/folders/", "/private/var/folders/"):
        if text.startswith(root):
            rest = text[len(root):].split("/")
            if len(rest) < 4 or rest[2] != "t":
                return "system path (/var/folders)"
    parts_low = [p.lower() for p in candidate.parts]
    if ".git" in parts_low[:-1]:
        return "inside a .git directory"
    for secret_dir in _SECRET_DIRS:
        if secret_dir in parts_low[:-1]:
            return f"inside a credentials folder ({secret_dir})"
    home_low = [p.lower() for p in home.parts]
    # case-insensitive: macOS file systems accept ~/library for ~/Library
    if parts_low[: len(home_low)] == home_low and len(parts_low) > len(home_low) \
            and parts_low[len(home_low)] == "library":
        return "inside ~/Library"
    hidden = [p for p in candidate.parts[:-1] if p.startswith(".") and p not in (".", "..")]
    if candidate.name.startswith("."):
        hidden.append(candidate.name)
    if hidden and not _inside_git_work_tree(candidate, home):
        return f"hidden path ({'/'.join(hidden)}) outside a git repository"
    return None


def check_readable(file_path, home: Optional[Path] = None) -> Path:
    """Return the resolved path if it may be read, else raise FileGuardError."""
    if not file_path:
        raise FileGuardError("no file path given")
    home = (home or Path.home()).resolve()
    raw = Path(str(file_path)).expanduser()
    if not raw.is_absolute():
        raw = raw.absolute()

    # 1) rules on the path as given - before touching the file system
    reason = _refusal(raw, home)
    if reason:
        raise FileGuardError(f"refused to read {raw}: {reason}")

    try:
        resolved = raw.resolve(strict=True)
    except FileNotFoundError:
        raise FileNotFoundError(f"File not found: {raw}")
    except (OSError, RuntimeError) as exc:
        raise FileGuardError(f"refused to read {raw}: invalid path")

    # 2) the same rules on the real target (symlinks resolved)
    reason = _refusal(resolved, home)
    if reason:
        raise FileGuardError(f"refused to read {raw}: {reason} (link target)")
    if not resolved.is_file():
        raise FileGuardError(f"refused to read {raw}: not a regular file")

    size = resolved.stat().st_size
    if size > MAX_BYTES:
        raise FileGuardError(f"refused to read {raw}: larger than {MAX_BYTES // 1024} KB")
    return resolved


def read_text_guarded(file_path, home: Optional[Path] = None) -> str:
    """check_readable + strict UTF-8 decoding (binary files are refused)."""
    path = check_readable(file_path, home=home)
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise FileGuardError(f"refused to read {file_path}: not a UTF-8 text file")
