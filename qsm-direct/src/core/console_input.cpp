#include "core/console_input.hpp"

#include <algorithm>
#include <cmath>
#include <cstdlib>

namespace qmdp {

namespace {

using namespace std::chrono_literals;

// keycodemapdb (QEMU's subprojects/keycodemapdb/data/keymaps.csv): the Linux
// keycode of each AT set 1 code, indexed by QEMU's number for it.  0x54 and
// 0xb7 are both SysRq/Print: QEMU sends either for the browser's PrintScreen.
constexpr std::array<std::uint8_t, 256> qnum_linux {
      0,   1,   2,   3,   4,   5,   6,   7,   8,   9,  10,  11,  12,  13,  14,  15,  // 0x00
     16,  17,  18,  19,  20,  21,  22,  23,  24,  25,  26,  27,  28,  29,  30,  31,  // 0x10
     32,  33,  34,  35,  36,  37,  38,  39,  40,  41,  42,  43,  44,  45,  46,  47,  // 0x20
     48,  49,  50,  51,  52,  53,  54,  55,  56,  57,  58,  59,  60,  61,  62,  63,  // 0x30
     64,  65,  66,  67,  68,  69,  70,  71,  72,  73,  74,  75,  76,  77,  78,  79,  // 0x40
     80,  81,  82,  83,  99, 186,  86,  87,  88, 117, 190, 101,  95, 183, 184, 185,  // 0x50
      0,   0,   0, 169, 134, 135, 141, 144, 145, 146, 151, 153, 161, 193,   0, 194,  // 0x60
     93, 123, 122,  89, 191, 177,  85,  91,  90,  92,   0,  94,   0, 124, 121,   0,  // 0x70
      0, 171, 150, 187, 189, 129, 130, 131, 176, 181, 182, 120, 132,   0, 233, 178,  // 0x80
    165,   0, 152, 147, 222, 195, 196, 149, 168, 163, 197, 198,  96,  97, 139, 148,  // 0x90
    113, 140, 164, 160, 166, 205, 154, 199, 200, 201,   0, 202, 203, 204, 114, 206,  // 0xa0
    115, 167, 172, 207, 208,  98, 209,  99, 100, 210, 211, 212, 137, 213, 214, 215,  // 0xb0
    216, 136, 218, 219, 220, 221, 119, 102, 103, 104, 223, 105, 224, 106, 118, 107,  // 0xc0
    108, 109, 110, 111, 225, 234, 227, 228, 229, 230, 231, 125, 126, 127, 116, 142,  // 0xd0
      0,   0,   0, 143, 232, 217, 156, 173, 128, 159, 158, 157, 155, 226,   0, 112,  // 0xe0
    235, 236, 237, 238, 239, 138, 179, 188, 133, 192,   0, 180,   0, 162,   0,   0,  // 0xf0
};

std::int32_t clamp_step(double value, std::int32_t limit, std::int32_t sign_of) noexcept {
    auto step = static_cast<std::int32_t>(std::lround(value));
    step = std::clamp(step, -limit, limit);
    if (step == 0 && sign_of != 0) { step = sign_of > 0 ? 1 : -1; }
    return step;
}

}  // namespace

std::uint16_t qnum_to_linux_key(std::uint32_t qnum) noexcept {
    return qnum < qnum_linux.size() ? qnum_linux[qnum] : 0U;
}

TrackpadGestures::TrackpadGestures(Config config) noexcept
    : config_(config), gain_(std::clamp(config.initial_gain, config.min_gain, config.max_gain)) {}

TrackpadFrame TrackpadGestures::frame() const noexcept {
    TrackpadFrame result;
    result.count = count_;
    for (std::uint8_t index = 0U; index < count_; ++index) { result.contacts[index] = contacts_[index]; }
    result.button = button_;
    return result;
}

void TrackpadGestures::push(std::vector<TimedFrame>& frames, std::chrono::milliseconds gap) {
    frames.push_back({frame(), gap});
    lifted_ = count_ == 0U;
}

void TrackpadGestures::lift_into(std::vector<TimedFrame>& frames) {
    if (button_) {
        button_ = false;
        push(frames, config_.release_after);
    }
    secondary_ = false;
    scrolling_ = false;
    if (count_ != 0U) {
        count_ = 0U;
        contacts_ = {};
        push(frames, config_.lift_hold);
    }
    rested_ = false;
}

void TrackpadGestures::touch(std::vector<TimedFrame>& frames, std::uint8_t fingers, std::int32_t dx,
                             std::int32_t dy) {
    // Land where the whole way ahead fits: half of it before the middle.
    const auto half_gap = fingers == 2U ? config_.finger_gap / 2 : 0;
    const auto start = [&](std::int32_t size, std::int32_t way, std::int32_t inset) {
        const auto low = config_.margin + inset, high = size - config_.margin - inset - 1;
        return std::clamp(size / 2 - way / 2, low, std::max(low, high));
    };
    const auto x = start(config_.width, dx, half_gap), y = start(config_.height, dy, 0);
    if (fingers == 2U) {
        contacts_[0] = {next_id_++, x - half_gap, y};
        contacts_[1] = {next_id_++, x + half_gap, y};
    } else {
        contacts_[0] = {next_id_++, x, y};
        contacts_[1] = {};
    }
    if (next_id_ > 0xffff) { next_id_ = 1; }
    count_ = fingers;
    rested_ = false;
    push(frames, lifted_ ? config_.lift_pause : std::chrono::milliseconds {0});
}

void TrackpadGestures::move(std::vector<TimedFrame>& frames, std::int32_t dx, std::int32_t dy,
                            std::uint8_t fingers) {
    if (count_ != fingers) {
        if (count_ != 0U) { lift_into(frames); }
        touch(frames, fingers, dx, dy);
    }
    const auto inside = [&](const TrackpadContact& contact) {
        const auto x = contact.x + dx, y = contact.y + dy;
        return x >= config_.margin && x < config_.width - config_.margin &&
               y >= config_.margin && y < config_.height - config_.margin;
    };
    bool fits = true;
    for (std::uint8_t index = 0U; index < count_; ++index) { fits = fits && inside(contacts_[index]); }
    if (!fits && !button_) {
        // Near an edge: lift, and land again with room ahead.
        const bool scroll = scrolling_;
        lift_into(frames);
        touch(frames, fingers, dx * 64, dy * 64);
        scrolling_ = scroll;
    }
    for (std::uint8_t index = 0U; index < count_; ++index) {
        auto& contact = contacts_[index];
        // A drag keeps its finger: it goes as far as the surface allows.
        contact.x = std::clamp(contact.x + dx, 0, config_.width - 1);
        contact.y = std::clamp(contact.y + dy, 0, config_.height - 1);
    }
    push(frames, rested_ ? config_.frame_interval : config_.touch_dwell);
    rested_ = true;
}

std::vector<TimedFrame> TrackpadGestures::tick_toward(std::int32_t target_x, std::int32_t target_y,
                                                      std::int32_t cursor_x, std::int32_t cursor_y) {
    std::vector<TimedFrame> frames;
    const auto ex = target_x - cursor_x, ey = target_y - cursor_y;
    arrived_ = std::abs(ex) <= 1 && std::abs(ey) <= 1;
    if (arrived_) {
        settle_ = 0;
        return frames;
    }
    const bool near = std::abs(ex) <= config_.near_pixels && std::abs(ey) <= config_.near_pixels;
    if (near && settle_ > 0) {
        --settle_;
        return frames;
    }
    settle_ = near ? config_.settle_frames : 0;
    if (scrolling_) { lift_into(frames); }
    if (count_ == 0U) {
        touch(frames, 1U, static_cast<std::int32_t>(std::lround(ex * gain_)),
              static_cast<std::int32_t>(std::lround(ey * gain_)));
    }
    const auto share = gain_ * (near ? config_.near_share : config_.share);
    auto ux = clamp_step(ex * share, config_.step_units, ex);
    auto uy = clamp_step(ey * share, config_.step_units, ey);
    // Speed up gently, and start again on a turn.
    const bool turned = (ux != 0 && last_ux_ != 0 && (ux > 0) != (last_ux_ > 0)) ||
                        (uy != 0 && last_uy_ != 0 && (uy > 0) != (last_uy_ > 0));
    ramp_ = (turned || !rested_) ? config_.ramp_start : std::min(config_.step_units, ramp_ + config_.ramp_units);
    ux = std::clamp(ux, -ramp_, ramp_);
    uy = std::clamp(uy, -ramp_, ramp_);
    last_ux_ = ux;
    last_uy_ = uy;
    move(frames, ux, uy, 1U);
    return frames;
}

void TrackpadGestures::add_travel(std::int32_t dx, std::int32_t dy) noexcept {
    travel_x_ += dx * gain_;
    travel_y_ += dy * gain_;
}

bool TrackpadGestures::travel_pending() const noexcept {
    return std::abs(travel_x_) >= 1.0 || std::abs(travel_y_) >= 1.0;
}

std::vector<TimedFrame> TrackpadGestures::tick_travel() {
    std::vector<TimedFrame> frames;
    if (!travel_pending()) { return frames; }
    if (scrolling_) { lift_into(frames); }
    if (count_ == 0U) {
        touch(frames, 1U, static_cast<std::int32_t>(std::lround(travel_x_)),
              static_cast<std::int32_t>(std::lround(travel_y_)));
    }
    const auto ux = std::clamp(static_cast<std::int32_t>(std::lround(travel_x_)), -config_.step_units,
                               config_.step_units);
    const auto uy = std::clamp(static_cast<std::int32_t>(std::lround(travel_y_)), -config_.step_units,
                               config_.step_units);
    travel_x_ -= ux;
    travel_y_ -= uy;
    move(frames, ux, uy, 1U);
    return frames;
}

void TrackpadGestures::observe(double finger_units, double cursor_pixels) noexcept {
    if (finger_units < 40.0 || cursor_pixels < 4.0) { return; }
    gain_ = std::clamp(0.7 * gain_ + 0.3 * (finger_units / cursor_pixels), config_.min_gain, config_.max_gain);
}

std::vector<TimedFrame> TrackpadGestures::button(bool secondary, bool down) {
    std::vector<TimedFrame> frames;
    if (down) {
        if (button_) { return frames; }
        if (scrolling_) { lift_into(frames); }
        if (count_ == 0U) { touch(frames, 1U, 0, 0); }
        if (secondary && count_ == 1U) {
            // The second finger beside the first, on the side with room.
            const auto beside = contacts_[0].x < config_.width / 2 ? config_.finger_gap : -config_.finger_gap;
            contacts_[1] = {next_id_++, contacts_[0].x + beside, contacts_[0].y};
            if (next_id_ > 0xffff) { next_id_ = 1; }
            count_ = 2U;
            push(frames, rested_ ? config_.frame_interval : config_.touch_dwell);
            rested_ = true;
        }
        button_ = true;
        secondary_ = secondary && count_ == 2U;
        push(frames, config_.press_after);
        rested_ = true;
        return frames;
    }
    if (!button_) { return frames; }
    button_ = false;
    push(frames, config_.release_after);
    if (secondary_ && count_ == 2U) {
        count_ = 1U;
        contacts_[1] = {};
        push(frames, config_.press_after);
    }
    secondary_ = false;
    return frames;
}

void TrackpadGestures::scroll(std::int32_t vertical, std::int32_t horizontal) noexcept {
    if (button_) { return; }
    // Fingers move with the content, as on a Mac's trackpad with natural
    // scrolling: scrolling down (deltaY > 0) moves them up.
    scroll_x_ -= static_cast<double>(horizontal) * config_.scroll_units;
    scroll_y_ -= static_cast<double>(vertical) * config_.scroll_units;
}

bool TrackpadGestures::scroll_pending() const noexcept {
    return std::abs(scroll_x_) >= 1.0 || std::abs(scroll_y_) >= 1.0;
}

std::vector<TimedFrame> TrackpadGestures::tick_scroll() {
    std::vector<TimedFrame> frames;
    if (!scroll_pending()) { return frames; }
    if (button_) {
        scroll_x_ = scroll_y_ = 0.0;
        return frames;
    }
    if (!scrolling_ || count_ != 2U) {
        if (count_ != 0U) { lift_into(frames); }
        touch(frames, 2U, static_cast<std::int32_t>(std::lround(scroll_x_)),
              static_cast<std::int32_t>(std::lround(scroll_y_)));
        scrolling_ = true;
    }
    const auto ux = std::clamp(static_cast<std::int32_t>(std::lround(scroll_x_)), -config_.step_units,
                               config_.step_units);
    const auto uy = std::clamp(static_cast<std::int32_t>(std::lround(scroll_y_)), -config_.step_units,
                               config_.step_units);
    scroll_x_ -= ux;
    scroll_y_ -= uy;
    move(frames, ux, uy, 2U);
    scrolling_ = true;
    return frames;
}

std::vector<TimedFrame> TrackpadGestures::lift() {
    std::vector<TimedFrame> frames;
    lift_into(frames);
    travel_x_ = travel_y_ = 0.0;
    scroll_x_ = scroll_y_ = 0.0;
    return frames;
}

}  // namespace qmdp
