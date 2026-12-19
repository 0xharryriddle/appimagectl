#!/usr/bin/env python3
"""Capture the actual GTK application using the isolated demo environment.

Run inside an Xvfb/DBus session. No core operations or inspection results are
stubbed. The local update preview uses the real replacement worker.
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("demo", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--exercise", action="store_true", help="also test dialog confirmation")
    args = parser.parse_args()
    root = args.demo.resolve(strict=True)
    if not (root / "data/appimagectl/apps/notesync.json").is_file():
        parser.error("first build a new demo with make_demo_env.py")
    if not os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        parser.error("use a private Xvfb display, not the desktop session")
    runtime = root / "runtime"
    runtime.mkdir(mode=0o700, exist_ok=True)
    os.environ.pop("XDG_CURRENT_DESKTOP", None)
    os.environ.update(
        {
            "HOME": str(root),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "APPIMAGECTL_STORE": str(root / "Applications"),
            "XDG_RUNTIME_DIR": str(runtime),
            "GTK_A11Y": "none",
            "GTK_USE_PORTAL": "0",
            "GDK_DISABLE": "gl,vulkan",
            "GIO_USE_VFS": "local",
            "GSETTINGS_BACKEND": "memory",
            "GDK_BACKEND": "x11",
            "GSK_RENDERER": "cairo",
            "GTK_THEME": "Adwaita",
        }
    )

    import gi
    from PIL import Image

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("GdkX11", "4.0")
    from gi.repository import Adw, GdkX11, GLib, Gtk  # type: ignore[attr-defined]

    from appimagectl.gui.app import AppImageCtlApp, InstallDialog

    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    app = AppImageCtlApp()

    def until(predicate, seconds: float = 12):
        end = time.monotonic() + seconds
        context = GLib.MainContext.default()
        while time.monotonic() < end:
            # A continuously animated widget must not starve the deadline.
            for _ in range(64):
                if not context.pending():
                    break
                context.iteration(False)
            if predicate():
                return
            time.sleep(0.02)
        raise RuntimeError("GTK state did not become ready")

    def settle():
        start = time.monotonic()
        until(lambda: time.monotonic() - start > 0.20)

    def capture(widget: Gtk.Window, filename: str):
        until(lambda: widget.get_mapped() and widget.get_width() > 0)
        settle()
        surface = widget.get_surface()
        xid = GdkX11.X11Surface.get_xid(surface)
        # XWD captures this actual client window, excluding the operator's desktop.
        frame = subprocess.check_output(["xwd", "-silent", "-id", str(xid)])
        png = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "image2pipe",
                "-c:v",
                "xwd",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-c:v",
                "png",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            input=frame,
            capture_output=True,
            check=True,
        ).stdout
        image = Image.open(io.BytesIO(png)).convert("RGB")
        assert image.width >= 300 and image.height >= 200
        image.save(out / filename)
        print(f"{filename}: {image.width}x{image.height}", flush=True)

    def message_dialog(win, heading):
        windows = Gtk.Window.list_toplevels()
        return next(
            (
                w
                for w in windows
                if isinstance(w, Adw.MessageDialog)
                and w.get_transient_for() == win
                and w.get_heading() == heading
                and w.get_mapped()
            ),
            None,
        )

    def wait_dialog(win, heading):
        until(lambda: message_dialog(win, heading) is not None)
        return message_dialog(win, heading)

    def select(win, aid):
        index = next(i for i, entry in enumerate(win.rows) if entry["app_id"] == aid)
        win.listbox.select_row(win.listbox.get_row_at_index(index))
        assert win.detail.app_entry["app_id"] == aid

    def collect():
        try:
            win = app.props.active_window
            assert win is not None
            win.set_default_size(1120, 850)
            Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
            select(win, "timeline")
            capture(win, "appimagectl-main.png")

            # Install inspection uses the real passive metadata parser on a small container.
            dialog = InstallDialog(win, root / "Downloads/Orbit-2.4.0.AppImage")
            dialog.present()
            until(lambda: dialog.info is not None and dialog.btn_install.get_sensitive())
            capture(dialog, "appimagectl-install.png")
            dialog.close()

            select(win, "notesync")
            assert not win.detail.app_entry["healthy"]
            capture(win, "appimagectl-recovery.png")
            path = root / "Applications/Notesync-1.9.0.AppImage"
            win.detail._on_replace_with_path(path)
            confirmation = wait_dialog(win, "Update notesync?")
            capture(confirmation, "appimagectl-update.png")
            confirmation.response("cancel")
            until(lambda: not confirmation.get_mapped())
            if args.exercise:
                assert not win.detail.app_entry["healthy"]
                win.detail._on_replace_with_path(path)
                confirmation = wait_dialog(win, "Update notesync?")
                confirmation.response("update")
                until(lambda: not win.busy and win.detail.app_entry["healthy"])
                assert win.detail.app_entry["version"] == "1.9.0"
                assert win.detail.app_entry["app_id"] == "notesync"
                from appimagectl.maintenance import op_verify

                assert op_verify("notesync")["ok"]
                print("GTK update preview/cancel/confirm and integrity: PASS", flush=True)
                win.detail._on_uninstall(None)
                confirmation = wait_dialog(win, "Uninstall Notesync?")
                confirmation.response("cancel")
                until(lambda: not confirmation.get_mapped())
                assert path.is_file()

                dialog = InstallDialog(win, root / "Downloads/Orbit-2.4.0.AppImage")
                dialog.present()
                until(lambda: dialog.info is not None and dialog.btn_install.get_sensitive())
                dialog.btn_install.emit("clicked")
                confirmation = wait_dialog(dialog, "Install AppImage?")
                confirmation.response("install")
                until(lambda: not win.busy and any(r["app_id"] == "orbit" for r in win.rows))
                assert op_verify("orbit")["ok"]
                print("GTK install preview/confirm and integrity: PASS", flush=True)
        except Exception as exc:
            import traceback

            traceback.print_exc()
            failures.append(str(exc))
        finally:
            app.quit()
        return GLib.SOURCE_REMOVE

    failures: list[str] = []
    app.connect("activate", lambda *_: GLib.idle_add(collect))
    status = app.run([])
    return 1 if failures else status


if __name__ == "__main__":
    sys.exit(main())
