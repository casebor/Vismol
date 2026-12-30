#  VisMol: the Export window (images, movies and flat figures of the 3D view)
#
#  Three modes, chosen at the top; each one shows only its own options:
#    Image  -- the 3D view with a style and effects, as PNG;
#    Movie  -- the same look, one picture per trajectory frame (GIF, MP4, PNG files);
#    Figure -- the flat ball-and-stick figure of a region, drawn by the host application
#              through glwidget.flat_figure_source (absent: the mode is disabled).
#
#  The preview is a screen-resolution capture; exporting captures the scene again at the
#  chosen size. The image processing is in vismol_gtkwidget (RenderStylePreset) and the
#  writing of files in vismol.utils.render_export: this file is only the interface.
import os
import time

import numpy as np
from PIL import Image

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from vismol.gui.vismol_gtkwidget import FILTER_DEFAULTS, RENDER_PRESETS_DIR, RenderStylePreset
from vismol.utils import movie_export as me
from vismol.utils import render_export as rx

SIDEBAR_WIDTH = 364
THUMB_SIZE = (92, 62)
FIGURE_DPI = 150           # the figure at this resolution has the size of the 3D view
PREVIEW_MARGIN = 12
REDRAW_DELAY_MS = 60       # sliders: redraw once the value settles
LIVE_INTERVAL_MS = 400     # "Live": how often the 3D view is checked for changes
LIVE_MAX_SECONDS = 0.5     # ... and the redraw time above which it turns off
LIVE_SLOW_LIMIT = 3        # ... after this many slow redraws in a row

STYLES = (("none", "Natural", "The 3D view as it is"),
          ("contour", "Contour", "Lines drawn from the geometry"),
          ("pencil", "Pencil", "Contour lines and hatching"),
          ("outline", "Outline", "Dark edges found in the picture, original colors"),
          ("cartoon", "Cartoon", "Flat color bands and dark edges"))
FORMATS = (("gif", "GIF animation", ".gif"),
           ("mp4", "MP4 video", ".mp4"),
           ("webm", "WebM video", ".webm"),
           ("png", "PNG files in a folder", ""))

# choices kept while the program runs, so that reopening the window continues where it was
_memory = {"folder": None, "preset": None, "fps": 10, "format": "gif",
           "scale": {"image": 2, "movie": 1, "figure": 2}}


class _Cancelled(Exception):
    pass


def _parse_indices(text):
    """ "2034,2037-2040" -> [2034, 2037, 2038, 2039, 2040]; ValueError if it is not a list. """
    indices = []
    for part in text.replace(" ", "").split(","):
        if "-" in part:
            low, high = (int(x) for x in part.split("-", 1))
            indices.extend(range(low, high + 1))
        elif part:
            indices.append(int(part))
    return indices


def _pixbuf(image):
    image = image if image.mode in ("RGB", "RGBA") else image.convert("RGB")
    channels = len(image.mode)
    return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(image.tobytes()), GdkPixbuf.Colorspace.RGB,
                                           channels == 4, 8, image.width, image.height,
                                           image.width * channels)


def _hex_color(rgba):
    return "#%02x%02x%02x" % tuple(int(round(c * 255)) for c in (rgba.red, rgba.green, rgba.blue))


class ExportWindow(Gtk.Window):

    def __init__(self, image_array, glwidget, depth=None, movie_object=None):
        super().__init__(title="Export")
        self.glwidget = glwidget
        self.base = Image.fromarray(image_array)   # capture at screen size
        self.depth = depth
        self.mode = "image"
        self.style = "none"
        self._shown = None          # PIL image in the preview
        self._shown_pixbuf = None
        self._redraw_timer = None
        self._live_timer = None
        self._live_key = None
        self._live_slow = 0
        self._play_timer = None
        self._canvas_size = None
        self._busy = False          # a movie is being written
        self._cancel = False
        self._loading = True        # widgets being filled: no redraw
        self._flat_atoms = []
        self._figure_visited = False
        self._saved_path = None

        self.set_default_size(1040, 680)
        # not a child of the main window: it has its own taskbar entry and can be minimised, and
        # does not cover the 3D view when the user goes back to it
        self.connect("destroy", self._on_destroy)
        self.connect("delete-event", self._on_delete)
        self.connect("key-press-event", self._on_key)
        # coming back from the 3D view (rotated, recolored...): the preview follows
        self.connect("focus-in-event", self._on_focus_in)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(outer)
        outer.pack_start(self._build_top_bar(), False, False, 0)
        middle = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        outer.pack_start(middle, True, True, 0)
        middle.pack_start(self._build_preview(), True, True, 0)
        middle.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 0)
        middle.pack_start(self._build_sidebar(), False, False, 0)
        outer.pack_start(Gtk.Separator(), False, False, 0)
        outer.pack_start(self._build_bottom_bar(), False, False, 0)

        self._fill_movie_objects()
        if _memory["preset"] is not None:
            self._load_look(RenderStylePreset.from_dict(_memory["preset"]))
        outer.show_all()
        self._loading = False
        self._update_thumbnails()
        if movie_object is not None and self._select_movie_object(movie_object):
            self.mode_buttons["movie"].set_active(True)
        else:
            self._apply_mode()

    # ================================================================== building blocks
    @staticmethod
    def _section(parent, title, spacing=6):
        """ A titled group of the sidebar; returns the box for its content. """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
        label = Gtk.Label(xalign=0)
        label.set_markup("<b>{}</b>".format(GLib.markup_escape_text(title)))
        box.pack_start(label, False, False, 0)
        parent.pack_start(box, False, False, 0)
        return box

    @staticmethod
    def _expander(parent, title):
        """ A closed group for the less used options; returns the box for its content. """
        expander = Gtk.Expander()
        label = Gtk.Label()
        label.set_markup("<b>{}</b>".format(GLib.markup_escape_text(title)))
        expander.set_label_widget(label)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        box.set_margin_start(12)
        expander.add(box)
        parent.pack_start(expander, False, False, 0)
        return box

    @staticmethod
    def _row(parent, text, widget, expand=False):
        """ "Text ........ [widget]"; returns the row, to show or hide it as a whole. """
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.pack_start(Gtk.Label(label=text, xalign=0), not expand, not expand, 0)
        row.pack_start(widget, expand, expand, 0)
        widget.set_valign(Gtk.Align.CENTER)
        parent.pack_start(row, False, False, 0)
        return row

    def _slider(self, parent, text, low, high, value, digits=1):
        step = 10.0 ** -digits
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, step)
        scale.set_digits(digits)
        scale.set_value(value)
        scale.set_value_pos(Gtk.PositionType.RIGHT)
        scale.set_size_request(170, -1)
        scale.connect("value-changed", self._on_option)
        return scale, self._row(parent, text, scale)

    def _switch(self, parent, text, tooltip=None, active=False):
        switch = Gtk.Switch(active=active)
        switch.connect("notify::active", self._on_option)
        row = self._row(parent, text, switch)
        if tooltip:
            row.set_tooltip_text(tooltip)
        return switch, row

    def _combo(self, parent, text, items, active=0):
        combo = Gtk.ComboBoxText()
        for item in items:
            combo.append_text(item)
        combo.set_active(active)
        combo.connect("changed", self._on_option)
        return combo, self._row(parent, text, combo)

    @staticmethod
    def _icon_button(kind, icon, tooltip):
        button = kind()
        button.add(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
        button.set_tooltip_text(tooltip)
        return button

    # ================================================================== layout
    def _build_top_bar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.set_border_width(8)
        modes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        modes.get_style_context().add_class("linked")
        self.mode_buttons = {}
        group = None
        for key, text, tip in (("image", "Image", "A picture of the 3D view"),
                               ("movie", "Movie", "An animation of a trajectory"),
                               ("figure", "Figure", "Flat ball-and-stick drawing of a region, "
                                                    "with labels and measurements")):
            button = Gtk.RadioButton.new_with_label_from_widget(group, text)
            group = group or button
            button.set_mode(False)      # looks like a button, not like a radio dot
            button.set_size_request(110, -1)
            button.set_tooltip_text(tip)
            button.connect("toggled", self._on_mode, key)
            modes.pack_start(button, False, False, 0)
            self.mode_buttons[key] = button
        bar.set_center_widget(modes)

        refresh = self._icon_button(Gtk.Button, "view-refresh-symbolic", "Update from the 3D view (F5)")
        refresh.connect("clicked", lambda _w: self.refresh())
        bar.pack_end(refresh, False, False, 0)
        self.live = Gtk.ToggleButton(label="Live")
        self.live.set_tooltip_text("Follow the 3D view while it changes. Without it, the preview is "
                                   "updated when you come back to this window.")
        self.live.connect("toggled", self._on_live)
        bar.pack_end(self.live, False, False, 0)
        if self._source() is None:
            self.mode_buttons["figure"].set_sensitive(False)
            self.mode_buttons["figure"].set_tooltip_text("Needs a loaded system")
            self.live.set_no_show_all(True)
        return bar

    def _build_preview(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        overlay = Gtk.Overlay()
        self.canvas = Gtk.DrawingArea()
        self.canvas.set_size_request(320, 240)
        self.canvas.connect("draw", self._on_draw)
        self.canvas.connect("size-allocate", self._on_canvas_size)
        overlay.add(self.canvas)
        self.message = Gtk.Label(justify=Gtk.Justification.CENTER, wrap=True, max_width_chars=44)
        self.message.set_halign(Gtk.Align.CENTER)
        self.message.set_valign(Gtk.Align.CENTER)
        self.message.set_no_show_all(True)
        overlay.add_overlay(self.message)
        box.pack_start(overlay, True, True, 0)

        # movie: walk through the frames
        self.transport = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.transport.set_border_width(6)
        self.play = self._icon_button(Gtk.ToggleButton, "media-playback-start-symbolic", "Play the chosen frames")
        self.play.connect("toggled", self._on_play)
        self.transport.pack_start(self.play, False, False, 0)
        self.frame_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.frame_scale.set_digits(0)
        self.frame_scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.frame_scale.connect("value-changed", self._on_frame)
        self.transport.pack_start(self.frame_scale, True, True, 0)
        box.pack_start(self.transport, False, False, 0)
        return box

    def _build_sidebar(self):
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_size_request(SIDEBAR_WIDTH, -1)
        self.sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.sidebar.set_border_width(12)
        scroller.add(self.sidebar)
        self.movie_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.look_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.figure_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self._build_movie_panel(self.movie_panel)
        self._build_look_panel(self.look_panel)
        self._build_figure_panel(self.figure_panel)
        for panel in (self.movie_panel, self.look_panel, self.figure_panel):
            self.sidebar.pack_start(panel, False, False, 0)
        return scroller

    def _build_look_panel(self, panel):
        # --- style: pictures of the current scene ---
        box = self._section(panel, "Style")
        grid = Gtk.Grid(column_spacing=4, row_spacing=4, column_homogeneous=True)
        box.pack_start(grid, False, False, 0)
        self.style_buttons, self.style_images = {}, {}
        group = None
        for i, (key, text, tip) in enumerate(STYLES):
            button = Gtk.RadioButton.new_from_widget(group)
            group = group or button
            button.set_mode(False)
            button.set_tooltip_text(tip)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            picture = Gtk.Image()
            picture.set_size_request(*THUMB_SIZE)
            inner.pack_start(picture, False, False, 0)
            inner.pack_start(Gtk.Label(label=text), False, False, 0)
            button.add(inner)
            button.connect("toggled", self._on_style, key)
            grid.attach(button, i % 3, i // 3, 1, 1)
            self.style_buttons[key], self.style_images[key] = button, picture

        # saved styles sit in the free cell of the gallery
        self.preset_button = Gtk.MenuButton()
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        inner.pack_start(Gtk.Image.new_from_icon_name("document-open-symbolic", Gtk.IconSize.LARGE_TOOLBAR),
                         False, False, 0)
        inner.pack_start(Gtk.Label(label="My styles"), False, False, 0)
        self.preset_button.add(inner)
        self.preset_button.set_tooltip_text("Use or save a style with its adjustments and effects")
        self.preset_popover = Gtk.Popover()
        self.preset_button.set_popover(self.preset_popover)
        self.preset_button.connect("toggled", self._on_presets_open)
        grid.attach(self.preset_button, 2, 1, 1, 1)

        self.look_hint = Gtk.Label(xalign=0, wrap=True, max_width_chars=38)
        self.look_hint.get_style_context().add_class("dim-label")
        self.look_hint.set_no_show_all(True)
        box.pack_start(self.look_hint, False, False, 0)

        # --- adjustments of the chosen style (only the ones it uses) ---
        d = FILTER_DEFAULTS
        self.adjust_box = self._section(panel, "Adjust")
        self.line_width, r_width = self._slider(self.adjust_box, "Line width", 0.5, 6.0, d["line_width"])
        self.line_color = Gtk.ColorButton(rgba=Gdk.RGBA(*d["line_color"], 1.0))
        self.line_color.connect("color-set", self._on_option)
        r_color = self._row(self.adjust_box, "Line color", self.line_color)
        self.inner_lines, r_inner = self._switch(self.adjust_box, "Inner lines",
                                                 "Also draw where atoms and bonds meet", d["inner_lines"])
        self.blend, r_blend = self._slider(self.adjust_box, "Edge strength", 0.0, 1.0, d["blend"], 2)
        self.edge, r_edge = self._slider(self.adjust_box, "Edge threshold", 0, 255, d["edge_threshold"], 0)
        r_edge.set_tooltip_text("Lower values draw more edges")
        self.blur, r_blur = self._slider(self.adjust_box, "Smoothing", 0.0, 5.0, d["blur"])
        self.colors, r_colors = self._slider(self.adjust_box, "Color bands", 2, 64, d["colors"], 0)
        self.adjust_rows = {r_width: ("contour", "pencil"), r_color: ("contour", "pencil"),
                            r_inner: ("contour", "pencil"), r_blend: ("outline", "cartoon"),
                            r_edge: ("outline", "cartoon"), r_blur: ("outline", "cartoon"),
                            r_colors: ("cartoon",)}
        reset = Gtk.Button(label="Reset", halign=Gtk.Align.END)
        reset.set_tooltip_text("Back to the default values of this style")
        reset.connect("clicked", self._on_reset_style)
        self.adjust_box.pack_start(reset, False, False, 0)

        # --- effects ---
        box = self._section(panel, "Effects")
        self.ao, _ = self._switch(box, "Soft shadows", "Ambient occlusion: darkens pockets and contacts", d["ao"])
        self.ao_strength, self.ao_row = self._slider(box, "    Strength", 0.0, 1.0, d["ao_strength"], 2)
        self.halo, _ = self._switch(box, "Depth halo", "A light gap around what is in front", d["halo"])
        self.transparent, self.transparent_row = self._switch(
            box, "Transparent background", "For slides and posters. Fog becomes transparent too.", d["transparent_background"])

    def _build_movie_panel(self, panel):
        box = self._section(panel, "Trajectory")
        self.movie_object = Gtk.ComboBoxText()
        for cell in self.movie_object.get_cells():
            cell.set_property("ellipsize", Pango.EllipsizeMode.MIDDLE)
        self.movie_object.connect("changed", self._on_movie_object)
        box.pack_start(self.movie_object, False, False, 0)
        self.first = Gtk.SpinButton.new_with_range(0, 1, 1)
        self.last = Gtk.SpinButton.new_with_range(0, 1, 1)
        span = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        span.pack_start(self.first, False, False, 0)
        span.pack_start(Gtk.Label(label="to"), False, False, 0)
        span.pack_start(self.last, False, False, 0)
        self._row(box, "Frames", span)
        self.stride = Gtk.SpinButton.new_with_range(1, 2, 1)
        self._row(box, "Use one frame in every", self.stride)
        self.fps = Gtk.SpinButton.new_with_range(1, 60, 1)
        self.fps.set_value(_memory["fps"])
        self._row(box, "Frames per second", self.fps)
        self.format = Gtk.ComboBoxText()
        for key, text, _ext in FORMATS:
            if key in ("mp4", "webm") and not me.ffmpeg_available():
                continue
            self.format.append(key, text)
        if not self.format.set_active_id(_memory["format"]):
            self.format.set_active_id("gif")
        row = self._row(box, "Format", self.format)
        if not me.ffmpeg_available():
            row.set_tooltip_text("Install the ffmpeg program to also write MP4 and WebM videos")
        self.movie_info = Gtk.Label(xalign=0, wrap=True, max_width_chars=38)
        self.movie_info.get_style_context().add_class("dim-label")
        box.pack_start(self.movie_info, False, False, 0)
        for widget in (self.first, self.last, self.stride, self.fps):
            widget.connect("value-changed", lambda _w: self._update_movie_info())
        self.format.connect("changed", lambda _w: self._update_movie_info())

    def _build_figure_panel(self, panel):
        # --- what is drawn ---
        box = self._section(panel, "Atoms")
        self.region_selection = Gtk.RadioButton.new_with_label(None, "Selected atoms")
        self.region_qc = Gtk.RadioButton.new_with_label_from_widget(self.region_selection,
                                                                    "QC region and its neighbors")
        self.region_selection.connect("toggled", self._on_option)
        take = Gtk.Button(label="Use Current Selection")
        take.set_tooltip_text("Takes the atoms selected now in the 3D view")
        take.connect("clicked", self._on_take_selection)
        box.pack_start(self.region_selection, False, False, 0)
        box.pack_start(take, False, False, 0)
        box.pack_start(self.region_qc, False, False, 0)

        # --- how ---
        box = self._section(panel, "Appearance")
        self.hydrogens, _ = self._combo(box, "Hydrogens", ("All", "Polar only", "Hidden"))
        self.flat_colors, _ = self._combo(box, "Colors", ("By element", "As in the 3D view"))
        self.atom_size, _ = self._slider(box, "Atom size", 0.3, 2.5, 1.0)
        self.hydrogen_size, _ = self._slider(box, "Hydrogen size", 0.2, 2.5, 1.0)

        # --- labels ---
        box = self._expander(panel, "Labels")
        self.show_labels, _ = self._switch(box, "Show labels", active=True)
        self.label_size, _ = self._slider(box, "Text size", 3.0, 14.0, 7.0)
        self.label_mode, _ = self._combo(box, "Label", ("All atoms", "Only the atoms listed"))
        self.label_store = Gtk.ListStore(str, object)              # text, atom index
        self.label_list = self._atom_list(box, self.label_store)
        self.label_entry = self._add_row(box, "Atoms, e.g. 2034,2037-2040", self._on_add_labels)
        self._list_buttons(box, "Add Selected", "Adds the atoms selected in the 3D view",
                           self._on_add_label_selection, self.label_list)

        # --- distances, angles, dihedrals ---
        box = self._expander(panel, "Measurements")
        self.monitor_store = Gtk.ListStore(str, object)            # text, tuple of atom indices
        self.monitor_list = self._atom_list(box, self.monitor_store)
        self.monitor_entry = self._add_row(box, "Atoms, e.g. 12-15 or 12-15-18", self._on_add_monitor)
        self.monitor_entry.set_tooltip_text("2 atoms: distance; 3: angle; 4: dihedral")
        self._list_buttons(box, "Add Picked", "Adds the 2, 3 or 4 atoms picked in the 3D view",
                           self._on_add_monitor_picked, self.monitor_list)
        self.monitor_color = Gtk.ColorButton(rgba=Gdk.RGBA(1.0, 0.77, 0.0, 1.0))
        self.monitor_color.connect("color-set", self._on_option)
        self._row(box, "Line color", self.monitor_color)
        self.distance_size, _ = self._slider(box, "Text size", 4.0, 14.0, 7.5)

        # --- depth cues ---
        box = self._expander(panel, "Depth")
        self.flat_depth = {}
        for key, text, tip in (
                ("depth_fade", "Fade with distance", "Far atoms are lighter"),
                ("halo", "White halo", "Around every atom"),
                ("shadow", "Drop shadow", "Under every atom"),
                ("split_bonds", "Precise overlaps", "Bonds are split at the midpoint, so that nearer "
                                                    "atoms cover them correctly")):
            self.flat_depth[key], _ = self._switch(box, text, tip)

    @staticmethod
    def _atom_list(parent, store):
        view = Gtk.TreeView(model=store, headers_visible=False)
        renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
        view.append_column(Gtk.TreeViewColumn("", renderer, text=0))
        scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
        scroll.set_size_request(-1, 84)
        scroll.add(view)
        parent.pack_start(scroll, False, False, 0)
        return view

    @staticmethod
    def _add_row(parent, placeholder, callback):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        row.get_style_context().add_class("linked")
        entry = Gtk.Entry(placeholder_text=placeholder)
        entry.connect("activate", callback)
        button = Gtk.Button(label="Add")
        button.connect("clicked", callback)
        row.pack_start(entry, True, True, 0)
        row.pack_start(button, False, False, 0)
        parent.pack_start(row, False, False, 0)
        return entry

    def _list_buttons(self, parent, text, tooltip, callback, view):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        add = Gtk.Button(label=text)
        add.set_tooltip_text(tooltip)
        add.connect("clicked", callback)
        remove = Gtk.Button(label="Remove")
        remove.connect("clicked", lambda _w: self._remove_selected(view))
        row.pack_start(add, True, True, 0)
        row.pack_start(remove, True, True, 0)
        parent.pack_start(row, False, False, 0)

    def _build_bottom_bar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_border_width(8)
        self.status = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        bar.pack_start(self.status, True, True, 0)
        self.progress = Gtk.ProgressBar(show_text=True, valign=Gtk.Align.CENTER)
        self.progress.set_no_show_all(True)
        bar.pack_start(self.progress, True, True, 0)
        self.open_folder = Gtk.Button(label="Open Folder")
        self.open_folder.connect("clicked", self._on_open_folder)
        self.open_folder.set_no_show_all(True)
        bar.pack_start(self.open_folder, False, False, 0)

        self.export_button = Gtk.Button(label="Export…")
        self.export_button.get_style_context().add_class("suggested-action")
        self.export_button.set_tooltip_text("Ctrl+E")
        self.export_button.connect("clicked", self._on_export)
        bar.pack_end(self.export_button, False, False, 0)

        # one-click save in the project folder, with an optional name
        self.quick_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.quick_box.get_style_context().add_class("linked")
        quick = Gtk.Button(label="Quick Save")
        quick.set_tooltip_text("Saves <name>_frame<N>.png in the project folder of the system, without "
                               "asking. Replaces a file with the same name.")
        quick.connect("clicked", self._on_quick_save)
        more = Gtk.MenuButton()
        more.set_tooltip_text("File name for Quick Save")
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_border_width(10)
        self.quick_name = Gtk.Entry(placeholder_text="tag of the system")
        self.quick_name.connect("activate", lambda _w: popover.popdown())
        box.pack_start(Gtk.Label(label="Name"), False, False, 0)
        box.pack_start(self.quick_name, False, False, 0)
        box.show_all()
        popover.add(box)
        more.set_popover(popover)
        self.quick_box.pack_start(quick, False, False, 0)
        self.quick_box.pack_start(more, False, False, 0)
        bar.pack_end(self.quick_box, False, False, 0)

        self.copy_button = self._icon_button(Gtk.Button, "edit-copy-symbolic", "Copy the picture to the clipboard")
        self.copy_button.connect("clicked", self._on_copy)
        bar.pack_end(self.copy_button, False, False, 0)

        self.size = Gtk.ComboBoxText()
        self.size.set_tooltip_text("Size of the exported picture. The 3D view is drawn again at this size.")
        self.size.connect("changed", self._on_size)
        bar.pack_end(self.size, False, False, 0)
        return bar

    # ================================================================== modes
    def _source(self):
        return getattr(self.glwidget, "flat_figure_source", None)

    def _on_mode(self, button, key):
        if button.get_active():
            self.mode = key
            self._apply_mode()

    def _apply_mode(self):
        movie, figure = self.mode == "movie", self.mode == "figure"
        if not movie:
            self.play.set_active(False)
        self.movie_panel.set_visible(movie)
        self.transport.set_visible(movie)
        self.look_panel.set_visible(not figure)
        self.figure_panel.set_visible(figure)
        self.transparent_row.set_visible(not movie)
        self.copy_button.set_visible(not movie)
        self.quick_box.set_visible(not movie and self._source() is not None)
        self.export_button.set_label("Export Movie…" if movie else "Export PNG…")
        self._say("")
        self._fill_sizes()
        if figure and not self._figure_visited:
            self._figure_visited = True
            self._first_figure()
        if movie:
            self._show_frame_in_slider()
        self._update_look()
        self.redraw()

    def _first_figure(self):
        """ Something to see at once: the current selection, or else the QC region. """
        self._flat_atoms = list(self._source().selection_atoms())
        self._update_region_label()
        if not self._flat_atoms:
            self._loading = True
            self.region_qc.set_active(True)
            try:
                self._source().render(self._flat_options(), 30)
            except ValueError:
                self.region_selection.set_active(True)
            self._loading = False

    def _fill_sizes(self):
        self._loading = True
        self.size.remove_all()
        for scale in (1, 2, 3, 4):
            self.size.append(str(scale), "{} × {} px{}".format(
                self.base.width * scale, self.base.height * scale, "  (screen)" if scale == 1 else ""))
        self.size.set_active_id(str(_memory["scale"][self.mode]))
        self._loading = False
        self._update_movie_info()

    def _on_size(self, _combo):
        if not self._loading and self.size.get_active_id():
            _memory["scale"][self.mode] = int(self.size.get_active_id())
            self._update_movie_info()

    def _scale(self):
        return _memory["scale"][self.mode]

    # ================================================================== look (image and movie)
    def _current_preset(self, name="default"):
        """ The look chosen in the widgets, as it is saved (see _render_preset for drawing). """
        return RenderStylePreset(name=name, filter_mode=self.style, filter_params={
            "blur": self.blur.get_value(), "colors": int(self.colors.get_value()),
            "edge_threshold": int(self.edge.get_value()), "blend": self.blend.get_value(),
            "line_width": self.line_width.get_value(), "line_color": list(self.line_color.get_rgba())[:3],
            "inner_lines": self.inner_lines.get_active(), "ao": self.ao.get_active(),
            "ao_strength": self.ao_strength.get_value(), "halo": self.halo.get_active(),
            "transparent_background": self.transparent.get_active()})

    def _render_preset(self):
        """ The look to draw now: a movie has no transparency. """
        preset = self._current_preset()
        if self.mode == "movie":
            preset.filter_params["transparent_background"] = False
        return preset

    def _load_look(self, preset, effects=True):
        """ Puts a preset in the widgets (without redrawing). """
        if preset.filter_mode not in self.style_buttons:
            raise ValueError("unknown style '{}'".format(preset.filter_mode))
        p = dict(FILTER_DEFAULTS, **preset.filter_params)
        before, self._loading = self._loading, True
        try:
            self.style = preset.filter_mode
            self.style_buttons[self.style].set_active(True)
            for scale, key in ((self.blur, "blur"), (self.colors, "colors"), (self.edge, "edge_threshold"),
                               (self.blend, "blend"), (self.line_width, "line_width")):
                scale.set_value(p[key])
            self.line_color.set_rgba(Gdk.RGBA(*p["line_color"][:3], 1.0))
            self.inner_lines.set_active(bool(p["inner_lines"]))
            if effects:
                self.ao.set_active(bool(p["ao"]))
                self.ao_strength.set_value(p["ao_strength"])
                self.halo.set_active(bool(p["halo"]))
                self.transparent.set_active(bool(p["transparent_background"]))
        finally:
            self._loading = before

    def _on_style(self, button, key):
        if button.get_active() and not self._loading:
            self.style = key
            self._update_look()
            self.schedule_redraw()

    def _on_reset_style(self, _button):
        self._load_look(RenderStylePreset(filter_mode=self.style), effects=False)
        self.schedule_redraw()

    def _update_look(self):
        """ Only the adjustments the chosen style uses, and a hint when it cannot act. """
        for row, styles in self.adjust_rows.items():
            row.set_visible(self.style in styles)
        self.adjust_box.set_visible(self.style != "none")
        self.ao_row.set_visible(self.ao.get_active())
        solid = self.depth is not None and bool(np.isfinite(self.depth["distance"]).any())
        needs_solid = self.style in ("contour", "pencil") or self.ao.get_active() or self.halo.get_active()
        if needs_solid and not solid:
            self.look_hint.set_text("This look needs solid shapes: show sticks, spheres, cartoon or a "
                                    "surface in the 3D view. Lines are not changed.")
        self.look_hint.set_visible(needs_solid and not solid)

    def _update_thumbnails(self):
        """ The gallery: the scene itself, close up, in every style. """
        width, height = THUMB_SIZE
        image, depth = self.base.convert("RGB"), self.depth
        if depth is not None and depth["distance"].shape == (image.height, image.width):
            drawn = np.isfinite(depth["distance"])
            if not drawn.any():            # only lines, which have no depth: whatever is not background
                pixels = np.asarray(image, dtype=np.int16)
                drawn = np.abs(pixels - pixels[0, 0]).max(-1) > 24
            rows, cols = np.flatnonzero(drawn.any(1)), np.flatnonzero(drawn.any(0))
            if len(rows):
                # crop around the molecule, with the proportions of the thumbnail
                cx, cy = (cols[0] + cols[-1]) / 2.0, (rows[0] + rows[-1]) / 2.0
                w = max(1.1 * (cols[-1] - cols[0] + 1), 1.1 * (rows[-1] - rows[0] + 1) * width / height, 2 * width)
                w = min(w, image.width, image.height * width / height)
                h = w * height / width
                x0 = int(min(max(cx - w / 2, 0), image.width - w))
                y0 = int(min(max(cy - h / 2, 0), image.height - h))
                box = (x0, y0, x0 + int(w), y0 + int(h))
                image = image.crop(box)
                # process at about twice the final size, so that lines stay visible
                step = max(1, int(w) // (2 * width))
                cut = (slice(box[1], box[3], step), slice(box[0], box[2], step))
                depth = dict(depth, distance=depth["distance"][cut], normals=depth["normals"][cut],
                             pixel_size=depth["pixel_size"] * step, scale_factor=1)
                image = image.resize(depth["distance"].shape[::-1], Image.BOX)
        for key, _text, _tip in STYLES:
            picture = RenderStylePreset(filter_mode=key).apply(image, depth)
            picture.thumbnail(THUMB_SIZE, Image.LANCZOS)
            self.style_images[key].set_from_pixbuf(_pixbuf(picture))

    # --- saved styles
    def _on_presets_open(self, button):
        if not button.get_active():
            return
        old = self.preset_popover.get_child()
        if old is not None:
            self.preset_popover.remove(old)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_border_width(10)
        names = RenderStylePreset.list_presets()
        if not names:
            box.pack_start(Gtk.Label(label="No saved styles yet", xalign=0), False, False, 0)
        for name in names:
            item = Gtk.ModelButton(text=name)
            item.connect("clicked", self._on_use_preset, name)
            box.pack_start(item, False, False, 0)
        box.pack_start(Gtk.Separator(), False, False, 4)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        row.get_style_context().add_class("linked")
        entry = Gtk.Entry(placeholder_text="Name for the current style")
        save = Gtk.Button(label="Save")
        entry.connect("activate", self._on_save_preset, entry)
        save.connect("clicked", self._on_save_preset, entry)
        row.pack_start(entry, True, True, 0)
        row.pack_start(save, False, False, 0)
        box.pack_start(row, False, False, 0)
        box.show_all()
        self.preset_popover.add(box)

    def _on_use_preset(self, _button, name):
        path = os.path.join(RENDER_PRESETS_DIR, RenderStylePreset._safe_filename(name))
        try:
            preset = RenderStylePreset.load(path)
            self._load_look(preset)
        except (OSError, ValueError, TypeError, KeyError) as error:
            self._say("Could not read the style: {}".format(error))
            return
        self._update_look()
        self.schedule_redraw()
        self._say("Style: {}".format(name))

    def _on_save_preset(self, _widget, entry):
        name = entry.get_text().strip()
        if not name:
            return
        try:
            self._current_preset(name=name).save()
        except OSError as error:
            self._say("Could not save the style: {}".format(error))
            return
        self.preset_popover.popdown()
        self._say("Style saved: {}".format(name))

    # ================================================================== preview
    def _on_option(self, *_args):
        if not self._loading:
            self._update_look()
            self.schedule_redraw()

    def schedule_redraw(self):
        if self._redraw_timer is None:
            self._redraw_timer = GLib.timeout_add(REDRAW_DELAY_MS, self._redraw_now)

    def _redraw_now(self):
        self._redraw_timer = None
        self.redraw()
        return False

    def redraw(self):
        """ Draws the preview with the current options (does not capture the 3D view). """
        if self._busy:
            return
        note = None
        if self.mode == "figure":
            try:
                image = self._source().render(self._flat_options(), self._figure_preview_dpi())
            except ValueError as error:
                image, note = None, str(error)
                if self.region_selection.get_active() and not self._flat_atoms:
                    note = "Select the atoms to draw in the 3D view,\nthen click “Use Current Selection”."
        else:
            image = self._render_preset().apply(self.base, self.depth)
        self._shown = image
        self._shown_pixbuf = _pixbuf(image) if image is not None else None
        self.message.set_text(note or "")
        self.message.set_visible(bool(note))
        self.export_button.set_sensitive(image is not None)
        self.copy_button.set_sensitive(image is not None)
        self.quick_box.set_sensitive(image is not None)
        self._update_movie_info()          # movie: an empty range also blocks the export
        self.canvas.queue_draw()

    def _figure_preview_dpi(self):
        """ The resolution that gives the figure exactly the screen pixels it has in the preview:
            enlarging a smaller picture would blur its lines and text. """
        area = self.canvas.get_allocation()
        zoom = min((area.width - 2 * PREVIEW_MARGIN) / float(self.base.width),
                   (area.height - 2 * PREVIEW_MARGIN) / float(self.base.height))
        return max(30.0, FIGURE_DPI * zoom * self.canvas.get_scale_factor())

    def _on_canvas_size(self, _area, allocation):
        size = (allocation.width, allocation.height)
        if size != self._canvas_size:
            self._canvas_size = size
            if self.mode == "figure" and not self._loading:
                self.schedule_redraw()

    def _on_draw(self, area, cr):
        """ The picture, whole, centered in the space there is. """
        if self._shown_pixbuf is None:
            return False
        width, height = area.get_allocated_width(), area.get_allocated_height()
        w, h = self._shown.size
        zoom = min((width - 2 * PREVIEW_MARGIN) / float(w), (height - 2 * PREVIEW_MARGIN) / float(h))
        if self.mode != "figure":
            zoom = min(zoom, 1.0)
        elif abs(zoom * area.get_scale_factor() - 1.0) < 0.01:
            zoom = 1.0 / area.get_scale_factor()       # drawn for this size: pixel by pixel
        if zoom <= 0:
            return False
        x, y = round((width - w * zoom) / 2.0), round((height - h * zoom) / 2.0)
        cr.rectangle(x, y, w * zoom, h * zoom)
        cr.clip_preserve()
        if self._shown.mode == "RGBA":            # transparency: checkerboard
            cr.set_source_rgb(0.94, 0.94, 0.94)
            cr.fill()
            cr.set_source_rgb(0.80, 0.80, 0.80)
            side = 10
            for i in range(int(w * zoom) // side + 1):
                for j in range(i % 2, int(h * zoom) // side + 1, 2):
                    cr.rectangle(x + i * side, y + j * side, side, side)
            cr.fill()
        cr.save()
        cr.translate(x, y)
        cr.scale(zoom, zoom)
        Gdk.cairo_set_source_pixbuf(cr, self._shown_pixbuf, 0, 0)
        cr.paint()
        cr.restore()
        cr.reset_clip()
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.6)
        cr.set_line_width(1)
        cr.rectangle(x - 0.5, y - 0.5, w * zoom + 1, h * zoom + 1)
        cr.stroke()
        return False

    def refresh(self, thumbnails=True, take_selection=False):
        """ Reads the 3D view again and redraws. """
        if self._busy:
            return
        captured = self.glwidget.capture_screenshot(return_depth=True)
        if captured is None:
            self._say("Could not capture the 3D view.")
            return
        array, self.depth = captured
        resized = (array.shape[1], array.shape[0]) != self.base.size
        self.base = Image.fromarray(array)
        if resized:
            self._fill_sizes()
        if take_selection and self.region_selection.get_active() and self._source() is not None:
            self._flat_atoms = list(self._source().selection_atoms()) or self._flat_atoms
            self._update_region_label()
        if thumbnails:
            self._update_thumbnails()
        self._update_look()
        self.redraw()

    def _on_focus_in(self, *_args):
        if not self._busy and self._play_timer is None:
            GLib.idle_add(self._refresh_idle)
        return False

    def _refresh_idle(self):
        if self.get_realized() and self._play_timer is None:
            self.refresh()
        return False

    # --- live
    def _on_live(self, button):
        if button.get_active() and self._live_timer is None:
            self._live_key, self._live_slow = None, 0
            self._live_timer = GLib.timeout_add(LIVE_INTERVAL_MS, self._live_tick)
        elif not button.get_active() and self._live_timer is not None:
            GLib.source_remove(self._live_timer)
            self._live_timer = None

    def _live_tick(self):
        if self._busy or self._play_timer is not None:
            return True
        key = self._source().state_key()
        if key is None or key == self._live_key:
            return True
        self._live_key = key
        started = time.perf_counter()
        self.refresh(thumbnails=False, take_selection=True)
        elapsed = time.perf_counter() - started
        self._live_slow = self._live_slow + 1 if elapsed > LIVE_MAX_SECONDS else 0
        if self._live_slow >= LIVE_SLOW_LIMIT:
            self._live_timer = None
            self.live.set_active(False)
            self._say("Live was turned off: each update takes {:.1f} s.".format(elapsed))
            return False
        return True

    # ================================================================== movie
    def _fill_movie_objects(self):
        """ Objects with more than one frame; the visible ones first. """
        objects = [(i, v) for i, v in sorted(self.glwidget.vm_session.vm_objects_dic.items()) if len(v.frames) > 1]
        objects.sort(key=lambda item: not getattr(item[1], "active", True))
        self._movie_objects = [v for _i, v in objects]
        for vobject in self._movie_objects:
            self.movie_object.append_text("{} ({} frames{})".format(
                vobject.name, len(vobject.frames), "" if getattr(vobject, "active", True) else ", hidden"))
        if objects:
            self.movie_object.set_active(0)
        else:
            self.mode_buttons["movie"].set_sensitive(False)
            self.mode_buttons["movie"].set_tooltip_text("Needs an object with more than one frame")

    def _select_movie_object(self, vobject):
        for row, candidate in enumerate(self._movie_objects):
            if candidate is vobject:
                self.movie_object.set_active(row)
                return True
        return False

    def _on_movie_object(self, combo):
        count = len(self._movie_objects[combo.get_active()].frames)
        for spin, low, high, value in ((self.first, 0, count - 1, 0), (self.last, 0, count - 1, count - 1),
                                       (self.stride, 1, count, 1)):
            spin.set_range(low, high)
            spin.set_value(value)
        self.frame_scale.set_range(0, count - 1)
        self._show_frame_in_slider()
        self._update_movie_info()

    def _movie_frames(self):
        """ The frames of the movie, or [] when the range is empty. """
        first, last = self.first.get_value_as_int(), self.last.get_value_as_int()
        return list(range(first, last + 1, self.stride.get_value_as_int()))

    def _update_movie_info(self):
        if self.mode != "movie":
            return
        count, fps = len(self._movie_frames()), self.fps.get_value_as_int()
        _memory["fps"], _memory["format"] = fps, self.format.get_active_id()
        if not count:
            text = "The first frame is after the last one."
        elif count > me.MAX_FRAMES:
            text = "{} frames: the limit is {}. Skip more frames.".format(count, me.MAX_FRAMES)
        elif self.format.get_active_id() == "png":
            text = "{} picture{}".format(count, "" if count == 1 else "s")
        else:
            text = "{} frame{}, {:.1f} s".format(count, "" if count == 1 else "s", count / float(fps))
        if self._movie_objects and not getattr(self._movie_objects[self.movie_object.get_active()], "active", True):
            text += ". This object is hidden in the 3D view."
        self.movie_info.set_text(text)
        self.export_button.set_sensitive(0 < count <= me.MAX_FRAMES)

    def _show_frame_in_slider(self):
        before, self._loading = self._loading, True
        self.frame_scale.set_value(int(self.glwidget.vm_session.frame))
        self._loading = before

    def _show_frame(self, frame):
        self.glwidget.vm_session.set_frame(int(frame))
        self.glwidget.queue_draw()
        needs_depth = self._render_preset().needs_depth
        captured = self.glwidget.capture_screenshot(return_depth=needs_depth)
        if captured is None:
            return
        array, self.depth = captured if needs_depth else (captured, self.depth)
        self.base = Image.fromarray(array)
        self.redraw()

    def _on_frame(self, scale):
        if not self._loading and not self._busy:
            self._show_frame(scale.get_value())

    def _on_play(self, button):
        if button.get_active():
            frames = self._movie_frames()
            if frames:
                self._play_frames, self._play_at = frames, 0
                self._play_timer = GLib.timeout_add(1, self._play_tick, priority=GLib.PRIORITY_LOW)
        elif self._play_timer is not None:
            GLib.source_remove(self._play_timer)
            self._play_timer = None
            self.refresh(thumbnails=False)
        icon = "media-playback-pause-symbolic" if self._play_timer else "media-playback-start-symbolic"
        button.get_child().set_from_icon_name(icon, Gtk.IconSize.BUTTON)

    def _play_tick(self):
        """ Shows one frame and schedules the next. Low priority and one at a time: when a frame
            takes longer to draw than its interval the movie plays slower, and the window (its
            Pause button too) still answers. """
        started = time.perf_counter()
        self.frame_scale.set_value(self._play_frames[self._play_at])     # draws it (_on_frame)
        self._play_at = (self._play_at + 1) % len(self._play_frames)
        wait = 1.0 / self.fps.get_value_as_int() - (time.perf_counter() - started)
        self._play_timer = GLib.timeout_add(max(5, int(1000 * wait)), self._play_tick, priority=GLib.PRIORITY_LOW)
        return False

    # ================================================================== figure
    def _flat_options(self):
        listed = self.label_mode.get_active() == 1
        options = {"canvas": self.base.size, "region": "qc" if self.region_qc.get_active() else "selection",
                   "atoms": list(self._flat_atoms), "labels": self.show_labels.get_active(),
                   "label_size": self.label_size.get_value(),
                   "hydrogens": ("all", "polar", "none")[self.hydrogens.get_active()],
                   "monitored": [list(row[1]) for row in self.monitor_store],
                   "monitor_color": _hex_color(self.monitor_color.get_rgba()),
                   "label_atoms": [row[1] for row in self.label_store] if listed else None,
                   "atom_scale": self.atom_size.get_value(), "hydrogen_scale": self.hydrogen_size.get_value(),
                   "colors": "object" if self.flat_colors.get_active() == 1 else "element",
                   "distance_size": self.distance_size.get_value()}
        options.update((key, switch.get_active()) for key, switch in self.flat_depth.items())
        return options

    def _update_region_label(self):
        n = len(self._flat_atoms)
        self.region_selection.set_label("Selected atoms ({})".format(n) if n else "Selected atoms")

    def _on_take_selection(self, _button):
        atoms = self._source().selection_atoms()
        if not atoms:
            self._say("Nothing is selected in the 3D view.")
            return
        self._flat_atoms = list(atoms)
        self._update_region_label()
        self.region_selection.set_active(True)
        self._say("")
        self.redraw()

    def _add_labels(self, indices):
        present = {row[1] for row in self.label_store}
        for i in indices:
            if i not in present:
                self.label_store.append([self._source().describe_atom(i), i])
                present.add(i)
        self.show_labels.set_active(True)
        self.label_mode.set_active(1)          # a list of labels means: label those atoms
        self._say("")
        self.schedule_redraw()

    def _on_add_labels(self, _widget):
        try:
            indices = _parse_indices(self.label_entry.get_text())
        except ValueError:
            indices = []
        if not indices:
            self._say("Type atom numbers as 2034,2037-2040.")
            return
        self.label_entry.set_text("")
        self._add_labels(indices)

    def _on_add_label_selection(self, _button):
        atoms = self._source().selection_atoms()
        if atoms:
            self._add_labels(atoms)
        else:
            self._say("Nothing is selected in the 3D view.")

    def _add_monitor(self, indices):
        indices = tuple(int(i) for i in indices)
        if len(indices) not in (2, 3, 4) or len(set(indices)) != len(indices):
            self._say("A measurement needs 2, 3 or 4 different atoms.")
            return False
        if any(tuple(row[1]) in (indices, indices[::-1]) for row in self.monitor_store):
            self._say("That measurement is already in the list.")
            return False
        self.monitor_store.append([self._source().describe_item(list(indices)), indices])
        self._say("")
        self.schedule_redraw()
        return True

    def _on_add_monitor(self, _widget):
        try:
            indices = [int(x) for x in self.monitor_entry.get_text().replace(" ", "").split("-")]
        except ValueError:
            self._say("Type 2 to 4 atom numbers, as 12-15 or 12-15-18.")
            return
        if self._add_monitor(indices):
            self.monitor_entry.set_text("")

    def _on_add_monitor_picked(self, _button):
        atoms = self._source().picking_atoms()
        if atoms:
            self._add_monitor(atoms)
        else:
            self._say("Pick 2, 3 or 4 atoms in the 3D view (picking mode).")

    def _remove_selected(self, view):
        model, iterator = view.get_selection().get_selected()
        if iterator is not None:
            model.remove(iterator)
            self.schedule_redraw()

    # ================================================================== output
    def _say(self, text, path=None):
        """ Status line; with path, a button to open the folder of the file just written. """
        self.status.set_text(text)
        self.status.set_tooltip_text(path)
        self._saved_path = path
        self.open_folder.set_visible(path is not None)

    def _saved(self, path):
        self._say("Saved {}".format(os.path.basename(path)), path)

    def _on_open_folder(self, _button):
        folder = self._saved_path if os.path.isdir(self._saved_path) else os.path.dirname(self._saved_path)
        try:
            Gio.AppInfo.launch_default_for_uri(GLib.filename_to_uri(folder, None), None)
        except GLib.Error as error:
            self._say("Could not open {}: {}".format(folder, error.message))

    def _capture(self, scale, needs_depth):
        return self.glwidget.capture_screenshot(scale_factor=int(scale), return_depth=needs_depth)

    def _full_size(self):
        """ The picture at the chosen size (image and figure modes). """
        if self.mode == "figure":
            return self._source().render(self._flat_options(), FIGURE_DPI * self._scale())
        return rx.still(self._capture, self._render_preset(), self._scale())

    def _write_picture(self, path):
        try:
            self._full_size().save(path)
        except (rx.ExportError, OSError, ValueError) as error:
            self._say("Not saved: {}".format(error))
            return
        self._saved(path)

    def _default_name(self):
        """ <system tag or object name>, safe for a file name. """
        name = ""
        if self.mode == "movie":
            name = self._movie_objects[self.movie_object.get_active()].name
        elif self._source() is not None:
            try:
                name = self._source().export_info()["tag"]
            except ValueError:
                pass
        name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name or "")
        return name or ("movie" if self.mode == "movie" else "image")

    def _ask_path(self, extension, title):
        """ Save dialog; a free name is suggested. Returns the path or None. """
        folder = _memory["folder"]
        if folder is None and self._source() is not None:
            try:
                folder = self._source().export_info()["folder"]
            except ValueError:
                pass
        if not folder or not os.path.isdir(folder):
            folder = os.getcwd()
        base = name = self._default_name()
        n = 1
        while os.path.exists(os.path.join(folder, name + extension)):
            name, n = "{}_{}".format(base, n), n + 1
        dialog = Gtk.FileChooserDialog(title=title, transient_for=self, action=Gtk.FileChooserAction.SAVE)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_folder(folder)
        dialog.set_current_name(name + extension)
        response, path = dialog.run(), dialog.get_filename()
        dialog.destroy()
        if response != Gtk.ResponseType.OK or not path:
            return None
        _memory["folder"] = os.path.dirname(path)
        root, typed = os.path.splitext(path)
        if extension and typed.lower() != extension:
            path += extension
            if os.path.exists(path):          # not the name the dialog asked about
                self._say("{} already exists: choose another name.".format(os.path.basename(path)))
                return None
        elif not extension and typed:         # a folder name must not look like a file type
            path = root + typed.replace(".", "_")
        return path

    def _on_export(self, _button):
        if self._busy:
            self._cancel = True
            return
        if self.mode == "movie":
            self._export_movie()
            return
        path = self._ask_path(".png", "Export PNG")
        if path:
            self._write_picture(path)

    def _on_quick_save(self, _button):
        try:
            info = self._source().export_info()
        except ValueError as error:
            self._say(str(error))
            return
        if not info["folder"] or not os.path.isdir(info["folder"]):
            self._say("The system has no project folder: set its working folder first.")
            return
        name = self.quick_name.get_text().strip() or info["tag"] or "figure"
        name = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
        self._write_picture(os.path.join(info["folder"], "{}_frame{}.png".format(name, info["frame"])))

    def _on_copy(self, _button):
        try:
            image = self._full_size()
        except (rx.ExportError, ValueError) as error:
            self._say("Not copied: {}".format(error))
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_image(_pixbuf(image))
        clipboard.store()
        self._say("Copied: {} × {} px".format(*image.size))

    def _export_movie(self):
        self.play.set_active(False)
        extension = {key: ext for key, _text, ext in FORMATS}[self.format.get_active_id()]
        path = self._ask_path(extension, "Export Movie")
        if path:
            self.write_movie(path)

    def write_movie(self, path):
        """ Renders and writes the movie; the Export button cancels it meanwhile. """
        session = self.glwidget.vm_session
        count = len(self._movie_objects[self.movie_object.get_active()].frames)
        self._busy, self._cancel = True, False
        self._say("")
        self.status.hide()
        self.progress.set_fraction(0.0)
        self.progress.show()
        self.export_button.set_label("Cancel")
        locked = [self.sidebar, self.transport, self.size, self.live] + list(self.mode_buttons.values())
        locked = [widget for widget in locked if widget.get_sensitive()]
        for widget in locked:
            widget.set_sensitive(False)

        def pump():
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)

        def progress(done, total):
            self.progress.set_fraction(done / float(total))
            self.progress.set_text("Writing the file…" if done == total else "Frame {} of {}".format(done, total))
            pump()
            if self._cancel:
                raise _Cancelled()

        result = None
        try:
            pump()
            result = rx.save_movie(self._capture, self._render_preset(), count, path,
                                   set_frame=lambda i: session.set_frame(int(i)), current_frame=int(session.frame),
                                   first=self.first.get_value_as_int(), last=self.last.get_value_as_int(),
                                   stride=self.stride.get_value_as_int(), fps=self.fps.get_value_as_int(),
                                   scale=self._scale(), progress=progress)
            text = None
        except _Cancelled:
            text = "Canceled: nothing was written."
        except (me.MovieError, rx.ExportError, OSError) as error:
            text = "Not saved: {}".format(error)
        finally:
            self._busy = False
            for widget in locked:
                widget.set_sensitive(True)
            self.export_button.set_label("Export Movie…")
            self.progress.hide()
            self.status.show()
            self.glwidget.queue_draw()
        if text:
            self._say(text)
        else:
            self._saved(result["path"])

    # ================================================================== window
    def _on_key(self, _widget, event):
        control = event.state & Gdk.ModifierType.CONTROL_MASK
        if event.keyval == Gdk.KEY_Escape:
            if self._busy:
                self._cancel = True
            else:
                self.close()
            return True
        if event.keyval == Gdk.KEY_F5:
            self.refresh()
            return True
        if control and event.keyval in (Gdk.KEY_e, Gdk.KEY_E):
            if not self._busy and self.export_button.get_sensitive():
                self._on_export(None)
            return True
        return False

    def _on_delete(self, *_args):
        if self._busy:                 # stop the movie first
            self._cancel = True
            return True
        return False

    def _on_destroy(self, *_args):
        _memory["preset"] = self._current_preset().to_dict()
        for name in ("_redraw_timer", "_live_timer", "_play_timer"):
            timer = getattr(self, name)
            if timer is not None:
                GLib.source_remove(timer)
                setattr(self, name, None)


def open_export_window(image_array, glwidget, depth=None, movie_object=None):
    window = ExportWindow(image_array, glwidget, depth=depth, movie_object=movie_object)
    window.show()
    return window
