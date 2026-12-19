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

// The console pointer as fingers on a clickpad.
//
// macOS moves its pointer relatively from a trackpad, with its own
// acceleration, while the console wants the pointer where the browser
// points.  With the guest's cursor position (Display1 MouseSet) every step
// moves the finger by the remaining distance times a gain in surface units
// per guest pixel; observe() updates that gain from how far the cursor
// actually went, so the pointer converges on the target whatever the guest's
// tracking speed.  Without the position, move_by() replays the browser's own
// movement with the current gain (open loop).
//
// A click is the clickpad button under one finger, a secondary click the
// button under two (macOS's default "click with two fingers"), a wheel step
// a two-finger drag.  A finger near an edge is lifted and put down again in
// the middle, as a person does on a real pad; during a press it stays at the
// edge instead, so a drag is not dropped.
class TrackpadGestures {
public:
    struct Config {
        // ELAN0686's surface (the touchpad of the laptops this is for).
        std::int32_t width {3528};
        std::int32_t height {2006};
        double initial_gain {3.0};
        double min_gain {0.25};
        double max_gain {40.0};
        // Share of the remaining distance one step covers: below 1 so a
        // gain estimated at another speed does not overshoot.
        double step_share {0.8};
        std::int32_t max_step {400};
        std::int32_t margin {250};
        std::int32_t scroll_units {60};
        std::int32_t finger_gap {500};
    };

    TrackpadGestures() noexcept : TrackpadGestures(Config {}) {}
    explicit TrackpadGestures(Config config) noexcept;

    // One step toward the target from the cursor's position, both in guest
    // pixels; empty when the cursor is within a pixel of it.
    [[nodiscard]] std::vector<TrackpadFrame> step_toward(std::int32_t target_x, std::int32_t target_y,
                                                         std::int32_t cursor_x, std::int32_t cursor_y);
    // Open loop: a pointer movement of dx, dy guest pixels.
    [[nodiscard]] std::vector<TrackpadFrame> move_by(std::int32_t dx, std::int32_t dy);
    // How far the cursor moved after the last step; updates the gain.
    void observe(std::int32_t cursor_dx, std::int32_t cursor_dy) noexcept;
    [[nodiscard]] std::vector<TrackpadFrame> button(bool secondary, bool down);
    // Browser wheel steps: positive vertical scrolls down, positive
    // horizontal scrolls right (the browser's deltaY/deltaX signs).
    [[nodiscard]] std::vector<TrackpadFrame> scroll(std::int32_t vertical, std::int32_t horizontal);
    // All fingers off (an idle pointer, the end of a scroll).  A held button
    // is released first.
    [[nodiscard]] std::vector<TrackpadFrame> lift();

    [[nodiscard]] bool touching() const noexcept { return count_ != 0U; }
    [[nodiscard]] bool scrolling() const noexcept { return scrolling_; }
    [[nodiscard]] bool pressed() const noexcept { return button_; }
    [[nodiscard]] double gain() const noexcept { return gain_; }
    [[nodiscard]] const Config& config() const noexcept { return config_; }

private:
    [[nodiscard]] TrackpadFrame frame() const noexcept;
    void put_down(std::vector<TrackpadFrame>& frames, std::uint8_t fingers);
    void move_fingers(std::int32_t dx, std::int32_t dy, std::vector<TrackpadFrame>& frames);
    void end_scroll(std::vector<TrackpadFrame>& frames);
    [[nodiscard]] std::int32_t units(double pixels) const noexcept;

    Config config_;
    std::array<TrackpadContact, 2> contacts_ {};
    std::uint8_t count_ {};
    bool button_ {false};
    bool secondary_ {false};
    bool scrolling_ {false};
    std::int32_t next_id_ {1};
    double gain_ {};
    std::int32_t last_step_x_ {};
    std::int32_t last_step_y_ {};
};

}  // namespace qmdp
