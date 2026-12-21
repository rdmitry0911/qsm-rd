// The console's own input devices: key table, clickpad gestures in time, and the devices end to end.

#include "core/console_input.hpp"
#include "core/console_input_device.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <deque>
#include <fcntl.h>
#include <iostream>
#include <linux/input.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {

using namespace std::chrono_literals;

int failures = 0;

#define CHECK(condition)                                                        \
    do {                                                                        \
        if (!(condition)) {                                                     \
            std::cerr << __FILE__ << ':' << __LINE__                           \
                      << ": CHECK failed: " #condition << '\n';                 \
            ++failures;                                                         \
        }                                                                       \
    } while (false)

using qmdp::TimedFrame;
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

// A guest's trackpad stack, as far as the gestures meet it: a touch moves
// the pointer only from its third frame on; the pointer goes the finger's
// travel divided by the guest's tracking units, times an acceleration that
// grows with the finger's speed (units per millisecond); and it reports its
// position two frames late, as MouseSet comes after the guest drew it.
struct SimulatedGuest {
    double units_per_pixel {5.0};
    double x {100.0}, y {100.0};
    std::int32_t width {2880}, height {1800};
    TrackpadFrame last {};
    int touch_frames {0};
    double time_ms {0.0};
    std::deque<std::pair<std::int32_t, std::int32_t>> reported {};
    int lifts_while_pressed {0};
    double finger_travel {0.0};
    double finger_dx {0.0}, finger_dy {0.0};   // net, for the gain
    bool rested_ok {true};     // every touch rested before it moved
    bool small_steps {true};   // no frame moved a finger more than a step

    void apply(const std::vector<TimedFrame>& frames, std::int32_t step_units) {
        for (const auto& timed : frames) {
            time_ms += static_cast<double>(timed.gap.count());
            const auto& frame = timed.frame;
            const bool same = last.count != 0U && frame.count == last.count &&
                              frame.contacts[0].id == last.contacts[0].id;
            touch_frames = same ? touch_frames + 1 : (frame.count != 0U ? 1 : 0);
            if (same) {
                const double dx = frame.contacts[0].x - last.contacts[0].x;
                const double dy = frame.contacts[0].y - last.contacts[0].y;
                const double travel = std::hypot(dx, dy);
                if (std::abs(dx) > step_units || std::abs(dy) > step_units) { small_steps = false; }
                if (travel > 0.0 && touch_frames == 2 && timed.gap < 30ms) { rested_ok = false; }
                if (frame.count == 1U && touch_frames >= 3 && timed.gap.count() > 0) {
                    finger_travel += travel;
                    finger_dx += dx;
                    finger_dy += dy;
                    // Pointer speed grows faster than finger speed: on VM 104 a
                    // finger at 6 units/ms moved the pointer ~6.5 px a unit.
                    const double speed = travel / static_cast<double>(timed.gap.count());
                    const double accel = 1.0 + 0.6 * std::pow(speed, 1.5);
                    x = std::clamp(x + dx / units_per_pixel * accel, 0.0, width - 1.0);
                    y = std::clamp(y + dy / units_per_pixel * accel, 0.0, height - 1.0);
                }
            }
            if (last.button && frame.count == 0U) { ++lifts_while_pressed; }
            last = frame;
            reported.emplace_back(static_cast<std::int32_t>(std::lround(x)), static_cast<std::int32_t>(std::lround(y)));
            while (reported.size() > 3U) { reported.pop_front(); }
        }
    }
    [[nodiscard]] std::pair<std::int32_t, std::int32_t> cursor() const {
        return reported.empty() ? std::pair {static_cast<std::int32_t>(x), static_cast<std::int32_t>(y)}
                                : reported.front();
    }
};

// The device's servo loop without a device: a frame per tick, the gain
// corrected over windows of 15 frames (120 ms).
int converge(TrackpadGestures& gestures, SimulatedGuest& guest, std::int32_t tx, std::int32_t ty,
             int limit = 3000) {
    double window_dx = guest.finger_dx, window_dy = guest.finger_dy;
    auto window_cursor = guest.cursor();
    int window_frames = 0;
    for (int tick = 0; tick < limit; ++tick) {
        const auto [cx, cy] = guest.cursor();
        const auto frames = gestures.tick_toward(tx, ty, cx, cy);
        if (frames.empty()) {
            const auto [rx, ry] = guest.cursor();
            if (std::abs(rx - tx) <= 1 && std::abs(ry - ty) <= 1 && guest.reported.size() >= 3U &&
                guest.reported.front() == guest.reported.back()) {
                return tick;
            }
            guest.apply({{guest.last, 8ms}}, gestures.config().step_units);  // time passes, the report catches up
            continue;
        }
        guest.apply(frames, gestures.config().step_units);
        if (++window_frames == 15) {
            const auto [wx, wy] = guest.cursor();
            gestures.observe(std::hypot(guest.finger_dx - window_dx, guest.finger_dy - window_dy),
                             std::hypot(wx - window_cursor.first, wy - window_cursor.second));
            window_dx = guest.finger_dx;
            window_dy = guest.finger_dy;
            window_cursor = guest.cursor();
            window_frames = 0;
        }
    }
    return -1;
}

void test_a_touch_rests_before_it_moves_and_frames_come_in_time() {
    TrackpadGestures gestures;
    const auto first = gestures.tick_toward(900, 500, 100, 100);
    CHECK(first.size() == 2U);
    if (first.size() == 2U) {
        CHECK(first[0].frame.count == 1U && first[0].gap == 0ms);    // the touch
        CHECK(first[1].frame.count == 1U && first[1].gap == 30ms);   // its first move, after resting
        CHECK(first[1].frame.contacts[0].x - first[0].frame.contacts[0].x == gestures.config().ramp_start);
        // The touch landed where the way ahead fits: left of the middle for a way to the right.
        CHECK(first[0].frame.contacts[0].x < gestures.config().width / 2);
    }
    const auto second = gestures.tick_toward(900, 500, 100, 100);
    CHECK(second.size() == 1U && second[0].gap == 8ms);
}

void test_the_pointer_converges_whatever_the_guest_speed() {
    for (const double units : {1.0, 3.0, 5.0, 8.0, 12.0}) {
        TrackpadGestures gestures;
        SimulatedGuest guest;
        guest.units_per_pixel = units;
        const auto ticks = converge(gestures, guest, 2000, 1200);
        CHECK(ticks >= 0);
        CHECK(std::abs(guest.cursor().first - 2000) <= 1 && std::abs(guest.cursor().second - 1200) <= 1);
        CHECK(guest.rested_ok && guest.small_steps);
        // Across most of the screen within a few seconds of guest time.
        CHECK(guest.time_ms < 6000.0);
        if (guest.time_ms >= 6000.0) { std::cerr << "units " << units << ": " << guest.time_ms << " ms\n"; }
        // A nearby target with the learnt gain: quickly.
        const auto start = guest.time_ms;
        CHECK(converge(gestures, guest, 1990, 1205) >= 0);
        CHECK(guest.time_ms - start < 600.0);
        if (guest.time_ms - start >= 600.0) { std::cerr << "units " << units << " near: " << guest.time_ms - start << " ms\n"; }
    }
}

void test_a_finger_near_an_edge_lands_again_with_room() {
    TrackpadGestures gestures;
    SimulatedGuest guest;
    guest.units_per_pixel = 12.0;  // a long way in surface units
    CHECK(converge(gestures, guest, 2800, 1700) >= 0);
    CHECK(std::abs(guest.cursor().first - 2800) <= 1);
    // The lift and the next touch keep their pauses.
    TrackpadGestures probe;
    probe.add_travel(4000, 0);
    std::vector<TimedFrame> all;
    for (int tick = 0; tick < 1200 && probe.travel_pending(); ++tick) {
        const auto frames = probe.tick_travel();
        all.insert(all.end(), frames.begin(), frames.end());
    }
    bool relanded = false;
    for (std::size_t index = 1; index < all.size(); ++index) {
        if (all[index].frame.count == 0U) {
            CHECK(all[index].gap == 30ms);
            if (index + 1 < all.size()) {
                CHECK(all[index + 1].gap == 120ms);
                relanded = true;
            }
        }
        for (std::uint8_t finger = 0U; finger < all[index].frame.count; ++finger) {
            CHECK(all[index].frame.contacts[finger].x >= 0 && all[index].frame.contacts[finger].x < 3528);
        }
    }
    CHECK(relanded);
}

void test_a_click_is_the_button_under_one_finger_in_time() {
    TrackpadGestures gestures;
    const auto down = gestures.button(false, true);
    CHECK(down.size() == 2U);
    if (down.size() == 2U) {
        CHECK(down[0].frame.count == 1U && !down[0].frame.button);
        CHECK(down[1].frame.button && down[1].gap == 50ms);
    }
    CHECK(gestures.button(false, true).empty());
    const auto up = gestures.button(false, false);
    CHECK(up.size() == 1U && !up[0].frame.button && up[0].frame.count == 1U && up[0].gap == 80ms);
    CHECK(gestures.button(false, false).empty());
}

void test_a_secondary_click_is_the_button_under_two_fingers() {
    TrackpadGestures gestures;
    const auto down = gestures.button(true, true);
    CHECK(down.size() == 3U);
    if (down.size() == 3U) {
        CHECK(down[1].frame.count == 2U && down[1].gap == 30ms);
        CHECK(down[2].frame.count == 2U && down[2].frame.button && down[2].gap == 50ms);
        CHECK(down[2].frame.contacts[0].id != down[2].frame.contacts[1].id);
    }
    const auto up = gestures.button(true, false);
    CHECK(up.size() == 2U && !up[0].frame.button && up[0].frame.count == 2U && up[1].frame.count == 1U);
}

void test_a_drag_keeps_its_finger_at_the_edge() {
    TrackpadGestures gestures;
    SimulatedGuest guest;
    guest.apply(gestures.button(false, true), 16);
    gestures.add_travel(5000, 0);
    for (int tick = 0; tick < 1200 && gestures.travel_pending(); ++tick) { guest.apply(gestures.tick_travel(), 16); }
    CHECK(gestures.pressed());
    CHECK(guest.lifts_while_pressed == 0);
    CHECK(guest.last.count == 1U && guest.last.contacts[0].x == gestures.config().width - 1);
}

void test_wheel_steps_are_a_two_finger_drag_with_the_content() {
    TrackpadGestures gestures;
    gestures.scroll(1, 0);                         // scroll down
    CHECK(gestures.scroll_pending());
    const auto first = gestures.tick_scroll();
    CHECK(first.size() == 2U);
    if (first.size() == 2U) {
        CHECK(first[0].frame.count == 2U && first[1].frame.count == 2U && first[1].gap == 30ms);
        CHECK(first[1].frame.contacts[0].y < first[0].frame.contacts[0].y);   // fingers up
        CHECK(first[1].frame.contacts[1].y < first[0].frame.contacts[1].y);
    }
    for (int frame = 0; frame < 3; ++frame) {      // 60 units: 16 + 16 + 16 + 12
        const auto rest = gestures.tick_scroll();
        CHECK(rest.size() == 1U && rest[0].gap == 8ms);
    }
    CHECK(!gestures.scroll_pending() && gestures.scrolling());
    const auto end = gestures.lift();
    CHECK(end.size() == 1U && end[0].frame.count == 0U && end[0].gap == 30ms && !gestures.scrolling());
    // A pointer movement after a scroll lifts the two fingers first.
    gestures.scroll(-1, 0);
    (void) gestures.tick_scroll();
    const auto step = gestures.tick_toward(10, 10, 0, 0);
    CHECK(!step.empty() && step[0].frame.count == 0U);
    // No scrolling during a press.
    TrackpadGestures pressed;
    (void) pressed.button(false, true);
    pressed.scroll(1, 0);
    CHECK(!pressed.scroll_pending());
}

void test_lift_releases_a_held_button_first() {
    TrackpadGestures gestures;
    (void) gestures.button(false, true);
    const auto frames = gestures.lift();
    CHECK(frames.size() == 2U);
    if (frames.size() == 2U) {
        CHECK(!frames[0].frame.button && frames[0].frame.count == 1U && frames[0].gap == 80ms);
        CHECK(frames[1].frame.count == 0U && frames[1].gap == 30ms);
    }
    CHECK(gestures.lift().empty());
}

void test_the_gain_learns_and_stays_bounded() {
    TrackpadGestures gestures;
    gestures.observe(30.0, 10.0);                  // too little travel to judge
    CHECK(gestures.gain() == gestures.config().initial_gain);
    gestures.observe(600.0, 2.0);                  // hardly moved: noise
    CHECK(gestures.gain() == gestures.config().initial_gain);
    for (int round = 0; round < 50; ++round) { gestures.observe(600.0, 5.0); }
    CHECK(gestures.gain() <= gestures.config().max_gain);
    for (int round = 0; round < 50; ++round) { gestures.observe(100.0, 500.0); }
    CHECK(gestures.gain() >= gestures.config().min_gain);
}

void test_open_loop_travel_replays_the_browser_movement() {
    TrackpadGestures gestures;
    gestures.add_travel(40, 0);                    // 40 px at the initial gain: 120 units
    double travel = 0.0;
    TrackpadFrame last {};
    for (int tick = 0; tick < 20 && gestures.travel_pending(); ++tick) {
        for (const auto& timed : gestures.tick_travel()) {
            if (last.count == 1U && timed.frame.count == 1U && last.contacts[0].id == timed.frame.contacts[0].id) {
                travel += timed.frame.contacts[0].x - last.contacts[0].x;
            }
            last = timed.frame;
        }
    }
    CHECK(std::abs(travel - 40.0 * gestures.config().initial_gain) <= 1.0);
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

// Reads the clickpad like the guest's trackpad stack (a touch moves the
// pointer from its third frame on) and reports the pointer back as MouseSet
// would.
struct LoopbackGuest {
    qmdp::ConsoleInputDevices* devices {nullptr};
    int read_fd {-1};
    double units_per_pixel {7.0};
    double x {300.0}, y {200.0};
    std::atomic<bool> stop {false};
    std::atomic<bool> asleep {false};   // a sleeping display: touches move nothing
    std::atomic<int> button {0};
    std::atomic<std::int32_t> button_x {-1}, button_y {-1};
    std::thread thread;

    void run() {
        std::array<std::int32_t, 2> ids {-1, -1}, px {}, py {};
        int slot = 0, touch_frames = 0;
        std::int32_t last_id = -1, last_x = 0, last_y = 0;
        devices->cursor(static_cast<std::int32_t>(x), static_cast<std::int32_t>(y));
        while (!stop.load()) {
            input_event event {};
            const auto got = ::read(read_fd, &event, sizeof(event));
            if (got != static_cast<ssize_t>(sizeof(event))) {
                std::this_thread::sleep_for(1ms);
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
                touch_frames = one && ids[0] == last_id ? touch_frames + 1 : (one ? 1 : 0);
                if (one && touch_frames >= 3 && !asleep.load()) {
                    // The simulated guest's acceleration (8 ms frames).
                    const double travel = std::hypot(px[0] - last_x, py[0] - last_y);
                    const double accel = 1.0 + 0.6 * std::pow(travel / 8.0, 1.5);
                    x = std::clamp(x + (px[0] - last_x) / units_per_pixel * accel, 0.0, 2879.0);
                    y = std::clamp(y + (py[0] - last_y) / units_per_pixel * accel, 0.0, 1799.0);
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
        std::this_thread::sleep_for(50ms);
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
    std::this_thread::sleep_for(50ms);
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
    std::this_thread::sleep_for(20ms);
    devices.point(700, 450);                       // the browser pointer arrives, then clicks
    std::this_thread::sleep_for(150ms);
    devices.point(720, 460);
    devices.button(0U, true);
    devices.button(0U, false);
    for (int wait = 0; wait < 300 && guest.button_x.load() < 0; ++wait) { std::this_thread::sleep_for(10ms); }
    CHECK(std::abs(guest.button_x.load() - 720) <= 2 && std::abs(guest.button_y.load() - 460) <= 2);
    if (std::abs(guest.button_x.load() - 720) > 2) {
        std::cerr << "click at " << guest.button_x.load() << ',' << guest.button_y.load() << '\n';
    }
    std::this_thread::sleep_for(200ms);
    CHECK(guest.button.load() == 0);
    CHECK(devices.stats().servo_steps > 0U && !devices.stats().open_loop);
    devices.stop();
    guest.stop = true;
    guest.thread.join();
}

void test_a_pointer_position_that_does_not_follow_ends_the_servo() {
    // A display that reports a pointer position the clickpad does not move
    // (a placeholder): after a few windows the worker replays the browser's
    // movement instead of pushing the guest's pointer on and on.
    Pipe trackpad;
    qmdp::ConsoleInputDevices devices(qmdp::UniqueFd {}, std::move(trackpad.write_fd), {},
                                      {}, [] { return true; });
    devices.start();
    std::atomic<bool> stop {false};
    std::thread display([&] {
        while (!stop.load()) {
            devices.cursor(20, 20);
            std::this_thread::sleep_for(16ms);
        }
    });
    std::this_thread::sleep_for(40ms);  // the display's first MouseSet came
    devices.point(1700, 900);
    for (int wait = 0; wait < 200 && !devices.stats().open_loop; ++wait) { std::this_thread::sleep_for(10ms); }
    const auto first = devices.stats();
    CHECK(first.open_loop);
    CHECK(first.servo_steps <= 80U);
    std::this_thread::sleep_for(200ms);
    CHECK(devices.stats().servo_steps == first.servo_steps);
    std::this_thread::sleep_for(400ms);           // the idle finger lifts
    (void) trackpad.drain();
    devices.point(1740, 900);                      // replayed: 40 px to the right
    std::this_thread::sleep_for(300ms);
    const auto events = trackpad.drain();
    CHECK(devices.stats().servo_steps == first.servo_steps);
    std::int32_t first_x = -1, last_x = -1;
    for (const auto& event : events) {
        if (event.type == EV_ABS && event.code == ABS_MT_POSITION_X) {
            if (first_x < 0) { first_x = event.value; }
            last_x = event.value;
        }
    }
    CHECK(first_x >= 0 && last_x - first_x >= 100);
    stop = true;
    display.join();
    devices.stop();
}

void test_a_pointer_that_starts_to_follow_brings_the_servo_back() {
    // 2026-12-21, VM 104: the display slept when the console came, so the
    // first touches moved nothing and the worker went open loop.  After the
    // guest woke, the replayed movement drifted its pointer to the screen's
    // left edge while the browser's pointer was in the middle.  Once the
    // pointer follows the replay, the servo steers onto the browser again.
    Pipe trackpad;
    LoopbackGuest guest;
    guest.read_fd = trackpad.read_fd;
    guest.asleep = true;
    qmdp::ConsoleInputDevices devices(qmdp::UniqueFd {}, std::move(trackpad.write_fd), {},
                                      {}, [] { return true; });
    guest.devices = &devices;
    devices.start();
    guest.thread = std::thread(&LoopbackGuest::run, &guest);
    std::this_thread::sleep_for(20ms);
    devices.point(1700, 900);
    for (int wait = 0; wait < 300 && !devices.stats().open_loop; ++wait) { std::this_thread::sleep_for(10ms); }
    CHECK(devices.stats().open_loop);
    guest.asleep = false;                          // the display wakes
    for (int step = 1; step <= 40; ++step) {      // the browser goes on, 400 px right
        devices.point(1700 + 10 * step, 900);
        std::this_thread::sleep_for(12ms);
    }
    for (int wait = 0; wait < 300 && devices.stats().open_loop; ++wait) { std::this_thread::sleep_for(10ms); }
    CHECK(!devices.stats().open_loop && devices.stats().open_loop_recoveries == 1U);
    // The pointer, still near where it slept, crosses most of the screen.
    std::this_thread::sleep_for(3000ms);
    devices.point(2100, 900);
    devices.button(0U, true);
    devices.button(0U, false);
    for (int wait = 0; wait < 300 && guest.button_x.load() < 0; ++wait) { std::this_thread::sleep_for(10ms); }
    CHECK(std::abs(guest.button_x.load() - 2100) <= 2 && std::abs(guest.button_y.load() - 900) <= 2);
    if (std::abs(guest.button_x.load() - 2100) > 2 || std::abs(guest.button_y.load() - 900) > 2) {
        std::cerr << "click at " << guest.button_x.load() << ',' << guest.button_y.load() << '\n';
    }
    devices.stop();
    guest.stop = true;
    guest.thread.join();
}

void test_a_hidden_pointer_is_not_steered_on() {
    // macOS hides its pointer while typing; MouseSet then says on=0 and the
    // position means nothing: the browser's movement is replayed.
    Pipe trackpad;
    qmdp::ConsoleInputDevices devices(qmdp::UniqueFd {}, std::move(trackpad.write_fd), {},
                                      {}, [] { return true; });
    devices.start();
    devices.cursor(500, 500, false);
    devices.point(800, 600);                       // the start of the movement
    std::this_thread::sleep_for(30ms);
    devices.point(840, 600);
    std::this_thread::sleep_for(150ms);
    CHECK(devices.stats().servo_steps == 0U);
    CHECK(devices.stats().frames > 0U);
    CHECK(!devices.stats().open_loop);
    devices.stop();
}

}  // namespace

int main() {
    test_key_table();
    test_a_touch_rests_before_it_moves_and_frames_come_in_time();
    test_the_pointer_converges_whatever_the_guest_speed();
    test_a_finger_near_an_edge_lands_again_with_room();
    test_a_click_is_the_button_under_one_finger_in_time();
    test_a_secondary_click_is_the_button_under_two_fingers();
    test_a_drag_keeps_its_finger_at_the_edge();
    test_wheel_steps_are_a_two_finger_drag_with_the_content();
    test_lift_releases_a_held_button_first();
    test_the_gain_learns_and_stays_bounded();
    test_open_loop_travel_replays_the_browser_movement();
    test_keys_go_out_only_while_the_guest_holds_the_keyboard();
    test_a_click_lands_where_the_browser_points();
    test_a_pointer_position_that_does_not_follow_ends_the_servo();
    test_a_pointer_that_starts_to_follow_brings_the_servo_back();
    test_a_hidden_pointer_is_not_steered_on();
    if (failures != 0) {
        std::cerr << failures << " console input check(s) failed\n";
        return EXIT_FAILURE;
    }
    std::cout << "console input tests passed\n";
    return EXIT_SUCCESS;
}
