/*
 * oronix-wm-niri — Official minimal Niri-inspired horizontal scrolling external WM
 * Speaks oronix-wm-v1 over AF_UNIX using plain read()/write()/poll() only (0 SIGSYS traps).
 */
#define _POSIX_C_SOURCE 200809L

#include "oronix_wm_proto.h"

#include <errno.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

enum {
    KEY_ESC = 1, KEY_TAB = 15, KEY_Q = 16, KEY_E = 18, KEY_R = 19, KEY_D = 32,
    KEY_H = 35, KEY_L = 38, KEY_SPACE = 57, KEY_LEFT = 105, KEY_RIGHT = 106,
    KEY_LMETA = 125, KEY_RMETA = 126,
};
enum { WL_REQ_SET_MAX = 4, WL_REQ_UNSET_MAX = 5, WL_REQ_SET_FS = 6, WL_REQ_UNSET_FS = 7 };
enum touch_mode { TM_NONE, TM_BAR_TAP, TM_BAR_SCRUB, TM_SWIPE_3F, TM_EMPTY_TAP, TM_ROUTE_WIN, TM_WAIT_UP };
enum bar_hit    { HIT_NONE, HIT_ADD, HIT_WIDTH, HIT_CLOSE, HIT_EXIT, HIT_CAP = 100 };

#define MOD_SHIFT          0x01U
#define MOD_CTRL           0x04U
#define MOD_ALT            0x08U
#define MOD_SUPER          0x40U
#define COL_BG_TOP         0xFF0E131DU
#define COL_BG_BOT         0xFF1A2234U
#define COL_BAR_BG         0x990B101AU
#define COL_ADD_TOP        0xFF4F8BFFU
#define COL_ADD_BOT        0xFF3A73E8U
#define COL_FOCUS_BORDER   0xFF5B9BFFU
#define COL_UNFOCUS_BORDER 0x30FFFFFFU
#define COL_CAP_UNFOCUSED  0x55A0B2CCU
#define COL_WIDTH_PILL     0xFF394E75U
#define COL_CLOSE_PILL     0xFFE05263U
#define COL_CLOSE_DIM      0x44E05263U
#define COL_EXIT_PILL      0xFF5A657AU
#define COL_WHITE          0xFFFFFFFFU
#define COL_WHITE_SOFT     0xDDFFFFFFU
#define COL_SHADOW_FOCUS   0x88000000U
#define COL_SHADOW_UNFOCUS 0x55000000U
#define SPRING_OMEGA       20.0f

struct rect { float x, y, w, h; };

struct win_col {
    uint32_t win_id;
    float    width_frac, world_x, w;
    int32_t  log_w, log_h;
    uint8_t  maximized, fullscreen;
};

struct wm_state {
    int                   fd, has_output;
    struct orwm_h2c_output out;
    float    density, gap, bar_y, bar_h, strip_x, strip_w, win_y, win_h;
    float    strip_total, min_cam, max_cam;
    int32_t  scale120;
    struct rect r_bar, r_add, r_width, r_close, r_exit, r_empty, r_caps[ORWM_MAX_WINS];

    struct win_col wins[ORWM_MAX_WINS];
    int      n_wins, focused_idx, dragging;
    uint32_t last_focused_id, layout_epoch;
    float    cam_x, target_x, cam_vel;
    uint64_t last_vsync_ns;

    struct orwm_win_cfg  last_cfgs[ORWM_MAX_WINS];
    int                  last_cfg_n, last_cfg_valid;
    struct orwm_hit_rect last_hit;
    int                  last_hit_n, last_hit_valid;

    enum touch_mode touch_mode;
    int      bar_hit_kind;
    uint32_t touch_win_id, drag_last_ms, ptr_hover_win, ptr_btn_win, mods_depressed;
    float    drag_start_x, drag_last_x, drag_vel;
    uint64_t swallowed_keys[2]; /* evdev keys 0..127 */
};

static volatile sig_atomic_t g_stop = 0;
static uint8_t g_rx[ORWM_MAX_PAYLOAD];
static uint8_t g_tx[sizeof(struct orwm_hdr) + sizeof(struct orwm_c2h_scene_hdr)
                    + ORWM_MAX_LAYERS * sizeof(struct orwm_layer)];

static void  on_signal(int sig) { (void)sig; g_stop = 1; }
static float clampf(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }
static int   in_rect(struct rect r, float x, float y) {
    return r.w > 0.0f && r.h > 0.0f && x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h;
}

/* ======================== WIRE I/O (plain read/write only) ======================== */

static int write_all(int fd, const uint8_t *p, size_t n) {
    for (size_t off = 0; off < n; ) {
        ssize_t r = write(fd, p + off, n - off);
        if (r > 0) off += (size_t)r;
        else if (r < 0 && errno == EINTR && !g_stop) continue;
        else return -1;
    }
    return 0;
}

static int read_exact(int fd, uint8_t *p, size_t n) {
    for (size_t off = 0; off < n; ) {
        ssize_t r = read(fd, p + off, n - off);
        if (r > 0) off += (size_t)r;
        else if (r == 0 || (r < 0 && errno == EINTR && g_stop)) return 0;
        else if (r < 0 && errno == EINTR) continue;
        else return -1;
    }
    return 1;
}

static int send_msg(int fd, uint16_t type, const void *payload, uint32_t len) {
    if (len > sizeof(g_tx) - sizeof(struct orwm_hdr)) return -1;
    struct orwm_hdr hdr = { .type = type, .flags = 0, .len = len };
    memcpy(g_tx, &hdr, sizeof(hdr));
    if (len && payload) memcpy(g_tx + sizeof(hdr), payload, len);
    return write_all(fd, g_tx, sizeof(hdr) + len);
}

static void send_host_act(struct wm_state *s, uint32_t act) {
    struct orwm_c2h_host_action m = { act, 0 };
    (void)send_msg(s->fd, ORWM_C2H_HOST_ACTION, &m, sizeof(m));
}
static void send_win_act(struct wm_state *s, uint32_t wid, uint32_t act) {
    if (wid) { struct orwm_c2h_win_action m = { wid, act }; (void)send_msg(s->fd, ORWM_C2H_WIN_ACTION, &m, sizeof(m)); }
}
static void route_touch(struct wm_state *s, uint32_t wid, uint32_t kind, uint32_t ms, uint32_t pid, float x, float y) {
    struct orwm_c2h_route_touch m = { wid, 0, kind, ms, pid, x, y };
    (void)send_msg(s->fd, ORWM_C2H_ROUTE_TOUCH, &m, sizeof(m));
}
static void route_ptr(struct wm_state *s, uint32_t wid, uint32_t kind, uint32_t ms, float x, float y, int32_t arg) {
    struct orwm_c2h_route_pointer m = { wid, 0, kind, ms, x, y, arg };
    (void)send_msg(s->fd, ORWM_C2H_ROUTE_POINTER, &m, sizeof(m));
}
static void route_key(struct wm_state *s, uint32_t wid, uint32_t ms, uint32_t key, uint32_t st, uint32_t md, uint32_t lk) {
    struct orwm_c2h_route_key m = { wid, ms, key, st, md, lk };
    (void)send_msg(s->fd, ORWM_C2H_ROUTE_KEY, &m, sizeof(m));
}

/* ======================== LAYOUT, SPRING & PROTOCOL SYNC ======================== */

static int find_win(const struct wm_state *s, uint32_t wid) {
    for (int i = 0; i < s->n_wins; i++) if (s->wins[i].win_id == wid) return i;
    return -1;
}
static float col_x(const struct wm_state *s, int i) { return s->strip_x + s->wins[i].world_x - s->cam_x; }
static int cam_wants_vsync(const struct wm_state *s) {
    return !s->dragging && s->n_wins > 0 && (fabsf(s->cam_x - s->target_x) > 0.5f || fabsf(s->cam_vel) > 5.0f);
}

static void recompute_layout(struct wm_state *s) {
    if (!s->has_output || !s->out.canvas_w || !s->out.canvas_h) return;

    float dpi = s->out.density_dpi ? (float)s->out.density_dpi : 320.0f;
    uint32_t short_edge = s->out.canvas_w < s->out.canvas_h ? s->out.canvas_w : s->out.canvas_h;
    /* Tablets have mobile-inflated dpi; derive clean 0.5x (60-unit) desktop scale steps. */
    float target_scale = (short_edge >= 1400U) ? (dpi / 210.0f) : (dpi / 160.0f);
    int s120 = ((int)lroundf(target_scale * 2.0f)) * 60;
    s->scale120 = s120 < 120 ? 120 : (s120 > 360 ? 360 : s120);
    float d = clampf((float)s->scale120 / 120.0f, 0.75f, 3.5f);
    s->density = d;

    s->gap = fmaxf(8.0f, roundf(14.0f * d));
    s->bar_h = clampf(roundf(40.0f * d), 44.0f, 112.0f);
    s->bar_y = (float)s->out.safe_t;
    s->strip_x = (float)s->out.safe_l;
    s->strip_w = fmaxf(120.0f, (float)s->out.canvas_w - (float)s->out.safe_l - (float)s->out.safe_r);

    uint32_t bot = s->out.safe_b;
    if (((s->out.flags & ORWM_OUT_FLAG_IME_VISIBLE) || s->out.ime_bottom > 0) && s->out.ime_bottom > bot) {
        bot = s->out.ime_bottom;
    }
    float pad_v = roundf(10.0f * d);
    s->win_y = s->bar_y + s->bar_h + pad_v;
    s->win_h = fmaxf(64.0f, (float)s->out.canvas_h - (float)bot - pad_v - s->win_y);

    /* Top bar pill geometry */
    float px = roundf(10.0f * d), pg = roundf(8.0f * d);
    float ph = fmaxf(26.0f, s->bar_h - roundf(8.0f * d)), py = s->bar_y + (s->bar_h - ph) * 0.5f;
    float wa = roundf(44.0f * d), wb = roundf(36.0f * d);
    float x0 = s->strip_x + px, x1 = s->strip_x + s->strip_w - px;
    s->r_bar   = (struct rect){ s->strip_x, s->bar_y, s->strip_w, s->bar_h };
    s->r_add   = (struct rect){ x0, py, wa, ph };
    s->r_exit  = (struct rect){ x1 - wb, py, wb, ph };
    s->r_close = (struct rect){ s->r_exit.x - pg - wb, py, wb, ph };
    s->r_width = (struct rect){ s->r_close.x - pg - wb, py, wb, ph };

    float cl = s->r_add.x + s->r_add.w + pg, cavail = fmaxf(0.0f, s->r_width.x - pg - cl);
    if (s->n_wins > 0 && cavail > 16.0f) {
        float wf = roundf(44.0f * d), wu = roundf(20.0f * d), cg = roundf(6.0f * d);
        float tot = (s->n_wins - 1) * cg;
        for (int i = 0; i < s->n_wins; i++) tot += (i == s->focused_idx) ? wf : wu;
        float sc = tot > cavail ? (cavail / tot) : 1.0f;
        float cx = cl + (cavail - tot * sc) * 0.5f;
        float ch = fmaxf(14.0f, roundf(ph * 0.52f)), cy = s->bar_y + (s->bar_h - ch) * 0.5f;
        for (int i = 0; i < s->n_wins; i++) {
            float cw = ((i == s->focused_idx) ? wf : wu) * sc;
            s->r_caps[i] = (struct rect){ cx, cy, cw, ch };
            cx += cw + cg * sc;
        }
    }

    float ew = clampf(roundf(200.0f * d), 140.0f, fmaxf(140.0f, s->strip_w * 0.65f));
    float eh = clampf(roundf(60.0f * d), 48.0f, fminf(92.0f, s->win_h * 0.5f));
    s->r_empty = (struct rect){ s->strip_x + (s->strip_w - ew) * 0.5f, s->win_y + (s->win_h - eh) * 0.5f, ew, eh };

    /* Horizontal column strip */
    float avail_w = fmaxf(64.0f, s->strip_w - 2.0f * s->gap), wx = s->gap;
    for (int i = 0; i < s->n_wins; i++) {
        float frac = s->wins[i].width_frac;
        float cw = frac <= 0.55f ? roundf(fmaxf(64.0f, (s->strip_w - 3.0f * s->gap) * 0.5f))
                                 : roundf(fmaxf(64.0f, avail_w * frac));
        int32_t lw = (int32_t)lroundf(cw * 120.0f / (float)s->scale120);
        int32_t lh = (int32_t)lroundf(s->win_h * 120.0f / (float)s->scale120);
        s->wins[i].world_x = wx; s->wins[i].w = cw;
        s->wins[i].log_w = lw < 64 ? 64 : lw;
        s->wins[i].log_h = lh < 64 ? 64 : lh;
        wx += cw + s->gap;
    }
    s->strip_total = s->n_wins > 0 ? wx : 0.0f;
    if (s->n_wins == 0) {
        s->min_cam = s->max_cam = s->target_x = s->cam_x = s->cam_vel = 0.0f;
    } else if (s->strip_total <= s->strip_w) {
        /* Center narrow strip (e.g. single 85% column) inside viewport */
        s->min_cam = s->max_cam = s->target_x = (s->strip_total - s->strip_w) * 0.5f;
    } else {
        s->min_cam = 0.0f;
        s->max_cam = s->strip_total - s->strip_w;
        int fi = s->focused_idx >= 0 ? s->focused_idx : 0;
        s->target_x = clampf((s->wins[fi].world_x + s->wins[fi].w * 0.5f) - s->strip_w * 0.5f,
                             s->min_cam, s->max_cam);
    }
    s->layout_epoch++;
}

static void sync_configure(struct wm_state *s) {
    if (!s->has_output) return;
    struct { struct orwm_c2h_cfg_hdr hdr; struct orwm_win_cfg cfgs[ORWM_MAX_WINS]; } pkt;
    pkt.hdr.count = (uint32_t)s->n_wins;
    float margin = s->strip_w * 0.35f;
    for (int i = 0; i < s->n_wins; i++) {
        const struct win_col *w = &s->wins[i];
        float sx = col_x(s, i);
        int culled = i != s->focused_idx && (sx + w->w < s->strip_x - margin || sx > s->strip_x + s->strip_w + margin);
        uint32_t fl = ORWM_STATE_TILED_LEFT | ORWM_STATE_TILED_RIGHT | ORWM_STATE_TILED_TOP | ORWM_STATE_TILED_BOTTOM
                    | (i == s->focused_idx ? ORWM_STATE_ACTIVATED : 0U)
                    | (w->maximized ? ORWM_STATE_MAXIMIZED : 0U)
                    | (w->fullscreen ? ORWM_STATE_FULLSCREEN : 0U)
                    | (culled ? ORWM_STATE_CULLED : 0U);
        pkt.cfgs[i] = (struct orwm_win_cfg){ w->win_id, w->log_w, w->log_h, s->scale120, fl, culled ? 1U : 0U };
    }
    size_t nb = (size_t)s->n_wins * sizeof(struct orwm_win_cfg);
    if (s->last_cfg_valid && s->last_cfg_n == s->n_wins && (!nb || memcmp(s->last_cfgs, pkt.cfgs, nb) == 0)) return;
    s->last_cfg_valid = 1; s->last_cfg_n = s->n_wins;
    if (nb) memcpy(s->last_cfgs, pkt.cfgs, nb);
    (void)send_msg(s->fd, ORWM_C2H_CONFIGURE_WINS, &pkt, (uint32_t)(sizeof(pkt.hdr) + nb));
}

static void sync_hit_rects(struct wm_state *s) {
    if (!s->has_output) return;
    struct { struct orwm_c2h_hit_hdr hdr; struct orwm_hit_rect rect; } pkt;
    if (s->dragging || cam_wants_vsync(s) || s->n_wins == 0 || s->focused_idx < 0) {
        if (s->last_hit_valid && s->last_hit_n == 0) return;
        s->last_hit_valid = 1; s->last_hit_n = 0; pkt.hdr.count = 0;
        (void)send_msg(s->fd, ORWM_C2H_SET_HIT_RECTS, &pkt.hdr, sizeof(pkt.hdr));
        return;
    }
    const struct win_col *w = &s->wins[s->focused_idx];
    pkt.hdr.count = 1;
    pkt.rect = (struct orwm_hit_rect){
        w->win_id, col_x(s, s->focused_idx), s->win_y, w->w, s->win_h, w->log_w, w->log_h,
        ORWM_HIT_PASSTHROUGH_TOUCH | ORWM_HIT_PASSTHROUGH_POINTER | ORWM_HIT_FOCUSED,
    };
    if (s->last_hit_valid && s->last_hit_n == 1 && memcmp(&s->last_hit, &pkt.rect, sizeof(pkt.rect)) == 0) return;
    s->last_hit_valid = 1; s->last_hit_n = 1; s->last_hit = pkt.rect;
    (void)send_msg(s->fd, ORWM_C2H_SET_HIT_RECTS, &pkt, sizeof(pkt));
}

/* ======================== SCENE BUILDER ======================== */

static struct orwm_layer *push_base(struct orwm_layer *out, uint32_t *n, int32_t type,
                                    uint32_t flags, struct rect r, float radius) {
    if (*n >= ORWM_MAX_LAYERS || r.w <= 0.0f || r.h <= 0.0f) return NULL;
    struct orwm_layer *L = &out[*n];
    memset(L, 0, sizeof(*L));
    L->i[ORWM_LI_TYPE] = type; L->i[ORWM_LI_Z_ORDER] = (int32_t)(*n); L->i[ORWM_LI_FLAGS] = (int32_t)flags;
    L->f[ORWM_LF_DST_X] = r.x; L->f[ORWM_LF_DST_Y] = r.y; L->f[ORWM_LF_DST_W] = r.w; L->f[ORWM_LF_DST_H] = r.h;
    L->f[ORWM_LF_UV_R] = 1.0f; L->f[ORWM_LF_UV_B] = 1.0f; L->f[ORWM_LF_CORNER_RADIUS] = radius; L->f[ORWM_LF_ALPHA] = 1.0f;
    (*n)++;
    return L;
}

static void push_solid(struct orwm_layer *out, uint32_t *n, uint32_t fl, uint32_t c0, uint32_t c1, struct rect r, float rad) {
    struct orwm_layer *L = push_base(out, n, ORWM_LAYER_SOLID_RECT, fl, r, rad);
    if (L) { L->i[ORWM_LI_COLOR0_ARGB] = (int32_t)c0; L->i[ORWM_LI_COLOR1_ARGB] = (int32_t)c1; }
}

static void push_shadow(struct orwm_layer *out, uint32_t *n, uint32_t col, struct rect r, float rad, float sp, float blur) {
    struct orwm_layer *L = push_base(out, n, ORWM_LAYER_SHADOW_RECT, ORWM_LFLAG_SHADOW_HOLLOW, r, rad);
    if (L) { L->i[ORWM_LI_COLOR0_ARGB] = (int32_t)col; L->f[ORWM_LF_SHADOW_SPREAD] = sp; L->f[ORWM_LF_SHADOW_BLUR] = blur; }
}

static void push_plus(struct orwm_layer *out, uint32_t *n, struct rect r, float arm, float t) {
    float cx = r.x + r.w * 0.5f, cy = r.y + r.h * 0.5f, rr = t * 0.5f;
    push_solid(out, n, 0, COL_WHITE, COL_WHITE, (struct rect){ cx - arm, cy - rr, arm * 2.0f, t }, rr);
    push_solid(out, n, 0, COL_WHITE, COL_WHITE, (struct rect){ cx - rr, cy - arm, t, arm * 2.0f }, rr);
}

static void push_column(const struct wm_state *s, struct orwm_layer *out, uint32_t *n, int i) {
    const struct win_col *w = &s->wins[i];
    float d = s->density, sx = col_x(s, i), m = 36.0f * d;
    if (sx + w->w + m < 0.0f || sx - m > (float)s->out.canvas_w) return;
    int foc = (i == s->focused_idx);
    float rad = roundf(14.0f * d), bw = fmaxf(2.0f, roundf(2.0f * d));
    push_shadow(out, n, foc ? COL_SHADOW_FOCUS : COL_SHADOW_UNFOCUS,
                (struct rect){ sx, s->win_y + roundf(4.0f * d), w->w, s->win_h },
                rad, foc ? roundf(2.0f * d) : 0.0f, roundf((foc ? 18.0f : 12.0f) * d));
    uint32_t bc = foc ? COL_FOCUS_BORDER : COL_UNFOCUS_BORDER;
    struct orwm_layer *B = push_base(out, n, ORWM_LAYER_SOLID_RECT, 0,
                                     (struct rect){ sx - bw, s->win_y - bw, w->w + 2.0f * bw, s->win_h + 2.0f * bw },
                                     rad + bw);
    if (B) {
        B->i[ORWM_LI_BORDER_ARGB] = (int32_t)bc;
        B->f[ORWM_LF_BORDER_WIDTH] = bw + 1.0f;
    }
    struct orwm_layer *L = push_base(out, n, ORWM_LAYER_WAYLAND_WINDOW,
                                     ORWM_LFLAG_CLIP_ROUNDED | ORWM_LFLAG_INCLUDE_POPUPS,
                                     (struct rect){ sx, s->win_y, w->w, s->win_h }, rad);
    if (L) L->i[ORWM_LI_TARGET_ID] = (int32_t)w->win_id;
}

static void submit_scene(struct wm_state *s) {
    if (!s->has_output || !s->out.canvas_w || !s->out.canvas_h) return;
    struct { struct orwm_c2h_scene_hdr hdr; struct orwm_layer layers[ORWM_MAX_LAYERS]; } pkt;
    uint32_t n = 0;
    float d = s->density;

    /* 1. Dark gradient wallpaper */
    push_solid(pkt.layers, &n, ORWM_LFLAG_OPAQUE, COL_BG_TOP, COL_BG_BOT,
               (struct rect){ 0.0f, 0.0f, (float)s->out.canvas_w, (float)s->out.canvas_h }, 0.0f);

    /* 2. Empty-state launcher pill or horizontal window strip */
    if (s->n_wins == 0) {
        float er = s->r_empty.h * 0.5f;
        struct rect es = { s->r_empty.x, s->r_empty.y + roundf(4.0f * d), s->r_empty.w, s->r_empty.h };
        push_shadow(pkt.layers, &n, COL_SHADOW_FOCUS, es, er, 0.0f, roundf(18.0f * d));
        push_solid(pkt.layers, &n, 0, COL_ADD_TOP, COL_ADD_BOT, s->r_empty, er);
        push_plus(pkt.layers, &n, s->r_empty, roundf(12.0f * d), fmaxf(2.5f, roundf(3.0f * d)));
    } else {
        for (int i = 0; i < s->n_wins; i++) if (i != s->focused_idx) push_column(s, pkt.layers, &n, i);
        if (s->focused_idx >= 0 && s->focused_idx < s->n_wins) push_column(s, pkt.layers, &n, s->focused_idx);
    }

    /* 3. Top slim pill bar */
    push_solid(pkt.layers, &n, 0, COL_BAR_BG, COL_BAR_BG, s->r_bar, 0.0f);
    push_solid(pkt.layers, &n, 0, COL_ADD_TOP, COL_ADD_BOT, s->r_add, s->r_add.h * 0.5f);
    push_plus(pkt.layers, &n, s->r_add, roundf(6.0f * d), fmaxf(2.0f, roundf(2.2f * d)));
    for (int i = 0; i < s->n_wins; i++) {
        uint32_t c = (i == s->focused_idx) ? COL_FOCUS_BORDER : COL_CAP_UNFOCUSED;
        push_solid(pkt.layers, &n, 0, c, c, s->r_caps[i], s->r_caps[i].h * 0.5f);
    }

    float pr = s->r_width.h * 0.5f;
    push_solid(pkt.layers, &n, 0, COL_WIDTH_PILL, COL_WIDTH_PILL, s->r_width, pr);
    if (s->n_wins > 0 && s->focused_idx >= 0) {
        float iw = (s->r_width.w - roundf(12.0f * d)) * s->wins[s->focused_idx].width_frac;
        float ih = fmaxf(4.0f, roundf(5.0f * d));
        struct rect ind = { s->r_width.x + (s->r_width.w - iw) * 0.5f, s->r_width.y + (s->r_width.h - ih) * 0.5f, iw, ih };
        push_solid(pkt.layers, &n, 0, COL_WHITE_SOFT, COL_WHITE_SOFT, ind, ih * 0.5f);
    }
    uint32_t cc = s->n_wins > 0 ? COL_CLOSE_PILL : COL_CLOSE_DIM;
    push_solid(pkt.layers, &n, 0, cc, cc, s->r_close, pr);
    push_solid(pkt.layers, &n, 0, COL_EXIT_PILL, COL_EXIT_PILL, s->r_exit, pr);

    pkt.hdr = (struct orwm_c2h_scene_hdr){
        .flags          = cam_wants_vsync(s) ? ORWM_SCENE_WANTS_VSYNC : 0U,
        .clear_argb     = COL_BG_TOP,
        .layout_epoch   = s->layout_epoch,
        .focused_win_id = (s->n_wins > 0 && s->focused_idx >= 0) ? s->wins[s->focused_idx].win_id : 0U,
        .layer_count    = n,
    };
    (void)send_msg(s->fd, ORWM_C2H_SUBMIT_SCENE, &pkt, (uint32_t)(sizeof(pkt.hdr) + (size_t)n * sizeof(struct orwm_layer)));
}

static void sync_all(struct wm_state *s) {
    uint32_t cur = (s->n_wins > 0 && s->focused_idx >= 0) ? s->wins[s->focused_idx].win_id : 0;
    if (cur != s->last_focused_id) {
        s->last_focused_id = cur;
        if (cur) { send_win_act(s, cur, ORWM_WIN_ACT_FOCUS); send_win_act(s, cur, ORWM_WIN_ACT_SET_IME_TARGET); }
    }
    sync_configure(s);
    submit_scene(s);
    sync_hit_rects(s);
}

static void focus_col(struct wm_state *s, int idx, int haptic) {
    if (!s->n_wins) return;
    s->focused_idx = idx < 0 ? 0 : (idx >= s->n_wins ? s->n_wins - 1 : idx);
    s->last_vsync_ns = 0;
    recompute_layout(s);
    if (haptic) send_host_act(s, ORWM_HOST_ACT_HAPTIC_TAP);
    sync_all(s);
}

static void cycle_width(struct wm_state *s, int haptic) {
    if (!s->n_wins || s->focused_idx < 0) return;
    struct win_col *w = &s->wins[s->focused_idx];
    w->width_frac = w->width_frac < 0.65f ? 1.00f : (w->width_frac < 0.92f ? 0.50f : 0.85f);
    w->maximized = w->width_frac >= 0.99f ? 1 : 0;
    if (!w->maximized) w->fullscreen = 0;
    s->last_vsync_ns = 0;
    recompute_layout(s);
    if (haptic) send_host_act(s, ORWM_HOST_ACT_HAPTIC_TAP);
    sync_all(s);
}

/* ======================== HIT TEST, DRAG & INPUT ======================== */

static int bar_hit_test(const struct wm_state *s, float x, float y) {
    if (!in_rect(s->r_bar, x, y)) return HIT_NONE;
    if (x >= s->r_add.x   && x <= s->r_add.x   + s->r_add.w)   return HIT_ADD;
    if (x >= s->r_width.x && x <= s->r_width.x + s->r_width.w) return HIT_WIDTH;
    if (x >= s->r_close.x && x <= s->r_close.x + s->r_close.w) return HIT_CLOSE;
    if (x >= s->r_exit.x  && x <= s->r_exit.x  + s->r_exit.w)  return HIT_EXIT;
    for (int i = 0; i < s->n_wins; i++) {
        if (x >= s->r_caps[i].x - 3.0f && x <= s->r_caps[i].x + s->r_caps[i].w + 3.0f) return HIT_CAP + i;
    }
    return HIT_NONE;
}

static void bar_fire(struct wm_state *s, int hit) {
    if (hit == HIT_ADD) {
        send_host_act(s, ORWM_HOST_ACT_OPEN_LAUNCHER);
        send_host_act(s, ORWM_HOST_ACT_HAPTIC_TAP);
    } else if (hit == HIT_WIDTH) {
        cycle_width(s, 1);
    } else if (hit == HIT_CLOSE && s->n_wins > 0 && s->focused_idx >= 0) {
        send_host_act(s, ORWM_HOST_ACT_HAPTIC_TAP);
        send_win_act(s, s->wins[s->focused_idx].win_id, ORWM_WIN_ACT_CLOSE);
    } else if (hit == HIT_EXIT) {
        send_host_act(s, ORWM_HOST_ACT_HAPTIC_TAP);
        send_host_act(s, ORWM_HOST_ACT_EXIT_DESKTOP);
    } else if (hit >= HIT_CAP && hit - HIT_CAP < s->n_wins) {
        focus_col(s, hit - HIT_CAP, 1);
    }
}

static int col_hit_test(const struct wm_state *s, float x, float y) {
    if (y < s->win_y || y > s->win_y + s->win_h) return -1;
    if (s->focused_idx >= 0 && s->focused_idx < s->n_wins) {
        float sx = col_x(s, s->focused_idx);
        if (x >= sx && x <= sx + s->wins[s->focused_idx].w) return s->focused_idx;
    }
    for (int i = 0; i < s->n_wins; i++) {
        float sx = col_x(s, i);
        if (x >= sx && x <= sx + s->wins[i].w) return i;
    }
    return -1;
}

static void to_logical(const struct wm_state *s, int i, float x, float y, float *lx, float *ly) {
    const struct win_col *w = &s->wins[i];
    *lx = clampf((x - col_x(s, i)) * ((float)w->log_w / w->w), 0.0f, (float)w->log_w);
    *ly = clampf((y - s->win_y) * ((float)w->log_h / s->win_h), 0.0f, (float)w->log_h);
}

static void drag_begin(struct wm_state *s, enum touch_mode mode, float x, uint32_t ms) {
    s->touch_mode = mode; s->dragging = 1; s->cam_vel = s->drag_vel = 0.0f;
    s->drag_last_x = x; s->drag_last_ms = ms; s->last_vsync_ns = 0;
    submit_scene(s);   /* clear WANTS_VSYNC immediately while user drags */
    sync_hit_rects(s); /* clear fastpath hit rects while dragging */
}

static void drag_move(struct wm_state *s, float x, uint32_t ms) {
    float dcam = -(x - s->drag_last_x);
    if ((s->cam_x < s->min_cam && dcam < 0.0f) || (s->cam_x > s->max_cam && dcam > 0.0f)) dcam *= 0.30f;
    s->cam_x += dcam;
    int32_t dt = (int32_t)(ms - s->drag_last_ms);
    if (dt > 0 && dt < 250) s->drag_vel = s->drag_vel * 0.55f + (dcam / ((float)dt * 0.001f)) * 0.45f;
    s->drag_last_x = x; s->drag_last_ms = ms;
    sync_configure(s);
    submit_scene(s);
}

static void drag_snap(struct wm_state *s) {
    s->dragging = 0; s->last_vsync_ns = 0;
    if (s->n_wins > 0) {
        float proj = s->cam_x + s->strip_w * 0.5f + clampf(s->drag_vel, -2400.0f, 2400.0f) * 0.12f;
        int best = s->focused_idx >= 0 ? s->focused_idx : 0;
        float best_d = 1e30f;
        for (int i = 0; i < s->n_wins; i++) {
            float d = fabsf((s->wins[i].world_x + s->wins[i].w * 0.5f) - proj);
            if (d < best_d) { best_d = d; best = i; }
        }
        s->focused_idx = best;
        recompute_layout(s);
        s->cam_vel = clampf(s->drag_vel, -3000.0f, 3000.0f);
        send_host_act(s, ORWM_HOST_ACT_HAPTIC_TAP);
    }
    sync_all(s);
}

/* ======================== H2C HANDLERS ======================== */

static void apply_output(struct wm_state *s, const struct orwm_h2c_output *o) {
    if (!o->canvas_w || !o->canvas_h) return;
    int first = !s->has_output;
    s->has_output = 1;
    s->out = *o;
    if (!s->out.density_dpi) s->out.density_dpi = 320U;
    if (!s->out.refresh_mhz) s->out.refresh_mhz = 60000U;
    recompute_layout(s);
    if (first) { s->cam_x = s->target_x; s->cam_vel = 0.0f; }
    else if (!s->dragging) s->cam_x = clampf(s->cam_x, s->min_cam, s->max_cam);
    sync_all(s);
}

static void handle_win_open(struct wm_state *s, const uint8_t *buf, uint32_t len, int update_only) {
    if (len < sizeof(struct orwm_h2c_win_meta)) return;
    struct orwm_h2c_win_meta m;
    memcpy(&m, buf, sizeof(m));
    if (!m.win_id || find_win(s, m.win_id) >= 0 || update_only || s->n_wins >= (int)ORWM_MAX_WINS) return;

    int ins = s->n_wins == 0 ? 0 : s->focused_idx + 1;
    if (ins < 0) ins = 0;
    if (ins > s->n_wins) ins = s->n_wins;
    if (ins < s->n_wins) memmove(&s->wins[ins + 1], &s->wins[ins], (size_t)(s->n_wins - ins) * sizeof(s->wins[0]));
    s->n_wins++;
    float def = (s->out.canvas_w >= s->out.canvas_h) ? 0.85f : 1.00f;
    s->wins[ins] = (struct win_col){ .win_id = m.win_id, .width_frac = def, .maximized = def >= 0.99f ? 1 : 0 };
    s->focused_idx = ins;
    s->last_vsync_ns = 0;
    recompute_layout(s);
    if (s->n_wins == 1) { s->cam_x = s->target_x; s->cam_vel = 0.0f; }
    sync_all(s);
}

static void handle_win_close(struct wm_state *s, const uint8_t *buf, uint32_t len) {
    if (len < sizeof(struct orwm_h2c_win_close)) return;
    struct orwm_h2c_win_close m;
    memcpy(&m, buf, sizeof(m));
    int idx = find_win(s, m.win_id);
    if (idx < 0) return;

    if (s->ptr_hover_win == m.win_id) s->ptr_hover_win = 0;
    if (s->ptr_btn_win == m.win_id)   s->ptr_btn_win = 0;
    if (s->touch_mode == TM_ROUTE_WIN && s->touch_win_id == m.win_id) { s->touch_mode = TM_WAIT_UP; s->touch_win_id = 0; }
    if (idx < s->n_wins - 1) memmove(&s->wins[idx], &s->wins[idx + 1], (size_t)(s->n_wins - 1 - idx) * sizeof(s->wins[0]));
    s->n_wins--;
    if (s->n_wins == 0) s->focused_idx = -1;
    else if (s->focused_idx >= s->n_wins) s->focused_idx = s->n_wins - 1;
    else if (idx < s->focused_idx) s->focused_idx--;
    s->last_vsync_ns = 0;
    recompute_layout(s);
    sync_all(s);
}

static void handle_win_req(struct wm_state *s, const uint8_t *buf, uint32_t len) {
    if (len < sizeof(struct orwm_h2c_win_req)) return;
    struct orwm_h2c_win_req r;
    memcpy(&r, buf, sizeof(r));
    int idx = find_win(s, r.win_id);
    if (idx < 0) return;
    struct win_col *w = &s->wins[idx];
    if      (r.req_kind == WL_REQ_SET_MAX)   { w->maximized = 1;  w->width_frac = 1.00f; }
    else if (r.req_kind == WL_REQ_UNSET_MAX) { w->maximized = 0;  if (!w->fullscreen) w->width_frac = 0.85f; }
    else if (r.req_kind == WL_REQ_SET_FS)    { w->fullscreen = 1; w->width_frac = 1.00f; }
    else if (r.req_kind == WL_REQ_UNSET_FS)  { w->fullscreen = 0; w->width_frac = w->maximized ? 1.00f : 0.85f; }
    else return;
    s->last_vsync_ns = 0;
    recompute_layout(s);
    sync_all(s);
}

static void handle_vsync(struct wm_state *s, const uint8_t *buf, uint32_t len) {
    if (len < sizeof(struct orwm_h2c_vsync) || !s->has_output) return;
    struct orwm_h2c_vsync v;
    memcpy(&v, buf, sizeof(v));
    uint64_t now_ns = ((uint64_t)v.now_hi << 32) | (uint64_t)v.now_lo;
    if (s->dragging || !cam_wants_vsync(s)) { s->last_vsync_ns = now_ns; return; }

    float dt = (s->last_vsync_ns && now_ns > s->last_vsync_ns)
        ? (float)(now_ns - s->last_vsync_ns) * 1e-9f : (1000.0f / (float)s->out.refresh_mhz);
    dt = clampf(dt, 0.001f, 0.05f);
    s->last_vsync_ns = now_ns;

    /* Exact analytical critically-damped spring step (zero overshoot, unconditionally stable) */
    float x0 = s->cam_x - s->target_x, v0 = s->cam_vel;
    float e = expf(-SPRING_OMEGA * dt), c = v0 + SPRING_OMEGA * x0;
    s->cam_x = s->target_x + (x0 + c * dt) * e;
    s->cam_vel = (v0 - SPRING_OMEGA * c * dt) * e;
    if (!cam_wants_vsync(s)) { s->cam_x = s->target_x; s->cam_vel = 0.0f; s->last_vsync_ns = 0; }
    sync_configure(s);
    submit_scene(s);
    sync_hit_rects(s);
}

static void handle_touch(struct wm_state *s, const uint8_t *buf, uint32_t len) {
    if (len < sizeof(struct orwm_h2c_touch) || !s->has_output) return;
    struct orwm_h2c_touch t;
    memcpy(&t, buf, sizeof(t));
    if (t.count > ORWM_MAX_TOUCH || len < sizeof(t) + (size_t)t.count * sizeof(struct orwm_touch_pt)) return;
    struct orwm_touch_pt pts[ORWM_MAX_TOUCH];
    if (t.count) memcpy(pts, buf + sizeof(t), (size_t)t.count * sizeof(pts[0]));
    float sum_x = 0.0f;
    const struct orwm_touch_pt *ap = t.count ? &pts[0] : NULL;
    for (uint32_t i = 0; i < t.count; i++) {
        if (!isfinite(pts[i].x) || !isfinite(pts[i].y)) return;
        sum_x += pts[i].x;
        if (pts[i].id == t.active_id) ap = &pts[i];
    }
    float cx = t.count ? (sum_x / (float)t.count) : 0.0f;

    /* 3-finger swipe pre-empts any active touch mode */
    if (t.count >= 3 && s->touch_mode != TM_SWIPE_3F &&
        (t.action == ORWM_TOUCH_DOWN || t.action == ORWM_TOUCH_PTR_DOWN || t.action == ORWM_TOUCH_MOVE)) {
        if (s->touch_mode == TM_ROUTE_WIN && s->touch_win_id) {
            route_touch(s, s->touch_win_id, ORWM_TOUCH_CANCEL, t.time_ms, 0, 0.0f, 0.0f);
            s->touch_win_id = 0;
        }
        drag_begin(s, TM_SWIPE_3F, cx, t.time_ms);
        return;
    }
    if (s->touch_mode == TM_SWIPE_3F) {
        if (t.action == ORWM_TOUCH_MOVE && t.count) drag_move(s, cx, t.time_ms);
        else if (t.action == ORWM_TOUCH_UP || t.action == ORWM_TOUCH_CANCEL || (t.action == ORWM_TOUCH_PTR_UP && t.count <= 3)) {
            drag_snap(s);
            s->touch_mode = (t.action == ORWM_TOUCH_PTR_UP) ? TM_WAIT_UP : TM_NONE;
        }
        return;
    }
    if (s->touch_mode == TM_WAIT_UP) {
        if (t.action == ORWM_TOUCH_UP || t.action == ORWM_TOUCH_CANCEL) s->touch_mode = TM_NONE;
        return;
    }

    if (t.action == ORWM_TOUCH_DOWN && ap) {
        if (in_rect(s->r_bar, ap->x, ap->y)) {
            s->touch_mode = TM_BAR_TAP; s->bar_hit_kind = bar_hit_test(s, ap->x, ap->y);
            s->drag_start_x = s->drag_last_x = ap->x; s->drag_last_ms = t.time_ms;
        } else if (s->n_wins == 0) {
            if (ap->y >= s->win_y) s->touch_mode = TM_EMPTY_TAP;
        } else {
            int col = col_hit_test(s, ap->x, ap->y);
            if (col >= 0 && col != s->focused_idx) { focus_col(s, col, 1); s->touch_mode = TM_WAIT_UP; }
            else if (col >= 0) {
                float lx, ly;
                to_logical(s, col, ap->x, ap->y, &lx, &ly);
                s->touch_mode = TM_ROUTE_WIN; s->touch_win_id = s->wins[col].win_id;
                route_touch(s, s->touch_win_id, ORWM_TOUCH_DOWN, t.time_ms, ap->id, lx, ly);
            }
        }
        return;
    }

    if (s->touch_mode == TM_BAR_TAP) {
        if (t.action == ORWM_TOUCH_MOVE && ap && fabsf(ap->x - s->drag_start_x) > roundf(8.0f * s->density)) {
            drag_begin(s, TM_BAR_SCRUB, s->drag_start_x, s->drag_last_ms);
            drag_move(s, ap->x, t.time_ms);
        } else if (t.action == ORWM_TOUCH_UP) { int h = s->bar_hit_kind; s->touch_mode = TM_NONE; bar_fire(s, h); }
        else if (t.action == ORWM_TOUCH_CANCEL) s->touch_mode = TM_NONE;
    } else if (s->touch_mode == TM_BAR_SCRUB) {
        if (t.action == ORWM_TOUCH_MOVE && ap) drag_move(s, ap->x, t.time_ms);
        else if (t.action == ORWM_TOUCH_UP || t.action == ORWM_TOUCH_CANCEL) { drag_snap(s); s->touch_mode = TM_NONE; }
    } else if (s->touch_mode == TM_EMPTY_TAP) {
        if (t.action == ORWM_TOUCH_UP) { s->touch_mode = TM_NONE; bar_fire(s, HIT_ADD); }
        else if (t.action == ORWM_TOUCH_CANCEL) s->touch_mode = TM_NONE;
    } else if (s->touch_mode == TM_ROUTE_WIN) {
        int idx = find_win(s, s->touch_win_id);
        if (idx < 0) { s->touch_mode = TM_NONE; s->touch_win_id = 0; return; }
        float lx = 0.0f, ly = 0.0f;
        if (t.action == ORWM_TOUCH_PTR_DOWN && ap) {
            to_logical(s, idx, ap->x, ap->y, &lx, &ly);
            route_touch(s, s->touch_win_id, ORWM_TOUCH_DOWN, t.time_ms, ap->id, lx, ly);
        } else if (t.action == ORWM_TOUCH_MOVE) {
            for (uint32_t i = 0; i < t.count; i++) {
                to_logical(s, idx, pts[i].x, pts[i].y, &lx, &ly);
                route_touch(s, s->touch_win_id, ORWM_TOUCH_MOVE, t.time_ms, pts[i].id, lx, ly);
            }
        } else if (t.action == ORWM_TOUCH_UP || t.action == ORWM_TOUCH_PTR_UP) {
            if (ap) to_logical(s, idx, ap->x, ap->y, &lx, &ly);
            route_touch(s, s->touch_win_id, ORWM_TOUCH_UP, t.time_ms, ap ? ap->id : t.active_id, lx, ly);
            if (t.action == ORWM_TOUCH_UP) { s->touch_mode = TM_NONE; s->touch_win_id = 0; }
        } else if (t.action == ORWM_TOUCH_CANCEL) {
            route_touch(s, s->touch_win_id, ORWM_TOUCH_CANCEL, t.time_ms, 0, 0.0f, 0.0f);
            s->touch_mode = TM_NONE; s->touch_win_id = 0;
        }
    }
}

static void handle_pointer(struct wm_state *s, const uint8_t *buf, uint32_t len) {
    if (len < sizeof(struct orwm_h2c_pointer) || !s->has_output) return;
    struct orwm_h2c_pointer p;
    memcpy(&p, buf, sizeof(p));
    if (!isfinite(p.x) || !isfinite(p.y)) return;

    if (p.kind == ORWM_PTR_LEAVE) {
        if (s->ptr_hover_win) { route_ptr(s, s->ptr_hover_win, ORWM_PTR_LEAVE, p.time_ms, 0.0f, 0.0f, 0); s->ptr_hover_win = 0; }
        return;
    }
    int col = col_hit_test(s, p.x, p.y), in_foc = (col >= 0 && col == s->focused_idx);
    float lx, ly;

    if (p.kind == ORWM_PTR_SCROLL_V || p.kind == ORWM_PTR_SCROLL_H) {
        if (((s->mods_depressed & MOD_SUPER) || (p.kind == ORWM_PTR_SCROLL_H && !in_foc) || in_rect(s->r_bar, p.x, p.y)) && s->n_wins > 0) {
            float step = (p.arg >= -16 && p.arg <= 16)
                ? (float)p.arg * 96.0f * s->density
                : clampf((float)p.arg, -2000.0f, 2000.0f) * s->density;
            s->target_x = clampf(s->target_x + step, s->min_cam, s->max_cam);
            s->last_vsync_ns = 0;
            sync_all(s);
        } else if (in_foc) {
            to_logical(s, col, p.x, p.y, &lx, &ly);
            route_ptr(s, s->wins[col].win_id, p.kind, p.time_ms, lx, ly, p.arg);
        }
    } else if (p.kind == ORWM_PTR_BTN_DOWN) {
        int hit = bar_hit_test(s, p.x, p.y);
        if (hit != HIT_NONE) bar_fire(s, hit);
        else if (s->n_wins == 0) { if (p.y >= s->win_y) bar_fire(s, HIT_ADD); }
        else if (col >= 0 && !in_foc) focus_col(s, col, 1);
        else if (in_foc) {
            to_logical(s, col, p.x, p.y, &lx, &ly);
            s->ptr_hover_win = s->ptr_btn_win = s->wins[col].win_id;
            route_ptr(s, s->ptr_btn_win, ORWM_PTR_BTN_DOWN, p.time_ms, lx, ly, p.arg);
        }
    } else {
        int tgt = s->ptr_btn_win ? find_win(s, s->ptr_btn_win) : (in_foc ? col : -1);
        if (p.kind == ORWM_PTR_BTN_UP) s->ptr_btn_win = 0;
        if (tgt >= 0) {
            uint32_t wid = s->wins[tgt].win_id;
            if (p.kind == ORWM_PTR_MOTION && s->ptr_hover_win && s->ptr_hover_win != wid) {
                route_ptr(s, s->ptr_hover_win, ORWM_PTR_LEAVE, p.time_ms, 0.0f, 0.0f, 0);
            }
            if (p.kind == ORWM_PTR_MOTION) s->ptr_hover_win = wid;
            to_logical(s, tgt, p.x, p.y, &lx, &ly);
            route_ptr(s, wid, p.kind, p.time_ms, lx, ly, p.kind == ORWM_PTR_BTN_UP ? p.arg : 0);
        } else if (p.kind == ORWM_PTR_MOTION && s->ptr_hover_win) {
            route_ptr(s, s->ptr_hover_win, ORWM_PTR_LEAVE, p.time_ms, 0.0f, 0.0f, 0);
            s->ptr_hover_win = 0;
        }
    }
}

static void handle_key(struct wm_state *s, const uint8_t *buf, uint32_t len) {
    if (len < sizeof(struct orwm_h2c_key)) return;
    struct orwm_h2c_key k;
    memcpy(&k, buf, sizeof(k));
    s->mods_depressed = k.mods_depressed;
    if (k.evdev_key == KEY_LMETA || k.evdev_key == KEY_RMETA) {
        if (k.state) s->mods_depressed |= MOD_SUPER; else s->mods_depressed &= ~MOD_SUPER;
    }
    if (k.state == 0 && k.evdev_key < 128 && (s->swallowed_keys[k.evdev_key >> 6] & (1ULL << (k.evdev_key & 63)))) {
        s->swallowed_keys[k.evdev_key >> 6] &= ~(1ULL << (k.evdev_key & 63));
        return;
    }
    if (k.state == 1) {
        uint32_t m = k.mods_depressed & (MOD_SHIFT | MOD_CTRL | MOD_ALT | MOD_SUPER);
        int handled = 1;
        if (m == MOD_SUPER) {
            switch (k.evdev_key) {
            case KEY_H: case KEY_LEFT:  if (s->n_wins > 0 && s->focused_idx > 0) focus_col(s, s->focused_idx - 1, 0); break;
            case KEY_L: case KEY_RIGHT: if (s->n_wins > 0 && s->focused_idx + 1 < s->n_wins) focus_col(s, s->focused_idx + 1, 0); break;
            case KEY_R:                 cycle_width(s, 0); break;
            case KEY_Q:                 if (s->n_wins > 0 && s->focused_idx >= 0) send_win_act(s, s->wins[s->focused_idx].win_id, ORWM_WIN_ACT_CLOSE); break;
            case KEY_SPACE: case KEY_D: send_host_act(s, ORWM_HOST_ACT_OPEN_LAUNCHER); break;
            default:                    handled = 0; break;
            }
        } else if ((m == MOD_ALT || m == (MOD_ALT | MOD_SHIFT)) && k.evdev_key == KEY_TAB) {
            if (s->n_wins > 1) focus_col(s, (s->focused_idx + ((m & MOD_SHIFT) ? s->n_wins - 1 : 1)) % s->n_wins, 0);
        } else if (m == (MOD_SUPER | MOD_SHIFT) && k.evdev_key == KEY_E) {
            send_host_act(s, ORWM_HOST_ACT_EXIT_DESKTOP);
        } else {
            handled = 0;
        }
        if (handled) {
            if (k.evdev_key < 128) s->swallowed_keys[k.evdev_key >> 6] |= (1ULL << (k.evdev_key & 63));
            return;
        }
    }
    if (s->n_wins > 0 && s->focused_idx >= 0) {
        route_key(s, s->wins[s->focused_idx].win_id, k.time_ms, k.evdev_key, k.state, k.mods_depressed, k.mods_locked);
    }
}

static int dispatch_msg(struct wm_state *s, uint16_t type, const uint8_t *buf, uint32_t len) {
    switch (type) {
    case ORWM_H2C_HELLO: {
        if (len < sizeof(struct orwm_h2c_hello)) return -1;
        struct orwm_h2c_hello h;
        memcpy(&h, buf, sizeof(h));
        if (h.magic != ORWM_MAGIC || h.proto_ver != ORWM_PROTO_VER) return -1;
        struct orwm_h2c_output o = { h.canvas_w, h.canvas_h, h.density_dpi, h.refresh_mhz,
                                     h.safe_l, h.safe_t, h.safe_r, h.safe_b, h.ime_bottom, h.flags };
        apply_output(s, &o);
        break;
    }
    case ORWM_H2C_OUTPUT: {
        if (len < sizeof(struct orwm_h2c_output)) break;
        struct orwm_h2c_output o;
        memcpy(&o, buf, sizeof(o));
        apply_output(s, &o);
        break;
    }
    case ORWM_H2C_WIN_OPEN:   handle_win_open(s, buf, len, 0); break;
    case ORWM_H2C_WIN_UPDATE: handle_win_open(s, buf, len, 1); break;
    case ORWM_H2C_WIN_CLOSE:  handle_win_close(s, buf, len);   break;
    case ORWM_H2C_WIN_REQ:    handle_win_req(s, buf, len);     break;
    case ORWM_H2C_VSYNC:      handle_vsync(s, buf, len);       break;
    case ORWM_H2C_TOUCH:      handle_touch(s, buf, len);       break;
    case ORWM_H2C_POINTER:    handle_pointer(s, buf, len);     break;
    case ORWM_H2C_KEY:        handle_key(s, buf, len);         break;
    case ORWM_H2C_BACK:
        if (s->n_wins == 0 || s->focused_idx < 0) send_host_act(s, ORWM_HOST_ACT_OPEN_LAUNCHER);
        else {
            uint32_t wid = s->wins[s->focused_idx].win_id;
            send_win_act(s, wid, ORWM_WIN_ACT_DISMISS_POPUPS);
            route_key(s, wid, 0, KEY_ESC, 1, 0, 0);
            route_key(s, wid, 0, KEY_ESC, 0, 0, 0);
        }
        break;
    default: break;
    }
    return 0;
}

/* ======================== STARTUP & EVENT LOOP ======================== */

static int connect_with_retry(const char *path) {
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(path) >= sizeof(addr.sun_path)) return -1;
    strncpy(addr.sun_path, path, sizeof(addr.sun_path) - 1);
    for (int i = 0; i < 40 && !g_stop; i++) {
        int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd < 0) return -1;
        if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) return fd;
        int err = errno;
        close(fd);
        if (err != ENOENT && err != ECONNREFUSED && err != EAGAIN) return -1;
        struct timespec ts = { 0, 50L * 1000L * 1000L };
        nanosleep(&ts, NULL);
    }
    return -1;
}

int main(int argc, char **argv) {
    const char *sock_path = getenv(ORWM_ENV_SOCKET);
    if (!sock_path || !sock_path[0]) sock_path = "/run/user/0/" ORWM_SOCKET_NAME;
    for (int i = 1; i < argc; i++) {
        if ((strcmp(argv[i], "--socket") == 0 || strcmp(argv[i], "-s") == 0) && i + 1 < argc) sock_path = argv[++i];
        else { fprintf(stderr, "usage: %s [--socket <path>]\n", argv[0]); return 2; }
    }

    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    int fd = connect_with_retry(sock_path);
    if (fd < 0) return g_stop ? 0 : 1;

    struct wm_state st;
    memset(&st, 0, sizeof(st));
    st.fd = fd;
    st.focused_idx = -1;

    struct orwm_c2h_hello hi = { ORWM_MAGIC, ORWM_PROTO_VER, ORWM_CAP_HIT_FASTPATH, "oronix-wm-niri" };
    if (send_msg(fd, ORWM_C2H_HELLO, &hi, sizeof(hi)) != 0) { close(fd); return 1; }

    while (!g_stop) {
        struct pollfd pfd = { fd, POLLIN, 0 };
        int pr = poll(&pfd, 1, -1);
        if (pr < 0) { if (errno == EINTR) continue; break; }
        if (pfd.revents & (POLLERR | POLLNVAL)) break;
        if (!(pfd.revents & (POLLIN | POLLHUP))) continue;

        struct orwm_hdr hdr;
        if (read_exact(fd, (uint8_t *)&hdr, sizeof(hdr)) <= 0 || hdr.len > ORWM_MAX_PAYLOAD) break;
        if (hdr.len > 0 && read_exact(fd, g_rx, hdr.len) <= 0) break;
        if (dispatch_msg(&st, hdr.type, g_rx, hdr.len) != 0) break;
    }
    close(fd);
    return 0;
}
