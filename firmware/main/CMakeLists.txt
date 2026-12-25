idf_component_register(
    SRCS "voice_main.c" "wifi_portal.c"
    INCLUDE_DIRS "."
    REQUIRES bsp esp_timer esp_driver_usb_serial_jtag nvs_flash esp_wifi esp_event esp_netif lwip wpa_supplicant esp_http_server app_update mbedtls
)
