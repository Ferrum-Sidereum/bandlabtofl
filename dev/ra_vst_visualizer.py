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
from PIL import Image, ImageDraw

WIDTH = 1080
HEIGHT = 1920
FPS = 24
SCREEN = (66, 92, 1014, 752)  # x0, y0, x1, y1 inside the generated editor bezel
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


def waveform_columns(samples: np.ndarray, sample_rate: int, t: float, count: int = 190) -> np.ndarray:
    """Return a scrolling peak waveform centred on the playhead."""
    span = 1.45
    start = t - span * 0.68
    values = np.empty(count, dtype=np.float32)
    for index in range(count):
        a = max(0, int((start + span * index / count) * sample_rate))
        b = min(len(samples), int((start + span * (index + 1) / count) * sample_rate))
        if b <= a:
            values[index] = 0.0
        else:
            values[index] = float(np.max(np.abs(samples[a:b])))
    return np.clip(values * 1.48, 0.0, 1.0)


def draw_screen(image: Image.Image, columns: np.ndarray, pulse: float) -> None:
    draw = ImageDraw.Draw(image)
    x0, y0, x1, y1 = SCREEN

    # Restore the empty black editor while leaving the generated metal bezel intact.
    draw.rounded_rectangle(SCREEN, radius=10, fill="#000000")

    inner_x0, inner_y0, inner_x1, inner_y1 = x0 + 25, y0 + 28, x1 - 25, y1 - 28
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

    active = int(len(columns) * 0.68)
    step = width / len(columns)
    bar_w = max(2, int(step * 0.72))
    active_x = int(inner_x0 + active * step + bar_w / 2)

    # Dense filled peaks read as an audio-editor waveform rather than a bar visualizer.
    for index, amp in enumerate(columns):
        x = int(inner_x0 + index * step)
        h = max(1, int(amp * height * 0.46))
        proximity = max(0.0, 1.0 - abs(x - active_x) / 240)
        energy = min(1.0, amp * 0.75 + pulse * 0.25 + proximity * 0.18)
        glow = (8, int(74 + 56 * energy), int(70 + 50 * energy))
        core = (int(82 + 60 * energy), int(202 + 45 * energy), int(205 + 38 * energy))
        draw.rounded_rectangle((x - 1, mid_y - h - 1, x + bar_w + 1, mid_y + h + 1), radius=1, fill=glow)
        draw.rounded_rectangle((x, mid_y - h, x + bar_w, mid_y + h), radius=1, fill=core)

    # Playhead and its faint editor glow.
    draw.line((active_x - 2, inner_y0, active_x - 2, inner_y1), fill="#123532", width=4)
    draw.line((active_x, inner_y0, active_x, inner_y1), fill="#d8ffff", width=2)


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
            cols = waveform_columns(samples, sample_rate, t)
            draw_screen(canvas, cols, smoothed_pulse)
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
