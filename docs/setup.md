# Installing and wiring it up

Getting the control plane running, and putting the gate on a project.

> Wiring a project makes it depend on this process. Read
> [what to expect](before-you-wire-it.md) first.

## Running it

```bash
cp halyard.simple.yaml.example halyard.yaml    # one project, one agent, one chat; then fill it in
uv sync --extra dev
uv run halyard
```

### It runs on your machine, not in a container

There was a Docker image for a while, and removing it is the honest correction to a mistake.

The control plane sends messages into a Claude Code session by running the `claude` CLI, and it
reads session names out of `~/.claude/projects`. A container has neither — no binary, no
credentials, no home directory. So a containerised control plane could relay approvals and output
but could never accept a message back, which is half the product, and having two ways to run it
that quietly differ in what they can do is worse than having one.

`halyard doctor` reports `can_send_messages`, so if this ever regresses it says so rather than
failing at the moment you need it.

On macOS, message delivery prefers the Claude Code engine bundled with Claude
Desktop. This keeps Halyard's external `--resume` writer on the same Claude
Code version as the process holding the open desktop task. `halyard doctor`
prints the executable it selected. Set `HALYARD_CLAUDE_BINARY` to a command name
or absolute path only when you need to override that choice.

### The runtimes, at a glance

Each runtime brings its approvals to your phone and its replies with them. They differ
in where the gate lives and in what a message from the phone needs. `halyard wire`
writes the gate, and `halyard doctor` says what is still missing.

| Runtime | The gate | A message from the phone |
|---|---|---|
| Claude Code | hooks in `.claude/settings.local.json` | resumes the session |
| Codex | hooks in `.codex/hooks.json`, trusted once in Codex | resumes the thread |
| opencode | a plugin in `.opencode/plugins/`, and `permission` in `opencode.json`; opencode started with `--port 4096` | goes into the opencode that is open |
| ZCode | hooks in `.zcode/config.json`, trusted once in ZCode | needs `ZCODE_TOKEN` and `ZCODE_MODEL` in `halyard.yaml`; without them the agent takes its messages at the desk |
| [Antigravity](antigravity.md) | no gate — approvals stay in Antigravity (the reply and `/stop` hooks are in `.agents/hooks.json`) | delivered by the official Halyard sidecar (`~/.gemini/config/sidecars/halyard/sidecar.json`, enabled once in `~/.gemini/config/config.json`) while Antigravity is open; manual use only (no workflows or Gemini inspections) |

Codex and ZCode skip hooks nobody has trusted, without a word; `halyard wire` says how
to trust them, and never does it itself. opencode's question is on its
own screen as well as your phone: either can answer, and the first answer wins. A ZCode
turn stops at a captcha — see [Known limitations](limitations.md).

### Wiring the hooks

One command, and it takes no argument in the ordinary case:

```bash
make wire             # every project in halyard.yaml
make wire p=alpha     # one of them, by name
make unwire           # take it back off
```

**The configuration decides which runtimes a project is gated for**, not what
happens to be installed on the machine. A project whose agents are all Claude
Code gets Claude Code's hooks and nothing else — asking the machine instead
once wrote Antigravity's hooks into such a project and skipped Claude Code's,
because one publishes a command and the other hides its binary inside an app
bundle.

With no argument it reads `halyard.yaml` rather than the working directory,
which is almost always the Halyard checkout — gating that means the control
plane's own commands go through the hook it is serving.

For each runtime it loads the existing project configuration, copies the exact
file aside with a timestamp, and merges Halyard's entries without replacing the
document:

- Claude Code: `.claude/settings.local.json`
- Codex: `.codex/hooks.json`
- opencode: `.opencode/plugins/halyard.ts`, and a `permission` block in `opencode.json` — see [opencode](#opencode)
- ZCode: `.zcode/config.json` — see [ZCode](#zcode)
- Antigravity: `.agents/hooks.json` (the `Stop` relay, and the `PreInvocation` hook `/stop` works through — its approvals stay in the app) plus the global sidecar definition at `~/.gemini/config/sidecars/halyard/sidecar.json`. Enable `"halyard"` under `"sidecars"` in `~/.gemini/config/config.json` and restart Antigravity so operator-initiated messages can be delivered; Halyard never edits `config.json` itself — see [Antigravity / Gemini](antigravity.md) and [limitations](limitations.md).

**Add the hooks files to the project's `.gitignore`.** They name absolute paths, so a
committed one arrives on the next machine pointing at a home directory that
does not exist there. `halyard doctor` says so if you forget. opencode's two are
different: the plugin names no path, and `opencode.json` is the project's own file.

A session opened in a subdirectory is gated from the top of its repository, so
wiring next to the session would gate nothing while looking like it had.

Unwiring removes only the hooks pointing at *this* install, so it cannot
uninstall a hook it did not install.

For the multi-runtime routing transition, the repository also includes paired
rollout and rollback helpers:

```bash
scripts/rollout-runtime-routing-fixes.sh ~/code/project-a ~/code/project-b
# The rollout prints the state directory it created. Keep that path:
scripts/rollback-runtime-routing-fixes.sh ~/.local/state/halyard-fleet/transitions/TIMESTAMP
```

The rollout records exact pre-transition copies of both runtime settings before
calling `halyard wire`; `wire` then performs its own merge and timestamped
backup. Rollback retains the post-transition files before restoring those
copies. Neither script restarts Halyard or an agent application automatically.
Review the scripts and run them deliberately; they are operational helpers, not
installation hooks.

The rest of this section shows the Claude Code portion for inspection. Prefer
`halyard wire`; hand-editing either runtime's file bypasses the backup and merge
guarantees.

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|AskUserQuestion|Write|Edit|MultiEdit|NotebookEdit|WebFetch|WebSearch|mcp__.*",
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/halyard-fleet/bridge/hook.sh",
            "timeout": 600
          }
        ]
      }
    ],
    "PermissionDenied": [
      {
        "matcher": "Bash|AskUserQuestion|Write|Edit|MultiEdit|NotebookEdit|WebFetch|WebSearch|mcp__.*",
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/halyard-fleet/bridge/denied.py",
            "timeout": 600
          }
        ]
      }
    ],
    "PreCompact": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/halyard-fleet/bridge/compaction.py",
            "timeout": 180
          }
        ]
      }
    ],
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/halyard-fleet/bridge/compaction.py",
            "timeout": 15
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/absolute/path/to/halyard-fleet/bridge/relay.py",
            "timeout": 15
          }
        ]
      }
    ]
  }
}
```

Use an absolute path when the project being gated is not Halyard itself — `$CLAUDE_PROJECT_DIR`
points at whichever repository the session is in. Put it in `.claude/settings.local.json`, which is
gitignored, so a machine-specific path does not break a teammate's checkout.

> **Merge it into that file. Do not replace the file.**
>
> `settings.local.json` is not yours — Claude Code writes to it too. Every time you answer a
> permission prompt with "don't ask again", the rule is appended to a `permissions.allow` list
> that lives in exactly this file. Pasting the block above over the top deletes that list, and
> nothing announces it: approvals still work, the hook still fires, and the only symptom is that
> the session starts asking about commands it stopped asking about months ago.
>
> It is also gitignored, so there is no history to recover it from. Copy the file somewhere first.
>
> ```bash
> cp .claude/settings.local.json .claude/settings.local.json.bak
> ```
>
> The result should have both keys side by side:
>
> ```json
> {
>   "hooks": { "PreToolUse": [ ... ], "PermissionDenied": [ ... ], "PreCompact": [ ... ], "SessionStart": [ ... ], "Stop": [ ... ] },
>   "permissions": { "allow": [ "Bash(uv run *)", "..." ] }
> }
> ```

**Hook configuration is loaded when the task starts.** Editing settings mid-task
has no effect. Restart the Claude Code session, or restart the Codex task or
application, after wiring. Codex also requires the newly added hook to be
reviewed and trusted. Script contents are read on every call, so those can
change without another configuration edit.

**`PreToolUse` → `hook.sh`** is the approval gate. Point it at the wrapper, not at
`hook_bridge.py`: the wrapper is what denies when the Python process cannot start at all — a
missing interpreter, a bad path, an import error. Those exit non-zero with nothing on stdout, which
Claude Code reads as *no opinion*, and it runs the command.

The matcher is a list rather than everything: Bash, the file tools, the question tool, MCP calls
and web fetches. `Read` and the client's own tool loading fire too, and gating them would put a
card in front of every file read. Each of these needs Halyard running, as Bash does; `writes:` and
`tools:` say which should not have to ask — see [Configuring a project](configuration.md).

**`PermissionDenied` → `denied.py`** asks about a call Claude Code's auto mode refused. A chat in
auto mode is left to its own reviewer, so without this a refusal is said at the desk and nowhere
else. The card says what was refused and why; allowing it lets that one call through, once, and the
agent tries it again. Unanswered, denied, paused, or with Halyard down, the refusal stands.

**`PreCompact` and `SessionStart` → `compaction.py`** keep a session's place across a compaction:
the first has Halyard write a record about the session, the second hands it back once the summary
is done. For an agent with neither `before_compaction:` nor `after_compaction:`, all they do is
say in its group that the session is compacting — see
[Configuring a project](configuration.md#when-a-session-is-compacted).

**`Stop` → `relay.py`** sends the agent's replies to your phone. It is optional; approvals work
without it.

The two have opposite rules, which is why they are separate files. The approval bridge denies on
every error, because something is waiting on its answer. The relay swallows every error and prints
nothing, because a lost chat message is not worth interrupting a session over. Neither should ever
be given the other's behaviour.

### opencode

opencode has no hooks file to write into. Its gate is a plugin, and `halyard wire` puts two
things in the project:

- `.opencode/plugins/halyard.ts`, a copy of `bridge/opencode.ts`. opencode loads its plugins
  when it starts, so restart it after wiring.
- `"permission"` in `opencode.json`, set to `ask` for `edit`, `bash`, `webfetch` and
  `external_directory`. Without it opencode asks about nothing, and the plugin is loaded and
  never consulted. Everything else in that file is left as it was.

Start opencode with a port, `opencode --port 4096`. With `opencode` alone it listens on no port
at all: the question still reaches your phone, but the answer has no way back in, and neither
has a message. Another port goes in `halyard.yaml`:

```yaml
runtimes:
  opencode:
    port: 4097
```

The question stays on opencode's own screen while it is on your phone, and the first answer
wins — one given at the desk closes the card. With Halyard down nothing is denied and nothing
is let through: the question waits for whoever is at the desk. An allow from the phone is
always *once*, never *always*: a saved *always* would move the decision into opencode's own
list, where nothing is audited and `/pause` does not reach.

A category somebody answered with "always allow" at the desk is rewritten by opencode into a
list of patterns. Wiring leaves that list alone, and `doctor` names the patterns opencode now
answers by itself.

The plugin is a copy, so a Halyard update that changes it reaches no project by itself.
`doctor` says when a project's copy is out of date; `halyard wire` and an opencode restart
bring it up to date.

### ZCode

ZCode's hooks are Claude Code's with three differences, measured on ZCode 3.11.2 — see the
[ZCode notes](zcode-payload-notes.md):

- They live in the workspace's `.zcode/config.json` under `hooks.events`, and none of them run
  unless `hooks.enabled` is true. `halyard wire` writes both, with a ten-minute timeout where
  ZCode's default is one minute.
- A workspace's hooks wait until somebody trusts them in ZCode, one at a time, and a changed
  one waits again. `halyard wire` asks ZCode whether it trusts Halyard's and prints the command
  that trusts exactly those; Halyard never trusts them itself.
- Sessions are found by the title in ZCode's own list. Rename a session there to match the
  agent's `session:` — a title set by hand stays, and one ZCode generated changes.
- The chat's own mode is followed. In "Ask before changes" or "Edit automatically" the gate
  leaves each call to ZCode, and what ZCode then asks — every command, and in the first every
  edit too — comes to your phone as a `PermissionRequest`, on the same card. Reads and edits
  the mode lets through make no card. Full access asks almost nothing, so there, and in a mode
  not measured, the gate asks about every call. A project wired before this keeps asking about
  every call until `halyard wire` adds the hook and ZCode trusts it.

A message from the phone needs a key of its own. ZCode has no port and no send command, so
Halyard starts ZCode's engine and drives it the way the application does, answering its gate
itself:

```yaml
settings:
  ZCODE_TOKEN: "a coding-plan key from Z.AI's console"
  ZCODE_MODEL: "account:zai-individual-coding-plan/GLM-5.3-Flash"
```

Use a coding-plan key: the application's own login is short-lived, and refreshing it from here
would log the desk out. Without a key a ZCode agent takes its messages at the desk, and its
approvals still come to your phone. Before every send the session is set to ask, so one left
on "Edit automatically" asks from then on. A turn that meets a captcha stops and says so; solve
it in ZCode and send again.

### Once the hook is wired, the terminal stops asking

This is the part worth understanding before you wire it up.

A `PreToolUse` hook decides *instead of* Claude Code's own permission prompt, not alongside it. So
from the moment the hook is installed, **the prompt in your terminal no longer appears for the
tools it matches** — the question goes to your phone and the answer comes back from there. Sitting
at the keyboard does not give you a second way to say yes.

The consequence to plan for: if the control plane is not reachable, every matching command is
denied, and there is no terminal fallback to approve it with. That is the fail-closed guarantee
working correctly, and it means the recovery path is fixing the control plane — not clicking
through a prompt.

**`/pause` is not that.** Pausing does not deny anything; it takes Halyard out of the loop. The
hook returns no opinion, and Claude Code then decides exactly as it would if the hook had never
been installed — which means its own `permissions.allow` list decides. Anything that list covers
runs with no prompt, no card, and no audit entry, and everything else it asks you at the desk.

Both halves of that are worth knowing. It is why pausing from your phone is safe to do while you
are away from the machine, and it is why a long `permissions.allow` list means pausing lets more
through than you might picture.

Two practical habits follow:

- **Do not wire the gate into the repository you fix Halyard from.** If the control plane breaks
  and the only place you can run commands is behind the gate it is holding shut, you have locked
  yourself out of the repair.
- **Keep a Telegram client where notifications actually reach you.** An approval expires after
  `HALYARD_APPROVAL_TIMEOUT_SECONDS` and is then denied. A browser tab you closed is not a client.

**Claude Code snapshots hook configuration at startup.** Editing `settings.json` mid-session has no
effect; restart the session. The script contents are read on every call, so those can change freely.


## One file, arranged by project

`halyard.yaml` is the configuration: what Halyard talks to, and who it talks
for. `halyard init` writes it; editing it by hand is the same thing more
slowly.

```yaml
settings:
  HALYARD_CHANNEL: telegram
  TELEGRAM_BOT_TOKEN: "123456:from-botfather"
  TELEGRAM_CHAT_ID: "-1001234567890"
  TELEGRAM_AUTHORIZED_USER_IDS: "11111111"
```

Agents go underneath the project they work in. A flat list stops being readable
at about four, and cannot say which codebase an agent belongs to:

```yaml
projects:
  alpha-engine:
    path: ~/code/alpha-engine
    labels:
      who_worked: true
    agents:
      nav:
        runtime: claude-code
        session: alpha-navigator
        chat: "-1001"
        role: navigator
      xdrv:
        runtime: codex
        session: alpha-xdriver
        chat: "-1004"
        role: driver
      xrev:
        runtime: codex
        session: alpha-xreviewer
        chat: "-1005"
        role: reviewer

  hermes:
    path: ~/code/hermes
    agents:
      hnav:
        runtime: codex
        session: hermes-nav
        chat: "-2001"
        role: navigator
```

An agent's `runtime:` is `claude-code`, `codex`, `opencode` or `zcode`.

An agent's `role:` is `navigator`, `driver` or `reviewer`, and it is optional. None
of them is special to routing: a card goes to the agent it came from and says
which role that is.

**`labels: who_worked: true`** (written `label_work: true` before) puts each agent's label on the task its branch is for —
`navigator:claude`, `reviewer:codex` — the first time that agent works on it.
The task comes from the branch name (`347-power-gen-fixes` is task 347), and a
label already on the task is never written again. It needs the token for the
project's forge — `HALYARD_GITHUB_TOKEN` or `HALYARD_GITLAB_TOKEN`, see
[configuration](configuration.md) — and it is off unless a project asks, because it
writes to an issue tracker on its own. On GitHub a label the repository does not
have yet is created first. An agent without a role is labelled with its runtime
alone, `claude`; in a project that does give roles, a session without one is
not labelled, since it could be any of them.

**`runs:`** names the commands an agent may run in this project without a card —
its test and lint targets, written the way an agent types them:

```yaml
    runs:
      - make test-fast
      - UV_CACHE_DIR=* uv run pytest *
```

They run the project's code, so they are never taken for reads; the list says you
trust these. A last `*` takes further arguments — options, and paths inside the
project — so `uv run pytest -q tests/x.py` matches the second line and
`make test-fast clean` does not match the first. `NAME=*` says that setting may be
given. A command still goes through only when every part of it is understood:
`make test-fast 2>&1 | tail -20` is a run and a read, and `make test-fast > /tmp/log`
is a card. It needs `HALYARD_ALLOW_RISK_AT_OR_BELOW: low`. An entry that could run
anything — `bash *`, `python -c *`, `uv run *`, `make *` — is ignored rather than
trusted, and `halyard doctor` says which.

Written out whole, with no `*` anywhere, such an entry is one command, and it is
kept: `bash scripts/check-work-item-reference.sh --base main` lets exactly that
through. Only exactly that: another argument, a setting in front of it, or a file
fed to it is a card.

A shell handed a script it names may take a `*` after the script, in the script's
arguments: `bash scripts/check-work-item-reference.sh --base *` runs that one file
with `--base main`, `--base origin/main`, or any other base inside the project.
There each `*` is one word, never an option, and a last one takes nothing more —
a script's arguments are its own, and nothing here can tell which of them write.
Not for the script itself (`bash scripts/*.sh`), after an option (`bash -c *`), or
with a setting in front: `BASH_ENV=` alone makes a shell run another file.

The same list can be kept without editing the file, in Halyard's database:

```bash
halyard rules add alpha-engine "uv run pytest *"   # quoted: the * is Halyard's
halyard rules                                      # both places, and where each is written
halyard rules export rules.yaml                    # on this machine
halyard rules import rules.yaml                    # on the other one
```

What is added this way applies from the next command, without a restart, and is
checked like an entry in the file: one that could run anything is not kept.
`remove` takes back only what was added here — `runs:` in `halyard.yaml` is yours to
edit. Projects are matched by name, so an export works on a machine that keeps the
project somewhere else.

An agent can choose its own label with `task_label:` — `navigator:agent`, to
match labels the tracker already uses. It is written as given, so leave the
model out of it: an agent keeps its runtime and its role, but its model is chosen
at the desk and changes under it, and a label naming one would go on naming it
afterwards. Agents are told apart by runtime and role, so two agents in one
project that share both must ask for the same label. One colon by default, because GitLab's paid tiers read `::`
as a scoped label, where `driver::codex` would take `driver::claude` off a task
both drivers worked on. GitHub has no scoped labels: there a colon is only part of
the name.

Copy `halyard.simple.yaml.example` for one project with one agent, or
`halyard.yaml.example` for all of it, and edit the copy. It is gitignored — along with every
backup Halyard takes of it — because the bot token is in it, and the chat ids
and session names belong to one machine.

**There is no second file.** Settings lived in `.env` and agents here for a
while, which meant two files describing one machine and nothing written down
about which of them won. A real environment variable still overrides the file,
so a container can pass a token in without writing it to disk; that is an
override, not another place to look. `halyard doctor` prints where the agents
came from.

Quote chat ids. `-1001` unquoted is a number to YAML and a string everywhere
else, and the mismatch does not fail — the agent simply routes nowhere.

Labels have to be unique across every project, because a label is also how
`doctor` names an agent and how one is looked up.

Once a project has a `path`, wiring takes its name:

```bash
halyard wire alpha-engine      # the file already says where that is
halyard unwire alpha-engine
```

A directory still works. What the name buys is not having to retype a path,
which is tedious and is also a way to gate the wrong tree — a mistake that
looks like success until a command runs somewhere nobody was watching.


---

Next: [set up the Telegram side](telegram.md) — the bot, and where each agent's
traffic lands.

[← Back to the README](../README.md)
