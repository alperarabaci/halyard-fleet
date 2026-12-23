# 11 — Antigravity (manual use with Claude/GPT inspections)

A navigator and a driver running in **Antigravity Desktop**, coordinated by hand
with `/transition` — while `close` runs your tests locally and runs inspections
on **Claude** and **Codex (GPT)**.

Antigravity works in **manual-only mode** in Halyard:

- **No Gemini inspections or unattended runs.** Halyard refuses `gemini-*`
  models for inspections, commit messages, compaction records and upkeep jobs,
  and refuses automated workflows (`/workflow`) targeting Antigravity. Use
  Claude or Codex (GPT) for those steps instead.
- **No Telegram approval gate.** Tool approvals stay in Antigravity Desktop;
  Halyard wires the hooks that bring replies to Telegram and let `/stop` end a turn.
- **Sidecar delivery for manual messages.** Messages you type and manual
  `/transition` hand-overs are delivered to your open Antigravity Desktop
  conversations through Antigravity's official sidecar mechanism.

Read [Using Antigravity (Gemini) with Halyard Fleet](../../docs/antigravity.md)
for the full explanation of these boundaries.

## What is here

| File | What it is |
|---|---|
| [`cart.py`](cart.py) | The app: a shopping cart's total, in cents, with a discount |
| [`test_cart.py`](test_cart.py) | Its tests. The shipping tests fail until the task is done |
| [`Makefile`](Makefile) | `make test-fast`: the tests |
| [`TASK.md`](TASK.md) | The task: what shipping costs, and when it is free |
| [`PROMPT.md`](PROMPT.md) | What the navigator is asked: a plan for the driver, changing nothing |
| [`transitions/develop.md`](transitions/develop.md) | The `develop` transition prompt, sent to the Antigravity driver |
| [`transitions/developed.md`](transitions/developed.md) | The `developed` transition prompt, sent to the Antigravity navigator with `test-fast` output |
| [`transitions/close.md`](transitions/close.md) | The `close` transition prompt, sent to the Antigravity navigator with `test-fast` and inspection answers |
| [`inspections/test-reliability.md`](inspections/test-reliability.md) | Inspection run on Claude (`opus`) over the tests |
| [`inspections/over-engineering.md`](inspections/over-engineering.md) | Inspection run on Codex (`gpt-6.1-sol`) over the diff (or switch to `sonnet` if you only have Claude) |
| [`.gitignore`](.gitignore) | Keeps Python's `__pycache__/` out of your commits |
| [`halyard.yaml.example`](halyard.yaml.example) | What this sample adds to your `halyard.yaml`: the project, `test-fast`, two inspections (Claude + GPT), three manual transitions, two Antigravity agents, and `/sample_11` |

## Before you start

- **Everything [sample 01](../01-one-agent/README.md#before-you-start) needs,**
  with Halyard running.
- **Antigravity Desktop** installed on this machine (not only the `agy` CLI).
- **Claude Code** (for `test-reliability` and `/commit`) and **Codex** (for
  `over-engineering`, or change that inspection's `model:` to `sonnet` in
  `halyard.yaml` if you only use Claude Code). Inspections cannot run on Gemini.
- **Earlier samples cleaned up,** if you ran them — the navigator uses your
  default Telegram group.
- **`python3` and `make`** on this machine.

## Run it

**1. Copy the sample out of the Halyard checkout, and make it a repository of
its own.**

```bash
mkdir -p ~/halyard-samples && cp -R samples/11-antigravity ~/halyard-samples/cart-antigravity
```

```bash
cd ~/halyard-samples/cart-antigravity && git init && git add . && git commit -m "Start from the sample"
```

**2. Make a second Telegram group, for the driver.** Add your bot to it and send
`/status` there. Halyard answers with the group's id —
`This chat: -100… — no agent speaks here` — which the next step asks for.

**3. Add it to your `halyard.yaml`** — from the Halyard checkout:

```bash
uv run halyard samples add 11 ~/halyard-samples/cart-antigravity
```

Press Enter for `cart-gnav` (keeps your default group) and paste the second
group id for `cart-gdrv`.

**4. Wire the project and install the Antigravity sidecar definition** — from
the Halyard checkout:

```bash
uv run halyard wire
```

This writes `.agents/hooks.json` (the reply and `/stop` hooks — no gate) and
installs `~/.gemini/config/sidecars/halyard/sidecar.json`.

**5. Enable the `"halyard"` sidecar in `~/.gemini/config/config.json`.** Halyard
never edits `config.json` on your behalf. Add (keeping any existing settings in
that file):

```json
{
  "sidecars": {
    "halyard": {
      "enabled": true
    }
  }
}
```

**6. Restart Halyard and Antigravity Desktop, then check `doctor`:**

- Restart Halyard (`make restart` or restart `uv run halyard`).
- Restart **Antigravity Desktop** so it reads `.agents/hooks.json` and launches
  the `"halyard"` sidecar.
- Open two conversations in Antigravity Desktop in
  `~/halyard-samples/cart-antigravity`, and rename them to
  `cart-antigravity-nav` and `cart-antigravity-drv`.
- Run:

```bash
uv run halyard doctor
```

Confirm you see `sidecar installed and enabled` and
`Halyard sidecar is connected`.

**7. Run the flow by hand from your phone:**

- In `cart-gnav`'s group: `/prompts` → `/sample_11`. The Antigravity navigator
  reads `TASK.md` and posts a short plan back to Telegram via the `Stop` hook.
- In `cart-gnav`'s group: `/transition` → **develop**. Halyard delivers the plan
  to `cart-gdrv` in Antigravity Desktop through the sidecar.
- Approve any commands `cart-gdrv` asks to run directly in Antigravity Desktop.
  When it finishes, its report arrives in `cart-gdrv`'s Telegram group.
- In `cart-gdrv`'s group: `/transition` → **close**. Halyard runs `test-fast`
  locally, runs `test-reliability` on **Claude** and `over-engineering` on
  **Codex (GPT)**, and delivers the full combined report to `cart-gnav` in
  Antigravity Desktop.
- Once `cart-gnav` confirms the change is ready, run `/commit` from Telegram
  (the commit message is written by your Claude/Codex commit model, never
  Gemini).

## If Antigravity is closed when you press `close`

If Antigravity Desktop is closed or the sidecar is not connected, Halyard still
runs `test-fast` and both Claude/GPT inspections, warns that delivery failed,
and preserves the full prepared `close` text in Telegram so you can paste it
into Antigravity without re-running anything.

## Clean up

```bash
uv run halyard unwire cart-antigravity
```

This removes `.agents/hooks.json`'s Halyard entry and removes
`~/.gemini/config/sidecars/halyard/sidecar.json` if it points to this checkout
(leaving your `~/.gemini/config/config.json` untouched). Then remove
`cart-antigravity` and `sample_11` from your `halyard.yaml`.
