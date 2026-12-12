from collections import deque

import numpy as np

from recs.audio.block import Block


class VolumeMeter:
    """Frame-weighted mean of block amplitudes over a trailing frame window."""

    def __init__(self, window_frames: int) -> None:
        self.window_frames = window_frames
        self.blocks: deque[tuple[int, np.ndarray]] = deque()
        self.frames = 0
        self.total: np.ndarray | None = None

    def accumulate(self, block: Block) -> None:
        if not self.window_frames:
            return
        amplitude = block.amplitude
        if self.total is None:
            self.total = np.zeros_like(amplitude, dtype=np.float64)
        self.total += len(block) * amplitude
        self.frames += len(block)
        self.blocks.append((len(block), amplitude))
        while self.frames > self.window_frames:
            frames, previous = self.blocks.popleft()
            removed = min(frames, self.frames - self.window_frames)
            self.total -= removed * previous
            self.frames -= removed
            if removed < frames:
                self.blocks.appendleft((frames - removed, previous))

    def mean(self) -> np.ndarray:
        if self.total is None:
            return np.array([0])
        return self.total / self.frames
