/*
 * oronix-usb-flash - Standalone zero-dependency Linux userspace USB Mass
 * Storage (SCSI Bulk-Only Transport / BOT) inspector, reader, and raw image
 * flasher for Oronix UsbBridge.
 *
 * Pure C11 + Linux kernel <linux/usbdevice_fs.h>. Zero third-party libraries.
 *
 * Modes:
 *   --info  [<dev>|--fd N]  (default, read-only; reattaches kernel driver)
 *   --read  [<dev>|--fd N] --out <file> [--offset-blocks N] [--count-blocks N]
 *   --write [<dev>|--fd N] --in <image> --yes-overwrite-device [--verify]
 *                          [--offset-blocks N]
 */
#define _POSIX_C_SOURCE 200809L
#define _FILE_OFFSET_BITS 64

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/usbdevice_fs.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#define ORONIX_USB_FLASH_VERSION "1.0.0"

#define USB_DESC_DEVICE          0x01U
#define USB_DESC_CONFIG          0x02U
#define USB_DESC_INTERFACE       0x04U
#define USB_DESC_ENDPOINT        0x05U

#define USB_CLASS_MASS_STORAGE   0x08U
#define USB_SUBCLASS_SCSI        0x06U
#define USB_PROTO_BOT            0x50U

#define USB_MAX_DESC_BYTES       16384U
#define USB_MAX_INTERFACES       32U

/* USB Mass Storage BOT constants */
#define BOT_CBW_SIGNATURE        0x43425355U /* "USBC" LE */
#define BOT_CSW_SIGNATURE        0x53425355U /* "USBS" LE */
#define BOT_CBW_LEN              31U
#define BOT_CSW_LEN              13U
#define BOT_FLAG_DATA_OUT        0x00U
#define BOT_FLAG_DATA_IN         0x80U

#define BOT_CSW_PASSED           0x00U
#define BOT_CSW_FAILED           0x01U
#define BOT_CSW_PHASE_ERROR      0x02U

/* SCSI opcodes */
#define SCSI_OP_TEST_UNIT_READY  0x00U
#define SCSI_OP_REQUEST_SENSE    0x03U
#define SCSI_OP_INQUIRY          0x12U
#define SCSI_OP_READ_CAP_10      0x25U
#define SCSI_OP_READ_10          0x28U
#define SCSI_OP_WRITE_10         0x2AU
#define SCSI_OP_SYNC_CACHE_10    0x35U
#define SCSI_OP_READ_16          0x88U
#define SCSI_OP_WRITE_16         0x8AU
#define SCSI_OP_SERVICE_ACT_IN   0x9EU
#define SCSI_SAI_READ_CAP_16     0x10U

#define SCSI_SENSE_NO_SENSE      0x00U
#define SCSI_SENSE_NOT_READY     0x02U
#define SCSI_SENSE_MEDIUM_ERR    0x03U
#define SCSI_SENSE_HARDWARE_ERR  0x04U
#define SCSI_SENSE_ILLEGAL_REQ   0x05U
#define SCSI_SENSE_UNIT_ATTN     0x06U
#define SCSI_SENSE_DATA_PROTECT  0x07U

#define FLASH_MAX_CHUNK_BYTES    65536U /* 64 KiB bounded USB BOT transfer */
#define BOT_CMD_TIMEOUT_MS       10000U
#define BOT_DATA_TIMEOUT_MS      30000U

struct bot_cbw {
    uint32_t signature;
    uint32_t tag;
    uint32_t data_len;
    uint8_t  flags;
    uint8_t  lun;
    uint8_t  cb_len;
    uint8_t  cb[16];
};

struct bot_csw {
    uint32_t signature;
    uint32_t tag;
    uint32_t residue;
    uint8_t  status;
};

struct scsi_sense {
    uint8_t response_code;
    uint8_t sense_key;
    uint8_t asc;
    uint8_t ascq;
    bool    valid;
};

struct scsi_inquiry_info {
    uint8_t peripheral_type;
    bool    removable;
    char    vendor[9];
    char    product[17];
    char    revision[5];
};

struct scsi_capacity_info {
    uint64_t total_blocks;
    uint32_t block_size;
    uint64_t total_bytes;
    bool     used_rc16;
};

struct msc_bot_device_cfg {
    uint16_t vid;
    uint16_t pid;
    int      iface_num;
    uint8_t  bulk_in_ep;
    uint16_t bulk_in_mps;
    uint8_t  bulk_out_ep;
    uint16_t bulk_out_mps;
};

struct bot_transport {
    void *ctx;
    int (*control_transfer)(void *ctx, uint8_t bmRequestType, uint8_t bRequest,
                            uint16_t wValue, uint16_t wIndex,
                            void *data, uint16_t wLength, unsigned int timeout_ms);
    int (*bulk_transfer)(void *ctx, uint8_t ep, void *data, int length,
                         unsigned int timeout_ms);
    int (*clear_halt)(void *ctx, uint8_t ep);
    int (*disconnect_and_claim)(void *ctx, int iface);
    int (*release_interface)(void *ctx, int iface, bool reattach);
};

struct bot_handle {
    struct bot_transport transport;
    struct msc_bot_device_cfg dev;
    uint8_t  lun;
    uint32_t next_tag;
    bool     claimed;
};

/* -------------------------------------------------------------------------
 * Byte-Order & Small Utility Helpers
 * ------------------------------------------------------------------------- */

static uint16_t rd_le16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t rd_le32(const uint8_t *p) {
    return (uint32_t)p[0] |
           ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void wr_le32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
    p[2] = (uint8_t)((v >> 16) & 0xFFU);
    p[3] = (uint8_t)((v >> 24) & 0xFFU);
}

static uint32_t rd_be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) |
           ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8)  |
           (uint32_t)p[3];
}

static uint64_t rd_be64(const uint8_t *p) {
    return ((uint64_t)rd_be32(p) << 32) | (uint64_t)rd_be32(p + 4);
}

static void wr_be16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)((v >> 8) & 0xFFU);
    p[1] = (uint8_t)(v & 0xFFU);
}

static void wr_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)((v >> 24) & 0xFFU);
    p[1] = (uint8_t)((v >> 16) & 0xFFU);
    p[2] = (uint8_t)((v >> 8) & 0xFFU);
    p[3] = (uint8_t)(v & 0xFFU);
}

static void wr_be64(uint8_t *p, uint64_t v) {
    wr_be32(p, (uint32_t)(v >> 32));
    wr_be32(p + 4, (uint32_t)(v & 0xFFFFFFFFULL));
}

static void flash_sleep_ms(unsigned int ms) {
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000U);
    ts.tv_nsec = (long)((ms % 1000U) * 1000000UL);
    while (nanosleep(&ts, &ts) < 0 && errno == EINTR) {}
}

static const char *sense_key_name(uint8_t sk) {
    switch (sk & 0x0FU) {
        case 0x00: return "No Sense";
        case 0x01: return "Recovered Error";
        case 0x02: return "Not Ready";
        case 0x03: return "Medium Error";
        case 0x04: return "Hardware Error";
        case 0x05: return "Illegal Request";
        case 0x06: return "Unit Attention";
        case 0x07: return "Data Protect (Write Protected)";
        case 0x0B: return "Aborted Command";
        default:   return "Unknown";
    }
}

/* -------------------------------------------------------------------------
 * 1. USB Mass Storage BOT Descriptor Discovery
 * ------------------------------------------------------------------------- */

static int msc_bot_parse_descriptors(
        const uint8_t *buf,
        size_t len,
        int forced_iface,
        struct msc_bot_device_cfg *out) {
    if (!buf || !out || len < 18U) return -EINVAL;
    memset(out, 0, sizeof(*out));
    if (buf[0] < 18U || buf[1] != USB_DESC_DEVICE || buf[0] > len) return -EINVAL;

    uint16_t vid = rd_le16(buf + 8);
    uint16_t pid = rd_le16(buf + 10);

    size_t pos = buf[0];
    int config_seen = 0;
    bool in_bot_iface = false;
    struct msc_bot_device_cfg cur;
    memset(&cur, 0, sizeof(cur));

    while (pos + 2U <= len) {
        uint8_t dlen = buf[pos];
        uint8_t dtype = buf[pos + 1U];
        if (dlen < 2U || pos + dlen > len) break;
        const uint8_t *p = buf + pos;

        if (dtype == USB_DESC_CONFIG) {
            if (config_seen > 0) break;
            config_seen++;
            in_bot_iface = false;
        } else if (dtype == USB_DESC_INTERFACE && dlen >= 9U) {
            /* Commit previously discovered BOT interface if complete */
            if (in_bot_iface && cur.bulk_in_ep && cur.bulk_out_ep) {
                *out = cur;
                return 0;
            }
            uint8_t if_num = p[2];
            uint8_t alt    = p[3];
            uint8_t cls    = p[5];
            uint8_t sub    = p[6];
            uint8_t proto  = p[7];
            if (alt == 0U &&
                cls == USB_CLASS_MASS_STORAGE &&
                sub == USB_SUBCLASS_SCSI &&
                proto == USB_PROTO_BOT &&
                (forced_iface < 0 || (int)if_num == forced_iface)) {
                memset(&cur, 0, sizeof(cur));
                cur.vid = vid;
                cur.pid = pid;
                cur.iface_num = (int)if_num;
                in_bot_iface = true;
            } else {
                in_bot_iface = false;
            }
        } else if (dtype == USB_DESC_ENDPOINT && dlen >= 7U && in_bot_iface) {
            uint8_t ep_addr = p[2];
            uint8_t attrs = p[3] & 0x03U;
            uint16_t mps = (uint16_t)(rd_le16(p + 4) & 0x07FFU);
            if (mps == 0U) mps = 64U;
            if (attrs == 0x02U) {
                if ((ep_addr & 0x80U) != 0U && cur.bulk_in_ep == 0U) {
                    cur.bulk_in_ep = ep_addr;
                    cur.bulk_in_mps = mps;
                } else if ((ep_addr & 0x80U) == 0U && cur.bulk_out_ep == 0U) {
                    cur.bulk_out_ep = ep_addr;
                    cur.bulk_out_mps = mps;
                }
            }
        }
        pos += dlen;
    }

    if (in_bot_iface && cur.bulk_in_ep && cur.bulk_out_ep) {
        *out = cur;
        return 0;
    }
    return -ENODEV;
}

static ssize_t flash_read_usbfs_descriptors(int fd, uint8_t *buf, size_t cap) {
    size_t total = 0U;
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

/* -------------------------------------------------------------------------
 * 2. CBW / CSW Serialization & Strict Validation
 * ------------------------------------------------------------------------- */

static int bot_encode_cbw(const struct bot_cbw *cbw, uint8_t out[BOT_CBW_LEN]) {
    if (!cbw || !out) return -EINVAL;
    if (cbw->cb_len < 1U || cbw->cb_len > 16U) return -EINVAL;
    if (cbw->lun > 15U) return -EINVAL;
    if (cbw->flags != BOT_FLAG_DATA_OUT && cbw->flags != BOT_FLAG_DATA_IN) return -EINVAL;

    memset(out, 0, BOT_CBW_LEN);
    wr_le32(out + 0, cbw->signature ? cbw->signature : BOT_CBW_SIGNATURE);
    wr_le32(out + 4, cbw->tag);
    wr_le32(out + 8, cbw->data_len);
    out[12] = cbw->flags;
    out[13] = cbw->lun & 0x0FU;
    out[14] = cbw->cb_len;
    memcpy(out + 15, cbw->cb, cbw->cb_len);
    return 0;
}

static int bot_decode_and_validate_csw(
        const uint8_t in[BOT_CSW_LEN],
        uint32_t expected_tag,
        uint32_t expected_data_len,
        struct bot_csw *out) {
    if (!in || !out) return -EINVAL;
    out->signature = rd_le32(in + 0);
    out->tag       = rd_le32(in + 4);
    out->residue   = rd_le32(in + 8);
    out->status    = in[12];

    if (out->signature != BOT_CSW_SIGNATURE) return -EPROTO;
    if (out->tag != expected_tag) return -EPROTO;
    if (out->status > BOT_CSW_PHASE_ERROR) return -EPROTO;
    if (out->status != BOT_CSW_PHASE_ERROR && out->residue > expected_data_len) {
        return -EPROTO;
    }
    return 0;
}

/* -------------------------------------------------------------------------
 * 3. SCSI Response Parsers & Range Overflow Guards
 * ------------------------------------------------------------------------- */

static void trim_ascii_field(const uint8_t *src, size_t len, char *dst, size_t dst_cap) {
    size_t n = (len < dst_cap - 1U) ? len : (dst_cap - 1U);
    for (size_t i = 0; i < n; i++) {
        uint8_t c = src[i];
        dst[i] = (c >= 0x20U && c <= 0x7EU) ? (char)c : ' ';
    }
    dst[n] = '\0';
    while (n > 0U && dst[n - 1U] == ' ') {
        dst[--n] = '\0';
    }
}

static int scsi_parse_inquiry(const uint8_t *buf, size_t len, struct scsi_inquiry_info *out) {
    if (!buf || !out || len < 36U) return -EINVAL;
    memset(out, 0, sizeof(*out));
    out->peripheral_type = buf[0] & 0x1FU;
    out->removable = (buf[1] & 0x80U) != 0U;
    trim_ascii_field(buf + 8,  8U,  out->vendor,   sizeof(out->vendor));
    trim_ascii_field(buf + 16, 16U, out->product,  sizeof(out->product));
    trim_ascii_field(buf + 32, 4U,  out->revision, sizeof(out->revision));
    return 0;
}

static bool is_valid_block_size(uint32_t bs) {
    return bs >= 512U && bs <= 65536U && (bs & (bs - 1U)) == 0U;
}

static int scsi_parse_read_cap_10(
        const uint8_t *buf,
        size_t len,
        struct scsi_capacity_info *out,
        bool *needs_rc16_out) {
    if (!buf || !out || !needs_rc16_out || len < 8U) return -EINVAL;
    memset(out, 0, sizeof(*out));
    *needs_rc16_out = false;

    uint32_t last_lba = rd_be32(buf + 0);
    uint32_t blk_sz   = rd_be32(buf + 4);

    if (last_lba == 0xFFFFFFFFU) {
        *needs_rc16_out = true;
        return 0;
    }
    if (!is_valid_block_size(blk_sz)) return -EPROTO;

    out->total_blocks = (uint64_t)last_lba + 1ULL;
    out->block_size = blk_sz;
    out->total_bytes = out->total_blocks * (uint64_t)blk_sz;
    out->used_rc16 = false;
    return 0;
}

static int scsi_parse_read_cap_16(
        const uint8_t *buf,
        size_t len,
        struct scsi_capacity_info *out) {
    if (!buf || !out || len < 12U) return -EINVAL;
    memset(out, 0, sizeof(*out));

    uint64_t last_lba = rd_be64(buf + 0);
    uint32_t blk_sz   = rd_be32(buf + 8);
    if (last_lba == UINT64_MAX) return -EOVERFLOW;
    if (!is_valid_block_size(blk_sz)) return -EPROTO;

    uint64_t total_blocks = last_lba + 1ULL;
    if (total_blocks > UINT64_MAX / (uint64_t)blk_sz) return -EOVERFLOW;

    out->total_blocks = total_blocks;
    out->block_size = blk_sz;
    out->total_bytes = total_blocks * (uint64_t)blk_sz;
    out->used_rc16 = true;
    return 0;
}

static void scsi_parse_sense(const uint8_t *buf, size_t len, struct scsi_sense *out) {
    memset(out, 0, sizeof(*out));
    if (!buf || len < 14U) return;
    uint8_t code = buf[0] & 0x7FU;
    if (code == 0x70U || code == 0x71U) {
        /* Fixed format sense data */
        out->response_code = code;
        out->sense_key = buf[2] & 0x0FU;
        out->asc = buf[12];
        out->ascq = buf[13];
        out->valid = true;
    } else if (code == 0x72U || code == 0x73U) {
        /* Descriptor format sense data */
        out->response_code = code;
        out->sense_key = buf[1] & 0x0FU;
        out->asc = buf[2];
        out->ascq = buf[3];
        out->valid = true;
    }
}

/*
 * Overflow-safe block range validation.
 * For write, pass image_bytes > 0 to compute blocks_needed = ceil(image_bytes / block_size).
 */
static int flash_validate_block_range(
        uint64_t total_blocks,
        uint32_t block_size,
        uint64_t offset_blocks,
        uint64_t count_blocks) {
    if (!is_valid_block_size(block_size) || total_blocks == 0ULL) return -EINVAL;
    if (offset_blocks >= total_blocks) return -ERANGE;
    if (count_blocks == 0ULL) return -EINVAL;
    if (count_blocks > total_blocks - offset_blocks) return -ENOSPC;
    return 0;
}

static int flash_calc_image_blocks(
        uint64_t image_bytes,
        uint32_t block_size,
        uint64_t *blocks_out) {
    if (!blocks_out || !is_valid_block_size(block_size) || image_bytes == 0ULL) {
        return -EINVAL;
    }
    uint64_t full = image_bytes / (uint64_t)block_size;
    uint64_t rem  = image_bytes % (uint64_t)block_size;
    if (rem != 0ULL) {
        if (full == UINT64_MAX) return -EOVERFLOW;
        full += 1ULL;
    }
    *blocks_out = full;
    return 0;
}

static bool scsi_needs_16byte_rw(uint64_t lba, uint32_t blocks) {
    if (blocks == 0U) return false;
    if (blocks > 0xFFFFU) return true;
    if (lba > 0xFFFFFFFFULL) return true;
    return (lba + (uint64_t)blocks - 1ULL) > 0xFFFFFFFFULL;
}

/* -------------------------------------------------------------------------
 * 4. BOT Transport Execution & SCSI High-Level Commands
 * ------------------------------------------------------------------------- */

static int bot_reset_recovery(struct bot_handle *h) {
    struct bot_transport *t = &h->transport;
    /* Bulk-Only Mass Storage Reset (class request 0xFF to interface) */
    (void)t->control_transfer(t->ctx, 0x21U, 0xFFU, 0x0000U,
                              (uint16_t)h->dev.iface_num, NULL, 0U, 5000U);
    if (t->clear_halt) {
        (void)t->clear_halt(t->ctx, h->dev.bulk_in_ep);
        (void)t->clear_halt(t->ctx, h->dev.bulk_out_ep);
    }
    return 0;
}

static int bot_bulk_transfer_all(
        struct bot_handle *h,
        uint8_t ep,
        uint8_t *buf,
        uint32_t len,
        bool dir_in,
        unsigned int timeout_ms,
        uint32_t *transferred_out,
        bool *stalled_out) {
    *transferred_out = 0U;
    *stalled_out = false;
    uint32_t done = 0U;

    while (done < len) {
        int rc = h->transport.bulk_transfer(h->transport.ctx, ep,
                                            buf + done, (int)(len - done),
                                            timeout_ms);
        if (rc == -EPIPE) {
            *stalled_out = true;
            if (h->transport.clear_halt) {
                (void)h->transport.clear_halt(h->transport.ctx, ep);
            }
            *transferred_out = done;
            return 0;
        }
        if (rc < 0) {
            *transferred_out = done;
            return rc;
        }
        done += (uint32_t)rc;
        if (dir_in && (uint32_t)rc < (len - (done - (uint32_t)rc))) {
            /* Short packet terminates USB Bulk IN stage cleanly. */
            break;
        }
        if (rc == 0) {
            break;
        }
    }
    *transferred_out = done;
    return 0;
}

/*
 * Executes one USB Mass Storage BOT command transaction.
 * Returns:
 *   0 on CSW Passed (0x00)
 *   1 on CSW Command Failed (0x01)
 *   < 0 negative errno on transport / protocol / phase error
 */
static int bot_execute(
        struct bot_handle *h,
        const uint8_t *cdb,
        uint8_t cdb_len,
        bool dir_in,
        uint8_t *data,
        uint32_t data_len,
        unsigned int timeout_ms,
        uint32_t *actual_len_out,
        struct bot_csw *csw_out) {
    if (actual_len_out) *actual_len_out = 0U;

    uint32_t tag = ++h->next_tag;
    if (tag == 0U) tag = ++h->next_tag;

    struct bot_cbw cbw;
    memset(&cbw, 0, sizeof(cbw));
    cbw.signature = BOT_CBW_SIGNATURE;
    cbw.tag = tag;
    cbw.data_len = data_len;
    cbw.flags = (data_len > 0U && dir_in) ? BOT_FLAG_DATA_IN : BOT_FLAG_DATA_OUT;
    cbw.lun = h->lun;
    cbw.cb_len = cdb_len;
    memcpy(cbw.cb, cdb, cdb_len);

    uint8_t cbw_raw[BOT_CBW_LEN];
    int rc = bot_encode_cbw(&cbw, cbw_raw);
    if (rc < 0) return rc;

    /* Stage 1: Send 31-byte CBW */
    int sent = h->transport.bulk_transfer(h->transport.ctx, h->dev.bulk_out_ep,
                                          cbw_raw, BOT_CBW_LEN, BOT_CMD_TIMEOUT_MS);
    if (sent == -EPIPE) {
        bot_reset_recovery(h);
        return -EIO;
    }
    if (sent != (int)BOT_CBW_LEN) {
        return (sent < 0) ? sent : -EIO;
    }

    /* Stage 2: Optional Data Stage */
    uint32_t xferred = 0U;
    bool data_stalled = false;
    if (data_len > 0U) {
        uint8_t ep = dir_in ? h->dev.bulk_in_ep : h->dev.bulk_out_ep;
        rc = bot_bulk_transfer_all(h, ep, data, data_len, dir_in, timeout_ms,
                                   &xferred, &data_stalled);
        if (rc < 0) {
            bot_reset_recovery(h);
            return rc;
        }
    }

    /* Stage 3: Read 13-byte CSW (retry once after CLEAR_HALT on STALL) */
    uint8_t csw_raw[BOT_CSW_LEN];
    int got = h->transport.bulk_transfer(h->transport.ctx, h->dev.bulk_in_ep,
                                         csw_raw, BOT_CSW_LEN, BOT_CMD_TIMEOUT_MS);
    if (got == -EPIPE) {
        if (h->transport.clear_halt) {
            (void)h->transport.clear_halt(h->transport.ctx, h->dev.bulk_in_ep);
        }
        got = h->transport.bulk_transfer(h->transport.ctx, h->dev.bulk_in_ep,
                                         csw_raw, BOT_CSW_LEN, BOT_CMD_TIMEOUT_MS);
    }
    if (got != (int)BOT_CSW_LEN) {
        bot_reset_recovery(h);
        return (got < 0) ? got : -EPROTO;
    }

    struct bot_csw csw;
    rc = bot_decode_and_validate_csw(csw_raw, tag, data_len, &csw);
    if (rc < 0 || csw.status == BOT_CSW_PHASE_ERROR) {
        bot_reset_recovery(h);
        return -EPROTO;
    }

    /* Cross-check residue vs transferred length when command passed */
    uint32_t effective_len = xferred;
    if (csw.status == BOT_CSW_PASSED && data_len >= csw.residue) {
        uint32_t expected_from_csw = data_len - csw.residue;
        if (expected_from_csw < effective_len) {
            effective_len = expected_from_csw;
        }
    }

    if (actual_len_out) *actual_len_out = effective_len;
    if (csw_out) *csw_out = csw;
    return (int)csw.status;
}

static int scsi_request_sense(struct bot_handle *h, struct scsi_sense *out) {
    memset(out, 0, sizeof(*out));
    uint8_t cdb[6] = { SCSI_OP_REQUEST_SENSE, 0, 0, 0, 18, 0 };
    uint8_t buf[18];
    memset(buf, 0, sizeof(buf));
    uint32_t got = 0;
    int rc = bot_execute(h, cdb, sizeof(cdb), true, buf, sizeof(buf),
                         BOT_CMD_TIMEOUT_MS, &got, NULL);
    if (rc != 0) return (rc < 0) ? rc : -EIO;
    scsi_parse_sense(buf, got, out);
    return out->valid ? 0 : -EPROTO;
}

static int scsi_test_unit_ready_with_retry(struct bot_handle *h, struct scsi_sense *last_sense) {
    if (last_sense) memset(last_sense, 0, sizeof(*last_sense));
    uint8_t cdb[6] = { SCSI_OP_TEST_UNIT_READY, 0, 0, 0, 0, 0 };

    for (int attempt = 0; attempt < 6; attempt++) {
        int rc = bot_execute(h, cdb, sizeof(cdb), false, NULL, 0U,
                             BOT_CMD_TIMEOUT_MS, NULL, NULL);
        if (rc == 0) return 0;
        if (rc < 0) return rc;

        /* CSW Failed -> query REQUEST SENSE */
        struct scsi_sense sense;
        if (scsi_request_sense(h, &sense) != 0) {
            return -EIO;
        }
        if (last_sense) *last_sense = sense;

        if (sense.sense_key == SCSI_SENSE_UNIT_ATTN) {
            /* Unit Attention clears on sense read; retry immediately. */
            continue;
        }
        if (sense.sense_key == SCSI_SENSE_NOT_READY && sense.asc == 0x04U) {
            /* Logical unit is in process of becoming ready. */
            flash_sleep_ms(200U);
            continue;
        }
        return -EIO;
    }
    return -EBUSY;
}

static int scsi_inquiry(struct bot_handle *h, struct scsi_inquiry_info *out) {
    uint8_t cdb[6] = { SCSI_OP_INQUIRY, 0, 0, 0, 36, 0 };
    uint8_t buf[36];
    memset(buf, 0, sizeof(buf));
    uint32_t got = 0;
    int rc = bot_execute(h, cdb, sizeof(cdb), true, buf, sizeof(buf),
                         BOT_CMD_TIMEOUT_MS, &got, NULL);
    if (rc != 0) return (rc < 0) ? rc : -EIO;
    return scsi_parse_inquiry(buf, got, out);
}

static int scsi_read_capacity(struct bot_handle *h, struct scsi_capacity_info *out) {
    uint8_t cdb10[10];
    memset(cdb10, 0, sizeof(cdb10));
    cdb10[0] = SCSI_OP_READ_CAP_10;

    uint8_t buf10[8];
    uint32_t got = 0;
    int rc = bot_execute(h, cdb10, sizeof(cdb10), true, buf10, sizeof(buf10),
                         BOT_CMD_TIMEOUT_MS, &got, NULL);
    if (rc != 0) return (rc < 0) ? rc : -EIO;

    bool needs_rc16 = false;
    rc = scsi_parse_read_cap_10(buf10, got, out, &needs_rc16);
    if (rc < 0 || !needs_rc16) return rc;

    /* Fallback to READ CAPACITY (16) for > 2 TiB media */
    uint8_t cdb16[16];
    memset(cdb16, 0, sizeof(cdb16));
    cdb16[0] = SCSI_OP_SERVICE_ACT_IN;
    cdb16[1] = SCSI_SAI_READ_CAP_16;
    wr_be32(cdb16 + 10, 32U);

    uint8_t buf16[32];
    memset(buf16, 0, sizeof(buf16));
    got = 0;
    rc = bot_execute(h, cdb16, sizeof(cdb16), true, buf16, sizeof(buf16),
                     BOT_CMD_TIMEOUT_MS, &got, NULL);
    if (rc != 0) return (rc < 0) ? rc : -EIO;
    return scsi_parse_read_cap_16(buf16, got, out);
}

static int scsi_read_blocks(
        struct bot_handle *h,
        uint64_t lba,
        uint32_t count,
        uint32_t block_size,
        uint8_t *buf) {
    if (count == 0U || (uint64_t)count * (uint64_t)block_size > UINT32_MAX) {
        return -EINVAL;
    }
    uint32_t bytes = count * block_size;
    uint32_t got = 0;
    struct bot_csw csw;
    int rc;

    if (scsi_needs_16byte_rw(lba, count)) {
        uint8_t cdb16[16];
        memset(cdb16, 0, sizeof(cdb16));
        cdb16[0] = SCSI_OP_READ_16;
        wr_be64(cdb16 + 2, lba);
        wr_be32(cdb16 + 10, count);
        rc = bot_execute(h, cdb16, sizeof(cdb16), true, buf, bytes,
                         BOT_DATA_TIMEOUT_MS, &got, &csw);
    } else {
        uint8_t cdb10[10];
        memset(cdb10, 0, sizeof(cdb10));
        cdb10[0] = SCSI_OP_READ_10;
        wr_be32(cdb10 + 2, (uint32_t)lba);
        wr_be16(cdb10 + 7, (uint16_t)count);
        rc = bot_execute(h, cdb10, sizeof(cdb10), true, buf, bytes,
                         BOT_DATA_TIMEOUT_MS, &got, &csw);
    }

    if (rc != 0) return (rc < 0) ? rc : -EIO;
    if (got != bytes || csw.residue != 0U) return -EIO;
    return 0;
}

static int scsi_write_blocks(
        struct bot_handle *h,
        uint64_t lba,
        uint32_t count,
        uint32_t block_size,
        const uint8_t *buf) {
    if (count == 0U || (uint64_t)count * (uint64_t)block_size > UINT32_MAX) {
        return -EINVAL;
    }
    uint32_t bytes = count * block_size;
    uint32_t sent = 0;
    struct bot_csw csw;
    int rc;

    if (scsi_needs_16byte_rw(lba, count)) {
        uint8_t cdb16[16];
        memset(cdb16, 0, sizeof(cdb16));
        cdb16[0] = SCSI_OP_WRITE_16;
        wr_be64(cdb16 + 2, lba);
        wr_be32(cdb16 + 10, count);
        rc = bot_execute(h, cdb16, sizeof(cdb16), false, (uint8_t *)buf, bytes,
                         BOT_DATA_TIMEOUT_MS, &sent, &csw);
    } else {
        uint8_t cdb10[10];
        memset(cdb10, 0, sizeof(cdb10));
        cdb10[0] = SCSI_OP_WRITE_10;
        wr_be32(cdb10 + 2, (uint32_t)lba);
        wr_be16(cdb10 + 7, (uint16_t)count);
        rc = bot_execute(h, cdb10, sizeof(cdb10), false, (uint8_t *)buf, bytes,
                         BOT_DATA_TIMEOUT_MS, &sent, &csw);
    }

    if (rc != 0) return (rc < 0) ? rc : -EIO;
    if (sent != bytes || csw.residue != 0U) return -EIO;
    return 0;
}

static int scsi_sync_cache_10(struct bot_handle *h) {
    uint8_t cdb[10];
    memset(cdb, 0, sizeof(cdb));
    cdb[0] = SCSI_OP_SYNC_CACHE_10;

    int rc = bot_execute(h, cdb, sizeof(cdb), false, NULL, 0U,
                         BOT_DATA_TIMEOUT_MS, NULL, NULL);
    if (rc == 0) return 0;
    if (rc < 0) return rc;

    struct scsi_sense sense;
    if (scsi_request_sense(h, &sense) == 0 && sense.sense_key == SCSI_SENSE_ILLEGAL_REQ) {
        /* Some simple USB flash drives without write cache reject SYNC CACHE (10). */
        return 0;
    }
    return -EIO;
}

/* -------------------------------------------------------------------------
 * 5. High-Level Read & Write-with-Verify Operations
 * ------------------------------------------------------------------------- */

/*
 * Safely open `--read --out <path>` without following symlinks and without
 * truncating non-regular files (e.g. device nodes or FIFOs).
 */
static int flash_open_output_file(const char *path) {
    if (!path || !*path) return -EINVAL;
    int fd = open(path, O_WRONLY | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (fd < 0) return -errno;
    struct stat st;
    if (fstat(fd, &st) != 0) {
        int err = errno;
        close(fd);
        return -err;
    }
    if (!S_ISREG(st.st_mode)) {
        close(fd);
        return -EINVAL;
    }
    if (ftruncate(fd, 0) != 0) {
        int err = errno;
        close(fd);
        return -err;
    }
    return fd;
}

static int write_all_file(int fd, const uint8_t *buf, size_t len) {
    size_t pos = 0U;
    while (pos < len) {
        ssize_t n;
        do {
            n = write(fd, buf + pos, len - pos);
        } while (n < 0 && errno == EINTR);
        if (n <= 0) return (n < 0) ? -errno : -EIO;
        pos += (size_t)n;
    }
    return 0;
}

static ssize_t read_full_file(int fd, uint8_t *buf, size_t len) {
    size_t pos = 0U;
    while (pos < len) {
        ssize_t n;
        do {
            n = read(fd, buf + pos, len - pos);
        } while (n < 0 && errno == EINTR);
        if (n < 0) return -errno;
        if (n == 0) break;
        pos += (size_t)n;
    }
    return (ssize_t)pos;
}

static int flash_read_to_fd(
        struct bot_handle *h,
        const struct scsi_capacity_info *cap,
        uint64_t offset_blocks,
        uint64_t count_blocks,
        int out_fd,
        FILE *log_err) {
    int rc = flash_validate_block_range(cap->total_blocks, cap->block_size,
                                        offset_blocks, count_blocks);
    if (rc < 0) return rc;

    uint32_t max_blk = FLASH_MAX_CHUNK_BYTES / cap->block_size;
    if (max_blk == 0U) max_blk = 1U;
    if (max_blk > 0xFFFFU) max_blk = 0xFFFFU;

    uint8_t *buf = (uint8_t *)malloc((size_t)max_blk * (size_t)cap->block_size);
    if (!buf) return -ENOMEM;

    uint64_t rem = count_blocks;
    uint64_t lba = offset_blocks;
    while (rem > 0ULL) {
        uint32_t nblk = (rem > (uint64_t)max_blk) ? max_blk : (uint32_t)rem;
        rc = scsi_read_blocks(h, lba, nblk, cap->block_size, buf);
        if (rc < 0) {
            struct scsi_sense sense;
            if (log_err && scsi_request_sense(h, &sense) == 0) {
                fprintf(log_err, "oronix-usb-flash: READ failed at LBA %" PRIu64
                        " (Sense=0x%02x %s ASC=0x%02x ASCQ=0x%02x)\n",
                        lba, sense.sense_key, sense_key_name(sense.sense_key),
                        sense.asc, sense.ascq);
            }
            free(buf);
            return rc;
        }
        rc = write_all_file(out_fd, buf, (size_t)nblk * (size_t)cap->block_size);
        if (rc < 0) {
            free(buf);
            return rc;
        }
        lba += (uint64_t)nblk;
        rem -= (uint64_t)nblk;
    }

    free(buf);
    return 0;
}

static int flash_write_from_fd(
        struct bot_handle *h,
        const struct scsi_capacity_info *cap,
        uint64_t offset_blocks,
        int in_fd,
        uint64_t image_bytes,
        bool yes_overwrite_device,
        bool verify_readback,
        FILE *log_err) {
    /* Belt-and-suspenders safety check inside the flash core itself! */
    if (!yes_overwrite_device) {
        if (log_err) {
            fprintf(log_err,
                "oronix-usb-flash: REFUSING destructive write without --yes-overwrite-device\n");
        }
        return -EACCES;
    }

    uint64_t total_write_blocks = 0ULL;
    int rc = flash_calc_image_blocks(image_bytes, cap->block_size, &total_write_blocks);
    if (rc < 0) return rc;

    rc = flash_validate_block_range(cap->total_blocks, cap->block_size,
                                    offset_blocks, total_write_blocks);
    if (rc < 0) return rc;

    uint32_t max_blk = FLASH_MAX_CHUNK_BYTES / cap->block_size;
    if (max_blk == 0U) max_blk = 1U;
    if (max_blk > 0xFFFFU) max_blk = 0xFFFFU;
    size_t buf_bytes = (size_t)max_blk * (size_t)cap->block_size;

    uint8_t *wbuf = (uint8_t *)malloc(buf_bytes);
    uint8_t *vbuf = verify_readback ? (uint8_t *)malloc(buf_bytes) : NULL;
    if (!wbuf || (verify_readback && !vbuf)) {
        free(wbuf);
        free(vbuf);
        return -ENOMEM;
    }

    if (lseek(in_fd, 0, SEEK_SET) == (off_t)-1) {
        int err = errno;
        free(wbuf);
        free(vbuf);
        return -err;
    }

    /* Phase 1: Write chunks in bounded 64 KiB transfers */
    uint64_t bytes_left = image_bytes;
    uint64_t lba = offset_blocks;
    while (bytes_left > 0ULL) {
        size_t want = (bytes_left > (uint64_t)buf_bytes) ? buf_bytes : (size_t)bytes_left;
        ssize_t got = read_full_file(in_fd, wbuf, want);
        if (got != (ssize_t)want) {
            rc = (got < 0) ? (int)got : -EIO;
            free(wbuf);
            free(vbuf);
            return rc;
        }

        uint32_t nblk = (uint32_t)((want + (size_t)cap->block_size - 1U) / (size_t)cap->block_size);
        size_t padded = (size_t)nblk * (size_t)cap->block_size;
        if (padded > want) {
            memset(wbuf + want, 0, padded - want);
        }

        rc = scsi_write_blocks(h, lba, nblk, cap->block_size, wbuf);
        if (rc < 0) {
            struct scsi_sense sense;
            if (log_err && scsi_request_sense(h, &sense) == 0) {
                fprintf(log_err, "oronix-usb-flash: WRITE failed at LBA %" PRIu64
                        " (Sense=0x%02x %s ASC=0x%02x ASCQ=0x%02x)\n",
                        lba, sense.sense_key, sense_key_name(sense.sense_key),
                        sense.asc, sense.ascq);
            }
            free(wbuf);
            free(vbuf);
            return rc;
        }

        lba += (uint64_t)nblk;
        bytes_left -= (uint64_t)want;
    }

    /* Flush device cache before verification / exit */
    rc = scsi_sync_cache_10(h);
    if (rc < 0) {
        if (log_err) {
            fprintf(log_err, "oronix-usb-flash: SYNCHRONIZE CACHE failed: %s\n", strerror(-rc));
        }
        free(wbuf);
        free(vbuf);
        return rc;
    }

    /* Phase 2: Optional byte-for-byte readback verification */
    if (verify_readback) {
        if (lseek(in_fd, 0, SEEK_SET) == (off_t)-1) {
            int err = errno;
            free(wbuf);
            free(vbuf);
            return -err;
        }
        bytes_left = image_bytes;
        lba = offset_blocks;
        while (bytes_left > 0ULL) {
            size_t want = (bytes_left > (uint64_t)buf_bytes) ? buf_bytes : (size_t)bytes_left;
            ssize_t got = read_full_file(in_fd, wbuf, want);
            if (got != (ssize_t)want) {
                rc = (got < 0) ? (int)got : -EIO;
                free(wbuf);
                free(vbuf);
                return rc;
            }
            uint32_t nblk = (uint32_t)((want + (size_t)cap->block_size - 1U) / (size_t)cap->block_size);
            size_t padded = (size_t)nblk * (size_t)cap->block_size;
            if (padded > want) {
                memset(wbuf + want, 0, padded - want);
            }

            rc = scsi_read_blocks(h, lba, nblk, cap->block_size, vbuf);
            if (rc < 0) {
                free(wbuf);
                free(vbuf);
                return rc;
            }
            if (memcmp(wbuf, vbuf, padded) != 0) {
                if (log_err) {
                    fprintf(log_err, "oronix-usb-flash: VERIFY mismatch at LBA %" PRIu64 "\n", lba);
                }
                free(wbuf);
                free(vbuf);
                return -EILSEQ;
            }

            lba += (uint64_t)nblk;
            bytes_left -= (uint64_t)want;
        }
    }

    free(wbuf);
    free(vbuf);
    return 0;
}

/* -------------------------------------------------------------------------
 * 6. Linux usbfs Transport Implementation
 * ------------------------------------------------------------------------- */

#ifndef ORONIX_USB_FLASH_TEST
struct usbfs_flash_ctx {
    int fd;
};

static int usbfs_flash_ctrl(
        void *vctx, uint8_t rt, uint8_t req, uint16_t val, uint16_t idx,
        void *data, uint16_t len, unsigned int timeout_ms) {
    struct usbfs_flash_ctx *ctx = (struct usbfs_flash_ctx *)vctx;
    struct usbdevfs_ctrltransfer ctrl;
    memset(&ctrl, 0, sizeof(ctrl));
    ctrl.bRequestType = rt;
    ctrl.bRequest = req;
    ctrl.wValue = val;
    ctrl.wIndex = idx;
    ctrl.wLength = len;
    ctrl.timeout = timeout_ms;
    ctrl.data = data;

    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_CONTROL, &ctrl);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : rc;
}

static int usbfs_flash_bulk(
        void *vctx, uint8_t ep, void *data, int length, unsigned int timeout_ms) {
    struct usbfs_flash_ctx *ctx = (struct usbfs_flash_ctx *)vctx;
    struct usbdevfs_bulktransfer bulk;
    memset(&bulk, 0, sizeof(bulk));
    bulk.ep = ep;
    bulk.len = (unsigned int)length;
    bulk.timeout = timeout_ms;
    bulk.data = data;

    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_BULK, &bulk);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : rc;
}

static int usbfs_flash_clear_halt(void *vctx, uint8_t ep) {
    struct usbfs_flash_ctx *ctx = (struct usbfs_flash_ctx *)vctx;
    unsigned int ep_u = ep;
    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_CLEAR_HALT, &ep_u);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : 0;
}

static int usbfs_flash_disconnect_and_claim(void *vctx, int iface) {
    struct usbfs_flash_ctx *ctx = (struct usbfs_flash_ctx *)vctx;
    struct usbdevfs_ioctl cmd;
    memset(&cmd, 0, sizeof(cmd));
    cmd.ifno = iface;
    cmd.ioctl_code = (int)USBDEVFS_DISCONNECT;
    cmd.data = NULL;
    if (ioctl(ctx->fd, USBDEVFS_IOCTL, &cmd) < 0) {
        if (errno != ENODATA && errno != EINVAL && errno != ENOENT && errno != ENOTTY) {
            /* Best effort detach; surface error on claim if busy. */
        }
    }

    unsigned int ifno = (unsigned int)iface;
    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_CLAIMINTERFACE, &ifno);
    } while (rc < 0 && errno == EINTR);
    return (rc < 0) ? -errno : 0;
}

static int usbfs_flash_release(void *vctx, int iface, bool reattach) {
    struct usbfs_flash_ctx *ctx = (struct usbfs_flash_ctx *)vctx;
    unsigned int ifno = (unsigned int)iface;
    int rc;
    do {
        rc = ioctl(ctx->fd, USBDEVFS_RELEASEINTERFACE, &ifno);
    } while (rc < 0 && errno == EINTR);

    if (reattach) {
        struct usbdevfs_ioctl cmd;
        memset(&cmd, 0, sizeof(cmd));
        cmd.ifno = iface;
        cmd.ioctl_code = (int)USBDEVFS_CONNECT;
        cmd.data = NULL;
        (void)ioctl(ctx->fd, USBDEVFS_IOCTL, &cmd);
    }
    return (rc < 0) ? -errno : 0;
}

static struct bot_transport make_usbfs_flash_transport(struct usbfs_flash_ctx *ctx) {
    struct bot_transport t;
    t.ctx = ctx;
    t.control_transfer = usbfs_flash_ctrl;
    t.bulk_transfer = usbfs_flash_bulk;
    t.clear_halt = usbfs_flash_clear_halt;
    t.disconnect_and_claim = usbfs_flash_disconnect_and_claim;
    t.release_interface = usbfs_flash_release;
    return t;
}
#endif /* ORONIX_USB_FLASH_TEST */

/* -------------------------------------------------------------------------
 * 7. CLI Parsing & Main Entrypoint
 * ------------------------------------------------------------------------- */

static bool flash_is_all_digits(const char *s) {
    if (!s || !*s) return false;
    for (const char *p = s; *p != '\0'; p++) {
        if (*p < '0' || *p > '9') return false;
    }
    return true;
}

static bool flash_parse_u64(const char *s, uint64_t *out) {
    if (!flash_is_all_digits(s)) return false;
    errno = 0;
    char *end = NULL;
    unsigned long long v = strtoull(s, &end, 10);
    if (errno != 0 || !end || *end != '\0') return false;
    *out = (uint64_t)v;
    return true;
}

static bool flash_parse_int_range(const char *s, int min_v, int max_v, int *out) {
    uint64_t v = 0;
    if (!flash_parse_u64(s, &v) || v < (uint64_t)min_v || v > (uint64_t)max_v) return false;
    *out = (int)v;
    return true;
}

#ifndef ORONIX_USB_FLASH_TEST
static void print_usage(FILE *out) {
    fprintf(out,
        "Usage:\n"
        "  oronix-usb-flash [--info] [<dev>|--fd N] [--lun N] [--reattach|--no-reattach]\n"
        "  oronix-usb-flash --read [<dev>|--fd N] --out <file> [--offset-blocks N] [--count-blocks N]\n"
        "  oronix-usb-flash --write [<dev>|--fd N] --in <image> --yes-overwrite-device\n"
        "                   [--verify] [--offset-blocks N] [--reattach]\n"
        "  oronix-usb-flash -h | --help | -V | --version\n"
        "\n"
        "Safety:\n"
        "  - Default mode is read-only --info (with kernel driver --reattach).\n"
        "  - --write strictly requires --yes-overwrite-device and refuses empty,\n"
        "    non-regular, or oversized image files.\n"
        "  - Device can be /dev/bus/usb/BBB/DDD, --fd <N>, or $ORONIX_USB_FD.\n");
}

static void print_human_size(FILE *out, uint64_t bytes) {
    double mib = (double)bytes / (1024.0 * 1024.0);
    double gib = mib / 1024.0;
    if (gib >= 1.0) {
        fprintf(out, "%.2f GiB (%" PRIu64 " bytes)", gib, bytes);
    } else {
        fprintf(out, "%.2f MiB (%" PRIu64 " bytes)", mib, bytes);
    }
}

enum flash_mode {
    MODE_NONE = 0,
    MODE_INFO,
    MODE_READ,
    MODE_WRITE
};

int main(int argc, char **argv) {
    enum flash_mode mode = MODE_NONE;
    const char *dev_path = NULL;
    const char *out_path = NULL;
    const char *in_path = NULL;
    int explicit_fd = -1;
    int forced_iface = -1;
    int lun = 0;
    uint64_t offset_blocks = 0ULL;
    uint64_t count_blocks = 0ULL;
    bool has_count_blocks = false;
    bool yes_overwrite_device = false;
    bool verify_readback = false;
    int reattach_opt = -1; /* -1 = default (true on --info, false on --write/--read) */
    const char *env_fd_str = getenv("ORONIX_USB_FD");

    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (strcmp(arg, "-h") == 0 || strcmp(arg, "--help") == 0) {
            print_usage(stdout);
            return 0;
        } else if (strcmp(arg, "-V") == 0 || strcmp(arg, "--version") == 0) {
            printf("oronix-usb-flash %s\n", ORONIX_USB_FLASH_VERSION);
            return 0;
        } else if (strcmp(arg, "--info") == 0) {
            if (mode != MODE_NONE && mode != MODE_INFO) {
                fprintf(stderr, "oronix-usb-flash: conflicting mode options\n");
                return 2;
            }
            mode = MODE_INFO;
        } else if (strcmp(arg, "--read") == 0) {
            if (mode != MODE_NONE && mode != MODE_READ) {
                fprintf(stderr, "oronix-usb-flash: conflicting mode options\n");
                return 2;
            }
            mode = MODE_READ;
        } else if (strcmp(arg, "--write") == 0) {
            if (mode != MODE_NONE && mode != MODE_WRITE) {
                fprintf(stderr, "oronix-usb-flash: conflicting mode options\n");
                return 2;
            }
            mode = MODE_WRITE;
        } else if (strcmp(arg, "--out") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "oronix-usb-flash: --out requires a file path\n");
                return 2;
            }
            out_path = argv[++i];
        } else if (strncmp(arg, "--out=", 6) == 0) {
            out_path = arg + 6;
        } else if (strcmp(arg, "--in") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "oronix-usb-flash: --in requires an image file path\n");
                return 2;
            }
            in_path = argv[++i];
        } else if (strncmp(arg, "--in=", 5) == 0) {
            in_path = arg + 5;
        } else if (strcmp(arg, "--fd") == 0) {
            if (i + 1 >= argc || !flash_parse_int_range(argv[i + 1], 0, INT_MAX, &explicit_fd)) {
                fprintf(stderr, "oronix-usb-flash: --fd requires a non-negative integer\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--fd=", 5) == 0) {
            if (!flash_parse_int_range(arg + 5, 0, INT_MAX, &explicit_fd)) {
                fprintf(stderr, "oronix-usb-flash: --fd requires a non-negative integer\n");
                return 2;
            }
        } else if (strcmp(arg, "--interface") == 0) {
            if (i + 1 >= argc || !flash_parse_int_range(argv[i + 1], 0, 255, &forced_iface)) {
                fprintf(stderr, "oronix-usb-flash: invalid --interface value\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--interface=", 12) == 0) {
            if (!flash_parse_int_range(arg + 12, 0, 255, &forced_iface)) {
                fprintf(stderr, "oronix-usb-flash: invalid --interface value\n");
                return 2;
            }
        } else if (strcmp(arg, "--lun") == 0) {
            if (i + 1 >= argc || !flash_parse_int_range(argv[i + 1], 0, 15, &lun)) {
                fprintf(stderr, "oronix-usb-flash: --lun must be 0..15\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--lun=", 6) == 0) {
            if (!flash_parse_int_range(arg + 6, 0, 15, &lun)) {
                fprintf(stderr, "oronix-usb-flash: --lun must be 0..15\n");
                return 2;
            }
        } else if (strcmp(arg, "--offset-blocks") == 0) {
            if (i + 1 >= argc || !flash_parse_u64(argv[i + 1], &offset_blocks)) {
                fprintf(stderr, "oronix-usb-flash: invalid --offset-blocks value\n");
                return 2;
            }
            i++;
        } else if (strncmp(arg, "--offset-blocks=", 16) == 0) {
            if (!flash_parse_u64(arg + 16, &offset_blocks)) {
                fprintf(stderr, "oronix-usb-flash: invalid --offset-blocks value\n");
                return 2;
            }
        } else if (strcmp(arg, "--count-blocks") == 0) {
            if (i + 1 >= argc || !flash_parse_u64(argv[i + 1], &count_blocks) || count_blocks == 0ULL) {
                fprintf(stderr, "oronix-usb-flash: --count-blocks requires a positive integer\n");
                return 2;
            }
            has_count_blocks = true;
            i++;
        } else if (strncmp(arg, "--count-blocks=", 15) == 0) {
            if (!flash_parse_u64(arg + 15, &count_blocks) || count_blocks == 0ULL) {
                fprintf(stderr, "oronix-usb-flash: --count-blocks requires a positive integer\n");
                return 2;
            }
            has_count_blocks = true;
        } else if (strcmp(arg, "--yes-overwrite-device") == 0) {
            yes_overwrite_device = true;
        } else if (strcmp(arg, "--verify") == 0) {
            verify_readback = true;
        } else if (strcmp(arg, "--reattach") == 0) {
            reattach_opt = 1;
        } else if (strcmp(arg, "--no-reattach") == 0) {
            reattach_opt = 0;
        } else if (arg[0] == '-') {
            fprintf(stderr, "oronix-usb-flash: unknown option: %s\n", arg);
            print_usage(stderr);
            return 2;
        } else if (!dev_path) {
            dev_path = arg;
        } else {
            fprintf(stderr, "oronix-usb-flash: unexpected argument: %s\n", arg);
            return 2;
        }
    }

    if (mode == MODE_NONE) mode = MODE_INFO;
    bool reattach = (reattach_opt >= 0) ? (reattach_opt != 0) : (mode == MODE_INFO);

    /* Validate write safety BEFORE touching the USB device! */
    int in_fd = -1;
    uint64_t image_bytes = 0ULL;
    if (mode == MODE_WRITE) {
        if (!yes_overwrite_device) {
            fprintf(stderr,
                "oronix-usb-flash: REFUSING to overwrite USB storage device without "
                "--yes-overwrite-device\n");
            return 2;
        }
        if (!in_path || !*in_path) {
            fprintf(stderr, "oronix-usb-flash: --write requires --in <image>\n");
            return 2;
        }
        in_fd = open(in_path, O_RDONLY | O_CLOEXEC);
        if (in_fd < 0) {
            fprintf(stderr, "oronix-usb-flash: cannot open image %s: %s\n",
                    in_path, strerror(errno));
            return 1;
        }
        struct stat st;
        if (fstat(in_fd, &st) != 0) {
            fprintf(stderr, "oronix-usb-flash: fstat(%s) failed: %s\n", in_path, strerror(errno));
            close(in_fd);
            return 1;
        }
        if (!S_ISREG(st.st_mode)) {
            fprintf(stderr, "oronix-usb-flash: image %s must be a regular file\n", in_path);
            close(in_fd);
            return 2;
        }
        if (st.st_size <= 0) {
            fprintf(stderr, "oronix-usb-flash: image %s is empty (0 bytes)\n", in_path);
            close(in_fd);
            return 2;
        }
        image_bytes = (uint64_t)st.st_size;
    }

    if (mode == MODE_READ && (!out_path || !*out_path)) {
        fprintf(stderr, "oronix-usb-flash: --read requires --out <file>\n");
        return 2;
    }

    /* Resolve USB FD */
    int usb_fd = -1;
    bool owns_usb_fd = false;
    if (explicit_fd >= 0) {
        usb_fd = explicit_fd;
    } else if (dev_path != NULL) {
        int parsed_fd = -1;
        if (flash_is_all_digits(dev_path) &&
            ((env_fd_str && strcmp(dev_path, env_fd_str) == 0) || access(dev_path, F_OK) != 0) &&
            flash_parse_int_range(dev_path, 0, INT_MAX, &parsed_fd)) {
            usb_fd = parsed_fd;
        } else {
            usb_fd = open(dev_path, O_RDWR | O_CLOEXEC);
            if (usb_fd < 0) {
                fprintf(stderr, "oronix-usb-flash: cannot open %s: %s\n",
                        dev_path, strerror(errno));
                if (in_fd >= 0) close(in_fd);
                return 1;
            }
            owns_usb_fd = true;
        }
    } else if (env_fd_str && env_fd_str[0] != '\0') {
        if (!flash_parse_int_range(env_fd_str, 0, INT_MAX, &usb_fd)) {
            fprintf(stderr, "oronix-usb-flash: invalid ORONIX_USB_FD: %s\n", env_fd_str);
            if (in_fd >= 0) close(in_fd);
            return 2;
        }
    } else {
        fprintf(stderr, "oronix-usb-flash: missing USB device path, --fd, or ORONIX_USB_FD\n");
        print_usage(stderr);
        if (in_fd >= 0) close(in_fd);
        return 2;
    }

    uint8_t desc_buf[USB_MAX_DESC_BYTES];
    ssize_t desc_len = flash_read_usbfs_descriptors(usb_fd, desc_buf, sizeof(desc_buf));
    if (desc_len < 18) {
        fprintf(stderr, "oronix-usb-flash: failed to read USB descriptors: %s\n",
                desc_len < 0 ? strerror((int)(-desc_len)) : "short descriptor");
        if (owns_usb_fd) close(usb_fd);
        if (in_fd >= 0) close(in_fd);
        return 1;
    }

    struct msc_bot_device_cfg dev_cfg;
    if (msc_bot_parse_descriptors(desc_buf, (size_t)desc_len, forced_iface, &dev_cfg) != 0) {
        fprintf(stderr,
            "oronix-usb-flash: no USB Mass Storage BOT interface (class=08/06/50) found\n");
        if (owns_usb_fd) close(usb_fd);
        if (in_fd >= 0) close(in_fd);
        return 1;
    }

    struct usbfs_flash_ctx uctx = { usb_fd };
    struct bot_handle bot;
    memset(&bot, 0, sizeof(bot));
    bot.transport = make_usbfs_flash_transport(&uctx);
    bot.dev = dev_cfg;
    bot.lun = (uint8_t)lun;
    bot.next_tag = 0x1000U;

    int rc = bot.transport.disconnect_and_claim(bot.transport.ctx, dev_cfg.iface_num);
    if (rc < 0) {
        fprintf(stderr, "oronix-usb-flash: failed to claim interface %d: %s\n",
                dev_cfg.iface_num, strerror(-rc));
        if (owns_usb_fd) close(usb_fd);
        if (in_fd >= 0) close(in_fd);
        return 1;
    }
    bot.claimed = true;

    int exit_code = 1;
    struct scsi_sense tur_sense;
    rc = scsi_test_unit_ready_with_retry(&bot, &tur_sense);
    if (rc < 0) {
        fprintf(stderr, "oronix-usb-flash: TEST UNIT READY failed: %s", strerror(-rc));
        if (tur_sense.valid) {
            fprintf(stderr, " (Sense=0x%02x %s ASC=0x%02x ASCQ=0x%02x)",
                    tur_sense.sense_key, sense_key_name(tur_sense.sense_key),
                    tur_sense.asc, tur_sense.ascq);
        }
        fprintf(stderr, "\n");
        goto cleanup;
    }

    struct scsi_inquiry_info inq;
    rc = scsi_inquiry(&bot, &inq);
    if (rc < 0) {
        fprintf(stderr, "oronix-usb-flash: INQUIRY failed: %s\n", strerror(-rc));
        goto cleanup;
    }

    struct scsi_capacity_info cap;
    rc = scsi_read_capacity(&bot, &cap);
    if (rc < 0) {
        fprintf(stderr, "oronix-usb-flash: READ CAPACITY failed: %s\n", strerror(-rc));
        goto cleanup;
    }

    if (mode == MODE_INFO) {
        printf("USB Device : %04x:%04x (iface %d, bulk IN=0x%02x OUT=0x%02x, LUN %d)\n",
               dev_cfg.vid, dev_cfg.pid, dev_cfg.iface_num,
               dev_cfg.bulk_in_ep, dev_cfg.bulk_out_ep, lun);
        printf("Vendor     : %s\n", inq.vendor[0] ? inq.vendor : "(none)");
        printf("Product    : %s\n", inq.product[0] ? inq.product : "(none)");
        printf("Revision   : %s\n", inq.revision[0] ? inq.revision : "(none)");
        printf("Removable  : %s\n", inq.removable ? "yes" : "no");
        printf("Block Size : %u bytes\n", cap.block_size);
        printf("Blocks     : %" PRIu64 " (%s)\n", cap.total_blocks,
               cap.used_rc16 ? "READ CAPACITY(16)" : "READ CAPACITY(10)");
        printf("Total Size : ");
        print_human_size(stdout, cap.total_bytes);
        printf("\n");
        exit_code = 0;
    } else if (mode == MODE_READ) {
        if (offset_blocks >= cap.total_blocks) {
            fprintf(stderr, "oronix-usb-flash: --offset-blocks (%" PRIu64 ") >= total blocks (%" PRIu64 ")\n",
                    offset_blocks, cap.total_blocks);
            exit_code = 2;
            goto cleanup;
        }
        uint64_t to_read = has_count_blocks ? count_blocks : (cap.total_blocks - offset_blocks);
        if (to_read > cap.total_blocks - offset_blocks) {
            fprintf(stderr, "oronix-usb-flash: requested range exceeds device capacity\n");
            exit_code = 2;
            goto cleanup;
        }
        int out_fd = flash_open_output_file(out_path);
        if (out_fd < 0) {
            fprintf(stderr, "oronix-usb-flash: cannot open output %s: %s\n",
                    out_path, strerror(-out_fd));
            goto cleanup;
        }
        rc = flash_read_to_fd(&bot, &cap, offset_blocks, to_read, out_fd, stderr);
        if (close(out_fd) != 0 && rc == 0) {
            rc = -errno;
        }
        if (rc < 0) {
            fprintf(stderr, "oronix-usb-flash: read failed: %s\n", strerror(-rc));
            goto cleanup;
        }
        fprintf(stderr, "oronix-usb-flash: read %" PRIu64 " blocks (%" PRIu64 " bytes) -> %s\n",
                to_read, to_read * (uint64_t)cap.block_size, out_path);
        exit_code = 0;
    } else if (mode == MODE_WRITE) {
        uint64_t blocks_needed = 0ULL;
        if (flash_calc_image_blocks(image_bytes, cap.block_size, &blocks_needed) != 0 ||
            flash_validate_block_range(cap.total_blocks, cap.block_size,
                                       offset_blocks, blocks_needed) != 0) {
            fprintf(stderr,
                "oronix-usb-flash: image (%" PRIu64 " bytes = %" PRIu64 " blocks at offset %" PRIu64
                ") exceeds device capacity (%" PRIu64 " blocks)\n",
                image_bytes, blocks_needed, offset_blocks, cap.total_blocks);
            exit_code = 2;
            goto cleanup;
        }
        fprintf(stderr,
            "oronix-usb-flash: writing %s (%" PRIu64 " bytes, %" PRIu64 " blocks @ LBA %" PRIu64
            ") to %s %s...\n",
            in_path, image_bytes, blocks_needed, offset_blocks,
            inq.vendor, inq.product);
        rc = flash_write_from_fd(&bot, &cap, offset_blocks, in_fd, image_bytes,
                                 yes_overwrite_device, verify_readback, stderr);
        if (rc < 0) {
            fprintf(stderr, "oronix-usb-flash: write%s failed: %s\n",
                    verify_readback ? "/verify" : "", strerror(-rc));
            goto cleanup;
        }
        fprintf(stderr, "oronix-usb-flash: wrote %" PRIu64 " bytes%s successfully\n",
                image_bytes, verify_readback ? " and verified byte-for-byte" : "");
        exit_code = 0;
    }

cleanup:
    if (bot.claimed) {
        (void)bot.transport.release_interface(bot.transport.ctx, dev_cfg.iface_num, reattach);
    }
    if (owns_usb_fd) close(usb_fd);
    if (in_fd >= 0) close(in_fd);
    return exit_code;
}
#endif /* ORONIX_USB_FLASH_TEST */
