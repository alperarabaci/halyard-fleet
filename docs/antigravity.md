# Using Antigravity (Gemini) with Halyard Fleet

Antigravity is supported in **manual-only mode**. Halyard can deliver messages you
type and transitions you trigger by hand into open Antigravity Desktop
conversations, and bring Antigravity's replies back to Telegram — but Halyard
never puts unattended work to Antigravity or Gemini.

This page explains what works, what Halyard refuses by design, what you need to
set up beyond `halyard wire`, and how to pair Antigravity with Claude or Codex
(GPT) for inspections.

---

## What works and what does not

| Capability | Antigravity in Halyard | Notes |
|---|---|---|
| Replies to Telegram (`Stop` hook) | **Supported** | Relayed from `.agents/hooks.json` once a turn finishes normally |
| Manual messages from Telegram | **Supported** | Delivered to open Antigravity Desktop chats via the official Halyard sidecar |
| Manual `/forward`, `/to`, `/transition` (including `close`) | **Supported** | Commands and inspections run first (on Claude or Codex), then the composed report goes to Antigravity |
| Approval cards in Telegram (`PreToolUse`) | **Not supported** | Approvals stay in Antigravity Desktop (`Hooks.gate = False`) |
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
phone, once at the desk). Halyard therefore wires only the `Stop` relay hook in
`.agents/hooks.json` and leaves tool approvals to Antigravity's own UI. See
[Antigravity notes](antigravity-payload-notes.md) for the measurements.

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

1. Writes the `Stop` relay hook (`bridge/relay.py`) into
   `<project>/.agents/hooks.json` (no `PreToolUse` gate).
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
