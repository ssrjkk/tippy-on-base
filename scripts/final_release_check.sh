#!/usr/bin/env bash
# Final release gate — runs all pre-deploy checks
# Exit 0 = ready to deploy, Exit 1 = blockers found
# Usage: bash scripts/final_release_check.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_ROOT"

# Only validate_env.py and Compose need deployment settings. Each reads
# dotenv itself. Never execute the file or infer a test host from DATABASE_URL.
export TEST_DATABASE_URL="${TEST_DATABASE_URL:-postgresql://tipbot:tipbot@localhost:5432/tipbot_test}"
export TEST_ADMIN_DATABASE_URL="${TEST_ADMIN_DATABASE_URL:-postgresql://tipbot:tipbot@localhost:5432/postgres}"

# conftest recreates tipbot_test at import and truncates the configured DB.
# Refuse an inconsistent pair before starting either database check.
validate_test_targets() {
    python - <<'PYTARGETS'
import os
from psycopg.conninfo import conninfo_to_dict

test, admin = [
    conninfo_to_dict(os.environ[name])
    for name in ("TEST_DATABASE_URL", "TEST_ADMIN_DATABASE_URL")
]
if test.get("dbname") != "tipbot_test" or admin.get("dbname") != "postgres":
    raise SystemExit("Expected tipbot_test and postgres on the same test server")
for key, default in (("host", ""), ("hostaddr", ""), ("port", "5432"), ("service", "")):
    if test.get(key, default) != admin.get(key, default):
        raise SystemExit(f"Test database settings disagree on {key}")
PYTARGETS
}

# MSYS path translation: on Git Bash (Windows), spawning a native binary
# converts env values that look like POSIX paths ("/telegram-webhook") into
# Windows paths ("D:/Git/telegram-webhook") — which silently changed the
# webhook route and failed the suite. Keep the conversion off for every child
# this script spawns.
export MSYS_NO_PATHCONV=1
export MSYS2_ARG_CONV_EXCL="*"

# The pytest suite defines its own app config via conftest setdefaults (test
# chain id, x402 flags, test keys) and must run against a THROWAWAY database.
# Dev .env values (X402_ENABLED=0, Sepolia RPC, Sepolia USDC, real hot wallet)
# would leak into the suite through os.environ and break the on-chain tests —
# so run pytest in a sanitized environment: only the test DB URLs pass through.
run_pytest() {
    env -u BOT_TOKEN -u HOT_WALLET_KEY -u WALLET_ENC_KEY -u SECRET_KEY \
        -u X402_ENABLED -u X402_RECEIVE_ADDRESS -u X402_INVOICE_KEY \
        -u ADMIN_TG_ID -u EXPECTED_CHAIN_ID -u BASE_RPC_URL -u AGENT_TG_ID \
        -u WEBHOOK_URL -u METRICS_TOKEN -u METRICS_ALLOW_LOOPBACK \
        -u VAULT_ADDRESS -u AI_API_KEY -u TIPBOT_BOT_USERNAME \
        -u USDC_ADDRESS -u OUTCOME_MARKET_ADDRESS \
        -u PAYMASTER_ADDRESS -u SMART_ACCOUNT_FACTORY_ADDRESS \
        -u CREATE2_FACTORY_ADDRESS -u ENTRYPOINT_ADDRESS \
        BASE_RPC_FALLBACK_URLS="" PYTHON_DOTENV_DISABLED=1 DATABASE_URL="$TEST_DATABASE_URL" \
        python -m pytest tests/ -q --timeout=60 -m "not production"
}

PASS=0
FAIL=0
WARN=0

CHECK_LOG="$(mktemp "${TMPDIR:-/tmp}/tippy-gate-XXXXXX.log")"
trap 'rm -f "$CHECK_LOG"' EXIT

# A gate that answers "[FAIL] pytest suite passes" and throws the command's output
# away sends the operator to rediscover the failure by hand — which is the one job
# this script exists to save. The output is captured per check and replayed only
# when the check fails.
check() {
    local name="$1"
    shift
    if "$@" >"$CHECK_LOG" 2>&1; then
        echo "  [PASS] $name"
        PASS=$((PASS + 1))
    else
        FAIL=$((FAIL + 1))
        echo "  [FAIL] $name"
        tail -n 25 "$CHECK_LOG" | sed 's/^/          | /'
    fi
}

warn_check() {
    local name="$1"
    shift
    if "$@" >"$CHECK_LOG" 2>&1; then
        echo "  [PASS] $name"
        PASS=$((PASS + 1))
    else
        WARN=$((WARN + 1))
        echo "  [WARN] $name"
        tail -n 25 "$CHECK_LOG" | sed 's/^/          | /'
    fi
}

echo "=== Tippy-on-Base Final Release Check ==="
echo ""

echo "--- 1. Environment ---"
check "validate_env.py passes" python scripts/validate_env.py
check ".env file exists" test -f .env

echo ""
echo "--- 2. Code quality ---"
check "ruff lint passes" python -m ruff check bot web tests deploy agent scripts alembic
check "no syntax errors (python)" python -m compileall -q bot web tests deploy agent scripts alembic

echo ""
echo "--- 3. Tests ---"
if validate_test_targets; then
    check "pytest suite passes" run_pytest
    echo ""
    echo "--- 4. Database ---"
    check "alembic reaches head on a fresh database" python - <<'PYEOF'
import os
import secrets
import subprocess
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import make_url

admin_url = os.environ["TEST_ADMIN_DATABASE_URL"]
db_name = "tippy_gate_" + secrets.token_hex(8)
db_url = make_url(admin_url).set(database=db_name).render_as_string(hide_password=False)
if conninfo_to_dict(db_url).get("dbname") != db_name:
    raise SystemExit("TEST_ADMIN_DATABASE_URL overrides the temporary database name")

# Keep the admin session for cleanup. If CREATE fails we own nothing to drop.
with psycopg.connect(admin_url, autocommit=True) as c:
    db = sql.Identifier(db_name)
    c.execute(sql.SQL("CREATE DATABASE {}").format(db))
    try:
        env = dict(os.environ, DATABASE_URL=db_url, PYTHON_DOTENV_DISABLED="1")
        for args in (("upgrade", "head"), ("current", "--check-heads")):
            subprocess.run([sys.executable, "-m", "alembic", *args], env=env, check=True)
    finally:
        c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(db))
PYEOF
else
    echo "  [FAIL] Invalid test database configuration. Database checks skipped."
    FAIL=$((FAIL + 1))
fi

echo ""
echo "--- 5. Docker ---"
check "docker-compose config valid" docker compose config --quiet
check "Dockerfile exists" test -f Dockerfile

echo ""
echo "--- 6. Documentation ---"
check "README.md exists" test -f README.md
check "SECURITY.md exists" test -f docs/SECURITY.md
check "DEPLOY.md exists" test -f docs/DEPLOY.md
check "OPERATIONS.md exists" test -f docs/OPERATIONS.md
check "INCIDENT_RESPONSE.md exists" test -f docs/INCIDENT_RESPONSE.md

echo ""
echo "--- 7. Contracts (if Foundry available) ---"
if command -v forge &>/dev/null; then
    check "forge build" forge build
    warn_check "forge test" forge test
    warn_check "slither contracts/" slither contracts/
else
    echo "  [SKIP] Foundry not installed — run: bash scripts/setup_foundry.sh"
fi

echo ""
echo "--- 8. Production readiness ---"
check "backup script parses" bash -n scripts/backup_and_monitor.sh
check "health endpoint script exists" test -f tests/test_production_health.py
check "CI workflow exists" test -f .github/workflows/ci.yml
check "prod health workflow exists" test -f .github/workflows/prod-health-check.yml

echo ""
echo "==========================================="
echo "  Results: $PASS passed, $FAIL failed, $WARN warnings"
echo "==========================================="

if [ "$FAIL" -gt 0 ]; then
    echo "  STATUS: NOT READY — fix $FAIL failure(s) before deploying"
    exit 1
elif [ "$WARN" -gt 0 ]; then
    echo "  STATUS: READY WITH WARNINGS — review $WARN warning(s)"
    exit 0
else
    echo "  STATUS: READY TO DEPLOY"
    exit 0
fi
