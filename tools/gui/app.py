# AndroiX (Phase 10): AndroiX Manager (GTK4 + libadwaita >= 1.5).
# SPDX-License-Identifier: GPL-3.0-or-later
import os
import sys
import threading

APP_ID = "id.androix.Manager"
POLL_SECONDS = 5


def run(argv=None):
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gio, GLib, Gtk
    except (ImportError, ValueError) as e:
        print("Error: the Manager needs GTK4 and libadwaita ({}).\n"
              "Install: sudo apt install gir1.2-gtk-4.0 gir1.2-adw-1".format(e))
        return 1
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print("Error: no graphical display; run this from your desktop session.")
        return 1
    GLib.set_prgname(APP_ID)          # becomes WM_CLASS, which the .desktop file names
    return make_application(Adw, Gio, GLib, Gtk).run(argv or sys.argv[:1])


def make_application(Adw, Gio, GLib, Gtk):
    """The classes are built here so that the module can be imported without GTK."""
    from tools.actions import desktopctl
    from tools.gui import model
    from tools.gui.gameeditor import GameEditor
    from tools.helpers import clipcfg, desktop, dropcfg, inputcfg

    def button(label, callback, css=None):
        b = Gtk.Button(label=label)
        b.set_valign(Gtk.Align.CENTER)
        if css:
            b.add_css_class(css)
        b.connect("clicked", lambda _b: callback())
        return b

    def row(title, subtitle=""):
        r = Adw.ActionRow()
        r.set_use_markup(False)       # app names may contain & or <
        r.set_title(title)
        r.set_subtitle(subtitle)
        return r

    class Window:
        def __init__(self, app):
            self.app = app
            self.state = "unknown"
            self.busy = None          # text of the running operation, one at a time
            self.polling = False
            self.setting_switch = False
            self.gpu_polling = False
            self.gpu_setting = None
            self.app_rows, self.profile_rows, self.profile_action_rows, self.shown_apps = [], [], [], None
            self.profile_names = []

            self.usb_group = None
            self.usb_rows, self.shown_usb = [], None

            self.win = Adw.ApplicationWindow(application=app)
            self.win.set_title("AndroiX Manager")
            self.win.set_default_size(720, 620)
            self.win.set_icon_name("androix")
            self.stack = Adw.ViewStack()
            for name, title, icon, page in (
                    ("status", "Status", "computer-symbolic", self.status_page()),
                    ("apps", "Apps", "view-app-grid-symbolic", self.apps_page()),
                    ("devices", "Devices", "drive-removable-media-symbolic", self.devices_page()),
                    ("gaming", "Gaming", "input-gaming-symbolic", GameEditor(Adw, GLib, Gtk, self).page),
                    ("profiles", "Profiles", "system-users-symbolic", self.profiles_page()),
                    ("log", "Log", "text-x-generic-symbolic", self.log_page())):
                self.stack.add_titled_with_icon(page, name, title, icon)
            switcher = Adw.ViewSwitcher()
            switcher.set_stack(self.stack)
            switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
            header = Adw.HeaderBar()
            header.set_title_widget(switcher)
            self.busy_label = Gtk.Label(xalign=0)
            self.busy_label.set_ellipsize(3)      # Pango.EllipsizeMode.END
            self.busy_label.set_hexpand(True)
            self.spinner = Gtk.Spinner()
            self.bar = Gtk.Box(spacing=8)
            for side in ("top", "bottom", "start", "end"):
                getattr(self.bar, "set_margin_" + side)(8)
            self.bar.append(self.spinner)
            self.bar.append(self.busy_label)
            self.bar.set_visible(False)
            self.toasts = Adw.ToastOverlay()
            self.toasts.set_child(self.stack)
            view = Adw.ToolbarView()
            view.add_top_bar(header)
            view.set_content(self.toasts)
            view.add_bottom_bar(self.bar)
            self.win.set_content(view)
            self.stack.connect("notify::visible-child-name", lambda *a: self.refresh_page())
            self.timer = GLib.timeout_add_seconds(POLL_SECONDS, self.tick)
            self.win.connect("close-request", self.on_close)
            self.update_controls()
            self.poll_status()
            self.poll_gpu()
            self.refresh_apps()
            self.refresh_profiles()

        # -- pages ----------------------------------------------------------------------------
        def status_page(self):
            page = Adw.PreferencesPage()
            group = Adw.PreferencesGroup()
            group.set_title("AndroiX")
            self.info_rows = {}
            for key, title in (("state", "State"), ("display", "Display"), ("profile", "Profile"),
                               ("ip_address", "IP address")):
                self.info_rows[key] = row(title, "–")
                group.add(self.info_rows[key])
            page.add(group)
            actions = Adw.PreferencesGroup()
            box = Gtk.Box(spacing=12, homogeneous=True)
            self.buttons = {
                "start": button("Start", lambda: self.lifecycle("start", "Starting AndroiX…"),
                                "suggested-action"),
                "stop": button("Stop", lambda: self.lifecycle("stop", "Stopping AndroiX…"),
                               "destructive-action"),
                "restart": button("Restart", lambda: self.lifecycle("restart", "Restarting AndroiX…"))}
            for b in self.buttons.values():
                box.append(b)
            actions.add(box)
            page.add(actions)
            options = Adw.PreferencesGroup()
            self.autostart = Adw.SwitchRow()
            self.autostart.set_title("Start AndroiX at login")
            self.autostart.set_active(desktop.autostart_enabled())
            self.autostart.connect("notify::active", self.on_autostart)
            options.add(self.autostart)
            self.gpu = Adw.SwitchRow()
            self.gpu.set_title("GPU acceleration")
            self.gpu.set_subtitle("Checking…")
            self.gpu.set_sensitive(False)
            self.gpu.connect("notify::active", self.on_gpu)
            options.add(self.gpu)
            page.add(options)
            return page

        def devices_page(self):
            page = Adw.PreferencesPage()
            sharing = Adw.PreferencesGroup()
            sharing.set_title("Sharing with the PC")
            self.clipboard = Adw.SwitchRow()
            self.clipboard.set_title("Clipboard sync")
            self.clipboard.connect("notify::active", self.on_clipboard)
            sharing.add(self.clipboard)
            self.drop_choice = Adw.ComboRow()
            self.drop_choice.set_title("Dropped files")
            self.drop_choice.set_subtitle("APK files are always installed")
            self.drop_choice.set_model(Gtk.StringList.new([dropcfg.ACTION_TEXT[a] for a in dropcfg.ACTIONS]))
            self.drop_choice.connect("notify::selected", self.on_drop_choice)
            sharing.add(self.drop_choice)
            page.add(sharing)
            keys = Adw.PreferencesGroup()
            keys.set_title("Keyboard")
            self.hw_keyboard = Adw.SwitchRow()
            self.hw_keyboard.set_title("Use the PC keyboard in Android")
            self.hw_keyboard.set_subtitle("Off: games show touch controls, as on a phone. "
                                          "Restart AndroiX to apply.")
            self.hw_keyboard.connect("notify::active", self.on_hw_keyboard)
            keys.add(self.hw_keyboard)
            page.add(keys)
            self.usb_group = Adw.PreferencesGroup()
            self.usb_group.set_title("USB devices")
            self.usb_group.set_description("An allowed device can be used by Android apps. "
                                           "USB drives are not mounted as Android storage.")
            page.add(self.usb_group)
            self.show_sharing()
            return page

        def show_sharing(self):
            """The saved settings (they can also be changed in a terminal), without counting as clicks."""
            mode = clipcfg.load()
            self.setting_switch = True
            self.clipboard.set_active(mode != "off")
            self.clipboard.set_subtitle("Text is copied " + clipcfg.MODE_TEXT[mode] if mode != "off" else "Off")
            self.drop_choice.set_selected(dropcfg.ACTIONS.index(dropcfg.load()))
            self.hw_keyboard.set_active(inputcfg.load().get("hardware-keyboard", "on") == "on")
            self.setting_switch = False

        def on_hw_keyboard(self, *_):
            if self.setting_switch:
                return
            try:
                cfg = inputcfg.load()
                cfg["hardware-keyboard"] = "on" if self.hw_keyboard.get_active() else "off"
                inputcfg.save(cfg)
                self.toast("Saved. Stop and start AndroiX to apply.")
            except OSError as e:
                self.toast("Keyboard: {}".format(e))
                self.show_sharing()

        def on_clipboard(self, *_):
            if self.setting_switch or self.clipboard.get_active() == (clipcfg.load() != "off"):
                return
            if self.busy:
                self.toast("Please wait: " + self.busy)
                self.show_sharing()
                return
            self.operate("Changing clipboard sync…", model.clipboard_argv(self.clipboard.get_active()))

        def on_drop_choice(self, *_):
            if self.setting_switch:
                return
            try:
                dropcfg.save(dropcfg.ACTIONS[self.drop_choice.get_selected()])
            except (OSError, IndexError) as e:
                self.toast("Drag and drop: {}".format(e))
                self.show_sharing()

        def refresh_devices(self):
            self.show_sharing()
            self.worker(lambda: model.run(model.usb_list_argv()), self.on_usb)

        def on_usb(self, rc, output):
            parsed = model.parse_usb(output)
            if parsed == self.shown_usb and self.usb_rows:      # keeps the scroll position
                return
            self.shown_usb = parsed
            for widget in self.usb_rows:
                self.usb_group.remove(widget)
            self.usb_rows = []
            rows, error = parsed if parsed else ([], model.failure_text(rc, output))
            if error:
                self.usb_rows.append(row("USB passthrough problem", error))
            elif not rows:
                self.usb_rows.append(row("No USB devices", ""))
            for entry in rows:
                r = row(entry["name"], model.usb_subtitle(entry))
                device, refused = entry["id"], entry.get("refused")
                if entry["allowed"]:
                    r.add_suffix(button("Remove", lambda d=device: self.operate(
                        "Removing the USB device…", model.usb_argv(False, d), "Removed.", root=True)))
                elif not (refused and "--force" not in refused):
                    r.add_suffix(button("Allow", lambda d=device, why=refused: self.allow_usb(d, why)))
                self.usb_rows.append(r)
            for widget in self.usb_rows:
                self.usb_group.add(widget)

        def allow_usb(self, device, warning):
            body = ("Android apps will be able to use this device. If this is the first one, "
                    "restart AndroiX afterwards.")
            if warning:
                body = "Warning: " + warning.replace(" (--force)", "") + ".\n\n" + body
            self.ask("Allow this USB device?", body, "Allow",
                     lambda: self.operate("Allowing the USB device…", model.usb_argv(True, device, bool(warning)),
                                          "Allowed.", root=True), destructive=bool(warning))

        def apps_page(self):
            page = Adw.PreferencesPage()
            self.apps_group = Adw.PreferencesGroup()
            self.apps_group.set_title("Apps")
            box = Gtk.Box(spacing=8)
            box.append(button("Refresh icons", self.sync_apps))
            box.append(button("Install app…", self.choose_apk))
            self.apps_group.set_header_suffix(box)
            page.add(self.apps_group)
            return page

        def profiles_page(self):
            page = Adw.PreferencesPage()
            self.profiles_group = Adw.PreferencesGroup()
            self.profiles_group.set_title("Profiles")
            self.profiles_group.set_description("Each profile has its own Android OS, apps and data. "
                                                "Stop AndroiX before switching.")
            new = button("New profile…", self.new_profile)
            self.new_button = new
            self.profiles_group.set_header_suffix(new)
            page.add(self.profiles_group)
            options = Adw.PreferencesGroup()
            self.backup = Adw.SwitchRow()
            self.backup.set_title("Back up before switching or deleting")
            self.backup.set_active(True)
            options.add(self.backup)
            page.add(options)
            return page

        def log_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.log_choice = Gtk.DropDown.new_from_strings([n for n, _ in model.log_sources()])
            self.log_choice.connect("notify::selected", lambda *a: self.refresh_log())
            box.append(self.log_choice)
            self.log_view = Gtk.TextView(editable=False, monospace=True)
            self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            scroll = Gtk.ScrolledWindow(vexpand=True)
            scroll.set_child(self.log_view)
            box.append(scroll)
            return box

        # -- refreshing -----------------------------------------------------------------------
        def worker(self, job, done):
            def body():
                try:
                    result = job()
                except Exception as e:            # the window must never stay "busy" for ever
                    result = (1, str(e))
                GLib.idle_add(lambda: done(*result) and False)
            threading.Thread(target=body, daemon=True).start()

        def tick(self):
            self.poll_status()
            self.poll_gpu()
            if self.stack.get_visible_child_name() in ("apps", "devices", "log"):
                self.refresh_page()
            return True

        def refresh_page(self):
            name = self.stack.get_visible_child_name()
            {"status": self.poll_status, "apps": self.refresh_apps,
             "devices": self.refresh_devices, "profiles": self.refresh_profiles,
             "log": self.refresh_log}.get(name, lambda: None)()

        def poll_status(self):
            if self.polling:
                return
            self.polling = True
            self.worker(lambda: model.run(model.cli("status", "--json")), self.on_status)

        def on_status(self, rc, output):
            self.polling = False
            self.state, info = model.parse_status(output)
            self.info_rows["state"].set_subtitle(model.STATE_TEXT[self.state])
            for key in ("display", "profile", "ip_address"):
                self.info_rows[key].set_subtitle(str(info.get(key) or "–"))
            self.update_controls()

        def update_controls(self):
            for name, can in model.allowed(self.state, self.busy).items():
                self.buttons[name].set_sensitive(can)
            for widget, needs_stopped in self.profile_rows:
                widget.set_sensitive(not self.busy and (self.state == "stopped" or not needs_stopped))
            self.new_button.set_sensitive(not self.busy)

        def poll_gpu(self):
            if self.gpu_polling:
                return
            self.gpu_polling = True
            self.worker(lambda: model.run(model.gpu_status_argv()), self.on_gpu_status)

        def on_gpu_status(self, rc, output):
            self.gpu_polling = False
            info = model.parse_gpu(output)
            if info is None:
                self.gpu.set_subtitle("Status unavailable")
                self.gpu.set_sensitive(False)
                return
            self.gpu_setting = info["setting"] == "on"
            self.show_gpu_setting()
            self.gpu.set_subtitle(info["verdict"] + ("\n" + info["reason"] if info.get("reason") else "")
                                  + ("\n" + info["hint"] if info.get("hint") else ""))
            self.gpu.set_sensitive(not self.busy)

        def show_gpu_setting(self):
            """Puts the switch where the saved setting is, without that counting as a click."""
            self.setting_switch = True
            self.gpu.set_active(bool(self.gpu_setting))
            self.setting_switch = False

        def on_gpu(self, *_):
            if self.setting_switch or self.gpu_setting is None:
                return
            wanted = self.gpu.get_active()
            if wanted == self.gpu_setting:
                return
            if self.busy:
                self.toast("Please wait: " + self.busy)
                self.show_gpu_setting()
                return
            self.operate("Turning GPU acceleration {}…".format("on" if wanted else "off"),
                         model.gpu_set_argv(wanted), "Saved. Restart AndroiX to apply it.", root=True)

        def refresh_apps(self):
            apps = model.apps(desktopctl.apps_dir())
            if apps == self.shown_apps:       # rebuilding would lose the scroll position
                return
            self.shown_apps = apps
            for widget in self.app_rows:
                self.apps_group.remove(widget)
            self.app_rows = []
            if not apps:
                empty = row("No apps yet", "Start AndroiX once to create the app icons.")
                self.apps_group.add(empty)
                self.app_rows.append(empty)
            for entry in apps:
                package, name = entry["package"], entry["name"]
                r = row(name, package)
                image = (Gtk.Image.new_from_file(entry["icon"]) if os.path.isfile(entry["icon"])
                         else Gtk.Image.new_from_icon_name("androix"))
                image.set_pixel_size(32)
                r.add_prefix(image)
                r.add_suffix(button("Open", lambda p=package, n=name: self.operate(
                    "Opening {}…".format(n), model.cli("app", "launch", p))))
                r.add_suffix(button("Settings", lambda p=package: self.operate(
                    "Opening app settings…", model.cli("settings", "--package", p))))
                r.add_suffix(button("Uninstall", lambda p=package, n=name: self.confirm_remove(p, n)))
                self.apps_group.add(r)
                self.app_rows.append(r)

        def refresh_profiles(self):
            self.worker(lambda: model.run(model.cli("profile", "list", "--json")), self.on_profiles)

        def on_profiles(self, rc, output):
            for widget in self.profile_action_rows:
                self.profiles_group.remove(widget)
            self.profile_rows, self.profile_action_rows = [], []
            rows = model.parse_profiles(output)
            self.profile_names = [p["name"] for p in rows]
            if not rows:
                r = row("No profiles", model.failure_text(rc, output) if rc else "Run “androix init” first.")
                self.profiles_group.add(r)
                self.profile_action_rows.append(r)
            for p in rows:
                name, installed = p["name"], p.get("images_present", True)
                state = "In use" if p["active"] else "Ready"
                if not installed:
                    state = "Android OS not installed" + (" (in use)" if p["active"] else "")
                r = row(name, "{} · {}".format(model.TYPE_TEXT.get(p.get("type"), "?"), state))
                if not installed:
                    b = button("Install", lambda p=p: self.reinstall(p))
                    self.profile_rows.append((b, p["active"]))
                    r.add_suffix(b)
                elif not p["active"]:
                    b = button("Switch", lambda n=name: self.change_profile("switch", n))
                    self.profile_rows.append((b, True))
                    r.add_suffix(b)
                r.add_suffix(self.profile_menu(p))
                self.profiles_group.add(r)
                self.profile_action_rows.append(r)
            self.update_controls()

        def profile_menu(self, p):
            name, active = p["name"], p["active"]
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            popover = Gtk.Popover()
            popover.set_child(box)

            def item(label, callback, enabled=True, needs_stopped=False):
                b = button(label, lambda: (popover.popdown(), callback()), "flat")
                b.set_sensitive(enabled)
                if enabled:
                    self.profile_rows.append((b, needs_stopped))
                box.append(b)

            item("Android OS information", lambda: self.show_info(name))
            item("Rename…", lambda: self.rename_profile(name))
            item("Delete Android OS…", lambda: self.delete_profile("os-remove", name, active),
                 p.get("images_present", True), active)
            item("Delete profile…" if not active else "Delete profile (switch away first)",
                 lambda: self.delete_profile("remove", name, False), not active)
            menu = Gtk.MenuButton()
            menu.set_icon_name("view-more-symbolic")
            menu.set_valign(Gtk.Align.CENTER)
            menu.set_popover(popover)
            return menu

        def show_info(self, name):
            def done(rc, output):
                text = model.info_text(output) or model.failure_text(rc, output)
                dialog = Adw.AlertDialog.new("Android OS of " + name, text)
                dialog.add_response("cancel", "Close")
                dialog.present(self.win)
            self.worker(lambda: model.run(model.profile_info_argv(name)), done)

        def form(self, heading, body, action, child, callback, destructive=False):
            """A dialog with input widgets; its action button starts disabled."""
            dialog = Adw.AlertDialog.new(heading, body)
            dialog.set_extra_child(child)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("ok", action)
            dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                           else Adw.ResponseAppearance.SUGGESTED)
            dialog.set_response_enabled("ok", False)
            dialog.connect("response", lambda _d, answer: answer == "ok" and callback())
            dialog.present(self.win)
            return dialog

        def rows_box(self, *rows):
            box = Gtk.ListBox()
            box.set_selection_mode(Gtk.SelectionMode.NONE)
            box.add_css_class("boxed-list")
            for r in rows:
                box.append(r)
            return box

        def entry_row(self, title):
            entry = Adw.EntryRow()
            entry.set_title(title)
            return entry

        def new_profile(self, existing=None):
            """A new profile, or (with `existing`) new images for a custom one."""
            name = self.entry_row("Name (a-z, 0-9, - _)")
            kind = Adw.ComboRow()
            kind.set_title("Type")
            kind.set_model(Gtk.StringList.new([model.TYPE_TEXT[t] for t in model.PROFILE_TYPES]))
            kind.set_selected(0)
            folder = row("Image folder", "Not chosen")
            system, vendor = self.entry_row("or System channel URL"), self.entry_row("and Vendor channel URL")
            chosen = {"path": ""}
            if existing:
                name.set_text(existing)
                name.set_sensitive(False)
                kind.set_selected(model.PROFILE_TYPES.index("custom"))
                kind.set_sensitive(False)

            def values():
                return (name.get_text().strip(), model.PROFILE_TYPES[kind.get_selected()], chosen["path"],
                        system.get_text().strip(), vendor.get_text().strip())

            def check(*_):
                n, t, images, s, v = values()
                for widget in (folder, system, vendor):
                    widget.set_visible(t == "custom")
                taken = [] if existing else self.profile_names
                dialog.set_response_enabled("ok", model.profile_form_ready(n, taken, t, images, s, v))

            def pick():
                chooser = Gtk.FileDialog()
                chooser.set_title("Folder with system.img and vendor.img")

                def picked(source, result):
                    try:
                        chosen["path"] = source.select_folder_finish(result).get_path() or ""
                    except GLib.Error:
                        return                      # cancelled
                    folder.set_subtitle(chosen["path"] or "Only local folders work")
                    check()
                chooser.select_folder(self.win, None, picked)

            def create():
                n, t, images, s, v = values()
                self.operate("Creating {}…".format(n),
                             model.profile_create_argv(n, t, images, s, v, force=bool(existing)), "Profile ready.", root=True)

            folder.add_suffix(button("Choose…", pick))
            dialog = self.form("Reinstall " + existing if existing else "New profile",
                               "Vanilla, GAPPS and FOSS images are downloaded.", "Install" if existing else "Create",
                               self.rows_box(name, kind, folder, system, vendor), create)
            for widget in (name, system, vendor):
                widget.connect("changed", check)
            kind.connect("notify::selected", check)
            check()

        def reinstall(self, p):
            if p.get("type") == "custom":
                if p.get("system_type") == "unknown":      # imported from a folder
                    self.new_profile(p["name"])
                else:
                    self.toast("Reinstall this one in a terminal: sudo androix profile add " + p["name"])
                return
            name = p["name"]
            argv = model.profile_create_argv(name, p["type"], force=True)
            self.ask("Install Android for {}?".format(name), "A large image will be downloaded.", "Install",
                     lambda: self.operate("Downloading {}…".format(name), argv, "Done.", root=True),
                     destructive=False)

        def rename_profile(self, name):
            entry = self.entry_row("New name (a-z, 0-9, - _)")
            dialog = self.form(
                "Rename " + name, "Apps and data are not moved or changed.", "Rename", self.rows_box(entry),
                lambda: self.operate("Renaming…", model.profile_rename_argv(name, entry.get_text().strip()),
                                     "Renamed.", root=True))
            entry.connect("changed", lambda *_: dialog.set_response_enabled(
                "ok", model.profile_form_ready(entry.get_text().strip(), self.profile_names, "vanilla")))

        def delete_profile(self, action, name, active):
            backup = self.backup.get_active()
            body = ("All apps, accounts and files of this profile will be deleted." if action == "remove" else
                    "The system images and system changes will be deleted. App data is kept.")
            if active:
                body += " This is the profile IN USE: AndroiX cannot start until you reinstall or switch."
            body += (" A backup is made first." if backup else " No backup will be made.")
            body += "\n\nType “{}” to confirm.".format(name)
            entry = self.entry_row("Profile name")
            dialog = self.form(
                ("Delete profile {}?" if action == "remove" else "Delete Android OS of {}?").format(name),
                body, "Delete", self.rows_box(entry),
                lambda: self.operate("Deleting…", model.profile_argv(action, name, backup, active),
                                     "Deleted.", root=True), destructive=True)
            entry.connect("changed", lambda *_: dialog.set_response_enabled("ok", entry.get_text() == name))

        def change_profile(self, action, name):
            backup = self.backup.get_active()
            self.ask("Switch to {}?".format(name), "Your current apps stay with the current profile.", "Switch",
                     lambda: self.operate("Switching to {}…".format(name), model.profile_argv(action, name, backup),
                                          "Done.", root=True), destructive=False)

        def refresh_log(self):
            path = model.log_sources()[self.log_choice.get_selected()][1]
            text = model.tail(path)
            buf = self.log_view.get_buffer()
            if buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False) == text:
                return
            buf.set_text(text)
            GLib.idle_add(lambda: self.log_view.scroll_to_iter(buf.get_end_iter(), 0, False, 0, 0) and False)

        # -- actions --------------------------------------------------------------------------
        def toast(self, text):
            self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text)))

        def set_busy(self, text):
            self.busy = text
            self.bar.set_visible(bool(text))
            self.busy_label.set_text(text or "")
            self.spinner.start() if text else self.spinner.stop()
            self.update_controls()

        def operate(self, title, argv, done_text=None, root=False):
            if self.busy:
                self.toast("Please wait: " + self.busy)
                return
            self.set_busy(title)

            def progress(line):
                GLib.idle_add(lambda: self.busy and self.busy_label.set_text(title + "  " + line) and False)

            def done(rc, output):
                self.set_busy(None)
                text = done_text if rc == 0 else model.failure_text(rc, output, root)
                if text:
                    self.toast(text)
                    if not self.win.is_active():
                        self.app.notify_user(text)
                self.poll_status()
                self.poll_gpu()             # also puts the switch back if the password was cancelled
                self.refresh_apps()
                self.refresh_profiles()
                self.refresh_devices()      # also puts switches back after a failure
            self.worker(lambda: model.run(argv, progress), done)

        def lifecycle(self, action, title):
            done = {"start": "AndroiX is running.", "stop": "AndroiX stopped.",
                    "restart": "AndroiX restarted."}[action]
            self.operate(title, model.cli(action), done)

        def sync_apps(self):
            self.operate("Refreshing app icons…", model.cli("desktop", "sync"), "App icons updated.")

        def choose_apk(self):
            chooser = Gtk.FileDialog()
            chooser.set_title("Install app")
            apk = Gtk.FileFilter()
            apk.set_name("Android apps (.apk, .apks, .xapk, .apkm)")
            for suffix in ("apk", "apks", "xapk", "apkm"):
                apk.add_suffix(suffix)
            chooser.set_default_filter(apk)

            def chosen(dialog, result):
                try:
                    path = dialog.open_finish(result).get_path()
                except GLib.Error:
                    return                      # cancelled
                if not path:
                    self.toast("Only local files can be installed.")
                    return
                self.operate("Installing {}…".format(os.path.basename(path)),
                             model.cli("app", "install", path), "App installed.")
            chooser.open(self.win, None, chosen)

        def ask(self, heading, body, action, callback, destructive=True):
            dialog = Adw.AlertDialog.new(heading, body)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("ok", action)
            if destructive:
                dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.connect("response", lambda _d, answer: answer == "ok" and callback())
            dialog.present(self.win)

        def confirm_remove(self, package, name):
            self.ask("Uninstall {}?".format(name), "The app and its data will be deleted.", "Uninstall",
                     lambda: self.operate("Uninstalling {}…".format(name), model.cli("app", "remove", package),
                                          "{} uninstalled.".format(name)))

        def on_autostart(self, *_):
            if self.setting_switch:
                return
            try:
                desktop.set_autostart(self.autostart.get_active())
            except OSError as e:
                self.toast("Autostart: {}".format(e))
                self.setting_switch = True
                self.autostart.set_active(desktop.autostart_enabled())
                self.setting_switch = False

        def on_close(self, *_):
            if self.busy:
                self.toast("Wait until this finishes: " + self.busy)
                return True                 # closing would kill a half-done operation
            GLib.source_remove(self.timer)
            return False

    class Application(Adw.Application):
        def __init__(self):
            super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
            self.window = None

        def do_activate(self):
            if self.window is None or not self.window.win.get_visible():
                self.window = Window(self)
            self.window.win.present()

        def notify_user(self, text):
            note = Gio.Notification.new("AndroiX")
            note.set_body(text)
            note.set_icon(Gio.ThemedIcon.new("androix"))
            self.send_notification("androix-operation", note)

    return Application()
