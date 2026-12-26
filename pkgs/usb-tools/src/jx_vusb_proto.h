#ifndef JX_VUSB_PROTO_H
#define JX_VUSB_PROTO_H

/*
 * Frozen wire contract shared between:
 *   - janux/src/jx_vusb.c (freestanding -nostdlib guest syscall interceptor)
 *   - wmdroid UsbServer.java (via PtyBridge SOCK_SEQPACKET + SCM_RIGHTS helpers)
 *   - oronix-usbbridge/cli/oronix-usb.c (standalone Linux CLI)
 *
 * Keep this header freestanding-safe: depend only on <stdint.h>.
 * Zero static pointers or relocatable globals (janux requires zero relocs).
 */
#include <stdint.h>

#define VUSB_CTL_MAGIC          0x55534231U /* "USB1" */
#define VUSB_PROTO_VER          1U
#define VUSB_USB_MAJOR          189U
#define VUSB_MAX_BUS            127U
#define VUSB_MAX_DEV            127U
#define VUSB_MAX_MINOR          (VUSB_MAX_BUS * 128U) /* 16256; minors 0..16255 */
#define VUSB_CTL_TIMEOUT_MS     5000L
#define VUSB_PERM_TIMEOUT_MS    65000L
#define VUSB_MAX_PAYLOAD_LEN    16384U

#define VUSB_OP_OPEN            1U
#define VUSB_OP_LIST            2U
#define VUSB_OP_REQ_PERM        3U
#define VUSB_OP_STATUS          4U
#define VUSB_OP_SUBSCRIBE_UEVENT 5U /* keep SEQPACKET socket open for kernel uevent datagrams */
#define VUSB_MAX_UEVENT_LEN      4096U

#define VUSB_RESP_F_HAS_FD      (1U << 0)

/* Guest socket path inside container for CLI tools (oronix-usb) */
#define VUSB_DEFAULT_GUEST_SOCK "/run/user/0/usb.sock"

struct vusb_ctl_req {
    uint32_t magic;
    uint16_t version;
    uint16_t op;
    uint16_t bus;
    uint16_t dev;
    uint32_t flags;
};

struct vusb_ctl_resp {
    uint32_t magic;
    uint16_t version;
    uint16_t flags;
    int32_t  err;         /* 0 on success, negative Linux errno on error */
    uint32_t payload_len; /* trailing UTF-8 payload bytes (<= VUSB_MAX_PAYLOAD_LEN) */
};

_Static_assert(sizeof(struct vusb_ctl_req) == 16, "vusb_ctl_req must be 16B");
_Static_assert(sizeof(struct vusb_ctl_resp) == 16, "vusb_ctl_resp must be 16B");

static inline uint32_t vusb_dev_minor(uint16_t bus, uint16_t dev) {
    return (uint32_t)(bus - 1U) * 128U + (uint32_t)(dev - 1U);
}

#endif /* JX_VUSB_PROTO_H */
