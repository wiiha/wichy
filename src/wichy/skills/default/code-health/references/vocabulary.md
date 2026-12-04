# Vocabulary

Use these terms exactly. Do not substitute "component", "service", "API",
"boundary", or "wrapper". Consistent language is the whole point.

## Core terms

- **Module**: a unit with an interface and an implementation. Not a file, not
  a class necessarily.
- **Interface**: what callers see. The interface is the test surface.
- **Implementation**: what the interface hides.
- **Depth**: a property of the interface. A **deep** module does a lot of
  work behind a small interface. A **shallow** module does little work
  behind a large interface. Deepening means the interface shrinks while
  the implementation absorbs complexity.
- **Seam**: a place where behavior can be substituted without editing the
  module. Internal seams are not exposed just because tests use them.
- **Adapter**: the implementation of a port that bridges to a transport.
- **Leverage**: how much behavior one interface point controls.
- **Locality**: related behavior lives together, so one change touches few
  places. Missing locality: the same concern is spread over many files.

## Deletion test

A good module's deletion should concentrate complexity, not remove it. If
deleting the module makes the codebase simpler, the module was not carrying
weight.

## Seam discipline

- One adapter = a hypothetical seam. Two adapters = a real seam.
- Replace, don't layer: when an interface changes, delete the old
  interface-level tests and write tests at the new interface that assert
  observable outcomes. Tests survive refactors when they assert through the
  interface.

## Testability rules

- Accept dependencies as parameters, do not reach for them.
- Return results, do not publish side channels.
- Keep the test-facing surface small.
