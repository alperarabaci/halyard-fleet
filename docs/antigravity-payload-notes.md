# Antigravity hook behaviour

> **Where things stand (December 2026).** Halyard wires Antigravity for its
> replies (`Stop` in `.agents/hooks.json`) and for ending a turn `/stop` was
> pressed for (`PreInvocation`, which injects nothing into a turn that goes on),
> and installs an official Antigravity
> sidecar definition (`~/.gemini/config/sidecars/halyard/sidecar.json`) for
> operator-initiated message delivery via a local outbox and
> `agentapi send-message --as-user`. It puts no gate in front of Antigravity's
> tool calls (`Hooks.gate = False`) — a command leaving the sandbox was asked
> again in the app however the hook answered — and it still refuses every
> unattended turn (`refuses_unattended`).
>
> The older process-table delivery (`--csrf_token` off `ps`/`lsof`) and
> message injection through `PreInvocation` remain removed: Antigravity 2.38.0 passes its host
> bridge token on stdin (`--read_host_bridge_token_from_stdin`), and
> `agentapi send-message --as-user` is restricted to Antigravity's own
> sidecars. What is below about the gate, the old `agentapi` delivery and
> `PreInvocation` is the historical record; the sections on `Stop`, the
> transcript, and the sidecar findings below describe what the current adapter
> is built on.

What was found before writing any adapter, and how each part was established.
Two sources, kept apart on purpose:

- **Measured** — read off this machine: the filesystem, a real conversation's
  transcript, the conversation database.
- **Documented** — read from Antigravity's own hooks page, saved locally as
  `hooks.html`. Believed, not proven. Nothing here has been through a live
  hook yet.

That distinction is the whole reason this file exists before any code. Both
Codex postmortems end in the same place: an assumption that a boundary was
shared when it was not.

## The finding that matters — measured

Antigravity's documented output is flat:

```json
{"decision": "deny", "reason": "..."}
```

Halyard's `bridge/hook.sh` prints Claude Code's nested shape instead. **It is
not understood.** A hook that printed a Claude-shaped denial did not stop the
command: Antigravity fell through to its own permission prompt, and once that
was answered the command ran and completed successfully.

```
hook fired (witness present), printed permissionDecision: "deny"
RUN_COMMAND  created 22:22:40  completed 22:25:04  "The command completed successfully."
```

The two-and-a-half minute gap is a human answering a prompt, not a slow turn.

So the concern this file opened with is real. `hook.sh`'s hard-coded denial —
the one that exists to catch a Python that will not start — does not deny here.
What saves it from being a silent approval is Antigravity's own prompt, and
that prompt respects the user's cached "Always Allow" decisions: a second,
identical command ran four seconds later without asking anybody. So for any
command a user has ever waved through, an unreadable hook answer is an
approval.

**Nothing may be wired for Antigravity until the bridge emits `decision`.**

### How this was got wrong first

Worth keeping, because the mistake is the one this project keeps making.

The deny run was checked ninety seconds after the message was sent. The marker
file was absent, and absence was read as the gate working. It was not: the
approval was still sitting unanswered, and the command ran two minutes later.
Then an allow run completed in four seconds — cached permission from the first
approval — and the pair was read as "deny blocks, allow passes, therefore the
shape is understood."

Two controls would have caught it. A witness file proves a hook *ran* and says
nothing about whether its answer was *understood*; that needs the runtime's own
record of what happened to the command, which the transcript had all along. And
a repeated command is not an independent trial once a permission can be cached.

## Timing

A turn driven through `send-message` takes seconds when nothing blocks and
minutes when a human is asked. Any conformance check here has to distinguish
"stopped" from "still waiting", and reading the transcript's `RUN_COMMAND`
record — which carries both created and completed times, and whether it
succeeded — is how.

## PreToolUse — documented

Input on stdin:

```json
{
  "toolCall": {
    "name": "run_command",
    "args": {"CommandLine": "npm test", "Cwd": "/workspace/project", "WaitMsBeforeAsync": 5000}
  },
  "stepIdx": 19,
  "conversationId": "ec33ebf9-0cba-4100-8142-c61503f6c587",
  "workspacePaths": ["/workspace/project"],
  "transcriptPath": "~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl",
  "artifactDirectoryPath": "~/.gemini/antigravity/brain/<id>"
}
```

Output on stdout:

```json
{"decision": "deny", "reason": "...", "permissionOverrides": ["command(npm test)"]}
```

`decision` is documented as **required**, with four values:

| | |
|---|---|
| `allow` | runs it, no prompt |
| `deny` | hard block |
| `ask` | prompts, but respects the user's "Always Allow" |
| `force_ask` | always prompts, ignoring cached permissions |

Two of these are better than anything the other runtimes offer.

`force_ask` is what `/pause` has always wanted to mean. On Claude Code, pausing
returns no opinion and the runtime's own allow-list then runs matching commands
with no prompt at all — in [Known limitations](limitations.md) because it surprises people.
Under Antigravity a paused gate could return `force_ask` and be genuinely
certain a human sees it.

And `deny` is a real refusal rather than an absence, which is what makes the
fail-closed contract expressible here at all.

## Events — documented

| Event | Matcher |
|---|---|
| `PreToolUse` | tool name, as a regular expression |
| `PostToolUse` | tool name |
| `PreInvocation` | ignored |
| `PostInvocation` | ignored |
| `Stop` | ignored |

Matchers are regular expressions over the tool name: `""` or `"*"` for
everything, `"run_command"`, `"run_command|view_file"`, `"browser_.*"`.

**A matcher of "ignored" also means a different shape.** The two tool events
wrap their handlers in a `matcher`/`hooks` group; the other three are a *flat*
list of handler objects:

```json
"PreToolUse": [{"matcher": "run_command", "hooks": [{"command": "./hook.sh"}]}],
"Stop":       [{"command": "./relay.py"}]
```

Not cosmetic. A `Stop` written in the grouped shape puts no `command` where
Antigravity looks for one, so the relay never runs and no reply reaches a phone
— with the file present, the path correct, and everything reporting wired.

The tool to gate is `run_command`. Note that this is a third spelling of the
same idea — Claude Code says `Bash`, Codex says `Bash` from its CLI and `exec`
from its app, Antigravity says `run_command`. The matcher has been wrong once
already for exactly this reason.

## Configuration — documented

`hooks.json`, in `.agents/` inside a workspace or in `~/.gemini/config/`:

```json
{
  "safety-gate": {
    "enabled": false,
    "PreToolUse": [
      {"matcher": "run_command", "hooks": [{"command": "./scripts/safety-check.sh"}]}
    ]
  }
}
```

**The file is keyed by hook name, not by event.** Claude Code and Codex both
put events at the top level; Antigravity puts a named group there and the
events inside it. `halyard wire` merges structurally, so this is a third shape
to teach it rather than a variation of the two it knows.

The named group is an improvement worth taking: Halyard's hooks can live under
one key, and `unwire` can remove that key instead of matching command paths.

**`enabled: false` is a new way for a gate to be silently absent.** A hook can
be present, correct, pointing at the right script, and switched off. Codex's
untrusted-hook state cost an evening; this is the same shape and `doctor` should
check it from the start rather than after it happens.

## What is on this machine — measured

Antigravity is installed at `/Applications/Antigravity.app`, with real
conversations under `~/.gemini/antigravity/`.

```
~/.gemini/config/config.json                      no hooks key today
~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl
~/.gemini/antigravity/conversations/<id>.db       SQLite
~/.gemini/antigravity/bin/agentapi                a two-line shim into the app
```

`bin/agentapi` is a two-line shim into
`Antigravity.app/Contents/Resources/bin/language_server`, and it offers exactly
the three things an adapter needs — measured by running it:

```
get-conversation-metadata <conversation_id>
new-conversation [--model=<flash_lite|flash|pro>] [--title=<title>] [--profile=<profile>] <prompt>
send-message [--title=<title>] <recipient_id> <content>
```

`send-message` is a candidate for delivery, `--title` for the stable name seats
are addressed by, and `get-conversation-metadata` for everything the transcript
does not carry. `--model` also gives `options()` its three values.

**It talks to a running application, not to the filesystem** — measured. With
the app closed it answers `{"error": "ANTIGRAVITY_LS_ADDRESS is not set"}`. With
it open, two variables are needed and neither is published anywhere on disk:

```
ANTIGRAVITY_LS_ADDRESS=127.0.0.1:60762
ANTIGRAVITY_CSRF_TOKEN=<the --csrf_token argument of the running language_server>
```

Both come off the running process. The port is one of two the `language_server`
listens on — the other answers `error reading server preface`, so it is not the
gRPC one — and the token is an argument on its command line. Discovering a
service by reading another process's arguments is not a contract; it is what is
available, and it will break without warning.

## Why this runtime is not shipped

Everything in this file works: the gate fires and denies, a person's words
arrive as a real user turn, the reply comes back to a phone. One thing does
not, and it is the one that matters most.

A `run_command` carrying `BypassSandbox: true` is approved twice — once on the
phone, once at the desk. Antigravity ignores a hook that tries to grant that,
**by design**: honouring an `unsandboxed` or `escalate_admin` override would
let whoever controls the hook run unsandboxed code on the machine. That is the
correct decision and Halyard does not work around it.

So the adapter stays in the tree, tested, and out of the README. The way
forward is not a cleverer override; it is an agent that does not ask to leave
the sandbox, a standing permission a person grants in the application
themselves, or a change on Antigravity's side.

## `allow` is not permission, and a sandbox bypass is a third gate

Answering `{"decision": "allow"}` means *this hook does not object*. It is not
the same as the tool being permitted: Antigravity's own permission layer still
stops and asks, so a command approved from Telegram is approved a second time
at the desk.

`permissionOverrides` addresses that layer, and the resource string is a
**literal** — not a regex, not a wildcard. Six live runs on one conversation
settle both halves, read from the `step_payload` column of
`conversations/<id>.db`, which records the hook's answer and the application's
own requirement side by side:

```
idx 2226  done       required  command(echo halyard-override-1)   ← granted, no prompt
idx 2233  awaiting   required  unsandboxed(*)
idx 2240  awaiting   required  unsandboxed(*)
idx 2253  awaiting   required  unsandboxed(*)     and we sent exactly that
idx 2260  awaiting   required  unsandboxed(*)
```

`unsandboxed(*)` appears in steps where the bridge sent no override at all, so
it is the application's requirement rather than an echo of ours.

**Sending it did not satisfy it.** A `run_command` carrying `BypassSandbox` is
gated by something an override does not reach — the same shape as Codex's
separate `PermissionRequest` for sandbox escalation, and unanswerable from
`PreToolUse`. `autoExecutionPolicy: CASCADE_COMMANDS_AUTO_EXECUTION_AUTO` on
the project does not change it either; that was measured too.

So the override is sent, narrow, for the case it does cover, and the second
prompt remains for sandbox-bypassing calls. **This is the open question to put
to Antigravity**, and it is not something more spellings will answer:

> A `PreToolUse` hook returns `{"decision": "allow"}` for a `run_command` whose
> args carry `BypassSandbox: true`. The project's `autoExecutionPolicy` is
> `AUTO`. The step still waits on a desktop prompt, and its record names
> `unsandboxed(*)` as the required resource — which the hook also returned in
> `permissionOverrides`, without effect. What authorises a sandbox bypass from
> a hook?

### What five spellings cost

Each of these was one live run and one person waiting at a prompt:

```
command(echo halyard-override-1)          granted
command(echo "… a full stop\. …")          asked again — escaped, so not the command
nothing sent, the command had a bracket   asked again
command(*), unsandboxed(*)                asked again
command(<cmd>), unsandboxed(<cmd>)        asked again
```

The lesson is not about the format. It is that the application's own record
answered the question in one read, and it was consulted fifth rather than
first. Where a runtime keeps its state, this project can always ask it what it
thinks — and guessing at a string is what happens when nobody does.

**Never persisted by us.** A grant sent this way never reached
`~/.gemini/config/projects/<id>.json`, where standing permissions live — 38
entries before, 38 after, the file rewritten in between. Nothing in Halyard
writes to that store, and a change that made it do so would turn a momentary
grant into a standing one.

## A delivered message cannot be made to look like a user's

`agentapi send-message` is an agent-to-agent notification channel — its own
help says "Send messages to another conversation or yourself" — so Antigravity
files every delivery as a `SYSTEM_MESSAGE` and prefixes it with a sentence
saying the user did not send it. In the application it is drawn under a
**Message from System** header rather than as a turn the person typed.

`--title` is the only flag it takes, and it changes none of that. Measured with
`--title="alper (Telegram)"`, the envelope was byte-for-byte the shape it
always is:

```
[Message] timestamp=2026-07-25T00:38:11Z sender=system priority=MESSAGE_PRIORITY_HIGH content=...
```

`sender=system` is fixed, and `agentapi` has exactly three commands, so there
is no other way in. The other two runtimes deliver a genuine user turn; this
one has no interface that can.

### But `PreInvocation` can inject one — measured

`PreInvocation` is the one hook that answers with `injectSteps`, and
`{"userMessage": "..."}` is a supported step. Measured with a one-shot probe
wired beside the gate under its own hook name:

```
probe received: artifactDirectoryPath conversationId initialNumSteps
                invocationNum modelName transcriptPath workspacePaths
probe answered: {"injectSteps": [{"userMessage": "...tek kelimeyle onayla."}]}
the model said: "Onaylandı."
```

One word, because the instruction to answer in one word existed **only** in the
injected step. So the injection reaches the model, and it arrives as a turn the
person typed rather than as a system notice.

Two things follow, and both shape the adapter:

**It is written to neither transcript file.** Not `transcript.jsonl`, not
`transcript_full.jsonl` — grepped for the probe text in both, zero hits. The
message reaches the model and the screen and leaves nothing on disk, so
delivery cannot be confirmed by reading afterwards. The queue is therefore
emptied by the reader: `PreInvocation` fires before *every* model call, and a
queue nothing cleared would put one sentence into every step of the turn.

**An idle conversation still has to be woken.** `Stop` fires when a turn ends,
not while nothing is happening — measured across a thirteen-minute silence with
no records at all. A hook that is not being invoked cannot be answered, so
"return `continue` from `Stop` when a message arrives" has nothing to return
from. Waking still goes through `agentapi send-message`, which is why one short
system line per message remains: it is a doorbell, not the message.

## There are two Antigravities, and they share nothing

Installing the `agy` CLI adds a **second store**, not a second way into the
first:

```
~/.gemini/antigravity/        the application:  brain/, conversations/, annotations/
~/.gemini/antigravity-cli/    agy:              its own brain/, conversations/, ...
```

A conversation started in one is invisible in the other. Measured from the
symptom: `agy` was run inside this repository, and the session never appeared in
the application. Asked about it, `agy` itself answered that the two "share the
underlying session store" and to switch the app to the matching project folder.
Both halves of that are wrong — the directory listing above is the whole
argument.

**`--conversation <id>` does not resume.** `agy --help` says "Resume a previous
conversation by ID". Measured three times — with the value as a separate
argument, with `=`, and via `-c`, which is not read as a flag at all — it starts
a *new* conversation seeded with a summary of the one named. The databases are
the proof:

```
3792ab62… (named on the command line)   13 steps before, 13 after, marker absent
752d014d… (created by the call)          4 steps, and parent_references empty
```

Empty in both, so the two are not even linked; `conversation_summaries.db`
beside them is what the flag actually reads.

So **a conversation the CLI owns cannot be delivered to**, and the adapter
refuses one by name rather than trying. This is the more important half of the
finding: the attempt *succeeds*. It exits 0, and the text is answered in a
conversation nobody is watching while the seat somebody is watching sits there
looking idle. A visible failure is the better of the two, and `doctor` says so
for a seat that names a CLI conversation — findable and unreachable is the
combination worth printing.

**`send-message` genuinely drives a turn.** Measured: the message arrives in the
transcript as a `SYSTEM_MESSAGE` and the agent acts on it, producing a real
`RUN_COMMAND` a few seconds later. That is `AgentRunner.send` for this runtime,
and unlike Claude Code and Codex it needs the application running.

**A sandbox sits between the gate and execution.** The first probe asked for
`touch /tmp/...` and the transcript recorded:

```
The command failed with exit code: 1
touch: /tmp/agy-gate-probe.marker: Operation not permitted
```

So there are now three separate things that can stop a command here — the gate,
the runtime's own permission flow, and the sandbox — and a conformance check
that cannot tell them apart proves nothing. `halyard verify` already learned
this once against Codex; it will need a writable path inside the workspace and a
witness file for Antigravity too.

### The transcript does not identify a session

Measured on a real conversation. Record types are `USER_INPUT`,
`PLANNER_RESPONSE`, `RUN_COMMAND`, `VIEW_FILE`, `CHECKPOINT` and others; the
fields present across all of them are:

```
content  created_at  source  status  step_index  thinking  tool_calls
truncated_fields  type
```

**No working directory, no session name, no model.** Claude Code has all three
in its transcript and Codex has two of them; the design note's assumption that
names could be read from these transcripts does not hold.

The working directory *is* recoverable — it sits in the protobuf blob in
`conversations/<id>.db`, and reading a real one produced
`/Users/jammer/Documents/dev/ai/halyard-fleet` correctly. That is not a source
to build on: the Codex postmortem already refused `state_5.sqlite` for
announcing its own schema version, and an undocumented protobuf blob inside a
database is worse.

The payload solves this anyway. `workspacePaths` and `conversationId` arrive
with every hook call, so a card can be placed without reading anything. What is
missing is a **stable human-chosen name** — the thing seats are addressed by.
Nothing found so far provides one.

## Open questions, in the order they block work

1. **Does the documented shape actually block?** `{"decision": "deny"}` has
   not been tried — only Claude's shape, which does not. Everything else waits
   on this: if the documented shape blocks cleanly, the bridge needs a
   translation and nothing more.
2. **What do the failure modes do?** A non-zero exit, empty stdout, malformed
   output, a missing interpreter and a hook that outruns its timeout — the same
   table built for the other two runtimes, and the one that decides whether a
   wrapper can hold the line here at all. Judge each by the transcript's
   `RUN_COMMAND` record, never by a marker file alone.
4. **How does `agentapi` find the running app?** `send-message` is the whole
   of delivery and it needs `ANTIGRAVITY_LS_ADDRESS`. Start the app and look:
   the environment of the running process, a socket, or something published
   under `~/.gemini`. If only child processes of the app get it, delivery needs
   a different route.
5. **Does `--title` produce a name that survives, and does
   `get-conversation-metadata` return it?** Seats are addressed by name, and the
   transcript has none. `conversationId` works as a fallback and is at least
   stable, unlike a Claude Code `session_id`.
6. **What is the default hook timeout?** The ordering `approval < bridge < hook`
   is enforced at startup and has to hold here too.

## Official sidecar delivery and `Stop` hardening (Antigravity 2.38.0)

### `agentapi send-message --as-user` CLI surface — measured

Measured directly against
`/Applications/Antigravity.app/Contents/Resources/bin/language_server agentapi send-message`:

```
Usage: agentapi send-message [--title=<title>] [--as-user [--model=<flash_lite|flash|pro|model_id>]] <recipient_id> <content>
```

- Uses Go's `flag.FlagSet` (`-as-user`, `-model`, `-title`; `--title` is not
  allowed with `--as-user`; omitting `--model` keeps the conversation's own
  model).
- Supports `--` as a standard flag terminator: `--` is consumed and every
  argument after it is parsed strictly as positional (`<recipient_id>` then
  `<content>`). Measured with `---`, `--bogus`, and `--as-user` after `--`:
  none are misinterpreted as flags, so multi-line Markdown reports starting
  with `---` or `- item` pass through verbatim without a shell.
- Errors exit with status `1` and print JSON `{"response": {}, "error": "..."}`
  on stdout (unknown flags also write Go usage text to stderr).
- Outside a sidecar process, `--as-user` fails immediately with exit `1` and
  `{"response": {}, "error": "--as-user can only be used by a sidecar, such as a scheduled automation"}`.

### Sidecar configuration and consent boundary — documented

Per `https://antigravity.google/docs/sidecars`:

- Global sidecars are discovered at
  `~/.gemini/config/sidecars/<id>/sidecar.json` with `command`, `args`,
  `restart_policy`, `display_name`, and `description`.
- Antigravity launches enabled sidecars itself and places `agentapi` on their
  `PATH`.
- Sidecars are disabled by default and must be explicitly enabled by the user
  in `~/.gemini/config/config.json`:

```json
{
  "sidecars": {
    "halyard": {
      "enabled": true
    }
  }
}
```

Halyard never edits `~/.gemini/config/config.json`. `halyard wire` writes only
`~/.gemini/config/sidecars/halyard/sidecar.json` (pointing `python3` at
`bridge/sidecar.py`), and `halyard unwire` removes it only if it points at this
checkout. The sidecar opens no listening port, reads no token or process table,
long-polls `POST /v1/outbox/take`, invokes
`agentapi send-message --as-user -- <conversation_id> <content>` **once** with
no retries, and posts the outcome to `POST /v1/outbox/done`.

### Live user-enabled sidecar check — run once after enabling

Because enabling a sidecar requires editing `~/.gemini/config/config.json` and
restarting Antigravity Desktop, run this one-shot check after enabling
`"halyard"`:

1. Run `halyard wire` and add `{"sidecars": {"halyard": {"enabled": true}}}` to
   `~/.gemini/config/config.json`, then restart Antigravity.
2. Run `halyard doctor` and confirm `Halyard sidecar is connected`.
3. Send a short test message from Telegram to an open Desktop Antigravity
   conversation and verify it appears as a user turn and its reply comes back
   through `Stop`. If `agentapi send-message --as-user` rejects an existing
   Desktop conversation, the exact error string is returned to Telegram and
   recorded in `logs/halyard.log`.

### `Stop` relay hardening — measured / documented

- **`terminationReason` filter:** Antigravity's `Stop` payload carries
  `terminationReason` (`"NO_TOOL_CALL"` for a normal completed turn;
  `"USER_CANCELED"`, `"ERROR"`, `"MAX_INVOCATIONS"`, etc. otherwise). When
  present and not `"NO_TOOL_CALL"`, `bridge/relay.py` never reads
  `transcript.jsonl`, which would replay the previous turn's
  `PLANNER_RESPONSE`. It logs the reason, and the chat is told that the turn
  stopped without a reply and why, with the start of `error` masked as every
  message is. Only `"USER_CANCELED"` says nothing.
- **`fullyIdle: false` is a stop, not the end:** documented as background work
  still running. Correlated over 278 relayed replies of two conversations
  (2026-12-23): Antigravity stops with `"NO_TOOL_CALL"` to wait for a command it
  left running, writes a short note, and a `SYSTEM_MESSAGE` wakes it when the
  command ends — 221 of the 278 were such notes. They are relayed without a sound
  rather than dropped: a server left running in the background keeps
  `fullyIdle` false for good, and the real answer would be dropped with them.
  The values themselves were not logged then; Halyard's log now says *stopped
  with work still running* for each.
- **No reply was relayed twice** in those 278, and none was read before it was
  written, so the relay neither remembers what it sent nor waits for the file.
  `step_index` would not do as a key: it is used again after a turn is undone.
- **Subagents:** `rootConversationId` (Antigravity 2.38.0 and later) is the
  conversation a subagent works for, and equals `conversationId` otherwise. A
  stop where they differ is not relayed.
- **`transcript_full.jsonl` fallback:** When the last completed
  `PLANNER_RESPONSE` in `transcript.jsonl` lists `"content"` in
  `truncated_fields`, `bridge/_settings.py` reads the matching `step_index`
  from the sibling `transcript_full.jsonl` file and falls back to the
  truncated `content` only if `transcript_full.jsonl` is absent or unreadable.
- **Fail-open visibility:** `bridge/relay.py` always exits `0` with empty
  stdout, and records a one-line, content-free summary in the weekly bridge log
  if posting to the control plane or parsing fails.

### Stopping a turn and choosing its model — documented, and partly measured

From the public docs (`/docs/hooks`, `/docs/models`, read 2026-12-23) and
`agentapi --help` of Antigravity 2.43.0. What only a live turn can show is marked.

- **No command ends a turn.** `agentapi` has `get-conversation-metadata`,
  `new-conversation` and `send-message`. A `PreInvocation` hook does:
  `{"injectSteps": [{"errorMessage": {"userMessage": "…"}}],
  "terminationBehavior": "terminate"}` is the documented way to end a turn before
  the model is called, and `errorMessage` is shown without reaching the model. An
  unknown key at the top makes the whole answer count for nothing.
- **It fails open.** A crash, a timeout, a non-zero exit or unreadable output is
  logged and the turn goes on.
- **`Stop` then says `"TERMINAL_CUSTOM_HOOK"`.** Measured 2026-12-23: `/stop` was
  pressed in the middle of a step, the turn ended before the next one, 17 seconds
  later, and `Stop` came with that reason. *To be seen live:* whether commands left
  running die with the turn, and whether waking from one begins at `invocationNum` 0.
- **The level is part of the model's name:** `gemini-4-neon-high`. `xhigh` is
  documented for Neon, Helium and Hydrogen only. A choice of model persists within
  a conversation. Measured 2026-12-23: a conversation on `gemini-4-neon-xhigh`, sent
  a message with `--model=gemini-4-neon-low`, answered it on that model. *To be seen
  live:* whether that choice persists too, or shows in the app's selector.
- **A model that is not available** runs on the flash tier, says
  `new-conversation --help`. `send-message --help` does not say. *To be seen live.*
- **Every finished `PLANNER_RESPONSE` in `transcript.jsonl` names its `model`**,
  spelled as `--model` takes it.

## What not to do yet

Do not wire a `PreToolUse` gate for Antigravity. `Hooks.gate = False` stays off
until sandbox-bypass approvals can be answered without prompting twice.
