#pragma once

// Parameter sets in front of every key picture, for encoders that emit them
// once.
//
// A browser decodes a WebRTC H.264/HEVC stream from a key picture only with
// the sequence and picture parameter sets in front of it, and a console that
// joins a shared transport, or asks for an IDR after loss, starts from such a
// picture.  libx264 (repeat-headers), NVENC, QSV and VA-API repeat them; a
// V4L2 memory-to-memory encoder (Qualcomm Iris, for one) emits them once,
// sometimes as a packet of their own before the first picture.  This keeps
// the latest ones and puts them in front of each key picture that lacks
// them; a packet that holds nothing but parameter sets is kept, not sent.

#include <cstdint>
#include <span>
#include <vector>

namespace qmdp {

enum class AnnexBCodec : std::uint8_t { h264, hevc };

class ParameterSetRepeater {
public:
    explicit ParameterSetRepeater(AnnexBCodec codec) noexcept : codec_(codec) {}

    struct Output {
        std::vector<std::uint8_t> bytes;   // empty: nothing to send (parameter sets only)
        bool keyframe {false};             // holds a key picture (IDR/IRAP)
    };

    // One encoder packet (Annex B byte stream) in, the packet to send out.
    [[nodiscard]] Output process(std::span<const std::uint8_t> packet);

    [[nodiscard]] bool has_parameter_sets() const noexcept { return !parameter_sets_.empty(); }

private:
    AnnexBCodec codec_;
    std::vector<std::uint8_t> parameter_sets_;   // with their start codes
};

}  // namespace qmdp
