"""Raw-waveform features shared by training and inference with identical preprocessing."""

import numpy as np
from ..storage_refs import read_waveform

RATE = 100
SAMPLES = 600
FEATURES = (
    "kurtosis",
    "high_frequency_fraction",
    "horizontal_fraction",
    "energy_change",
    "peak_rms",
)


def window(pick, anchor_shift=0.0):
    from obspy import UTCDateTime
    from ..edge.picker import skill_module

    center = UTCDateTime(pick["time"]) + anchor_shift
    start = center - SAMPLES / RATE / 2
    stream = read_waveform(
        pick["waveform_path"], starttime=start - 1, endtime=start + SAMPLES / RATE + 1
    )
    parts = pick["station_id"].split(".")
    if len(parts) != 3:
        raise ValueError("Invalid station identity")
    stream = stream.select(network=parts[0], station=parts[1], location=parts[2])
    stream.merge(method=0, fill_value=None)
    components = skill_module().select_three_components(stream)
    if not components:
        raise ValueError("Fine processing requires complete three-component evidence")
    output = []
    for _, trace in components:
        if np.ma.isMaskedArray(trace.data) or not np.isfinite(trace.data).all():
            raise ValueError("Evidence contains a sampling gap")
        if (
            trace.stats.starttime > start
            or trace.stats.endtime < start + (SAMPLES - 1) / RATE
        ):
            raise ValueError("Evidence does not cover the refinement window")
        trace = trace.copy()
        trace.interpolate(RATE, method="linear", starttime=start, npts=SAMPLES)
        output.append(np.asarray(trace.data, np.float32))
    values = np.stack(output)
    if values.shape != (3, SAMPLES) or not np.isfinite(values).all():
        raise ValueError("Invalid refinement samples")
    return values


def normalize(values):
    values = np.asarray(values, np.float64)
    return (
        (values - values.mean(axis=-1, keepdims=True))
        / np.maximum(values.std(axis=-1, keepdims=True), 1e-6)
    ).astype(np.float32)


def features(values):
    values = np.asarray(values, np.float64)
    values = values - values.mean(axis=1, keepdims=True)
    power = np.mean(values**2, axis=1)
    total = max(float(np.sum(power)), 1e-20)
    signal = np.mean(values**2, axis=0)
    spectrum = np.abs(np.fft.rfft(values, axis=1)) ** 2
    freq = np.fft.rfftfreq(values.shape[1], 1 / RATE)
    all_spectrum = max(float(spectrum.sum()), 1e-20)
    return np.array(
        [
            np.mean(values**4) / max(np.mean(values**2) ** 2, 1e-20),
            spectrum[:, freq >= 10].sum() / all_spectrum,
            float(power[:2].sum()) / total,
            np.log10(
                (signal[SAMPLES // 2 :].mean() + 1e-20)
                / (signal[: SAMPLES // 2].mean() + 1e-20)
            ),
            np.max(np.abs(values)) / max(np.sqrt(np.mean(values**2)), 1e-10),
        ],
        np.float32,
    )


def snr(values, index, phase):
    from ..edge.picker import skill_module

    signal = (
        values[2] if phase.startswith("P") else np.sqrt(np.sum(values[:2] ** 2, axis=0))
    )
    value = float(skill_module().estimate_pick_snr(signal, index, RATE, 1.0, 1.0))
    return value if np.isfinite(value) else 0.0


def event_features(picks, progress=None):
    collected = []
    for pick in picks[:16]:
        if progress:
            progress("分类波形特征 " + pick["station_id"])
        if not pick.get("waveform_path"):
            continue
        try:
            collected.append(features(window(pick)))
        except (OSError, ValueError):
            continue
    return np.median(collected, axis=0).tolist() if collected else None
