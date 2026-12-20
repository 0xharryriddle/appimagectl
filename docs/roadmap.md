# Roadmap

AppImageCtl should make local AppImage management predictable, especially when
publisher-managed updates leave the desktop integration behind. The CLI and
GTK interface share the core. Keep the project small enough to review rather
than duplicating an app store or another Linux package manager.

## 0.3.0: repair-first management

Implemented in this release (see [local verification snapshot](status.json)):

- Local replacement with explicit preview; managed launcher and manifest reconciliation,
  including same-path recovery through a symlinked store. The 0.3.1 patch lets a
  separate replacement file reconcile a stale manifest hash and reuses matching bytes.
- GitHub releases from `.upd_info` and Electron GitHub metadata, with a size/digest
  gate and separate checks for the asset location and application identity.
- Passive metadata extraction, safer file ownership and rollback on ordinary errors.
- GUI update confirmation, explicit install review and isolated desktop testing.
- GitHub Actions verification/build workflow and updated user/contributor documentation.

## Next priorities (proposals)

| Order | Work | Acceptance criterion |
| --- | --- | --- |
| P0 | Durable recovery journal | Kill a test process at each integration write boundary; restart can detect the exact unfinished transaction and recover without dropping either binary. |
| P0 | External update reconciliation | Detect rename and same-path changes, present all candidates with metadata/digests and require explicit selection; cover ambiguous candidates and mismatched publishers. |
| P0 | Supported Linux install channel | Provide a distro-compatible package with a desktop launcher and documented requirements; verify on fresh Ubuntu and Fedora machines. |
| P1 | Import and inventory workflow | Show unmanaged files and broken entries in the GUI with direct actions. Support safe onboarding from existing managers, without claiming their launchers. |
| P1 | Update source controls | Support an explicitly configured trusted feed, stable/pre-release selection, and checksum metadata for additional publishers. Reject ambiguous assets. |
| P1 | Safe data cleanup and rollback | Add individual data-directory selection and per-item restore with the original destination recorded. Never guess ownership from name alone. |
| P1 | Compatibility and polish | Test real applications with different runtimes, desktop actions, icon formats, locales and GTK versions; improve keyboard navigation and narrow-window layout. |
| P2 | Batch workflows | Preview updates across all managed apps, apply selected verified releases, and show per-app outcomes. Avoid background mutations until recovery is reliable. |

## Distribution and feedback

Start with users who regularly run AppImages directly from Downloads or their
home store and have broken launchers after self-updates. A short reproduction
and recovery demo is more useful to that audience than a generic feature list.
Improve the first-install path, then ask early users to report actual apps and
failure modes. Track successful integrations/recoveries, time to first launch
and support requests before investing in additional features. GitHub stars
are a discovery signal, not a count of active users.

No automatic update service, ecosystem-wide package catalog, flatpak build or
crash-proof transaction guarantee is part of the 0.3.x delivery.
