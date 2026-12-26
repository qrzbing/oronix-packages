/*
 * Comprehensive host unit tests for cli/oronix-usb using a live AF_UNIX
 * SOCK_SEQPACKET mock server with SCM_RIGHTS FD passing.
 */
#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#include "jx_vusb_proto.h"

static int g_passed = 0;

static void check(bool cond, const char *msg) {
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", msg);
        exit(1);
    }
    g_passed++;
}

struct mock_server {
    int listen_fd;
    volatile int stop;
    char mock_file_path[256];
    pthread_mutex_t mu;
    int req_perm_count;
    int open_count;
    uint16_t last_req_bus;
    uint16_t last_req_dev;
};

static int send_resp(
        int cfd,
        int32_t err,
        uint16_t flags,
        const char *payload,
        int fd_to_send) {
    size_t plen = payload ? strlen(payload) : 0U;
    size_t total = sizeof(struct vusb_ctl_resp) + plen;
    uint8_t *buf = (uint8_t *)malloc(total);
    if (!buf) return -1;

    struct vusb_ctl_resp resp;
    memset(&resp, 0, sizeof(resp));
    resp.magic = VUSB_CTL_MAGIC;
    resp.version = VUSB_PROTO_VER;
    resp.flags = flags;
    resp.err = err;
    resp.payload_len = (uint32_t)plen;

    memcpy(buf, &resp, sizeof(resp));
    if (plen > 0U) {
        memcpy(buf + sizeof(resp), payload, plen);
    }

    struct iovec iov;
    iov.iov_base = buf;
    iov.iov_len = total;

    struct msghdr msg;
    memset(&msg, 0, sizeof(msg));
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;

    union {
        char buf[CMSG_SPACE(sizeof(int))];
        struct cmsghdr align;
    } cmsg_u;
    memset(&cmsg_u, 0, sizeof(cmsg_u));

    if (fd_to_send >= 0) {
        msg.msg_control = cmsg_u.buf;
        msg.msg_controllen = CMSG_SPACE(sizeof(int));
        struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
        cmsg->cmsg_level = SOL_SOCKET;
        cmsg->cmsg_type = SCM_RIGHTS;
        cmsg->cmsg_len = CMSG_LEN(sizeof(int));
        memcpy(CMSG_DATA(cmsg), &fd_to_send, sizeof(int));
    }

    ssize_t sent = sendmsg(cfd, &msg, MSG_NOSIGNAL);
    free(buf);
    return sent == (ssize_t)total ? 0 : -1;
}

static void *mock_server_thread(void *arg) {
    struct mock_server *srv = (struct mock_server *)arg;
    while (!srv->stop) {
        int cfd = accept(srv->listen_fd, NULL, NULL);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }

        struct vusb_ctl_req req;
        ssize_t n = recv(cfd, &req, sizeof(req), 0);
        if (n != (ssize_t)sizeof(req) ||
            req.magic != VUSB_CTL_MAGIC ||
            req.version != VUSB_PROTO_VER) {
            send_resp(cfd, -EINVAL, 0, "bad request", -1);
            close(cfd);
            continue;
        }

        if (req.op == VUSB_OP_LIST) {
            const char *list_payload =
                "/dev/bus/usb/001/002\t1a86:7523\t1\tff\tQinHeng \"CH340\" \\USB-Serial\n"
                "/dev/bus/usb/002/005\t0483:df11\t0\tfe\tSTMicroelectronics DFU Bootloader\n";
            send_resp(cfd, 0, 0, list_payload, -1);
        } else if (req.op == VUSB_OP_STATUS) {
            const char *st =
                "connected=true\npolicy=ask\nusb_host=true\nattached=2\n";
            send_resp(cfd, 0, 0, st, -1);
        } else if (req.op == VUSB_OP_REQ_PERM) {
            pthread_mutex_lock(&srv->mu);
            srv->req_perm_count++;
            srv->last_req_bus = req.bus;
            srv->last_req_dev = req.dev;
            pthread_mutex_unlock(&srv->mu);

            if (req.bus == 1 && req.dev == 2) {
                send_resp(cfd, 0, 0, "granted /dev/bus/usb/001/002\n", -1);
            } else if (req.bus == 1 && req.dev == 3) {
                send_resp(cfd, -EACCES, 0, "user denied", -1);
            } else {
                send_resp(cfd, -ENODEV, 0, "device missing", -1);
            }
        } else if (req.op == VUSB_OP_OPEN) {
            pthread_mutex_lock(&srv->mu);
            srv->open_count++;
            pthread_mutex_unlock(&srv->mu);

            if (req.bus == 1 && req.dev == 2) {
                int mfd = open(srv->mock_file_path, O_RDWR | O_CREAT | O_TRUNC, 0600);
                if (mfd >= 0) {
                    const char *seed = "ORONIX_USB_MOCK_DATA";
                    ssize_t w = write(mfd, seed, strlen(seed));
                    (void)w;
                    lseek(mfd, 0, SEEK_SET);
                    send_resp(cfd, 0, VUSB_RESP_F_HAS_FD, NULL, mfd);
                    close(mfd);
                } else {
                    send_resp(cfd, -EIO, 0, "mock open failed", -1);
                }
            } else if (req.bus == 1 && req.dev == 3) {
                send_resp(cfd, -EACCES, 0, "permission required", -1);
            } else if (req.bus == 1 && req.dev == 4) {
                send_resp(cfd, -EMFILE, 0, "too many open", -1);
            } else if (req.bus == 1 && req.dev == 5) {
                send_resp(cfd, -EPERM, 0, "security error", -1);
            } else {
                send_resp(cfd, -ENODEV, 0, "not attached", -1);
            }
        } else {
            send_resp(cfd, -EINVAL, 0, "unknown op", -1);
        }

        close(cfd);
    }
    return NULL;
}

struct proc_result {
    int exit_code;
    char out[8192];
    char err[4096];
};

static void read_all_fd(int fd, char *buf, size_t cap) {
    size_t pos = 0;
    while (pos + 1U < cap) {
        ssize_t n = read(fd, buf + pos, cap - 1U - pos);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) break;
        pos += (size_t)n;
    }
    buf[pos] = '\0';
}

static struct proc_result run_cli(char *const argv[], const char *env_sock) {
    struct proc_result r;
    memset(&r, 0, sizeof(r));
    r.exit_code = -1;

    int out_pipe[2], err_pipe[2];
    check(pipe(out_pipe) == 0, "pipe stdout");
    check(pipe(err_pipe) == 0, "pipe stderr");

    pid_t pid = fork();
    check(pid >= 0, "fork");
    if (pid == 0) {
        close(out_pipe[0]);
        close(err_pipe[0]);
        dup2(out_pipe[1], STDOUT_FILENO);
        dup2(err_pipe[1], STDERR_FILENO);
        close(out_pipe[1]);
        close(err_pipe[1]);
        if (env_sock != NULL) {
            setenv("ORONIX_USB_SOCK", env_sock, 1);
        } else {
            unsetenv("ORONIX_USB_SOCK");
        }
        execv("./oronix-usb", argv);
        _exit(127);
    }

    close(out_pipe[1]);
    close(err_pipe[1]);
    read_all_fd(out_pipe[0], r.out, sizeof(r.out));
    read_all_fd(err_pipe[0], r.err, sizeof(r.err));
    close(out_pipe[0]);
    close(err_pipe[0]);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    if (WIFEXITED(status)) {
        r.exit_code = WEXITSTATUS(status);
    }
    return r;
}

int main(void) {
    char tmp_dir[] = "/tmp/oronix-usb-test-XXXXXX";
    check(mkdtemp(tmp_dir) != NULL, "mkdtemp");

    char sock_path[256];
    snprintf(sock_path, sizeof(sock_path), "%s/usb.sock", tmp_dir);

    struct mock_server srv;
    memset(&srv, 0, sizeof(srv));
    pthread_mutex_init(&srv.mu, NULL);
    snprintf(srv.mock_file_path, sizeof(srv.mock_file_path), "%s/mock_usb_dev.bin", tmp_dir);

    srv.listen_fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    check(srv.listen_fd >= 0, "create mock SOCK_SEQPACKET");

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    size_t slen = strlen(sock_path);
    check(slen < sizeof(addr.sun_path), "sock_path fits in sun_path");
    memcpy(addr.sun_path, sock_path, slen + 1U);
    check(bind(srv.listen_fd, (struct sockaddr *)&addr, sizeof(addr)) == 0, "bind mock socket");
    check(listen(srv.listen_fd, 16) == 0, "listen mock socket");

    pthread_t th;
    check(pthread_create(&th, NULL, mock_server_thread, &srv) == 0, "start mock server thread");

    /* 1. -l lists attached device paths */
    {
        char *argv[] = { "oronix-usb", "--sock", sock_path, "-l", NULL };
        struct proc_result r = run_cli(argv, NULL);
        check(r.exit_code == 0, "-l exits 0");
        check(strcmp(r.out, "/dev/bus/usb/001/002\n/dev/bus/usb/002/005\n") == 0,
            "-l outputs exact device paths");
    }

    /* 2. -l -v verbose table + ORONIX_USB_SOCK env override */
    {
        char *argv[] = { "oronix-usb", "-lv", NULL };
        struct proc_result r = run_cli(argv, sock_path);
        check(r.exit_code == 0, "-lv with ORONIX_USB_SOCK exits 0");
        check(strstr(r.out, "DEVICE") != NULL && strstr(r.out, "VID:PID") != NULL,
            "-lv prints table header");
        check(strstr(r.out, "1a86:7523") != NULL && strstr(r.out, "yes") != NULL,
            "-lv prints authorized device row");
        check(strstr(r.out, "0483:df11") != NULL && strstr(r.out, "no") != NULL,
            "-lv prints unauthorized device row");
    }

    /* 3. -l --json with quote/backslash escaping */
    {
        char *argv[] = { "oronix-usb", "--sock", sock_path, "-l", "--json", NULL };
        struct proc_result r = run_cli(argv, NULL);
        check(r.exit_code == 0, "-l --json exits 0");
        check(strstr(r.out, "\"device\":\"/dev/bus/usb/001/002\"") != NULL, "json device path");
        check(strstr(r.out, "\"authorized\":true") != NULL, "json authorized true");
        check(strstr(r.out, "\"authorized\":false") != NULL, "json authorized false");
        check(strstr(r.out, "\\\"CH340\\\" \\\\USB-Serial") != NULL,
            "json properly escapes quotes and backslashes");
    }

    /* 4. --status */
    {
        char *argv[] = { "oronix-usb", "--sock", sock_path, "--status", NULL };
        struct proc_result r = run_cli(argv, NULL);
        check(r.exit_code == 0, "--status exits 0");
        check(strstr(r.out, "connected=true") != NULL && strstr(r.out, "policy=ask") != NULL,
            "--status prints payload");
    }

    /* 5. -r granted (/dev/bus/usb/BBB/DDD and BBB:DDD shorthand) */
    {
        char *argv1[] = { "oronix-usb", "--sock", sock_path, "-r", "/dev/bus/usb/001/002", NULL };
        struct proc_result r1 = run_cli(argv1, NULL);
        check(r1.exit_code == 0, "-r full path exits 0");
        check(strstr(r1.out, "granted /dev/bus/usb/001/002") != NULL, "-r full path stdout");

        char *argv2[] = { "oronix-usb", "--sock", sock_path, "-r", "1:2", NULL };
        struct proc_result r2 = run_cli(argv2, NULL);
        check(r2.exit_code == 0, "-r BBB:DDD shorthand exits 0");
    }

    /* 6. -r denied (-EACCES) and missing (-ENODEV) */
    {
        char *argv_deny[] = { "oronix-usb", "--sock", sock_path, "-r", "/dev/bus/usb/001/003", NULL };
        struct proc_result rd = run_cli(argv_deny, NULL);
        check(rd.exit_code != 0, "-r denied exits non-zero");
        check(strstr(rd.err, "user denied") != NULL, "-r denied prints reason");

        char *argv_miss[] = { "oronix-usb", "--sock", sock_path, "-r", "9:9", NULL };
        struct proc_result rm = run_cli(argv_miss, NULL);
        check(rm.exit_code != 0, "-r missing exits non-zero");
    }

    /* 7. -e receives open readable/writable FD via SCM_RIGHTS, clears FD_CLOEXEC,
          sets ORONIX_USB_FD=<fd>, and passes args + <fd> as last argv! */
    {
        const char *script =
            "arg1=\"$1\"; arg2=\"$2\"; fd=\"$3\"; "
            "[ \"$fd\" = \"$ORONIX_USB_FD\" ] || exit 41; "
            "data=\"$(cat <&\"$fd\")\"; "
            "printf '|CHILD_WROTE_OK' >&\"$fd\"; "
            "printf 'A1=%s A2=%s FD=%s DATA=%s\\n' \"$arg1\" \"$arg2\" \"$fd\" \"$data\"";
        char *argv[] = {
            "oronix-usb", "--sock", sock_path,
            "-e", "/bin/sh", "-c", (char *)script, "test-child", "--flag", "val",
            "/dev/bus/usb/001/002", NULL
        };
        struct proc_result r = run_cli(argv, NULL);
        check(r.exit_code == 0, "-e child process exits 0");
        check(strstr(r.out, "A1=--flag A2=val") != NULL, "-e preserves intermediate child args");
        check(strstr(r.out, "DATA=ORONIX_USB_MOCK_DATA") != NULL,
            "-e child read real data from inherited SCM_RIGHTS fd");

        /* Verify child's write went back to the underlying kernel file object! */
        int verify_fd = open(srv.mock_file_path, O_RDONLY);
        check(verify_fd >= 0, "reopen mock file to verify child write");
        char fbuf[128];
        read_all_fd(verify_fd, fbuf, sizeof(fbuf));
        close(verify_fd);
        check(strcmp(fbuf, "ORONIX_USB_MOCK_DATA|CHILD_WROTE_OK") == 0,
            "-e child wrote back through inherited rw fd");
    }

    /* 8. Combined -r -e invokes REQ_PERM then OPEN */
    {
        pthread_mutex_lock(&srv.mu);
        int prev_perm = srv.req_perm_count;
        int prev_open = srv.open_count;
        pthread_mutex_unlock(&srv.mu);

        char *argv[] = {
            "oronix-usb", "--sock", sock_path, "-r",
            "-e", "/bin/sh", "-c", "test -n \"$ORONIX_USB_FD\" && test \"$1\" = \"$ORONIX_USB_FD\"",
            "sh", "001:002", NULL
        };
        struct proc_result r = run_cli(argv, NULL);
        check(r.exit_code == 0, "-r -e combined succeeds");

        pthread_mutex_lock(&srv.mu);
        int new_perm = srv.req_perm_count;
        int new_open = srv.open_count;
        pthread_mutex_unlock(&srv.mu);
        check(new_perm == prev_perm + 1 && new_open == prev_open + 1,
            "-r -e performs REQ_PERM followed by OPEN");
    }

    /* 9. Error code propagation on -e open (-EACCES, -EMFILE, -EPERM, -ENODEV) */
    {
        const char *err_devs[] = {
            "/dev/bus/usb/001/003",
            "/dev/bus/usb/001/004",
            "/dev/bus/usb/001/005",
            "/dev/bus/usb/009/009"
        };
        for (size_t i = 0; i < sizeof(err_devs) / sizeof(err_devs[0]); i++) {
            char *argv[] = {
                "oronix-usb", "--sock", sock_path, "-e", "/bin/true", (char *)err_devs[i], NULL
            };
            struct proc_result r = run_cli(argv, NULL);
            check(r.exit_code != 0, "-e propagates open error exit code");
            check(strstr(r.err, "open failed") != NULL, "-e prints open failed error");
        }
    }

    /* 10. Invalid device paths rejected without hitting server */
    {
        const char *bad_devs[] = {
            "/dev/bus/usb/000/001",
            "/dev/bus/usb/128/001",
            "/dev/bus/usb/001/128",
            "/dev/bus/usb/01/02",
            "/dev/bus/usb/001/002/extra",
            "../etc/passwd",
            "0:1",
            "1:0",
            "128:1",
            "abc:def",
            "1:2:3"
        };
        for (size_t i = 0; i < sizeof(bad_devs) / sizeof(bad_devs[0]); i++) {
            char *argv[] = { "oronix-usb", "--sock", sock_path, "-r", (char *)bad_devs[i], NULL };
            struct proc_result r = run_cli(argv, NULL);
            check(r.exit_code == 2, "invalid device spec returns exit 2");
            check(strstr(r.err, "invalid USB device") != NULL, "invalid device prints error");
        }
    }

    /* 11. Missing socket fails cleanly */
    {
        char *argv[] = { "oronix-usb", "--sock", "/tmp/nonexistent-oronix-usb.sock", "-l", NULL };
        struct proc_result r = run_cli(argv, NULL);
        check(r.exit_code != 0, "missing socket returns non-zero");
        check(strstr(r.err, "cannot connect") != NULL, "missing socket prints connect error");
    }

    /* Clean shutdown */
    srv.stop = 1;
    shutdown(srv.listen_fd, SHUT_RDWR);
    close(srv.listen_fd);
    pthread_join(th, NULL);
    pthread_mutex_destroy(&srv.mu);
    unlink(sock_path);
    unlink(srv.mock_file_path);
    rmdir(tmp_dir);

    printf("test_oronix_usb PASSED (%d assertions)\n", g_passed);
    return 0;
}
