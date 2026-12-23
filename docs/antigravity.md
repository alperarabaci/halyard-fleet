# Using Antigravity (Gemini) with Halyard Fleet

You work with Antigravity from your phone as you do with the other runtimes: what
you type and the transitions you press reach its open Desktop conversations, and
its replies come back to Telegram. Two things are different. Its approvals stay
in its app, and Halyard never puts work to Antigravity or Gemini by itself — only
what you send by hand.

This page explains what works, what Halyard refuses by design, what you need to
set up beyond `halyard wire`, and how to pair Antigravity with Claude or Codex
(GPT) for inspections.

---

## What works and what does not

| Capability | Antigravity in Halyard | Notes |
|---|---|---|
| Replies to Telegram (`Stop` hook) | **Supported** | Relayed from `.agents/hooks.json` when a turn finishes. One that only waits for a background command arrives without a sound, and one that stops on an error or a limit is said to have |
| Manual messages from Telegram | **Supported** | Delivered to open Antigravity Desktop chats via the official Halyard sidecar |
| Manual `/forward`, `/to`, `/transition` (including `close`) | **Supported** | Commands and inspections run first (on Claude or Codex), then the composed report goes to Antigravity |
| Approval cards in Telegram (`PreToolUse`) | **Not supported** | Approvals stay in Antigravity Desktop (`Hooks.gate = False`) |
| `/stop` | **Supported**, at the turn's next step | A command or an answer already going finishes first. See [Stopping a turn](#stopping-a-turn) |
| `/model`, `/effort` | **Supported** | For the messages you send from the phone. See [Choosing the model](#choosing-the-model) |
| Inspections (`inspect:`) on Gemini | **Refused by design** | Use **Claude** or **Codex (GPT)** models for inspections |
| Commit messages, compaction summaries, upkeep on Gemini | **Refused by design** | Use **Claude** or **Codex (GPT)** models instead |
| Automated workflows (`/workflow`) targeting Antigravity | **Refused by design** | Run transitions by hand with `/transition` instead |
| `agy` CLI conversations | **Refused by design** | The CLI uses a separate store (`~/.gemini/antigravity-cli/`); use Antigravity Desktop |

### Why Halyard blocks unattended work on Gemini

Google restricts automated or headless abuse of consumer Antigravity accounts.
To keep your account safe and avoid unattended automation, Halyard enforces hard
boundaries in code:

- Any one-shot turn that names a `gemini-*` model — **inspections**, commit
  messages (`HALYARD_COMMIT_MODEL`), compaction records
  (`HALYARD_COMPACTION_MODEL`), defaults (`HALYARD_DEFAULT_MODEL`,
  `HALYARD_INSPECTION_MODEL`), or `upkeep` jobs — is **refused**. Halyard will
  not run it, warns you at startup and in Telegram, and flags it in
  `halyard doctor`.
- Any workflow in `workflows:` whose step sends to an Antigravity agent is **not
  loaded** (and a step that could pick an Antigravity agent is stopped before
  sending).
- Halyard never reads Antigravity tokens, process arguments, or OAuth
  credentials, and never retries failed sidecar deliveries in a loop.

Because Halyard cannot run inspections on Gemini, **configure your inspections
to run on Claude or Codex (GPT)**. When you run a manual `/transition` such as
`close`, Halyard runs your project's commands locally, runs the inspections on
Claude or Codex, and delivers the complete result to your open Antigravity
conversation.

### Why approvals stay in Antigravity Desktop

When Antigravity asks to run a command outside its sandbox
(`BypassSandbox: true`), Antigravity deliberately ignores hook overrides so a
hook cannot escalate privileges on the machine. Putting a Telegram approval gate
in front of it only produced two prompts for the same command (once on the
phone, once at the desk). Halyard therefore wires no gate in
`.agents/hooks.json` and leaves tool approvals to Antigravity's own UI. See
[Antigravity notes](antigravity-payload-notes.md) for the measurements.

### Stopping a turn

`/stop` in the agent's group ends the turn its conversation has going, whether it
was typed at the desk or sent from the phone. Antigravity has no command for that,
so it is done the way it documents: a hook before every call to the model asks
Halyard whether to go on, and ends the turn when you said stop. So:

- The chat says *Stopping* at once, and *The turn in … has stopped* when it has.
  A long command or an answer being written finishes in between.
- An agent waiting for a command it left running is stopped when that wakes it. A
  message you send from the phone before then takes the stop back.
- After Halyard restarts, a turn already going is known from its next step on.
- If Halyard is not running, or does not answer in two seconds, the turn goes on.

### Choosing the model

`/model` shows the model of the conversation's last answer, and offers the models
that have answered in Antigravity Desktop on this machine in the last 30 days, each
at the level it was last used at. There is no list to keep: use a new model once in
the app and it is offered here, and one you stopped using goes. Any other can be
typed by its whole name, such as `gemini-4-neon-high`, or as one of Antigravity's
tiers — `flash_lite`, `flash`, `pro` — which is what is offered before any model has
answered.

To choose the buttons yourself, name them. An empty list is the automatic one:

```yaml
runtimes:
  antigravity:
    models: []
```

`/effort` changes the end of that name, which is where Antigravity keeps the
level: `low` on `gemini-4-neon-high` is `gemini-4-neon-low`. It offers the levels
the model is documented with or has answered at, and none for a tier or
Orchestrator.

Both hold for messages sent from the phone until Halyard restarts; `default` gives
the choice back. Antigravity may answer a name it does not have on its flash tier
without saying so: after the next answer, `/model` shows which model wrote it.

---

## Setup beyond `halyard wire`

Running `halyard wire` is only half of Antigravity setup, because Antigravity
requires you to enable sidecars yourself.

### 1. Add your Antigravity agent(s) to `halyard.yaml`

Give each Antigravity Desktop conversation a stable title in the Antigravity
app, then point an agent at that title:

```yaml
projects:
  my-project:
    path: ~/code/my-project
    agents:
      gnav:
        runtime: antigravity
        session: my-project-gnav
        role: navigator
        chat: "-1001234567890"
      gdrv:
        runtime: antigravity
        session: my-project-gdrv
        role: driver
        chat: "-1002234567890"
```

Keep `HALYARD_INSPECTION_MODEL`, `HALYARD_DEFAULT_MODEL`,
`HALYARD_COMMIT_MODEL`, and any per-inspection `model:` on **Claude** (e.g.
`opus`, `sonnet`, `haiku`) or **Codex (GPT)** models — never `gemini-*`.

### 2. Wire the project and install the sidecar definition

From your Halyard checkout:

```bash
uv run halyard wire
```

For an Antigravity project, `halyard wire` does two things:

1. Writes two hooks into `<project>/.agents/hooks.json`: `Stop`
   (`bridge/relay.py`), which relays replies, and `PreInvocation`
   (`bridge/stop_asked.py`), which ends a turn you pressed `/stop` for. No
   `PreToolUse` gate.
2. Writes the official global sidecar definition to
   `~/.gemini/config/sidecars/halyard/sidecar.json`, pointing `python3` at
   `bridge/sidecar.py`.

Halyard **never edits `~/.gemini/config/config.json`** on your behalf.

### 3. Enable the `"halyard"` sidecar in Antigravity

Open `~/.gemini/config/config.json` and enable the `"halyard"` sidecar (keep
any existing keys in the file):

```json
{
  "sidecars": {
    "halyard": {
      "enabled": true
    }
  }
}
```

When enabled, Antigravity Desktop launches `bridge/sidecar.py` itself, places
the official `agentapi` binary on its `PATH`, and lets it deliver your manual
messages via `agentapi send-message --as-user`. The sidecar opens no listening
port and connects only to Halyard's local loopback outbox.

### 4. Restart both apps and verify with `doctor`

1. Restart **Halyard** so it loads your `halyard.yaml` changes (`make restart`
   if installed as a service, or restart `uv run halyard`).
2. Restart **Antigravity Desktop** so it reads the updated `.agents/hooks.json`
   and starts the `"halyard"` sidecar.
3. Check everything from the Halyard checkout:

```bash
uv run halyard doctor
```

Look for:
- `sidecar installed and enabled (~/.gemini/config/sidecars/halyard/sidecar.json)`
- `Halyard sidecar is connected`

If the sidecar is not connected, check [When it does not work](when-it-does-not-work.md#messages-to-antigravity-fail-with-halyard-sidecar-for-antigravity-is-not-connected)
and Antigravity's sidecar logs under
`~/.gemini/antigravity/sidecar_data/halyard/logs/`.

---

## Example scenario

See **[Sample 11 — Antigravity with Claude/GPT inspections](../samples/11-antigravity/)**
for a complete, runnable project using this setup.

In that sample:

1. Both the navigator (`cart-gnav`) and driver (`cart-gdrv`) run in
   **Antigravity Desktop** — each in its own Telegram group.
2. You trigger every hand-over by hand with `/transition` (no `workflows:`
   block):
   - `/transition` → **develop** sends the navigator's plan to the Antigravity
     driver via the sidecar.
   - The driver makes the change while you approve any commands directly in
     Antigravity Desktop; its report comes back to Telegram via the `Stop` hook.
   - `/transition` → **close** runs `test-fast` locally, runs the
     `test-reliability` inspection on **Claude** and the `over-engineering`
     inspection on **Codex (GPT)** (or Claude), and delivers the complete
     package back to the Antigravity navigator to review.
3. If Antigravity Desktop is closed or the sidecar is disconnected when you run
   a manual `/transition`, Halyard still preserves the prepared text in Telegram
   so none of the test or inspection work is lost.

You can also mix runtimes — for example, a Claude Code or Codex navigator paired
with an Antigravity driver, or an Antigravity navigator paired with a Claude
Code driver — while keeping all inspections on Claude or Codex.

---

## Related pages

- [Sample 11 — Antigravity](../samples/11-antigravity/) — runnable example with `halyard.yaml.example`, transitions, and Claude/GPT inspections
- [Setup](setup.md) — general installation and runtime overview
- [Known limitations](limitations.md) — full list of Antigravity and runtime limits
- [When it does not work](when-it-does-not-work.md) — troubleshooting sidecar connectivity
- [Antigravity payload notes](antigravity-payload-notes.md) — measured hook, transcript, and `agentapi` details

---

[← Back to the README](../README.md)
