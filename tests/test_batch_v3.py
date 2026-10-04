"""Validate real fixed-length v3 probabilities against the pinned single-window reference."""

import numpy as np
import pytest
from backend.config import settings


@pytest.mark.parametrize("length", [6144, 10240])
@pytest.mark.parametrize("use_diff", [False, True])
def test_batch_jit_matches_independent_station_reference(
    length, use_diff, tmp_path, monkeypatch
):
    torch = pytest.importorskip("torch")
    source = settings.skill_dir / "assets/models/pnsn.v3.jit"
    if not source.is_file():
        pytest.skip("Pinned model installed by deployment validation")
    from backend.edge.batch_model import BatchEngine

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    model = torch.jit.load(str(source)).eval()
    data = np.random.default_rng(137).normal(size=(3, 3, length)).astype(np.float32)
    expected = []
    with torch.inference_mode():
        for station in data:
            # Explicit per-station reference uses the upstream T-2 index rule,
            # std normalization, and separate raw/difference network calls.
            x = torch.from_numpy(station.T.copy())
            idx = torch.arange(length).clamp(max=length - 2)
            hypotheses = [x]
            if use_diff:
                hypotheses.append(x[1:] - x[:-1])
            outputs = []
            for h in hypotheses:
                wave = h[idx].T.unsqueeze(0)
                wave = wave - wave.mean(dim=2, keepdim=True)
                wave = wave / (wave.std(dim=2, keepdim=True, unbiased=True) + 1e-6)
                outputs.append(model.model(wave)[0].numpy())
            expected.append(np.maximum.reduce(outputs))
    engine = BatchEngine(length=length, batch=8, use_diff=use_diff)
    found = engine.infer(data)
    np.testing.assert_allclose(found, expected, rtol=2e-4, atol=2e-6)
    assert engine.calls == 1  # all three stations, and both hypotheses, one forward
    np.testing.assert_allclose(
        engine.infer(data[:1])[0], found[0], rtol=2e-4, atol=2e-6
    )
    reloaded = torch.jit.load(str(engine.path))
    with torch.inference_mode():
        np.testing.assert_allclose(
            reloaded(torch.from_numpy(data)).numpy(), found, rtol=2e-4, atol=2e-6
        )
    with pytest.raises(ValueError):
        engine.infer(data[:, :, :-1])
