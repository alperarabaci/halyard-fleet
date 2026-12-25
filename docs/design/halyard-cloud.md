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

- It gives no verdict. `deployed` says that a service started running another version; whether
  that went well is read here, from what followed.
- A server's Beacon can be told to leave part of the server out. Its `running` record then says
  `leaves_out`, and never what. A service that stops appearing there may have been left out, not
  removed.

**Cloud reads the forge itself**, with a token that can only read: the task, its labels and when
each was added or removed, its merge requests, and the header of each post-mortem in the
repository. That history of a label is what turns it from a mark on a task into a point in time.

**Cloud keeps a clone of each repository** and reads the commits between two revisions there. It
is fetched with access that can only read.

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

Fleet and Beacon know an address, a token and the identity Cloud gave them, and nothing else about
Cloud. They say what they know; what is made of it is not their concern. Cloud knows both of them.

- Fleet works whole without Cloud. Sending is off unless it is set.
- A record has an id of its own, so one sent twice is one record.
- A sender that cannot reach Cloud keeps its records and sends them later, in order. Nothing in
  Fleet waits on Cloud: an approval is never held open for it.

## How records arrive

One convention for both senders. It was settled for Beacon first, after a security review of a
server that sends, and Fleet follows the same one.

- **A sender posts its lines, oldest first, to one https address,** with a token that can do one
  thing: write that sender's records. Every step is given the least it can work with.
- **Cloud says who a sender is.** It gives each one an identity, and every request and answer
  carries it. The identity is part of the token, written `identity.secret`: an install is given
  one thing, and a sender is never asked who it is apart from what proves it. Cloud keeps a
  digest of the secret and not the secret, so nothing it holds can be used to send.
- **The answer says whose lines they were and how many of them Cloud now holds:** new ones, ones
  it already had, and ones it set aside as unreadable. A sender forgets what it sent only on
  status 200 with its own identity and that count. A redirect, a page from something in between or
  any other answer means nothing was kept, and the same lines come again.
- **A record is known by its sender and its `id` together.** A sender passes the id it used, and
  Cloud knows who sent it, so the two are unique and no sender can write over another's. Keeping
  a record once is Cloud's; a sender may repeat itself freely.
- **A record that changes replaces itself, and only forwards.** Most records are events and never
  change. A few are a state that moves, such as the last time an agent was seen on a work item,
  and come again under the same id. Cloud takes the one with the later time and leaves an older
  one that arrives after it unwritten.
- **Cloud keeps its side small.** It asks a sender to wait for an hour at most, and its answer
  fits in 4 KiB. A sender waits no longer and reads no more.
- **The part that receives is a piece of its own.** It can only add to the log of what arrived,
  and it treats what arrives as untrusted: a sender may be a server on the public internet, and
  the machine Cloud runs on holds more than Cloud.
- **A sender that falls silent is shown.** Neither sender treats failing to send as a failure of
  its own — Beacon stays healthy, Fleet goes on working — so Cloud is the only place where the
  silence can be seen. A Beacon says how often it reports, in `report_every`, so Cloud knows how
  long a silence is too long. One that had to drop records it could not send says so in a `lost`
  record, so that the hole is not read as a quiet week.
- **The path is the installer's.** Cloud need not have a public address. A tunnel or a private
  network between the two is set up outside Halyard, and neither side knows it is there. Senders
  verify Cloud's certificate themselves. Whatever ends TLS in front of Cloud — a reverse proxy, a
  tunnel's edge — sees the token and the records, and so is part of what is trusted.

### The request and the answer

```
POST /v1/records
Authorization: Bearer <identity>.<secret>
Content-Type: application/x-ndjson

{"id":"…","kind":"deployed", …}
{"id":"…","kind":"running", …}
```

One JSON object a line, 1 MiB a request at most. A request with no lines is a check: it answers as
below with `"kept": 0`, and writes nothing.

| Cloud answers | It means | The sender |
|---|---|---|
| `200` with `{"sender": "<identity>", "kept": <lines>}` | kept, when `sender` is its own identity and `kept` equals the lines it sent | forgets those lines |
| `429` or `503` with `Retry-After: <seconds>` | wait | waits that long, an hour at most |
| `401` with `WWW-Authenticate: Bearer error="invalid_token"` | the token is refused | keeps its records, tries slowly, and says so in its own check |
| anything else | nothing was kept | sends the same lines again later |

- **A line Cloud cannot read does not stop the rest.** It is kept as it came, and counted. A field
  or a kind Cloud does not know is kept, not refused.
- **Order of arrival is not order in time.** A sender back after a week sends a week at once.
  Cloud orders by each record's own time.
- **`/v1/` is the version of this convention.** The version of a record's format is in the record
  itself, in `v`, so that a line in the log can still be read after the format has moved.
- **An identity uses letters, digits, `-` and `_`, 64 at most.** A secret has no spaces and is 512
  at most.
- **A token that is replaced keeps its identity.** Where a sender is given a new identity instead,
  lines whose answer was lost come again under it, and Cloud holds them under two senders. A
  Beacon's records still say which Beacon wrote them, in `beacon`.

## What Cloud keeps

Two things, in PostgreSQL:

- **Everything it received, as it came.** A log that is only ever added to: the line, who sent it
  and when it arrived. A line that came twice may be in it twice.
- **What it reads from.** One row for each sender and record id, built from the log and holding
  the latest state of each record. Every question below is asked of this one.

The second can always be built again from the first. Lines that should never have arrived — a
sender gone wrong, a token in the wrong hands — are dealt with by building it again without them,
and a backup covers the rest. The log grows, and is trimmed when that starts to matter.

What Cloud holds is who worked on what and how it went. It is protected in proportion to that,
and the line is drawn there.

## What does not travel

Times, outcomes, counts, ids, and the names of things: a step, an inspection, a command, a label.

Not conversation text, diffs, file contents, command lines, working directories or anything from a
configuration file. Fleet does hold some of that on its own machine — the command an approval was
about, the text a kept inspection read — and it stays there. Of a post-mortem, Cloud
takes the header and where the file is; not the body. The clone Cloud keeps is read for its
commits. It needs none of the files' contents, and can be made without them.

## What Fleet has to gain first

Fleet records most of the above today, beside its audit log: since 2026-12-24 also its commits, how
each command ended, who was on a work item and what its own turns were for. What it lacks:

- **Nothing in Fleet's records says which Fleet they are from**, and each machine has its own
  database. Once Fleet sends, the identity in its token says it, so Fleet needs no name of its
  own for this.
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
- It is open source, as Fleet and Beacon are. Nothing that protects an install rests on the code
  being closed: that is the token, the least access for each piece, and the path to it.
- It runs in containers, its database and its own pieces alike, and one command brings all of it
  up: whatever the database needs first, then the server. Fleet is not run that way because it
  works through a developer's terminal and applications. Cloud does nothing of the kind.
- GitLab first. The forge sits behind a contract, as it does in Fleet, so that another is a module
  and not a rewrite.

## Open

- Whether a record may set anything off outside Cloud: a task closed, a message sent.
- History. It is not part of the first version. When it is brought in, the forge comes first:
  the tasks that carry the labels this is about, such as rework or a post-mortem. What Fleet held
  before it started sending is a later question.
- How close together services must change to be read as one deployment.
- What Cloud shows first, and where: a screen, a report, a message on the phone.
- The agents' own tokens. Fleet reads what its own turns cost and not what the working agents
  spend, so the cost of a work item is partial until it does.
- Whether an inspection's finding may travel. It is the most useful thing for improving an
  inspection, and it is prose about somebody's code.
