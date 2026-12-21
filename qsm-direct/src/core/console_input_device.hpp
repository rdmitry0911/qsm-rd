#pragma once

// Writes the console's input to its own uinput keyboard and clickpad (see
// console_input.hpp).  The terminal creates both devices and passes their
// descriptors; the VM's device layer (a v-aux keyboard and trackpad function
// with match= on their names, grab=1) gives them to the guest.
//
// Events go out only while another reader holds the device grabbed (that
// function): a uinput keyboard nobody grabbed also types on the node's own
// console.  Before each write the device's event node is tried with
// EVIOCGRAB; EBUSY means the guest's function has it.

#include "core/console_input.hpp"
#include "core/unix_fd.hpp"

#include <array>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <unordered_set>
#include <utility>
#include <vector>

namespace qmdp {

// True when another process holds the uinput device's event node grabbed.
class UinputGrabProbe {
public:
    explicit UinputGrabProbe(int uinput_fd);
    [[nodiscard]] bool grabbed_by_another();

private:
    int uinput_fd_ {-1};
    UniqueFd event_fd_;
};

class ConsoleInputDevices {
public:
    using Attached = std::function<bool()>;
    using Clock = std::chrono::steady_clock;

    // Either descriptor may be absent (-1 in an empty UniqueFd): that half of
    // the input then stays with the display.  The probes default to
    // UinputGrabProbe on each device.
    ConsoleInputDevices(UniqueFd keyboard, UniqueFd trackpad,
                        TrackpadGestures::Config config = {},
                        Attached keyboard_attached = {}, Attached trackpad_attached = {});
    ~ConsoleInputDevices();

    ConsoleInputDevices(const ConsoleInputDevices&) = delete;
    ConsoleInputDevices& operator=(const ConsoleInputDevices&) = delete;

    [[nodiscard]] bool has_keyboard() const noexcept { return keyboard_.get() >= 0; }
    [[nodiscard]] bool has_trackpad() const noexcept { return trackpad_.get() >= 0; }

    void start();
    // Releases what is held, writes what is queued and stops.
    void stop() noexcept;

    // Input thread.  Keys are QEMU key numbers, buttons QEMU's (0 left,
    // 1 middle, 2 right), the point and the cursor guest pixels.
    void key(std::uint32_t qnum, bool down);
    void point(std::int32_t x, std::int32_t y);
    void button(std::uint8_t qemu_button, bool down);
    void scroll(std::int32_t vertical, std::int32_t horizontal);
    // Display thread: the guest's pointer position (Display1 MouseSet).  A
    // hidden pointer's position means nothing (macOS hides it while typing).
    void cursor(std::int32_t x, std::int32_t y, bool visible = true);

    struct Stats {
        std::uint64_t keys {};
        std::uint64_t frames {};
        std::uint64_t dropped {};     // not written: no reader held the device
        std::uint64_t servo_steps {};
        bool keyboard_attached {};
        bool trackpad_attached {};
        // The guest's pointer did not follow the clickpad: the browser's
        // movement is replayed instead of steering onto its position.  It
        // ends when the pointer follows the replayed movement.
        bool open_loop {};
        std::uint64_t open_loop_recoveries {};
    };
    [[nodiscard]] Stats stats() const;

private:
    enum class Kind : std::uint8_t { key, point, button, scroll };
    struct Command {
        Kind kind;
        std::int32_t a {};
        std::int32_t b {};
    };

    void run() noexcept;
    void execute(const Command& command);
    // One pointer frame toward the target, when one is due.
    void servo(Clock::time_point now);
    void converge(Clock::time_point deadline);
    void pointer_ticks(Clock::time_point now);
    // In open loop: does the guest's pointer follow the replayed travel now?
    void watch_open_loop(Clock::time_point now);
    void idle(Clock::time_point now);
    void write_frames(const std::vector<TimedFrame>& frames);
    void write_key(std::uint16_t code, bool down);
    bool attached(bool keyboard);
    void note_attachment(bool keyboard, bool now);
    [[nodiscard]] bool frame_due(Clock::time_point now) const noexcept;

    UniqueFd keyboard_;
    UniqueFd trackpad_;
    Attached keyboard_attached_;
    Attached trackpad_attached_;
    std::optional<UinputGrabProbe> keyboard_probe_;
    std::optional<UinputGrabProbe> trackpad_probe_;
    TrackpadGestures gestures_;

    mutable std::mutex mutex_;
    std::condition_variable wake_;
    std::deque<Command> queue_;
    bool running_ {false};
    bool stopping_ {false};
    std::thread thread_;
    // The guest's cursor, written by the display thread.
    std::int32_t cursor_x_ {};
    std::int32_t cursor_y_ {};
    std::uint64_t cursor_sequence_ {};
    bool cursor_visible_ {true};

    // Thread state.
    TrackpadFrame written_ {};
    Clock::time_point written_at_ {};
    int slot_ {-1};
    std::unordered_set<std::uint16_t> held_keys_;
    std::array<bool, 3> held_buttons_ {};
    std::optional<std::pair<std::int32_t, std::int32_t>> target_;
    std::optional<std::pair<std::int32_t, std::int32_t>> last_point_;
    bool servo_active_ {false};
    bool open_loop_ {false};
    // A window of servo frames: finger travel against how far the guest's
    // pointer went, for the gain and to notice a position that never moves.
    bool window_open_ {false};
    Clock::time_point window_start_ {};
    std::int32_t window_cursor_x_ {};
    std::int32_t window_cursor_y_ {};
    double window_dx_ {};
    double window_dy_ {};
    int still_windows_ {};
    Clock::time_point last_pointer_activity_ {};
    Clock::time_point last_scroll_ {};
    struct AttachmentCache {
        bool value {false};
        bool known {false};
        Clock::time_point checked {};
    };
    std::array<AttachmentCache, 2> attachment_ {};
    std::array<std::optional<bool>, 2> reported_ {};
    bool write_failed_ {false};
    Stats stats_ {};
};

}  // namespace qmdp
