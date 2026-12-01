"""Render a minimal 2004-iPod-style vertical audio visualizer.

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
from PIL import Image, ImageDraw, ImageFont

WIDTH = 1080
HEIGHT = 1920
FPS = 24
SCREEN = (190, 420, 890, 790)  # x0, y0, x1, y1
WHEEL_CENTER = (540, 1160)
WHEEL_RADIUS = 220
CENTER_RADIUS = 76
WHEEL_LAYER_SIZE = 500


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


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ):
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


def make_base() -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), "#050505")
    draw = ImageDraw.Draw(image)

    # Quiet vertical vignette keeps the minimal black field from looking flat.
    for y in range(HEIGHT):
        shade = int(4 + 9 * (y / HEIGHT))
        draw.line((0, y, WIDTH, y), fill=(shade, shade, shade))

    # Body and restrained edge highlight.
    draw.rounded_rectangle((165, 235, 915, 1625), radius=82, fill="#f3f1ea")
    draw.rounded_rectangle((170, 240, 910, 1620), radius=76, outline="#ffffff", width=3)
    draw.rounded_rectangle((176, 248, 904, 1612), radius=72, outline="#d8d5cc", width=2)

    # Recessed screen.
    draw.rounded_rectangle((178, 408, 902, 802), radius=34, fill="#dfddd4")
    draw.rounded_rectangle(SCREEN, radius=22, fill="#060707")
    draw.rounded_rectangle((SCREEN[0] + 5, SCREEN[1] + 5, SCREEN[2] - 5, SCREEN[3] - 5), radius=17, outline="#161817", width=2)

    # Static center button. The rotating click-wheel layer is composited per frame.
    draw.ellipse(
        (
            WHEEL_CENTER[0] - CENTER_RADIUS,
            WHEEL_CENTER[1] - CENTER_RADIUS,
            WHEEL_CENTER[0] + CENTER_RADIUS,
            WHEEL_CENTER[1] + CENTER_RADIUS,
        ),
        fill="#f3f1ea",
        outline="#d7d4cb",
        width=2,
    )
    return image


def make_wheel() -> Image.Image:
    layer = Image.new("RGBA", (WHEEL_LAYER_SIZE, WHEEL_LAYER_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx = cy = WHEEL_LAYER_SIZE // 2
    r = WHEEL_RADIUS

    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill="#e6e3da")
    draw.ellipse((cx - r + 5, cy - r + 5, cx + r - 5, cy + r - 5), outline="#f7f5ef", width=3)
    draw.ellipse((cx - r + 16, cy - r + 16, cx + r - 16, cy + r - 16), outline="#d3d0c7", width=2)

    font = load_font(26)
    small = load_font(31)
    gray = "#8d8a82"
    draw.text((cx, cy - r + 38), "MENU", font=font, fill=gray, anchor="mm")
    draw.text((cx - r + 45, cy), "«", font=small, fill=gray, anchor="mm")
    draw.text((cx + r - 45, cy), "»", font=small, fill=gray, anchor="mm")
    draw.text((cx, cy + r - 43), "▶❚❚", font=font, fill=gray, anchor="mm")

    # One small dark notch makes the wheel rotation visible while staying understated.
    notch_angle = -math.pi / 2
    nx = cx + math.cos(notch_angle) * (r - 11)
    ny = cy + math.sin(notch_angle) * (r - 11)
    draw.ellipse((nx - 7, ny - 7, nx + 7, ny + 7), fill="#6f6c66")

    # Mask the center so the static button remains visually stationary.
    draw.ellipse((cx - CENTER_RADIUS - 4, cy - CENTER_RADIUS - 4, cx + CENTER_RADIUS + 4, cy + CENTER_RADIUS + 4), fill=(0, 0, 0, 0))
    return layer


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


def render(audio_path: Path, output_path: Path, fps: int = FPS) -> None:
    if audio_path.resolve() == output_path.resolve():
        raise ValueError("output path must differ from the source audio path")

    sample_rate = 22050
    samples = read_mono(audio_path, sample_rate)
    duration = len(samples) / sample_rate
    frame_count = int(math.ceil(duration * fps))
    onsets, onset_dt = onset_strength(samples, sample_rate)

    base = make_base()
    wheel = make_wheel()
    angle = 0.0
    velocity = 0.0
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
            velocity += onset * 2.9
            velocity *= 0.90
            angle += 0.12 + velocity

            canvas = base.copy()
            rotated = wheel.rotate(angle, resample=Image.Resampling.BICUBIC, center=(WHEEL_LAYER_SIZE / 2, WHEEL_LAYER_SIZE / 2))
            canvas.paste(rotated, (WHEEL_CENTER[0] - WHEEL_LAYER_SIZE // 2, WHEEL_CENTER[1] - WHEEL_LAYER_SIZE // 2), rotated)

            # Keep the center button stationary above the rotating ring.
            draw = ImageDraw.Draw(canvas)
            draw.ellipse(
                (
                    WHEEL_CENTER[0] - CENTER_RADIUS,
                    WHEEL_CENTER[1] - CENTER_RADIUS,
                    WHEEL_CENTER[0] + CENTER_RADIUS,
                    WHEEL_CENTER[1] + CENTER_RADIUS,
                ),
                fill="#f3f1ea",
                outline="#d7d4cb",
                width=2,
            )

            cols = waveform_columns(samples, sample_rate, t)
            draw_screen(draw, cols, smoothed_pulse)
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
