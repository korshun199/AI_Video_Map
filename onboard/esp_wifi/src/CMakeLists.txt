idf_component_register(
    SRCS "main.c"
    INCLUDE_DIRS "."
    REQUIRES eppp_link esp_wifi nvs_flash esp_event esp_netif esp_driver_uart esp_driver_gpio
)
