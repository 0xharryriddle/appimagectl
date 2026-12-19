# Security policy

Report suspected vulnerabilities privately through [GitHub security advisories](https://github.com/0xharryriddle/appimagectl/security/advisories/new).
Include the affected version, minimal reproduction, expected behavior,
actual filesystem changes, and whether CLI or GUI is affected. Do not attach
personal files, credentials or a real home-directory inventory. If private
reporting is not available, open a minimal issue requesting a private contact
without disclosing exploit details.

## Supported releases

The 0.3.x line receives fixes. Older versions should be upgraded; their
embedded-update parsing and replacement guards are less complete.

## Threat model

AppImageCtl runs with the current user's permissions. The manager treats
AppImage metadata, names, manifest paths and release responses as input
boundaries. Its mutation paths check launcher ownership, binary identity and
file destinations before updating user-local desktop integration.

- Install and update refuse foreign launchers. Explicit `adopt` can claim a
  manual launcher, or restore a lost marker only after checking its recorded
  executable and hash.
- Type-2 payload inspection uses system readers instead of invoking the
  AppImage runtime. This reduces the executable-input exposure but does not
  sandbox the system extraction tools or establish the publisher's trust.
- Repository downloads require a matching GitHub asset size and SHA-256.
  Publisher-controlled release metadata is not an independent signature.
- Binaries are moved to recoverable trash before replacement or uninstall;
  the only operation that permanently deletes retained trash contents is
  `trash empty --yes`.
- A writer lock coordinates AppImageCtl processes. Rollback handles ordinary
  exceptions, not arbitrary process death and power loss. A malicious process
  with the same user's filesystem permissions, filesystem races outside this
  lock, and a malicious AppImage that the user chooses to launch are outside
  the isolation guarantee.

Use trusted publishers. Keep backups of app data; cleaning user directories
is based on name matching and needs explicit review. See the [architecture](docs/architecture.md)
and [user guide](docs/usage.md) for the current limitations.
