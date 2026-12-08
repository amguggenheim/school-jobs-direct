#!/bin/bash
#
# run_jobsweep.sh — launchd wrapper for the admin-jobs sweep.
#
# NOTE: there is no email. The report is plain markdown. This wrapper (when
# scheduled at all) writes it to the dated log; the normal workflow is the user
# running `python -m jobsweep.run --report` on demand and reading it live.
#
# Why this wrapper exists instead of pointing launchd straight at Python:
# launchd hands a job an almost-empty environment, and this one runs on a
# laptop that is frequently asleep. Four things have to be true before the
# scrape is worth starting, and none of them are true by default:
#
#   1. HOME must be set, because Playwright resolves its Chromium download
#      cache under $HOME/Library/Caches/ms-playwright. Without it the three
#      RedRover districts fail with a confusing "browser not installed".
#   2. The network must actually be up. A Mac waking from sleep fires the
#      missed launchd interval within seconds, often before Wi-Fi has
#      associated. Running then would make every district "fail" and write
#      an alarming report about a pipeline that is perfectly healthy.
#   3. Only one copy may run at a time. A long run plus a wake-triggered
#      catch-up run can otherwise overlap and double-scrape every district.
#   4. The machine must stay awake for the duration. A full sweep takes
#      several minutes; idle sleep partway through kills it.
#
# Exit codes are passed through from the pipeline: 0 clean, 1 partial
# failure, 2 hard failure. 75 means we deliberately skipped (no network).

set -uo pipefail

# The repo root, derived from this script's own location so a fresh clone
# works wherever it lands (previously hardcoded to one Mac's home directory).
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON="$REPO/.venv/bin/python"
LOG_DIR="$REPO/logs/jobsweep"
LOCK_DIR="$REPO/logs/jobsweep/.run.lock"
LOG_RETENTION_DAYS=30

# launchd gives us no HOME. Playwright needs it (see note 1 above).
# (Deriving it from the repo path would only work if the checkout sits
# directly under $HOME, so resolve the user's home directory instead.)
export HOME="${HOME:-$(eval echo "~$(whoami)")}"
# Homebrew paths are not on launchd's default PATH.
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

mkdir -p "$LOG_DIR"
STAMP="$(date +%Y-%m-%d)"
LOG="$LOG_DIR/$STAMP.log"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] $*" >> "$LOG"; }

# ── Single-instance lock ──────────────────────────────────────────────
# mkdir is atomic on macOS; flock is not available. We record the PID so a
# lock orphaned by a hard crash or a forced sleep can be detected and
# cleared rather than blocking the digest forever.
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    STALE_PID="$(cat "$LOCK_DIR/pid" 2>/dev/null || echo "")"
    if [[ -n "$STALE_PID" ]] && kill -0 "$STALE_PID" 2>/dev/null; then
        log "SKIP: another sweep is already running (pid $STALE_PID)."
        exit 0
    fi
    log "WARN: clearing stale lock from pid ${STALE_PID:-unknown}."
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" 2>/dev/null || { log "FATAL: could not acquire lock."; exit 2; }
fi
echo "$$" > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

log "=== jobsweep starting (pid $$) ==="

# ── Wait for the network ──────────────────────────────────────────────
# Two different hosts, so one provider having a bad morning does not look
# like "this laptop is offline". ~2 minutes of patience total, which covers
# a normal wake-from-sleep Wi-Fi reassociation with room to spare.
network_up() {
    curl -sf -o /dev/null --max-time 8 "https://www.cloudflare.com/cdn-cgi/trace" && return 0
    curl -sf -o /dev/null --max-time 8 "https://dns.google/resolve?name=example.com" && return 0
    return 1
}

for attempt in $(seq 1 12); do
    if network_up; then
        log "Network reachable on attempt $attempt."
        break
    fi
    if [[ "$attempt" -eq 12 ]]; then
        # Deliberately quiet. No network is not a pipeline failure.
        log "SKIP: no network after 12 attempts (~2 min). Not a failure; will retry tomorrow."
        exit 75
    fi
    sleep 10
done

# ── Credentials ───────────────────────────────────────────────────────
# Prefer a dedicated env file so this one job's secrets are separable from
# the frozen app's. Falls back to the demo env. The sweep itself needs no
# secrets (deterministic, offline classifier, public boards), so a missing
# env file is a warning, not a fatal error.
ENV_FILE=""
for candidate in "$REPO/.env.jobsweep" "$REPO/.env.local-demo"; do
    [[ -f "$candidate" ]] && { ENV_FILE="$candidate"; break; }
done
if [[ -z "$ENV_FILE" ]]; then
    log "WARN: no env file found (.env.jobsweep or .env.local-demo) — continuing without one; the sweep needs no secrets."
else
    log "Using env file: $(basename "$ENV_FILE")"
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

# ── Run, held awake ───────────────────────────────────────────────────
# caffeinate -ims blocks idle sleep for the child's lifetime. It cannot stop a
# lid close, which is the accepted tradeoff: a missed delivery is fine.
cd "$REPO" || { log "FATAL: cannot cd to $REPO"; exit 2; }
log "Running pipeline..."
# --report is mandatory here: without it run.py prints only a one-line summary,
# and (as a second line of defence) refuses to mark postings seen. The full
# report lands in the log so the postings it marks seen were actually written
# down somewhere readable.
# Weekly mode (default "local"): run the sweep with no Claude and no credits,
# then build the page as a self-contained HTML file on the Desktop. Headless
# `claude -p` does not load the artifact publishing tools (verified
# 2026-12-06), so publishing the online page stays a manual step: say
# "publish my sweep" in any Claude session. JOBSWEEP_MODE=claude keeps the
# old headless-skill path; JOBSWEEP_MODE=raw is the bare sweep.
case "${JOBSWEEP_MODE:-local}" in
  raw)
    caffeinate -ims "$PYTHON" -m jobsweep.run --report >> "$LOG" 2>&1 ;;
  claude)
    caffeinate -ims "$HOME/.local/bin/claude" -p "/jobsweep" \
        --allowedTools "Bash Read Skill mcp__claude-artifacts__get_artifact mcp__claude-artifacts__publish_files" \
        >> "$LOG" 2>&1 ;;
  *)
    mkdir -p "$REPO/data/jobsweep"
    caffeinate -ims "$PYTHON" -m jobsweep.run --report \
        --json "$REPO/data/jobsweep/latest.json" >> "$LOG" 2>&1
    rc_sweep=$?
    if [[ -s "$REPO/data/jobsweep/latest.json" && $rc_sweep -ne 2 ]]; then
        "$PYTHON" -m jobsweep.html_report "$REPO/data/jobsweep/latest.json" \
            "$REPO/data/jobsweep/site" >> "$LOG" 2>&1
        "$PYTHON" -m jobsweep.html_report "$REPO/data/jobsweep/latest.json" \
            "$REPO/data/jobsweep/local" --inline >> "$LOG" 2>&1 \
          && cp "$REPO/data/jobsweep/local/index.html" "$HOME/Desktop/Leadership Openings.html" \
          && log "Page written to ~/Desktop/Leadership Openings.html"
    else
        log "Sweep hard-failed (rc=$rc_sweep); page NOT rebuilt, so a broken run never looks like a quiet week."
    fi
    (exit $rc_sweep) ;;
esac
RC=$?
log "Pipeline exited rc=$RC"

case "$RC" in
    0) log "Result: clean run." ;;
    1) log "Result: PARTIAL — some districts failed. Report was still written above." ;;
    2) log "Result: HARD FAILURE — see traceback above." ;;
    *) log "Result: unexpected exit code $RC." ;;
esac

# Breadcrumb for a dead-man's check: last successful-ish completion.
if [[ "$RC" -eq 0 || "$RC" -eq 1 ]]; then
    date -u +%Y-%m-%dT%H:%M:%SZ > "$LOG_DIR/last_success"
fi

# ── Prune old logs ────────────────────────────────────────────────────
find "$LOG_DIR" -maxdepth 1 -name '*.log' -type f -mtime "+$LOG_RETENTION_DAYS" -delete 2>/dev/null

log "=== jobsweep finished rc=$RC ==="
exit "$RC"
