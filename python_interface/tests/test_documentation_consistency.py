"""
Ancla las afirmaciones numéricas de README.md al código real de aDBS 2.0v
(config.py y firmware en main/).
"""
from pathlib import Path

import config

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "README.md"


def test_readme_states_real_packet_size():
    text = README.read_text(encoding="utf-8")
    assert config.PACKET_TOTAL_LEN == 36
    assert "36 bytes" in text or "36-byte" in text


def test_readme_states_real_sample_rates():
    text = README.read_text(encoding="utf-8")
    assert f"{config.DEFAULT_SAMPLE_RATE:.0f} Hz" in text
    assert f"{config.STREAM_SAMPLE_RATE:.0f} Hz" in text
    assert f"{config.STREAM_NYQUIST:.0f} Hz" in text


def test_readme_states_hilbert_taps_and_delay():
    text = README.read_text(encoding="utf-8")
    assert f"{config.HILBERT_TAPS} taps" in text
    assert f"{config.HILBERT_DELAY_SAMPLES} samples" in text
    expected_ms = (config.HILBERT_DELAY_SAMPLES / config.DEFAULT_SAMPLE_RATE) * 1000.0
    assert f"{expected_ms:.2f} ms" in text


def test_readme_states_amplitude_train_parameters():
    text = README.read_text(encoding="utf-8")
    assert f"{config.AMPLITUDE_STIM_FREQUENCY_HZ} Hz" in text
    assert f"{config.AMPLITUDE_STIM_PULSE_DURATION_MS} ms" in text
