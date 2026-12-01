"""Render a realistic white-hardware-processor vertical audio visualizer.

Requires ffmpeg in PATH plus Pillow and numpy.  The renderer is intentionally
self-contained so a one-off music visual can be regenerated without the rest of
the converter toolchain.
"""

from __future__ import annotations

import argparse
import math
import subprocess
import threading
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

WIDTH = 1080
HEIGHT = 1920
FPS = 24
BODY = (80, 170, 1000, 1760)  # x0, y0, x1, y1
BODY_RADIUS = 64
SCREEN = (150, 365, 930, 720)  # x0, y0, x1, y1
LED_POSITIONS = ((790, 324), (840, 324), (890, 324))
KNOBS = (
    (270, 1105, 84, -55, "VOLUME"),
    (540, 1105, 84, 25, "HPF"),
    (810, 1105, 84, 62, "GRAIN"),
    (270, 1415, 84, -32, "SPACE"),
    (540, 1415, 84, 48, "DRIVE"),
    (810, 1415, 84, 8, "MIX"),
)


def run(command: list[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def read_mono(audio_path: Path, sample_rate: int = 22050) -> np.ndarray:
    proc = run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(audio_path),
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "f32le",
            "-",
        ]
    )
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def onset_strength(samples: np.ndarray, sample_rate: int) -> tuple[np.ndarray, float]:
    frame = 1024
    hop = 512
    if len(samples) < frame * 2:
        return np.ones(1, dtype=np.float32), hop / sample_rate
    count = 1 + (len(samples) - frame) // hop
    windows = np.lib.stride_tricks.as_strided(
        samples,
        shape=(count, frame),
        strides=(samples.strides[0] * hop, samples.strides[0]),
    )
    spectra = np.abs(np.fft.rfft(windows * np.hanning(frame).astype(np.float32), axis=1))
    flux = np.maximum(np.diff(spectra, axis=0), 0.0).sum(axis=1)
    flux = np.concatenate(([flux[0] if len(flux) else 0.0], flux)).astype(np.float32)
    if float(flux.max()) > 0:
        flux /= float(flux.max())
    kernel = np.ones(9, dtype=np.float32) / 9.0
    smooth = np.convolve(flux, kernel, mode="same")
    return smooth, hop / sample_rate


def load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        )
        if bold
        else (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        )
    )
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


def make_body_layer() -> Image.Image:
    x0, y0, x1, y1 = BODY
    width = x1 - x0
    height = y1 - y0
    mask = Image.new("L", (width, height), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=BODY_RADIUS, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(0.8))

    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    nx = (xx - width / 2) / (width / 2)
    ny = (yy - height / 2) / (height / 2)

    # Broad product-lighting falloff: bright upper-left/center, darker lower-right and edges.
    shade = (
        1.035
        - 0.055 * nx
        - 0.040 * ny
        - 0.075 * np.abs(nx) ** 1.8
        - 0.035 * np.maximum(ny, 0.0) ** 2
    )
    highlight = 0.035 * np.exp(-((nx + 0.42) ** 2 / 0.12 + (ny + 0.52) ** 2 / 0.35))
    shade = np.clip(shade + highlight, 0.76, 1.08)

    base = np.zeros((height, width, 4), dtype=np.uint8)
    color = np.array((244.0, 242.0, 235.0), dtype=np.float32) * shade[..., None]
    base[..., :3] = np.clip(color, 0, 255).astype(np.uint8)
    base[..., 3] = np.asarray(mask)
    return Image.fromarray(base, "RGBA")


def make_knob_layer(radius: int) -> Image.Image:
    pad = 14
    size = radius * 2 + pad * 2
    center = size // 2
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    dx = (xx - center) / radius
    dy = (yy - center) / radius
    rr = np.sqrt(dx * dx + dy * dy)

    layer = np.zeros((size, size, 4), dtype=np.uint8)
    outer = rr <= 1.0
    outer_shade = 1.02 - 0.060 * dx - 0.050 * dy - 0.070 * rr
    outer_color = np.array((218.0, 215.0, 206.0), dtype=np.float32) * outer_shade[..., None]
    layer[..., :3][outer] = np.clip(outer_color[outer], 0, 255).astype(np.uint8)
    layer[..., 3][outer] = 255

    cap = rr <= 0.74
    cap_shade = 1.055 - 0.050 * dx - 0.040 * dy - 0.12 * (rr / 0.74) ** 2
    cap_color = np.array((241.0, 239.0, 232.0), dtype=np.float32) * cap_shade[..., None]
    layer[..., :3][cap] = np.clip(cap_color[cap], 0, 255).astype(np.uint8)
    layer[..., 3][cap] = 255
    return Image.fromarray(layer, "RGBA")


def draw_knob(image: Image.Image, cx: int, cy: int, radius: int, angle: float, label: str) -> None:
    draw = ImageDraw.Draw(image)
    draw.ellipse((cx - radius + 5, cy - radius + 8, cx + radius + 5, cy + radius + 8), fill="#c9c6bd")

    knob = make_knob_layer(radius)
    image.paste(knob, (cx - knob.width // 2, cy - knob.height // 2), knob)
    draw = ImageDraw.Draw(image)
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), outline="#f8f6f0", width=3)
    draw.ellipse((cx - radius + 6, cy - radius + 6, cx + radius - 6, cy + radius - 6), outline="#c6c3ba", width=2)
    cap_r = int(radius * 0.74)
    draw.ellipse((cx - cap_r, cy - cap_r, cx + cap_r, cy + cap_r), outline="#d0cdc4", width=2)

    for tick_angle in range(-120, 121, 40):
        rad = math.radians(tick_angle - 90)
        inner = radius + 9
        outer = radius + 17
        x0 = cx + math.cos(rad) * inner
        y0 = cy + math.sin(rad) * inner
        x1 = cx + math.cos(rad) * outer
        y1 = cy + math.sin(rad) * outer
        draw.line((x0, y0, x1, y1), fill="#9b988f", width=2)

    rad = math.radians(angle - 90)
    end_x = cx + math.cos(rad) * radius * 0.54
    end_y = cy + math.sin(rad) * radius * 0.54
    draw.line((cx, cy, end_x, end_y), fill="#66635c", width=6)
    draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill="#6f6c65")

    font = load_font(22)
    draw.text((cx, cy + radius + 34), label, font=font, fill="#6f6c66", anchor="mm")


def draw_screw(draw: ImageDraw.ImageDraw, x: int, y: int) -> None:
    draw.ellipse((x - 9, y - 9, x + 9, y + 9), fill="#d8d5cc", outline="#aaa79f", width=2)
    draw.line((x - 5, y - 5, x + 5, y + 5), fill="#8e8b83", width=2)


def draw_hardware_panel(image: Image.Image) -> None:
    draw = ImageDraw.Draw(image)
    small = load_font(20)
    micro = load_font(17)

    draw.text((170, 318), "RA-001 / TACTILE DSP UNIT", font=small, fill="#8b8880", anchor="lm")
    for x, y, label in ((790, 342, "IN"), (840, 342, "DSP"), (890, 342, "OUT")):
        draw.text((x, 342), label, font=micro, fill="#8b8880", anchor="mm")
    for x, y in LED_POSITIONS:
        draw.ellipse((x - 8, y - 8, x + 8, y + 8), fill="#27322e", outline="#b9b6ad", width=2)

    brand_font = load_font(142, bold=True)
    draw.text((540, 850), "Ra.", font=brand_font, fill="#383732", anchor="mm")
    draw.text((540, 940), "STEREO GRAIN PROCESSOR", font=load_font(24), fill="#85827a", anchor="mm")

    # Sparse panel divisions and fasteners make it read as hardware rather than a player.
    draw.line((145, 985, 935, 985), fill="#d5d2c8", width=2)
    draw.line((145, 988, 935, 988), fill="#f8f6f0", width=1)
    draw.line((145, 1588, 935, 1588), fill="#d5d2c8", width=2)
    draw.line((145, 1591, 935, 1591), fill="#f8f6f0", width=1)
    for x, y in ((125, 215), (955, 215), (125, 1715), (955, 1715)):
        draw_screw(draw, x, y)

    for cx, cy, radius, angle, label in KNOBS:
        draw_knob(image, cx, cy, radius, angle, label)

    draw.text((540, 1660), "24 BIT / 96 KHZ   ·   STEREO IN / OUT   ·   DSP CORE", font=small, fill="#918e85", anchor="mm")


def make_base() -> Image.Image:
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)
    vertical = 4 + 8 * (yy / HEIGHT)
    glow = 10 * np.exp(-(((xx - WIDTH / 2) / 520) ** 2 + ((yy - 930) / 760) ** 2))
    shade = np.clip(vertical + glow, 0, 255).astype(np.uint8)
    background = np.repeat(shade[..., None], 3, axis=2)
    image = Image.fromarray(background, "RGB")

    x0, y0, x1, y1 = BODY
    shadow_mask = Image.new("L", (x1 - x0 + 80, y1 - y0 + 80), 0)
    shadow_draw = ImageDraw.Draw(shadow_mask)
    shadow_draw.rounded_rectangle((34, 34, x1 - x0 + 46, y1 - y0 + 46), radius=BODY_RADIUS + 8, fill=120)
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(26))
    shadow = Image.new("RGBA", shadow_mask.size, (0, 0, 0, 0))
    shadow.putalpha(shadow_mask)
    image.paste(shadow, (x0 - 42, y0 - 30), shadow)

    body = make_body_layer()
    image.paste(body, (x0, y0), body)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(BODY, radius=BODY_RADIUS, outline="#ffffff", width=3)
    draw.rounded_rectangle((x0 + 7, y0 + 7, x1 - 7, y1 - 7), radius=BODY_RADIUS - 7, outline="#d5d2c9", width=2)
    draw.rounded_rectangle((x0 + 15, y0 + 15, x1 - 15, y1 - 15), radius=BODY_RADIUS - 14, outline="#efede6", width=2)

    # Recessed screen bezel: layered lip, inner shadow, then black glass.
    sx0, sy0, sx1, sy1 = SCREEN
    draw.rounded_rectangle((sx0 - 18, sy0 - 18, sx1 + 18, sy1 + 18), radius=38, fill="#d8d5cb")
    draw.rounded_rectangle((sx0 - 13, sy0 - 13, sx1 + 13, sy1 + 13), radius=32, outline="#f5f3ec", width=3)
    draw.rounded_rectangle((sx0 - 7, sy0 - 7, sx1 + 7, sy1 + 7), radius=27, fill="#a9a69e")
    draw.rounded_rectangle(SCREEN, radius=23, fill="#050707")
    draw.rounded_rectangle((sx0 + 5, sy0 + 5, sx1 - 5, sy1 - 5), radius=18, outline="#171a19", width=2)

    draw_hardware_panel(image)
    return image


def waveform_columns(samples: np.ndarray, sample_rate: int, t: float, count: int = 84) -> np.ndarray:
    """Return a scrolling peak waveform centred on the playhead."""
    span = 1.35
    start = t - span * 0.68
    values = np.empty(count, dtype=np.float32)
    for index in range(count):
        a = max(0, int((start + span * index / count) * sample_rate))
        b = min(len(samples), int((start + span * (index + 1) / count) * sample_rate))
        if b <= a:
            values[index] = 0.0
        else:
            values[index] = float(np.max(np.abs(samples[a:b])))
    return np.clip(values * 1.55, 0.0, 1.0)


def draw_screen(draw: ImageDraw.ImageDraw, columns: np.ndarray, pulse: float) -> None:
    x0, y0, x1, y1 = SCREEN
    # Clear only the display area; the bezel stays in the static base.
    draw.rounded_rectangle(SCREEN, radius=22, fill="#060707")

    inner_x0, inner_y0, inner_x1, inner_y1 = x0 + 28, y0 + 30, x1 - 28, y1 - 30
    mid_y = (inner_y0 + inner_y1) // 2
    usable_h = inner_y1 - inner_y0
    gap = 5
    bar_w = max(3, (inner_x1 - inner_x0 - gap * len(columns)) // len(columns))
    step = (inner_x1 - inner_x0) / len(columns)

    # Retina-dark backlight grid, deliberately subtle.
    for yy in range(inner_y0, inner_y1, 12):
        draw.line((inner_x0, yy, inner_x1, yy), fill="#0d1110", width=1)
    draw.line((inner_x0, mid_y, inner_x1, mid_y), fill="#1b2421", width=2)

    active = int(len(columns) * 0.68)
    for index, amp in enumerate(columns):
        x = int(inner_x0 + index * step)
        h = max(2, int(amp * usable_h * 0.43))
        center_boost = 1.0 if index == active else 0.0
        shade = int(205 + 45 * amp + 8 * pulse + center_boost * 15)
        color = (int(shade * 0.82), shade, int(shade * 0.91))
        draw.rounded_rectangle((x, mid_y - h, x + bar_w, mid_y + h), radius=2, fill=color)

    # Playhead scanline and a dim row of pixel separation complete the 2004 display feel.
    px = int(inner_x0 + active * step + bar_w / 2)
    draw.line((px, inner_y0, px, inner_y1), fill="#ffffff", width=2)


def draw_interface_lights(draw: ImageDraw.ImageDraw, pulse: float) -> None:
    for index, (x, y) in enumerate(LED_POSITIONS):
        offset = max(0.0, pulse - index * 0.12)
        level = np.clip(0.18 + offset * (1.0 - index * 0.18), 0.0, 1.0)
        color = (int(28 + 70 * level), int(70 + 175 * level), int(62 + 130 * level))
        draw.ellipse((x - 8, y - 8, x + 8, y + 8), fill=color, outline="#d8d5cc", width=1)


def render(audio_path: Path, output_path: Path, fps: int = FPS) -> None:
    if audio_path.resolve() == output_path.resolve():
        raise ValueError("output path must differ from the source audio path")

    sample_rate = 22050
    samples = read_mono(audio_path, sample_rate)
    duration = len(samples) / sample_rate
    frame_count = int(math.ceil(duration * fps))
    onsets, onset_dt = onset_strength(samples, sample_rate)

    base = make_base()
    smoothed_pulse = 0.0

    command = [
        "ffmpeg",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{WIDTH}x{HEIGHT}",
        "-r",
        str(fps),
        "-i",
        "-",
        "-i",
        str(audio_path),
        "-map",
        "0:v",
        "-map",
        "1:a",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "29",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-movflags",
        "+faststart",
        "-shortest",
        str(output_path),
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
            canvas = base.copy()
            draw = ImageDraw.Draw(canvas)

            cols = waveform_columns(samples, sample_rate, t)
            draw_screen(draw, cols, smoothed_pulse)
            draw_interface_lights(draw, smoothed_pulse)
            proc.stdin.write(canvas.tobytes())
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
    args = parser.parse_args()
    render(args.audio, args.output, args.fps)


if __name__ == "__main__":
    main()
