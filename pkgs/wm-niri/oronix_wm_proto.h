/*
 * Oronix External WM Binary Protocol v1 (oronix-wm-v1)
 *
 * Transport: per-instance AF_UNIX SOCK_STREAM at /run/user/0/oronix-wm.sock (0600).
 * Endianness: native little-endian (arm64-v8a / x86_64).
 * Hot-path invariant: plain read()/write() only (0 janux SIGSYS traps); recvmsg/sendmsg
 * with SCM_RIGHTS is used ONLY once per overlay memfd attach (ORWM_C2H_OVERLAY_ATTACH).
 *
 * Layer int/float offsets match wlgpu.h WLGPU_SCENE_{I,F}_* 1:1 for zero-conversion submit.
 */
#ifndef ORONIX_WM_PROTO_H
#define ORONIX_WM_PROTO_H

#include <stdint.h>

#define ORWM_MAGIC          0x4D57524FU /* "ORWM" */
#define ORWM_PROTO_VER      1U
#define ORWM_SOCKET_NAME    "oronix-wm.sock"
#define ORWM_ENV_SOCKET     "ORONIX_WM_SOCKET"

#define ORWM_MAX_PAYLOAD    (64U * 1024U)
#define ORWM_MAX_LAYERS     128U
#define ORWM_MAX_WINS       16U
#define ORWM_MAX_TOUCH      10U
#define ORWM_MAX_HIT_RECTS  32U
#define ORWM_MAX_OVERLAYS   64U
#define ORWM_MAX_NAME       32U

/* Message types: Host -> WM (0x0001..0x00FF) */
enum orwm_h2c_type {
    ORWM_H2C_HELLO      = 0x0001,
    ORWM_H2C_OUTPUT     = 0x0002,
    ORWM_H2C_WIN_OPEN   = 0x0003,
    ORWM_H2C_WIN_UPDATE = 0x0004,
    ORWM_H2C_WIN_CLOSE  = 0x0005,
    ORWM_H2C_WIN_REQ    = 0x0006,
    ORWM_H2C_VSYNC      = 0x0007,
    ORWM_H2C_TOUCH      = 0x0008,
    ORWM_H2C_POINTER    = 0x0009,
    ORWM_H2C_KEY        = 0x000A,
    ORWM_H2C_BACK       = 0x000B,
};

/* Message types: WM -> Host (0x0101..0x01FF) */
enum orwm_c2h_type {
    ORWM_C2H_HELLO          = 0x0101,
    ORWM_C2H_SUBMIT_SCENE   = 0x0102,
    ORWM_C2H_CONFIGURE_WINS = 0x0103,
    ORWM_C2H_SET_HIT_RECTS  = 0x0104,
    ORWM_C2H_WIN_ACTION     = 0x0105,
    ORWM_C2H_ROUTE_TOUCH    = 0x0106,
    ORWM_C2H_ROUTE_POINTER  = 0x0107,
    ORWM_C2H_ROUTE_KEY      = 0x0108,
    ORWM_C2H_HOST_ACTION    = 0x0109,
    ORWM_C2H_OVERLAY_ATTACH = 0x010A, /* carries 1 memfd via SCM_RIGHTS */
    ORWM_C2H_OVERLAY_COMMIT = 0x010B,
    ORWM_C2H_OVERLAY_FREE   = 0x010C,
};

/* H2C output flags */
#define ORWM_OUT_FLAG_IME_VISIBLE (1U << 0)

/* H2C window meta flags */
#define ORWM_WIN_FLAG_X11         (1U << 0)
#define ORWM_WIN_FLAG_MODAL       (1U << 1)
#define ORWM_WIN_FLAG_DECO_BOUND  (1U << 2)
#define ORWM_WIN_FLAG_CLIENT_SSD  (1U << 3)

/* C2H hello caps */
#define ORWM_CAP_OVERLAY_SHM      (1U << 0)
#define ORWM_CAP_HIT_FASTPATH     (1U << 1)

/* C2H scene flags */
#define ORWM_SCENE_WANTS_VSYNC    (1U << 0)

/* C2H window configure state flags (aligned with WL_DESK_STATE_*) */
#define ORWM_STATE_ACTIVATED      (1U << 0)
#define ORWM_STATE_MAXIMIZED      (1U << 1)
#define ORWM_STATE_FULLSCREEN     (1U << 2)
#define ORWM_STATE_RESIZING       (1U << 3)
#define ORWM_STATE_TILED_LEFT     (1U << 4)
#define ORWM_STATE_TILED_RIGHT    (1U << 5)
#define ORWM_STATE_TILED_TOP      (1U << 6)
#define ORWM_STATE_TILED_BOTTOM   (1U << 7)
#define ORWM_STATE_CULLED         (1U << 8)
#define ORWM_STATE_CSD_CROP       (1U << 9)

/* Layer types & flags (aligned 1:1 with WLGPU_SCENE_TYPE_* / WLGPU_SCENE_FLAG_*) */
#define ORWM_LAYER_SOLID_RECT      1
#define ORWM_LAYER_WAYLAND_WINDOW  2
#define ORWM_LAYER_WAYLAND_POPUP   3
#define ORWM_LAYER_OVERLAY_TEXTURE 4
#define ORWM_LAYER_SHADOW_RECT     5

#define ORWM_LFLAG_OPAQUE          (1U << 0)
#define ORWM_LFLAG_CLIP_RECT       (1U << 1)
#define ORWM_LFLAG_CLIP_ROUNDED    (1U << 2)
#define ORWM_LFLAG_INCLUDE_POPUPS  (1U << 3)
#define ORWM_LFLAG_FILTER_NEAREST  (1U << 4)
#define ORWM_LFLAG_PREMULTIPLIED   (1U << 5)
#define ORWM_LFLAG_UV_CROP         (1U << 6)
#define ORWM_LFLAG_GRAD_HORIZ      (1U << 7)
#define ORWM_LFLAG_SHADOW_HOLLOW   (1U << 8)
#define ORWM_LFLAG_CSD_CROP        (1U << 9)

/* Layer intData[0..7] & floatData[0..15] indices (match WLGPU_SCENE_{I,F}_*) */
#define ORWM_LI_TYPE        0
#define ORWM_LI_TARGET_ID   1
#define ORWM_LI_SUB_TARGET  2
#define ORWM_LI_Z_ORDER     3
#define ORWM_LI_FLAGS       4
#define ORWM_LI_COLOR0_ARGB 5
#define ORWM_LI_COLOR1_ARGB 6
#define ORWM_LI_BORDER_ARGB 7

#define ORWM_LF_DST_X         0
#define ORWM_LF_DST_Y         1
#define ORWM_LF_DST_W         2
#define ORWM_LF_DST_H         3
#define ORWM_LF_CLIP_X        4
#define ORWM_LF_CLIP_Y        5
#define ORWM_LF_CLIP_W        6
#define ORWM_LF_CLIP_H        7
#define ORWM_LF_UV_L          8
#define ORWM_LF_UV_T          9
#define ORWM_LF_UV_R          10
#define ORWM_LF_UV_B          11
#define ORWM_LF_CORNER_RADIUS 12
#define ORWM_LF_ALPHA         13
#define ORWM_LF_BORDER_WIDTH  14
#define ORWM_LF_SHADOW_SPREAD 14
#define ORWM_LF_SHADOW_BLUR   15

/* Touch actions (H2C_TOUCH) and route kinds (C2H_ROUTE_TOUCH) */
enum orwm_touch_action {
    ORWM_TOUCH_DOWN     = 0,
    ORWM_TOUCH_MOVE     = 1,
    ORWM_TOUCH_UP       = 2,
    ORWM_TOUCH_CANCEL   = 3,
    ORWM_TOUCH_PTR_DOWN = 4,
    ORWM_TOUCH_PTR_UP   = 5,
};

/* Pointer event kinds (H2C_POINTER / C2H_ROUTE_POINTER) */
enum orwm_pointer_kind {
    ORWM_PTR_MOTION   = 0,
    ORWM_PTR_BTN_DOWN = 1,
    ORWM_PTR_BTN_UP   = 2,
    ORWM_PTR_SCROLL_V = 3,
    ORWM_PTR_SCROLL_H = 4,
    ORWM_PTR_LEAVE    = 5,
};

/* C2H_SET_HIT_RECTS flags */
#define ORWM_HIT_PASSTHROUGH_TOUCH   (1U << 0)
#define ORWM_HIT_PASSTHROUGH_POINTER (1U << 1)
#define ORWM_HIT_FOCUSED             (1U << 2)

/* C2H_WIN_ACTION actions */
enum orwm_win_action {
    ORWM_WIN_ACT_CLOSE          = 1,
    ORWM_WIN_ACT_FOCUS          = 2,
    ORWM_WIN_ACT_DISMISS_POPUPS = 3,
    ORWM_WIN_ACT_SET_IME_TARGET = 4,
    ORWM_WIN_ACT_SHOW_IME       = 5,
    ORWM_WIN_ACT_HIDE_IME       = 6,
};

/* C2H_HOST_ACTION actions */
enum orwm_host_action {
    ORWM_HOST_ACT_OPEN_LAUNCHER     = 1,
    ORWM_HOST_ACT_EXIT_DESKTOP      = 2,
    ORWM_HOST_ACT_HAPTIC_TAP        = 3,
    ORWM_HOST_ACT_HAPTIC_LONG_PRESS = 4,
};

/* Wire structs (naturally 4-byte aligned, no implicit padding) */

struct orwm_hdr {
    uint16_t type;
    uint16_t flags;
    uint32_t len;
};

struct orwm_h2c_hello {
    uint32_t magic;
    uint32_t proto_ver;
    uint32_t canvas_w;
    uint32_t canvas_h;
    uint32_t density_dpi;
    uint32_t refresh_mhz;
    uint32_t safe_l;
    uint32_t safe_t;
    uint32_t safe_r;
    uint32_t safe_b;
    uint32_t ime_bottom;
    uint32_t flags;
};

struct orwm_h2c_output {
    uint32_t canvas_w;
    uint32_t canvas_h;
    uint32_t density_dpi;
    uint32_t refresh_mhz;
    uint32_t safe_l;
    uint32_t safe_t;
    uint32_t safe_r;
    uint32_t safe_b;
    uint32_t ime_bottom;
    uint32_t flags;
};

struct orwm_h2c_win_meta {
    uint32_t win_id;
    uint32_t parent_id;
    int32_t  client_w;
    int32_t  client_h;
    uint32_t flags;
    uint16_t title_len;
    uint16_t app_id_len;
    /* followed by title_len bytes UTF-8 + app_id_len bytes UTF-8 */
};

struct orwm_h2c_win_close {
    uint32_t win_id;
};

struct orwm_h2c_win_req {
    uint32_t win_id;
    uint32_t req_kind; /* WL_TOPLEVEL_REQ_* */
    uint32_t arg0;
    uint32_t arg1;
};

struct orwm_h2c_vsync {
    uint32_t now_lo;
    uint32_t now_hi;
};

struct orwm_touch_pt {
    uint32_t id;
    float    x;
    float    y;
};

struct orwm_h2c_touch {
    uint32_t action;
    uint32_t time_ms;
    uint32_t active_id;
    uint32_t count;
    /* followed by count * struct orwm_touch_pt */
};

struct orwm_h2c_pointer {
    uint32_t kind;
    uint32_t time_ms;
    float    x;
    float    y;
    int32_t  arg;
};

struct orwm_h2c_key {
    uint32_t time_ms;
    uint32_t evdev_key;
    uint32_t state; /* 0=up, 1=down */
    uint32_t mods_depressed;
    uint32_t mods_locked;
};

struct orwm_c2h_hello {
    uint32_t magic;
    uint32_t proto_ver;
    uint32_t caps;
    char     name[ORWM_MAX_NAME];
};

struct orwm_layer {
    int32_t i[8];
    float   f[16];
};

struct orwm_c2h_scene_hdr {
    uint32_t flags;
    uint32_t clear_argb;
    uint32_t layout_epoch;
    uint32_t focused_win_id;
    uint32_t layer_count;
    /* followed by layer_count * struct orwm_layer */
};

struct orwm_win_cfg {
    uint32_t win_id;
    int32_t  log_w;
    int32_t  log_h;
    int32_t  scale120;
    uint32_t wm_flags;
    uint32_t culled;
};

struct orwm_c2h_cfg_hdr {
    uint32_t count;
    /* followed by count * struct orwm_win_cfg */
};

struct orwm_hit_rect {
    uint32_t win_id;
    float    dst_x;
    float    dst_y;
    float    dst_w;
    float    dst_h;
    int32_t  log_w;
    int32_t  log_h;
    uint32_t flags;
};

struct orwm_c2h_hit_hdr {
    uint32_t count;
    /* followed by count * struct orwm_hit_rect */
};

struct orwm_c2h_win_action {
    uint32_t win_id;
    uint32_t action;
};

struct orwm_c2h_route_touch {
    uint32_t win_id;
    uint32_t popup_id;
    uint32_t kind;
    uint32_t time_ms;
    uint32_t pointer_id;
    float    local_x;
    float    local_y;
};

struct orwm_c2h_route_pointer {
    uint32_t win_id;
    uint32_t popup_id;
    uint32_t kind;
    uint32_t time_ms;
    float    local_x;
    float    local_y;
    int32_t  arg;
};

struct orwm_c2h_route_key {
    uint32_t win_id;
    uint32_t time_ms;
    uint32_t evdev_key;
    uint32_t state;
    uint32_t mods_depressed;
    uint32_t mods_locked;
};

struct orwm_c2h_host_action {
    uint32_t action;
    uint32_t arg;
};

struct orwm_c2h_overlay_attach {
    uint32_t tex_id;
    uint32_t width;
    uint32_t height;
    uint32_t stride_bytes;
    uint32_t byte_size;
};

struct orwm_c2h_overlay_commit {
    uint32_t tex_id;
    uint32_t dirty_x;
    uint32_t dirty_y;
    uint32_t dirty_w;
    uint32_t dirty_h;
};

struct orwm_c2h_overlay_free {
    uint32_t tex_id;
};

#endif /* ORONIX_WM_PROTO_H */
