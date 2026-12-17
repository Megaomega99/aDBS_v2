"""
Módulo de grabación de datos - aDBSinador
Permite grabar los datos del stream en tiempo real a archivos CSV

Características:
- Grabación en formato CSV para fácil análisis
- Nombres de archivo con timestamp automático
- Gestión de directorio de grabaciones
- Control de estado (grabando/detenido)
"""

import csv
import os
import logging
import re
from datetime import datetime
from typing import Optional, Dict, List
import threading
from pathlib import Path


logger = logging.getLogger(__name__)


class DataRecorder:
    """
    Clase para grabar datos del stream en tiempo real

    Maneja la creación de archivos CSV, escritura de datos y
    gestión del directorio de grabaciones.
    """

    def __init__(self, recordings_dir: str = "recordings"):
        """
        Inicializa el grabador de datos

        Args:
            recordings_dir: Directorio donde se guardarán las grabaciones
        """
        self.recordings_dir = str(Path(recordings_dir).resolve())
        self.is_recording = False
        self.current_file = None
        self.csv_writer = None
        self.current_filename = None
        self.samples_recorded = 0
        self.recording_start_time = None
        self.lock = threading.Lock()  # Para thread-safety

        # Crear directorio si no existe
        os.makedirs(self.recordings_dir, exist_ok=True)

    def _sanitize_filename(self, filename: str) -> Optional[str]:
        cleaned = filename.strip().replace(' ', '_')
        if not cleaned:
            return None
        if not cleaned.endswith('.csv'):
            cleaned += '.csv'
        if '/' in cleaned or '\\' in cleaned:
            return None
        if '..' in cleaned:
            return None
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.csv", cleaned):
            return None
        return cleaned

    def _resolve_safe_path(self, filename: str) -> Optional[Path]:
        safe_name = self._sanitize_filename(filename)
        if safe_name is None:
            return None
        base = Path(self.recordings_dir).resolve()
        candidate = (base / safe_name).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate

    def start_recording(self, filename: Optional[str] = None) -> Dict:
        """
        Inicia una nueva grabación

        Args:
            filename: Nombre opcional del archivo (se añadirá extensión .csv)
                     Si no se proporciona, se genera automáticamente

        Returns:
            Dict con información del estado:
            {
                "success": bool,
                "message": str,
                "filename": str,
                "path": str
            }
        """
        with self.lock:
            if self.is_recording:
                return {
                    "success": False,
                    "message": "A recording is already in progress",
                    "filename": self.current_filename
                }

            try:
                # Generar nombre de archivo si no se proporcionó
                if filename is None:
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    filename = f"recording_{timestamp}.csv"

                safe_path = self._resolve_safe_path(filename)
                if safe_path is None:
                    return {
                        "success": False,
                        "message": "Invalid file name. Use only letters, digits, dot, dash or underscore.",
                        "filename": None
                    }

                # Crear path completo
                filepath = str(safe_path)
                filename = safe_path.name

                # Abrir archivo CSV
                self.current_file = open(filepath, 'w', newline='', encoding='utf-8')
                self.csv_writer = csv.writer(self.current_file)

                # Escribir cabecera
                # Columnas PAC/MVL (mvl, mvl_phase_degrees, hfo_envelope) añadidas
                # al final para que las grabaciones antiguas sigan siendo legibles
                # si se cargan con un parser posicional.
                self.csv_writer.writerow([
                    'sample_index',
                    'timestamp',
                    'host_timestamp',
                    'voltage',
                    'filtered',
                    'magnitude',
                    'phase_degrees',
                    'pulse_active',
                    'mvl',
                    'mvl_normalized',
                    'mvl_phase_degrees',
                    'hfo_envelope',
                ])

                # Actualizar estado
                self.is_recording = True
                self.current_filename = filename
                self.samples_recorded = 0
                self.recording_start_time = datetime.now()

                return {
                    "success": True,
                    "message": f"Recording started: {filename}",
                    "filename": filename,
                    "path": filepath
                }

            except Exception as e:
                # Limpiar en caso de error
                if self.current_file:
                    self.current_file.close()
                    self.current_file = None
                logger.exception("Error al iniciar grabación")

                return {
                    "success": False,
                    "message": f"Failed to start recording: {str(e)}",
                    "filename": None
                }

    def record_sample(self, data: Dict) -> bool:
        """
        Graba una muestra de datos

        Args:
            data: Diccionario con los datos del stream. Debe contener:
                  sample_index, timestamp, host_timestamp, voltage (V),
                  filtered (V), magnitude (mV), phase_degrees, pulse_active.
                  Opcionalmente: mvl (mV), mvl_normalized (adimensional),
                  mvl_phase_degrees, hfo_envelope (mV). Cuando CFC está
                  deshabilitado en el firmware, estos campos son 0.0.

        Returns:
            True si se grabó exitosamente, False en caso contrario
        """
        with self.lock:
            if not self.is_recording or not self.csv_writer:
                return False

            try:
                # Escribir fila de datos
                self.csv_writer.writerow([
                    data.get('sample_index', 0),
                    data.get('timestamp', 0.0),
                    data.get('host_timestamp', 0.0),
                    data.get('voltage', 0.0),
                    data.get('filtered', 0.0),
                    data.get('magnitude', 0.0),
                    data.get('phase_degrees', 0.0),
                    1 if data.get('pulse_active', False) else 0,
                    data.get('mvl', 0.0),
                    data.get('mvl_normalized', 0.0),
                    data.get('mvl_phase_degrees', 0.0),
                    data.get('hfo_envelope', 0.0),
                ])

                self.samples_recorded += 1

                # Flush cada 100 muestras para evitar pérdida de datos
                if self.samples_recorded % 100 == 0:
                    self.current_file.flush()

                return True

            except Exception:
                logger.exception("Error al grabar muestra")
                return False

    def stop_recording(self) -> Dict:
        """
        Detiene la grabación actual

        Returns:
            Dict con información del estado:
            {
                "success": bool,
                "message": str,
                "filename": str,
                "samples_recorded": int,
                "duration_seconds": float
            }
        """
        with self.lock:
            if not self.is_recording:
                return {
                    "success": False,
                    "message": "There is no recording in progress",
                    "filename": None,
                    "samples_recorded": 0,
                    "duration_seconds": 0.0
                }

            try:
                # Calcular duración
                duration = (datetime.now() - self.recording_start_time).total_seconds()

                # Cerrar archivo
                if self.current_file:
                    self.current_file.flush()
                    self.current_file.close()

                # Guardar información antes de resetear
                filename = self.current_filename
                samples = self.samples_recorded

                # Resetear estado
                self.is_recording = False
                self.current_file = None
                self.csv_writer = None
                self.current_filename = None

                return {
                    "success": True,
                    "message": f"Recording stopped: {filename}",
                    "filename": filename,
                    "samples_recorded": samples,
                    "duration_seconds": duration
                }

            except Exception as e:
                return {
                    "success": False,
                    "message": f"Failed to stop recording: {str(e)}",
                    "filename": self.current_filename,
                    "samples_recorded": self.samples_recorded,
                    "duration_seconds": 0.0
                }

    def get_status(self) -> Dict:
        """
        Obtiene el estado actual de la grabación

        Returns:
            Dict con información del estado actual
        """
        with self.lock:
            if self.is_recording:
                duration = (datetime.now() - self.recording_start_time).total_seconds()
                return {
                    "is_recording": True,
                    "filename": self.current_filename,
                    "samples_recorded": self.samples_recorded,
                    "duration_seconds": duration
                }
            else:
                return {
                    "is_recording": False,
                    "filename": None,
                    "samples_recorded": 0,
                    "duration_seconds": 0.0
                }

    def list_recordings(self) -> List[Dict]:
        """
        Lista todas las grabaciones disponibles

        Returns:
            Lista de diccionarios con información de cada grabación
        """
        recordings = []

        try:
            if not os.path.exists(self.recordings_dir):
                return recordings

            for filename in os.listdir(self.recordings_dir):
                if filename.endswith('.csv'):
                    filepath = os.path.join(self.recordings_dir, filename)
                    file_stat = os.stat(filepath)

                    recordings.append({
                        "filename": filename,
                        "size_bytes": file_stat.st_size,
                        "size_mb": round(file_stat.st_size / (1024 * 1024), 2),
                        "created": datetime.fromtimestamp(file_stat.st_ctime).isoformat(),
                        "modified": datetime.fromtimestamp(file_stat.st_mtime).isoformat()
                    })

            # Ordenar por fecha de modificación (más reciente primero)
            recordings.sort(key=lambda x: x['modified'], reverse=True)

        except Exception:
            logger.exception("Error al listar grabaciones")

        return recordings

    def get_recording_path(self, filename: str) -> Optional[str]:
        """
        Obtiene la ruta completa de una grabación

        Args:
            filename: Nombre del archivo de grabación

        Returns:
            Ruta completa del archivo si existe, None en caso contrario
        """
        safe_path = self._resolve_safe_path(filename)
        if safe_path and safe_path.exists():
            return str(safe_path)
        return None

    def delete_recording(self, filename: str) -> Dict:
        """
        Elimina una grabación

        Args:
            filename: Nombre del archivo a eliminar

        Returns:
            Dict con información del resultado
        """
        try:
            filepath = self.get_recording_path(filename)
            if filepath:
                os.remove(filepath)
                return {
                    "success": True,
                    "message": f"Recording deleted: {filename}"
                }
            else:
                return {
                    "success": False,
                    "message": f"Recording not found: {filename}"
                }
        except Exception as e:
            return {
                "success": False,
                "message": f"Failed to delete recording: {str(e)}"
            }
