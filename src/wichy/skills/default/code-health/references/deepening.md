# Deepening

## Dependency taxonomy

Classify every dependency of the module before designing:

- **in-process**: pure computation, in-memory, no I/O. Always deepenable.
  No adapter needed.
- **local-substitutable**: the dependency has a local test stand-in
  (in-memory filesystem, embedded database). The seam stays internal.
- **remote but owned** (ports and adapters): your own networked service.
  Define a port, inject a transport adapter, and provide an in-memory
  adapter for tests.
- **true external** (mock): third-party services you do not control
  (payment providers, SMS). Take them as an injected port with a mock
  adapter.

Tag each deepening candidate with one of these four.

## Design it twice

Your first idea is unlikely to be the best. Produce at least three radically
different interfaces before choosing:

1. Minimal entry points: the smallest interface that covers the callers.
2. Maximum flexibility: the interface that anticipates every likely
   change, even at the cost of size.
3. Common-caller-first: optimize for the most frequent caller, even if rare
   callers suffer.

Each design gets: interface sketch, dependency classification, which tests
survive. Compare on depth (work behind interface), locality (related behavior
together), and seam placement (internal vs external). Then give an
opinionated recommendation, or a hybrid with explicit reasoning.
