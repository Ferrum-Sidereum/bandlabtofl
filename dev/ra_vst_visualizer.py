"""Render a realistic dark-VST-style vertical audio visualizer.

Requires ffmpeg in PATH plus Pillow and numpy. The static interface artwork is
kept beside this script; only the editor waveform is redrawn per frame.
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
SCREEN = (228, 558, 848, 742)  # x0, y0, x1, y1 of the recorder waveform lane
TIME_REGION = (210, 750, 870, 826)
PROGRESS_BAR = (238, 807, 841, 815)
REC_LIGHT = (237, 503, 259, 525)
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
PANEL_ASSET = "ra-vst-panel.webp"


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


def make_base() -> Image.Image:
    asset_path = Path(__file__).with_name(PANEL_ASSET)
    return Image.open(asset_path).convert("RGB").resize((WIDTH, HEIGHT))


def waveform_columns(samples: np.ndarray, sample_rate: int, t: float, count: int = 90) -> np.ndarray:
    """Return a scrolling peak waveform centred on the playhead."""
    span = 3.2
    start = t - span
    values = np.empty(count, dtype=np.float32)
    for index in range(count):
        a = max(0, int((start + span * index / count) * sample_rate))
        b = min(len(samples), int((start + span * (index + 1) / count) * sample_rate))
        if b <= a:
            values[index] = 0.0
        else:
            values[index] = float(np.max(np.abs(samples[a:b])))
    return np.clip(values * 1.48, 0.0, 1.0)


def load_ui_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except OSError:
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()


def format_time(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 3600:02d}:{(total // 60) % 60:02d}:{total % 60:02d}"


def draw_screen(image: Image.Image, columns: np.ndarray, pulse: float, t: float, duration: float) -> None:
    draw = ImageDraw.Draw(image)
    x0, y0, x1, y1 = SCREEN

    # Clear only the recorder waveform lane, preserving the screen bezel and transport UI.
    draw.rectangle(SCREEN, fill="#050910")

    inner_x0, inner_y0, inner_x1, inner_y1 = x0 + 10, y0 + 10, x1 - 10, y1 - 10
    width = inner_x1 - inner_x0
    height = inner_y1 - inner_y0
    mid_y = (inner_y0 + inner_y1) // 2

    # Edison-like editor grid: sparse, dark, and subordinate to the waveform.
    for index in range(1, 8):
        x = inner_x0 + width * index / 8
        draw.line((x, inner_y0, x, inner_y1), fill="#081211", width=1)
    for index in range(1, 6):
        y = inner_y0 + height * index / 6
        draw.line((inner_x0, y, inner_x1, y), fill="#07100f", width=1)
    draw.line((inner_x0, mid_y, inner_x1, mid_y), fill="#12211f", width=1)

    active = len(columns) - 1
    step = width / len(columns)
    bar_w = max(2, int(step * 0.72))
    active_x = int(inner_x0 + active * step + bar_w / 2)

    # Dense filled peaks read as an audio-editor waveform rather than a bar visualizer.
    for index, amp in enumerate(columns):
        x = int(inner_x0 + index * step)
        h = max(1, int(amp * height * 0.46))
        proximity = max(0.0, 1.0 - abs(x - active_x) / 240)
        energy = min(1.0, amp * 0.75 + pulse * 0.25 + proximity * 0.18)
        glow = (int(22 + 18 * energy), int(30 + 22 * energy), int(48 + 30 * energy))
        core = (int(138 + 42 * energy), int(158 + 42 * energy), int(198 + 42 * energy))
        draw.rounded_rectangle((x - 1, mid_y - h - 1, x + bar_w + 1, mid_y + h + 1), radius=1, fill=glow)
        draw.rounded_rectangle((x, mid_y - h, x + bar_w, mid_y + h), radius=1, fill=core)

    # Recording cursor at the right edge: new audio is written here as history scrolls left.
    cursor_x = inner_x1 - 2
    draw.line((cursor_x - 2, inner_y0, cursor_x - 2, inner_y1), fill="#1c2438", width=4)
    draw.line((cursor_x, inner_y0, cursor_x, inner_y1), fill="#e8efff", width=2)

    # Animated recording light: bright/dim blink while the Rec label stays part of the device UI.
    rx0, ry0, rx1, ry1 = REC_LIGHT
    draw.rectangle((rx0 - 7, ry0 - 7, rx1 + 8, ry1 + 8), fill="#050910")
    recording_on = (t % 1.1) < 0.72
    rec_color = "#f4352c" if recording_on else "#5b1211"
    draw.ellipse(REC_LIGHT, fill=rec_color)

    # Animated timeline: overwrite the static reference playback times and progress bar.
    tx0, ty0, tx1, ty1 = TIME_REGION
    draw.rectangle(TIME_REGION, fill="#050910")
    draw.line((tx0, ty0 + 2, tx1, ty0 + 2), fill="#1a202d", width=1)
    draw.line((tx0, ty1 - 2, tx1, ty1 - 2), fill="#1a202d", width=1)
    font = load_ui_font(31)
    time_color = "#b9c7e7"
    elapsed = format_time(t)
    total = format_time(duration)
    draw.text((tx0 + 22, ty0 + 14), elapsed, font=font, fill=time_color)
    total_width = draw.textlength(total, font=font)
    draw.text((tx1 - 22 - total_width, ty0 + 14), total, font=font, fill=time_color)

    bx0, by0, bx1, by1 = PROGRESS_BAR
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=4, fill="#1a202d")
    progress = min(1.0, max(0.0, t / duration))
    fill_x = int(bx0 + (bx1 - bx0) * progress)
    if fill_x > bx0:
        draw.rounded_rectangle((bx0, by0, fill_x, by1), radius=4, fill="#aebce0")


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
        "slow",
        "-crf",
        "36",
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
            cols = waveform_columns(samples, sample_rate, t)
            draw_screen(canvas, cols, smoothed_pulse, t, duration)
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
