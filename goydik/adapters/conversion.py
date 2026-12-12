"""Pillow and FFmpeg implementation of GIF conversion."""
import subprocess
import tempfile
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageSequence, UnidentifiedImageError

from goydik.application.ports import AnimationTooLarge

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
MAX_VIDEO_SECONDS = 20  # longer GIFs get huge, keep only the beginning
MAX_ANIMATION_PIXELS = 480 * 480 * 300  # Pillow retains quantized frames while encoding
MAX_ANIMATION_FRAMES = 1500


def open_image(path):
    try:
        return Image.open(path)
    except UnidentifiedImageError:
        return None  # not an image Pillow can read (e.g. a video), ffmpeg will handle it


def fit(im, max_side):
    im = im.convert("RGB")
    im.thumbnail((max_side, max_side), Image.LANCZOS)
    return im


def static_to_frames(im, max_side, n):
    base = fit(im, max_side).quantize(colors=255, dither=Image.FLOYDSTEINBERG)
    palette = base.getpalette()[:255 * 3]
    orig = base.getpixel((0, 0))
    # Reserve one shade even for a solid image with a single palette entry.
    r, g, b = palette[orig * 3:orig * 3 + 3]
    base.putpalette(palette + [r, g, b ^ 1])
    alternate = base.copy()
    alternate.putpixel((0, 0), len(palette) // 3)
    return [base, alternate] * (n // 2) + [base] * (n % 2)


def save_gif(frames, dst, duration_ms):
    frames[0].save(
        dst, save_all=True, append_images=frames[1:],
        duration=duration_ms, loop=0, optimize=False, disposal=1,
    )


def video_to_gif(src, dst, max_side, fps):
    # With split + palettegen, paletteuse queues every frame until EOF.
    # Decode the bounded input twice instead, keeping just the palette between passes.
    source = [
        FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-filter_threads", "1",
        "-filter_complex_threads", "1", "-threads", "2", "-protocol_whitelist", "file",
        "-t", str(MAX_VIDEO_SECONDS), "-i", str(src),
    ]
    scale = (f"fps={fps},scale='min({max_side},iw)':'min({max_side},ih)':"
             "force_original_aspect_ratio=decrease:flags=lanczos")
    with tempfile.TemporaryDirectory() as work:
        palette = str(Path(work) / "palette.png")
        subprocess.run(source + ["-vf", f"{scale},palettegen", "-frames:v", "1", palette],
                       check=True, timeout=60)
        subprocess.run(source + ["-i", palette, "-filter_complex", f"[0:v]{scale}[v];[v][1:v]paletteuse",
                                 "-loop", "0", str(dst)], check=True, timeout=60)


def convert_image(im, dst, duration, max_side, fps):
    if not getattr(im, "is_animated", False):
        im.draft("RGB", (max_side, max_side))
        n = max(2, round(duration * fps))
        save_gif(static_to_frames(im, max_side, n), dst, round(1000 / fps))
        return "static -> animated"

    frames, durations = [], []
    pixels = 0
    for frame in ImageSequence.Iterator(im):
        resized = fit(frame, max_side)
        # WebP publishes the current duration only after the frame is decoded.
        durations.append(frame.info.get("duration", 100))
        pixels += resized.width * resized.height
        if pixels > MAX_ANIMATION_PIXELS or len(frames) >= MAX_ANIMATION_FRAMES:
            raise AnimationTooLarge("Too many animation frames, try a shorter or smaller file")
        frames.append(resized.quantize(colors=256))
    save_gif(frames, dst, durations)
    return "animated"


def convert(src, out_dir, duration, max_side, fps):
    dst = out_dir / (src.stem + "_tg.gif")
    im = open_image(src)
    if im is None:
        kind = "video"
        video_to_gif(src, dst, max_side, fps)
    else:
        with im:
            kind = convert_image(im, dst, duration, max_side, fps)

    with Image.open(dst) as out:
        n_out = getattr(out, "n_frames", 1)
    if n_out < 2:
        raise RuntimeError(f"result has only {n_out} frame")
    print(f"{src.name} ({kind}) -> {dst}  [{n_out} frames, {dst.stat().st_size // 1024} KB]")
    return dst
