# Halyard Beacon — design outline

**Status:** [Beacon](https://github.com/halyard-fleet/halyard-beacon) exists. It records on the
server. Sending is built to what is settled under [Sending to Cloud](#sending-to-cloud), and stays
off until an install gives it Cloud's address. This page began as the outline Beacon was built
from, and stays for what touches the other two parts; for how Beacon works, its own documentation
is the one to read.

## What it is

[Halyard Fleet](halyard-fleet.md) follows a piece of work until it is pushed. After that the work goes to a server,
and nothing in Halyard knows whether it arrived, or what happened to it once it did.

Beacon is the part that stands on the server. It says what is running there, when that changed, and
what happened afterwards, and sends it to [Halyard Cloud](halyard-cloud.md), where it meets what
Fleet recorded about the same work.

A beacon is a fixed light that says where something is. It steers nothing. It is not called an
agent because in Halyard an agent is a coding agent, and the word would mean two things.

Beacon is for projects deployed as containers.

## What it is responsible for

1. **What runs now.** Each service on the server, the image and tag it runs, and the commit that
   image was built from.
2. **Each deployment.** When a service started running a different version: when, which service,
   from which version to which.
3. **What happened after.** A container that exits, restarts or turns unhealthy, with the version
   it was running and, where there is one, the exit code.
4. **Being heard from.** A report at a steady interval even when nothing changed, so that silence
   from Beacon is never read as a quiet server.

## What it never does

- Change anything on the server. It starts, stops, pulls and runs nothing.
- Know what a task, a label or a forge is. It knows versions and containers; Cloud does the rest.
- Read a container's environment, its logs or its files.
- Listen. It opens no port; every connection is one it makes.
- Stand in the way. If Beacon is down, deployments go on exactly as before. Only the record has a
  gap, and the gap is visible. Failing to send does not turn Beacon unhealthy either: a check at
  the end of somebody's deployment must not fail because a token ran out.
- Judge. `deployed` says that a service started running another version, not that the deployment
  went well. Beacon waits for nothing to settle and calls nothing a rollback: a version that comes
  back is one more `deployed`. Whether a deployment succeeded is Cloud's reading of what followed.

## The project does not adapt to it

The intent is that Beacon is attached to a server and works, the way a monitoring agent is attached
to a process: the application is not changed, and its deployment is not rewritten around Beacon.

One thing is asked of the build, and it is worth having with or without Beacon: **a version says
which commit it is.** The image carries it in the standard label
`org.opencontainers.image.revision`, and the repository it is in beside it, in
`org.opencontainers.image.source`. Beacon passes both as they are written, with the image's name and
tag. A version with no label is still reported; Cloud shows it unattached and guesses nothing.

## How it works

1. On start it lists the containers and sends a first `running` report.
2. It follows the container runtime's event stream.
3. A service whose container starts with an image other than the one it ran before has been
   deployed. Each service is a record of its own; reading several that changed close together as one
   deployment is Cloud's.
4. A container that exits, restarts or changes health is reported with the version it was running.
   A restart on the same image is a restart, not a deployment.
5. At a steady interval it sends `running` again.
6. What cannot be sent is kept on disk and sent later, in order.

## What it sends

Field by field, in
[Beacon's own list](https://github.com/halyard-fleet/halyard-beacon/blob/main/docs/records.md). In
short:

| Record | Says |
|---|---|
| `running` | what is on the server now, for each service: its version, state, health, and since when; and how often Beacon reports, in `report_every` |
| `deployed` | a service started running another version, and in `before` the one it ran until then |
| `recreated` | a service got a new container on the version it already ran |
| `exited`, `restarted`, `unhealthy`, `healthy` | what a container did, and the exit code where there is one |
| `gap` | Beacon was not watching, from one time to another |
| `lost` | Beacon dropped records it could not send: how many, and from when to when |

- Every record says the version of the format it was written in, in `v`.
- Every record has an `id` of its own, so sending one twice is harmless, and the `server`, its
  `environment` and the id of the `beacon` that wrote it: a server that is renamed is still the same
  one.
- A **version** is four fields: `image`, `image_id`, `revision` and `source`.
- A **service** is its Compose project and name, `shop/api`. One given an id of its own, in
  `service_id`, keeps its history through a rename.
- `inferred` marks what Beacon worked out after being away: its time is when Beacon noticed.

None of them holds text from inside a container.

## Leaving part of a server out

A server often runs more than the projects Beacon is there for, and what else runs on it is nobody
else's business. `beacon.yaml` says it one of two ways: `leave_out` lists what is not reported,
`report_only` lists the only things that are. A name is a Compose project, or one service as
`project/service`, written exactly.

- **It is applied in the filter.** What is left out is in neither of the filter's answers, so
  Beacon cannot ask about it and no record has it, in any field.
- **A name that matches nothing leaves nothing out.** Where a mistake has to hide rather than
  show, `report_only` is the one to write.
- **`running` says that something is left out, and never what:** `leaves_out`. It says that the
  file has such a setting, not that something is hidden right now, so it does not show when a
  hidden project comes and goes.
- **A service that stops appearing while it is set may have been left out, not removed.** Beacon
  writes no closing record in either case.
- **Changing the setting is not a deployment.** It comes with a `gap`, and what comes into view is
  taken in as on a first look at a server, with no `deployed`.

## Reaching the container runtime without reaching secrets

**The requirement: Beacon must not be able to read a container's environment.** Not "does not" —
cannot. Secrets live there, and a small observer is not worth a new way to reach them.

What the Docker API shows, by what is asked of it:

| Call | Shows |
|---|---|
| the event stream | start, exit (with code), health changes, the image and name, the container's labels — and the command line of every `exec`, health probes included |
| the container list | name, image, state, status, labels, ports, mount paths, the container's start command |
| inspecting one container | all of that **and its environment** |
| logs, exec, archive | whatever the application prints or holds |
| anything that writes | the server: whoever may create a container may mount the host's disk in it |

Two things follow. Access to the socket is access to the machine, and mounting the socket read-only
does not change that: the flag covers the socket file, not what may be asked through it. And the
line between safe and unsafe runs *inside* the container calls — the list is safe, inspecting one is
not — so a filter that allows "containers" as a whole allows the environment.

Beacon was built on **A**, with a filter of its own that is stricter than the one described here: it
passes nothing on. It asks the runtime two fixed questions and writes the answer itself, from a fixed
set of fields. C may join it later, for the stages A cannot see. The alternatives stay written down
for the reasons they were weighed.

### A. A filter in front of the socket

Beacon never touches the socket. A small filter does, and lets through exactly two calls: the
container list, and the event stream with its event types pinned to start, exit and health. Every
other path and every other method is refused, inspection included.

- *Beacon can read:* names, images, states, labels, mount paths, start commands.
- *Still exposed:* a secret a project put in a label or passed on a command line. Neither belongs
  there, and Beacon's documentation should say so.
- *The cost:* the filter is now the piece that holds the socket. It has to be small, pinned to a
  version and readable in one sitting.
- *The rule that makes it tight:* what can reach the socket cannot reach the network, and what can
  reach the network cannot reach the socket. The filter has no way out; Beacon has no socket.

This is the only alternative that observes from outside *and* meets the requirement by enforcement.

### B. The socket itself, and restraint

Beacon mounts the socket and only ever asks for the list and the events.

- *Simplest to run:* one container, nothing else.
- *Does not meet the requirement:* the limit is in Beacon's code. A fault in Beacon, or in anything
  Beacon depends on, is a fault with the whole machine in reach.

Listed so that it is not reached for by accident.

### C. The deployment says what it did

Beacon has no access to the runtime at all. The step that deploys — a script, a pipeline job — ends
by telling Beacon what it deployed and how each of its stages ended.

- *Beacon can read:* only what it is told.
- *Knows what watching cannot:* whether a migration or a seed stage passed. Those happen inside a
  deployment and leave no container event of their own.
- *The cost:* the project adapts, by one line in its deployment. A deployment made by hand around
  that step is not seen. Nothing is seen afterwards: a container that dies an hour later is silent.

### D. Asking the services

Beacon calls each service's health address over HTTP, from a list in its configuration.

- *Beacon can read:* what a health address answers — up or down, and the version if the service
  says it.
- *The cost:* a list to keep, and no deployment unless a service reports its version.

### Side by side

| | A. filter | B. socket | C. told | D. asked |
|---|---|---|---|---|
| Environment out of reach | yes, enforced | no | yes | yes |
| Project unchanged | yes | yes | no | mostly |
| Sees a deployment | yes | yes | yes | only by version |
| Sees stages inside a deployment | no | no | yes | no |
| Sees what happens afterwards | yes | yes | no | yes |
| Sees a deployment made by hand | yes | yes | no | by version |

A and C answer different questions and can live together: A for what runs and whether it stays up,
C for how the stages of a deployment ended.

A runtime that runs without root narrows every alternative: its socket is then worth one user, not
the machine. That is a property of the server, not something Beacon can ask for.

## Sending to Cloud

Cloud's side of this, with the request and the answer written out, is in
[Cloud's outline](halyard-cloud.md#how-records-arrive).

- **The install that has to work is an address and a token.** An https address with a name, and a
  token in a file that can do one thing: write this server's Beacon records. A tunnel, a fixed IP
  and a certificate authority of one's own are choices of an install, never requirements.
- **Outward only, and https only.** Beacon verifies the certificate itself, against the system's
  authorities or, where a CA file is given, against that one alone. Whatever carries the bytes
  sees the name of the server they are for, and nothing else.
- **Cloud says who Beacon is.** It gives each sender an identity, as part of its token, which is
  written `identity.secret`. Requests and answers carry it. Beacon forgets the lines it sent on
  three things together:
  status 200, its own identity in the answer, and a count equal to the lines it sent. Anything
  else means nothing was kept, and the same lines go again: a page from something in between, or
  a redirect, which is never followed. The `beacon` id in each record is another thing. Beacon
  makes that one for itself, and it changes when a Beacon has lost its memory and started again.
- **Waiting has a ceiling.** Thirty seconds for a request, five seconds to five minutes between
  attempts after a failure, an hour at most when Cloud asks for a wait, and no more than 4 KiB
  read of an answer.
- **Cloud out of reach is normal, not an error.** Records wait on disk and go in order when it is
  back. A sending problem shows in Beacon's own check and, as a silent Beacon, in Cloud.
- **The token is read from its file on every send**, so replacing it needs no restart. A password
  for a proxy comes from a file too, and never from the environment.

### The way out

Beacon's own container has no network, with sending as without. It reaches one more small piece
over a Unix socket. That piece passes a connection to one host and port, the one in the install,
and refuses every other. So no piece holds two things:

| | The Docker socket | The records | A network |
|---|---|---|---|
| the filter | yes | no | none |
| Beacon | no | yes | none |
| the way out | no | no | one |

- **The path is the installer's.** Cloud need not have a public address. A company's proxy or a
  tunnel goes *behind* the way out and not in its place, so "one address" stays Beacon's to hold,
  whatever the thing behind it would pass. Beacon knows an address, and nothing of how it is
  reached.
- **An install can have the kernel hold the way out as well,** by putting it on a network of its
  own with the proxy or tunnel as its only neighbour. A network marked `internal` is not enough
  for that: its bridge still has an address on the host, and through it every port the host
  listens on. Docker's gateway mode `isolated` takes that address away, from Engine 28 on; on an
  older engine Beacon refuses this form and says why. The default install is the same on every
  version.
- **Beacon does not start listening** to make any of this easier.

## Open

- Whether C is added beside A.
- The network forms above were measured on one engine, in a desktop's virtual machine. A Linux
  server has not been measured yet.
