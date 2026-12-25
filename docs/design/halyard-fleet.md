# Halyard Fleet — its part among the three

**Status:** Fleet exists and is in daily use. This page is for somebody starting on
[Halyard Beacon](halyard-beacon.md) or [Halyard Cloud](halyard-cloud.md) who has not seen it: what
Fleet does, where it stops, what it records today, and what the other two may count on. What it
does not do yet is marked as such.

> Decelerate agents, accelerate delivery.

## What it is

Halyard is three projects. **Fleet** follows a piece of work while it is being built, on the
machine where it is built. **Beacon** says what became of it on a server. **Cloud** puts the two
beside what the forge knows and reads them as a whole.

Fleet is a service on a developer's own machine, between the coding agents working there — Claude
Code, Codex, opencode, ZCode, Antigravity — and the person responsible for them, who is on their
phone. It slows the agents down where a decision is needed, and carries that decision to the person
and back:

- **Approvals.** Before an agent runs a command or changes a file, Fleet lets it through by a rule
  somebody chose, or asks the person. No answer is a no. (Antigravity asks in its own app.)
- **Steering.** Agents' replies arrive in a chat, and what the person writes there goes to the
  agent.
- **Handing work over.** The work goes from one agent to the next the way the project wrote it
  down, with the project's own tests and inspections run on the way.
- **Committing.** A commit is proposed on the phone with a message to approve, and made and pushed
  from there.

One Fleet runs per machine, and one person or team may run several. Each has its own configuration
and its own database, and knows nothing of the others.

## What it is responsible for

1. **The work until it is pushed.** Who worked on it, what was asked and answered, what checked it
   and how that ended.
2. **The work item on the work.** Fleet reads it from the branch and writes it at the front of the
   commit message. The other two depend on this more than on anything else it does.
3. **Saying what it knows.** Not built yet: Fleet will send its records to Cloud.

## Where it stops

- At the push. It does not deploy, does not watch a pipeline, and does not know whether the work
  reached a server. That is Beacon's.
- At one machine. It does not add up several machines, or compare one work item with another over
  time. That is Cloud's.
- At the forge's door. It reads a task and its labels, and adds a label. It opens no merge request
  and closes no task.
- It never talks to Beacon. The two meet only in Cloud, over the work item and the commit.

It works whole without either of them, and that has to stay true.

## Words it uses

Beacon and Cloud should mean the same by them.

| Word | Means |
|---|---|
| project | One codebase in Fleet's configuration, under a short local name |
| work item | One task on a forge, written `project#123` |
| agent | One coding agent's conversation, with a name, a runtime and usually a role |
| runtime | The program the agent runs in: Claude Code, Codex and so on |
| role | `navigator` plans and checks, `driver` builds, `reviewer` reads with other eyes |
| card | A question on the phone with buttons: an approval, a commit, a stopped workflow |
| command | One of the project's own commands, run by Fleet and not by an agent: its tests, its lint |
| inspection | The project's own instructions, given with a reply to a model that reads and changes nothing |
| transition | Taking the work to its next stage: a prompt, the commands and inspections before it, the agent it goes to |
| workflow | Transitions as steps in order, each reply's last line deciding the next |
| run, step, phase, round | One workflow on one work item; a stop on it; one part of a plan with several; how many times a step was reached |
| decision | What a step's answer did to the run: `forward`, `back`, `wait`, `next` or `done` |
| post-mortem | The project's own record of what went wrong, in its own files |
| forge | GitLab or GitHub |

Prompts, inspections, commands and workflows are files and settings of the project being worked on.
Fleet runs them and owns none of them.

## How the work item gets on the work

- A branch named for its task starts with the number: `361-round-the-fees` is `project#361`.
- When Fleet commits, the subject starts with it: `project#361 Round fees to the cent`. It is worked
  out from the branch and never left to a model.
- A branch with no number has no work item. Its runs are kept under the branch's name, and its
  commit carries no reference.

Two limits to design around. `project` is the local name in Fleet's configuration, which need not be
the project's path on its forge. And a commit made outside Fleet carries whatever its author wrote.

## What it records today

All of it in one database on the machine, except where noted.

| Record | Holds | Names the work item |
|---|---|---|
| Workflow runs | project, workflow, start, end, `done` or `stopped` | yes |
| Workflow steps | step, phase, round, agent, time, decision, and whose decision it was | through the run |
| Inspections, when keeping them is turned on | which one and its version, the step it ran for, runtime, model, how long, whether everything it asked to read was read, its finding, and the text it was given and gave back | yes |
| Approvals | what was asked, its risk, the answer, who gave it and when; what a rule let through, and which rule | through the conversation that asked |
| Tokens | what each turn **Fleet itself** started used: an inspection, a commit message, a compaction record | yes, when the turn was for one |
| Who worked | each conversation seen on it: agent, role, runtime, when first and last heard from; and, when the project turns it on, a label on the task at the forge, such as `driver:codex` | yes |
| Commands | each one Fleet ran: its name, `passed`, `failed` or `not run`, exit code, how long, and the step it ran for | yes |
| Commits | each one Fleet made: revision, the id of its files, branch, whether it was pushed with it | yes |
| Post-mortems | nothing on the machine; when a commit it makes brings one in, the labels its header names go on the tasks its header names, at the forge | yes, one or several |

Who worked, commands, commits and the work item on tokens are kept since 2026-12-24. `halyard runs
project#123` shows all of it for one work item.

A conversation's first and last time on a work item are not the time it worked. A commit made at a
desk or by an agent leaves no record here; git has it. And Fleet does not know what the working
agents themselves spend, only what its own turns do.

The gaps, and what Fleet gains to close them, are in
[Cloud's outline](halyard-cloud.md#what-fleet-has-to-gain-first). They are Fleet's work.

## What the other two may count on

**Beacon** needs nothing from Fleet, at build time or while it runs. What ties a deployment to the
work is the commit: Beacon reports the revision that is running and the repository it is from, and
the subject of each commit behind it names its work item. Beacon does not need to know that; it needs
to report the two as they are written.

**Cloud** gets what Fleet sends, and only that. Fleet's database is its own: its tables change with
Fleet and are not an interface, so Cloud does not open them. The records Fleet will send are not
fixed yet. Until they are, Cloud is written against the kinds of record listed in its outline, with
the shape behind a boundary that can change. How they are sent is settled, and is the same for
Beacon: [how records arrive](halyard-cloud.md#how-records-arrive).

Both can count on these, because Fleet already works this way:

- What stops a mistake fails closed, and what only reports fails open. A call let through without
  asking has to be written down first; no other record holds up the work it describes, and sending
  to Cloud will not either.
- Secrets are masked in what goes to the phone and in the commands approvals keep.
- Those commands, and the text a kept inspection read, word for word, stay on the machine. Neither
  is something Cloud will be sent.

## Where things are decided

- What touches more than one of the three is decided in Fleet's repository, in these outlines: the
  words above, what a record holds, who sends what. A project that finds one of them wrong says so
  there, instead of settling it alone.
- What touches one project is decided in that project. Each outline ends with what is open.

Fleet's test for a feature holds for all three: if a job is not easier with Halyard, Halyard does
not do it.

## To read further

- [README](https://github.com/halyard-fleet/halyard-fleet#readme) — what it looks like in use
- [Architecture](https://github.com/halyard-fleet/halyard-fleet/blob/main/docs/architecture.md)
- [Transitions and inspections](https://github.com/halyard-fleet/halyard-fleet/blob/main/docs/transitions.md)
- [Workflows](https://github.com/halyard-fleet/halyard-fleet/blob/main/docs/workflows.md)
- [Sample 08](https://github.com/halyard-fleet/halyard-fleet/tree/main/samples/08-three-agents) — a
  whole task, with three agents
