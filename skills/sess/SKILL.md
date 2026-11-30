---
name: sess
description: "Session states for Claude Code sessions (active / parked / done) and `park`: distill a session into PARK NOTES, strip it into a small fork, stop its process, and resume the fork later. Use when Victor wants to: (1) park / put away / shelve a session he isn't using now, (2) mark sessions done or active, (3) list sessions with their state, context size and cache status, (4) read a parked session's notes, (5) when a session is asked by `sess park` to write PARK NOTES. Triggers on: park this session, park <name>, sess, session states, which sessions are parked, put this session away."
---

# sess: session states and park

`~/bin/sess` is `scripts/sess.py`. It reuses agent-chat's `keepalive.py`, which provides:
- session discovery: live records, pid plus start time verified
- transcript facts: exact request send time, context, cache warmth, pending background tasks
- inbox delivery

It also uses session-stripper's `strip-all` / `verify`.

## States (per lineage: a session plus the forks stripped from it)
- **active**: the default. Victor will be back soon. The keepalive treats it normally.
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
5. **Record.** It marks the lineage parked in `~/.claude/sess/state.json` and saves the notes as `~/.claude/sess/cards/<lineage>.md`.

Resume: `cd <project> && claude -r <fork-id>` (sess prints it). If the session was on agent-chat, its notes say to re-register under the same name. Until then, DMs to it are stored, not delivered.

## When YOU receive a `[sess park]` message
Write the PARK NOTES exactly in the requested shape, as your reply. No tools, no advisor, no subagents. Then stop. Be concrete: numbers, IDs, file paths with lines, URLs, and the commands that re-create what only lived in tool output. Everything not written there is still in the original transcript, but nobody will read it unless the notes point to it.

## Other commands
```
sess ls [--all]                     state · status · context · cache · title · id · folder
sess state <session> active|parked|done
sess card <session>                 the park notes
```
