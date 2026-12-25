#pragma once

#include <stdbool.h>
#include <stdint.h>

typedef struct {
    bool is_eap;
    int slot;          // For PSK: 0 (Home), 1 (Alt), -1 (Auto)
    char ssid[33];
    char identity[96];
    char pass[65];
    uint8_t eap_method; // 0=TTLS+MSCHAPv2, 1=PEAP, 2=TTLS+PAP
} wifi_portal_result_t;

typedef void (*wifi_portal_save_cb_t)(const wifi_portal_result_t *res);

// Start "Spacelink-Setup" SoftAP + DNS captive portal + HTTP config page.
// Returns true on success.
bool wifi_portal_start(wifi_portal_save_cb_t on_save);

// Stop HTTP + DNS + SoftAP and return Wi-Fi to STA mode.
void wifi_portal_stop(void);

// True while portal is running.
bool wifi_portal_is_active(void);

// True once user submitted credentials and HTTP response has had time to flush.
bool wifi_portal_should_finish(void);

// Seconds remaining before auto-timeout (180s max).
int wifi_portal_remaining_sec(void);
