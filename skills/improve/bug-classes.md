# Root-cause classes

Tag every finding with the class it belongs to, then count how often the class has been patched.

- A stored column gone stale. A value is saved beside the thing it summarizes, and the two drift.
  Read the source of truth instead.
- A write that stopped halfway. Several writes belong together and a failure between them leaves a
  state no step can read. Validate first, then write, or make the write one operation.
- One rule in several places. Two modules decide the same thing and one is edited without the other.
  Give the rule one owner.
- A decision made from prose. Code reads a title, a description or a comment to choose a path.
  Read a typed record.
- A guard added for a mechanism that should not exist. The guard fixes the symptom and the mechanism
  breaks again somewhere else.
- A step that asks too often. A gate the person answers with `go` every time carries no decision.

On the third patch to one mechanism, propose removing or redesigning it. Adding a verb, a line or a
guard a third time is the signal.
