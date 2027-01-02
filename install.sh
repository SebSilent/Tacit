#!/usr/bin/env bash
# Tacit bootstrap installer (macOS, Linux, WSL).
#
#   curl -fsSL https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.sh | bash
#
# Clones the source, builds a private virtualenv, and writes a `tacit` launcher.
# Safe to re-run: it updates the checkout instead of replacing it.
set -eu

REPO_URL="${TACIT_REPO_URL:-https://github.com/SebSilent/Tacit.git}"
BRANCH="${TACIT_BRANCH:-}"
USER_HOME="${HOME:-$USERPROFILE}"
TACIT_HOME="${TACIT_HOME:-$USER_HOME/.tacit}"
APP_DIR="${TACIT_APP_DIR:-$USER_HOME/.local/share/tacit}"
BIN_DIR="${TACIT_BIN_DIR:-$USER_HOME/.local/bin}"
WANT_BROWSER=true

while [ $# -gt 0 ]; do
    case "$1" in
        --dir) APP_DIR="$2"; shift 2 ;;
        --tacit-home) TACIT_HOME="$2"; shift 2 ;;
        --branch) BRANCH="$2"; shift 2 ;;
        --bin-dir) BIN_DIR="$2"; shift 2 ;;
        --no-browser|--skip-browser) WANT_BROWSER=false; shift ;;
        -h|--help)
            cat <<'USAGE'
Usage: install.sh [options]

  --dir PATH         where to put the source checkout
  --tacit-home PATH  where Tacit keeps your data       (default ~/.tacit)
  --bin-dir PATH     where to write the tacit launcher (default ~/.local/bin)
  --branch NAME      git branch to install   (default: the repo's default branch)
  --no-browser       skip the optional Playwright install
  --help             this text

Environment: TACIT_REPO_URL, TACIT_BRANCH, TACIT_HOME, TACIT_APP_DIR, TACIT_BIN_DIR
USAGE
            exit 0 ;;
        *) printf 'unknown option: %s\n' "$1" >&2; exit 2 ;;
    esac
done

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_GRN=$'\033[0;32m'; C_YEL=$'\033[0;33m'; C_RED=$'\033[0;31m'
    C_CYA=$'\033[0;36m'; C_BLD=$'\033[1m'; C_DIM=$'\033[2m'; C_OFF=$'\033[0m'
else
    C_GRN=""; C_YEL=""; C_RED=""; C_CYA=""; C_BLD=""; C_DIM=""; C_OFF=""
fi
say()  { printf '%s->%s %s\n' "$C_CYA" "$C_OFF" "$1"; }
ok()   { printf '%s v%s %s\n' "$C_GRN" "$C_OFF" "$1"; }
warn() { printf '%s !%s %s\n' "$C_YEL" "$C_OFF" "$1" >&2; }
die()  { printf '%s x%s %s\n' "$C_RED" "$C_OFF" "$1" >&2; exit 1; }

printf '\n%s Tacit: the Silent Harness%s\n\n' "$C_BLD" "$C_OFF"

case "$(uname -s 2>/dev/null || echo unknown)" in
    Linux*|Darwin*) : ;;
    *) die "unsupported platform: $(uname -s). On Windows run install.ps1 instead." ;;
esac

# ── prerequisites ─────────────────────────────────────────────────────────
command -v curl >/dev/null 2>&1 || die "curl is required to download Tacit. Install it and re-run."

# The interpreter must be a real base Python, not another project's virtualenv: a
# venv built by one records that interpreter in pyvenv.cfg and inherits its
# layout, which ties Tacit to a tool the user never chose and may uninstall. Any
# candidate whose prefix differs from its base_prefix is skipped, not used.
PY=""
SKIPPED=""
for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
        if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) and sys.prefix == sys.base_prefix else 1)' 2>/dev/null; then
            PY="$candidate"; break
        fi
        SKIPPED="$SKIPPED $candidate"
    fi
done
for s in $SKIPPED; do
    warn "skipping $s: it is a virtualenv. Tacit wants a base Python, so the install belongs to no single project"
done
[ -n "$PY" ] || die "Python 3.10 or newer is required (a base install, not another project's virtualenv). Install it and re-run."
ok "prerequisites present ($($PY --version 2>&1))"

# ── source checkout ───────────────────────────────────────────────────────
if [ -f "$APP_DIR/backend/main.py" ] && [ ! -d "$APP_DIR/.git" ]; then
    warn "$APP_DIR already holds the source but is not a checkout - using it as-is"
elif [ -d "$APP_DIR/.git" ]; then
    say "updating $APP_DIR"
    if [ -n "$BRANCH" ]; then
        git -C "$APP_DIR" fetch --depth 1 origin "$BRANCH" >/dev/null 2>&1 || die "could not fetch $BRANCH"
        git -C "$APP_DIR" checkout -q "$BRANCH" 2>/dev/null || true
        git -C "$APP_DIR" reset -q --hard "origin/$BRANCH" 2>/dev/null || true
    else
        git -C "$APP_DIR" fetch --depth 1 >/dev/null 2>&1 || true
        git -C "$APP_DIR" reset -q --hard FETCH_HEAD 2>/dev/null || true
    fi
else
    say "downloading into $APP_DIR"
    mkdir -p "$(dirname "$APP_DIR")"
    if command -v git >/dev/null 2>&1; then
        if [ -n "$BRANCH" ]; then
            git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$APP_DIR" >/dev/null 2>&1 \
                || die "could not clone $REPO_URL (branch $BRANCH)"
        else
            git clone --depth 1 "$REPO_URL" "$APP_DIR" >/dev/null 2>&1 \
                || die "could not clone $REPO_URL"
        fi
    else
        # No git: fetch a source archive instead. Try the real default branch
        # names in order rather than assuming one, since an empty name builds a
        # URL that cannot resolve.
        BASE="$(printf '%s' "$REPO_URL" | sed 's/\.git$//')"
        TMP="$(mktemp -d)"
        GOT=""
        for REF in ${BRANCH:-"main master"}; do
            if curl -fsSL "$BASE/archive/refs/heads/$REF.tar.gz" -o "$TMP/src.tar.gz" 2>/dev/null; then
                GOT="$REF"; break
            fi
        done
        [ -n "$GOT" ] || { rm -rf "$TMP"; die "could not download the source archive. Install git, or pass --branch NAME."; }
        say "downloaded the $GOT branch (git not found, so updates will be skipped)"
        mkdir -p "$APP_DIR"
        tar -xzf "$TMP/src.tar.gz" -C "$TMP"
        INNER="$(find "$TMP" -maxdepth 1 -type d -name 'Tacit-*' | head -1)"
        [ -n "$INNER" ] || { rm -rf "$TMP"; die "the downloaded archive looked empty"; }
        cp -R "$INNER/." "$APP_DIR/"
        rm -rf "$TMP"
    fi
fi
[ -f "$APP_DIR/backend/main.py" ] || die "$APP_DIR does not look like Tacit"
ok "source ready"

# ── virtualenv ────────────────────────────────────────────────────────────
VENV="$APP_DIR/.venv"
if [ ! -x "$VENV/bin/python" ]; then
    say "creating a virtual environment"
    "$PY" -m venv "$VENV" || die "could not create the virtualenv (is python3-venv installed?)"
fi
say "installing Python dependencies"
"$VENV/bin/python" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
"$VENV/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt" \
    || die "pip install failed"
ok "dependencies installed"

# ── optional browser tool ─────────────────────────────────────────────────
if [ "$WANT_BROWSER" = true ] && command -v npm >/dev/null 2>&1; then
    say "installing the browser driver (Playwright, ~130 MB; skip with --no-browser)"
    if (cd "$APP_DIR" && npm install --silent --no-audit --no-fund >/dev/null 2>&1 \
        && npx --yes playwright install chromium >/dev/null 2>&1); then
        ok "browser automation available"
    else
        warn "browser install failed. Everything else works; run 'npm install && npx playwright install chromium' in $APP_DIR later"
    fi
elif [ "$WANT_BROWSER" = true ]; then
    warn "node/npm not found, so the browser tool is skipped (everything else works)"
fi

# ── launcher ──────────────────────────────────────────────────────────────
mkdir -p "$BIN_DIR"
LAUNCHER="$BIN_DIR/tacit"
cat > "$LAUNCHER" <<LAUNCH
#!/usr/bin/env sh
TACIT_HOME="\${TACIT_HOME:-$TACIT_HOME}"
export TACIT_HOME
cd "$APP_DIR" || exit 1
# Stop what is provably Tacit's and wait for the port before starting, then
# start with the marker token a later stop step can prove. Same three steps as
# run.sh: one launch mechanism, whether it was typed as `tacit` or `./run.sh`.
"$VENV/bin/python" -m backend.launcher prelaunch || {
    echo "Tacit did not start: a Tacit server still holds the port." >&2
    exit 1
}
exec "$VENV/bin/python" -m backend.main tacit-server "\$@"
LAUNCH
chmod +x "$LAUNCHER"
ok "launcher written to $LAUNCHER"

PORT="${TACIT_PORT:-8550}"
printf '\n%sdone.%s\n\n' "$C_BLD" "$C_OFF"
printf '  start:  %s\n' "$LAUNCHER"
printf '  or:     cd %s && %s/bin/python -m backend.main tacit-server\n' "$APP_DIR" "$VENV"
printf '  open:   http://localhost:%s\n' "$PORT"
printf '  state:  %s\n\n' "$TACIT_HOME"
case ":$PATH:" in
    *":$BIN_DIR:"*) : ;;
    *) printf '%s%s is not on your PATH.%s Add this to your shell profile:\n' "$C_YEL" "$BIN_DIR" "$C_OFF"
       printf '  export PATH="%s:$PATH"\n\n' "$BIN_DIR" ;;
esac
printf 'Then add a provider in Settings > Providers.\n\n'
