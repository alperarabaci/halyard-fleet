# Halyard Beacon — design outline

**Status:** an outline, written before any code. Beacon is a project of its own; this file is here
because Halyard Fleet is where the three parts were first thought through together. What is still
open is listed at the end, and is decided in Beacon's own project.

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
  gap, and the gap is visible.

## The project does not adapt to it

The intent is that Beacon is attached to a server and works, the way a monitoring agent is attached
to a process: the application is not changed, and its deployment is not rewritten around Beacon.

One thing is asked of the build, and it is worth having with or without Beacon: **a version says
which commit it is.** Either the image tag carries the revision (`2026.03.01-1a2b3c4d5`), read by a
pattern the configuration gives, or the image carries the standard
`org.opencontainers.image.revision` label. A version Beacon cannot tie to a commit is still
reported; Cloud shows it unattached and guesses nothing.

## How it works

1. On start it lists the containers and sends a first `running` report.
2. It follows the container runtime's event stream.
3. A service whose container starts with an image other than the one it ran before has been
   deployed. Several services changing close together are one deployment.
4. A container that exits, restarts or changes health is reported with the version it was running.
   A restart on the same image is a restart, not a deployment.
5. At a steady interval it sends `running` again.
6. What cannot be sent is kept on disk and sent later, in order.

## What it sends

| Record | Says |
|---|---|
| `running` | server and environment, the time, and per service: image, tag, revision, state, since when |
| `deployed` | the time, the service, the version before and the version after |
| `exited`, `restarted`, `unhealthy`, `healthy` | the time, the service, its version, and the exit code where there is one |

Every record has an id of its own, so sending one twice is harmless. None of them holds text from
inside a container.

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
C for how the stages of a deployment ended. Whether Beacon starts with A alone is open.

A runtime that runs without root narrows every alternative: its socket is then worth one user, not
the machine. That is a property of the server, not something Beacon can ask for.

## Sending to Cloud

- Outward only, over an encrypted connection, with a token that can do one thing: write this
  server's Beacon records.
- Cloud out of reach is normal, not an error. Records wait on disk and go in order when it is back.
- Cloud need not have a public address. Where it has none, the two need a path between them — a
  private network, or a place both can reach. Which is open; what is not open is that Beacon does
  not start listening to make it easier.

## Open

- Which alternative Beacon starts with, and whether C is added beside A.
- How close together services must change to count as one deployment.
- The path to a Cloud that has no public address.
- How a server and its environment are named, and where Beacon's configuration lives.
- Whether the filter is written for Beacon or taken from an existing one that can filter by exact
  path.
- What Beacon is written in. It runs on somebody's server beside their application, so small and
  easy to read matter more than sharing code with Fleet.
