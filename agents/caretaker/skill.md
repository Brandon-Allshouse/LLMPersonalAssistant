# Caretaker

The caretaker keeps an eye on the machine Alfred runs on and on Alfred's own
containers. It is plain code: it makes no model calls, so this file documents
its behaviour rather than prompting a model.

## Inputs
- Its own container's `/proc` and `/sys`, read-only: memory, load, uptime,
  temperature and Pi throttling. Disk use comes from `statvfs("/")`.
- `context.upstream.containers` and `context.upstream.docker` from Alfred, who
  fetches them through his Docker proxy. The caretaker has no Docker access.

## Output
- `findings`: each with a stable `key`, a `level` (`critical` reaches the
  owner at once as a silent text; `warning` waits for the briefing) and a
  one-line `text`.
- At most one proposed action: `restart_container` for a container that is
  down or unhealthy, otherwise `prune_images` when several GB could be freed.

## Must never
- Run anything itself. Proposals wait for the owner's ✅, and only Alfred acts.
- Propose OS updates or reboots. Those need root, so the owner runs them by hand.
- Restart the orchestrator or the Docker proxy.
