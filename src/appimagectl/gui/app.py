"""GTK4 + libadwaita front end for appimagectl.

Layout is a two-pane split: the left list is the inventory, the right pane is
the evidence for the selected row. Every value shown comes from core; the GUI
computes nothing on its own, so what you read here is what the CLI reports.

Long operations (inspect, install, uninstall) run on worker threads and post
results back with GLib.idle_add, because they hash and extract from ~180 MB
files and would otherwise freeze the frame.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk  # type: ignore[attr-defined]  # noqa: E402

from .. import __version__  # noqa: E402
from ..core import (  # noqa: E402
    OperationError,
    op_adopt,
    op_doctor,
    op_inspect,
    op_install,
    op_list,
    op_replace,
    op_run,
    op_uninstall,
)
from ..maintenance import op_clean, op_trash_list, op_verify  # noqa: E402
from ..updates import op_update  # noqa: E402

APP_ID = "io.github.appimagectl.appimagectl"


def _row(group: Adw.PreferencesGroup, title: str, value: str | None) -> None:
    """One label/value line. Values are selectable because the whole point is
    copying a hash or a path out of here."""
    row = Adw.ActionRow(title=title, subtitle=value or "—", use_markup=False)
    row.set_subtitle_selectable(True)
    row.add_css_class("property")
    group.add(row)


class DetailPane(Gtk.Box):
    """Right-hand pane: evidence for one app, plus its actions."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.app_entry: dict | None = None

        self.scroller = Gtk.ScrolledWindow(vexpand=True)
        self.content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=18,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        self.scroller.set_child(self.content)
        self.append(self.scroller)
        self.show_placeholder()

    def _clear(self) -> None:
        while child := self.content.get_first_child():
            self.content.remove(child)

    def show_placeholder(self, text: str = "Select an app") -> None:
        self.app_entry = None
        self._clear()
        status = Adw.StatusPage(
            title=text,
            icon_name="application-x-executable-symbolic",
            description="Use Install to integrate a downloaded AppImage.",
        )
        status.set_vexpand(True)
        self.content.append(status)

    def show_app(self, entry: dict) -> None:
        """Render a row from `op_list`."""
        self.app_entry = entry
        self._clear()
        self.scroller.get_vadjustment().set_value(0)

        header = Adw.PreferencesGroup(title=entry["name"], description=entry["app_id"])
        _row(header, "Version", entry.get("version"))
        _row(header, "Binary", entry["binary"])
        self.content.append(header)

        state = Adw.PreferencesGroup(title="Integration")
        missing = entry["missing_files"]
        files_status = "\n".join(missing) if missing else "All recorded files present"
        _row(state, "Files on disk", files_status)
        managed = entry.get("desktop_managed")
        _row(
            state,
            "Launcher ownership",
            "managed by appimagectl" if managed else "NOT managed - will not be removed",
        )
        reg = entry.get("registered_in_shell")
        _row(
            state,
            "Visible to shell",
            "yes" if reg else ("unknown" if reg is None else "no"),
        )
        if managed and not entry.get("launcher_matches", True):
            _row(state, "Launcher provenance", "Does not match the recorded installation")
        source = entry.get("update_source") or {}
        feed = (
            f"{source['owner']}/{source['repo']}"
            if source.get("provider") == "github" and "owner" in source and "repo" in source
            else None
        )
        _row(
            state,
            "Update source",
            feed
            or entry.get("update_information")
            or "Not recorded · a trusted local file can be used",
        )
        self.content.append(state)

        actions = Adw.PreferencesGroup(title="Actions")
        upd = Adw.ActionRow(title="Update", subtitle="Preview a release or reconcile a local file")
        for label, callback in (("From file…", self._on_replace), ("Check", self._on_check_update)):
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.connect("clicked", callback)
            upd.add_suffix(button)
        actions.add(upd)

        launch = Adw.ActionRow(title="Launch", subtitle="Start the app detached")
        btn_launch = Gtk.Button(label="Launch", valign=Gtk.Align.CENTER)
        btn_launch.connect("clicked", self._on_launch)
        btn_launch.set_sensitive(bool(entry.get("healthy")))
        launch.add_suffix(btn_launch)
        actions.add(launch)

        verify = Adw.ActionRow(
            title="Verify",
            subtitle="Re-hash the binary and check every installed file",
        )
        btn_verify = Gtk.Button(label="Verify", valign=Gtk.Align.CENTER)
        btn_verify.connect("clicked", self._on_verify)
        verify.add_suffix(btn_verify)
        actions.add(verify)

        clean = Adw.ActionRow(
            title="Clean user data",
            subtitle="Move config/cache/data/dotdirs to trash",
        )
        btn_clean = Gtk.Button(label="Clean", valign=Gtk.Align.CENTER)
        btn_clean.add_css_class("destructive-action")
        btn_clean.connect("clicked", self._on_clean)
        clean.add_suffix(btn_clean)
        actions.add(clean)

        if managed is False:
            repair = Adw.ActionRow(
                title="Repair launcher",
                subtitle="Verify the recorded binary and restore launcher ownership",
            )
            btn_repair = Gtk.Button(label="Repair", valign=Gtk.Align.CENTER)
            btn_repair.connect("clicked", self._on_repair)
            repair.add_suffix(btn_repair)
            actions.add(repair)

        rm = Adw.ActionRow(
            title="Uninstall",
            subtitle="Delete launcher and icons; move the binary to trash",
        )
        btn_rm = Gtk.Button(label="Uninstall", valign=Gtk.Align.CENTER)
        btn_rm.add_css_class("destructive-action")
        btn_rm.connect("clicked", self._on_uninstall)
        btn_rm.set_sensitive(bool(managed) or not Path(entry["desktop_file"]).exists())
        rm.add_suffix(btn_rm)
        actions.add(rm)

        self.content.append(actions)
        evidence = Adw.PreferencesGroup(title="Provenance")
        _row(evidence, "Desktop entry", entry["desktop_file"])
        _row(evidence, "Recorded SHA-256", entry.get("sha256"))
        _row(evidence, "Integrated at", entry.get("installed_at"))
        self.content.append(evidence)

    def _on_launch(self, _btn: Gtk.Button) -> None:
        assert self.app_entry
        aid = self.app_entry["app_id"]
        self.window.run_work(
            f"Launching {aid}",
            lambda: op_run(aid),
            lambda res: self.window.toast(f"Launched {aid} (PID {res['pid']})"),
        )

    def _on_verify(self, _btn: Gtk.Button) -> None:
        assert self.app_entry
        aid = self.app_entry["app_id"]

        def show(result: dict) -> None:
            failed = [c["check"] for c in result["checks"] if c["ok"] is False]
            unknown = [c["check"] for c in result["checks"] if c["ok"] is None]
            text = f"{aid}: " + (", ".join(failed) if failed else "integrity checks passed")
            if unknown:
                text += f" · unknown: {', '.join(unknown)}"
            self.window.toast(text)

        self.window.run_work(f"Verifying {aid}", lambda: op_verify(aid), show)

    def _on_check_update(self, _btn: Gtk.Button) -> None:
        assert self.app_entry
        aid = self.app_entry["app_id"]

        def show(preview):
            if preview.get("dry_run"):
                self._show_update_plan(aid, preview, source=None)
            else:
                reason = preview.get("reason") or (
                    "No newer release" if preview.get("comparable") else "Cannot compare versions"
                )
                self.window.toast(f"{aid}: {reason}")

        self.window.run_work(
            f"Checking releases for {aid}", lambda: op_update(aid, dry_run=True), show
        )

    def _on_replace(self, _btn: Gtk.Button) -> None:
        self.window.choose_appimage("Choose a replacement AppImage", self._on_replace_with_path)

    def _on_replace_with_path(self, path: Path) -> None:
        assert self.app_entry
        aid = self.app_entry["app_id"]
        self.window.run_work(
            f"Inspecting replacement for {aid}",
            lambda: op_replace(aid, path, dry_run=True),
            lambda preview: self._show_update_plan(aid, preview, source=path),
        )

    def _show_update_plan(self, aid: str, preview: dict, *, source: Path | None) -> None:
        plan = preview["plan"]
        if source is None:
            versions = f"{preview['current_version']} → {preview['latest_version']}"
            changes = [
                f"Release: {preview['asset_name']} ({preview['asset_size_human']})",
                f"Install at: {plan['replace']}",
                "Verify against GitHub asset SHA-256.",
            ]
        else:
            versions = f"{plan['from_version'] or 'unknown'} → {plan['to_version'] or 'unknown'}"
            changes = [
                f"File: {source.name}",
                f"Install at: {plan['copy']['to']}",
                "Only continue if you trust this file’s publisher.",
                f"SHA-256: {preview['app']['sha256']}",
            ]
        if plan["trash_old"]:
            changes.append(f"Previous binary → {plan['trash_old']}")
        else:
            changes.append("No previous binary will be moved.")
        changes.extend([f"Launcher: {plan['desktop_file']}", f"Manifest: {plan['manifest']}"])
        changes.extend(f"Icon: {path}" for path in plan["icons"])
        changes.extend(f"Remove old icon: {path}" for path in plan.get("remove_icons", []))
        dialog = Adw.MessageDialog(
            transient_for=self.window,
            modal=True,
            default_width=510,
            heading=f"Update {aid}?",
            body="\n".join([versions, *changes]),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("update", "Update")
        dialog.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def update(message, response):
            message.destroy()
            if response != "update":
                return

            def apply():
                if source is None:
                    return op_update(aid, approval=preview)
                return op_replace(
                    aid,
                    source,
                    expected_sha=preview["app"]["sha256"],
                    expected_plan=plan,
                    prior_sha256=preview["prior_sha256"],
                )

            def done(res):
                version = res["to_version"] or "the selected file"
                self.window.finish_operation(f"{aid} updated to {version}")

            self.window.run_work(f"Updating {aid}", apply, done)

        dialog.connect("response", update)
        dialog.present()

    def _on_clean(self, _btn: Gtk.Button) -> None:
        assert self.app_entry
        aid, name = self.app_entry["app_id"], self.app_entry["name"]

        def show(preview):
            if not preview["plan"]:
                self.window.toast(f"No user data for {aid}")
                return
            lines = [f"{e['path']} → {e['to']}" for e in preview["plan"]]
            if preview["running_pids"]:
                lines.append("The app may still be running. Close it before proceeding.")
            dialog = Adw.MessageDialog(
                transient_for=self.window,
                modal=True,
                heading=f"Clean data for {name}?",
                body="\n".join(lines),
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("clean", "Move to trash")
            dialog.set_response_appearance("clean", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def confirm(message, response):
                message.destroy()
                if response == "clean":
                    self.window.run_work(
                        f"Cleaning {aid}",
                        lambda: op_clean(aid, yes=True, expected_plan=preview["plan"]),
                        lambda res: self.window.finish_operation(
                            f"Moved {len(res['moved_to_trash'])} location(s) to trash"
                        ),
                    )

            dialog.connect("response", confirm)
            dialog.present()

        self.window.run_work(f"Finding data for {aid}", lambda: op_clean(aid), show)

    def _on_repair(self, _btn: Gtk.Button) -> None:
        assert self.app_entry
        app_id = self.app_entry["app_id"]
        binary = self.app_entry["binary"]
        name = self.app_entry["name"]
        self.window.begin_operation(f"Checking launcher recovery for {app_id}")

        def work() -> None:
            try:
                preview = op_adopt(app_id, binary=binary, dry_run=True)
            except OperationError as exc:
                GLib.idle_add(self.window.finish_operation, str(exc))
                return
            GLib.idle_add(self._show_repair_plan, app_id, binary, name, preview["plan"])

        threading.Thread(target=work, daemon=True).start()

    def _show_repair_plan(self, app_id: str, binary: str, name: str, plan: dict) -> bool:
        self.window.finish_operation(f"Launcher recovery checks passed for {app_id}")
        body = [
            f"Launcher to repair:\n  {plan['desktop_file']}",
            f"Verified binary (not moved):\n  {plan['binary']}",
            "Main Desktop Entry keys to restore:",
        ]
        body += [f"  {key}" for key in plan["add_keys"]]
        body.append("\nThe existing manifest and other launcher fields remain unchanged.")
        dialog = Adw.MessageDialog(
            transient_for=self.window,
            heading=f"Repair launcher for {name}?",
            body="\n".join(body),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("repair", "Repair")
        dialog.set_response_appearance("repair", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_repair_response, app_id, binary)
        dialog.present()
        return False

    def _on_repair_response(
        self,
        dialog: Adw.MessageDialog,
        response: str,
        app_id: str,
        binary: str,
    ) -> None:
        dialog.close()
        if response != "repair":
            return

        def work() -> None:
            try:
                op_adopt(app_id, binary=binary)
                msg = f"Repaired launcher for {app_id}"
            except OperationError as exc:
                msg = str(exc)
            GLib.idle_add(self.window.finish_operation, msg)

        self.window.begin_operation(f"Repairing launcher for {app_id}")
        threading.Thread(target=work, daemon=True).start()

    def _on_uninstall(self, _btn: Gtk.Button) -> None:
        assert self.app_entry
        aid, name = self.app_entry["app_id"], self.app_entry["name"]

        def show(preview):
            plan = preview["plan"]
            lines = ["Remove desktop integration:", *plan["delete"], plan["manifest"]]
            target = plan["trash"]["to"]
            lines.append(f"Binary → {target}" if target else "Binary is already absent.")
            dialog = Adw.MessageDialog(
                transient_for=self.window,
                modal=True,
                heading=f"Uninstall {name}?",
                body="\n".join(lines),
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("remove", "Uninstall")
            dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def confirm(message, response):
                message.destroy()
                if response == "remove":
                    self.window.run_work(
                        f"Uninstalling {aid}",
                        lambda: op_uninstall(aid, expected_plan=plan),
                        lambda _result: self.window.finish_operation(f"Uninstalled {aid}"),
                    )

            dialog.connect("response", confirm)
            dialog.present()

        self.window.run_work(
            f"Preparing to uninstall {aid}", lambda: op_uninstall(aid, dry_run=True), show
        )


class InstallDialog(Adw.Window):
    """Inspect the file, preview the paths, then confirm integration."""

    def __init__(self, parent: MainWindow, path: Path) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title="Install AppImage",
            default_width=620,
            default_height=760,
        )
        self.parent_window = parent
        self.path = path
        self.info: dict | None = None
        self.installing = False
        self.connect("close-request", lambda *_: self.installing)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar(show_end_title_buttons=False)
        self.btn_cancel = Gtk.Button(label="Cancel")
        self.btn_cancel.connect("clicked", lambda *_: self.close())
        self.btn_install = Gtk.Button(label="Review install")
        self.btn_install.add_css_class("suggested-action")
        self.btn_install.set_sensitive(False)
        self.btn_install.connect("clicked", self._on_install)
        header.pack_start(self.btn_cancel)
        header.pack_end(self.btn_install)
        toolbar.add_top_bar(header)

        self.body = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=18,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_child(self.body)
        toolbar.set_content(scroller)
        self.set_content(toolbar)

        self.spinner_page = Adw.StatusPage(
            title="Reading AppImage",
            description=f"Hashing and extracting metadata from {path.name}",
        )
        spinner = Gtk.Spinner(spinning=True, width_request=32, height_request=32)
        self.spinner_page.set_child(spinner)
        self.body.append(self.spinner_page)

        threading.Thread(target=self._inspect_worker, daemon=True).start()

    def _inspect_worker(self) -> None:
        try:
            res = op_inspect(self.path)
            GLib.idle_add(self._show_info, res["app"])
        except OperationError as exc:
            GLib.idle_add(self._show_error, str(exc))

    def _clear_body(self) -> None:
        while child := self.body.get_first_child():
            self.body.remove(child)

    def _show_error(self, message: str) -> None:
        self._clear_body()
        self.body.append(
            Adw.StatusPage(
                title="Cannot install",
                description=message,
                icon_name="dialog-warning-symbolic",
            )
        )

    def _show_info(self, app: dict) -> None:
        self.info = app
        self._clear_body()

        g = Adw.PreferencesGroup(title=app["name"], description=f"app id: {app['app_id']}")
        _row(g, "Source", app["path"])
        _row(g, "Size", f"{app['size_human']}  (type-{app['appimage_type']} AppImage)")
        _row(g, "SHA-256", app["sha256"])
        _row(g, "Internal version", app["internal_version"])
        if app.get("metadata_note"):
            _row(g, "Metadata", app["metadata_note"])
        self.body.append(g)

        d = Adw.PreferencesGroup(title="Declared by the AppImage")
        _row(d, "Comment", app["comment"])
        _row(d, "Categories", app["categories"])
        _row(d, "MIME handlers", ", ".join(app["mime_types"]) or None)
        _row(d, "Window class", app["startup_wm_class"])
        _row(d, "Icons in payload", str(len(app["icon_files_in_payload"])))
        _row(d, "Update source", "Declared" if app["updatable"] else "None detected")
        self.body.append(d)

        opts = Adw.PreferencesGroup(
            title="Install options",
            description="Optional launch arguments. Quote values that contain spaces.",
        )
        self.args_row = Adw.EntryRow(title="Exec arguments")
        self.args_row.set_text("")
        opts.add(self.args_row)
        self.move_row = Adw.SwitchRow(
            title="Move source to trash after install",
            subtitle=f"Keep {self.path.name} recoverable outside its current folder",
        )
        opts.add(self.move_row)
        self.body.append(opts)

        if not app["icon_files_in_payload"]:
            warn = Adw.PreferencesGroup(title="Warning")
            _row(warn, "No icons", "The launcher will show a generic icon.")
            self.body.append(warn)

        self.btn_install.set_sensitive(True)
        self._show_duplicate_hint(app)

    def _show_duplicate_hint(self, app: dict) -> None:
        existing = next((r for r in self.parent_window.rows if r["app_id"] == app["app_id"]), None)
        if existing:
            self.btn_install.set_label("Review install")
            self.btn_install.set_sensitive(False)
            hint = Adw.PreferencesGroup(title="Already integrated")
            _row(hint, "Replacement", "Select the installed app, then Update → From file…")
            self.body.prepend(hint)

    def _on_install(self, _btn: Gtk.Button) -> None:
        args, move = self.args_row.get_text().strip(), self.move_row.get_active()
        self.btn_install.set_sensitive(False)
        self.btn_cancel.set_sensitive(False)
        self.installing = True

        def ready(preview):
            self.installing = False
            self.btn_cancel.set_sensitive(True)
            self.btn_install.set_sensitive(True)
            plan = preview["plan"]
            lines = [
                f"Binary: {plan['copy']['to']}",
                f"Launcher: {plan['desktop_file']}",
                f"Manifest: {plan['manifest']}",
            ]
            lines.extend(f"Icon: {icon}" for icon in plan["icons"])
            if plan["trash_source"]:
                lines.append(f"Source → {plan['trash_source']}")
            dialog = Adw.MessageDialog(
                transient_for=self, modal=True, heading="Install AppImage?", body="\n".join(lines)
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("install", "Install")
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")
            dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)

            def response(message, choice):
                message.destroy()
                if choice != "install":
                    return
                self.installing = True
                self.btn_install.set_sensitive(False)
                self.btn_cancel.set_sensitive(False)

                def work():
                    return op_install(
                        self.path,
                        extra_args=args,
                        keep_source=not move,
                        expected_sha=preview["app"]["sha256"],
                        expected_plan=plan,
                    )

                def done(result):
                    self.installing = False
                    self.close()
                    self.parent_window.finish_operation(f"Installed {result['app']['name']}")

                self.parent_window.run_work(
                    "Installing AppImage", work, done, on_error=self._install_error
                )

            dialog.connect("response", response)
            dialog.present()

        self.parent_window.run_work(
            "Preparing install",
            lambda: op_install(self.path, extra_args=args, keep_source=not move, dry_run=True),
            ready,
            on_error=self._install_error,
        )

    def _install_error(self, error: str) -> None:
        self.installing = False
        self.btn_install.set_sensitive(True)
        self.btn_cancel.set_sensitive(True)
        dialog = Adw.MessageDialog(
            transient_for=self, modal=True, heading="Could not install", body=error
        )
        dialog.add_response("close", "Close")
        dialog.show()


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(
            application=app,
            title="AppImage Control",
            default_width=1040,
            default_height=680,
        )

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        split = Adw.NavigationSplitView()
        self.toast_overlay.set_child(split)
        self.split = split

        # ---- sidebar: inventory
        side_toolbar = Adw.ToolbarView()
        side_header = Adw.HeaderBar()
        btn_add = Gtk.Button(label="Install…", tooltip_text="Install an AppImage")
        btn_add.add_css_class("suggested-action")
        btn_add.connect("clicked", self._on_add)
        side_header.pack_start(btn_add)
        btn_refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh")
        btn_refresh.connect("clicked", lambda *_: self.reload())
        side_header.pack_end(btn_refresh)

        menu = Gio.Menu()
        menu.append("Trash", "win.trash")
        menu.append("Doctor", "win.doctor")
        menu.append("About", "win.about")
        btn_menu = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        side_header.pack_end(btn_menu)
        side_toolbar.add_top_bar(side_header)

        self.busy = False
        self.connect("close-request", self._on_close_request)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("navigation-sidebar")
        self.listbox.connect("row-selected", self._on_row_selected)
        side_scroller = Gtk.ScrolledWindow(vexpand=True)
        side_scroller.set_child(self.listbox)
        side_toolbar.set_content(side_scroller)

        self.status_label = Gtk.Label(
            label="", xalign=0.0, margin_start=12, margin_end=12, margin_top=6, margin_bottom=6
        )
        self.status_label.add_css_class("dim-label")
        self.status_label.add_css_class("caption")
        side_toolbar.add_bottom_bar(self.status_label)

        split.set_sidebar(Adw.NavigationPage(title="Installed", child=side_toolbar))

        # ---- content: detail
        content_toolbar = Adw.ToolbarView()
        content_toolbar.add_top_bar(Adw.HeaderBar())
        self.detail = DetailPane(self)
        content_toolbar.set_content(self.detail)
        split.set_content(Adw.NavigationPage(title="Details", child=content_toolbar))

        for name, cb in (
            ("doctor", self._on_doctor),
            ("trash", self._on_trash),
            ("about", self._on_about),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", cb)
            self.add_action(action)

        self.rows: list[dict] = []
        self.inventory = {"unmanaged_in_store": [], "invalid_manifests": []}
        self.reload()

    # ---- helpers

    def toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=message, timeout=4))

    def _on_close_request(self, *_args) -> bool:
        if self.busy:
            self.toast("Wait for the current operation to finish.")
        return self.busy

    def begin_operation(self, label: str) -> None:
        self.busy = True
        self.split.set_sensitive(False)
        self.status_label.set_label(label)

    def _end_operation(self) -> None:
        self.busy = False
        self.split.set_sensitive(True)
        self.update_status()

    def finish_operation(self, message: str) -> bool:
        self._end_operation()
        self.reload()
        self.toast(message)
        return False

    def run_work(
        self, label: str, work: Callable, on_success: Callable, *, on_error: Callable | None = None
    ) -> None:
        if self.busy:
            return
        self.begin_operation(label)

        def complete(value, error):
            self._end_operation()
            if error is not None:
                (on_error or self.toast)(error)
            else:
                on_success(value)
            return GLib.SOURCE_REMOVE

        def run():
            try:
                output = work()
            except (OperationError, OSError) as exc:
                GLib.idle_add(complete, None, str(exc))
            else:
                GLib.idle_add(complete, output, None)

        threading.Thread(target=run, daemon=True).start()

    def reload(self) -> None:
        active = self.detail.app_entry["app_id"] if self.detail.app_entry else None
        try:
            self.inventory = op_list(check=True)
        except OSError as exc:
            self.toast(f"Could not load inventory: {exc}")
            return
        while child := self.listbox.get_first_child():
            self.listbox.remove(child)
        self.rows = self.inventory["apps"]

        for entry in self.rows:
            row = Adw.ActionRow(title=entry["name"], subtitle=entry["app_id"], use_markup=False)
            row.set_title_lines(1)
            row.set_subtitle_lines(1)
            if not entry.get("healthy", True):
                badge = Gtk.Label(label="damaged")
                badge.add_css_class("error")
                badge.add_css_class("caption")
                row.add_suffix(badge)
            elif entry.get("registered_in_shell") is False:
                badge = Gtk.Label(label="unlisted")
                badge.add_css_class("warning")
                badge.add_css_class("caption")
                row.add_suffix(badge)
            self.listbox.append(row)

        self.update_status()
        if self.rows:
            index = next((i for i, entry in enumerate(self.rows) if entry["app_id"] == active), 0)
            self.listbox.select_row(self.listbox.get_row_at_index(index))
        else:
            self.detail.show_placeholder("No AppImages installed")

    def update_status(self) -> None:
        parts = [f"{len(self.rows)} managed"]
        unmanaged = self.inventory["unmanaged_in_store"]
        invalid = self.inventory["invalid_manifests"]
        if unmanaged:
            parts.append(f"{len(unmanaged)} unmanaged")
        if invalid:
            parts.append(f"{len(invalid)} invalid manifest(s)")
        self.status_label.set_label(" · ".join(parts))

    # ---- callbacks

    def _on_row_selected(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        idx = row.get_index()
        if 0 <= idx < len(self.rows):
            self.detail.show_app(self.rows[idx])

    def _on_add(self, _btn: Gtk.Button) -> None:
        self.choose_appimage(
            "Install an AppImage", lambda path: InstallDialog(self, path).present()
        )

    def choose_appimage(self, title: str, on_choice: Callable[[Path], None]) -> None:
        dialog = Gtk.FileChooserNative(
            title=title,
            transient_for=self,
            modal=True,
            action=Gtk.FileChooserAction.OPEN,
            accept_label="Open",
        )
        filt = Gtk.FileFilter()
        filt.set_name("AppImages")
        filt.add_suffix("AppImage")
        dialog.add_filter(filt)
        downloads = Path.home() / "Downloads"
        if downloads.is_dir():
            dialog.set_current_folder(Gio.File.new_for_path(str(downloads)))

        def response(chooser, result):
            file = chooser.get_file() if result == Gtk.ResponseType.ACCEPT else None
            path = file.get_path() if file is not None else None
            chooser.destroy()
            if path:
                on_choice(Path(path))
            elif file is not None:
                self.toast("Choose a local AppImage file.")

        dialog.connect("response", response)
        dialog.show()

    def _on_doctor(self, *_args) -> None:
        report = op_doctor()
        lines = [
            f"store dir: {report['store_dir']}",
            f"managed apps: {report['managed_apps']}",
            f"PyGObject: {'yes' if report['pygobject'] else 'no'}",
            "",
        ]
        lines += [f"{name}: {path or 'MISSING'}" for name, path in report["tools"].items()]
        if report["unmanaged_in_store"]:
            lines.append("")
            lines.append("unmanaged AppImages in store:")
            lines += [f"  {u['path']} ({u['size_human']})" for u in report["unmanaged_in_store"]]
        if report["problems"]:
            lines.append("")
            lines.append("problems:")
            lines += [f"  - {p}" for p in report["problems"]]

        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Doctor" + ("" if report["ok"] else " - problems found"),
            body="\n".join(lines),
        )
        dialog.add_response("close", "Close")
        dialog.present()

    def _on_trash(self, *_args) -> None:
        listing = op_trash_list()
        lines = [f"Binaries ({listing['binaries_total']}):"]
        lines += [f"  {b['name']}  ({b['size_human']})" for b in listing["binaries"]] or [
            "  (none)"
        ]
        lines.append(f"\nCleaned data ({listing['data_total']}):")
        lines += [
            f"  {d['app_id']}  {d['path']}  ({d['size_human']})" for d in listing["data_dirs"]
        ] or ["  (none)"]
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Trash",
            body="\n".join(lines)
            + '\n\nRestore binaries with "appimagectl trash restore <name>". '
            + 'Empty permanently with "appimagectl trash empty --yes".',
        )
        dialog.add_response("close", "Close")
        dialog.present()

    def _on_about(self, *_args) -> None:
        about = Adw.AboutWindow(
            transient_for=self,
            application_name="AppImage Control",
            application_icon="application-x-executable",
            version=__version__,
            developer_name="appimagectl contributors",
            comments=(
                "Inspect, integrate and repair AppImages without losing track of their files."
            ),
            license_type=Gtk.License.MIT_X11,
        )
        about.present()


class AppImageCtlApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.connect("open", self._on_open)

    def do_activate(self) -> None:  # noqa: N802 - GObject naming
        win = next((w for w in self.get_windows() if isinstance(w, MainWindow)), None)
        win = win or MainWindow(self)
        win.present()

    def _on_open(self, _app, files, _n_files, _hint) -> None:
        self.do_activate()
        win = next((w for w in self.get_windows() if isinstance(w, MainWindow)), None)
        if win is None or win.busy:
            return
        for gfile in files:
            path = gfile.get_path()
            if path and path.lower().endswith(".appimage"):
                InstallDialog(win, Path(path)).present()
                break


def run_gui() -> int:
    return AppImageCtlApp().run(None)
