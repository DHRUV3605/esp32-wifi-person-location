idf_component_register(SRCS "main.c" "link.c" "report.c"
                       INCLUDE_DIRS "."
                       PRIV_REQUIRES esp_wifi esp_netif esp_event nvs_flash
                                     esp_driver_gpio lwip)
