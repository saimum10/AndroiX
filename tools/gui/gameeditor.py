# AndroiX (gaming Phase 3): the "Gaming" page of the Manager: drag and drop key mapping editor.
# SPDX-License-Identifier: GPL-3.0-or-later
import copy
import math

from tools.actions import display, inputctl
from tools.gui import gamemodel
from tools.helpers import gameprofiles, inputcfg

CURRENT = "Current mapping"
ERRORS = (inputcfg.InputError, OSError)


class GameEditor:
    def __init__(self, Adw, GLib, Gtk, window):
        self.Adw, self.GLib, self.Gtk, self.window = Adw, GLib, Gtk, window
        self.name, self.selected, self.image = None, None, None      # name None: the mapping in use
        self.loading, self.dirty, self.grab = False, False, (0, 0)
        self.full = gamemodel.expand(inputcfg.load()["game"])
        self.page = Gtk.ScrolledWindow(vexpand=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, "set_margin_" + side)(12)
        self.page.set_child(box)

        self.choice = Gtk.DropDown.new_from_strings([CURRENT])
        self.choice.set_hexpand(True)
        self.choice.connect("notify::selected", lambda *a: self.on_choice())
        box.append(self.line(self.choice, self.button("Save", self.save), self.button("Save as…", self.save_as),
                             self.button("Apply", self.apply, "suggested-action")))
        box.append(self.line(self.button("Rename…", self.rename), self.button("Delete…", self.delete),
                             self.button("Import…", self.import_file), self.button("Export…", self.export),
                             self.button("Screenshot…", self.pick_image)))
        self.package = Gtk.Entry(hexpand=True, placeholder_text="Game package, e.g. com.example.game (optional)")
        self.package.connect("changed", lambda *_: self.changed())
        box.append(self.package)

        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self.area.set_draw_func(self.draw)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self.drag_begin)
        drag.connect("drag-update", self.drag_update)
        self.area.add_controller(drag)
        self.frame = Gtk.AspectFrame(ratio=16 / 9, obey_child=False)
        self.frame.set_size_request(-1, 340)
        self.frame.set_child(self.area)
        box.append(self.frame)

        self.keys = Gtk.DropDown.new_from_strings(list(inputcfg.GAME_KEYS))
        self.label = Gtk.Entry(hexpand=True, placeholder_text="Action of the selected button, e.g. Fire",
                               max_length=inputcfg.LABEL_MAX)
        self.label.connect("changed", lambda *_: self.on_label())
        box.append(self.line(self.keys, self.button("Add button", self.add), self.label,
                             self.button("Remove", self.remove)))

        stick = Gtk.Box(spacing=6, homogeneous=True)
        self.move = {}
        for direction in inputcfg.GAME_MOVE:
            entry = Gtk.Entry(width_chars=6, tooltip_text="Joystick {}: up to two keys, then Enter".format(direction))
            entry.connect("activate", lambda e, d=direction: self.on_move(d, e))
            column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            column.append(Gtk.Label(label=direction.title()))
            column.append(entry)
            stick.append(column)
            self.move[direction] = entry
        box.append(stick)

        self.scales = {}
        for key, title, low, high in (("radius", "Joystick radius", 1, 40), ("sensitivity", "Camera sensitivity", 10, 500),
                                      ("pointer-speed", "Pointer speed", 10, 500)):
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, 1)
            scale.set_hexpand(True)
            scale.set_draw_value(True)
            scale.connect("value-changed", lambda s, k=key: self.on_scale(k, s))
            box.append(self.line(Gtk.Label(label=title, xalign=0, width_chars=18), scale))
            self.scales[key] = scale
        self.mouse = Gtk.CheckButton(label="Mouse controls the camera")
        self.mouse.connect("toggled", lambda *_: self.on_mouse())
        box.append(self.mouse)
        self.refresh_names()
        self.show()

    # -- widgets ------------------------------------------------------------------------------
    def button(self, label, callback, css=None):
        b = self.Gtk.Button(label=label)
        if css:
            b.add_css_class(css)
        b.connect("clicked", lambda _b: callback())
        return b

    def line(self, *widgets):
        box = self.Gtk.Box(spacing=6)
        for w in widgets:
            box.append(w)
        return box

    def show(self):
        """The widgets from self.full, without counting as edits."""
        self.loading = True
        for direction, entry in self.move.items():
            entry.set_text(" ".join(self.full["move"][direction]))
        self.scales["radius"].set_value(self.full["joystick"][2])
        for key in inputcfg.GAME_SPEEDS:
            self.scales[key].set_value(self.full[key])
        self.mouse.set_active(self.full["mouse"] == "touch")
        self.label.set_text(self.full["labels"].get(self.selected, ""))
        self.label.set_sensitive(self.selected in self.full["keys"])
        self.loading = False
        self.area.queue_draw()

    def changed(self):
        if not self.loading:
            self.dirty = True

    # -- editing ------------------------------------------------------------------------------
    def on_label(self):
        if not self.loading and self.selected in self.full["keys"]:
            self.full["labels"][self.selected] = self.label.get_text()
            self.changed()
            self.area.queue_draw()

    def on_scale(self, key, scale):
        if self.loading:
            return
        value = int(round(scale.get_value()))
        if key == "radius":
            self.full["joystick"][2] = value
        else:
            self.full[key] = value
        self.changed()
        self.area.queue_draw()

    def on_mouse(self):
        if not self.loading:
            self.full["mouse"] = "touch" if self.mouse.get_active() else "pointer"
            self.changed()
            self.area.queue_draw()

    def on_move(self, direction, entry):
        try:
            gamemodel.set_move(self.full, direction, entry.get_text())
            self.changed()
        except inputcfg.InputError as e:
            self.window.toast(str(e))
        self.show()

    def add(self):
        name = inputcfg.GAME_KEYS[self.keys.get_selected()]
        try:
            gamemodel.add_key(self.full, name)
        except inputcfg.InputError as e:
            self.window.toast(str(e))
            return
        self.selected = name
        self.changed()
        self.show()

    def remove(self):
        if self.full["keys"].pop(self.selected, None) is None:
            self.window.toast("Select a button first.")
            return
        self.full["labels"].pop(self.selected, None)
        self.selected = None
        self.changed()
        self.show()

    def drag_begin(self, _gesture, x, y):
        width, height = self.area.get_width(), self.area.get_height()
        self.selected = gamemodel.hit(self.full, x, y, width, height)
        for ident, _text, mx, my in gamemodel.markers(self.full):
            if ident == self.selected:
                self.grab = (mx * width / 100, my * height / 100)
        self.show()

    def drag_update(self, _gesture, dx, dy):
        width, height = self.area.get_width(), self.area.get_height()
        if self.selected and width and height and (dx or dy):
            gamemodel.move_to(self.full, self.selected, (self.grab[0] + dx) * 100 / width,
                              (self.grab[1] + dy) * 100 / height)
            self.changed()
            self.area.queue_draw()

    def draw(self, _area, cr, width, height):
        if self.image:
            from gi.repository import Gdk
            cr.save()
            cr.scale(width / self.image.get_width(), height / self.image.get_height())
            Gdk.cairo_set_source_pixbuf(cr, self.image, 0, 0)
            cr.paint()
            cr.restore()
        else:
            cr.set_source_rgb(0.12, 0.13, 0.16)
            cr.paint()
        cr.set_font_size(12)
        for ident, text, x, y in gamemodel.markers(self.full):
            px, py = x * width / 100, y * height / 100
            radius = self.full["joystick"][2] * height / 100 if ident == gamemodel.JOYSTICK else 20
            cr.new_sub_path()
            cr.arc(px, py, radius, 0, 2 * math.pi)
            cr.set_source_rgba(0.2, 0.5, 0.9, 0.65 if ident == self.selected else 0.35)
            cr.fill_preserve()
            cr.set_source_rgb(1, 1, 1)
            cr.set_line_width(3 if ident == self.selected else 1)
            cr.stroke()
            cr.move_to(px - cr.text_extents(text).width / 2, py + 4)
            cr.show_text(text)

    # -- profiles -----------------------------------------------------------------------------
    def refresh_names(self):
        self.loading = True
        self.names = [None] + gameprofiles.names()
        self.choice.set_model(self.Gtk.StringList.new([CURRENT] + self.names[1:]))
        self.choice.set_selected(self.names.index(self.name) if self.name in self.names else 0)
        self.loading = False

    def open(self, name):
        try:
            data = gameprofiles.read(name) if name else {"game": inputcfg.load()["game"], "package": ""}
        except ERRORS as e:
            self.window.toast(str(e))
            self.refresh_names()
            return
        self.name, self.selected = name, None
        self.full = gamemodel.expand(data["game"])
        self.loading = True
        self.package.set_text(data["package"])
        self.loading = False
        self.dirty = False
        self.refresh_names()
        self.show()

    def on_choice(self):
        if self.loading:
            return
        name = self.names[self.choice.get_selected()]
        if not self.dirty:
            self.open(name)
            return
        self.refresh_names()                    # stays on the edited profile until confirmed
        self.window.ask("Discard the changes?", "They have not been saved.", "Discard", lambda: self.open(name))

    def attempt(self, job, done):
        try:
            job()
        except ERRORS as e:
            self.window.toast(str(e))
            return False
        self.window.toast(done)
        return True

    def store(self, name, overwrite=True):
        def job():
            gameprofiles.write(name, gamemodel.compact(self.full), self.package.get_text().strip(), overwrite)
        if self.attempt(job, "Profile saved."):
            self.name, self.dirty = name, False
            self.refresh_names()
            return True
        return False

    def save(self):
        if self.name:
            self.store(self.name)
        else:
            self.save_as()

    def ask_name(self, heading, action, callback):
        entry = self.window.entry_row("Profile name")
        dialog = self.window.form(heading, "", action, self.window.rows_box(entry),
                                  lambda: callback(entry.get_text().strip()))
        entry.connect("changed", lambda *_: dialog.set_response_enabled("ok", bool(entry.get_text().strip())))

    def save_as(self):
        self.ask_name("Save as a new profile", "Save", lambda name: self.store(name, overwrite=False))

    def apply(self):
        if self.name and not self.store(self.name):
            return

        def job():
            game = gamemodel.compact(self.full)
            for message in gameprofiles.apply(game, self.name):
                if display.running_bridge_pid():
                    inputctl.send_control(message)
            self.dirty = False
        self.attempt(job, "Mapping applied. Ctrl+Alt+G turns game mode on.")

    def rename(self):
        if not self.name:
            self.window.toast("Choose a profile first.")
            return

        def renamed(new):
            if self.attempt(lambda: gameprofiles.rename(self.name, new), "Renamed."):
                self.name = new
                self.refresh_names()
        self.ask_name("Rename " + self.name, "Rename", renamed)

    def delete(self):
        if not self.name:
            self.window.toast("Choose a profile first.")
            return

        def deleted():
            if self.attempt(lambda: gameprofiles.delete(self.name), "Deleted."):
                self.open(None)
        self.window.ask("Delete profile {}?".format(self.name), "This cannot be undone.", "Delete", deleted)

    def choose(self, title, method, callback):
        chooser = self.Gtk.FileDialog()
        chooser.set_title(title)
        if method == "save":
            chooser.set_initial_name("{}.json".format(self.name))

        def chosen(dialog, result):
            try:
                path = getattr(dialog, method + "_finish")(result).get_path()
            except self.GLib.Error:
                return                      # cancelled
            if path:
                callback(path)
        getattr(chooser, method)(self.window.win, None, chosen)

    def import_file(self):
        def imported(path):
            new = []
            if self.attempt(lambda: new.append(gameprofiles.import_file(path)), "Profile imported."):
                if self.dirty:
                    self.refresh_names()
                else:
                    self.open(new[0])
        self.choose("Import a game profile", "open", imported)

    def export(self):
        if not self.name or self.dirty:
            self.window.toast("Save the profile first.")
            return
        self.choose("Export the game profile", "save",
                    lambda path: self.attempt(lambda: gameprofiles.export(self.name, path), "Exported."))

    def pick_image(self):
        def picked(path):
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
            try:
                self.image = GdkPixbuf.Pixbuf.new_from_file(path)
            except self.GLib.Error as e:
                self.window.toast("Screenshot: {}".format(e.message))
                return
            self.frame.set_ratio(self.image.get_width() / self.image.get_height())
            self.area.queue_draw()
        self.choose("Screenshot of the game window", "open", picked)
