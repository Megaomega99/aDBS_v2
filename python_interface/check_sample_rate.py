"""
Herramienta de diagnóstico: verifica la frecuencia de muestreo real del Arduino.

Cuenta paquetes recibidos durante unos segundos y calcula:
- Frecuencia de stream (esperado: 1012 Hz)
- Frecuencia de muestreo real (esperado: 2024 Hz = stream x SERIAL_DECIMATION)
- Errores de checksum y huecos en el índice de muestra (paquetes perdidos)

Este script NO es parte de la suite de pytest: abre el puerto serie y por tanto
no puede convivir con el servidor web. Ejecútelo con el servidor parado.

Uso:
    python check_sample_rate.py                 # autodetecta el puerto
    python check_sample_rate.py /dev/ttyACM0    # puerto explícito
    python check_sample_rate.py COM6 10         # puerto + duración en segundos
"""

import struct
import sys
import time

import serial

import config
from serial_communication import list_available_ports

BAUDRATE = config.SERIAL_BAUDRATE
DEFAULT_TEST_DURATION = 5  # segundos

PACKET_TOTAL_LEN = config.PACKET_TOTAL_LEN  # 34
PAYLOAD_LEN = config.PAYLOAD_LEN            # 32
SYNC = b'\xAA\x55'


def autodetect_port() -> str:
    """Devuelve el primer puerto que parezca un Arduino, o sale con error."""
    ports = list_available_ports()
    if not ports:
        print("[ERROR] No se detectó ningún puerto serie.")
        sys.exit(1)

    for device, description in ports:
        if any(tag in description.lower() for tag in ("arduino", "due", "acm", "usb")):
            print(f"Puerto autodetectado: {device} ({description})")
            return device

    device, description = ports[0]
    print(f"Usando el primer puerto disponible: {device} ({description})")
    return device


def main(port: str, duration: float) -> int:
    print("=== Test de Frecuencia de Muestreo ===")
    print(f"Puerto:    {port}")
    print(f"Baudrate:  {BAUDRATE}")
    print(f"Duración:  {duration} s")
    print(f"Paquete:   {PACKET_TOTAL_LEN} bytes ({PAYLOAD_LEN} de payload)\n")

    try:
        ser = serial.Serial(port, BAUDRATE, timeout=0.1)
    except serial.SerialException as exc:
        print(f"[ERROR] No se pudo abrir {port}: {exc}")
        return 1

    with ser:
        print("Conectando (esperando reset del Arduino)...")
        time.sleep(2.5)
        ser.reset_input_buffer()
        print("Conectado.\n")

        packet_count = 0
        checksum_errors = 0
        first_index = None
        last_index = None
        dropped = 0

        start = time.time()
        last_print = start

        print("Contando paquetes...")
        while (time.time() - start) < duration:
            now = time.time()
            if now - last_print >= 1.0:
                print(f"  {now - start:.0f}s: {packet_count} paquetes, "
                      f"{checksum_errors} errores CRC, {dropped} perdidos")
                last_print = now

            # Buscar sync 0xAA 0x55
            if ser.read(1) != SYNC[0:1]:
                continue
            if ser.read(1) != SYNC[1:2]:
                continue

            payload = ser.read(PAYLOAD_LEN)
            if len(payload) != PAYLOAD_LEN:
                continue

            # Checksum XOR sobre los primeros PAYLOAD_LEN-1 bytes
            checksum_calc = 0
            for i in range(PAYLOAD_LEN - 1):
                checksum_calc ^= payload[i]
            if checksum_calc != payload[PAYLOAD_LEN - 1]:
                checksum_errors += 1
                continue

            sample_index = struct.unpack('<I', payload[0:4])[0]
            if first_index is None:
                first_index = sample_index
            elif sample_index > last_index + 1:
                dropped += sample_index - last_index - 1
            last_index = sample_index

            packet_count += 1

        elapsed = time.time() - start

    print("\n=== RESULTADOS ===")
    print(f"Tiempo transcurrido:  {elapsed:.2f} s")
    print(f"Paquetes válidos:     {packet_count}")
    print(f"Errores de checksum:  {checksum_errors}")
    print(f"Paquetes perdidos:    {dropped}")

    if packet_count == 0:
        print("\n[ERROR] No se recibieron paquetes válidos.")
        print("        Compruebe que el firmware está cargado y que ningún otro")
        print("        proceso (p.ej. el servidor web) tiene el puerto abierto.")
        return 1

    stream_rate = packet_count / elapsed
    sample_rate = stream_rate * config.SERIAL_DECIMATION

    print(f"\nFrecuencia de stream:   {stream_rate:.1f} Hz "
          f"(esperado: {config.STREAM_SAMPLE_RATE:.0f} Hz)")
    print(f"Frecuencia de muestreo: {sample_rate:.1f} Hz "
          f"(esperado: {config.DEFAULT_SAMPLE_RATE:.0f} Hz)")

    if first_index is not None and last_index is not None:
        span = last_index - first_index
        index_rate = span / elapsed
        print("\nVerificación por índices de muestra:")
        print(f"  Primer índice:  {first_index}")
        print(f"  Último índice:  {last_index}")
        print(f"  Span:           {span}")
        print(f"  Tasa de stream: {index_rate:.1f} Hz")
        print(f"  Muestreo real:  {index_rate * config.SERIAL_DECIMATION:.1f} Hz")
        if span > 0:
            loss_pct = 100.0 * dropped / span
            print(f"  Pérdida:        {loss_pct:.2f} %")

    # Evaluación con tolerancia de ±5 % sobre la tasa nominal
    tolerance = 0.05
    lo = config.DEFAULT_SAMPLE_RATE * (1 - tolerance)
    hi = config.DEFAULT_SAMPLE_RATE * (1 + tolerance)
    if lo < sample_rate < hi:
        print("\n[OK] Frecuencia de muestreo dentro de tolerancia (±5 %).")
        return 0
    if sample_rate <= lo:
        print("\n[WARN] Frecuencia baja: probable pérdida de muestras o "
              "backpressure en el puerto USB.")
    else:
        print("\n[WARN] Frecuencia alta: revise SAMPLING_INTERVAL_US en el firmware.")
    return 2


if __name__ == "__main__":
    cli_port = sys.argv[1] if len(sys.argv) > 1 else autodetect_port()
    cli_duration = float(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_TEST_DURATION
    sys.exit(main(cli_port, cli_duration))
