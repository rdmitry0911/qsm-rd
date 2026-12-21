#pragma once

// The console's own input devices for a guest that has physical ones.
//
// A VM whose display drives a physical screen (a qdev-host display with
// --kms) usually has the node's keyboard and touchpad too, passed to the
// guest by its own device functions (v-aux keyboard and trackpad for macOS).
// The console does not inject into those: it gets devices of its own, a
// keyboard and a clickpad that the terminal creates with uinput, and the
// VM's device layer gives them to the guest as one more keyboard and
// trackpad.  This file holds what does not touch a device: the key table and
// the clickpad gestures.

#include <array>
#include <chrono>
#include <cstdint>
#include <vector>

namespace qmdp {

// QEMU key number (Display1 Keyboard: AT set 1 code, 0x80 | code for the E0
// prefixed ones) to the Linux evdev key code; 0 when the key has none.
[[nodiscard]] std::uint16_t qnum_to_linux_key(std::uint32_t qnum) noexcept;

struct TrackpadContact {
    std::int32_t id {-1};
    std::int32_t x {};
    std::int32_t y {};

    friend bool operator==(const TrackpadContact&, const TrackpadContact&) = default;
};

// The whole surface after one change, as a multitouch clickpad reports it.
struct TrackpadFrame {
    std::array<TrackpadContact, 2> contacts {};
    std::uint8_t count {};
    bool button {};

    friend bool operator==(const TrackpadFrame&, const TrackpadFrame&) = default;
};

// A frame and the least time since the frame before it.  macOS's trackpad
// stack reads fingers in time, not in events: a touch that moves at once, or
// frames that arrive together, hardly move its pointer.
struct TimedFrame {
    TrackpadFrame frame;
    std::chrono::milliseconds gap {};
};

// The console pointer as a finger on a clickpad, moved the way the guest's
// trackpad stack accepts (osx-over-proxmox's measured recipe, 2026-12-19):
// a touch rests 30 ms before it moves, then moves at most `step_units` per
// frame with a frame every 8 ms, rests 30 ms before it lifts, and the next
// touch comes 120 ms after a lift.  A longer way is more frames, not larger
// ones.  The finger stays down while the pointer moves and lifts when idle,
// or near an edge to land again on the side with room.
//
// macOS moves its pointer relatively, with its own acceleration, while the
// console wants it where the browser points.  With the guest's pointer
// position (Display1 MouseSet) each frame moves the finger toward the target
// by the remaining distance times a gain (surface units per guest pixel) and
// a share small enough for the position's lag; observe() corrects the gain
// from how far the pointer actually went.  Without the position, add_travel()
// replays the browser's own movement with the current gain (open loop).
//
// A click is the clickpad button under one finger (pressed 50 ms after the
// last frame, released 80 ms later), a secondary click the button under two
// (macOS's default), a wheel step a two-finger drag with the content.
class TrackpadGestures {
public:
    struct Config {
        // ELAN0686's surface (the touchpad of the laptops this is for).
        std::int32_t width {3528};
        std::int32_t height {2006};
        double initial_gain {3.0};
        double min_gain {0.8};
        double max_gain {12.0};
        // Share of the remaining distance one 8 ms frame covers: small, so
        // the pointer position's lag of a few frames does not overshoot.
        double share {0.12};
        // The most one 8 ms frame moves a finger: 16 units, 0.5 mm (65 mm/s).
        // macOS accelerates hard with finger speed: at 48 units a frame VM
        // 104's pointer went 400 px a frame and swung about its target.
        std::int32_t step_units {16};
        // A steering finger starts slowly and speeds up by this much a frame,
        // and starts again slowly when it turns (it went past the target).
        std::int32_t ramp_start {4};
        std::int32_t ramp_units {2};
        // Within this many pixels a step waits `settle_frames` frames for the
        // pointer position to catch up (it lags a few frames), so the last
        // pixels do not swing.
        std::int32_t near_pixels {6};
        int settle_frames {3};
        // A settling step aims at most of the rest: it sees a fresh position.
        double near_share {0.7};
        std::int32_t margin {250};
        std::int32_t scroll_units {60};
        std::int32_t finger_gap {500};
        std::chrono::milliseconds frame_interval {8};
        std::chrono::milliseconds touch_dwell {30};
        std::chrono::milliseconds lift_hold {30};
        std::chrono::milliseconds lift_pause {120};
        std::chrono::milliseconds press_after {50};
        std::chrono::milliseconds release_after {80};
    };

    TrackpadGestures() noexcept : TrackpadGestures(Config {}) {}
    explicit TrackpadGestures(Config config) noexcept;

    // One frame toward the target from the pointer's position, both in guest
    // pixels (with the touch first when no finger is down); empty when the
    // pointer is within a pixel of it (arrived()) or while a step near the
    // target settles.
    [[nodiscard]] std::vector<TimedFrame> tick_toward(std::int32_t target_x, std::int32_t target_y,
                                                      std::int32_t cursor_x, std::int32_t cursor_y);
    // Open loop: a browser movement of dx, dy guest pixels to replay ...
    void add_travel(std::int32_t dx, std::int32_t dy) noexcept;
    // ... one frame of it at a time; empty when nothing is left.
    [[nodiscard]] std::vector<TimedFrame> tick_travel();
    [[nodiscard]] bool travel_pending() const noexcept;
    // The servo takes over: the replayed way is no longer owed.
    void drop_travel() noexcept { travel_x_ = travel_y_ = 0.0; }
    // How far the finger went (units, net) and the pointer went (pixels, net)
    // over a window of frames: corrects the gain.  Net, not path: a pointer
    // that swings about its target moves the finger a lot and gets nowhere.
    void observe(double finger_units, double cursor_pixels) noexcept;

    [[nodiscard]] std::vector<TimedFrame> button(bool secondary, bool down);
    // Browser wheel steps: positive vertical scrolls down, positive
    // horizontal scrolls right (the browser's deltaY/deltaX signs).
    void scroll(std::int32_t vertical, std::int32_t horizontal) noexcept;
    [[nodiscard]] std::vector<TimedFrame> tick_scroll();
    [[nodiscard]] bool scroll_pending() const noexcept;
    // All fingers off (an idle pointer, the end of a scroll).  A held button
    // is released first.
    [[nodiscard]] std::vector<TimedFrame> lift();

    [[nodiscard]] bool arrived() const noexcept { return arrived_; }
    [[nodiscard]] bool touching() const noexcept { return count_ != 0U; }
    [[nodiscard]] bool scrolling() const noexcept { return scrolling_; }
    [[nodiscard]] bool pressed() const noexcept { return button_; }
    [[nodiscard]] double gain() const noexcept { return gain_; }
    [[nodiscard]] const Config& config() const noexcept { return config_; }

private:
    [[nodiscard]] TrackpadFrame frame() const noexcept;
    void push(std::vector<TimedFrame>& frames, std::chrono::milliseconds gap);
    void lift_into(std::vector<TimedFrame>& frames);
    // A touch of `fingers` placed so that a way of (dx, dy) units fits.
    void touch(std::vector<TimedFrame>& frames, std::uint8_t fingers, std::int32_t dx, std::int32_t dy);
    void move(std::vector<TimedFrame>& frames, std::int32_t dx, std::int32_t dy, std::uint8_t fingers);

    Config config_;
    std::array<TrackpadContact, 2> contacts_ {};
    std::uint8_t count_ {};
    bool button_ {false};
    bool secondary_ {false};
    bool scrolling_ {false};
    bool rested_ {false};      // the touch has rested touch_dwell before moving
    bool lifted_ {false};      // the last frame was a lift
    std::int32_t next_id_ {1};
    double gain_ {};
    double travel_x_ {}, travel_y_ {};
    std::int32_t ramp_ {};          // the steering step allowed now
    std::int32_t last_ux_ {}, last_uy_ {};
    int settle_ {};
    bool arrived_ {false};
    double scroll_x_ {}, scroll_y_ {};
};

}  // namespace qmdp
