# Halyard Cloud — design outline

**Status:** an outline, written before any code. Cloud is a project of its own; this file is here
because Halyard Fleet is where the three parts were first thought through together. What is still
open is listed at the end, and is decided in Cloud's own project.

## What it is

Three places each know part of what happened to a piece of work:

- **[Halyard Fleet](halyard-fleet.md)** knows how it was built: which agents worked on it, what a person was asked and
  how long the answer took, what each inspection said, how the tests ended, when it was committed.
- **[Halyard Beacon](halyard-beacon.md)** knows what reached the server and what happened there.
- **The forge** knows the task: its labels, when each was put on, the merge request, the commits.

Cloud is where the three are put together and read as a whole. It is not a counter of deployments.
A deployment is one point on the line of a piece of work, beside who worked on it, what it cost,
what came back as rework and what a post-mortem later said about it.

## The instruments stay in the project

Halyard is built on a view of agentic development: what steers the work belongs to the project, not
to an agent or to what fits in its context window. The prompts are files in the project. The state
of the work is somewhere everybody can read it. The invariants are written down — and, because
written invariants alone do not hold, inspections and commands check them. Any agent, on any
runtime, picks these up the same way.

A post-mortem is one more of these instruments, and not only a record to be counted. It is read
again: given to an agent before work starts in the area it is about, such as a new part of the
codebase or a new piece of configuration.

None of it moves to Cloud. Cloud holds no prompt, inspection, command or post-mortem. It shows
whether each one is earning its place, which the project cannot see from inside a single task.

## The unit is a work item

Everything in Cloud hangs on a work item: one task on a forge, written `project#123`. Each kind of
record reaches one in its own way.

| Record | How it reaches its work item |
|---|---|
| What Fleet recorded | It carries the work item, read from a branch named for the task. An approval reaches it through the conversation that asked. |
| A commit | Its subject starts with the work item. Halyard writes it there when it commits. |
| A deployment | Through the commits between the revision that was running and the one that replaced it. |
| A label | It is on the task. |
| A post-mortem | Its header names the work item it is about, and the one the problem came from. |

A deployment's link does not depend on how branches are merged. It depends on one thing: the commit
that lands on the deployed branch names its work item. The revision that is deployed is often a merge
commit, so it is the commits between the two revisions that are read, and not that one alone.

Work that names no work item is kept and shown as unattached. Cloud does not guess.

## Who sends what

**Fleet** sends, from each machine that runs it:

- who worked on a work item, in which role and on which runtime;
- workflow moves: the step, the round, the decision and who made it;
- inspections: which one ran, on which step, and how it ended;
- commands: which one ran, and whether it passed, failed or did not run;
- commits: the revision, the branch and the time;
- approvals: what was asked, how it was answered, and how long the answer took;
- what Halyard's own turns cost, in tokens, and what each was for.

**Beacon** sends what runs on a server, each deployment, and what happened after it.

**Cloud reads the forge itself**, with a token that can only read: the task, its labels and when
each was added or removed, its merge requests, the commits between two revisions, and the header of
each post-mortem in the repository. That history of a label is what turns it from a mark on a task
into a point in time.

## Which project a version is

Beacon says what an image says about itself, and does not judge it. So what to make of a version's
four fields is Cloud's:

- **A service with a `service_id` is known by it.** Tied to its project once, it stays tied: neither a
  new name nor a repository that moved breaks its history. The next three are for the ones without.
- **A version is a project's when its `source` is that project's repository**, and not because it has
  a label. An image built on somebody else's can carry their labels, and one nobody here built
  carries its own.
- **Addresses are compared by host and path.** `https://`, `ssh://` and `git@` spellings, and a
  `.git` at the end, are the same repository.
- **A repository that moved has more than one address.** Images built before the move go on naming
  the old one.
- **`revision` may be empty, or end in `-dirty`**, which says the image holds changes no commit has.
  Either is kept and shown.
- **Services deployed close together** are separate records. Reading them as one deployment is done
  here.

## One direction

Fleet and Beacon know an address and a token, and nothing else about Cloud. They say what they
know; what is made of it is not their concern. Cloud knows both of them.

- Fleet works whole without Cloud. Sending is off unless it is set.
- A record has an id of its own, so one sent twice is one record.
- A sender that cannot reach Cloud keeps its records and sends them later, in order. Nothing in
  Fleet waits on Cloud: an approval is never held open for it.

## What does not travel

Times, outcomes, counts, ids, and the names of things: a step, an inspection, a command, a label.

Not conversation text, diffs, file contents, command lines, working directories or anything from a
configuration file. Fleet does hold some of that on its own machine — the command an approval was
about, the text a kept inspection read — and it stays there. Of a post-mortem, Cloud
takes the header and where the file is; not the body.

## What Fleet has to gain first

Fleet records most of the above today, beside its audit log: since 2026-12-24 also its commits, how
each command ended, who was on a work item and what its own turns were for. What it lacks:

- **Nothing says which Fleet a record is from.** Each machine has its own database.
- **A project is a local name.** Where it lives on its forge is read when needed and not kept, and
  Cloud needs it to find the task.
- **There is no way out.** `halyard export` is a whole backup, secrets included, and not a feed.

Each is Fleet's own work, general to anyone who runs it, and useful there without Cloud.

## Rework is in three places

| Where | What shows it | Who knows |
|---|---|---|
| Before the commit | a workflow step sent back, a second round, an inspection's finding, a failed command | Fleet |
| After the merge | a rework label on the task; a new task that names the one it came from | the forge |
| After the deployment | a container that exits or turns unhealthy; a deployment that follows to fix the last one | Beacon |

Seen apart, each is a count. Seen together, they say where rework is caught, and whether that is
moving earlier.

## What can be read there

Questions Cloud should be able to answer, none of them from one source alone:

- Where does rework come from: by kind, by area, by level, by which roles and runtimes worked?
- How long does a work item take from the first agent seen on it to running on the server, and
  where does the time go — agents working, an answer waited for, review rounds, waiting to deploy?
- What did a work item cost in Halyard's own turns?
- Does an inspection earn what it costs? What had it said on the work items that later carried
  rework or a post-mortem, and on the ones that did not?
- After a post-mortem chose a mechanism — a guard, a test, a prompt, an inspection — did that class
  of problem come back?
- What went into each deployment, and what happened after it?

The delivery measures usually kept — how often, how long, how often it fails, how fast it recovers,
how much is rework — can be read from this. So can what they leave out: everything before the
commit.

Reading it this way is also how Fleet itself is judged: which inspections to keep, which to rewrite,
and where tokens went for nothing.

## Post-mortems

A post-mortem here is wider than an outage. A screen that cannot be read, a test that passed on one
machine only and a rule nobody applied are post-mortems too, and most never touch a server.

The project writes them, in its own directory and its own words, and goes on using them there. What
makes them countable as well is a header in a known shape: the work item, the work item the problem
came from, and the labels that say what kind it was. The project does the classifying and owns the
words.

- Fleet reads the header of one it commits and puts those labels on those work items, so the forge
  has them. It keeps nothing more: [Post-mortems](../post-mortems.md).
- Cloud reads the forge: the labels on the tasks, and the headers in the repository. It counts
  post-mortems by file, since a task carries a label once however many gave it, and the header is
  what tells a post-mortem's own work item from the one the problem came from.

Those written before the header existed are completed by the project's own agents, from the commit
that added each one, which names its work item. Bringing that history in is Cloud's work, not
Fleet's. One that cannot be completed is left out.

## Where it runs

- One Cloud for one team, on a machine they already run. It needs no public address as long as its
  senders can reach it.
- It starts as a private project. What it shows is shaped by one team's labels and one team's way
  of working, and that has to settle before it is general.
- GitLab first. The forge sits behind a contract, as it does in Fleet, so that another is a module
  and not a rewrite.

## Open

- How records arrive, and what Cloud keeps them in.
- History: how much of what Fleet already holds is sent when sending is first turned on.
- Where Cloud gets the commits between two revisions: from the forge, or from a clone it keeps.
- How close together services must change to be read as one deployment.
- What Cloud shows first, and where: a screen, a report, a message on the phone.
- The agents' own tokens. Fleet reads what its own turns cost and not what the working agents
  spend, so the cost of a work item is partial until it does.
- Whether an inspection's finding may travel. It is the most useful thing for improving an
  inspection, and it is prose about somebody's code.
- How a Beacon on a public server reaches a Cloud that has no public address.
