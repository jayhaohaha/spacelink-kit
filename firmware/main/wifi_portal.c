#include "wifi_portal.h"

#include <ctype.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_http_server.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"

#define PORTAL_SSID        "Spacelink-Setup"
#define PORTAL_TIMEOUT_MS  180000

static esp_netif_t *s_ap_netif = NULL;
static httpd_handle_t s_httpd = NULL;
static TaskHandle_t s_dns_task = NULL;
static volatile bool s_portal_active = false;
static volatile bool s_dns_run = false;
static volatile int64_t s_portal_start_ms = 0;
static volatile int64_t s_finish_at_ms = 0;
static wifi_portal_save_cb_t s_save_cb = NULL;

static int64_t p_now_ms(void) {
    return esp_timer_get_time() / 1000;
}

// Mobile-friendly Chinese+English Captive Portal UI stored in Flash (.rodata, 0 DRAM)
static const char PORTAL_HTML[] =
"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
"<meta name='viewport' content='width=device-width,initial-scale=1,maximum-scale=1'>"
"<title>Spacelink Wi-Fi 配网</title>"
"<style>"
"*{box-sizing:border-box}body{margin:0;padding:16px;background:#0b1220;color:#f8fafc;"
"font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Helvetica Neue',sans-serif}"
".card{max-width:420px;margin:0 auto;background:#111c33;border:1px solid #1e293b;"
"border-radius:16px;padding:18px;box-shadow:0 10px 30px rgba(0,0,0,.35)}"
"h1{margin:0 0 4px;font-size:20px;color:#38bdf8}p.sub{margin:0 0 14px;font-size:13px;color:#94a3b8}"
".tabs{display:flex;gap:8px;margin-bottom:14px}"
".tab{flex:1;padding:9px;border:1px solid #334155;border-radius:10px;background:#0f172a;"
"color:#94a3b8;font-size:14px;font-weight:600;cursor:pointer}"
".tab.on{background:#0284c7;border-color:#38bdf8;color:#fff}"
".box{background:#0f172a;border:1px solid #1e293b;border-radius:12px;padding:10px;margin-bottom:14px}"
".row{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}"
".row span{font-size:13px;color:#cbd5e1;font-weight:600}"
".btn-sm{background:#1e293b;color:#38bdf8;border:1px solid #334155;border-radius:8px;"
"padding:5px 10px;font-size:12px;cursor:pointer}"
".list{max-height:175px;overflow-y:auto;display:flex;flex-direction:column;gap:6px}"
".ap{display:flex;justify-content:space-between;align-items:center;padding:9px 10px;"
"border-radius:9px;background:#16243d;cursor:pointer;border:1px solid transparent;font-size:14px}"
".ap:active,.ap:hover{border-color:#38bdf8}.ap small{color:#94a3b8;font-size:12px}"
"label{display:block;font-size:13px;color:#cbd5e1;margin:10px 0 5px}"
"input,select{width:100%;padding:11px 12px;border-radius:10px;border:1px solid #334155;"
"background:#0f172a;color:#f8fafc;font-size:15px;outline:none}"
"input:focus,select:focus{border-color:#38bdf8}"
".save{width:100%;margin-top:16px;padding:13px;border:0;border-radius:12px;background:#10b981;"
"color:#052e16;font-size:16px;font-weight:700;cursor:pointer}"
".save:active{opacity:.88}.tip{margin-top:12px;font-size:12px;color:#64748b;text-align:center}"
".hide{display:none}"
"</style></head><body><div class='card'>"
"<h1>Spacelink Wi-Fi 配网</h1>"
"<p class='sub'>选择或输入 2.4 GHz Wi-Fi，保存后卡片会自动连接</p>"
"<div class='tabs'>"
"<button type='button' id='t0' class='tab on' onclick='setMode(0)'>家里 / 热点 Wi-Fi</button>"
"<button type='button' id='t1' class='tab' onclick='setMode(1)'>校园网 802.1X</button>"
"</div>"
"<div class='box'><div class='row'><span>附近 2.4 GHz Wi-Fi</span>"
"<button type='button' class='btn-sm' onclick='scan()'>刷新列表</button></div>"
"<div id='aps' class='list'><div style='color:#64748b;font-size:13px;padding:6px'>正在扫描周围 Wi-Fi...</div></div></div>"
"<form method='POST' action='/save'>"
"<input type='hidden' id='mode' name='mode' value='psk'>"
"<label>Wi-Fi 名称 (SSID)</label>"
"<input id='ssid' name='ssid' required maxlength='32' placeholder='点上面列表或手动输入'>"
"<div id='eapBox' class='hide'>"
"<label>校园网账号 (Identity)</label>"
"<input id='id' name='id' maxlength='95' placeholder='例如 user@school.edu'>"
"<label>认证方式</label>"
"<select name='method'>"
"<option value='0'>EAP-TTLS + MSCHAPv2 (eduroam 推荐)</option>"
"<option value='1'>PEAP + MSCHAPv2</option>"
"<option value='2'>EAP-TTLS + PAP</option>"
"</select></div>"
"<label>Wi-Fi 密码（无密码留空）</label>"
"<input id='pass' name='pass' type='password' maxlength='64' placeholder='输入 Wi-Fi 密码'>"
"<div id='slotBox'><label>保存位置</label>"
"<select name='slot'>"
"<option value='0'>家里主 Wi-Fi（替换旧主 Wi-Fi）</option>"
"<option value='1'>备用 Wi-Fi / 手机热点</option>"
"</select></div>"
"<button class='save' type='submit'>保存并立即连接</button>"
"</form>"
"<p class='tip'>提示：ESP32-C3 仅支持 2.4 GHz 频段；保存后本热点会自动关闭。</p>"
"</div><script>"
"function setMode(m){"
"document.getElementById('mode').value=m?'eap':'psk';"
"document.getElementById('t0').className='tab'+(m?'':' on');"
"document.getElementById('t1').className='tab'+(m?' on':'');"
"document.getElementById('eapBox').className=m?'':'hide';"
"document.getElementById('slotBox').className=m?'hide':'';}"
"function pick(s,e){document.getElementById('ssid').value=s;setMode(e?1:0);"
"document.getElementById(e?'id':'pass').focus();}"
"function scan(){var box=document.getElementById('aps');"
"box.innerHTML='<div style=\"color:#64748b;font-size:13px;padding:6px\">正在扫描...</div>';"
"fetch('/scan').then(r=>r.json()).then(a=>{"
"if(!a.length){box.innerHTML='<div style=\"color:#94a3b8;font-size:13px;padding:6px\">未扫到热点，请手动输入名称</div>';return;}"
"box.innerHTML='';a.forEach(x=>{var d=document.createElement('div');d.className='ap';"
"var tag=x.e?'802.1X':(x.o?'开放':'WPA');d.innerHTML='<span></span><small>'+tag+' '+x.r+'dBm</small>';"
"d.firstChild.textContent=x.s;d.onclick=function(){pick(x.s,x.e);};box.appendChild(d);});"
"}).catch(()=>{box.innerHTML='<div style=\"color:#f87171;font-size:13px;padding:6px\">扫描失败，可手动输入名称</div>';});}"
"scan();"
"</script></body></html>";

static const char SAVED_HTML_FMT[] =
"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
"<meta name='viewport' content='width=device-width,initial-scale=1'>"
"<title>配网已保存</title>"
"<style>body{margin:0;padding:24px;background:#0b1220;color:#f8fafc;text-align:center;"
"font-family:-apple-system,sans-serif}.c{max-width:380px;margin:40px auto;background:#111c33;"
"border:1px solid #10b981;border-radius:16px;padding:24px}h2{color:#10b981;margin:0 0 10px}"
"p{color:#cbd5e1;font-size:15px;line-height:1.6}</style></head><body><div class='c'>"
"<h2>已保存 Wi-Fi！</h2>"
"<p>网络：<b>%s</b></p>"
"<p>卡片正在关闭配网热点并自动连接新 Wi-Fi，请切回原 Wi-Fi 并关闭此页面。</p>"
"</div></body></html>";

// Minimal UDP DNS server: answers every A-record query with 192.168.4.1
static void dns_server_task(void *arg) {
    (void)arg;
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock < 0) {
        s_dns_task = NULL;
        vTaskDelete(NULL);
        return;
    }
    int reuse = 1;
    setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    struct timeval tv = {.tv_sec = 0, .tv_usec = 250000};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(53);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(sock, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(sock);
        s_dns_task = NULL;
        vTaskDelete(NULL);
        return;
    }

    uint8_t buf[300];
    while (s_dns_run) {
        struct sockaddr_in src = {0};
        socklen_t slen = sizeof(src);
        int n = recvfrom(sock, buf, sizeof(buf) - 16, 0, (struct sockaddr *)&src, &slen);
        if (n < 12) continue;

        // Only respond to standard queries (QR=0) with at least 1 question
        if ((buf[2] & 0x80) != 0) continue;
        uint16_t qd = (uint16_t)((buf[4] << 8) | buf[5]);
        if (qd < 1) continue;

        // Walk QNAME to find end of first question
        int pos = 12;
        while (pos < n && buf[pos] != 0) {
            int lbl = buf[pos];
            if (lbl > 63 || pos + 1 + lbl >= n) {
                pos = -1;
                break;
            }
            pos += 1 + lbl;
        }
        if (pos < 0 || pos + 5 > n) continue;
        int q_end = pos + 5; // null terminator + QTYPE(2) + QCLASS(2)
        if (q_end + 16 > (int)sizeof(buf)) continue;

        // Build DNS response pointing everything to 192.168.4.1
        buf[2] = 0x84; // QR=1, AA=1
        buf[3] = 0x00; // RCODE=0
        buf[4] = 0x00; buf[5] = 0x01; // QDCOUNT=1
        buf[6] = 0x00; buf[7] = 0x01; // ANCOUNT=1
        buf[8] = 0x00; buf[9] = 0x00; // NSCOUNT=0
        buf[10] = 0x00; buf[11] = 0x00; // ARCOUNT=0

        uint8_t ans[16] = {
            0xC0, 0x0C,             // Name pointer to offset 12
            0x00, 0x01,             // TYPE A
            0x00, 0x01,             // CLASS IN
            0x00, 0x00, 0x00, 0x3C, // TTL 60s
            0x00, 0x04,             // RDLENGTH 4
            192, 168, 4, 1          // 192.168.4.1
        };
        memcpy(buf + q_end, ans, sizeof(ans));
        sendto(sock, buf, (size_t)(q_end + 16), 0, (struct sockaddr *)&src, slen);
    }

    close(sock);
    s_dns_task = NULL;
    vTaskDelete(NULL);
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static void url_decode(const char *src, size_t slen, char *dst, size_t dsz) {
    size_t j = 0;
    for (size_t i = 0; i < slen && j + 1 < dsz; i++) {
        if (src[i] == '+') {
            dst[j++] = ' ';
        } else if (src[i] == '%' && i + 2 < slen) {
            int h1 = hex_val(src[i + 1]);
            int h2 = hex_val(src[i + 2]);
            if (h1 >= 0 && h2 >= 0) {
                dst[j++] = (char)((h1 << 4) | h2);
                i += 2;
            } else {
                dst[j++] = src[i];
            }
        } else {
            dst[j++] = src[i];
        }
    }
    dst[j] = '\0';
}

static bool form_get_field(const char *body, const char *key, char *out, size_t out_sz) {
    out[0] = '\0';
    size_t klen = strlen(key);
    const char *p = body;
    while (*p) {
        const char *amp = strchr(p, '&');
        size_t pair_len = amp ? (size_t)(amp - p) : strlen(p);
        const char *eq = memchr(p, '=', pair_len);
        if (eq && (size_t)(eq - p) == klen && memcmp(p, key, klen) == 0) {
            url_decode(eq + 1, pair_len - klen - 1, out, out_sz);
            return true;
        }
        if (!amp) break;
        p = amp + 1;
    }
    return false;
}

static void html_escape(const char *src, char *dst, size_t dsz) {
    size_t j = 0;
    for (size_t i = 0; src[i] && j + 6 < dsz; i++) {
        char c = src[i];
        if (c == '&') { memcpy(dst + j, "&amp;", 5); j += 5; }
        else if (c == '<') { memcpy(dst + j, "&lt;", 4); j += 4; }
        else if (c == '>') { memcpy(dst + j, "&gt;", 4); j += 4; }
        else if (c == '"') { memcpy(dst + j, "&quot;", 6); j += 6; }
        else dst[j++] = c;
    }
    dst[j] = '\0';
}

static esp_err_t handle_root(httpd_req_t *req) {
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, PORTAL_HTML, HTTPD_RESP_USE_STRLEN);
}

static esp_err_t handle_scan(httpd_req_t *req) {
    wifi_scan_config_t sc = {0};
    sc.show_hidden = false;
    sc.scan_type = WIFI_SCAN_TYPE_ACTIVE;
    sc.scan_time.active.min = 50;
    sc.scan_time.active.max = 110;

    char *json = malloc(1600);
    if (!json) {
        httpd_resp_send_500(req);
        return ESP_FAIL;
    }
    size_t pos = 0;
    json[pos++] = '[';

    if (esp_wifi_scan_start(&sc, true) == ESP_OK) {
        uint16_t max_aps = 16;
        wifi_ap_record_t *recs = calloc(max_aps, sizeof(wifi_ap_record_t));
        if (recs) {
            uint16_t n = max_aps;
            if (esp_wifi_scan_get_ap_records(&n, recs) == ESP_OK) {
                bool first = true;
                for (uint16_t i = 0; i < n && pos + 96 < 1600; i++) {
                    const char *ss = (const char *)recs[i].ssid;
                    if (!ss[0] || strcmp(ss, PORTAL_SSID) == 0) continue;
                    // Deduplicate SSID (scan records are already sorted strongest RSSI first)
                    bool dup = false;
                    for (uint16_t k = 0; k < i; k++) {
                        if (strcmp((const char *)recs[k].ssid, ss) == 0) {
                            dup = true;
                            break;
                        }
                    }
                    if (dup) continue;

                    char esc[72];
                    size_t ei = 0;
                    for (size_t c = 0; ss[c] && ei + 2 < sizeof(esc); c++) {
                        unsigned char ch = (unsigned char)ss[c];
                        if (ch == '"' || ch == '\\') {
                            esc[ei++] = '\\';
                            esc[ei++] = (char)ch;
                        } else if (ch >= 0x20) {
                            esc[ei++] = (char)ch;
                        }
                    }
                    esc[ei] = '\0';

                    int is_eap = (recs[i].authmode == WIFI_AUTH_WPA2_ENTERPRISE ||
                                  recs[i].authmode == WIFI_AUTH_WPA3_ENT_192) ? 1 : 0;
                    int is_open = (recs[i].authmode == WIFI_AUTH_OPEN) ? 1 : 0;
                    pos += (size_t)snprintf(json + pos, 1600 - pos, "%s{\"s\":\"%s\",\"r\":%d,\"e\":%d,\"o\":%d}",
                                            first ? "" : ",", esc, (int)recs[i].rssi, is_eap, is_open);
                    first = false;
                }
            }
            free(recs);
        } else {
            esp_wifi_clear_ap_list();
        }
    }
    json[pos++] = ']';
    json[pos] = '\0';

    httpd_resp_set_type(req, "application/json; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    esp_err_t err = httpd_resp_send(req, json, pos);
    free(json);
    return err;
}

static esp_err_t handle_save(httpd_req_t *req) {
    if (req->content_len <= 0 || req->content_len > 512) {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Bad body");
        return ESP_FAIL;
    }
    char body[520];
    int got = 0;
    while (got < req->content_len) {
        int r = httpd_req_recv(req, body + got, req->content_len - got);
        if (r <= 0) {
            if (r == HTTPD_SOCK_ERR_TIMEOUT) continue;
            return ESP_FAIL;
        }
        got += r;
    }
    body[got] = '\0';

    wifi_portal_result_t res;
    memset(&res, 0, sizeof(res));
    char mode[16], slot_s[8], meth_s[8];
    form_get_field(body, "mode", mode, sizeof(mode));
    form_get_field(body, "ssid", res.ssid, sizeof(res.ssid));
    form_get_field(body, "pass", res.pass, sizeof(res.pass));
    form_get_field(body, "id", res.identity, sizeof(res.identity));
    form_get_field(body, "slot", slot_s, sizeof(slot_s));
    form_get_field(body, "method", meth_s, sizeof(meth_s));

    if (res.ssid[0] == '\0') {
        httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "SSID required");
        return ESP_FAIL;
    }

    res.is_eap = (strcmp(mode, "eap") == 0);
    if (res.is_eap) {
        if (res.identity[0] == '\0' || res.pass[0] == '\0') {
            httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, "Identity and password required");
            return ESP_FAIL;
        }
        int m = atoi(meth_s);
        res.eap_method = (m >= 0 && m <= 2) ? (uint8_t)m : 0;
    } else {
        int sl = atoi(slot_s);
        res.slot = (sl >= 0 && sl <= 2) ? sl : 0;
    }

    if (s_save_cb) {
        s_save_cb(&res);
    }

    char esc_ssid[96];
    html_escape(res.ssid, esc_ssid, sizeof(esc_ssid));
    char resp[832];
    snprintf(resp, sizeof(resp), SAVED_HTML_FMT, esc_ssid);
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_set_hdr(req, "Connection", "close");
    httpd_resp_send(req, resp, HTTPD_RESP_USE_STRLEN);

    // Give iPhone ~1.3s to receive the confirmation page before shutting down SoftAP
    s_finish_at_ms = p_now_ms() + 1300;
    return ESP_OK;
}

static esp_err_t handle_captive_redirect(httpd_req_t *req, httpd_err_code_t err) {
    (void)err;
    httpd_resp_set_status(req, "302 Found");
    httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
    httpd_resp_send(req, "Redirecting to Spacelink Setup...", HTTPD_RESP_USE_STRLEN);
    return ESP_OK;
}

bool wifi_portal_start(wifi_portal_save_cb_t on_save) {
    if (s_portal_active) return true;
    s_save_cb = on_save;
    s_finish_at_ms = 0;

    if (!s_ap_netif) {
        s_ap_netif = esp_netif_create_default_wifi_ap();
        if (!s_ap_netif) return false;
    }

    esp_wifi_disconnect();
    esp_wifi_set_ps(WIFI_PS_NONE);

    wifi_config_t ap_cfg = {0};
    snprintf((char *)ap_cfg.ap.ssid, sizeof(ap_cfg.ap.ssid), "%s", PORTAL_SSID);
    ap_cfg.ap.ssid_len = (uint8_t)strlen(PORTAL_SSID);
    ap_cfg.ap.channel = 1;
    ap_cfg.ap.max_connection = 4;
    ap_cfg.ap.authmode = WIFI_AUTH_OPEN;

    if (esp_wifi_set_mode(WIFI_MODE_APSTA) != ESP_OK) return false;
    if (esp_wifi_set_config(WIFI_IF_AP, &ap_cfg) != ESP_OK) {
        esp_wifi_set_mode(WIFI_MODE_STA);
        return false;
    }

    httpd_config_t hcfg = HTTPD_DEFAULT_CONFIG();
    hcfg.stack_size = 5120;
    hcfg.max_uri_handlers = 6;
    hcfg.lru_purge_enable = true;
    hcfg.recv_wait_timeout = 5;
    hcfg.send_wait_timeout = 5;
    if (httpd_start(&s_httpd, &hcfg) != ESP_OK) {
        esp_wifi_set_mode(WIFI_MODE_STA);
        return false;
    }

    static const httpd_uri_t u_root = {.uri = "/", .method = HTTP_GET, .handler = handle_root};
    static const httpd_uri_t u_scan = {.uri = "/scan", .method = HTTP_GET, .handler = handle_scan};
    static const httpd_uri_t u_save = {.uri = "/save", .method = HTTP_POST, .handler = handle_save};
    httpd_register_uri_handler(s_httpd, &u_root);
    httpd_register_uri_handler(s_httpd, &u_scan);
    httpd_register_uri_handler(s_httpd, &u_save);
    httpd_register_err_handler(s_httpd, HTTPD_404_NOT_FOUND, handle_captive_redirect);

    s_dns_run = true;
    xTaskCreate(dns_server_task, "slv_dns", 2560, NULL, 3, &s_dns_task);

    s_portal_start_ms = p_now_ms();
    s_portal_active = true;
    return true;
}

void wifi_portal_stop(void) {
    if (!s_portal_active) return;
    s_portal_active = false;
    s_finish_at_ms = 0;

    s_dns_run = false;
    for (int i = 0; i < 15 && s_dns_task != NULL; i++) {
        vTaskDelay(pdMS_TO_TICKS(40));
    }

    if (s_httpd) {
        httpd_stop(s_httpd);
        s_httpd = NULL;
    }

    esp_wifi_set_mode(WIFI_MODE_STA);
    esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
}

bool wifi_portal_is_active(void) {
    return s_portal_active;
}

bool wifi_portal_should_finish(void) {
    if (!s_portal_active) return false;
    int64_t now = p_now_ms();
    if (s_finish_at_ms > 0 && now >= s_finish_at_ms) return true;
    if ((now - s_portal_start_ms) >= PORTAL_TIMEOUT_MS) return true;
    return false;
}

int wifi_portal_remaining_sec(void) {
    if (!s_portal_active) return 0;
    int64_t rem = PORTAL_TIMEOUT_MS - (p_now_ms() - s_portal_start_ms);
    return (rem > 0) ? (int)(rem / 1000) : 0;
}
