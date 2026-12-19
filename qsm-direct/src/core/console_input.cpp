#include "core/console_input.hpp"

#include <algorithm>
#include <cmath>
#include <cstdlib>

namespace qmdp {

namespace {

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

std::int32_t TrackpadGestures::units(double pixels) const noexcept {
    return static_cast<std::int32_t>(std::lround(pixels));
}

void TrackpadGestures::put_down(std::vector<TrackpadFrame>& frames, std::uint8_t fingers) {
    const auto x = config_.width / 2, y = config_.height / 2;
    if (fingers == 2U) {
        contacts_[0] = {next_id_++, x - config_.finger_gap / 2, y};
        contacts_[1] = {next_id_++, x + config_.finger_gap / 2, y};
    } else {
        contacts_[0] = {next_id_++, x, y};
        contacts_[1] = {};
    }
    if (next_id_ > 0xffff) { next_id_ = 1; }
    count_ = fingers;
    frames.push_back(frame());
}

void TrackpadGestures::move_fingers(std::int32_t dx, std::int32_t dy, std::vector<TrackpadFrame>& frames) {
    const auto inside = [&](const TrackpadContact& contact) {
        const auto x = contact.x + dx, y = contact.y + dy;
        return x >= config_.margin && x < config_.width - config_.margin &&
               y >= config_.margin && y < config_.height - config_.margin;
    };
    bool fits = true;
    for (std::uint8_t index = 0U; index < count_; ++index) { fits = fits && inside(contacts_[index]); }
    if (!fits) {
        if (button_) {
            // A drag keeps its finger: it goes as far as the surface allows.
            for (std::uint8_t index = 0U; index < count_; ++index) {
                auto& contact = contacts_[index];
                contact.x = std::clamp(contact.x + dx, 0, config_.width - 1);
                contact.y = std::clamp(contact.y + dy, 0, config_.height - 1);
            }
            frames.push_back(frame());
            return;
        }
        const auto fingers = count_;
        count_ = 0U;
        frames.push_back(frame());
        put_down(frames, fingers);
    }
    for (std::uint8_t index = 0U; index < count_; ++index) {
        contacts_[index].x += dx;
        contacts_[index].y += dy;
    }
    frames.push_back(frame());
}

void TrackpadGestures::end_scroll(std::vector<TrackpadFrame>& frames) {
    if (!scrolling_) { return; }
    scrolling_ = false;
    if (count_ != 0U) {
        count_ = 0U;
        frames.push_back(frame());
    }
}

std::vector<TrackpadFrame> TrackpadGestures::step_toward(std::int32_t target_x, std::int32_t target_y,
                                                         std::int32_t cursor_x, std::int32_t cursor_y) {
    std::vector<TrackpadFrame> frames;
    const auto ex = target_x - cursor_x, ey = target_y - cursor_y;
    if (std::abs(ex) <= 1 && std::abs(ey) <= 1) {
        last_step_x_ = last_step_y_ = 0;
        return frames;
    }
    end_scroll(frames);
    const auto share = gain_ * config_.step_share;
    const auto ux = clamp_step(ex * share, config_.max_step, ex);
    const auto uy = clamp_step(ey * share, config_.max_step, ey);
    if (count_ == 0U) { put_down(frames, 1U); }
    move_fingers(ux, uy, frames);
    last_step_x_ = ux;
    last_step_y_ = uy;
    return frames;
}

std::vector<TrackpadFrame> TrackpadGestures::move_by(std::int32_t dx, std::int32_t dy) {
    std::vector<TrackpadFrame> frames;
    last_step_x_ = last_step_y_ = 0;
    if (dx == 0 && dy == 0) { return frames; }
    end_scroll(frames);
    const auto ux = clamp_step(dx * gain_, config_.max_step, dx);
    const auto uy = clamp_step(dy * gain_, config_.max_step, dy);
    if (count_ == 0U) { put_down(frames, 1U); }
    move_fingers(ux, uy, frames);
    return frames;
}

void TrackpadGestures::observe(std::int32_t cursor_dx, std::int32_t cursor_dy) noexcept {
    const auto step = std::hypot(static_cast<double>(last_step_x_), static_cast<double>(last_step_y_));
    const auto moved = std::hypot(static_cast<double>(cursor_dx), static_cast<double>(cursor_dy));
    last_step_x_ = last_step_y_ = 0;
    if (step < 8.0 || moved < 2.0) { return; }
    gain_ = std::clamp(0.5 * gain_ + 0.5 * (step / moved), config_.min_gain, config_.max_gain);
}

std::vector<TrackpadFrame> TrackpadGestures::button(bool secondary, bool down) {
    std::vector<TrackpadFrame> frames;
    if (down) {
        if (button_) { return frames; }
        end_scroll(frames);
        if (count_ == 0U) { put_down(frames, 1U); }
        if (secondary) {
            // The second finger beside the first, on the side with room.
            const auto toward_middle = contacts_[0].x < config_.width / 2 ? config_.finger_gap : -config_.finger_gap;
            contacts_[1] = {next_id_++, contacts_[0].x + toward_middle, contacts_[0].y};
            if (next_id_ > 0xffff) { next_id_ = 1; }
            count_ = 2U;
            frames.push_back(frame());
        }
        button_ = true;
        secondary_ = secondary;
        frames.push_back(frame());
        return frames;
    }
    if (!button_) { return frames; }
    button_ = false;
    frames.push_back(frame());
    if (secondary_ && count_ == 2U) {
        count_ = 1U;
        contacts_[1] = {};
        frames.push_back(frame());
    }
    secondary_ = false;
    return frames;
}

std::vector<TrackpadFrame> TrackpadGestures::scroll(std::int32_t vertical, std::int32_t horizontal) {
    std::vector<TrackpadFrame> frames;
    if ((vertical == 0 && horizontal == 0) || button_) { return frames; }
    if (!scrolling_) {
        if (count_ != 0U) {
            count_ = 0U;
            frames.push_back(frame());
        }
        put_down(frames, 2U);
        scrolling_ = true;
    }
    // Fingers move with the content, as on a Mac's trackpad with natural
    // scrolling: scrolling down (deltaY > 0) moves them up.
    move_fingers(-horizontal * config_.scroll_units, -vertical * config_.scroll_units, frames);
    return frames;
}

std::vector<TrackpadFrame> TrackpadGestures::lift() {
    std::vector<TrackpadFrame> frames;
    if (button_) {
        button_ = false;
        frames.push_back(frame());
    }
    secondary_ = false;
    scrolling_ = false;
    if (count_ != 0U) {
        count_ = 0U;
        contacts_ = {};
        frames.push_back(frame());
    }
    last_step_x_ = last_step_y_ = 0;
    return frames;
}

}  // namespace qmdp
