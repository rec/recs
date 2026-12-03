"""Bounded, read-only measurements of one audio fragment."""

from math import sqrt
from pathlib import Path
from typing import cast

import numpy as np
import soundfile
from numpy.typing import NDArray
from pydantic import BaseModel, Field

from ..base.errors import RecsError


class AnalysisSettings(BaseModel, frozen=True):
    """Limits apply independently to each fragment and its channels."""

    near_full_scale_dbfs: float = Field(default=-0.1, le=0, allow_inf_nan=False)
    """Advisory threshold for absolute sample amplitude, in dBFS."""
    max_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    """Analyze at most this prefix of each fragment, in seconds."""
    max_runs: int = Field(default=100, ge=1)
    """Retain at most this many run ranges per channel; count omitted runs."""
    coherence: bool = False
    """Include a frequency-by-frequency coherence spectrum for stereo fragments."""


class NearFullScaleRun(BaseModel, frozen=True):
    asset_start_frame: int
    asset_end_frame: int
    source_start_frame: int | None
    source_end_frame: int | None


class ChannelMeasurement(BaseModel, frozen=True):
    channel: str
    peak: float
    rms: float
    near_full_scale_frames: int
    runs: list[NearFullScaleRun]
    omitted_runs: int


class CoherenceSpectrum(BaseModel, frozen=True):
    bin_width_hz: float
    magnitude_squared: list[float | None]


class StereoMeasurement(BaseModel, frozen=True):
    windows: int
    left_active_windows: int
    right_active_windows: int
    correlation_windows: int
    correlation_p10: float | None = None
    correlation_median: float | None = None
    correlation_p90: float | None = None
    coherence: CoherenceSpectrum | None = None


class AudioMeasurement(BaseModel, frozen=True):
    asset: str
    asset_start_frame: int
    source_start_frame: int | None
    analyzed_frames: int
    unexamined_frames: int
    channels: list[ChannelMeasurement]
    stereo: StereoMeasurement | None = None


def measure(
    path: Path,
    asset: str,
    asset_start: int,
    source_start: int | None,
    count: int,
    channels: list[str],
    sample_rate: float,
    settings: AnalysisSettings,
) -> AudioMeasurement:
    """Measure a prefix; run endpoints are half-open and never cross fragments."""
    threshold = 10 ** (settings.near_full_scale_dbfs / 20)
    width = len(channels)
    peaks = np.zeros(width)
    squares = np.zeros(width)
    near = np.zeros(width, dtype=np.int64)
    starts: list[int | None] = [None] * width
    runs: list[list[NearFullScaleRun]] = [[] for _ in channels]
    omitted = [0] * width
    stereo = _StereoAnalysis(settings.coherence) if width == 2 else None

    def finish(channel: int, end: int) -> None:
        start = starts[channel]
        if start is None:
            return
        if len(runs[channel]) < settings.max_runs:
            runs[channel].append(
                NearFullScaleRun(
                    asset_start_frame=asset_start + start,
                    asset_end_frame=asset_start + end,
                    source_start_frame=None
                    if source_start is None
                    else source_start + start,
                    source_end_frame=None
                    if source_start is None
                    else source_start + end,
                )
            )
        else:
            omitted[channel] += 1
        starts[channel] = None

    analyzed = 0
    with soundfile.SoundFile(path) as audio:
        if audio.channels != width or audio.samplerate != sample_rate:
            raise RecsError('Audio layout or rate disagrees with the recording')
        if asset_start + count > audio.frames:
            raise RecsError('Fragment exceeds decoded audio extent')
        audio.seek(asset_start)
        limit = (
            count
            if settings.max_seconds >= count / sample_rate
            else int(settings.max_seconds * sample_rate)
        )
        while analyzed < limit:
            block = audio.read(
                min(48_000, limit - analyzed), dtype='float64', always_2d=True
            )
            if not len(block):
                raise RecsError('Audio payload ended before the requested range')
            if not np.isfinite(block).all():
                raise RecsError(
                    'Audio contains non-finite samples in the analyzed range'
                )
            if stereo is not None:
                stereo.add(cast(NDArray[np.float64], block))
            magnitude = np.abs(block)
            peaks = np.maximum(peaks, magnitude.max(axis=0))
            squares += np.square(block).sum(axis=0)
            mask = magnitude >= threshold
            near += mask.sum(axis=0)
            for channel in range(width):
                active = mask[:, channel]
                boundaries = np.flatnonzero(np.diff(active.astype(np.int8))) + 1
                if active[0] and starts[channel] is None:
                    starts[channel] = analyzed
                elif not active[0]:
                    finish(channel, analyzed)
                for boundary in boundaries:
                    position = analyzed + int(boundary)
                    if active[boundary]:
                        starts[channel] = position
                    else:
                        finish(channel, position)
            analyzed += len(block)
    for channel in range(width):
        finish(channel, analyzed)
    return AudioMeasurement(
        asset=asset,
        asset_start_frame=asset_start,
        source_start_frame=source_start,
        analyzed_frames=analyzed,
        unexamined_frames=count - analyzed,
        channels=[
            ChannelMeasurement(
                channel=c,
                peak=float(peaks[i]),
                rms=sqrt(float(squares[i]) / analyzed) if analyzed else 0,
                near_full_scale_frames=int(near[i]),
                runs=runs[i],
                omitted_runs=omitted[i],
            )
            for i, c in enumerate(channels)
        ],
        stereo=stereo.result(sample_rate) if stereo is not None else None,
    )


class _StereoAnalysis:
    def __init__(self, coherence: bool) -> None:
        self.windows = 0
        self.left_active = 0
        self.right_active = 0
        self.correlations: list[float] = []
        self.segments = 0
        bins = _FFT_FRAMES // 2 + 1
        self.power = np.zeros((2, bins)) if coherence else None
        self.cross = np.zeros(bins, dtype=np.complex128)

    def add(self, block: NDArray[np.float64]) -> None:
        if len(block) < _FFT_FRAMES:
            return
        centered = block - block.mean(axis=0)
        rms = np.sqrt(np.square(centered).mean(axis=0))
        left, right = rms >= 0.001  # -60 dBFS
        self.windows += 1
        self.left_active += int(left)
        self.right_active += int(right)
        if not (left and right):
            return
        correlation = (centered[:, 0] * centered[:, 1]).mean() / (rms[0] * rms[1])
        self.correlations.append(float(np.clip(correlation, -1, 1)))
        if self.power is not None:
            segments = np.lib.stride_tricks.sliding_window_view(
                block, _FFT_FRAMES, axis=0
            )[:: _FFT_FRAMES // 2]
            windowed = (segments - segments.mean(axis=-1, keepdims=True)) * _HANN
            spectra = np.fft.rfft(windowed)
            self.segments += len(spectra)
            self.power += np.square(np.abs(spectra)).sum(axis=0)
            self.cross += (spectra[:, 0].conj() * spectra[:, 1]).sum(axis=0)

    def result(self, sample_rate: float) -> StereoMeasurement:
        p10, median, p90 = (
            np.percentile(self.correlations, [10, 50, 90]).tolist()
            if self.correlations
            else (None, None, None)
        )
        spectrum = None
        if self.power is not None and self.segments >= 2:
            # Mask bins more than 60 dB below either channel's peak spectral power.
            valid = np.all(
                self.power > self.power.max(axis=1, keepdims=True) * 1e-6, axis=0
            )
            values = np.divide(
                np.square(np.abs(self.cross)),
                self.power.prod(axis=0),
                out=np.zeros_like(self.cross.real),
                where=valid,
            )
            spectrum = CoherenceSpectrum(
                bin_width_hz=sample_rate / _FFT_FRAMES,
                magnitude_squared=[
                    float(v) if ok else None
                    for v, ok in zip(np.clip(values, 0, 1), valid, strict=True)
                ],
            )
        return StereoMeasurement(
            windows=self.windows,
            left_active_windows=self.left_active,
            right_active_windows=self.right_active,
            correlation_windows=len(self.correlations),
            correlation_p10=p10,
            correlation_median=median,
            correlation_p90=p90,
            coherence=spectrum,
        )


_FFT_FRAMES = 2048
_HANN = np.hanning(_FFT_FRAMES)
