// Parameter sets in front of every key picture (core/parameter_sets.hpp).

#include "core/parameter_sets.hpp"

#include <cstdlib>
#include <initializer_list>
#include <iostream>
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

using Bytes = std::vector<std::uint8_t>;

Bytes join(std::initializer_list<Bytes> parts) {
    Bytes result;
    for (const auto& part : parts) { result.insert(result.end(), part.begin(), part.end()); }
    return result;
}

// One NAL unit with a four-byte start code (or a three-byte one).
Bytes nal(std::initializer_list<std::uint8_t> body, bool short_code = false) {
    Bytes result = short_code ? Bytes {0, 0, 1} : Bytes {0, 0, 0, 1};
    result.insert(result.end(), body.begin(), body.end());
    return result;
}

void test_h264_parameter_sets_go_in_front_of_each_idr() {
    qmdp::ParameterSetRepeater repeater(qmdp::AnnexBCodec::h264);
    const auto sps = nal({0x67, 0x42, 0xc0, 0x1f}), pps = nal({0x68, 0xce, 0x3c, 0x80});
    const auto idr = nal({0x65, 0x88, 0x84, 0x00, 0x33}), slice = nal({0x41, 0x9a, 0x02}, true);

    // A V4L2 encoder's first packet: the parameter sets on their own.
    auto out = repeater.process(join({sps, pps}));
    CHECK(out.bytes.empty() && !out.keyframe && repeater.has_parameter_sets());
    out = repeater.process(idr);
    CHECK(out.keyframe && out.bytes == join({sps, pps, idr}));
    out = repeater.process(slice);
    CHECK(!out.keyframe && out.bytes == slice);
    // A requested IDR later: the sets in front again.
    out = repeater.process(idr);
    CHECK(out.keyframe && out.bytes == join({sps, pps, idr}));
    // An IDR that carries its own (new) sets stays as it is, and they are kept.
    const auto sps2 = nal({0x67, 0x64, 0x00, 0x28});
    out = repeater.process(join({sps2, pps, idr}));
    CHECK(out.bytes == join({sps2, pps, idr}));
    out = repeater.process(idr);
    CHECK(out.bytes == join({sps2, pps, idr}));
    // After an access unit delimiter, which must stay first.
    const auto aud = nal({0x09, 0xf0});
    out = repeater.process(join({aud, idr}));
    CHECK(out.bytes == join({aud, sps2, pps, idr}));
}

void test_hevc_parameter_sets_go_in_front_of_each_irap() {
    qmdp::ParameterSetRepeater repeater(qmdp::AnnexBCodec::hevc);
    const auto vps = nal({0x40, 0x01, 0x0c}), sps = nal({0x42, 0x01, 0x01}), pps = nal({0x44, 0x01, 0xc1});
    const auto idr = nal({0x26, 0x01, 0xaf}), trail = nal({0x02, 0x01, 0xd0});   // IDR_W_RADL, TRAIL_R
    auto out = repeater.process(join({vps, sps, pps, idr}));
    CHECK(out.keyframe && out.bytes == join({vps, sps, pps, idr}));
    out = repeater.process(trail);
    CHECK(!out.keyframe && out.bytes == trail);
    out = repeater.process(idr);
    CHECK(out.keyframe && out.bytes == join({vps, sps, pps, idr}));
}

void test_without_parameter_sets_a_packet_passes_unchanged() {
    qmdp::ParameterSetRepeater repeater(qmdp::AnnexBCodec::h264);
    const auto idr = nal({0x65, 0x88});
    auto out = repeater.process(idr);
    CHECK(out.keyframe && out.bytes == idr);
    CHECK(repeater.process(Bytes {}).bytes.empty());
    const Bytes garbage {0x12, 0x34, 0x56};
    CHECK(repeater.process(garbage).bytes.empty());   // no NAL unit: nothing to send
}

}  // namespace

int main() {
    test_h264_parameter_sets_go_in_front_of_each_idr();
    test_hevc_parameter_sets_go_in_front_of_each_irap();
    test_without_parameter_sets_a_packet_passes_unchanged();
    if (failures != 0) {
        std::cerr << failures << " parameter set check(s) failed\n";
        return EXIT_FAILURE;
    }
    std::cout << "parameter set tests passed\n";
    return EXIT_SUCCESS;
}
