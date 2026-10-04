"""Sample-driven PNSN windows and delayed, probability-ordered phase suppression.

No I/O or model dependency. Positions are integer ticks on each station's sampling grid.
Only closed candidate components leave memory; an overlapping future window can
never revise a committed component. Checkpoints contain probabilities, not waves.
"""

from dataclasses import dataclass
import numpy as np
import math

RATE = 100
PHASES = ("Pg", "Sg", "Pn", "Sn")


@dataclass(frozen=True)
class WindowSpec:
    window: int = 10240
    step: int = 1024
    min_gap: int = 300
    threshold: float = 0.1
    sample_rate: float = 100.0
    time_offset: float = 0.0

    def __post_init__(self):
        if not math.isfinite(self.time_offset) or abs(self.time_offset) > 1:
            raise ValueError("采样时钟偏移无效")
        if not math.isfinite(self.sample_rate) or not 1 <= self.sample_rate <= 1000:
            raise ValueError("采样率必须为 1–1000 Hz")
        if not 1024 <= self.window <= 40960 or self.window % 1024:
            raise ValueError("模型输入长度需为 1024 的整数倍，范围 1024–40960")
        if not 1 <= self.step <= self.window:
            raise ValueError("新增采样步长必须在 1 到窗口长度之间")
        if not 1 <= self.min_gap <= self.window:
            raise ValueError("震相抑制间距必须在 1 到窗口长度之间")

    @property
    def overlap(self):
        return self.window - self.step


def suppress_points(points, gap):
    """Same phase-wise highest-probability greedy NMS as jit_picker_base.py."""
    selected = []
    for sample, score in sorted(points, key=lambda p: (-p[1], p[0])):
        if all(abs(sample - prior[0]) > gap for prior in selected):
            selected.append((sample, score))
    return sorted(selected)


class SlidingStation:
    def __init__(self, spec, checkpoint=None):
        self.spec = spec
        self.next_start = None
        self.buffer = np.empty((0, 3), np.float32)
        self.pending = [{} for _ in PHASES]
        self.discarded_on_gap = 0
        self.windows = 0
        if checkpoint:
            self.next_start = int(checkpoint["next_start"])
            self.pending = [
                {int(sample): float(score) for sample, score in phase}
                for phase in checkpoint["pending"]
            ]
            if len(self.pending) != 4 or any(
                len(phase) > spec.window * 4 for phase in self.pending
            ):
                raise ValueError("无效的拾取检查点")
            self.windows = int(checkpoint.get("windows", 0))
            self.discarded_on_gap = int(checkpoint.get("discarded_on_gap", 0))

    @property
    def end(self):
        return None if self.next_start is None else self.next_start + len(self.buffer)

    @property
    def ready(self):
        return len(self.buffer) >= self.spec.window

    def append(self, start, data):
        data = np.asarray(data, dtype=np.float32)
        if data.ndim != 2 or data.shape[1] != 3 or not np.isfinite(data).all():
            raise ValueError("必须输入真实且有限的 E/N/Z 三分量采样")
        if not len(data):
            return
        start = int(start)
        if self.next_start is None:
            self.next_start = start
        expected = self.end
        if start > expected:
            # A discontinuity invalidates provisional picks, never manufactures padding.
            self.discarded_on_gap += sum(map(len, self.pending))
            self.pending = [{} for _ in PHASES]
            self.buffer = np.empty((0, 3), np.float32)
            self.next_start = start
            expected = start
        skip = max(0, expected - start)
        data = data[skip:]
        if len(self.buffer) + len(data) > self.spec.window + self.spec.step * 16:
            raise ValueError("单台输入超过有界追赶缓冲；应分批重放")
        if len(data):
            self.buffer = np.concatenate((self.buffer, data))

    def model_input(self):
        if not self.ready:
            raise ValueError("等待完整窗口")
        # Raw fixed-length windows; the batch JIT owns the exact v3 clamping,
        # unbiased normalization and differential branch for all stations.
        return self.buffer[: self.spec.window].T.copy()

    def accept(self, probabilities):
        values = np.asarray(probabilities)
        if values.shape != (5, self.spec.window) or not np.isfinite(values).all():
            raise ValueError("模型概率维度或数值异常")
        if not self.ready:
            raise ValueError("未准备模型输入")
        for phase, pending in enumerate(self.pending):
            scores = values[phase + 1]
            for offset in np.flatnonzero(scores > self.spec.threshold):
                sample = self.next_start + int(offset)
                pending[sample] = max(pending.get(sample, 0), float(scores[offset]))
        boundary = self.next_start + self.spec.step
        confirmed = []
        for phase, pending in enumerate(self.pending):
            groups = []
            for sample in sorted(pending):
                if not groups or sample - groups[-1][-1] > self.spec.min_gap:
                    groups.append([])
                groups[-1].append(sample)
            for group in groups:
                # The entire connected NMS component must be closed. A fixed
                # one-gap delay alone fails for transitive chains of candidates.
                if group[-1] + self.spec.min_gap >= boundary:
                    continue
                confirmed.extend(
                    (phase, sample, score)
                    for sample, score in suppress_points(
                        [(s, pending[s]) for s in group], self.spec.min_gap
                    )
                )
                for sample in group:
                    del pending[sample]
            if len(pending) > self.spec.window * 4 or (
                pending and boundary - min(pending) > self.spec.window * 4
            ):
                # Retain the durable cursor; caller must stop/retry this station.
                # Never truncate an unresolved chain into a false fixed arrival.
                raise ValueError("连续高概率区过长，无法安全固定震相；检查输入或模型")
        self.buffer = self.buffer[self.spec.step :].copy()
        self.next_start = boundary
        self.windows += 1
        return sorted(confirmed, key=lambda p: (p[1], p[0]))

    @property
    def watermark(self):
        if not self.windows:
            return None
        return min(
            [self.next_start - self.spec.min_gap, *[min(p) for p in self.pending if p]]
        )

    def checkpoint(self):
        return {
            "next_start": self.next_start,
            "pending": [sorted(p.items()) for p in self.pending],
            "windows": self.windows,
            "discarded_on_gap": self.discarded_on_gap,
        }

    @property
    def provisional_count(self):
        return sum(
            len(suppress_points(p.items(), self.spec.min_gap)) for p in self.pending
        )
