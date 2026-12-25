"""Bilingual (zh-CN / en) copy, probe metadata, and remediation catalog for oronix-doctor."""

from __future__ import annotations

from collections.abc import Mapping

SUPPORTED_LANGS: tuple[str, ...] = ("zh-CN", "en")
DEFAULT_LANG = "zh-CN"

SUBSYSTEM_NAMES: dict[str, dict[str, str]] = {
    "janux": {"zh-CN": "内核兼容层 (Janux)", "en": "Kernel Compat (Janux)"},
    "gpu": {"zh-CN": "图形加速 (GPU)", "en": "Graphics (GPU)"},
    "display": {"zh-CN": "显示协议 (Wayland/X11)", "en": "Display (Wayland/X11)"},
    "io": {"zh-CN": "音频与输入", "en": "Audio & Input"},
    "portal": {"zh-CN": "桌面门户 (Portal)", "en": "Desktop Portal"},
    "env": {"zh-CN": "字体、缓存与环境", "en": "Fonts, Cache & Env"},
}

PROFILE_NAMES: dict[str, dict[str, str]] = {
    "all": {"zh-CN": "全部体检 (14 项)", "en": "Full Check (14 probes)"},
    "gpu": {"zh-CN": "仅测图形 / GPU", "en": "GPU / Graphics Only"},
    "janux": {"zh-CN": "仅测 Janux 内核", "en": "Janux Kernel Only"},
    "desktop": {"zh-CN": "桌面显示与门户", "en": "Desktop & Portal"},
    "net": {"zh-CN": "网络、缓存与环境", "en": "Network, Cache & Env"},
}

PROBE_TITLES: dict[str, dict[str, str]] = {
    "janux.memfd_dup_ro": {
        "zh-CN": "memfd 只读复本与封存 (Firefox≥155)",
        "en": "memfd RO dup & seals (Firefox≥155)",
    },
    "janux.robust_list": {
        "zh-CN": "robust_list 系统调用",
        "en": "robust_list syscall",
    },
    "janux.pci_proc_net": {
        "zh-CN": "PCI 枚举与 /proc/net/tcp",
        "en": "PCI enum & /proc/net/tcp",
    },
    "janux.execmod": {
        "zh-CN": "文件页 PROT_EXEC (JIT/Box64)",
        "en": "File mmap PROT_EXEC (JIT/Box64)",
    },
    "janux.glibc_identity": {
        "zh-CN": "glibc 系统身份与链接器",
        "en": "glibc OS identity & linker",
    },
    "gpu.device_nodes": {
        "zh-CN": "GPU 与 DMA-BUF 设备节点",
        "en": "GPU & DMA-BUF device nodes",
    },
    "gpu.icd_zink_shim": {
        "zh-CN": "Vulkan ICD / Zink / RELR 垫片",
        "en": "Vulkan ICD / Zink / RELR shim",
    },
    "gpu.vulkan_egl_probe": {
        "zh-CN": "Vulkan / EGL 渲染器实测",
        "en": "Vulkan / EGL renderer probe",
    },
    "wayland.globals_dmabuf": {
        "zh-CN": "Wayland 合成器与 DMA-BUF v3",
        "en": "Wayland compositor & DMA-BUF v3",
    },
    "xwayland.display": {
        "zh-CN": "XWayland 显示握手",
        "en": "XWayland display handshake",
    },
    "audio.pulse_tcp": {
        "zh-CN": "PulseAudio TCP 音频服务",
        "en": "PulseAudio TCP audio server",
    },
    "input.vinput_devices": {
        "zh-CN": "虚拟输入与幽灵手柄检测",
        "en": "Virtual input & ghost gamepad",
    },
    "portal.dbus_chooser": {
        "zh-CN": "D-Bus Portal 与文件/链接桥接",
        "en": "D-Bus Portal & URI/file bridge",
    },
    "env.fonts_nix_sandbox": {
        "zh-CN": "中文字体、Nix 缓存与回环",
        "en": "CJK fonts, Nix cache & loopback",
    },
}

LAB_INFO: dict[str, dict[str, str]] = {
    "vkcube": {
        "title_zh": "vkcube (Wayland) 渲染测试",
        "title_en": "vkcube (Wayland) Render Test",
        "desc_zh": "限时 6 秒拉起原生 Wayland Vulkan 旋转立方体窗口，验证驱动与呈现管线。",
        "desc_en": "Runs a 6s Wayland Vulkan spinning cube window to verify driver and present path.",
    },
    "glmark2": {
        "title_zh": "glmark2-wayland 短基准",
        "title_en": "glmark2-wayland Short Benchmark",
        "desc_zh": "限时 15 秒运行 1280x720 OpenGL/EGL 基准，评估 Zink/软渲吞吐。",
        "desc_en": "Runs a 15s 1280x720 OpenGL/EGL benchmark to check Zink or software throughput.",
    },
    "audio_beep": {
        "title_zh": "PulseAudio 440Hz 试音",
        "title_en": "PulseAudio 440Hz Audio Beep",
        "desc_zh": "播放 0.3 秒 440Hz 纯音，验证 PulseAudio TCP 到安卓音频通路。",
        "desc_en": "Plays a 0.3s 440Hz tone via PulseAudio TCP to verify Android audio output.",
    },
    "zenity_ime": {
        "title_zh": "原生对话框与中文输入法测试",
        "title_en": "Native Dialog & IME Test",
        "desc_zh": "弹出 zenity/kdialog 输入框（限时 30 秒），实测 Wayland 对话框与中文 IME。",
        "desc_en": "Opens a zenity/kdialog input box (30s) to test Wayland dialogs and IME input.",
    },
}

REMEDIATIONS: dict[str, dict[str, str]] = {
    "ok": {
        "zh-CN": "运行正常，无需处理。",
        "en": "Healthy. No action needed.",
    },
    "memfd_fix_upgrade": {
        "zh-CN": "请升级到最新版 Oronix APK（含 memfd 只读封存修复），再重启当前实例。",
        "en": "Upgrade to the latest Oronix APK (includes memfd RO seal fix) and restart the instance.",
    },
    "moz_shm_no_seals_conflict": {
        "zh-CN": "检测到 MOZ_SHM_NO_SEALS=1，请在实例环境变量中移除它，以免触发 Firefox≥155 崩溃。",
        "en": "MOZ_SHM_NO_SEALS=1 is set; remove it from instance env vars to avoid Firefox>=155 crashes.",
    },
    "robust_list_failed": {
        "zh-CN": "Janux robust_list 系统调用不可用，请升级 Oronix APK 并重启实例。",
        "en": "Janux robust_list syscall unavailable; upgrade Oronix APK and restart the instance.",
    },
    "janux_procfs_denied": {
        "zh-CN": "PCI 或 /proc/net/tcp 探测异常，请在 Oronix 中重启实例并检查兼容层版本。",
        "en": "PCI or /proc/net/tcp check failed; restart the instance and verify Oronix version.",
    },
    "janux_execmod_denied": {
        "zh-CN": "文件页可执行权限受限（影响 JIT/Box64），请在 Oronix 设置检查兼容沙盒与 APK 版本。",
        "en": "File PROT_EXEC blocked (impacts JIT/Box64); check sandbox settings and Oronix APK version.",
    },
    "runtime_base_missing": {
        "zh-CN": "当前实例缺少 Oronix 图形底座（/root/.local/state/oronix/runtime），请在实例详情页点右上角「…」→「更新/修复图形底座」，完成后重启实例。",
        "en": "Oronix graphical base (/root/.local/state/oronix/runtime) is missing. Open instance menu (⋯) → Update / Repair Graphical Base, then restart.",
    },
    "musl_rootfs_residue": {
        "zh-CN": "检测到非 glibc/Alpine 残留文件，请重建或修复当前 Nix 实例根文件系统。",
        "en": "Non-glibc/Alpine artifacts detected; repair or recreate this Nix instance.",
    },
    "zinkkopper_relr_crash": {
        "zh-CN": "libzinkkopper.so 加载崩溃（疑似 RELR 兼容问题），请升级 Oronix APK 或在 实例设置 → 图形模式 暂时关闭 Zink。",
        "en": "libzinkkopper.so crashed on load (RELR regression); update Oronix APK or disable Zink in Instance Settings → Graphics.",
    },
    "vk_icd_missing": {
        "zh-CN": "未找到有效 Vulkan ICD 配置，请在 Oronix → 实例设置 → 图形模式 重新选择驱动并重启实例。",
        "en": "No valid Vulkan ICD found; re-select GPU driver in Oronix → Instance Settings → Graphics and restart.",
    },
    "panvk_dri3_mismatch": {
        "zh-CN": "wl-dmabuf 标记与 PANVK_KBASE_DRI3 配置不一致，请重启实例或检查 图形模式 设置。",
        "en": "wl-dmabuf marker mismatches PANVK_KBASE_DRI3; restart the instance or check Graphics settings.",
    },
    "panvk_sync_file_fd_leak": {
        "zh-CN": "当前 PanVK-kbase 在 Linux >= 6.0 存在已知 sync_file FD 泄漏（上游 PR #66 未合并），耗尽 RLIMIT_NOFILE 后会报 ErrorOutOfHostMemory 并卡死。建议宿主机 GPU 切为「系统 Vulkan」、留意 /proc/<pid>/fd，并在含修复版本发布后升级 Guest PanVK。",
        "en": "Known PanVK-kbase sync_file FD leak on Linux >= 6.0 (upstream PR #66 unmerged): exhausts RLIMIT_NOFILE (~2 FDs/frame) causing ErrorOutOfHostMemory/hangs. Set Host GPU mode to System Vulkan, monitor /proc/<pid>/fd, and upgrade Guest PanVK once patched.",
    },
    "gpu_vulkan_egl_failed": {
        "zh-CN": "Vulkan/EGL 初始化失败，请在 Oronix → 实例设置 → 图形模式 切换渲染后端，或进入 日志 → 一键上报。",
        "en": "Vulkan/EGL init failed; switch renderer in Oronix → Instance Settings → Graphics or use Logs → One-tap Report.",
    },
    "wayland_connect_failed": {
        "zh-CN": "无法连接 Wayland 合成器，请返回 Oronix 主页重启当前实例。",
        "en": "Cannot reach Wayland compositor; return to Oronix home and restart this instance.",
    },
    "wayland_dmabuf_mismatch": {
        "zh-CN": "Wayland 未暴露 linux-dmabuf v3，硬解与零拷贝可能降级；请在 Oronix → 实例设置 → 图形模式 检查。",
        "en": "Wayland linux-dmabuf v3 unavailable; hardware acceleration may fall back. Check Instance Settings → Graphics.",
    },
    "xwayland_connect_failed": {
        "zh-CN": "XWayland 握手失败，X11 应用可能无法启动；请在 Oronix 中重启实例并核查日志。",
        "en": "XWayland handshake failed; X11 apps may not launch. Restart the instance and inspect logs.",
    },
    "pulse_connect_failed": {
        "zh-CN": "PulseAudio 服务无响应，请在 Oronix 设置确认音频开关已启用并重启实例。",
        "en": "PulseAudio server unreachable; confirm audio is enabled in Oronix settings and restart.",
    },
    "uinput_fpc_ghost": {
        "zh-CN": "检测到指纹/幽灵手柄输入设备（如 uinput-fpc），可能干扰游戏手柄识别，请在 Oronix 输入设置过滤或等待宿主机修复。",
        "en": "Ghost gamepad device (e.g. uinput-fpc) detected; filter it in Oronix input settings or update Oronix.",
    },
    "portal_dbus_down": {
        "zh-CN": "D-Bus Portal 未就绪，浏览器自动拉起与文件选择器可能失效；请重启实例，或手动复制终端中的体检地址。",
        "en": "D-Bus Portal unavailable (browser launch & file chooser may fail); restart instance or copy the URL manually.",
    },
    "portal_xdg_open_missing": {
        "zh-CN": "未找到 xdg-open 桥接脚本，请升级 Oronix APK 或手动在浏览器打开终端输出的链接。",
        "en": "xdg-open bridge missing; update Oronix APK or open the terminal URL manually.",
    },
    "nix_cache_hijacked": {
        "zh-CN": "Nix 二进制缓存返回异常（疑似校园网认证页或代理劫持），请先完成网络登录或在 Oronix 设置检查代理。",
        "en": "Nix binary cache returned invalid content (captive portal or proxy hijack); log in to Wi-Fi or check proxy settings.",
    },
    "loopback_failed": {
        "zh-CN": "127.0.0.1 回环网络异常，请检查安卓网络/VPN 限制并重启实例。",
        "en": "127.0.0.1 loopback failed; check Android VPN/firewall rules and restart the instance.",
    },
    "probe_timeout": {
        "zh-CN": "探针执行超时，系统可能正高负载或驱动卡死；请稍后重测并在 Oronix → 日志 → 一键上报。",
        "en": "Probe timed out (system busy or driver hung); retry later or submit via Oronix → Logs → One-tap Report.",
    },
}

CLI_STRINGS: dict[str, dict[str, str]] = {
    "title": {"zh-CN": "Oronix 系统体检", "en": "Oronix Doctor"},
    "all_pass": {"zh-CN": "全部体检项通过，未发现异常。", "en": "All checks passed with no issues."},
    "issues_header": {"zh-CN": "需关注项 (FAIL/WARN):", "en": "Issues Found (FAIL/WARN):"},
    "fix_prefix": {"zh-CN": "建议: ", "en": "Fix: "},
    "saved_txt": {"zh-CN": "文本报告: ", "en": "Text report: "},
    "saved_json": {"zh-CN": "桥接 JSON: ", "en": "Bridge JSON: "},
    "webui_ready": {
        "zh-CN": "已启动本地 WebUI 并尝试打开浏览器:",
        "en": "Local WebUI started; opened browser:",
    },
    "fallback_line1": {
        "zh-CN": "未能自动拉起浏览器(Portal异常或已禁用)",
        "en": "Could not auto-open browser (Portal/disabled)",
    },
    "fallback_line2": {
        "zh-CN": "完整结论见上方摘要与 ~/oronix-doctor-latest.txt",
        "en": "Summary above & ~/oronix-doctor-latest.txt",
    },
    "fallback_line3": {
        "zh-CN": "如需图形界面,请手动复制下方链接到浏览器:",
        "en": "For WebUI, manually copy this URL to browser:",
    },
    "report_hint": {
        "zh-CN": "上报故障: Oronix -> 日志 -> 一键上报",
        "en": "Report bug: Oronix -> Logs -> One-tap Report",
    },
    "prompt": {
        "zh-CN": "按 [r] 重跑, [q] 或 Ctrl-C 退出: ",
        "en": "Press [r] to re-run, [q] or Ctrl-C to quit: ",
    },
    "rerunning": {"zh-CN": "正在重新体检...", "en": "Re-running diagnostics..."},
    "busy": {"zh-CN": "已有任务正在运行，请稍候。", "en": "A task is already running; please wait."},
    "bye": {"zh-CN": "已停止本地体检服务。", "en": "Local doctor server stopped."},
}


def normalize_lang(lang: str | None) -> str:
    """Normalize a locale string to one of SUPPORTED_LANGS."""
    if not lang:
        return DEFAULT_LANG
    low = lang.strip().lower().replace("_", "-")
    if low.startswith("zh"):
        return "zh-CN"
    if low.startswith("en"):
        return "en"
    return DEFAULT_LANG


def detect_lang(env: Mapping[str, str] | None = None) -> str:
    """Detect preferred language from POSIX locale environment variables."""
    if env is None:
        import os

        env = os.environ
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = (env.get(key) or "").strip()
        if not val or val.upper() in ("C", "POSIX", "C.UTF-8", "C.UTF8"):
            continue
        low = val.lower()
        if low.startswith("zh"):
            return "zh-CN"
        if low.startswith("en"):
            return "en"
    return DEFAULT_LANG


def get_probe_title(probe_id: str, lang: str = DEFAULT_LANG) -> str:
    lang = normalize_lang(lang)
    entry = PROBE_TITLES.get(probe_id)
    if entry:
        return entry.get(lang) or entry["en"]
    return probe_id


def get_subsystem_name(subsystem: str, lang: str = DEFAULT_LANG) -> str:
    lang = normalize_lang(lang)
    entry = SUBSYSTEM_NAMES.get(subsystem)
    if entry:
        return entry.get(lang) or entry["en"]
    return subsystem


def get_remediation(remediation_id: str, lang: str = DEFAULT_LANG) -> str:
    lang = normalize_lang(lang)
    entry = REMEDIATIONS.get(remediation_id)
    if entry:
        return entry.get(lang) or entry["en"]
    return ""


def t_cli(key: str, lang: str = DEFAULT_LANG) -> str:
    lang = normalize_lang(lang)
    entry = CLI_STRINGS.get(key)
    if entry:
        return entry.get(lang) or entry["en"]
    return key
