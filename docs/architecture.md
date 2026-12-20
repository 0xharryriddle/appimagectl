# Architecture and operating boundaries

## Shared operations

The CLI (`cli.py`) and GTK (`gui/app.py`) render plain-dictionary results from
the same install, inspect, update, verify and maintenance paths. The UI
previews operations in a worker, asks for confirmation, and runs the
mutation in a worker. Install, replace, update, uninstall and cleanup recheck
the applicable plan or inputs at confirmation.

- `appimage.py`: magic and ELF architecture, SHA-256, bounded metadata reads,
  SquashFS extraction by an external system reader, desktop/icon metadata.
- `desktop.py`: main-group launcher parsing, provenance, Exec quoting,
  icon paths, validation and cache refresh.
- `manifest.py`, `paths.py`: versioned manifest format and XDG locations.
  Old version-1 manifests can be read without the optional `update_source`.
- `fileops.py`, `core.py`: writer exclusion, non-clobbering binary moves,
  rollback of ordinary exceptions, and the shared install/replace path.
- `update_source.py`: one validated GitHub source for discovery and publisher
  comparison; recover legacy metadata only from a digest-matching binary.
- `updates.py`: public GitHub release discovery, version/asset selection,
  authorized asset redirects, download size and digest checks, and handoff.
- `maintenance.py`: directory cleanup plans, integrity checks, discovery and
  trash operations.

## Install and replacement

1. Inspect source metadata; validate ownership, destination and host
   architecture. Do not run the incoming file. Derive icon destinations
   and validate the generated launcher in a private temporary directory.
2. Stage the binary next to its final location and compare SHA-256 with the
   inspected source. Explicit replacement can reuse the source or an existing
   target whose bytes already match after verification; a changed old file is
   retained in trash using its actual digest.
3. Under the process writer lock, save the old manifest/launcher/icon state
   needed for ordinary-exception rollback. Move the recorded prior binary
   to a non-colliding trash destination. Publish verified bytes without
   overwriting an unrelated file.
4. Publish integration files and the manifest with same-directory temporary
   files. Replacements of existing launchers preserve the main Exec argument
   tail and custom launcher fields; refresh main-group provenance and any
   main-group `TryExec` that pointed to the previous managed executable.
5. Refresh desktop caches and report their notes separately. If a write in
   the transaction body fails, undo completed operations; an incomplete
   rollback is an error, not a success receipt.

Remote update previews preserve the current icon inventory. Downloads must
match the expected size and asset SHA-256 before they reach the shared
integration path. If the manifest changes during download, the operation
refuses. The manager does not track or undo changes the application itself
made before it was asked to repair an installation.

## What is not guaranteed yet

| Boundary | Current behavior / limit |
| --- | --- |
| Power loss or SIGKILL | Each file is published atomically where applicable; a durable multi-file recovery journal is not implemented. Old binaries may be in trash and integration may require repair. |
| Concurrent external tools | The lock coordinates cooperating AppImageCtl writers, not application auto-updaters or hostile same-user filesystem changes. Close the app before updating or cleaning. |
| App identity | App ID/name must match independently of the publisher repository. This is not a signed identity or an independent trust root. Explicit local replacement requires operator trust. |
| Container formats | Passive extraction supports ordinary type-2 ELF/SquashFS layouts via the system reader. Legacy type-1, uncommon offsets, unsupported filesystems and non-PNG icon-only payloads are not fully covered. |
| Desktop semantics | GTK/GIO checks are not proof of compatibility with every desktop shell. Main launcher Exec is refreshed; custom desktop action commands can still contain obsolete paths. |
| Data cleanup | App data discovery is name-based; a preview and confirmation are required and shared names can need manual handling. It is not an authoritative per-app data inventory. |
| Distribution | Native Python package plus system GTK; no universal single-file manager distribution, Flatpak or package repository yet. |

These limits are intentional reporting boundaries, not promises of future
bug-free behavior. See the [roadmap](roadmap.md) for follow-up work.
