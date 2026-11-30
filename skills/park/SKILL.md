---
name: park
description: "Park THIS session: write PARK NOTES, then strip it into a small fork and close it, so it costs nothing until Victor resumes it. Use when Victor types /park, or says park this session / put this session away / shelve it."
---

# /park: park this session

Victor wants to put this session away. Afterwards it is stripped: tool output, thinking and old attachments go, and every word of the dialogue stays. Then it is closed. He resumes the stripped fork later.

Do exactly this, in one turn:

1. **Write PARK NOTES as your reply text**, in this exact shape. Write them as plain text in your message, not to a file.

```
<<<PARK NOTES>>>
## Where we are
(2-5 lines)
## Open items / next steps
## Key facts that live only in tool output or files
(numbers, names, IDs, findings - each with a pointer to re-read it: file path[:line], URL, or command)
## Decisions (one line each, with the why)
## Dates / deadlines
## On resume
(if you are on agent-chat: `agent-chat register <your name>`; what to re-check first)
<<<END PARK NOTES>>>
```

   Be concrete and keep it under ~1500 words. Facts that only appeared in tool output vanish from your context after the strip, unless the notes carry them or point to where they can be re-read. The full original transcript stays on disk.

2. **Then, as your LAST tool call, run:**

```bash
~/bin/sess park --self --detach
```

3. **End your turn** with one short line, e.g. "Parked; resume with `sess ls`." Don't do anything else. A detached worker waits for your turn to end, then strips the session into a fork, verifies the notes are in it, and stops this process.

No advisor and no subagents for this.

**When NOT to park:**
- **Background tasks you started are still running** (agents, background shells, monitors). Stopping would kill them, and the worker refuses anyway. Tell Victor what is running instead.
- **You're in the middle of something Victor is waiting for.** Say so first.
