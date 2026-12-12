/*
 * SPDX-License-Identifier: Apache-2.0
 * Copyright 2026 Kevin Hagy
 */

#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <errno.h>
#include <stdio.h>
#include <unistd.h>

#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "eppp_link.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "nvs.h"
#include "nvs_flash.h"

#define SERIAL_UART UART_NUM_2
#define SERIAL_TX GPIO_NUM_25
#define SERIAL_RX GPIO_NUM_26
#define PROVISION_BAUD 115200
#define PPP_BAUD 115200
#define READY_LED GPIO_NUM_2
#define INDICATOR_RED GPIO_NUM_13
#define INDICATOR_YELLOW GPIO_NUM_14
#define INDICATOR_GREEN GPIO_NUM_27
#define INDICATOR_BLUE GPIO_NUM_32
#define INDICATOR_PORT 41414
#define WIFI_READY_BIT BIT0

#define PROVISION_MAGIC "ECFG"
#define PROVISION_VERSION 1
#define PROVISION_MARKER "ESP32-WIFI-DONGLE PROVISION 1\n"
#define PROVISION_OK "ESP32-WIFI-DONGLE OK\n"
#define PROVISION_ERR "ESP32-WIFI-DONGLE ERR\n"

static EventGroupHandle_t wifi_events;
static esp_netif_t *wifi_netif;

/* Настраивает четыре внешних индикатора как выходы с начальным уровнем 0. */
static void indicator_init(void)
{
    gpio_config_t config = {
        .pin_bit_mask = (1ULL << INDICATOR_RED) | (1ULL << INDICATOR_YELLOW) |
                        (1ULL << INDICATOR_GREEN) | (1ULL << INDICATOR_BLUE),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&config));
    gpio_set_level(INDICATOR_RED, 0);
    gpio_set_level(INDICATOR_YELLOW, 0);
    gpio_set_level(INDICATOR_GREEN, 0);
    gpio_set_level(INDICATOR_BLUE, 0);
}

/* Возвращает GPIO и цвет для разрешённой команды UDP. */
static gpio_num_t indicator_gpio(const char *color)
{
    if (strcmp(color, "red") == 0) return INDICATOR_RED;
    if (strcmp(color, "yellow") == 0) return INDICATOR_YELLOW;
    if (strcmp(color, "green") == 0) return INDICATOR_GREEN;
    if (strcmp(color, "blue") == 0) return INDICATOR_BLUE;
    return GPIO_NUM_NC;
}

/* Мигает выбранным светодиодом только после команды из домашней Wi-Fi сети. */
static void indicator_task(void *context)
{
    (void)context;
    int server = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (server < 0) {
        vTaskDelete(NULL);
        return;
    }
    struct sockaddr_in local = {.sin_family = AF_INET, .sin_port = htons(INDICATOR_PORT),
                                .sin_addr.s_addr = htonl(INADDR_ANY)};
    if (bind(server, (struct sockaddr *)&local, sizeof(local)) != 0) {
        close(server);
        vTaskDelete(NULL);
        return;
    }

    while (true) {
        char color[16] = {0};
        struct sockaddr_in sender = {0};
        socklen_t sender_len = sizeof(sender);
        int received = recvfrom(server, color, sizeof(color) - 1, 0,
                                (struct sockaddr *)&sender, &sender_len);
        if (received <= 0) continue;

        gpio_num_t pin = indicator_gpio(color);
        bool test = strcmp(color, "test") == 0;
        bool valid = pin != GPIO_NUM_NC || test;
        if (!valid) {
            const char reply[] = "ERR color";
            sendto(server, reply, sizeof(reply) - 1, 0, (struct sockaddr *)&sender, sender_len);
            continue;
        }

        const gpio_num_t colors[] = {INDICATOR_RED, INDICATOR_BLUE,
                                     INDICATOR_YELLOW, INDICATOR_GREEN};
        size_t color_count = test ? sizeof(colors) / sizeof(colors[0]) : 1;
        for (size_t i = 0; i < color_count; ++i) {
            gpio_num_t selected = test ? colors[i] : pin;
            unsigned pulse_count = test ? 1 : 3;
            for (unsigned pulse = 0; pulse < pulse_count; ++pulse) {
                gpio_set_level(selected, 1);
                vTaskDelay(pdMS_TO_TICKS(250));
                gpio_set_level(selected, 0);
                vTaskDelay(pdMS_TO_TICKS(250));
            }
        }
        char reply[24];
        int reply_len = snprintf(reply, sizeof(reply), "OK %s", color);
        sendto(server, reply, reply_len, 0, (struct sockaddr *)&sender, sender_len);
    }
}
/* Передаёт SSH-байты без интерпретации и корректно обрабатывает частичную запись. */
static bool send_all(int fd, const uint8_t *data, size_t length)
{
    while (length > 0) {
        int sent = send(fd, data, length, 0);
        if (sent <= 0) {
            if (sent < 0 && errno == EINTR) continue;
            return false;
        }
        data += sent;
        length -= (size_t)sent;
    }
    return true;
}

/* Переносит уже защищённый SSH-поток; аутентификацию выполняет Orange Pi. */
static void relay_ssh(int client, int board)
{
    uint8_t buffer[1024];
    struct timeval send_timeout = {.tv_sec = 10, .tv_usec = 0};
    if (setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout)) != 0 ||
        setsockopt(board, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout)) != 0) return;
    while (true) {
        fd_set readfds;
        FD_ZERO(&readfds);
        FD_SET(client, &readfds);
        FD_SET(board, &readfds);
        struct timeval timeout = {.tv_sec = 120, .tv_usec = 0};
        int ready = select((client > board ? client : board) + 1, &readfds, NULL, NULL, &timeout);
        if (ready <= 0) {
            if (ready < 0 && errno == EINTR) continue;
            return;
        }
        int source = FD_ISSET(client, &readfds) ? client : board;
        int destination = source == client ? board : client;
        int received = recv(source, buffer, sizeof(buffer), 0);
        if (received <= 0 || !send_all(destination, buffer, (size_t)received)) return;
    }
}

/* Создаёт соединение к плате с адреса PPP, даже если Ethernet ещё подключён. */
static void serve_ssh(void)
{
    while (true) {
        int server = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (server < 0) { vTaskDelay(pdMS_TO_TICKS(5000)); continue; }
        int enabled = 1;
        setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &enabled, sizeof(enabled));
        struct sockaddr_in local = {.sin_family = AF_INET, .sin_port = htons(22),
                                    .sin_addr.s_addr = htonl(INADDR_ANY)};
        if (bind(server, (struct sockaddr *)&local, sizeof(local)) != 0 || listen(server, 2) != 0) {
            close(server);
            vTaskDelay(pdMS_TO_TICKS(5000));
            continue;
        }
        while (true) {
            int client = accept(server, NULL, NULL);
            if (client < 0) break;
            int board = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
            if (board >= 0) {
                struct sockaddr_in peer = {.sin_family = AF_INET, .sin_port = htons(22),
                                           .sin_addr.s_addr = EPPP_DEFAULT_CLIENT_IP()};
                if (connect(board, (struct sockaddr *)&peer, sizeof(peer)) == 0) relay_ssh(client, board);
                close(board);
            }
            close(client);
        }
        close(server);
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

static void secure_clear(void *buffer, size_t len)
{
    volatile uint8_t *bytes = buffer;
    while (len != 0) {
        *bytes++ = 0;
        --len;
    }
}

static uint32_t crc32_update(uint32_t crc, const uint8_t *data, size_t len)
{
    crc = ~crc;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; ++bit) {
            crc = (crc >> 1) ^ (0xEDB88320U & (uint32_t)-(int32_t)(crc & 1U));
        }
    }
    return ~crc;
}

static bool load_credentials(char ssid[33], char psk[65])
{
    nvs_handle_t nvs;
    if (nvs_open("wifi_dongle", NVS_READONLY, &nvs) != ESP_OK) {
        return false;
    }

    size_t ssid_len = 33;
    size_t psk_len = 65;
    esp_err_t a = nvs_get_str(nvs, "ssid", ssid, &ssid_len);
    esp_err_t b = nvs_get_str(nvs, "psk", psk, &psk_len);
    nvs_close(nvs);
    return a == ESP_OK && b == ESP_OK && ssid_len > 1 && ssid_len <= 33 && psk_len <= 65;
}

static bool save_credentials(const uint8_t *ssid, size_t ssid_len,
                             const uint8_t *psk, size_t psk_len)
{
    if (ssid_len == 0 || ssid_len > 32 || psk_len > 64) {
        return false;
    }

    char ssid_text[33] = {0};
    char psk_text[65] = {0};
    memcpy(ssid_text, ssid, ssid_len);
    memcpy(psk_text, psk, psk_len);

    nvs_handle_t nvs;
    esp_err_t err = nvs_open("wifi_dongle", NVS_READWRITE, &nvs);
    if (err == ESP_OK) {
        err = nvs_set_str(nvs, "ssid", ssid_text);
        if (err == ESP_OK) {
            err = nvs_set_str(nvs, "psk", psk_text);
        }
        if (err == ESP_OK) {
            err = nvs_commit(nvs);
        }
        nvs_close(nvs);
    }

    secure_clear(ssid_text, sizeof(ssid_text));
    secure_clear(psk_text, sizeof(psk_text));
    return err == ESP_OK;
}

static bool uart_read_exact(uint8_t *buffer, size_t len, TickType_t timeout)
{
    TickType_t deadline = xTaskGetTickCount() + timeout;
    size_t offset = 0;
    while (offset < len) {
        TickType_t now = xTaskGetTickCount();
        if ((int32_t)(deadline - now) <= 0) {
            return false;
        }
        int got = uart_read_bytes(SERIAL_UART, buffer + offset, len - offset,
                                  deadline - now);
        if (got > 0) {
            offset += (size_t)got;
        }
    }
    return true;
}

static void provision_uart_start(void)
{
    const uart_config_t cfg = {
        .baud_rate = PROVISION_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(SERIAL_UART, 2048, 0, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(SERIAL_UART, &cfg));
    ESP_ERROR_CHECK(uart_set_pin(SERIAL_UART, SERIAL_TX, SERIAL_RX,
                                 UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE));
    uart_flush_input(SERIAL_UART);
}

static bool provision_credentials(bool have_saved)
{
    provision_uart_start();

    const TickType_t started = xTaskGetTickCount();
    const TickType_t saved_timeout = pdMS_TO_TICKS(3500);
    uint8_t match = 0;
    bool updated = false;

    while (!have_saved || xTaskGetTickCount() - started < saved_timeout) {
        uart_write_bytes(SERIAL_UART, PROVISION_MARKER, strlen(PROVISION_MARKER));
        uart_wait_tx_done(SERIAL_UART, pdMS_TO_TICKS(100));

        TickType_t until = xTaskGetTickCount() + pdMS_TO_TICKS(500);
        while ((int32_t)(until - xTaskGetTickCount()) > 0) {
            uint8_t byte;
            int got = uart_read_bytes(SERIAL_UART, &byte, 1, pdMS_TO_TICKS(25));
            if (got != 1) {
                continue;
            }
            if (byte == (uint8_t)PROVISION_MAGIC[match]) {
                match++;
                if (match < 4) {
                    continue;
                }
            } else {
                match = byte == (uint8_t)PROVISION_MAGIC[0] ? 1 : 0;
                continue;
            }

            uint8_t header[4];
            if (!uart_read_exact(header, sizeof(header), pdMS_TO_TICKS(1000))) {
                match = 0;
                continue;
            }
            const uint8_t version = header[0];
            const uint8_t ssid_len = header[1];
            const uint8_t psk_len = header[2];
            const uint8_t reserved = header[3];
            if (version != PROVISION_VERSION || ssid_len == 0 || ssid_len > 32 ||
                psk_len > 64 || reserved != 0) {
                uart_write_bytes(SERIAL_UART, PROVISION_ERR, strlen(PROVISION_ERR));
                match = 0;
                continue;
            }

            uint8_t payload[96];
            uint8_t crc_wire[4];
            size_t payload_len = (size_t)ssid_len + psk_len;
            if (!uart_read_exact(payload, payload_len, pdMS_TO_TICKS(1500)) ||
                !uart_read_exact(crc_wire, sizeof(crc_wire), pdMS_TO_TICKS(500))) {
                secure_clear(payload, sizeof(payload));
                secure_clear(crc_wire, sizeof(crc_wire));
                match = 0;
                continue;
            }

            uint8_t crc_input[100];
            memcpy(crc_input, header, sizeof(header));
            memcpy(crc_input + sizeof(header), payload, payload_len);
            uint32_t expected = (uint32_t)crc_wire[0] |
                                ((uint32_t)crc_wire[1] << 8) |
                                ((uint32_t)crc_wire[2] << 16) |
                                ((uint32_t)crc_wire[3] << 24);
            uint32_t actual = crc32_update(0, crc_input, sizeof(header) + payload_len);
            bool stored = expected == actual &&
                          save_credentials(payload, ssid_len, payload + ssid_len, psk_len);
            secure_clear(payload, sizeof(payload));
            secure_clear(crc_input, sizeof(crc_input));
            secure_clear(crc_wire, sizeof(crc_wire));
            if (!stored) {
                uart_write_bytes(SERIAL_UART, PROVISION_ERR, strlen(PROVISION_ERR));
                match = 0;
                continue;
            }

            uart_write_bytes(SERIAL_UART, PROVISION_OK, strlen(PROVISION_OK));
            uart_wait_tx_done(SERIAL_UART, pdMS_TO_TICKS(500));
            updated = true;
            goto done;
        }
    }

done:
    uart_flush_input(SERIAL_UART);
    uart_driver_delete(SERIAL_UART);
    return updated;
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    (void)data;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(wifi_events, WIFI_READY_BIT);
        gpio_set_level(READY_LED, 0);
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        xEventGroupSetBits(wifi_events, WIFI_READY_BIT);
        gpio_set_level(READY_LED, 1);
    }
}

static void start_wifi(const char *ssid, const char *psk)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    wifi_netif = esp_netif_create_default_wifi_sta();
    ESP_ERROR_CHECK(wifi_netif ? ESP_OK : ESP_FAIL);

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                               wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                               wifi_event_handler, NULL));

    wifi_config_t cfg = {0};
    size_t ssid_len = strnlen(ssid, 33);
    size_t psk_len = strnlen(psk, 65);
    memcpy(cfg.sta.ssid, ssid, ssid_len > sizeof(cfg.sta.ssid) ? sizeof(cfg.sta.ssid) : ssid_len);
    memcpy(cfg.sta.password, psk, psk_len > sizeof(cfg.sta.password) ? sizeof(cfg.sta.password) : psk_len);
    cfg.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    cfg.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &cfg));
    secure_clear(cfg.sta.password, sizeof(cfg.sta.password));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_start());
}

void app_main(void)
{
    indicator_init();
    gpio_reset_pin(READY_LED);
    gpio_set_direction(READY_LED, GPIO_MODE_OUTPUT);
    gpio_set_level(READY_LED, 0);

    esp_err_t nvs_status = nvs_flash_init();
    /* Не стираем существующие данные, если раздел не удалось открыть. */
    ESP_ERROR_CHECK(nvs_status);

    char ssid[33] = {0};
    char psk[65] = {0};
    bool have_saved = load_credentials(ssid, psk);
    bool updated = provision_credentials(have_saved);
    if (updated) {
        secure_clear(ssid, sizeof(ssid));
        secure_clear(psk, sizeof(psk));
        have_saved = load_credentials(ssid, psk);
    }
    if (!have_saved) {
        esp_restart();
        return;
    }

    wifi_events = xEventGroupCreate();
    if (wifi_events == NULL) {
        esp_restart();
        return;
    }
    start_wifi(ssid, psk);
    secure_clear(psk, sizeof(psk));

    xEventGroupWaitBits(wifi_events, WIFI_READY_BIT, pdFALSE, pdTRUE, portMAX_DELAY);

    eppp_config_t config = EPPP_DEFAULT_SERVER_CONFIG();
    config.transport = EPPP_TRANSPORT_UART;
    config.uart.port = SERIAL_UART;
    config.uart.tx_io = SERIAL_TX;
    config.uart.rx_io = SERIAL_RX;
    config.uart.baud = PPP_BAUD;
    config.uart.queue_size = 32;
    config.uart.rx_buffer_size = 8192;
    config.task.stack_size = 6144;

    esp_netif_t *ppp = eppp_listen(&config);
    if (ppp == NULL) {
        esp_restart();
        return;
    }
    ESP_ERROR_CHECK(esp_netif_napt_enable(ppp));
    gpio_set_level(READY_LED, 1);

    if (xTaskCreate(indicator_task, "indicator_udp", 4096, NULL, 4, NULL) != pdPASS) {
        ESP_LOGE("indicator", "Не удалось запустить UDP-индикатор");
    }

    serve_ssh();
}
