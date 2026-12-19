#include "core/v4l2_encoder.hpp"

#include <algorithm>
#include <cerrno>
#include <climits>
#include <cstring>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <stdexcept>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

namespace qmdp {

namespace {

constexpr auto output_type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;    // pictures in
constexpr auto capture_type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;  // packets out

int xioctl(int fd, unsigned long request, void* argument) noexcept {
    int result = 0;
    do { result = ::ioctl(fd, request, argument); } while (result < 0 && errno == EINTR);
    return result;
}

[[noreturn]] void fail(const std::string& what) {
    throw std::runtime_error("V4L2 encoder: " + what + ": " + std::strerror(errno));
}

bool has_format(int fd, std::uint32_t type, std::uint32_t fourcc) noexcept {
    for (std::uint32_t index = 0; index < 64U; ++index) {
        v4l2_fmtdesc description {};
        description.index = index;
        description.type = type;
        if (xioctl(fd, VIDIOC_ENUM_FMT, &description) < 0) { return false; }
        if (description.pixelformat == fourcc) { return true; }
    }
    return false;
}

}  // namespace

bool annex_b_has_picture(const std::vector<std::uint8_t>& packet, bool hevc) noexcept {
    for (std::size_t index = 0; index + 3 < packet.size(); ++index) {
        if (packet[index] != 0 || packet[index + 1] != 0 || packet[index + 2] != 1) { continue; }
        const auto header = packet[index + 3];
        if (hevc ? ((header >> 1U) & 0x3fU) <= 31U : ((header & 0x1fU) >= 1U && (header & 0x1fU) <= 5U)) {
            return true;
        }
        index += 2;
    }
    return false;
}

std::string V4l2M2mEncoder::find_device(bool hevc) {
    const auto coded = hevc ? V4L2_PIX_FMT_HEVC : V4L2_PIX_FMT_H264;
    for (int number = 0; number < 64; ++number) {
        const auto path = "/dev/video" + std::to_string(number);
        const int fd = ::open(path.c_str(), O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) { continue; }
        v4l2_capability capability {};
        bool match = false;
        if (xioctl(fd, VIDIOC_QUERYCAP, &capability) == 0) {
            const auto caps = (capability.capabilities & V4L2_CAP_DEVICE_CAPS) != 0U ? capability.device_caps
                                                                                     : capability.capabilities;
            match = (caps & V4L2_CAP_VIDEO_M2M_MPLANE) != 0U && has_format(fd, capture_type, coded) &&
                    has_format(fd, output_type, V4L2_PIX_FMT_NV12);
        }
        ::close(fd);
        if (match) { return path; }
    }
    return {};
}

V4l2M2mEncoder::V4l2M2mEncoder(Config config) : config_(std::move(config)) {
    if (config_.width == 0U || config_.height == 0U || config_.width % 2U != 0U || config_.height % 2U != 0U ||
        config_.fps == 0U || config_.buffers < 2U || config_.buffers > 16U) {
        throw std::runtime_error("V4L2 encoder: invalid configuration");
    }
    device_ = config_.device.empty() ? find_device(config_.hevc) : config_.device;
    if (device_.empty()) {
        throw std::runtime_error(std::string("V4L2 encoder: no memory-to-memory ") +
                                 (config_.hevc ? "HEVC" : "H.264") + " encoder among /dev/video*");
    }
    try {
        fd_ = ::open(device_.c_str(), O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (fd_ < 0) { fail("open " + device_); }

        v4l2_format coded {};
        coded.type = capture_type;
        coded.fmt.pix_mp.width = config_.width;
        coded.fmt.pix_mp.height = config_.height;
        coded.fmt.pix_mp.pixelformat = config_.hevc ? V4L2_PIX_FMT_HEVC : V4L2_PIX_FMT_H264;
        coded.fmt.pix_mp.num_planes = 1;
        if (xioctl(fd_, VIDIOC_S_FMT, &coded) < 0) { fail("coded format"); }

        v4l2_format picture {};
        picture.type = output_type;
        picture.fmt.pix_mp.width = config_.width;
        picture.fmt.pix_mp.height = config_.height;
        picture.fmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12;
        picture.fmt.pix_mp.num_planes = 1;
        // The worker's conversion: BT.601 limited range from the desktop's sRGB.
        picture.fmt.pix_mp.colorspace = V4L2_COLORSPACE_SMPTE170M;
        picture.fmt.pix_mp.ycbcr_enc = V4L2_YCBCR_ENC_601;
        picture.fmt.pix_mp.quantization = V4L2_QUANTIZATION_LIM_RANGE;
        picture.fmt.pix_mp.xfer_func = V4L2_XFER_FUNC_SRGB;
        if (xioctl(fd_, VIDIOC_S_FMT, &picture) < 0) { fail("picture format"); }
        // The driver's padded layout: lines of bytesperline, the chroma plane
        // after `height` (padded) of them.
        if (picture.fmt.pix_mp.pixelformat != V4L2_PIX_FMT_NV12 || picture.fmt.pix_mp.num_planes != 1U ||
            picture.fmt.pix_mp.plane_fmt[0].bytesperline < config_.width || picture.fmt.pix_mp.height < config_.height ||
            picture.fmt.pix_mp.plane_fmt[0].sizeimage <
                static_cast<std::uint64_t>(picture.fmt.pix_mp.plane_fmt[0].bytesperline) * picture.fmt.pix_mp.height * 3U / 2U) {
            errno = EINVAL;
            fail("unsupported picture layout");
        }
        stride_ = static_cast<int>(picture.fmt.pix_mp.plane_fmt[0].bytesperline);
        padded_height_ = picture.fmt.pix_mp.height;
        input_size_ = picture.fmt.pix_mp.plane_fmt[0].sizeimage;

        // The picture is the crop of the padded one: without it the stream
        // would declare the padded size.
        bool cropped = false;
        for (const auto type : {static_cast<std::uint32_t>(output_type),
                                static_cast<std::uint32_t>(V4L2_BUF_TYPE_VIDEO_OUTPUT)}) {
            v4l2_selection selection {};
            selection.type = type;
            selection.target = V4L2_SEL_TGT_CROP;
            selection.r.width = config_.width;
            selection.r.height = config_.height;
            if (xioctl(fd_, VIDIOC_S_SELECTION, &selection) == 0) {
                cropped = selection.r.left == 0 && selection.r.top == 0 &&
                          selection.r.width == config_.width && selection.r.height == config_.height;
                break;
            }
        }
        const bool padded = picture.fmt.pix_mp.width != config_.width || picture.fmt.pix_mp.height != config_.height;
        if (!cropped && padded) {
            errno = EINVAL;
            fail("cannot crop the picture to " + std::to_string(config_.width) + "x" + std::to_string(config_.height));
        }

        v4l2_streamparm rate {};
        rate.type = output_type;
        rate.parm.output.timeperframe.numerator = 1;
        rate.parm.output.timeperframe.denominator = config_.fps;
        (void) xioctl(fd_, VIDIOC_S_PARM, &rate);

        (void) set_control(V4L2_CID_MPEG_VIDEO_B_FRAMES, 0);
        (void) set_control(V4L2_CID_MPEG_VIDEO_GOP_SIZE, INT_MAX);
        if (!set_control(V4L2_CID_MPEG_VIDEO_BITRATE, static_cast<std::int32_t>(config_.bitrate_bps))) {
            fail("bitrate");
        }
        // Parameter sets inside every IDR, a requested one included; the
        // worker still repeats them should a driver not.
        (void) set_control(V4L2_CID_MPEG_VIDEO_HEADER_MODE, V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME);
        (void) set_control(V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, 1);

        for (const auto type : {static_cast<std::uint32_t>(output_type), static_cast<std::uint32_t>(capture_type)}) {
            v4l2_requestbuffers request {};
            request.count = config_.buffers;
            request.type = type;
            request.memory = V4L2_MEMORY_MMAP;
            if (xioctl(fd_, VIDIOC_REQBUFS, &request) < 0 || request.count == 0U) { fail("buffers"); }
            auto& mappings = type == output_type ? inputs_ : outputs_;
            for (unsigned index = 0; index < request.count; ++index) {
                v4l2_plane plane {};
                v4l2_buffer buffer {};
                buffer.index = index;
                buffer.type = type;
                buffer.memory = V4L2_MEMORY_MMAP;
                buffer.m.planes = &plane;
                buffer.length = 1;
                if (xioctl(fd_, VIDIOC_QUERYBUF, &buffer) < 0) { fail("query buffer"); }
                void* address = ::mmap(nullptr, plane.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd_,
                                       plane.m.mem_offset);
                if (address == MAP_FAILED) { fail("map buffer"); }
                mappings.push_back({address, plane.length});
                if (type == output_type) {
                    if (plane.length < input_size_) {
                        errno = EINVAL;
                        fail("picture buffer smaller than the picture");
                    }
                    free_inputs_.push_back(index);
                } else {
                    if (xioctl(fd_, VIDIOC_QBUF, &buffer) < 0) { fail("queue packet buffer"); }
                }
            }
        }
        for (int type : {static_cast<int>(output_type), static_cast<int>(capture_type)}) {
            if (xioctl(fd_, VIDIOC_STREAMON, &type) < 0) { fail("stream on"); }
        }
        streaming_ = true;
    } catch (...) {
        close_all();
        throw;
    }
}

V4l2M2mEncoder::~V4l2M2mEncoder() { close_all(); }

void V4l2M2mEncoder::close_all() noexcept {
    if (fd_ >= 0 && streaming_) {
        for (int type : {static_cast<int>(capture_type), static_cast<int>(output_type)}) {
            (void) xioctl(fd_, VIDIOC_STREAMOFF, &type);
        }
    }
    streaming_ = false;
    for (auto* mappings : {&inputs_, &outputs_}) {
        for (const auto& mapping : *mappings) { (void) ::munmap(mapping.address, mapping.length); }
        mappings->clear();
    }
    if (fd_ >= 0) {
        for (const auto type : {static_cast<std::uint32_t>(output_type), static_cast<std::uint32_t>(capture_type)}) {
            v4l2_requestbuffers release {};
            release.type = type;
            release.memory = V4L2_MEMORY_MMAP;
            (void) xioctl(fd_, VIDIOC_REQBUFS, &release);
        }
        ::close(fd_);
        fd_ = -1;
    }
    free_inputs_.clear();
}

bool V4l2M2mEncoder::set_control(std::uint32_t id, std::int32_t value) noexcept {
    v4l2_control control {};
    control.id = id;
    control.value = value;
    return xioctl(fd_, VIDIOC_S_CTRL, &control) == 0;
}

bool V4l2M2mEncoder::set_bitrate(std::uint32_t bitrate_bps) noexcept {
    if (fd_ < 0 || !set_control(V4L2_CID_MPEG_VIDEO_BITRATE, static_cast<std::int32_t>(bitrate_bps))) { return false; }
    config_.bitrate_bps = bitrate_bps;
    return true;
}

void V4l2M2mEncoder::reclaim_inputs() {
    for (;;) {
        v4l2_plane plane {};
        v4l2_buffer buffer {};
        buffer.type = output_type;
        buffer.memory = V4L2_MEMORY_MMAP;
        buffer.m.planes = &plane;
        buffer.length = 1;
        if (xioctl(fd_, VIDIOC_DQBUF, &buffer) < 0) {
            if (errno == EAGAIN) { return; }
            fail("take back a picture buffer");
        }
        free_inputs_.push_back(buffer.index);
    }
}

V4l2M2mEncoder::Input V4l2M2mEncoder::acquire(std::chrono::milliseconds wait) {
    if (fd_ < 0) {
        errno = EBADF;
        fail("closed");
    }
    if (current_ < 0) {
        const auto deadline = std::chrono::steady_clock::now() + wait;
        reclaim_inputs();
        while (free_inputs_.empty()) {
            const auto left = std::chrono::duration_cast<std::chrono::milliseconds>(
                deadline - std::chrono::steady_clock::now()).count();
            if (left <= 0) {
                errno = ETIMEDOUT;
                fail("no picture buffer came back");
            }
            pollfd descriptor {fd_, POLLOUT, 0};
            (void) ::poll(&descriptor, 1, static_cast<int>(left));
            reclaim_inputs();
        }
        current_ = static_cast<int>(free_inputs_.front());
        free_inputs_.erase(free_inputs_.begin());
    }
    auto* base = static_cast<std::uint8_t*>(inputs_[static_cast<std::size_t>(current_)].address);
    return {base, base + static_cast<std::size_t>(stride_) * padded_height_, stride_};
}

std::vector<std::vector<std::uint8_t>> V4l2M2mEncoder::encode(bool force_idr, std::chrono::milliseconds wait) {
    if (current_ < 0) {
        errno = EINVAL;
        fail("no picture acquired");
    }
    if (force_idr) { (void) set_control(V4L2_CID_MPEG_VIDEO_FORCE_KEY_FRAME, 1); }
    {
        v4l2_plane plane {};
        plane.bytesused = input_size_;
        plane.length = static_cast<std::uint32_t>(inputs_[static_cast<std::size_t>(current_)].length);
        v4l2_buffer buffer {};
        buffer.index = static_cast<std::uint32_t>(current_);
        buffer.type = output_type;
        buffer.memory = V4L2_MEMORY_MMAP;
        buffer.m.planes = &plane;
        buffer.length = 1;
        const auto frame = frame_++;
        buffer.timestamp.tv_sec = static_cast<time_t>(frame / 1'000'000U);
        buffer.timestamp.tv_usec = static_cast<suseconds_t>(frame % 1'000'000U);
        current_ = -1;
        if (xioctl(fd_, VIDIOC_QBUF, &buffer) < 0) { fail("queue picture"); }
    }
    // One picture in flight: its packet comes before the next picture goes.
    std::vector<std::vector<std::uint8_t>> packets;
    const auto deadline = std::chrono::steady_clock::now() + wait;
    for (;;) {
        v4l2_plane plane {};
        v4l2_buffer buffer {};
        buffer.type = capture_type;
        buffer.memory = V4L2_MEMORY_MMAP;
        buffer.m.planes = &plane;
        buffer.length = 1;
        if (xioctl(fd_, VIDIOC_DQBUF, &buffer) == 0) {
            const auto& mapping = outputs_[buffer.index];
            const auto offset = std::min<std::size_t>(plane.data_offset, mapping.length);
            const auto used = std::min<std::size_t>(plane.bytesused, mapping.length);
            std::vector<std::uint8_t> bytes;
            if (used > offset) {
                const auto* data = static_cast<const std::uint8_t*>(mapping.address);
                bytes.assign(data + offset, data + used);
            }
            const bool last = (buffer.flags & V4L2_BUF_FLAG_LAST) != 0U;
            if (!last && xioctl(fd_, VIDIOC_QBUF, &buffer) < 0) { fail("queue packet buffer"); }
            const bool picture = annex_b_has_picture(bytes, config_.hevc);
            if (!bytes.empty()) { packets.push_back(std::move(bytes)); }
            if (picture) { break; }
            if (last) {
                errno = EPIPE;
                fail("the encoder stopped");
            }
            continue;
        }
        if (errno != EAGAIN) { fail("take a packet"); }
        const auto left = std::chrono::duration_cast<std::chrono::milliseconds>(
            deadline - std::chrono::steady_clock::now()).count();
        if (left <= 0) {
            errno = ETIMEDOUT;
            fail("no packet for a picture");
        }
        pollfd descriptor {fd_, POLLIN, 0};
        if (::poll(&descriptor, 1, static_cast<int>(left)) > 0 && (descriptor.revents & POLLERR) != 0) {
            errno = EIO;
            fail("encoder error");
        }
    }
    reclaim_inputs();
    return packets;
}

}  // namespace qmdp
