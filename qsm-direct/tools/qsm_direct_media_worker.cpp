// SPDX-License-Identifier: GPL-3.0-or-later
//
// One VM-scoped direct QEMU Display1 -> WebRTC media worker.
//
// This executable has deliberately no TCP listener, HTTP parser, PVE
// credential, compatibility code, or desktop session dependency.  The PVE
// terminal broker has already checked VM.Console and starts it with three
// owner-private Unix sockets owned by the browser WebRTC bridge:
//
//   Display1 -> BGRA -> FFmpeg H.264/HEVC -> browser-video.sock
//   Display1 -> float PCM -> libopus -> browser-audio.sock
//   browser-input.sock -> bounded Display1 input calls
//
// The socket record format is shared with qsm_browser_bridge.py.  It
// keeps the selected video elementary stream and Opus encoded end to end;
// aiortc only packetizes them as
// SRTP.  The worker is intentionally usable with NVENC, QSV, VA-API, or a
// software encoder selected by the node policy.

#include "core/pixel_format.hpp"
#include "core/resize_coalescer.hpp"
#include "core/video_budget.hpp"
#include "core/cropped_video_rate.hpp"
#include "core/video_envelope.hpp"
#include "core/capture_frame_queue.hpp"
#include "core/console_input_device.hpp"
#include "core/parameter_sets.hpp"
#include "core/v4l2_encoder.hpp"
#include "core/lossless_ui.hpp"
#include "core/ui_info_result.hpp"
#include "interfaces/media_adapter.hpp"
#include "pipeline/desktop_session.hpp"
#include "qemu/qemu_dbus_display.hpp"
#ifdef QMDP_HAS_WLROOTS
#include "wlroots/wlroots_display.hpp"
#endif

#include <opus/opus.h>

#if defined(QMDP_HAS_LIBAVCODEC)
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/error.h>
#include <libavutil/hwcontext.h>
#include <libavutil/imgutils.h>
#include <libavutil/opt.h>
#include <libswscale/swscale.h>
}
#endif

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <csignal>
#include <condition_variable>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <functional>
#include <fcntl.h>
#include <dirent.h>
#include <grp.h>
#include <linux/openat2.h>
#include <pwd.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <iostream>
#include <limits>
#include <mutex>
#include <memory>
#include <map>
#include <deque>
#include <optional>
#include <poll.h>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <thread>
#include <unordered_set>
#include <unistd.h>
#include <utility>
#include <vector>

namespace {

using namespace std::chrono_literals;

constexpr std::uint32_t packet_magic = 0x51534d50U; // QSMP
constexpr std::uint32_t packet_first = 0x00000001U;
constexpr std::uint32_t packet_end = 0x00000002U;
constexpr std::uint32_t packet_idr = 0x00000004U;
constexpr std::uint32_t packet_audio = 0x00000008U;
constexpr std::uint32_t packet_config = 0x00000010U;
// A Display1 cursor is state, not video. It travels on the existing private
// video socket but bypasses H.264 and video presentation latency.
constexpr std::uint32_t packet_cursor = 0x00000020U;
// A network-order u64 media timestamp precedes a timed video access unit.
constexpr std::uint32_t packet_video_time = 0x00000040U;
constexpr std::uint32_t packet_ui = 0x00000080U;
constexpr std::uint32_t packet_capture_time = 0x00000100U;
constexpr std::uint32_t packet_region = 0x00000200U;
constexpr std::uint32_t packet_refresh = 0x00000400U;
// The display's error reply to a browser size request (qmdp::UiInfoError),
// one bounded record that the bridge relays to the browser consoles.
constexpr std::uint32_t packet_ui_info = 0x00000800U;
// Whether the guest's picture is entirely black (output off, DPMS), from the
// source frames: the browser consoles show their sleep hint from it and never
// read the decoded picture back.  Sent when it changes; the bridge keeps it.
constexpr std::uint32_t packet_display = 0x00001000U;
constexpr std::uint8_t display_state_version = 1U;
constexpr std::uint8_t display_state_dark = 0x01U;
constexpr std::uint32_t input_magic = 0x51534d49U; // QSMI
constexpr std::uint8_t input_version = 1U;
constexpr std::uint8_t input_mouse_position = 1U;
constexpr std::uint8_t input_mouse_button = 2U;
constexpr std::uint8_t input_keyboard = 3U;
constexpr std::uint8_t input_scroll = 4U;
constexpr std::uint8_t input_resize = 5U;
// Private server-to-worker recovery request. It is emitted only after an
// authenticated WebRTC peer sends RTCP PLI, never from browser JSON input.
constexpr std::uint8_t input_keyframe_request = 6U;
constexpr std::uint8_t input_video_bitrate = 7U;
constexpr std::uint8_t input_video_refresh = 15U;
constexpr std::uint8_t input_key_tap = 8U;
constexpr std::uint8_t input_mouse_action = 9U;
constexpr std::uint8_t input_lossless_ui = 10U;
constexpr std::uint8_t input_ui_copy = 16U;
constexpr std::uint8_t input_ui_capacity = 17U;
constexpr std::uint8_t input_ui_budget = 11U;
constexpr std::uint8_t input_video_regions = 12U;
constexpr std::uint8_t input_desktop_hint = 13U;
constexpr std::uint8_t input_video_backpressure = 14U;
constexpr std::size_t packet_header_size = 20U;
constexpr std::size_t input_header_size = 8U;
constexpr std::size_t max_fragment_bytes = 256U * 1024U;
constexpr std::size_t max_access_unit_bytes = 4U * 1024U * 1024U;
// A large H.264 IDR is emitted as several private SOCK_SEQPACKET records.
// Keep enough headroom for one complete current access unit while the Python
// bridge is handing a preceding packet to asyncio.  This is strictly a
// node-local buffer; it is not a browser/WebRTC playout queue.  The PVE 9
// default wmem/rmem maximum is 4 MiB, so Linux applies this 2 MiB request
// without privileged sysctl changes.
constexpr int media_socket_buffer_bytes = 2 * 1024 * 1024;
// A HiDPI guest's pointer images exceed 64 pixels (VM 104's macOS arrow is
// 56x80); 128 is also the largest image a browser takes for a CSS cursor.
constexpr std::uint16_t max_cursor_edge = 128U;
constexpr std::size_t cursor_wire_header_size = 34U;
constexpr std::uint8_t cursor_wire_version = 1U;
constexpr std::uint8_t cursor_visible = 0x01U;
constexpr std::uint8_t cursor_has_shape = 0x02U;
constexpr std::uint32_t opus_sample_rate = 48'000U;
constexpr std::uint16_t opus_channels = 2U;
constexpr std::uint16_t opus_samples_per_frame = 960U; // 20 ms

// RFC 1982-style comparison for the browser's wrapping u32 pointer serial.
// Half the serial space is intentionally not considered newer, so one
// malformed/delayed packet can never turn a current pointer stream backwards.
bool pointer_sequence_is_newer(std::uint32_t candidate, std::uint32_t previous) noexcept {
    return candidate != previous && static_cast<std::uint32_t>(candidate - previous) < 0x8000'0000U;
}

// QEMU is permitted to announce the same cursor shape repeatedly.  Its D-Bus
// Display1 implementation creates a fresh backing object for every
// CursorDefine, so pointer identity is not a shape generation.  Treating that
// allocation as a new browser cursor sends another BGRA image over the ordered
// WebRTC control channel and can starve the much smaller MouseSet updates.
// Compare the actual, bounded Display1 value instead.
bool same_cursor_shape(const std::shared_ptr<const qmdp::CursorShape> &left,
                       const std::shared_ptr<const qmdp::CursorShape> &right) noexcept {
    if (left == right) {
        return true;
    }
    if (!left || !right || left->width != right->width || left->height != right->height ||
        left->hotspot_x != right->hotspot_x || left->hotspot_y != right->hotspot_y ||
        left->argb.size() != right->argb.size()) {
        return false;
    }
    return std::equal(left->argb.begin(), left->argb.end(), right->argb.begin());
}

class WorkerError final : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

struct Size {
    std::uint32_t width {};
    std::uint32_t height {};
};

struct Options {
    std::string dbus_address;
    std::string dbus_destination {"org.qemu"};
    int dbus_fd = -1;
    int clipboard_fd = -1;
    // Optional SOCK_SEQPACKET to the terminal carrying 48 kHz stereo s16le
    // PCM records: kind 1 = desktop sound to encode (LXC console), kind 2 =
    // the browser's microphone for the guest (VM console).
    int pcm_fd = -1;
    // Alternative capture source: a headless wlroots compositor (sway) that
    // hosts an LXC container's desktop session. Exactly one source is given.
    // The compositor directory is resolved *inside* the container's root
    // (openat2 RESOLVE_IN_ROOT), so container-controlled symlinks can never
    // redirect this host-root worker to a host socket.
    std::string wlroots_root;     // e.g. /proc/<ct-init-pid>/root
    std::string wlroots_dir;      // relative, e.g. run/user/1000/qsm-outer
    std::string wlroots_display;  // optional socket name, e.g. wayland-1
    // Drop to this unprivileged account once every socket is connected.
    std::string drop_privileges;
    std::string video_socket;
    std::string audio_socket;
    std::string input_socket;
    std::string codec {"h264"};
    std::string encoder {"libx264"};
    // The terminal supplies this only for its automatic policy. A requested
    // hardware-only encoder must fail visibly instead of silently consuming
    // CPU, while an automatically selected accelerator must not leave every
    // attached browser with a permanently black shared transport after a
    // driver reset or a rejected live Display1 mode change.
    std::optional<std::string> fallback_encoder;
    std::optional<std::string> vaapi_device;
    std::string capture_render_node;
    std::uint32_t fps {60U};
    std::uint32_t video_bitrate_kbps {8000U};
    std::optional<Size> initial_size;
    // Standard VGA exposes Display1 scanout but QEMU deliberately does not
    // implement Console.SetUIInfo for it. CPU Display1 must keep streaming
    // that fixed scanout rather than treating a resize hint as a media error.
    bool allow_unsupported_ui_info {false};
    // The display drives a physical screen (a qdev-host display with --kms):
    // its mode is the screen's, so the console never asks for a size and the
    // browser scales the picture.
    bool fixed_display {false};
    // --display-audio off: the console's sound arrives on --pcm-fd (the
    // terminal relays a guest sound channel), not from Display1's audio.
    bool display_audio {true};
    // The console's own keyboard and clickpad (uinput, created by the
    // terminal): input goes to them instead of the display's Keyboard/Mouse.
    int console_keyboard_fd = -1;
    int console_trackpad_fd = -1;
};

[[noreturn]] void usage(int status) {
    auto &stream = status == EXIT_SUCCESS ? std::cout : std::cerr;
    stream
        << "usage: qsm-direct-media-worker (--dbus-address ADDRESS | --dbus-fd N | "
           "--wlroots-root DIR --wlroots-dir RELDIR) "
           "--video-socket unix:PATH --audio-socket unix:PATH "
           "--input-socket unix:PATH [options]\n\n"
        << "  --codec h264|hevc           browser-negotiated video codec (default: h264)\n"
        << "  --dbus-destination NAME     Display1 bus name (default: org.qemu)\n"
        << "  --encoder NAME              FFmpeg encoder matching --codec (default: libx264)\n"
        << "  --fallback-encoder libx264  recover an automatic hardware encoder at runtime\n"
        << "  --vaapi-device /dev/dri/renderD<N>  VA-API node for *_vaapi\n"
        << "  --capture-render-node /dev/dri/renderD<N>  QEMU display GPU for DMA-BUF import\n"
        << "  --video-bitrate-kbps N      video ceiling, 500..100000 kbit/s (default: 8000)\n"
        << "  --fps N                     10..240 (default: 60)\n"
        << "  --initial-size WIDTHxHEIGHT request initial guest scanout\n"
        << "  --allow-unsupported-ui-info retain a fixed scanout when its adapter"
           " does not implement SetUIInfo\n"
        << "  --fixed-display             the display drives a physical screen: never ask it for a size\n"
        << "  --console-keyboard-fd N     inherited uinput keyboard of the console (QEMU key numbers to it)\n"
        << "  --console-trackpad-fd N     inherited uinput clickpad of the console (pointer, clicks, wheel)\n"
        << "  --wlroots-display NAME      compositor socket name (default: lowest wayland-N)\n"
        << "  --drop-privileges USER      switch to USER after all sockets are connected\n"
        << "  --pcm-fd N                  inherited PCM socket: desktop sound in, microphone out\n"
        << "  --display-audio on|off      encode the display's own sound (default: on); off when the\n"
           "                              console's sound comes on --pcm-fd from a guest sound channel\n";
    std::exit(status);
}

template <typename Integer>
Integer parse_integer(std::string_view value, std::string_view name) {
    Integer parsed {};
    const auto result = std::from_chars(value.data(), value.data() + value.size(), parsed);
    if (result.ec != std::errc {} || result.ptr != value.data() + value.size()) {
        throw WorkerError("invalid " + std::string(name));
    }
    return parsed;
}

Size parse_size(std::string_view value) {
    const auto separator = value.find_first_of("xX");
    if (separator == std::string_view::npos) {
        throw WorkerError("invalid display size");
    }
    const auto width = parse_integer<std::uint32_t>(value.substr(0U, separator), "display width");
    const auto height = parse_integer<std::uint32_t>(value.substr(separator + 1U), "display height");
    if (width < 64U || height < 64U || width > 16'384U || height > 16'384U) {
        throw WorkerError("display size is outside 64..16384 pixels");
    }
    return {.width = width, .height = height};
}

std::string socket_path(std::string_view value, std::string_view name) {
    constexpr std::string_view prefix {"unix:"};
    if (!value.starts_with(prefix) || value.size() == prefix.size()) {
        throw WorkerError(std::string(name) + " must be a unix: socket path");
    }
    const std::string path(value.substr(prefix.size()));
    if (path.front() != '/' || path.find('\0') != std::string::npos || path.size() >= 104U) {
        throw WorkerError(std::string(name) + " is invalid");
    }
    return path;
}

Options parse_options(int argc, char **argv) {
    Options options;
    auto next = [&](int &index, std::string_view name) -> std::string_view {
        if (index + 1 >= argc) {
            throw WorkerError(std::string(name) + " requires a value");
        }
        return argv[++index];
    };
    for (int index = 1; index < argc; ++index) {
        const std::string_view argument(argv[index]);
        if (argument == "--dbus-address") {
            options.dbus_address = next(index, argument);
        } else if (argument == "--dbus-destination") {
            options.dbus_destination = next(index, argument);
            if (options.dbus_destination.empty() || options.dbus_destination.size() > 255U) {
                throw WorkerError("invalid Display1 D-Bus destination");
            }
        } else if (argument == "--pcm-fd") {
            const std::string value(next(index, argument));
            if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos ||
                value.size() > 6 || std::stoi(value) < 3) {
                throw WorkerError("--pcm-fd requires an inherited descriptor number >= 3");
            }
            options.pcm_fd = std::stoi(value);
        } else if (argument == "--clipboard-fd") {
            // QSF guest-agent line stream to the terminal (on either D-Bus transport):
            // bridges QEMU's D-Bus clipboard to the browser.
            const std::string value(next(index, argument));
            if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos ||
                value.size() > 6 || std::stoi(value) < 3) {
                throw WorkerError("--clipboard-fd requires an inherited descriptor number >= 3");
            }
            options.clipboard_fd = std::stoi(value);
        } else if (argument == "--dbus-fd") {
            // An inherited peer-to-peer D-Bus connection to QEMU's display,
            // attached by qemu-server (QMP add_client) for this console.
            const std::string value(next(index, argument));
            if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos ||
                value.size() > 6 || std::stoi(value) < 3) {
                throw WorkerError("--dbus-fd requires an inherited descriptor number >= 3");
            }
            options.dbus_fd = std::stoi(value);
        } else if (argument == "--console-keyboard-fd" || argument == "--console-trackpad-fd") {
            const std::string value(next(index, argument));
            if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos ||
                value.size() > 6 || std::stoi(value) < 3) {
                throw WorkerError(std::string(argument) + " requires an inherited descriptor number >= 3");
            }
            (argument == "--console-keyboard-fd" ? options.console_keyboard_fd
                                                 : options.console_trackpad_fd) = std::stoi(value);
        } else if (argument == "--display-audio") {
            const std::string_view value = next(index, argument);
            if (value != "on" && value != "off") {
                throw WorkerError("--display-audio must be on or off");
            }
            options.display_audio = value == "on";
        } else if (argument == "--fixed-display") {
            options.fixed_display = true;
        } else if (argument == "--wlroots-root") {
            options.wlroots_root = next(index, argument);
            if (options.wlroots_root.empty() || options.wlroots_root.front() != '/') {
                throw WorkerError("--wlroots-root requires an absolute path");
            }
        } else if (argument == "--wlroots-dir") {
            options.wlroots_dir = next(index, argument);
            if (options.wlroots_dir.empty() || options.wlroots_dir.front() == '/') {
                throw WorkerError("--wlroots-dir must be relative to --wlroots-root");
            }
        } else if (argument == "--wlroots-display") {
            options.wlroots_display = next(index, argument);
        } else if (argument == "--drop-privileges") {
            options.drop_privileges = next(index, argument);
        } else if (argument == "--video-socket") {
            options.video_socket = socket_path(next(index, argument), argument);
        } else if (argument == "--audio-socket") {
            options.audio_socket = socket_path(next(index, argument), argument);
        } else if (argument == "--input-socket") {
            options.input_socket = socket_path(next(index, argument), argument);
        } else if (argument == "--codec") {
            options.codec = next(index, argument);
        } else if (argument == "--encoder") {
            options.encoder = next(index, argument);
        } else if (argument == "--fallback-encoder") {
            options.fallback_encoder = std::string(next(index, argument));
        } else if (argument == "--vaapi-device") {
            options.vaapi_device = std::string(next(index, argument));
        } else if (argument == "--capture-render-node") {
            options.capture_render_node = next(index, argument);
            constexpr std::string_view prefix = "/dev/dri/renderD";
            const std::string_view node(options.capture_render_node);
            if (!node.starts_with(prefix) || node.size() <= prefix.size() ||
                node.size() > prefix.size() + 4U ||
                node.substr(prefix.size()).find_first_not_of("0123456789") != std::string_view::npos) {
                throw WorkerError("--capture-render-node requires /dev/dri/renderD<N>");
            }
        } else if (argument == "--video-bitrate-kbps") {
            options.video_bitrate_kbps = parse_integer<std::uint32_t>(next(index, argument), "video bitrate");
        } else if (argument == "--fps") {
            options.fps = parse_integer<std::uint32_t>(next(index, argument), "frame rate");
        } else if (argument == "--initial-size") {
            options.initial_size = parse_size(next(index, argument));
        } else if (argument == "--allow-unsupported-ui-info") {
            options.allow_unsupported_ui_info = true;
        } else if (argument == "--help" || argument == "-h") {
            usage(EXIT_SUCCESS);
        } else {
            throw WorkerError("unknown option: " + std::string(argument));
        }
    }
    if (options.video_bitrate_kbps < 500U || options.video_bitrate_kbps > 100'000U) {
        throw WorkerError("video bitrate is outside 500..100000 kbit/s");
    }
    const bool wlroots = !options.wlroots_root.empty() || !options.wlroots_dir.empty();
    if (wlroots && (options.wlroots_root.empty() || options.wlroots_dir.empty())) {
        throw WorkerError("--wlroots-root and --wlroots-dir must be given together");
    }
    if (wlroots && !options.capture_render_node.empty()) {
        throw WorkerError("--capture-render-node is only valid for QEMU capture");
    }
    if ((options.dbus_address.empty() ? 0 : 1) + (options.dbus_fd >= 0 ? 1 : 0) + (wlroots ? 1 : 0) != 1) {
        throw WorkerError("exactly one of --dbus-address, --dbus-fd or --wlroots-root/--wlroots-dir is required");
    }
    if (options.video_socket.empty() || options.audio_socket.empty() ||
        options.input_socket.empty() || options.encoder.empty() || options.fps < 10U || options.fps > 240U) {
        throw WorkerError("required worker options are missing or invalid");
    }
    if ((options.codec != "h264" && options.codec != "hevc") ||
        (options.codec == "h264" && options.encoder != "libx264" &&
         !std::string_view(options.encoder).starts_with("h264_")) ||
        (options.codec == "hevc" && !std::string_view(options.encoder).starts_with("hevc_"))) {
        throw WorkerError("direct video encoder does not match codec");
    }
    if (std::string_view(options.encoder).ends_with("_vaapi") && (!options.vaapi_device ||
        !std::string_view(*options.vaapi_device).starts_with("/dev/dri/renderD"))) {
        throw WorkerError("VA-API direct encoder requires a DRM render node");
    }
    if (options.fallback_encoder && (options.codec != "h264" || *options.fallback_encoder != "libx264" ||
                                     *options.fallback_encoder == options.encoder)) {
        throw WorkerError("invalid direct encoder fallback");
    }
    return options;
}

void append_u32(std::array<std::uint8_t, packet_header_size> &output,
                std::size_t offset, std::uint32_t value) {
    output[offset] = static_cast<std::uint8_t>(value >> 24U);
    output[offset + 1U] = static_cast<std::uint8_t>(value >> 16U);
    output[offset + 2U] = static_cast<std::uint8_t>(value >> 8U);
    output[offset + 3U] = static_cast<std::uint8_t>(value);
}

void append_u16(std::vector<std::uint8_t> &output, std::uint16_t value) {
    output.push_back(static_cast<std::uint8_t>(value >> 8U));
    output.push_back(static_cast<std::uint8_t>(value));
}

void append_u32(std::vector<std::uint8_t> &output, std::uint32_t value) {
    output.push_back(static_cast<std::uint8_t>(value >> 24U));
    output.push_back(static_cast<std::uint8_t>(value >> 16U));
    output.push_back(static_cast<std::uint8_t>(value >> 8U));
    output.push_back(static_cast<std::uint8_t>(value));
}

void append_u64(std::vector<std::uint8_t> &output, std::uint64_t value) {
    append_u32(output, static_cast<std::uint32_t>(value >> 32U));
    append_u32(output, static_cast<std::uint32_t>(value));
}

std::uint32_t read_u32(std::span<const std::uint8_t> input, std::size_t offset) {
    return (static_cast<std::uint32_t>(input[offset]) << 24U) |
           (static_cast<std::uint32_t>(input[offset + 1U]) << 16U) |
           (static_cast<std::uint32_t>(input[offset + 2U]) << 8U) |
           static_cast<std::uint32_t>(input[offset + 3U]);
}

std::uint16_t read_u16(std::span<const std::uint8_t> input, std::size_t offset) {
    return static_cast<std::uint16_t>((static_cast<std::uint16_t>(input[offset]) << 8U) |
                                      input[offset + 1U]);
}

std::int16_t read_i16(std::span<const std::uint8_t> input, std::size_t offset) {
    return static_cast<std::int16_t>(read_u16(input, offset));
}

std::uint64_t capture_clock() noexcept {
    const auto us = std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
    return static_cast<std::uint64_t>(us) * 90U / 1000U;
}

constexpr std::uint32_t minimum_crop_width = 192U, minimum_crop_height = 128U;

// Private diagnostic override; the default is the qualified floor.
inline int cropped_qmin() noexcept {
    const char *value = std::getenv("QSM_DIRECT_CROPPED_QMIN");
    if (!value || !*value) { return 20; }
    const int parsed = std::atoi(value);
    return parsed >= 0 && parsed <= 32 ? parsed : 20;
}

struct VideoRegion {
    std::uint16_t surface_width {}, surface_height {}, x {}, y {}, width {}, height {};
};
struct CapturedVideo {
    std::uint64_t capture {};
    VideoRegion region;
    std::uint64_t refresh_token {};
    std::uint32_t codec_bitrate {};
};

class PacketSink {
public:
    struct Stats {
        std::uint64_t video_access_units {};
        std::uint64_t video_records {};
        std::uint64_t video_send_failures {};
        std::uint64_t cursor_records {};
        std::uint64_t cursor_shape_records {};
    };

    PacketSink(std::string video_path, std::string audio_path)
        : video_(connect(video_path)), audio_(connect(audio_path)) {}

    PacketSink(const PacketSink &) = delete;
    PacketSink &operator=(const PacketSink &) = delete;

    [[nodiscard]] bool send_video(bool keyframe, std::span<const std::uint8_t> data, std::uint64_t capture = 0, std::optional<VideoRegion> region = std::nullopt,
                                  std::uint64_t refresh_token = 0, std::uint32_t codec_bitrate = 0) noexcept {
        try {
            const auto now = std::chrono::steady_clock::now();
            if (!video_origin_) { video_origin_ = now; }
            const auto elapsed = std::chrono::duration_cast<std::chrono::microseconds>(now - *video_origin_).count();
            std::vector<std::uint8_t> timed;
            timed.reserve(data.size() + 8U);
            append_u64(timed, static_cast<std::uint64_t>(elapsed) * 90U / 1000U);
            if (capture) { append_u64(timed, capture); }
            if (region) {
                append_u16(timed, region->surface_width); append_u16(timed, region->surface_height);
                append_u16(timed, region->x); append_u16(timed, region->y);
                append_u16(timed, region->width); append_u16(timed, region->height);
            }
            if (refresh_token) {
                append_u64(timed, refresh_token); append_u32(timed, codec_bitrate);
            }
            timed.insert(timed.end(), data.begin(), data.end());
            if (send(video_, ++video_number_, packet_video_time | (capture ? packet_capture_time : 0U) | (region ? packet_region : 0U) | (refresh_token ? packet_refresh : 0U) | (keyframe ? packet_idr : 0U), timed)) {
                std::lock_guard lock(mutex_);
                ++video_access_units_;
                return true;
            }
        } catch (...) {
            std::lock_guard lock(mutex_);
            ++video_send_failures_;
        }
        return false;
    }

    void send_audio_config() noexcept {
        const std::array<std::uint8_t, 0U> empty {};
        send(audio_, 0U, packet_audio | packet_config, empty, opus_samples_per_frame);
    }

    [[nodiscard]] bool send_ui(std::span<const std::uint8_t> payload) noexcept {
        return send(video_, ui_number_.fetch_add(1U) + 1U, packet_ui, payload);
    }

    bool send_ui_info_result(std::span<const std::uint8_t> payload) noexcept {
        return send(video_, ui_info_number_.fetch_add(1U) + 1U, packet_ui_info, payload);
    }

    bool send_display_state(bool dark) noexcept {
        const std::array<std::uint8_t, 2U> payload {display_state_version,
                                                    static_cast<std::uint8_t>(dark ? display_state_dark : 0U)};
        return send(video_, display_number_.fetch_add(1U) + 1U, packet_display, payload);
    }

    void send_audio(std::span<const std::uint8_t> data) noexcept {
        send(audio_, ++audio_number_, packet_audio, data);
    }

    bool send_cursor(const qmdp::CursorState &cursor, bool include_shape,
                     std::uint64_t shape_id) noexcept {
        try {
            std::uint16_t width = 0U;
            std::uint16_t height = 0U;
            std::uint16_t hotspot_x = 0U;
            std::uint16_t hotspot_y = 0U;
            std::span<const std::uint8_t> pixels;
            bool usable_shape = false;
            if (cursor.shape) {
                const auto &shape = *cursor.shape;
                const auto expected = static_cast<std::size_t>(shape.width) * shape.height * 4U;
                usable_shape = shape.width > 0U && shape.height > 0U &&
                    shape.width <= max_cursor_edge && shape.height <= max_cursor_edge &&
                    shape.hotspot_x < shape.width && shape.hotspot_y < shape.height &&
                    shape.argb.size() == expected;
                if (usable_shape) {
                    width = static_cast<std::uint16_t>(shape.width);
                    height = static_cast<std::uint16_t>(shape.height);
                    hotspot_x = static_cast<std::uint16_t>(shape.hotspot_x);
                    hotspot_y = static_cast<std::uint16_t>(shape.hotspot_y);
                    if (include_shape) {
                        pixels = shape.argb;
                    }
                }
            }
            // A custom cursor beyond the browser's bounded wire format is
            // represented as hidden rather than risking a large payload in a
            // latency-sensitive local media queue.
            const bool visible = cursor.visible && usable_shape;
            std::vector<std::uint8_t> payload;
            payload.reserve(cursor_wire_header_size + pixels.size());
            payload.push_back(cursor_wire_version);
            payload.push_back(static_cast<std::uint8_t>((visible ? cursor_visible : 0U) |
                                                        (!pixels.empty() ? cursor_has_shape : 0U)));
            append_u64(payload, cursor.sequence);
            // This is a VM-local monotonic cursor-shape generation, never a
            // pointer or an implementation address exposed to a browser.
            append_u64(payload, shape_id);
            append_u32(payload, static_cast<std::uint32_t>(cursor.x));
            append_u32(payload, static_cast<std::uint32_t>(cursor.y));
            append_u16(payload, width);
            append_u16(payload, height);
            append_u16(payload, hotspot_x);
            append_u16(payload, hotspot_y);
            payload.insert(payload.end(), pixels.begin(), pixels.end());
            if (send(video_, cursor_number_.fetch_add(1U) + 1U, packet_cursor, payload)) {
                std::lock_guard lock(mutex_);
                ++cursor_records_;
                if (!pixels.empty()) {
                    ++cursor_shape_records_;
                }
                return true;
            }
        } catch (...) {
            // Cursor publication must never backpressure or terminate the
            // Display1 event loop. The next mouse event will retry it.
        }
        return false;
    }

    [[nodiscard]] Stats stats() const noexcept {
        std::lock_guard lock(mutex_);
        return {
            .video_access_units = video_access_units_,
            .video_records = video_records_,
            .video_send_failures = video_send_failures_,
            .cursor_records = cursor_records_,
            .cursor_shape_records = cursor_shape_records_,
        };
    }

    static int connect(const std::string &path) {
        if (path.size() >= sizeof(sockaddr_un {}.sun_path)) {
            throw WorkerError("Unix socket path is too long");
        }
        const int descriptor = ::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
        if (descriptor < 0) {
            throw WorkerError("cannot create direct media socket");
        }
        // Do this before connect so the worker never begins writing a large
        // IDR into the small default Unix socket queue.  A refusal is not a
        // fatal configuration error: the paired bridge still validates every
        // record and the fallback preserves the former bounded-drop policy.
        const int buffer_size = media_socket_buffer_bytes;
        (void) ::setsockopt(descriptor, SOL_SOCKET, SO_SNDBUF,
                            &buffer_size, sizeof(buffer_size));
        sockaddr_un address {};
        address.sun_family = AF_UNIX;
        std::memcpy(address.sun_path, path.c_str(), path.size() + 1U);
        if (::connect(descriptor, reinterpret_cast<const sockaddr *>(&address), sizeof(address)) < 0) {
            const auto error = errno;
            ::close(descriptor);
            errno = error;
            throw WorkerError("cannot connect direct media socket");
        }
        return descriptor;
    }

private:

    bool send(int descriptor, std::uint32_t number, std::uint32_t type_flags,
              std::span<const std::uint8_t> data,
              std::uint32_t config_fragment = 0U) noexcept {
        if (descriptor < 0 || data.size() > max_access_unit_bytes) {
            return false;
        }
        std::lock_guard lock(mutex_);
        std::size_t offset = 0U;
        std::uint32_t fragment = 0U;
        do {
            const auto remaining = data.size() - offset;
            const auto length = std::min<std::size_t>(remaining, max_fragment_bytes);
            std::uint32_t flags = type_flags;
            if (fragment == 0U) {
                flags |= packet_first;
            }
            if (offset + length == data.size()) {
                flags |= packet_end;
            }
            std::array<std::uint8_t, packet_header_size> header {};
            append_u32(header, 0U, packet_magic);
            append_u32(header, 4U, number);
            append_u32(header, 8U, config_fragment != 0U ? config_fragment : fragment);
            append_u32(header, 12U, flags);
            append_u32(header, 16U, static_cast<std::uint32_t>(length));
            iovec parts[2] {
                {.iov_base = header.data(), .iov_len = header.size()},
                {.iov_base = const_cast<std::uint8_t *>(data.data() + offset), .iov_len = length},
            };
            msghdr message {};
            message.msg_iov = parts;
            message.msg_iovlen = 2U;
            const auto sent = ::sendmsg(descriptor, &message, MSG_DONTWAIT | MSG_NOSIGNAL);
            if (sent != static_cast<ssize_t>(header.size() + length)) {
                // The bridge's assembler deliberately drops this incomplete
                // AU and recovers on the next FIRST packet. Do not ever make
                // Display1 or the encoder wait behind a browser reader.
                if (descriptor == video_) {
                    ++video_send_failures_;
                }
                return false;
            }
            if (descriptor == video_) {
                ++video_records_;
            }
            offset += length;
            ++fragment;
        } while (offset < data.size() || (data.empty() && fragment == 0U));
        return true;
    }

    int video_ {-1};
    int audio_ {-1};
    mutable std::mutex mutex_;
    std::uint32_t video_number_ {};
    std::optional<std::chrono::steady_clock::time_point> video_origin_;
    std::uint32_t audio_number_ {};
    std::atomic<std::uint32_t> cursor_number_ {};
    std::atomic<std::uint32_t> ui_number_ {};
    std::atomic<std::uint32_t> ui_info_number_ {};
    std::atomic<std::uint32_t> display_number_ {};
    std::uint64_t video_access_units_ {};
    std::uint64_t video_records_ {};
    std::uint64_t video_send_failures_ {};
    std::uint64_t cursor_records_ {};
    std::uint64_t cursor_shape_records_ {};
};

#if defined(QMDP_HAS_LIBAVCODEC)
class LibavVideoEncoder final {
public:
    struct Packet {
        std::vector<std::uint8_t> bytes;
        bool keyframe {};
        std::uint64_t capture {};
        VideoRegion region;
        std::uint64_t refresh_token {};
        std::uint32_t codec_bitrate {};
    };

    static bool supports(std::string_view encoder) {
        return encoder == "libx264" || encoder == "h264_nvenc" || encoder == "hevc_nvenc" ||
               encoder == "h264_qsv" || encoder == "hevc_qsv" ||
               encoder == "h264_vaapi" || encoder == "hevc_vaapi" ||
               encoder == "h264_v4l2m2m" || encoder == "hevc_v4l2m2m";
    }

    // Open trusted host hardware before an LXC worker drops its privileges.
    // Codec resets and resizes retain this device; no render-group grant or
    // root privilege is needed while reading the container's compositor.
    static AVBufferRef *create_device(const std::string &encoder, const std::string &device) {
        const bool vaapi = std::string_view(encoder).ends_with("_vaapi");
        if (!vaapi && !std::string_view(encoder).ends_with("_qsv")) {
            return nullptr;
        }
        AVBufferRef *result = nullptr;
        const int created = av_hwdevice_ctx_create(&result,
            vaapi ? AV_HWDEVICE_TYPE_VAAPI : AV_HWDEVICE_TYPE_QSV,
            device.empty() ? nullptr : device.c_str(), nullptr, 0);
        if (created < 0) {
            av_buffer_unref(&result);
            throw WorkerError("cannot initialise " + encoder + " device: " + error_string(created));
        }
        return result;
    }

    LibavVideoEncoder(std::uint32_t width, std::uint32_t height, std::uint32_t fps,
                     const std::string &encoder, std::uint32_t bitrate_kbps = 8000U,
                     const std::string &device = {}, AVBufferRef *shared_device = nullptr,
                     bool cropped = false)
        : width_(width), height_(height), fps_(fps), encoder_(encoder),
          vaapi_(std::string_view(encoder).ends_with("_vaapi")),
          qsv_(std::string_view(encoder).ends_with("_qsv")),
          v4l2_(std::string_view(encoder).ends_with("_v4l2m2m")),
          rgb_input_(std::string_view(encoder).ends_with("_nvenc")), cropped_(cropped) {
        if (v4l2_) {
            // A V4L2 memory-to-memory encoder (Qualcomm Iris) may emit its
            // parameter sets once; a joining console needs them at each IDR.
            repeater_.emplace(std::string_view(encoder).starts_with("hevc_") ? qmdp::AnnexBCodec::hevc
                                                                              : qmdp::AnnexBCodec::h264);
        }
        if (width == 0U || height == 0U || width > static_cast<std::uint32_t>(INT_MAX) ||
            height > static_cast<std::uint32_t>(INT_MAX) || fps == 0U ||
            fps > static_cast<std::uint32_t>(INT_MAX) || !supports(encoder)) {
            throw WorkerError("invalid in-process video encoder configuration");
        }
        // A V4L2 encoder is driven directly (core/v4l2_encoder.hpp): FFmpeg's
        // own wrapper cannot drive Qualcomm's Iris.
        if (!v4l2_) {
            codec_ = avcodec_find_encoder_by_name(encoder.c_str());
            if (codec_ == nullptr) {
                throw WorkerError("libavcodec has no " + encoder + " encoder");
            }
        }
        bitrate_kbps_ = bitrate_kbps;
        try {
            if (vaapi_ || qsv_) {
                device_ = shared_device != nullptr ? av_buffer_ref(shared_device) : create_device(encoder, device);
                if (device_ == nullptr) {
                    throw WorkerError("cannot reference video encoder device");
                }
            }
            if (vaapi_) {
                frames_ = av_hwframe_ctx_alloc(device_);
                if (frames_ == nullptr) {
                    throw WorkerError("cannot allocate VA-API frame pool");
                }
                auto *pool = reinterpret_cast<AVHWFramesContext *>(frames_->data);
                pool->format = AV_PIX_FMT_VAAPI;
                pool->sw_format = AV_PIX_FMT_NV12;
                pool->width = static_cast<int>(width);
                pool->height = static_cast<int>(height);
                pool->initial_pool_size = 20;
                const int initialized = av_hwframe_ctx_init(frames_);
                if (initialized < 0) {
                    throw WorkerError("cannot initialise VA-API frame pool: " + error_string(initialized));
                }
                upload_ = av_frame_alloc();
                if (upload_ == nullptr) {
                    throw WorkerError("cannot allocate VA-API upload frame");
                }
            }
            const auto software_format = vaapi_ || qsv_ || v4l2_ ? AV_PIX_FMT_NV12 : AV_PIX_FMT_YUV420P;
            if (v4l2_) {
                open_v4l2();
            } else {
                open_codec(bitrate_kbps);
                frame_ = av_frame_alloc();
                packet_ = av_packet_alloc();
                if (frame_ == nullptr || packet_ == nullptr) {
                    throw WorkerError("cannot allocate in-process video frame/packet");
                }
                // NVENC takes the BGRA picture itself (rgb_input_): frame_
                // only refers to the caller's pixels, see encode().
                if (!rgb_input_) {
                    frame_->format = software_format;
                    frame_->width = static_cast<int>(width);
                    frame_->height = static_cast<int>(height);
                    tag_colours(frame_);
                    const int allocated = av_frame_get_buffer(frame_, 32);
                    if (allocated < 0) {
                        throw WorkerError("cannot allocate video pixels: " + error_string(allocated));
                    }
                }
            }
            if (!rgb_input_) {
                open_conversion(software_format);
            }
        } catch (...) {
            release();
            throw;
        }
    }

    ~LibavVideoEncoder() { release(); }
    LibavVideoEncoder(const LibavVideoEncoder &) = delete;
    LibavVideoEncoder &operator=(const LibavVideoEncoder &) = delete;

    // All codec access stays on the video thread. libx264/NVENC read live
    // rate settings. VA-API caches them at open; QSV cannot reset its HRD
    // buffer size on all drivers; FFmpeg's V4L2 wrapper sets its controls
    // only at open. Reopen those codecs on a rate change, retaining the
    // device, upload pool and increasing source timestamps.
    void set_bitrate(std::uint32_t bitrate_kbps) {
        if (bitrate_kbps < 500U || bitrate_kbps > 100'000U) {
            throw WorkerError("invalid live video bitrate");
        }
        const auto bits = static_cast<std::int64_t>(bitrate_kbps) * 1000;
        if (v4l2_) {
            // Live when the driver takes it, else the encoder starts again.
            if (bitrate_kbps == bitrate_kbps_) { return; }
            bitrate_kbps_ = bitrate_kbps;
            if (!v4l2_encoder_->set_bitrate(static_cast<std::uint32_t>(bits))) {
                v4l2_encoder_.reset();
                open_v4l2();
            }
            return;
        }
        if (context_->bit_rate == bits) {
            return;
        }
        if (vaapi_ || qsv_) {
            const int flushed = avcodec_send_frame(context_, nullptr);
            if (flushed < 0 && flushed != AVERROR_EOF) {
                throw WorkerError("cannot flush " + encoder_ + " rate boundary: " + error_string(flushed));
            }
            receive_packets(pending_packets_);
            if (upload_ != nullptr) {
                av_frame_unref(upload_);
            }
            avcodec_free_context(&context_);
            open_codec(bitrate_kbps);
        } else {
            context_->bit_rate = bits;
            context_->rc_max_rate = bits;
            context_->rc_buffer_size = static_cast<int>(qmdp::CroppedVideoRate::buffer_bits(bitrate_kbps, fps_, cropped_));
        }
    }

    // keep: the buffer behind bgra, when the caller has one. The same buffer
    // again (a repeat at the media tick) is not converted again.
    [[nodiscard]] std::vector<Packet> encode(std::span<const std::uint8_t> bgra,
                                            bool force_idr, std::uint64_t capture, const VideoRegion& region,
                                              std::uint64_t refresh_token, std::uint32_t codec_bitrate,
                                              const std::shared_ptr<const std::vector<std::uint8_t>> &keep = {}) {
        if (bgra.size() != static_cast<std::size_t>(width_) * height_ * 4U) {
            throw WorkerError("in-process video input frame has an invalid size");
        }
        if (v4l2_) {
            return encode_v4l2(bgra, force_idr, CapturedVideo {capture, region, refresh_token, codec_bitrate});
        }
        if (rgb_input_) {
            // NVENC converts to 4:2:0 on the GPU, with the BT.601 limited-range
            // matrix the stream is tagged with (FFmpeg's VUI for packed RGB),
            // the matrix of the CPU path: no CPU conversion and no YUV copy.
            refer_rgb(bgra, keep);
        } else {
            // Making a frame the encoder still holds writable copies its pixels,
            // so a repeat of the picture converted last keeps them as they are.
            const int writable = av_frame_make_writable(frame_);
            if (writable < 0) {
                throw WorkerError("cannot reuse video frame: " + error_string(writable));
            }
            if (!keep || keep != converted_) {
                converted_.reset();
                convert(bgra);
                converted_ = keep;
            }
        }
        frame_->pts = next_pts_++;
        capture_times_[frame_->pts] = CapturedVideo {capture, region, refresh_token, codec_bitrate};
        frame_->pict_type = force_idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
        AVFrame *input = frame_;
        if (vaapi_) {
            av_frame_unref(upload_);
            const int allocated = av_hwframe_get_buffer(frames_, upload_, 0);
            if (allocated < 0) {
                throw WorkerError("cannot obtain VA-API input surface: " + error_string(allocated));
            }
            const int uploaded = av_hwframe_transfer_data(upload_, frame_, 0);
            if (uploaded < 0) {
                throw WorkerError("cannot upload VA-API input surface: " + error_string(uploaded));
            }
            upload_->pts = frame_->pts;
            upload_->pict_type = frame_->pict_type;
            upload_->color_range = frame_->color_range;
            upload_->colorspace = frame_->colorspace;
            upload_->color_primaries = frame_->color_primaries;
            upload_->color_trc = frame_->color_trc;
            input = upload_;
        }
        const int submitted = avcodec_send_frame(context_, input);
        if (submitted < 0) {
            throw WorkerError("video encoder rejected a frame: " + error_string(submitted));
        }
        std::vector<Packet> result;
        result.swap(pending_packets_);
        receive_packets(result);
        return result;
    }

private:
    void open_v4l2() {
        try {
            v4l2_encoder_ = std::make_unique<qmdp::V4l2M2mEncoder>(qmdp::V4l2M2mEncoder::Config {
                .device = {}, .hevc = std::string_view(encoder_).starts_with("hevc_"),
                .width = width_, .height = height_, .fps = fps_,
                .bitrate_bps = bitrate_kbps_ * 1000U, .buffers = 4});
        } catch (const std::exception &error) {
            throw WorkerError(error.what());
        }
    }

    [[nodiscard]] std::vector<Packet> encode_v4l2(std::span<const std::uint8_t> bgra, bool force_idr,
                                                  const CapturedVideo &captured) {
        // The picture goes straight into the driver's buffer, in its layout.
        const auto input = v4l2_encoder_->acquire(std::chrono::milliseconds(1000));
        const std::array<const std::uint8_t *, 4U> source {bgra.data(), nullptr, nullptr, nullptr};
        const std::array<int, 4U> source_stride {static_cast<int>(width_) * 4, 0, 0, 0};
        const std::array<std::uint8_t *, 4U> target {input.luma, input.chroma, nullptr, nullptr};
        const std::array<int, 4U> target_stride {input.stride, input.stride, 0, 0};
        (void) sws_scale(scale_, source.data(), source_stride.data(), 0, static_cast<int>(height_),
                         target.data(), target_stride.data());
        std::vector<Packet> result;
        // The packet of one picture comes before the next goes in: a second
        // is a lifetime at 60 frames per second, and a hung encoder ends here
        // (Automatic policy then recovers on libx264).
        for (auto &bytes : v4l2_encoder_->encode(force_idr, std::chrono::milliseconds(1000))) {
            auto repeated = repeater_->process(bytes);
            if (repeated.bytes.empty()) { continue; }
            result.push_back({.bytes = std::move(repeated.bytes), .keyframe = repeated.keyframe,
                              .capture = captured.capture, .region = captured.region,
                              .refresh_token = captured.refresh_token, .codec_bitrate = captured.codec_bitrate});
        }
        return result;
    }

    void open_codec(std::uint32_t bitrate_kbps) {
        context_ = avcodec_alloc_context3(codec_);
        if (context_ == nullptr) {
            throw WorkerError("cannot allocate in-process video encoder");
        }
        context_->width = static_cast<int>(width_);
        context_->height = static_cast<int>(height_);
        context_->pix_fmt = vaapi_ ? AV_PIX_FMT_VAAPI : qsv_ || v4l2_ ? AV_PIX_FMT_NV12 :
            rgb_input_ ? AV_PIX_FMT_BGRA : AV_PIX_FMT_YUV420P;
        context_->color_range = AVCOL_RANGE_MPEG;
        context_->colorspace = AVCOL_SPC_SMPTE170M;
        context_->color_primaries = AVCOL_PRI_BT709;
        context_->color_trc = AVCOL_TRC_IEC61966_2_1;
        context_->time_base = AVRational {1, static_cast<int>(fps_)};
        context_->framerate = AVRational {static_cast<int>(fps_), 1};
        // QSV's GopPicSize is a 16-bit field; 65535 is its infinite-GOP value.
        // Recovery uses explicit IDRs rather than full refreshes every 0.5s.
        context_->gop_size = qsv_ ? 65535 : INT_MAX;
        context_->max_b_frames = 0;
        context_->bit_rate = static_cast<std::int64_t>(bitrate_kbps) * 1000;
        context_->rc_max_rate = context_->bit_rate;
        context_->rc_buffer_size = static_cast<int>(qmdp::CroppedVideoRate::buffer_bits(bitrate_kbps, fps_, cropped_));
        if (encoder_ == "hevc_qsv" || (qsv_ && cropped_)) {
            // Intel HEVC CBR can exhaust FFmpeg's output buffer on static
            // pictures. VBR enables LowDelayBRC/MaxFrameSize; one extra kbit/s
            // selects it without materially raising the target. At least a
            // two-frame VBV leaves room for headers and small overshoots.
            // A cropped H.264 plane uses it as well: its CBR queues whole pictures
            // behind a narrowing path, which decides the peak source age.
            context_->rc_max_rate += 1000;
            context_->rc_buffer_size = std::max(context_->rc_buffer_size,
                static_cast<int>(context_->bit_rate / fps_ * 2));
        }
        context_->flags |= AV_CODEC_FLAG_LOW_DELAY;
        context_->thread_type = FF_THREAD_SLICE;
        context_->thread_count = 2;
        if (device_ != nullptr) {
            context_->hw_device_ctx = av_buffer_ref(device_);
            if (context_->hw_device_ctx == nullptr) {
                throw WorkerError("cannot reference video device");
            }
        }
        if (frames_ != nullptr) {
            context_->hw_frames_ctx = av_buffer_ref(frames_);
            if (context_->hw_frames_ctx == nullptr) {
                throw WorkerError("cannot reference VA-API frames");
            }
        }
        AVDictionary *options = nullptr;
        // Packets already delimit access units. Intel's HEVC VA-API path
        // escapes an inserted AUD's Annex B start code a second time.
        if (!v4l2_) { (void) av_dict_set(&options, "aud", encoder_ == "hevc_vaapi" ? "0" : "1", 0); }
        if (encoder_ == "h264_nvenc" || encoder_ == "hevc_nvenc") {
            (void) av_dict_set(&options, "preset", cropped_ ? "p4" : "p1", 0);
            (void) av_dict_set(&options, "tune", "ll", 0);
            (void) av_dict_set(&options, "forced-idr", "1", 0);
            (void) av_dict_set(&options, "zerolatency", "1", 0);
            (void) av_dict_set(&options, "delay", "0", 0);
            (void) av_dict_set(&options, "rc-lookahead", "0", 0);
            (void) av_dict_set(&options, "rc", "vbr", 0);
            if (cropped_ && encoder_ == "h264_nvenc") {
                // Preserve scene-cut detail at the low cropped-plane rates.
                // FFmpeg enables NVENC's maximum QP only with both bounds. A
                // lower initial QP would inflate each post-retune IDR, whose
                // serialization then decides the transition's peak source age.
                // VBR/VBV and actual-byte pacing still repay the extra bits.
                // Below this floor NVENC keeps refining a static crop at a few
                // KB per picture, and a detailed scene alternates between tiny
                // and huge pictures. Nobody sees that detail: the exact layer
                // carries text, and these bytes delay it and later pictures.
                context_->qmin = cropped_qmin();
                context_->qmax = 32;
                (void) av_dict_set(&options, "init_qpP", "32", 0);
                (void) av_dict_set(&options, "init_qpI", "32", 0);
                (void) av_dict_set(&options, "init_qpB", "32", 0);
            }
        } else if (qsv_) {
            (void) av_dict_set(&options, "preset", "veryfast", 0);
            (void) av_dict_set(&options, "async_depth", "1", 0);
            (void) av_dict_set(&options, "look_ahead", "0", 0);
            (void) av_dict_set(&options, "forced_idr", "1", 0);
            if (cropped_) { context_->qmin = cropped_qmin(); }
            if (encoder_ == "hevc_qsv" || cropped_) {
                (void) av_dict_set(&options, "low_delay_brc", "1", 0);
                (void) av_dict_set_int(&options, "max_frame_size", cropped_
                    ? context_->rc_buffer_size / 8 : context_->bit_rate / fps_ / 8, 0);
            }
        } else if (vaapi_) {
            (void) av_dict_set(&options, "async_depth", "1", 0);
            // AMD pads CBR with filler up to the target even for a static picture,
            // which is what delays exact pixels on a shared path. VBR at the
            // same maximum keeps the VBV bound without that padding.
            (void) av_dict_set(&options, "rc_mode", cropped_ ? "VBR" : "CBR", 0);
            // Without a floor VBR spends its whole maximum refining a static picture.
            if (cropped_) { context_->qmin = cropped_qmin(); }
        } else {
            (void) av_dict_set(&options, "preset", "ultrafast", 0);
            (void) av_dict_set(&options, "tune", "zerolatency", 0);
            (void) av_dict_set(&options, "x264-params",
                           "aud=1:keyint=infinite:scenecut=0:bframes=0:"
                           "repeat-headers=1:sliced-threads=1:sync-lookahead=0:rc-lookahead=0", 0);
        }
        const int opened = avcodec_open2(context_, codec_, &options);
        av_dict_free(&options);
        if (opened < 0) {
            throw WorkerError("cannot initialise in-process " + encoder_ + ": " + error_string(opened));
        }
    }

    void receive_packets(std::vector<Packet> &result) {
        while (true) {
            const int received = avcodec_receive_packet(context_, packet_);
            if (received == AVERROR(EAGAIN) || received == AVERROR_EOF) {
                break;
            }
            if (received < 0) {
                throw WorkerError("video encoder did not produce a packet: " + error_string(received));
            }
            std::vector<std::uint8_t> bytes {packet_->data, packet_->data + packet_->size};
            bool keyframe = (packet_->flags & AV_PKT_FLAG_KEY) != 0;
            if (repeater_) {
                auto repeated = repeater_->process(bytes);
                if (repeated.bytes.empty()) {
                    // Parameter sets on their own: kept for the next picture.
                    av_packet_unref(packet_);
                    continue;
                }
                bytes = std::move(repeated.bytes);
                keyframe = keyframe || repeated.keyframe;
            }
            const auto stamp = capture_times_.find(packet_->pts);
            const auto captured = stamp == capture_times_.end() ? CapturedVideo {} : stamp->second;
            if (stamp != capture_times_.end()) { capture_times_.erase(stamp); }
            result.push_back({.bytes = std::move(bytes),
                              .keyframe = keyframe, .capture = captured.capture, .region = captured.region,
                              .refresh_token = captured.refresh_token, .codec_bitrate = captured.codec_bitrate});
            av_packet_unref(packet_);
        }
    }

    // BGRA to the encoder's YUV, for the encoders that take YUV only.
    void open_conversion(AVPixelFormat software_format) {
        // One thread converted a 3840x2160 picture in 20 ms on Vilnius'
        // Threadripper: the 4K stream stopped at 36 FPS. Slices on several
        // threads give the same bytes (2.8 ms with 8). The V4L2 path writes
        // into the driver's buffers and keeps the single-thread call.
        const auto width = static_cast<std::int64_t>(width_), height = static_cast<std::int64_t>(height_);
        scale_threads_ = v4l2_ ? 1 : conversion_threads();
        scale_ = sws_alloc_context();
        if (scale_ == nullptr) {
            throw WorkerError("cannot initialise BGRA to video conversion");
        }
        const std::array<std::pair<const char *, std::int64_t>, 8U> options {{
            {"srcw", width}, {"srch", height}, {"src_format", AV_PIX_FMT_BGRA},
            {"dstw", width}, {"dsth", height}, {"dst_format", software_format},
            {"sws_flags", SWS_FAST_BILINEAR}, {"threads", scale_threads_}}};
        for (const auto &[name, value] : options) {
            if (av_opt_set_int(scale_, name, value, 0) < 0) {
                throw WorkerError(std::string("cannot set BGRA conversion option ") + name);
            }
        }
        if (sws_init_context(scale_, nullptr, nullptr) < 0) {
            throw WorkerError("cannot initialise BGRA to video conversion");
        }
        if (scale_threads_ > 1) {
            source_ = av_frame_alloc();
            if (source_ == nullptr) {
                throw WorkerError("cannot allocate the conversion source frame");
            }
        }
        // Keep the existing BT.601 YUV matrix, but make its range and
        // sRGB desktop transfer/primaries explicit. Untagged HD video
        // can be displayed differently from the exact sRGB canvas.
        const auto *coefficients = sws_getCoefficients(SWS_CS_ITU601);
        if (sws_setColorspaceDetails(scale_, coefficients, 1, coefficients, 0,
                                    0, 1 << 16, 1 << 16) < 0) {
            throw WorkerError("cannot configure desktop video colour conversion");
        }
    }

    static void tag_colours(AVFrame *frame) noexcept {
        frame->color_range = AVCOL_RANGE_MPEG;
        frame->colorspace = AVCOL_SPC_SMPTE170M;
        frame->color_primaries = AVCOL_PRI_BT709;
        frame->color_trc = AVCOL_TRC_IEC61966_2_1;
    }

    // NVENC's input: frame_ refers to the BGRA pixels of keep (kept alive
    // until the encoder has copied them to its input surface) or, without
    // one, to a copy.
    void refer_rgb(std::span<const std::uint8_t> bgra, const std::shared_ptr<const std::vector<std::uint8_t>> &keep) {
        av_frame_unref(frame_);
        frame_->format = AV_PIX_FMT_BGRA;
        frame_->width = static_cast<int>(width_);
        frame_->height = static_cast<int>(height_);
        tag_colours(frame_);
        if (!keep || keep->data() != bgra.data() || keep->size() != bgra.size()) {
            const int allocated = av_frame_get_buffer(frame_, 32);
            if (allocated < 0) {
                throw WorkerError("cannot allocate video pixels: " + error_string(allocated));
            }
            av_image_copy_plane(frame_->data[0], frame_->linesize[0], bgra.data(), static_cast<int>(width_) * 4,
                                static_cast<int>(width_) * 4, static_cast<int>(height_));
            return;
        }
        auto *owner = new std::shared_ptr<const std::vector<std::uint8_t>>(keep);
        auto *pixels = const_cast<std::uint8_t *>(bgra.data());
        frame_->buf[0] = av_buffer_create(pixels, bgra.size(), [](void *opaque, std::uint8_t *) {
            delete static_cast<std::shared_ptr<const std::vector<std::uint8_t>> *>(opaque);
        }, owner, AV_BUFFER_FLAG_READONLY);
        if (frame_->buf[0] == nullptr) {
            delete owner;
            throw WorkerError("cannot reference the video picture");
        }
        frame_->data[0] = pixels;
        frame_->linesize[0] = static_cast<int>(width_) * 4;
    }

    // Private diagnostic override (QSM_DIRECT_SWS_THREADS=1..16); otherwise
    // half the cores, at most 8.
    static int conversion_threads() noexcept {
        if (const char *value = std::getenv("QSM_DIRECT_SWS_THREADS"); value && *value) {
            const int parsed = std::atoi(value);
            if (parsed >= 1 && parsed <= 16) { return parsed; }
        }
        return static_cast<int>(std::clamp(std::thread::hardware_concurrency() / 2U, 1U, 8U));
    }

    // BGRA to the encoder's software frame, on scale_threads_ slices.
    void convert(std::span<const std::uint8_t> bgra) {
        if (scale_threads_ <= 1) {
            const std::array<const std::uint8_t *, 4U> source {bgra.data(), nullptr, nullptr, nullptr};
            const std::array<int, 4U> stride {static_cast<int>(width_) * 4, 0, 0, 0};
            (void) sws_scale(scale_, source.data(), stride.data(), 0, static_cast<int>(height_),
                             frame_->data, frame_->linesize);
            return;
        }
        // The frame API copies a source it cannot reference: give it a
        // reference to the caller's pixels that frees nothing.
        auto *pixels = const_cast<std::uint8_t *>(bgra.data());
        source_->buf[0] = av_buffer_create(pixels, bgra.size(), [](void *, std::uint8_t *) {}, nullptr,
                                           AV_BUFFER_FLAG_READONLY);
        if (source_->buf[0] == nullptr) {
            throw WorkerError("cannot reference the conversion source");
        }
        source_->data[0] = pixels;
        source_->linesize[0] = static_cast<int>(width_) * 4;
        source_->format = AV_PIX_FMT_BGRA;
        source_->width = static_cast<int>(width_);
        source_->height = static_cast<int>(height_);
        const int scaled = sws_scale_frame(scale_, frame_, source_);
        av_frame_unref(source_);
        if (scaled < 0) {
            throw WorkerError("cannot convert BGRA video: " + error_string(scaled));
        }
    }

    void release() noexcept {
        v4l2_encoder_.reset();
        converted_.reset();
        if (packet_ != nullptr) { av_packet_free(&packet_); }
        if (frame_ != nullptr) { av_frame_free(&frame_); }
        if (source_ != nullptr) { av_frame_free(&source_); }
        if (upload_ != nullptr) { av_frame_free(&upload_); }
        if (context_ != nullptr) { avcodec_free_context(&context_); }
        av_buffer_unref(&frames_);
        av_buffer_unref(&device_);
        if (scale_ != nullptr) { sws_freeContext(scale_); scale_ = nullptr; }
    }

    static std::string error_string(int error) {
        std::array<char, AV_ERROR_MAX_STRING_SIZE> message {};
        av_strerror(error, message.data(), message.size());
        return message.data();
    }

    std::uint32_t width_, height_, fps_;
    std::string encoder_;
    bool vaapi_, qsv_, v4l2_, rgb_input_, cropped_;
    std::optional<qmdp::ParameterSetRepeater> repeater_;
    std::unique_ptr<qmdp::V4l2M2mEncoder> v4l2_encoder_;
    std::uint32_t bitrate_kbps_ {};
    const AVCodec *codec_ {};
    AVCodecContext *context_ {};
    AVFrame *frame_ {}, *upload_ {}, *source_ {};
    AVPacket *packet_ {};
    AVBufferRef *device_ {}, *frames_ {};
    SwsContext *scale_ {};
    int scale_threads_ {1};
    // The picture frame_ holds converted (see encode).
    std::shared_ptr<const std::vector<std::uint8_t>> converted_;
    std::int64_t next_pts_ {};
    std::map<std::int64_t, CapturedVideo> capture_times_;
    std::vector<Packet> pending_packets_;
};
#endif

class DirectMediaAdapter final : public qmdp::IMediaAdapter {
public:
    struct VideoStats {
        std::uint64_t submitted_frames {};
        std::uint64_t keyframe_requests {};
        std::uint64_t sampled_pixels {};
        std::uint64_t non_black_pixels {};
        std::uint64_t luma_sum {};
        std::uint8_t luma_min {255U};
        std::uint8_t luma_max {};
    };

    DirectMediaAdapter(PacketSink &sink, std::string codec, std::string encoder,
                       std::optional<std::string> fallback_encoder,
                       std::optional<std::string> vaapi_device, std::uint32_t fps, std::uint32_t video_bitrate_kbps)
        : sink_(sink), codec_(std::move(codec)), encoder_(std::move(encoder)), fallback_encoder_(std::move(fallback_encoder)),
          vaapi_device_(std::move(vaapi_device)), fps_(fps), video_bitrate_kbps_(video_bitrate_kbps), requested_bitrate_kbps_(video_bitrate_kbps) {}

    ~DirectMediaAdapter() override { stop(); }

    void start() override {
        if (running_.exchange(true)) {
            throw WorkerError("direct media adapter is already running");
        }
        (void) std::signal(SIGPIPE, SIG_IGN);
        int opus_error = OPUS_OK;
        opus_.reset(opus_encoder_create(static_cast<opus_int32>(opus_sample_rate), opus_channels,
                                        OPUS_APPLICATION_AUDIO, &opus_error));
        if (!opus_ || opus_error != OPUS_OK) {
            running_ = false;
            throw WorkerError("cannot initialise Opus encoder");
        }
        (void) opus_encoder_ctl(opus_.get(), OPUS_SET_BITRATE(128000));
        (void) opus_encoder_ctl(opus_.get(), OPUS_SET_COMPLEXITY(5));
        sink_.send_audio_config();
#if defined(QMDP_HAS_LIBAVCODEC)
        try {
            encoder_device_ = LibavVideoEncoder::create_device(encoder_, vaapi_device_.value_or(""));
        } catch (...) {
            if (!activate_fallback_encoder()) {
                running_ = false;
                throw;
            }
        }
#endif
        video_thread_ = std::thread(&DirectMediaAdapter::video_loop, this);
        ui_thread_ = std::thread(&DirectMediaAdapter::ui_loop, this);
    }

    void stop() noexcept override {
        {
            std::lock_guard lock(video_mutex_);
            running_ = false;
            ++ui_revision_;
        }
        video_cv_.notify_all();
        ui_cv_.notify_all();
        if (ui_thread_.joinable()) { ui_thread_.join(); }
        if (video_thread_.joinable()) {
            video_thread_.join();
        }
        std::lock_guard lock(video_mutex_);
        close_video_process();
#if defined(QMDP_HAS_LIBAVCODEC)
        av_buffer_unref(&encoder_device_);
#endif
        opus_.reset();
        audio_pending_.clear();
        pending_raw_video_.clear();
    }

    void submit_frame(const qmdp::FrameToken &frame) override {
        if (!running_.load() || !frame.valid()) {
            throw WorkerError("invalid direct media frame");
        }
        const auto *cpu = frame.surface->cpu();
        if (cpu == nullptr || !cpu->bytes) {
            throw WorkerError("direct media requires CPU-readable Display1 frames");
        }
        auto bgra = std::make_shared<const std::vector<std::uint8_t>>(
            qmdp::to_bgra(*cpu->bytes, frame.surface->width, frame.surface->height,
                          cpu->stride, cpu->pixman_format));
        observe_source_frame(*bgra);
        {
            std::lock_guard lock(video_mutex_);
            if (!running_.load()) {
                throw WorkerError("direct media adapter is stopping");
            }
            latest_bgra_ = std::move(bgra);
            latest_capture_ = std::max(latest_capture_ + 1, capture_clock());
            latest_width_ = frame.surface->width;
            latest_height_ = frame.surface->height;
            pending_raw_video_.push({latest_bgra_, latest_capture_, latest_width_, latest_height_,
                                     std::chrono::steady_clock::now()});
            frame_changed_ = true;
            if (ui_enabled_.load()) { ++ui_revision_; }
        }
        video_cv_.notify_one();
        if (ui_enabled_.load()) { ui_cv_.notify_one(); }
    }

    // Set before the display starts: the console clickpad follows the
    // guest's pointer position (Display1 MouseSet).
    void observe_cursor(std::function<void(const qmdp::CursorState &)> observer) {
        cursor_observer_ = std::move(observer);
    }

    void submit_cursor(const qmdp::CursorState &cursor) override {
        if (cursor_observer_) { cursor_observer_(cursor); }
        if (!running_.load()) {
            return;
        }
        std::lock_guard lock(cursor_mutex_);
        const bool include_shape = !same_cursor_shape(cursor.shape, last_cursor_shape_);
        if (last_cursor_state_ && !include_shape &&
            cursor.visible == last_cursor_state_->visible &&
            cursor.x == last_cursor_state_->x && cursor.y == last_cursor_state_->y) {
            return;
        }
        auto generation = cursor_shape_id_;
        if (include_shape && cursor.shape) {
            ++generation;
            if (generation == 0U) { ++generation; }
        }
        // Suppress only successfully published state. A full private socket
        // must not prevent a later identical MouseSet retrying its shape or
        // final position. Serialize publication with the deduplication state.
        if (sink_.send_cursor(cursor, include_shape, cursor.shape ? generation : 0U)) {
            last_cursor_state_ = cursor;
            last_cursor_shape_ = cursor.shape;
            cursor_shape_id_ = generation;
        }
    }

    void request_lossless_ui(std::uint8_t mode) noexcept {
        {
            std::lock_guard lock(video_mutex_);
            if (mode >= 3) {
                ui_probe_.store(mode);
                if (mode >= 4) { ui_v2_.store(true); }
                if (mode >= 5) { ui_v3_.store(true); }
                if (mode >= 6) { ui_v4_.store(true); }
                if (mode >= 7) { ui_v5_.store(true); }
            }
            else {
                const bool was_enabled = ui_enabled_.exchange(mode != 0);
                if (mode == 2 || was_enabled != (mode != 0)) { pending_raw_video_.clear(); }
                if (mode == 2 || (mode == 1 && !was_enabled)) { ui_resync_.store(true); }
            }
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    // 0: neither, 1: copies, 2: copies and pixel history.
    void request_ui_copy(std::uint8_t mode) noexcept {
        {
            std::lock_guard lock(video_mutex_);
            ui_copy_.store(mode >= 1U && ui_v4_.load());
            ui_history_.store(mode >= 2U && ui_v5_.load());
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    void ui_capacity(std::uint32_t bytes_per_second) noexcept {
        {
            std::lock_guard lock(video_mutex_);
            ui_delivery_limit_ = bytes_per_second;
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    void input_activity() noexcept {
        {
            std::lock_guard lock(video_mutex_);
            ++ui_input_generation_;
            ui_input_until_ = std::chrono::steady_clock::now() + qmdp::LosslessUi::input_response;
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    void keyboard_focus(std::uint16_t x, std::uint16_t y, std::uint16_t source_width,
                        std::uint16_t source_height) noexcept {
        if (!source_width || !source_height || !ui_enabled_.load()) { return; }
        {
            std::lock_guard lock(video_mutex_);
            if (!latest_width_ || !latest_height_) { return; }
            const auto px = static_cast<std::uint32_t>(static_cast<std::uint64_t>(x) * latest_width_ / source_width);
            const auto py = static_cast<std::uint32_t>(static_cast<std::uint64_t>(y) * latest_height_ / source_height);
            const auto left = px > 256 ? px - 256 : 0U, top = py > 64 ? py - 64 : 0U;
            ui_focus_ = qmdp::LosslessUi::Region {left, top,
                std::min(768U, latest_width_ - left), std::min(128U, latest_height_ - top)};
            ui_focus_until_ = std::chrono::steady_clock::now() + 1s;
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    void ui_info_result(std::span<const std::uint8_t> payload) noexcept {
        (void) sink_.send_ui_info_result(payload);
    }

    void keyboard_activity() noexcept {
        {
            std::lock_guard lock(video_mutex_);
            ui_interactive_until_ = std::chrono::steady_clock::now() + 1s;
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    void desktop_hint(std::span<const std::uint8_t> p) noexcept {
        if (p.size() != 36U || (p[0] != 0U && p[0] != 1U && p[0] != 3U) || p[1] || p[2] || p[3]) { return; }
        const auto layout = (static_cast<std::uint64_t>(read_u32(p, 4)) << 32U) | read_u32(p, 8);
        const auto sw = read_u32(p, 12), sh = read_u32(p, 16);
        const qmdp::LosslessUi::Region area {read_u32(p, 20), read_u32(p, 24), read_u32(p, 28), read_u32(p, 32)};
        if (p[0] && (!layout || layout > ((1ULL << 53U) - 1U) || !sw || !sh || sw > 65536U || sh > 65536U)) { return; }
        if (p[0] == 3U && (!area.width || !area.height ||
            static_cast<std::uint64_t>(area.x) + area.width > sw ||
            static_cast<std::uint64_t>(area.y) + area.height > sh)) { return; }
        {
            std::lock_guard lock(video_mutex_);
            const auto now = std::chrono::steady_clock::now();
            if (layout != desktop_layout_ || sw != desktop_width_ || sh != desktop_height_) {
                desktop_changed_ = now;
                desktop_after_capture_ = latest_capture_;
                pending_raw_video_.clear();
            }
            desktop_mode_ = p[0]; desktop_layout_ = p[0] ? layout : 0;
            desktop_width_ = sw; desktop_height_ = sh; desktop_area_ = area;
            desktop_received_ = now;
            ++ui_revision_;
        }
        ui_cv_.notify_one();
    }

    void video_regions(std::uint8_t mode) noexcept {
        region_protocol_.store(true);
        if (regions_enabled_.exchange(mode == 2) != (mode == 2)) {
            std::lock_guard lock(video_mutex_);
            pending_raw_video_.clear();
        }
    }

    void reserve_ui_budget(unsigned percent) noexcept {
        ui_budget_.store(std::min(percent, 50U));
    }

    void video_backpressure(std::uint32_t milliseconds) {
        video_budget_.backpressure(qmdp::VideoBudget::Clock::now(), milliseconds);
        if (!milliseconds) {
            // A release can arrive between admission polls. Wake only the
            // budget wait; it must not bypass the normal media deadline.
            // Share the wait mutex so a notification cannot fall between
            // the predicate check and the condition-variable sleep.
            { std::lock_guard lock(video_mutex_); ++video_budget_released_; }
            video_cv_.notify_all();
        }
    }

    void submit_audio(std::span<const float> interleaved_samples, std::uint32_t sample_rate,
                      std::uint16_t channels) override {
        if (!running_.load() || sample_rate != opus_sample_rate || channels != opus_channels || !opus_) {
            return;
        }
        std::lock_guard lock(audio_mutex_);
        audio_pending_.insert(audio_pending_.end(), interleaved_samples.begin(), interleaved_samples.end());
        const auto samples = static_cast<std::size_t>(opus_samples_per_frame) * opus_channels;
        while (audio_pending_.size() >= samples) {
            std::array<unsigned char, 4096U> encoded {};
            const auto result = opus_encode_float(opus_.get(), audio_pending_.data(),
                                                  opus_samples_per_frame, encoded.data(),
                                                  static_cast<opus_int32>(encoded.size()));
            audio_pending_.erase(audio_pending_.begin(), audio_pending_.begin() +
                                 static_cast<std::ptrdiff_t>(samples));
            if (result > 0) {
                sink_.send_audio({encoded.data(), static_cast<std::size_t>(result)});
            }
        }
    }

    void request_bitrate(std::uint32_t bitrate_kbps) noexcept {
        if (bitrate_kbps >= 500U && bitrate_kbps <= 100'000U) {
            {
                std::lock_guard lock(video_mutex_);
                requested_bitrate_kbps_.store(bitrate_kbps);
                ++ui_revision_;
            }
            ui_cv_.notify_one();
        }
    }

    void request_confirmed_refresh(std::uint32_t bitrate_kbps, std::uint64_t token) noexcept {
        if (!token || bitrate_kbps < 500U || bitrate_kbps > 100'000U) { return; }
        {
            std::lock_guard lock(video_mutex_);
            if (!ui_v3_.load() || !ui_enabled_.load() || !regions_enabled_.load() ||
                    token == confirmed_refresh_token_ || token == pending_refresh_token_) { return; }
            requested_bitrate_kbps_.store(bitrate_kbps);
            pending_refresh_token_ = token;
            pending_raw_video_.clear();
            ++ui_revision_;
        }
        video_cv_.notify_one(); ui_cv_.notify_one();
    }

    void request_idr() override {
        ++keyframe_requests_;
        force_idr_ = true;
        video_cv_.notify_one();
    }

    [[nodiscard]] VideoStats video_stats() const noexcept {
        std::lock_guard lock(stats_mutex_);
        auto result = video_stats_;
        result.keyframe_requests = keyframe_requests_.load();
        return result;
    }

private:
    struct OpusDeleter {
        void operator()(OpusEncoder *encoder) const noexcept { opus_encoder_destroy(encoder); }
    };

    void ui_loop() noexcept {
        qmdp::LosslessUi ui;
        std::optional<std::chrono::steady_clock::time_point> deadline;
        std::uint64_t observed = std::numeric_limits<std::uint64_t>::max();
        std::uint64_t logged_copies = 0U;
        std::chrono::steady_clock::time_point logged_copies_at {};
        std::unique_lock lock(video_mutex_);
        while (running_.load()) {
            const auto changed = [this, &observed] {
                return !running_.load() || observed != ui_revision_;
            };
            if (deadline) { ui_cv_.wait_until(lock, *deadline, changed); }
            else { ui_cv_.wait(lock, changed); }
            if (!running_.load()) { break; }
            observed = ui_revision_;
            auto pixels = latest_bgra_;
            const auto width = latest_width_, height = latest_height_;
            const auto capture = latest_capture_;
            const auto focus = ui_focus_;
            const auto focus_until = ui_focus_until_;
            const auto input_generation = ui_input_generation_;
            const auto input_until = ui_input_until_;
            const auto delivery_limit = ui_delivery_limit_;
            const auto now = std::chrono::steady_clock::now();
            const bool desktop_fresh = desktop_mode_ && now - desktop_received_ < 3s;
            const bool desktop_stable = desktop_fresh && now - desktop_changed_ >= 120ms &&
                capture > desktop_after_capture_ && width && height &&
                static_cast<std::uint64_t>(width) * desktop_height_ == static_cast<std::uint64_t>(height) * desktop_width_;
            const auto layout = desktop_stable ? desktop_layout_ : 0;
            std::optional<qmdp::LosslessUi::Region> text_focus;
            const bool interactive = now < ui_interactive_until_;
            if (desktop_stable && desktop_mode_ == 3U) {
                const auto& a = desktop_area_;
                const auto left = (static_cast<std::uint64_t>(a.x) * width + desktop_width_ - 1U) / desktop_width_;
                const auto top = (static_cast<std::uint64_t>(a.y) * height + desktop_height_ - 1U) / desktop_height_;
                const auto right = static_cast<std::uint64_t>(a.x + a.width) * width / desktop_width_;
                const auto bottom = static_cast<std::uint64_t>(a.y + a.height) * height / desktop_height_;
                if (right > left && bottom > top) {
                    text_focus = qmdp::LosslessUi::Region {static_cast<std::uint32_t>(left), static_cast<std::uint32_t>(top),
                        static_cast<std::uint32_t>(right - left), static_cast<std::uint32_t>(bottom - top)};
                }
            }
            std::optional<std::chrono::steady_clock::time_point> hint_deadline;
            if (desktop_fresh) {
                hint_deadline = desktop_received_ + 3s;
                if (now < desktop_changed_ + 120ms) { hint_deadline = desktop_changed_ + 120ms; }
            }
            const bool enabled = ui_enabled_.load();
            const bool resync = ui_resync_.exchange(false);
            const auto probe = ui_probe_.exchange(0);
            const auto bitrate = requested_bitrate_kbps_.load();
            lock.unlock();
            // Older bridge processes never probe opcode 10 and must keep
            // receiving the original media protocol after a package upgrade.
            // A delayed reply can overlap a lower-version fallback probe.
            // Advertise the format already enabled for this connection.
            const bool retry_probe = probe && !sink_.send_ui(qmdp::LosslessUi::greeting(
                ui_v5_.load() ? 127U : ui_v4_.load() ? 63U : ui_v3_.load() ? 31U : ui_v2_.load() ? 7U : 0U));
            bool retry_update = false;
            if (retry_probe) { ui_probe_.store(probe); }
            if (!enabled) {
                ui.disable();
            } else {
                if (resync) { ui.resync(); }
                try {
                    ui.capture(ui_v2_.load() ? capture : 0);
                    ui.advanced(ui_v3_.load());
                    ui.copies(ui_copy_.load());
                    ui.history(ui_history_.load());
                    ui.input_event(input_generation, input_until);
                    ui.delivery_limit(delivery_limit);
                    ui.layout(layout, static_cast<bool>(text_focus) && interactive);
                    ui.prioritize(text_focus ? text_focus : focus, text_focus ? now + 1s : focus_until, interactive);
                    ui.update(std::move(pixels), width, height, std::chrono::steady_clock::now(),
                        bitrate, [this](std::span<const std::uint8_t> record) {
                            const bool sent = sink_.send_ui(record);
                            if (sent) { video_budget_.account_auxiliary(record.size()); }
                            return sent;
                        });
                } catch (...) {
                    // An optional exact layer cannot stop capture or video.
                    ui.resync();
                    retry_update = true;
                }
            }
            deadline = ui.next_wakeup();
            if (hint_deadline && (!deadline || *hint_deadline < *deadline)) { deadline = hint_deadline; }
            if (retry_update) { deadline = std::chrono::steady_clock::now() + 10ms; }
            if (retry_probe) {
                const auto retry = std::chrono::steady_clock::now() + 10ms;
                if (!deadline || retry < *deadline) { deadline = retry; }
            }
            const auto region = ui.motion_region();
            auto exact_mask = ui_freeze_ ? ui.exact_mask() : qmdp::LosslessUi::Mask {};
            if (ui.stats().copies != logged_copies && now - logged_copies_at >= 5s) {
                logged_copies = ui.stats().copies; logged_copies_at = now;
                std::cerr << "QSM_DIRECT_MEDIA_UI_COPY copies=" << logged_copies
                          << " tiles=" << ui.stats().copied_tiles << " freeze=" << ui_freeze_
                          << " mask=" << static_cast<bool>(exact_mask) << '\n' << std::flush;
            }
            lock.lock();
            ui_region_ = region; ui_region_width_ = width; ui_region_height_ = height;
            ui_exact_mask_ = std::move(exact_mask);
        }
    }

    static void write_all(int descriptor, std::span<const std::uint8_t> data) {
        std::size_t offset = 0U;
        while (offset < data.size()) {
            const auto written = ::write(descriptor, data.data() + offset, data.size() - offset);
            if (written > 0) {
                offset += static_cast<std::size_t>(written);
                continue;
            }
            if (written < 0 && errno == EINTR) {
                continue;
            }
            throw WorkerError("direct video encoder stopped accepting frames");
        }
    }

    void video_loop() noexcept {
        // Repeat at most at the negotiated cadence. Damage may replace the
        // latest raw picture arbitrarily often, but cannot bypass a media
        // tick. The byte budget may skip ticks before encoding; explicit
        // monotonic timestamps preserve presentation time across those gaps.
        const auto repeat_interval = std::chrono::microseconds(1'000'000U / fps_);
        auto next_frame = std::chrono::steady_clock::now();
        bool was_backpressured = false;
        std::unique_lock lock(video_mutex_);
        while (running_.load()) {
            if (!latest_bgra_) {
                video_cv_.wait(lock, [this] { return !running_.load() || latest_bgra_ != nullptr; });
                next_frame = std::chrono::steady_clock::now();
                continue;
            }
            // Do not make frame_changed_ a wake predicate here. A busy guest
            // may replace latest_bgra_ arbitrarily often, but one negotiated
            // media tick selects exactly one newest frame. The stopping
            // predicate still makes close immediate.
            (void) video_cv_.wait_until(lock, next_frame, [this] {
                return !running_.load();
            });
            if (!running_.load()) {
                break;
            }
            if (std::chrono::steady_clock::now() < next_frame) {
                continue;
            }

            // Always account complete access units before admitting another
            // raw picture. Without exact UI video keeps fixed codec quality;
            // with it the codec rate follows the path as well.
            // The latest raw scanout stays replaceable while budget drains.
            const auto tick = std::chrono::steady_clock::now();
            const auto requested_bitrate = requested_bitrate_kbps_.load();
            const auto budget_release = video_budget_released_.load();
            if (!video_budget_.ready(tick, requested_bitrate, ui_budget_.load())) {
                pending_raw_video_.clear();
                was_backpressured = true;
                (void) video_cv_.wait_until(lock, tick + repeat_interval, [this, budget_release] {
                    return !running_.load() || video_budget_released_.load() != budget_release;
                });
                continue;
            }

            // Capture jitter can place two different pictures between
            // encode ticks even when the guest is slower than our FPS cap.
            // Preserve at most two fresh pictures; congestion, recovery,
            // layout changes or a two-tick age discard that short history.
            if (was_backpressured || force_idr_.load()) { pending_raw_video_.clear(); }
            // A resumed admission consumes the current slot. Starting the
            // next slot here avoids both an extra polling tick and an
            // immediate catch-up repeat after a long pause.
            if (was_backpressured) { next_frame = tick; }
            was_backpressured = false;
            auto queued = pending_raw_video_.pop(tick, 2 * repeat_interval);
            auto source = queued ? std::move(*queued) : qmdp::CaptureFrameQueue::Frame {
                latest_bgra_, latest_capture_, latest_width_, latest_height_, tick};
            auto bgra = std::move(source.pixels);
            const auto capture = source.capture;
            auto width = source.width, height = source.height;
            VideoRegion region {static_cast<std::uint16_t>(width), static_cast<std::uint16_t>(height),
                                0, 0, static_cast<std::uint16_t>(width), static_cast<std::uint16_t>(height)};
            if (width > 16384 || height > 16384 || static_cast<std::uint64_t>(width) * height > qmdp::LosslessUi::max_pixels) {
                region.surface_width = region.surface_height = 0;
            }
            const bool region_mode = regions_enabled_.load() && ui_enabled_.load();
            // Exact tiles moved by copy commands cover their video pixels. Do
            // not spend the path re-encoding them: they keep the last encoded
            // value until the tile stops being exact. Capture stamps continue.
            if (region_mode && ui_exact_mask_ && !ui_exact_mask_->empty() && video_base_ && ui_region_width_ == width &&
                ui_region_height_ == height && video_base_->size() == bgra->size() && bgra->size() == static_cast<std::size_t>(width) * height * 4U) {
                const std::uint32_t edge = qmdp::LosslessUi::tile_edge, cols = (width + edge - 1U) / edge;
                if (ui_exact_mask_->size() == static_cast<std::size_t>(cols) * ((height + edge - 1U) / edge)) {
                    auto frozen = std::make_shared<std::vector<std::uint8_t>>(*bgra);
                    for (std::size_t i = 0; i < ui_exact_mask_->size(); ++i) {
                        if (!(*ui_exact_mask_)[i]) { continue; }
                        const auto x = static_cast<std::uint32_t>(i % cols) * edge, y = static_cast<std::uint32_t>(i / cols) * edge;
                        const auto w = std::min(edge, width - x), h = std::min(edge, height - y);
                        for (std::uint32_t row = y; row < y + h; ++row) {
                            const auto at = (static_cast<std::size_t>(row) * width + x) * 4U;
                            std::memcpy(frozen->data() + at, video_base_->data() + at, static_cast<std::size_t>(w) * 4U);
                        }
                    }
                    bgra = frozen;
                }
            }
            video_base_ = region_mode ? bgra : decltype(bgra) {};
            if (!region_mode || crop_surface_width_ != width || crop_surface_height_ != height) {
                video_envelope_.reset(); crop_surface_width_ = width; crop_surface_height_ = height;
            }
            const auto selected = region_mode
                ? video_envelope_.select(std::chrono::steady_clock::now(),
                                         ui_region_width_ == width && ui_region_height_ == height ? ui_region_ : std::nullopt,
                                         width, height, minimum_crop_width, minimum_crop_height)
                : std::nullopt;
            if (region_mode && selected) {
                const auto& area = *selected;
                const auto crop_width = area.width, crop_height = area.height;
                if (crop_width >= minimum_crop_width && crop_height >= minimum_crop_height && crop_width % 2 == 0 && crop_height % 2 == 0) {
                    auto crop = std::make_shared<std::vector<std::uint8_t>>(
                        static_cast<std::size_t>(crop_width) * crop_height * 4U);
                    for (std::uint32_t row = 0; row < crop_height; ++row) {
                        std::memcpy(crop->data() + static_cast<std::size_t>(row) * crop_width * 4U,
                            bgra->data() + (static_cast<std::size_t>(area.y + row) * width + area.x) * 4U,
                            crop_width * 4U);
                    }
                    bgra = crop; width = crop_width; height = crop_height;
                    region.x = static_cast<std::uint16_t>(area.x); region.y = static_cast<std::uint16_t>(area.y);
                    region.width = static_cast<std::uint16_t>(width); region.height = static_cast<std::uint16_t>(height);
                }
            }
            const auto refresh = pending_refresh_token_;
            if (refresh) { confirmed_refresh_token_ = refresh; }
            const auto refresh_token = confirmed_refresh_token_;
            frame_changed_ = false;
            lock.unlock();
            try {
                bool force_idr = force_idr_.exchange(false);
                // With exact UI the pixels that must stay sharp do not depend on this
                // encoder. A whole picture adapts like a plane: at a fixed target a
                // narrow path only lowers the frame rate, and each picture stays as
                // large as on an open path.
                const bool cropped = region_mode;
                const bool opening = width_ != width || height_ != height || encoder_cropped_ != cropped;
                const auto previous_access_unit_bytes = last_video_access_unit_bytes_.load();
                const auto codec_bitrate = cropped_video_rate_.update(tick, cropped,
                    requested_bitrate, video_bitrate_kbps_, opening,
                    force_idr ? 0U : previous_access_unit_bytes, refresh != 0);
                if (refresh && cropped && codec_bitrate <= std::max(500U, requested_bitrate * 70U / 100U / 50U * 50U)) {
                    force_idr = true;
                }
                const bool rate_changed = encoder_bitrate_kbps_ != codec_bitrate;
#if defined(QMDP_HAS_LIBAVCODEC)
                if (LibavVideoEncoder::supports(encoder_)) {
                    if (!libav_encoder_ || opening) {
                        close_video_process();
                        open_video_process(width, height, codec_bitrate, cropped);
                    } else if (rate_changed) {
                        libav_encoder_->set_bitrate(codec_bitrate);
                        encoder_bitrate_kbps_ = codec_bitrate;
                        force_idr = true;
                    }
                    for (auto &packet : libav_encoder_->encode(*bgra, force_idr, capture, region, refresh_token, codec_bitrate, bgra)) {
                        publish_video(packet.keyframe, packet.bytes, packet.capture, packet.region, packet.refresh_token, packet.codec_bitrate);
                    }
                } else {
#endif
                const bool fresh_encoder = video_input_ < 0 || opening || force_idr || rate_changed;
                if (fresh_encoder) {
                    close_video_process();
                    open_video_process(width, height, codec_bitrate, cropped);
                }
                remember_video_capture(capture, region, refresh_token, codec_bitrate);
                write_all(video_input_, *bgra);
                if (fresh_encoder) {
                    // The first raw video frame may not be emitted until FFmpeg
                    // sees another timestamp. Establish a decodable console
                    // picture immediately; steady-state repeats are paced.
                    remember_video_capture(capture, region, refresh_token, codec_bitrate);
                    write_all(video_input_, *bgra);
                }
#if defined(QMDP_HAS_LIBAVCODEC)
                }
#endif
                if (rate_changed) {
                    std::cerr << "QSM_DIRECT_MEDIA_CODEC_RATE encoder=" << encoder_
                              << " cropped=" << cropped << " target_kbps=" << codec_bitrate
                              << " path_kbps=" << requested_bitrate << " capture=" << capture
                              << " previous_au_bytes=" << previous_access_unit_bytes << '\n' << std::flush;
                }
            } catch (...) {
                // NVENC/VA-API/QSV can pass the startup probe but still
                // disappear after QEMU replaces a GL scanout. Do not leave
                // the worker alive with running_ false: that made every
                // additional Console subscribe to the first viewer's dead
                // shared transport. Automatic policy may recover on libx264;
                // hardware-only policy has no fallback and retains explicit
                // failure behaviour.
                if (activate_fallback_encoder()) {
                    lock.lock();
                    next_frame = std::chrono::steady_clock::now();
                    continue;
                }
                lock.lock();
                running_ = false;
                ++ui_revision_;
                video_cv_.notify_all();
                ui_cv_.notify_all();
                break;
            }
            lock.lock();
            // Keep confirmation live across the one-second reset quiet period.
            // A later ordinary estimate cannot leave the host waiting for a
            // low-rate IDR while this request silently expires after one tick.
            if (pending_refresh_token_ == refresh &&
                    (!region_mode || !encoder_cropped_ || encoder_bitrate_kbps_ <=
                     std::max(500U, requested_bitrate * 70U / 100U / 50U * 50U))) {
                pending_refresh_token_ = 0;
            }
            // Keep the media cadence measured from the preceding presentation
            // deadline, not from the end of BGRA conversion and encoding.
            // Starting a new interval after libx264 work turns a nominal
            // 60-FPS console into ~48 FPS on the reference VirGL desktop.
            // A genuine encoder stall is not allowed to create a catch-up
            // burst: it resumes from the current time and the latest-frame
            // mailbox discards obsolete damage in the meantime.
            next_frame += repeat_interval;
            const auto now = std::chrono::steady_clock::now();
            if (next_frame < now) {
                next_frame = now;
            }
        }
    }

    void observe_source_frame(std::span<const std::uint8_t> bgra) noexcept {
        constexpr std::size_t maximum_samples = 4096U;
        const auto pixels = bgra.size() / 4U;
        if (pixels == 0U) {
            return;
        }
        const auto stride = std::max<std::size_t>(1U, pixels / maximum_samples);
        std::uint64_t samples = 0U;
        std::uint64_t non_black = 0U;
        std::uint64_t luma_sum = 0U;
        std::uint8_t luma_min = 255U;
        std::uint8_t luma_max = 0U;
        std::uint8_t channel_max = 0U;
        for (std::size_t pixel = 0U; pixel < pixels; pixel += stride) {
            const auto offset = pixel * 4U;
            // qmdp::to_bgra deliberately normalises the captured surface to
            // B, G, R, A. Integer BT.601 luma is enough to distinguish an
            // all-black GL scanout from a rendered guest without retaining
            // any guest pixels in process memory or logs.
            const auto luma = static_cast<std::uint8_t>(
                (29U * bgra[offset] + 150U * bgra[offset + 1U] +
                 77U * bgra[offset + 2U]) >> 8U);
            ++samples;
            luma_sum += luma;
            luma_min = std::min(luma_min, luma);
            luma_max = std::max(luma_max, luma);
            channel_max = std::max({channel_max, bgra[offset], bgra[offset + 1U], bgra[offset + 2U]});
            if (luma > 10U) {
                ++non_black;
            }
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++video_stats_.submitted_frames;
            video_stats_.sampled_pixels += samples;
            video_stats_.non_black_pixels += non_black;
            video_stats_.luma_sum += luma_sum;
            video_stats_.luma_min = std::min(video_stats_.luma_min, luma_min);
            video_stats_.luma_max = std::max(video_stats_.luma_max, luma_max);
        }
        // Output off is exact black: every channel of every sample at most 8,
        // the consoles' former test on the decoded picture.  A dark scene
        // keeps some light.  A state the socket did not take is sent again
        // with the next frame.
        const int dark = channel_max <= 8U ? 1 : 0;
        if (dark != display_state_sent_.load() && sink_.send_display_state(dark != 0)) {
            display_state_sent_.store(dark);
        }
    }

    void open_video_process(std::uint32_t width, std::uint32_t height, std::uint32_t bitrate_kbps, bool cropped) {
        encoder_cropped_ = cropped;
#if defined(QMDP_HAS_LIBAVCODEC)
        if (LibavVideoEncoder::supports(encoder_)) {
            // Explicit I-frame requests go straight to libavcodec/NVENC.
            // Restarting an ffmpeg process for PLI pauses capture, emits a
            // bootstrap burst, and can trigger another bounded-queue overrun.
            libav_encoder_ = std::make_unique<LibavVideoEncoder>(width, height, fps_, encoder_, bitrate_kbps, vaapi_device_.value_or(""), encoder_device_, cropped);
            width_ = width;
            height_ = height;
            encoder_bitrate_kbps_ = bitrate_kbps;
            return;
        }
#endif
        int input[2] {-1, -1};
        int output[2] {-1, -1};
        if (::pipe2(input, O_CLOEXEC) < 0 || ::pipe2(output, O_CLOEXEC) < 0) {
            if (input[0] >= 0) { ::close(input[0]); ::close(input[1]); }
            if (output[0] >= 0) { ::close(output[0]); ::close(output[1]); }
            throw WorkerError("cannot create direct video encoder pipes");
        }
        const auto pid = ::fork();
        if (pid < 0) {
            ::close(input[0]); ::close(input[1]); ::close(output[0]); ::close(output[1]);
            throw WorkerError("cannot start direct video encoder");
        }
        if (pid == 0) {
            if (::dup2(input[0], STDIN_FILENO) < 0 || ::dup2(output[1], STDOUT_FILENO) < 0) {
                _exit(126);
            }
            const int null_fd = ::open("/dev/null", O_WRONLY | O_CLOEXEC);
            if (null_fd >= 0) {
                (void) ::dup2(null_fd, STDERR_FILENO);
                ::close(null_fd);
            }
            ::close(input[0]); ::close(input[1]); ::close(output[0]); ::close(output[1]);
            const std::string dimensions = std::to_string(width) + "x" + std::to_string(height);
            const std::string fps = std::to_string(fps_);
            std::vector<std::string> arguments {
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-fflags", "nobuffer",
                // FFmpeg otherwise starts a threaded demux/filter pipeline
                // with several raw frames in flight. It is throughput-friendly
                // but defeats an interactive desktop where only the newest
                // frame is useful.
                "-filter_threads", "1", "-filter_complex_threads", "1", "-thread_queue_size", "1",
                "-f", "rawvideo", "-pixel_format", "bgra", "-video_size", dimensions,
                "-framerate", fps, "-i", "pipe:0", "-an", "-c:v", encoder_, "-flags", "low_delay",
                "-b:v", std::to_string(bitrate_kbps * 1000U),
                "-maxrate", std::to_string(bitrate_kbps * 1000U),
                "-bufsize", std::to_string(qmdp::CroppedVideoRate::buffer_bits(bitrate_kbps, fps_, cropped)),
            };
            const std::string colour_filter = "scale=in_range=pc:out_range=tv:out_color_matrix=bt601";
            if (std::string_view(encoder_).ends_with("_vaapi")) {
                arguments.insert(arguments.end(), {"-vaapi_device", *vaapi_device_, "-vf", colour_filter + ",format=nv12,hwupload"});
            } else if (std::string_view(encoder_).ends_with("_qsv")) {
                arguments.insert(arguments.end(), {"-vf", colour_filter + ",format=nv12"});
            } else {
                arguments.insert(arguments.end(), {"-vf", colour_filter});
            }
            arguments.insert(arguments.end(), {"-color_range", "tv", "-colorspace", "smpte170m",
                                               "-color_primaries", "bt709", "-color_trc", "iec61966-2-1"});
            if (std::string_view(encoder_).ends_with("_nvenc")) {
                arguments.insert(arguments.end(), {"-preset", cropped ? "p4" : "p1", "-tune", "ll", "-forced-idr", "1",
                                                   "-zerolatency", "1", "-delay", "0", "-rc-lookahead", "0",
                                                   // CQ mode explicitly clears averageBitRate and vbvBufferSize
                                                   // inside FFmpeg's NVENC wrapper. Even a static desktop then
                                                   // produces huge periodic IDRs which overflow a VPN queue.
                                                   // Plain VBR retains the bounded VBV budget without
                                                   // padding an idle desktop with CBR filler NALs.
                                                   "-rc", "vbr",
                                                   "-g", std::to_string(INT_MAX), "-bf", "0"});
                if (cropped && encoder_ == "h264_nvenc") {
                    arguments.insert(arguments.end(), {"-qmin", std::to_string(cropped_qmin()), "-qmax", "32",
                                                       "-init_qpP", "32", "-init_qpI", "32", "-init_qpB", "32"});
                }
            } else if (encoder_ == "libx264") {
                // Keep software H.264 on slice, rather than frame, threads.
                // Frame threading retains several pictures before emitting the
                // first one; two slice threads are used for exactly this
                // reason.  It gives a current desktop frame to the transport
                // without sacrificing the modest parallelism needed for CPU
                // fallback.
                arguments.insert(arguments.end(), {"-threads", "2", "-thread_type", "slice", "-slices", "2",
                                                   "-preset", "ultrafast", "-tune", "zerolatency",
                                                   "-x264-params", "aud=1:keyint=infinite:scenecut=0:bframes=0:repeat-headers=1"});
            }
            // FFmpeg's NVENC default is an effectively unbounded output
            // delay. `-delay 0` above is therefore essential rather than a
            // cosmetic tuning flag. The output bitstream filter repeats the
            // encoder's extradata on every IDR, allowing a late WebRTC fanout
            // subscriber to decode its cached bootstrap frame immediately.
            if (std::string_view(encoder_).ends_with("_nvenc")) {
                arguments.insert(arguments.end(), {"-bsf:v", "dump_extra=freq=k"});
            }
            // Do not force generic AVCodecContext latency flags here: some
            // supported hardware FFmpeg builds accept the WebRTC offer but
            // reject those flags only after the encoder process has started.
            // libx264 and NVENC receive their documented low-latency knobs
            // above; other approved encoders retain their known-good defaults.
            // Every supported H.264 or HEVC encoder can emit an access-unit delimiter.
            // The packetizer uses that unambiguous boundary to keep its private
            // socket records frame-aligned; do not rely on encoder-specific
            // slice layouts or on a compatibility transport framing convention.
            // `pipe:1` otherwise uses FFmpeg's normal AVIO buffering.  That
            // can retain several video access units before the reader thread
            // sees any bytes, turning a low-latency encoder into a visibly
            // delayed desktop. Flush each complete packet into the private
            // sequenced-packet tap instead.
            arguments.insert(arguments.end(), {"-aud", "1", "-pix_fmt", "yuv420p",
                                               "-flush_packets", "1", "-f", codec_, "pipe:1"});
            std::vector<char *> argv;
            argv.reserve(arguments.size() + 1U);
            for (auto &argument : arguments) { argv.push_back(argument.data()); }
            argv.push_back(nullptr);
            ::execvp(argv.front(), argv.data());
            _exit(127);
        }
        ::close(input[0]);
        ::close(output[1]);
        video_pid_ = pid;
        video_input_ = input[1];
        video_output_ = output[0];
        width_ = width;
        height_ = height;
        encoder_bitrate_kbps_ = bitrate_kbps;
        video_reader_thread_ = std::thread(&DirectMediaAdapter::video_reader, this, video_output_);
    }

    static std::optional<std::pair<std::size_t, std::size_t>> start_code(
        std::span<const std::uint8_t> data, std::size_t begin) {
        for (std::size_t index = begin; index + 3U < data.size(); ++index) {
            if (data[index] == 0U && data[index + 1U] == 0U && data[index + 2U] == 1U) {
                return std::pair {index, 3U};
            }
            if (index + 4U <= data.size() && data[index] == 0U && data[index + 1U] == 0U &&
                data[index + 2U] == 0U && data[index + 3U] == 1U) {
                return std::pair {index, 4U};
            }
        }
        return std::nullopt;
    }

    void flush_nal(std::span<const std::uint8_t> nal, std::size_t prefix,
                   std::vector<std::uint8_t> &leading, std::vector<std::uint8_t> &access_unit,
                   bool &have_aud, bool &keyframe) noexcept {
        if (nal.size() <= prefix) {
            return;
        }
        const auto type = codec_ == "hevc"
            ? static_cast<std::uint8_t>((nal[prefix] >> 1U) & 0x3fU)
            : static_cast<std::uint8_t>(nal[prefix] & 0x1fU);
        const auto aud_type = codec_ == "hevc" ? 35U : 9U;
        if (type == aud_type) { // Access-unit delimiter.
            if (have_aud && !access_unit.empty()) {
                publish_video(keyframe, access_unit);
            }
            access_unit = std::move(leading);
            leading.clear();
            access_unit.insert(access_unit.end(), nal.begin(), nal.end());
            have_aud = true;
            keyframe = false;
            return;
        }
        if (!have_aud) {
            leading.insert(leading.end(), nal.begin(), nal.end());
            return;
        }
        access_unit.insert(access_unit.end(), nal.begin(), nal.end());
        keyframe = keyframe || (codec_ == "hevc" ? type >= 16U && type <= 23U : type == 5U);
    }

    void video_reader(int descriptor) noexcept {
        std::vector<std::uint8_t> buffer;
        std::vector<std::uint8_t> leading;
        std::vector<std::uint8_t> access_unit;
        bool have_aud = false;
        bool keyframe = false;
        std::array<std::uint8_t, 64U * 1024U> bytes {};
        const auto flush_final_access_unit = [&]() noexcept {
            const auto prefix = start_code(buffer, 0U);
            if (!prefix || prefix->first != 0U) {
                return;
            }
            // This runs only after FFmpeg has closed its stdout.  A pipe
            // becoming briefly empty is *not* an Annex-B boundary: NVENC can
            // emit a large NAL in several writes with scheduler gaps greater
            // than 2 ms. Flushing on such a gap used to split the NAL and
            // make Chrome discard otherwise received RTP frames. Steady
            // capture repeats at the negotiated FPS, so the next AUD closes
            // every live access unit with at most one frame of delay.
            flush_nal({buffer.data(), buffer.size()}, prefix->second,
                      leading, access_unit, have_aud, keyframe);
            buffer.clear();
            if (have_aud && !access_unit.empty()) {
                publish_video(keyframe, access_unit);
                access_unit.clear();
                have_aud = false;
                keyframe = false;
            }
        };
        while (true) {
            pollfd wait_for_data {.fd = descriptor, .events = POLLIN, .revents = 0};
            const auto ready = ::poll(&wait_for_data, 1, -1);
            if (ready < 0) {
                if (errno == EINTR) { continue; }
                break;
            }
            if (wait_for_data.revents & (POLLERR | POLLNVAL)) {
                break;
            }
            const auto count = ::read(descriptor, bytes.data(), bytes.size());
            if (count == 0) { break; }
            if (count < 0) {
                if (errno == EINTR) { continue; }
                break;
            }
            buffer.insert(buffer.end(), bytes.begin(), bytes.begin() + count);
            if (buffer.size() > max_access_unit_bytes * 2U) {
                buffer.clear(); leading.clear(); access_unit.clear(); have_aud = false; keyframe = false;
                continue;
            }
            while (true) {
                const auto first = start_code(buffer, 0U);
                if (!first) { buffer.clear(); break; }
                if (first->first != 0U) {
                    buffer.erase(buffer.begin(), buffer.begin() + static_cast<std::ptrdiff_t>(first->first));
                }
                const auto prefix = start_code(buffer, 0U);
                const auto next = prefix ? start_code(buffer, prefix->second) : std::nullopt;
                if (!prefix || !next) { break; }
                flush_nal({buffer.data(), next->first}, prefix->second, leading, access_unit, have_aud, keyframe);
                buffer.erase(buffer.begin(), buffer.begin() + static_cast<std::ptrdiff_t>(next->first));
            }
        }
        flush_final_access_unit();
        if (have_aud && !access_unit.empty()) {
            publish_video(keyframe, access_unit);
        }
        ::close(descriptor);
    }

    void remember_video_capture(std::uint64_t capture, const VideoRegion& region,
                                std::uint64_t refresh_token, std::uint32_t codec_bitrate) {
        std::lock_guard lock(video_capture_mutex_);
        if (video_captures_.size() >= 256) { throw WorkerError("video capture metadata overflow"); }
        video_captures_.push_back({capture, region, refresh_token, codec_bitrate});
    }

    void publish_video(bool keyframe, std::span<const std::uint8_t> access_unit,
                       std::uint64_t capture = 0, VideoRegion region = {},
                       std::uint64_t refresh_token = 0, std::uint32_t codec_bitrate = 0) noexcept {
        if (!capture) {
            std::lock_guard lock(video_capture_mutex_);
            if (!video_captures_.empty()) {
                const auto captured = video_captures_.front(); video_captures_.pop_front();
                capture = captured.capture; region = captured.region;
                refresh_token = captured.refresh_token; codec_bitrate = captured.codec_bitrate;
            }
        }
        video_budget_.account(access_unit.size());
        last_video_access_unit_bytes_.store(access_unit.size());
        if (!sink_.send_video(keyframe, access_unit, ui_v2_.load() ? capture : 0,
                region_protocol_.load() && region.surface_width && region.surface_height ? std::optional(region) : std::nullopt, refresh_token, codec_bitrate)) {
            // A local Unix socket loss invalidates the same H.264 reference
            // chain as a network loss.  The larger private buffer normally
            // avoids it, but when a busy browser peer still forces a drop,
            // make the following access unit independently decodable rather
            // than leaving macroblocks until the periodic 30-frame IDR.
            request_idr();
        }
    }

    bool activate_fallback_encoder() noexcept {
        if (!fallback_encoder_ || encoder_ == *fallback_encoder_) {
            return false;
        }
#if !defined(QMDP_HAS_LIBAVCODEC)
        return false;
#else
        const std::string previous = encoder_;
        close_video_process();
        encoder_ = *fallback_encoder_;
        av_buffer_unref(&encoder_device_);
        vaapi_device_.reset();
        // The next software access unit must be independently decodable by
        // every browser already subscribed to this shared worker.
        force_idr_ = true;
        std::cerr << "QSM_DIRECT_MEDIA_ENCODER_FALLBACK from=" << previous
                  << " to=" << encoder_ << '\n' << std::flush;
        return true;
#endif
    }

    void close_video_process() noexcept {
#if defined(QMDP_HAS_LIBAVCODEC)
        libav_encoder_.reset();
#endif
        if (video_input_ >= 0) {
            ::close(video_input_);
            video_input_ = -1;
        }
        if (video_reader_thread_.joinable()) {
            video_reader_thread_.join();
        }
        if (video_pid_ > 0) {
            int status = 0;
            const auto deadline = std::chrono::steady_clock::now() + 2s;
            while (::waitpid(video_pid_, &status, WNOHANG) == 0 && std::chrono::steady_clock::now() < deadline) {
                std::this_thread::sleep_for(10ms);
            }
            if (::waitpid(video_pid_, &status, WNOHANG) == 0) {
                (void) ::kill(video_pid_, SIGTERM);
                (void) ::waitpid(video_pid_, &status, 0);
            }
            video_pid_ = -1;
        }
        { std::lock_guard lock(video_capture_mutex_); video_captures_.clear(); }
        video_output_ = -1;
        width_ = 0U;
        height_ = 0U;
    }

    PacketSink &sink_;
    std::string codec_;
    std::string encoder_;
    std::optional<std::string> fallback_encoder_;
    bool encoder_cropped_ {};
    std::optional<std::string> vaapi_device_;
    std::uint32_t fps_ {};
    std::uint32_t video_bitrate_kbps_ {};
    std::uint32_t encoder_bitrate_kbps_ {};
    std::atomic<std::uint32_t> requested_bitrate_kbps_ {};
    std::atomic<std::uint64_t> last_video_access_unit_bytes_ {};
    qmdp::VideoBudget video_budget_;
    std::atomic<std::uint64_t> video_budget_released_ {};
    qmdp::CroppedVideoRate cropped_video_rate_;
    std::uint64_t pending_refresh_token_ {}, confirmed_refresh_token_ {};
    std::atomic<bool> ui_enabled_ {false};
    std::atomic<std::uint8_t> ui_probe_ {0};
    std::atomic<unsigned> ui_budget_ {0};
    std::atomic<bool> ui_v2_ {false};
    std::atomic<bool> ui_v3_ {false};
    std::atomic<bool> ui_v4_ {false}, ui_copy_ {false}, ui_v5_ {false}, ui_history_ {false};
    qmdp::LosslessUi::Mask ui_exact_mask_;
    // Private diagnostic: encode copied pixels instead of freezing them.
    const bool ui_freeze_ {std::getenv("QSM_DIRECT_UI_FREEZE") == nullptr || std::string_view(std::getenv("QSM_DIRECT_UI_FREEZE")) != "0"};
    std::uint32_t ui_delivery_limit_ {};
    std::uint64_t ui_input_generation_ {};
    std::chrono::steady_clock::time_point ui_input_until_ {};
    std::shared_ptr<const std::vector<std::uint8_t>> video_base_;
    std::uint64_t latest_capture_ {};
    std::mutex video_capture_mutex_;
    std::deque<CapturedVideo> video_captures_;
    std::atomic<bool> region_protocol_ {false}, regions_enabled_ {false};
    std::optional<qmdp::LosslessUi::Region> ui_region_;
    std::uint32_t ui_region_width_ {}, ui_region_height_ {};
    qmdp::VideoEnvelope video_envelope_;
    std::uint32_t crop_surface_width_ {}, crop_surface_height_ {};
    std::optional<qmdp::LosslessUi::Region> ui_focus_;
    std::chrono::steady_clock::time_point ui_focus_until_ {};
    std::chrono::steady_clock::time_point ui_interactive_until_ {}, desktop_received_ {}, desktop_changed_ {};
    std::uint64_t desktop_layout_ {}, desktop_after_capture_ {};
    std::uint32_t desktop_width_ {}, desktop_height_ {};
    std::uint8_t desktop_mode_ {};
    qmdp::LosslessUi::Region desktop_area_ {};
    std::atomic<bool> ui_resync_ {false};
    std::condition_variable ui_cv_;
    std::uint64_t ui_revision_ {};
    std::thread ui_thread_;
    std::atomic<bool> running_ {false};
    std::atomic<bool> force_idr_ {false};
    std::atomic<std::uint64_t> keyframe_requests_ {};
    std::mutex video_mutex_;
    std::condition_variable video_cv_;
    std::thread video_thread_;
    std::shared_ptr<const std::vector<std::uint8_t>> latest_bgra_;
    std::uint32_t latest_width_ {};
    std::uint32_t latest_height_ {};
    qmdp::CaptureFrameQueue pending_raw_video_;
    bool frame_changed_ {false};
#if defined(QMDP_HAS_LIBAVCODEC)
    std::unique_ptr<LibavVideoEncoder> libav_encoder_;
    AVBufferRef *encoder_device_ {};
#endif
    int video_input_ {-1};
    int video_output_ {-1};
    pid_t video_pid_ {-1};
    std::thread video_reader_thread_;
    std::uint32_t width_ {};
    std::uint32_t height_ {};
    mutable std::mutex stats_mutex_;
    VideoStats video_stats_;
    // -1 before the first frame, then the last display state the bridge took.
    std::atomic<int> display_state_sent_ {-1};
    std::mutex cursor_mutex_;
    std::function<void(const qmdp::CursorState &)> cursor_observer_;
    std::optional<qmdp::CursorState> last_cursor_state_;
    std::shared_ptr<const qmdp::CursorShape> last_cursor_shape_;
    std::uint64_t cursor_shape_id_ {};
    std::mutex audio_mutex_;
    std::unique_ptr<OpusEncoder, OpusDeleter> opus_;
    std::vector<float> audio_pending_;
};

class InputReceiver {
public:
    InputReceiver(std::string path, qmdp::DesktopSession &session,
                  DirectMediaAdapter &media, std::uint32_t fps,
                  bool allow_unsupported_ui_info, bool fixed_display = false,
                  qmdp::ConsoleInputDevices *console = nullptr)
        : path_(std::move(path)), session_(session), media_(media), fps_(fps),
          fixed_display_(fixed_display), console_(console),
          ui_info_(allow_unsupported_ui_info) {}

    ~InputReceiver() { stop(); }

    void start() {
        descriptor_ = PacketSink::connect(path_);
        // Display1's pointer mode is a capability of the emulated device;
        // it does not change as the user moves the pointer.  Querying the
        // D-Bus property for every browser mouse event put a synchronous
        // round trip in front of every SetAbsPosition call.  Determine it
        // once when the authenticated input receiver attaches, so movement
        // is one D-Bus method call rather than a Get + method call sequence.
        absolute_pointer_ = console_pointer() || session_.is_absolute_pointer();
        stopping_ = false;
        thread_ = std::thread(&InputReceiver::run, this);
    }

    void stop() noexcept {
        stopping_ = true;
        if (descriptor_ >= 0) {
            (void) ::shutdown(descriptor_, SHUT_RDWR);
        }
        if (thread_.joinable()) { thread_.join(); }
        // A browser may disappear while a mouse or key is held (notably when
        // Escape leaves browser full screen).  Display1 owns the emulated
        // input state, not the Unix peer, so merely closing this socket does
        // not synthesize the corresponding Release call in QEMU.
        release_held_input();
        if (descriptor_ >= 0) { ::close(descriptor_); descriptor_ = -1; }
    }

    void set_initial_size(std::uint32_t width, std::uint32_t height) {
        set_size(width, height, fps_);
    }

private:
    [[nodiscard]] bool console_keys() const noexcept { return console_ != nullptr && console_->has_keyboard(); }
    [[nodiscard]] bool console_pointer() const noexcept { return console_ != nullptr && console_->has_trackpad(); }

    // The console's own devices take what they can carry; the rest stays
    // with the display's Keyboard and Mouse.
    void key(std::uint16_t qnum, bool down) {
        if (console_keys()) { console_->key(qnum, down); }
        else { session_.key(qnum, down); }
    }

    void button(std::uint8_t qemu_button_number, bool down) {
        if (console_pointer()) { console_->button(qemu_button_number, down); }
        else { session_.button(qemu_button_number, down); }
    }

    static std::uint8_t qemu_button(std::uint8_t index) noexcept {
        // QEMU reserves 3/4 for wheel up/down; side/extra are 5/6.
        return index < 3U ? index : static_cast<std::uint8_t>(index + 2U);
    }

    void prioritize_keyboard() noexcept {
        media_.keyboard_activity();
        // The first key after a focus change has no exact tile of the current layout
        // to replace early, so it would otherwise wait for its video picture.
        media_.input_activity();
        const auto& point = ui_focus_pointer_ ? ui_focus_pointer_ : ui_pointer_;
        if (point) { media_.keyboard_focus((*point)[0], (*point)[1], (*point)[2], (*point)[3]); }
    }

    void set_pointer(std::uint16_t x, std::uint16_t y) {
        if (console_pointer()) { console_->point(x, y); }
        else if (absolute_pointer_) { session_.absolute_pointer(x, y); }
        else if (last_x_ && last_y_) {
            session_.relative_pointer(static_cast<std::int32_t>(x) - *last_x_,
                                      static_cast<std::int32_t>(y) - *last_y_);
        }
        last_x_ = x; last_y_ = y;
    }

    void set_size(std::uint32_t width, std::uint32_t height, std::uint32_t fps, std::uint16_t scale_percent = 100U) {
        if (width < 64U || height < 64U || width > 16'384U || height > 16'384U || fps < 10U || fps > 240U ||
            scale_percent < 100U || scale_percent > 400U) {
            return;
        }
        if (fixed_display_) {
            // A physical screen keeps its mode; the browser scales.  Answered
            // here as the display would answer an Unsupported, never asked.
            media_.ui_info_result(qmdp::encode_ui_info_result(
                qmdp::UiInfoError(qmdp::UiInfoRefusal::unsupported, "org.qsm.Direct.Error.PhysicalDisplay",
                                  "the display drives a physical screen"),
                width, height));
            return;
        }
        const bool was_supported = ui_info_.supported();
        const auto refusal = ui_info_.request([&] {
            session_.set_ui_info({.request_id = ++resize_id_, .width = width, .height = height,
                                  .refresh_millihz = fps * 1000U, .remote_scale_percent = scale_percent});
        });
        if (refusal) {
            // The display answered this size with an error reply.  It is the
            // terminal answer to this request: the browser keeps its scaled
            // view and learns why, instead of re-sending the size until the
            // decoded picture changes.  Input keeps flowing either way.
            media_.ui_info_result(qmdp::encode_ui_info_result(*refusal, width, height));
            if (was_supported) {
                std::cerr << "QSM_DIRECT_MEDIA_UI_INFO_REFUSED kind="
                          << static_cast<unsigned>(refusal->kind()) << " size=" << width << 'x'
                          << height << " error=" << refusal->name() << '\n' << std::flush;
            }
        } else if (was_supported && !ui_info_.supported()) {
            // The browser can still display and map input to the current
            // scanout. Log only a stable local diagnostic rather than a
            // D-Bus-provided error string.
            std::cerr << "QSM_DIRECT_MEDIA_UI_INFO_UNSUPPORTED fixed_scanout=yes\n" << std::flush;
        }
    }

    void release_held_input() noexcept {
        // This method runs after the receiver thread has stopped, therefore
        // it cannot race a Press from handle().  Best-effort release is the
        // safety boundary: an already disconnected Display1 peer must not
        // turn a normal console close into a process failure.
        for (std::uint8_t button = 0U; button < pressed_buttons_.size(); ++button) {
            if (!pressed_buttons_[button]) { continue; }
            try { this->button(qemu_button(button), false); } catch (...) {}
            pressed_buttons_[button] = false;
        }
        for (const auto key : pressed_keys_) {
            try { this->key(key, false); } catch (...) {}
        }
        pressed_keys_.clear();
    }

    void handle(std::span<const std::uint8_t> data) {
        if (data.size() < input_header_size || read_u32(data, 0U) != input_magic || data[4U] != input_version ||
            data.size() != input_header_size + read_u16(data, 6U)) {
            return;
        }
        const auto op = data[5U];
        const auto payload = data.subspan(input_header_size);
        if (op == input_mouse_position && (payload.size() == 8U || payload.size() == 12U)) {
            const auto x = read_u16(payload, 0U);
            const auto y = read_u16(payload, 2U);
            const auto width = read_u16(payload, 4U);
            const auto height = read_u16(payload, 6U);
            if (width == 0U || height == 0U || x >= width || y >= height) { return; }
            if (payload.size() == 12U) {
                const auto sequence = read_u32(payload, 8U);
                if (last_pointer_sequence_ && !pointer_sequence_is_newer(sequence, *last_pointer_sequence_)) {
                    return;
                }
                last_pointer_sequence_ = sequence;
            }
            ui_pointer_ = std::array{x, y, width, height};
            set_pointer(x, y);
        } else if (op == input_mouse_button && payload.size() == 2U && payload[0] >= 1U && payload[0] <= 5U &&
                   (payload[1] == 0U || payload[1] == 1U)) {
            const auto button = static_cast<std::uint8_t>(payload[0] - 1U);
            const auto down = payload[1] == 1U;
            if (down) { ui_focus_pointer_ = ui_pointer_; }
            media_.input_activity();
            this->button(qemu_button(button), down);
            pressed_buttons_[button] = down;
        } else if (op == input_mouse_action && payload.size() >= 10U && payload.size() <= 26U && payload.size() % 2U == 0U) {
            if (payload[0] < 1U || payload[0] > 5U || payload[1] > 2U) { return; }
            const auto button = static_cast<std::uint8_t>(payload[0] - 1U);
            const auto action = payload[1];
            const auto x = read_u16(payload, 2U), y = read_u16(payload, 4U);
            const auto width = read_u16(payload, 6U), height = read_u16(payload, 8U);
            if (width == 0U || height == 0U || x >= width || y >= height ||
                (action != 0U && pressed_buttons_[button])) { return; }
            std::vector<std::uint16_t> modifiers;
            for (std::size_t index = 10U; index < payload.size(); index += 2U) {
                const auto modifier = read_u16(payload, index);
                if (modifier != 29U && modifier != 42U && modifier != 54U && modifier != 56U &&
                    modifier != 0x9dU && modifier != 0xb8U && modifier != 0xdbU && modifier != 0xdcU) { return; }
                modifiers.push_back(modifier);
            }
            std::vector<std::uint16_t> added;
            for (const auto modifier : modifiers) {
                if (pressed_keys_.contains(modifier)) { continue; }
                pressed_keys_.insert(modifier); added.push_back(modifier);
                this->key(modifier, true);
            }
            ui_pointer_ = std::array{x, y, width, height};
            if (action != 0U) { ui_focus_pointer_ = ui_pointer_; }
            media_.input_activity();
            set_pointer(x, y);
            if (action == 0U) {
                if (pressed_buttons_[button]) { this->button(qemu_button(button), false); }
                pressed_buttons_[button] = false;
            } else {
                pressed_buttons_[button] = true;
                this->button(qemu_button(button), true);
                if (action == 2U) {
                    this->button(qemu_button(button), false); pressed_buttons_[button] = false;
                }
            }
            for (auto it = added.rbegin(); it != added.rend(); ++it) {
                this->key(*it, false); pressed_keys_.erase(*it);
            }
        } else if (op == input_keyboard && payload.size() == 4U && (payload[2] == 0U || payload[2] == 1U)) {
            const auto key = read_u16(payload, 0U);
            const auto down = payload[2] == 1U;
            if (down) { prioritize_keyboard(); }
            this->key(key, down);
            if (down) { pressed_keys_.insert(key); }
            else { pressed_keys_.erase(key); }
        } else if (op == input_key_tap && payload.size() >= 2U && payload.size() <= 18U && payload.size() % 2U == 0U) {
            const auto key = read_u16(payload, 0U);
            if (pressed_keys_.contains(key)) { return; }
            std::vector<std::uint16_t> modifiers;
            for (std::size_t index = 2U; index < payload.size(); index += 2U) {
                const auto modifier = read_u16(payload, index);
                if (modifier == key || (modifier != 29U && modifier != 42U && modifier != 54U && modifier != 56U &&
                    modifier != 0x9dU && modifier != 0xb8U && modifier != 0xdbU && modifier != 0xdcU)) { return; }
                modifiers.push_back(modifier);
            }
            // One complete action crosses the network and local socket.
            // Network jitter can never stretch the interval between these
            // edges and start guest-native autorepeat for a short tap.
            std::vector<std::uint16_t> added_modifiers;
            for (const auto modifier : modifiers) {
                if (pressed_keys_.contains(modifier)) { continue; }
                pressed_keys_.insert(modifier);
                added_modifiers.push_back(modifier);
                this->key(modifier, true);
            }
            prioritize_keyboard();
            pressed_keys_.insert(key);
            this->key(key, true);
            this->key(key, false);
            pressed_keys_.erase(key);
            for (auto it = added_modifiers.rbegin(); it != added_modifiers.rend(); ++it) {
                this->key(*it, false);
                pressed_keys_.erase(*it);
            }
        } else if (op == input_scroll && payload.size() == 4U) {
            media_.input_activity();
            const auto vertical = read_i16(payload, 0U);
            // Display1 represents wheel movement with QEMU's InputButton
            // numbers: 3 is wheel-up, 4 is wheel-down.  A browser WheelEvent
            // reports deltaY > 0 when the user scrolls down (content moves
            // up), which is the guest's wheel-down click.  Verified against
            // the scenario fixture: the earlier reversed mapping made a
            // browser scroll-down request wheel-up in the guest.  One
            // bounded click per browser event prevents a large DOM delta
            // from becoming an unbounded QEMU call loop.
            const auto horizontal = read_i16(payload, 2U);
            if (console_pointer()) {
                // On the clickpad a wheel step is a two-finger drag.
                console_->scroll((vertical > 0) - (vertical < 0), (horizontal > 0) - (horizontal < 0));
                return;
            }
            if (vertical != 0) {
                const auto button = static_cast<std::uint8_t>(vertical > 0 ? 4U : 3U);
                session_.button(button, true); session_.button(button, false);
            }
            if (horizontal != 0) {
                const auto button = static_cast<std::uint8_t>(horizontal > 0 ? 8U : 7U);
                session_.button(button, true); session_.button(button, false);
            }
        } else if (op == input_resize && (payload.size() == 10U || payload.size() == 12U)) {
            // An optional u16 asks for a denser screen: the percent of 96 DPI
            // that its physical size is reported at (HiDPI; 227 = 218 DPI, Retina).
            set_size(read_u32(payload, 0U), read_u32(payload, 4U), read_u16(payload, 8U),
                     payload.size() == 12U ? read_u16(payload, 10U) : 100U);
        } else if (op == input_keyframe_request && payload.empty()) {
            // The browser decoder lost H.264 reference data. The following
            // media tick publishes an independently decodable IDR instead of
            // leaving visible macroblocks until the periodic keyframe.
            media_.request_idr();
        } else if (op == input_video_bitrate && payload.size() == 4U) {
            media_.request_bitrate(read_u32(payload, 0U));
        } else if (op == input_video_refresh && payload.size() == 12U) {
            const auto token = (static_cast<std::uint64_t>(read_u32(payload, 4)) << 32U) | read_u32(payload, 8);
            media_.request_confirmed_refresh(read_u32(payload, 0), token);
        } else if (op == input_lossless_ui && payload.size() == 1U && payload[0] <= 7U) {
            media_.request_lossless_ui(payload[0]);
        } else if (op == input_ui_copy && payload.size() == 1U && payload[0] <= 2U) {
            media_.request_ui_copy(payload[0]);
        } else if (op == input_ui_capacity && payload.size() == 4U) {
            media_.ui_capacity(read_u32(payload, 0U));
        } else if (op == input_ui_budget && payload.size() == 1U && payload[0] <= 50U) {
            media_.reserve_ui_budget(payload[0]);
        } else if (op == input_video_regions && payload.size() == 1U && payload[0] <= 2U) {
            media_.video_regions(payload[0]);
        } else if (op == input_desktop_hint && payload.size() == 36U) {
            media_.desktop_hint(payload);
        } else if (op == input_video_backpressure && payload.size() == 1U && payload[0] <= 100U) {
            media_.video_backpressure(payload[0]);
        }
    }

    void run() noexcept {
        std::array<std::uint8_t, 1024U> data {};
        while (!stopping_.load()) {
            const auto received = ::recv(descriptor_, data.data(), data.size(), 0);
            if (received <= 0) { break; }
            try { handle({data.data(), static_cast<std::size_t>(received)}); }
            catch (const std::exception &) { break; }
        }
        release_held_input();
    }

    std::string path_;
    qmdp::DesktopSession &session_;
    DirectMediaAdapter &media_;
    std::uint32_t fps_ {};
    bool fixed_display_ {false};
    qmdp::ConsoleInputDevices *console_ {nullptr};
    int descriptor_ {-1};
    std::atomic<bool> stopping_ {false};
    std::thread thread_;
    std::optional<std::array<std::uint16_t, 4>> ui_pointer_, ui_focus_pointer_;
    std::optional<std::uint16_t> last_x_;
    std::optional<std::uint16_t> last_y_;
    std::optional<std::uint32_t> last_pointer_sequence_;
    std::array<bool, 5U> pressed_buttons_ {};
    std::unordered_set<std::uint16_t> pressed_keys_;
    bool absolute_pointer_ {false};
    qmdp::UiInfoRequests ui_info_;
    std::uint64_t resize_id_ {};
};

std::atomic<bool> stopping {false};
void on_signal(int) noexcept { stopping = true; }

std::string recent_error_summary(const qmdp::DesktopSession::Stats &stats) {
    if (stats.recent_errors.empty()) {
        return "none";
    }
    std::string result;
    constexpr std::size_t maximum = 160U;
    for (const unsigned char character : stats.recent_errors.back()) {
        if (result.size() >= maximum) {
            result += "...";
            break;
        }
        // The D-Bus peer owns this message. Keep the root-only diagnostic on
        // one printable journal line; it must never make an arbitrary log
        // line or terminal escape sequence.
        result += (character >= 0x20U && character <= 0x7eU) ?
            static_cast<char>(character) : '?';
    }
    return result.empty() ? "empty" : result;
}

void write_session_diagnostic(std::string_view event,
                              const qmdp::DesktopSession::Stats &stats,
                              const qmdp::QemuDbusDisplay::Stats &display,
                              const DirectMediaAdapter::VideoStats &source,
                              const PacketSink::Stats &egress) {
    const auto source_luma_mean = source.sampled_pixels == 0U ? 0U :
        source.luma_sum / source.sampled_pixels;
    const auto dmabuf_readback_mean = display.dmabuf_readback_samples == 0U ? 0U :
        display.dmabuf_readback_total_microseconds / display.dmabuf_readback_samples;
    std::cerr << "QSM_DIRECT_MEDIA_" << event
              << " encoded_frames=" << stats.encoded_frames
              << " errors=" << stats.errors
              << " display_failed=" << (stats.display_failed ? "yes" : "no")
              << " latest_frame_published=" << stats.mailbox.published
              << " latest_frame_consumed=" << stats.mailbox.consumed
              << " latest_frame_dropped=" << stats.mailbox.dropped
              << " dmabuf_readback_samples=" << display.dmabuf_readback_samples
              << " dmabuf_scanouts=" << display.dmabuf_scanouts
              << " dmabuf_updates=" << display.dmabuf_updates
              << " dmabuf_coalesced_scanouts=" << display.dmabuf_coalesced_scanouts
              << " dmabuf_readback_mean_us=" << dmabuf_readback_mean
              << " dmabuf_readback_max_us=" << display.dmabuf_readback_max_microseconds
              << " cursor_definitions=" << display.cursor_definitions
              << " cursor_moves=" << display.cursor_moves
              << " source_frames=" << source.submitted_frames
              << " idr_requests=" << source.keyframe_requests
              << " source_luma_min=" << static_cast<unsigned int>(source.luma_min)
              << " source_luma_max=" << static_cast<unsigned int>(source.luma_max)
              << " source_luma_mean=" << source_luma_mean
              << " source_nonblack_samples=" << source.non_black_pixels
              << " source_samples=" << source.sampled_pixels
              << " video_access_units=" << egress.video_access_units
              << " video_records=" << egress.video_records
              << " video_send_failures=" << egress.video_send_failures
              << " cursor_records=" << egress.cursor_records
              << " cursor_shape_records=" << egress.cursor_shape_records
              << " audio_listener=" << (display.audio_listener_active ? "active" :
                                        display.audio_registration_failures ? "failed" : "none")
              << " audio_streams=" << display.audio_inits
              << " audio_writes=" << display.audio_writes
              << " audio_frames=" << display.audio_frames
              << " audio_submissions=" << stats.audio_submissions
              << " audio_rejected=" << stats.rejected_audio_callbacks
              << " microphone=" << (display.microphone_listener_active ? "active" : "none")
              << " microphone_frames_in=" << display.microphone_frames_in
              << " microphone_frames_out=" << display.microphone_frames_out
              << " recent_error=" << recent_error_summary(stats)
              << '\n' << std::flush;
}

#ifdef QMDP_HAS_WLROOTS
// Connect to the Wayland socket of the headless compositor inside an LXC
// container.  Every component under `root` is resolved with RESOLVE_IN_ROOT,
// so absolute or `..` symlinks planted by the (untrusted) container stay inside
// the container's own tree; the final socket is opened O_PATH|O_NOFOLLOW and
// must be a socket.  The connect goes through /proc/self/fd/N, i.e. to exactly
// that inode, with no further path walk a container could race.
int connect_container_compositor(const std::string &root, const std::string &dir, std::string name) {
    const auto fail = [](const std::string &what) -> int {
        throw WorkerError("container display: " + what + ": " + std::strerror(errno));
    };
    const int root_fd = ::open(root.c_str(), O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (root_fd < 0) { return fail("cannot open container root"); }
    open_how how {};
    how.flags = O_RDONLY | O_DIRECTORY | O_CLOEXEC;
    how.resolve = RESOLVE_IN_ROOT | RESOLVE_NO_MAGICLINKS;
    int dir_fd = static_cast<int>(::syscall(SYS_openat2, root_fd, dir.c_str(), &how, sizeof how));
    if (dir_fd < 0 && errno == ENOSYS) {
        // systemd's RestrictSUIDSGID= (on the terminal service) answers
        // openat2 with ENOSYS because it cannot inspect `open_how`.  Walk the
        // path one component at a time instead, refusing every symlink: each
        // step is O_PATH|O_DIRECTORY|O_NOFOLLOW, which fails on a symlink.
        int current = ::dup(root_fd);
        std::size_t begin = 0U;
        while (current >= 0 && begin < dir.size()) {
            std::size_t end = dir.find('/', begin);
            if (end == std::string::npos) { end = dir.size(); }
            const std::string component = dir.substr(begin, end - begin);
            begin = end + 1U;
            if (component.empty()) { continue; }
            if (component == "." || component == "..") { ::close(current); current = -1; errno = EINVAL; break; }
            const int next = ::openat(current, component.c_str(), O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
            const int saved = errno;
            ::close(current);
            current = next;
            errno = saved;
        }
        if (current >= 0) {
            dir_fd = ::openat(current, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
            const int saved = errno;
            ::close(current);
            errno = saved;
        }
    }
    ::close(root_fd);
    if (dir_fd < 0) { return fail("display directory is missing (is the container session running?)"); }
    const auto valid_name = [](std::string_view candidate) {
        if (!candidate.starts_with("wayland-") || candidate.size() <= 8U || candidate.size() > 16U) { return false; }
        return std::all_of(candidate.begin() + 8, candidate.end(), [](char c) { return c >= '0' && c <= '9'; });
    };
    if (name.empty()) {
        const int list_fd = ::dup(dir_fd);
        DIR *listing = list_fd >= 0 ? ::fdopendir(list_fd) : nullptr;
        if (listing == nullptr) { ::close(dir_fd); return fail("cannot list display directory"); }
        long best = -1;
        while (const dirent *entry = ::readdir(listing)) {
            const std::string_view candidate(entry->d_name);
            struct stat meta {};
            if (!valid_name(candidate) ||
                ::fstatat(dir_fd, entry->d_name, &meta, AT_SYMLINK_NOFOLLOW) != 0 || !S_ISSOCK(meta.st_mode)) {
                continue;
            }
            const long number = std::strtol(entry->d_name + 8, nullptr, 10);
            if (best < 0 || number < best) { best = number; name = entry->d_name; }
        }
        ::closedir(listing);
        if (name.empty()) { ::close(dir_fd); errno = ENOENT; return fail("no compositor socket in display directory"); }
    } else if (!valid_name(name)) {
        ::close(dir_fd);
        throw WorkerError("container display: invalid socket name");
    }
    const int path_fd = ::openat(dir_fd, name.c_str(), O_PATH | O_NOFOLLOW | O_CLOEXEC);
    ::close(dir_fd);
    if (path_fd < 0) { return fail("cannot open compositor socket"); }
    struct stat meta {};
    if (::fstat(path_fd, &meta) != 0 || !S_ISSOCK(meta.st_mode)) {
        ::close(path_fd);
        throw WorkerError("container display: compositor endpoint is not a socket");
    }
    const int socket_fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (socket_fd < 0) { ::close(path_fd); return fail("socket"); }
    sockaddr_un address {};
    address.sun_family = AF_UNIX;
    std::snprintf(address.sun_path, sizeof address.sun_path, "/proc/self/fd/%d", path_fd);
    const int connected = ::connect(socket_fd, reinterpret_cast<const sockaddr *>(&address), sizeof address);
    const int saved = errno;
    ::close(path_fd);
    if (connected != 0) { ::close(socket_fd); errno = saved; return fail("cannot connect to compositor"); }
    return socket_fd;
}
#endif

// Leave root once all sockets are connected.  An LXC console worker talks to a
// compositor the container controls; it keeps only what it already holds
// (connected sockets and a pre-opened encoder device).
void drop_privileges(const std::string &user) {
    errno = 0;
    const passwd *account = ::getpwnam(user.c_str());
    if (account == nullptr) { throw WorkerError("--drop-privileges: unknown user " + user); }
    const uid_t uid = account->pw_uid;
    const gid_t gid = account->pw_gid;
    if (::setgroups(0, nullptr) != 0 || ::setgid(gid) != 0 || ::setuid(uid) != 0) {
        throw WorkerError(std::string("--drop-privileges failed: ") + std::strerror(errno));
    }
    ::prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0);
    if (uid != 0 && ::setuid(0) == 0) { throw WorkerError("--drop-privileges: root could be regained"); }
}

#ifdef QMDP_HAS_WLROOTS
void write_wlroots_diagnostic(std::string_view event,
                              const qmdp::DesktopSession::Stats &stats,
                              const qmdp::WlrootsDisplay::Stats &display,
                              const DirectMediaAdapter::VideoStats &source,
                              const PacketSink::Stats &egress) {
    const auto convert_mean = display.frames == 0U ? 0U : display.convert_total_microseconds / display.frames;
    std::cerr << "QSM_DIRECT_MEDIA_" << event
              << " source=wlroots"
              << " encoded_frames=" << stats.encoded_frames
              << " errors=" << stats.errors
              << " display_failed=" << (stats.display_failed ? "yes" : "no")
              << " captured_frames=" << display.frames
              << " idr_requests=" << source.keyframe_requests
              << " encoded_units=" << egress.video_access_units
              << " separate_cursor=" << display.separate_cursor
              << " cursor_images=" << display.cursor_images
              << " cursor_fallbacks=" << display.cursor_fallbacks
              << " capture_failures=" << display.capture_failures
              << " size=" << display.width << 'x' << display.height
              << " shm_format=0x" << std::hex << display.shm_format << std::dec
              << " convert_mean_us=" << convert_mean
              << " convert_max_us=" << display.convert_max_microseconds
              << " resizes_applied=" << display.resizes_applied
              << " resizes_failed=" << display.resizes_failed
              << " pointer_events=" << display.pointer_events
              << " key_events=" << display.key_events
              << " submitted_frames=" << source.submitted_frames
              << " cursor_records=" << egress.cursor_records
              << " video_records=" << egress.video_records
              << " video_send_failures=" << egress.video_send_failures
              << " audio_submissions=" << stats.audio_submissions
              << " recent_error=" << recent_error_summary(stats)
              << '\n' << std::flush;
}
#endif

using SessionDiagnostic = std::function<void(std::string_view, const qmdp::DesktopSession::Stats &)>;
using MicrophoneSink = std::function<void(std::span<const std::int16_t>)>;

int run_with_display(const Options &options, DirectMediaAdapter &media, qmdp::IQemuDisplay &display,
                     const SessionDiagnostic &diagnostic, const MicrophoneSink &microphone = {});

constexpr std::uint8_t pcm_desktop_sound = 1U;
constexpr std::uint8_t pcm_microphone = 2U;

// Reads the terminal's PCM records until stopped: desktop sound goes to the
// encoder, the microphone to the display (when it has a record stream).
class PcmReceiver {
public:
    PcmReceiver(int fd, qmdp::DesktopSession &session, MicrophoneSink microphone)
        : fd_(fd), session_(session), microphone_(std::move(microphone)) {}
    ~PcmReceiver() { stop(); }
    PcmReceiver(const PcmReceiver &) = delete;
    PcmReceiver &operator=(const PcmReceiver &) = delete;

    void start() {
        if (fd_ >= 0) {
            thread_ = std::thread([this] { loop(); });
        }
    }
    void stop() noexcept {
        stopping_ = true;
        if (thread_.joinable()) {
            thread_.join();
        }
        if (fd_ >= 0) {
            ::close(fd_);
            fd_ = -1;
        }
    }

private:
    void loop() noexcept {
        std::vector<std::uint8_t> record(65536U);
        std::vector<std::int16_t> pcm;
        std::vector<float> samples;
        while (!stopping_) {
            pollfd entry {fd_, POLLIN, 0};
            const int ready = ::poll(&entry, 1, 200);
            if (ready < 0 && errno == EINTR) {
                continue;
            }
            if (ready <= 0) {
                if (ready < 0) { return; }
                continue;
            }
            const ssize_t size = ::recv(fd_, record.data(), record.size(), 0);
            if (size <= 0) {
                return;  // the terminal closed it: the console goes on without
            }
            const std::size_t bytes = static_cast<std::size_t>(size) - 1U;
            if (size < 5 || bytes % 4U != 0U) {
                continue;
            }
            pcm.resize(bytes / 2U);
            std::memcpy(pcm.data(), record.data() + 1, bytes);  // s16le, host order on x86/arm
            try {
                if (record[0] == pcm_desktop_sound) {
                    samples.resize(pcm.size());
                    for (std::size_t index = 0; index < pcm.size(); ++index) {
                        samples[index] = static_cast<float>(pcm[index]) / 32768.0F;
                    }
                    session_.submit_audio(samples, 48000U, 2U);
                } else if (record[0] == pcm_microphone && microphone_) {
                    microphone_(pcm);
                }
            } catch (...) {
            }
        }
    }

    int fd_;
    qmdp::DesktopSession &session_;
    MicrophoneSink microphone_;
    std::atomic<bool> stopping_ {false};
    std::thread thread_;
};

int run(const Options &options) {
    PacketSink sink(options.video_socket, options.audio_socket);
    DirectMediaAdapter media(sink, options.codec, options.encoder, options.fallback_encoder,
                             options.vaapi_device, options.fps, options.video_bitrate_kbps);
    if (!options.wlroots_root.empty()) {
#ifdef QMDP_HAS_WLROOTS
        qmdp::WlrootsDisplayOptions wlroots_options;
        wlroots_options.socket_fd = connect_container_compositor(
            options.wlroots_root, options.wlroots_dir, options.wlroots_display);
        wlroots_options.max_fps = options.fps;
        qmdp::WlrootsDisplay display(std::move(wlroots_options));
        return run_with_display(options, media, display,
            [&](std::string_view event, const qmdp::DesktopSession::Stats &stats) {
                write_wlroots_diagnostic(event, stats, display.stats(), media.video_stats(), sink.stats());
            });
#else
        throw WorkerError("this media worker was built without wlroots (LXC console) capture support");
#endif
    }
    qmdp::QemuDbusOptions display_options;
    if (!options.capture_render_node.empty()) {
        display_options.capture_render_node = options.capture_render_node;
    }
    if (options.dbus_fd >= 0) {
        // Peer-to-peer (-display dbus,p2p=yes): QEMU itself is the peer, so
        // there is no bus name to address.
        display_options.p2p_fd = qmdp::UniqueFd(options.dbus_fd);
        display_options.destination.clear();
    } else {
        display_options.bus_address = options.dbus_address;
        // QEMU owns org.qemu on the VM's private bus, whether qemu-server or
        // a legacy add-on installation created that bus.
        display_options.destination = options.dbus_destination;
    }
    if (options.clipboard_fd >= 0) {
        display_options.clipboard_fd = qmdp::UniqueFd(options.clipboard_fd);
    }
    display_options.enable_audio = true;
    display_options.require_audio = false;
    display_options.pump_interval = 10ms;
    qmdp::QemuDbusDisplay display(std::move(display_options));
    return run_with_display(options, media, display,
        [&](std::string_view event, const qmdp::DesktopSession::Stats &stats) {
            write_session_diagnostic(event, stats, display.stats(), media.video_stats(), sink.stats());
        },
        [&](std::span<const std::int16_t> pcm) { display.push_microphone(pcm); });
}

int run_with_display(const Options &options, DirectMediaAdapter &media, qmdp::IQemuDisplay &display,
                     const SessionDiagnostic &diagnostic, const MicrophoneSink &microphone) {
    // The console's own keyboard and clickpad, when the terminal gave them.
    std::optional<qmdp::ConsoleInputDevices> console;
    if (options.console_keyboard_fd >= 0 || options.console_trackpad_fd >= 0) {
        console.emplace(qmdp::UniqueFd(options.console_keyboard_fd), qmdp::UniqueFd(options.console_trackpad_fd));
        if (console->has_trackpad()) {
            media.observe_cursor([&console](const qmdp::CursorState &cursor) {
                console->cursor(cursor.x, cursor.y, cursor.visible);
            });
        }
        console->start();
        std::cout << "QSM_DIRECT_CONSOLE_INPUT devices keyboard=" << (console->has_keyboard() ? "yes" : "no")
                  << " trackpad=" << (console->has_trackpad() ? "yes" : "no") << '\n' << std::flush;
    }
    // Destroyed after the session (whose display delivers MouseSet) and before
    // the devices the observer writes to.
    struct CursorObserverReset {
        DirectMediaAdapter &media;
        ~CursorObserverReset() { media.observe_cursor({}); }
    } cursor_observer_reset {media};
    qmdp::DesktopSession session(display, media, {.frame_wait = 20ms, .display_audio = options.display_audio});
    session.start();
    InputReceiver input(options.input_socket, session, media, options.fps,
                        options.allow_unsupported_ui_info, options.fixed_display,
                        console ? &*console : nullptr);
    PcmReceiver pcm(options.pcm_fd, session, microphone);
    try {
        input.start();
        pcm.start();
        if (options.initial_size) {
            input.set_initial_size(options.initial_size->width, options.initial_size->height);
        }
        if (!options.drop_privileges.empty()) {
            drop_privileges(options.drop_privileges);
        }
        std::cout << "QSM_DIRECT_MEDIA_READY codec=" << options.codec
                  << " encoder=" << options.encoder << " fps=" << options.fps << '\n' << std::flush;
        // Display1 has no reconnect protocol. A QEMU stop closes its D-Bus
        // listener; terminate this per-console worker immediately so the
        // terminal service closes the corresponding WebRTC peer and the
        // browser console window follows the VM lifecycle.
        const auto capture_deadline = std::chrono::steady_clock::now() + 3s;
        bool capture_diagnostic_written = false;
        auto next_health_diagnostic = std::chrono::steady_clock::now() + 10s;
        while (!stopping.load() && !session.display_failed()) {
            if (!capture_diagnostic_written && std::chrono::steady_clock::now() >= capture_deadline) {
                const auto stats = session.stats();
                diagnostic("CAPTURE_AFTER_3S", stats);
                capture_diagnostic_written = true;
            }
            if (std::chrono::steady_clock::now() >= next_health_diagnostic) {
                diagnostic("HEALTH", session.stats());
                next_health_diagnostic = std::chrono::steady_clock::now() + 10s;
            }
            std::this_thread::sleep_for(100ms);
        }
        diagnostic(session.display_failed() ? "DISPLAY_ENDED" : "STOPPING", session.stats());
        pcm.stop();
        input.stop();
        session.stop();
    } catch (...) {
        pcm.stop();
        input.stop();
        session.stop();
        throw;
    }
    return EXIT_SUCCESS;
}

} // namespace

#if defined(QMDP_HAS_LIBAVCODEC)
// `--encoder-check ENCODER WIDTHxHEIGHT`: two black pictures through the
// worker's own in-process encoder, the elementary stream to stdout.  The
// terminal's probe checks an encoder FFmpeg cannot run on its own this way
// (a V4L2 one, driven directly), and the stream's declared size with ffprobe.
int check_encoder(std::string_view encoder, std::string_view size) {
    const auto x = size.find('x');
    std::uint32_t width = 0, height = 0;
    if (x == std::string_view::npos ||
        std::from_chars(size.data(), size.data() + x, width).ec != std::errc {} ||
        std::from_chars(size.data() + x + 1, size.data() + size.size(), height).ec != std::errc {} ||
        width < 64U || height < 64U || width > 8192U || height > 8192U || width % 2U || height % 2U ||
        !std::string_view(encoder).ends_with("_v4l2m2m")) {
        throw WorkerError("--encoder-check takes a V4L2 encoder and an even WIDTHxHEIGHT");
    }
    LibavVideoEncoder video(width, height, 30U, std::string(encoder), 8000U);
    const std::vector<std::uint8_t> black(static_cast<std::size_t>(width) * height * 4U, 0U);
    for (int picture = 0; picture < 2; ++picture) {
        for (const auto &packet : video.encode(black, picture == 0, 0U, VideoRegion {}, 0U, 8000U)) {
            if (::write(STDOUT_FILENO, packet.bytes.data(), packet.bytes.size()) !=
                static_cast<ssize_t>(packet.bytes.size())) {
                throw WorkerError("cannot write the checked stream");
            }
        }
    }
    return EXIT_SUCCESS;
}
#endif

int main(int argc, char **argv) {
    try {
        std::signal(SIGINT, on_signal);
        std::signal(SIGTERM, on_signal);
#if defined(QMDP_HAS_LIBAVCODEC)
        if (argc == 4 && std::string_view(argv[1]) == "--encoder-check") {
            return check_encoder(argv[2], argv[3]);
        }
#endif
        return run(parse_options(argc, argv));
    } catch (const std::exception &error) {
        std::cerr << "qsm-direct-media-worker: " << error.what() << '\n';
        return EXIT_FAILURE;
    }
}
