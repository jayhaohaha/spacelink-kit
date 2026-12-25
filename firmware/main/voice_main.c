// Spacelink v6.0: Anywhere Remote Control + Wireless A/B OTA + Live AI Working Status
//   Dual-Slot A/B OTA (LAN + VPS + Rollback) + Live AI Thinking/Working Indicator
//   + SoftAP Phone Wi-Fi Setup + USB Auto-Sync + 4-Slot Smart Wi-Fi + Review + Reply + TTS

#include <errno.h>
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "bsp_audio.h"
#include "bsp_battery.h"
#include "bsp_button.h"
#include "bsp_display.h"
#include "driver/usb_serial_jtag.h"
#include "esp_eap_client.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "mbedtls/sha256.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lvgl.h"
#include "lvgl_private.h"
#include "lwip/inet.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "wifi_portal.h"

#define SAMPLE_RATE_HZ       16000
#define CHUNK_SAMPLES        320   // 20 ms @ 16 kHz
#define CHUNK_BYTES          (CHUNK_SAMPLES * 2)
#define MAX_RECORD_MS        60000

#define PKT_START            0x01
#define PKT_AUDIO            0x02
#define PKT_END              0x03
#define PKT_CANCEL           0x04
#define PKT_HEARTBEAT        0x05
#define PKT_PAGE_REQ         0x06
#define PKT_CONFIRM          0x07
#define PKT_TTS_STOP         0x08
#define PKT_TTS_REPLAY       0x09
#define PKT_AUTH             0x0A
#define PKT_NET_INFO         0x0B
#define PKT_OTA_ACK          0x0C
#define PKT_TARGET_NEXT      0x0D

#define FW_VERSION_STR       "6.6"

#define FLAG_AUTO_ENTER      0x01
#define FLAG_REVIEW_MODE     0x02
#define FLAG_TTS_ON          0x04
#define FLAG_BIG_TTS_BUF     0x08
#define FLAG_BG_AI           0x10
#define FLAG_TTS_8K          0x20

#define MODE_REVIEW          0
#define MODE_DIRECT          1
#define MODE_INSTANT         2
#define MODE_BG_AI           3

#define SLV_TCP_PORT         18765
#define SLV_UDP_DISC_PORT    18766
#define NVS_NS               "slvoice"

// Auto-sleep backlight after 30s of idle for all-day pocket carry
#define SCREEN_IDLE_MS       30000
#define BACKLIGHT_ACTIVE_PCT 85

// 2-bit anti-aliased image canvas (224x248, 4 pixels/byte = 13,888 bytes)
#define REPLY_W              224
#define REPLY_H              248
#define REPLY_STRIDE         (REPLY_W / 4)
#define REPLY_BUF_SIZE       (REPLY_STRIDE * REPLY_H)

// 32KB lock-free SPSC ring buffer for G.711 u-law TTS playback:
// - 16 kHz mode: 2.048s jitter buffer, 320ms pre-buffer
// -  8 kHz remote mode (SLV:A0:8000): 4.096s jitter buffer, 400ms pre-buffer, 85 kbps wire rate!
#define TTS_RING_SIZE        32768
#define TTS_RING_MASK        (TTS_RING_SIZE - 1)
#define TTS_PREBUF_BYTES     5120  // 320 ms @ 16 kHz
#define TTS_PREBUF_BYTES_8K  3200  // 400 ms @ 8 kHz

typedef enum {
    VIEW_VOICE = 0,
    VIEW_REPLY,
    VIEW_REVIEW,
    VIEW_SETUP,
} screen_view_t;

typedef enum {
    UI_STATE_READY = 0,
    UI_STATE_RECORDING,
    UI_STATE_TRANSCRIBING,
    UI_STATE_DONE,
    UI_STATE_ERROR,
    UI_STATE_OTA,
} ui_state_t;

typedef enum {
    TONE_NONE = 0,
    TONE_START,
    TONE_DONE,
    TONE_REPLY,
    TONE_ERR,
} tone_req_t;

typedef struct {
    bsp_btn_t btn;
    bsp_btn_ev_t ev;
} btn_msg_t;

// Shared state
static QueueHandle_t s_btn_q;
static SemaphoreHandle_t s_usb_tx_mtx;
static SemaphoreHandle_t s_tcp_mtx;
static SemaphoreHandle_t s_audio_mtx;
static SemaphoreHandle_t s_reply_mtx;

static volatile bool s_recording = false;
static volatile bool s_handsfree = false;
static volatile bool s_cancel_req = false;
static volatile uint8_t s_send_mode = MODE_REVIEW;
static volatile bool s_tts_on = true;
static volatile uint8_t s_gain_level = 1; // 0=LOW, 1=MID, 2=HI
static volatile bool s_ok_long_handled = false;
static volatile bool s_up_long_handled = false;
static volatile bool s_down_long_handled = false;
static volatile tone_req_t s_tone_req = TONE_NONE;

static volatile int s_audio_level = 0;
static volatile int s_batt_soc = -1;
static volatile int64_t s_rec_start_ms = 0;
static volatile int64_t s_last_usb_host_ms = 0;
static volatile int64_t s_last_wifi_host_ms = 0;
static volatile int64_t s_result_until_ms = 0;
static volatile int64_t s_last_activity_ms = 0;
static volatile bool s_screen_awake = true;
static volatile ui_state_t s_ui_state = UI_STATE_READY;
static char s_detail_text[64] = "Hold OK to talk";

// Live AI working/thinking status (0=idle, 1=thinking, 2=working/running tool)
static volatile uint8_t s_ai_busy = 0;
static volatile int64_t s_ai_since_ms = 0;
static volatile int64_t s_ai_last_update_ms = 0;
static char s_ai_detail[64] = "AI Thinking...";

// Wireless OTA state (dual-slot A/B with SHA-256 verification + bootloader rollback)
static volatile bool s_ota_active = false;
static volatile bool s_ota_from_usb = false;
static volatile bool s_ota_confirmed = false;
static volatile uint32_t s_ota_total = 0;
static volatile uint32_t s_ota_received = 0;
static volatile int64_t s_ota_reboot_at_ms = 0;
static esp_ota_handle_t s_ota_handle = 0;
static const esp_partition_t *s_ota_part = NULL;
static uint8_t s_ota_expected_sha[32];
static mbedtls_sha256_context s_ota_sha_ctx;
static uint8_t s_ota_chunk_buf[800];
static size_t s_ota_chunk_len = 0;

// Multi-Wi-Fi (Slots 0..2: PSK/Open, Slot 3: Enterprise 802.1X) + LAN/VPS state
#define MAX_PSK_SLOTS        3
#define SLOT_EAP             3
#define TOTAL_WIFI_SLOTS     4

static volatile bool s_wifi_got_ip = false;
static volatile bool s_wifi_need_connect = false;
static volatile bool s_eap_enabled = false;
static volatile bool s_portal_req_start = false;
static volatile bool s_portal_req_stop = false;
static volatile int s_wifi_cur_slot = -1;
static volatile int s_wifi_forced_slot = -1;
static volatile int64_t s_wifi_next_try_ms = 0;
static volatile uint8_t s_last_disc_reason = 0;
static volatile int s_tcp_sock = -1;
static volatile bool s_via_vps = false;
static char s_vps_target[16] = {0};
static volatile uint8_t s_vps_online_cnt = 0;
static volatile uint8_t s_wifi_try_idx = 0;
static volatile uint8_t s_wifi_fail_cnt = 0;
static uint8_t s_psk_ring_idx = 1; // rotates slots 1..2 on auto-sync so slot 0 (Home) stays safe
static char s_wifi_ssid[MAX_PSK_SLOTS][33] = {{0}, {0}, {0}};
static char s_wifi_pass[MAX_PSK_SLOTS][65] = {{0}, {0}, {0}};
static char s_eap_ssid[33] = {0};
static char s_eap_id[96] = {0};
static char s_eap_pass[65] = {0};
static uint8_t s_eap_method = 0; // 0=TTLS+MSCHAPv2(or PEAP), 1=PEAP, 2=TTLS+PAP
static char s_wifi_ip_str[20] = {0};
static char s_host_ip_str[20] = {0};
static char s_vps_host[64] = {0};
static uint16_t s_vps_port = SLV_TCP_PORT;
static char s_auth_token[48] = {0};
static char s_user_name[20] = {0};

// TTS u-law streaming ring buffer (also reused as 1.024s async PCM uplink ring while recording!)
static uint8_t s_tts_ring[TTS_RING_SIZE];
static volatile uint32_t s_tts_head = 0;
static volatile uint32_t s_tts_tail = 0;
static volatile bool s_tts_active = false;
static volatile bool s_tts_primed = false;
static volatile bool s_tts_eos = false;
static volatile uint16_t s_tts_sr = SAMPLE_RATE_HZ;
static int16_t s_tts_prev_sample = 0;

static volatile uint32_t s_rec_head = 0;
static volatile uint32_t s_rec_tail = 0;
static volatile bool s_rec_tx_active = false;
static volatile bool s_rec_capture_done = false;
static volatile bool s_rec_tx_canceled = false;
static volatile uint8_t s_rec_start_flags = 0;
static volatile uint8_t s_rec_end_flags = 0;

// Shared 2-bit page canvas
static uint8_t s_reply_pix[REPLY_BUF_SIZE];
static uint8_t s_reply_staging[REPLY_BUF_SIZE];
static volatile screen_view_t s_view = VIEW_VOICE;
static volatile bool s_has_reply = false;
static volatile bool s_reply_dirty = false;
static volatile uint8_t s_page_idx = 0;
static volatile uint8_t s_page_total = 0;
static uint8_t s_stage_page = 0;
static uint8_t s_stage_total = 0;
static size_t s_rle_out_pos = 0;
static uint8_t s_rle_mode = 0;
static uint8_t s_rle_count = 0;

// Custom LVGL 2-bit -> RGB565 streaming line decoder
static uint16_t s_line_rgb565[REPLY_W];
static lv_draw_buf_t s_line_draw_buf;
static const lv_image_dsc_t s_reply_img_dsc = {
    .header = {
        .magic = LV_IMAGE_HEADER_MAGIC,
        .cf = LV_COLOR_FORMAT_RAW,
        .flags = 0,
        .w = REPLY_W,
        .h = REPLY_H,
        .stride = REPLY_STRIDE,
    },
    .data_size = REPLY_BUF_SIZE,
    .data = s_reply_pix,
};

static const uint16_t REPLY_PALETTE_565[4] = {
    0x0884, // #0B1220
    0x42AD, // #475569
    0x9517, // #94A3B8
    0xFFDF, // #F8FAFC
};

// LVGL widgets
static lv_obj_t *s_lbl_link;
static lv_obj_t *s_lbl_page;
static lv_obj_t *s_lbl_batt;
static lv_obj_t *s_lbl_title;
static lv_obj_t *s_voice_cont;
static lv_obj_t *s_reply_cont;
static lv_obj_t *s_setup_cont;
static lv_obj_t *s_reply_img;
static lv_obj_t *s_lbl_rhint;
static lv_obj_t *s_ring;
static lv_obj_t *s_lbl_icon;
static lv_obj_t *s_lbl_state;
static lv_obj_t *s_lbl_detail;
static lv_obj_t *s_bar_level;
static lv_obj_t *s_pill_mode;
static lv_obj_t *s_lbl_mode;
static lv_obj_t *s_pill_cfg;
static lv_obj_t *s_lbl_cfg;

static int64_t now_ms(void) {
    return esp_timer_get_time() / 1000;
}

static void wake_screen(void) {
    s_last_activity_ms = now_ms();
    if (!s_screen_awake) {
        s_screen_awake = true;
        bsp_display_backlight(BACKLIGHT_ACTIVE_PCT);
    }
}

static bool slot_configured(int slot) {
    if (slot >= 0 && slot < MAX_PSK_SLOTS) return s_wifi_ssid[slot][0] != '\0';
    if (slot == SLOT_EAP) return s_eap_ssid[0] != '\0' && s_eap_id[0] != '\0' && s_eap_pass[0] != '\0';
    return false;
}

static bool has_any_wifi(void) {
    for (int i = 0; i < TOTAL_WIFI_SLOTS; i++) {
        if (slot_configured(i)) return true;
    }
    return false;
}

static const char *slot_ssid_name(int slot) {
    if (slot >= 0 && slot < MAX_PSK_SLOTS) return s_wifi_ssid[slot];
    if (slot == SLOT_EAP) return s_eap_ssid;
    return "";
}

static bool usb_host_linked(int64_t t) {
    return (s_last_usb_host_ms > 0) && ((t - s_last_usb_host_ms) < 5000);
}

static bool wifi_host_linked(int64_t t) {
    return (s_tcp_sock >= 0) && (s_last_wifi_host_ms > 0) && ((t - s_last_wifi_host_ms) < 9000);
}

static uint8_t current_flags(void) {
    uint8_t f = FLAG_BIG_TTS_BUF | FLAG_TTS_8K;
    if (s_send_mode == MODE_INSTANT) f |= FLAG_AUTO_ENTER;
    if (s_send_mode == MODE_REVIEW || s_send_mode == MODE_BG_AI) f |= FLAG_REVIEW_MODE;
    if (s_send_mode == MODE_BG_AI) f |= FLAG_BG_AI;
    if (s_tts_on) f |= FLAG_TTS_ON;
    return f;
}

// ============================================================================
// G.711 u-law decoder & TTS ring buffer
// ============================================================================
static inline int16_t ulaw_decode(uint8_t u) {
    u = (uint8_t)~u;
    int sign = u & 0x80;
    int exp = (u >> 4) & 0x07;
    int mant = u & 0x0F;
    int sample = ((mant << 3) + 0x84) << exp;
    sample -= 0x84;
    return (int16_t)(sign ? -sample : sample);
}

static void tts_reset(void) {
    s_tts_active = false;
    s_tts_primed = false;
    s_tts_eos = false;
    s_tts_sr = SAMPLE_RATE_HZ;
    s_tts_prev_sample = 0;
    s_tts_head = 0;
    s_tts_tail = 0;
}

static inline uint32_t tts_ring_avail(void) {
    return (uint32_t)(s_tts_head - s_tts_tail);
}

static inline void tts_ring_push(uint8_t b) {
    if ((uint32_t)(s_tts_head - s_tts_tail) < TTS_RING_SIZE) {
        s_tts_ring[s_tts_head & TTS_RING_MASK] = b;
        s_tts_head++;
    }
}

// ============================================================================
// Custom LVGL streaming 2-bit -> RGB565 image decoder
// ============================================================================
static lv_result_t reply_dec_info(lv_image_decoder_t *dec, lv_image_decoder_dsc_t *dsc, lv_image_header_t *header) {
    (void)dec;
    if (dsc->src_type != LV_IMAGE_SRC_VARIABLE || dsc->src != &s_reply_img_dsc) return LV_RESULT_INVALID;
    *header = s_reply_img_dsc.header;
    header->cf = LV_COLOR_FORMAT_RGB565;
    header->stride = REPLY_W * 2;
    return LV_RESULT_OK;
}

static lv_result_t reply_dec_open(lv_image_decoder_t *dec, lv_image_decoder_dsc_t *dsc) {
    (void)dec;
    if (dsc->src_type != LV_IMAGE_SRC_VARIABLE || dsc->src != &s_reply_img_dsc) return LV_RESULT_INVALID;
    dsc->header.cf = LV_COLOR_FORMAT_RGB565;
    dsc->header.w = REPLY_W;
    dsc->header.h = REPLY_H;
    dsc->header.stride = REPLY_W * 2;
    dsc->decoded = NULL;
    return LV_RESULT_OK;
}

static lv_result_t reply_dec_get_area(lv_image_decoder_t *dec, lv_image_decoder_dsc_t *dsc,
                                      const lv_area_t *full_area, lv_area_t *decoded_area) {
    (void)dec;
    if (decoded_area->y1 == LV_COORD_MIN) {
        *decoded_area = *full_area;
        decoded_area->y2 = decoded_area->y1;
    } else {
        decoded_area->y1++;
        decoded_area->y2++;
    }
    if (decoded_area->y1 > full_area->y2 || decoded_area->y1 < 0 || decoded_area->y1 >= REPLY_H) {
        return LV_RESULT_INVALID;
    }

    int32_t x1 = decoded_area->x1;
    int32_t x2 = decoded_area->x2;
    if (x1 < 0) x1 = 0;
    if (x2 >= REPLY_W) x2 = REPLY_W - 1;
    int32_t w = x2 - x1 + 1;
    if (w <= 0) return LV_RESULT_INVALID;

    const uint8_t *row = s_reply_pix + (size_t)decoded_area->y1 * REPLY_STRIDE;
    for (int32_t i = 0; i < w; i++) {
        int32_t x = x1 + i;
        uint8_t byte = row[x >> 2];
        uint8_t shift = (uint8_t)(6 - ((x & 3) << 1));
        uint8_t idx = (byte >> shift) & 0x03;
        s_line_rgb565[i] = REPLY_PALETTE_565[idx];
    }

    lv_draw_buf_init(&s_line_draw_buf, (uint32_t)w, 1, LV_COLOR_FORMAT_RGB565, (uint32_t)w * 2,
                     s_line_rgb565, sizeof(s_line_rgb565));
    dsc->decoded = &s_line_draw_buf;
    return LV_RESULT_OK;
}

static void reply_dec_close(lv_image_decoder_t *dec, lv_image_decoder_dsc_t *dsc) {
    (void)dec;
    dsc->decoded = NULL;
}

static void register_reply_decoder(void) {
    lv_image_decoder_t *dec = lv_image_decoder_create();
    lv_image_decoder_set_info_cb(dec, reply_dec_info);
    lv_image_decoder_set_open_cb(dec, reply_dec_open);
    lv_image_decoder_set_get_area_cb(dec, reply_dec_get_area);
    lv_image_decoder_set_close_cb(dec, reply_dec_close);
}

// ============================================================================
// Base64 + RLE helpers
// ============================================================================
static int b64_val(char c) {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}

static void rle_feed_byte(uint8_t b) {
    if (s_rle_out_pos >= REPLY_BUF_SIZE) return;
    if (s_rle_mode == 0) {
        if (b < 0x80) {
            s_rle_count = (uint8_t)(b + 1);
            s_rle_mode = 1;
        } else {
            s_rle_count = (uint8_t)((b - 0x80) + 3);
            s_rle_mode = 2;
        }
    } else if (s_rle_mode == 1) {
        s_reply_staging[s_rle_out_pos++] = b;
        if (--s_rle_count == 0) s_rle_mode = 0;
    } else {
        while (s_rle_count > 0 && s_rle_out_pos < REPLY_BUF_SIZE) {
            s_reply_staging[s_rle_out_pos++] = b;
            s_rle_count--;
        }
        s_rle_mode = 0;
    }
}

static void decode_b64_stream(const char *s, void (*emit)(uint8_t)) {
    int vals[4];
    int n = 0;
    for (; *s; s++) {
        if (*s == '=') {
            if (n == 2) {
                emit((uint8_t)((vals[0] << 2) | (vals[1] >> 4)));
            } else if (n == 3) {
                emit((uint8_t)((vals[0] << 2) | (vals[1] >> 4)));
                emit((uint8_t)(((vals[1] & 0x0F) << 4) | (vals[2] >> 2)));
            }
            n = 0;
            break;
        }
        int v = b64_val(*s);
        if (v < 0) continue;
        vals[n++] = v;
        if (n == 4) {
            emit((uint8_t)((vals[0] << 2) | (vals[1] >> 4)));
            emit((uint8_t)(((vals[1] & 0x0F) << 4) | (vals[2] >> 2)));
            emit((uint8_t)(((vals[2] & 0x03) << 6) | vals[3]));
            n = 0;
        }
    }
}

// ============================================================================
// CRC16, NVS, Audio tones, Transport
// ============================================================================
static uint16_t crc16_ccitt(const uint8_t *data, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; b++) {
            if (crc & 0x8000) crc = (uint16_t)((crc << 1) ^ 0x1021);
            else crc <<= 1;
        }
    }
    return crc;
}

static void nvs_save_prefs(void) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_u8(h, "send_mode_v2", s_send_mode);
    nvs_set_u8(h, "tts_on", s_tts_on ? 1 : 0);
    nvs_set_u8(h, "gain_lvl", s_gain_level);
    nvs_commit(h);
    nvs_close(h);
}

static const char *nvs_ssid_key(int slot) {
    if (slot == 0) return "wifi_ssid";
    if (slot == 1) return "wifi2_ssid";
    return "wifi3_ssid";
}

static const char *nvs_pass_key(int slot) {
    if (slot == 0) return "wifi_pass";
    if (slot == 1) return "wifi2_pass";
    return "wifi3_pass";
}

static void nvs_save_wifi_slot(int slot, const char *ssid, const char *pass) {
    if (slot < 0 || slot >= MAX_PSK_SLOTS) return;
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, nvs_ssid_key(slot), ssid);
    nvs_set_str(h, nvs_pass_key(slot), pass);
    nvs_set_u8(h, "psk_ring", s_psk_ring_idx);
    nvs_commit(h);
    nvs_close(h);
}

static void nvs_save_eap(const char *ssid, const char *id, const char *pass, uint8_t method) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, "eap_ssid", ssid);
    nvs_set_str(h, "eap_id", id);
    nvs_set_str(h, "eap_pass", pass);
    nvs_set_u8(h, "eap_method", method);
    nvs_commit(h);
    nvs_close(h);
}

static void nvs_save_host_ip(const char *ip) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, "host_ip", ip);
    nvs_commit(h);
    nvs_close(h);
}

static void nvs_save_vps(const char *host, uint16_t port) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, "vps_host", host);
    nvs_set_u16(h, "vps_port", port);
    nvs_commit(h);
    nvs_close(h);
}

static void nvs_save_auth(const char *token) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, "auth_token", token);
    nvs_commit(h);
    nvs_close(h);
}

static void nvs_save_user_name(const char *name) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, "user_name", name);
    nvs_commit(h);
    nvs_close(h);
}

static void nvs_load_all(void) {
    nvs_handle_t h;
    if (nvs_open(NVS_NS, NVS_READONLY, &h) != ESP_OK) return;
    uint8_t v = 0;
    if (nvs_get_u8(h, "send_mode_v2", &v) == ESP_OK && v <= 3) s_send_mode = v;
    if (nvs_get_u8(h, "tts_on", &v) == ESP_OK) s_tts_on = (v != 0);
    if (nvs_get_u8(h, "gain_lvl", &v) == ESP_OK && v <= 2) s_gain_level = v;

    for (int slot = 0; slot < MAX_PSK_SLOTS; slot++) {
        size_t slen = sizeof(s_wifi_ssid[slot]);
        size_t plen = sizeof(s_wifi_pass[slot]);
        if (nvs_get_str(h, nvs_ssid_key(slot), s_wifi_ssid[slot], &slen) == ESP_OK) {
            if (nvs_get_str(h, nvs_pass_key(slot), s_wifi_pass[slot], &plen) != ESP_OK) {
                s_wifi_pass[slot][0] = '\0';
            }
        }
    }
    if (nvs_get_u8(h, "psk_ring", &v) == ESP_OK && v >= 1 && v < MAX_PSK_SLOTS) s_psk_ring_idx = v;

    size_t elen = sizeof(s_eap_ssid);
    if (nvs_get_str(h, "eap_ssid", s_eap_ssid, &elen) != ESP_OK) s_eap_ssid[0] = '\0';
    size_t ilen = sizeof(s_eap_id);
    if (nvs_get_str(h, "eap_id", s_eap_id, &ilen) != ESP_OK) s_eap_id[0] = '\0';
    size_t eplen = sizeof(s_eap_pass);
    if (nvs_get_str(h, "eap_pass", s_eap_pass, &eplen) != ESP_OK) s_eap_pass[0] = '\0';
    if (nvs_get_u8(h, "eap_method", &v) == ESP_OK && v <= 2) s_eap_method = v;

    size_t hlen = sizeof(s_host_ip_str);
    if (nvs_get_str(h, "host_ip", s_host_ip_str, &hlen) != ESP_OK) s_host_ip_str[0] = '\0';

    size_t vlen = sizeof(s_vps_host);
    if (nvs_get_str(h, "vps_host", s_vps_host, &vlen) != ESP_OK) s_vps_host[0] = '\0';
    uint16_t vp = SLV_TCP_PORT;
    if (nvs_get_u16(h, "vps_port", &vp) == ESP_OK && vp > 0) s_vps_port = vp;

    size_t alen = sizeof(s_auth_token);
    if (nvs_get_str(h, "auth_token", s_auth_token, &alen) != ESP_OK) s_auth_token[0] = '\0';

    size_t ulen = sizeof(s_user_name);
    if (nvs_get_str(h, "user_name", s_user_name, &ulen) != ESP_OK) s_user_name[0] = '\0';

    nvs_close(h);
}

static void set_ui_state(ui_state_t st, const char *detail, int64_t hold_ms) {
    s_ui_state = st;
    if (detail) snprintf(s_detail_text, sizeof(s_detail_text), "%s", detail);
    s_result_until_ms = (hold_ms > 0) ? (now_ms() + hold_ms) : 0;
}

static void play_sine_beep(int freq_hz, int ms, int16_t amp) {
    if (!s_tts_on) return;
    static int16_t buf[256];
    int total = (SAMPLE_RATE_HZ * ms) / 1000;
    int idx = 0;
    while (idx < total) {
        int n = total - idx;
        if (n > 256) n = 256;
        for (int i = 0; i < n; i++) {
            float t = (float)(idx + i) / (float)SAMPLE_RATE_HZ;
            float env = 1.0f;
            int pos = idx + i;
            if (pos < 80) env = (float)pos / 80.0f;
            else if (total - pos < 80) env = (float)(total - pos) / 80.0f;
            buf[i] = (int16_t)(sinf(2.0f * 3.1415926f * (float)freq_hz * t) * (float)amp * env);
        }
        bsp_audio_write(buf, (size_t)n * sizeof(int16_t));
        idx += n;
    }
}

static void play_tone(tone_req_t tone) {
    if (!s_tts_on || tone == TONE_NONE) return;
    if (xSemaphoreTake(s_audio_mtx, pdMS_TO_TICKS(100)) != pdTRUE) return;
    bsp_audio_set_volume(55);
    if (tone == TONE_START) {
        play_sine_beep(880, 32, 3000);
    } else if (tone == TONE_DONE) {
        play_sine_beep(1046, 28, 2500);
        play_sine_beep(1318, 36, 2500);
    } else if (tone == TONE_REPLY) {
        play_sine_beep(784, 30, 2400);
        play_sine_beep(1175, 42, 2600);
    } else if (tone == TONE_ERR) {
        play_sine_beep(420, 60, 2800);
    }
    xSemaphoreGive(s_audio_mtx);
}

static size_t build_slv_frame(uint8_t *frame, uint8_t type, const uint8_t *payload, uint16_t len) {
    frame[0] = 'S';
    frame[1] = 'L';
    frame[2] = 'V';
    frame[3] = '1';
    frame[4] = type;
    frame[5] = (uint8_t)(len & 0xFF);
    frame[6] = (uint8_t)((len >> 8) & 0xFF);
    if (len > 0 && payload) memcpy(frame + 7, payload, len);
    uint16_t crc = crc16_ccitt(frame + 4, (size_t)3 + len);
    frame[7 + len] = (uint8_t)(crc & 0xFF);
    frame[8 + len] = (uint8_t)((crc >> 8) & 0xFF);
    return (size_t)9 + len;
}

static bool usb_write_frame(const uint8_t *frame, size_t total) {
    if (xSemaphoreTake(s_usb_tx_mtx, pdMS_TO_TICKS(60)) != pdTRUE) return false;
    size_t sent = 0;
    while (sent < total) {
        int n = usb_serial_jtag_write_bytes(frame + sent, total - sent, pdMS_TO_TICKS(50));
        if (n <= 0) {
            xSemaphoreGive(s_usb_tx_mtx);
            return false;
        }
        sent += (size_t)n;
    }
    xSemaphoreGive(s_usb_tx_mtx);
    return true;
}

static void tcp_close_locked(void) {
    if (s_tcp_sock >= 0) {
        shutdown(s_tcp_sock, SHUT_RDWR);
        close(s_tcp_sock);
        s_tcp_sock = -1;
    }
    s_via_vps = false;
    s_vps_target[0] = '\0';
    s_vps_online_cnt = 0;
}

static bool tcp_write_frame(const uint8_t *frame, size_t total) {
    if (s_tcp_sock < 0) return false;
    if (xSemaphoreTake(s_tcp_mtx, pdMS_TO_TICKS(500)) != pdTRUE) return false;
    if (s_tcp_sock < 0) {
        xSemaphoreGive(s_tcp_mtx);
        return false;
    }
    size_t sent = 0;
    while (sent < total) {
        int n = send(s_tcp_sock, frame + sent, total - sent, 0);
        if (n <= 0) {
            tcp_close_locked();
            xSemaphoreGive(s_tcp_mtx);
            return false;
        }
        sent += (size_t)n;
    }
    xSemaphoreGive(s_tcp_mtx);
    return true;
}

static bool transport_send_packet(uint8_t type, const uint8_t *payload, uint16_t len, bool force_usb, bool force_wifi) {
    if (len > CHUNK_BYTES + 16) return false;
    uint8_t frame[4 + 1 + 2 + CHUNK_BYTES + 16 + 2];
    size_t total = build_slv_frame(frame, type, payload, len);

    if (force_usb) return usb_write_frame(frame, total);
    if (force_wifi) return tcp_write_frame(frame, total);

    int64_t t = now_ms();
    if (usb_host_linked(t)) return usb_write_frame(frame, total);
    if (s_tcp_sock >= 0) return tcp_write_frame(frame, total);
    return usb_write_frame(frame, total);
}

static void send_heartbeat_now(void) {
    int soc = s_batt_soc;
    uint8_t hb[2] = {
        current_flags(),
        (soc >= 0 && soc <= 100) ? (uint8_t)soc : 0xFF
    };
    transport_send_packet(PKT_HEARTBEAT, hb, sizeof(hb), false, false);
}

static void wifi_connect_slot(int slot) {
    if (!slot_configured(slot)) return;
    s_wifi_cur_slot = slot;

    if (s_eap_enabled) {
        (void)esp_wifi_sta_enterprise_disable();
        s_eap_enabled = false;
    }

    wifi_config_t cfg = {0};
    cfg.sta.pmf_cfg.capable = true;
    cfg.sta.pmf_cfg.required = false;
    cfg.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    cfg.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;

    if (slot == SLOT_EAP) {
        memcpy(cfg.sta.ssid, s_eap_ssid, strnlen(s_eap_ssid, sizeof(cfg.sta.ssid)));
        cfg.sta.threshold.authmode = WIFI_AUTH_WPA2_ENTERPRISE;
        esp_wifi_set_config(WIFI_IF_STA, &cfg);

        esp_eap_client_set_identity((const unsigned char *)s_eap_id, (int)strlen(s_eap_id));
        esp_eap_client_set_username((const unsigned char *)s_eap_id, (int)strlen(s_eap_id));
        esp_eap_client_set_password((const unsigned char *)s_eap_pass, (int)strlen(s_eap_pass));
        esp_eap_client_set_disable_time_check(true);
        if (s_eap_method == 1) {
            esp_eap_client_set_eap_methods(ESP_EAP_TYPE_PEAP);
        } else if (s_eap_method == 2) {
            esp_eap_client_set_ttls_phase2_method(ESP_EAP_TTLS_PHASE2_PAP);
            esp_eap_client_set_eap_methods(ESP_EAP_TYPE_TTLS);
        } else {
            esp_eap_client_set_ttls_phase2_method(ESP_EAP_TTLS_PHASE2_MSCHAPV2);
            esp_eap_client_set_eap_methods(ESP_EAP_TYPE_TTLS | ESP_EAP_TYPE_PEAP);
        }
        if (esp_wifi_sta_enterprise_enable() == ESP_OK) {
            s_eap_enabled = true;
            esp_wifi_connect();
        }
    } else {
        memcpy(cfg.sta.ssid, s_wifi_ssid[slot], strnlen(s_wifi_ssid[slot], sizeof(cfg.sta.ssid)));
        memcpy(cfg.sta.password, s_wifi_pass[slot], strnlen(s_wifi_pass[slot], sizeof(cfg.sta.password)));
        cfg.sta.threshold.authmode = (s_wifi_pass[slot][0] == '\0') ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA_WPA2_PSK;
        esp_wifi_set_config(WIFI_IF_STA, &cfg);
        esp_wifi_connect();
    }
}

static int pick_next_wifi_slot(void) {
    for (int i = 0; i < TOTAL_WIFI_SLOTS; i++) {
        int slot = (s_wifi_try_idx + i) % TOTAL_WIFI_SLOTS;
        if (slot_configured(slot)) {
            s_wifi_try_idx = (uint8_t)((slot + 1) % TOTAL_WIFI_SLOTS);
            return slot;
        }
    }
    return -1;
}

static int smart_scan_wifi_slot(void) {
    // If only one slot is configured, skip scan overhead
    int count = 0;
    for (int i = 0; i < TOTAL_WIFI_SLOTS; i++) {
        if (slot_configured(i)) count++;
    }
    if (count <= 1) return pick_next_wifi_slot();

    wifi_scan_config_t sc = {0};
    sc.show_hidden = false;
    sc.scan_type = WIFI_SCAN_TYPE_ACTIVE;
    sc.scan_time.active.min = 60;
    sc.scan_time.active.max = 120;
    if (esp_wifi_scan_start(&sc, true) != ESP_OK) {
        return pick_next_wifi_slot();
    }

    uint16_t max_aps = 16;
    wifi_ap_record_t *recs = calloc(max_aps, sizeof(wifi_ap_record_t));
    if (!recs) {
        esp_wifi_clear_ap_list();
        return pick_next_wifi_slot();
    }
    uint16_t n_aps = max_aps;
    int best_slot = -1;
    int best_rssi = -128;
    if (esp_wifi_scan_get_ap_records(&n_aps, recs) == ESP_OK) {
        for (uint16_t i = 0; i < n_aps; i++) {
            const char *ap_ssid = (const char *)recs[i].ssid;
            for (int slot = 0; slot < TOTAL_WIFI_SLOTS; slot++) {
                if (!slot_configured(slot)) continue;
                if (strcmp(ap_ssid, slot_ssid_name(slot)) == 0) {
                    if (recs[i].rssi > best_rssi) {
                        best_rssi = recs[i].rssi;
                        best_slot = slot;
                    }
                }
            }
        }
    }
    free(recs);
    return (best_slot >= 0) ? best_slot : pick_next_wifi_slot();
}

static void send_net_info_usb(void) {
    char info[210];
    const char *ssid = slot_ssid_name(s_wifi_cur_slot);
    const esp_partition_t *run = esp_ota_get_running_partition();
    const char *plbl = run ? run->label : "?";
    int n = snprintf(info, sizeof(info), "ver=%s user=%.16s part=%s got_ip=%d ip=%s ssid=%.32s slot=%d tcp=%d vps=%d portal=%d disc=%u heap=%lu",
                     FW_VERSION_STR,
                     s_user_name[0] ? s_user_name : "-",
                     plbl,
                     s_wifi_got_ip ? 1 : 0,
                     s_wifi_ip_str[0] ? s_wifi_ip_str : "-",
                     ssid[0] ? ssid : "-",
                     s_wifi_cur_slot,
                     s_tcp_sock >= 0 ? 1 : 0,
                     s_via_vps ? 1 : 0,
                     wifi_portal_is_active() ? 1 : 0,
                     (unsigned)s_last_disc_reason,
                     (unsigned long)esp_get_free_heap_size());
    if (n > 0) {
        transport_send_packet(PKT_NET_INFO, (const uint8_t *)info, (uint16_t)n, true, false);
    }
}

static void send_ota_ack(uint8_t status, uint32_t offset, bool to_usb) {
    uint8_t p[5];
    p[0] = status;
    memcpy(p + 1, &offset, 4);
    transport_send_packet(PKT_OTA_ACK, p, sizeof(p), to_usb, !to_usb);
}

static void ota_chunk_emit(uint8_t b) {
    if (s_ota_chunk_len < sizeof(s_ota_chunk_buf)) {
        s_ota_chunk_buf[s_ota_chunk_len++] = b;
    }
}

static bool hex_to_bytes32(const char *hex, uint8_t out[32]) {
    if (strlen(hex) < 64) return false;
    for (int i = 0; i < 32; i++) {
        char c1 = hex[i * 2], c2 = hex[i * 2 + 1];
        int h1 = (c1 >= '0' && c1 <= '9') ? (c1 - '0') : ((c1 >= 'a' && c1 <= 'f') ? (c1 - 'a' + 10) : ((c1 >= 'A' && c1 <= 'F') ? (c1 - 'A' + 10) : -1));
        int h2 = (c2 >= '0' && c2 <= '9') ? (c2 - '0') : ((c2 >= 'a' && c2 <= 'f') ? (c2 - 'a' + 10) : ((c2 >= 'A' && c2 <= 'F') ? (c2 - 'A' + 10) : -1));
        if (h1 < 0 || h2 < 0) return false;
        out[i] = (uint8_t)((h1 << 4) | h2);
    }
    return true;
}

static void ota_abort_now(bool send_err_ack, bool to_usb, const char *reason) {
    if (s_ota_active) {
        esp_ota_abort(s_ota_handle);
        mbedtls_sha256_free(&s_ota_sha_ctx);
        s_ota_active = false;
        s_ota_handle = 0;
        s_ota_part = NULL;
        if (s_wifi_got_ip && !s_recording && !s_tts_active) esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
    }
    if (send_err_ack) {
        send_ota_ack(1, s_ota_received, to_usb);
    }
    if (reason) {
        wake_screen();
        set_ui_state(UI_STATE_ERROR, reason, 3500);
    }
}

static void on_portal_wifi_saved(const wifi_portal_result_t *res) {
    if (!res || res->ssid[0] == '\0') return;
    if (res->is_eap) {
        snprintf(s_eap_ssid, sizeof(s_eap_ssid), "%s", res->ssid);
        snprintf(s_eap_id, sizeof(s_eap_id), "%s", res->identity);
        snprintf(s_eap_pass, sizeof(s_eap_pass), "%s", res->pass);
        s_eap_method = res->eap_method;
        nvs_save_eap(s_eap_ssid, s_eap_id, s_eap_pass, s_eap_method);
        s_wifi_forced_slot = SLOT_EAP;
    } else {
        int sl = (res->slot >= 0 && res->slot < MAX_PSK_SLOTS) ? res->slot : 0;
        snprintf(s_wifi_ssid[sl], sizeof(s_wifi_ssid[sl]), "%s", res->ssid);
        snprintf(s_wifi_pass[sl], sizeof(s_wifi_pass[sl]), "%s", res->pass);
        nvs_save_wifi_slot(sl, s_wifi_ssid[sl], s_wifi_pass[sl]);
        s_wifi_forced_slot = sl;
    }
    char msg[64];
    snprintf(msg, sizeof(msg), "Saved %.40s!", res->ssid);
    wake_screen();
    set_ui_state(UI_STATE_DONE, msg, 4000);
}

static void handle_host_line(const char *line, bool from_usb) {
    int64_t t = now_ms();
    if (from_usb) s_last_usb_host_ms = t;
    else s_last_wifi_host_ms = t;

    if (strcmp(line, "SLV:PING") == 0) return;

    // Multi-user account badge pushed by VPS Router (or USB): SLV:USER:<username>
    if (strncmp(line, "SLV:USER:", 9) == 0) {
        char cleaned[sizeof(s_user_name)] = {0};
        size_t j = 0;
        for (const char *p = line + 9; *p && j + 1 < sizeof(cleaned); p++) {
            unsigned char c = (unsigned char)*p;
            if (c >= 32 && c < 127) cleaned[j++] = (char)c;
        }
        cleaned[j] = '\0';
        if (strcmp(s_user_name, cleaned) != 0) {
            snprintf(s_user_name, sizeof(s_user_name), "%s", cleaned);
            nvs_save_user_name(s_user_name);
        }
        return;
    }

    // Multi-Computer VPS Router target notification: SLV:TGT:<NAME>:<ONLINE_COUNT>
    if (strncmp(line, "SLV:TGT:", 8) == 0) {
        const char *body = line + 8;
        const char *colon = strchr(body, ':');
        size_t nlen = colon ? (size_t)(colon - body) : strlen(body);
        if (nlen >= sizeof(s_vps_target)) nlen = sizeof(s_vps_target) - 1;
        memcpy(s_vps_target, body, nlen);
        s_vps_target[nlen] = '\0';
        int cnt = colon ? atoi(colon + 1) : 1;
        s_vps_online_cnt = (cnt > 0 && cnt < 100) ? (uint8_t)cnt : 0;
        if (!s_recording && !s_ota_active) {
            char msg[64];
            if (strcmp(s_vps_target, "NONE") == 0 || s_vps_online_cnt == 0) {
                snprintf(msg, sizeof(msg), "No PC online on VPS");
                set_ui_state(UI_STATE_ERROR, msg, 3000);
            } else {
                snprintf(msg, sizeof(msg), "PC: %s (%u online)", s_vps_target, (unsigned)s_vps_online_cnt);
                set_ui_state(UI_STATE_DONE, msg, 2500);
                s_tone_req = TONE_START;
            }
            wake_screen();
        }
        return;
    }

    // Live AI Thinking / Working status indicator
    if (strncmp(line, "SLV:AI:THINK:", 13) == 0) {
        if (s_ai_busy == 0) s_ai_since_ms = t;
        s_ai_busy = 1;
        s_ai_last_update_ms = t;
        snprintf(s_ai_detail, sizeof(s_ai_detail), "%.60s", line[13] ? (line + 13) : "AI Thinking...");
        wake_screen();
        return;
    }
    if (strncmp(line, "SLV:AI:WORK:", 12) == 0) {
        if (s_ai_busy == 0) s_ai_since_ms = t;
        s_ai_busy = 2;
        s_ai_last_update_ms = t;
        snprintf(s_ai_detail, sizeof(s_ai_detail), "%.60s", line[12] ? (line + 12) : "AI Working...");
        wake_screen();
        return;
    }
    if (strcmp(line, "SLV:AI:IDLE") == 0) {
        s_ai_busy = 0;
        return;
    }

    // Wireless / USB Authenticated OTA Update (SLV:O0 / SLV:OC / SLV:OS / SLV:OE / SLV:OA)
    if (strncmp(line, "SLV:O0:", 7) == 0) {
        if (s_ota_active) ota_abort_now(false, from_usb, NULL);
        const char *colon = strchr(line + 7, ':');
        uint32_t sz = (uint32_t)strtoul(line + 7, NULL, 10);
        if (!colon || sz < 65536 || sz > 2424832 || !hex_to_bytes32(colon + 1, s_ota_expected_sha)) {
            send_ota_ack(1, 0, from_usb);
            return;
        }
        const esp_partition_t *part = esp_ota_get_next_update_partition(NULL);
        if (!part || sz > part->size) {
            send_ota_ack(1, 0, from_usb);
            set_ui_state(UI_STATE_ERROR, "No OTA partition", 3000);
            return;
        }
        s_recording = false;
        s_handsfree = false;
        tts_reset();
        s_ai_busy = 0;
        if (s_wifi_got_ip) esp_wifi_set_ps(WIFI_PS_NONE);

        if (esp_ota_begin(part, OTA_WITH_SEQUENTIAL_WRITES, &s_ota_handle) != ESP_OK) {
            send_ota_ack(1, 0, from_usb);
            set_ui_state(UI_STATE_ERROR, "OTA begin failed", 3000);
            return;
        }
        mbedtls_sha256_init(&s_ota_sha_ctx);
        mbedtls_sha256_starts(&s_ota_sha_ctx, 0);
        s_ota_part = part;
        s_ota_total = sz;
        s_ota_received = 0;
        s_ota_from_usb = from_usb;
        s_ota_active = true;
        s_view = VIEW_VOICE;
        wake_screen();
        set_ui_state(UI_STATE_OTA, "Starting OTA...", 0);
        send_ota_ack(0, 0, from_usb);
        return;
    }
    if (strncmp(line, "SLV:OC:", 7) == 0) {
        if (!s_ota_active) return;
        s_ota_chunk_len = 0;
        decode_b64_stream(line + 7, ota_chunk_emit);
        if (s_ota_chunk_len == 0) return;
        if (s_ota_received + s_ota_chunk_len > s_ota_total) {
            ota_abort_now(true, from_usb, "OTA size overflow");
            return;
        }
        if (esp_ota_write(s_ota_handle, s_ota_chunk_buf, s_ota_chunk_len) != ESP_OK) {
            ota_abort_now(true, from_usb, "OTA flash write err");
            return;
        }
        mbedtls_sha256_update(&s_ota_sha_ctx, s_ota_chunk_buf, s_ota_chunk_len);
        s_ota_received += (uint32_t)s_ota_chunk_len;
        wake_screen();
        return;
    }
    if (strcmp(line, "SLV:OS") == 0) {
        if (s_ota_active) send_ota_ack(0, s_ota_received, from_usb);
        else send_ota_ack(1, 0, from_usb);
        return;
    }
    if (strcmp(line, "SLV:OE") == 0) {
        if (!s_ota_active) {
            send_ota_ack(1, 0, from_usb);
            return;
        }
        if (s_ota_received != s_ota_total) {
            ota_abort_now(true, from_usb, "OTA incomplete");
            return;
        }
        uint8_t got_sha[32];
        mbedtls_sha256_finish(&s_ota_sha_ctx, got_sha);
        mbedtls_sha256_free(&s_ota_sha_ctx);
        if (memcmp(got_sha, s_ota_expected_sha, 32) != 0) {
            esp_ota_abort(s_ota_handle);
            s_ota_active = false;
            send_ota_ack(1, s_ota_received, from_usb);
            set_ui_state(UI_STATE_ERROR, "OTA SHA256 mismatch", 4000);
            return;
        }
        if (esp_ota_end(s_ota_handle) != ESP_OK || esp_ota_set_boot_partition(s_ota_part) != ESP_OK) {
            s_ota_active = false;
            send_ota_ack(1, s_ota_received, from_usb);
            set_ui_state(UI_STATE_ERROR, "OTA verify failed", 4000);
            return;
        }
        s_ota_active = false;
        send_ota_ack(2, s_ota_received, from_usb);
        wake_screen();
        set_ui_state(UI_STATE_DONE, "OTA OK! Rebooting...", 0);
        s_ota_reboot_at_ms = now_ms() + 1000;
        return;
    }
    if (strcmp(line, "SLV:OA") == 0) {
        ota_abort_now(true, from_usb, "OTA canceled");
        return;
    }

    // TTS streaming commands (ignore while recording or flushing recording ring buffer!)
    // Supports both legacy "SLV:A0" (16 kHz) and low-bandwidth "SLV:A0:8000" (8 kHz -> 85 kbps, 4.1s ring!)
    if (strcmp(line, "SLV:A0") == 0 || strncmp(line, "SLV:A0:", 7) == 0) {
        if (!s_recording && !s_rec_tx_active) {
            tts_reset();
            s_tts_sr = (strncmp(line, "SLV:A0:8000", 11) == 0) ? 8000 : SAMPLE_RATE_HZ;
            if (s_tts_on) {
                wake_screen();
                s_tts_active = true;
                if (s_wifi_got_ip) esp_wifi_set_ps(WIFI_PS_NONE);
            }
        }
        return;
    }
    if (strncmp(line, "SLV:AC:", 7) == 0) {
        if (s_tts_active && s_tts_on && !s_recording && !s_rec_tx_active) {
            decode_b64_stream(line + 7, tts_ring_push);
        }
        return;
    }
    if (strcmp(line, "SLV:AE") == 0) {
        if (s_tts_active) s_tts_eos = true;
        return;
    }

    if (strcmp(line, "SLV:ASR") == 0) {
        if (!s_recording) {
            wake_screen();
            set_ui_state(UI_STATE_TRANSCRIBING, "Transcribing...", 8000);
        }
        return;
    }
    if (strncmp(line, "SLV:OK:", 7) == 0) {
        if (!s_recording) {
            wake_screen();
            char msg[64];
            snprintf(msg, sizeof(msg), "Sent %.50s", line + 7);
            s_view = VIEW_VOICE;
            set_ui_state(UI_STATE_DONE, msg, 3000);
            s_tone_req = TONE_DONE;
        }
        return;
    }
    if (strncmp(line, "SLV:ERR:", 8) == 0) {
        if (!s_recording) {
            wake_screen();
            s_view = VIEW_VOICE;
            set_ui_state(UI_STATE_ERROR, line + 8, 3000);
            s_tone_req = TONE_ERR;
        }
        return;
    }

    // Page transfer
    if (strncmp(line, "SLV:P0:", 7) == 0) {
        int pg = 0, tot = 1;
        if (sscanf(line + 7, "%d:%d", &pg, &tot) >= 2 && tot >= 1) {
            if (xSemaphoreTake(s_reply_mtx, pdMS_TO_TICKS(100)) == pdTRUE) {
                s_stage_page = (uint8_t)pg;
                s_stage_total = (uint8_t)tot;
                s_rle_out_pos = 0;
                s_rle_mode = 0;
                s_rle_count = 0;
                memset(s_reply_staging, 0, sizeof(s_reply_staging));
                xSemaphoreGive(s_reply_mtx);
            }
        }
        return;
    }
    if (strncmp(line, "SLV:PC:", 7) == 0) {
        if (xSemaphoreTake(s_reply_mtx, pdMS_TO_TICKS(100)) == pdTRUE) {
            decode_b64_stream(line + 7, rle_feed_byte);
            xSemaphoreGive(s_reply_mtx);
        }
        return;
    }
    if (strncmp(line, "SLV:PE", 6) == 0) {
        int kind = 0;
        if (line[6] == ':') kind = atoi(line + 7);
        if (xSemaphoreTake(s_reply_mtx, pdMS_TO_TICKS(200)) == pdTRUE) {
            memcpy(s_reply_pix, s_reply_staging, REPLY_BUF_SIZE);
            s_page_idx = s_stage_page;
            s_page_total = s_stage_total;
            if (kind == 1) {
                s_has_reply = true;
                s_ai_busy = 0;
                if (!s_recording && !s_ota_active && s_view != VIEW_REVIEW && s_view != VIEW_SETUP) s_view = VIEW_REPLY;
            } else if (kind == 2) {
                if (!s_recording && !s_ota_active && s_view != VIEW_SETUP) s_view = VIEW_REVIEW;
            }
            s_reply_dirty = true;
            xSemaphoreGive(s_reply_mtx);
            wake_screen();
            if (!s_recording && !s_tts_active) {
                if (kind == 1) s_tone_req = TONE_REPLY;
                else if (kind == 2) s_tone_req = TONE_DONE;
            }
        }
        return;
    }

    // USB-only secure provisioning commands
    if (from_usb && strcmp(line, "SLV:NET?") == 0) {
        send_net_info_usb();
        return;
    }
    if (from_usb && strncmp(line, "SLV:LOG:", 8) == 0) {
        if (line[8] == '1') {
            esp_log_level_set("*", ESP_LOG_INFO);
        } else {
            esp_log_level_set("*", ESP_LOG_NONE);
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:PORTAL:", 11) == 0) {
        if (line[11] == '1') {
            s_portal_req_start = true;
        } else {
            s_portal_req_stop = true;
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:WIFI:", 9) == 0) {
        const char *body = line + 9;
        const char *tab = strchr(body, '\t');
        if (tab && tab > body) {
            size_t slen = (size_t)(tab - body);
            if (slen >= sizeof(s_wifi_ssid[0])) slen = sizeof(s_wifi_ssid[0]) - 1;
            memcpy(s_wifi_ssid[0], body, slen);
            s_wifi_ssid[0][slen] = '\0';
            snprintf(s_wifi_pass[0], sizeof(s_wifi_pass[0]), "%s", tab + 1);
            nvs_save_wifi_slot(0, s_wifi_ssid[0], s_wifi_pass[0]);
            s_wifi_forced_slot = 0;
            s_wifi_need_connect = true;
            s_wifi_next_try_ms = now_ms() + 200;
            esp_wifi_disconnect();
            wake_screen();
            set_ui_state(UI_STATE_DONE, "Home Wi-Fi saved!", 2500);
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:WIFI2:", 10) == 0) {
        const char *body = line + 10;
        const char *tab = strchr(body, '\t');
        if (tab && tab > body) {
            size_t slen = (size_t)(tab - body);
            if (slen >= sizeof(s_wifi_ssid[1])) slen = sizeof(s_wifi_ssid[1]) - 1;
            memcpy(s_wifi_ssid[1], body, slen);
            s_wifi_ssid[1][slen] = '\0';
            snprintf(s_wifi_pass[1], sizeof(s_wifi_pass[1]), "%s", tab + 1);
            nvs_save_wifi_slot(1, s_wifi_ssid[1], s_wifi_pass[1]);
            wake_screen();
            set_ui_state(UI_STATE_DONE, "Hotspot saved!", 2500);
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:AUTOWIFI:", 13) == 0) {
        const char *body = line + 13;
        const char *tab = strchr(body, '\t');
        if (tab && tab > body) {
            char ssid[33] = {0};
            char pass[65] = {0};
            size_t slen = (size_t)(tab - body);
            if (slen >= sizeof(ssid)) slen = sizeof(ssid) - 1;
            memcpy(ssid, body, slen);
            snprintf(pass, sizeof(pass), "%s", tab + 1);

            // Reuse existing slot if SSID already saved, else fill empty slot, else rotate slots 1..2 (protect slot 0 Home)
            int target = -1;
            for (int i = 0; i < MAX_PSK_SLOTS; i++) {
                if (strcmp(s_wifi_ssid[i], ssid) == 0) {
                    target = i;
                    break;
                }
            }
            if (target < 0) {
                for (int i = 0; i < MAX_PSK_SLOTS; i++) {
                    if (s_wifi_ssid[i][0] == '\0') {
                        target = i;
                        break;
                    }
                }
            }
            if (target < 0) {
                target = (s_psk_ring_idx >= 1 && s_psk_ring_idx < MAX_PSK_SLOTS) ? s_psk_ring_idx : 1;
                s_psk_ring_idx = (uint8_t)((target == 1) ? 2 : 1);
            }

            bool unchanged = (strcmp(s_wifi_ssid[target], ssid) == 0) && (strcmp(s_wifi_pass[target], pass) == 0);
            if (!unchanged) {
                snprintf(s_wifi_ssid[target], sizeof(s_wifi_ssid[target]), "%s", ssid);
                snprintf(s_wifi_pass[target], sizeof(s_wifi_pass[target]), "%s", pass);
                nvs_save_wifi_slot(target, s_wifi_ssid[target], s_wifi_pass[target]);
            }
            if (!(s_wifi_got_ip && s_wifi_cur_slot == target && unchanged)) {
                s_wifi_forced_slot = target;
                s_wifi_need_connect = true;
                s_wifi_next_try_ms = now_ms() + 200;
                esp_wifi_disconnect();
                wake_screen();
                set_ui_state(UI_STATE_READY, "Syncing Wi-Fi...", 3000);
            }
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:EAP:", 8) == 0) {
        const char *body = line + 8;
        const char *t1 = strchr(body, '\t');
        if (t1 && t1 > body) {
            const char *t2 = strchr(t1 + 1, '\t');
            if (t2 && t2 > t1 + 1) {
                const char *t3 = strchr(t2 + 1, '\t');
                char new_ssid[33] = {0};
                char new_id[96] = {0};
                char new_pass[65] = {0};

                size_t slen = (size_t)(t1 - body);
                if (slen >= sizeof(new_ssid)) slen = sizeof(new_ssid) - 1;
                memcpy(new_ssid, body, slen);

                size_t ilen = (size_t)(t2 - (t1 + 1));
                if (ilen >= sizeof(new_id)) ilen = sizeof(new_id) - 1;
                memcpy(new_id, t1 + 1, ilen);

                size_t plen = t3 ? (size_t)(t3 - (t2 + 1)) : strlen(t2 + 1);
                if (plen >= sizeof(new_pass)) plen = sizeof(new_pass) - 1;
                memcpy(new_pass, t2 + 1, plen);

                uint8_t meth = 0;
                if (t3) {
                    int m = atoi(t3 + 1);
                    if (m >= 0 && m <= 2) meth = (uint8_t)m;
                }

                bool unchanged = (strcmp(s_eap_ssid, new_ssid) == 0) &&
                                 (strcmp(s_eap_id, new_id) == 0) &&
                                 (strcmp(s_eap_pass, new_pass) == 0) &&
                                 (s_eap_method == meth);
                if (!unchanged) {
                    snprintf(s_eap_ssid, sizeof(s_eap_ssid), "%s", new_ssid);
                    snprintf(s_eap_id, sizeof(s_eap_id), "%s", new_id);
                    snprintf(s_eap_pass, sizeof(s_eap_pass), "%s", new_pass);
                    s_eap_method = meth;
                    nvs_save_eap(s_eap_ssid, s_eap_id, s_eap_pass, s_eap_method);
                }
                if (!(s_wifi_got_ip && s_wifi_cur_slot == SLOT_EAP && unchanged)) {
                    s_wifi_forced_slot = SLOT_EAP;
                    s_wifi_need_connect = true;
                    s_wifi_next_try_ms = now_ms() + 200;
                    esp_wifi_disconnect();
                    wake_screen();
                    set_ui_state(UI_STATE_READY, "Syncing Wi-Fi...", 3500);
                }
            }
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:HOST:", 9) == 0) {
        if (strcmp(s_host_ip_str, line + 9) != 0) {
            snprintf(s_host_ip_str, sizeof(s_host_ip_str), "%.19s", line + 9);
            nvs_save_host_ip(s_host_ip_str);
        }
        return;
    }
    if (from_usb && strncmp(line, "SLV:VPS:", 8) == 0) {
        const char *body = line + 8;
        const char *colon = strchr(body, ':');
        if (colon && colon > body) {
            size_t hlen = (size_t)(colon - body);
            if (hlen >= sizeof(s_vps_host)) hlen = sizeof(s_vps_host) - 1;
            memcpy(s_vps_host, body, hlen);
            s_vps_host[hlen] = '\0';
            int p = atoi(colon + 1);
            s_vps_port = (p > 0 && p <= 65535) ? (uint16_t)p : SLV_TCP_PORT;
        } else {
            snprintf(s_vps_host, sizeof(s_vps_host), "%.63s", body);
            s_vps_port = SLV_TCP_PORT;
        }
        nvs_save_vps(s_vps_host, s_vps_port);
        wake_screen();
        set_ui_state(UI_STATE_DONE, "VPS saved!", 2000);
        return;
    }
    if (from_usb && strncmp(line, "SLV:AUTH:", 9) == 0) {
        if (strcmp(s_auth_token, line + 9) != 0) {
            snprintf(s_auth_token, sizeof(s_auth_token), "%.47s", line + 9);
            nvs_save_auth(s_auth_token);
            // Force TCP reconnect so it authenticates immediately with new token
            if (xSemaphoreTake(s_tcp_mtx, pdMS_TO_TICKS(100)) == pdTRUE) {
                tcp_close_locked();
                xSemaphoreGive(s_tcp_mtx);
            }
        }
        return;
    }
}

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data) {
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        if (has_any_wifi()) {
            s_wifi_need_connect = true;
            s_wifi_next_try_ms = now_ms() + 150;
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *disc = (wifi_event_sta_disconnected_t *)data;
        if (disc) s_last_disc_reason = disc->reason;
        s_wifi_got_ip = false;
        s_wifi_ip_str[0] = '\0';
        tts_reset();
        if (xSemaphoreTake(s_tcp_mtx, pdMS_TO_TICKS(100)) == pdTRUE) {
            tcp_close_locked();
            xSemaphoreGive(s_tcp_mtx);
        }
        if (has_any_wifi() && !wifi_portal_is_active()) {
            s_wifi_fail_cnt++;
            s_wifi_need_connect = true;
            s_wifi_next_try_ms = now_ms() + 1200;
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        snprintf(s_wifi_ip_str, sizeof(s_wifi_ip_str), IPSTR, IP2STR(&ev->ip_info.ip));
        s_wifi_got_ip = true;
        s_wifi_need_connect = false;
        s_wifi_fail_cnt = 0;
        s_last_disc_reason = 0;
        if (!s_recording && s_view == VIEW_VOICE) {
            char msg[64];
            snprintf(msg, sizeof(msg), "Wi-Fi: %s", s_wifi_ip_str);
            wake_screen();
            set_ui_state(UI_STATE_DONE, msg, 3500);
        }
    }
}

static void wifi_init_sta(void) {
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL, NULL));

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_MIN_MODEM));
    ESP_ERROR_CHECK(esp_wifi_start());
}

static bool discover_host_udp(char *out_ip, size_t out_len, uint16_t *out_port) {
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) return false;
    int bcast = 1;
    setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &bcast, sizeof(bcast));
    struct timeval tv = {.tv_sec = 0, .tv_usec = 600000};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    struct sockaddr_in dst = {0};
    dst.sin_family = AF_INET;
    dst.sin_port = htons(SLV_UDP_DISC_PORT);
    dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);
    const char *probe = "SLV1_DISCOVER";
    sendto(sock, probe, strlen(probe), 0, (struct sockaddr *)&dst, sizeof(dst));

    char rx[64];
    struct sockaddr_in src = {0};
    socklen_t slen = sizeof(src);
    int n = recvfrom(sock, rx, sizeof(rx) - 1, 0, (struct sockaddr *)&src, &slen);
    close(sock);

    if (n > 0) {
        rx[n] = '\0';
        if (strncmp(rx, "SLV1_HOST:", 10) == 0) {
            int port = atoi(rx + 10);
            if (port > 0 && port <= 65535) {
                inet_ntoa_r(src.sin_addr, out_ip, out_len);
                *out_port = (uint16_t)port;
                return true;
            }
        }
    }
    return false;
}

static int connect_host_tcp(const char *host, uint16_t port, int timeout_sec) {
    struct addrinfo hints = {0};
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    char port_str[8];
    snprintf(port_str, sizeof(port_str), "%u", (unsigned)port);
    struct addrinfo *res = NULL;
    if (getaddrinfo(host, port_str, &hints, &res) != 0 || !res) {
        return -1;
    }

    int sock = socket(res->ai_family, res->ai_socktype, res->ai_protocol);
    if (sock < 0) {
        freeaddrinfo(res);
        return -1;
    }

    struct timeval tv = {.tv_sec = timeout_sec, .tv_usec = 0};
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    struct timeval rtv = {.tv_sec = 0, .tv_usec = 120000};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &rtv, sizeof(rtv));
    int nodelay = 1;
    setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));

    int err = connect(sock, res->ai_addr, res->ai_addrlen);
    freeaddrinfo(res);
    if (err != 0) {
        close(sock);
        return -1;
    }
    return sock;
}

static void wifi_link_task(void *arg) {
    (void)arg;
    static char line[1152];
    size_t pos = 0;
    int64_t last_hb = 0;

    for (;;) {
        if (s_portal_req_start) {
            s_portal_req_start = false;
            s_portal_req_stop = false;
            tts_reset();
            if (xSemaphoreTake(s_tcp_mtx, pdMS_TO_TICKS(150)) == pdTRUE) {
                tcp_close_locked();
                xSemaphoreGive(s_tcp_mtx);
            }
            if (s_eap_enabled) {
                (void)esp_wifi_sta_enterprise_disable();
                s_eap_enabled = false;
            }
            s_wifi_got_ip = false;
            s_wifi_ip_str[0] = '\0';
            if (wifi_portal_start(on_portal_wifi_saved)) {
                s_view = VIEW_SETUP;
                wake_screen();
            } else {
                set_ui_state(UI_STATE_ERROR, "AP setup failed", 2500);
                s_wifi_need_connect = true;
                s_wifi_next_try_ms = now_ms() + 500;
            }
        }
        if (wifi_portal_is_active()) {
            if (s_portal_req_stop || wifi_portal_should_finish()) {
                s_portal_req_stop = false;
                wifi_portal_stop();
                if (s_view == VIEW_SETUP) s_view = VIEW_VOICE;
                s_wifi_need_connect = true;
                s_wifi_next_try_ms = now_ms() + 300;
                wake_screen();
            } else {
                vTaskDelay(pdMS_TO_TICKS(200));
                continue;
            }
        }
        if (!s_wifi_got_ip) {
            if (s_wifi_need_connect && has_any_wifi() && now_ms() >= s_wifi_next_try_ms) {
                s_wifi_need_connect = false;
                int slot = -1;
                if (s_wifi_forced_slot >= 0 && slot_configured(s_wifi_forced_slot)) {
                    slot = s_wifi_forced_slot;
                    s_wifi_forced_slot = -1;
                } else if ((s_wifi_fail_cnt % 3) == 0) {
                    slot = smart_scan_wifi_slot();
                } else {
                    slot = pick_next_wifi_slot();
                }
                if (slot >= 0) {
                    wifi_connect_slot(slot);
                }
            }
            vTaskDelay(pdMS_TO_TICKS(250));
            continue;
        }
        if (s_tcp_sock < 0) {
            int sock = -1;
            bool is_vps = false;
            char lan_ip[20] = {0};
            uint16_t lan_port = SLV_TCP_PORT;

            // 1) Prefer VPS Multi-Computer Router first when configured (enables MAC/LNX/WIN switching everywhere!)
            if (s_vps_host[0] != '\0') {
                sock = connect_host_tcp(s_vps_host, s_vps_port, 4);
                if (sock >= 0) is_vps = true;
            }
            // 2) Fallback to local LAN UDP discovery (works offline/when VPS unreachable)
            if (sock < 0 && discover_host_udp(lan_ip, sizeof(lan_ip), &lan_port)) {
                sock = connect_host_tcp(lan_ip, lan_port, 2);
                if (sock >= 0 && strcmp(lan_ip, s_host_ip_str) != 0) {
                    snprintf(s_host_ip_str, sizeof(s_host_ip_str), "%s", lan_ip);
                    nvs_save_host_ip(s_host_ip_str);
                }
            }
            // 3) Fallback to saved LAN host IP directly (only if same /16 prefix)
            if (sock < 0 && s_host_ip_str[0] != '\0') {
                const char *dot2a = strchr(s_wifi_ip_str, '.');
                const char *dot2b = strchr(s_host_ip_str, '.');
                if (dot2a && dot2b) {
                    dot2a = strchr(dot2a + 1, '.');
                    dot2b = strchr(dot2b + 1, '.');
                    if (dot2a && dot2b && (dot2a - s_wifi_ip_str) == (dot2b - s_host_ip_str) &&
                        memcmp(s_wifi_ip_str, s_host_ip_str, (size_t)(dot2a - s_wifi_ip_str)) == 0) {
                        sock = connect_host_tcp(s_host_ip_str, SLV_TCP_PORT, 2);
                    }
                }
            }

            if (sock >= 0) {
                if (xSemaphoreTake(s_tcp_mtx, pdMS_TO_TICKS(200)) == pdTRUE) {
                    s_tcp_sock = sock;
                    s_via_vps = is_vps;
                    xSemaphoreGive(s_tcp_mtx);
                } else {
                    close(sock);
                    continue;
                }
                pos = 0;
                last_hb = 0;
                // Immediately send PKT_AUTH so host accepts this TCP client!
                if (s_auth_token[0] != '\0') {
                    transport_send_packet(PKT_AUTH, (const uint8_t *)s_auth_token,
                                          (uint16_t)strlen(s_auth_token), false, true);
                }
                continue;
            }
            vTaskDelay(pdMS_TO_TICKS(1500));
            continue;
        }

        char rx[1024];
        int n = recv(s_tcp_sock, rx, sizeof(rx), 0);
        if (n > 0) {
            for (int i = 0; i < n; i++) {
                char c = rx[i];
                if (c == '\r' || c == '\n') {
                    if (pos > 0) {
                        line[pos] = '\0';
                        handle_host_line(line, false);
                        pos = 0;
                    }
                } else if (pos + 1 < sizeof(line)) {
                    line[pos++] = c;
                }
            }
        } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK)) {
            tts_reset();
            if (s_ota_active && !s_ota_from_usb) {
                ota_abort_now(false, false, "OTA link lost");
            }
            if (xSemaphoreTake(s_tcp_mtx, pdMS_TO_TICKS(100)) == pdTRUE) {
                tcp_close_locked();
                xSemaphoreGive(s_tcp_mtx);
            }
            vTaskDelay(pdMS_TO_TICKS(600));
            continue;
        }

        int64_t t = now_ms();
        if (!s_recording && !s_rec_tx_active && (t - last_hb) >= 2500) {
            last_hb = t;
            int soc = s_batt_soc;
            uint8_t hb[2] = {
                current_flags(),
                (soc >= 0 && soc <= 100) ? (uint8_t)soc : 0xFF
            };
            transport_send_packet(PKT_HEARTBEAT, hb, sizeof(hb), false, true);
        }
    }
}

static void on_button(bsp_btn_t btn, bsp_btn_ev_t ev, void *user) {
    (void)user;
    if (ev != BSP_BTN_PRESS && ev != BSP_BTN_RELEASE && ev != BSP_BTN_CLICK &&
        ev != BSP_BTN_LONG && ev != BSP_BTN_DOUBLE) return;
    btn_msg_t msg = {.btn = btn, .ev = ev};
    xQueueSend(s_btn_q, &msg, 0);
}

static void audio_tx_task(void *arg) {
    (void)arg;
    static uint8_t tx_pcm[CHUNK_BYTES];

    for (;;) {
        if (!s_rec_tx_active) {
            vTaskDelay(pdMS_TO_TICKS(5));
            continue;
        }

        uint8_t start_payload[5];
        start_payload[0] = s_rec_start_flags;
        uint32_t sr = SAMPLE_RATE_HZ;
        memcpy(start_payload + 1, &sr, 4);
        transport_send_packet(PKT_START, start_payload, sizeof(start_payload), false, false);

        uint32_t sent_frames = 0;
        for (;;) {
            if (s_rec_tx_canceled) {
                s_rec_tail = s_rec_head;
                transport_send_packet(PKT_CANCEL, NULL, 0, false, false);
                break;
            }
            uint32_t avail = s_rec_head - s_rec_tail;
            if (avail >= CHUNK_BYTES) {
                uint32_t off = s_rec_tail & TTS_RING_MASK;
                uint32_t first = TTS_RING_SIZE - off;
                if (first >= CHUNK_BYTES) {
                    memcpy(tx_pcm, &s_tts_ring[off], CHUNK_BYTES);
                } else {
                    memcpy(tx_pcm, &s_tts_ring[off], first);
                    memcpy(tx_pcm + first, &s_tts_ring[0], CHUNK_BYTES - first);
                }
                __sync_synchronize();
                s_rec_tail += CHUNK_BYTES;
                transport_send_packet(PKT_AUDIO, tx_pcm, CHUNK_BYTES, false, false);
                sent_frames++;
                continue;
            }
            if (s_rec_capture_done) {
                uint8_t end_payload[5];
                end_payload[0] = s_rec_end_flags;
                memcpy(end_payload + 1, &sent_frames, 4);
                transport_send_packet(PKT_END, end_payload, sizeof(end_payload), false, false);
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(5));
        }

        s_rec_tx_active = false;
        if (s_wifi_got_ip && !s_tts_active && !s_recording && !s_ota_active) {
            esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
        }
    }
}

static void audio_task(void *arg) {
    (void)arg;
    static int16_t pcm[CHUNK_SAMPLES];
    bool rec_active = false;

    for (;;) {
        if (s_recording && !rec_active) {
            // Wait briefly if previous recording's tail frames are still flushing over TCP
            int64_t wait_until = now_ms() + 800;
            while (s_rec_tx_active && now_ms() < wait_until) {
                vTaskDelay(pdMS_TO_TICKS(5));
            }
            tts_reset();
            rec_active = true;
            s_cancel_req = false;
            s_rec_start_ms = now_ms();
            s_view = VIEW_VOICE;
            set_ui_state(UI_STATE_RECORDING, s_handsfree ? "Hands-free ON" : "Release OK to finish", 0);

            if (s_wifi_got_ip) esp_wifi_set_ps(WIFI_PS_NONE);

            if (s_tts_on) {
                play_tone(TONE_START);
                vTaskDelay(pdMS_TO_TICKS(30));
            }

            s_rec_head = 0;
            s_rec_tail = 0;
            s_rec_capture_done = false;
            s_rec_tx_canceled = false;
            s_rec_start_flags = current_flags();
            __sync_synchronize();
            s_rec_tx_active = true;
        }

        if (rec_active) {
            if (!s_recording || s_cancel_req || (now_ms() - s_rec_start_ms) >= MAX_RECORD_MS) {
                bool canceled = s_cancel_req;
                s_recording = false;
                s_handsfree = false;
                s_cancel_req = false;
                rec_active = false;
                s_audio_level = 0;

                s_rec_tx_canceled = canceled;
                s_rec_end_flags = current_flags();
                __sync_synchronize();
                s_rec_capture_done = true;

                if (canceled) {
                    set_ui_state(UI_STATE_READY, "Canceled", 1500);
                } else {
                    set_ui_state(UI_STATE_TRANSCRIBING, "Transcribing on PC...", 12000);
                }
                continue;
            }

            bool got = false;
            if (xSemaphoreTake(s_audio_mtx, pdMS_TO_TICKS(40)) == pdTRUE) {
                got = (bsp_audio_read(pcm, CHUNK_BYTES) == ESP_OK);
                xSemaphoreGive(s_audio_mtx);
            }
            if (got) {
                uint8_t gl = s_gain_level;
                int64_t sum_sq = 0;
                for (int i = 0; i < CHUNK_SAMPLES; i++) {
                    int32_t v = pcm[i];
                    if (gl == 0) v = (v * 7) / 10;
                    else if (gl == 2) {
                        v = (v * 3) / 2;
                        if (v > 32767) v = 32767;
                        else if (v < -32768) v = -32768;
                    }
                    pcm[i] = (int16_t)v;
                    sum_sq += (int64_t)v * v;
                }
                double rms = sqrt((double)sum_sq / CHUNK_SAMPLES);
                int lvl = (int)(rms / 60.0);
                if (lvl > 100) lvl = 100;
                if (lvl < 0) lvl = 0;
                s_audio_level = lvl;

                // Lock-free push into 32KB ring buffer (<5us, NEVER blocks I2S DMA!)
                uint32_t used = s_rec_head - s_rec_tail;
                if (TTS_RING_SIZE - used >= CHUNK_BYTES) {
                    uint32_t off = s_rec_head & TTS_RING_MASK;
                    uint32_t first = TTS_RING_SIZE - off;
                    if (first >= CHUNK_BYTES) {
                        memcpy(&s_tts_ring[off], pcm, CHUNK_BYTES);
                    } else {
                        memcpy(&s_tts_ring[off], pcm, first);
                        memcpy(&s_tts_ring[0], ((const uint8_t *)pcm) + first, CHUNK_BYTES - first);
                    }
                    __sync_synchronize();
                    s_rec_head += CHUNK_BYTES;
                }
            } else {
                vTaskDelay(pdMS_TO_TICKS(10));
            }
            continue;
        }

        if (s_tts_active && s_tts_on && !s_rec_tx_active) {
            uint32_t avail = tts_ring_avail();
            bool is_8k = (s_tts_sr == 8000);
            uint32_t prebuf_bytes = is_8k ? TTS_PREBUF_BYTES_8K : TTS_PREBUF_BYTES;
            uint32_t need_in = is_8k ? (CHUNK_SAMPLES / 2) : CHUNK_SAMPLES;

            // Pre-buffer 320ms (16kHz) / 400ms (8kHz) before starting speaker output
            if (!s_tts_primed) {
                if (avail >= prebuf_bytes || (s_tts_eos && avail > 0)) {
                    s_tts_primed = true;
                } else if (s_tts_eos && avail == 0) {
                    s_tts_active = false;
                    s_tts_eos = false;
                    if (s_wifi_got_ip && !s_recording && !s_ota_active) esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
                } else {
                    vTaskDelay(pdMS_TO_TICKS(10));
                }
                continue;
            }
            if (avail >= need_in || (s_tts_eos && avail > 0)) {
                uint32_t n = avail < need_in ? avail : need_in;
                uint32_t out_n = n;
                if (is_8k) {
                    // Linearly interpolate 8 kHz u-law -> 16 kHz PCM16 for warm, artifact-free speech
                    for (uint32_t i = 0; i < n; i++) {
                        uint8_t u = s_tts_ring[s_tts_tail & TTS_RING_MASK];
                        s_tts_tail++;
                        int16_t cur = ulaw_decode(u);
                        pcm[i * 2]     = (int16_t)(((int32_t)s_tts_prev_sample + (int32_t)cur) >> 1);
                        pcm[i * 2 + 1] = cur;
                        s_tts_prev_sample = cur;
                    }
                    out_n = n * 2;
                } else {
                    for (uint32_t i = 0; i < n; i++) {
                        uint8_t u = s_tts_ring[s_tts_tail & TTS_RING_MASK];
                        s_tts_tail++;
                        pcm[i] = ulaw_decode(u);
                    }
                }
                if (xSemaphoreTake(s_audio_mtx, pdMS_TO_TICKS(50)) == pdTRUE) {
                    bsp_audio_set_volume(82);
                    bsp_audio_write(pcm, out_n * sizeof(int16_t));
                    xSemaphoreGive(s_audio_mtx);
                }
                continue;
            }
            if (s_tts_eos && avail == 0) {
                s_tts_active = false;
                s_tts_primed = false;
                s_tts_eos = false;
                if (s_wifi_got_ip && !s_recording && !s_ota_active) esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
            } else {
                // Brief underrun recovery: re-prime 160ms instead of chattering 20ms-on/20ms-off
                s_tts_primed = false;
                vTaskDelay(pdMS_TO_TICKS(10));
            }
            continue;
        }

        if (s_tone_req != TONE_NONE) {
            tone_req_t req = s_tone_req;
            s_tone_req = TONE_NONE;
            play_tone(req);
            continue;
        }

        vTaskDelay(pdMS_TO_TICKS(15));
    }
}

static void usb_rx_task(void *arg) {
    (void)arg;
    static char line[1152];
    size_t pos = 0;
    uint8_t rx[256];
    int64_t last_hb = 0;

    for (;;) {
        int n = usb_serial_jtag_read_bytes(rx, sizeof(rx), pdMS_TO_TICKS(20));
        if (n > 0) {
            for (int i = 0; i < n; i++) {
                char ch = (char)rx[i];
                if (ch == '\r' || ch == '\n') {
                    if (pos > 0) {
                        line[pos] = '\0';
                        handle_host_line(line, true);
                        pos = 0;
                    }
                } else if (pos + 1 < sizeof(line)) {
                    line[pos++] = ch;
                }
            }
        }

        int64_t t = now_ms();
        if (!s_recording && !s_rec_tx_active && (t - last_hb) >= 1500) {
            last_hb = t;
            int soc = s_batt_soc;
            uint8_t hb[2] = {
                current_flags(),
                (soc >= 0 && soc <= 100) ? (uint8_t)soc : 0xFF
            };
            transport_send_packet(PKT_HEARTBEAT, hb, sizeof(hb), true, false);
        }
    }
}

static void build_ui(void) {
    if (!bsp_lvgl_lock(1000)) return;

    register_reply_decoder();

    lv_obj_t *scr = lv_screen_active();
    lv_obj_set_style_bg_color(scr, lv_color_hex(0x0B1220), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);

    lv_obj_t *top = lv_obj_create(scr);
    lv_obj_set_size(top, 240, 34);
    lv_obj_align(top, LV_ALIGN_TOP_MID, 0, 0);
    lv_obj_set_style_bg_color(top, lv_color_hex(0x111C33), 0);
    lv_obj_set_style_border_width(top, 0, 0);
    lv_obj_set_style_radius(top, 0, 0);
    lv_obj_set_style_pad_all(top, 0, 0);

    s_lbl_link = lv_label_create(top);
    lv_obj_set_style_text_font(s_lbl_link, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0xF59E0B), 0);
    lv_label_set_text(s_lbl_link, "WAIT PC");
    lv_obj_align(s_lbl_link, LV_ALIGN_LEFT_MID, 10, 0);

    s_lbl_page = lv_label_create(top);
    lv_obj_set_style_text_font(s_lbl_page, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(0x38BDF8), 0);
    lv_label_set_text(s_lbl_page, "");
    lv_obj_align(s_lbl_page, LV_ALIGN_CENTER, 4, 0);

    s_lbl_batt = lv_label_create(top);
    lv_obj_set_style_text_font(s_lbl_batt, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_batt, lv_color_hex(0xCBD5E1), 0);
    lv_label_set_text(s_lbl_batt, "--%");
    lv_obj_align(s_lbl_batt, LV_ALIGN_RIGHT_MID, -10, 0);

    // ---- View 1: Voice status ----
    s_voice_cont = lv_obj_create(scr);
    lv_obj_set_size(s_voice_cont, 240, 286);
    lv_obj_align(s_voice_cont, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_bg_opa(s_voice_cont, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(s_voice_cont, 0, 0);
    lv_obj_set_style_pad_all(s_voice_cont, 0, 0);

    s_lbl_title = lv_label_create(s_voice_cont);
    lv_obj_set_style_text_font(s_lbl_title, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(s_lbl_title, lv_color_hex(0x94A3B8), 0);
    lv_label_set_text(s_lbl_title, "SPACELINK VOICE v" FW_VERSION_STR);
    lv_obj_align(s_lbl_title, LV_ALIGN_TOP_MID, 0, 8);

    s_ring = lv_obj_create(s_voice_cont);
    lv_obj_set_size(s_ring, 86, 86);
    lv_obj_align(s_ring, LV_ALIGN_TOP_MID, 0, 34);
    lv_obj_set_style_radius(s_ring, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(s_ring, lv_color_hex(0x16243D), 0);
    lv_obj_set_style_border_width(s_ring, 4, 0);
    lv_obj_set_style_border_color(s_ring, lv_color_hex(0x38BDF8), 0);
    lv_obj_set_style_pad_all(s_ring, 0, 0);

    s_lbl_icon = lv_label_create(s_ring);
    lv_obj_set_style_text_font(s_lbl_icon, &lv_font_montserrat_24, 0);
    lv_obj_set_style_text_color(s_lbl_icon, lv_color_hex(0x38BDF8), 0);
    lv_label_set_text(s_lbl_icon, "MIC");
    lv_obj_center(s_lbl_icon);

    s_lbl_state = lv_label_create(s_voice_cont);
    lv_obj_set_style_text_font(s_lbl_state, &lv_font_montserrat_20, 0);
    lv_obj_set_style_text_color(s_lbl_state, lv_color_hex(0xF8FAFC), 0);
    lv_label_set_text(s_lbl_state, "READY");
    lv_obj_align(s_lbl_state, LV_ALIGN_TOP_MID, 0, 130);

    s_lbl_detail = lv_label_create(s_voice_cont);
    lv_obj_set_style_text_font(s_lbl_detail, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_detail, lv_color_hex(0x94A3B8), 0);
    lv_obj_set_width(s_lbl_detail, 218);
    lv_obj_set_style_text_align(s_lbl_detail, LV_TEXT_ALIGN_CENTER, 0);
    lv_label_set_long_mode(s_lbl_detail, LV_LABEL_LONG_WRAP);
    lv_label_set_text(s_lbl_detail, "Hold OK to talk");
    lv_obj_align(s_lbl_detail, LV_ALIGN_TOP_MID, 0, 157);

    s_bar_level = lv_bar_create(s_voice_cont);
    lv_obj_set_size(s_bar_level, 196, 10);
    lv_obj_align(s_bar_level, LV_ALIGN_TOP_MID, 0, 181);
    lv_bar_set_range(s_bar_level, 0, 100);
    lv_bar_set_value(s_bar_level, 0, LV_ANIM_OFF);
    lv_obj_set_style_bg_color(s_bar_level, lv_color_hex(0x1E293B), LV_PART_MAIN);
    lv_obj_set_style_bg_color(s_bar_level, lv_color_hex(0xEF4444), LV_PART_INDICATOR);
    lv_obj_set_style_radius(s_bar_level, 5, LV_PART_MAIN);
    lv_obj_set_style_radius(s_bar_level, 5, LV_PART_INDICATOR);

    s_pill_mode = lv_obj_create(s_voice_cont);
    lv_obj_set_size(s_pill_mode, 104, 24);
    lv_obj_align(s_pill_mode, LV_ALIGN_TOP_LEFT, 12, 202);
    lv_obj_set_style_radius(s_pill_mode, 12, 0);
    lv_obj_set_style_bg_color(s_pill_mode, lv_color_hex(0x1E293B), 0);
    lv_obj_set_style_border_width(s_pill_mode, 1, 0);
    lv_obj_set_style_border_color(s_pill_mode, lv_color_hex(0xF59E0B), 0);
    lv_obj_set_style_pad_all(s_pill_mode, 0, 0);

    s_lbl_mode = lv_label_create(s_pill_mode);
    lv_obj_set_style_text_font(s_lbl_mode, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_mode, lv_color_hex(0xFBBF24), 0);
    lv_label_set_text(s_lbl_mode, "REVIEW");
    lv_obj_center(s_lbl_mode);

    s_pill_cfg = lv_obj_create(s_voice_cont);
    lv_obj_set_size(s_pill_cfg, 108, 24);
    lv_obj_align(s_pill_cfg, LV_ALIGN_TOP_RIGHT, -12, 202);
    lv_obj_set_style_radius(s_pill_cfg, 12, 0);
    lv_obj_set_style_bg_color(s_pill_cfg, lv_color_hex(0x1E293B), 0);
    lv_obj_set_style_border_width(s_pill_cfg, 1, 0);
    lv_obj_set_style_border_color(s_pill_cfg, lv_color_hex(0x10B981), 0);
    lv_obj_set_style_pad_all(s_pill_cfg, 0, 0);

    s_lbl_cfg = lv_label_create(s_pill_cfg);
    lv_obj_set_style_text_font(s_lbl_cfg, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_cfg, lv_color_hex(0x10B981), 0);
    lv_label_set_text(s_lbl_cfg, "MID | READ");
    lv_obj_center(s_lbl_cfg);

    lv_obj_t *hint = lv_label_create(s_voice_cont);
    lv_obj_set_style_text_font(hint, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(hint, lv_color_hex(0x64748B), 0);
    lv_obj_set_style_text_align(hint, LV_TEXT_ALIGN_CENTER, 0);
    lv_label_set_text(hint, "OK:Talk | DN:Free(Hold:PC)\nUP:Mute(Hold:Mode) 2xDN:WiFi");
    lv_obj_align(hint, LV_ALIGN_BOTTOM_MID, 0, -5);

    // ---- View 2 & 3: Shared Page Canvas ----
    s_reply_cont = lv_obj_create(scr);
    lv_obj_set_size(s_reply_cont, 240, 286);
    lv_obj_align(s_reply_cont, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_bg_color(s_reply_cont, lv_color_hex(0x0B1220), 0);
    lv_obj_set_style_bg_opa(s_reply_cont, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_reply_cont, 0, 0);
    lv_obj_set_style_pad_all(s_reply_cont, 0, 0);

    s_reply_img = lv_image_create(s_reply_cont);
    lv_image_set_src(s_reply_img, &s_reply_img_dsc);
    lv_obj_align(s_reply_img, LV_ALIGN_TOP_MID, 0, 6);

    s_lbl_rhint = lv_label_create(s_reply_cont);
    lv_obj_set_style_text_font(s_lbl_rhint, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s_lbl_rhint, lv_color_hex(0x94A3B8), 0);
    lv_label_set_text(s_lbl_rhint, "OK:Send | DN:Retry | UP:No");
    lv_obj_align(s_lbl_rhint, LV_ALIGN_BOTTOM_MID, 0, -6);

    lv_obj_set_hidden(s_reply_cont, true);

    // ---- View 4: SoftAP Phone Wi-Fi Setup ----
    s_setup_cont = lv_obj_create(scr);
    lv_obj_set_size(s_setup_cont, 240, 286);
    lv_obj_align(s_setup_cont, LV_ALIGN_BOTTOM_MID, 0, 0);
    lv_obj_set_style_bg_color(s_setup_cont, lv_color_hex(0x0B1220), 0);
    lv_obj_set_style_bg_opa(s_setup_cont, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(s_setup_cont, 0, 0);
    lv_obj_set_style_pad_all(s_setup_cont, 0, 0);

    lv_obj_t *stitle = lv_label_create(s_setup_cont);
    lv_obj_set_style_text_font(stitle, &lv_font_montserrat_20, 0);
    lv_obj_set_style_text_color(stitle, lv_color_hex(0x38BDF8), 0);
    lv_label_set_text(stitle, "WIFI SETUP");
    lv_obj_align(stitle, LV_ALIGN_TOP_MID, 0, 18);

    lv_obj_t *s1 = lv_label_create(s_setup_cont);
    lv_obj_set_style_text_font(s1, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s1, lv_color_hex(0x94A3B8), 0);
    lv_label_set_text(s1, "1. Join Wi-Fi on Phone:");
    lv_obj_align(s1, LV_ALIGN_TOP_MID, 0, 62);

    lv_obj_t *s_ap = lv_label_create(s_setup_cont);
    lv_obj_set_style_text_font(s_ap, &lv_font_montserrat_16, 0);
    lv_obj_set_style_text_color(s_ap, lv_color_hex(0x10B981), 0);
    lv_label_set_text(s_ap, "Spacelink-Setup");
    lv_obj_align(s_ap, LV_ALIGN_TOP_MID, 0, 84);

    lv_obj_t *s2 = lv_label_create(s_setup_cont);
    lv_obj_set_style_text_font(s2, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s2, lv_color_hex(0x94A3B8), 0);
    lv_label_set_text(s2, "2. Auto popup or open:");
    lv_obj_align(s2, LV_ALIGN_TOP_MID, 0, 128);

    lv_obj_t *s_url = lv_label_create(s_setup_cont);
    lv_obj_set_style_text_font(s_url, &lv_font_montserrat_16, 0);
    lv_obj_set_style_text_color(s_url, lv_color_hex(0xFBBF24), 0);
    lv_label_set_text(s_url, "http://192.168.4.1");
    lv_obj_align(s_url, LV_ALIGN_TOP_MID, 0, 150);

    lv_obj_t *s3 = lv_label_create(s_setup_cont);
    lv_obj_set_style_text_font(s3, &lv_font_montserrat_12, 0);
    lv_obj_set_style_text_color(s3, lv_color_hex(0x64748B), 0);
    lv_obj_set_style_text_align(s3, LV_TEXT_ALIGN_CENTER, 0);
    lv_label_set_text(s3, "Pick 2.4G Wi-Fi & Save\nAny button: Cancel");
    lv_obj_align(s3, LV_ALIGN_BOTTOM_MID, 0, -24);

    lv_obj_set_hidden(s_setup_cont, true);

    bsp_lvgl_unlock();
}

static void refresh_ui(void) {
    static int64_t s_last_batt_ms = -10000;
    int64_t t = now_ms();
    if (t - s_last_batt_ms >= 3000) {
        s_last_batt_ms = t;
        s_batt_soc = bsp_battery_soc();
    }
    if (s_result_until_ms > 0 && t >= s_result_until_ms && !s_recording) {
        s_ui_state = UI_STATE_READY;
        snprintf(s_detail_text, sizeof(s_detail_text), "Hold OK to talk");
        s_result_until_ms = 0;
    }

    // Auto-clear tentative "Waiting for AI..." after 12s (non-AI apps), or confirmed AI busy after 180s
    if (s_ai_busy > 0) {
        int64_t busy_timeout = (s_ai_busy == 1 && strcmp(s_ai_detail, "Waiting for AI...") == 0) ? 12000 : 180000;
        if ((t - s_ai_last_update_ms) >= busy_timeout) {
            s_ai_busy = 0;
        }
    }

    // Power-saving backlight sleep after 30s idle (disabled when plugged into USB, OTA, AI busy, or active)
    bool u_link = usb_host_linked(t);
    bool w_link = wifi_host_linked(t);
    if (!u_link && !s_recording && !s_tts_active && !s_ota_active && s_ai_busy == 0 && s_view != VIEW_REVIEW && s_view != VIEW_SETUP) {
        if (s_screen_awake && (t - s_last_activity_ms) >= SCREEN_IDLE_MS) {
            s_screen_awake = false;
            bsp_display_backlight(0);
        }
    } else if (!s_screen_awake) {
        wake_screen();
    }

    int soc = s_batt_soc;
    screen_view_t view = s_recording ? VIEW_VOICE : s_view;

    if (!bsp_lvgl_lock(100)) return;

    if (view == VIEW_SETUP) {
        lv_label_set_text(s_lbl_link, "AP SETUP");
        lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0x38BDF8), 0);
    } else if (u_link) {
        if (s_user_name[0] != '\0') {
            char lbuf[24];
            snprintf(lbuf, sizeof(lbuf), "%.6s:USB", s_user_name);
            lv_label_set_text(s_lbl_link, lbuf);
            lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(s_wifi_got_ip ? 0x10B981 : 0x38BDF8), 0);
        } else if (s_wifi_got_ip) {
            lv_label_set_text(s_lbl_link, "USB+WIFI");
            lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0x10B981), 0);
        } else {
            lv_label_set_text(s_lbl_link, "USB");
            lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0x38BDF8), 0);
        }
    } else if (w_link) {
        if (s_via_vps) {
            char lbuf[28];
            if (s_user_name[0] != '\0') {
                if (s_vps_target[0] != '\0' && strcmp(s_vps_target, "NONE") != 0) {
                    snprintf(lbuf, sizeof(lbuf), "%.8s:%.8s", s_user_name, s_vps_target);
                } else {
                    snprintf(lbuf, sizeof(lbuf), "%.12s", s_user_name);
                }
                lv_label_set_text(s_lbl_link, lbuf);
            } else if (s_vps_target[0] != '\0' && strcmp(s_vps_target, "NONE") != 0) {
                snprintf(lbuf, sizeof(lbuf), "VPS:%.8s", s_vps_target);
                lv_label_set_text(s_lbl_link, lbuf);
            } else {
                lv_label_set_text(s_lbl_link, "VPS");
            }
            lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0xA855F7), 0);
        } else {
            lv_label_set_text(s_lbl_link, "WIFI");
            lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0x38BDF8), 0);
        }
    } else if (s_wifi_got_ip) {
        lv_label_set_text(s_lbl_link, "WIFI OK");
        lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0xF59E0B), 0);
    } else {
        lv_label_set_text(s_lbl_link, "WIFI...");
        lv_obj_set_style_text_color(s_lbl_link, lv_color_hex(0xF59E0B), 0);
    }

    if (s_ota_active) {
        lv_label_set_text(s_lbl_page, "OTA SYNC");
        lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(0x10B981), 0);
    } else if (view == VIEW_SETUP) {
        char pbuf[20];
        snprintf(pbuf, sizeof(pbuf), "%ds", wifi_portal_remaining_sec());
        lv_label_set_text(s_lbl_page, pbuf);
        lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(0xFBBF24), 0);
    } else if (view == VIEW_REVIEW) {
        char pbuf[24];
        snprintf(pbuf, sizeof(pbuf), "CHECK %u/%u", (unsigned)(s_page_idx + 1), (unsigned)s_page_total);
        lv_label_set_text(s_lbl_page, pbuf);
        lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(0xFBBF24), 0);
    } else if (view == VIEW_REPLY) {
        char pbuf[28];
        if (s_ai_busy > 0) {
            snprintf(pbuf, sizeof(pbuf), "AI %s", s_ai_busy == 2 ? "WORK" : "THINK");
            lv_label_set_text(s_lbl_page, pbuf);
            lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(0xA855F7), 0);
        } else {
            const char *spk = s_tts_active ? "SPK" : (s_tts_on ? "RD" : "MUTE");
            snprintf(pbuf, sizeof(pbuf), "AI %u/%u %s", (unsigned)(s_page_idx + 1), (unsigned)s_page_total, spk);
            lv_label_set_text(s_lbl_page, pbuf);
            lv_obj_set_style_text_color(s_lbl_page,
                lv_color_hex(s_tts_active ? 0x10B981 : (s_tts_on ? 0x38BDF8 : 0x94A3B8)), 0);
        }
    } else {
        if (s_ai_busy > 0) {
            lv_label_set_text(s_lbl_page, s_ai_busy == 2 ? "AI WORKING" : "AI THINKING");
            lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(s_ai_busy == 2 ? 0x38BDF8 : 0xA855F7), 0);
        } else {
            lv_label_set_text(s_lbl_page, s_tts_active ? "SPEAKING" : "");
            lv_obj_set_style_text_color(s_lbl_page, lv_color_hex(0x10B981), 0);
        }
    }

    if (soc >= 0 && soc <= 100) {
        char bbuf[16];
        snprintf(bbuf, sizeof(bbuf), "%d%%", soc);
        lv_label_set_text(s_lbl_batt, bbuf);
    }

    if (view == VIEW_SETUP) {
        lv_obj_set_hidden(s_voice_cont, true);
        lv_obj_set_hidden(s_reply_cont, true);
        lv_obj_set_hidden(s_setup_cont, false);
    } else if (view == VIEW_REVIEW || view == VIEW_REPLY) {
        lv_obj_set_hidden(s_setup_cont, true);
        lv_obj_set_hidden(s_voice_cont, true);
        lv_obj_set_hidden(s_reply_cont, false);
        if (view == VIEW_REVIEW) {
            lv_label_set_text(s_lbl_rhint, "OK:Send | DN:Retry | UP:No");
            lv_obj_set_style_text_color(s_lbl_rhint, lv_color_hex(0xFBBF24), 0);
        } else {
            lv_label_set_text(s_lbl_rhint, s_tts_on ? "OK:Reply | Hold DN:Mute" : "OK:Reply | Hold DN:Read");
            lv_obj_set_style_text_color(s_lbl_rhint, lv_color_hex(0x64748B), 0);
        }
        if (s_reply_dirty) {
            s_reply_dirty = false;
            lv_obj_invalidate(s_reply_img);
        }
    } else {
        lv_obj_set_hidden(s_setup_cont, true);
        lv_obj_set_hidden(s_reply_cont, true);
        lv_obj_set_hidden(s_voice_cont, false);

        if (s_user_name[0] != '\0') {
            char tbuf[40];
            snprintf(tbuf, sizeof(tbuf), "SPACELINK v%s @%.12s", FW_VERSION_STR, s_user_name);
            lv_label_set_text(s_lbl_title, tbuf);
            lv_obj_set_style_text_color(s_lbl_title, lv_color_hex(0xE2E8F0), 0);
        } else {
            lv_label_set_text(s_lbl_title, "SPACELINK VOICE v" FW_VERSION_STR);
            lv_obj_set_style_text_color(s_lbl_title, lv_color_hex(0x94A3B8), 0);
        }

        ui_state_t st = s_ota_active ? UI_STATE_OTA : s_ui_state;
        uint32_t accent = 0x38BDF8;
        const char *icon = "MIC";
        const char *state_txt = "READY";
        char state_buf[32] = {0};
        char detail_buf[64];
        snprintf(detail_buf, sizeof(detail_buf), "%s", s_detail_text);
        int bar_val = s_recording ? s_audio_level : 0;
        uint32_t bar_col = 0xEF4444;

        if (st == UI_STATE_OTA) {
            accent = 0x10B981;
            bar_col = 0x10B981;
            icon = "OTA";
            uint32_t tot = s_ota_total > 0 ? s_ota_total : 1;
            int pct = (int)(((uint64_t)s_ota_received * 100ULL) / tot);
            if (pct > 100) pct = 100;
            snprintf(state_buf, sizeof(state_buf), "%d%%", pct);
            snprintf(detail_buf, sizeof(detail_buf), "Updating %lu/%lu KB",
                     (unsigned long)(s_ota_received / 1024), (unsigned long)(tot / 1024));
            state_txt = state_buf;
            bar_val = pct;
        } else if (st == UI_STATE_RECORDING) {
            accent = 0xEF4444;
            icon = "REC";
            double sec = (double)(t - s_rec_start_ms) / 1000.0;
            if (sec < 0) sec = 0;
            snprintf(state_buf, sizeof(state_buf), "%.1fs", sec);
            state_txt = state_buf;
        } else if (st == UI_STATE_TRANSCRIBING) {
            accent = 0xF59E0B;
            icon = "...";
            state_txt = "ASR...";
        } else if (st == UI_STATE_ERROR) {
            accent = 0xEF4444;
            icon = "ERR";
            state_txt = "ERROR";
        } else if (s_ai_busy > 0) {
            // Live animated AI Thinking / Working state!
            static const char *AI_ICONS[3] = {"AI.", "AI..", "AI..."};
            int phase = (int)((t / 450) % 3);
            int sec = (int)((t - s_ai_since_ms) / 1000);
            if (sec < 0) sec = 0;
            accent = (s_ai_busy == 2) ? 0x38BDF8 : 0xA855F7;
            bar_col = accent;
            icon = AI_ICONS[phase];
            snprintf(state_buf, sizeof(state_buf), "%s %ds", s_ai_busy == 2 ? "WORK" : "THINK", sec);
            state_txt = state_buf;
            snprintf(detail_buf, sizeof(detail_buf), "%s", s_ai_detail);
            // Smooth animated progress pulse so user sees live activity at a glance
            bar_val = (int)((t / 25) % 100);
        } else if (st == UI_STATE_DONE) {
            accent = 0x10B981;
            icon = "OK";
            state_txt = "DONE";
        }

        lv_obj_set_style_border_color(s_ring, lv_color_hex(accent), 0);
        lv_obj_set_style_text_color(s_lbl_icon, lv_color_hex(accent), 0);
        lv_label_set_text(s_lbl_icon, icon);
        if (state_txt) lv_label_set_text(s_lbl_state, state_txt);
        lv_label_set_text(s_lbl_detail, detail_buf);
        lv_obj_set_style_bg_color(s_bar_level, lv_color_hex(bar_col), LV_PART_INDICATOR);
        lv_bar_set_value(s_bar_level, bar_val, LV_ANIM_OFF);

        if (s_send_mode == MODE_REVIEW) {
            lv_label_set_text(s_lbl_mode, "REVIEW");
            lv_obj_set_style_text_color(s_lbl_mode, lv_color_hex(0xFBBF24), 0);
            lv_obj_set_style_border_color(s_pill_mode, lv_color_hex(0xF59E0B), 0);
        } else if (s_send_mode == MODE_INSTANT) {
            lv_label_set_text(s_lbl_mode, "INSTANT");
            lv_obj_set_style_text_color(s_lbl_mode, lv_color_hex(0x10B981), 0);
            lv_obj_set_style_border_color(s_pill_mode, lv_color_hex(0x10B981), 0);
        } else if (s_send_mode == MODE_BG_AI) {
            lv_label_set_text(s_lbl_mode, "AI BG");
            lv_obj_set_style_text_color(s_lbl_mode, lv_color_hex(0xC084FC), 0);
            lv_obj_set_style_border_color(s_pill_mode, lv_color_hex(0xA855F7), 0);
        } else {
            lv_label_set_text(s_lbl_mode, "DIRECT");
            lv_obj_set_style_text_color(s_lbl_mode, lv_color_hex(0x94A3B8), 0);
            lv_obj_set_style_border_color(s_pill_mode, lv_color_hex(0x334155), 0);
        }

        static const char *GAIN_NAMES[3] = {"LOW", "MID", "HI"};
        char cbuf[24];
        snprintf(cbuf, sizeof(cbuf), "%s | %s", GAIN_NAMES[s_gain_level % 3], s_tts_on ? "READ" : "MUTE");
        lv_label_set_text(s_lbl_cfg, cbuf);
        lv_obj_set_style_text_color(s_lbl_cfg, lv_color_hex(s_tts_on ? 0x10B981 : 0x94A3B8), 0);
        lv_obj_set_style_border_color(s_pill_cfg, lv_color_hex(s_tts_on ? 0x10B981 : 0x334155), 0);
    }

    bsp_lvgl_unlock();
}

static void request_page(uint8_t is_review, uint8_t target_page) {
    uint8_t p[2] = {target_page, is_review};
    transport_send_packet(PKT_PAGE_REQ, p, sizeof(p), false, false);
}

static void send_confirm(uint8_t action) {
    transport_send_packet(PKT_CONFIRM, &action, 1, false, false);
}

static void stop_tts_and_notify_host(void) {
    tts_reset();
    if (s_wifi_got_ip && !s_recording) esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
    transport_send_packet(PKT_TTS_STOP, NULL, 0, false, false);
}

static void toggle_tts_switch(bool replay_if_on) {
    s_tts_on = !s_tts_on;
    nvs_save_prefs();
    if (!s_tts_on) {
        stop_tts_and_notify_host();
        send_heartbeat_now();
        set_ui_state(UI_STATE_READY, "Speaker: MUTE", 1500);
    } else {
        send_heartbeat_now();
        set_ui_state(UI_STATE_READY, "Read Aloud: ON", 1500);
        if (replay_if_on && s_has_reply) {
            transport_send_packet(PKT_TTS_REPLAY, NULL, 0, false, false);
        } else {
            s_tone_req = TONE_START;
        }
    }
}

void app_main(void) {
    esp_err_t nvs_err = nvs_flash_init();
    if (nvs_err == ESP_ERR_NVS_NO_FREE_PAGES || nvs_err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        nvs_err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(nvs_err);
    nvs_load_all();

    s_btn_q = xQueueCreate(24, sizeof(btn_msg_t));
    s_usb_tx_mtx = xSemaphoreCreateMutex();
    s_tcp_mtx = xSemaphoreCreateMutex();
    s_audio_mtx = xSemaphoreCreateMutex();
    s_reply_mtx = xSemaphoreCreateMutex();
    s_last_activity_ms = now_ms();

    ESP_ERROR_CHECK(bsp_display_init());
    bsp_lvgl_init();
    bsp_display_backlight(BACKLIGHT_ACTIVE_PCT);
    build_ui();

    (void)bsp_battery_init();
    ESP_ERROR_CHECK(bsp_audio_init());
    ESP_ERROR_CHECK(bsp_audio_set_format(SAMPLE_RATE_HZ, 16, 1));
    bsp_audio_set_volume(82);

    wifi_init_sta();

    usb_serial_jtag_driver_config_t usb_cfg = {
        .tx_buffer_size = 8192,
        .rx_buffer_size = 4096,
    };
    ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb_cfg));
    esp_log_level_set("*", ESP_LOG_NONE);

    ESP_ERROR_CHECK(bsp_button_init(on_button, NULL));

    xTaskCreate(audio_task, "voice_audio", 4096, NULL, 7, NULL);
    xTaskCreate(audio_tx_task, "voice_audio_tx", 3584, NULL, 6, NULL);
    xTaskCreate(usb_rx_task, "voice_usb_rx", 4096, NULL, 5, NULL);
    xTaskCreate(wifi_link_task, "voice_wifi", 6656, NULL, 5, NULL);

    btn_msg_t msg;
    for (;;) {
        // Delayed reboot after OTA commit so TCP/USB ACK flushes cleanly
        if (s_ota_reboot_at_ms > 0 && now_ms() >= s_ota_reboot_at_ms) {
            esp_restart();
        }
        // Confirm newly booted OTA image valid after 6s stable uptime (anti-brick rollback)
        if (!s_ota_confirmed && now_ms() >= 6000) {
            s_ota_confirmed = true;
            const esp_partition_t *running = esp_ota_get_running_partition();
            esp_ota_img_states_t st = ESP_OTA_IMG_UNDEFINED;
            if (running && esp_ota_get_state_partition(running, &st) == ESP_OK && st == ESP_OTA_IMG_PENDING_VERIFY) {
                esp_ota_mark_app_valid_cancel_rollback();
            }
        }

        while (xQueueReceive(s_btn_q, &msg, 0) == pdTRUE) {
            if (s_ota_active) continue; // Ignore button clicks while writing OTA flash
            wake_screen();
            screen_view_t view = s_recording ? VIEW_VOICE : s_view;

            if (view == VIEW_SETUP) {
                if (msg.ev == BSP_BTN_RELEASE) {
                    s_portal_req_stop = true;
                    s_view = VIEW_VOICE;
                    set_ui_state(UI_STATE_READY, "Wi-Fi setup closed", 1500);
                }
                continue;
            }

            if (view == VIEW_REVIEW) {
                if (msg.btn == BSP_BTN_OK) {
                    if (msg.ev == BSP_BTN_PRESS) {
                        s_ok_long_handled = false;
                    } else if (msg.ev == BSP_BTN_LONG) {
                        s_ok_long_handled = true;
                        send_confirm(0);
                        s_view = VIEW_VOICE;
                        s_handsfree = false;
                        s_recording = true;
                    } else if (msg.ev == BSP_BTN_RELEASE && !s_ok_long_handled) {
                        send_confirm(1);
                        s_view = VIEW_VOICE;
                        set_ui_state(UI_STATE_READY, "Sending...", 2000);
                    }
                } else if (msg.btn == BSP_BTN_UP && msg.ev == BSP_BTN_RELEASE) {
                    send_confirm(0);
                    s_view = VIEW_VOICE;
                    set_ui_state(UI_STATE_READY, "Draft canceled", 1500);
                } else if (msg.btn == BSP_BTN_DOWN && msg.ev == BSP_BTN_RELEASE) {
                    if (s_page_total > 1) {
                        uint8_t next = (uint8_t)((s_page_idx + 1) % s_page_total);
                        request_page(1, next);
                    } else {
                        send_confirm(0);
                        s_view = VIEW_VOICE;
                        s_handsfree = true;
                        s_recording = true;
                    }
                }
                continue;
            }

            if (msg.btn == BSP_BTN_OK) {
                if (msg.ev == BSP_BTN_PRESS) {
                    if (s_tts_active) stop_tts_and_notify_host();
                    if (s_handsfree && s_recording) {
                        s_recording = false;
                        s_handsfree = false;
                    } else if (!s_recording) {
                        s_view = VIEW_VOICE;
                        s_handsfree = false;
                        s_recording = true;
                    }
                } else if (msg.ev == BSP_BTN_RELEASE) {
                    if (s_recording && !s_handsfree) {
                        s_recording = false;
                    }
                }
            } else if (view == VIEW_REPLY) {
                if (msg.btn == BSP_BTN_UP) {
                    if (msg.ev == BSP_BTN_PRESS) s_up_long_handled = false;
                    else if (msg.ev == BSP_BTN_LONG) {
                        s_up_long_handled = true;
                        s_view = VIEW_VOICE;
                    } else if (msg.ev == BSP_BTN_RELEASE && !s_up_long_handled) {
                        if (s_page_idx > 0) request_page(0, (uint8_t)(s_page_idx - 1));
                        else toggle_tts_switch(true);
                    }
                } else if (msg.btn == BSP_BTN_DOWN) {
                    if (msg.ev == BSP_BTN_PRESS) s_down_long_handled = false;
                    else if (msg.ev == BSP_BTN_LONG) {
                        s_down_long_handled = true;
                        toggle_tts_switch(true);
                    } else if (msg.ev == BSP_BTN_RELEASE && !s_down_long_handled) {
                        if (s_page_idx + 1 < s_page_total) request_page(0, (uint8_t)(s_page_idx + 1));
                    }
                }
            } else {
                if (msg.btn == BSP_BTN_DOWN) {
                    if (msg.ev == BSP_BTN_PRESS) {
                        s_down_long_handled = false;
                        if (s_recording && s_handsfree) {
                            s_recording = false;
                            s_handsfree = false;
                            s_down_long_handled = true;
                        }
                    } else if (msg.ev == BSP_BTN_DOUBLE && !s_recording) {
                        s_down_long_handled = true;
                        if (s_tts_active) stop_tts_and_notify_host();
                        s_portal_req_start = true;
                    } else if (msg.ev == BSP_BTN_LONG && !s_recording) {
                        s_down_long_handled = true;
                        if (s_via_vps && s_tcp_sock >= 0) {
                            // Switch target computer on VPS Multi-Host Router (MAC <-> LNX <-> WIN)
                            uint8_t next = 1;
                            s_ai_busy = 0;
                            tts_reset();
                            transport_send_packet(PKT_TARGET_NEXT, &next, 1, false, true);
                            set_ui_state(UI_STATE_READY, "Switching PC...", 2500);
                        } else {
                            s_gain_level = (uint8_t)((s_gain_level + 1) % 3);
                            nvs_save_prefs();
                            static const char *GN[3] = {"Mic gain: LOW", "Mic gain: MID", "Mic gain: HIGH"};
                            set_ui_state(UI_STATE_READY, GN[s_gain_level], 1500);
                        }
                    } else if (msg.ev == BSP_BTN_CLICK && !s_down_long_handled) {
                        if (s_tts_active) stop_tts_and_notify_host();
                        if (!s_recording) {
                            s_handsfree = true;
                            s_recording = true;
                        }
                    }
                } else if (msg.btn == BSP_BTN_UP) {
                    if (msg.ev == BSP_BTN_PRESS) {
                        s_up_long_handled = false;
                    } else if (msg.ev == BSP_BTN_DOUBLE && !s_recording && s_has_reply) {
                        request_page(0, 0);
                        s_view = VIEW_REPLY;
                    } else if (msg.ev == BSP_BTN_LONG && !s_recording) {
                        s_up_long_handled = true;
                        s_send_mode = (uint8_t)((s_send_mode + 1) % 4);
                        nvs_save_prefs();
                        static const char *MN[4] = {"Mode: Review first", "Mode: Direct paste", "Mode: Instant send", "Mode: Background AI"};
                        set_ui_state(UI_STATE_READY, MN[s_send_mode], 1500);
                    } else if (msg.ev == BSP_BTN_RELEASE && !s_up_long_handled) {
                        if (s_recording) {
                            s_cancel_req = true;
                        } else if (s_ai_busy > 0) {
                            s_ai_busy = 0;
                            set_ui_state(UI_STATE_READY, "Ready", 1200);
                        } else {
                            toggle_tts_switch(false);
                        }
                    }
                }
            }
        }
        refresh_ui();
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
