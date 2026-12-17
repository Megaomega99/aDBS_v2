idf_component_register(
    SRCS
        "main.cpp"
        "adc_acq.cpp"
        "phase_estimators.cpp"
        "dsp_pipeline.cpp"
        "pulse_gen.cpp"
        "usb_protocol.cpp"
    INCLUDE_DIRS "."
    PRIV_REQUIRES
        spi_flash
        esp_timer
        esp_psram
        esp_driver_gpio
        esp_adc
        esp_driver_usb_serial_jtag
)
