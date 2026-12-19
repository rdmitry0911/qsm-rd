// The console's own input devices: key table and clickpad gestures.

#include "core/console_input.hpp"
#include "core/console_input_device.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <fcntl.h>
#include <iostream>
#include <linux/input.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {

int failures = 0;

#define CHECK(condition)                                                        \
    do {                                                                        \
        if (!(condition)) {                                                     \
            std::cerr << __FILE__ << ':' << __LINE__                           \
                      << ": CHECK failed: " #condition << '\n';                 \
            ++failures;                                                         \
        }                                                                       \
    } while (false)

using qmdp::TrackpadFrame;
using qmdp::TrackpadGestures;

void test_key_table() {
    CHECK(qmdp::qnum_to_linux_key(0x01U) == 1U);     // Escape
    CHECK(qmdp::qnum_to_linux_key(0x1eU) == 30U);    // A
    CHECK(qmdp::qnum_to_linux_key(0x1cU) == 28U);    // Return
    CHECK(qmdp::qnum_to_linux_key(0x9cU) == 96U);    // keypad Enter (E0 1C)
    CHECK(qmdp::qnum_to_linux_key(0x9dU) == 97U);    // right Control
    CHECK(qmdp::qnum_to_linux_key(0xb8U) == 100U);   // right Alt
    CHECK(qmdp::qnum_to_linux_key(0xdbU) == 125U);   // left Meta: Command in macOS
    CHECK(qmdp::qnum_to_linux_key(0xdcU) == 126U);   // right Meta
    CHECK(qmdp::qnum_to_linux_key(0xc8U) == 103U);   // Up
    CHECK(qmdp::qnum_to_linux_key(0xcbU) == 105U);   // Left
    CHECK(qmdp::qnum_to_linux_key(0xcdU) == 106U);   // Right
    CHECK(qmdp::qnum_to_linux_key(0xd0U) == 108U);   // Down
    CHECK(qmdp::qnum_to_linux_key(0xd3U) == 111U);   // Delete
    CHECK(qmdp::qnum_to_linux_key(0x56U) == 86U);    // ISO key beside left Shift
    CHECK(qmdp::qnum_to_linux_key(0x54U) == 99U && qmdp::qnum_to_linux_key(0xb7U) == 99U);  // SysRq/Print
    CHECK(qmdp::qnum_to_linux_key(0x00U) == 0U);
    CHECK(qmdp::qnum_to_linux_key(0x100U) == 0U);
    CHECK(qmdp::qnum_to_linux_key(0xffffffffU) == 0U);
}

// A guest pointer moved by a trackpad: the cursor goes the finger's distance
// divided by the guest's tracking units, times an acceleration that grows
// with the finger's speed (one step is one report interval), clamped to the
// screen.  It is not the gestures' model of it: they only see positions.
struct SimulatedGuest {
    double units_per_pixel {5.0};
    double accel_threshold {40.0};
    double x {100.0}, y {100.0};
    std::int32_t width {2880}, height {1800};
    TrackpadFrame last {};
    int frames {0};
    int lifts_while_pressed {0};

    void apply(const std::vector<TrackpadFrame>& frames_in) {
        for (const auto& frame : frames_in) {
            ++frames;
            if (last.count != 0U && frame.count != 0U && frame.contacts[0].id == last.contacts[0].id &&
                frame.count == 1U && last.count == 1U) {
                const double dx = frame.contacts[0].x - last.contacts[0].x;
                const double dy = frame.contacts[0].y - last.contacts[0].y;
                const double speed = std::hypot(dx, dy);
                const double accel = speed > accel_threshold ? 1.0 + (speed - accel_threshold) / 120.0 : 1.0;
                x = std::clamp(x + dx / units_per_pixel * accel, 0.0, width - 1.0);
                y = std::clamp(y + dy / units_per_pixel * accel, 0.0, height - 1.0);
            }
            if (last.button && frame.count == 0U) { ++lifts_while_pressed; }
            last = frame;
        }
    }
    [[nodiscard]] std::int32_t cx() const { return static_cast<std::int32_t>(std::lround(x)); }
    [[nodiscard]] std::int32_t cy() const { return static_cast<std::int32_t>(std::lround(y)); }
};

int converge(TrackpadGestures& gestures, SimulatedGuest& guest, std::int32_t tx, std::int32_t ty, int limit = 80) {
    for (int step = 0; step < limit; ++step) {
        const auto before_x = guest.cx(), before_y = guest.cy();
        const auto frames = gestures.step_toward(tx, ty, before_x, before_y);
        if (frames.empty()) { return step; }
        guest.apply(frames);
        gestures.observe(guest.cx() - before_x, guest.cy() - before_y);
    }
    return -1;
}

void test_the_pointer_converges_whatever_the_guest_speed() {
    for (const double units : {1.0, 3.0, 5.0, 12.0, 25.0}) {
        TrackpadGestures gestures;
        SimulatedGuest guest;
        guest.units_per_pixel = units;
        const auto steps = converge(gestures, guest, 2000, 1200);
        CHECK(steps >= 0);
        CHECK(std::abs(guest.cx() - 2000) <= 1 && std::abs(guest.cy() - 1200) <= 1);
        // A second target nearby is reached in a few steps with the learnt gain.
        const auto again = converge(gestures, guest, 1990, 1205);
        CHECK(again >= 0 && again <= 8);
        CHECK(std::abs(guest.cx() - 1990) <= 1 && std::abs(guest.cy() - 1205) <= 1);
    }
}

void test_a_finger_near_an_edge_is_put_down_again_in_the_middle() {
    TrackpadGestures gestures;
    SimulatedGuest guest;
    guest.units_per_pixel = 1.0;  // a long way in surface units
    CHECK(converge(gestures, guest, 2800, 1700, 200) >= 0);
    CHECK(std::abs(guest.cx() - 2800) <= 1 && std::abs(guest.cy() - 1700) <= 1);
    // Every contact stayed on the surface.
    TrackpadGestures probe;
    const auto frames = probe.move_by(5000, 0);
    for (const auto& frame : frames) {
        for (std::uint8_t index = 0U; index < frame.count; ++index) {
            CHECK(frame.contacts[index].x >= 0 && frame.contacts[index].x < probe.config().width);
        }
    }
}

void test_a_click_is_the_button_under_one_finger() {
    TrackpadGestures gestures;
    auto down = gestures.button(false, true);
    CHECK(down.size() == 2U);                       // a finger, then the press under it
    CHECK(down[0].count == 1U && !down[0].button);
    CHECK(down[1].count == 1U && down[1].button);
    CHECK(gestures.button(false, true).empty());    // already pressed
    auto up = gestures.button(false, false);
    CHECK(up.size() == 1U && up[0].count == 1U && !up[0].button);
    CHECK(gestures.button(false, false).empty());
}

void test_a_secondary_click_is_the_button_under_two_fingers() {
    TrackpadGestures gestures;
    auto down = gestures.button(true, true);
    CHECK(down.size() == 3U);
    CHECK(down[1].count == 2U && !down[1].button);
    CHECK(down[2].count == 2U && down[2].button);
    CHECK(down[2].contacts[0].id != down[2].contacts[1].id);
    auto up = gestures.button(true, false);
    CHECK(up.size() == 2U && !up[0].button && up[0].count == 2U && up[1].count == 1U);
}

void test_a_drag_keeps_its_finger_at_the_edge() {
    TrackpadGestures gestures;
    SimulatedGuest guest;
    (void) gestures.button(false, true);
    for (int step = 0; step < 40; ++step) { guest.apply(gestures.move_by(200, 0)); }
    CHECK(gestures.pressed());
    CHECK(guest.lifts_while_pressed == 0);
    CHECK(guest.last.count == 1U && guest.last.contacts[0].x == gestures.config().width - 1);
}

void test_wheel_steps_are_a_two_finger_drag_with_the_content() {
    TrackpadGestures gestures;
    auto first = gestures.scroll(1, 0);            // scroll down
    CHECK(first.size() == 2U);
    CHECK(first[0].count == 2U && first[1].count == 2U);
    CHECK(first[1].contacts[0].y < first[0].contacts[0].y);  // fingers up
    CHECK(first[1].contacts[1].y < first[0].contacts[1].y);
    CHECK(gestures.scrolling());
    auto more = gestures.scroll(0, 1);             // scroll right: fingers left
    CHECK(more.size() == 1U && more[0].contacts[0].x < first[1].contacts[0].x);
    auto end = gestures.lift();
    CHECK(end.size() == 1U && end[0].count == 0U && !gestures.scrolling());
    // A pointer step after a scroll lifts the two fingers first.
    (void) gestures.scroll(-1, 0);
    auto step = gestures.step_toward(10, 10, 0, 0);
    CHECK(!step.empty() && step[0].count == 0U);
    CHECK(step.back().count == 1U);
    // No scrolling during a press.
    TrackpadGestures pressed;
    (void) pressed.button(false, true);
    CHECK(pressed.scroll(1, 0).empty());
}

void test_lift_releases_a_held_button_first() {
    TrackpadGestures gestures;
    (void) gestures.button(false, true);
    auto frames = gestures.lift();
    CHECK(frames.size() == 2U);
    CHECK(!frames[0].button && frames[0].count == 1U);
    CHECK(frames[1].count == 0U);
    CHECK(gestures.lift().empty());
}

void test_the_gain_learns_from_the_cursor_and_stays_bounded() {
    TrackpadGestures gestures;
    (void) gestures.step_toward(500, 0, 0, 0);
    gestures.observe(0, 0);                        // no response (a screen edge): unchanged
    CHECK(gestures.gain() == gestures.config().initial_gain);
    (void) gestures.step_toward(500, 0, 0, 0);
    gestures.observe(1, 0);                        // a pixel is noise: unchanged
    CHECK(gestures.gain() == gestures.config().initial_gain);
    (void) gestures.step_toward(500, 0, 0, 0);
    gestures.observe(5, 0);                        // hardly moved: grows, but bounded
    CHECK(gestures.gain() > gestures.config().initial_gain && gestures.gain() <= gestures.config().max_gain);
    for (int round = 0; round < 50; ++round) {
        (void) gestures.step_toward(500, 0, 0, 0);
        gestures.observe(400, 0);                  // flies: shrinks to the floor at most
    }
    CHECK(gestures.gain() >= gestures.config().min_gain);
}

// The devices end to end: input_event records on pipes in place of uinput.
struct Pipe {
    int read_fd {-1};
    qmdp::UniqueFd write_fd;
    Pipe() {
        int fds[2] {-1, -1};
        if (::pipe2(fds, O_CLOEXEC) != 0) { std::abort(); }
        read_fd = fds[0];
        write_fd.reset(fds[1]);
        (void) ::fcntl(read_fd, F_SETFL, O_NONBLOCK);
    }
    ~Pipe() { if (read_fd >= 0) { ::close(read_fd); } }
    std::vector<input_event> drain() const {
        std::vector<input_event> events;
        input_event event {};
        while (::read(read_fd, &event, sizeof(event)) == static_cast<ssize_t>(sizeof(event))) {
            events.push_back(event);
        }
        return events;
    }
};

// Reads the clickpad like the guest's trackpad stack does (one finger moving
// moves the pointer) and reports the pointer back as MouseSet would.
struct LoopbackGuest {
    qmdp::ConsoleInputDevices* devices {nullptr};
    int read_fd {-1};
    double units_per_pixel {7.0};
    double x {300.0}, y {200.0};
    std::atomic<bool> stop {false};
    std::atomic<int> button {0};
    std::atomic<std::int32_t> button_x {-1}, button_y {-1};
    std::thread thread;

    void run() {
        std::array<std::int32_t, 2> ids {-1, -1}, px {}, py {};
        int slot = 0;
        std::int32_t last_id = -1, last_x = 0, last_y = 0;
        devices->cursor(static_cast<std::int32_t>(x), static_cast<std::int32_t>(y));
        while (!stop.load()) {
            input_event event {};
            const auto got = ::read(read_fd, &event, sizeof(event));
            if (got != static_cast<ssize_t>(sizeof(event))) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
                continue;
            }
            if (event.type == EV_ABS && event.code == ABS_MT_SLOT) { slot = event.value; }
            else if (event.type == EV_ABS && event.code == ABS_MT_TRACKING_ID) { ids[slot] = event.value; }
            else if (event.type == EV_ABS && event.code == ABS_MT_POSITION_X) { px[slot] = event.value; }
            else if (event.type == EV_ABS && event.code == ABS_MT_POSITION_Y) { py[slot] = event.value; }
            else if (event.type == EV_KEY && event.code == BTN_LEFT) {
                button = event.value;
                if (event.value == 1) {
                    button_x = static_cast<std::int32_t>(std::lround(x));
                    button_y = static_cast<std::int32_t>(std::lround(y));
                }
            } else if (event.type == EV_SYN) {
                const bool one = ids[0] >= 0 && ids[1] < 0;
                if (one && ids[0] == last_id) {
                    x = std::clamp(x + (px[0] - last_x) / units_per_pixel, 0.0, 2879.0);
                    y = std::clamp(y + (py[0] - last_y) / units_per_pixel, 0.0, 1799.0);
                    devices->cursor(static_cast<std::int32_t>(std::lround(x)), static_cast<std::int32_t>(std::lround(y)));
                }
                last_id = one ? ids[0] : -1;
                last_x = px[0];
                last_y = py[0];
            }
        }
    }
};

void test_keys_go_out_only_while_the_guest_holds_the_keyboard() {
    Pipe keyboard;
    std::atomic<bool> held {true};
    {
        qmdp::ConsoleInputDevices devices(std::move(keyboard.write_fd), qmdp::UniqueFd {}, {},
                                          [&] { return held.load(); }, {});
        CHECK(devices.has_keyboard() && !devices.has_trackpad());
        devices.start();
        devices.key(0x1eU, true);   // A
        devices.key(0x1eU, false);
        devices.key(0xdbU, true);   // left Meta, held when the console goes
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
        auto events = keyboard.drain();
        CHECK(events.size() == 6U);
        if (events.size() == 6U) {
            CHECK(events[0].type == EV_KEY && events[0].code == KEY_A && events[0].value == 1);
            CHECK(events[1].type == EV_SYN && events[1].code == SYN_REPORT);
            CHECK(events[2].code == KEY_A && events[2].value == 0);
            CHECK(events[4].code == KEY_LEFTMETA && events[4].value == 1);
        }
        devices.stop();
        events = keyboard.drain();
        CHECK(events.size() == 2U && events[0].code == KEY_LEFTMETA && events[0].value == 0);
    }
    Pipe second;
    held = false;
    qmdp::ConsoleInputDevices devices(std::move(second.write_fd), qmdp::UniqueFd {}, {},
                                      [&] { return held.load(); }, {});
    devices.start();
    devices.key(0x1eU, true);
    devices.key(0x1eU, false);
    std::this_thread::sleep_for(std::chrono::milliseconds(50));
    CHECK(second.drain().empty());
    CHECK(devices.stats().dropped == 1U && !devices.stats().keyboard_attached);
    devices.stop();
}

void test_a_click_lands_where_the_browser_points() {
    Pipe trackpad;
    LoopbackGuest guest;
    guest.read_fd = trackpad.read_fd;
    qmdp::ConsoleInputDevices devices(qmdp::UniqueFd {}, std::move(trackpad.write_fd), {},
                                      {}, [] { return true; });
    guest.devices = &devices;
    devices.start();
    guest.thread = std::thread(&LoopbackGuest::run, &guest);
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    devices.point(1700, 900);
    devices.button(0U, true);
    devices.button(0U, false);
    for (int wait = 0; wait < 100 && guest.button_x.load() < 0; ++wait) {
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    CHECK(std::abs(guest.button_x.load() - 1700) <= 2 && std::abs(guest.button_y.load() - 900) <= 2);
    std::this_thread::sleep_for(std::chrono::milliseconds(30));
    CHECK(guest.button.load() == 0);
    CHECK(devices.stats().servo_steps > 0U);
    devices.stop();
    guest.stop = true;
    guest.thread.join();
}

}  // namespace

int main() {
    test_keys_go_out_only_while_the_guest_holds_the_keyboard();
    test_a_click_lands_where_the_browser_points();
    test_key_table();
    test_the_pointer_converges_whatever_the_guest_speed();
    test_a_finger_near_an_edge_is_put_down_again_in_the_middle();
    test_a_click_is_the_button_under_one_finger();
    test_a_secondary_click_is_the_button_under_two_fingers();
    test_a_drag_keeps_its_finger_at_the_edge();
    test_wheel_steps_are_a_two_finger_drag_with_the_content();
    test_lift_releases_a_held_button_first();
    test_the_gain_learns_from_the_cursor_and_stays_bounded();
    if (failures != 0) {
        std::cerr << failures << " console input check(s) failed\n";
        return EXIT_FAILURE;
    }
    std::cout << "console input tests passed\n";
    return EXIT_SUCCESS;
}
