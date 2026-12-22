#!/usr/bin/env bash
# respawn.sh — schedule a restart of THIS Claude Code or Codex CLI in its terminal
# (iTerm window or tmux pane) — or of THIS Claude Code background session (no
# terminal: stopped and resumed through the daemon) — resuming a session
# (typically right after a session-stripper strip). The agent calls this as its
# LAST action, then ends its turn; a detached watcher does the rest.
#
# Usage:
#   respawn.sh [<session-id>] [--swap <pending>] [--prompt-file FILE | --prompt "kickoff" | --no-prompt] [--grace N] [--force] [--cmd "claude ..."] [--dry-run]
#
# <session-id>  session to resume. Default: the verified calling session (this
#               session) — correct for in-place strips. Pass the NEW id after
#               a forked strip.
# --swap        path to a stripped `<session>.jsonl.pending` copy (made by
#               session-stripper's copy-first flow). After the CLI process is
#               confirmed dead — the only moment nothing writes the session
#               file — the watcher runs `stripper.py apply` to atomically swap
#               it over the original, then relaunches. If apply refuses or
#               fails, the session is relaunched UNSTRIPPED (fail-open) and
#               the kickoff prompt says so. The pending's original must be the
#               session being resumed.
# --prompt-file file holding the kickoff message (UTF-8 text). Preferred: the text
#               never appears on any command line, so no character can break it.
# --prompt      the same, given inline: only for short plain text, because YOUR
#               shell parses it first (an apostrophe can end the quoting there).
#               Either way the message is copied to a private file (mode 0600)
#               under ~/.claude/respawn/kickoff/ and the resumed CLI only gets
#               a short fixed prompt telling it to read that file.
# --grace       seconds before rechecking ownership and stopping the CLI (default 15)
# --force       escalate to SIGTERM after 20s instead of waiting out a long turn
# --cmd         full relaunch command override, e.g. --cmd "claude --model opus".
#               Skips flag reconstruction; the CLI's resume selector is appended.
# --dry-run     synchronously verifies and prints the plan; starts no watcher
#
# Terminal backend and caller identity come from the companion agent-chat CLI.
# Codex requires a current, unique thread-id title, never inherited terminal env.
#
# The relaunch command is rebuilt from the running Claude Code's exact argv: all
# flags are kept (e.g. --dangerously-skip-permissions, --model) EXCEPT session
# selectors, which are stripped so the wrong session can't be resumed:
#   -c/--continue, -r/--resume [id], --from-pr [ref], --session-id <id>,
#   --fork-session, -w/--worktree [name]/--tmux (would create a new worktree
#   instead of resuming in place), --bg; and any prompt it was launched with.
# A background session is resumed with `claude --bg --resume <id>`: the daemon
# wakes the same job with its saved options.
# The session comes back in the account it runs in: its CLAUDE_CONFIG_DIR (or its
# absence) is proved against that account's live records and set explicitly on
# the relaunch command, whatever the pane's shell or the watcher has.
# Watcher log: ~/.claude/respawn/respawn.log

set -u
SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")" && pwd)"
BASE="$HOME/.claude/respawn"
mkdir -p "$BASE"

die() { echo "respawn: $*" >&2; exit 1; }
sq() { local s="$1" q="'"; s=${s//$q/$q\\$q$q}; printf '%s%s%s' "$q" "$s" "$q"; }

need() { [ $# -ge 2 ] || die "$1 needs a value"; }

SID="" KICKOFF="" MSG="" MSGFILE="" HAVE_MSG="" HAVE_FILE="" KICKFILE="" GRACE=15 FORCE="" DRY="" CMD="" SWAP="" NOKICK=""
while [ $# -gt 0 ]; do
  case "$1" in
    --prompt) need "$@"; MSG="$2"; HAVE_MSG=1; shift 2;;
    --prompt-file) need "$@"; MSGFILE="$2"; HAVE_FILE=1; shift 2;;
    --no-prompt) NOKICK=1; shift;;
    --grace) need "$@"; GRACE="$2"; shift 2;;
    --force) FORCE=1; shift;;
    --cmd) need "$@"; CMD="$2"; shift 2;;
    --swap) need "$@"; SWAP="$2"; shift 2;;
    --dry-run) DRY="dry"; shift;;
    -*) die "unknown arg '$1' (see header of $0)";;
    *) [ -n "$SID" ] && die "multiple session ids given"; SID="$1"; shift;;
  esac
done

# Everything about the kickoff is checked here, while the old CLI still runs.
[ -z "$HAVE_MSG" ] || [ -z "$HAVE_FILE" ] || die "use either --prompt or --prompt-file, not both"
[ -z "$HAVE_FILE" ] || [ -z "$NOKICK" ] || die "use either --prompt-file or --no-prompt, not both"
if [ -n "$HAVE_FILE" ]; then
  [ -f "$MSGFILE" ] || die "--prompt-file is not a regular file: $MSGFILE"
  [ -r "$MSGFILE" ] || die "--prompt-file is not readable: $MSGFILE"
  LC_ALL=C grep -q '[^[:space:]]' "$MSGFILE" || die "--prompt-file is empty: $MSGFILE"
  iconv -f UTF-8 -t UTF-8 < "$MSGFILE" >/dev/null 2>&1 || die "--prompt-file is not valid UTF-8 text: $MSGFILE"
fi
# --cmd is typed into a shell: a newline would submit half of it, a tab completes
[[ "$CMD" != *[[:cntrl:]]* ]] || die "--cmd must not contain newlines, tabs or other control characters"

# Use the same identity and ownership implementation as peer control. Resolve
# the sibling checkout first so an older PATH install cannot bypass this guard.
AC="$SCRIPT_DIR/../../agent-chat/scripts/agent-chat"
[ -x "$AC" ] || AC="$(command -v agent-chat 2>/dev/null || true)"
[ -x "$AC" ] || die "agent-chat is required for verified session/terminal identity; install the companion skill"
IDENTITY=$("$AC" whereami --porcelain) || die "couldn't resolve caller identity"
read -r CLI ORIGIN_SID TB TA TERM_SOURCE <<< "$IDENTITY"
case "$CLI" in claude|codex) ;; *) die "caller identity is missing, ambiguous, or unsupported ($CLI)";; esac
if [ -z "$TB" ] || [ "$TB" = none ]; then
  [ "$CLI" = codex ] && die "can't prove this session's pane; enable 'agent-chat setup-codex --title-id', restart the TUI, and register again"
  die "can't prove this session's pane: it runs neither in an iTerm2/tmux pane nor as a Claude Code background session"
fi
[ -n "$SID" ] || SID="$ORIGIN_SID"
[[ "$SID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] \
  || die "'$SID' does not look like a session id (pass one explicitly)"
[[ "$GRACE" =~ ^[0-9]+$ ]] || die "--grace must be a nonnegative number of seconds"
if [ "$TB" = bg ]; then
  # A Claude Code background session: its worker runs on a daemon-owned pty,
  # so the proof is Claude Code's own live record (pid + start time + job).
  HOLDER=$("$AC" _cc-holder "$ORIGIN_SID") || die "can't prove this background session's process — nothing scheduled"
  read -r CLI_PID CLI_BIRTH _ JOB _ BG_CWD <<< "$HOLDER"
  [ -d "$BG_CWD" ] || die "the background session's folder is gone, it could not be resumed there: $BG_CWD"
  [ "$JOB" = "$TA" ] || die "session $ORIGIN_SID runs as job $JOB, not $TA — nothing scheduled"
  TTY_PATH="-" SHELL_PID="-" SHELL_BIRTH="-"
else
  PROOF=$("$AC" _session-proof "$CLI" "$ORIGIN_SID" "$TB" "$TA") \
    || die "the pane's current foreground CLI isn't provably this session — nothing scheduled"
  read -r TTY_PATH CLI_PID CLI_BIRTH SHELL_PID SHELL_BIRTH <<< "$PROOF"
  case "$(ps -o comm= -p "$SHELL_PID" 2>/dev/null)" in
    *zsh|*bash|*fish|*/sh|sh|-*) ;;
    *) die "the CLI isn't running under a shell; quitting it could close the pane";;
  esac
fi

# Claude Code keeps sessions and background jobs per config dir (= account). This
# script runs inside the session, so it has the session's own value; prove it.
CONFIG_DIR="" LAUNCH_ENV=""
if [ "$CLI" = claude ]; then
  CONFIG_DIR="${CLAUDE_CONFIG_DIR:-}"
  case "$CONFIG_DIR" in
    ''|/*) [[ "$CONFIG_DIR" != *[[:cntrl:]]* ]] || die "CLAUDE_CONFIG_DIR contains control characters";;
    *) die "CLAUDE_CONFIG_DIR must be an absolute path, got: $CONFIG_DIR";;
  esac
  ACCOUNT="${CONFIG_DIR:-$HOME/.claude}"
  grep -Eqs "\"sessionId\"[[:space:]]*:[[:space:]]*\"$ORIGIN_SID\"" "$ACCOUNT/sessions/$CLI_PID.json" \
    || die "session $ORIGIN_SID (pid $CLI_PID) is not running in the account $ACCOUNT, nothing scheduled (check CLAUDE_CONFIG_DIR)"
  [ "$TB" != bg ] || [ -f "$ACCOUNT/jobs/$JOB/state.json" ] \
    || die "background job $JOB not found in the account $ACCOUNT, nothing scheduled"
  if [ -n "$CONFIG_DIR" ]; then
    LAUNCH_ENV="/usr/bin/env"
    # A provider login exported by the pane's shell would replace the account's
    # own login: drop each one this session doesn't have either.
    for v in ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_BASE_URL ANTHROPIC_PROFILE \
             CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY; do
      [ -n "${!v:-}" ] || LAUNCH_ENV="$LAUNCH_ENV -u $v"
    done
    [ -z "${CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC:-}" ] \
      || LAUNCH_ENV="$LAUNCH_ENV $(sq "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=$CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")"
    LAUNCH_ENV="$LAUNCH_ENV $(sq "CLAUDE_CONFIG_DIR=$CONFIG_DIR") "
  else
    LAUNCH_ENV="/usr/bin/env -u CLAUDE_CONFIG_DIR "
  fi
fi

# `env` carries the account to one real executable, not to an alias or `cd x && y`.
check_command() {
  python3 - "$1" <<'PY'
import os, re, shlex, shutil, sys
lex = shlex.shlex(sys.argv[1], posix=True, punctuation_chars=True)
lex.whitespace_split, lex.commenters = True, ''
try: words = list(lex)
except ValueError: sys.exit(0)                 # unbalanced quotes: the syntax check reports it
if any(re.fullmatch(r'[;&|()]+', w) for w in words):
    sys.exit('the relaunch command must be one plain command (no && ; | or parentheses)')
while words and re.match(r'[A-Za-z_]\w*=', words[0]): words.pop(0)
if not words or not shutil.which(os.path.expanduser(words[0])):
    sys.exit(f'command not found (aliases do not work here): {words[0] if words else "(empty)"}')
PY
}

# --swap: validate up front so a typo dies HERE, not in the detached watcher.
STRIPPER=""
if [ -n "$SWAP" ]; then
  [ "$CLI" = "claude" ] || die "--swap is for Claude Code sessions only"
  case "$SWAP" in
    *.pending) ;;
    *) die "--swap expects a <session>.jsonl.pending file, got: $SWAP";;
  esac
  SWAP="$(cd "$(dirname "$SWAP")" 2>/dev/null && pwd)/$(basename "$SWAP")" \
    || die "--swap path not found: $SWAP"
  [ -f "$SWAP" ] || die "--swap pending file not found: $SWAP"
  ORIG="${SWAP%.pending}"
  [ -f "$ORIG" ] || die "--swap original not found: $ORIG"
  ORIG_SID="$(basename "$ORIG" .jsonl)"
  [ "$ORIG_SID" = "$SID" ] \
    || die "--swap pending belongs to session $ORIG_SID but resuming $SID — swapping one session's file while resuming another is almost certainly a mistake"
  [ "$ORIG_SID" = "$ORIGIN_SID" ] || die "--swap must belong to the session being stopped"
  STRIPPER="$SCRIPT_DIR/../../session-stripper/scripts/stripper.py"
  STRIPPER="$(cd "$(dirname "$STRIPPER")" && pwd)/$(basename "$STRIPPER")" 2>/dev/null
  [ -f "$STRIPPER" ] || die "session-stripper not found next to respawn (needed for --swap): $STRIPPER"
fi

# Rebuild the relaunch command (shell syntax: it is typed into the pane's shell,
# or run by the watcher for a background session) and resume $SID. Claude Code's
# flags come from its exact argv, minus session selectors, worktree/background
# creation and any prompt it was launched with.
if [ "$CLI" = "codex" ]; then
  # codex: resume is a subcommand; flags aren't reliably re-derivable from ps,
  # so keep it simple (config/profile carries the settings anyway)
  RELAUNCH="${CMD:-codex} resume $SID"
elif [ "$TB" = bg ]; then
  # The daemon wakes a stopped job under its own id with its saved options.
  # A fork is a new session: it gets the job's saved options explicitly.
  if [ -n "$CMD" ]; then BASE_CMD="$CMD"
  elif [ "$SID" = "$ORIGIN_SID" ]; then BASE_CMD="claude"
  else FLAGS=$("$AC" _job-flags "$JOB"); BASE_CMD="claude${FLAGS:+ $FLAGS}"; fi
  RELAUNCH="cd $(sq "$BG_CWD") && $LAUNCH_ENV$BASE_CMD --bg --resume $SID"
else
  BASE_CMD="${CMD:-$("$AC" _launch-cmd "$CLI_PID" resume 2>/dev/null || echo claude)}"
  RELAUNCH="$LAUNCH_ENV$BASE_CMD --resume $SID"
fi
[ "$CLI" != claude ] || check_command "$BASE_CMD" || die "nothing scheduled"

if [ -n "$NOKICK" ]; then
  KICKOFF=""   # --no-prompt: resume without a kickoff message
elif [ -n "$MSG$MSGFILE" ]; then
  # The message goes into a private copy; only this fixed sentence is ever quoted
  # into a command line. (A copy, so later edits of the source file don't matter.)
  mkdir -p "$BASE/kickoff" && chmod 700 "$BASE/kickoff" || die "cannot create $BASE/kickoff"
  if [ -n "$DRY" ]; then
    KICKFILE="$BASE/kickoff/$SID.XXXXXX"
  else
    KICKFILE=$(umask 077; mktemp "$BASE/kickoff/$SID.XXXXXX") || die "cannot create a kickoff file in $BASE/kickoff"
    if [ -n "$HAVE_FILE" ]; then cat -- "$MSGFILE" > "$KICKFILE" && cmp -s -- "$MSGFILE" "$KICKFILE"
    else printf '%s\n' "$MSG" > "$KICKFILE"; fi || die "cannot write the kickoff file $KICKFILE"
  fi
  KICKOFF="[respawn] Your CLI was restarted. Read the file $KICKFILE and continue from there."
else
  if [ -n "$SWAP" ]; then
    KICKOFF="[respawn] Your CLI was restarted after a session strip: the stripped pending copy was swapped in while the CLI was dead. The tail of your final pre-restart turn (the stripping commands themselves) was discarded by design - do NOT re-run the strip. Re-read your recent context and continue where you left off."
  elif [ "$SID" != "$ORIGIN_SID" ]; then
    KICKOFF="[respawn] Your CLI was restarted into the stripped fork of your session (new session id $SID; the original $ORIGIN_SID is untouched). The stripping turn itself is not in the fork - do NOT re-run the strip. Anything keyed to the old id is stale: if you were registered on agent-chat, register again under the same name (agent-chat register NAME). Re-read your recent context and continue where you left off."
  else
    KICKOFF="[respawn] Your CLI was restarted, resuming your session. Re-read your recent context and continue exactly where you left off."
  fi
  # Claude Code stops a session's background shells and monitors when it exits
  [ "$CLI" = claude ] && KICKOFF="$KICKOFF Background shells and monitors from before the restart (e.g. an agent-chat watch) were stopped - re-arm the ones you still need."
fi

# Last check before anything is scheduled: the exact line must be complete shell
# syntax (a stray quote in --cmd would leave the pane waiting for more input).
LAUNCH="$RELAUNCH${KICKOFF:+ $(sq "$KICKOFF")}"
printf '%s\n' "$LAUNCH" | /bin/bash -n 2>/dev/null \
  || die "the relaunch command is not valid shell syntax, nothing scheduled (check the quotes in --cmd): $RELAUNCH"

WAIT_EXIT=900
[ -n "$FORCE" ] && WAIT_EXIT=20

if [ -n "$DRY" ]; then
  if [ "$TB" = bg ]; then
    echo "DRY RUN: verified Claude Code background session $ORIGIN_SID (job $JOB), pid $CLI_PID born $CLI_BIRTH, cwd $BG_CWD."
    echo "Would wait for its turn to end, run: claude stop $JOB, then: $RELAUNCH (kickoff passed as a command-line argument)."
  else
    echo "DRY RUN: verified $CLI session $ORIGIN_SID on $TB $TA ($TTY_PATH), pid $CLI_PID born $CLI_BIRTH, shell $SHELL_PID born $SHELL_BIRTH."
    echo "Would resume: $RELAUNCH (kickoff passed as a command-line argument)."
  fi
  [ "$CLI" != claude ] || echo "Account: $ACCOUNT"
  [ -z "$KICKOFF" ] || echo "Kickoff: $KICKOFF"
  [ -z "$KICKFILE" ] || echo "The kickoff message is valid and would be copied to that file (none written in a dry run)."
  [ -z "$SWAP" ] || echo "Would apply after exit: $SWAP"
  exit 0
fi

nohup "$SCRIPT_DIR/respawn-watcher.sh" "$TB" "$TA" "$SID" "$RELAUNCH" "$KICKOFF" "$GRACE" "$WAIT_EXIT" "$DRY" "$CLI" "$SWAP" "$STRIPPER" "$ORIGIN_SID" "$TTY_PATH" "$CLI_PID" "$CLI_BIRTH" "$SHELL_PID" "$SHELL_BIRTH" "$AC" "$KICKFILE" "$CONFIG_DIR" "$LAUNCH_ENV" \
  >> "$BASE/respawn.log" 2>&1 &
disown

echo "Respawn scheduled${DRY:+ (DRY RUN)} on $TB ($TA), cli=$CLI."
[ -n "$SWAP" ] && echo "Swap after exit: $SWAP → ${SWAP%.pending}"
echo "Relaunch command: $RELAUNCH"
[ -z "$KICKFILE" ] || echo "Kickoff message: $KICKFILE"
echo "Log: $BASE/respawn.log"
if [ "$TB" = bg ]; then
  echo "IMPORTANT: end your turn NOW. After ${GRACE}s the watcher re-verifies this exact session, waits for your turn to end, then stops background job $JOB (terminals attached to it are re-attached afterwards)."
else
  echo "IMPORTANT: end your turn NOW. After ${GRACE}s the watcher re-verifies this exact session, then quits it ($CLI)."
fi
