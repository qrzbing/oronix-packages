/*
 * Comprehensive host unit & mock BOT block-device E2E tests for cli/oronix-usb-flash.c:
 *   1. USB Mass Storage BOT descriptor discovery (class=08, subclass=06, proto=50)
 *   2. CBW (31B) / CSW (13B) codec & strict signature/tag/status/residue validation
 *   3. INQUIRY, READ CAPACITY (10) & automatic fallback to READ CAPACITY (16)
 *   4. Overflow-safe LBA validation & mandatory --yes-overwrite-device refusal
 *   5. Unit Attention retry, STALL/CLEAR_HALT recovery, bad CSW / Phase Error reset recovery
 *   6. Full end-to-end mock BOT block device: --info, --read, --write + --verify (incl.
 *      partial trailing sector zero-padding, multi-chunk > 64 KiB transfers, and verify
 *      mismatch detection), plus READ(16)/WRITE(16) command selection for > 2^32 LBAs!
 */
#define ORONIX_USB_FLASH_TEST 1
#include "oronix-usb-flash.c"
#include <sys/wait.h>

static int g_passed = 0;

static void check(bool cond, const char *msg) {
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", msg);
        exit(1);
    }
    g_passed++;
}

/* -------------------------------------------------------------------------
 * Stateful In-Memory Mock USB Mass Storage BOT Block Device
 * ------------------------------------------------------------------------- */

enum mock_bot_stage {
    MBOT_EXPECT_CBW = 0,
    MBOT_DATA_IN,
    MBOT_DATA_OUT,
    MBOT_SEND_CSW
};

struct mock_bot_disk {
    uint8_t *storage;
    uint64_t num_blocks;
    uint32_t block_size;
    bool     simulate_gt_2tb;   /* READ CAP(10) returns 0xFFFFFFFF -> RC16 */
    uint64_t rc16_virtual_blocks;

    int      unit_attn_remaining;
    bool     stall_next_data_in;
    bool     stall_next_csw;
    bool     corrupt_next_csw_sig;
    bool     corrupt_next_csw_tag;
    bool     corrupt_next_write_byte;
    bool     phase_error_next_csw;
    bool     sync_cache_illegal_req;

    int      reset_count;
    int      clear_halt_count;
    int      sync_cache_count;
    int      write10_count;
    int      write16_count;
    int      read10_count;
    int      read16_count;

    enum mock_bot_stage stage;
    uint32_t cur_tag;
    uint32_t cur_data_len;
    uint32_t cur_offset;
    uint8_t  cur_op;
    uint64_t cur_lba;
    uint32_t cur_blocks;
    uint8_t  data_buf[131072];
    uint8_t  csw_status;
    uint32_t csw_residue;

    uint8_t  sense_key;
    uint8_t  sense_asc;
    uint8_t  sense_ascq;
};

static void mock_disk_init(struct mock_bot_disk *d, uint64_t num_blocks, uint32_t block_size) {
    memset(d, 0, sizeof(*d));
    d->num_blocks = num_blocks;
    d->block_size = block_size;
    d->storage = (uint8_t *)calloc((size_t)(num_blocks * (uint64_t)block_size), 1U);
    check(d->storage != NULL, "allocate mock disk storage");
    d->stage = MBOT_EXPECT_CBW;
}

static void mock_disk_destroy(struct mock_bot_disk *d) {
    free(d->storage);
    d->storage = NULL;
}

static int mock_bot_ctrl(void *vctx, uint8_t rt, uint8_t req, uint16_t val, uint16_t idx,
                         void *data, uint16_t len, unsigned int timeout_ms) {
    (void)val; (void)idx; (void)data; (void)len; (void)timeout_ms;
    struct mock_bot_disk *d = (struct mock_bot_disk *)vctx;
    if (rt == 0x21U && req == 0xFFU) {
        d->reset_count++;
        d->stage = MBOT_EXPECT_CBW;
        return 0;
    }
    return -EPIPE;
}

static int mock_bot_clear_halt(void *vctx, uint8_t ep) {
    (void)ep;
    struct mock_bot_disk *d = (struct mock_bot_disk *)vctx;
    d->clear_halt_count++;
    return 0;
}

static int mock_bot_claim(void *vctx, int iface) {
    (void)vctx; (void)iface;
    return 0;
}

static int mock_bot_release(void *vctx, int iface, bool reattach) {
    (void)vctx; (void)iface; (void)reattach;
    return 0;
}

static void mock_disk_fail_sense(struct mock_bot_disk *d, uint8_t sk, uint8_t asc, uint8_t ascq) {
    d->sense_key = sk;
    d->sense_asc = asc;
    d->sense_ascq = ascq;
    d->csw_status = BOT_CSW_FAILED;
    d->csw_residue = d->cur_data_len;
}

static int mock_bot_bulk(void *vctx, uint8_t ep, void *data, int length, unsigned int timeout_ms) {
    (void)timeout_ms;
    struct mock_bot_disk *d = (struct mock_bot_disk *)vctx;
    uint8_t *buf = (uint8_t *)data;
    bool is_in = (ep & 0x80U) != 0U;

    if (d->stage == MBOT_EXPECT_CBW) {
        if (is_in || length != (int)BOT_CBW_LEN) return -EIO;
        if (rd_le32(buf) != BOT_CBW_SIGNATURE) return -EPIPE;

        d->cur_tag      = rd_le32(buf + 4);
        d->cur_data_len = rd_le32(buf + 8);
        d->cur_offset   = 0U;
        uint8_t *cdb    = buf + 15;
        d->cur_op       = cdb[0];
        d->csw_status   = BOT_CSW_PASSED;
        d->csw_residue  = 0U;

        if (d->cur_op == SCSI_OP_TEST_UNIT_READY) {
            if (d->unit_attn_remaining > 0) {
                d->unit_attn_remaining--;
                mock_disk_fail_sense(d, SCSI_SENSE_UNIT_ATTN, 0x28, 0x00);
            }
            d->stage = MBOT_SEND_CSW;
            return length;
        }

        if (d->cur_op == SCSI_OP_REQUEST_SENSE) {
            memset(d->data_buf, 0, 18);
            d->data_buf[0] = 0x70;
            d->data_buf[2] = d->sense_key;
            d->data_buf[7] = 10;
            d->data_buf[12] = d->sense_asc;
            d->data_buf[13] = d->sense_ascq;
            d->sense_key = 0; d->sense_asc = 0; d->sense_ascq = 0;
            d->cur_data_len = 18;
            d->stage = MBOT_DATA_IN;
            return length;
        }

        if (d->cur_op == SCSI_OP_INQUIRY) {
            memset(d->data_buf, 0, 36);
            d->data_buf[0] = 0x00; /* Direct Access Block Device */
            d->data_buf[1] = 0x80; /* Removable */
            memcpy(d->data_buf + 8,  "ORONIX  ", 8);
            memcpy(d->data_buf + 16, "Mock FlashDisk  ", 16);
            memcpy(d->data_buf + 32, "1.00", 4);
            d->cur_data_len = 36;
            d->stage = MBOT_DATA_IN;
            return length;
        }

        if (d->cur_op == SCSI_OP_READ_CAP_10) {
            memset(d->data_buf, 0, 8);
            if (d->simulate_gt_2tb) {
                wr_be32(d->data_buf + 0, 0xFFFFFFFFU);
                wr_be32(d->data_buf + 4, d->block_size);
            } else {
                wr_be32(d->data_buf + 0, (uint32_t)(d->num_blocks - 1ULL));
                wr_be32(d->data_buf + 4, d->block_size);
            }
            d->cur_data_len = 8;
            d->stage = MBOT_DATA_IN;
            return length;
        }

        if (d->cur_op == SCSI_OP_SERVICE_ACT_IN && cdb[1] == SCSI_SAI_READ_CAP_16) {
            memset(d->data_buf, 0, 32);
            uint64_t blocks = d->rc16_virtual_blocks ? d->rc16_virtual_blocks : d->num_blocks;
            wr_be64(d->data_buf + 0, blocks - 1ULL);
            wr_be32(d->data_buf + 8, d->block_size);
            d->cur_data_len = 32;
            d->stage = MBOT_DATA_IN;
            return length;
        }

        if (d->cur_op == SCSI_OP_READ_10 || d->cur_op == SCSI_OP_READ_16) {
            if (d->cur_op == SCSI_OP_READ_10) {
                d->read10_count++;
                d->cur_lba = rd_be32(cdb + 2);
                d->cur_blocks = (uint32_t)(((uint16_t)cdb[7] << 8) | cdb[8]);
            } else {
                d->read16_count++;
                d->cur_lba = rd_be64(cdb + 2);
                d->cur_blocks = rd_be32(cdb + 10);
            }
            uint64_t map_lba = d->simulate_gt_2tb ? (d->cur_lba % d->num_blocks) : d->cur_lba;
            if (map_lba + d->cur_blocks > d->num_blocks) {
                mock_disk_fail_sense(d, SCSI_SENSE_ILLEGAL_REQ, 0x21, 0x00);
                d->stage = MBOT_SEND_CSW;
                return length;
            }
            size_t bytes = (size_t)d->cur_blocks * (size_t)d->block_size;
            memcpy(d->data_buf, d->storage + map_lba * d->block_size, bytes);
            d->cur_data_len = (uint32_t)bytes;
            d->stage = MBOT_DATA_IN;
            return length;
        }

        if (d->cur_op == SCSI_OP_WRITE_10 || d->cur_op == SCSI_OP_WRITE_16) {
            if (d->cur_op == SCSI_OP_WRITE_10) {
                d->write10_count++;
                d->cur_lba = rd_be32(cdb + 2);
                d->cur_blocks = (uint32_t)(((uint16_t)cdb[7] << 8) | cdb[8]);
            } else {
                d->write16_count++;
                d->cur_lba = rd_be64(cdb + 2);
                d->cur_blocks = rd_be32(cdb + 10);
            }
            d->stage = MBOT_DATA_OUT;
            return length;
        }

        if (d->cur_op == SCSI_OP_SYNC_CACHE_10) {
            d->sync_cache_count++;
            if (d->sync_cache_illegal_req) {
                mock_disk_fail_sense(d, SCSI_SENSE_ILLEGAL_REQ, 0x20, 0x00);
            }
            d->stage = MBOT_SEND_CSW;
            return length;
        }

        mock_disk_fail_sense(d, SCSI_SENSE_ILLEGAL_REQ, 0x20, 0x00);
        d->stage = MBOT_SEND_CSW;
        return length;
    }

    if (d->stage == MBOT_DATA_IN) {
        if (!is_in) return -EIO;
        if (d->stall_next_data_in) {
            d->stall_next_data_in = false;
            d->csw_status = BOT_CSW_FAILED;
            d->csw_residue = d->cur_data_len - d->cur_offset;
            d->stage = MBOT_SEND_CSW;
            return -EPIPE;
        }
        uint32_t rem = d->cur_data_len - d->cur_offset;
        uint32_t n = ((uint32_t)length < rem) ? (uint32_t)length : rem;
        memcpy(buf, d->data_buf + d->cur_offset, n);
        d->cur_offset += n;
        if (d->cur_offset >= d->cur_data_len) {
            d->stage = MBOT_SEND_CSW;
        }
        return (int)n;
    }

    if (d->stage == MBOT_DATA_OUT) {
        if (is_in) return -EIO;
        uint32_t rem = d->cur_data_len - d->cur_offset;
        uint32_t n = ((uint32_t)length < rem) ? (uint32_t)length : rem;
        memcpy(d->data_buf + d->cur_offset, buf, n);
        d->cur_offset += n;
        if (d->cur_offset >= d->cur_data_len) {
            uint64_t map_lba = d->simulate_gt_2tb ? (d->cur_lba % d->num_blocks) : d->cur_lba;
            if (map_lba + d->cur_blocks <= d->num_blocks) {
                memcpy(d->storage + map_lba * d->block_size, d->data_buf, d->cur_data_len);
                if (d->corrupt_next_write_byte && d->cur_data_len > 0U) {
                    d->corrupt_next_write_byte = false;
                    d->storage[map_lba * d->block_size] ^= 0xFFU;
                }
            } else {
                mock_disk_fail_sense(d, SCSI_SENSE_ILLEGAL_REQ, 0x21, 0x00);
            }
            d->stage = MBOT_SEND_CSW;
        }
        return (int)n;
    }

    if (d->stage == MBOT_SEND_CSW) {
        if (!is_in || length != (int)BOT_CSW_LEN) return -EIO;
        if (d->stall_next_csw) {
            d->stall_next_csw = false;
            return -EPIPE;
        }
        uint32_t sig = d->corrupt_next_csw_sig ? 0xDEADBEEFU : BOT_CSW_SIGNATURE;
        uint32_t tag = d->corrupt_next_csw_tag ? (d->cur_tag ^ 1U) : d->cur_tag;
        uint8_t  st  = d->phase_error_next_csw ? BOT_CSW_PHASE_ERROR : d->csw_status;
        d->corrupt_next_csw_sig = false;
        d->corrupt_next_csw_tag = false;
        d->phase_error_next_csw = false;

        wr_le32(buf + 0, sig);
        wr_le32(buf + 4, tag);
        wr_le32(buf + 8, d->csw_residue);
        buf[12] = st;
        d->stage = MBOT_EXPECT_CBW;
        return BOT_CSW_LEN;
    }

    return -EIO;
}

static struct bot_handle make_mock_bot_handle(struct mock_bot_disk *d) {
    struct bot_handle h;
    memset(&h, 0, sizeof(h));
    h.transport.ctx = d;
    h.transport.control_transfer = mock_bot_ctrl;
    h.transport.bulk_transfer = mock_bot_bulk;
    h.transport.clear_halt = mock_bot_clear_halt;
    h.transport.disconnect_and_claim = mock_bot_claim;
    h.transport.release_interface = mock_bot_release;
    h.dev.vid = 0x0781U;
    h.dev.pid = 0x5583U;
    h.dev.iface_num = 0;
    h.dev.bulk_in_ep = 0x81U;
    h.dev.bulk_in_mps = 512U;
    h.dev.bulk_out_ep = 0x02U;
    h.dev.bulk_out_mps = 512U;
    h.lun = 0;
    h.next_tag = 100U;
    return h;
}

/* -------------------------------------------------------------------------
 * Test 1: BOT Descriptor Discovery
 * ------------------------------------------------------------------------- */

static void test_bot_descriptors(void) {
    /* Composite device: if0=HID (03/01/01), if1=Mass Storage BOT (08/06/50) */
    const uint8_t desc[] = {
        /* Device descriptor (18B) */
        18, USB_DESC_DEVICE, 0x00, 0x02, 0x00, 0x00, 0x00, 64,
        0x81, 0x07, 0x83, 0x55, 0x00, 0x01, 1, 2, 3, 1,
        /* Config descriptor (9B) */
        9, USB_DESC_CONFIG, 55, 0, 2, 1, 0, 0x80, 100,
        /* Interface 0: HID */
        9, USB_DESC_INTERFACE, 0, 0, 1, 0x03, 0x01, 0x01, 0,
        7, USB_DESC_ENDPOINT, 0x83, 0x03, 8, 0, 10,
        /* Interface 1: Mass Storage SCSI BOT */
        9, USB_DESC_INTERFACE, 1, 0, 2, 0x08, 0x06, 0x50, 0,
        7, USB_DESC_ENDPOINT, 0x81, 0x02, 0x00, 0x02, 0, /* 512B Bulk IN */
        7, USB_DESC_ENDPOINT, 0x02, 0x02, 0x00, 0x02, 0  /* 512B Bulk OUT */
    };
    struct msc_bot_device_cfg cfg;
    check(msc_bot_parse_descriptors(desc, sizeof(desc), -1, &cfg) == 0, "discover MSC BOT iface 1");
    check(cfg.vid == 0x0781U && cfg.pid == 0x5583U && cfg.iface_num == 1, "VID/PID/iface");
    check(cfg.bulk_in_ep == 0x81U && cfg.bulk_in_mps == 512U &&
          cfg.bulk_out_ep == 0x02U && cfg.bulk_out_mps == 512U, "BOT bulk endpoints");
    check(msc_bot_parse_descriptors(desc, sizeof(desc), 0, &cfg) == -ENODEV,
          "forced non-BOT interface 0 rejected");

    /* Verify flash_read_usbfs_descriptors on real temp file */
    char tmp[] = "/tmp/oronix-flash-desc-XXXXXX";
    int fd = mkstemp(tmp);
    check(fd >= 0, "mkstemp for descriptor test");
    check(write(fd, desc, sizeof(desc)) == (ssize_t)sizeof(desc), "write desc");
    uint8_t rbuf[256];
    ssize_t rlen = flash_read_usbfs_descriptors(fd, rbuf, sizeof(rbuf));
    close(fd);
    unlink(tmp);
    check(rlen == (ssize_t)sizeof(desc) && memcmp(rbuf, desc, sizeof(desc)) == 0,
          "flash_read_usbfs_descriptors reads full blob");
}

/* -------------------------------------------------------------------------
 * Test 2: CBW / CSW Codec & Validation
 * ------------------------------------------------------------------------- */

static void test_cbw_csw_codecs(void) {
    struct bot_cbw cbw;
    memset(&cbw, 0, sizeof(cbw));
    cbw.tag = 0x12345678U;
    cbw.data_len = 512U;
    cbw.flags = BOT_FLAG_DATA_IN;
    cbw.lun = 1U;
    cbw.cb_len = 10U;
    cbw.cb[0] = SCSI_OP_READ_10;

    uint8_t raw[BOT_CBW_LEN];
    check(bot_encode_cbw(&cbw, raw) == 0, "encode valid CBW");
    check(memcmp(raw, "USBC", 4U) == 0, "CBW signature USBC");
    check(rd_le32(raw + 4) == 0x12345678U && rd_le32(raw + 8) == 512U, "CBW tag & len");
    check(raw[12] == 0x80U && raw[13] == 1U && raw[14] == 10U && raw[15] == SCSI_OP_READ_10,
          "CBW flags/lun/cblen/cdb");

    cbw.cb_len = 0U;
    check(bot_encode_cbw(&cbw, raw) == -EINVAL, "reject CBW cb_len=0");
    cbw.cb_len = 17U;
    check(bot_encode_cbw(&cbw, raw) == -EINVAL, "reject CBW cb_len>16");

    /* Valid CSW */
    uint8_t csw_raw[BOT_CSW_LEN] = {
        'U', 'S', 'B', 'S',
        0x78, 0x56, 0x34, 0x12,
        0x00, 0x00, 0x00, 0x00,
        BOT_CSW_PASSED
    };
    struct bot_csw csw;
    check(bot_decode_and_validate_csw(csw_raw, 0x12345678U, 512U, &csw) == 0 &&
          csw.status == BOT_CSW_PASSED && csw.residue == 0U, "decode valid CSW");

    /* Bad signature */
    csw_raw[0] = 'X';
    check(bot_decode_and_validate_csw(csw_raw, 0x12345678U, 512U, &csw) == -EPROTO, "reject bad CSW sig");
    csw_raw[0] = 'U';

    /* Mismatched tag */
    check(bot_decode_and_validate_csw(csw_raw, 0x99999999U, 512U, &csw) == -EPROTO, "reject CSW tag mismatch");

    /* Invalid status > 2 */
    csw_raw[12] = 0x03U;
    check(bot_decode_and_validate_csw(csw_raw, 0x12345678U, 512U, &csw) == -EPROTO, "reject CSW status > 2");
    csw_raw[12] = BOT_CSW_PASSED;

    /* Residue > expected data_len */
    wr_le32(csw_raw + 8, 1024U);
    check(bot_decode_and_validate_csw(csw_raw, 0x12345678U, 512U, &csw) == -EPROTO,
          "reject CSW residue > data_len");
}

/* -------------------------------------------------------------------------
 * Test 3: INQUIRY, READ CAPACITY (10)/(16), & LBA Overflow Guards
 * ------------------------------------------------------------------------- */

static void test_scsi_parsers_and_overflow_guards(void) {
    /* INQUIRY trimming + non-ASCII sanitization */
    uint8_t inq_raw[36];
    memset(inq_raw, 0, sizeof(inq_raw));
    inq_raw[0] = 0x00;
    inq_raw[1] = 0x80;
    memcpy(inq_raw + 8,  "SanDisk ", 8);
    memcpy(inq_raw + 16, "Ultra\x01USB 3.0   ", 16);
    memcpy(inq_raw + 32, "1.27", 4);
    struct scsi_inquiry_info inq;
    check(scsi_parse_inquiry(inq_raw, sizeof(inq_raw), &inq) == 0, "parse INQUIRY");
    check(inq.removable && strcmp(inq.vendor, "SanDisk") == 0 &&
          strcmp(inq.product, "Ultra USB 3.0") == 0 && strcmp(inq.revision, "1.27") == 0,
          "INQUIRY fields trimmed & sanitized");

    /* READ CAPACITY (10) normal 32 GiB drive */
    uint8_t rc10[8];
    wr_be32(rc10 + 0, 67108863U); /* 64M blocks = 32 GiB @ 512B */
    wr_be32(rc10 + 4, 512U);
    struct scsi_capacity_info cap;
    bool needs_rc16 = false;
    check(scsi_parse_read_cap_10(rc10, sizeof(rc10), &cap, &needs_rc16) == 0, "parse RC10");
    check(!needs_rc16 && cap.total_blocks == 67108864ULL && cap.block_size == 512U &&
          cap.total_bytes == 34359738368ULL, "RC10 32 GiB exact values");

    /* READ CAPACITY (10) sentinel 0xFFFFFFFF -> triggers RC16 fallback */
    wr_be32(rc10 + 0, 0xFFFFFFFFU);
    check(scsi_parse_read_cap_10(rc10, sizeof(rc10), &cap, &needs_rc16) == 0 && needs_rc16,
          "RC10 0xFFFFFFFF signals READ CAPACITY(16) fallback");

    /* READ CAPACITY (16) 4 TiB drive */
    uint8_t rc16[32];
    memset(rc16, 0, sizeof(rc16));
    wr_be64(rc16 + 0, 8589934591ULL); /* 8G blocks = 4 TiB @ 512B */
    wr_be32(rc16 + 8, 512U);
    check(scsi_parse_read_cap_16(rc16, sizeof(rc16), &cap) == 0, "parse RC16");
    check(cap.used_rc16 && cap.total_blocks == 8589934592ULL &&
          cap.total_bytes == 4398046511104ULL, "RC16 4 TiB exact values");

    /* Reject zero / non-power-of-two block size & uint64 overflow */
    wr_be32(rc10 + 0, 100U);
    wr_be32(rc10 + 4, 0U);
    check(scsi_parse_read_cap_10(rc10, sizeof(rc10), &cap, &needs_rc16) == -EPROTO, "reject block_size=0");
    wr_be64(rc16 + 0, UINT64_MAX);
    wr_be32(rc16 + 8, 512U);
    check(scsi_parse_read_cap_16(rc16, sizeof(rc16), &cap) == -EOVERFLOW, "reject RC16 last_lba=UINT64_MAX");

    /* Strict LBA overflow & range validation */
    check(flash_validate_block_range(1000ULL, 512U, 0ULL, 1000ULL) == 0, "exact full range valid");
    check(flash_validate_block_range(1000ULL, 512U, 500ULL, 501ULL) == -ENOSPC, "oversized range rejected");
    check(flash_validate_block_range(1000ULL, 512U, 1000ULL, 1ULL) == -ERANGE, "offset == total rejected");
    check(flash_validate_block_range(1000ULL, 512U, UINT64_MAX - 5ULL, 10ULL) == -ERANGE,
          "uint64 wraparound offset rejected");
    check(flash_validate_block_range(UINT64_MAX / 2ULL, 512U, 100ULL, UINT64_MAX - 50ULL) == -ENOSPC,
          "uint64 wraparound count rejected without overflow");

    /* 10-byte vs 16-byte SCSI command boundary */
    check(!scsi_needs_16byte_rw(0xFFFFFFFEULL, 2U), "LBA 0xFFFFFFFE + 2 fits in 32-bit RW(10)");
    check(scsi_needs_16byte_rw(0xFFFFFFFFULL, 2U),  "LBA 0xFFFFFFFF + 2 switches to RW(16)");
    check(scsi_needs_16byte_rw(0x100000000ULL, 1U), "LBA >= 2^32 switches to RW(16)");

    /* CLI number parsers */
    uint64_t u64 = 0;
    int iv = 0;
    check(flash_parse_u64("1234567890123", &u64) && u64 == 1234567890123ULL, "flash_parse_u64");
    check(!flash_parse_u64("-5", &u64) && !flash_parse_u64("12abc", &u64), "reject bad u64");
    check(flash_parse_int_range("15", 0, 15, &iv) && iv == 15 && !flash_parse_int_range("16", 0, 15, &iv),
          "flash_parse_int_range");
}

/* -------------------------------------------------------------------------
 * Test 4: Mock BOT Disk E2E (TUR Retry, STALL Recovery, Write/Verify, RC16)
 * ------------------------------------------------------------------------- */

static void test_mock_bot_e2e(void) {
    /* 4a. 512 blocks * 512B = 256 KiB mock flash drive */
    struct mock_bot_disk disk;
    mock_disk_init(&disk, 512ULL, 512U);
    disk.unit_attn_remaining = 2; /* Two Unit Attention responses before ready */

    struct bot_handle bot = make_mock_bot_handle(&disk);

    struct scsi_sense sense;
    check(scsi_test_unit_ready_with_retry(&bot, &sense) == 0,
          "TEST UNIT READY recovers after 2 Unit Attention retries");
    check(disk.unit_attn_remaining == 0, "consumed both Unit Attention events");

    /* INQUIRY + READ CAPACITY(10) */
    struct scsi_inquiry_info inq;
    check(scsi_inquiry(&bot, &inq) == 0, "INQUIRY succeeded");
    check(strcmp(inq.vendor, "ORONIX") == 0 && strcmp(inq.product, "Mock FlashDisk") == 0,
          "INQUIRY returned mock strings");

    struct scsi_capacity_info cap;
    check(scsi_read_capacity(&bot, &cap) == 0, "READ CAPACITY(10) succeeded");
    check(!cap.used_rc16 && cap.total_blocks == 512ULL && cap.block_size == 512U,
          "capacity 512 blocks x 512B");

    /* Create test image of 131,300 bytes (> 2x 64 KiB chunks + non-sector-aligned tail!) */
    char tmp_dir[] = "/tmp/oronix-flash-test-XXXXXX";
    check(mkdtemp(tmp_dir) != NULL, "mkdtemp for flash E2E");
    char img_path[256], out_path[256];
    snprintf(img_path, sizeof(img_path), "%s/image.img", tmp_dir);
    snprintf(out_path, sizeof(out_path), "%s/dump.img", tmp_dir);

    const size_t img_size = 131300U; /* 256.445 blocks -> 257 blocks written */
    uint8_t *img_data = (uint8_t *)malloc(img_size);
    check(img_data != NULL, "alloc test image");
    for (size_t i = 0; i < img_size; i++) {
        img_data[i] = (uint8_t)((i * 131U + 17U) & 0xFFU);
    }
    int img_fd = open(img_path, O_RDWR | O_CREAT | O_TRUNC, 0600);
    check(img_fd >= 0 && write_all_file(img_fd, img_data, img_size) == 0, "write test image file");

    /* 4b. Refuse write when yes_overwrite_device == false! */
    check(flash_write_from_fd(&bot, &cap, 10ULL, img_fd, img_size, false, true, NULL) == -EACCES,
          "REFUSES write without yes_overwrite_device");
    check(disk.write10_count == 0, "zero USB writes occurred when refused");

    /* 4c. Refuse oversized image (offset 300 + 257 > 512 blocks) */
    check(flash_write_from_fd(&bot, &cap, 300ULL, img_fd, img_size, true, false, NULL) == -ENOSPC,
          "REFUSES oversized image write");
    check(disk.write10_count == 0, "zero USB writes occurred on oversized image");

    /* 4d. Valid write + SYNCHRONIZE CACHE + byte-for-byte --verify at offset LBA 10 */
    check(flash_write_from_fd(&bot, &cap, 10ULL, img_fd, img_size, true, true, NULL) == 0,
          "multi-chunk write + sync + byte-for-byte verify succeeds");
    check(disk.write10_count == 3, "wrote 257 blocks in 3 bounded <=64 KiB WRITE(10) chunks");
    check(disk.sync_cache_count == 1, "issued SYNCHRONIZE CACHE (10)");
    check(memcmp(disk.storage + 10U * 512U, img_data, img_size) == 0,
          "mock disk contents match image byte-for-byte");
    /* Verify partial trailing sector bytes were zero-padded! */
    size_t tail_zero_bytes = 257U * 512U - img_size;
    bool tail_all_zero = true;
    for (size_t i = 0; i < tail_zero_bytes; i++) {
        if (disk.storage[10U * 512U + img_size + i] != 0U) tail_all_zero = false;
    }
    check(tail_all_zero, "partial final sector cleanly zero-padded");

    /* 4e. Read back to file via flash_open_output_file + flash_read_to_fd and verify exact bytes */
    /* Refuse symlinks and non-regular files for --out */
    char sym_out[256];
    snprintf(sym_out, sizeof(sym_out), "%s/sym.img", tmp_dir);
    check(symlink(img_path, sym_out) == 0, "create output symlink");
    check(flash_open_output_file(sym_out) == -ELOOP, "flash_open_output_file refuses symlink (-ELOOP)");
    unlink(sym_out);
    check(flash_open_output_file("/dev/null") == -EINVAL, "flash_open_output_file refuses /dev/null");

    int out_fd = flash_open_output_file(out_path);
    check(out_fd >= 0, "open readback file via flash_open_output_file");
    check(flash_read_to_fd(&bot, &cap, 10ULL, 257ULL, out_fd, NULL) == 0, "flash_read_to_fd succeeds");
    check(close(out_fd) == 0, "close readback file cleanly");
    out_fd = open(out_path, O_RDONLY | O_CLOEXEC);
    check(out_fd >= 0, "reopen readback file for verification");
    uint8_t *dump = (uint8_t *)malloc(257U * 512U);
    check(dump != NULL, "alloc dump");
    check(read_full_file(out_fd, dump, 257U * 512U) == (ssize_t)(257U * 512U), "read dump file");
    check(memcmp(dump, img_data, img_size) == 0, "readback dump matches original image");
    close(out_fd);
    free(dump);

    /* 4f. Detect silent bitflip on --verify! */
    disk.corrupt_next_write_byte = true;
    check(flash_write_from_fd(&bot, &cap, 10ULL, img_fd, 4096U, true, true, NULL) == -EILSEQ,
          "--verify catches corrupted write byte (-EILSEQ)");

    /* 4g. SYNC CACHE Illegal Request tolerated cleanly on simple flash drives */
    disk.sync_cache_illegal_req = true;
    check(flash_write_from_fd(&bot, &cap, 10ULL, img_fd, 4096U, true, true, NULL) == 0,
          "tolerates Illegal Request on SYNCHRONIZE CACHE(10)");
    disk.sync_cache_illegal_req = false;

    /* 4h. STALL on CSW -> CLEAR_HALT + retry CSW succeeds! */
    disk.stall_next_csw = true;
    int prev_ch = disk.clear_halt_count;
    check(scsi_inquiry(&bot, &inq) == 0, "CSW STALL recovered via CLEAR_HALT + retry");
    check(disk.clear_halt_count == prev_ch + 1, "CLEAR_HALT invoked on CSW STALL");

    /* 4i. STALL on Data-In -> CLEAR_HALT + read CSW Failed cleanly! */
    disk.stall_next_data_in = true;
    prev_ch = disk.clear_halt_count;
    check(scsi_inquiry(&bot, &inq) == -EIO, "Data-In STALL cleared and surfaced as error");
    check(disk.clear_halt_count == prev_ch + 1, "CLEAR_HALT invoked on Data-In STALL");

    /* 4j. Bad CSW signature, bad CSW tag, and CSW Phase Error trigger BOT Reset Recovery */
    int prev_rst = disk.reset_count;
    disk.corrupt_next_csw_sig = true;
    check(scsi_inquiry(&bot, &inq) == -EPROTO && disk.reset_count == prev_rst + 1,
          "bad CSW signature triggers BOT reset recovery");

    prev_rst = disk.reset_count;
    disk.corrupt_next_csw_tag = true;
    check(scsi_inquiry(&bot, &inq) == -EPROTO && disk.reset_count == prev_rst + 1,
          "bad CSW tag triggers BOT reset recovery");

    prev_rst = disk.reset_count;
    disk.phase_error_next_csw = true;
    check(scsi_inquiry(&bot, &inq) == -EPROTO && disk.reset_count == prev_rst + 1,
          "CSW Phase Error (0x02) triggers BOT reset recovery");

    /* Device still works cleanly after BOT Reset Recovery! */
    check(scsi_inquiry(&bot, &inq) == 0, "device operational after BOT reset recovery");

    /* 4k. > 2 TiB drive: READ CAPACITY(10) returns 0xFFFFFFFF -> RC16 + WRITE(16)/READ(16) */
    disk.simulate_gt_2tb = true;
    disk.rc16_virtual_blocks = 0x100000200ULL; /* > 2^32 blocks */
    check(scsi_read_capacity(&bot, &cap) == 0 && cap.used_rc16 &&
          cap.total_blocks == 0x100000200ULL, "auto-fallback to READ CAPACITY(16)");
    int prev_w16 = disk.write16_count;
    int prev_r16 = disk.read16_count;
    check(flash_write_from_fd(&bot, &cap, 0x100000000ULL, img_fd, 4096U, true, true, NULL) == 0,
          "write+verify above 2^32 LBA succeeds");
    check(disk.write16_count == prev_w16 + 1 && disk.read16_count == prev_r16 + 1,
          "automatically selected WRITE(16) and READ(16) above 2^32 LBA");

    close(img_fd);
    free(img_data);
    unlink(img_path);
    unlink(out_path);
    rmdir(tmp_dir);
    mock_disk_destroy(&disk);
}

static int run_flash_bin(char *const argv[]) {
    pid_t pid = fork();
    check(pid >= 0, "fork flash CLI test");
    if (pid == 0) {
        int devnull = open("/dev/null", O_WRONLY);
        if (devnull >= 0) {
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            close(devnull);
        }
        execv("./oronix-usb-flash", argv);
        _exit(127);
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

static void test_cli_binary_safety_guards(void) {
    if (access("./oronix-usb-flash", X_OK) != 0) return;

    char *argv_help[] = { "oronix-usb-flash", "--help", NULL };
    check(run_flash_bin(argv_help) == 0, "CLI --help exits 0");

    char *argv_ver[] = { "oronix-usb-flash", "--version", NULL };
    check(run_flash_bin(argv_ver) == 0, "CLI --version exits 0");

    /* Missing --yes-overwrite-device MUST exit 2 before touching device */
    char empty_path[] = "/tmp/oronix-flash-empty-XXXXXX";
    int efd = mkstemp(empty_path);
    check(efd >= 0, "mkstemp empty file");
    close(efd);

    char *argv_no_yes[] = {
        "oronix-usb-flash", "--write", "--in", empty_path, "/dev/bus/usb/001/002", NULL
    };
    check(run_flash_bin(argv_no_yes) == 2, "CLI refuses --write without --yes-overwrite-device");

    /* Empty file rejected with exit 2 */
    char *argv_empty[] = {
        "oronix-usb-flash", "--write", "--in", empty_path,
        "--yes-overwrite-device", "/dev/bus/usb/001/002", NULL
    };
    check(run_flash_bin(argv_empty) == 2, "CLI refuses empty 0-byte image");
    unlink(empty_path);

    /* Non-regular file (/dev/null) rejected with exit 2 */
    char *argv_nonreg[] = {
        "oronix-usb-flash", "--write", "--in", "/dev/null",
        "--yes-overwrite-device", "/dev/bus/usb/001/002", NULL
    };
    check(run_flash_bin(argv_nonreg) == 2, "CLI refuses non-regular image /dev/null");
}

int main(void) {
    test_bot_descriptors();
    test_cbw_csw_codecs();
    test_scsi_parsers_and_overflow_guards();
    test_mock_bot_e2e();
    test_cli_binary_safety_guards();
    printf("test_oronix_usb_flash PASSED (%d assertions)\n", g_passed);
    return 0;
}
