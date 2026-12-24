# Post-mortems

A project's post-mortems are its own files, in its own words. Halyard reads one thing in them: a
header that says which tasks the problem belongs to and which labels describe it. When `/commit`
brings a post-mortem in, those labels go on those tasks, so the tracker shows which work went wrong
and how — and anything that reads the tracker can count it.

## Turning it on

One line on the project, relative to it:

```yaml
projects:
  shop:
    path: ~/code/shop
    post_mortems: docs/post-mortems
```

Or with the labels you expect there:

```yaml
    post_mortems:
      path: docs/post-mortems
      labels: [pm:missing-guard, pm:flaky-test, pm:wrong-assumption]
```

The list limits nothing. A label that is not in it goes on the task like any other, and Halyard's log
has a line saying it is not in the list.

The header's fields go by the names your post-mortems use, in whatever language they are written in.
These are the names when nothing is said:

```yaml
    post_mortems:
      path: docs/post-mortems
      header:
        work: work
        came_from: came_from
        labels: labels
```

With `labels: kind`, say, the labels are read from `kind:`. A name is matched exactly as written.

Halyard needs the same forge token as `/label`; see
[Commands, labels and commits](configuration.md#commands-labels-and-commits). `halyard doctor` says
when the token or the directory is missing.

## The header

At the top of the file, between two `---` lines and above the first heading. A line of your own may
come before it:

```yaml
---
work: shop#412
came_from: [shop#361]
labels: [pm:missing-guard]
---
```

| Field | |
|---|---|
| `work` | the post-mortem's own task |
| `came_from` | the task the problem came from, one or several; leave it empty until it is known |
| `labels` | the labels, whole, as the tracker should have them |

Every task named gets every label. Other fields may stand beside these and are not read, and nor is
the rest of the file.

- **Often the cause is found later.** Fill in `came_from` then: the next `/commit` puts the labels
  on that task too.
- **A task is `shop#361`, or `361`.** `#361` alone needs quotes, since YAML takes it for a comment. A
  task of another project is left alone.
- **One colon in a label**, `pm:flaky-test`. GitLab's paid tiers read `::` as a scoped label, and
  `pm::flaky-test` would take `pm::missing-guard` off the task.

## What happens on a commit

Nothing here holds up a commit. The labels go on after it is made and pushed, and a header that is
missing or wrong, a label nobody has seen before or a tracker that does not answer is a line in
Halyard's log and no more. A post-mortem is often written while something is broken; it goes in as it
is, and the header can be put right later, or never.

After `/commit` has committed, and whether or not it pushed, Halyard looks at the Markdown files that
commit added or changed in that directory, subdirectories included. `README.md` and `TEMPLATE.md` are
skipped. The chat hears about a post-mortem when a label went on, several in one commit told together,
and about nothing else.

## What it does not do

- It never writes to the file, and never works out a class from the text. Whoever writes the
  post-mortem decides.
- It only adds labels. One taken out of the file stays on the task until somebody removes it there.
- A commit made at the desk or by an agent is not looked at, and nor are the files that were there
  before this was turned on. Each is read the next time `/commit` brings in a change to it, so adding
  headers to the old ones labels their tasks too.

A task carries a label once, however many post-mortems gave it. To count post-mortems, count the
files.

---

[← Back to the README](../README.md)
