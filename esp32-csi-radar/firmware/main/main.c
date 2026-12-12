/*
 * Single-ESP32 Wi-Fi CSI motion sensor.
 *
 * The ESP32 joins your existing 2.4 GHz router and pings it ~50 times a
 * second. Every echo reply that comes back carries Channel State Information
 * (64 OFDM subcarriers of amplitude + phase). People moving between or near
 * the router and the ESP32 disturb the multipath and the CSI changes.
 *
 *   - Motion detection runs on the ESP32 (detector.c) and drives the OLED,
 *     alert LED and buzzer.
 *   - Raw CSI is streamed over USB at 921600 baud for the Python DSP HUD
 *     (host/csi_hud.py), which adds the breathing-rate FFT.
 *
 * Serial protocol (one line each, ASCII):
 *   CSI,<ms>,<rssi>,<channel>,<len>,<b0> <b1> ... <b127>
 *   STAT,<ms>,<state>,<motion x1e4>,<threshold x1e4>,<pps>
 * Anything else on the port (boot log, ESP_LOG) is ignored by the host.
 */
#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "driver/gpio.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "ping/ping_sock.h"
#include "lwip/ip_addr.h"

#include "detector.h"
#include "oled.h"

static const char *TAG = "csi_radar";

#define CSI_LEN        128            /* LLTF: 64 subcarriers x (imag, real) */
#define QUEUE_DEPTH    32
#define HISTORY_LEN    OLED_W         /* motion graph width on the OLED */
#define LONG_PRESS_MS  2000

typedef struct {
    uint32_t ms;
    int8_t   rssi;
    uint8_t  channel;
    uint16_t len;
    int8_t   buf[CSI_LEN];
} csi_frame_t;

/* Shared state, read by the display task. Guarded by s_lock. */
typedef struct {
    det_state_t state;
    float  motion;
    float  threshold;
    int    calib_pct;
    int    rssi;
    int    channel;
    int    pps;
    bool   connected;
    bool   muted;
    float  history[HISTORY_LEN];
    int    hist_pos;
} ui_state_t;

static QueueHandle_t     s_csi_q;
static SemaphoreHandle_t s_lock;
static ui_state_t        s_ui;
static detector_t        s_det;
static uint8_t           s_bssid[6];
static volatile bool     s_calib_request;
static volatile uint32_t s_beep_until_ms;

static inline uint32_t now_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

/* ------------------------------------------------------------------ CSI -- */

static void csi_rx_cb(void *ctx, wifi_csi_info_t *info)
{
    if (!info || !info->buf || info->len < CSI_LEN) {
        return;
    }
    /* Only frames transmitted by our router (the ping replies) */
    if (memcmp(info->mac, s_bssid, 6) != 0) {
        return;
    }
    csi_frame_t f;
    f.ms      = now_ms();
    f.rssi    = info->rx_ctrl.rssi;
    f.channel = info->rx_ctrl.channel;
    f.len     = CSI_LEN;
    memcpy(f.buf, info->buf, CSI_LEN);
    if (info->first_word_invalid) {
        memset(f.buf, 0, 4);          /* subcarriers 0,1 - unused anyway */
    }
    xQueueSend(s_csi_q, &f, 0);       /* drop if the consumer is behind */
}

static void csi_enable(void)
{
    wifi_csi_config_t cfg = {
        .lltf_en           = true,    /* legacy LTF: 64 subcarriers */
        .htltf_en          = false,
        .stbc_htltf2_en    = false,
        .ltf_merge_en      = true,
        .channel_filter_en = false,   /* keep adjacent subcarriers independent */
        .manu_scale        = false,
        .shift             = 0,
    };
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(csi_rx_cb, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));
}

/* ----------------------------------------------------------------- Ping -- */

static esp_ping_handle_t s_ping;

static void ping_start(esp_ip4_addr_t gw)
{
    if (s_ping) {
        esp_ping_stop(s_ping);
        esp_ping_delete_session(s_ping);
        s_ping = NULL;
    }
    esp_ping_config_t cfg = ESP_PING_DEFAULT_CONFIG();
    cfg.count       = ESP_PING_COUNT_INFINITE;
    cfg.interval_ms = 1000 / CONFIG_RADAR_PING_HZ;
    cfg.timeout_ms  = 1000 / CONFIG_RADAR_PING_HZ;
    cfg.data_size   = 1;
    cfg.task_prio   = 5;
    ip_addr_set_ip4_u32(&cfg.target_addr, gw.addr);

    esp_ping_callbacks_t cbs = { 0 };   /* replies are consumed via CSI */
    ESP_ERROR_CHECK(esp_ping_new_session(&cfg, &cbs, &s_ping));
    ESP_ERROR_CHECK(esp_ping_start(s_ping));
    ESP_LOGI(TAG, "Pinging gateway " IPSTR " at %d Hz", IP2STR(&gw), CONFIG_RADAR_PING_HZ);
}

/* ----------------------------------------------------------------- WiFi -- */

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_CONNECTED) {
        wifi_event_sta_connected_t *ev = data;
        memcpy(s_bssid, ev->bssid, 6);
        ESP_LOGI(TAG, "Associated with " MACSTR " on channel %d", MAC2STR(ev->bssid), ev->channel);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_ui.connected = false;
        xSemaphoreGive(s_lock);
        ESP_LOGW(TAG, "Disconnected, retrying");
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = data;
        ESP_LOGI(TAG, "Got IP " IPSTR, IP2STR(&ev->ip_info.ip));
        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_ui.connected = true;
        xSemaphoreGive(s_lock);
        ping_start(ev->ip_info.gw);
    }
}

static void wifi_init(void)
{
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));

    wifi_config_t cfg = { 0 };
    strlcpy((char *)cfg.sta.ssid, CONFIG_RADAR_WIFI_SSID, sizeof(cfg.sta.ssid));
    strlcpy((char *)cfg.sta.password, CONFIG_RADAR_WIFI_PASSWORD, sizeof(cfg.sta.password));
    cfg.sta.threshold.authmode = WIFI_AUTH_OPEN;

    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &cfg));
    ESP_ERROR_CHECK(esp_wifi_start());
    /* 20 MHz keeps the CSI layout fixed at 64 subcarriers */
    ESP_ERROR_CHECK_WITHOUT_ABORT(esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));   /* no modem sleep */
    csi_enable();
}

/* ---------------------------------------------------------- Processing -- */

static void emit_csi_line(const csi_frame_t *f)
{
    /* ~450 bytes; built in one buffer so lines never interleave */
    static char line[640];
    int n = snprintf(line, sizeof(line), "CSI,%" PRIu32 ",%d,%u,%u,",
                     f->ms, f->rssi, f->channel, f->len);
    for (int i = 0; i < f->len && n < (int)sizeof(line) - 6; i++) {
        n += snprintf(line + n, sizeof(line) - n, i ? " %d" : "%d", f->buf[i]);
    }
    line[n++] = '\n';
    fwrite(line, 1, n, stdout);
}

static void processing_task(void *arg)
{
    csi_frame_t f;
    uint32_t pps_t0 = now_ms(), pps_count = 0, last_stat = 0;

    while (true) {
        if (xQueueReceive(s_csi_q, &f, pdMS_TO_TICKS(500)) != pdTRUE) {
            continue;
        }
        pps_count++;

        if (s_calib_request) {
            s_calib_request = false;
            det_start_calibration(&s_det, f.ms);
            ESP_LOGI(TAG, "Calibrating for %d s - keep the room still", CONFIG_RADAR_CALIB_SECONDS);
        }

        det_state_t before = s_det.state;
        bool changed = det_update(&s_det, f.buf, f.len, f.ms);

        if (changed && s_det.state == DET_MOTION && before == DET_CLEAR) {
            if (!s_ui.muted) {
                s_beep_until_ms = f.ms + 160;
            }
        }
        if (changed && before == DET_CALIBRATING) {
            ESP_LOGI(TAG, "Calibrated: baseline=%.4f threshold=%.4f",
                     s_det.baseline, s_det.threshold);
        }

        gpio_set_level(CONFIG_RADAR_LED_GPIO, s_det.state == DET_MOTION);

#if CONFIG_RADAR_SERIAL_RAW_CSI
        emit_csi_line(&f);
#endif

        uint32_t el = f.ms - pps_t0;
        int pps = -1;
        if (el >= 1000) {
            pps = (int)(pps_count * 1000 / el);
            pps_t0 = f.ms;
            pps_count = 0;
        }

        xSemaphoreTake(s_lock, portMAX_DELAY);
        s_ui.state     = s_det.state;
        s_ui.motion    = s_det.motion;
        s_ui.threshold = s_det.threshold;
        s_ui.calib_pct = det_calib_progress(&s_det, f.ms);
        s_ui.rssi      = f.rssi;
        s_ui.channel   = f.channel;
        if (pps >= 0) {
            s_ui.pps = pps;
        }
        xSemaphoreGive(s_lock);

        if (f.ms - last_stat >= 200) {
            last_stat = f.ms;
            xSemaphoreTake(s_lock, portMAX_DELAY);
            s_ui.history[s_ui.hist_pos] = s_det.motion;
            s_ui.hist_pos = (s_ui.hist_pos + 1) % HISTORY_LEN;
            int pps_now = s_ui.pps;
            xSemaphoreGive(s_lock);
            printf("STAT,%" PRIu32 ",%d,%d,%d,%d\n", f.ms, (int)s_det.state,
                   (int)(s_det.motion * 1e4f), (int)(s_det.threshold * 1e4f), pps_now);
        }
    }
}

/* ------------------------------------------------------- Button / beep -- */

static void button_task(void *arg)
{
    bool was_down = false;
    uint32_t down_at = 0;
    bool long_fired = false;

    while (true) {
        bool down = gpio_get_level(CONFIG_RADAR_BUTTON_GPIO) == 0;
        uint32_t t = now_ms();
        if (down && !was_down) {
            down_at = t;
            long_fired = false;
        } else if (down && !long_fired && t - down_at >= LONG_PRESS_MS) {
            long_fired = true;
            xSemaphoreTake(s_lock, portMAX_DELAY);
            s_ui.muted = !s_ui.muted;
            bool m = s_ui.muted;
            xSemaphoreGive(s_lock);
            ESP_LOGI(TAG, "Buzzer %s", m ? "muted" : "on");
            if (!m) {
                s_beep_until_ms = t + 60;
            }
        } else if (!down && was_down && !long_fired && t - down_at >= 30) {
            s_calib_request = true;
            s_beep_until_ms = t + 40;
        }
        /* keep the buzzer timing responsive even if CSI stops arriving */
        /* the only place the buzzer pin is driven (20 ms resolution) */
        gpio_set_level(CONFIG_RADAR_BUZZER_GPIO, t < s_beep_until_ms);
        was_down = down;
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

/* ------------------------------------------------------------- Display -- */

static void display_task(void *arg)
{
    ui_state_t ui;
    char line[32];

    while (true) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        ui = s_ui;
        xSemaphoreGive(s_lock);

        oled_clear();

        /* header */
        if (ui.connected) {
            snprintf(line, sizeof(line), "ch%-2d %4ddBm %3dHz", ui.channel, ui.rssi, ui.pps);
        } else {
            snprintf(line, sizeof(line), "Wi-Fi connecting...");
        }
        oled_text(0, 0, line, 1);
        if (ui.muted) {
            oled_text(OLED_W - 6, 0, "M", 1);
        }

        /* big state */
        switch (ui.state) {
        case DET_CALIBRATING:
            oled_text(0, 12, "CALIB", 2);
            snprintf(line, sizeof(line), "%3d%%", ui.calib_pct);
            oled_text(OLED_W - 4 * 12, 12, line, 2);
            oled_rect(0, 30, OLED_W, 5, false);
            oled_rect(0, 30, (OLED_W * ui.calib_pct) / 100, 5, true);
            break;
        case DET_MOTION:
            oled_rect(0, 10, OLED_W, 20, true);
            oled_text_ex((OLED_W - 6 * 2 * 6) / 2, 13, "MOTION", 2, false);
            break;
        default:
            oled_text(28, 12, "CLEAR", 2);
            break;
        }

        /* motion graph: bottom 24 px, threshold dotted */
        if (ui.state != DET_CALIBRATING) {
            snprintf(line, sizeof(line), "mot %.3f thr %.3f", ui.motion, ui.threshold);
            oled_text(0, 32, line, 1);
        }
        const int gy0 = 41, gh = 23;
        float vmax = ui.threshold * 2.0f;
        for (int i = 0; i < HISTORY_LEN; i++) {
            if (ui.history[i] > vmax) {
                vmax = ui.history[i];
            }
        }
        if (vmax <= 0) {
            vmax = 1;
        }
        if (ui.threshold > 0) {
            int ty = gy0 + gh - 1 - (int)((gh - 1) * ui.threshold / vmax);
            oled_hline(0, OLED_W - 1, ty, true);
        }
        for (int i = 0; i < HISTORY_LEN; i++) {
            float v = ui.history[(ui.hist_pos + i) % HISTORY_LEN];
            int h = (int)((gh - 1) * v / vmax);
            if (h > 0) {
                oled_vline(i, gy0 + gh - 1, gy0 + gh - 1 - h);
            }
        }

        oled_flush();
        vTaskDelay(pdMS_TO_TICKS(200));
    }
}

/* ---------------------------------------------------------------- main -- */

static void gpio_setup(void)
{
    gpio_config_t out = {
        .pin_bit_mask = (1ULL << CONFIG_RADAR_LED_GPIO) | (1ULL << CONFIG_RADAR_BUZZER_GPIO),
        .mode = GPIO_MODE_OUTPUT,
    };
    ESP_ERROR_CHECK(gpio_config(&out));
    gpio_set_level(CONFIG_RADAR_LED_GPIO, 0);
    gpio_set_level(CONFIG_RADAR_BUZZER_GPIO, 0);

    gpio_config_t in = {
        .pin_bit_mask = 1ULL << CONFIG_RADAR_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&in));
}

void app_main(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);

    s_lock  = xSemaphoreCreateMutex();
    s_csi_q = xQueueCreate(QUEUE_DEPTH, sizeof(csi_frame_t));
    s_ui.muted = !CONFIG_RADAR_BUZZER_ENABLE;

    det_init(&s_det, CONFIG_RADAR_SENSITIVITY_X10 / 10.0f,
             CONFIG_RADAR_CALIB_SECONDS * 1000, CONFIG_RADAR_HOLD_MS);

    gpio_setup();
    oled_init(CONFIG_RADAR_OLED_SDA_GPIO, CONFIG_RADAR_OLED_SCL_GPIO,
#if CONFIG_RADAR_OLED_SH1106
              true
#else
              false
#endif
    );

    xTaskCreatePinnedToCore(processing_task, "csi_proc", 6144, NULL, 6, NULL, 1);
    xTaskCreatePinnedToCore(button_task, "button", 2560, NULL, 4, NULL, 1);
    if (oled_present()) {
        xTaskCreatePinnedToCore(display_task, "oled", 4096, NULL, 3, NULL, 1);
    }

    wifi_init();
    ESP_LOGI(TAG, "Started. Calibrating for %d s once Wi-Fi is up - keep the room still.",
             CONFIG_RADAR_CALIB_SECONDS);
}
