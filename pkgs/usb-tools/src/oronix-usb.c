/*
 * oronix-usb - Portable standalone Linux CLI for Oronix UsbBridge.
 *
 * Communicates with Oronix host UsbServer over AF_UNIX SOCK_SEQPACKET
 * using the frozen VUSB_CTL_MAGIC ("USB1") v1 wire protocol (jx_vusb_proto.h).
 *
 * Modes (termux-usb compatible + Oronix extras):
 *   oronix-usb -l [--verbose|-v] [--json]   List attached USB devices
 *   oronix-usb -r <dev>                     Request Android USB permission
 *   oronix-usb [-r] -e <cmd> [args...] <dev> Open USB FD and exec <cmd> ... <fd>
 *   oronix-usb --status                     Query UsbBridge companion status
 */
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/un.h>
#include <unistd.h>

#include "jx_vusb_proto.h"

#define ORONIX_USB_VERSION "1.0.0"

static void print_usage(FILE *out) {
    fprintf(out,
        "Usage:\n"
        "  oronix-usb [--sock <path>] -l [-v|--verbose|--json]\n"
        "  oronix-usb [--sock <path>] -r <dev>\n"
        "  oronix-usb [--sock <path>] [-r] -e <cmd> [args...] <dev>\n"
        "  oronix-usb [--sock <path>] --status\n"
        "  oronix-usb -h | --help | -V | --version\n"
        "\n"
        "Device specification <dev>:\n"
        "  /dev/bus/usb/BBB/DDD  (exact 3 digits each, 001..127)\n"
        "  BBB:DDD               (1-3 digits each, 1..127)\n"
        "\n"
        "Environment:\n"
        "  ORONIX_USB_SOCK       Override control socket (default: %s)\n"
        "  ORONIX_USB_FD         Set in child process environment for -e\n",
        VUSB_DEFAULT_GUEST_SOCK);
}

static bool parse_u16_digits(const char *s, size_t len, uint16_t *out) {
    if (len == 0 || len > 3) return false;
    unsigned int val = 0;
    for (size_t i = 0; i < len; i++) {
        char c = s[i];
        if (c < '0' || c > '9') return false;
        val = (val * 10U) + (unsigned int)(c - '0');
    }
    if (val < 1U || val > VUSB_MAX_BUS) return false;
    *out = (uint16_t)val;
    return true;
}

static bool parse_bus_dev(const char *arg, uint16_t *bus_out, uint16_t *dev_out) {
    if (!arg || !*arg) return false;
    const char *prefix = "/dev/bus/usb/";
    size_t plen = strlen(prefix);
    size_t alen = strlen(arg);

    if (strncmp(arg, prefix, plen) == 0) {
        if (alen != plen + 7U || arg[plen + 3U] != '/') return false;
        uint16_t b = 0, d = 0;
        if (!parse_u16_digits(arg + plen, 3U, &b)) return false;
        if (!parse_u16_digits(arg + plen + 4U, 3U, &d)) return false;
        if (b > VUSB_MAX_BUS || d > VUSB_MAX_DEV) return false;
        *bus_out = b;
        *dev_out = d;
        return true;
    }

    const char *colon = strchr(arg, ':');
    if (colon && strchr(colon + 1, ':') == NULL) {
        size_t blen = (size_t)(colon - arg);
        size_t dlen = strlen(colon + 1);
        uint16_t b = 0, d = 0;
        if (!parse_u16_digits(arg, blen, &b)) return false;
        if (!parse_u16_digits(colon + 1, dlen, &d)) return false;
        if (b > VUSB_MAX_BUS || d > VUSB_MAX_DEV) return false;
        *bus_out = b;
        *dev_out = d;
        return true;
    }

    return false;
}

static int set_sock_timeout_ms(int fd, int optname, long timeout_ms) {
    struct timeval tv;
    tv.tv_sec = timeout_ms / 1000L;
    tv.tv_usec = (timeout_ms % 1000L) * 1000L;
    return setsockopt(fd, SOL_SOCKET, optname, &tv, sizeof(tv));
}

struct vusb_exchange_result {
    int32_t err;
    uint16_t flags;
    int fd;
    char *payload;
    size_t payload_len;
};

static int vusb_exchange(
        const char *sock_path,
        uint16_t op,
        uint16_t bus,
        uint16_t dev,
        uint32_t req_flags,
        long recv_timeout_ms,
        struct vusb_exchange_result *res) {
    memset(res, 0, sizeof(*res));
    res->fd = -1;

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    size_t path_len = strlen(sock_path);
    if (path_len == 0 || path_len >= sizeof(addr.sun_path)) {
        fprintf(stderr, "oronix-usb: invalid socket path: %s\n", sock_path);
        return -1;
    }
    memcpy(addr.sun_path, sock_path, path_len + 1U);

    int sfd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    if (sfd < 0) {
        fprintf(stderr, "oronix-usb: socket() failed: %s\n", strerror(errno));
        return -1;
    }

    if (set_sock_timeout_ms(sfd, SO_SNDTIMEO, VUSB_CTL_TIMEOUT_MS) != 0 ||
        set_sock_timeout_ms(sfd, SO_RCVTIMEO, recv_timeout_ms) != 0) {
        fprintf(stderr, "oronix-usb: setsockopt(timeout) failed: %s\n", strerror(errno));
        close(sfd);
        return -1;
    }

    int rc;
    do {
        rc = connect(sfd, (struct sockaddr *)&addr, sizeof(addr));
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) {
        fprintf(stderr, "oronix-usb: cannot connect to %s: %s\n", sock_path, strerror(errno));
        close(sfd);
        return -1;
    }

    struct vusb_ctl_req req;
    memset(&req, 0, sizeof(req));
    req.magic = VUSB_CTL_MAGIC;
    req.version = VUSB_PROTO_VER;
    req.op = op;
    req.bus = bus;
    req.dev = dev;
    req.flags = req_flags;

    ssize_t sent;
    do {
        sent = send(sfd, &req, sizeof(req), MSG_NOSIGNAL);
    } while (sent < 0 && errno == EINTR);
    if (sent != (ssize_t)sizeof(req)) {
        fprintf(stderr, "oronix-usb: send() failed: %s\n",
            sent < 0 ? strerror(errno) : "short write");
        close(sfd);
        return -1;
    }

    size_t buf_cap = sizeof(struct vusb_ctl_resp) + VUSB_MAX_PAYLOAD_LEN;
    uint8_t *buf = (uint8_t *)malloc(buf_cap);
    if (!buf) {
        fprintf(stderr, "oronix-usb: out of memory\n");
        close(sfd);
        return -1;
    }

    union {
        char buf[CMSG_SPACE(sizeof(int) * 4)];
        struct cmsghdr align;
    } cmsg_u;
    memset(&cmsg_u, 0, sizeof(cmsg_u));

    struct iovec iov;
    iov.iov_base = buf;
    iov.iov_len = buf_cap;

    struct msghdr msg;
    memset(&msg, 0, sizeof(msg));
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = cmsg_u.buf;
    msg.msg_controllen = sizeof(cmsg_u.buf);

    ssize_t n;
    do {
        n = recvmsg(sfd, &msg, MSG_CMSG_CLOEXEC);
    } while (n < 0 && errno == EINTR);

    int saved_errno = errno;
    close(sfd);

    if (n < 0) {
        free(buf);
        fprintf(stderr, "oronix-usb: recvmsg() failed: %s\n", strerror(saved_errno));
        return -1;
    }

    int recv_fd = -1;
    for (struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
         cmsg != NULL;
         cmsg = CMSG_NXTHDR(&msg, cmsg)) {
        if (cmsg->cmsg_level == SOL_SOCKET && cmsg->cmsg_type == SCM_RIGHTS) {
            size_t data_len = cmsg->cmsg_len > CMSG_LEN(0)
                ? (size_t)(cmsg->cmsg_len - CMSG_LEN(0)) : 0U;
            size_t fd_count = data_len / sizeof(int);
            for (size_t i = 0; i < fd_count; i++) {
                int tmp_fd = -1;
                memcpy(&tmp_fd, CMSG_DATA(cmsg) + (i * sizeof(int)), sizeof(int));
                if (tmp_fd >= 0) {
                    if (recv_fd < 0) {
                        recv_fd = tmp_fd;
                    } else {
                        close(tmp_fd);
                    }
                }
            }
        }
    }

    if ((msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) != 0 ||
        (size_t)n < sizeof(struct vusb_ctl_resp)) {
        if (recv_fd >= 0) close(recv_fd);
        free(buf);
        fprintf(stderr, "oronix-usb: truncated or malformed control response\n");
        return -1;
    }

    struct vusb_ctl_resp resp;
    memcpy(&resp, buf, sizeof(resp));
    if (resp.magic != VUSB_CTL_MAGIC || resp.version != VUSB_PROTO_VER) {
        if (recv_fd >= 0) close(recv_fd);
        free(buf);
        fprintf(stderr, "oronix-usb: protocol mismatch (magic=0x%08x ver=%u)\n",
            resp.magic, resp.version);
        return -1;
    }
    if (resp.payload_len > VUSB_MAX_PAYLOAD_LEN ||
        (size_t)n != sizeof(struct vusb_ctl_resp) + (size_t)resp.payload_len) {
        if (recv_fd >= 0) close(recv_fd);
        free(buf);
        fprintf(stderr, "oronix-usb: invalid payload length (%u vs %zd bytes)\n",
            resp.payload_len, n);
        return -1;
    }

    char *payload = (char *)malloc((size_t)resp.payload_len + 1U);
    if (!payload) {
        if (recv_fd >= 0) close(recv_fd);
        free(buf);
        fprintf(stderr, "oronix-usb: out of memory\n");
        return -1;
    }
    if (resp.payload_len > 0U) {
        memcpy(payload, buf + sizeof(struct vusb_ctl_resp), resp.payload_len);
    }
    payload[resp.payload_len] = '\0';
    free(buf);

    if (op != VUSB_OP_OPEN && recv_fd >= 0) {
        close(recv_fd);
        recv_fd = -1;
    }

    res->err = resp.err;
    res->flags = resp.flags;
    res->fd = recv_fd;
    res->payload = payload;
    res->payload_len = resp.payload_len;
    return 0;
}

static void free_exchange_result(struct vusb_exchange_result *res) {
    if (res->fd >= 0) {
        close(res->fd);
        res->fd = -1;
    }
    free(res->payload);
    res->payload = NULL;
    res->payload_len = 0;
}

static void print_server_error(const char *action, const struct vusb_exchange_result *res) {
    int errnum = (res->err < 0) ? (int)(-res->err) : EIO;
    if (res->payload && res->payload[0] != '\0') {
        size_t len = strlen(res->payload);
        while (len > 0 && (res->payload[len - 1] == '\n' || res->payload[len - 1] == '\r')) {
            len--;
        }
        fprintf(stderr, "oronix-usb: %s failed: %s (%.*s)\n",
            action, strerror(errnum), (int)len, res->payload);
    } else {
        fprintf(stderr, "oronix-usb: %s failed: %s\n", action, strerror(errnum));
    }
}

static void write_json_escaped(FILE *out, const char *s) {
    fputc('"', out);
    for (const unsigned char *p = (const unsigned char *)s; *p != '\0'; p++) {
        unsigned char c = *p;
        switch (c) {
            case '"':  fputs("\\\"", out); break;
            case '\\': fputs("\\\\", out); break;
            case '\b': fputs("\\b", out); break;
            case '\f': fputs("\\f", out); break;
            case '\n': fputs("\\n", out); break;
            case '\r': fputs("\\r", out); break;
            case '\t': fputs("\\t", out); break;
            default:
                if (c < 0x20U) {
                    fprintf(out, "\\u%04x", (unsigned int)c);
                } else {
                    fputc((int)c, out);
                }
                break;
        }
    }
    fputc('"', out);
}

struct device_line {
    const char *path;
    const char *vidpid;
    const char *perm;
    const char *dev_class;
    const char *label;
};

static bool split_device_line(char *line, struct device_line *out) {
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1] == '\r' || line[len - 1] == '\n')) {
        line[--len] = '\0';
    }
    if (len == 0) return false;

    char *fields[5] = { NULL, NULL, NULL, NULL, NULL };
    char *p = line;
    for (int i = 0; i < 4; i++) {
        fields[i] = p;
        char *tab = strchr(p, '\t');
        if (!tab) {
            for (int j = i + 1; j < 5; j++) fields[j] = "";
            p = NULL;
            break;
        }
        *tab = '\0';
        p = tab + 1;
    }
    if (p != NULL) {
        fields[4] = p;
    }
    out->path = fields[0] ? fields[0] : "";
    out->vidpid = fields[1] ? fields[1] : "";
    out->perm = fields[2] ? fields[2] : "0";
    out->dev_class = fields[3] ? fields[3] : "00";
    out->label = fields[4] ? fields[4] : "";
    return out->path[0] != '\0';
}

static int cmd_list(const char *sock_path, bool verbose, bool json_mode) {
    struct vusb_exchange_result res;
    if (vusb_exchange(sock_path, VUSB_OP_LIST, 0, 0, 0, VUSB_CTL_TIMEOUT_MS, &res) != 0) {
        return 1;
    }
    if (res.err < 0) {
        print_server_error("list", &res);
        free_exchange_result(&res);
        return 1;
    }

    if (verbose && !json_mode) {
        printf("%-22s %-10s %-5s %-6s %s\n", "DEVICE", "VID:PID", "PERM", "CLASS", "PRODUCT");
    } else if (json_mode) {
        fputc('[', stdout);
    }

    bool first = true;
    char *cursor = res.payload;
    while (cursor && *cursor != '\0') {
        char *nl = strchr(cursor, '\n');
        if (nl) *nl = '\0';

        struct device_line row;
        if (split_device_line(cursor, &row)) {
            if (json_mode) {
                if (!first) fputc(',', stdout);
                first = false;
                fputs("{\"device\":", stdout);
                write_json_escaped(stdout, row.path);
                fputs(",\"vidPid\":", stdout);
                write_json_escaped(stdout, row.vidpid);
                fputs(",\"authorized\":", stdout);
                fputs(strcmp(row.perm, "1") == 0 ? "true" : "false", stdout);
                fputs(",\"deviceClass\":", stdout);
                write_json_escaped(stdout, row.dev_class);
                fputs(",\"label\":", stdout);
                write_json_escaped(stdout, row.label);
                fputc('}', stdout);
            } else if (verbose) {
                printf("%-22s %-10s %-5s 0x%-4s %s\n",
                    row.path,
                    row.vidpid[0] ? row.vidpid : "0000:0000",
                    strcmp(row.perm, "1") == 0 ? "yes" : "no",
                    row.dev_class[0] ? row.dev_class : "00",
                    row.label);
            } else {
                printf("%s\n", row.path);
            }
        }

        cursor = nl ? (nl + 1) : NULL;
    }

    if (json_mode) {
        fputs("]\n", stdout);
    }

    free_exchange_result(&res);
    return 0;
}

static int cmd_status(const char *sock_path) {
    struct vusb_exchange_result res;
    if (vusb_exchange(sock_path, VUSB_OP_STATUS, 0, 0, 0, VUSB_CTL_TIMEOUT_MS, &res) != 0) {
        return 1;
    }
    if (res.err < 0) {
        print_server_error("status", &res);
        free_exchange_result(&res);
        return 1;
    }
    if (res.payload_len > 0U) {
        fwrite(res.payload, 1, res.payload_len, stdout);
        if (res.payload[res.payload_len - 1U] != '\n') {
            fputc('\n', stdout);
        }
    }
    free_exchange_result(&res);
    return 0;
}

static int cmd_request_perm(const char *sock_path, uint16_t bus, uint16_t dev, bool quiet_ok) {
    struct vusb_exchange_result res;
    if (vusb_exchange(sock_path, VUSB_OP_REQ_PERM, bus, dev, 0, VUSB_PERM_TIMEOUT_MS, &res) != 0) {
        return 1;
    }
    if (res.err < 0) {
        print_server_error("request permission", &res);
        free_exchange_result(&res);
        return 1;
    }
    if (!quiet_ok) {
        if (res.payload_len > 0U) {
            fwrite(res.payload, 1, res.payload_len, stdout);
            if (res.payload[res.payload_len - 1U] != '\n') {
                fputc('\n', stdout);
            }
        } else {
            printf("Access granted: /dev/bus/usb/%03u/%03u\n", (unsigned)bus, (unsigned)dev);
        }
    }
    free_exchange_result(&res);
    return 0;
}

static int cmd_exec(
        const char *sock_path,
        bool request_first,
        int cmd_argc,
        char **cmd_argv,
        const char *dev_arg) {
    uint16_t bus = 0, dev = 0;
    if (!parse_bus_dev(dev_arg, &bus, &dev)) {
        fprintf(stderr, "oronix-usb: invalid USB device specification: %s\n", dev_arg);
        return 2;
    }

    if (request_first) {
        if (cmd_request_perm(sock_path, bus, dev, true) != 0) {
            return 1;
        }
    }

    struct vusb_exchange_result res;
    if (vusb_exchange(sock_path, VUSB_OP_OPEN, bus, dev, (uint32_t)O_RDWR, VUSB_CTL_TIMEOUT_MS, &res) != 0) {
        return 1;
    }
    if (res.err < 0) {
        print_server_error("open", &res);
        free_exchange_result(&res);
        return 1;
    }
    if ((res.flags & VUSB_RESP_F_HAS_FD) == 0U || res.fd < 0) {
        fprintf(stderr, "oronix-usb: server succeeded but did not deliver a USB file descriptor\n");
        free_exchange_result(&res);
        return 1;
    }

    int usb_fd = res.fd;
    res.fd = -1; /* Transfer FD ownership for execvp. */
    free_exchange_result(&res);

    int fd_flags = fcntl(usb_fd, F_GETFD);
    if (fd_flags < 0 || fcntl(usb_fd, F_SETFD, fd_flags & ~FD_CLOEXEC) < 0) {
        fprintf(stderr, "oronix-usb: failed to clear FD_CLOEXEC on USB fd %d: %s\n",
            usb_fd, strerror(errno));
        close(usb_fd);
        return 1;
    }

    char fd_str[32];
    snprintf(fd_str, sizeof(fd_str), "%d", usb_fd);
    if (setenv("ORONIX_USB_FD", fd_str, 1) != 0) {
        fprintf(stderr, "oronix-usb: setenv(ORONIX_USB_FD) failed: %s\n", strerror(errno));
        close(usb_fd);
        return 1;
    }

    char **exec_argv = (char **)calloc((size_t)cmd_argc + 2U, sizeof(char *));
    if (!exec_argv) {
        fprintf(stderr, "oronix-usb: out of memory\n");
        close(usb_fd);
        return 1;
    }
    for (int i = 0; i < cmd_argc; i++) {
        exec_argv[i] = cmd_argv[i];
    }
    exec_argv[cmd_argc] = fd_str;
    exec_argv[cmd_argc + 1] = NULL;

    execvp(exec_argv[0], exec_argv);
    int exec_errno = errno;
    fprintf(stderr, "oronix-usb: execvp(%s) failed: %s\n", exec_argv[0], strerror(exec_errno));
    free(exec_argv);
    close(usb_fd);
    return (exec_errno == ENOENT) ? 127 : 126;
}

int main(int argc, char **argv) {
    const char *env_sock = getenv("ORONIX_USB_SOCK");
    const char *sock_path = (env_sock && env_sock[0] != '\0') ? env_sock : VUSB_DEFAULT_GUEST_SOCK;

    bool mode_list = false;
    bool mode_verbose = false;
    bool mode_json = false;
    bool mode_req = false;
    bool mode_status = false;
    int exec_idx = -1;
    const char *pos_dev = NULL;

    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (strcmp(arg, "-h") == 0 || strcmp(arg, "--help") == 0) {
            print_usage(stdout);
            return 0;
        } else if (strcmp(arg, "-V") == 0 || strcmp(arg, "--version") == 0) {
            printf("oronix-usb %s (protocol v%u)\n", ORONIX_USB_VERSION, VUSB_PROTO_VER);
            return 0;
        } else if (strcmp(arg, "--sock") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "oronix-usb: --sock requires a path argument\n");
                return 2;
            }
            sock_path = argv[++i];
        } else if (strncmp(arg, "--sock=", 7) == 0) {
            sock_path = arg + 7;
        } else if (strcmp(arg, "-l") == 0 || strcmp(arg, "--list") == 0) {
            mode_list = true;
        } else if (strcmp(arg, "-v") == 0 || strcmp(arg, "--verbose") == 0) {
            mode_list = true;
            mode_verbose = true;
        } else if (strcmp(arg, "-lv") == 0 || strcmp(arg, "-vl") == 0) {
            mode_list = true;
            mode_verbose = true;
        } else if (strcmp(arg, "--json") == 0) {
            mode_list = true;
            mode_json = true;
        } else if (strcmp(arg, "--status") == 0) {
            mode_status = true;
        } else if (strcmp(arg, "-r") == 0 || strcmp(arg, "--request") == 0) {
            mode_req = true;
        } else if (strcmp(arg, "-e") == 0 || strcmp(arg, "--exec") == 0) {
            exec_idx = i;
            break; /* Remaining arguments belong to <cmd> [args...] <dev>. */
        } else if (arg[0] == '-') {
            fprintf(stderr, "oronix-usb: unknown option: %s\n", arg);
            print_usage(stderr);
            return 2;
        } else if (!pos_dev) {
            pos_dev = arg;
        } else {
            fprintf(stderr, "oronix-usb: unexpected argument: %s\n", arg);
            print_usage(stderr);
            return 2;
        }
    }

    if (exec_idx >= 0) {
        if (mode_list || mode_status) {
            fprintf(stderr, "oronix-usb: -e cannot be combined with -l or --status\n");
            return 2;
        }
        int rem = argc - (exec_idx + 1);
        if (rem < 2) {
            fprintf(stderr, "oronix-usb: -e requires <cmd> [args...] <dev>\n");
            print_usage(stderr);
            return 2;
        }
        return cmd_exec(
            sock_path,
            mode_req,
            rem - 1,
            &argv[exec_idx + 1],
            argv[argc - 1]);
    }

    if (mode_status) {
        if (mode_list || mode_req || pos_dev != NULL) {
            fprintf(stderr, "oronix-usb: --status takes no extra mode or device arguments\n");
            return 2;
        }
        return cmd_status(sock_path);
    }

    if (mode_list) {
        if (mode_req || pos_dev != NULL) {
            fprintf(stderr, "oronix-usb: -l cannot be combined with -r or device arguments\n");
            return 2;
        }
        return cmd_list(sock_path, mode_verbose, mode_json);
    }

    if (mode_req) {
        if (!pos_dev) {
            fprintf(stderr, "oronix-usb: -r requires <dev>\n");
            print_usage(stderr);
            return 2;
        }
        uint16_t bus = 0, dev = 0;
        if (!parse_bus_dev(pos_dev, &bus, &dev)) {
            fprintf(stderr, "oronix-usb: invalid USB device specification: %s\n", pos_dev);
            return 2;
        }
        return cmd_request_perm(sock_path, bus, dev, false);
    }

    print_usage(stderr);
    return 2;
}
