"""
El índice de la trama (sample_index) es una BASE DE TIEMPO fija sobre la rejilla
de 1000.0 Hz (decimado 5:1 de 5000.0 Hz), no un contador de paquetes transmitidos.

En aDBS 2.0v:
- Core 1 (main.cpp) acumula las 5 muestras y avanza `viz_sample_index++` SIEMPRE
  sobre la rejilla de 1000 Hz, antes de llamar a `s_usb_proto.enqueuePacket(pkt)`.
- `enqueuePacket()` omite el encolado cuando `isCommandModeActive()` (200 ms),
  dejando un hueco explícito de ~200 índices en lugar de comprimir el tiempo.
"""
import re
from pathlib import Path

import pytest

import config

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN_CPP = REPO_ROOT / "main" / "main.cpp"
USB_HPP = REPO_ROOT / "main" / "usb_protocol.hpp"
USB_CPP = REPO_ROOT / "main" / "usb_protocol.cpp"
SERIAL_PY = REPO_ROOT / "python_interface" / "serial_communication.py"


@pytest.fixture(scope="module")
def main_src() -> str:
    return MAIN_CPP.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def usb_src() -> str:
    return USB_HPP.read_text(encoding="utf-8") + "\n" + USB_CPP.read_text(encoding="utf-8")


def test_index_advances_on_decimation_grid_unconditionally(main_src):
    assert "rt->viz_raw_mv_accum += s.mv_oversampled;" in main_src
    assert "if (++rt->viz_counter >= adbs::kStreamDecimation)" in main_src
    assert "const uint32_t pkt_idx = rt->viz_sample_index++;" in main_src
    # Core 1 no condiciona el avance de la rejilla a commandMode
    assert "isCommandModeActive" not in main_src


def test_command_mode_pauses_only_packet_emission(usb_src):
    blackout_ms = int(re.search(r"kCommandModeDurationMs\s*=\s*(\d+)U", usb_src).group(1))
    assert blackout_ms == 200
    assert "if (isCommandModeActive())" in usb_src


def test_host_derives_timebase_from_index():
    serial_src = SERIAL_PY.read_text(encoding="utf-8")
    assert re.search(r"sample_index\s*\*\s*config\.STREAM_SAMPLE_INTERVAL", serial_src)
