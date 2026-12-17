"""
Tests del protocolo binario v2 de 36 bytes entre ESP32-S3 (usb_protocol.cpp) y backend.

Todos los campos analógicos viajan directamente en milivoltios calibrados (float32 mV)
y las fases en radianes (float32 rad), independientemente de la atenuación o del ADC.
"""
import struct

import pytest

import config
from serial_communication import ArduinoController


def build_packet(
    sample_index: int = 0,
    raw_mv: float = 800.0,
    filtered_mv: float = 0.0,
    envelope_mv: float = 0.0,
    phase_rad: float = 0.0,
    pulse: int = 0,
    hfo_env_mv: float = 0.0,
    mvl_mv: float = 0.0,
    mvl_phase_rad: float = 0.0,
    corrupt_checksum: bool = False,
) -> bytes:
    """Replica exactamente UsbProtocol::packTelemetry() en main/usb_protocol.cpp."""
    payload = struct.pack(
        '<IffffBfff',
        sample_index,
        raw_mv,
        filtered_mv,
        envelope_mv,
        phase_rad,
        pulse,
        hfo_env_mv,
        mvl_mv,
        mvl_phase_rad,
    )
    assert len(payload) == config.PAYLOAD_LEN - 1, len(payload)

    checksum = 0
    for byte in payload:
        checksum ^= byte
    if corrupt_checksum:
        checksum ^= 0xFF

    packet = b'\xAA\x55' + payload + bytes([checksum])
    assert len(packet) == config.PACKET_TOTAL_LEN
    return packet


class FakeSerial:
    """Puerto serie mínimo en memoria, suficiente para read_visualization_data()."""

    def __init__(self, data: bytes = b''):
        self._buf = bytearray(data)
        self.timeout = 1.0
        self.is_open = True

    @property
    def in_waiting(self) -> int:
        return len(self._buf)

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._buf[:size])
        del self._buf[:size]
        return chunk

    def feed(self, data: bytes) -> None:
        self._buf.extend(data)


@pytest.fixture
def controller():
    ctrl = ArduinoController()
    ctrl.serial_port = FakeSerial()
    ctrl.connected = True
    return ctrl


def test_packet_layout_is_36_bytes():
    """El tamaño del paquete v2 y del payload deben coincidir con config."""
    assert config.PACKET_TOTAL_LEN == 36
    assert config.PAYLOAD_LEN == 34
    assert len(build_packet()) == 36


def test_roundtrip_decodes_all_fields(controller):
    controller.serial_port.feed(build_packet(
        sample_index=1234,
        raw_mv=1150.5,
        filtered_mv=125.25,
        envelope_mv=200.0,
        phase_rad=0.5,
        pulse=1,
        hfo_env_mv=12.5,
        mvl_mv=4.25,
        mvl_phase_rad=-1.0,
    ))

    data = controller.read_visualization_data()

    assert data is not None
    assert data['sample_index'] == 1234
    assert data['raw_mv'] == pytest.approx(1150.5, rel=1e-5)
    assert data['voltage'] == pytest.approx(1.1505, rel=1e-5)
    assert data['filtered'] == pytest.approx(0.12525, rel=1e-5)
    assert data['magnitude'] == pytest.approx(200.0, rel=1e-5)
    assert data['pulse_active'] is True
    assert data['hfo_envelope'] == pytest.approx(12.5, rel=1e-5)
    assert data['mvl'] == pytest.approx(4.25, rel=1e-5)
    assert data['mvl_phase_radians'] == pytest.approx(-1.0, rel=1e-5)


def test_cfc_fields_share_calibrated_millivolt_scale(controller):
    """Todos los campos de amplitud (magnitude, hfo_envelope, mvl) comparten escala mV."""
    val_mv = 185.5
    controller.serial_port.feed(build_packet(
        envelope_mv=val_mv, hfo_env_mv=val_mv, mvl_mv=val_mv,
    ))

    data = controller.read_visualization_data()
    assert data is not None
    assert data['magnitude'] == pytest.approx(val_mv, rel=1e-5)
    assert data['hfo_envelope'] == pytest.approx(val_mv, rel=1e-5)
    assert data['mvl'] == pytest.approx(val_mv, rel=1e-5)


def test_voltage_and_magnitude_are_consistent_in_volts_and_mv(controller):
    """raw_mv = 800 + 300 mV -> voltage = 1.100 V; envelope_mv = 300 mV -> magnitude = 300.0 mV."""
    controller.serial_port.feed(build_packet(raw_mv=1100.0, envelope_mv=300.0))

    data = controller.read_visualization_data()
    assert data is not None
    assert (data['voltage'] - 0.800) * 1000.0 == pytest.approx(data['magnitude'], rel=1e-5)


def test_bad_checksum_packet_is_discarded(controller):
    controller.serial_port.feed(build_packet(sample_index=7, corrupt_checksum=True))
    assert controller.read_visualization_data() is None


def test_good_packet_after_bad_one_is_recovered(controller):
    controller.serial_port.feed(build_packet(sample_index=1, corrupt_checksum=True))
    controller.serial_port.feed(build_packet(sample_index=2))

    data = controller.read_visualization_data()
    assert data is not None
    assert data['sample_index'] == 2


def test_partial_packet_returns_none(controller):
    controller.serial_port.feed(build_packet()[:20])
    assert controller.read_visualization_data() is None


def test_timestamp_uses_stream_sample_rate(controller):
    """El timestamp deriva del índice a 1000.0 Hz (decimado 5:1 de 5000 Hz)."""
    controller.serial_port.feed(build_packet(sample_index=1000))

    data = controller.read_visualization_data()
    assert data is not None
    assert data['timestamp'] == pytest.approx(1.0, rel=1e-9)


def test_read_returns_none_while_another_thread_holds_the_port(controller):
    import threading

    controller.serial_port.feed(build_packet())
    acquired = threading.Event()
    release = threading.Event()

    def hold_lock():
        with controller._port_lock:
            acquired.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert acquired.wait(timeout=5)

    try:
        assert controller.read_visualization_data() is None
    finally:
        release.set()
        holder.join(timeout=5)

    assert controller.read_visualization_data() is not None
