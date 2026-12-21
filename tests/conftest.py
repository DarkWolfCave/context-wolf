"""Keep database tests away from the user's real ContextWolf database.

Several tests write to the database (and one removes and restores a
schema_migrations row). They only run against a database named explicitly
in the environment, never against the one in ~/.context/config.yaml:

    POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=55433 POSTGRES_DATABASE=cm_test \\
    POSTGRES_USER=cm_test POSTGRES_PASSWORD=... uv run --extra dev pytest

Without POSTGRES_DATABASE, POSTGRES_HOST and POSTGRES_PORT (or with the
default name "context_manager") the connection settings are pointed at a
closed local port, so every test that needs a database is skipped by its own
availability check.
"""

import os

TEST_DB_ENV = "POSTGRES_DATABASE"
_REAL_DEFAULT = "context_manager"

# All three must be given explicitly: a database name alone would take host
# and port from ~/.context/config.yaml, i.e. the real server.
if (os.environ.get(TEST_DB_ENV, "").strip() in ("", _REAL_DEFAULT)
        or not os.environ.get("POSTGRES_HOST", "").strip()
        or not os.environ.get("POSTGRES_PORT", "").strip()):
    os.environ["CM_DB_TESTS_DISABLED"] = "1"
    os.environ["POSTGRES_HOST"] = "127.0.0.1"
    os.environ["POSTGRES_PORT"] = "1"          # nothing listens here: refused at once


def pytest_report_header(config):
    if os.environ.get("CM_DB_TESTS_DISABLED"):
        return ("database tests: SKIPPED - set POSTGRES_DATABASE (and host/port/user/"
                "password) to a throwaway test database to run them")
    return f"database tests: against {os.environ.get('POSTGRES_HOST')}:" \
           f"{os.environ.get('POSTGRES_PORT')}/{os.environ.get(TEST_DB_ENV)}"
