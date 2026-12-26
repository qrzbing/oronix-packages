/*
 * Comprehensive host unit & live E2E tests for cli/oronix-usb-serial.c:
 *   1. USB descriptor parsing & auto-detection for all 5 chipsets (+ CH9102/CH343 CDC->CH340 fallback)
 *   2. Control packet builders (baud divisors, LCR, DTR/RTS, init, purge) for all 5 chipsets
 *   3. FTDI 2-byte status header stripping (single/multi-chunk, status-only, 64B & 512B MPS)
 *   4. RFC 2217 state machine (loopback security, IAC escaping, byte-by-byte split SB, DoS cap)
 *   5. Live loopback TCP RFC 2217 server against an in-memory mock FTDI backend
 *   6. Live Linux PTY + symlink bidirectional relay against an in-memory mock CDC backend
 */
#define ORONIX_USB_SERIAL_TEST 1
#include "oronix-usb-serial.c"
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
 * Helpers to construct synthetic USB descriptor blobs
 * ------------------------------------------------------------------------- */

struct desc_builder {
    uint8_t buf[1024];
    size_t  len;
};

static void db_init_device(struct desc_builder *b, uint16_t vid, uint16_t pid, uint8_t cls) {
    memset(b, 0, sizeof(*b));
    uint8_t dev[18] = {
        18, USB_DESC_DEVICE, 0x00, 0x02,
        cls, 0x00, 0x00, 64,
        (uint8_t)(vid & 0xFFU), (uint8_t)(vid >> 8),
        (uint8_t)(pid & 0xFFU), (uint8_t)(pid >> 8),
        0x00, 0x01, 1, 2, 3, 1
    };
    memcpy(b->buf, dev, sizeof(dev));
    b->len = sizeof(dev);
    /* Config descriptor placeholder (9B) */
    uint8_t cfg[9] = { 9, USB_DESC_CONFIG, 9, 0, 1, 1, 0, 0x80, 50 };
    memcpy(b->buf + b->len, cfg, sizeof(cfg));
    b->len += sizeof(cfg);
}

static void db_add_iface(struct desc_builder *b, uint8_t num, uint8_t alt,
                         uint8_t cls, uint8_t sub, uint8_t proto) {
    uint8_t iface[9] = { 9, USB_DESC_INTERFACE, num, alt, 2, cls, sub, proto, 0 };
    memcpy(b->buf + b->len, iface, sizeof(iface));
    b->len += sizeof(iface);
}

static void db_add_cdc_union(struct desc_builder *b, uint8_t ctrl_if, uint8_t data_if) {
    uint8_t u[5] = { 5, USB_DESC_CS_INTERFACE, 0x06, ctrl_if, data_if };
    memcpy(b->buf + b->len, u, sizeof(u));
    b->len += sizeof(u);
}

static void db_add_ep(struct desc_builder *b, uint8_t addr, uint8_t attrs, uint16_t mps) {
    uint8_t ep[7] = {
        7, USB_DESC_ENDPOINT, addr, attrs,
        (uint8_t)(mps & 0xFFU), (uint8_t)(mps >> 8), 0
    };
    memcpy(b->buf + b->len, ep, sizeof(ep));
    b->len += sizeof(ep);
}

/* -------------------------------------------------------------------------
 * Mock USB Transport (records control transfers + in-memory RX/TX pipes)
 * ------------------------------------------------------------------------- */

struct ctrl_record {
    uint8_t  bmRequestType;
    uint8_t  bRequest;
    uint16_t wValue;
    uint16_t wIndex;
    uint16_t wLength;
    uint8_t  data[16];
};

struct mock_usb_dev {
    pthread_mutex_t mu;
    struct ctrl_record ctrls[64];
    size_t num_ctrls;
    int claimed_ifaces[8];
    size_t num_claimed;
    int released_ifaces[8];
    size_t num_released;

    uint8_t tx_buf[4096];
    size_t  tx_len;

    uint8_t rx_buf[4096];
    size_t  rx_len;
    size_t  rx_pos;
    bool    disconnected;
};

static void mock_usb_init(struct mock_usb_dev *m) {
    memset(m, 0, sizeof(*m));
    pthread_mutex_init(&m->mu, NULL);
}

static void mock_usb_destroy(struct mock_usb_dev *m) {
    pthread_mutex_destroy(&m->mu);
}

static void mock_usb_queue_rx(struct mock_usb_dev *m, const uint8_t *data, size_t len) {
    pthread_mutex_lock(&m->mu);
    if (m->rx_len + len <= sizeof(m->rx_buf)) {
        memcpy(m->rx_buf + m->rx_len, data, len);
        m->rx_len += len;
    }
    pthread_mutex_unlock(&m->mu);
}

static int mock_ctrl_xfer(void *vctx, uint8_t rt, uint8_t req, uint16_t val, uint16_t idx,
                          void *data, uint16_t len, unsigned int timeout_ms) {
    (void)timeout_ms;
    struct mock_usb_dev *m = (struct mock_usb_dev *)vctx;
    pthread_mutex_lock(&m->mu);
    if (m->disconnected) {
        pthread_mutex_unlock(&m->mu);
        return -ENODEV;
    }
    if (m->num_ctrls < 64U) {
        struct ctrl_record *r = &m->ctrls[m->num_ctrls++];
        r->bmRequestType = rt;
        r->bRequest = req;
        r->wValue = val;
        r->wIndex = idx;
        r->wLength = len;
        if (data && len > 0U && len <= sizeof(r->data)) {
            memcpy(r->data, data, len);
        }
    }
    pthread_mutex_unlock(&m->mu);
    return (int)len;
}

static int mock_bulk_xfer(void *vctx, uint8_t ep, void *data, int length, unsigned int timeout_ms) {
    struct mock_usb_dev *m = (struct mock_usb_dev *)vctx;
    if ((ep & 0x80U) == 0U) {
        /* Bulk OUT */
        pthread_mutex_lock(&m->mu);
        if (m->disconnected) {
            pthread_mutex_unlock(&m->mu);
            return -ENODEV;
        }
        size_t copy = (size_t)length;
        if (m->tx_len + copy > sizeof(m->tx_buf)) {
            copy = sizeof(m->tx_buf) - m->tx_len;
        }
        memcpy(m->tx_buf + m->tx_len, data, copy);
        m->tx_len += copy;
        pthread_mutex_unlock(&m->mu);
        return (int)copy;
    }

    /* Bulk IN: wait briefly for queued RX bytes */
    unsigned int waited = 0U;
    while (waited <= timeout_ms) {
        pthread_mutex_lock(&m->mu);
        if (m->disconnected) {
            pthread_mutex_unlock(&m->mu);
            return -ENODEV;
        }
        if (m->rx_pos < m->rx_len) {
            size_t avail = m->rx_len - m->rx_pos;
            if (avail > (size_t)length) avail = (size_t)length;
            memcpy(data, m->rx_buf + m->rx_pos, avail);
            m->rx_pos += avail;
            pthread_mutex_unlock(&m->mu);
            return (int)avail;
        }
        pthread_mutex_unlock(&m->mu);
        if (waited + 5U > timeout_ms) break;
        sleep_ms(5U);
        waited += 5U;
    }
    return -ETIMEDOUT;
}

static int mock_clear_halt(void *vctx, uint8_t ep) {
    (void)vctx;
    (void)ep;
    return 0;
}

static int mock_claim(void *vctx, int iface) {
    struct mock_usb_dev *m = (struct mock_usb_dev *)vctx;
    pthread_mutex_lock(&m->mu);
    if (m->num_claimed < 8U) m->claimed_ifaces[m->num_claimed++] = iface;
    pthread_mutex_unlock(&m->mu);
    return 0;
}

static int mock_release(void *vctx, int iface) {
    struct mock_usb_dev *m = (struct mock_usb_dev *)vctx;
    pthread_mutex_lock(&m->mu);
    if (m->num_released < 8U) m->released_ifaces[m->num_released++] = iface;
    pthread_mutex_unlock(&m->mu);
    return 0;
}

static struct usb_transport make_mock_transport(struct mock_usb_dev *m) {
    struct usb_transport t;
    t.ctx = m;
    t.control_transfer = mock_ctrl_xfer;
    t.bulk_transfer = mock_bulk_xfer;
    t.clear_halt = mock_clear_halt;
    t.disconnect_and_claim = mock_claim;
    t.release_interface = mock_release;
    return t;
}

/* -------------------------------------------------------------------------
 * Test 1: Descriptor Parsing & Chipset Auto-Detection
 * ------------------------------------------------------------------------- */

static void test_descriptors_and_detection(void) {
    struct desc_builder b;
    struct usb_parsed_desc pd;
    struct usb_serial_device_cfg cfg;

    /* 1a. ESP32-S3 CDC-ACM composite (if0=CDC ctrl, if1=CDC data, if2=JTAG vendor) */
    db_init_device(&b, 0x303AU, 0x1001U, 0xEFU);
    db_add_iface(&b, 0, 0, USB_CLASS_COMM, USB_SUBCLASS_ACM, 0x01);
    db_add_cdc_union(&b, 0, 1);
    db_add_ep(&b, 0x82, 0x03, 64);
    db_add_iface(&b, 1, 0, USB_CLASS_CDC_DATA, 0x00, 0x00);
    db_add_ep(&b, 0x81, 0x02, 64);
    db_add_ep(&b, 0x01, 0x02, 64);
    db_add_iface(&b, 2, 0, 0xFF, 0xFF, 0x01);
    db_add_ep(&b, 0x83, 0x02, 64);
    db_add_ep(&b, 0x03, 0x02, 64);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse ESP32-S3 descriptors");
    check(pd.vid == 0x303AU && pd.pid == 0x1001U && pd.num_ifaces == 3U, "ESP32-S3 VID/PID/ifaces");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == 0, "auto-detect ESP32-S3 CDC");
    check(cfg.driver == DRV_CDC && cfg.ctrl_iface == 0 && cfg.data_iface == 1, "CDC ctrl/data pair");
    check(cfg.bulk_in_ep == 0x81U && cfg.bulk_out_ep == 0x01U && cfg.bulk_in_mps == 64U, "CDC endpoints");

    /* 1b. WCH CH9102/CH343 (1a86:55d4) WITH CDC interfaces -> prefers CDC-ACM */
    db_init_device(&b, 0x1A86U, 0x55D4U, 0x02U);
    db_add_iface(&b, 0, 0, USB_CLASS_COMM, USB_SUBCLASS_ACM, 0x01);
    db_add_cdc_union(&b, 0, 1);
    db_add_ep(&b, 0x85, 0x03, 8);
    db_add_iface(&b, 1, 0, USB_CLASS_CDC_DATA, 0x00, 0x00);
    db_add_ep(&b, 0x86, 0x02, 64);
    db_add_ep(&b, 0x06, 0x02, 64);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse CH9102 CDC descriptors");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == 0, "probe CH9102 CDC");
    check(cfg.driver == DRV_CDC, "1a86:55d4 prefers CDC-ACM when CDC interface is present");

    /* 1c. WCH CH9102/CH343 (1a86:55d4) WITHOUT CDC interfaces -> falls back to CH340 */
    db_init_device(&b, 0x1A86U, 0x55D4U, 0xFFU);
    db_add_iface(&b, 0, 0, 0xFF, 0x01, 0x02);
    db_add_ep(&b, 0x82, 0x02, 32);
    db_add_ep(&b, 0x02, 0x02, 32);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse CH9102 vendor descriptors");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == 0, "probe CH9102 fallback");
    check(cfg.driver == DRV_CH340 && cfg.bulk_in_ep == 0x82U && cfg.bulk_out_ep == 0x02U,
          "1a86:55d4 falls back to CH340 when no CDC interface");

    /* 1d. Classic WCH CH340 (1a86:7523) */
    db_init_device(&b, 0x1A86U, 0x7523U, 0xFFU);
    db_add_iface(&b, 0, 0, 0xFF, 0x01, 0x02);
    db_add_ep(&b, 0x82, 0x02, 32);
    db_add_ep(&b, 0x02, 0x02, 32);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse CH340");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == 0 && cfg.driver == DRV_CH340, "detect CH340");

    /* 1e. Silicon Labs CP2102 (10c4:ea60) */
    db_init_device(&b, 0x10C4U, 0xEA60U, 0x00U);
    db_add_iface(&b, 0, 0, 0xFF, 0x00, 0x00);
    db_add_ep(&b, 0x81, 0x02, 64);
    db_add_ep(&b, 0x01, 0x02, 64);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse CP2102");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == 0 && cfg.driver == DRV_CP210X, "detect CP210x");

    /* 1f. FTDI FT2232H (0403:6010) dual-channel HS 512B MPS, selecting interface 1 */
    db_init_device(&b, 0x0403U, 0x6010U, 0x00U);
    db_add_iface(&b, 0, 0, 0xFF, 0xFF, 0xFF);
    db_add_ep(&b, 0x81, 0x02, 512);
    db_add_ep(&b, 0x02, 0x02, 512);
    db_add_iface(&b, 1, 0, 0xFF, 0xFF, 0xFF);
    db_add_ep(&b, 0x83, 0x02, 512);
    db_add_ep(&b, 0x04, 0x02, 512);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse FT2232H");
    check(usb_serial_probe_device(&pd, DRV_AUTO, 1, &cfg) == 0, "probe FT2232H iface 1");
    check(cfg.driver == DRV_FTDI && cfg.ctrl_iface == 1 && cfg.ftdi_multi_channel &&
          cfg.bulk_in_ep == 0x83U && cfg.bulk_out_ep == 0x04U && cfg.bulk_in_mps == 512U,
          "FT2232H iface 1 endpoints & multi-channel flag");

    /* 1g. Prolific PL2303 (067b:2303) and PL2303G/HXN (067b:23a3) */
    db_init_device(&b, 0x067BU, 0x23A3U, 0x00U);
    db_add_iface(&b, 0, 0, 0xFF, 0x00, 0x00);
    db_add_ep(&b, 0x83, 0x02, 64);
    db_add_ep(&b, 0x02, 0x02, 64);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse PL2303G");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == 0 &&
          cfg.driver == DRV_PL2303 && cfg.pl2303_is_hxn,
          "detect PL2303G HXN");

    /* 1h. Unknown non-CDC device rejected on DRV_AUTO, accepted with forced --driver */
    db_init_device(&b, 0xCAFEU, 0xBABEU, 0xFFU);
    db_add_iface(&b, 0, 0, 0xFF, 0x00, 0x00);
    db_add_ep(&b, 0x81, 0x02, 64);
    db_add_ep(&b, 0x01, 0x02, 64);
    check(usb_parse_descriptors(b.buf, b.len, &pd) == 0, "parse unknown vendor dev");
    check(usb_serial_probe_device(&pd, DRV_AUTO, -1, &cfg) == -ENODEV, "unknown dev rejected on auto");
    check(usb_serial_probe_device(&pd, DRV_CP210X, -1, &cfg) == 0 && cfg.driver == DRV_CP210X,
          "forced --driver cp210x overrides auto");

    /* 1i. Malformed descriptors */
    uint8_t short_desc[10] = { 10, USB_DESC_DEVICE };
    check(usb_parse_descriptors(short_desc, sizeof(short_desc), &pd) == -EINVAL, "reject short descriptor");

    /* 1j. read_usbfs_descriptors from real seekable FD + CLI parsing helpers */
    char tmp_path[] = "/tmp/oronix-serial-desc-XXXXXX";
    int dfd = mkstemp(tmp_path);
    check(dfd >= 0, "mkstemp for descriptor read test");
    check(write(dfd, b.buf, b.len) == (ssize_t)b.len, "write synthetic descriptor blob");
    uint8_t read_back[1024];
    ssize_t rlen = read_usbfs_descriptors(dfd, read_back, sizeof(read_back));
    close(dfd);
    unlink(tmp_path);
    check(rlen == (ssize_t)b.len && memcmp(read_back, b.buf, b.len) == 0,
          "read_usbfs_descriptors reads full blob from offset 0");

    enum serial_driver_type drv = DRV_AUTO;
    check(parse_driver_name("cdc", &drv) && drv == DRV_CDC && strcmp(driver_name(drv), "cdc") == 0, "driver cdc");
    check(parse_driver_name("ch340", &drv) && drv == DRV_CH340 && strcmp(driver_name(drv), "ch340") == 0, "driver ch340");
    check(parse_driver_name("cp210x", &drv) && drv == DRV_CP210X && strcmp(driver_name(drv), "cp210x") == 0, "driver cp210x");
    check(parse_driver_name("ftdi", &drv) && drv == DRV_FTDI && strcmp(driver_name(drv), "ftdi") == 0, "driver ftdi");
    check(parse_driver_name("pl2303", &drv) && drv == DRV_PL2303 && strcmp(driver_name(drv), "pl2303") == 0, "driver pl2303");
    check(!parse_driver_name("unknown", &drv), "reject unknown driver");
    int ival = -1;
    uint32_t uval = 0;
    check(parse_nonneg_int("42", &ival) && ival == 42 && !parse_nonneg_int("-1", &ival), "parse_nonneg_int");
    check(parse_u32_range("115200", 50U, 12000000U, &uval) && uval == 115200U &&
          !parse_u32_range("10", 50U, 12000000U, &uval), "parse_u32_range");
}

/* -------------------------------------------------------------------------
 * Test 2: All 5 Chipset Control Packet Builders & USB Control Sequences
 * ------------------------------------------------------------------------- */

static void test_chipset_control_packets(void) {
    /* 2a. Pure encoding checks */
    struct serial_line_cfg l8n1 = { 115200U, 8U, PARITY_NONE, STOP_1, true, false };
    struct serial_line_cfg l7e2 = { 921600U, 7U, PARITY_EVEN, STOP_2, false, true };

    /* CDC */
    uint8_t cdc_buf[7];
    cdc_encode_line_coding(&l8n1, cdc_buf);
    check(cdc_buf[0] == 0x00 && cdc_buf[1] == 0xC2 && cdc_buf[2] == 0x01 && cdc_buf[3] == 0x00 &&
          cdc_buf[4] == 0x00 && cdc_buf[5] == 0x00 && cdc_buf[6] == 0x08, "CDC 115200 8N1");
    cdc_encode_line_coding(&l7e2, cdc_buf);
    check(cdc_buf[4] == 0x02 && cdc_buf[5] == 0x02 && cdc_buf[6] == 0x07, "CDC 7E2");
    check(cdc_encode_ctrl_line_state(false, false) == 0x0000U, "CDC DTR=0 RTS=0");
    check(cdc_encode_ctrl_line_state(true, false)  == 0x0001U, "CDC DTR=1 RTS=0");
    check(cdc_encode_ctrl_line_state(false, true)  == 0x0002U, "CDC DTR=0 RTS=1");
    check(cdc_encode_ctrl_line_state(true, true)   == 0x0003U, "CDC DTR=1 RTS=1");

    /* CH340 */
    check(ch340_calc_baud_windex(9600U)    == 0xB282U, "CH340 9600 divisor 0xB282");
    check(ch340_calc_baud_windex(115200U)  == 0xCC83U, "CH340 115200 divisor 0xCC83");
    check(ch340_calc_baud_windex(230400U)  == 0xE683U, "CH340 230400 divisor 0xE683");
    check(ch340_calc_baud_windex(460800U)  == 0xF383U, "CH340 460800 divisor 0xF383");
    check(ch340_calc_baud_windex(921600U)  == 0xF387U, "CH340 921600 divisor 0xF387");
    check(ch340_calc_baud_windex(1500000U) == 0xF887U, "CH340 1500000 divisor 0xF887");
    check(ch340_encode_lcr(&l8n1) == 0x00C3U, "CH340 LCR 8N1");
    check(ch340_encode_lcr(&l7e2) == 0x00DEU, "CH340 LCR 7E2");
    check(ch340_encode_modem_ctrl(false, false) == 0x00FFU, "CH340 active-low DTR=0 RTS=0");
    check(ch340_encode_modem_ctrl(true, false)  == 0x00DFU, "CH340 active-low DTR=1 RTS=0");
    check(ch340_encode_modem_ctrl(false, true)  == 0x00BFU, "CH340 active-low DTR=0 RTS=1");
    check(ch340_encode_modem_ctrl(true, true)   == 0x009FU, "CH340 active-low DTR=1 RTS=1");

    /* CP210x */
    check(cp210x_encode_line_ctl(&l8n1) == 0x0800U, "CP210x 8N1");
    check(cp210x_encode_line_ctl(&l7e2) == 0x0722U, "CP210x 7E2");
    check(cp210x_encode_mhs(true, false) == 0x0301U, "CP210x MHS DTR=1 RTS=0");
    check(cp210x_encode_mhs(false, true) == 0x0302U, "CP210x MHS DTR=0 RTS=1");

    /* FTDI */
    uint16_t fv = 0, fi = 0;
    ftdi_encode_baud(9600U, 1, false, &fv, &fi);
    check(fv == 0x4138U && fi == 0x0000U, "FTDI 9600 baud divisor");
    ftdi_encode_baud(115200U, 1, false, &fv, &fi);
    check(fv == 0x001AU && fi == 0x0000U, "FTDI 115200 baud divisor");
    ftdi_encode_baud(921600U, 1, false, &fv, &fi);
    check(fv == 0x8003U && fi == 0x0000U, "FTDI 921600 baud divisor");
    ftdi_encode_baud(105000U, 2, true, &fv, &fi);
    check(fv == 0x401CU && fi == 0x0102U, "FTDI multi-channel fractional bit16 in wIndex");
    check(ftdi_encode_data(&l8n1) == 0x0008U, "FTDI 8N1");
    check(ftdi_encode_data(&l7e2) == 0x1207U, "FTDI 7E2");
    check(ftdi_encode_modem_ctrl(true, true) == 0x0303U, "FTDI modem ctrl DTR=1 RTS=1");

    /* 2b. Full init + close sequence verification on mock transport for all 5 drivers */
    enum serial_driver_type drivers[] = { DRV_CDC, DRV_CH340, DRV_CP210X, DRV_FTDI, DRV_PL2303 };
    for (size_t i = 0; i < sizeof(drivers) / sizeof(drivers[0]); i++) {
        struct mock_usb_dev m;
        mock_usb_init(&m);

        struct usb_serial_handle h;
        memset(&h, 0, sizeof(h));
        h.transport = make_mock_transport(&m);
        h.dev.driver = drivers[i];
        h.dev.ctrl_iface = 0;
        h.dev.data_iface = (drivers[i] == DRV_CDC) ? 1 : 0;
        h.dev.bulk_in_ep = 0x81;
        h.dev.bulk_in_mps = 64;
        h.dev.bulk_out_ep = 0x02;
        h.dev.bulk_out_mps = 64;
        h.line = l8n1;
        pthread_mutex_init(&h.io_mu, NULL);

        check(serial_init_device(&h) == 0, "serial_init_device succeeds");
        if (drivers[i] == DRV_CDC) {
            check(m.num_claimed == 2U, "CDC claims both ctrl and data interfaces");
            check(m.num_ctrls == 2U && m.ctrls[0].bRequest == 0x20U && m.ctrls[1].bRequest == 0x22U,
                  "CDC issues SET_LINE_CODING + SET_CONTROL_LINE_STATE");
        } else if (drivers[i] == DRV_CH340) {
            check(m.num_ctrls == 5U && m.ctrls[0].bRequest == 0xA1U &&
                  m.ctrls[1].bRequest == 0x9AU && m.ctrls[1].wValue == 0x1312U &&
                  m.ctrls[2].wValue == 0x0F2CU && m.ctrls[3].wValue == 0x2518U &&
                  m.ctrls[4].bRequest == 0xA4U, "CH340 init sequence");
        } else if (drivers[i] == DRV_CP210X) {
            check(m.num_ctrls == 4U && m.ctrls[0].bRequest == 0x00U && m.ctrls[0].wValue == 0x0001U &&
                  m.ctrls[1].bRequest == 0x1EU && m.ctrls[2].bRequest == 0x03U &&
                  m.ctrls[3].bRequest == 0x07U, "CP210x init sequence");
        } else if (drivers[i] == DRV_FTDI) {
            check(m.num_ctrls == 4U && m.ctrls[0].bRequest == 0x00U &&
                  m.ctrls[1].bRequest == 0x03U && m.ctrls[2].bRequest == 0x04U &&
                  m.ctrls[3].bRequest == 0x01U, "FTDI init sequence");
        } else if (drivers[i] == DRV_PL2303) {
            check(m.num_ctrls == 4U && m.ctrls[2].bRequest == 0x20U && m.ctrls[3].bRequest == 0x22U,
                  "PL2303 init sequence");
        }

        check(serial_purge(&h, SERIAL_PURGE_BOTH) == 0, "serial_purge succeeds");
        serial_close_device(&h);
        check(m.num_released == m.num_claimed, "all claimed interfaces released on close");
        pthread_mutex_destroy(&h.io_mu);
        mock_usb_destroy(&m);
    }
}

/* -------------------------------------------------------------------------
 * Test 3: FTDI 2-Byte Status Header Stripping
 * ------------------------------------------------------------------------- */

static void test_ftdi_stripping(void) {
    uint8_t out[1024];

    /* 3a. Status-only 2-byte heartbeat packet -> 0 bytes */
    uint8_t status_only[2] = { 0x01, 0x60 };
    check(ftdi_strip_status_headers(status_only, 2U, 64U, out, sizeof(out)) == 0U,
          "FTDI status-only 2B packet yields 0 bytes");

    /* 3b. Truncated 1-byte packet -> 0 bytes */
    check(ftdi_strip_status_headers(status_only, 1U, 64U, out, sizeof(out)) == 0U,
          "FTDI 1B packet yields 0 bytes");

    /* 3c. Single 64B chunk -> 62B payload */
    uint8_t pkt64[64];
    pkt64[0] = 0x01; pkt64[1] = 0x60;
    for (int i = 0; i < 62; i++) pkt64[2 + i] = (uint8_t)('A' + (i % 26));
    size_t n = ftdi_strip_status_headers(pkt64, 64U, 64U, out, sizeof(out));
    check(n == 62U && memcmp(out, pkt64 + 2, 62U) == 0, "FTDI single 64B packet -> 62B");

    /* 3d. Multi-chunk 64 + 64 + 10 = 138 bytes @ MPS=64 -> 62 + 62 + 8 = 132 bytes */
    uint8_t multi[138];
    multi[0] = 0x01; multi[1] = 0x60;
    memset(multi + 2, '1', 62);
    multi[64] = 0x01; multi[65] = 0x60;
    memset(multi + 66, '2', 62);
    multi[128] = 0x01; multi[129] = 0x60;
    memcpy(multi + 130, "ABCDEFGH", 8);
    n = ftdi_strip_status_headers(multi, sizeof(multi), 64U, out, sizeof(out));
    check(n == 132U, "FTDI 3-chunk total 132B");
    check(out[0] == '1' && out[61] == '1' && out[62] == '2' && out[123] == '2' &&
          memcmp(out + 124, "ABCDEFGH", 8U) == 0, "FTDI 3-chunk exact payload bytes");

    /* 3e. Trailing status-only 2B chunk (64 + 2 = 66B) -> 62B */
    uint8_t trail[66];
    memcpy(trail, pkt64, 64);
    trail[64] = 0x01; trail[65] = 0x60;
    n = ftdi_strip_status_headers(trail, sizeof(trail), 64U, out, sizeof(out));
    check(n == 62U && memcmp(out, pkt64 + 2, 62U) == 0, "FTDI trailing 2B status stripped");

    /* 3f. High-Speed 512B MPS (512 + 5 = 517B -> 510 + 3 = 513B) */
    uint8_t hs[517];
    hs[0] = 0x31; hs[1] = 0x60;
    memset(hs + 2, 0x5A, 510);
    hs[512] = 0x31; hs[513] = 0x60;
    hs[514] = 0xDE; hs[515] = 0xAD; hs[516] = 0xFF;
    n = ftdi_strip_status_headers(hs, sizeof(hs), 512U, out, sizeof(out));
    check(n == 513U && out[0] == 0x5A && out[509] == 0x5A &&
          out[510] == 0xDE && out[511] == 0xAD && out[512] == 0xFF,
          "FTDI High-Speed 512B MPS stripping");
}

/* -------------------------------------------------------------------------
 * Test 4: RFC 2217 State Machine & Loopback Security
 * ------------------------------------------------------------------------- */

struct rfc_capture {
    uint8_t raw_out[2048];
    size_t  raw_len;
    uint8_t serial_tx[2048];
    size_t  tx_len;
    struct serial_line_cfg last_line;
    int line_calls;
    bool last_dtr;
    bool last_rts;
    int modem_calls;
    uint8_t last_purge;
    int purge_calls;
};

static int cap_send_raw(void *vctx, const uint8_t *buf, size_t len) {
    struct rfc_capture *c = (struct rfc_capture *)vctx;
    check(c->raw_len + len <= sizeof(c->raw_out), "rfc capture raw overflow");
    memcpy(c->raw_out + c->raw_len, buf, len);
    c->raw_len += len;
    return 0;
}

static int cap_serial_tx(void *vctx, const uint8_t *buf, size_t len) {
    struct rfc_capture *c = (struct rfc_capture *)vctx;
    check(c->tx_len + len <= sizeof(c->serial_tx), "rfc capture tx overflow");
    memcpy(c->serial_tx + c->tx_len, buf, len);
    c->tx_len += len;
    return 0;
}

static int cap_line_cfg(void *vctx, const struct serial_line_cfg *cfg) {
    struct rfc_capture *c = (struct rfc_capture *)vctx;
    c->last_line = *cfg;
    c->line_calls++;
    return 0;
}

static int cap_modem_ctrl(void *vctx, bool dtr, bool rts) {
    struct rfc_capture *c = (struct rfc_capture *)vctx;
    c->last_dtr = dtr;
    c->last_rts = rts;
    c->modem_calls++;
    return 0;
}

static int cap_purge(void *vctx, uint8_t mask) {
    struct rfc_capture *c = (struct rfc_capture *)vctx;
    c->last_purge = mask;
    c->purge_calls++;
    return 0;
}

static void test_rfc2217_state_machine(void) {
    /* 4a. Loopback bind enforcement */
    char host[64];
    uint16_t port = 0;
    check(rfc2217_parse_bind_spec("4000", false, false, host, sizeof(host), &port) == 0 &&
          strcmp(host, "127.0.0.1") == 0 && port == 4000U, "default bind 127.0.0.1:4000");
    check(rfc2217_parse_bind_spec("127.0.0.1:4001", false, false, host, sizeof(host), &port) == 0 &&
          port == 4001U, "explicit 127.0.0.1:4001");
    check(rfc2217_parse_bind_spec("[::1]:4002", false, false, host, sizeof(host), &port) == 0 &&
          strcmp(host, "::1") == 0 && port == 4002U, "IPv6 loopback [::1]:4002");
    check(rfc2217_parse_bind_spec("localhost:4003", false, false, host, sizeof(host), &port) == 0,
          "localhost accepted");
    check(rfc2217_parse_bind_spec("0.0.0.0:4000", false, false, host, sizeof(host), &port) == -EACCES,
          "0.0.0.0 rejected without --allow-non-loopback");
    check(rfc2217_parse_bind_spec("[::]:4000", false, false, host, sizeof(host), &port) == -EACCES,
          "[::] rejected without --allow-non-loopback");
    check(rfc2217_parse_bind_spec("192.168.1.50:4000", false, false, host, sizeof(host), &port) == -EACCES,
          "LAN IP rejected without --allow-non-loopback");
    check(rfc2217_parse_bind_spec("0.0.0.0:4000", true, false, host, sizeof(host), &port) == 0,
          "0.0.0.0 permitted with --allow-non-loopback");
    check(rfc2217_parse_bind_spec("0", false, false, host, sizeof(host), &port) == -EINVAL,
          "port 0 rejected when disallow_port_zero");
    check(rfc2217_parse_bind_spec("70000", false, false, host, sizeof(host), &port) == -ERANGE,
          "port > 65535 rejected");

    /* 4b. Byte-by-byte split frames, IAC 0xFF escaping in data & SB, DoS cap */
    struct rfc_capture cap;
    memset(&cap, 0, sizeof(cap));
    struct serial_line_cfg init_cfg = { 115200U, 8U, PARITY_NONE, STOP_1, false, false };
    struct rfc2217_callbacks cbs = {
        &cap, cap_send_raw, cap_serial_tx, cap_line_cfg, cap_modem_ctrl, cap_purge
    };
    struct rfc2217_session sess;
    rfc2217_init(&sess, &init_cfg, &cbs);

    /* Feed data with escaped 0xFF + SET-BAUDRATE 65535 (contains 0xFF 0xFF in payload!) */
    const uint8_t stream[] = {
        'H', 'i', TELNET_IAC, TELNET_IAC, '!',
        /* SET-BAUDRATE 65535 (0x0000FFFF) -> each 0xFF doubled inside SB */
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_BAUDRATE,
            0x00, 0x00, TELNET_IAC, TELNET_IAC, TELNET_IAC, TELNET_IAC,
        TELNET_IAC, TELNET_SE,
        /* SET-CONTROL DTR ON (8), then RTS ON (11), then DTR OFF (9) */
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_CONTROL, 8, TELNET_IAC, TELNET_SE,
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_CONTROL, 11, TELNET_IAC, TELNET_SE,
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_CONTROL, 9, TELNET_IAC, TELNET_SE,
        /* PURGE-DATA BOTH (3) */
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_PURGE_DATA, 3, TELNET_IAC, TELNET_SE,
        /* SET-PARITY EVEN (RFC2217=3 -> internal PARITY_EVEN=2) */
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_PARITY, 3, TELNET_IAC, TELNET_SE
    };
    for (size_t i = 0; i < sizeof(stream); i++) {
        check(rfc2217_feed_input(&sess, &stream[i], 1U) == 0, "feed byte-by-byte");
    }

    const uint8_t exp_tx[5] = { 'H', 'i', 0xFF, '!', 0 };
    check(cap.tx_len == 4U && memcmp(cap.serial_tx, exp_tx, 4U) == 0,
          "IAC 0xFF 0xFF unescaped to single 0xFF in serial TX");
    check(cap.last_line.baud == 65535U, "SET-BAUDRATE 65535 decoded with escaped 0xFF inside SB");
    check(cap.last_line.parity == PARITY_EVEN, "SET-PARITY 3 mapped to PARITY_EVEN");
    check(cap.modem_calls == 3 && !cap.last_dtr && cap.last_rts, "SET-CONTROL DTR/RTS sequence");
    check(cap.purge_calls == 1 && cap.last_purge == 3U, "PURGE-DATA invoked with mask 3");

    /* Verify server reply for SET-BAUDRATE 65535 escaped 0xFF bytes properly! */
    const uint8_t exp_baud_reply[] = {
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, 101,
        0x00, 0x00, 0xFF, 0xFF, 0xFF, 0xFF,
        TELNET_IAC, TELNET_SE
    };
    check(cap.raw_len >= sizeof(exp_baud_reply) &&
          memcmp(cap.raw_out, exp_baud_reply, sizeof(exp_baud_reply)) == 0,
          "SET-BAUDRATE reply cmd=101 escapes 0xFF bytes in 4B payload");

    /* 4c. Oversized SB DoS cap (> 64 bytes) ignored cleanly, next valid SB works */
    cap.raw_len = 0;
    uint8_t dos[128];
    dos[0] = TELNET_IAC; dos[1] = TELNET_SB; dos[2] = TELNET_OPT_COM_PORT; dos[3] = RFC2217_SET_BAUDRATE;
    memset(dos + 4, 0x41, 120);
    dos[124] = TELNET_IAC; dos[125] = TELNET_SE;
    check(rfc2217_feed_input(&sess, dos, 126U) == 0, "oversized SB does not crash");
    check(cap.raw_len == 0U, "oversized SB produces no reply and is dropped");

    const uint8_t query_dtr[] = {
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_CONTROL, 7, TELNET_IAC, TELNET_SE
    };
    check(rfc2217_feed_input(&sess, query_dtr, sizeof(query_dtr)) == 0, "valid SB after oversized SB");
    const uint8_t exp_dtr_off[] = {
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, 105, 9, TELNET_IAC, TELNET_SE
    };
    check(cap.raw_len == sizeof(exp_dtr_off) &&
          memcmp(cap.raw_out, exp_dtr_off, sizeof(exp_dtr_off)) == 0,
          "query DTR after oversized SB replies 105/9 (DTR OFF)");
}

/* -------------------------------------------------------------------------
 * Test 5: Live Loopback TCP RFC 2217 Server + Mock FTDI Backend
 * ------------------------------------------------------------------------- */

struct rfc_srv_arg {
    struct usb_serial_handle *serial;
    int listen_fd;
    volatile int stop;
};

static void *rfc_srv_thread(void *arg) {
    struct rfc_srv_arg *a = (struct rfc_srv_arg *)arg;
    (void)run_rfc2217_server(a->serial, a->listen_fd, &a->stop, true);
    return NULL;
}

static ssize_t recv_with_timeout(int fd, uint8_t *buf, size_t cap, int timeout_ms) {
    struct pollfd pfd = { fd, POLLIN, 0 };
    if (poll(&pfd, 1, timeout_ms) <= 0) return -ETIMEDOUT;
    return recv(fd, buf, cap, 0);
}

static bool contains_seq(const uint8_t *hay, size_t hlen, const uint8_t *needle, size_t nlen) {
    if (nlen == 0U || hlen < nlen) return false;
    for (size_t i = 0; i + nlen <= hlen; i++) {
        if (memcmp(hay + i, needle, nlen) == 0) return true;
    }
    return false;
}

static void test_live_rfc2217_tcp_bridge(void) {
    struct mock_usb_dev m;
    mock_usb_init(&m);

    struct usb_serial_handle serial;
    memset(&serial, 0, sizeof(serial));
    serial.transport = make_mock_transport(&m);
    serial.dev.driver = DRV_FTDI;
    serial.dev.vid = 0x0403U;
    serial.dev.pid = 0x6001U;
    serial.dev.ctrl_iface = 0;
    serial.dev.data_iface = 0;
    serial.dev.bulk_in_ep = 0x81U;
    serial.dev.bulk_in_mps = 64U;
    serial.dev.bulk_out_ep = 0x02U;
    serial.dev.bulk_out_mps = 64U;
    serial.line.baud = 115200U;
    serial.line.data_bits = 8U;
    serial.line.parity = PARITY_NONE;
    serial.line.stop_bits = STOP_1;
    pthread_mutex_init(&serial.io_mu, NULL);
    check(serial_init_device(&serial) == 0, "init mock FTDI for TCP test");

    uint16_t bound_port = 0;
    check(rfc2217_listen_socket("0.0.0.0", 0U, true, &bound_port) == -EACCES,
          "rfc2217_listen_socket rejects resolved 0.0.0.0 when require_loopback=true");
    check(rfc2217_listen_socket("::", 0U, true, &bound_port) == -EACCES,
          "rfc2217_listen_socket rejects resolved :: when require_loopback=true");
    int lfd = rfc2217_listen_socket("127.0.0.1", 0U, true, &bound_port);
    check(lfd >= 0 && bound_port > 0U, "listen on ephemeral 127.0.0.1 port");

    struct rfc_srv_arg sarg = { &serial, lfd, 0 };
    pthread_t th;
    check(pthread_create(&th, NULL, rfc_srv_thread, &sarg) == 0, "start RFC 2217 server thread");

    /* Connect loopback TCP client */
    int cfd = socket(AF_INET, SOCK_STREAM, 0);
    check(cfd >= 0, "create client TCP socket");
    struct sockaddr_in sin;
    memset(&sin, 0, sizeof(sin));
    sin.sin_family = AF_INET;
    sin.sin_port = htons(bound_port);
    inet_pton(AF_INET, "127.0.0.1", &sin.sin_addr);
    check(connect(cfd, (struct sockaddr *)&sin, sizeof(sin)) == 0, "connect to RFC 2217 server");

    /* Read Telnet greeting */
    uint8_t rbuf[512];
    ssize_t rn = recv_with_timeout(cfd, rbuf, sizeof(rbuf), 1000);
    check(rn >= 18, "received Telnet RFC 2217 greeting");

    /* Send esptool-like baud switch to 921600 (0x000E1000), DTR=1, RTS=0, and escaped data */
    const uint8_t req[] = {
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_BAUDRATE,
            0x00, 0x0E, 0x10, 0x00, TELNET_IAC, TELNET_SE,
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, RFC2217_SET_CONTROL, 8, TELNET_IAC, TELNET_SE,
        0xC0, 0x00, TELNET_IAC, TELNET_IAC, 0xC0 /* SLIP frame containing 0xFF */
    };
    check(send_all_fd(cfd, req, sizeof(req)) == 0, "send RFC 2217 commands + SLIP payload");

    /* Collect acknowledgements */
    uint8_t acks[512];
    size_t ack_len = 0;
    for (int tries = 0; tries < 20 && ack_len < 17U; tries++) {
        ssize_t n = recv_with_timeout(cfd, acks + ack_len, sizeof(acks) - ack_len, 100);
        if (n > 0) ack_len += (size_t)n;
    }
    const uint8_t exp_baud_ack[] = {
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, 101, 0x00, 0x0E, 0x10, 0x00, TELNET_IAC, TELNET_SE
    };
    const uint8_t exp_dtr_ack[] = {
        TELNET_IAC, TELNET_SB, TELNET_OPT_COM_PORT, 105, 8, TELNET_IAC, TELNET_SE
    };
    check(contains_seq(acks, ack_len, exp_baud_ack, sizeof(exp_baud_ack)), "TCP received 921600 ack");
    check(contains_seq(acks, ack_len, exp_dtr_ack, sizeof(exp_dtr_ack)), "TCP received DTR ON ack");

    /* Verify mock USB backend received exact unescaped SLIP bytes */
    for (int tries = 0; tries < 20; tries++) {
        pthread_mutex_lock(&m.mu);
        size_t txl = m.tx_len;
        pthread_mutex_unlock(&m.mu);
        if (txl >= 4U) break;
        sleep_ms(10U);
    }
    const uint8_t exp_slip[4] = { 0xC0, 0x00, 0xFF, 0xC0 };
    pthread_mutex_lock(&m.mu);
    check(m.tx_len == 4U && memcmp(m.tx_buf, exp_slip, 4U) == 0,
          "mock FTDI received exact unescaped TX bytes");
    pthread_mutex_unlock(&m.mu);

    /* Inject FTDI-framed RX packet (2B status header + "OK\xFF!") */
    const uint8_t ftdi_rx[] = { 0x01, 0x60, 'O', 'K', 0xFF, '!' };
    mock_usb_queue_rx(&m, ftdi_rx, sizeof(ftdi_rx));

    uint8_t rx_tcp[64];
    size_t rx_tcp_len = 0;
    for (int tries = 0; tries < 20 && rx_tcp_len < 5U; tries++) {
        ssize_t n = recv_with_timeout(cfd, rx_tcp + rx_tcp_len, sizeof(rx_tcp) - rx_tcp_len, 100);
        if (n > 0) rx_tcp_len += (size_t)n;
    }
    const uint8_t exp_tcp_rx[5] = { 'O', 'K', 0xFF, 0xFF, '!' };
    check(rx_tcp_len == 5U && memcmp(rx_tcp, exp_tcp_rx, 5U) == 0,
          "TCP client received FTDI-stripped + IAC-escaped RX bytes");

    close(cfd);
    sarg.stop = 1;
    pthread_join(th, NULL);
    close(lfd);
    serial_close_device(&serial);
    pthread_mutex_destroy(&serial.io_mu);
    mock_usb_destroy(&m);
}

/* -------------------------------------------------------------------------
 * Test 6: Live Linux PTY + Symlink Bidirectional Relay
 * ------------------------------------------------------------------------- */

struct pty_srv_arg {
    struct usb_serial_handle *serial;
    int master_fd;
    uint32_t initial_pty_baud;
    volatile int stop;
};

static void *pty_srv_thread(void *arg) {
    struct pty_srv_arg *a = (struct pty_srv_arg *)arg;
    (void)run_pty_bridge(a->serial, a->master_fd, a->initial_pty_baud, &a->stop);
    return NULL;
}

static void test_live_pty_bridge(void) {
    struct mock_usb_dev m;
    mock_usb_init(&m);

    struct usb_serial_handle serial;
    memset(&serial, 0, sizeof(serial));
    serial.transport = make_mock_transport(&m);
    serial.dev.driver = DRV_CDC;
    serial.dev.vid = 0x303AU;
    serial.dev.pid = 0x1001U;
    serial.dev.ctrl_iface = 0;
    serial.dev.data_iface = 1;
    serial.dev.bulk_in_ep = 0x81U;
    serial.dev.bulk_in_mps = 64U;
    serial.dev.bulk_out_ep = 0x01U;
    serial.dev.bulk_out_mps = 64U;
    serial.line.baud = 115200U;
    serial.line.data_bits = 8U;
    serial.line.parity = PARITY_NONE;
    serial.line.stop_bits = STOP_1;
    pthread_mutex_init(&serial.io_mu, NULL);
    check(serial_init_device(&serial) == 0, "init mock CDC for PTY test");

    int mfd = -1;
    char slave_name[128] = {0};
    uint32_t initial_pty_baud = 0U;
    check(pty_open_raw(&mfd, slave_name, sizeof(slave_name), 115200U, &initial_pty_baud) == 0,
          "allocate raw PTY");
    check(initial_pty_baud == 115200U, "PTY initialized to 115200 baud");

    char tmp_dir[] = "/tmp/oronix-serial-test-XXXXXX";
    check(mkdtemp(tmp_dir) != NULL, "mkdtemp for PTY symlink");
    char link_path[256];
    snprintf(link_path, sizeof(link_path), "%s/ttyUSB0", tmp_dir);
    check(pty_create_symlink(slave_name, link_path) == 0, "create PTY symlink");

    /* Verify lstat-based device classifier treats existing symlink-to-pts as symlink, NOT char dev */
    check(!pty_arg_looks_like_device(link_path, NULL),
          "existing PTY symlink to /dev/pts/N is NOT misclassified as USB device");
    check(pty_arg_looks_like_device("/dev/null", NULL),
          "real char device /dev/null IS classified as device");
    check(pty_arg_looks_like_device("/dev/bus/usb/001/002", NULL),
          "/dev/bus/usb/BBB/DDD IS classified as device");

    /* Verify pty_create_symlink refuses to overwrite a regular file */
    char reg_path[256];
    snprintf(reg_path, sizeof(reg_path), "%s/regular.txt", tmp_dir);
    int rfd = open(reg_path, O_WRONLY | O_CREAT | O_EXCL, 0600);
    check(rfd >= 0, "create regular sentinel file");
    close(rfd);
    check(pty_create_symlink(slave_name, reg_path) == -EEXIST,
          "pty_create_symlink refuses to overwrite regular file");
    /* Verify pty_remove_owned_symlink ignores mismatched targets & regular files */
    pty_remove_owned_symlink(reg_path, slave_name);
    check(access(reg_path, F_OK) == 0, "pty_remove_owned_symlink leaves regular file untouched");
    pty_remove_owned_symlink(link_path, "/dev/pts/99999");
    check(access(link_path, F_OK) == 0, "pty_remove_owned_symlink leaves symlink with different target");
    unlink(reg_path);

    struct pty_srv_arg parg = { &serial, mfd, initial_pty_baud, 0 };
    pthread_t th;
    check(pthread_create(&th, NULL, pty_srv_thread, &parg) == 0, "start PTY bridge thread");

    /* Open slave via symlink */
    int sfd = open(link_path, O_RDWR | O_NOCTTY);
    check(sfd >= 0, "open PTY slave via symlink");

    struct termios tio;
    check(tcgetattr(sfd, &tio) == 0, "tcgetattr on PTY slave");
    tio.c_iflag &= ~(tcflag_t)(IGNBRK | BRKINT | PARMRK | ISTRIP | INLCR | IGNCR | ICRNL | IXON);
    tio.c_oflag &= ~(tcflag_t)OPOST;
    tio.c_lflag &= ~(tcflag_t)(ECHO | ECHONL | ICANON | ISIG | IEXTEN);
    cfsetispeed(&tio, B9600);
    cfsetospeed(&tio, B9600);
    check(tcsetattr(sfd, TCSANOW, &tio) == 0, "set PTY slave raw + B9600");

    /* Write from PTY slave -> USB TX */
    const uint8_t msg_tx[] = { 'A', 'T', '\r', '\n', 0xFF, 0x00 };
    check(write(sfd, msg_tx, sizeof(msg_tx)) == (ssize_t)sizeof(msg_tx), "write to PTY slave");
    for (int tries = 0; tries < 30; tries++) {
        pthread_mutex_lock(&m.mu);
        size_t txl = m.tx_len;
        pthread_mutex_unlock(&m.mu);
        if (txl >= sizeof(msg_tx)) break;
        sleep_ms(10U);
    }
    pthread_mutex_lock(&m.mu);
    check(m.tx_len == sizeof(msg_tx) && memcmp(m.tx_buf, msg_tx, sizeof(msg_tx)) == 0,
          "PTY -> USB TX preserved binary bytes verbatim");
    pthread_mutex_unlock(&m.mu);

    /* Inject USB RX -> read from PTY slave */
    const uint8_t msg_rx[] = "ESP-ROM:esp32s3\r\n";
    mock_usb_queue_rx(&m, msg_rx, sizeof(msg_rx) - 1U);

    uint8_t rbuf[64];
    size_t rpos = 0U;
    for (int tries = 0; tries < 30 && rpos < sizeof(msg_rx) - 1U; tries++) {
        struct pollfd pfd = { sfd, POLLIN, 0 };
        if (poll(&pfd, 1, 50) > 0 && (pfd.revents & POLLIN)) {
            ssize_t n = read(sfd, rbuf + rpos, sizeof(rbuf) - rpos);
            if (n > 0) rpos += (size_t)n;
        }
    }
    check(rpos == sizeof(msg_rx) - 1U && memcmp(rbuf, msg_rx, sizeof(msg_rx) - 1U) == 0,
          "USB RX -> PTY slave delivered exact bytes");

    /* Verify B9600 baud change propagated to CDC SET_LINE_CODING */
    bool saw_9600 = false;
    for (int tries = 0; tries < 20 && !saw_9600; tries++) {
        pthread_mutex_lock(&m.mu);
        for (size_t i = 0; i < m.num_ctrls; i++) {
            if (m.ctrls[i].bRequest == 0x20U && m.ctrls[i].wLength == 7U) {
                uint32_t b = (uint32_t)m.ctrls[i].data[0] |
                             ((uint32_t)m.ctrls[i].data[1] << 8) |
                             ((uint32_t)m.ctrls[i].data[2] << 16) |
                             ((uint32_t)m.ctrls[i].data[3] << 24);
                if (b == 9600U) saw_9600 = true;
            }
        }
        pthread_mutex_unlock(&m.mu);
        if (!saw_9600) sleep_ms(10U);
    }
    check(saw_9600, "PTY slave baud change (B9600) propagated to USB CDC SET_LINE_CODING");

    close(sfd);
    parg.stop = 1;
    pthread_join(th, NULL);
    close(mfd);
    pty_remove_owned_symlink(link_path, slave_name);
    struct stat lst;
    check(lstat(link_path, &lst) != 0 && errno == ENOENT,
          "pty_remove_owned_symlink removes owned PTY symlink cleanly");
    rmdir(tmp_dir);
    serial_close_device(&serial);
    pthread_mutex_destroy(&serial.io_mu);
    mock_usb_destroy(&m);
}

static int run_serial_bin(char *const argv[]) {
    pid_t pid = fork();
    check(pid >= 0, "fork serial CLI test");
    if (pid == 0) {
        int devnull = open("/dev/null", O_WRONLY);
        if (devnull >= 0) {
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            close(devnull);
        }
        execv("./oronix-usb-serial", argv);
        _exit(127);
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

static void test_cli_binary_guards(void) {
    if (access("./oronix-usb-serial", X_OK) != 0) return;

    char *argv_help[] = { "oronix-usb-serial", "--help", NULL };
    check(run_serial_bin(argv_help) == 0, "CLI --help exits 0");

    char *argv_ver[] = { "oronix-usb-serial", "--version", NULL };
    check(run_serial_bin(argv_ver) == 0, "CLI --version exits 0");

    char *argv_nonloop[] = {
        "oronix-usb-serial", "--rfc2217", "0.0.0.0:4000", "/dev/bus/usb/001/002", NULL
    };
    check(run_serial_bin(argv_nonloop) == 2,
          "CLI refuses non-loopback --rfc2217 0.0.0.0:4000 with exit 2");

    char *argv_both[] = {
        "oronix-usb-serial", "--rfc2217", "4000", "--pty", "/dev/bus/usb/001/002", NULL
    };
    check(run_serial_bin(argv_both) == 2, "CLI refuses conflicting --rfc2217 and --pty");
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    test_descriptors_and_detection();
    test_chipset_control_packets();
    test_ftdi_stripping();
    test_rfc2217_state_machine();
    test_live_rfc2217_tcp_bridge();
    test_live_pty_bridge();
    test_cli_binary_guards();
    printf("test_oronix_usb_serial PASSED (%d assertions)\n", g_passed);
    return 0;
}
