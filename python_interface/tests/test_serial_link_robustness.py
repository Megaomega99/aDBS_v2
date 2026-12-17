"""
Robustez del enlace serial ante errores y reconexiones.

Dos defectos que dejaban el controlador en un estado del que no sabía salir:

1. `connect()` asignaba `self.serial_port` sin cerrar el handle anterior. Dos
   POST /api/connect seguidos sin desconectar dejaban el primer puerto abierto y
   sin referencia: el sistema operativo lo mantiene tomado, así que reconectar
   al mismo dispositivo falla con "resource busy" y no hay manera de liberarlo
   sin reiniciar el backend.

2. Una `SerialException` en `read_visualization_data` se registraba y devolvía
   None, pero dejaba `self.connected = True`. El bucle de /ws/data sigue
   llamando indefinidamente, así que desenchufar el USB producía un log infinito
   y la UI seguía diciendo "conectado". Marcar el enlace como caído es lo que
   permite que la interfaz muestre el estado real y que el operador reconecte.
"""
import serial

import serial_communication
from serial_communication import ArduinoController


class FakeSerial:
    """Doble mínimo de serial.Serial con registro de cierre."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.is_open = True
        self.close_count = 0
        self._in_waiting = 0
        self.timeout = kwargs.get("timeout", 2.0)

    def open(self):
        self.is_open = True

    @property
    def in_waiting(self):
        return self._in_waiting

    def close(self):
        self.close_count += 1
        self.is_open = False

    def reset_input_buffer(self):
        pass

    def reset_output_buffer(self):
        pass


class ExplodingSerial(FakeSerial):
    """El puerto desaparece a media lectura (cable desenchufado)."""

    @property
    def in_waiting(self):
        raise serial.SerialException("device reports readiness but returned no data")


def _patch_serial(monkeypatch, cls=FakeSerial):
    created = []

    def factory(**kwargs):
        port = cls(**kwargs)
        created.append(port)
        return port

    monkeypatch.setattr(serial_communication.serial, "Serial", factory)
    monkeypatch.setattr(serial_communication.time, "sleep", lambda *_: None)
    return created


# ===== 1. Fuga de handle al reconectar =====

def test_connect_closes_the_previous_port(monkeypatch):
    created = _patch_serial(monkeypatch)
    controller = ArduinoController()

    assert controller.connect("/dev/ttyACM0") is True
    assert controller.connect("/dev/ttyACM1") is True

    assert len(created) == 2
    assert created[0].close_count == 1, (
        "el primer handle quedó abierto y sin referencia: el puerto sigue tomado "
        "por el proceso y no se puede reconectar a ese dispositivo"
    )
    assert created[1].is_open is True
    assert controller.serial_port is created[1]


def test_reconnecting_to_the_same_port_works(monkeypatch):
    """El caso real: el operador reconecta al mismo /dev sin desconectar antes."""
    created = _patch_serial(monkeypatch)
    controller = ArduinoController()

    controller.connect("/dev/ttyACM0")
    controller.connect("/dev/ttyACM0")

    assert created[0].close_count == 1
    assert controller.connected is True


def test_disconnect_after_reconnect_leaves_nothing_open(monkeypatch):
    created = _patch_serial(monkeypatch)
    controller = ArduinoController()

    controller.connect("/dev/ttyACM0")
    controller.connect("/dev/ttyACM1")
    controller.disconnect()

    assert all(not port.is_open for port in created), "quedó algún puerto abierto"
    assert controller.connected is False


def test_a_failed_connect_still_releases_the_previous_port(monkeypatch):
    """Si el puerto nuevo no abre, el viejo no debe quedar colgando."""
    created = _patch_serial(monkeypatch)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")

    def failing_factory(**kwargs):
        raise serial.SerialException("could not open port")

    monkeypatch.setattr(serial_communication.serial, "Serial", failing_factory)

    assert controller.connect("/dev/ttyACM1") is False
    assert controller.connected is False
    assert created[0].close_count == 1


# ===== 2. Estado del enlace tras un fallo de lectura =====

def test_serial_error_while_reading_marks_the_link_as_down(monkeypatch):
    _patch_serial(monkeypatch, ExplodingSerial)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")
    assert controller.connected is True

    assert controller.read_visualization_data() is None
    assert controller.connected is False, (
        "tras una SerialException el enlace sigue marcado como conectado: el "
        "bucle de /ws/data reintenta para siempre y la UI miente sobre el estado"
    )


def test_reading_a_down_link_does_not_keep_raising(monkeypatch):
    """Una vez caído, leer debe salir en seco sin volver a tocar el puerto."""
    _patch_serial(monkeypatch, ExplodingSerial)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")

    controller.read_visualization_data()
    for _ in range(5):
        assert controller.read_visualization_data() is None
    assert controller.connected is False


def test_the_port_lock_is_released_after_a_read_error(monkeypatch):
    """
    Si el lock no se libera, el siguiente comando enviado desde to_thread se
    bloquea y el backend se queda mudo.
    """
    _patch_serial(monkeypatch, ExplodingSerial)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")

    controller.read_visualization_data()

    assert controller._port_lock.acquire(blocking=False), (
        "el lock del puerto quedó tomado tras el error"
    )
    controller._port_lock.release()


def test_a_healthy_read_with_no_data_keeps_the_link_up(monkeypatch):
    """Sin bytes disponibles no es un error: no debe marcar el enlace como caído."""
    _patch_serial(monkeypatch, FakeSerial)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")

    assert controller.read_visualization_data() is None
    assert controller.connected is True


# ===== 3. connect/disconnect no deben cursar con una lectura =====

def test_connect_and_disconnect_hold_the_port_lock(monkeypatch):
    """
    `connect()` y `disconnect()` reasignan `self.serial_port`, que
    `read_visualization_data` usa después de comprobarlo. Sin tomar el lock,
    un disconnect desde asyncio.to_thread puede dejar `serial_port = None`
    entre la comprobación y el uso, y la lectura muere con AttributeError
    (registrado como "error inesperado", con traceback y sin explicación).

    Se comprueba observando que el lock está tomado durante la operación.
    """
    holders = []

    class LockObservingSerial(FakeSerial):
        def reset_input_buffer(self):
            # Ejecuta dentro de connect(): si el lock estuviera libre aquí,
            # una lectura concurrente podría entrar.
            holders.append(_lock_is_held(controller))

    _patch_serial(monkeypatch, LockObservingSerial)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")

    assert holders == [True], "connect() no mantiene el lock del puerto mientras abre"


def _lock_is_held(controller) -> bool:
    """
    True si el lock está tomado. Se prueba desde otro hilo porque el lock es
    reentrante: en el hilo que lo posee, acquire() siempre tiene éxito.
    """
    import threading as _t

    result = {}

    def probe():
        acquired = controller._port_lock.acquire(blocking=False)
        result["held"] = not acquired
        if acquired:
            controller._port_lock.release()

    thread = _t.Thread(target=probe)
    thread.start()
    thread.join()
    return result["held"]


def test_a_read_during_disconnect_does_not_explode(monkeypatch):
    """
    Reproduce la carrera de forma determinista: la lectura se cuela justo
    después de la comprobación de `serial_port`. Con el lock tomado por
    disconnect(), la lectura sale limpia por el camino de "puerto ocupado" en
    lugar de tropezar con un None.
    """
    _patch_serial(monkeypatch, FakeSerial)
    controller = ArduinoController()
    controller.connect("/dev/ttyACM0")

    # Simula el estado intermedio: el lock lo tiene el hilo que desconecta.
    import threading as _t

    entered = _t.Event()
    release = _t.Event()

    def disconnecting():
        with controller._port_lock:
            entered.set()
            release.wait(timeout=5)

    thread = _t.Thread(target=disconnecting)
    thread.start()
    entered.wait(timeout=5)

    # El lock está tomado por el otro hilo: la lectura debe rendirse sin excepción.
    assert controller.read_visualization_data() is None

    release.set()
    thread.join()
