---
name: sess
description: "The user's session manager for Claude Code and Codex sessions: the sess web app (http://127.0.0.1:8787, where they read and drive sessions, answer dialogs and see workers nested under their parent), session states (active / parked / done) and `park` (distill into PARK NOTES, strip into a fork, stop, resume later). Use when: (1) you spawn other agents or workers - use `agent-chat spawn --bg` (with --worker for helpers), never new iTerm windows; (2) the user wants to park / shelve a session, mark sessions done or active, or list sessions with state, context and cache; (3) reading a parked session's notes; (4) a session is asked by `sess park` to write PARK NOTES; (5) questions about sess, background sessions, or where the user sees you. Triggers on: sess, park this session, spawn workers, spawn a codex worker, background session, session states, which sessions are parked."
---

# sess web: where the user sees and drives sessions

sess is a local app at **http://127.0.0.1:8787** (the Simmer app). The user can do all of their session work there, without any terminal windows:
- **Sidebar:** projects, then the current transcript of each branch. Claude Code and Codex sit side by side.
- **Conversation:** read from the transcript (Claude) or from the Codex daemon. Tool calls are collapsed.
- **Message box:** the user's messages reach you as normal typed prompts. For Claude that is the session's terminal input; for Codex, a turn on your thread.
- **Dialogs as cards:** permission prompts, `AskUserQuestion` and plan approval (`ExitPlanMode`) show up as buttons. Codex command and patch approvals do too. Whoever answers first wins, the terminal or sess. So keep using these dialogs normally when you need a decision.
- **Waking:** a closed session wakes when the user writes to it. sess resumes it as a background job.
- **Slim:** The user can open **Slim…** on an idle or closed Claude session and continue in a smaller fork without sending a prompt. Smart uses Haiku to summarize large inline text tool results and saves each full result beside the fork.

## Spawning other agents: no windows

The user works with background sessions, so a new iTerm or tmux window is clutter. Start agents headless:

```
agent-chat spawn <name> --bg [--worker] [--dir <path>] --prompt "task"                 # Claude Code background session
agent-chat spawn <name> --bg [--worker] [--dir <path>] --cmd codex --prompt "task"     # Codex app-server daemon thread
```
- **`--worker`:** a helper for **your current task**, such as a parallel researcher, reviewer or builder that reports back to you. sess nests it under you, with its status rolled up onto your row.
- **`--session`:** an **independent session**, for example one the user asked you to start in another folder or for another project. It shows as its own session, marked "started by" you.
- **Neither flag** means `auto`: a spawn into your folder or a subfolder of it counts as a worker, anything else as a session. Pass the flag when you know.
- **Forks:** stripping and rewinding continue the branch. If a native fork and its source both continue, the fork starts a separate branch.
- Spawns are recorded in `~/.claude/agent-chat/spawns/<child-session-id>.json`, with `spawned_by` and `role`. The new agent registers itself on agent-chat under `<name>`.
- **Codex daemon threads** have no terminal. agent-chat delivers DMs to them with `codex queue` (an idle thread is woken). The user opens them in sess, or with `codex resume <thread-id>`.
- Use a window (`--tab`, `--pane`) only when the user explicitly asks to watch a terminal.

## If you are a background session

- `claude --bg` sessions have no terminal. The user uses sess, or `claude attach <job>`.
- Your hooks may include sess's `PermissionRequest` hook, from `~/.claude/sess/hooks-settings.json`. It only relays dialogs to the sess UI. If sess isn't running it does nothing, and the terminal dialog decides.
- `/effort` and `/model` typed from sess save the user's per-model defaults, the same as typing them anywhere.

# sess: session states and park

`~/bin/sess` is `scripts/sess.py`. It reuses agent-chat's `keepalive.py`, which provides:
- session discovery: live records, pid plus start time verified
- transcript facts: exact request send time, context, cache warmth, pending background tasks
- inbox delivery

The web app uses `scripts/sess_api.py` (API version 1) for the skills integration. Stripping and verification run through the stripper CLI's JSON output.

## Claude accounts

Each Claude subscription has a letter: A is the usual one, B, C and so on are set up in Settings. New Claude
sessions use A by default. Choose another one in New when the user requests it, or when A's weekly usage is
near its limit and the other has room. Check the meters at the bottom of the sidebar. For a worker, pass
`--account b` (or `c`, ...) to `agent-chat spawn --worker --bg`. The badge shows the letter of the session's
account. Worker placement follows the lead that started it. Resume or attach an existing session on its own
account. Every account but A uses its separate Claude config directory with Remote Control off.

## States per branch
- **active**: the default. The user will be back soon. The keepalive treats it normally.
- **parked**: distilled, stripped into a fork, process stopped. Nothing runs and no tokens are spent. Resume the fork later.
- **done**: finished. Hidden from `sess ls` unless `--all`.

A parked session that is running again shows as active in `sess ls`, which flips it back.

## park
```
sess park <session> [--notes | --no-notes] [--force] [--dry-run]
```
`<session>` can be an agent-chat name, a Claude session title, a session-id (or prefix), or a `.jsonl` path.

1. **Price check.** It reads when the last request was sent:
   - **Warm cache** (< 50 min): it asks for park notes automatically. That costs one turn of cache reads, i.e. cents.
   - **Cold cache:** notes would re-write the whole context first (~2× input price, about $6 at 760k). sess prints the price and needs `--notes` (pay) or `--no-notes` (strip only, $0).
2. **Notes.** sess sends the session a `[sess park]` message through its inbox. The session replies with PARK NOTES in a fixed shape between `<<<PARK NOTES>>>` and `<<<END PARK NOTES>>>`, then ends its turn. The notes are plain dialogue text, so they survive the strip.
3. **Strip.** It runs `stripper strip-all --new-fork`: tool output, thinking and superseded attachments go, and every word of the dialogue stays. The fork must pass `verify` and contain the notes, or nothing else happens.
4. **Stop.** It stops the old process: SIGTERM, or `claude stop` for background jobs. It refuses while the session is busy, or while background tasks it launched are still running, since stopping would kill them. `--force` overrides.
5. **Record.** After the stop succeeds, sess marks the branch parked and saves its notes in `~/.claude/sess/state.json`. A stop failure returns an error and leaves the verified fork on disk.

Resume with the command printed by sess. If the agent-chat `SessionStart` hook verifies the lineage and the original terminal or job, the name follows the fork automatically. When resuming into a new job or pane, re-register under the same name to pick up pending DMs.

## When YOU receive a `[sess park]` message
Write the PARK NOTES exactly in the requested shape, as your reply. No tools, no advisor, no subagents. Then stop. Be concrete: numbers, IDs, file paths with lines, URLs, and the commands that re-create what only lived in tool output. Everything not written there is still in the original transcript, but nobody will read it unless the notes point to it.

## slim: smaller copy of a running session, done by sess
```
sess slim <agent-name|session-id|title|me> [--mode strip|stripmail|offload|distill|smart] [--keep N] [--by <your name>] [--wait|--no-wait]
sess slim --status <id>      sess slim --cancel <id>
```
Use `stripmail` to also shorten older agent mail. The last six hours of mail and the last three messages per sender stay, and automatic pings become short markers. Read an original with `stripper.py show-mail <fork.jsonl> <id>`.

The agent-facing Slim button. Use it, not a hand-made strip and `claude --bg --resume`, whenever sess is running.
- **When:** at once if the session is idle; a busy one is queued and slimmed as soon as its turn ends and any dialog is answered. Queued messages to it go first. Background work still running keeps it waiting (a stop would kill it). `me` (your own session, from `CLAUDE_CODE_SESSION_ID`) always runs after the current turn: end your turn right after the command.
- **What:** the same procedure as Slim: stop the old process and verify it is gone, fork it smaller (default `strip`, keep 10 prompts), resume the fork as a background job in the same account (A/B), and move the agent-chat name, workers, keep-warm and holds to it. Never two live copies.
- **After:** the new copy gets one message: it was slimmed by `--by` (default: your agent-chat name), and to continue where it was. sess shows it as a quiet "slimmed by <name> · <before>k → <after>k" divider.
- **Output:** for an idle target it waits and prints the new session id; otherwise a request id for `--status`. Only background sessions: a terminal session is refused.
- **Exit 3:** sess isn't running (or doesn't answer). Fall back to the session-stripper and respawn skills.

## Other commands
```
sess ls [--all]                     state · status · context · cache · title · id · folder
sess state <session> active|parked|done
sess done <session>                 archive the branch, like Archive in the web app
sess card <session>                 the park notes
```
