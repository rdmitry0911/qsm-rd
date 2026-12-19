#pragma once

// A V4L2 stateful memory-to-memory video encoder, driven directly.
//
// FFmpeg 7.1's h264_v4l2m2m wrapper cannot drive Qualcomm's Iris encoder (the
// A16 laptop's video block): it copies a picture as one block although the
// driver pads its lines to 128 bytes and its height to 32 (reading past the
// picture, or skewing its lines), sets no crop (the stream would declare the
// padded size), and the driver marks no key picture.  osx-over-proxmox
// measured the working sequence on that encoder (2026-12-19), which this
// follows: CAPTURE format, OUTPUT format (NV12, its padded layout read back),
// the OUTPUT crop to the picture, the controls (no B-frames, an unbounded
// GOP, the rate, parameter sets in front of every IDR), four MMAP buffers on
// each side, one picture in flight.  The caller writes each picture in NV12
// straight into the driver's buffer with its stride.

#include <chrono>
#include <cstdint>
#include <string>
#include <vector>

namespace qmdp {

class V4l2M2mEncoder {
public:
    struct Config {
        std::string device;            // empty: the first matching encoder among /dev/video*
        bool hevc {false};
        std::uint32_t width {};
        std::uint32_t height {};
        std::uint32_t fps {60};
        std::uint32_t bitrate_bps {8'000'000};
        unsigned buffers {4};
    };

    // Where the next picture goes: NV12 in the driver's layout.
    struct Input {
        std::uint8_t* luma {};
        std::uint8_t* chroma {};
        int stride {};
    };

    // The first V4L2 memory-to-memory encoder that takes NV12 and emits the
    // codec, or an empty string.
    [[nodiscard]] static std::string find_device(bool hevc);

    // Opens and starts the encoder; throws std::runtime_error.
    explicit V4l2M2mEncoder(Config config);
    ~V4l2M2mEncoder();
    V4l2M2mEncoder(const V4l2M2mEncoder&) = delete;
    V4l2M2mEncoder& operator=(const V4l2M2mEncoder&) = delete;

    // A free input buffer for the next picture (waits for one to come back).
    [[nodiscard]] Input acquire(std::chrono::milliseconds wait);
    // Encodes the acquired picture and returns what the encoder emitted for
    // it (the packet with its picture, and any parameter sets before it).
    [[nodiscard]] std::vector<std::vector<std::uint8_t>> encode(bool force_idr, std::chrono::milliseconds wait);
    // A new target rate while streaming; false when the driver refuses it.
    [[nodiscard]] bool set_bitrate(std::uint32_t bitrate_bps) noexcept;

    [[nodiscard]] const std::string& device() const noexcept { return device_; }
    [[nodiscard]] int stride() const noexcept { return stride_; }
    [[nodiscard]] std::uint32_t padded_height() const noexcept { return padded_height_; }

private:
    struct Mapping {
        void* address {};
        std::size_t length {};
    };

    void close_all() noexcept;
    bool set_control(std::uint32_t id, std::int32_t value) noexcept;
    void reclaim_inputs();

    Config config_;
    std::string device_;
    int fd_ {-1};
    int stride_ {};
    std::uint32_t padded_height_ {};
    std::uint32_t input_size_ {};
    std::vector<Mapping> inputs_;
    std::vector<Mapping> outputs_;
    std::vector<unsigned> free_inputs_;
    int current_ {-1};
    std::uint64_t frame_ {};
    bool streaming_ {false};
};

// Whether an Annex B packet holds a picture (a VCL NAL unit).
[[nodiscard]] bool annex_b_has_picture(const std::vector<std::uint8_t>& packet, bool hevc) noexcept;

}  // namespace qmdp
