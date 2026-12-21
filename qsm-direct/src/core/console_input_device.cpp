#include "core/console_input_device.hpp"

#include <array>
#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <iostream>
#include <linux/input.h>
#include <linux/uinput.h>
#include <sys/ioctl.h>
#include <unistd.h>
#include <vector>

namespace qmdp {

namespace {

using namespace std::chrono_literals;

// A click waits this long for the pointer to arrive where the browser points.
constexpr auto click_convergence = 1500ms;
constexpr auto pointer_lift_after = 300ms;
constexpr auto scroll_lift_after = 150ms;
constexpr auto attachment_cache = 100ms;
// The servo's measuring window: finger travel against the pointer's way.
// A pointer position that stays put over several windows of real travel is
// not the guest's pointer (a placeholder, or one the clickpad does not
// drive): steering on it would only push the pointer away.
constexpr auto servo_window = 120ms;
constexpr double still_window_units = 60.0;
constexpr int still_windows_limit = 3;

void append(std::vector<input_event>& events, std::uint16_t type, std::uint16_t code, std::int32_t value) {
    input_event event {};
    event.type = type;
    event.code = code;
    event.value = value;
    events.push_back(event);
}

// Protocol B: only what changed, per slot, then the single-touch mirror,
// the tool count and the clickpad button, closed by one SYN_REPORT.
std::vector<input_event> encode(const TrackpadFrame& from, const TrackpadFrame& to, int& slot) {
    std::vector<input_event> events;
    for (int index = 0; index < 2; ++index) {
        const auto* before = index < from.count ? &from.contacts[static_cast<std::size_t>(index)] : nullptr;
        const auto* after = index < to.count ? &to.contacts[static_cast<std::size_t>(index)] : nullptr;
        if ((before == nullptr && after == nullptr) || (before && after && *before == *after)) { continue; }
        if (slot != index) {
            append(events, EV_ABS, ABS_MT_SLOT, index);
            slot = index;
        }
        if (after == nullptr) {
            append(events, EV_ABS, ABS_MT_TRACKING_ID, -1);
            continue;
        }
        const bool fresh = before == nullptr || before->id != after->id;
        if (fresh) { append(events, EV_ABS, ABS_MT_TRACKING_ID, after->id); }
        if (fresh || before->x != after->x) { append(events, EV_ABS, ABS_MT_POSITION_X, after->x); }
        if (fresh || before->y != after->y) { append(events, EV_ABS, ABS_MT_POSITION_Y, after->y); }
    }
    if ((from.count != 0U) != (to.count != 0U)) { append(events, EV_KEY, BTN_TOUCH, to.count != 0U); }
    if ((from.count == 1U) != (to.count == 1U)) { append(events, EV_KEY, BTN_TOOL_FINGER, to.count == 1U); }
    if ((from.count == 2U) != (to.count == 2U)) { append(events, EV_KEY, BTN_TOOL_DOUBLETAP, to.count == 2U); }
    if (to.count != 0U && (from.count == 0U || from.contacts[0].x != to.contacts[0].x ||
                           from.contacts[0].y != to.contacts[0].y)) {
        append(events, EV_ABS, ABS_X, to.contacts[0].x);
        append(events, EV_ABS, ABS_Y, to.contacts[0].y);
    }
    if (from.button != to.button) { append(events, EV_KEY, BTN_LEFT, to.button); }
    append(events, EV_SYN, SYN_REPORT, 0);
    return events;
}

bool write_all(int fd, const std::vector<input_event>& events) {
    const auto* data = reinterpret_cast<const char*>(events.data());
    std::size_t left = events.size() * sizeof(input_event);
    while (left != 0U) {
        const auto written = ::write(fd, data, left);
        if (written < 0) {
            if (errno == EINTR) { continue; }
            return false;
        }
        data += written;
        left -= static_cast<std::size_t>(written);
    }
    return true;
}

}  // namespace

UinputGrabProbe::UinputGrabProbe(int uinput_fd) : uinput_fd_(uinput_fd) {}

bool UinputGrabProbe::grabbed_by_another() {
    if (!event_fd_) {
        std::array<char, 64> sysname {};
        if (::ioctl(uinput_fd_, UI_GET_SYSNAME(sysname.size() - 1U), sysname.data()) < 0) { return false; }
        const std::string directory = std::string("/sys/devices/virtual/input/") + sysname.data();
        DIR* listing = ::opendir(directory.c_str());
        if (listing == nullptr) { return false; }
        std::string node;
        while (const auto* entry = ::readdir(listing)) {
            if (std::strncmp(entry->d_name, "event", 5U) == 0) {
                node = std::string("/dev/input/") + entry->d_name;
                break;
            }
        }
        ::closedir(listing);
        if (node.empty()) { return false; }
        event_fd_.reset(::open(node.c_str(), O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW));
        if (!event_fd_) { return false; }
    }
    if (::ioctl(event_fd_.get(), EVIOCGRAB, 1) == 0) {
        // Nobody had it: give it back at once, nothing is written.
        (void) ::ioctl(event_fd_.get(), EVIOCGRAB, 0);
        return false;
    }
    return errno == EBUSY;
}

ConsoleInputDevices::ConsoleInputDevices(UniqueFd keyboard, UniqueFd trackpad, TrackpadGestures::Config config,
                                         Attached keyboard_attached, Attached trackpad_attached)
    : keyboard_(std::move(keyboard)), trackpad_(std::move(trackpad)),
      keyboard_attached_(std::move(keyboard_attached)), trackpad_attached_(std::move(trackpad_attached)),
      gestures_(config) {
    if (keyboard_ && !keyboard_attached_) { keyboard_probe_.emplace(keyboard_.get()); }
    if (trackpad_ && !trackpad_attached_) { trackpad_probe_.emplace(trackpad_.get()); }
}

ConsoleInputDevices::~ConsoleInputDevices() { stop(); }

void ConsoleInputDevices::start() {
    std::lock_guard lock(mutex_);
    if (running_) { return; }
    running_ = true;
    stopping_ = false;
    thread_ = std::thread(&ConsoleInputDevices::run, this);
}

void ConsoleInputDevices::stop() noexcept {
    {
        std::lock_guard lock(mutex_);
        if (!running_) { return; }
        stopping_ = true;
    }
    wake_.notify_all();
    if (thread_.joinable()) { thread_.join(); }
    std::lock_guard lock(mutex_);
    running_ = false;
}

void ConsoleInputDevices::key(std::uint32_t qnum, bool down) {
    {
        std::lock_guard lock(mutex_);
        queue_.push_back({Kind::key, static_cast<std::int32_t>(qnum), down ? 1 : 0});
    }
    wake_.notify_all();
}

void ConsoleInputDevices::point(std::int32_t x, std::int32_t y) {
    {
        std::lock_guard lock(mutex_);
        // Only the newest target matters while the guest catches up.
        if (!queue_.empty() && queue_.back().kind == Kind::point) {
            queue_.back().a = x;
            queue_.back().b = y;
        } else {
            queue_.push_back({Kind::point, x, y});
        }
    }
    wake_.notify_all();
}

void ConsoleInputDevices::button(std::uint8_t qemu_button, bool down) {
    {
        std::lock_guard lock(mutex_);
        queue_.push_back({Kind::button, qemu_button, down ? 1 : 0});
    }
    wake_.notify_all();
}

void ConsoleInputDevices::scroll(std::int32_t vertical, std::int32_t horizontal) {
    {
        std::lock_guard lock(mutex_);
        queue_.push_back({Kind::scroll, vertical, horizontal});
    }
    wake_.notify_all();
}

void ConsoleInputDevices::cursor(std::int32_t x, std::int32_t y, bool visible) {
    {
        std::lock_guard lock(mutex_);
        cursor_x_ = x;
        cursor_y_ = y;
        cursor_visible_ = visible;
        ++cursor_sequence_;
    }
    wake_.notify_all();
}

ConsoleInputDevices::Stats ConsoleInputDevices::stats() const {
    std::lock_guard lock(mutex_);
    return stats_;
}

void ConsoleInputDevices::note_attachment(bool keyboard, bool now) {
    auto& reported = reported_[keyboard ? 0U : 1U];
    if (reported && *reported == now) { return; }
    reported = now;
    std::cerr << "QSM_DIRECT_CONSOLE_INPUT device=" << (keyboard ? "keyboard" : "trackpad")
              << " attached=" << (now ? "yes" : "no")
              << (now ? "" : " (no guest device function holds it: its input is not sent)") << '\n'
              << std::flush;
}

bool ConsoleInputDevices::attached(bool keyboard) {
    auto& cache = attachment_[keyboard ? 0U : 1U];
    const auto now = Clock::now();
    if (!cache.known || now - cache.checked >= attachment_cache) {
        bool value = false;
        if (keyboard) {
            value = keyboard_attached_ ? keyboard_attached_() : keyboard_probe_->grabbed_by_another();
        } else {
            value = trackpad_attached_ ? trackpad_attached_() : trackpad_probe_->grabbed_by_another();
        }
        cache = {value, true, now};
        note_attachment(keyboard, value);
        std::lock_guard lock(mutex_);
        (keyboard ? stats_.keyboard_attached : stats_.trackpad_attached) = value;
    }
    return cache.value;
}

void ConsoleInputDevices::write_key(std::uint16_t code, bool down) {
    if (!keyboard_ || write_failed_) { return; }
    if (!attached(true)) {
        std::lock_guard lock(mutex_);
        ++stats_.dropped;
        return;
    }
    std::vector<input_event> events;
    append(events, EV_KEY, code, down ? 1 : 0);
    append(events, EV_SYN, SYN_REPORT, 0);
    if (!write_all(keyboard_.get(), events)) {
        write_failed_ = true;
        std::cerr << "QSM_DIRECT_CONSOLE_INPUT write failed device=keyboard error=" << std::strerror(errno)
                  << '\n' << std::flush;
        return;
    }
    if (down) { held_keys_.insert(code); } else { held_keys_.erase(code); }
    std::lock_guard lock(mutex_);
    ++stats_.keys;
}

void ConsoleInputDevices::write_frames(const std::vector<TimedFrame>& frames) {
    if (!trackpad_ || write_failed_ || frames.empty()) { return; }
    if (!attached(false)) {
        std::lock_guard lock(mutex_);
        stats_.dropped += frames.size();
        return;
    }
    for (const auto& timed : frames) {
        // Each frame in its own time: the guest's trackpad stack reads speed
        // from the frames' times, and a touch needs a few of them to move.
        const auto due = written_at_ + timed.gap;
        if (Clock::now() < due) { std::this_thread::sleep_until(due); }
        const auto& frame = timed.frame;
        const auto events = encode(written_, frame, slot_);
        if (!write_all(trackpad_.get(), events)) {
            write_failed_ = true;
            std::cerr << "QSM_DIRECT_CONSOLE_INPUT write failed device=trackpad error=" << std::strerror(errno)
                      << '\n' << std::flush;
            return;
        }
        if (written_.count == 1U && frame.count == 1U && written_.contacts[0].id == frame.contacts[0].id) {
            window_dx_ += frame.contacts[0].x - written_.contacts[0].x;
            window_dy_ += frame.contacts[0].y - written_.contacts[0].y;
        }
        written_ = frame;
        written_at_ = Clock::now();
    }
    std::lock_guard lock(mutex_);
    stats_.frames += frames.size();
}

bool ConsoleInputDevices::frame_due(Clock::time_point now) const noexcept {
    return now >= written_at_ + gestures_.config().frame_interval;
}

void ConsoleInputDevices::execute(const Command& command) {
    const auto now = Clock::now();
    switch (command.kind) {
    case Kind::key: {
        const auto code = qnum_to_linux_key(static_cast<std::uint32_t>(command.a));
        if (code == 0U) { return; }
        if (command.b != 0 || held_keys_.contains(code)) { write_key(code, command.b != 0); }
        return;
    }
    case Kind::point: {
        bool known = false;
        {
            std::lock_guard lock(mutex_);
            known = cursor_sequence_ != 0U && cursor_visible_;
        }
        const bool closed_loop = known && !open_loop_;
        if (!closed_loop && last_point_) {
            // No usable guest pointer position: replay the browser's movement.
            gestures_.add_travel(command.a - last_point_->first, command.b - last_point_->second);
        }
        last_point_ = std::pair {command.a, command.b};
        target_ = last_point_;
        // Steering onto the position: a movement still owed from a hidden
        // pointer would push it off again after it arrived.
        if (closed_loop) { gestures_.drop_travel(); }
        servo_active_ = closed_loop;
        last_pointer_activity_ = now;
        return;
    }
    case Kind::button: {
        const auto index = static_cast<std::size_t>(command.a);
        if (index >= held_buttons_.size() || index == 1U) { return; }  // a clickpad has no middle button
        const bool down = command.b != 0;
        if (down == held_buttons_[index]) { return; }
        if (down) { converge(now + click_convergence); }
        write_frames(gestures_.button(index == 2U, down));
        held_buttons_[index] = down;
        last_pointer_activity_ = Clock::now();
        return;
    }
    case Kind::scroll:
        gestures_.scroll(command.a, command.b);
        last_scroll_ = now;
        return;
    }
}

void ConsoleInputDevices::servo(Clock::time_point now) {
    if (!servo_active_ || !target_ || !trackpad_ || !frame_due(now)) { return; }
    std::int32_t x = 0, y = 0;
    bool visible = true;
    {
        std::lock_guard lock(mutex_);
        x = cursor_x_;
        y = cursor_y_;
        visible = cursor_visible_;
    }
    if (!visible) {
        // Nothing to steer on: the next movement is replayed instead.
        servo_active_ = false;
        window_open_ = false;
        return;
    }
    if (!window_open_) {
        window_open_ = true;
        window_start_ = now;
        window_cursor_x_ = x;
        window_cursor_y_ = y;
        window_dx_ = window_dy_ = 0.0;
    } else if (now - window_start_ >= servo_window) {
        const auto moved = std::hypot(static_cast<double>(x - window_cursor_x_), static_cast<double>(y - window_cursor_y_));
        const auto travel = std::hypot(window_dx_, window_dy_);
        if (travel >= still_window_units) {
            if (moved < 1.0) {
                if (++still_windows_ >= still_windows_limit) {
                    open_loop_ = true;
                    servo_active_ = false;
                    window_open_ = false;
                    std::cerr << "QSM_DIRECT_CONSOLE_INPUT pointer=open-loop (the guest's pointer position did not "
                                 "follow the clickpad for " << still_windows_ << " windows)\n" << std::flush;
                    std::lock_guard lock(mutex_);
                    stats_.open_loop = true;
                    return;
                }
            } else {
                still_windows_ = 0;
                gestures_.observe(travel, moved);
            }
        }
        window_start_ = now;
        window_cursor_x_ = x;
        window_cursor_y_ = y;
        window_dx_ = window_dy_ = 0.0;
    }
    const auto frames = gestures_.tick_toward(target_->first, target_->second, x, y);
    if (frames.empty()) {
        if (gestures_.arrived()) {
            servo_active_ = false;
            window_open_ = false;
        } else {
            written_at_ = Clock::now();  // settling: the next look is a frame later
        }
        return;
    }
    write_frames(frames);
    last_pointer_activity_ = Clock::now();
    std::lock_guard lock(mutex_);
    ++stats_.servo_steps;
}

void ConsoleInputDevices::converge(Clock::time_point deadline) {
    for (;;) {
        const auto now = Clock::now();
        if (now >= deadline) { return; }
        if (servo_active_) { servo(now); }
        else if (gestures_.travel_pending()) { pointer_ticks(now); }
        else { return; }
        std::unique_lock lock(mutex_);
        wake_.wait_until(lock, std::min(deadline, written_at_ + gestures_.config().frame_interval),
                         [&] { return stopping_; });
        if (stopping_) { return; }
    }
}

void ConsoleInputDevices::pointer_ticks(Clock::time_point now) {
    if (!trackpad_ || !frame_due(now)) { return; }
    if (servo_active_) {
        servo(now);
    } else if (gestures_.travel_pending()) {
        write_frames(gestures_.tick_travel());
        last_pointer_activity_ = Clock::now();
        if (open_loop_) { watch_open_loop(last_pointer_activity_); }
    } else if (gestures_.scroll_pending()) {
        write_frames(gestures_.tick_scroll());
        last_scroll_ = Clock::now();
    }
}

// Open loop is not for good.  A pointer that stood still can start to follow:
// on 2026-12-21 VM 104's display was asleep when a console came, the first
// touches did not move its pointer, and the whole session then replayed the
// browser's movement through the guest's acceleration, so the guest's pointer
// drifted to the screen's edge while the browser's was in the middle.  The
// replayed travel is measured in the servo's windows; a pointer that goes its
// way brings the servo back onto the browser's position.  A placeholder
// position never moves and stays in open loop.
void ConsoleInputDevices::watch_open_loop(Clock::time_point now) {
    std::int32_t x = 0, y = 0;
    bool visible = true;
    {
        std::lock_guard lock(mutex_);
        x = cursor_x_;
        y = cursor_y_;
        visible = cursor_visible_;
    }
    const auto elapsed = now - window_start_;
    const auto restart = [&] {
        window_open_ = visible;
        window_start_ = now;
        window_cursor_x_ = x;
        window_cursor_y_ = y;
        window_dx_ = window_dy_ = 0.0;
    };
    // A hidden pointer's position says nothing, and a window left open over
    // a pause in the movement would count other devices' way too.
    if (!visible || !window_open_ || elapsed >= 3 * servo_window) {
        restart();
        return;
    }
    if (elapsed < servo_window) { return; }
    const double mx = x - window_cursor_x_, my = y - window_cursor_y_;
    const bool followed = std::hypot(window_dx_, window_dy_) >= still_window_units && std::hypot(mx, my) >= 1.0 &&
                          mx * window_dx_ + my * window_dy_ > 0.0;
    if (!followed) {
        restart();
        return;
    }
    open_loop_ = false;
    still_windows_ = 0;
    window_open_ = false;
    gestures_.drop_travel();
    target_ = last_point_;
    servo_active_ = target_.has_value();
    std::cerr << "QSM_DIRECT_CONSOLE_INPUT pointer=closed-loop (the guest's pointer follows the clickpad again: "
                 "steering onto the browser's position)\n" << std::flush;
    std::lock_guard lock(mutex_);
    stats_.open_loop = false;
    ++stats_.open_loop_recoveries;
}

void ConsoleInputDevices::idle(Clock::time_point now) {
    if (gestures_.scrolling()) {
        if (!gestures_.scroll_pending() && now - last_scroll_ >= scroll_lift_after) { write_frames(gestures_.lift()); }
        return;
    }
    if (gestures_.touching() && !gestures_.pressed() && !servo_active_ && !gestures_.travel_pending() &&
        now - last_pointer_activity_ >= pointer_lift_after) {
        write_frames(gestures_.lift());
    }
}

void ConsoleInputDevices::run() noexcept {
    try {
        for (;;) {
            std::deque<Command> commands;
            bool stopping = false;
            {
                std::unique_lock lock(mutex_);
                const bool moving = servo_active_ || gestures_.travel_pending() || gestures_.scroll_pending();
                if (queue_.empty() && !stopping_) {
                    if (moving) {
                        wake_.wait_until(lock, written_at_ + gestures_.config().frame_interval);
                    } else if (gestures_.touching()) {
                        wake_.wait_for(lock, 50ms);
                    } else {
                        wake_.wait(lock, [&] { return !queue_.empty() || stopping_; });
                    }
                }
                commands.swap(queue_);
                stopping = stopping_;
            }
            for (const auto& command : commands) { execute(command); }
            const auto now = Clock::now();
            pointer_ticks(now);
            idle(Clock::now());
            if (stopping) { break; }
        }
        // Nothing stays pressed in the guest after the console goes.
        servo_active_ = false;
        write_frames(gestures_.lift());
        for (const auto code : std::vector<std::uint16_t>(held_keys_.begin(), held_keys_.end())) {
            write_key(code, false);
        }
    } catch (const std::exception& error) {
        std::cerr << "QSM_DIRECT_CONSOLE_INPUT stopped error=" << error.what() << '\n' << std::flush;
    } catch (...) {
        std::cerr << "QSM_DIRECT_CONSOLE_INPUT stopped\n" << std::flush;
    }
}

}  // namespace qmdp
