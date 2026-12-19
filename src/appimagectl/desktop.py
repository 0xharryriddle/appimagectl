"""Desktop-entry and icon-cache integration.

Two rules govern this module:

1. We only ever write .desktop files that carry our managed marker.
2. We only ever delete .desktop files that carry our managed marker.

Rule 2 is what makes uninstall safe on a machine where launchers also come from
apt, flatpak, and the user's own hand.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from .appimage import AppImageInfo
from .fileops import atomic_bytes
from .paths import (
    APP_ID_KEY,
    APPLICATIONS_DIR,
    ICONS_DIR,
    MANAGED_KEY,
    MANAGED_VALUE,
    SHA_KEY,
    VERSION_KEY,
    validate_app_id,
)

_FIELD_CODE_RE = re.compile(r"%[fFuUdDnNickvm]")
_EXEC_HEAD = re.compile(r'\s*("(?:[^"\\]|\\.)*"|[^\s"\']+)(?=\s|$)')


def desktop_path_for(app_id: str) -> Path:
    return APPLICATIONS_DIR / f"{validate_app_id(app_id)}.desktop"


def _entry_bounds(lines: list[str]) -> tuple[int, int]:
    """Locate the single main group; actions never establish ownership."""
    starts = [i for i, line in enumerate(lines) if line.strip() == "[Desktop Entry]"]
    if len(starts) != 1:
        raise ValueError("desktop entry must contain exactly one [Desktop Entry] group")
    start = starts[0] + 1
    end = next(
        (i for i in range(start, len(lines)) if lines[i].strip().startswith("[")),
        len(lines),
    )
    return start, end


def is_managed(desktop_file: Path) -> bool:
    """True only when the main group unambiguously declares our marker."""
    return (
        not desktop_file.is_symlink()
        and read_desktop_key(desktop_file, MANAGED_KEY) == MANAGED_VALUE
    )


def read_desktop_key(desktop_file: Path, key: str) -> str | None:
    """Read one unambiguous main-group key, never a Desktop Action key."""
    try:
        lines = desktop_file.read_text(encoding="utf-8").splitlines()
        start, end = _entry_bounds(lines)
    except (OSError, UnicodeError, ValueError):
        return None
    values = [
        line.split("=", 1)[1].strip()
        for line in lines[start:end]
        if "=" in line and line.split("=", 1)[0].strip() == key
    ]
    return values[0] if len(values) == 1 else None


def _unescape_desktop_string(value: str) -> str:
    escapes = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}
    return re.sub(r"\\([sntr\\])", lambda m: escapes[m[1]], value)


def _exec_tokens(raw: str) -> list[str]:
    # In POSIX double quotes, shlex keeps backslashes before $ and `, while
    # the desktop Exec grammar removes them. Record those escapes before
    # tokenization so literal backslashes are not decoded twice.
    value = _unescape_desktop_string(raw)
    markers = ("\x00$", "\x00`")
    if "\x00" in value:
        raise ValueError("NUL in launcher Exec=")
    out = re.sub(r'\\([\\"$`])', lambda m: "\x00" + m[1] if m[1] in "$`" else m[0], value)
    return [token.replace(markers[0], "$").replace(markers[1], "`") for token in shlex.split(out)]


def launcher_binary(desktop_file: Path) -> Path | None:
    raw = read_desktop_key(desktop_file, "Exec")
    if not raw:
        return None
    try:
        tokens = _exec_tokens(raw)
        if not tokens or "%" in tokens[0].replace("%%", ""):
            return None
        actual = Path(tokens[0].replace("%%", "%"))
        return actual.resolve() if actual.is_absolute() else None
    except (ValueError, RuntimeError, OSError):
        return None


def launcher_matches(desktop_file: Path, manifest, *, check_sha: bool = True) -> bool:
    """Check the main Exec and provenance, including old launches without display access."""
    if not is_managed(desktop_file):
        return False
    try:
        if launcher_binary(desktop_file) != Path(manifest.appimage_path).resolve():
            return False
    except (OSError, RuntimeError):
        return False
    return read_desktop_key(desktop_file, APP_ID_KEY) == manifest.app_id and (
        not check_sha or read_desktop_key(desktop_file, SHA_KEY) == manifest.sha256
    )


def exec_args(raw: str) -> list[str]:
    return [
        token.replace("%%", "%")
        for token in _exec_tokens(raw)[1:]
        if not _FIELD_CODE_RE.fullmatch(token)
    ]


def _single_line(value: str, field: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{field} contains a newline or NUL byte")
    return value


def quote_exec_arg(arg: str) -> str:
    """Quote a literal argument through both desktop-string and Exec escaping layers."""
    _single_line(arg, "Exec argument")
    escaped = (
        arg.replace("%", "%%")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return '"' + escaped.replace("\\", "\\\\") + '"'


def format_exec(binary: Path | str, args: list[str]) -> str:
    return " ".join([quote_exec_arg(str(binary)), *(quote_exec_arg(a) for a in args), "%U"])


def with_provenance(text: str, app_id: str, sha: str) -> str:
    """Replace only our main-group keys, preserving all other launcher text."""
    validate_app_id(app_id)
    lines = text.splitlines(keepends=True)
    start, end = _entry_bounds(lines)
    keys = (MANAGED_KEY, APP_ID_KEY, SHA_KEY)
    main = [line for line in lines[start:end] if line.split("=", 1)[0].strip() not in keys]
    newline = "\r\n" if "\r\n" in text else "\n"
    if not lines[start - 1].endswith(("\n", "\r")):
        lines[start - 1] += newline
    if main and not main[-1].endswith(("\n", "\r")):
        main[-1] += newline
    main += [
        f"{MANAGED_KEY}={MANAGED_VALUE}{newline}",
        f"{APP_ID_KEY}={app_id}{newline}",
        f"{SHA_KEY}={sha}{newline}",
    ]
    return "".join(lines[:start] + main + lines[end:])


def _tryexec_matches(value: str, previous: Path) -> bool:
    try:
        path = Path(_unescape_desktop_string(value.strip()))
        if not path.is_absolute():
            found = shutil.which(str(path))
            if found is None:
                return False
            path = Path(found)
        return path.resolve() == previous
    except (OSError, RuntimeError, ValueError):
        return False


def update_managed_desktop(
    text: str,
    app_id: str,
    binary: Path,
    sha: str,
    version: str | None = None,
    *,
    previous_binary: Path,
) -> str:
    """Refresh Exec, a matching TryExec, and provenance in the main group.

    Preserve Exec arguments, unrelated fields and all action groups.
    """
    validate_app_id(app_id)
    lines = text.splitlines(keepends=True)
    start, end = _entry_bounds(lines)
    keys = (MANAGED_KEY, APP_ID_KEY, SHA_KEY, VERSION_KEY)
    exec_indexes = [
        i
        for i in range(start, end)
        if "=" in lines[i] and lines[i].split("=", 1)[0].strip() == "Exec"
    ]
    if len(exec_indexes) != 1:
        raise ValueError("desktop entry must contain exactly one main-group Exec=")
    exec_index = exec_indexes[0]

    main: list[str] = []
    for i in range(start, end):
        line = lines[i]
        if i == exec_index:
            raw = line.split("=", 1)[1].strip()
            head = _EXEC_HEAD.match(raw)
            if head is None:
                raise ValueError("invalid main-group Exec=")
            tail = raw[head.end() :]
            newline = "\r\n" if line.endswith("\r\n") else "\n"
            if not line.endswith(("\n", "\r")):
                newline = ""
            main.append(f"Exec={quote_exec_arg(str(binary))}{tail}{newline}")
            continue
        key, _, value = line.partition("=")
        if key.strip() in keys:
            continue
        if key.strip() == "TryExec" and _tryexec_matches(value, previous_binary):
            # TryExec is a desktop string, not an Exec command line.
            path = _single_line(str(binary), "TryExec").replace("\\", "\\\\")
            newline = "\r\n" if line.endswith("\r\n") else "\n"
            line = f"TryExec={path}{newline}"
        main.append(line)

    newline = "\r\n" if "\r\n" in text else "\n"
    if not lines[start - 1].endswith(("\n", "\r")):
        lines[start - 1] += newline
    if main and not main[-1].endswith(("\n", "\r")):
        main[-1] += newline
    main += [
        f"{MANAGED_KEY}={MANAGED_VALUE}{newline}",
        f"{APP_ID_KEY}={app_id}{newline}",
        f"{SHA_KEY}={sha}{newline}",
    ]
    if version:
        main.append(f"{VERSION_KEY}={_single_line(version, 'Version')}{newline}")
    return "".join(lines[:start] + main + lines[end:])


def render_desktop(
    info: AppImageInfo,
    app_id: str,
    target_binary: Path,
    *,
    extra_args: str = "",
) -> str:
    """Build the .desktop text for an installed AppImage.

    The internal Exec= line reads `AppRun ...` which is only meaningful inside
    the mounted AppDir, so it is discarded and rebuilt against the absolute
    installed path.
    """
    validate_app_id(app_id)
    name = info.desktop.name or info.path.stem
    comment = info.desktop.comment or f"{name} (AppImage)"
    categories = info.desktop.categories or "Utility;"
    if not categories.endswith(";"):
        categories += ";"
    name = _single_line(name, "Name")
    comment = _single_line(comment, "Comment")
    categories = _single_line(categories, "Categories")
    version = _single_line(info.desktop.version, "Version") if info.desktop.version else None
    wm_class = (
        _single_line(info.desktop.startup_wm_class, "StartupWMClass")
        if info.desktop.startup_wm_class
        else None
    )

    try:
        args = shlex.split(extra_args) if extra_args.strip() else []
    except ValueError as exc:
        raise ValueError(f"invalid Exec arguments: {exc}") from exc
    exec_line = format_exec(target_binary, args)

    lines = [
        "[Desktop Entry]",
        f"Name={name}",
        f"Comment={comment}",
        f"Exec={exec_line}",
        "Terminal=false",
        "Type=Application",
        f"Icon={app_id}",
        f"Categories={categories}",
    ]
    if info.desktop.mime_types:
        mime_types = ";".join(_single_line(m, "MimeType") for m in info.desktop.mime_types)
        lines.append(f"MimeType={mime_types};")
    if wm_class:
        lines.append(f"StartupWMClass={wm_class}")
    # Provenance keys: these are what make uninstall safe and `list` honest.
    lines.append(f"{MANAGED_KEY}={MANAGED_VALUE}")
    lines.append(f"{APP_ID_KEY}={app_id}")
    if info.sha256:
        lines.append(f"{SHA_KEY}={info.sha256}")
    if version:
        lines.append(f"{VERSION_KEY}={version}")
    return "\n".join(lines) + "\n"


def icon_targets(icons: dict[int, Path], app_id: str) -> dict[Path, Path]:
    """Map final theme paths to extracted files; the unsized PNG goes in 256x256."""
    validate_app_id(app_id)
    out: dict[Path, Path] = {}
    for size, source in sorted(icons.items()):
        size = size or 256
        out[ICONS_DIR / f"{size}x{size}" / "apps" / f"{app_id}.png"] = source
    return out


def install_icons(icons: dict[int, Path], app_id: str) -> list[Path]:
    targets = icon_targets(icons, app_id)
    for target, source in targets.items():
        atomic_bytes(target, source.read_bytes(), 0o644)
    return list(targets)


def write_desktop(text: str, app_id: str) -> Path:
    target = desktop_path_for(app_id)
    atomic_bytes(target, text.encode("utf-8"), 0o644)
    return target


def validate_desktop(desktop_file: Path) -> tuple[bool, str]:
    """Run desktop-file-validate when available.

    Hints are not failures: a multi-category hint does not stop an app from
    launching, so only errors/warnings gate the install.
    """
    exe = shutil.which("desktop-file-validate")
    if not exe:
        return True, "desktop-file-validate not installed; skipped"
    env = {**os.environ, "LC_ALL": "C"}
    try:
        proc = subprocess.run(
            [exe, str(desktop_file)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"desktop-file-validate failed to run: {exc}"
    out = (proc.stdout + proc.stderr).strip()
    if proc.returncode == 0 and not out:
        return True, "valid"
    hard = [ln for ln in out.splitlines() if ": hint:" not in ln]
    return (not hard and proc.returncode == 0), out or "unknown validator output"


def refresh_caches() -> list[str]:
    """Update desktop and icon caches. Returns human-readable notes."""
    notes: list[str] = []
    env = {**os.environ, "LC_ALL": "C"}
    if exe := shutil.which("update-desktop-database"):
        try:
            proc = subprocess.run(
                [exe, str(APPLICATIONS_DIR)],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
                env=env,
            )
            notes.append(
                "update-desktop-database: ok"
                if proc.returncode == 0
                else f"update-desktop-database failed: {proc.stderr.strip()}"
            )
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"update-desktop-database failed: {exc}")
    if exe := shutil.which("gtk-update-icon-cache"):
        try:
            proc = subprocess.run(
                [exe, "-f", "-t", str(ICONS_DIR)],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
                env=env,
            )
            # A theme dir with no index.theme is a normal, harmless failure here.
            notes.append(
                "gtk-update-icon-cache: ok"
                if proc.returncode == 0
                else "gtk-update-icon-cache: skipped (no index.theme)"
            )
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"gtk-update-icon-cache failed: {exc}")
    return notes


def registered_in_shell(app_id: str) -> bool | None:
    """Ask GIO whether the desktop entry is visible to the shell.

    Returns None when PyGObject is unavailable - unknown, not false.
    """
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio  # type: ignore[attr-defined]
    except (ImportError, ValueError):
        return None
    wanted = f"{validate_app_id(app_id)}.desktop"
    return any(a.get_id() == wanted for a in Gio.AppInfo.get_all())
