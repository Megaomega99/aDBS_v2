"""
Fija la identidad del hardware objetivo de aDBS 2.0v:
ESP32-S3-DevKitC-1-N32R16V (ESP32-S3-WROOM-2-N32R16V, ESP-IDF v6.1).
"""
from pathlib import Path

import config

REPO_ROOT = Path(__file__).resolve().parents[2]
SDKCONFIG_DEFAULTS = REPO_ROOT / "sdkconfig.defaults"
README = REPO_ROOT / "README.md"
MAIN_DIR = REPO_ROOT / "main"


def test_target_hardware_identity_is_esp32s3_n32r16v():
    assert config.HARDWARE_TARGET == "ESP32-S3-DevKitC-1-N32R16V"
    sdk = SDKCONFIG_DEFAULTS.read_text(encoding="utf-8")
    assert 'CONFIG_IDF_TARGET="esp32s3"' in sdk
    assert "CONFIG_ESPTOOLPY_OCT_FLASH=y" in sdk
    assert "CONFIG_ESPTOOLPY_FLASHSIZE_32MB=y" in sdk
    assert "CONFIG_SPIRAM_MODE_OCT=y" in sdk
    assert "CONFIG_ESP_DEFAULT_CPU_FREQ_MHZ_240=y" in sdk
    assert "CONFIG_ADC_CONTINUOUS_ISR_IRAM_SAFE=y" in sdk


def test_dual_port_console_isolation_is_configured():
    sdk = SDKCONFIG_DEFAULTS.read_text(encoding="utf-8")
    assert "CONFIG_ESP_CONSOLE_UART_DEFAULT=y" in sdk
    assert "CONFIG_ESP_CONSOLE_SECONDARY_NONE=y" in sdk


def test_readme_identifies_esp32s3_and_reserved_pins():
    text = README.read_text(encoding="utf-8")
    assert "ESP32-S3-DevKitC-1-N32R16V" in text
    assert "GPIO4" in text
    assert "GPIO6" in text
    assert "GPIO 33–37" in text
    assert "GPIO 47–48" in text


def test_adc2_dma_is_never_used_in_firmware():
    """Errata [ADC-183]: prohibido usar ADC2 en modo continuo DMA en ESP32-S3."""
    adc_cpp = (MAIN_DIR / "adc_acq.cpp").read_text(encoding="utf-8")
    assert "ADC_UNIT_1" in adc_cpp
    assert "ADC_CONV_SINGLE_UNIT_1" in adc_cpp
    assert "ADC_UNIT_2" not in adc_cpp
