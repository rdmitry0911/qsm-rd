#include "core/parameter_sets.hpp"

#include <algorithm>
#include <cstddef>

namespace qmdp {

namespace {

struct Nal {
    std::size_t begin {};   // first byte of its start code
    std::size_t header {};  // first byte of the NAL unit header
    std::size_t end {};     // one past its last byte
};

// Annex B: units separated by 00 00 01 (or 00 00 00 01) start codes.
std::vector<Nal> split(std::span<const std::uint8_t> data) {
    std::vector<Nal> units;
    std::size_t index = 0;
    const auto size = data.size();
    while (index + 3 <= size) {
        if (data[index] == 0 && data[index + 1] == 0 && data[index + 2] == 1) {
            const auto begin = index > 0 && data[index - 1] == 0 ? index - 1 : index;
            if (!units.empty()) { units.back().end = begin; }
            units.push_back({begin, index + 3, size});
            index += 3;
        } else {
            ++index;
        }
    }
    // A unit ends before the zero bytes that precede the next start code.
    for (auto& unit : units) {
        while (unit.end > unit.header && data[unit.end - 1] == 0 && unit.end != size) { --unit.end; }
    }
    return units;
}

}  // namespace

ParameterSetRepeater::Output ParameterSetRepeater::process(std::span<const std::uint8_t> packet) {
    const auto units = split(packet);
    std::vector<std::uint8_t> sets;
    bool picture = false, key = false;
    for (const auto& unit : units) {
        if (unit.header >= unit.end) { continue; }
        const auto first = packet[unit.header];
        bool parameter_set = false;
        if (codec_ == AnnexBCodec::h264) {
            const auto type = first & 0x1fU;
            parameter_set = type == 7U || type == 8U;            // SPS, PPS
            if (type >= 1U && type <= 5U) { picture = true; }
            if (type == 5U) { key = true; }                      // IDR slice
        } else {
            const auto type = (first >> 1U) & 0x3fU;
            parameter_set = type >= 32U && type <= 34U;          // VPS, SPS, PPS
            if (type <= 31U) { picture = true; }
            if (type >= 16U && type <= 21U) { key = true; }      // IRAP (BLA, IDR, CRA)
        }
        if (parameter_set) {
            sets.insert(sets.end(), packet.begin() + static_cast<std::ptrdiff_t>(unit.begin),
                        packet.begin() + static_cast<std::ptrdiff_t>(unit.end));
        }
    }
    if (!sets.empty()) { parameter_sets_ = std::move(sets); }
    Output output;
    output.keyframe = key;
    if (!picture) { return output; }                             // parameter sets (or nothing) only
    const bool carries = !units.empty() && std::any_of(units.begin(), units.end(), [&](const Nal& unit) {
        if (unit.header >= unit.end) { return false; }
        const auto first = packet[unit.header];
        return codec_ == AnnexBCodec::h264 ? (first & 0x1fU) == 7U : ((first >> 1U) & 0x3fU) == 33U;
    });
    if (key && !carries && !parameter_sets_.empty()) {
        // After an access unit delimiter, which must come first, else in front.
        std::size_t at = 0;
        if (!units.empty() && units.front().header < units.front().end) {
            const auto first = packet[units.front().header];
            const bool delimiter = codec_ == AnnexBCodec::h264 ? (first & 0x1fU) == 9U
                                                               : ((first >> 1U) & 0x3fU) == 35U;
            if (delimiter) { at = units.size() > 1U ? units[1].begin : packet.size(); }
        }
        output.bytes.reserve(parameter_sets_.size() + packet.size());
        output.bytes.insert(output.bytes.end(), packet.begin(), packet.begin() + static_cast<std::ptrdiff_t>(at));
        output.bytes.insert(output.bytes.end(), parameter_sets_.begin(), parameter_sets_.end());
        output.bytes.insert(output.bytes.end(), packet.begin() + static_cast<std::ptrdiff_t>(at), packet.end());
        return output;
    }
    output.bytes.assign(packet.begin(), packet.end());
    return output;
}

}  // namespace qmdp
