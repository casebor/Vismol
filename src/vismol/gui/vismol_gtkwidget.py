#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
#  vismol_gtkwidget.py
#  
#  Copyright 2022 Carlos Eduardo Sequeiros Borja <casebor@gmail.com>
#  
#  This program is free software; you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation; either version 2 of the License, or
#  (at your option) any later version.
#  
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#  
#  You should have received a copy of the GNU General Public License
#  along with this program; if not, write to the Free Software
#  Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston,
#  MA 02110-1301, USA.
#  
#  

from vismol.utils.debug import dprint
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib

from logging import getLogger
from vismol.libgl.vismol_glcore import VismolGLCore
from vismol.gui.filechooser import FileChooser
logger = getLogger(__name__)

from OpenGL.GL import *
import numpy as np
from PIL import Image, ImageFilter, ImageOps, ImageChops
import os
import json
import sys

# [EN] macOS/Quartz fix: GTK3's Quartz backend has a long-standing bug
# where realizing a Gtk.GLArea corrupts Cairo/window compositing for the
# ENTIRE containing NSWindow, leaving it permanently blank (reproduces
# with a bare Gtk.Window containing nothing but a GLArea -- no
# EasyHybrid/Vismol code involved). GTK4 has a real fix (GSK_RENDERER=gl)
# but GTK3 has no equivalent, and running under XQuartz/X11 instead of
# Quartz was also tried and rejected (GTK3's X11 GL path segfaults on
# first draw on macOS). Neither backend has a working GtkGLArea on this
# platform. Worked around by rendering OpenGL OUTSIDE of GTK's own
# compositing entirely on macOS: VismolGTKWidget becomes a plain
# Gtk.DrawingArea there, owning a hidden GLFW window purely to hold an
# OpenGL context that's never attached to any GTK/AppKit view (see
# _OffscreenGLContext below); the finished frame is read back with
# glReadPixels and blitted into the DrawingArea's Cairo context. Linux/
# Windows are completely unaffected -- this constant is decided once, at
# import time, and every macOS-only code path below is gated behind it.
_IS_MACOS = sys.platform == "darwin"
_WidgetBase = Gtk.GLArea

if _IS_MACOS:
    import glfw
    import cairo
    _WidgetBase = Gtk.DrawingArea

    class _OffscreenGLContext:
        """ Owns a hidden GLFW window purely to hold an OpenGL 3.3 core
            context -- never shown, never attached to any GTK/AppKit view,
            so it never touches GTK's Quartz compositing.

            [EN] 2026-09-28 BUG FIX (macOS report: "black molecular view
            after resizing"): rendering used to go to the hidden window's
            DEFAULT framebuffer, resized with glfw.set_window_size() --
            which is asynchronous on macOS, so the first draw after a
            resize rendered/read back a framebuffer that did not have the
            new size yet (black view until some later interaction). Now
            everything renders into our own framebuffer object whose
            color/depth renderbuffers are (re)allocated synchronously at
            the widget's size in resize(); the hidden window's own size
            no longer matters.
        """

        def __init__(self, width, height):
            if not glfw.init():
                raise RuntimeError("Failed to initialize GLFW for the offscreen macOS GL context.")
            glfw.window_hint(glfw.VISIBLE, glfw.FALSE)
            glfw.window_hint(glfw.CONTEXT_VERSION_MAJOR, 3)
            glfw.window_hint(glfw.CONTEXT_VERSION_MINOR, 3)
            glfw.window_hint(glfw.OPENGL_PROFILE, glfw.OPENGL_CORE_PROFILE)
            glfw.window_hint(glfw.OPENGL_FORWARD_COMPAT, glfw.TRUE)
            glfw.window_hint(glfw.DEPTH_BITS, 24)
            glfw.window_hint(glfw.ALPHA_BITS, 8)
            self._window = glfw.create_window(max(int(width), 1), max(int(height), 1),
                                               "", None, None)
            if not self._window:
                glfw.terminate()
                raise RuntimeError("Failed to create the hidden GLFW window for the offscreen macOS GL context.")
            self._framebuffer  = None
            self._color_buffer = None
            self._depth_buffer = None
            self._fb_size      = (0, 0)

        def make_current(self):
            """ Makes the context current AND binds our framebuffer (once
                it exists), so every caller -- the draw path, but also
                capture_screenshot() -- renders into / reads from it. """
            if self._window is None:
                return
            glfw.make_context_current(self._window)
            if self._framebuffer is not None:
                glBindFramebuffer(GL_FRAMEBUFFER, self._framebuffer)

        def resize(self, width, height):
            """ Ensures the framebuffer exists and has exactly width x
                height color (RGBA8) + depth (24 bit) storage; the storage
                is only reallocated when the size actually changes. Leaves
                the framebuffer bound. """
            if self._window is None:
                return
            width, height = max(int(width), 1), max(int(height), 1)
            glfw.make_context_current(self._window)
            if self._framebuffer is None:
                self._framebuffer  = glGenFramebuffers(1)
                self._color_buffer = glGenRenderbuffers(1)
                self._depth_buffer = glGenRenderbuffers(1)
            glBindFramebuffer(GL_FRAMEBUFFER, self._framebuffer)
            if (width, height) == self._fb_size:
                return
            glBindRenderbuffer(GL_RENDERBUFFER, self._color_buffer)
            glRenderbufferStorage(GL_RENDERBUFFER, GL_RGBA8, width, height)
            glBindRenderbuffer(GL_RENDERBUFFER, self._depth_buffer)
            glRenderbufferStorage(GL_RENDERBUFFER, GL_DEPTH_COMPONENT24, width, height)
            glBindRenderbuffer(GL_RENDERBUFFER, 0)
            glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
                                      GL_RENDERBUFFER, self._color_buffer)
            glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_DEPTH_ATTACHMENT,
                                      GL_RENDERBUFFER, self._depth_buffer)
            status = glCheckFramebufferStatus(GL_FRAMEBUFFER)
            if status != GL_FRAMEBUFFER_COMPLETE:
                self._fb_size = (0, 0)
                raise RuntimeError("Offscreen macOS framebuffer incomplete (status 0x{:x}) "
                                   "at {}x{}".format(int(status), width, height))
            self._fb_size = (width, height)

        def close(self):
            """ Deletes the framebuffer/renderbuffers and destroys the
                hidden window (connected to the widget's "destroy"). Safe
                to call more than once. """
            if self._window is None:
                return
            try:
                glfw.make_context_current(self._window)
                glBindFramebuffer(GL_FRAMEBUFFER, 0)
                if self._framebuffer is not None:
                    glDeleteFramebuffers(1, [self._framebuffer])
                    glDeleteRenderbuffers(2, [self._color_buffer, self._depth_buffer])
            except Exception as error:
                logger.debug("offscreen GL cleanup failed: {}".format(error))
            finally:
                self._framebuffer = self._color_buffer = self._depth_buffer = None
                self._fb_size = (0, 0)
                glfw.destroy_window(self._window)
                self._window = None


def _patch_gl_line_width():
    """ Apple's GL only guarantees glLineWidth(1.0) under a core profile
        (GL_ALIASED_LINE_WIDTH_RANGE is commonly just [1.0, 1.0]). The
        codebase calls glLineWidth() with wider values (2-5) in ~34
        places across glaxis.py, representations.py and selection_box.py
        for the axis gizmo, selection box and wire representations.
        Rather than edit every call site, patched centrally here: every
        one of those modules does "from OpenGL import GL" and calls
        GL.glLineWidth(...), i.e. they all look up the function by
        attribute on the *same shared* OpenGL.GL module object at call
        time rather than binding their own copy at import time -- so
        patching that one attribute once covers every call site. Not
        gated to macOS: it's purely defensive (clamps the requested
        width to whatever the driver actually reports), a no-op on
        Linux/Mesa/NVIDIA where the supported range is normally wide.
    """
    from OpenGL import GL

    if getattr(GL.glLineWidth, "_vismol_patched", False):
        return

    original_glLineWidth = GL.glLineWidth

    def _clamped_glLineWidth(width):
        try:
            lo, hi = GL.glGetFloatv(GL.GL_ALIASED_LINE_WIDTH_RANGE)
            # [EN] 2026-09-28: in a FORWARD-COMPATIBLE core context (what
            # the macOS offscreen GLFW context must request) wide lines are
            # removed by the spec -- any width > 1.0 is GL_INVALID_VALUE --
            # yet some drivers still report a wide ALIASED range there
            # (found running the macOS code path on Mesa: range [1, 255],
            # glLineWidth(5.48) -> GLError 1281). Cap at 1.0 in that case.
            # Linux Gtk.GLArea contexts are not forward-compatible, so
            # nothing changes there.
            flags = GL.glGetIntegerv(GL.GL_CONTEXT_FLAGS)
            if int(flags) & GL.GL_CONTEXT_FLAG_FORWARD_COMPATIBLE_BIT:
                hi = min(hi, 1.0)
            width = min(max(width, lo), hi)
        except Exception:
            pass
        return original_glLineWidth(width)

    _clamped_glLineWidth._vismol_patched = True
    GL.glLineWidth = _clamped_glLineWidth


class VismolGTKWidget(_WidgetBase):
    """ Object that contains the GLArea from GTK3+ (Gtk.GLArea on Linux/
        Windows; a plain Gtk.DrawingArea + offscreen GLFW context on
        macOS, see _IS_MACOS above). It needs a vertex and shader to be
        created, maybe later I"ll add a function to change the shaders.
    """

    def __init__(self, vismol_session=None, width=640.0, height=420.0):
        """ Class initialiser
        """
        super(VismolGTKWidget, self).__init__()
        # [EN] BUG FIX (real-world report: the app crashes/quits silently
        # on macOS, with the actual GtkGLArea widget suspected as the
        # cause). This widget's GL context was never given an explicit
        # required version -- meaning it relied entirely on GTK's own
        # DEFAULT context-negotiation behaviour, which on Linux/Mesa
        # tends to hand back something recent enough to run our
        # #version 330 shaders (geometry shaders, needed for the double/
        # triple bond rendering worked on earlier -- require OpenGL 3.2+
        # core) without ever being asked explicitly. macOS has NO
        # compatibility profile for OpenGL 3+ at all (confirmed via
        # Apple's own developer forums/documentation: only a "Legacy"
        # profile capped at the pre-3.2 feature set, or a strict Core
        # profile, nothing in between) -- so without requesting the
        # right version/profile up front, GTK's quartz backend may
        # negotiate a context our shaders can't actually use, or fail to
        # realize a usable context at all. set_required_version(3, 3)
        # asks for exactly what #version 330 needs, on every platform,
        # instead of leaving it to a default that happens to work on
        # Linux by coincidence rather than by being explicitly correct.
        if _IS_MACOS:
            self._gl_initialized = False
            self._gl_ctx = _OffscreenGLContext(width, height)
            # [EN] 2026-09-28 BUG FIX: GL used to be initialized only on the
            # first "draw" -- anything touching vm_glcore before that (e.g.
            # easyhybrid.py loading a file passed on the command line right
            # after the window is created) hit "VismolGLCore has no
            # attribute 'model_mat'". Gtk.GLArea initializes on "realize"
            # on Linux/Windows; do the same here.
            self.connect("realize", lambda *args: self._ensure_gl_initialized_macos())
            self.connect("draw", self._draw_macos)
            self.connect("size-allocate", self._size_allocate_macos)
            self.connect("destroy", lambda *args: self._gl_ctx.close())
            # vismol_glcore.initialize() calls these on self.parent_widget
            # expecting the real Gtk.GLArea API -- no-op instance-level
            # shims here since the offscreen GLFW window is always
            # created with depth+alpha already (see _OffscreenGLContext).
            # Instance-level (not class-level) so Linux/Windows, which
            # never enters this branch, keeps using the real Gtk.GLArea
            # methods untouched.
            self.set_has_depth_buffer = lambda *args, **kwargs: None
            self.set_has_alpha        = lambda *args, **kwargs: None
        else:
            self.set_required_version(3, 3)
            self.connect("realize", self.initialize)
            self.connect("render", self.render)
            self.connect("resize", self.reshape)
        _patch_gl_line_width()
        self.connect("key-press-event", self.key_pressed)
        self.connect("key-release-event", self.key_released)
        self.connect("button-press-event", self.mouse_pressed)
        self.connect("button-release-event", self.mouse_released)
        self.connect("motion-notify-event", self.mouse_motion)
        self.connect("scroll-event", self.mouse_scroll)
        self.grab_focus()
        self.set_events(self.get_events() | Gdk.EventMask.SCROLL_MASK
                        | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.POINTER_MOTION_HINT_MASK
                        | Gdk.EventMask.KEY_PRESS_MASK | Gdk.EventMask.KEY_RELEASE_MASK)
        if _IS_MACOS:
            # [EN] 2026-09-28 (macOS report: two-finger trackpad clipping
            # ignored) -- GTK3/Quartz delivers trackpad scrolling only as
            # SMOOTH events (fractional deltas), which mouse_scroll() used
            # to drop. Requested on macOS only: on Linux, without this
            # mask, GTK keeps delivering the plain UP/DOWN events every
            # mouse wheel and touchpad already works with today.
            self.set_events(self.get_events() | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self._scroll_remainder = 0.0
        self._scroll_modifiers = None
        # self.vm_objects_list_store = Gtk.ListStore(bool,  # visible? 
        #                                            str,  # id
        #                                            str,  # name
        #                                            str,  # num of atoms
        #                                            str)  # num of frames
        self.vm_selection_modes_list_store = Gtk.ListStore(str)
        self.vm_session = vismol_session
        self.vm_glcore = VismolGLCore(self, vismol_session, width, height)
        self.glmenu_bg = None
        self.glmenu_sele = None
        self.glmenu_obj = None
        self.glmenu_pick = None
        self.filechooser = None
        self.selection_box_frame = None
    
    def initialize(self, widget):
        """ Enables the buffers and other charasteristics of the OpenGL context.
            sets the initial projection and view matrix
            
            self.flag -- Needed to only create one OpenGL program, otherwise a bunch of
                         programs will be created and use system resources. If the OpenGL
                         program will be changed change this value to True
        """
        if self.get_error() != None:
            # [EN] BUG FIX (real-world report: the app crashes/quits
            # silently on macOS, GtkGLArea suspected): this used to
            # report the error ONLY via dprint() -- which is SILENT
            # unless the EASYHYBRID_DEBUG=1 environment variable happens
            # to be set (see vismol/utils/debug.py) -- and then call
            # Gtk.main_quit() immediately, closing the whole application
            # with literally no visible explanation at all. Whatever the
            # underlying GL context failure actually was (e.g. exactly
            # the kind of version/profile mismatch set_required_version()
            # above is now meant to prevent) was completely invisible to
            # anyone not already running with that debug flag on --
            # indistinguishable from the app just silently dying for no
            # reason. Now always printed (not gated behind the debug
            # flag) before quitting, so at minimum the terminal shows
            # WHY, instead of nothing.
            error = self.get_error()
            print("FATAL: OpenGL context could not be created -- EasyHybrid cannot start.")
            print("  args:   ", error.args if error is not None else None)
            print("  code:   ", error.code if error is not None else None)
            print("  domain: ", error.domain if error is not None else None)
            print("  message:", error.message if error is not None else None)
            print("This usually means the GTK GLArea widget could not negotiate an OpenGL "
                  "3.3+ core context with your system's graphics driver. On macOS in "
                  "particular, this is a known area of difficulty for GTK3's own OpenGL "
                  "support -- see https://gitlab.gnome.org/GNOME/gtk (GTK3 quartz/macOS "
                  "backend) for the current state of this.")
            Gtk.main_quit()
            return
        self.vm_glcore.initialize()
    
    def reshape(self, widget, width, height):
        """ Resizing function, takes the widht and height of the widget
            and modifies the view in the camera acording to the new values
        
            Keyword arguments:
            widget -- The widget that is performing resizing
            width -- Actual width of the window
            height -- Actual height of the window
        """
        self.vm_glcore.resize_window(width, height)
        self.queue_draw()
    
    def render(self, area, context):
        """ This is the function that will be called everytime the window
            needs to be re-drawed.
        """
        self.vm_glcore.render()

    if _IS_MACOS:
        def _draw_macos(self, widget, cr):
            """ macOS-only draw path (Gtk.DrawingArea "draw"/Cairo signal),
                replacing the realize/render/resize trio used by
                Gtk.GLArea on Linux/Windows -- see the _IS_MACOS comment
                near the top of this file for why. Makes the offscreen
                GLFW context current, resizes it to match this widget's
                current allocation, renders the exact same scene via
                vm_glcore.render(), reads the finished frame back with
                glReadPixels, and blits it into the DrawingArea's Cairo
                context.
            """
            width  = self.get_allocated_width()
            height = self.get_allocated_height()
            if width <= 0 or height <= 0:
                return True

            # context current + framebuffer allocated at THIS size, bound
            self._gl_ctx.resize(width, height)
            self._ensure_gl_initialized_macos()
            # keep the camera/projection in step with the exact size being
            # rendered (size-allocate may not have run yet for this frame)
            self.vm_glcore.resize_window(width, height)
            # [EN] BUG FIX (macOS trackpad zoom appeared to drift the
            # molecule sideways): resizing the offscreen framebuffer (now
            # our own FBO, see _OffscreenGLContext.resize(); originally the
            # hidden GLFW window) does NOT touch the GL viewport -- unlike
            # Gtk.GLArea on Linux/Windows, which re-applies it for you on
            # every resize.
            # Without this call the viewport stayed stuck at whatever size
            # the hidden window had when _OffscreenGLContext was first
            # created (the widget's construction-time default, 640x420),
            # while vm_glcore.resize_window() (called from
            # _size_allocate_macos) kept the CAMERA's aspect ratio/width/
            # height/center_x/center_y correctly up to date for the real,
            # current window size. That mismatch between the projection
            # math (correct, current size) and the actual rasterization
            # viewport (stale, old size) is forgiving for rotate (angle-
            # only) but shows up as a sideways shift specifically while
            # dollying the camera in/out during zoom.
            glViewport(0, 0, width, height)
            self.vm_glcore.render()
            glFinish()
            data = glReadPixels(0, 0, width, height, GL_RGBA, GL_UNSIGNED_BYTE)

            image = np.frombuffer(data, dtype=np.uint8).reshape((height, width, 4))
            # OpenGL's origin is bottom-left, Cairo/screen origin is top-left.
            image = np.flip(image, axis=0)
            # Cairo's ARGB32 format is 4-byte-per-pixel B,G,R,A in memory
            # on little-endian (Apple Silicon is LE); background/geometry
            # in this view are always fully opaque, so straight vs.
            # premultiplied alpha makes no visible difference here.
            bgra = np.ascontiguousarray(image[:, :, [2, 1, 0, 3]])

            surface = cairo.ImageSurface.create_for_data(
                bytearray(bgra.tobytes()), cairo.FORMAT_ARGB32, width, height, width * 4)
            cr.set_source_surface(surface, 0, 0)
            cr.paint()
            return True

        def _ensure_gl_initialized_macos(self):
            """ One-time vm_glcore.initialize() inside the offscreen
                context (from "realize" or, at the latest, the first draw). """
            if self._gl_initialized:
                return
            if self._gl_ctx._framebuffer is None:
                self._gl_ctx.resize(max(self.get_allocated_width(), 1),
                                    max(self.get_allocated_height(), 1))
            else:
                self._gl_ctx.make_current()
            self._gl_initialized = True
            self.vm_glcore.initialize()

        def _size_allocate_macos(self, widget, allocation):
            """ macOS-only resize path (Gtk.DrawingArea "size-allocate"
                signal), equivalent to reshape() used by Gtk.GLArea on
                Linux/Windows -- updates the camera/projection to match
                the new size and asks for a redraw.
            """
            if allocation.width <= 0 or allocation.height <= 0:
                return
            self.vm_glcore.resize_window(allocation.width, allocation.height)
            self.queue_draw()

    def mouse_pressed(self, widget, event):
        """ Function doc """
        if _IS_MACOS:
            self.vm_glcore.mouse_pressed(event.button, event.x, event.y, event.state)
        else:
            self.vm_glcore.mouse_pressed(event.button, event.x, event.y)
    
    def mouse_released(self, widget, event):
        """ Function doc """
        if _IS_MACOS:
            self.vm_glcore.mouse_released(event.button, event.x, event.y, event.state)
        else:
            self.vm_glcore.mouse_released(event.button, event.x, event.y)
    
    def mouse_motion(self, widget, event):
        """ Function doc """
        if _IS_MACOS:
            self.vm_glcore.mouse_motion(event.x, event.y, event.state)
        else:
            self.vm_glcore.mouse_motion(event.x, event.y)
    
    def mouse_scroll(self, widget, event):
        """ Function doc
        """
        if event.direction == Gdk.ScrollDirection.SMOOTH:
            self._mouse_scroll_smooth(event)
            return
        # a discrete wheel event discards any partial trackpad movement
        self._scroll_remainder = 0.0
        if event.direction == Gdk.ScrollDirection.UP:
            self.vm_glcore.mouse_scroll(1)
        if event.direction == Gdk.ScrollDirection.DOWN:
            self.vm_glcore.mouse_scroll(-1)
    
    def _mouse_scroll_smooth(self, event):
        """ [EN] 2026-09-28 (macOS report): trackpad SMOOTH scroll ->
            the same discrete steps as the mouse wheel. Fractional vertical
            movement is accumulated until a whole step is reached (so slow
            and fast swipes both work and nothing is lost); horizontal,
            invalid, non-finite and zero deltas are ignored. GDK positive
            delta_y (fingers moving up / content down) maps to the core's
            "down" (-1), matching Gdk.ScrollDirection.DOWN on a wheel.

            Ctrl/Shift are taken from event.state for THIS event only (the
            core's ctrl/shift flags are otherwise driven by key handlers
            that only exist for the LEFT keys) and restored afterwards, so
            e.g. Control_R can never leave the flag stuck on. Changing the
            modifier combination mid-gesture resets the remainder, so a
            leftover fraction never leaks into a different action.
        """
        try:
            valid, delta_x, delta_y = event.get_scroll_deltas()
        except (TypeError, ValueError):
            return
        if not valid or delta_y is None or not np.isfinite(delta_y) or delta_y == 0:
            return

        state = event.state
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if (ctrl, shift) != self._scroll_modifiers:
            self._scroll_modifiers = (ctrl, shift)
            self._scroll_remainder = 0.0

        total = self._scroll_remainder - delta_y
        steps = int(total)                  # truncates toward zero
        # A fast trackpad swipe can report a large accumulated delta in a
        # single event. Applying every step in a tight loop makes the
        # exponentially widening clipping slab jump far beyond useful
        # molecular viewing ranges (and can stall GTK while doing so).
        # Bound each event and discard excess motion; later events continue
        # to provide responsive, predictable zooming.
        applied_steps = max(-4, min(steps, 4))
        self._scroll_remainder = 0.0 if applied_steps != steps else total - steps
        if applied_steps == 0:
            return

        saved_ctrl, saved_shift = self.vm_glcore.ctrl, self.vm_glcore.shift
        self.vm_glcore.ctrl, self.vm_glcore.shift = ctrl, shift
        try:
            direction = 1 if applied_steps > 0 else -1
            for _ in range(abs(applied_steps)):
                self.vm_glcore.mouse_scroll(direction)
        finally:
            self.vm_glcore.ctrl, self.vm_glcore.shift = saved_ctrl, saved_shift

    def _build_glmenu(self, bg_menu=None, sele_menu=None, obj_menu=None, pick_menu=None):
        """ Function doc """
        if bg_menu is not None:
            self.glmenu_bg = Gtk.Menu()
            self.glmenu_bg_toplabel = Gtk.MenuItem(label="background")
            self._build_glmenu_from_dicts(bg_menu, self.glmenu_bg)
            self.glmenu_bg.show_all()
        else:
            self.glmenu_bg = None
        
        if sele_menu is not None:
            self.glmenu_sele = Gtk.Menu()
            self.glmenu_sele_toplabel = Gtk.MenuItem(label="selection")
            self._build_glmenu_from_dicts(sele_menu, self.glmenu_sele)
            self.glmenu_sele.show_all()
        else:
            self.glmenu_sele = None
        
        if pick_menu is not None:
            self.glmenu_pick = Gtk.Menu()
            self.glmenu_pick_toplabel = Gtk.MenuItem(label="picking")
            self.glmenu_pick.append(self.glmenu_pick_toplabel)
            self._build_glmenu_from_dicts(pick_menu, self.glmenu_pick)
            self.glmenu_pick.show_all()
        else:
            self.glmenu_pick = None
        
        if obj_menu is not None:
            self.glmenu_obj = Gtk.Menu()
            self.glmenu_obj_toplabel = Gtk.MenuItem(label="object")
            self.glmenu_obj.append(self.glmenu_obj_toplabel)
            self._build_glmenu_from_dicts(obj_menu, self.glmenu_obj)
            self.glmenu_obj.show_all()
        else:
            self.glmenu_obj = None
     
    def open_file(self, widget):
        """ Function doc """
        if self.filechooser is None:
            self.filechooser = FileChooser()
        filename = self.filechooser.open()
        self.vm_session.load_molecule(filename)
    
    def key_pressed(self, widget, event):
        """ The key_pressed function serves, as the names states, to catch
            events in the keyboard, e.g. letter "l" pressed, "backslash"
            pressed. Note that there is a difference between "A" and "a".
            Here I use a specific handler for each key pressed after
            discarding the CONTROL, ALT and SHIFT keys pressed (usefull
            for customized actions) and maintained, i.e. it"s the same as
            using Ctrl+Z to undo an action.
        """
        try:
            func = getattr(self, "_pressed_" + Gdk.keyval_name(event.keyval))
            func()
        except AttributeError as ae:
            logger.debug("Press key {} has not been assigned to a handler "\
                         "yet".format(Gdk.keyval_name(event.keyval)))
    
    def key_released(self, widget, event):
        """ Used to indicates a key has been released.
        """
        try:
            func = getattr(self, "_released_" + Gdk.keyval_name(event.keyval))
            func()
        except AttributeError as ae:
            logger.debug("Release key {} has not been assigned to a handler "\
                         "yet".format(Gdk.keyval_name(event.keyval)))
    
    def _pressed_Escape(self):
        """ Function doc """
        self.quit()
    
    def _pressed_Right(self):
        """ Function doc """
        self.vm_session.forward_frame()
        self.queue_draw()

    def _released_Right(self):
        """ Function doc """
        pass
    
    def _pressed_Left(self):
        """ Function doc """
        self.vm_session.reverse_frame()
        self.queue_draw()
    
    def _released_Left(self):
        """ Function doc """
        pass
    
    def _pressed_Control_L(self):
        """ Function doc """
        self.vm_glcore.ctrl = True
    
    def _released_Control_L(self):
        """ Function doc """
        self.vm_glcore.ctrl = False
    
    def _pressed_Shift_L(self):
        """ Function doc """
        self.vm_glcore.shift = True
    
    def _released_Shift_L(self):
        """ Function doc """
        self.vm_glcore.shift = False

    if _IS_MACOS:
        # [EN] macOS trackpad fix: camera panning is bound to a
        # middle-mouse-button drag (vismol_glcore.py), but MacBook
        # trackpads have no middle button and no default gesture that
        # emulates one -- panning was effectively unreachable from a
        # trackpad. Holding Cmd while right-dragging (Cmd + two-finger-
        # drag on a trackpad) now also triggers pan (see
        # VismolGLCore.mouse_pressed's "and not self.cmd"/"or (... and
        # self.cmd ...)" gating), matching PyMOL's own Cmd+Right =
        # translate convention on macOS. Which keyval GTK reports for the
        # Cmd key can vary by GTK version/backend/keymap (only Meta_L was
        # actually observed on the tested setup); all four are wired as
        # cheap insurance. Gated to macOS only -- Meta_L/Super_L are real,
        # occasionally-bound X11 keysyms on Linux, so leaving these
        # handlers undefined there guarantees zero behavior change.
        def _pressed_Meta_L(self):
            """ Function doc """
            self.vm_glcore.cmd = True

        def _released_Meta_L(self):
            """ Function doc """
            self.vm_glcore.cmd = False

        _pressed_Meta_R  = _pressed_Meta_L
        _released_Meta_R = _released_Meta_L
        _pressed_Super_L  = _pressed_Meta_L
        _released_Super_L = _released_Meta_L
        _pressed_Super_R  = _pressed_Meta_L
        _released_Super_R = _released_Meta_L

    # [EN] Builder keyboard shortcuts ('a'/'d'/'b') -- only act while
    # Builder editing mode is on (builder_atom_mode), so these letter
    # keys don't hijack anything when the Builder isn't in use (e.g. if
    # 'a'/'b'/'d' end up wanted for some other, non-Builder shortcut
    # later, or are just typed for an unrelated reason). See
    # gui/windows/builder/click_mode.py for what each one does.
    def _pressed_a(self):
        """ Builder: switch to the "add atom" tool (plain click places a
        new atom) -- also the default tool whenever Builder mode is
        first turned on. """
        if getattr ( self.vm_session, "builder_atom_mode", False ):
            from gui.windows.builder.click_mode import set_tool
            set_tool ( self.vm_session, "add" )
            dprint ( "Builder: tool = add atom" )

    def _pressed_d(self):
        """ Builder: switch to the "delete atom" tool (plain click
        removes the clicked atom). """
        if getattr ( self.vm_session, "builder_atom_mode", False ):
            from gui.windows.builder.click_mode import set_tool
            set_tool ( self.vm_session, "delete" )
            dprint ( "Builder: tool = delete atom" )

    def _pressed_Delete(self):
        """ [EN] 2026-10-04, Builder: Delete removes the atoms of the
        viewing selection that belong to the object being edited (one undo
        step; click_mode.delete_selected_atoms()). Only while the Builder
        is open; ignored while a text field of the window has the focus. """
        if getattr ( self.vm_session, "builder_target_object", None ) is None:
            return
        main = getattr ( self.vm_session, "main", None )
        window = getattr ( main, "window", None )
        focus = window.get_focus ( ) if window is not None else None
        if isinstance ( focus, ( Gtk.Editable, Gtk.TextView ) ):
            return
        from gui.windows.builder.click_mode import delete_selected_atoms
        msg = delete_selected_atoms ( self.vm_session )
        dprint ( "Builder: {}".format ( msg ) )
        self.queue_draw ( )

    def _pressed_b(self):
        """ Builder: one-shot action -- adds a bond between the two
        atoms currently selected (shift-click two atoms first; see
        click_mode.handle_bond_shortcut() for the exact requirements). """
        if getattr ( self.vm_session, "builder_atom_mode", False ):
            from gui.windows.builder.click_mode import handle_bond_shortcut
            msg = handle_bond_shortcut ( self.vm_session,
                    bond_order = getattr ( self.vm_session, "builder_bond_order", 1 ),
                    aromatic   = getattr ( self.vm_session, "builder_bond_aromatic", False ) )
            dprint ( "Builder: {}".format ( msg ) )
            self.queue_draw ( )
    
    def _selection_type_picking(self, widget):
        if self.selection_box_frame:
            self.selection_box_frame.change_toggle_button_selecting_mode_status(True)
        else:
            self.vm_session.picking_selection_mode = True
        self.queue_draw()
    
    def _selection_type_viewing(self, widget):
        if self.selection_box_frame:
            self.selection_box_frame.change_toggle_button_selecting_mode_status(False)
        else:
            self.vm_session.picking_selection_mode = False
        self.queue_draw()
    
    def quit(self):
        logger.info("Thanks for using our software :). Quitting Vismol.")
        Gtk.main_quit()
    
    def _viewing_selection_mode_atom(self, widget):
        self.vm_session.viewing_selection_mode(sel_type="atom")
    
    def _viewing_selection_mode_residue(self, widget):
        self.vm_session.viewing_selection_mode(sel_type="residue")
    
    def _viewing_selection_mode_chain(self, widget):
        self.vm_session.viewing_selection_mode(sel_type="chain")
    
    def menu_show_dots(self, widget):
        self.vm_session.show_or_hide(rep_type="dots", show=True)
    
    def menu_hide_dots(self, widget):
        self.vm_session.show_or_hide(rep_type="dots", show=False)
    
    def menu_show_lines(self, widget):
        self.vm_session.show_or_hide(rep_type="lines", show=True)
    
    def menu_hide_lines(self, widget):
        self.vm_session.show_or_hide(rep_type="lines", show=False)
    
    def menu_show_nonbonded(self, widget):
        self.vm_session.show_or_hide(rep_type="nonbonded", show=True)
    
    def menu_hide_nonbonded(self, widget):
        self.vm_session.show_or_hide(rep_type="nonbonded", show=False)
    
    def menu_show_impostor(self, widget):
        self.vm_session.show_or_hide(rep_type="impostor", show=True)
    
    def menu_hide_impostor(self, widget):
        self.vm_session.show_or_hide(rep_type="impostor", show=False)
    
    def menu_show_spheres(self, widget):
        self.vm_session.show_or_hide(rep_type="spheres", show=True)
    
    def menu_hide_spheres(self, widget):
        self.vm_session.show_or_hide(rep_type="spheres", show=False)
    
    def menu_show_sticks(self, widget):
        self.vm_session.show_or_hide(rep_type="sticks", show=True)
    
    def menu_hide_sticks(self, widget):
        self.vm_session.show_or_hide(rep_type="sticks", show=False)
    
    def invert_selection(self, widget):
        self.vm_session.selections[self.vm_session.current_selection].invert_selection()
    
    def insert_glmenu(self, bg_menu=None, sele_menu=None, obj_menu=None, pick_menu=None):
        """ Function doc """
        if bg_menu is None:
            """ Standard Bg Menu"""
            bg_menu = {"Open File": ["MenuItem", self.open_file],
                       "separator": ["separator", None],
                       "Selection Mode": ["submenu",
                                            {"by atom": ["MenuItem", self._viewing_selection_mode_atom],
                                             "by residue": ["MenuItem", self._viewing_selection_mode_residue],
                                             "by chain": ["MenuItem", self._viewing_selection_mode_chain],
                                            }
                                         ],
                       "Selection Type": ["submenu",
                                            {"viewing": ["MenuItem", self._selection_type_viewing],
                                             "picking": ["MenuItem", self._selection_type_picking],
                                            }
                                         ],
                       "separator": ["separator", None],
                       "Quit": ["MenuItem", self.quit],
                      }
        
        if sele_menu is None:
            """ Standard Sele Menu """
            sele_menu = {"Show": ["submenu",
                                    {"dots": ["MenuItem", self.menu_show_dots],
                                     "lines": ["MenuItem", self.menu_show_lines],
                                     "nonbonded": ["MenuItem", self.menu_show_nonbonded],
                                     "sticks": ["MenuItem", self.menu_show_sticks],
                                     "impostor": ["MenuItem", self.menu_show_impostor],
                                     "spheres": ["MenuItem", self.menu_show_spheres],
                                    }
                                 ],
                         "Hide": ["submenu",
                                    {"dots": ["MenuItem", self.menu_hide_dots],
                                     "lines": ["MenuItem", self.menu_hide_lines],
                                     "nonbonded": ["MenuItem", self.menu_hide_nonbonded],
                                     "sticks": ["MenuItem", self.menu_hide_sticks],
                                     "impostor": ["MenuItem", self.menu_hide_impostor],
                                     "spheres": ["MenuItem", self.menu_hide_spheres],
                                    }
                                 ],
                         "separator":["separator", None],
                         "Invert Selection": ["MenuItem", self.invert_selection],
                        }
        
        if obj_menu is None:
            """ Standard Obj Menu"""
            obj_menu = {"Show": ["submenu",
                                    {"dots": ["MenuItem", None],
                                     "lines": ["MenuItem", None],
                                     "nonbonded": ["MenuItem", None],
                                    }
                                ],
                        "Hide": ["submenu",
                                    {"dots": ["MenuItem", None],
                                     "lines": ["MenuItem", None],
                                     "nonbonded": ["MenuItem", None],
                                    }
                                ],
                        "separator":["separator", None],
                        "label": ["submenu",
                                    {"Atom": ["submenu",
                                                {"index": ["MenuItem", None],
                                                 "name": ["MenuItem", None],
                                                 "residue": ["MenuItem", None],
                                                 "chain": ["MenuItem", None],
                                                 }
                                             ],
                                     "Residue": ["submenu",
                                                    {"index": ["MenuItem", None],
                                                     "name": ["MenuItem", None],
                                                     "chain": ["MenuItem", None],
                                                     }
                                                ],
                                     "Chain": ["submenu",
                                                {"name": ["MenuItem", None],
                                                 }
                                              ],
                                    },
                                 ],
                        }
        
        if pick_menu is None:
            """ Standard Sele Menu """
            pick_menu = {"Show": ["submenu",
                                    {"dots": ["MenuItem", None],
                                     "lines": ["MenuItem", None],
                                     "nonbonded": ["MenuItem", None],
                                    }
                                  ],
                         "Hide": ["submenu",
                                    {"dots": ["MenuItem", None],
                                     "lines": ["MenuItem", None],
                                     "nonbonded": ["MenuItem", None],
                                    }
                                  ],
                        }
        
        self._build_glmenu(bg_menu=bg_menu, sele_menu=sele_menu, obj_menu=obj_menu, pick_menu=pick_menu)
    
    def show_gl_menu(self, signals=None, menu_type=None, info=None):
        """ Function doc """
        if menu_type == "bg_menu":
            if self.glmenu_bg:
                self.glmenu_bg.popup(None, None, None, None, 0, 0)
        
        if menu_type == "sele_menu":
            if self.glmenu_sele:
                self.glmenu_sele.popup(None, None, None, None, 0, 0)
        
        if menu_type == "pick_menu":
            if self.glmenu_pick:
                self.glmenu_pick.popup(None, None, None, None, 0, 0)
        
        if menu_type == "obj_menu":
            if self.glmenu_obj:
                self.glmenu_obj_toplabel.set_label(info)
                self.glmenu_obj.popup(None, None, None, None, 0, 0)
    
    def _build_submenus_from_dicts(self, menu_dict):
        """ Function doc """
        menu = Gtk.Menu()
        for key in menu_dict:
            mitem = Gtk.MenuItem(key)
            if menu_dict[key][0] == "submenu":
                menu2 = self._build_submenus_from_dicts(menu_dict[key][1])
                mitem.set_submenu(menu2)
            elif menu_dict[key][0] == "separator":
                mitem = Gtk.SeparatorMenuItem()
            else:
                if menu_dict[key][1] != None:
                    mitem.connect("activate", menu_dict[key][1])
                else:
                    pass
            menu.append(mitem)
        return menu
    
    def _build_glmenu_from_dicts(self, menu_dict, glMenu):
        """ Function doc """
        for key in menu_dict:
            mitem = Gtk.MenuItem(label=key)
            if menu_dict[key][0] == "submenu":
                menu2 = self._build_submenus_from_dicts(menu_dict[key][1])
                mitem.set_submenu(menu2)
            elif menu_dict[key][0] == "separator":
                mitem = Gtk.SeparatorMenuItem()
            else:
                if menu_dict[key][1] != None:
                    mitem.connect("activate", menu_dict[key][1])
                else:
                    pass
            glMenu.append(mitem)
    
    def capture_screenshot(self, scale_factor=1, return_depth=False):
        """ Renders a fresh frame and reads it back from the OpenGL
            framebuffer as a numpy RGBA array (height, width, 4), ready
            to be saved or further processed (e.g. the cartoon filter in
            vismol.gui.export_window).

            Keyword arguments:
            scale_factor -- render at this multiple of the widget's
                             current on-screen resolution (e.g. 2 or 3
                             for a 2x/3x resolution export). Rendering at
                             a higher resolution - rather than upscaling
                             the captured image afterwards - actually
                             produces finer geometry (thinner/smoother
                             lines, circles, text), not just a blurrier
                             enlargement of the same pixels. Default 1
                             captures at the widget's current size.

            return_depth -- also return the scene depth, as
                             VismolGLCore.render_to_image() does: the
                             result is then (image, depth), or None.

            Returns:
            image -- np.uint8 array of shape (height*scale_factor,
                     width*scale_factor, 4), or None if the GL context
                     could not be made current or the offscreen
                     framebuffer (when scale_factor > 1) failed.
        """
        if _IS_MACOS:
            self._gl_ctx.make_current()
        else:
            self.make_current()

            if self.get_error() is not None:
                dprint("Error in OpenGL context")
                return None

        if scale_factor != 1 or return_depth:
            # vm_glcore.render_to_image() handles the offscreen
            # framebuffer at the higher resolution, including rendering
            # into it and restoring every bit of state afterwards.
            return self.vm_glcore.render_to_image(scale_factor, return_depth=return_depth)

        # Render a fresh frame synchronously into this widget's GL
        # context right before reading pixels back, so the capture
        # reflects the current camera/scene state instead of whatever
        # was left in the backbuffer from a previous (possibly partial)
        # draw cycle.
        self.vm_glcore.render()

        width = self.get_allocated_width()
        height = self.get_allocated_height()

        # Mesma garantia de sincronizacao aplicada em vm_glcore.render_to_image
        # -- garante que o desenho terminou de verdade na GPU antes da leitura.
        glFinish()
        data = glReadPixels(0, 0, width, height, GL_RGBA, GL_UNSIGNED_BYTE)

        # Converter para numpy
        image = np.frombuffer(data, dtype=np.uint8)
        image = image.reshape((height, width, 4))

        # Inverter verticalmente (OpenGL tem origem no canto inferior
        # esquerdo; imagens/PNG tem origem no canto superior esquerdo)
        image = np.flip(image, axis=0)
        # np.flip returns a view with negative strides, which PIL/some
        # encoders can choke on - make it a normal contiguous array.
        image = np.ascontiguousarray(image)
        return image

    def save_image(self, filename, scale_factor=1):
        """ Captures the current OpenGL view and saves it as a PNG file.

            Keyword arguments:
            filename -- path (including ".png" extension) where the
                        screenshot will be saved.
            scale_factor -- see capture_screenshot(); 2 or 3 for a
                             2x/3x resolution export, 1 (default) for
                             the widget's current on-screen resolution.

            Returns:
            True on success, False if the capture failed (e.g. invalid
            GL context or offscreen framebuffer error).
        """
        image = self.capture_screenshot(scale_factor=scale_factor)
        if image is None:
            return False

        # Note: this keeps the alpha channel as read from the framebuffer.
        # The GLArea is created with set_has_alpha(True) (see
        # VismolGLCore.initialize()), so background pixels may come back
        # non-opaque depending on the configured background_color alpha.
        # That's preserved here rather than silently flattened, since a
        # transparent-background PNG may be exactly what's wanted (e.g.
        # to drop the molecule into another image/slide).
        img = Image.fromarray(image, mode="RGBA")
        img.save(filename)
        dprint("Imagem salva em {}".format(filename))
        return True

    def open_export_preview(self, movie_object=None):
        """ Captures the current OpenGL view (at screen resolution, for the
            preview) and opens the Export window (vismol.gui.export_window):
            pictures, movies and flat figures. Exporting captures the scene
            again at the chosen size. movie_object: open in Movie mode, with
            this object's trajectory. Returns the window, or None.
        """
        captured = self.capture_screenshot(return_depth=True)
        if captured is None:
            return
        image, depth = captured
        # imported here: export_window itself imports the styles from this module
        from vismol.gui.export_window import open_export_window
        return open_export_window(image, glwidget=self, depth=depth, movie_object=movie_object)



# ---------------------------------------------------------------------------
# Pure image-processing / preset logic (no GTK), so it's testable on its
# own and reusable both for the cheap live preview and the final export.
# ---------------------------------------------------------------------------

FILTER_DEFAULTS = {
    "blur": 1.2,
    "colors": 16,
    "edge_threshold": 50,
    "blend": 0.8,
    # "contour" mode (apply_contour_filter)
    "line_width": 1.5,
    "line_color": [0.05, 0.05, 0.05],
    "inner_lines": True,
    # effects, usable with any style (they need the scene's depth map)
    "ao": False,
    "ao_strength": 0.6,
    "halo": False,
    "transparent_background": False,
}
# Kept as an alias for backwards compatibility with any saved presets
# that still reference the old name.
CARTOON_FILTER_DEFAULTS = FILTER_DEFAULTS

FILTER_MODES = ("none", "contour", "pencil", "outline", "cartoon")

RENDER_PRESETS_DIR = os.path.join(os.environ.get("HOME", "."), ".VisMol", "render_presets")


def apply_outline_filter(img, params, posterize):
    """ PyMOL-style outline post-processing. Mirrors PyMOL's
        ray_trace_mode: mode 1 ("normal color + black outline") is
        posterize=False here, mode 3 ("quantized color + black outline",
        the more cartoon-ish look) is posterize=True.

        Detecting the outline from the source image directly (rather
        than from PyMOL's real depth/normal buffers, which this 2D
        post-process doesn't have access to) means smooth shading
        gradients on a sphere can register as faint false edges. Two
        things keep that under control without needing depth data:
        blurring before edge detection (smooths out the gradual
        shading gradient while keeping the sharp true silhouette), and
        a high enough edge_threshold (the true silhouette's contrast is
        much higher than the residual shading gradient's). Detecting
        edges from the posterized image instead of the blurred original
        was tried and rejected: posterization itself splits each
        sphere's shading into a few flat bands, which then show up as
        extra concentric false-edge rings - worse than the residual
        gradient noise it was meant to fix.

        Keyword arguments:
        img       -- PIL.Image (RGB or RGBA) to process.
        params    -- dict with keys "blur", "colors", "edge_threshold",
                     "blend" (see FILTER_DEFAULTS for ranges/defaults).
                     "colors" is only used when posterize is True.
        posterize -- if True, quantize colors first (PyMOL mode 3 /
                     cartoon look). If False, keep full original colors
                     and shading, just add the outline (PyMOL mode 1).

        Returns:
        A new PIL.Image (RGB) with the effect applied.
    """
    blur = float(params.get("blur", FILTER_DEFAULTS["blur"]))
    colors = int(params.get("colors", FILTER_DEFAULTS["colors"]))
    edge_th = int(params.get("edge_threshold", FILTER_DEFAULTS["edge_threshold"]))
    blend_val = float(params.get("blend", FILTER_DEFAULTS["blend"]))

    base = img.convert("RGB")
    smooth = base.filter(ImageFilter.GaussianBlur(blur))

    if posterize:
        # MAXCOVERAGE preserves saturated, distinct colors much better
        # than the default MEDIANCUT method, which tends to compromise
        # between a sphere's lit/shaded gradient and washes the result
        # out towards gray. dither=0 (Dither.NONE) avoids a visible
        # checkerboard-like speckle pattern that Floyd-Steinberg
        # dithering (the default) leaves in smooth gradient areas like
        # a sphere's shading.
        colored = smooth.quantize(colors=colors, method=Image.MAXCOVERAGE, dither=0).convert("RGB")
    else:
        colored = base

    # Edge mask, detected from the blurred (not posterized - see
    # docstring) image. FIND_EDGES produces HIGH values exactly where
    # there's an edge and LOW (near 0) on flat areas. We want a mask
    # where EDGE pixels are BLACK (0, so they darken via multiply below)
    # and everything else is WHITE (255, neutral under multiply) -
    # getting this polarity backwards (e.g. inverting before
    # thresholding) makes the flat background end up white instead of
    # the edges, which then washes the entire image towards gray in the
    # final blend instead of just outlining the edges.
    edges_raw = smooth.convert("L").filter(ImageFilter.FIND_EDGES)
    edge_mask = edges_raw.point(lambda x: 0 if x >= edge_th else 255).convert("RGB")

    # multiply only darkens where the mask is black (the detected
    # edges), leaving flat/background areas exactly as they were in
    # `colored`. blend_val then controls how strong that outline is,
    # from 0 (no outline) to 1 (fully black outline where detected).
    outlined = ImageChops.multiply(colored, edge_mask)
    return Image.blend(colored, outlined, blend_val)


def contour_mask(depth, inner_lines=True):
    """ Finds the outlines of the scene from its depth map (as returned by
        VismolGLCore.render_to_image(return_depth=True)) instead of from
        the picture's colours, so shading gradients never produce false
        edges. A pixel is on an outline when

        - the depth steps there (silhouettes, one object in front of
          another), or
        - with inner_lines, the surface direction turns sharply (where an
          atom meets its bond, two spheres intersect, the edge of a ribbon).

        Returns a boolean (height, width) array.
    """
    z = depth["distance"]
    background = ~np.isfinite(z)
    if background.all():
        return np.zeros(z.shape, dtype=bool)
    z = np.where(background, z[~background].max() + 1000.0, z).astype(np.float32)
    pixel = depth["pixel_size"] * z                 # Angstrom per pixel, at each depth
    # the step threshold grows with the pixel size so that the curvature of
    # a small, far-away sphere is not mistaken for a step
    threshold = 0.05 + pixel
    edge = np.zeros(z.shape, dtype=bool)
    for axis in (0, 1):
        zp = np.pad(z, [(1, 1) if a == axis else (0, 0) for a in (0, 1)], mode="edge")
        before = np.take(zp, range(0, z.shape[axis]), axis=axis)
        after = np.take(zp, range(2, z.shape[axis] + 2), axis=axis)
        edge |= np.abs(before - 2.0 * z + after) > threshold
    if inner_lines:
        # normals are stored as 128 + 127 * n: neighbours more than ~35
        # degrees apart are a crease
        normal = depth["normals"].astype(np.int16) - 128
        limit = 0.82 * 127.0 * 127.0
        dot = (normal[:, 1:].astype(np.int32) * normal[:, :-1]).sum(-1)
        crease = (dot < limit) & ~background[:, 1:] & ~background[:, :-1]
        edge[:, 1:] |= crease
        edge[:, :-1] |= crease
        dot = (normal[1:].astype(np.int32) * normal[:-1]).sum(-1)
        crease = (dot < limit) & ~background[1:] & ~background[:-1]
        edge[1:] |= crease
        edge[:-1] |= crease
    return edge


def apply_contour_filter(img, depth, params):
    """ Draws outlines found by contour_mask() over img (colours and
        shading untouched). Combined with the "Flat" shading mode this gives
        the illustration look: flat colour + thin dark outline.

        Keyword arguments:
        img    -- PIL.Image (RGB or RGBA), same size as the depth map.
        depth  -- dict from VismolGLCore.render_to_image(return_depth=True).
        params -- "line_width" (pixels at screen resolution; scaled with
                  the export resolution), "line_color" ([r, g, b], 0..1),
                  "inner_lines" (bool).

        Returns:
        A new PIL.Image (RGB).
    """
    base = img.convert("RGB")
    if depth is None or depth["distance"].shape != (base.height, base.width):
        return base
    width = float(params.get("line_width", FILTER_DEFAULTS["line_width"])) * depth.get("scale_factor", 1)
    color = params.get("line_color", FILTER_DEFAULTS["line_color"])
    edge = contour_mask(depth, bool(params.get("inner_lines", True)))
    mask = Image.fromarray((edge * 255).astype(np.uint8))
    # the raw mask is about 2 pixels wide (both sides of each edge)
    grow = int(round(width)) - 2
    if grow >= 1:
        mask = mask.filter(ImageFilter.MaxFilter(2 * ((grow + 1) // 2) + 1))
    mask = mask.filter(ImageFilter.GaussianBlur(0.6))            # antialias
    alpha = np.asarray(mask, dtype=np.float32)[..., None] / 255.0
    alpha = np.clip(alpha * (1.4 if width >= 2 else width * 0.7), 0.0, 1.0)
    rgb = np.asarray(base, dtype=np.float32)
    line = np.array(color[:3], dtype=np.float32) * 255.0
    out = rgb * (1.0 - alpha) + line * alpha
    return Image.fromarray(out.astype(np.uint8), mode="RGB")


def _depth_matches(img, depth):
    return depth is not None and depth["distance"].shape == (img.height, img.width)


def _filled_depth(depth, margin):
    """ The depth map with the background replaced by a finite value
        `margin` Angstrom behind the farthest object. Returns (z, background
        mask), or (None, mask) when the image is all background. """
    z = depth["distance"]
    background = ~np.isfinite(z)
    if background.all():
        return None, background
    return np.where(background, z[~background].max() + margin, z).astype(np.float32), background


def _blur_float(array, sigma):
    """ Gaussian-like blur of a 2D float array: three box blurs done with
        running sums, so the cost does not grow with sigma (PIL's
        GaussianBlur does not take float images). Edges are extended. """
    # three boxes of half-width r have variance r(r+1): solve for sigma
    radius = int(round((np.sqrt(1.0 + 4.0 * sigma * sigma) - 1.0) / 2.0))
    if radius < 1:
        return array.astype(np.float32)
    out = array.astype(np.float64)
    size = 2 * radius + 1
    for axis in (0, 1):
        for _ in range(3):
            pad = [(radius + 1, radius) if a == axis else (0, 0) for a in (0, 1)]
            total = np.cumsum(np.pad(out, pad, mode="edge"), axis=axis)
            n = out.shape[axis]
            out = (np.take(total, range(size, size + n), axis=axis)
                   - np.take(total, range(0, n), axis=axis)) / size
    return out.astype(np.float32)


def ambient_occlusion(depth, radii=(1.2, 3.5)):
    """ Occlusion estimated from the depth map alone (the "depth unsharp
        mask" of Luft, Colditz & Deussen, 2006): a pixel that lies behind
        the average depth of its surroundings sits in a pocket or next to
        something nearer, and receives less ambient light. Two radii (in
        Angstrom) are averaged: contacts between atoms and wider cavities.

        Returns a float32 (height, width) array, 0 = open, 1 = fully occluded.
    """
    z, background = _filled_depth(depth, max(radii))
    if z is None:
        return np.zeros(background.shape, dtype=np.float32)
    pixel = depth["pixel_size"] * float(np.median(z[~background]))   # Angstrom per pixel
    occlusion = np.zeros(z.shape, dtype=np.float32)
    for radius in radii:
        sigma = max(radius / pixel, 1.0)
        behind = (z - _blur_float(z, sigma)) / radius
        # range check: something far in front (several radii) is not an
        # occluder, it merely overlaps in the picture -- fade it out
        occlusion += np.clip(behind, 0.0, 1.0) * np.clip(3.0 - behind, 0.0, 1.0)
    occlusion /= len(radii)
    occlusion[background] = 0.0
    return occlusion


def apply_ambient_occlusion(img, depth, params):
    """ Darkens img where ambient_occlusion() finds pockets and contacts. """
    strength = float(params.get("ao_strength", FILTER_DEFAULTS["ao_strength"]))
    # the raw estimate rarely exceeds ~0.5: stretch it so strength = 1 is strong
    shade = 1.0 - np.clip(2.0 * strength * ambient_occlusion(depth), 0.0, 0.8)
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32) * shade[..., None]
    return Image.fromarray(rgb.astype(np.uint8), mode="RGB")


def apply_depth_halo(img, depth, params):
    """ Depth halo: whatever passes just behind a nearer object fades to
        the background colour next to that object's edge, so overlapping
        layers separate visually (as in VMD/QuteMol-style halos). """
    z, background = _filled_depth(depth, 5.0)
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    if z is None:
        return Image.fromarray(rgb.astype(np.uint8), mode="RGB")
    scale = depth.get("scale_factor", 1)
    # 8-bit depth is enough to tell "clearly nearer" apart, and lets PIL's
    # fast rank filter find the nearest thing around each pixel
    z_min, z_max = float(z.min()), float(z.max())
    span = max(z_max - z_min, 1e-3)
    z8 = Image.fromarray(((z - z_min) / span * 255.0).astype(np.uint8))
    nearest = np.asarray(z8.filter(ImageFilter.MinFilter(2 * int(round(3 * scale)) + 1)), dtype=np.float32)
    gap = (np.asarray(z8, dtype=np.float32) - nearest) * span / 255.0     # Angstrom
    halo = np.clip((gap - 0.6) / 0.6, 0.0, 1.0)       # only behind a clear step
    halo = _blur_float(halo.astype(np.float32), 0.8 * scale)[..., None] * 0.85
    back = np.array(depth.get("background", [1.0, 1.0, 1.0]), dtype=np.float32) * 255.0
    return Image.fromarray((rgb * (1.0 - halo) + back * halo).astype(np.uint8), mode="RGB")


def _max_around(array, radius):
    """ The largest value in the square of +-radius pixels around each pixel. Windows are doubled
        by shifting, so a wide one costs little (PIL's MaxFilter takes ~20 s at 4x resolution). """
    for axis in (0, 1):
        padding = [(radius, radius) if a == axis else (0, 0) for a in (0, 1)]
        out = np.moveaxis(np.pad(array, padding, mode="edge"), axis, 0)
        size, width = 1, 2 * radius + 1
        while size < width:
            step = min(size, width - size)
            out = np.maximum(out[:-step], out[step:])
            size += step
        array = np.moveaxis(out, 0, axis)
    return array


def apply_transparent_background(img, depth, line_width=1.0):
    """ Returns img as RGBA with the background made transparent, also where
        it only shows through: fog, translucent surfaces and soft edges get
        partial alpha, from the opacity measured by
        VismolGLCore._read_opacity(). Over the original background the result
        looks the same as img.

        What the styles draw outside the objects (contour lines) is not in
        that map: it takes the opacity of the object next to it, so that the
        outline of a fogged atom fades with the atom. line_width (pixels at
        screen resolution) tells how far such a line can be from its object.
    """
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    back = np.array(depth.get("background", [1.0, 1.0, 1.0]), dtype=np.float32) * 255.0
    alpha = depth.get("opacity")
    if alpha is None:                  # no opacity map: solid or background
        drawn = np.clip(np.abs(rgb - back).max(-1) / 48.0, 0.0, 1.0)
        alpha = np.where(np.isfinite(depth["distance"]), 1.0, drawn).astype(np.float32)
    else:
        # only where the scene itself has nothing: inside an object the map is right
        ink = (alpha < 1.0 / 255.0) & (rgb != back.round()).any(-1)
        if ink.any():
            near = _max_around(alpha, int(np.ceil((line_width + 2.0) * depth.get("scale_factor", 1))))[ink]
            # the least opacity that explains the colour: a half-dark pixel at the soft edge of a black
            # line is black at 50 %, not grey (which would leave a pale rim over another background)
            color = rgb[ink]
            room = np.where(color < back, back, 255.0 - back)
            alpha = alpha.copy()
            alpha[ink] = np.minimum((np.abs(color - back) / np.maximum(room, 1.0)).max(-1), near)
    # remove the background colour already blended into the picture
    a = np.maximum(alpha, 1e-3)[..., None]
    color = np.clip((rgb - back * (1.0 - a)) / a, 0.0, 255.0)
    out = np.dstack((color, alpha[..., None] * 255.0)).round().astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def apply_pencil_filter(img, depth, params):
    """ Pencil drawing: the contour lines of apply_contour_filter() plus
        diagonal hatching where the surface turns away from a light at the
        upper left (cross-hatched where darkest), over a pale wash of the
        original colours. The tone comes from the normal map, so it does not
        depend on the shading mode the scene was drawn with. """
    base = img.convert("RGB")
    if not _depth_matches(base, depth):
        return base
    scale = depth.get("scale_factor", 1)
    foreground = np.isfinite(depth["distance"])
    normal = (depth["normals"].astype(np.float32) - 128.0) / 127.0
    light = np.array([-0.5, 0.6, 0.62], dtype=np.float32)
    tone = np.clip((normal * light).sum(-1), 0.0, 1.0)
    tone *= 1.0 - np.clip(2.0 * ambient_occlusion(depth), 0.0, 0.8)
    height, width = tone.shape
    yy, xx = np.mgrid[0:height, 0:width]
    period = 6 * scale
    stroke = max(1, int(round(1.3 * scale)))
    hatch = (((xx + yy) % period) < stroke) & (tone < 0.45)
    hatch |= (((xx - yy) % period) < stroke) & (tone < 0.18)
    hatch &= foreground
    ink = _blur_float(hatch.astype(np.float32), 0.45 * scale)[..., None] * 0.75
    rgb = np.asarray(base, dtype=np.float32)
    paper = np.where(foreground[..., None], 255.0 - (255.0 - rgb) * 0.30, rgb)
    line = np.array(params.get("line_color", FILTER_DEFAULTS["line_color"])[:3], dtype=np.float32) * 255.0
    out = Image.fromarray((paper * (1.0 - ink) + line * ink).astype(np.uint8), mode="RGB")
    return apply_contour_filter(out, depth, params)


def apply_cartoon_filter(img, params):
    """ Backwards-compatible alias for apply_outline_filter(img, params,
        posterize=True) - the "cartoon" look (PyMOL ray_trace_mode 3).
    """
    return apply_outline_filter(img, params, posterize=True)


class RenderStylePreset:
    """ A named, JSON-serializable bundle of render/filter parameters.

        This is what lets a user style one frame in the preview window,
        save the preset by name, and later apply that exact same style
        to other frames/screenshots without redoing the sliders by hand.
    """

    def __init__(self, name="default", filter_mode="none", filter_params=None):
        """
        filter_mode -- one of FILTER_MODES:
                       "none"    - no post-processing (raw screenshot).
                       "contour" - outline taken from the scene's depth
                                   (the real geometry); needs the depth
                                   map passed to apply().
                       "pencil"  - contour + hatching (needs depth too).
        filter_params also carries the effects that combine with any
        style: "ao" (ambient occlusion), "halo", "transparent_background".
                       "outline" - PyMOL ray_trace_mode 1 style: original
                                   colors/shading + a black outline.
                       "cartoon" - PyMOL ray_trace_mode 3 style: quantized
                                   ("posterized") colors + a black outline.
        """
        self.name = name
        self.filter_mode = filter_mode if filter_mode in FILTER_MODES else "none"
        self.filter_params = dict(FILTER_DEFAULTS)
        if filter_params:
            self.filter_params.update(filter_params)

    @property
    def cartoon_enabled(self):
        """ Backwards-compatible view of the old boolean flag. """
        return self.filter_mode == "cartoon"

    def to_dict(self):
        return {
            "name": self.name,
            "filter_mode": self.filter_mode,
            "filter_params": self.filter_params,
        }

    @classmethod
    def from_dict(cls, data):
        # Back-compat: presets saved before filter_mode existed only
        # had a "cartoon_enabled" boolean and "cartoon_params".
        if "filter_mode" not in data and "cartoon_enabled" in data:
            mode = "cartoon" if data.get("cartoon_enabled") else "none"
            params = data.get("cartoon_params")
        else:
            mode = data.get("filter_mode", "none")
            params = data.get("filter_params")
        return cls(name=data.get("name", "default"), filter_mode=mode, filter_params=params)

    @property
    def needs_depth(self):
        params = self.filter_params
        return (self.filter_mode in ("contour", "pencil") or bool(params.get("ao"))
                or bool(params.get("halo")) or bool(params.get("transparent_background")))

    def apply(self, img, depth=None):
        """ Returns img with this preset's style and effects applied: RGB,
            or RGBA when "transparent_background" is on. depth (see
            VismolGLCore.render_to_image(return_depth=True)) is needed by
            the "contour"/"pencil" styles and by every effect; without it
            those are skipped.
        """
        params = self.filter_params
        out = img.convert("RGB")
        has_depth = _depth_matches(out, depth)
        if has_depth and params.get("ao"):
            out = apply_ambient_occlusion(out, depth, params)
        if self.filter_mode == "contour":
            out = apply_contour_filter(out, depth, params)
        elif self.filter_mode == "pencil":
            out = apply_pencil_filter(out, depth, params)
        elif self.filter_mode in ("outline", "cartoon"):
            out = apply_outline_filter(out, params, posterize=(self.filter_mode == "cartoon"))
        if has_depth and params.get("halo"):
            out = apply_depth_halo(out, depth, params)
        if has_depth and params.get("transparent_background"):
            out = apply_transparent_background(out, depth, params.get("line_width", FILTER_DEFAULTS["line_width"]))
        return out

    @staticmethod
    def _safe_filename(name):
        keep = "-_ "
        cleaned = "".join(c for c in name if c.isalnum() or c in keep).strip()
        return (cleaned or "preset") + ".json"

    def save(self, presets_dir=RENDER_PRESETS_DIR):
        """ Saves this preset as <presets_dir>/<name>.json (name is
            sanitized for use as a filename). Creates presets_dir if it
            doesn't exist yet.
        """
        os.makedirs(presets_dir, exist_ok=True)
        path = os.path.join(presets_dir, self._safe_filename(self.name))
        with open(path, "w") as f:
            json.dump(self.to_dict(), f, indent=2)
        return path

    @classmethod
    def load(cls, path):
        with open(path, "r") as f:
            data = json.load(f)
        return cls.from_dict(data)

    @staticmethod
    def list_presets(presets_dir=RENDER_PRESETS_DIR):
        """ Returns a sorted list of preset names available in
            presets_dir (the .json extension is stripped). Returns an
            empty list if the directory doesn't exist yet.
        """
        if not os.path.isdir(presets_dir):
            return []
        names = [os.path.splitext(f)[0] for f in os.listdir(presets_dir)
                  if f.endswith(".json")]
        return sorted(names)
