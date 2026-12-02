"""Render a short vertical visualizer on the player screen in the desk photo."""

from __future__ import annotations

import argparse
import math
import subprocess
import threading
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ra_vst_visualizer import onset_strength, read_mono, waveform_columns

WIDTH = 1080
HEIGHT = 1920
FPS = 24
PHOTO_ASSET = "ra-desk-photo.webp"
MASK_ASSET = "ra-desk-glass-mask.png"
ERASE_QUAD = [(345, 1157), (583, 1046), (662, 1196), (410, 1324)]
SCREEN_QUAD = [(345, 1157), (583, 1046), (662, 1196), (410, 1324)]
TEXTURE_SIZE = (600, 300)
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def run(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def load_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except OSError:
        return ImageFont.load_default(size=size)


def perspective_coeffs(target: list[tuple[int, int]], source: list[tuple[int, int]]) -> np.ndarray:
    matrix = []
    for (x, y), (u, v) in zip(target, source):
        matrix.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        matrix.append([0, 0, 0, x, y, 1, -v * x, -v * y])
    a = np.array(matrix, dtype=np.float64)
    b = np.array(source, dtype=np.float64).reshape(8)
    return np.linalg.solve(a, b)


def format_time(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 3600:02d}:{(total // 60) % 60:02d}:{total % 60:02d}"


def draw_transport_icon(draw: ImageDraw.ImageDraw, x: int, y: int, kind: str, color: str) -> None:
    if kind == "pause":
        draw.rectangle((x, y, x + 8, y + 26), fill=color)
        draw.rectangle((x + 15, y, x + 23, y + 26), fill=color)
    elif kind == "back":
        draw.polygon([(x + 12, y), (x + 12, y + 24), (x, y + 12)], fill=color)
        draw.polygon([(x + 25, y), (x + 25, y + 24), (x + 13, y + 12)], fill=color)
    elif kind == "forward":
        draw.polygon([(x, y), (x, y + 24), (x + 12, y + 12)], fill=color)
        draw.polygon([(x + 13, y), (x + 13, y + 24), (x + 25, y + 12)], fill=color)


def make_screen_texture(columns: np.ndarray, pulse: float, t: float, duration: float) -> Image.Image:
    width, height = TEXTURE_SIZE
    texture = Image.new("RGB", TEXTURE_SIZE, "#303642")
    draw = ImageDraw.Draw(texture)
    text_color = "#b9c7e7"
    dim = "#1a202d"

    # Header: recording status, sample rate, and a simple battery glyph.
    recording_on = (t % 1.1) < 0.72
    draw.ellipse((22, 17, 42, 37), fill="#f4352c" if recording_on else "#5b1211")
    font_small = load_font(25)
    draw.text((52, 13), "Rec", font=font_small, fill=text_color)
    sample = "44.1 kHz"
    sample_w = draw.textlength(sample, font=font_small)
    draw.text(((width - sample_w) / 2, 13), sample, font=font_small, fill=text_color)
    draw.rounded_rectangle((525, 15, 574, 38), radius=4, outline=text_color, width=3)
    draw.rectangle((575, 21, 581, 32), fill=text_color)
    draw.rectangle((531, 20, 563, 32), fill=text_color)
    draw.line((0, 55, width, 55), fill=dim, width=2)

    # Recording waveform: history scrolls left while new audio enters at the right edge.
    x0, y0, x1, y1 = 18, 72, width - 18, 184
    lane_w = x1 - x0
    lane_h = y1 - y0
    mid_y = (y0 + y1) // 2
    step = lane_w / len(columns)
    bar_w = max(2, int(step * 0.68))
    for index, amp in enumerate(columns):
        x = int(x0 + index * step)
        h = max(1, int(amp * lane_h * 0.46))
        energy = min(1.0, amp * 0.75 + pulse * 0.25)
        core = (int(138 + 42 * energy), int(158 + 42 * energy), int(198 + 42 * energy))
        draw.rounded_rectangle((x, mid_y - h, x + bar_w, mid_y + h), radius=1, fill=core)
    cursor_x = x1 - 3
    draw.line((cursor_x, y0 - 3, cursor_x, y1 + 3), fill="#e8efff", width=3)
    draw.line((0, 196, width, 196), fill=dim, width=2)

    # Animated recording timer and progress bar.
    font_time = load_font(27)
    elapsed = format_time(t)
    total = format_time(duration)
    draw.text((22, 207), elapsed, font=font_time, fill=text_color)
    total_w = draw.textlength(total, font=font_time)
    draw.text((width - 22 - total_w, 207), total, font=font_time, fill=text_color)
    bx0, by0, bx1, by1 = 24, 248, width - 24, 256
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=4, fill=dim)
    progress = min(1.0, max(0.0, t / duration))
    fill_x = int(bx0 + (bx1 - bx0) * progress)
    if fill_x > bx0:
        draw.rounded_rectangle((bx0, by0, fill_x, by1), radius=4, fill="#aebce0")

    icon_color = "#aebce0"
    draw_transport_icon(draw, 145, 267, "back", icon_color)
    draw_transport_icon(draw, 286, 265, "pause", icon_color)
    draw_transport_icon(draw, 429, 267, "forward", icon_color)

    # Subtle glass integration: darker lower-left, slightly brighter upper-right,
    # plus a broad soft diagonal reflection instead of a flat digital overlay.
    pixels = np.array(texture).astype(np.float32)
    yy, xx = np.mgrid[0:height, 0:width]
    light = 0.92 + 0.045 * (xx / width) + 0.03 * (1.0 - yy / height)
    diagonal = xx / width - yy / height
    gloss = 3.0 * np.exp(-((diagonal - 0.42) / 0.22) ** 2)
    noise = np.random.default_rng(7).normal(0.0, 1.7, pixels.shape)
    pixels = pixels * light[..., None] + gloss[..., None] + noise
    texture = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8), "RGB")
    return texture


def warp_screen(texture: Image.Image) -> tuple[Image.Image, Image.Image]:
    source = [(0, 0), (TEXTURE_SIZE[0], 0), (TEXTURE_SIZE[0], TEXTURE_SIZE[1]), (0, TEXTURE_SIZE[1])]
    coeffs = perspective_coeffs(SCREEN_QUAD, source)
    warped = texture.transform((WIDTH, HEIGHT), Image.Transform.PERSPECTIVE, coeffs, Image.Resampling.BICUBIC)
    warped = warped.filter(ImageFilter.GaussianBlur(0.45))
    mask_source = Image.new("L", TEXTURE_SIZE, 0)
    mask_draw = ImageDraw.Draw(mask_source)
    mask_draw.rounded_rectangle((0, 0, TEXTURE_SIZE[0] - 1, TEXTURE_SIZE[1] - 1), radius=18, fill=255)
    mask = mask_source.transform(
        (WIDTH, HEIGHT), Image.Transform.PERSPECTIVE, coeffs, Image.Resampling.BICUBIC
    )
    return warped, mask


def load_glass_alpha() -> tuple[Image.Image, Image.Image]:
    binary = Image.open(Path(__file__).with_name(MASK_ASSET)).convert("L")
    feathered = binary.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.GaussianBlur(1.0))
    alpha = np.array(feathered)
    alpha[np.array(binary) == 0] = 0
    return binary, Image.fromarray(alpha)


def quad_bounds(quad: list[tuple[int, int]]) -> tuple[int, int, int, int]:
    return (
        max(0, min(x for x, _ in quad) - 4),
        max(0, min(y for _, y in quad) - 4),
        min(WIDTH, max(x for x, _ in quad) + 5),
        min(HEIGHT, max(y for _, y in quad) + 5),
    )


def make_glass_shade(
    photo: Image.Image, glass_binary: Image.Image, glass_alpha_image: Image.Image
) -> tuple[np.ndarray, np.ndarray, tuple[int, int, int, int]]:
    """Return a persistent blurred-luminance light map confined to the glass mask."""
    inside = np.array(glass_binary) > 0
    blurred = photo.convert("L").filter(ImageFilter.GaussianBlur(28))
    luminance = np.array(blurred).astype(np.float32)
    reference = float(np.percentile(luminance[inside], 35))
    factor = np.clip((luminance / max(reference, 1.0)) ** 0.12, 0.94, 1.06)
    alpha = np.array(glass_alpha_image).astype(np.float32) / 255.0
    ys, xs = np.where(inside)
    bounds = (max(0, int(xs.min()) - 4), max(0, int(ys.min()) - 4), min(WIDTH, int(xs.max()) + 5), min(HEIGHT, int(ys.max()) + 5))
    return factor, alpha, bounds


def apply_glass_shade(frame: Image.Image, factor: np.ndarray, alpha: np.ndarray, bounds: tuple[int, int, int, int]) -> None:
    x0, y0, x1, y1 = bounds
    region = np.array(frame)[y0:y1, x0:x1].astype(np.float32)
    local_alpha = alpha[y0:y1, x0:x1, None]
    local_factor = factor[y0:y1, x0:x1, None]
    shaded = region * (1.0 - local_alpha) + region * local_factor * local_alpha
    pixels = np.array(frame)
    pixels[y0:y1, x0:x1] = np.clip(shaded, 0, 255).astype(np.uint8)
    frame.paste(Image.fromarray(pixels, "RGB"), (0, 0))


def render(audio_path: Path, output_path: Path, fps: int = FPS, duration_limit: float = 30.0) -> None:
    if audio_path.resolve() == output_path.resolve() or (output_path.exists() and audio_path.samefile(output_path)):
        raise ValueError("output path must differ from the source audio path")
    if duration_limit <= 0:
        raise ValueError("duration must be positive")

    sample_rate = 22050
    samples = read_mono(audio_path, sample_rate)
    samples = samples[: int(duration_limit * sample_rate)]
    duration = len(samples) / sample_rate
    if duration <= 0:
        raise ValueError("duration produced no audio frames")
    frame_count = int(math.ceil(duration * fps))
    onsets, onset_dt = onset_strength(samples, sample_rate)
    photo = Image.open(Path(__file__).with_name(PHOTO_ASSET)).convert("RGB").resize((WIDTH, HEIGHT))
    glass_binary, glass_alpha_image = load_glass_alpha()
    shade_factor, shade_alpha, shade_bounds = make_glass_shade(photo, glass_binary, glass_alpha_image)
    solid_screen = Image.new("RGB", photo.size, "#252b36")
    base = Image.composite(solid_screen, photo, glass_alpha_image)
    smoothed_pulse = 0.0

    command = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(fps), "-i", "-",
        "-i", str(audio_path),
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "slow", "-crf", "32", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k", "-t", f"{duration:.3f}", "-movflags", "+faststart", "-shortest", str(output_path),
    ]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stderr_parts: list[bytes] = []

    def drain_stderr() -> None:
        if proc.stderr is not None:
            stderr_parts.append(proc.stderr.read())

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()
    try:
        assert proc.stdin is not None
        for frame_index in range(frame_count):
            t = frame_index / fps
            onset_index = min(len(onsets) - 1, max(0, int(t / onset_dt)))
            onset = float(onsets[onset_index])
            smoothed_pulse = max(onset, smoothed_pulse * 0.82)
            columns = waveform_columns(samples, sample_rate, t)
            texture = make_screen_texture(columns, smoothed_pulse, t, duration)
            warped, mask = warp_screen(texture)
            confined = Image.fromarray(np.minimum(np.array(mask), np.array(glass_alpha_image)).astype(np.uint8))
            frame = base.copy()
            frame.paste(warped, (0, 0), confined)
            apply_glass_shade(frame, shade_factor, shade_alpha, shade_bounds)
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
    except BrokenPipeError:
        pass
    return_code = proc.wait()
    stderr_thread.join()
    stderr = b"".join(stderr_parts)
    if return_code != 0:
        raise RuntimeError(f"ffmpeg failed with {return_code}: {stderr.decode(errors='replace')[-2000:]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--fps", type=int, default=FPS)
    parser.add_argument("--duration", type=float, default=30.0)
    args = parser.parse_args()
    render(args.audio, args.output, args.fps, args.duration)


if __name__ == "__main__":
    main()
