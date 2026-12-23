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
    from tools.helpers import desktop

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
            self.app_rows, self.profile_rows, self.profile_action_rows, self.shown_apps = [], [], [], None

            self.win = Adw.ApplicationWindow(application=app)
            self.win.set_title("AndroiX Manager")
            self.win.set_default_size(640, 620)
            self.win.set_icon_name("androix")
            self.stack = Adw.ViewStack()
            for name, title, icon, page in (
                    ("status", "Status", "computer-symbolic", self.status_page()),
                    ("apps", "Apps", "view-app-grid-symbolic", self.apps_page()),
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
            page.add(options)
            return page

        def apps_page(self):
            page = Adw.PreferencesPage()
            self.apps_group = Adw.PreferencesGroup()
            self.apps_group.set_title("Apps")
            box = Gtk.Box(spacing=8)
            box.append(button("Refresh icons", self.sync_apps))
            box.append(button("Install APK…", self.choose_apk))
            self.apps_group.set_header_suffix(box)
            page.add(self.apps_group)
            return page

        def profiles_page(self):
            page = Adw.PreferencesPage()
            self.profiles_group = Adw.PreferencesGroup()
            self.profiles_group.set_title("Image profiles")
            self.profiles_group.set_description("Each profile has its own apps and data. "
                                                "Stop AndroiX before switching.")
            page.add(self.profiles_group)
            options = Adw.PreferencesGroup()
            self.backup = Adw.SwitchRow()
            self.backup.set_title("Back up the current profile before switching")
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
            if self.stack.get_visible_child_name() in ("apps", "log"):
                self.refresh_page()
            return True

        def refresh_page(self):
            name = self.stack.get_visible_child_name()
            {"status": self.poll_status, "apps": self.refresh_apps,
             "profiles": self.refresh_profiles, "log": self.refresh_log}.get(name, lambda: None)()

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
            if not rows:
                r = row("No profiles", model.failure_text(rc, output) if rc else "Run “androix init” first.")
                self.profiles_group.add(r)
                self.profile_action_rows.append(r)
            for p in rows:
                name = p["name"]
                subtitle = ("Not added" if p.get("missing") else
                            "In use" if p["active"] else
                            "Ready" if p.get("images_present") else "Images missing")
                r = row(name, subtitle)
                if p.get("missing"):
                    b = button("Download", lambda n=name: self.change_profile("add", n))
                    self.profile_rows.append((b, False))
                    r.add_suffix(b)
                elif not p["active"]:
                    b = button("Switch", lambda n=name: self.change_profile("switch", n))
                    self.profile_rows.append((b, True))
                    r.add_suffix(b)
                self.profiles_group.add(r)
                self.profile_action_rows.append(r)
            self.update_controls()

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
                self.refresh_apps()
                self.refresh_profiles()
            self.worker(lambda: model.run(argv, progress), done)

        def lifecycle(self, action, title):
            done = {"start": "AndroiX is running.", "stop": "AndroiX stopped.",
                    "restart": "AndroiX restarted."}[action]
            self.operate(title, model.cli(action), done)

        def sync_apps(self):
            self.operate("Refreshing app icons…", model.cli("desktop", "sync"), "App icons updated.")

        def choose_apk(self):
            chooser = Gtk.FileDialog()
            chooser.set_title("Install APK")
            apk = Gtk.FileFilter()
            apk.set_name("Android packages (*.apk)")
            apk.add_suffix("apk")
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

        def change_profile(self, action, name):
            backup = action == "switch" and self.backup.get_active()
            body = ("A large image will be downloaded." if action == "add" else
                    "Your current apps stay with the current profile.")
            title = "Downloading {}…" if action == "add" else "Switching to {}…"
            self.ask(("Download {}?" if action == "add" else "Switch to {}?").format(name), body,
                     "Download" if action == "add" else "Switch",
                     lambda: self.operate(title.format(name), model.profile_argv(action, name, backup),
                                          "Done.", root=True), destructive=False)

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
