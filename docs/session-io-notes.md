# Reading from and writing to a live session

Phase 2 needs two things Phase 1 did not: an agent's output has to reach a channel, and a message
typed in that channel has to reach the agent. The design document flagged the second as the risky
one — *writing into an existing interactive TTY session is not reliable* — so this was measured
before anything was built, the way `hook-payload-notes.md` was.

- **Claude Code version observed:** 2.x
- **Measured on:** 2026-07-21
- **Method:** nested headless sessions (`claude -p`) driven from another session, with a passive
  hook wired to `Stop`, `Notification` and `SessionEnd`

---

## The three findings that shape Phase 2

1. **The `Stop` hook carries the assistant's text.** `last_assistant_message` is a plain string
   holding the final assistant message of the turn. Output can be relayed through exactly the
   mechanism Phase 1 already uses — a hook, a bridge, an HTTP call — with no transcript parsing.
2. **`--resume` continues the same session.** Same `session_id`, same transcript, context intact.
   This is how a message gets *in*; there is no bidirectional stream to write to.
3. **Two writes that overlap in time fork silently.** Two resumes of one session at the same
   moment both succeed, both append, and neither sees the other's turn. Nothing errors, nothing
   is corrupted, and the conversation quietly becomes two threads in one file.

The third was first read as "so nothing may write into a session somebody has open", and that
reading was too broad — see the versioned measurements below. One writer at a time preserves the
durable session. Whether an already-open desktop view renders an external writer's turn live is a
separate client-state question.

---

## Reading a session

### The Stop hook

Fires once per turn. Observed payload keys:

```
last_assistant_message   stop_hook_active   session_id   transcript_path
prompt_id   cwd   permission_mode   effort   background_tasks   session_crons
```

`last_assistant_message` was a `str` carrying the exact reply — `'noted'` and `'8412'` in the two
measured turns — with `stop_hook_active: False`.

This is the output path. It needs no new machinery: a `Stop` hook posting to the control plane is
the same shape as the approval bridge, and the same fail-closed reasoning does *not* apply, because
failing to relay a message is a lost message rather than an unsupervised command.

### The transcript is not the interface

The transcript at `transcript_path` is clean, append-only JSONL — measured at 998 lines with zero
unparseable ones, records chained by `parentUuid`, assistant content split into `text`,
`thinking` and `tool_use` blocks.

**It is still the wrong thing to build on.** The documentation is explicit that the entry format is
internal and changes between versions, so anything parsing it breaks on a release. The measurement
above says it would work *today*; the documentation says it will not keep working. The `Stop` hook
gives the same text with a supported contract, so there is no reason to take the risk.

Recorded here only so nobody re-derives it and reaches the opposite conclusion.

### Other hooks worth knowing about

`SessionEnd` fired with `reason: other` for headless runs. `Notification` — which carries a
`notification_type` including `agent_needs_input` and `agent_completed` — did **not** fire during
headless runs with no permission prompts, so it is untested here and is the likely mechanism for
"the agent is waiting on you" in an interactive session.

---

## Writing to a session

There is no input stream. `--output-format stream-json` is output-only; there is no documented
`--input-format`, and no way to feed a message into an already-running process. The way in is to
start a new turn against the existing session:

```bash
claude -p --resume <session_id> "the user's message" --output-format json
```

Measured: session `5bb486b8…` was told to remember the number 8412 in one turn, then resumed in a
separate process and asked for it back. It answered `8412`, and the returned `session_id` was
unchanged. Context carries; the session is continued rather than forked.

**Cost scales with conversation length.** Each resumed turn reported ~24,900 cached input tokens
for a session holding only a handful of messages, because every turn replays the whole
conversation. A navigator session that has been running for hours will re-read all of it on every
message relayed from a chat. That is a per-message cost, and it is the argument for keeping the
driver lean and compacting it often — which is how this project is already used.

**Practical detail:** a backgrounded `claude -p` warns `no stdin data received in 3s` and prints it
*before* the JSON, which breaks a naive parse. Redirect `< /dev/null`.

---

## Concurrent access: the hazard that decides the design

Two `--resume` calls against one session, launched at the same instant:

| | Result |
|---|---|
| Both processes | Succeeded — `subtype: success`, one answered `ALPHA`, the other `BETA` |
| `session_id` | Identical for both |
| Transcript | Grew from 15 to 27 lines, **zero unparseable** |
| Context each saw | `cache_read_input_tokens: 24861` for **both** — the same pre-fork state |

Nothing failed. No lock, no warning, no error. But the second turn did not see the first: both
answered from the same history, and both appended. The documentation describes the same thing for
the interactive case — *"if you resume the same session in two terminals without forking, messages
from both interleave into one transcript."*

**One of the two turns then disappeared.** Asked afterwards to list everything it had been asked,
the session answered:

```
- Remember the number 8412 and reply "noted"
- Recall the number, digits only
- Reply with only "BETA"
- List every distinct thing asked in this conversation, in order
```

`ALPHA` is not there. Both turns succeeded, both were written to the transcript, and only one
lineage survived into the conversation the next resume sees. The other was orphaned.

So the failure mode is not a crash. It is a turn that reported success and then quietly stopped
being part of the conversation — which is worse, because nothing reports it and the transcript
still parses cleanly.

### Continuity, when there is only one writer

The same test proves the property Phase 2 depends on. Four turns issued from four separate
processes were all remembered as one conversation, in order. A message relayed from a chat is not a
side channel: it lands in the session itself, and someone resuming that session in a terminal
afterwards sees it in the history like any other turn.

That is what makes handoff work, and it holds exactly as long as one writer owns the session.

### What this forces, and what it does not

The narrow reading of the above — *therefore nothing may write into a session somebody has open* —
was wrong, and it cost two days of building around a wall that was not there.

**Measured in the original proof:** a message typed in Telegram was delivered with
`claude -p --resume` into a session the desktop app had open, and that version of the app picked the
turn up and displayed it.

**Measured again on 2026-07-23:** the original live proof used Claude Code `2.1.215`. During the
regression Halyard's standalone CLI was `2.1.216`, while Claude Desktop `1.24012.1` owned the open
session with its bundled Claude Code `2.1.217`. Halyard's separate `claude -p --resume` process
still appended the phone turn to the same transcript and parent chain, but the already-open
desktop process did not render that writer's event. The app displayed it after the
session/application was reopened and the transcript was loaded again.

There was a second Halyard-side difference. The working external turn passed no `--model` and
continued on the open session's `claude-opus-4-8`. A later change added a default
`--model sonnet`; the non-refreshing turns consequently ran as `claude-sonnet-5`. That change was
based on a fresh headless `claude -p` measurement, which used haiku, not a resumed Desktop session.
The working resume itself proves the assumption did not transfer.

That does not establish that live display is unsupported; the earlier measurement proves that it
worked. Halyard now restores both properties of the working path: it prefers Claude Desktop's
bundled Claude Code engine on macOS, and it supplies no model override unless one was explicitly
chosen. The version-matched live result still has to be measured in the open app; durable
persistence alone does not prove it.

What the fork measurement actually establishes is narrower: **two writes that overlap in time**
diverge. One writer at a time is fine, whoever it is. So:

- Sends are serialised per session in the runner, so Halyard never races itself.
- The case left is a person typing at the desk in the same moment a message arrives from the
  channel. That is a real hazard and a rare one — being away is what makes somebody use the phone.

No ownership model, no handoff protocol, no registry field recording how a session was born. A
session is addressable by name, and messages go into its durable history. A live desktop view may
need to be reopened to render an externally resumed turn.

### Running it from the right directory

`claude --resume <id>` looks for the conversation **inside the current project**. Run it from
anywhere else and it answers `No conversation found with session ID`, with the transcript sitting
on disk the whole time. A control plane runs from its own repository, so it has to change directory
into the session's before resuming.

The directory comes from the `cwd` a transcript record carries, not from the encoded folder name
transcripts are filed under: that encoding replaces path separators with dashes and cannot be
reversed, since a real dash in a folder name looks identical.

---

## SessionEnd is a reliable handoff signal

Handing a session to Halyard cannot rest on the user saying the terminal is closed. Get that wrong
and the session forks exactly as above, silently. So the question is whether Claude Code reports a
session ending in a way that can be *observed* rather than asserted.

Measured across five interactive sessions closed three different ways:

| Exit | `reason` | Fired? |
|---|---|---|
| `/exit` or Ctrl+D at the prompt | `prompt_input_exit` | ✅ |
| Ctrl+C | `other` | ✅ |
| Terminal window closed outright | `other` | ✅ |

**Every terminated session produced a `SessionEnd`**, including the one whose window was closed
without exiting. A session still running produced none, which is the other half of what makes the
signal usable.

So ownership can be taken on an observed `SessionEnd` rather than on a claim. "Take over" from the
channel means *close the terminal and I will pick it up when I see it end* — the Phase 2 equivalent
of failing closed: an unobserved handoff is not a handoff.

A timeout fallback is still worth having for the case where the machine loses power mid-session and
nothing gets to fire, but it is a backstop rather than the mechanism.

### The Stop hook works in interactive sessions too

Confirmed separately: an interactive session produced a `Stop` payload carrying a 1,100-character
`last_assistant_message`. The output relay behaves the same whether the session is driven from a
terminal or headless, so watching a session does not depend on who owns it.

---

## AskUserQuestion is answerable from a hook

A separate question from the two above: when the agent asks a person to *choose*
— the `AskUserQuestion` tool, not a permission — can that be answered from a
phone rather than the terminal? The gate holds a `PreToolUse` call open and
returns allow or deny, and neither is a choice among options, so this needed its
own measurement before anything rested on it.

- **Claude Code version observed:** 2.x
- **Measured on:** 2026-07-26
- **Method:** a passive `PreToolUse` hook matched to `AskUserQuestion` in a
  throwaway project, driven by asking an interactive session to pick a colour.

**A `PreToolUse` hook can answer an `AskUserQuestion` by rewriting its input.**
Returning `permissionDecision: allow` together with an `updatedInput` that adds
an `answers` object made the session proceed as if the person had chosen — and
the terminal picker never appeared. The answer is keyed by the question's exact
text and the value is the option's label:

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse",
  "permissionDecision": "allow",
  "updatedInput": {"questions": [...], "answers": {"Which colour?": "Red"}}}}
```

The captured `tool_input` shape: `questions` is a list, each with `question`,
`header`, `options` (a list of `{label, description}`) and `multiSelect`.

This is what the question path is built on. It is **undocumented** — the Agent
SDK's `canUseTool` callback documents the same `answers` structure, the CLI hook
does not — so it was measured rather than assumed, and the halyard fields it
verbatim: no redaction, because a masked question text would no longer match its
own key. The path fails **open**: an unanswered question emits nothing and the
terminal picker takes it, the opposite of the gate's fail-closed denial.

**Several questions in one call answer the same way.** Measured on Claude Code
2.1.310, 2026-12-07, with the same kind of passive hook in a throwaway project:
an interactive session asked two questions in one call, twice. The hook
answered both in one `answers` object keyed by each question's text — the first
time with option labels, the second with a typed sentence for one of them — and
both times the session went on with exactly those answers and no picker:

```json
{"answers": {"Which colour?": "Blue", "Which size?": "Somewhere in between, tailored"}}
```

The tool result read them back word for word. `AskUserQuestion` is not offered
in print mode (`-p`) at all, so this can only be measured in an interactive
session.

**A question that takes several picks is answered with the labels joined by
", ".** Measured the same way the same day: one call asking a single-choice and
a `multiSelect: true` question, answered `{"Which colour?": "Blue", "Which days?":
"Monday, Friday"}`, came back as `"Which days?"="Monday, Friday"` and nothing
was asked at the desk. It is also how the CLI itself folds a list of picks into
one answer: its code joins an array of labels with `", "`. Not measured: what Claude Code does with answers to only some of the
questions, which is why Halyard sends all of them or none.

**Not yet measured, and worth stating:** that a *slow* hook is awaited without
the picker appearing. The probe returned immediately with a fixed answer, which
proves `updatedInput` works but not that Claude Code will block on this hook for
the minutes a phone might take — inferred from the gate, where `PreToolUse` is
synchronous, but not separately confirmed for this tool.

---

## A turn that dies on an API error fires no hook

Found in the field, on the phone: a desktop turn was working — it had run a
command — and then hit `API Error: 529 Overloaded` partway through, and nothing
reached the phone. Halyard was running and wired; the gate was answering.

- **Claude Code version observed:** 2.1.x
- **Measured on:** 2026-07-26, from a live session's transcript
- **Method:** located the error in `~/.claude/projects/<...>/<session>.jsonl` and
  read the entry.

**The `Stop` hook does not fire for a turn that ends in an API error.** From
Claude Code's side the turn did not *finish responding*, it broke — so the reply
relay, wired to `Stop`, never runs. There is no event to react to.

**The error is recorded in the transcript, and cleanly flagged.** Claude Code
writes it as an ordinary `assistant` entry:

```json
{"type":"assistant","uuid":"…","isApiErrorMessage":true,"apiErrorStatus":529,
 "error":"server_error","message":{"model":"<synthetic>",
 "content":[{"type":"text","text":"API Error: 529 Overloaded. …"}]}}
```

`isApiErrorMessage: true` is the marker, the human text is in the usual
`message.content[].text`, and `model` is `<synthetic>` because the client wrote
it, not the model. A usage limit reached mid-turn lands the same way.

Because no hook fires, the only way to notice this is to **watch the transcript**
— see `core/transcripts.py`. The path is taken from the hook payload rather than
computed from `~/.claude/projects/`, so a change to where transcripts live does
not break it, and every read is best-effort: this is a courier for an alert, and
must never be able to affect the gate.

---

## Still to measure

| Question | Why it matters |
|---|---|
| Does `Notification` fire with `agent_needs_input` in an interactive session, and what is in it? | It is the natural "the agent is waiting on you" signal for a channel. |
| Does `Stop` fire for subagent turns, or only `SubagentStop`? | Decides whether subagent chatter floods the channel. |
| Is there any signal when a session is *started*, so Halyard learns about one before it asks for anything? | `SessionStart` exists and is untested here; it would let the registry know a session before its first approval. |
