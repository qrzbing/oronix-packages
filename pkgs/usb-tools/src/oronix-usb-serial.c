/*
 * oronix-usb-serial - Standalone zero-dependency Linux userspace USB-to-Serial
 * bridge for Oronix UsbBridge (RFC 2217 TCP server & Linux PTY bridge).
 *
 * Pure C11 + Linux kernel <linux/usbdevice_fs.h> + POSIX threads.
 * Supports:
 *   - CDC-ACM (ESP32-S3/C3/C6, RP2040, Arduino Uno R4/Leonardo, STM32 VCP,
 *              WCH CH9102/CH343 in CDC mode)
 *   - WCH CH340 / CH341 / CH9102 / CH343 (fallback)
 *   - Silicon Labs CP210x (CP2102/CP2104/CP2105/CP2108)
 *   - FTDI FT232R / FT232H / FT2232 / FT4232 / FT-X (with 2B status stripping)
 *   - Prolific PL2303 / PL2303HX / PL2303G (HXN)
 *
 * Input modes:
 *   - /dev/bus/usb/BBB/DDD (direct open via janux vusb or host usbfs)
 *   - --fd <N> or $ORONIX_USB_FD (launched via `oronix-usb -e`)
 *
 * Output modes:
 *   - --rfc2217 [host:]port  (default bind 127.0.0.1; rejects non-loopback
 *                             unless --allow-non-loopback is set)
 *   - --pty [symlink_path]   (allocates raw Linux PTY, optional symlink)
 */
#define _XOPEN_SOURCE 700
#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/usbdevice_fs.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#define ORONIX_USB_SERIAL_VERSION "1.0.0"

#define USB_DESC_DEVICE          0x01U
#define USB_DESC_CONFIG          0x02U
#define USB_DESC_INTERFACE       0x04U
#define USB_DESC_ENDPOINT        0x05U
#define USB_DESC_CS_INTERFACE    0x24U

#define USB_CLASS_COMM           0x02U
#define USB_SUBCLASS_ACM         0x02U
#define USB_CLASS_CDC_DATA       0x0AU

#define USB_MAX_DESC_BYTES       16384U
#define USB_MAX_INTERFACES       32U
#define USB_CTRL_TIMEOUT_MS      2000U
#define USB_BULK_IN_TIMEOUT_MS   50U
#define USB_BULK_OUT_TIMEOUT_MS  2000U
#define USB_BULK_BUF_SIZE        4096U

/* Telnet / RFC 2217 constants */
#define TELNET_IAC               0xFFU
#define TELNET_DONT              0xFEU
#define TELNET_DO                0xFDU
#define TELNET_WONT              0xFCU
#define TELNET_WILL              0xFBU
#define TELNET_SB                0xFAU
#define TELNET_SE                0xF0U

#define TELNET_OPT_BINARY        0U
#define TELNET_OPT_SGA           3U
#define TELNET_OPT_COM_PORT      44U

#define RFC2217_SIGNATURE        0U
#define RFC2217_SET_BAUDRATE     1U
#define RFC2217_SET_DATASIZE     2U
#define RFC2217_SET_PARITY       3U
#define RFC2217_SET_STOPSIZE     4U
#define RFC2217_SET_CONTROL      5U
#define RFC2217_SET_LINESTATE    10U
#define RFC2217_SET_MODEMSTATE   11U
#define RFC2217_PURGE_DATA       12U

#define RFC2217_MAX_SB_LEN       64U
#define RFC2217_SERVER_OFFSET    100U

#define SERIAL_PURGE_RX          1U
#define SERIAL_PURGE_TX          2U
#define SERIAL_PURGE_BOTH        3U

enum serial_driver_type {
    DRV_AUTO = 0,
    DRV_CDC,
    DRV_CH340,
    DRV_CP210X,
    DRV_FTDI,
    DRV_PL2303
};

enum serial_parity {
    PARITY_NONE  = 0,
    PARITY_ODD   = 1,
    PARITY_EVEN  = 2,
    PARITY_MARK  = 3,
    PARITY_SPACE = 4
};

enum serial_stop_bits {
    STOP_1   = 1,
    STOP_2   = 2,
    STOP_1_5 = 3
};

struct serial_line_cfg {
    uint32_t baud;
    uint8_t  data_bits;
    uint8_t  parity;
    uint8_t  stop_bits;
    bool     dtr;
    bool     rts;
};

struct usb_iface_info {
    uint8_t  iface_num;
    uint8_t  iface_class;
    uint8_t  iface_subclass;
    uint8_t  iface_protocol;
    uint8_t  bulk_in_ep;
    uint16_t bulk_in_mps;
    uint8_t  bulk_out_ep;
    uint16_t bulk_out_mps;
    uint8_t  int_in_ep;
    int      cdc_union_data_iface;
};

struct usb_parsed_desc {
    uint16_t vid;
    uint16_t pid;
    uint16_t bcd_device;
    uint8_t  dev_class;
    uint8_t  dev_subclass;
    uint8_t  dev_protocol;
    size_t   num_ifaces;
    struct usb_iface_info ifaces[USB_MAX_INTERFACES];
};

struct usb_serial_device_cfg {
    enum serial_driver_type driver;
    uint16_t vid;
    uint16_t pid;
    int      ctrl_iface;
    int      data_iface;
    uint8_t  bulk_in_ep;
    uint16_t bulk_in_mps;
    uint8_t  bulk_out_ep;
    uint16_t bulk_out_mps;
    bool     ftdi_multi_channel;
    bool     pl2303_is_hxn;
};

struct usb_transport {
    void *ctx;
    int (*control_transfer)(void *ctx, uint8_t bmRequestType, uint8_t bRequest,
                            uint16_t wValue, uint16_t wIndex,
                            void *data, uint16_t wLength, unsigned int timeout_ms);
    int (*bulk_transfer)(void *ctx, uint8_t ep, void *data, int length,
                         unsigned int timeout_ms);
    int (*clear_halt)(void *ctx, uint8_t ep);
    int (*disconnect_and_claim)(void *ctx, int iface);
    int (*release_interface)(void *ctx, int iface);
};

struct usb_serial_handle {
    struct usb_transport transport;
    struct usb_serial_device_cfg dev;
    struct serial_line_cfg line;
    pthread_mutex_t io_mu;
    bool claimed_ctrl;
    bool claimed_data;
};

static volatile sig_atomic_t g_stop_signal = 0;

#ifndef ORONIX_USB_SERIAL_TEST
static void handle_stop_signal(int sig) {
    (void)sig;
    g_stop_signal = 1;
}
#endif

static uint16_t read_le16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static void write_le32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
    p[2] = (uint8_t)((v >> 16) & 0xFFU);
    p[3] = (uint8_t)((v >> 24) & 0xFFU);
}

static uint32_t read_be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) |
           ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8)  |
           (uint32_t)p[3];
}

static void write_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)((v >> 24) & 0xFFU);
    p[1] = (uint8_t)((v >> 16) & 0xFFU);
    p[2] = (uint8_t)((v >> 8) & 0xFFU);
    p[3] = (uint8_t)(v & 0xFFU);
}

static const char *driver_name(enum serial_driver_type drv) {
    switch (drv) {
        case DRV_CDC:    return "cdc";
        case DRV_CH340:  return "ch340";
        case DRV_CP210X: return "cp210x";
        case DRV_FTDI:   return "ftdi";
        case DRV_PL2303: return "pl2303";
        case DRV_AUTO:
        default:         return "auto";
    }
}

static bool parse_driver_name(const char *s, enum serial_driver_type *out) {
    if (!s || !*s) return false;
    if (strcmp(s, "auto") == 0)   { *out = DRV_AUTO;   return true; }
    if (strcmp(s, "cdc") == 0 || strcmp(s, "cdc-acm") == 0 || strcmp(s, "acm") == 0) {
        *out = DRV_CDC;
        return true;
    }
    if (strcmp(s, "ch340") == 0 || strcmp(s, "ch341") == 0 || strcmp(s, "ch34x") == 0) {
        *out = DRV_CH340;
        return true;
    }
    if (strcmp(s, "cp210x") == 0 || strcmp(s, "cp2102") == 0 || strcmp(s, "cp2104") == 0) {
        *out = DRV_CP210X;
        return true;
    }
    if (strcmp(s, "ftdi") == 0)   { *out = DRV_FTDI;   return true; }
    if (strcmp(s, "pl2303") == 0) { *out = DRV_PL2303; return true; }
    return false;
}

static void sleep_ms(unsigned int ms) {
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000U);
    ts.tv_nsec = (long)((ms % 1000U) * 1000000UL);
    while (nanosleep(&ts, &ts) < 0 && errno == EINTR) {
        if (g_stop_signal) break;
    }
}

/* -------------------------------------------------------------------------
 * 1. USB Descriptor Parser & Chipset Auto-Detection
 * ------------------------------------------------------------------------- */

static int usb_parse_descriptors(const uint8_t *buf, size_t len, struct usb_parsed_desc *out) {
    if (!buf || !out || len < 18U) return -EINVAL;
    memset(out, 0, sizeof(*out));

    if (buf[0] < 18U || buf[1] != USB_DESC_DEVICE || buf[0] > len) {
        return -EINVAL;
    }

    out->dev_class    = buf[4];
    out->dev_subclass = buf[5];
    out->dev_protocol = buf[6];
    out->vid          = read_le16(buf + 8);
    out->pid          = read_le16(buf + 10);
    out->bcd_device   = read_le16(buf + 12);

    size_t pos = buf[0];
    int config_seen = 0;
    struct usb_iface_info *cur_iface = NULL;
    bool cur_alt_zero = false;

    while (pos + 2U <= len) {
        uint8_t dlen = buf[pos];
        uint8_t dtype = buf[pos + 1U];
        if (dlen < 2U || pos + dlen > len) {
            break;
        }
        const uint8_t *p = buf + pos;

        if (dtype == USB_DESC_CONFIG) {
            if (config_seen > 0) {
                /* Scan only the first configuration descriptor. */
                break;
            }
            config_seen++;
            cur_iface = NULL;
            cur_alt_zero = false;
        } else if (dtype == USB_DESC_INTERFACE && dlen >= 9U) {
            uint8_t alt = p[3];
            if (alt == 0U && out->num_ifaces < USB_MAX_INTERFACES) {
                cur_iface = &out->ifaces[out->num_ifaces++];
                memset(cur_iface, 0, sizeof(*cur_iface));
                cur_iface->iface_num = p[2];
                cur_iface->iface_class = p[5];
                cur_iface->iface_subclass = p[6];
                cur_iface->iface_protocol = p[7];
                cur_iface->cdc_union_data_iface = -1;
                cur_alt_zero = true;
            } else {
                cur_iface = NULL;
                cur_alt_zero = false;
            }
        } else if (dtype == USB_DESC_CS_INTERFACE && dlen >= 5U && cur_iface && cur_alt_zero) {
            /* CDC Union Functional Descriptor: subtype 0x06 */
            if (p[2] == 0x06U && p[3] == cur_iface->iface_num) {
                cur_iface->cdc_union_data_iface = (int)p[4];
            }
        } else if (dtype == USB_DESC_ENDPOINT && dlen >= 7U && cur_iface && cur_alt_zero) {
            uint8_t ep_addr = p[2];
            uint8_t attrs = p[3] & 0x03U;
            uint16_t mps = (uint16_t)(read_le16(p + 4) & 0x07FFU);
            if (mps == 0U) mps = 64U;

            if (attrs == 0x02U) { /* Bulk */
                if ((ep_addr & 0x80U) != 0U) {
                    if (cur_iface->bulk_in_ep == 0U) {
                        cur_iface->bulk_in_ep = ep_addr;
                        cur_iface->bulk_in_mps = mps;
                    }
                } else {
                    if (cur_iface->bulk_out_ep == 0U) {
                        cur_iface->bulk_out_ep = ep_addr;
                        cur_iface->bulk_out_mps = mps;
                    }
                }
            } else if (attrs == 0x03U && (ep_addr & 0x80U) != 0U) { /* Interrupt IN */
                if (cur_iface->int_in_ep == 0U) {
                    cur_iface->int_in_ep = ep_addr;
                }
            }
        }

        pos += dlen;
    }

    return 0;
}

static ssize_t read_usbfs_descriptors(int fd, uint8_t *buf, size_t cap) {
    size_t total = 0;
    bool use_read = false;
    while (total < cap) {
        ssize_t n;
        do {
            if (!use_read) {
                n = pread(fd, buf + total, cap - total, (off_t)total);
            } else {
                n = read(fd, buf + total, cap - total);
            }
        } while (n < 0 && errno == EINTR);

        if (n < 0) {
            if (!use_read && (errno == ESPIPE || errno == EINVAL) && total == 0U) {
                if (lseek(fd, 0, SEEK_SET) == (off_t)-1 && errno != ESPIPE) {
                    return -errno;
                }
                use_read = true;
                continue;
            }
            if (total > 0U) break;
            return -errno;
        }
        if (n == 0) break;
        total += (size_t)n;
    }
    return (ssize_t)total;
}

static const struct usb_iface_info *find_iface_by_num(const struct usb_parsed_desc *desc, int iface_num) {
    for (size_t i = 0; i < desc->num_ifaces; i++) {
        if ((int)desc->ifaces[i].iface_num == iface_num) {
            return &desc->ifaces[i];
        }
    }
    return NULL;
}

static bool find_cdc_pair(
        const struct usb_parsed_desc *desc,
        int forced_iface,
        const struct usb_iface_info **ctrl_out,
        const struct usb_iface_info **data_out) {
    for (size_t i = 0; i < desc->num_ifaces; i++) {
        const struct usb_iface_info *ci = &desc->ifaces[i];
        if (ci->iface_class != USB_CLASS_COMM || ci->iface_subclass != USB_SUBCLASS_ACM) {
            continue;
        }
        const struct usb_iface_info *di = NULL;
        if (ci->cdc_union_data_iface >= 0) {
            const struct usb_iface_info *cand = find_iface_by_num(desc, ci->cdc_union_data_iface);
            if (cand && cand->bulk_in_ep && cand->bulk_out_ep) {
                di = cand;
            }
        }
        if (!di) {
            /* Fallback: next interface with CDC Data class (0x0A) or bulk IN+OUT */
            for (size_t j = i + 1U; j < desc->num_ifaces; j++) {
                const struct usb_iface_info *cand = &desc->ifaces[j];
                if (cand->iface_class == USB_CLASS_CDC_DATA && cand->bulk_in_ep && cand->bulk_out_ep) {
                    di = cand;
                    break;
                }
            }
        }
        if (!di) {
            for (size_t j = 0; j < desc->num_ifaces; j++) {
                const struct usb_iface_info *cand = &desc->ifaces[j];
                if (cand->iface_class == USB_CLASS_CDC_DATA && cand->bulk_in_ep && cand->bulk_out_ep) {
                    di = cand;
                    break;
                }
            }
        }
        if (!di && ci->bulk_in_ep && ci->bulk_out_ep) {
            di = ci;
        }
        if (!di) continue;

        if (forced_iface >= 0 &&
            (int)ci->iface_num != forced_iface &&
            (int)di->iface_num != forced_iface) {
            continue;
        }
        *ctrl_out = ci;
        *data_out = di;
        return true;
    }
    return false;
}

static const struct usb_iface_info *find_bulk_iface(const struct usb_parsed_desc *desc, int forced_iface) {
    if (forced_iface >= 0) {
        const struct usb_iface_info *fi = find_iface_by_num(desc, forced_iface);
        if (fi && fi->bulk_in_ep && fi->bulk_out_ep) return fi;
        return NULL;
    }
    for (size_t i = 0; i < desc->num_ifaces; i++) {
        if (desc->ifaces[i].bulk_in_ep && desc->ifaces[i].bulk_out_ep) {
            return &desc->ifaces[i];
        }
    }
    return NULL;
}

static int usb_serial_probe_device(
        const struct usb_parsed_desc *desc,
        enum serial_driver_type forced_drv,
        int forced_iface,
        struct usb_serial_device_cfg *out) {
    if (!desc || !out) return -EINVAL;
    memset(out, 0, sizeof(*out));
    out->vid = desc->vid;
    out->pid = desc->pid;

    enum serial_driver_type drv = forced_drv;
    const struct usb_iface_info *ctrl_if = NULL;
    const struct usb_iface_info *data_if = NULL;

    if (drv == DRV_AUTO) {
        /* 1. FTDI */
        if (desc->vid == 0x0403U &&
            (desc->pid == 0x6001U || desc->pid == 0x6010U || desc->pid == 0x6011U ||
             desc->pid == 0x6014U || desc->pid == 0x6015U)) {
            drv = DRV_FTDI;
        }
        /* 2. Silicon Labs CP210x */
        else if (desc->vid == 0x10C4U &&
                 (desc->pid == 0xEA60U || desc->pid == 0xEA70U || desc->pid == 0xEA71U)) {
            drv = DRV_CP210X;
        }
        /* 3. Prolific PL2303 */
        else if (desc->vid == 0x067BU &&
                 (desc->pid == 0x2303U || desc->pid == 0x23A3U || desc->pid == 0x23C3U)) {
            drv = DRV_PL2303;
        }
        /* 4. WCH CH9102 / CH343 (1a86:55d4): probe CDC-ACM first, fallback CH34x */
        else if (desc->vid == 0x1A86U && desc->pid == 0x55D4U) {
            if (find_cdc_pair(desc, forced_iface, &ctrl_if, &data_if)) {
                drv = DRV_CDC;
            } else {
                drv = DRV_CH340;
            }
        }
        /* 5. WCH CH340 / CH341 */
        else if (desc->vid == 0x1A86U &&
                 (desc->pid == 0x7523U || desc->pid == 0x5523U || desc->pid == 0x7522U)) {
            drv = DRV_CH340;
        }
        /* 6. Generic CDC-ACM (ESP32-S3/C3/C6, RP2040, Arduino, STM32 VCP, etc.) */
        else if (find_cdc_pair(desc, forced_iface, &ctrl_if, &data_if)) {
            drv = DRV_CDC;
        } else {
            return -ENODEV;
        }
    }

    if (drv == DRV_CDC) {
        if (!ctrl_if || !data_if) {
            if (!find_cdc_pair(desc, forced_iface, &ctrl_if, &data_if)) {
                /* Forced --driver cdc fallback to bulk interface */
                data_if = find_bulk_iface(desc, forced_iface);
                ctrl_if = data_if;
            }
        }
    } else {
        data_if = find_bulk_iface(desc, forced_iface);
        ctrl_if = data_if;
    }

    if (!ctrl_if || !data_if || data_if->bulk_in_ep == 0U || data_if->bulk_out_ep == 0U) {
        return -ENODEV;
    }

    out->driver = drv;
    out->ctrl_iface = (int)ctrl_if->iface_num;
    out->data_iface = (int)data_if->iface_num;
    out->bulk_in_ep = data_if->bulk_in_ep;
    out->bulk_in_mps = data_if->bulk_in_mps ? data_if->bulk_in_mps : 64U;
    out->bulk_out_ep = data_if->bulk_out_ep;
    out->bulk_out_mps = data_if->bulk_out_mps ? data_if->bulk_out_mps : 64U;
    out->ftdi_multi_channel = (desc->vid == 0x0403U &&
                               (desc->pid == 0x6010U || desc->pid == 0x6011U)) ||
                              (desc->num_ifaces > 1U && drv == DRV_FTDI);
    out->pl2303_is_hxn = (desc->vid == 0x067BU &&
                          (desc->pid == 0x23A3U || desc->pid == 0x23C3U));
    return 0;
}

/* -------------------------------------------------------------------------
 * 2. Chipset Control Packet Builders & FTDI RX Status Stripper
 * ------------------------------------------------------------------------- */

static uint8_t cdc_stop_code(uint8_t stop_bits) {
    if (stop_bits == STOP_1_5) return 1U;
    if (stop_bits == STOP_2)   return 2U;
    return 0U; /* 1 stop bit */
}

static void cdc_encode_line_coding(const struct serial_line_cfg *cfg, uint8_t out[7]) {
    write_le32(out, cfg->baud);
    out[4] = cdc_stop_code(cfg->stop_bits);
    out[5] = (cfg->parity <= PARITY_SPACE) ? cfg->parity : PARITY_NONE;
    out[6] = (cfg->data_bits >= 5U && cfg->data_bits <= 8U) ? cfg->data_bits : 8U;
}

static uint16_t cdc_encode_ctrl_line_state(bool dtr, bool rts) {
    return (uint16_t)((dtr ? 0x0001U : 0U) | (rts ? 0x0002U : 0U));
}

/*
 * CH340/CH341 prescaler & divisor calculation matching Linux ch341.c.
 * Returns wIndex for vendor write register 0x1312:
 *   low byte  = 0x80 | prescaler (0..3, or 7 for 12 MHz fast mode)
 *   high byte = 256 - divisor
 */
static uint16_t ch340_calc_baud_windex(uint32_t baud) {
    if (baud < 50U) baud = 50U;
    if (baud > 3000000U) baud = 3000000U;

    struct {
        uint8_t  reg_lo;
        uint32_t clk_hz;
        uint32_t min_div;
    } modes[] = {
        { 0x83U, 6000000U,  12U }, /* ps=3: 23.5k..500k (115200->0xCC83, 460800->0xF383) */
        { 0x87U, 12000000U, 4U  }, /* ps=3,fast: >460.8k (921600->0xF387, 1.5M->0xF887) */
        { 0x82U, 750000U,   2U  }, /* ps=2: 2.9k..23.5k (9600->0xB282) */
        { 0x81U, 93750U,    2U  }, /* ps=1: 368..2.9k (1200->0xB281) */
        { 0x80U, 11719U,    2U  }  /* ps=0: 46..367 (300->0xD980) */
    };

    uint8_t best_lo = 0x83U;
    uint32_t best_div = 52U;
    uint64_t best_err = UINT64_MAX;

    for (size_t i = 0; i < sizeof(modes) / sizeof(modes[0]); i++) {
        uint64_t div = ((uint64_t)modes[i].clk_hz + ((uint64_t)baud / 2ULL)) / (uint64_t)baud;
        if (div < modes[i].min_div || div > 256ULL) continue;
        uint64_t actual = (uint64_t)modes[i].clk_hz / div;
        uint64_t diff = (actual > baud) ? (actual - baud) : (baud - actual);
        /* Scale error relative to baud; prefer standard 6 MHz mode on ties. */
        uint64_t rel_err = (diff * 1000000ULL) / (uint64_t)baud;
        if (rel_err < best_err) {
            best_err = rel_err;
            best_lo = modes[i].reg_lo;
            best_div = (uint32_t)div;
            if (rel_err <= 2000ULL && i == 0U) {
                /* <= 0.2% error on standard 6 MHz prescaler: universally supported */
                break;
            }
        }
    }

    uint8_t reg_hi = (uint8_t)((256U - best_div) & 0xFFU);
    return (uint16_t)(((uint16_t)reg_hi << 8) | (uint16_t)best_lo);
}

static uint16_t ch340_encode_lcr(const struct serial_line_cfg *cfg) {
    uint8_t lcr = 0x80U | 0x40U; /* RX + TX enable */
    switch (cfg->data_bits) {
        case 5: lcr |= 0x00U; break;
        case 6: lcr |= 0x01U; break;
        case 7: lcr |= 0x02U; break;
        case 8:
        default: lcr |= 0x03U; break;
    }
    if (cfg->stop_bits == STOP_2) {
        lcr |= 0x04U;
    }
    switch (cfg->parity) {
        case PARITY_ODD:   lcr |= 0x08U; break;
        case PARITY_EVEN:  lcr |= 0x08U | 0x10U; break;
        case PARITY_MARK:  lcr |= 0x08U | 0x20U; break;
        case PARITY_SPACE: lcr |= 0x08U | 0x10U | 0x20U; break;
        case PARITY_NONE:
        default: break;
    }
    return (uint16_t)lcr;
}

static uint16_t ch340_encode_modem_ctrl(bool dtr, bool rts) {
    uint8_t bits = (uint8_t)((dtr ? 0x20U : 0U) | (rts ? 0x40U : 0U));
    return (uint16_t)((~bits) & 0xFFU);
}

static uint16_t cp210x_encode_line_ctl(const struct serial_line_cfg *cfg) {
    uint16_t db = (cfg->data_bits >= 5U && cfg->data_bits <= 8U) ? cfg->data_bits : 8U;
    uint16_t par = (cfg->parity <= PARITY_SPACE) ? cfg->parity : PARITY_NONE;
    uint16_t stop = cdc_stop_code(cfg->stop_bits);
    return (uint16_t)((db << 8) | (par << 4) | stop);
}

static uint16_t cp210x_encode_mhs(bool dtr, bool rts) {
    return (uint16_t)((dtr ? 0x0001U : 0U) | (rts ? 0x0002U : 0U) | 0x0300U);
}

/*
 * FTDI 3 MHz base clock + 1/8 sub-integer fractional divisor encoding.
 * Matches FTDI AN232B-05 and Linux ftdi_232bm_baud_to_divisor().
 */
static void ftdi_encode_baud(
        uint32_t baud,
        uint16_t channel_index,
        bool multi_channel,
        uint16_t *wValue_out,
        uint16_t *wIndex_out) {
    static const uint8_t frac_code[8] = { 0, 3, 2, 4, 1, 5, 6, 7 };
    if (baud < 183U) baud = 183U;

    uint32_t encoded;
    if (baud >= 2500000U) {
        encoded = 0U; /* 3,000,000 baud */
    } else if (baud >= 1750000U) {
        encoded = 1U; /* 2,000,000 baud */
    } else {
        uint64_t div8 = (24000000ULL + ((uint64_t)baud / 2ULL)) / (uint64_t)baud;
        if (div8 < 16ULL) {
            encoded = 2U; /* 1,500,000 baud (div=2.0) */
        } else {
            uint32_t int_div = (uint32_t)(div8 / 8ULL);
            uint32_t frac = (uint32_t)(div8 % 8ULL);
            if (int_div > 0x3FFFU) {
                int_div = 0x3FFFU;
                frac = 0U;
            }
            encoded = (int_div & 0x3FFFU) | ((uint32_t)frac_code[frac] << 14);
        }
    }

    *wValue_out = (uint16_t)(encoded & 0xFFFFU);
    uint16_t idx_hi = (uint16_t)((encoded >> 16) & 0xFFU);
    if (multi_channel) {
        *wIndex_out = (uint16_t)((idx_hi << 8) | (channel_index & 0xFFU));
    } else {
        *wIndex_out = idx_hi;
    }
}

static uint16_t ftdi_encode_data(const struct serial_line_cfg *cfg) {
    uint16_t db = (cfg->data_bits >= 5U && cfg->data_bits <= 8U) ? cfg->data_bits : 8U;
    uint16_t par = (cfg->parity <= PARITY_SPACE) ? cfg->parity : PARITY_NONE;
    uint16_t stop = cdc_stop_code(cfg->stop_bits);
    return (uint16_t)(db | (par << 8) | (stop << 11));
}

static uint16_t ftdi_encode_modem_ctrl(bool dtr, bool rts) {
    return (uint16_t)((dtr ? 0x0001U : 0U) | (rts ? 0x0002U : 0U) | 0x0300U);
}

/*
 * Strip FTDI's 2-byte modem/line status prefix from every USB packet chunk.
 */
static size_t ftdi_strip_status_headers(
        const uint8_t *in,
        size_t in_len,
        size_t packet_size,
        uint8_t *out,
        size_t out_cap) {
    if (!in || !out || in_len <= 2U || out_cap == 0U) return 0U;
    if (packet_size < 3U) packet_size = 64U;

    size_t out_pos = 0U;
    size_t offset = 0U;
    while (offset < in_len) {
        size_t chunk = in_len - offset;
        if (chunk > packet_size) chunk = packet_size;
        if (chunk > 2U) {
            size_t payload = chunk - 2U;
            if (payload > out_cap - out_pos) {
                payload = out_cap - out_pos;
            }
            if (payload > 0U) {
                memcpy(out + out_pos, in + offset + 2U, payload);
                out_pos += payload;
            }
        }
        offset += chunk;
    }
    return out_pos;
}

/* -------------------------------------------------------------------------
 * 3. Chipset Runtime Operations (using usb_transport)
 * ------------------------------------------------------------------------- */

static int serial_apply_line_coding_locked(struct usb_serial_handle *h) {
    struct usb_transport *t = &h->transport;
    uint16_t ctrl_if = (uint16_t)h->dev.ctrl_iface;

    switch (h->dev.driver) {
        case DRV_CDC: {
            uint8_t buf[7];
            cdc_encode_line_coding(&h->line, buf);
            int rc = t->control_transfer(t->ctx, 0x21U, 0x20U, 0x0000U, ctrl_if,
                                         buf, sizeof(buf), USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_CH340: {
            uint16_t baud_idx = ch340_calc_baud_windex(h->line.baud);
            int rc = t->control_transfer(t->ctx, 0x40U, 0x9AU, 0x1312U, baud_idx,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            if (rc < 0) return rc;
            rc = t->control_transfer(t->ctx, 0x40U, 0x9AU, 0x0F2CU, 0x0007U,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            if (rc < 0) return rc;
            uint16_t lcr = ch340_encode_lcr(&h->line);
            rc = t->control_transfer(t->ctx, 0x40U, 0x9AU, 0x2518U, lcr,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_CP210X: {
            uint8_t baud_le[4];
            write_le32(baud_le, h->line.baud);
            int rc = t->control_transfer(t->ctx, 0x41U, 0x1EU, 0x0000U, ctrl_if,
                                         baud_le, sizeof(baud_le), USB_CTRL_TIMEOUT_MS);
            if (rc < 0) return rc;
            uint16_t lctl = cp210x_encode_line_ctl(&h->line);
            rc = t->control_transfer(t->ctx, 0x41U, 0x03U, lctl, ctrl_if,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_FTDI: {
            uint16_t ch = (uint16_t)(h->dev.ctrl_iface + 1);
            uint16_t wval = 0, widx = 0;
            ftdi_encode_baud(h->line.baud, ch, h->dev.ftdi_multi_channel, &wval, &widx);
            int rc = t->control_transfer(t->ctx, 0x40U, 0x03U, wval, widx,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            if (rc < 0) return rc;
            uint16_t data_val = ftdi_encode_data(&h->line);
            rc = t->control_transfer(t->ctx, 0x40U, 0x04U, data_val, ch,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_PL2303: {
            uint8_t buf[7];
            cdc_encode_line_coding(&h->line, buf);
            int rc = t->control_transfer(t->ctx, 0x21U, 0x20U, 0x0000U, ctrl_if,
                                         buf, sizeof(buf), USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        default:
            return -EINVAL;
    }
}

static int serial_apply_modem_ctrl_locked(struct usb_serial_handle *h) {
    struct usb_transport *t = &h->transport;
    uint16_t ctrl_if = (uint16_t)h->dev.ctrl_iface;

    switch (h->dev.driver) {
        case DRV_CDC:
        case DRV_PL2303: {
            uint16_t wval = cdc_encode_ctrl_line_state(h->line.dtr, h->line.rts);
            int rc = t->control_transfer(t->ctx, 0x21U, 0x22U, wval, ctrl_if,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_CH340: {
            uint16_t wval = ch340_encode_modem_ctrl(h->line.dtr, h->line.rts);
            int rc = t->control_transfer(t->ctx, 0x40U, 0xA4U, wval, 0x0000U,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_CP210X: {
            uint16_t wval = cp210x_encode_mhs(h->line.dtr, h->line.rts);
            int rc = t->control_transfer(t->ctx, 0x41U, 0x07U, wval, ctrl_if,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        case DRV_FTDI: {
            uint16_t ch = (uint16_t)(h->dev.ctrl_iface + 1);
            uint16_t wval = ftdi_encode_modem_ctrl(h->line.dtr, h->line.rts);
            int rc = t->control_transfer(t->ctx, 0x40U, 0x01U, wval, ch,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            return (rc < 0) ? rc : 0;
        }
        default:
            return -EINVAL;
    }
}

static int serial_init_device(struct usb_serial_handle *h) {
    struct usb_transport *t = &h->transport;
    int rc = t->disconnect_and_claim(t->ctx, h->dev.ctrl_iface);
    if (rc < 0) return rc;
    h->claimed_ctrl = true;

    if (h->dev.data_iface != h->dev.ctrl_iface) {
        rc = t->disconnect_and_claim(t->ctx, h->dev.data_iface);
        if (rc < 0) {
            t->release_interface(t->ctx, h->dev.ctrl_iface);
            h->claimed_ctrl = false;
            return rc;
        }
        h->claimed_data = true;
    }

    pthread_mutex_lock(&h->io_mu);
    uint16_t ctrl_if = (uint16_t)h->dev.ctrl_iface;
    switch (h->dev.driver) {
        case DRV_CH340:
            rc = t->control_transfer(t->ctx, 0x40U, 0xA1U, 0x0000U, 0x0000U,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            break;
        case DRV_CP210X:
            rc = t->control_transfer(t->ctx, 0x41U, 0x00U, 0x0001U, ctrl_if,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            break;
        case DRV_FTDI: {
            uint16_t ch = (uint16_t)(h->dev.ctrl_iface + 1);
            rc = t->control_transfer(t->ctx, 0x40U, 0x00U, 0x0000U, ch,
                                     NULL, 0U, USB_CTRL_TIMEOUT_MS);
            break;
        }
        case DRV_PL2303:
            if (h->dev.pl2303_is_hxn) {
                (void)t->control_transfer(t->ctx, 0x40U, 0x80U, 0x0007U, 0x0003U,
                                          NULL, 0U, USB_CTRL_TIMEOUT_MS);
            } else {
                (void)t->control_transfer(t->ctx, 0x40U, 0x01U, 0x0008U, 0x0000U,
                                          NULL, 0U, USB_CTRL_TIMEOUT_MS);
                (void)t->control_transfer(t->ctx, 0x40U, 0x01U, 0x0009U, 0x0000U,
                                          NULL, 0U, USB_CTRL_TIMEOUT_MS);
            }
            rc = 0;
            break;
        case DRV_CDC:
        default:
            rc = 0;
            break;
    }

    if (rc >= 0) {
        rc = serial_apply_line_coding_locked(h);
    }
    if (rc >= 0) {
        rc = serial_apply_modem_ctrl_locked(h);
    }
    pthread_mutex_unlock(&h->io_mu);

    if (rc < 0) {
        if (h->claimed_data) {
            t->release_interface(t->ctx, h->dev.data_iface);
            h->claimed_data = false;
        }
        if (h->claimed_ctrl) {
            t->release_interface(t->ctx, h->dev.ctrl_iface);
            h->claimed_ctrl = false;
        }
        return rc;
    }
    return 0;
}

static void serial_close_device(struct usb_serial_handle *h) {
    struct usb_transport *t = &h->transport;
    if (h->dev.driver == DRV_CP210X && h->claimed_ctrl) {
        pthread_mutex_lock(&h->io_mu);
        (void)t->control_transfer(t->ctx, 0x41U, 0x00U, 0x0000U,
                                  (uint16_t)h->dev.ctrl_iface,
                                  NULL, 0U, 500U);
        pthread_mutex_unlock(&h->io_mu);
    }
    if (h->claimed_data) {
        t->release_interface(t->ctx, h->dev.data_iface);
        h->claimed_data = false;
    }
    if (h->claimed_ctrl) {
        t->release_interface(t->ctx, h->dev.ctrl_iface);
        h->claimed_ctrl = false;
    }
}

static struct serial_line_cfg serial_get_line_cfg(struct usb_serial_handle *h) {
    pthread_mutex_lock(&h->io_mu);
    struct serial_line_cfg snap = h->line;
    pthread_mutex_unlock(&h->io_mu);
    return snap;
}

static int serial_set_baud(struct usb_serial_handle *h, uint32_t baud) {
    pthread_mutex_lock(&h->io_mu);
    h->line.baud = baud;
    int rc = serial_apply_line_coding_locked(h);
    pthread_mutex_unlock(&h->io_mu);
    return rc;
}

static int serial_set_line_coding(struct usb_serial_handle *h, const struct serial_line_cfg *cfg) {
    pthread_mutex_lock(&h->io_mu);
    h->line.baud = cfg->baud;
    h->line.data_bits = cfg->data_bits;
    h->line.parity = cfg->parity;
    h->line.stop_bits = cfg->stop_bits;
    int rc = serial_apply_line_coding_locked(h);
    pthread_mutex_unlock(&h->io_mu);
    return rc;
}

static int serial_set_modem_ctrl(struct usb_serial_handle *h, bool dtr, bool rts) {
    pthread_mutex_lock(&h->io_mu);
    h->line.dtr = dtr;
    h->line.rts = rts;
    int rc = serial_apply_modem_ctrl_locked(h);
    pthread_mutex_unlock(&h->io_mu);
    return rc;
}

static int serial_purge(struct usb_serial_handle *h, uint8_t mask) {
    struct usb_transport *t = &h->transport;
    pthread_mutex_lock(&h->io_mu);
    int rc = 0;
    switch (h->dev.driver) {
        case DRV_FTDI: {
            uint16_t ch = (uint16_t)(h->dev.ctrl_iface + 1);
            if (mask & SERIAL_PURGE_RX) {
                rc = t->control_transfer(t->ctx, 0x40U, 0x00U, 0x0001U, ch,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            }
            if (rc >= 0 && (mask & SERIAL_PURGE_TX)) {
                rc = t->control_transfer(t->ctx, 0x40U, 0x00U, 0x0002U, ch,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            }
            break;
        }
        case DRV_CP210X: {
            uint16_t p = 0;
            if (mask & SERIAL_PURGE_RX) p |= 0x000AU;
            if (mask & SERIAL_PURGE_TX) p |= 0x0005U;
            if (p != 0U) {
                rc = t->control_transfer(t->ctx, 0x41U, 0x12U, p,
                                         (uint16_t)h->dev.ctrl_iface,
                                         NULL, 0U, USB_CTRL_TIMEOUT_MS);
            }
            break;
        }
        case DRV_PL2303:
            if (h->dev.pl2303_is_hxn) {
                uint16_t p = (uint16_t)(mask & 0x03U);
                if (p != 0U) {
                    (void)t->control_transfer(t->ctx, 0x40U, 0x80U, 0x0007U, p,
                                              NULL, 0U, USB_CTRL_TIMEOUT_MS);
                }
            } else {
                if (mask & SERIAL_PURGE_RX) {
                    (void)t->control_transfer(t->ctx, 0x40U, 0x01U, 0x0008U, 0x0000U,
                                              NULL, 0U, USB_CTRL_TIMEOUT_MS);
                }
                if (mask & SERIAL_PURGE_TX) {
                    (void)t->control_transfer(t->ctx, 0x40U, 0x01U, 0x0009U, 0x0000U,
                                              NULL, 0U, USB_CTRL_TIMEOUT_MS);
                }
            }
            rc = 0;
            break;
        default:
            rc = 0;
            break;
    }
    pthread_mutex_unlock(&h->io_mu);
    return (rc < 0) ? rc : 0;
}

static int serial_write_all(struct usb_serial_handle *h, const uint8_t *data, size_t len) {
    struct usb_transport *t = &h->transport;
    size_t sent = 0U;
    while (sent < len) {
        size_t chunk = len - sent;
        if (chunk > USB_BULK_BUF_SIZE) chunk = USB_BULK_BUF_SIZE;

        pthread_mutex_lock(&h->io_mu);
        int rc = t->bulk_transfer(t->ctx, h->dev.bulk_out_ep,
                                  (void *)(data + sent), (int)chunk,
                                  USB_BULK_OUT_TIMEOUT_MS);
        if (rc == -EPIPE && t->clear_halt) {
            (void)t->clear_halt(t->ctx, h->dev.bulk_out_ep);
            rc = t->bulk_transfer(t->ctx, h->dev.bulk_out_ep,
                                  (void *)(data + sent), (int)chunk,
                                  USB_BULK_OUT_TIMEOUT_MS);
        }
        pthread_mutex_unlock(&h->io_mu);

        if (rc < 0) return rc;
        if (rc == 0) return -EIO;
        sent += (size_t)rc;
    }
    return 0;
}

static int serial_read_chunk(
        struct usb_serial_handle *h,
        uint8_t *out,
        size_t out_cap,
        unsigned int timeout_ms) {
    uint8_t raw[USB_BULK_BUF_SIZE];
    size_t req_len = out_cap;
    if (req_len > sizeof(raw)) req_len = sizeof(raw);
    if (h->dev.driver == DRV_FTDI && h->dev.bulk_in_mps >= 3U) {
        /* Align FTDI bulk IN length to packet_size boundary when possible. */
        size_t mps = h->dev.bulk_in_mps;
        if (req_len < mps && sizeof(raw) >= mps) req_len = mps;
        else if (req_len >= mps) req_len = (req_len / mps) * mps;
    }

    int rc = h->transport.bulk_transfer(h->transport.ctx, h->dev.bulk_in_ep,
                                        raw, (int)req_len, timeout_ms);
    if (rc == -EPIPE && h->transport.clear_halt) {
        pthread_mutex_lock(&h->io_mu);
        (void)h->transport.clear_halt(h->transport.ctx, h->dev.bulk_in_ep);
        pthread_mutex_unlock(&h->io_mu);
        return 0;
    }
    if (rc <= 0) return rc;

    if (h->dev.driver == DRV_FTDI) {
        size_t stripped = ftdi_strip_status_headers(raw, (size_t)rc,
                                                    h->dev.bulk_in_mps, out, out_cap);
        return (int)stripped;
    }

    size_t copy_len = ((size_t)rc > out_cap) ? out_cap : (size_t)rc;
    memcpy(out, raw, copy_len);
    return (int)copy_len;
}

/* -------------------------------------------------------------------------
 * 4. Linux usbfs Transport Implementation
 * ------------------------------------------------------------------------- */

#ifndef ORONIX_USB_SERIAL_TEST
struct usbfs_ctx {
    int fd;
};

static int usbfs_control_transfer(
        void *vctx,
        uint8_t bmRequestType,
        uint8_t bRequest,
        uint16_t wValue,
        uint16_t wIndex,
        void *data,
        uint16_t wLength,
        unsigned int timeout_ms) {
    struct usbfs_ctx *ctx = (struct usbfs_ctx *)vctx;
    struct usbdevfs_ctrltransfer ctrl;
    memset(&ctrl, 0, sizeof(ctrl));
    ctrl.bRequestType = bmRequestType;
    ctrl.bRequest = bRequest;
    ctrl.wValue = wValue;
    ctrl.wIndex = wIndex;
    ctrl.wLength = wLength;
    ctrl.timeout = timeout_ms;
    ctrl.data = data;

    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_CONTROL, &ctrl);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : rc;
}

static int usbfs_bulk_transfer(
        void *vctx,
        uint8_t ep,
        void *data,
        int length,
        unsigned int timeout_ms) {
    struct usbfs_ctx *ctx = (struct usbfs_ctx *)vctx;
    struct usbdevfs_bulktransfer bulk;
    memset(&bulk, 0, sizeof(bulk));
    bulk.ep = ep;
    bulk.len = (unsigned int)length;
    bulk.timeout = timeout_ms;
    bulk.data = data;

    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_BULK, &bulk);
    } while (rc < 0 && errno == EINTR && !g_stop_signal);
    return (rc < 0) ? -errno : rc;
}

static int usbfs_clear_halt(void *vctx, uint8_t ep) {
    struct usbfs_ctx *ctx = (struct usbfs_ctx *)vctx;
    unsigned int ep_u = ep;
    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_CLEAR_HALT, &ep_u);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : 0;
}

static int usbfs_disconnect_and_claim(void *vctx, int iface) {
    struct usbfs_ctx *ctx = (struct usbfs_ctx *)vctx;

    /* Detach any bound kernel driver (ignore ENODATA/EINVAL/ENOENT/ENOTTY). */
    struct usbdevfs_ioctl cmd;
    memset(&cmd, 0, sizeof(cmd));
    cmd.ifno = iface;
    cmd.ioctl_code = (int)USBDEVFS_DISCONNECT;
    cmd.data = NULL;
    if (ioctl(ctx->fd, USBDEVFS_IOCTL, &cmd) < 0) {
        if (errno != ENODATA && errno != EINVAL && errno != ENOENT && errno != ENOTTY) {
            /* Best effort: proceed to claim and surface claim error if busy. */
        }
    }

    unsigned int ifno = (unsigned int)iface;
    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_CLAIMINTERFACE, &ifno);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : 0;
}

static int usbfs_release_interface(void *vctx, int iface) {
    struct usbfs_ctx *ctx = (struct usbfs_ctx *)vctx;
    unsigned int ifno = (unsigned int)iface;
    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_RELEASEINTERFACE, &ifno);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : 0;
}

static struct usb_transport make_usbfs_transport(struct usbfs_ctx *ctx) {
    struct usb_transport t;
    t.ctx = ctx;
    t.control_transfer = usbfs_control_transfer;
    t.bulk_transfer = usbfs_bulk_transfer;
    t.clear_halt = usbfs_clear_halt;
    t.disconnect_and_claim = usbfs_disconnect_and_claim;
    t.release_interface = usbfs_release_interface;
    return t;
}
#endif /* ORONIX_USB_SERIAL_TEST */

/* -------------------------------------------------------------------------
 * 5. RFC 2217 Telnet Com Port Control State Machine & Security Validation
 * ------------------------------------------------------------------------- */

enum rfc2217_parse_state {
    RFC_ST_DATA = 0,
    RFC_ST_IAC,
    RFC_ST_NEG,
    RFC_ST_SB,
    RFC_ST_SB_IAC
};

struct rfc2217_callbacks {
    void *ctx;
    int (*send_raw)(void *ctx, const uint8_t *buf, size_t len);
    int (*on_serial_tx)(void *ctx, const uint8_t *buf, size_t len);
    int (*on_line_cfg)(void *ctx, const struct serial_line_cfg *cfg);
    int (*on_modem_ctrl)(void *ctx, bool dtr, bool rts);
    int (*on_purge)(void *ctx, uint8_t mask);
};

struct rfc2217_session {
    enum rfc2217_parse_state state;
    uint8_t neg_cmd;
    uint8_t sb_buf[RFC2217_MAX_SB_LEN];
    size_t  sb_len;
    bool    sb_overflow;
    bool    sent_will_binary;
    bool    sent_do_binary;
    bool    sent_will_sga;
    bool    sent_do_sga;
    bool    sent_will_comport;
    bool    sent_do_comport;
    struct serial_line_cfg line;
    struct rfc2217_callbacks cb;
};

static bool rfc2217_is_loopback_host(const char *host) {
    if (!host || !*host) return false;
    if (strcasecmp(host, "localhost") == 0) return true;

    struct in_addr in4;
    if (inet_pton(AF_INET, host, &in4) == 1) {
        uint32_t addr = ntohl(in4.s_addr);
        return (addr & 0xFF000000U) == 0x7F000000U; /* 127.0.0.0/8 */
    }

    struct in6_addr in6;
    if (inet_pton(AF_INET6, host, &in6) == 1) {
        return IN6_IS_ADDR_LOOPBACK(&in6) != 0; /* ::1 */
    }

    return false;
}

static int rfc2217_parse_bind_spec(
        const char *spec,
        bool allow_non_loopback,
        bool allow_port_zero,
        char *host_out,
        size_t host_cap,
        uint16_t *port_out) {
    if (!spec || !*spec || !host_out || host_cap < 16U || !port_out) {
        return -EINVAL;
    }

    const char *port_str = NULL;
    if (spec[0] == '[') {
        const char *rb = strchr(spec, ']');
        if (!rb || rb[1] != ':' || rb[2] == '\0') return -EINVAL;
        size_t hlen = (size_t)(rb - (spec + 1));
        if (hlen == 0U || hlen >= host_cap) return -EINVAL;
        memcpy(host_out, spec + 1, hlen);
        host_out[hlen] = '\0';
        port_str = rb + 2;
    } else {
        const char *colon = strrchr(spec, ':');
        if (colon != NULL) {
            /* Bare IPv6 without brackets (more than one ':') is invalid. */
            if (strchr(spec, ':') != colon) return -EINVAL;
            size_t hlen = (size_t)(colon - spec);
            if (hlen == 0U || hlen >= host_cap) return -EINVAL;
            memcpy(host_out, spec, hlen);
            host_out[hlen] = '\0';
            port_str = colon + 1;
        } else {
            snprintf(host_out, host_cap, "127.0.0.1");
            port_str = spec;
        }
    }

    if (!port_str || !*port_str) return -EINVAL;
    unsigned long pval = 0;
    for (const char *p = port_str; *p != '\0'; p++) {
        if (*p < '0' || *p > '9') return -EINVAL;
        pval = pval * 10UL + (unsigned long)(*p - '0');
        if (pval > 65535UL) return -ERANGE;
    }
    if (pval == 0UL && !allow_port_zero) return -EINVAL;

    if (!allow_non_loopback && !rfc2217_is_loopback_host(host_out)) {
        return -EACCES;
    }

    *port_out = (uint16_t)pval;
    return 0;
}

static int rfc2217_send_sb_reply(
        struct rfc2217_session *s,
        uint8_t reply_cmd,
        const uint8_t *payload,
        size_t payload_len) {
    uint8_t frame[RFC2217_MAX_SB_LEN * 2U + 16U];
    if (payload_len > RFC2217_MAX_SB_LEN) return -EMSGSIZE;

    size_t pos = 0U;
    frame[pos++] = TELNET_IAC;
    frame[pos++] = TELNET_SB;
    frame[pos++] = TELNET_OPT_COM_PORT;
    frame[pos++] = reply_cmd;
    for (size_t i = 0; i < payload_len; i++) {
        if (payload[i] == TELNET_IAC) {
            frame[pos++] = TELNET_IAC;
        }
        frame[pos++] = payload[i];
    }
    frame[pos++] = TELNET_IAC;
    frame[pos++] = TELNET_SE;
    return s->cb.send_raw(s->cb.ctx, frame, pos);
}

static size_t rfc2217_escape_data(
        const uint8_t *in,
        size_t in_len,
        uint8_t *out,
        size_t out_cap) {
    size_t pos = 0U;
    for (size_t i = 0; i < in_len; i++) {
        if (in[i] == TELNET_IAC) {
            if (pos + 2U > out_cap) break;
            out[pos++] = TELNET_IAC;
            out[pos++] = TELNET_IAC;
        } else {
            if (pos + 1U > out_cap) break;
            out[pos++] = in[i];
        }
    }
    return pos;
}

static void rfc2217_init(
        struct rfc2217_session *s,
        const struct serial_line_cfg *initial_cfg,
        const struct rfc2217_callbacks *cb) {
    memset(s, 0, sizeof(*s));
    s->state = RFC_ST_DATA;
    s->line = *initial_cfg;
    s->cb = *cb;
}

static int rfc2217_send_greeting(struct rfc2217_session *s) {
    const uint8_t greeting[] = {
        TELNET_IAC, TELNET_WILL, TELNET_OPT_BINARY,
        TELNET_IAC, TELNET_DO,   TELNET_OPT_BINARY,
        TELNET_IAC, TELNET_WILL, TELNET_OPT_SGA,
        TELNET_IAC, TELNET_DO,   TELNET_OPT_SGA,
        TELNET_IAC, TELNET_WILL, TELNET_OPT_COM_PORT,
        TELNET_IAC, TELNET_DO,   TELNET_OPT_COM_PORT
    };
    s->sent_will_binary = true;
    s->sent_do_binary = true;
    s->sent_will_sga = true;
    s->sent_do_sga = true;
    s->sent_will_comport = true;
    s->sent_do_comport = true;
    return s->cb.send_raw(s->cb.ctx, greeting, sizeof(greeting));
}

static int rfc2217_handle_neg(struct rfc2217_session *s, uint8_t cmd, uint8_t opt) {
    uint8_t reply[3];
    reply[0] = TELNET_IAC;
    reply[2] = opt;

    if (cmd == TELNET_DO) {
        if (opt == TELNET_OPT_BINARY) {
            if (s->sent_will_binary) return 0;
            s->sent_will_binary = true;
            reply[1] = TELNET_WILL;
        } else if (opt == TELNET_OPT_SGA) {
            if (s->sent_will_sga) return 0;
            s->sent_will_sga = true;
            reply[1] = TELNET_WILL;
        } else if (opt == TELNET_OPT_COM_PORT) {
            if (s->sent_will_comport) return 0;
            s->sent_will_comport = true;
            reply[1] = TELNET_WILL;
        } else {
            reply[1] = TELNET_WONT;
        }
        return s->cb.send_raw(s->cb.ctx, reply, 3U);
    }

    if (cmd == TELNET_WILL) {
        if (opt == TELNET_OPT_BINARY) {
            if (s->sent_do_binary) return 0;
            s->sent_do_binary = true;
            reply[1] = TELNET_DO;
        } else if (opt == TELNET_OPT_SGA) {
            if (s->sent_do_sga) return 0;
            s->sent_do_sga = true;
            reply[1] = TELNET_DO;
        } else if (opt == TELNET_OPT_COM_PORT) {
            if (s->sent_do_comport) return 0;
            s->sent_do_comport = true;
            reply[1] = TELNET_DO;
        } else {
            reply[1] = TELNET_DONT;
        }
        return s->cb.send_raw(s->cb.ctx, reply, 3U);
    }

    return 0;
}

static int rfc2217_handle_subneg(struct rfc2217_session *s) {
    if (s->sb_overflow || s->sb_len < 2U || s->sb_buf[0] != TELNET_OPT_COM_PORT) {
        return 0;
    }

    uint8_t cmd = s->sb_buf[1];
    const uint8_t *args = &s->sb_buf[2];
    size_t arg_len = s->sb_len - 2U;

    switch (cmd) {
        case RFC2217_SIGNATURE: {
            const char *sig = "oronix-usb-serial";
            return rfc2217_send_sb_reply(s, RFC2217_SIGNATURE + RFC2217_SERVER_OFFSET,
                                         (const uint8_t *)sig, strlen(sig));
        }
        case RFC2217_SET_BAUDRATE: {
            if (arg_len != 4U) return 0;
            uint32_t baud = read_be32(args);
            if (baud != 0U) {
                struct serial_line_cfg next = s->line;
                next.baud = baud;
                if (s->cb.on_line_cfg && s->cb.on_line_cfg(s->cb.ctx, &next) == 0) {
                    s->line.baud = baud;
                }
            }
            uint8_t resp[4];
            write_be32(resp, s->line.baud);
            return rfc2217_send_sb_reply(s, RFC2217_SET_BAUDRATE + RFC2217_SERVER_OFFSET,
                                         resp, sizeof(resp));
        }
        case RFC2217_SET_DATASIZE: {
            if (arg_len != 1U) return 0;
            uint8_t db = args[0];
            if (db >= 5U && db <= 8U) {
                struct serial_line_cfg next = s->line;
                next.data_bits = db;
                if (s->cb.on_line_cfg && s->cb.on_line_cfg(s->cb.ctx, &next) == 0) {
                    s->line.data_bits = db;
                }
            }
            uint8_t resp = s->line.data_bits;
            return rfc2217_send_sb_reply(s, RFC2217_SET_DATASIZE + RFC2217_SERVER_OFFSET,
                                         &resp, 1U);
        }
        case RFC2217_SET_PARITY: {
            if (arg_len != 1U) return 0;
            uint8_t p = args[0];
            if (p >= 1U && p <= 5U) {
                struct serial_line_cfg next = s->line;
                next.parity = (uint8_t)(p - 1U); /* RFC2217 1..5 -> internal 0..4 */
                if (s->cb.on_line_cfg && s->cb.on_line_cfg(s->cb.ctx, &next) == 0) {
                    s->line.parity = next.parity;
                }
            }
            uint8_t resp = (uint8_t)(s->line.parity + 1U);
            return rfc2217_send_sb_reply(s, RFC2217_SET_PARITY + RFC2217_SERVER_OFFSET,
                                         &resp, 1U);
        }
        case RFC2217_SET_STOPSIZE: {
            if (arg_len != 1U) return 0;
            uint8_t st = args[0];
            if (st >= 1U && st <= 3U) {
                struct serial_line_cfg next = s->line;
                next.stop_bits = st;
                if (s->cb.on_line_cfg && s->cb.on_line_cfg(s->cb.ctx, &next) == 0) {
                    s->line.stop_bits = st;
                }
            }
            uint8_t resp = s->line.stop_bits;
            return rfc2217_send_sb_reply(s, RFC2217_SET_STOPSIZE + RFC2217_SERVER_OFFSET,
                                         &resp, 1U);
        }
        case RFC2217_SET_CONTROL: {
            if (arg_len != 1U) return 0;
            uint8_t c = args[0];
            uint8_t resp = 1U;
            switch (c) {
                case 0:
                case 1:
                case 2:
                case 3:
                    resp = 1U; /* No outbound flow control */
                    break;
                case 4:
                case 6:
                    resp = 6U; /* BREAK OFF */
                    break;
                case 5:
                    resp = 5U; /* BREAK ON ack */
                    break;
                case 7:
                    resp = s->line.dtr ? 8U : 9U;
                    break;
                case 8: /* DTR ON */
                    if (!s->cb.on_modem_ctrl ||
                        s->cb.on_modem_ctrl(s->cb.ctx, true, s->line.rts) == 0) {
                        s->line.dtr = true;
                    }
                    resp = s->line.dtr ? 8U : 9U;
                    break;
                case 9: /* DTR OFF */
                    if (!s->cb.on_modem_ctrl ||
                        s->cb.on_modem_ctrl(s->cb.ctx, false, s->line.rts) == 0) {
                        s->line.dtr = false;
                    }
                    resp = s->line.dtr ? 8U : 9U;
                    break;
                case 10:
                    resp = s->line.rts ? 11U : 12U;
                    break;
                case 11: /* RTS ON */
                    if (!s->cb.on_modem_ctrl ||
                        s->cb.on_modem_ctrl(s->cb.ctx, s->line.dtr, true) == 0) {
                        s->line.rts = true;
                    }
                    resp = s->line.rts ? 11U : 12U;
                    break;
                case 12: /* RTS OFF */
                    if (!s->cb.on_modem_ctrl ||
                        s->cb.on_modem_ctrl(s->cb.ctx, s->line.dtr, false) == 0) {
                        s->line.rts = false;
                    }
                    resp = s->line.rts ? 11U : 12U;
                    break;
                default:
                    resp = 14U; /* No inbound flow control */
                    break;
            }
            return rfc2217_send_sb_reply(s, RFC2217_SET_CONTROL + RFC2217_SERVER_OFFSET,
                                         &resp, 1U);
        }
        case RFC2217_SET_LINESTATE: {
            uint8_t m = (arg_len >= 1U) ? args[0] : 0U;
            return rfc2217_send_sb_reply(s, RFC2217_SET_LINESTATE + RFC2217_SERVER_OFFSET,
                                         &m, 1U);
        }
        case RFC2217_SET_MODEMSTATE: {
            uint8_t m = (arg_len >= 1U) ? args[0] : 0U;
            return rfc2217_send_sb_reply(s, RFC2217_SET_MODEMSTATE + RFC2217_SERVER_OFFSET,
                                         &m, 1U);
        }
        case RFC2217_PURGE_DATA: {
            if (arg_len != 1U) return 0;
            uint8_t m = args[0];
            if (m >= 1U && m <= 3U && s->cb.on_purge) {
                (void)s->cb.on_purge(s->cb.ctx, m);
            }
            return rfc2217_send_sb_reply(s, RFC2217_PURGE_DATA + RFC2217_SERVER_OFFSET,
                                         &m, 1U);
        }
        default:
            return 0;
    }
}

static int rfc2217_feed_input(struct rfc2217_session *s, const uint8_t *buf, size_t len) {
    uint8_t tx_buf[1024];
    size_t tx_pos = 0U;

    for (size_t i = 0; i < len; i++) {
        uint8_t b = buf[i];
        switch (s->state) {
            case RFC_ST_DATA:
                if (b == TELNET_IAC) {
                    if (tx_pos > 0U && s->cb.on_serial_tx) {
                        int rc = s->cb.on_serial_tx(s->cb.ctx, tx_buf, tx_pos);
                        tx_pos = 0U;
                        if (rc < 0) return rc;
                    }
                    s->state = RFC_ST_IAC;
                } else {
                    tx_buf[tx_pos++] = b;
                    if (tx_pos == sizeof(tx_buf)) {
                        int rc = s->cb.on_serial_tx ? s->cb.on_serial_tx(s->cb.ctx, tx_buf, tx_pos) : 0;
                        tx_pos = 0U;
                        if (rc < 0) return rc;
                    }
                }
                break;

            case RFC_ST_IAC:
                if (b == TELNET_IAC) {
                    tx_buf[tx_pos++] = TELNET_IAC;
                    if (tx_pos == sizeof(tx_buf)) {
                        int rc = s->cb.on_serial_tx ? s->cb.on_serial_tx(s->cb.ctx, tx_buf, tx_pos) : 0;
                        tx_pos = 0U;
                        if (rc < 0) return rc;
                    }
                    s->state = RFC_ST_DATA;
                } else if (b == TELNET_WILL || b == TELNET_WONT ||
                           b == TELNET_DO   || b == TELNET_DONT) {
                    s->neg_cmd = b;
                    s->state = RFC_ST_NEG;
                } else if (b == TELNET_SB) {
                    s->sb_len = 0U;
                    s->sb_overflow = false;
                    s->state = RFC_ST_SB;
                } else {
                    s->state = RFC_ST_DATA;
                }
                break;

            case RFC_ST_NEG: {
                int rc = rfc2217_handle_neg(s, s->neg_cmd, b);
                s->state = RFC_ST_DATA;
                if (rc < 0) return rc;
                break;
            }

            case RFC_ST_SB:
                if (b == TELNET_IAC) {
                    s->state = RFC_ST_SB_IAC;
                } else if (s->sb_len < RFC2217_MAX_SB_LEN) {
                    s->sb_buf[s->sb_len++] = b;
                } else {
                    s->sb_overflow = true;
                }
                break;

            case RFC_ST_SB_IAC:
                if (b == TELNET_IAC) {
                    if (s->sb_len < RFC2217_MAX_SB_LEN) {
                        s->sb_buf[s->sb_len++] = TELNET_IAC;
                    } else {
                        s->sb_overflow = true;
                    }
                    s->state = RFC_ST_SB;
                } else if (b == TELNET_SE) {
                    int rc = rfc2217_handle_subneg(s);
                    s->sb_len = 0U;
                    s->sb_overflow = false;
                    s->state = RFC_ST_DATA;
                    if (rc < 0) return rc;
                } else {
                    s->sb_len = 0U;
                    s->sb_overflow = false;
                    s->state = RFC_ST_DATA;
                }
                break;
        }
    }

    if (tx_pos > 0U && s->cb.on_serial_tx) {
        return s->cb.on_serial_tx(s->cb.ctx, tx_buf, tx_pos);
    }
    return 0;
}

/* -------------------------------------------------------------------------
 * 6. Live RFC 2217 TCP Server Runner
 * ------------------------------------------------------------------------- */

static int send_all_fd(int fd, const uint8_t *buf, size_t len) {
    size_t pos = 0U;
    while (pos < len) {
        ssize_t n;
        do {
            n = send(fd, buf + pos, len - pos, MSG_NOSIGNAL);
        } while (n < 0 && errno == EINTR);
        if (n <= 0) return (n < 0) ? -errno : -EPIPE;
        pos += (size_t)n;
    }
    return 0;
}

static bool is_usb_fatal_err(int err) {
    return err == -ENODEV || err == -ESHUTDOWN || err == -ECONNRESET ||
           err == -ENOENT || err == -EBADF;
}

struct rfc2217_client_bridge {
    struct usb_serial_handle *serial;
    int client_fd;
    pthread_mutex_t write_mu;
    volatile int stop_client;
    volatile int usb_fatal;
};

static int rfc2217_bridge_send_raw(void *vctx, const uint8_t *buf, size_t len) {
    struct rfc2217_client_bridge *b = (struct rfc2217_client_bridge *)vctx;
    pthread_mutex_lock(&b->write_mu);
    int rc = send_all_fd(b->client_fd, buf, len);
    pthread_mutex_unlock(&b->write_mu);
    return rc;
}

static int rfc2217_bridge_serial_tx(void *vctx, const uint8_t *buf, size_t len) {
    struct rfc2217_client_bridge *b = (struct rfc2217_client_bridge *)vctx;
    int rc = serial_write_all(b->serial, buf, len);
    if (is_usb_fatal_err(rc)) {
        b->usb_fatal = 1;
    }
    return rc;
}

static int rfc2217_bridge_line_cfg(void *vctx, const struct serial_line_cfg *cfg) {
    struct rfc2217_client_bridge *b = (struct rfc2217_client_bridge *)vctx;
    int rc = serial_set_line_coding(b->serial, cfg);
    if (is_usb_fatal_err(rc)) b->usb_fatal = 1;
    return rc;
}

static int rfc2217_bridge_modem_ctrl(void *vctx, bool dtr, bool rts) {
    struct rfc2217_client_bridge *b = (struct rfc2217_client_bridge *)vctx;
    int rc = serial_set_modem_ctrl(b->serial, dtr, rts);
    if (is_usb_fatal_err(rc)) b->usb_fatal = 1;
    return rc;
}

static int rfc2217_bridge_purge(void *vctx, uint8_t mask) {
    struct rfc2217_client_bridge *b = (struct rfc2217_client_bridge *)vctx;
    int rc = serial_purge(b->serial, mask);
    if (is_usb_fatal_err(rc)) b->usb_fatal = 1;
    return rc;
}

static void *rfc2217_usb_rx_thread(void *arg) {
    struct rfc2217_client_bridge *b = (struct rfc2217_client_bridge *)arg;
    uint8_t rx_buf[USB_BULK_BUF_SIZE];
    uint8_t esc_buf[USB_BULK_BUF_SIZE * 2U];

    while (!b->stop_client && !g_stop_signal) {
        int n = serial_read_chunk(b->serial, rx_buf, sizeof(rx_buf), USB_BULK_IN_TIMEOUT_MS);
        if (n > 0) {
            size_t esc_len = rfc2217_escape_data(rx_buf, (size_t)n, esc_buf, sizeof(esc_buf));
            if (esc_len > 0U) {
                if (rfc2217_bridge_send_raw(b, esc_buf, esc_len) < 0) {
                    b->stop_client = 1;
                    break;
                }
            }
        } else if (n < 0) {
            if (n == -ETIMEDOUT || n == -EAGAIN || n == -EINTR) {
                continue;
            }
            if (is_usb_fatal_err(n)) {
                b->usb_fatal = 1;
                b->stop_client = 1;
                break;
            }
            sleep_ms(10U);
        }
    }
    return NULL;
}

static bool sockaddr_is_loopback(const struct sockaddr *sa) {
    if (!sa) return false;
    if (sa->sa_family == AF_INET) {
        const struct sockaddr_in *s4 = (const struct sockaddr_in *)sa;
        return (ntohl(s4->sin_addr.s_addr) & 0xFF000000U) == 0x7F000000U;
    }
    if (sa->sa_family == AF_INET6) {
        const struct sockaddr_in6 *s6 = (const struct sockaddr_in6 *)sa;
        return IN6_IS_ADDR_LOOPBACK(&s6->sin6_addr) != 0;
    }
    return false;
}

static int rfc2217_listen_socket(
        const char *host,
        uint16_t port,
        bool require_loopback,
        uint16_t *bound_port_out) {
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;

    char port_s[16];
    snprintf(port_s, sizeof(port_s), "%u", (unsigned)port);

    struct addrinfo *res = NULL;
    int gai = getaddrinfo(host, port_s, &hints, &res);
    if (gai != 0 || !res) {
        return -EINVAL;
    }

    int lfd = -1;
    int last_err = EADDRNOTAVAIL;
    for (struct addrinfo *ai = res; ai != NULL; ai = ai->ai_next) {
        if (require_loopback && !sockaddr_is_loopback(ai->ai_addr)) {
            last_err = EACCES;
            continue;
        }
        int fd = socket(ai->ai_family, ai->ai_socktype | SOCK_CLOEXEC, ai->ai_protocol);
        if (fd < 0) {
            last_err = errno;
            continue;
        }
        int one = 1;
        (void)setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        if (bind(fd, ai->ai_addr, ai->ai_addrlen) == 0 && listen(fd, 4) == 0) {
            lfd = fd;
            if (bound_port_out) {
                struct sockaddr_storage ss;
                socklen_t sslen = sizeof(ss);
                if (getsockname(fd, (struct sockaddr *)&ss, &sslen) == 0) {
                    if (ss.ss_family == AF_INET) {
                        *bound_port_out = ntohs(((struct sockaddr_in *)&ss)->sin_port);
                    } else if (ss.ss_family == AF_INET6) {
                        *bound_port_out = ntohs(((struct sockaddr_in6 *)&ss)->sin6_port);
                    }
                }
            }
            break;
        }
        last_err = errno;
        close(fd);
    }

    freeaddrinfo(res);
    return (lfd >= 0) ? lfd : -last_err;
}

static int run_rfc2217_server(
        struct usb_serial_handle *serial,
        int listen_fd,
        volatile int *ext_stop,
        bool accept_once) {
    int usb_fatal = 0;

    while (!g_stop_signal && !(ext_stop && *ext_stop) && !usb_fatal) {
        struct pollfd pfd;
        pfd.fd = listen_fd;
        pfd.events = POLLIN;
        pfd.revents = 0;

        int prc = poll(&pfd, 1, 100);
        if (prc < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (prc == 0) continue;

        int cfd = accept(listen_fd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR || errno == EAGAIN) continue;
            return -errno;
        }
        int cfl = fcntl(cfd, F_GETFD);
        if (cfl >= 0) (void)fcntl(cfd, F_SETFD, cfl | FD_CLOEXEC);
        int one = 1;
        (void)setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));

        struct rfc2217_client_bridge bridge;
        memset(&bridge, 0, sizeof(bridge));
        bridge.serial = serial;
        bridge.client_fd = cfd;
        pthread_mutex_init(&bridge.write_mu, NULL);

        struct rfc2217_callbacks cbs;
        cbs.ctx = &bridge;
        cbs.send_raw = rfc2217_bridge_send_raw;
        cbs.on_serial_tx = rfc2217_bridge_serial_tx;
        cbs.on_line_cfg = rfc2217_bridge_line_cfg;
        cbs.on_modem_ctrl = rfc2217_bridge_modem_ctrl;
        cbs.on_purge = rfc2217_bridge_purge;

        struct serial_line_cfg initial_line = serial_get_line_cfg(serial);
        struct rfc2217_session sess;
        rfc2217_init(&sess, &initial_line, &cbs);
        (void)rfc2217_send_greeting(&sess);

        pthread_t rx_th;
        int th_rc = pthread_create(&rx_th, NULL, rfc2217_usb_rx_thread, &bridge);
        if (th_rc != 0) {
            shutdown(cfd, SHUT_RDWR);
            close(cfd);
            pthread_mutex_destroy(&bridge.write_mu);
            if (accept_once) return -th_rc;
            continue;
        }

        uint8_t in_buf[2048];
        while (!bridge.stop_client && !g_stop_signal && !(ext_stop && *ext_stop)) {
            struct pollfd cpfd;
            cpfd.fd = cfd;
            cpfd.events = POLLIN;
            cpfd.revents = 0;

            int crc = poll(&cpfd, 1, 50);
            if (crc < 0) {
                if (errno == EINTR) continue;
                break;
            }
            if (crc == 0) continue;
            if (cpfd.revents & (POLLERR | POLLNVAL)) break;
            if (cpfd.revents & POLLIN) {
                ssize_t n;
                do {
                    n = recv(cfd, in_buf, sizeof(in_buf), 0);
                } while (n < 0 && errno == EINTR);
                if (n <= 0) break;
                if (rfc2217_feed_input(&sess, in_buf, (size_t)n) < 0) {
                    break;
                }
            } else if (cpfd.revents & POLLHUP) {
                break;
            }
        }

        bridge.stop_client = 1;
        shutdown(cfd, SHUT_RDWR);
        pthread_join(rx_th, NULL);
        close(cfd);
        pthread_mutex_destroy(&bridge.write_mu);

        usb_fatal = bridge.usb_fatal;
        if (accept_once) break;
    }

    return usb_fatal ? -ENODEV : 0;
}

/* -------------------------------------------------------------------------
 * 7. Linux PTY Output Mode Runner
 * ------------------------------------------------------------------------- */

static uint32_t termios_speed_to_baud(speed_t sp) {
    switch (sp) {
        case B300:    return 300U;
        case B1200:   return 1200U;
        case B2400:   return 2400U;
        case B4800:   return 4800U;
        case B9600:   return 9600U;
        case B19200:  return 19200U;
        case B38400:  return 38400U;
        case B57600:  return 57600U;
        case B115200: return 115200U;
        case B230400: return 230400U;
#ifdef B460800
        case B460800: return 460800U;
#endif
#ifdef B500000
        case B500000: return 500000U;
#endif
#ifdef B576000
        case B576000: return 576000U;
#endif
#ifdef B921600
        case B921600: return 921600U;
#endif
#ifdef B1000000
        case B1000000: return 1000000U;
#endif
#ifdef B1500000
        case B1500000: return 1500000U;
#endif
#ifdef B2000000
        case B2000000: return 2000000U;
#endif
        default:      return 0U;
    }
}

static speed_t baud_to_termios_speed(uint32_t baud) {
    switch (baud) {
        case 300U:     return B300;
        case 1200U:    return B1200;
        case 2400U:    return B2400;
        case 4800U:    return B4800;
        case 9600U:    return B9600;
        case 19200U:   return B19200;
        case 38400U:   return B38400;
        case 57600U:   return B57600;
        case 115200U:  return B115200;
        case 230400U:  return B230400;
#ifdef B460800
        case 460800U:  return B460800;
#endif
#ifdef B500000
        case 500000U:  return B500000;
#endif
#ifdef B576000
        case 576000U:  return B576000;
#endif
#ifdef B921600
        case 921600U:  return B921600;
#endif
#ifdef B1000000
        case 1000000U: return B1000000;
#endif
#ifdef B1500000
        case 1500000U: return B1500000;
#endif
#ifdef B2000000
        case 2000000U: return B2000000;
#endif
        default:       return B0;
    }
}

static int pty_open_raw(
        int *master_fd_out,
        char *slave_name_out,
        size_t slave_name_cap,
        uint32_t initial_baud,
        uint32_t *initial_pty_baud_out) {
    int mfd = posix_openpt(O_RDWR | O_NOCTTY);
    if (mfd < 0) return -errno;
    int fl = fcntl(mfd, F_GETFD);
    if (fl >= 0) (void)fcntl(mfd, F_SETFD, fl | FD_CLOEXEC);

    if (grantpt(mfd) != 0 || unlockpt(mfd) != 0) {
        int err = errno;
        close(mfd);
        return -err;
    }

    const char *sname = ptsname(mfd);
    if (!sname || strlen(sname) >= slave_name_cap) {
        close(mfd);
        return -EINVAL;
    }
    snprintf(slave_name_out, slave_name_cap, "%s", sname);

    uint32_t pty_baud = 0U;
    /* Configure raw mode & initial speed on slave so pts line discipline starts raw. */
    int sfd = open(sname, O_RDWR | O_NOCTTY | O_CLOEXEC);
    int cfg_fd = (sfd >= 0) ? sfd : mfd;
    struct termios tio;
    if (tcgetattr(cfg_fd, &tio) == 0) {
        tio.c_iflag &= ~(tcflag_t)(IGNBRK | BRKINT | PARMRK | ISTRIP | INLCR | IGNCR | ICRNL | IXON);
        tio.c_oflag &= ~(tcflag_t)OPOST;
        tio.c_lflag &= ~(tcflag_t)(ECHO | ECHONL | ICANON | ISIG | IEXTEN);
        tio.c_cflag &= ~(tcflag_t)(CSIZE | PARENB);
        tio.c_cflag |= CS8;
        tio.c_cc[VMIN] = 1;
        tio.c_cc[VTIME] = 0;
        speed_t sp = baud_to_termios_speed(initial_baud);
        if (sp != B0) {
            cfsetispeed(&tio, sp);
            cfsetospeed(&tio, sp);
        }
        (void)tcsetattr(cfg_fd, TCSANOW, &tio);
        if (tcgetattr(cfg_fd, &tio) == 0) {
            pty_baud = termios_speed_to_baud(cfgetospeed(&tio));
        }
    }
    if (sfd >= 0) close(sfd);

    if (initial_pty_baud_out) *initial_pty_baud_out = pty_baud;
    *master_fd_out = mfd;
    return 0;
}

static int pty_create_symlink(const char *slave_name, const char *symlink_path) {
    if (!slave_name || !*slave_name || !symlink_path || !*symlink_path) {
        return -EINVAL;
    }
    if (symlink(slave_name, symlink_path) == 0) {
        return 0;
    }
    if (errno != EEXIST) {
        return -errno;
    }
    struct stat st;
    if (lstat(symlink_path, &st) != 0) {
        return -errno;
    }
    if (!S_ISLNK(st.st_mode)) {
        return -EEXIST;
    }
    if (unlink(symlink_path) != 0) {
        return -errno;
    }
    if (symlink(slave_name, symlink_path) != 0) {
        return -errno;
    }
    return 0;
}

/* Remove symlink_path ONLY if it is still a symlink pointing to expected_target. */
static void pty_remove_owned_symlink(const char *symlink_path, const char *expected_target) {
    if (!symlink_path || !expected_target) return;
    struct stat st;
    if (lstat(symlink_path, &st) != 0 || !S_ISLNK(st.st_mode)) {
        return;
    }
    char target[PATH_MAX];
    ssize_t n = readlink(symlink_path, target, sizeof(target) - 1U);
    if (n <= 0) return;
    target[n] = '\0';
    if (strcmp(target, expected_target) == 0) {
        (void)unlink(symlink_path);
    }
}

/*
 * Decide whether the token immediately after `--pty` looks like a USB device
 * argument rather than a PTY symlink path. Uses lstat() (never stat()) so a
 * stale symlink pointing to /dev/pts/N is NOT misclassified as a char device.
 */
static bool pty_arg_looks_like_device(const char *nxt, const char *env_fd_str) {
    if (!nxt || !*nxt) return true;
    if (nxt[0] == '-') return true;
    if (strncmp(nxt, "/dev/bus/usb/", 13) == 0) return true;
    if (env_fd_str && env_fd_str[0] != '\0' && strcmp(nxt, env_fd_str) == 0) return true;
    struct stat st;
    if (lstat(nxt, &st) == 0 && S_ISCHR(st.st_mode)) return true;
    return false;
}

struct pty_bridge_ctx {
    struct usb_serial_handle *serial;
    int master_fd;
    volatile int *ext_stop;
    volatile int stop_flag;
    volatile int usb_fatal;
};

static int write_all_pty(int fd, const uint8_t *buf, size_t len,
                         volatile int *stop_flag, volatile int *ext_stop) {
    size_t pos = 0U;
    while (pos < len && !g_stop_signal && !(*stop_flag) && !(ext_stop && *ext_stop)) {
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        int prc = poll(&pfd, 1, 50);
        if (prc < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (prc == 0) continue;
        if (pfd.revents & (POLLERR | POLLNVAL)) return -EIO;
        if (pfd.revents & POLLOUT) {
            ssize_t n = write(fd, buf + pos, len - pos);
            if (n < 0) {
                if (errno == EINTR) continue;
                if (errno == EAGAIN || errno == EIO) {
                    sleep_ms(10U);
                    continue;
                }
                return -errno;
            }
            pos += (size_t)n;
        }
    }
    return 0;
}

static void *pty_usb_rx_thread(void *arg) {
    struct pty_bridge_ctx *ctx = (struct pty_bridge_ctx *)arg;
    uint8_t buf[USB_BULK_BUF_SIZE];

    while (!ctx->stop_flag && !g_stop_signal && !(ctx->ext_stop && *ctx->ext_stop)) {
        int n = serial_read_chunk(ctx->serial, buf, sizeof(buf), USB_BULK_IN_TIMEOUT_MS);
        if (n > 0) {
            if (write_all_pty(ctx->master_fd, buf, (size_t)n, &ctx->stop_flag, ctx->ext_stop) < 0) {
                break;
            }
        } else if (n < 0) {
            if (n == -ETIMEDOUT || n == -EAGAIN || n == -EINTR) continue;
            if (is_usb_fatal_err(n)) {
                ctx->usb_fatal = 1;
                ctx->stop_flag = 1;
                break;
            }
            sleep_ms(10U);
        }
    }
    return NULL;
}

static int run_pty_bridge(
        struct usb_serial_handle *serial,
        int master_fd,
        uint32_t initial_pty_baud,
        volatile int *ext_stop) {
    struct pty_bridge_ctx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.serial = serial;
    ctx.master_fd = master_fd;
    ctx.ext_stop = ext_stop;

    uint32_t last_pty_baud = initial_pty_baud;
    if (last_pty_baud == 0U) {
        struct termios init_tio;
        if (tcgetattr(master_fd, &init_tio) == 0) {
            last_pty_baud = termios_speed_to_baud(cfgetospeed(&init_tio));
        }
    }

    pthread_t rx_th;
    int th_rc = pthread_create(&rx_th, NULL, pty_usb_rx_thread, &ctx);
    if (th_rc != 0) {
        return -th_rc;
    }

    uint8_t tx_buf[2048];
    while (!ctx.stop_flag && !g_stop_signal && !(ext_stop && *ext_stop)) {
        struct pollfd pfd;
        pfd.fd = master_fd;
        pfd.events = POLLIN;
        pfd.revents = 0;

        int prc = poll(&pfd, 1, 50);
        if (prc < 0) {
            if (errno == EINTR) continue;
            break;
        }

        /* Propagate slave baudrate changes (e.g., stty / minicom) to USB chip. */
        struct termios cur_tio;
        if (tcgetattr(master_fd, &cur_tio) == 0) {
            uint32_t cur_baud = termios_speed_to_baud(cfgetospeed(&cur_tio));
            if (cur_baud != 0U && cur_baud != last_pty_baud) {
                last_pty_baud = cur_baud;
                (void)serial_set_baud(serial, cur_baud);
            }
        }

        if (prc == 0) continue;

        if (pfd.revents & POLLIN) {
            ssize_t n = read(master_fd, tx_buf, sizeof(tx_buf));
            if (n > 0) {
                int rc = serial_write_all(serial, tx_buf, (size_t)n);
                if (is_usb_fatal_err(rc)) {
                    ctx.usb_fatal = 1;
                    break;
                }
            } else if (n < 0 && errno != EINTR && errno != EAGAIN) {
                /* EIO happens transiently when last PTY slave closes. */
                sleep_ms(20U);
            }
        } else if (pfd.revents & POLLHUP) {
            /* No slave currently open: wait cleanly without busy-looping. */
            sleep_ms(20U);
        }
    }

    ctx.stop_flag = 1;
    pthread_join(rx_th, NULL);
    return ctx.usb_fatal ? -ENODEV : 0;
}

/* -------------------------------------------------------------------------
 * 8. CLI Argument Parsing & Main Entrypoint
 * ------------------------------------------------------------------------- */

static bool is_all_digits(const char *s) {
    if (!s || !*s) return false;
    for (const char *p = s; *p != '\0'; p++) {
        if (*p < '0' || *p > '9') return false;
    }
    return true;
}

static bool parse_nonneg_int(const char *s, int *out) {
    if (!is_all_digits(s)) return false;
    errno = 0;
    char *end = NULL;
    long v = strtol(s, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v < 0 || v > INT_MAX) return false;
    *out = (int)v;
    return true;
}

static bool parse_u32_range(const char *s, uint32_t min_v, uint32_t max_v, uint32_t *out) {
    if (!is_all_digits(s)) return false;
    errno = 0;
    char *end = NULL;
    unsigned long v = strtoul(s, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v < min_v || v > max_v) return false;
    *out = (uint32_t)v;
    return true;
}

#ifndef ORONIX_USB_SERIAL_TEST
static void print_usage(FILE *out) {
    fprintf(out,
        "Usage:\n"
        "  oronix-usb-serial [options] --rfc2217 [host:]port [--allow-non-loopback] [<dev>|--fd N]\n"
        "  oronix-usb-serial [options] --pty [symlink_path] [<dev>|--fd N]\n"
        "  oronix-usb-serial -h | --help | -V | --version\n"
        "\n"
        "Options:\n"
        "  --driver <name>       auto (default), cdc, ch340, cp210x, ftdi, pl2303\n"
        "  --interface <N>       Select USB interface number explicitly\n"
        "  --baud <rate>         Initial baud rate (default: 115200)\n"
        "  --dtr <0|1>           Initial DTR state (default: 0)\n"
        "  --rts <0|1>           Initial RTS state (default: 0)\n"
        "  --fd <N>              Use open usbfs file descriptor N (default: $ORONIX_USB_FD)\n"
        "  --rfc2217 [host:]port Start RFC 2217 TCP server (default host: 127.0.0.1)\n"
        "  --allow-non-loopback  Permit binding --rfc2217 to non-loopback address\n"
        "  --pty [symlink]       Expose raw Linux PTY (and optional symlink path)\n"
        "\n"
        "Examples:\n"
        "  oronix-usb-serial --rfc2217 4000 /dev/bus/usb/001/002\n"
        "  esptool.py --port rfc2217://127.0.0.1:4000 chip_id\n"
        "  oronix-usb -e oronix-usb-serial --pty /tmp/ttyUSB0 /dev/bus/usb/001/002\n");
}

int main(int argc, char **argv) {
    enum serial_driver_type driver = DRV_AUTO;
    int forced_iface = -1;
    uint32_t baud = 115200U;
    bool dtr = false;
    bool rts = false;
    bool mode_rfc2217 = false;
    bool mode_pty = false;
    bool allow_non_loopback = false;
    const char *rfc2217_spec = NULL;
    const char *pty_symlink = NULL;
    int explicit_fd = -1;
    const char *dev_path = NULL;
    const char *env_fd_str = getenv("ORONIX_USB_FD");

    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (strcmp(arg, "-h") == 0 || strcmp(arg, "--help") == 0) {
            print_usage(stdout);
            return 0;
        } else if (strcmp(arg, "-V") == 0 || strcmp(arg, "--version") == 0) {
            printf("oronix-usb-serial %s\n", ORONIX_USB_SERIAL_VERSION);
            return 0;
        } else if (strcmp(arg, "--driver") == 0) {
            if (i + 1 >= argc || !parse_driver_name(argv[i + 1], &driver)) {
                fprintf(stderr, "oronix-usb-serial: invalid --driver value\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--driver=", 9) == 0) {
            if (!parse_driver_name(arg + 9, &driver)) {
                fprintf(stderr, "oronix-usb-serial: invalid --driver value\n");
                return 2;
            }
        } else if (strcmp(arg, "--interface") == 0) {
            if (i + 1 >= argc || !parse_nonneg_int(argv[i + 1], &forced_iface) || forced_iface > 255) {
                fprintf(stderr, "oronix-usb-serial: invalid --interface value\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--interface=", 12) == 0) {
            if (!parse_nonneg_int(arg + 12, &forced_iface) || forced_iface > 255) {
                fprintf(stderr, "oronix-usb-serial: invalid --interface value\n");
                return 2;
            }
        } else if (strcmp(arg, "--baud") == 0) {
            if (i + 1 >= argc || !parse_u32_range(argv[i + 1], 50U, 12000000U, &baud)) {
                fprintf(stderr, "oronix-usb-serial: invalid --baud value\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--baud=", 7) == 0) {
            if (!parse_u32_range(arg + 7, 50U, 12000000U, &baud)) {
                fprintf(stderr, "oronix-usb-serial: invalid --baud value\n");
                return 2;
            }
        } else if (strcmp(arg, "--dtr") == 0) {
            uint32_t v = 0;
            if (i + 1 >= argc || !parse_u32_range(argv[i + 1], 0U, 1U, &v)) {
                fprintf(stderr, "oronix-usb-serial: --dtr requires 0 or 1\n");
                return 2;
            }
            dtr = (v != 0U);
            i++;
        } else if (strncmp(arg, "--dtr=", 6) == 0) {
            uint32_t v = 0;
            if (!parse_u32_range(arg + 6, 0U, 1U, &v)) {
                fprintf(stderr, "oronix-usb-serial: --dtr requires 0 or 1\n");
                return 2;
            }
            dtr = (v != 0U);
        } else if (strcmp(arg, "--rts") == 0) {
            uint32_t v = 0;
            if (i + 1 >= argc || !parse_u32_range(argv[i + 1], 0U, 1U, &v)) {
                fprintf(stderr, "oronix-usb-serial: --rts requires 0 or 1\n");
                return 2;
            }
            rts = (v != 0U);
            i++;
        } else if (strncmp(arg, "--rts=", 6) == 0) {
            uint32_t v = 0;
            if (!parse_u32_range(arg + 6, 0U, 1U, &v)) {
                fprintf(stderr, "oronix-usb-serial: --rts requires 0 or 1\n");
                return 2;
            }
            rts = (v != 0U);
        } else if (strcmp(arg, "--fd") == 0) {
            if (i + 1 >= argc || !parse_nonneg_int(argv[i + 1], &explicit_fd)) {
                fprintf(stderr, "oronix-usb-serial: --fd requires a non-negative integer\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--fd=", 5) == 0) {
            if (!parse_nonneg_int(arg + 5, &explicit_fd)) {
                fprintf(stderr, "oronix-usb-serial: --fd requires a non-negative integer\n");
                return 2;
            }
        } else if (strcmp(arg, "--allow-non-loopback") == 0) {
            allow_non_loopback = true;
        } else if (strcmp(arg, "--rfc2217") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "oronix-usb-serial: --rfc2217 requires [host:]port\n");
                return 2;
            }
            mode_rfc2217 = true;
            rfc2217_spec = argv[++i];
        } else if (strncmp(arg, "--rfc2217=", 10) == 0) {
            mode_rfc2217 = true;
            rfc2217_spec = arg + 10;
        } else if (strcmp(arg, "--pty") == 0) {
            mode_pty = true;
            if (i + 1 < argc) {
                const char *nxt = argv[i + 1];
                if (!pty_arg_looks_like_device(nxt, env_fd_str)) {
                    pty_symlink = nxt;
                    i++;
                }
            }
        } else if (strncmp(arg, "--pty=", 6) == 0) {
            mode_pty = true;
            if (arg[6] != '\0') pty_symlink = arg + 6;
        } else if (arg[0] == '-') {
            fprintf(stderr, "oronix-usb-serial: unknown option: %s\n", arg);
            print_usage(stderr);
            return 2;
        } else if (!dev_path) {
            dev_path = arg;
        } else {
            fprintf(stderr, "oronix-usb-serial: unexpected argument: %s\n", arg);
            return 2;
        }
    }

    if ((mode_rfc2217 && mode_pty) || (!mode_rfc2217 && !mode_pty)) {
        fprintf(stderr, "oronix-usb-serial: specify exactly one of --rfc2217 or --pty\n");
        print_usage(stderr);
        return 2;
    }

    char bind_host[128] = {0};
    uint16_t bind_port = 0U;
    if (mode_rfc2217) {
        int brc = rfc2217_parse_bind_spec(rfc2217_spec, allow_non_loopback, false,
                                          bind_host, sizeof(bind_host), &bind_port);
        if (brc == -EACCES) {
            fprintf(stderr,
                "oronix-usb-serial: refusing to bind non-loopback address '%s' "
                "(pass --allow-non-loopback to override)\n",
                rfc2217_spec);
            return 2;
        }
        if (brc != 0) {
            fprintf(stderr, "oronix-usb-serial: invalid --rfc2217 address/port: %s\n", rfc2217_spec);
            return 2;
        }
    }

    /* Resolve USB FD from --fd, positional arg (path or inherited FD), or $ORONIX_USB_FD. */
    int usb_fd = -1;
    bool owns_usb_fd = false;
    if (explicit_fd >= 0) {
        usb_fd = explicit_fd;
    } else if (dev_path != NULL) {
        int parsed_fd = -1;
        if (is_all_digits(dev_path) &&
            ((env_fd_str && strcmp(dev_path, env_fd_str) == 0) || access(dev_path, F_OK) != 0) &&
            parse_nonneg_int(dev_path, &parsed_fd)) {
            usb_fd = parsed_fd;
        } else {
            usb_fd = open(dev_path, O_RDWR | O_CLOEXEC);
            if (usb_fd < 0) {
                fprintf(stderr, "oronix-usb-serial: cannot open %s: %s\n",
                        dev_path, strerror(errno));
                return 1;
            }
            owns_usb_fd = true;
        }
    } else if (env_fd_str && env_fd_str[0] != '\0') {
        if (!parse_nonneg_int(env_fd_str, &usb_fd)) {
            fprintf(stderr, "oronix-usb-serial: invalid ORONIX_USB_FD: %s\n", env_fd_str);
            return 2;
        }
    } else {
        fprintf(stderr, "oronix-usb-serial: missing USB device path, --fd, or ORONIX_USB_FD\n");
        print_usage(stderr);
        return 2;
    }

    uint8_t desc_buf[USB_MAX_DESC_BYTES];
    ssize_t desc_len = read_usbfs_descriptors(usb_fd, desc_buf, sizeof(desc_buf));
    if (desc_len < 18) {
        fprintf(stderr, "oronix-usb-serial: failed to read USB descriptors: %s\n",
                desc_len < 0 ? strerror((int)(-desc_len)) : "short descriptor");
        if (owns_usb_fd) close(usb_fd);
        return 1;
    }

    struct usb_parsed_desc parsed;
    if (usb_parse_descriptors(desc_buf, (size_t)desc_len, &parsed) != 0) {
        fprintf(stderr, "oronix-usb-serial: malformed USB descriptor stream\n");
        if (owns_usb_fd) close(usb_fd);
        return 1;
    }

    struct usb_serial_device_cfg dev_cfg;
    if (usb_serial_probe_device(&parsed, driver, forced_iface, &dev_cfg) != 0) {
        fprintf(stderr,
            "oronix-usb-serial: unsupported USB serial device %04x:%04x (try --driver)\n",
            parsed.vid, parsed.pid);
        if (owns_usb_fd) close(usb_fd);
        return 1;
    }

    struct usbfs_ctx uctx;
    uctx.fd = usb_fd;

    struct usb_serial_handle serial;
    memset(&serial, 0, sizeof(serial));
    serial.transport = make_usbfs_transport(&uctx);
    serial.dev = dev_cfg;
    serial.line.baud = baud;
    serial.line.data_bits = 8U;
    serial.line.parity = PARITY_NONE;
    serial.line.stop_bits = STOP_1;
    serial.line.dtr = dtr;
    serial.line.rts = rts;
    pthread_mutex_init(&serial.io_mu, NULL);

    int rc = serial_init_device(&serial);
    if (rc < 0) {
        fprintf(stderr, "oronix-usb-serial: failed to claim/initialize %04x:%04x (%s): %s\n",
                dev_cfg.vid, dev_cfg.pid, driver_name(dev_cfg.driver), strerror(-rc));
        pthread_mutex_destroy(&serial.io_mu);
        if (owns_usb_fd) close(usb_fd);
        return 1;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = handle_stop_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    int exit_code = 0;
    if (mode_rfc2217) {
        uint16_t actual_port = bind_port;
        int lfd = rfc2217_listen_socket(bind_host, bind_port, !allow_non_loopback, &actual_port);
        if (lfd < 0) {
            fprintf(stderr, "oronix-usb-serial: failed to bind %s:%u: %s\n",
                    bind_host, (unsigned)bind_port, strerror(-lfd));
            exit_code = 1;
        } else {
            fprintf(stderr,
                "oronix-usb-serial: %04x:%04x driver=%s if=%d/%d ep=0x%02x/0x%02x -> rfc2217://%s:%u\n",
                dev_cfg.vid, dev_cfg.pid, driver_name(dev_cfg.driver),
                dev_cfg.ctrl_iface, dev_cfg.data_iface,
                dev_cfg.bulk_in_ep, dev_cfg.bulk_out_ep,
                bind_host, (unsigned)actual_port);
            fflush(stderr);
            int srv_rc = run_rfc2217_server(&serial, lfd, NULL, false);
            close(lfd);
            if (srv_rc < 0 && !g_stop_signal) {
                fprintf(stderr, "oronix-usb-serial: USB device disconnected\n");
                exit_code = 1;
            }
        }
    } else {
        int mfd = -1;
        char slave_name[128] = {0};
        uint32_t initial_pty_baud = 0U;
        int prc = pty_open_raw(&mfd, slave_name, sizeof(slave_name), baud, &initial_pty_baud);
        if (prc < 0) {
            fprintf(stderr, "oronix-usb-serial: failed to allocate PTY: %s\n", strerror(-prc));
            exit_code = 1;
        } else {
            bool created_link = false;
            if (pty_symlink != NULL) {
                int lrc = pty_create_symlink(slave_name, pty_symlink);
                if (lrc < 0) {
                    fprintf(stderr, "oronix-usb-serial: failed to create symlink %s: %s\n",
                            pty_symlink, strerror(-lrc));
                    close(mfd);
                    exit_code = 1;
                    goto cleanup;
                }
                created_link = true;
            }
            printf("%s\n", slave_name);
            fflush(stdout);
            fprintf(stderr,
                "oronix-usb-serial: %04x:%04x driver=%s baud=%u -> %s%s%s%s\n",
                dev_cfg.vid, dev_cfg.pid, driver_name(dev_cfg.driver), baud,
                slave_name,
                created_link ? " (symlink " : "",
                created_link ? pty_symlink : "",
                created_link ? ")" : "");
            fflush(stderr);

            int brc = run_pty_bridge(&serial, mfd, initial_pty_baud, NULL);
            if (created_link) {
                pty_remove_owned_symlink(pty_symlink, slave_name);
            }
            close(mfd);
            if (brc < 0 && !g_stop_signal) {
                fprintf(stderr, "oronix-usb-serial: USB device disconnected\n");
                exit_code = 1;
            }
        }
    }

cleanup:
    serial_close_device(&serial);
    pthread_mutex_destroy(&serial.io_mu);
    if (owns_usb_fd) close(usb_fd);
    return exit_code;
}
#endif /* ORONIX_USB_SERIAL_TEST */
