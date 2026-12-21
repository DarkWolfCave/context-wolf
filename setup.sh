#!/bin/bash
# ContextWolf - Setup Script
#
# Usage:
#   bash setup.sh                  # Full interactive setup (install + configure)
#   bash setup.sh --install-only   # Only install uv + dependencies
#   bash setup.sh --doctor         # Run diagnostics
#   bash setup.sh --init           # Configure database
#   bash setup.sh --setup-mcp      # Configure Claude Code MCP integration

set -eo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# uv version installed when uv is missing (pinned). The installer of a fixed
# release is immutable; its SHA-256 was verified on 2026-12-21 to be identical
# via the GitHub release asset and astral.sh (uv publishes no checksum file
# for the installer script itself).
UV_INSTALL_VERSION="0.13.8"
UV_INSTALLER_SHA256="4d8fa56e00f16b66feecacbd943773c61d61ab768b13856de350d86fd8740e2f"

# ============================================================
# Helper functions
# ============================================================

# Oldest uv that can read this project (pyproject.toml: [tool.uv] required-version)
UV_MIN_VERSION="0.9.17"

# 0 if version $1 >= $2 (dotted numbers)
version_ge() {
    awk -v a="$1" -v b="$2" 'BEGIN {
        n = split(a, x, "."); m = split(b, y, ".");
        for (i = 1; i <= (n > m ? n : m); i++) {
            if ((x[i] + 0) > (y[i] + 0)) exit 0;
            if ((x[i] + 0) < (y[i] + 0)) exit 1;
        }
        exit 0 }'
}

ensure_uv() {
    export PATH="$HOME/.local/bin:$PATH"

    if command -v uv &> /dev/null; then
        CURRENT_UV="$(uv --version 2>/dev/null | awk '{print $2}')" || CURRENT_UV=""
        if [ -z "$CURRENT_UV" ]; then
            echo "❌ 'uv --version' failed - the uv installation looks broken."
            echo "   Reinstall uv (https://docs.astral.sh/uv/) and run setup.sh again."
            exit 1
        fi
        if ! version_ge "$CURRENT_UV" "$UV_MIN_VERSION"; then
            echo "❌ uv $CURRENT_UV is too old - ContextWolf needs uv >= $UV_MIN_VERSION."
            echo "   Update it: uv self update   (Homebrew: brew upgrade uv)"
            exit 1
        fi
        return 0
    fi

    echo "📦 uv not found. Installing..."
    echo ""
    # Pinned installer version (not "latest"), checked before it runs.
    INSTALLER="$(mktemp)"
    curl --proto '=https' --tlsv1.2 -LsSf "https://github.com/astral-sh/uv/releases/download/${UV_INSTALL_VERSION}/uv-installer.sh" -o "$INSTALLER"
    if command -v sha256sum &> /dev/null; then
        ACTUAL="$(sha256sum "$INSTALLER" | cut -d' ' -f1)"
    else
        ACTUAL="$(shasum -a 256 "$INSTALLER" | cut -d' ' -f1)"
    fi
    if [ "$ACTUAL" != "$UV_INSTALLER_SHA256" ]; then
        rm -f "$INSTALLER"
        echo "❌ uv installer checksum mismatch - not running it."
        echo "   expected $UV_INSTALLER_SHA256"
        echo "   got      $ACTUAL"
        exit 1
    fi
    sh "$INSTALLER"
    rm -f "$INSTALLER"
    export PATH="$HOME/.local/bin:$PATH"

    if command -v uv &> /dev/null; then
        echo ""
        echo "✅ uv installed: $(uv --version)"
    else
        echo "❌ uv installation failed."
        echo "   Manual install: curl -LsSf https://astral.sh/uv/${UV_INSTALL_VERSION}/install.sh | sh"
        exit 1
    fi
}

install_deps() {
    echo "📦 Installing dependencies..."
    cd "$SCRIPT_DIR"
    # --locked: install exactly the versions in uv.lock (fails instead of
    # silently resolving newer, unreviewed versions)
    uv sync --locked --extra all 2>&1 | tail -5
    echo ""

    echo "📦 Installing cm globally..."
    # --reinstall (not --force): --force only replaces the tool installation
    # from uv's wheel cache. With a dynamic-version package (Hatch reads
    # src/version.py) the cached wheel can be stale, so --force will quietly
    # reinstall the previous version. --reinstall forces a fresh build.
    # uv tool install does not read uv.lock - pin it to the lock's versions
    # through a constraints file exported from the lock.
    CONSTRAINTS="$(mktemp)"
    if ! uv export --frozen --no-hashes --no-emit-project --extra embeddings --format requirements-txt \
        -o "$CONSTRAINTS" > /dev/null; then
        rm -f "$CONSTRAINTS"
        echo "❌ Could not export the dependency versions from uv.lock (see the error above)."
        exit 1
    fi
    # uv tool install ignores .python-version - pass it explicitly
    uv tool install --reinstall --python "$(cat "$SCRIPT_DIR/.python-version")" \
        --constraints "$CONSTRAINTS" --from "$SCRIPT_DIR" context-wolf 2>&1 | tail -3
    rm -f "$CONSTRAINTS"
    echo ""

    # Verify against the global cm in PATH (uv tool's), not the local .venv
    # copy — the .venv copy is editable and would report the new version
    # even if the global install silently kept the old one.
    GLOBAL_CM="$HOME/.local/bin/cm"
    if [ ! -x "$GLOBAL_CM" ]; then
        GLOBAL_CM="$(command -v cm 2>/dev/null || true)"
    fi
    if [ -n "$GLOBAL_CM" ] && "$GLOBAL_CM" --version > /dev/null 2>&1; then
        VERSION=$("$GLOBAL_CM" --version 2>&1)
        echo "✅ $VERSION (installed at: $GLOBAL_CM)"
    else
        echo "❌ Installation failed - 'cm' not found on PATH."
        echo "   If ~/.local/bin is not on your PATH, add it:"
        echo "     export PATH=\"\$HOME/.local/bin:\$PATH\""
        exit 1
    fi
}

run_cm() {
    # Use local venv cm (always works, even if PATH not yet updated)
    "$SCRIPT_DIR/.venv/bin/cm" "$@"
}

# ============================================================
# Parameter handling
# ============================================================

case "${1:-}" in
    --doctor)
        ensure_uv
        run_cm doctor
        exit 0
        ;;
    --init)
        ensure_uv
        run_cm init
        exit 0
        ;;
    --setup-mcp)
        ensure_uv
        run_cm setup-mcp
        exit 0
        ;;
    --install-only)
        echo "🚀 ContextWolf - Install Only"
        echo ""
        ensure_uv
        install_deps
        echo ""
        echo "🎉 Done! Run 'bash setup.sh' (without flags) for full setup."
        exit 0
        ;;
    --help|-h)
        echo "ContextWolf - Setup Script"
        echo ""
        echo "Usage:"
        echo "  bash setup.sh                  Full interactive setup"
        echo "  bash setup.sh --install-only   Only install dependencies"
        echo "  bash setup.sh --doctor         Run diagnostics"
        echo "  bash setup.sh --init           Configure database"
        echo "  bash setup.sh --setup-mcp      Configure Claude Code MCP"
        echo "  bash setup.sh --help           Show this help"
        exit 0
        ;;
    "")
        # Full interactive setup - continue below
        ;;
    *)
        echo "❌ Unknown option: $1"
        echo "   Run: bash setup.sh --help"
        exit 1
        ;;
esac

# ============================================================
# Full interactive setup
# ============================================================

echo "🚀 ContextWolf - Setup"
echo ""

# Step 1: Install uv + dependencies
ensure_uv
echo ""
install_deps
echo ""

# Step 2: Database configuration
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
CONFIG_PATH="$HOME/.context/config.yaml"

if [ -f "$CONFIG_PATH" ]; then
    echo "✅ Database config found: $CONFIG_PATH"
    echo ""
    read -p "   Reconfigure database? (y/N) " -n 1 -r
    echo ""
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        run_cm init
    fi
else
    echo "📋 No database config found. Let's set one up."
    echo ""
    run_cm init
fi
echo ""

# Step 3: Claude Code MCP integration
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
read -p "🔌 Configure Claude Code MCP integration? (Y/n) " -n 1 -r
echo ""
if [[ ! $REPLY =~ ^[Nn]$ ]]; then
    run_cm setup-mcp
fi
echo ""

# Step 4: Semantic search (optional, ~90 MB download)
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
read -p "🧠 Enable semantic search? Downloads ~90 MB ONNX model + installs timer (y/N) " -n 1 -r
echo ""
if [[ $REPLY =~ ^[Yy]$ ]]; then
    "$SCRIPT_DIR/.venv/bin/cm-embed" setup
fi
echo ""

# Step 5: Final check
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "🩺 Running diagnostics..."
echo ""
run_cm doctor
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "🎉 Setup complete!"
echo ""
echo "Quick start:"
echo "  cm stats                 # Check connection"
echo "  cm save 'first entry'   # Save something"
echo "  cm search 'entry'       # Search for it"
echo ""
echo "Documentation: README.md"
