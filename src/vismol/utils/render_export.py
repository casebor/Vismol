#  EasyHybrid: Python interface for QC/MM and molecular simulations using pDynamo3
#
#  One place for exporting the 3D view as an image or a movie. Used by the Export window
#  (vismol.gui.export_window), by the automation API (export, export_image,
#  export_movie) and by the menus. No GTK import: the caller supplies the capture function
#  (VismolGTKWidget.capture_screenshot) and the render preset (RenderStylePreset).
import os

from vismol.utils import movie_export as me

# Same as vismol.gui.vismol_gtkwidget.FILTER_MODES (checked by the tests, which can import it).
STYLES = ("none", "contour", "pencil", "outline", "cartoon")
EFFECTS = ("ao", "halo", "transparent_background")


class ExportError(Exception):
    pass


def still(capture, render, scale=1):
    """The view rendered with `render` (a RenderStylePreset), as a PIL image."""
    from PIL import Image
    captured = capture(scale, render.needs_depth)
    if captured is None:
        raise ExportError("Could not capture the 3D view.")
    array, depth = captured if render.needs_depth else (captured, None)
    return render.apply(Image.fromarray(array), depth)


def save_still(capture, render, path, scale=1):
    path = os.path.abspath(os.path.expanduser(str(path)))
    image = still(capture, render, scale)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    image.save(path)
    return {"path": path, "size": list(image.size)}


def save_movie(capture, render, total, path, set_frame, current_frame,
               first=0, last=None, stride=1, fps=10, scale=1, progress=None):
    """Renders trajectory frames first..last (every stride) and writes the movie.

    set_frame(i) shows frame i; current_frame is restored afterwards (also on error).
    capture(scale, needs_depth) as in still(). progress(done, total) may return False to stop.
    """
    indices = me.frame_indices(total, first, last, stride)
    me.check_output(str(path), len(indices))
    try:
        frames = me.render_frames(indices, set_frame,
                                  lambda needs_depth: capture(scale, needs_depth),
                                  render, progress=progress)
    finally:
        set_frame(current_frame)
    written = me.write_movie(frames, os.path.abspath(os.path.expanduser(str(path))), fps=fps)
    return {"path": written, "frames": len(frames), "fps": int(fps),
            "size": list(frames[0].size) if frames else None}
