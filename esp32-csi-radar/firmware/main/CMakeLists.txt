idf_component_register(
    SRCS "main.c" "detector.c" "oled.c"
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_wifi esp_netif esp_event nvs_flash lwip driver esp_timer
)
