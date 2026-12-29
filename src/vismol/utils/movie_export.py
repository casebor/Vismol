#  EasyHybrid: Python interface for QC/MM and molecular simulations using pDynamo3
#
#  Writes a sequence of rendered frames (PIL images) as a movie:
#    .gif          -- Pillow, always available;
#    .mp4 / .webm  -- through the ffmpeg program, when it is installed (not a Python dependency);
#    a folder      -- PNG sequence (frame_0001.png, ...), always available, for any other tool.
#  No GTK import: the capture of the frames is done by the caller (API / dialog).
import os
import shutil
import subprocess

from PIL import Image

MOVIE_FORMATS = ("gif", "mp4", "webm", "png-sequence")
MAX_FRAMES = 1000


class MovieError(Exception):
    pass


def format_of(path):
    """'gif', 'mp4', 'webm' or 'png-sequence' (a path without an extension is a folder)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".gif", ".mp4", ".webm"):
        return ext[1:]
    if ext == "":
        return "png-sequence"
    raise MovieError("Unsupported movie format '{}': use .gif, .mp4, .webm or a folder for PNGs.".format(ext))


def ffmpeg_available():
    return shutil.which("ffmpeg") is not None


def check_output(path, count):
    """Raises MovieError if the movie could not be written: to be called before the slow rendering."""
    kind = format_of(path)
    if count > MAX_FRAMES:
        raise MovieError("{} frames is too many (limit {}): use a larger stride.".format(count, MAX_FRAMES))
    if kind in ("mp4", "webm") and not ffmpeg_available():
        raise MovieError("Writing {} needs the ffmpeg program (not found on PATH). "
                         "Install it, or export a PNG sequence (a folder path) or a .gif.".format(kind))
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as error:
        raise MovieError("Cannot create the folder {}: {}".format(folder, error.strerror))
    if not os.access(folder, os.W_OK):
        raise MovieError("Cannot write in the folder {}.".format(folder))
    return kind


def write_movie(frames, path, fps=10, loop=0):
    """Writes the frames (list of PIL RGB images, all the same size) to path.

    Returns the path written (for a PNG sequence, the folder).
    """
    frames = list(frames)
    if not frames:
        raise MovieError("No frames to write.")
    kind = check_output(path, len(frames))
    fps = max(1, int(fps))

    if kind == "png-sequence":
        os.makedirs(path, exist_ok=True)
        for i, frame in enumerate(frames, 1):
            frame.save(os.path.join(path, "frame_{:04d}.png".format(i)))
        return path

    if kind == "gif":
        palette = [f.convert("P", palette=Image.ADAPTIVE) for f in frames]
        palette[0].save(path, save_all=True, append_images=palette[1:],
                        duration=int(round(1000.0 / fps)), loop=int(loop), optimize=False)
        return path

    # mp4 / webm: pipe raw RGB frames into ffmpeg
    width, height = frames[0].size
    width, height = width - width % 2, height - height % 2     # yuv420p needs even sizes
    codec = ["-c:v", "libx264", "-pix_fmt", "yuv420p"] if kind == "mp4" else ["-c:v", "libvpx-vp9"]
    command = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", "{}x{}".format(width, height), "-r", str(fps), "-i", "-"] + codec + [path]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    for frame in frames:
        rgb = frame.convert("RGB").crop((0, 0, width, height))
        process.stdin.write(rgb.tobytes())
    process.stdin.close()
    err = process.stderr.read().decode("utf-8", "replace")
    if process.wait() != 0:
        raise MovieError("ffmpeg failed: {}".format(err.strip()[-400:]))
    return path


def frame_indices(total, first=0, last=None, stride=1):
    """Trajectory frames to render: first..last (inclusive, default the last one) every stride."""
    if total <= 0:
        raise MovieError("The object has no frames.")
    last = total - 1 if last is None else int(last)
    first, stride = int(first), max(1, int(stride))
    if not 0 <= first <= last < total:
        raise MovieError("Frame range {}..{} is outside 0..{}.".format(first, last, total - 1))
    return list(range(first, last + 1, stride))


def render_frames(indices, set_frame, capture, render, progress=None):
    """Renders the view at each frame index.

    set_frame(i): shows trajectory frame i (runs in the GTK main thread);
    capture(needs_depth): returns the captured view -- an RGBA array, or (array, depth) when
        needs_depth is true (see VismolGTKWidget.capture_screenshot(return_depth=...));
    render: a RenderStylePreset, applied to each capture;
    progress(done, total): optional callback, returns False to stop early.
    """
    frames = []
    for n, index in enumerate(indices, 1):
        set_frame(index)
        captured = capture(render.needs_depth)
        if captured is None:
            raise MovieError("Could not capture the 3D view (frame {}).".format(index))
        array, depth = captured if render.needs_depth else (captured, None)
        frames.append(render.apply(Image.fromarray(array), depth))
        if progress is not None and progress(n, len(indices)) is False:
            break
    return frames
