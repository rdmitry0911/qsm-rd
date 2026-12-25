#include "qemu/qemu_dbus_display.hpp"
#include "qemu/qemu_dbus_protocol.hpp"

#ifdef QMDP_HAS_GBM
#include "capture/dmabuf_readback.hpp"
#endif

#include <algorithm>
#include <array>
#include <bit>
#include <cmath>
#include <cstddef>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <exception>
#include <fcntl.h>
#include <limits>
#include <stdexcept>
#include <string_view>
#include <vector>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

namespace qmdp {
namespace {

using namespace std::chrono_literals;

constexpr std::string_view listener_path = "/org/qemu/Display1/Listener";
constexpr std::string_view listener_interface = "org.qemu.Display1.Listener";
constexpr std::string_view map_interface = "org.qemu.Display1.Listener.Unix.Map";
constexpr std::string_view audio_path = "/org/qemu/Display1/Audio";
constexpr std::string_view audio_interface = "org.qemu.Display1.Audio";
constexpr std::string_view audio_listener_path = "/org/qemu/Display1/AudioOutListener";
constexpr std::string_view audio_listener_interface = "org.qemu.Display1.AudioOutListener";
constexpr std::string_view microphone_listener_path = "/org/qemu/Display1/AudioInListener";
constexpr std::string_view microphone_listener_interface = "org.qemu.Display1.AudioInListener";
// The browser's microphone arrives as 48 kHz stereo; keep at most this much
// queued (a slow reader must not build up latency) and trim to the target
// when a read finds more than the high mark.
constexpr std::size_t microphone_max_frames = 48000U / 4U;      // 250 ms
constexpr std::size_t microphone_high_frames = 48000U * 12U / 100U;  // 120 ms
constexpr std::size_t microphone_target_frames = 48000U * 6U / 100U; // 60 ms
constexpr std::string_view properties_interface = "org.freedesktop.DBus.Properties";
constexpr std::string_view introspect_interface = "org.freedesktop.DBus.Introspectable";
constexpr std::string_view peer_interface = "org.freedesktop.DBus.Peer";
constexpr std::string_view clipboard_path = "/org/qemu/Display1/Clipboard";
constexpr std::string_view clipboard_interface = "org.qemu.Display1.Clipboard";
constexpr const char clipboard_text_mime[] = "text/plain;charset=utf-8";
constexpr std::size_t clipboard_max_bytes = 1024U * 1024U;
constexpr std::size_t clipboard_max_line = 4U * 1024U * 1024U;

// Display1.SetUIInfo contains an EDID-like physical size as well as a pixel
// mode.  A zero physical size leaves some Wayland display managers with a
// stale scanout after a mode switch.  Publish a conventional 96-DPI virtual
// monitor so every compositor receives a complete mode description.  A
// console that asks for a denser screen (remote_scale_percent; the console
// sends 227 = 218 DPI for a Retina screen, where macOS offers its scaled
// resolutions) gets 96 DPI times that.
constexpr std::uint32_t virtual_display_dpi = 96U;

std::uint16_t physical_millimetres(std::uint32_t pixels, std::uint16_t scale_percent) noexcept {
    constexpr std::uint64_t millimetres_per_inch_times_ten = 254U;
    const auto scale = std::clamp<std::uint64_t>(scale_percent, 50U, 400U);
    const std::uint64_t numerator =
        static_cast<std::uint64_t>(pixels) * millimetres_per_inch_times_ten * 100U;
    const std::uint64_t denominator = static_cast<std::uint64_t>(virtual_display_dpi) * 10U * scale;
    const std::uint64_t rounded = (numerator + denominator / 2U) / denominator;
    return static_cast<std::uint16_t>(std::clamp<std::uint64_t>(rounded, 1U, 65535U));
}

constexpr const char listener_introspection_xml[] = R"xml(
<node>
  <interface name="org.qemu.Display1.Listener">
    <method name="Scanout"><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="ay" direction="in"/></method>
    <method name="Update"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="ay" direction="in"/></method>
    <method name="ScanoutDMABUF"><arg type="h" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="t" direction="in"/><arg type="b" direction="in"/></method>
    <method name="UpdateDMABUF"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Disable"/>
    <method name="MouseSet"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="CursorDefine"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="ay" direction="in"/></method>
    <property name="Interfaces" type="as" access="read"/>
  </interface>
  <interface name="org.qemu.Display1.Listener.Unix.Map">
    <method name="ScanoutMap"><arg type="h" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/></method>
    <method name="UpdateMap"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
    <method name="GetAll"><arg type="s" direction="in"/><arg type="a{sv}" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect"><arg type="s" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/><method name="GetMachineId"><arg type="s" direction="out"/></method>
  </interface>
</node>)xml";

constexpr const char audio_introspection_xml[] = R"xml(
<node>
  <interface name="org.qemu.Display1.AudioOutListener">
    <method name="Init"><arg type="t" direction="in"/><arg type="y" direction="in"/><arg type="b" direction="in"/><arg type="b" direction="in"/><arg type="u" direction="in"/><arg type="y" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="b" direction="in"/></method>
    <method name="Fini"><arg type="t" direction="in"/></method>
    <method name="SetEnabled"><arg type="t" direction="in"/><arg type="b" direction="in"/></method>
    <method name="SetVolume"><arg type="t" direction="in"/><arg type="b" direction="in"/><arg type="ay" direction="in"/></method>
    <method name="Write"><arg type="t" direction="in"/><arg type="ay" direction="in"/></method>
    <property name="Interfaces" type="as" access="read"/>
  </interface>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
    <method name="GetAll"><arg type="s" direction="in"/><arg type="a{sv}" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect"><arg type="s" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/><method name="GetMachineId"><arg type="s" direction="out"/></method>
  </interface>
</node>)xml";

constexpr const char microphone_introspection_xml[] = R"xml(
<node>
  <interface name="org.qemu.Display1.AudioInListener">
    <method name="Init"><arg type="t" direction="in"/><arg type="y" direction="in"/><arg type="b" direction="in"/><arg type="b" direction="in"/><arg type="u" direction="in"/><arg type="y" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="in"/><arg type="b" direction="in"/></method>
    <method name="Fini"><arg type="t" direction="in"/></method>
    <method name="SetEnabled"><arg type="t" direction="in"/><arg type="b" direction="in"/></method>
    <method name="SetVolume"><arg type="t" direction="in"/><arg type="b" direction="in"/><arg type="ay" direction="in"/></method>
    <method name="Read"><arg type="t" direction="in"/><arg type="t" direction="in"/><arg type="ay" direction="out"/></method>
    <property name="Interfaces" type="as" access="read"/>
  </interface>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
    <method name="GetAll"><arg type="s" direction="in"/><arg type="a{sv}" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect"><arg type="s" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/><method name="GetMachineId"><arg type="s" direction="out"/></method>
  </interface>
</node>)xml";

// One sample in a QEMU PCM format (the reverse of integer/floating_pcm_to_float).
void encode_pcm_sample(float value, std::uint8_t bits, bool is_signed, bool is_float,
                       bool big_endian, std::uint8_t *out) {
    value = std::clamp(value, -1.0F, 1.0F);
    const std::size_t bytes = (static_cast<std::size_t>(bits) + 7U) / 8U;
    std::uint64_t raw = 0U;
    if (is_float && bits == 32U) {
        float f = value;
        std::uint32_t u = 0U;
        std::memcpy(&u, &f, sizeof(u));
        raw = u;
    } else if (is_float && bits == 64U) {
        double d = value;
        std::memcpy(&raw, &d, sizeof(raw));
    } else {
        const double full = static_cast<double>((std::uint64_t{1} << (bits - 1U)) - 1U);
        const auto scaled = static_cast<std::int64_t>(std::lround(static_cast<double>(value) * full));
        raw = is_signed ? static_cast<std::uint64_t>(scaled)
                        : static_cast<std::uint64_t>(scaled + static_cast<std::int64_t>(full) + 1);
    }
    for (std::size_t index = 0; index < bytes; ++index) {
        const auto byte = static_cast<std::uint8_t>(raw >> (8U * index));
        out[big_endian ? bytes - 1U - index : index] = byte;
    }
}

UniqueFd duplicate_cloexec(int fd) {
    if (fd < 0) {
        throw std::invalid_argument("received invalid Unix file descriptor");
    }
    const int copy = ::fcntl(fd, F_DUPFD_CLOEXEC, 0);
    if (copy < 0) {
        throw std::system_error(errno, std::generic_category(), "duplicate D-Bus fd");
    }
    return UniqueFd(copy);
}

// A filter slot owns a reference to the sd-bus object.  `sd_bus_close()` moves
// the bus to its closed state, but a live slot can delay final destruction of
// the externally supplied transport.  QEMU keeps rendering into a registered
// Display1 listener until it observes the socket close, so explicitly shut
// down our duplicate first while the handler is still installed.  This turns
// an in-flight frame into a normal disconnect instead of an UnknownMethod
// reply from a listener whose filter has already gone away.
void shutdown_listener_transport(UniqueFd& transport) noexcept {
    if (!transport) {
        return;
    }
    while (::shutdown(transport.get(), SHUT_RDWR) < 0 && errno == EINTR) {
    }
    transport.reset();
}

int append_interfaces_variant(
    sd_bus_message *reply,
    std::span<const std::string_view> interfaces) {
    dbus::check(sd_bus_message_open_container(reply, 'v', "as"),
                "open Interfaces variant");
    dbus::check(sd_bus_message_open_container(reply, 'a', "s"),
                "open Interfaces array");
    for (const auto interface_name : interfaces) {
        const std::string stable_name(interface_name);
        dbus::check(sd_bus_message_append(reply, "s", stable_name.c_str()),
                    "append advertised interface");
    }
    dbus::check(sd_bus_message_close_container(reply), "close Interfaces array");
    dbus::check(sd_bus_message_close_container(reply), "close Interfaces variant");
    return 0;
}

std::uint64_t read_unsigned_sample(std::span<const std::uint8_t> bytes,
                                   bool big_endian) {
    std::uint64_t value = 0U;
    if (big_endian) {
        for (const auto byte : bytes) {
            value = (value << 8U) | byte;
        }
    } else {
        for (std::size_t index = 0U; index < bytes.size(); ++index) {
            value |= static_cast<std::uint64_t>(bytes[index]) << (index * 8U);
        }
    }
    return value;
}

float integer_pcm_to_float(std::span<const std::uint8_t> bytes,
                           std::uint8_t bits,
                           bool is_signed,
                           bool big_endian) {
    const auto raw = read_unsigned_sample(bytes, big_endian);
    if (bits == 0U || bits > 32U) {
        throw std::invalid_argument("unsupported integer PCM bit depth");
    }
    const std::uint64_t mask = (std::uint64_t {1U} << bits) - 1U;
    const std::uint64_t value = raw & mask;
    const double scale = static_cast<double>(std::uint64_t {1U} << (bits - 1U));
    if (is_signed) {
        const std::uint64_t sign_bit = std::uint64_t {1U} << (bits - 1U);
        const std::int64_t signed_value = (value & sign_bit) != 0U
            ? static_cast<std::int64_t>(value | ~mask)
            : static_cast<std::int64_t>(value);
        return static_cast<float>(std::clamp(
            static_cast<double>(signed_value) / scale, -1.0, 1.0));
    }
    return static_cast<float>(std::clamp(
        (static_cast<double>(value) - scale) / scale, -1.0, 1.0));
}

float floating_pcm_to_float(std::span<const std::uint8_t> bytes,
                            std::uint8_t bits,
                            bool big_endian) {
    const auto raw = read_unsigned_sample(bytes, big_endian);
    if (bits == 32U && bytes.size() == sizeof(std::uint32_t)) {
        const auto value = std::bit_cast<float>(static_cast<std::uint32_t>(raw));
        return std::isfinite(value) ? std::clamp(value, -1.0F, 1.0F) : 0.0F;
    }
    if (bits == 64U && bytes.size() == sizeof(std::uint64_t)) {
        const auto value = std::bit_cast<double>(raw);
        return std::isfinite(value)
                   ? static_cast<float>(std::clamp(value, -1.0, 1.0))
                   : 0.0F;
    }
    throw std::invalid_argument("unsupported floating-point PCM format");
}

int send_message_reply(sd_bus_message *call, dbus::Message& reply) {
    auto *bus = sd_bus_message_get_bus(call);
    if (bus == nullptr) {
        throw std::runtime_error("D-Bus call has no associated bus");
    }
    dbus::check(sd_bus_send(bus, reply.get(), nullptr), "sd_bus_send reply");
    return 1;
}

std::string machine_id() {
    constexpr std::array<const char *, 2> paths {"/etc/machine-id", "/var/lib/dbus/machine-id"};
    for (const char *path : paths) {
        FILE *file = std::fopen(path, "r");
        if (file == nullptr) {
            continue;
        }
        std::array<char, 64> buffer {};
        const char *line = std::fgets(buffer.data(), static_cast<int>(buffer.size()), file);
        std::fclose(file);
        if (line != nullptr) {
            std::string result(line);
            result.erase(std::remove(result.begin(), result.end(), '\n'), result.end());
            result.erase(std::remove(result.begin(), result.end(), '\r'), result.end());
            if (!result.empty()) {
                return result;
            }
        }
    }
    return "00000000000000000000000000000000";
}

constexpr const char clipboard_introspection_xml[] = R"xml(
<node>
  <interface name="org.qemu.Display1.Clipboard">
    <method name="Register"/>
    <method name="Unregister"/>
    <method name="Grab">
      <arg type="u" name="selection" direction="in"/>
      <arg type="u" name="serial" direction="in"/>
      <arg type="as" name="mimes" direction="in"/>
    </method>
    <method name="Release">
      <arg type="u" name="selection" direction="in"/>
    </method>
    <method name="Request">
      <arg type="u" name="selection" direction="in"/>
      <arg type="as" name="mimes" direction="in"/>
      <arg type="s" name="reply_mime" direction="out"/>
      <arg type="ay" name="data" direction="out"/>
    </method>
    <property name="Interfaces" type="as" access="read"/>
  </interface>
</node>
)xml";

std::string base64_encode(std::string_view data) {
    static constexpr char alphabet[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((data.size() + 2U) / 3U) * 4U);
    std::size_t index = 0U;
    while (index + 2U < data.size()) {
        const auto triple = (static_cast<std::uint32_t>(static_cast<unsigned char>(data[index])) << 16U) |
                            (static_cast<std::uint32_t>(static_cast<unsigned char>(data[index + 1U])) << 8U) |
                            static_cast<std::uint32_t>(static_cast<unsigned char>(data[index + 2U]));
        out.push_back(alphabet[(triple >> 18U) & 0x3FU]);
        out.push_back(alphabet[(triple >> 12U) & 0x3FU]);
        out.push_back(alphabet[(triple >> 6U) & 0x3FU]);
        out.push_back(alphabet[triple & 0x3FU]);
        index += 3U;
    }
    if (index < data.size()) {
        auto triple = static_cast<std::uint32_t>(static_cast<unsigned char>(data[index])) << 16U;
        if (index + 1U < data.size()) {
            triple |= static_cast<std::uint32_t>(static_cast<unsigned char>(data[index + 1U])) << 8U;
        }
        out.push_back(alphabet[(triple >> 18U) & 0x3FU]);
        out.push_back(alphabet[(triple >> 12U) & 0x3FU]);
        out.push_back(index + 1U < data.size() ? alphabet[(triple >> 6U) & 0x3FU] : '=');
        out.push_back('=');
    }
    return out;
}

// Strict RFC 4648 decoding; false on any malformed input.
bool base64_decode(std::string_view text, std::string& out) {
    if (text.size() % 4U != 0U) {
        return false;
    }
    auto value = [](char c) -> int {
        if (c >= 'A' && c <= 'Z') return c - 'A';
        if (c >= 'a' && c <= 'z') return c - 'a' + 26;
        if (c >= '0' && c <= '9') return c - '0' + 52;
        if (c == '+') return 62;
        if (c == '/') return 63;
        return -1;
    };
    out.clear();
    out.reserve((text.size() / 4U) * 3U);
    for (std::size_t index = 0U; index < text.size(); index += 4U) {
        const bool last = index + 4U == text.size();
        int v[4];
        int padding = 0;
        for (int k = 0; k < 4; ++k) {
            const char c = text[index + static_cast<std::size_t>(k)];
            if (c == '=' && last && k >= 2) {
                v[k] = 0;
                ++padding;
            } else if (padding != 0 || (v[k] = value(c)) < 0) {
                return false;
            }
        }
        const auto triple = (static_cast<std::uint32_t>(v[0]) << 18U) | (static_cast<std::uint32_t>(v[1]) << 12U) |
                            (static_cast<std::uint32_t>(v[2]) << 6U) | static_cast<std::uint32_t>(v[3]);
        out.push_back(static_cast<char>((triple >> 16U) & 0xFFU));
        if (padding < 2) out.push_back(static_cast<char>((triple >> 8U) & 0xFFU));
        if (padding < 1) out.push_back(static_cast<char>(triple & 0xFFU));
    }
    return true;
}

// Clipboard text must be NUL-free UTF-8 (the browser and the host side
// reject anything else as well).
bool valid_clipboard_text(std::string_view text) {
    if (text.size() > clipboard_max_bytes || text.find('\0') != std::string_view::npos) {
        return false;
    }
    std::size_t index = 0U;
    while (index < text.size()) {
        const auto c = static_cast<unsigned char>(text[index]);
        std::size_t length = c < 0x80U ? 1U : (c >> 5U) == 0x6U ? 2U : (c >> 4U) == 0xEU ? 3U
                           : (c >> 3U) == 0x1EU ? 4U : 0U;
        if (length == 0U || index + length > text.size()) {
            return false;
        }
        for (std::size_t k = 1U; k < length; ++k) {
            if ((static_cast<unsigned char>(text[index + k]) & 0xC0U) != 0x80U) {
                return false;
            }
        }
        index += length;
    }
    return true;
}

bool text_mime(std::string_view mime) {
    return mime == clipboard_text_mime || mime == "text/plain" || mime == "UTF8_STRING" ||
           mime == "TEXT" || mime == "STRING" || mime == "text/plain;charset=UTF-8";
}

}  // namespace

QemuDbusDisplay::QemuDbusDisplay(QemuDbusOptions options)
    : options_(std::move(options)) {
    if (!options_.p2p_fd && options_.bus_address.empty()) {
        throw std::invalid_argument("QEMU D-Bus address or inherited p2p fd is required");
    }
}

QemuDbusDisplay::~QemuDbusDisplay() {
    stop();
}

std::string QemuDbusDisplay::console_path() const {
    return "/org/qemu/Display1/Console_" + std::to_string(options_.console_id);
}

const char *QemuDbusDisplay::destination() const noexcept {
    return options_.destination.empty() ? nullptr : options_.destination.c_str();
}

void QemuDbusDisplay::start(QemuDisplayCallbacks callbacks) {
    std::lock_guard lifecycle_lock(lifecycle_mutex_);
    if (started_) {
        throw std::logic_error("QEMU D-Bus display is already started");
    }
    if (!callbacks.on_frame) {
        throw std::invalid_argument("QEMU display requires an on_frame callback");
    }

    callbacks_ = std::move(callbacks);
    stopping_.store(false);
    display_disabled_.store(false);

    try {
        if (options_.p2p_fd) {
            main_bus_ = dbus::Bus::p2p_client_fd(std::move(options_.p2p_fd));
        } else {
            main_bus_ = dbus::Bus::connect_address(
                options_.bus_address,
                !options_.destination.empty(),
                std::chrono::duration_cast<std::chrono::microseconds>(options_.call_timeout));
        }
        main_bus_.start();

        int sockets[2] {-1, -1};
        if (::socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sockets) < 0) {
            throw std::system_error(errno, std::generic_category(), "socketpair for QEMU listener");
        }
        UniqueFd client_fd(sockets[0]);
        UniqueFd qemu_fd(sockets[1]);

        dbus::Error error;
        dbus::Message reply;
        const std::string path = console_path();
        const int result = sd_bus_call_method(
            main_bus_.get(),
            destination(),
            path.c_str(),
            "org.qemu.Display1.Console",
            "RegisterListener",
            error.get(),
            reply.put(),
            "h",
            qemu_fd.get());
        dbus::check(result, "QEMU RegisterListener", error.get());
        qemu_fd.reset();

        peer_transport_shutdown_fd_ = duplicate_cloexec(client_fd.get());
        peer_bus_ = dbus::Bus::p2p_client_fd(std::move(client_fd));
        dbus::check(sd_bus_add_filter(peer_bus_.get(),
                                      peer_filter_slot_.put(),
                                      &QemuDbusDisplay::peer_filter,
                                      this),
                    "sd_bus_add_filter(QEMU listener)");
        peer_bus_.start();

        started_ = true;
        peer_thread_ = std::thread(&QemuDbusDisplay::peer_loop, this);
        // Only now: QEMU answers RegisterOutListener after it may have called
        // the console listener synchronously (ScanoutMap), which needs the
        // peer thread already serving it.
        if (options_.enable_audio) {
            try {
                register_audio_listener();
            } catch (const std::exception& ex) {
                // A VM without a dbus audiodev has no Audio object; say why
                // the console is silent rather than leave it to guesswork.
                std::fprintf(stderr, "QSM_DIRECT_AUDIO unavailable: %s\n", ex.what());
                {
                    std::lock_guard lock(stats_mutex_);
                    ++audio_registration_failures_;
                }
                shutdown_listener_transport(audio_transport_shutdown_fd_);
                audio_bus_.close();
                audio_filter_slot_.reset();
                {
                    std::lock_guard lock(stats_mutex_);
                    audio_listener_active_ = false;
                }
                if (options_.require_audio) {
                    throw;
                }
            } catch (...) {
                {
                    std::lock_guard lock(stats_mutex_);
                    ++audio_registration_failures_;
                }
                shutdown_listener_transport(audio_transport_shutdown_fd_);
                audio_bus_.close();
                audio_filter_slot_.reset();
                {
                    std::lock_guard lock(stats_mutex_);
                    audio_listener_active_ = false;
                }
                if (options_.require_audio) {
                    throw;
                }
            }
        }

        if (audio_bus_) {
            audio_thread_ = std::thread(&QemuDbusDisplay::audio_loop, this);
        }
        if (options_.enable_audio && audio_bus_) {
            // Optional like the output: a VM whose sound card has no input
            // (or a QEMU without one) keeps a console without microphone.
            try {
                register_microphone_listener();
                microphone_thread_ = std::thread(&QemuDbusDisplay::microphone_loop, this);
            } catch (const std::exception& ex) {
                std::fprintf(stderr, "QSM_DIRECT_MICROPHONE unavailable: %s\n", ex.what());
                shutdown_listener_transport(microphone_transport_shutdown_fd_);
                microphone_bus_.close();
                microphone_filter_slot_.reset();
            }
        }
        if (options_.clipboard_fd) {
            // Optional: a failure leaves the console without clipboard only.
            // QEMU creates its proxy for our object inside Register and
            // synchronously queries it (Properties.GetAll), blocking its main
            // loop meanwhile.  So register before anything else uses the
            // connection, and answer that query while waiting for the reply.
            try {
                std::lock_guard lock(main_bus_mutex_);
                dbus::check(sd_bus_add_filter(main_bus_.get(), clipboard_filter_slot_.put(),
                                              &QemuDbusDisplay::clipboard_filter, this),
                            "sd_bus_add_filter(clipboard)");
                dbus::Message call;
                const std::string object(clipboard_path);
                dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(), destination(),
                                                           object.c_str(), clipboard_interface.data(), "Register"),
                            "new Clipboard.Register");
                clipboard_register_state_ = 0;
                dbus::check(sd_bus_call_async(main_bus_.get(), nullptr, call.get(),
                                              &QemuDbusDisplay::clipboard_register_reply, this,
                                              10U * 1000U * 1000U),
                            "send Clipboard.Register");
                const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(12);
                while (clipboard_register_state_ == 0 && std::chrono::steady_clock::now() < deadline) {
                    if (!main_bus_.pump_once(std::chrono::milliseconds(50))) {
                        throw std::runtime_error("QEMU connection closed during Clipboard.Register");
                    }
                }
                if (clipboard_register_state_ != 1) {
                    throw std::runtime_error("QEMU refused or did not answer Clipboard.Register");
                }
                clipboard_fd_ = std::move(options_.clipboard_fd);
                clipboard_thread_ = std::thread(&QemuDbusDisplay::clipboard_loop, this);
            } catch (const std::exception& ex) {
                clipboard_filter_slot_.reset();
                options_.clipboard_fd.reset();
                std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD disabled: %s\n", ex.what());
            }
        }
    } catch (...) {
        shutdown_listener_transport(audio_transport_shutdown_fd_);
        audio_bus_.close();
        audio_filter_slot_.reset();
        shutdown_listener_transport(microphone_transport_shutdown_fd_);
        microphone_bus_.close();
        microphone_filter_slot_.reset();
        shutdown_listener_transport(peer_transport_shutdown_fd_);
        if (peer_thread_.joinable()) {  // a required audio listener failed
            stopping_.store(true);
            peer_thread_.join();
            stopping_.store(false);
        }
        peer_bus_.close();
        peer_filter_slot_.reset();
        main_bus_.close();
        callbacks_ = {};
        started_ = false;
        throw;
    }
}

void QemuDbusDisplay::stop() noexcept {
    std::unique_lock lifecycle_lock(lifecycle_mutex_);
    if (!started_) {
        return;
    }
    stopping_.store(true);
    lifecycle_lock.unlock();

    if (peer_thread_.joinable()) {
        peer_thread_.join();
    }
    if (audio_thread_.joinable()) {
        audio_thread_.join();
    }
    if (microphone_thread_.joinable()) {
        microphone_thread_.join();
    }
    if (clipboard_thread_.joinable()) {
        clipboard_thread_.join();
    }

    lifecycle_lock.lock();
    // The QEMU Display1 peer can keep scheduling asynchronous frame updates
    // until it observes its end of the socket has gone away.  Keep the filter
    // installed until the client endpoint is explicitly shut down: removing
    // it first leaves a live D-Bus connection with no object at listener_path,
    // and turns that small teardown window into a burst of UnknownMethod
    // replies from QEMU.  A slot retains an sd-bus reference, hence the
    // explicit shutdown duplicate rather than relying on final bus unref.
    shutdown_listener_transport(peer_transport_shutdown_fd_);
    peer_bus_.close();
    peer_filter_slot_.reset();

#ifdef QMDP_HAS_GBM
    pending_dmabuf_.reset();
    dmabuf_readback_.reset();
#endif
    shutdown_listener_transport(audio_transport_shutdown_fd_);
    audio_bus_.close();
    audio_filter_slot_.reset();
    {
        std::lock_guard audio_lock(audio_state_mutex_);
        audio_streams_.clear();
    }
    {
        std::lock_guard stats_lock(stats_mutex_);
        audio_listener_active_ = false;
        microphone_listener_active_ = false;
    }
    shutdown_listener_transport(microphone_transport_shutdown_fd_);
    microphone_bus_.close();
    microphone_filter_slot_.reset();
    {
        std::lock_guard microphone_lock(microphone_mutex_);
        microphone_streams_.clear();
        microphone_positions_.clear();
        microphone_samples_.clear();
    }
    {
        std::lock_guard main_lock(main_bus_mutex_);
        clipboard_filter_slot_.reset();
        main_bus_.close();
    }
    callbacks_ = {};
    started_ = false;
    lifecycle_lock.unlock();
}

void QemuDbusDisplay::ensure_started() const {
    if (!started_ || !main_bus_) {
        throw std::logic_error("QEMU D-Bus display is not started");
    }
}

void QemuDbusDisplay::set_ui_info(const ViewportRequest& request) {
    main_bus_call([&] {
        const std::uint16_t width_mm = physical_millimetres(request.width, request.remote_scale_percent);
        const std::uint16_t height_mm = physical_millimetres(request.height, request.remote_scale_percent);
        const std::int32_t xoff = 0;
        const std::int32_t yoff = 0;
        dbus::Error error;
        dbus::Message reply;
        const std::string path = console_path();
        const int result = sd_bus_call_method(
            main_bus_.get(),
            destination(),
            path.c_str(),
            "org.qemu.Display1.Console",
            "SetUIInfo",
            error.get(),
            reply.put(),
            "qqiiuu",
            static_cast<unsigned int>(width_mm),
            static_cast<unsigned int>(height_mm),
            xoff,
            yoff,
            request.width,
            request.height);
        const sd_bus_error& reply_error = error.value();
        if (result < 0 && reply_error.name != nullptr) {
            // An error reply answers this request; the connection is intact.
            throw UiInfoError(qemu_dbus::classify_ui_info_error(reply_error.name),
                              reply_error.name,
                              reply_error.message != nullptr ? reply_error.message : "");
        }
        dbus::check(result, "QEMU SetUIInfo", error.get());
    });
}

void QemuDbusDisplay::key(std::uint32_t qemu_key_number, bool pressed) {
    main_bus_send([&] {
        // The legacy USB HID keyboard consumes one edge per interrupt poll
        // (8/10 ms) and has only sixteen queued scancodes. A network burst
        // must not overflow it and lose a release. Pace locally, including
        // modifier edges, without accumulating credit while the user is idle.
        // The first edge is immediate; wlroots input has no USB pacing.
        std::this_thread::sleep_until(next_keyboard_edge_);
        dbus::Message call;
        const std::string path = console_path();
        const char *member = pressed ? "Press" : "Release";
        dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(),
                                                   destination(), path.c_str(),
                                                   "org.qemu.Display1.Keyboard", member),
                    std::string("new QEMU Keyboard.") + member);
        dbus::check(sd_bus_message_append(call.get(), "u", qemu_key_number),
                    std::string("append QEMU Keyboard.") + member);
        dbus::check(sd_bus_message_set_expect_reply(call.get(), 0),
                    std::string("mark QEMU Keyboard.") + member + " no-reply");
        dbus::check(sd_bus_send(main_bus_.get(), call.get(), nullptr),
                    std::string("send QEMU Keyboard.") + member);
        next_keyboard_edge_ = std::chrono::steady_clock::now() + std::chrono::milliseconds(10);
    });
}

void QemuDbusDisplay::button(std::uint8_t qemu_button, bool pressed) {
    main_bus_send([&] {
        dbus::Message call;
        const std::string path = console_path();
        const char *member = pressed ? "Press" : "Release";
        dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(),
                                                   destination(), path.c_str(),
                                                   "org.qemu.Display1.Mouse", member),
                    std::string("new QEMU Mouse.") + member);
        dbus::check(sd_bus_message_append(call.get(), "u",
                                          static_cast<std::uint32_t>(qemu_button)),
                    std::string("append QEMU Mouse.") + member);
        dbus::check(sd_bus_message_set_expect_reply(call.get(), 0),
                    std::string("mark QEMU Mouse.") + member + " no-reply");
        dbus::check(sd_bus_send(main_bus_.get(), call.get(), nullptr),
                    std::string("send QEMU Mouse.") + member);
    });
}

bool QemuDbusDisplay::is_absolute_pointer() {
    bool absolute = false;
    main_bus_call([&] {
        dbus::Error error;
        dbus::Message reply;
        const std::string path = console_path();
        const int result = sd_bus_call_method(
            main_bus_.get(),
            destination(),
            path.c_str(),
            "org.freedesktop.DBus.Properties",
            "Get",
            error.get(),
            reply.put(),
            "ss",
            "org.qemu.Display1.Mouse",
            "IsAbsolute");
        dbus::check(result, "QEMU Mouse.IsAbsolute", error.get());

        int value = 0;
        dbus::check(sd_bus_message_enter_container(reply.get(), 'v', "b"),
                    "read QEMU Mouse.IsAbsolute variant");
        dbus::check(sd_bus_message_read_basic(reply.get(), 'b', &value),
                    "read QEMU Mouse.IsAbsolute value");
        dbus::check(sd_bus_message_exit_container(reply.get()),
                    "finish QEMU Mouse.IsAbsolute variant");
        absolute = value != 0;
    });
    return absolute;
}

void QemuDbusDisplay::absolute_pointer(std::uint32_t x, std::uint32_t y) {
    main_bus_send([&] {
        dbus::Message call;
        const std::string path = console_path();
        dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(),
                                                   destination(), path.c_str(),
                                                   "org.qemu.Display1.Mouse",
                                                   "SetAbsPosition"),
                    "new QEMU Mouse.SetAbsPosition");
        dbus::check(sd_bus_message_append(call.get(), "uu", x, y),
                    "append QEMU Mouse.SetAbsPosition");
        dbus::check(sd_bus_message_set_expect_reply(call.get(), 0),
                    "mark QEMU Mouse.SetAbsPosition no-reply");
        dbus::check(sd_bus_send(main_bus_.get(), call.get(), nullptr),
                    "send QEMU Mouse.SetAbsPosition");
    });
}

void QemuDbusDisplay::relative_pointer(std::int32_t dx, std::int32_t dy) {
    main_bus_send([&] {
        dbus::Message call;
        const std::string path = console_path();
        dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(),
                                                   destination(), path.c_str(),
                                                   "org.qemu.Display1.Mouse", "RelMotion"),
                    "new QEMU Mouse.RelMotion");
        dbus::check(sd_bus_message_append(call.get(), "ii", dx, dy),
                    "append QEMU Mouse.RelMotion");
        dbus::check(sd_bus_message_set_expect_reply(call.get(), 0),
                    "mark QEMU Mouse.RelMotion no-reply");
        dbus::check(sd_bus_send(main_bus_.get(), call.get(), nullptr),
                    "send QEMU Mouse.RelMotion");
    });
}

int QemuDbusDisplay::peer_filter(sd_bus_message *message,
                                 void *userdata,
                                 sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    try {
        return self->handle_peer_message(message);
    } catch (const std::exception& ex) {
        self->report_error(ex.what());
        (void) sd_bus_reply_method_errorf(message,
                                          "org.qemu.Display1.Error.Failed",
                                          "%s",
                                          ex.what());
        return 1;
    } catch (...) {
        self->report_error("unknown exception in QEMU peer listener");
        (void) sd_bus_reply_method_errorf(message,
                                          "org.qemu.Display1.Error.Failed",
                                          "%s",
                                          "unknown listener failure");
        return 1;
    }
}

int QemuDbusDisplay::handle_properties(
    sd_bus_message *message,
    std::string_view object_interface,
    std::span<const std::string_view> extra_interfaces) {
    if (sd_bus_message_is_method_call(message,
                                      properties_interface.data(),
                                      "Get")) {
        const char *interface_name = nullptr;
        const char *property_name = nullptr;
        dbus::check(sd_bus_message_read(message,
                                        "ss",
                                        &interface_name,
                                        &property_name),
                    "read Properties.Get");
        if (interface_name == nullptr || property_name == nullptr ||
            std::string_view(interface_name) != object_interface ||
            std::string_view(property_name) != "Interfaces") {
            return sd_bus_reply_method_errorf(message,
                                              "org.freedesktop.DBus.Error.UnknownProperty",
                                              "Unknown property %s.%s",
                                              interface_name ? interface_name : "",
                                              property_name ? property_name : "");
        }
        dbus::Message reply;
        dbus::check(sd_bus_message_new_method_return(message, reply.put()),
                    "new Properties.Get reply");
        append_interfaces_variant(reply.get(), extra_interfaces);
        return send_message_reply(message, reply);
    }

    if (sd_bus_message_is_method_call(message,
                                      properties_interface.data(),
                                      "GetAll")) {
        const char *interface_name = nullptr;
        dbus::check(sd_bus_message_read(message, "s", &interface_name),
                    "read Properties.GetAll");
        dbus::Message reply;
        dbus::check(sd_bus_message_new_method_return(message, reply.put()),
                    "new Properties.GetAll reply");
        dbus::check(sd_bus_message_open_container(reply.get(), 'a', "{sv}"),
                    "open property dictionary");
        if (interface_name != nullptr &&
            std::string_view(interface_name) == object_interface) {
            dbus::check(sd_bus_message_open_container(reply.get(), 'e', "sv"),
                        "open Interfaces dictionary entry");
            dbus::check(sd_bus_message_append(reply.get(), "s", "Interfaces"),
                        "append Interfaces property name");
            append_interfaces_variant(reply.get(), extra_interfaces);
            dbus::check(sd_bus_message_close_container(reply.get()),
                        "close Interfaces dictionary entry");
        }
        dbus::check(sd_bus_message_close_container(reply.get()),
                    "close property dictionary");
        return send_message_reply(message, reply);
    }
    return 0;
}

int QemuDbusDisplay::handle_introspection(sd_bus_message *message,
                                          const char *xml) {
    if (!sd_bus_message_is_method_call(message,
                                       introspect_interface.data(),
                                       "Introspect")) {
        return 0;
    }
    dbus::check(sd_bus_reply_method_return(message, "s", xml),
                "reply Introspect");
    return 1;
}

int QemuDbusDisplay::handle_peer_standard(sd_bus_message *message) {
    if (sd_bus_message_is_method_call(message, peer_interface.data(), "Ping")) {
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Peer.Ping");
        return 1;
    }
    if (sd_bus_message_is_method_call(message,
                                      peer_interface.data(),
                                      "GetMachineId")) {
        const std::string id = machine_id();
        dbus::check(sd_bus_reply_method_return(message, "s", id.c_str()),
                    "reply Peer.GetMachineId");
        return 1;
    }
    return 0;
}

int QemuDbusDisplay::handle_peer_message(sd_bus_message *message) {
    const char *path = sd_bus_message_get_path(message);
    if (path == nullptr || std::string_view(path) != listener_path) {
        return 0;
    }

    constexpr std::array<std::string_view, 1U> display_extensions {
        map_interface,
    };
    if (const int handled = handle_properties(message,
                                               listener_interface,
                                               display_extensions);
        handled != 0) {
        return handled;
    }
    if (const int handled = handle_introspection(message,
                                                  listener_introspection_xml);
        handled != 0) {
        return handled;
    }
    if (const int handled = handle_peer_standard(message); handled != 0) {
        return handled;
    }

    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "Scanout")) {
#ifdef QMDP_HAS_GBM
        pending_dmabuf_.reset();
        if (dmabuf_readback_) {
            dmabuf_readback_->reset();
        }
#endif
        std::uint32_t width = 0U;
        std::uint32_t height = 0U;
        std::uint32_t stride = 0U;
        std::uint32_t format = 0U;
        dbus::check(sd_bus_message_read(message,
                                        "uuuu",
                                        &width,
                                        &height,
                                        &stride,
                                        &format),
                    "read Listener.Scanout geometry");
        const void *data = nullptr;
        std::size_t size = 0U;
        dbus::check(sd_bus_message_read_array(message, 'y', &data, &size),
                    "read Listener.Scanout data");
        publish(framebuffer_.scanout_inline(
            width,
            height,
            stride,
            format,
            {static_cast<const std::uint8_t *>(data), size}));
        {
            std::lock_guard lock(stats_mutex_);
            ++inline_scanouts_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Scanout");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "Update")) {
        std::int32_t x = 0;
        std::int32_t y = 0;
        std::int32_t width = 0;
        std::int32_t height = 0;
        std::uint32_t stride = 0U;
        std::uint32_t format = 0U;
        dbus::check(sd_bus_message_read(message,
                                        "iiiiuu",
                                        &x,
                                        &y,
                                        &width,
                                        &height,
                                        &stride,
                                        &format),
                    "read Listener.Update geometry");
        const void *data = nullptr;
        std::size_t size = 0U;
        dbus::check(sd_bus_message_read_array(message, 'y', &data, &size),
                    "read Listener.Update data");
        const auto compatibility = framebuffer_.damage_compatibility(
            x, y, width, height);
        if (compatibility == CpuFramebuffer::DamageCompatibility::awaiting_scanout ||
            compatibility == CpuFramebuffer::DamageCompatibility::out_of_bounds) {
            // QEMU can emit a text-mode update after a graphics-mode Scanout,
            // before the replacement Scanout arrives.  It is not safe to copy
            // that rectangle into the old backing store, but acknowledging it
            // lets QEMU continue to the authoritative replacement Scanout.
            {
                std::lock_guard lock(stats_mutex_);
                ++stale_geometry_update_drops_;
            }
            dbus::check(sd_bus_reply_method_return(message, ""),
                        "reply stale Update");
            return 1;
        }
        publish(framebuffer_.update_inline(
            x,
            y,
            width,
            height,
            stride,
            format,
            {static_cast<const std::uint8_t *>(data), size}));
        {
            std::lock_guard lock(stats_mutex_);
            ++inline_updates_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Update");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      map_interface.data(),
                                      "ScanoutMap")) {
#ifdef QMDP_HAS_GBM
        pending_dmabuf_.reset();
        if (dmabuf_readback_) {
            dmabuf_readback_->reset();
        }
#endif
        int fd = -1;
        std::uint32_t offset = 0U;
        std::uint32_t width = 0U;
        std::uint32_t height = 0U;
        std::uint32_t stride = 0U;
        std::uint32_t format = 0U;
        dbus::check(sd_bus_message_read(message,
                                        "huuuuu",
                                        &fd,
                                        &offset,
                                        &width,
                                        &height,
                                        &stride,
                                        &format),
                    "read Listener.Unix.Map.ScanoutMap");
        publish(framebuffer_.scanout_map(duplicate_cloexec(fd),
                                         offset,
                                         width,
                                         height,
                                         stride,
                                         format));
        {
            std::lock_guard lock(stats_mutex_);
            ++mapped_scanouts_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""), "reply ScanoutMap");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      map_interface.data(),
                                      "UpdateMap")) {
        std::int32_t x = 0;
        std::int32_t y = 0;
        std::int32_t width = 0;
        std::int32_t height = 0;
        dbus::check(sd_bus_message_read(message,
                                        "iiii",
                                        &x,
                                        &y,
                                        &width,
                                        &height),
                    "read Listener.Unix.Map.UpdateMap");
        const auto compatibility = framebuffer_.damage_compatibility(
            x, y, width, height);
        if (compatibility == CpuFramebuffer::DamageCompatibility::awaiting_scanout ||
            compatibility == CpuFramebuffer::DamageCompatibility::out_of_bounds) {
            {
                std::lock_guard lock(stats_mutex_);
                ++stale_geometry_update_drops_;
            }
            dbus::check(sd_bus_reply_method_return(message, ""),
                        "reply stale UpdateMap");
            return 1;
        }
        publish(framebuffer_.update_map(x, y, width, height));
        {
            std::lock_guard lock(stats_mutex_);
            ++mapped_updates_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""), "reply UpdateMap");
        return 1;
    }

#ifdef QMDP_HAS_GBM
    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "ScanoutDMABUF")) {
        int fd = -1;
        std::uint32_t width = 0U;
        std::uint32_t height = 0U;
        std::uint32_t stride = 0U;
        std::uint32_t fourcc = 0U;
        std::uint64_t modifier = 0U;
        int y0_top = 0;
        dbus::check(sd_bus_message_read(message,
                                        "huuuutb",
                                        &fd,
                                        &width,
                                        &height,
                                        &stride,
                                        &fourcc,
                                        &modifier,
                                        &y0_top),
                    "read Listener.ScanoutDMABUF");
        try {
            DmaBufReadback::validate_scanout(width, height, stride, fourcc);
            // QEMU follows a buffer replacement with UpdateDMABUF and holds
            // its GL producer until that update is acknowledged. Read the
            // replacement once at that boundary, rather than once per call.
            // A five-ms deadline also starts readback without a damage call.
            const auto deadline = pending_dmabuf_ ? pending_dmabuf_->deadline
                : std::chrono::steady_clock::now() + 5ms;
            pending_dmabuf_ = PendingDmaBuf {duplicate_cloexec(fd), width, height,
                stride, fourcc, modifier, y0_top != 0, deadline};
        } catch (...) {
            std::lock_guard lock(stats_mutex_);
            ++dmabuf_readback_failures_;
            throw;
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++dmabuf_scanouts_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply ScanoutDMABUF");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "UpdateDMABUF")) {
        std::int32_t x = 0;
        std::int32_t y = 0;
        std::int32_t width = 0;
        std::int32_t height = 0;
        dbus::check(sd_bus_message_read(message, "iiii", &x, &y, &width, &height),
                    "read Listener.UpdateDMABUF");
        if (pending_dmabuf_) {
            if (x < 0 || y < 0 || width <= 0 || height <= 0) {
                throw std::invalid_argument("DMA-BUF damage geometry is invalid");
            }
            if (static_cast<std::uint64_t>(x) + static_cast<std::uint64_t>(width) > pending_dmabuf_->width ||
                static_cast<std::uint64_t>(y) + static_cast<std::uint64_t>(height) > pending_dmabuf_->height) {
                {
                    std::lock_guard lock(stats_mutex_);
                    ++stale_geometry_update_drops_;
                }
                dbus::check(sd_bus_reply_method_return(message, ""), "reply stale pending UpdateDMABUF");
                return 1;
            }
            flush_dmabuf_scanout();
            {
                std::lock_guard lock(stats_mutex_);
                ++dmabuf_updates_;
                ++dmabuf_coalesced_scanouts_;
            }
            dbus::check(sd_bus_reply_method_return(message, ""), "reply coalesced UpdateDMABUF");
            return 1;
        }
        const auto compatibility = framebuffer_.damage_compatibility(x, y, width, height);
        if (compatibility == CpuFramebuffer::DamageCompatibility::awaiting_scanout ||
            compatibility == CpuFramebuffer::DamageCompatibility::out_of_bounds) {
            {
                std::lock_guard lock(stats_mutex_);
                ++stale_geometry_update_drops_;
            }
            dbus::check(sd_bus_reply_method_return(message, ""),
                        "reply stale UpdateDMABUF");
            return 1;
        }
        const auto readback_started = std::chrono::steady_clock::now();
        try {
            if (!dmabuf_readback_ || !dmabuf_readback_->active()) {
                throw std::logic_error("DMA-BUF update arrived without an active scanout");
            }
            publish(dmabuf_readback_->update(framebuffer_, x, y, width, height));
        } catch (...) {
            std::lock_guard lock(stats_mutex_);
            ++dmabuf_readback_failures_;
            throw;
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++dmabuf_updates_;
            const auto elapsed = std::chrono::duration_cast<std::chrono::microseconds>(
                std::chrono::steady_clock::now() - readback_started).count();
            ++dmabuf_readback_samples_;
            dmabuf_readback_total_microseconds_ += static_cast<std::uint64_t>(elapsed);
            dmabuf_readback_max_microseconds_ = std::max(
                dmabuf_readback_max_microseconds_, static_cast<std::uint64_t>(elapsed));
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply UpdateDMABUF");
        return 1;
    }
#endif

    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "Disable")) {
#ifdef QMDP_HAS_GBM
        pending_dmabuf_.reset();
        if (dmabuf_readback_) {
            dmabuf_readback_->reset();
        }
#endif
        framebuffer_.disable();
        display_disabled_.store(true);
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Disable");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "MouseSet")) {
        std::int32_t x = 0;
        std::int32_t y = 0;
        std::int32_t on = 0;
        dbus::check(sd_bus_message_read(message, "iii", &x, &y, &on),
                    "read Listener.MouseSet");
        framebuffer_.set_cursor_position(x, y, on != 0);
        if (callbacks_.on_cursor) {
            callbacks_.on_cursor(framebuffer_.cursor_state());
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++cursor_moves_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""), "reply MouseSet");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "CursorDefine")) {
        std::int32_t width = 0;
        std::int32_t height = 0;
        std::int32_t hot_x = 0;
        std::int32_t hot_y = 0;
        dbus::check(sd_bus_message_read(message,
                                        "iiii",
                                        &width,
                                        &height,
                                        &hot_x,
                                        &hot_y),
                    "read Listener.CursorDefine geometry");
        const void *data = nullptr;
        std::size_t size = 0U;
        dbus::check(sd_bus_message_read_array(message, 'y', &data, &size),
                    "read Listener.CursorDefine data");
        framebuffer_.set_cursor_shape(
            width,
            height,
            hot_x,
            hot_y,
            {static_cast<const std::uint8_t *>(data), size});
        if (callbacks_.on_cursor) {
            callbacks_.on_cursor(framebuffer_.cursor_state());
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++cursor_definitions_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""), "reply CursorDefine");
        return 1;
    }

#ifndef QMDP_HAS_GBM
    if (sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "ScanoutDMABUF") ||
        sd_bus_message_is_method_call(message,
                                      listener_interface.data(),
                                      "UpdateDMABUF")) {
        {
            std::lock_guard lock(stats_mutex_);
            ++unsupported_dmabuf_messages_;
        }
        return sd_bus_reply_method_errorf(
            message,
            "org.qemu.Display1.Error.NotSupported",
            "%s",
            "DMA-BUF capture is not enabled in the CPU-first MVP");
    }
#endif

    return 0;
}


void QemuDbusDisplay::register_listener(const char *method, dbus::Bus& bus, UniqueFd& shutdown_fd,
                                        dbus::Slot& filter_slot, sd_bus_message_handler_t filter) {
    int sockets[2] {-1, -1};
    if (::socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sockets) < 0) {
        throw std::system_error(errno,
                                std::generic_category(),
                                "socketpair for QEMU audio listener");
    }
    UniqueFd client_fd(sockets[0]);
    UniqueFd qemu_fd(sockets[1]);

    // QEMU authenticates the listener connection inside its Register*Listener
    // handler (g_dbus_connection_new_sync), blocking its main loop until the
    // handshake completes.  So our end must be open and answering while the
    // call is pending: start it first, send the call asynchronously and pump
    // both connections until the reply (a plain blocking call times out).
    shutdown_fd = duplicate_cloexec(client_fd.get());
    bus = dbus::Bus::p2p_client_fd(std::move(client_fd));
    dbus::check(sd_bus_add_filter(bus.get(), filter_slot.put(), filter, this),
                "sd_bus_add_filter(QEMU audio listener)");
    bus.start();

    dbus::Message call;
    dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(), destination(),
                                               audio_path.data(), audio_interface.data(), method),
                "new Audio listener registration");
    dbus::check(sd_bus_message_append(call.get(), "h", qemu_fd.get()),
                "append Audio listener registration");
    audio_register_state_ = 0;
    audio_register_error_.clear();
    dbus::check(sd_bus_call_async(main_bus_.get(), nullptr, call.get(),
                                  &QemuDbusDisplay::audio_register_reply, this,
                                  10U * 1000U * 1000U),
                "send Audio listener registration");
    qemu_fd.reset();  // the queued message holds its own duplicate
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(12);
    while (audio_register_state_ == 0 && std::chrono::steady_clock::now() < deadline) {
        if (!main_bus_.pump_once(std::chrono::milliseconds(5)) ||
            !bus.pump_once(std::chrono::milliseconds(5))) {
            throw std::runtime_error(std::string("QEMU connection closed during ") + method);
        }
    }
    if (audio_register_state_ != 1) {
        throw std::runtime_error(std::string("QEMU ") + method + ": " +
                                 (audio_register_error_.empty() ? std::string("no answer")
                                                                : audio_register_error_));
    }
}

void QemuDbusDisplay::register_audio_listener() {
    register_listener("RegisterOutListener", audio_bus_, audio_transport_shutdown_fd_,
                      audio_filter_slot_, &QemuDbusDisplay::audio_filter);
    std::lock_guard lock(stats_mutex_);
    audio_listener_registered_ = true;
    audio_listener_active_ = true;
}

void QemuDbusDisplay::register_microphone_listener() {
    register_listener("RegisterInListener", microphone_bus_, microphone_transport_shutdown_fd_,
                      microphone_filter_slot_, &QemuDbusDisplay::microphone_filter);
    std::lock_guard lock(stats_mutex_);
    microphone_listener_active_ = true;
}

int QemuDbusDisplay::audio_register_reply(sd_bus_message *message, void *userdata, sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    const sd_bus_error *error = sd_bus_message_get_error(message);
    if (error != nullptr) {
        self->audio_register_error_ = error->message ? error->message : (error->name ? error->name : "error");
        self->audio_register_state_ = 2;
    } else {
        self->audio_register_state_ = 1;
    }
    return 0;
}

int QemuDbusDisplay::audio_filter(sd_bus_message *message,
                                  void *userdata,
                                  sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    try {
        return self->handle_audio_message(message);
    } catch (const std::exception& ex) {
        self->report_error(std::string("QEMU audio listener: ") + ex.what());
        (void) sd_bus_reply_method_errorf(message,
                                          "org.qemu.Display1.Error.Failed",
                                          "%s",
                                          ex.what());
        return 1;
    } catch (...) {
        self->report_error("unknown exception in QEMU audio listener");
        (void) sd_bus_reply_method_errorf(message,
                                          "org.qemu.Display1.Error.Failed",
                                          "%s",
                                          "unknown audio listener failure");
        return 1;
    }
}

int QemuDbusDisplay::handle_audio_message(sd_bus_message *message) {
    const char *path = sd_bus_message_get_path(message);
    if (path == nullptr || std::string_view(path) != audio_listener_path) {
        return 0;
    }

    constexpr std::array<std::string_view, 0U> no_extensions {};
    if (const int handled = handle_properties(message,
                                               audio_listener_interface,
                                               no_extensions);
        handled != 0) {
        return handled;
    }
    if (const int handled = handle_introspection(message,
                                                  audio_introspection_xml);
        handled != 0) {
        return handled;
    }
    if (const int handled = handle_peer_standard(message); handled != 0) {
        return handled;
    }

    if (sd_bus_message_is_method_call(message,
                                      audio_listener_interface.data(),
                                      "Init")) {
        AudioStreamState state;
        int is_signed = 0;
        int is_float = 0;
        int big_endian = 0;
        dbus::check(sd_bus_message_read(message,
                                        "tybbuyuub",
                                        &state.id,
                                        &state.bits,
                                        &is_signed,
                                        &is_float,
                                        &state.sample_rate,
                                        &state.channels,
                                        &state.bytes_per_frame,
                                        &state.bytes_per_second,
                                        &big_endian),
                    "read AudioOutListener.Init");
        state.is_signed = is_signed != 0;
        state.is_float = is_float != 0;
        state.big_endian = big_endian != 0;
        state.enabled = false;
        state.muted = false;

        const std::uint32_t sample_bytes =
            (static_cast<std::uint32_t>(state.bits) + 7U) / 8U;
        if (state.id == 0U || state.bits == 0U || state.sample_rate == 0U ||
            state.channels == 0U || state.bytes_per_frame == 0U ||
            sample_bytes == 0U ||
            static_cast<std::uint64_t>(sample_bytes) * state.channels >
                state.bytes_per_frame ||
            (state.is_float && state.bits != 32U && state.bits != 64U) ||
            (!state.is_float && state.bits > 32U)) {
            return sd_bus_reply_method_errorf(
                message,
                "org.qemu.Display1.Error.InvalidAudioFormat",
                "%s",
                "unsupported or internally inconsistent PCM format");
        }
        state.volume.assign(state.channels, 255U);
        {
            std::lock_guard lock(audio_state_mutex_);
            audio_streams_.insert_or_assign(state.id, std::move(state));
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++audio_inits_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply AudioOutListener.Init");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      audio_listener_interface.data(),
                                      "Fini")) {
        std::uint64_t id = 0U;
        dbus::check(sd_bus_message_read(message, "t", &id),
                    "read AudioOutListener.Fini");
        {
            std::lock_guard lock(audio_state_mutex_);
            audio_streams_.erase(id);
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++audio_stream_finishes_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply AudioOutListener.Fini");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      audio_listener_interface.data(),
                                      "SetEnabled")) {
        std::uint64_t id = 0U;
        int enabled = 0;
        dbus::check(sd_bus_message_read(message, "tb", &id, &enabled),
                    "read AudioOutListener.SetEnabled");
        {
            std::lock_guard lock(audio_state_mutex_);
            const auto stream = audio_streams_.find(id);
            if (stream == audio_streams_.end()) {
                return sd_bus_reply_method_errorf(
                    message,
                    "org.qemu.Display1.Error.UnknownAudioStream",
                    "Unknown audio stream %llu",
                    static_cast<unsigned long long>(id));
            }
            stream->second.enabled = enabled != 0;
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++audio_enable_changes_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply AudioOutListener.SetEnabled");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      audio_listener_interface.data(),
                                      "SetVolume")) {
        std::uint64_t id = 0U;
        int muted = 0;
        dbus::check(sd_bus_message_read(message, "tb", &id, &muted),
                    "read AudioOutListener.SetVolume header");
        const void *volume_data = nullptr;
        std::size_t volume_size = 0U;
        dbus::check(sd_bus_message_read_array(message,
                                              'y',
                                              &volume_data,
                                              &volume_size),
                    "read AudioOutListener.SetVolume values");
        {
            std::lock_guard lock(audio_state_mutex_);
            const auto stream = audio_streams_.find(id);
            if (stream == audio_streams_.end()) {
                return sd_bus_reply_method_errorf(
                    message,
                    "org.qemu.Display1.Error.UnknownAudioStream",
                    "Unknown audio stream %llu",
                    static_cast<unsigned long long>(id));
            }
            stream->second.muted = muted != 0;
            const auto *bytes = static_cast<const std::uint8_t *>(volume_data);
            stream->second.volume.assign(bytes, bytes + volume_size);
            if (stream->second.volume.size() < stream->second.channels) {
                stream->second.volume.resize(stream->second.channels, 255U);
            }
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++audio_volume_changes_;
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply AudioOutListener.SetVolume");
        return 1;
    }

    if (sd_bus_message_is_method_call(message,
                                      audio_listener_interface.data(),
                                      "Write")) {
        std::uint64_t id = 0U;
        dbus::check(sd_bus_message_read(message, "t", &id),
                    "read AudioOutListener.Write stream id");
        const void *pcm_data = nullptr;
        std::size_t pcm_size = 0U;
        dbus::check(sd_bus_message_read_array(message, 'y', &pcm_data, &pcm_size),
                    "read AudioOutListener.Write data");

        AudioStreamState state;
        {
            std::lock_guard lock(audio_state_mutex_);
            const auto stream = audio_streams_.find(id);
            if (stream == audio_streams_.end()) {
                return sd_bus_reply_method_errorf(
                    message,
                    "org.qemu.Display1.Error.UnknownAudioStream",
                    "Unknown audio stream %llu",
                    static_cast<unsigned long long>(id));
            }
            state = stream->second;
        }
        if (pcm_size % state.bytes_per_frame != 0U) {
            return sd_bus_reply_method_errorf(
                message,
                "org.qemu.Display1.Error.InvalidAudioData",
                "%s",
                "PCM byte count is not a whole number of frames");
        }

        const auto *pcm = static_cast<const std::uint8_t *>(pcm_data);
        const std::size_t frame_count = pcm_size / state.bytes_per_frame;
        const std::size_t sample_count = frame_count * state.channels;
        const std::size_t sample_bytes =
            (static_cast<std::size_t>(state.bits) + 7U) / 8U;
        std::vector<float> samples(sample_count, 0.0F);
        if (state.enabled && !state.muted) {
            for (std::size_t frame_index = 0U;
                 frame_index < frame_count;
                 ++frame_index) {
                const std::size_t frame_offset =
                    frame_index * state.bytes_per_frame;
                for (std::size_t channel = 0U;
                     channel < state.channels;
                     ++channel) {
                    const std::size_t sample_offset =
                        frame_offset + channel * sample_bytes;
                    const std::span<const std::uint8_t> encoded(
                        pcm + sample_offset,
                        sample_bytes);
                    float value = state.is_float
                        ? floating_pcm_to_float(encoded,
                                                state.bits,
                                                state.big_endian)
                        : integer_pcm_to_float(encoded,
                                               state.bits,
                                               state.is_signed,
                                               state.big_endian);
                    const std::uint8_t volume = channel < state.volume.size()
                        ? state.volume[channel]
                        : 255U;
                    value *= static_cast<float>(volume) / 255.0F;
                    samples[frame_index * state.channels + channel] = value;
                }
            }
        }

        if (state.enabled && callbacks_.on_audio && !samples.empty()) {
            callbacks_.on_audio(samples, state.sample_rate, state.channels);
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++audio_writes_;
            audio_bytes_ += pcm_size;
            if (state.enabled) {
                audio_frames_ += frame_count;
            }
        }
        dbus::check(sd_bus_reply_method_return(message, ""),
                    "reply AudioOutListener.Write");
        return 1;
    }

    return 0;
}

void QemuDbusDisplay::audio_loop() noexcept {
    try {
        const auto interval = std::chrono::duration_cast<std::chrono::microseconds>(
            options_.pump_interval);
        while (!stopping_.load()) {
            if (!audio_bus_.pump_once(interval)) {
                if (!stopping_.load()) {
                    report_error("QEMU audio listener connection closed");
                }
                break;
            }
        }
    } catch (const std::exception& ex) {
        if (!stopping_.load()) {
            report_error(std::string("QEMU audio event loop failed: ") + ex.what());
        }
    } catch (...) {
        if (!stopping_.load()) {
            report_error("QEMU audio event loop failed with an unknown exception");
        }
    }
    std::lock_guard lock(stats_mutex_);
    audio_listener_active_ = false;
}

void QemuDbusDisplay::microphone_loop() noexcept {
    try {
        const auto interval = std::chrono::duration_cast<std::chrono::microseconds>(
            options_.pump_interval);
        while (!stopping_.load()) {
            if (!microphone_bus_.pump_once(interval)) {
                break;  // QEMU dropped the record listener; the console goes on
            }
        }
    } catch (const std::exception& ex) {
        if (!stopping_.load()) {
            std::fprintf(stderr, "QSM_DIRECT_MICROPHONE listener failed: %s\n", ex.what());
        }
    } catch (...) {
    }
    std::lock_guard lock(stats_mutex_);
    microphone_listener_active_ = false;
}

void QemuDbusDisplay::push_microphone(std::span<const std::int16_t> stereo_48k) {
    if (stereo_48k.size() % 2U != 0U) {
        return;
    }
    {
        std::lock_guard lock(microphone_mutex_);
        microphone_samples_.insert(microphone_samples_.end(), stereo_48k.begin(), stereo_48k.end());
        const std::size_t limit = microphone_max_frames * 2U;
        if (microphone_samples_.size() > limit) {
            microphone_samples_.erase(microphone_samples_.begin(),
                                      microphone_samples_.begin() +
                                          static_cast<std::ptrdiff_t>(microphone_samples_.size() - limit));
        }
    }
    std::lock_guard lock(stats_mutex_);
    microphone_frames_in_ += stereo_48k.size() / 2U;
}

// Called with microphone_mutex_ held.  Resamples (nearest frame) from the
// 48 kHz stereo queue to the stream's rate and channel count and encodes it
// in the stream's PCM format; missing input is silence, so the guest's
// recording keeps its timing when the browser sends nothing.
void QemuDbusDisplay::fill_microphone(AudioStreamState& stream, std::size_t frames,
                                      std::vector<std::uint8_t>& out) {
    out.assign(frames * stream.bytes_per_frame, 0U);
    const std::size_t sample_bytes = (static_cast<std::size_t>(stream.bits) + 7U) / 8U;
    const std::size_t available = microphone_samples_.size() / 2U;
    if (available > microphone_high_frames) {
        const std::size_t drop = (available - microphone_target_frames) * 2U;
        microphone_samples_.erase(microphone_samples_.begin(),
                                  microphone_samples_.begin() + static_cast<std::ptrdiff_t>(drop));
    }
    double& position = microphone_positions_[stream.id];
    const double step = 48000.0 / static_cast<double>(stream.sample_rate);
    const bool audible = stream.enabled && !stream.muted;
    for (std::size_t frame = 0; frame < frames; ++frame) {
        const auto source = static_cast<std::size_t>(position);
        const bool have = source * 2U + 1U < microphone_samples_.size();
        for (std::size_t channel = 0; channel < stream.channels; ++channel) {
            float value = 0.0F;
            if (have && audible) {
                const std::int16_t left = microphone_samples_[source * 2U];
                const std::int16_t right = microphone_samples_[source * 2U + 1U];
                const std::int32_t picked = stream.channels == 1U ? (left + right) / 2
                                                                  : (channel % 2U == 0U ? left : right);
                value = static_cast<float>(picked) / 32768.0F;
                const std::uint8_t volume = channel < stream.volume.size() ? stream.volume[channel] : 255U;
                value *= static_cast<float>(volume) / 255.0F;
            }
            encode_pcm_sample(value, stream.bits, stream.is_signed, stream.is_float, stream.big_endian,
                              out.data() + frame * stream.bytes_per_frame + channel * sample_bytes);
        }
        position += step;
    }
    const auto consumed = std::min(static_cast<std::size_t>(position), microphone_samples_.size() / 2U);
    microphone_samples_.erase(microphone_samples_.begin(),
                              microphone_samples_.begin() + static_cast<std::ptrdiff_t>(consumed * 2U));
    position -= static_cast<double>(static_cast<std::size_t>(position));
}

int QemuDbusDisplay::microphone_filter(sd_bus_message *message,
                                       void *userdata,
                                       sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    try {
        return self->handle_microphone_message(message);
    } catch (const std::exception& ex) {
        std::fprintf(stderr, "QSM_DIRECT_MICROPHONE %s\n", ex.what());
        return sd_bus_reply_method_errorf(message, "org.qemu.Display1.Error.Failed", "%s", ex.what());
    } catch (...) {
        return sd_bus_reply_method_errorf(message, "org.qemu.Display1.Error.Failed", "%s",
                                          "microphone listener failure");
    }
}

int QemuDbusDisplay::handle_microphone_message(sd_bus_message *message) {
    const char *path = sd_bus_message_get_path(message);
    if (path == nullptr || std::string_view(path) != microphone_listener_path) {
        return 0;
    }
    constexpr std::array<std::string_view, 0U> no_extensions {};
    if (const int handled = handle_properties(message, microphone_listener_interface, no_extensions);
        handled != 0) {
        return handled;
    }
    if (const int handled = handle_introspection(message, microphone_introspection_xml); handled != 0) {
        return handled;
    }
    if (const int handled = handle_peer_standard(message); handled != 0) {
        return handled;
    }
    const char *interface = microphone_listener_interface.data();
    if (sd_bus_message_is_method_call(message, interface, "Init")) {
        AudioStreamState state;
        int is_signed = 0;
        int is_float = 0;
        int big_endian = 0;
        dbus::check(sd_bus_message_read(message, "tybbuyuub", &state.id, &state.bits, &is_signed,
                                        &is_float, &state.sample_rate, &state.channels,
                                        &state.bytes_per_frame, &state.bytes_per_second, &big_endian),
                    "read AudioInListener.Init");
        state.is_signed = is_signed != 0;
        state.is_float = is_float != 0;
        state.big_endian = big_endian != 0;
        const std::uint32_t sample_bytes = (static_cast<std::uint32_t>(state.bits) + 7U) / 8U;
        if (state.id == 0U || state.bits < 8U || state.sample_rate == 0U || state.channels == 0U ||
            static_cast<std::uint64_t>(sample_bytes) * state.channels > state.bytes_per_frame ||
            (state.is_float && state.bits != 32U && state.bits != 64U) ||
            (!state.is_float && state.bits > 32U)) {
            return sd_bus_reply_method_errorf(message, "org.qemu.Display1.Error.InvalidAudioFormat",
                                              "%s", "unsupported record format");
        }
        state.volume.assign(state.channels, 255U);
        {
            std::lock_guard lock(microphone_mutex_);
            microphone_positions_[state.id] = 0.0;
            microphone_streams_.insert_or_assign(state.id, std::move(state));
        }
        return sd_bus_reply_method_return(message, "");
    }
    if (sd_bus_message_is_method_call(message, interface, "Fini")) {
        std::uint64_t id = 0U;
        dbus::check(sd_bus_message_read(message, "t", &id), "read AudioInListener.Fini");
        {
            std::lock_guard lock(microphone_mutex_);
            microphone_streams_.erase(id);
            microphone_positions_.erase(id);
        }
        return sd_bus_reply_method_return(message, "");
    }
    if (sd_bus_message_is_method_call(message, interface, "SetEnabled")) {
        std::uint64_t id = 0U;
        int enabled = 0;
        dbus::check(sd_bus_message_read(message, "tb", &id, &enabled), "read AudioInListener.SetEnabled");
        {
            std::lock_guard lock(microphone_mutex_);
            if (const auto stream = microphone_streams_.find(id); stream != microphone_streams_.end()) {
                stream->second.enabled = enabled != 0;
            }
        }
        return sd_bus_reply_method_return(message, "");
    }
    if (sd_bus_message_is_method_call(message, interface, "SetVolume")) {
        std::uint64_t id = 0U;
        int muted = 0;
        dbus::check(sd_bus_message_read(message, "tb", &id, &muted), "read AudioInListener.SetVolume");
        const void *volume = nullptr;
        std::size_t volume_size = 0U;
        dbus::check(sd_bus_message_read_array(message, 'y', &volume, &volume_size),
                    "read AudioInListener.SetVolume values");
        {
            std::lock_guard lock(microphone_mutex_);
            if (const auto stream = microphone_streams_.find(id); stream != microphone_streams_.end()) {
                stream->second.muted = muted != 0;
                const auto *bytes = static_cast<const std::uint8_t *>(volume);
                stream->second.volume.assign(bytes, bytes + volume_size);
            }
        }
        return sd_bus_reply_method_return(message, "");
    }
    if (sd_bus_message_is_method_call(message, interface, "Read")) {
        // QEMU waits for this reply on its main loop: answer from the queue,
        // never wait for the browser.
        std::uint64_t id = 0U;
        std::uint64_t size = 0U;
        dbus::check(sd_bus_message_read(message, "tt", &id, &size), "read AudioInListener.Read");
        std::vector<std::uint8_t> data;
        std::size_t frames = 0U;
        {
            std::lock_guard lock(microphone_mutex_);
            const auto stream = microphone_streams_.find(id);
            if (stream == microphone_streams_.end()) {
                return sd_bus_reply_method_errorf(message, "org.qemu.Display1.Error.UnknownAudioStream",
                                                  "Unknown audio stream %llu",
                                                  static_cast<unsigned long long>(id));
            }
            const std::uint64_t capped = std::min<std::uint64_t>(size, stream->second.bytes_per_second);
            frames = static_cast<std::size_t>(capped / stream->second.bytes_per_frame);
            fill_microphone(stream->second, frames, data);
        }
        {
            std::lock_guard lock(stats_mutex_);
            ++microphone_reads_;
        }
        dbus::Message reply;
        dbus::check(sd_bus_message_new_method_return(message, reply.put()), "new AudioInListener.Read reply");
        dbus::check(sd_bus_message_append_array(reply.get(), 'y', data.data(), data.size()),
                    "append AudioInListener.Read data");
        dbus::check(sd_bus_send(nullptr, reply.get(), nullptr), "send AudioInListener.Read reply");
        {
            std::lock_guard lock(stats_mutex_);
            microphone_frames_out_ += frames;
        }
        return 1;
    }
    return 0;
}

#ifdef QMDP_HAS_GBM
void QemuDbusDisplay::flush_dmabuf_scanout() {
    if (!pending_dmabuf_) {
        return;
    }
    auto pending = std::move(*pending_dmabuf_);
    pending_dmabuf_.reset();
    const auto started = std::chrono::steady_clock::now();
    try {
        if (!dmabuf_readback_) {
            dmabuf_readback_ = std::make_unique<DmaBufReadback>(options_.capture_render_node);
        }
        publish(dmabuf_readback_->scanout(framebuffer_, std::move(pending.fd),
            pending.width, pending.height, pending.stride, pending.fourcc,
            pending.modifier, pending.y0_top));
    } catch (...) {
        std::lock_guard lock(stats_mutex_);
        ++dmabuf_readback_failures_;
        throw;
    }
    const auto elapsed = std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::steady_clock::now() - started).count();
    std::lock_guard lock(stats_mutex_);
    ++dmabuf_readback_samples_;
    dmabuf_readback_total_microseconds_ += static_cast<std::uint64_t>(elapsed);
    dmabuf_readback_max_microseconds_ = std::max(
        dmabuf_readback_max_microseconds_, static_cast<std::uint64_t>(elapsed));
}
#endif

void QemuDbusDisplay::publish(FrameToken frame) {
    if (callbacks_.on_frame) {
        callbacks_.on_frame(std::move(frame));
    }
}

void QemuDbusDisplay::report_error(std::string message) noexcept {
    try {
        if (callbacks_.on_error) {
            callbacks_.on_error(std::move(message));
        }
    } catch (...) {
    }
}

void QemuDbusDisplay::peer_loop() noexcept {
    try {
        const auto interval = std::chrono::duration_cast<std::chrono::microseconds>(
            options_.pump_interval);
        while (!stopping_.load()) {
            if (!peer_bus_.process_pending()) {
                if (!stopping_.load() && !display_disabled_.load()) {
                    report_error("QEMU display listener connection closed unexpectedly");
                }
                break;
            }
            auto timeout = interval;
#ifdef QMDP_HAS_GBM
            if (pending_dmabuf_ && pending_dmabuf_->deadline <= std::chrono::steady_clock::now()) {
                flush_dmabuf_scanout();
            }
            if (pending_dmabuf_) {
                timeout = std::min(timeout, std::chrono::ceil<std::chrono::microseconds>(
                    pending_dmabuf_->deadline - std::chrono::steady_clock::now()));
                timeout = std::max(timeout, std::chrono::microseconds::zero());
            }
#endif
            if (!peer_bus_.wait(timeout)) {
                if (!stopping_.load() && !display_disabled_.load()) {
                    report_error("QEMU display listener connection closed unexpectedly");
                }
                break;
            }
        }
    } catch (const std::exception& ex) {
        if (!stopping_.load()) {
            report_error(std::string("QEMU peer event loop failed: ") + ex.what());
        }
    } catch (...) {
        if (!stopping_.load()) {
            report_error("QEMU peer event loop failed with an unknown exception");
        }
    }
}

QemuDbusDisplay::Stats QemuDbusDisplay::stats() const {
    std::lock_guard lock(stats_mutex_);
    return {
        .framebuffer = framebuffer_.stats(),
        .inline_scanouts = inline_scanouts_,
        .inline_updates = inline_updates_,
        .mapped_scanouts = mapped_scanouts_,
        .mapped_updates = mapped_updates_,
        .stale_geometry_update_drops = stale_geometry_update_drops_,
        .cursor_definitions = cursor_definitions_,
        .cursor_moves = cursor_moves_,
        .dmabuf_scanouts = dmabuf_scanouts_,
        .dmabuf_updates = dmabuf_updates_,
        .dmabuf_coalesced_scanouts = dmabuf_coalesced_scanouts_,
        .dmabuf_readback_failures = dmabuf_readback_failures_,
        .dmabuf_readback_samples = dmabuf_readback_samples_,
        .dmabuf_readback_total_microseconds = dmabuf_readback_total_microseconds_,
        .dmabuf_readback_max_microseconds = dmabuf_readback_max_microseconds_,
        .unsupported_dmabuf_messages = unsupported_dmabuf_messages_,
        .audio_inits = audio_inits_,
        .audio_writes = audio_writes_,
        .audio_frames = audio_frames_,
        .audio_bytes = audio_bytes_,
        .audio_stream_finishes = audio_stream_finishes_,
        .audio_enable_changes = audio_enable_changes_,
        .audio_volume_changes = audio_volume_changes_,
        .audio_registration_failures = audio_registration_failures_,
        .audio_listener_registered = audio_listener_registered_,
        .audio_listener_active = audio_listener_active_,
        .microphone_listener_active = microphone_listener_active_,
        .microphone_reads = microphone_reads_,
        .microphone_frames_in = microphone_frames_in_,
        .microphone_frames_out = microphone_frames_out_,
    };
}

// ---------------------------------------------------------------- clipboard
// QEMU's D-Bus clipboard is symmetric: both sides implement
// org.qemu.Display1.Clipboard on /org/qemu/Display1/Clipboard.  The guest side
// is QEMU's clipboard core (qemu-vdagent + spice-vdagent in the guest); the
// host side is a QSF guest-agent line stream to the terminal, so the browser
// uses the same clipboard path as with the QSM desktop agent.

int QemuDbusDisplay::clipboard_filter(sd_bus_message *message, void *userdata,
                                      sd_bus_error *) noexcept {
    try {
        return static_cast<QemuDbusDisplay *>(userdata)->handle_clipboard_message(message);
    } catch (...) {
        return 0;
    }
}

int QemuDbusDisplay::handle_clipboard_message(sd_bus_message *message) {
    const char *path = sd_bus_message_get_path(message);
    if (path == nullptr || std::string_view(path) != clipboard_path ||
        !sd_bus_message_is_method_call(message, nullptr, nullptr)) {
        return 0;
    }
    if (const int handled = handle_properties(message, clipboard_interface, {}); handled != 0) {
        return handled;
    }
    if (const int handled = handle_introspection(message, clipboard_introspection_xml); handled != 0) {
        return handled;
    }
    if (const int handled = handle_peer_standard(message); handled != 0) {
        return handled;
    }
    const char *member = sd_bus_message_get_member(message);
    const std::string_view name = member ? member : "";
    if (name == "Register") {
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD qemu Register (serial reset)\n");
        clipboard_serial_ = 0U;
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Clipboard.Register");
        return 1;
    }
    if (name == "Unregister" || name == "Release") {
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Clipboard.Release");
        return 1;
    }
    if (name == "Grab") {
        // The guest copied: fetch the text, then announce it to the host.
        std::uint32_t selection = 0U;
        std::uint32_t serial = 0U;
        dbus::check(sd_bus_message_read(message, "uu", &selection, &serial), "read Clipboard.Grab");
        bool text = false;
        dbus::check(sd_bus_message_enter_container(message, 'a', "s"), "read Clipboard.Grab mimes");
        const char *mime = nullptr;
        while (sd_bus_message_read_basic(message, 's', &mime) > 0) {
            text = text || (mime != nullptr && text_mime(mime));
        }
        dbus::check(sd_bus_message_exit_container(message), "finish Clipboard.Grab mimes");
        dbus::check(sd_bus_reply_method_return(message, ""), "reply Clipboard.Grab");
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD guest grab selection=%u serial=%u text=%d (ours=%u)\n",
                     selection, serial, text ? 1 : 0, clipboard_serial_);
        if (selection == 0U && serial >= clipboard_serial_) {
            clipboard_serial_ = serial;
            clipboard_owned_ = false;
            if (text) {
                clipboard_request_guest_text();
            }
        }
        return 1;
    }
    if (name == "Request") {
        // The guest pastes the host's text.
        std::uint32_t selection = 0U;
        dbus::check(sd_bus_message_read(message, "u", &selection), "read Clipboard.Request");
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD guest request selection=%u owned=%d\n", selection,
                     clipboard_owned_ ? 1 : 0);
        if (selection != 0U || !clipboard_owned_) {
            return sd_bus_reply_method_errorf(message, "org.qemu.Display1.Clipboard.Error.Empty",
                                              "%s", "no host clipboard content");
        }
        dbus::Message reply;
        dbus::check(sd_bus_message_new_method_return(message, reply.put()), "new Clipboard.Request reply");
        dbus::check(sd_bus_message_append(reply.get(), "s", clipboard_text_mime), "append reply mime");
        dbus::check(sd_bus_message_append_array(reply.get(), 'y', clipboard_host_text_.data(),
                                                clipboard_host_text_.size()),
                    "append reply data");
        return send_message_reply(message, reply);
    }
    return sd_bus_reply_method_errorf(message, "org.freedesktop.DBus.Error.UnknownMethod",
                                      "Unknown clipboard method %s", member ? member : "");
}

void QemuDbusDisplay::clipboard_request_guest_text() {
    dbus::Message call;
    const std::string path(clipboard_path);
    dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(), destination(), path.c_str(),
                                               clipboard_interface.data(), "Request"),
                "new Clipboard.Request");
    dbus::check(sd_bus_message_append(call.get(), "u", 0U), "append Clipboard.Request selection");
    dbus::check(sd_bus_message_append(call.get(), "as", 2, clipboard_text_mime, "text/plain"),
                "append Clipboard.Request mimes");
    dbus::check(sd_bus_call_async(main_bus_.get(), nullptr, call.get(), &QemuDbusDisplay::clipboard_request_reply,
                                  this, 5U * 1000U * 1000U),
                "send Clipboard.Request");
}

int QemuDbusDisplay::clipboard_request_reply(sd_bus_message *message, void *userdata, sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    try {
        if (sd_bus_message_is_method_error(message, nullptr)) {
            const auto* error = sd_bus_message_get_error(message);
            std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD guest request failed: %s\n",
                         error && error->name ? error->name : "unknown");
            return 0;
        }
        const char *mime = nullptr;
        const void *data = nullptr;
        std::size_t size = 0U;
        if (sd_bus_message_read(message, "s", &mime) < 0 ||
            sd_bus_message_read_array(message, 'y', &data, &size) < 0) {
            return 0;
        }
        std::string text(static_cast<const char *>(data), size);
        while (!text.empty() && text.back() == '\0') {
            text.pop_back();  // some guests NUL-terminate their text
        }
        if (!valid_clipboard_text(text) || self->clipboard_owned_) {
            return 0;
        }
        self->clipboard_guest_text_ = std::move(text);
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD guest text bytes=%zu\n",
                     self->clipboard_guest_text_.size());
        self->clipboard_write("EVENT_CLIP " + (self->clipboard_guest_text_.empty()
                                                   ? std::string("-")
                                                   : base64_encode(self->clipboard_guest_text_)));
    } catch (...) {
    }
    return 0;
}

int QemuDbusDisplay::clipboard_grab_reply(sd_bus_message *message, void *userdata, sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    if (sd_bus_message_is_method_error(message, nullptr)) {
        self->clipboard_owned_ = false;
        self->clipboard_write("ERR CLIPBOARD_NOT_APPLIED");
    } else {
        self->clipboard_write("OK CLIP_SET " + std::to_string(self->clipboard_pending_set_));
    }
    return 0;
}

void QemuDbusDisplay::clipboard_write(const std::string& line) noexcept {
    if (!clipboard_fd_) {
        return;
    }
    const std::string framed = line + "\n";
    std::size_t written = 0U;
    while (written < framed.size()) {
        const ssize_t result = ::send(clipboard_fd_.get(), framed.data() + written, framed.size() - written,
                                      MSG_NOSIGNAL);
        if (result < 0 && errno == EINTR) {
            continue;
        }
        if (result <= 0) {
            return;
        }
        written += static_cast<std::size_t>(result);
    }
}

void QemuDbusDisplay::clipboard_command(const std::string& line) {
    if (line == "PING") {
        clipboard_write("OK PONG");
        return;
    }
    if (line == "CLIP_GET") {
        const std::string& text = clipboard_owned_ ? clipboard_host_text_ : clipboard_guest_text_;
        clipboard_write("CLIP " + (text.empty() ? std::string("-") : base64_encode(text)));
        return;
    }
    if (line.rfind("CLIP_SET ", 0) == 0) {
        std::string text;
        const std::string_view encoded = std::string_view(line).substr(9);
        if (!(encoded == "-" || base64_decode(encoded, text)) || !valid_clipboard_text(text)) {
            clipboard_write("ERR BAD_CLIPBOARD");
            return;
        }
        clipboard_host_text_ = std::move(text);
        clipboard_owned_ = true;
        clipboard_pending_set_ = ++clipboard_generation_;
        dbus::Message call;
        const std::string path(clipboard_path);
        dbus::check(sd_bus_message_new_method_call(main_bus_.get(), call.put(), destination(), path.c_str(),
                                                   clipboard_interface.data(), "Grab"),
                    "new Clipboard.Grab");
        dbus::check(sd_bus_message_append(call.get(), "uu", 0U, ++clipboard_serial_), "append Clipboard.Grab");
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD host grab serial=%u bytes=%zu\n", clipboard_serial_,
                     clipboard_host_text_.size());
        dbus::check(sd_bus_message_append(call.get(), "as", 1, clipboard_text_mime), "append Clipboard.Grab mimes");
        dbus::check(sd_bus_call_async(main_bus_.get(), nullptr, call.get(), &QemuDbusDisplay::clipboard_grab_reply,
                                      this, 5U * 1000U * 1000U),
                    "send Clipboard.Grab");
        return;
    }
    clipboard_write("ERR UNKNOWN_COMMAND");
}

int QemuDbusDisplay::clipboard_register_reply(sd_bus_message *message, void *userdata, sd_bus_error *) noexcept {
    auto *self = static_cast<QemuDbusDisplay *>(userdata);
    const sd_bus_error *error = sd_bus_message_get_error(message);
    if (error != nullptr) {
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD register failed: %s\n",
                     error->message ? error->message : (error->name ? error->name : "unknown"));
        self->clipboard_register_state_ = 2;
    } else {
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD registered with QEMU\n");
        self->clipboard_register_state_ = 1;
    }
    return 0;
}

void QemuDbusDisplay::clipboard_loop() noexcept {
    try {
        clipboard_write("READY QSF1");
        std::string buffered;
        while (!stopping_.load()) {
            int bus_fd = -1;
            short bus_events = POLLIN;
            {
                // main_bus_ has no other dispatcher: process what QEMU sent
                // (also messages a concurrent synchronous call queued).
                std::lock_guard lock(main_bus_mutex_);
                if (!main_bus_) {
                    break;
                }
                for (;;) {
                    const int processed = sd_bus_process(main_bus_.get(), nullptr);
                    if (processed < 0) {
                        throw std::runtime_error("QEMU main bus processing failed");
                    }
                    if (processed == 0) {
                        break;
                    }
                }
                bus_fd = sd_bus_get_fd(main_bus_.get());
                const int events = sd_bus_get_events(main_bus_.get());
                if (events > 0) {
                    bus_events = static_cast<short>(events);
                }
            }
            // Wait without the lock: input and resize keep their latency.
            std::array<pollfd, 2U> fds {{{bus_fd, bus_events, 0}, {clipboard_fd_.get(), POLLIN, 0}}};
            if (::poll(fds.data(), fds.size(), 100) < 0) {
                if (errno == EINTR) {
                    continue;
                }
                throw std::system_error(errno, std::generic_category(), "poll clipboard");
            }
            if ((fds[1].revents & (POLLIN | POLLHUP | POLLERR)) == 0) {
                continue;
            }
            std::array<char, 65536U> chunk {};
            const ssize_t got = ::recv(clipboard_fd_.get(), chunk.data(), chunk.size(), 0);
            if (got <= 0) {
                break;  // the host side is gone; the display itself carries on
            }
            buffered.append(chunk.data(), static_cast<std::size_t>(got));
            if (buffered.size() > clipboard_max_line) {
                break;
            }
            std::size_t newline = 0U;
            while ((newline = buffered.find('\n')) != std::string::npos) {
                const std::string line = buffered.substr(0U, newline);
                buffered.erase(0U, newline + 1U);
                std::lock_guard lock(main_bus_mutex_);
                if (main_bus_) {
                    clipboard_command(line);
                }
            }
        }
    } catch (const std::exception& ex) {
        // Clipboard sharing is optional: never take the console down for it.
        std::fprintf(stderr, "QSM_DIRECT_CLIPBOARD stopped: %s\n", ex.what());
    } catch (...) {
    }
    clipboard_fd_.reset();
}

}  // namespace qmdp
