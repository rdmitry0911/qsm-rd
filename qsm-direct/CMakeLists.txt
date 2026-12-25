cmake_minimum_required(VERSION 3.20)
project(qsm_direct VERSION 0.4.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

option(QMDP_BUILD_DBUS "Build the QEMU D-Bus implementation" ON)
option(QMDP_BUILD_TOOLS "Build command-line probes and test services" ON)
option(QMDP_ENABLE_SANITIZERS "Enable AddressSanitizer and UndefinedBehaviorSanitizer" OFF)
option(QMDP_ENABLE_REAL_QEMU_E2E
       "Register the CPU/TCG real-QEMU E2E test when host tools are available"
       ON)
option(QMDP_ENABLE_DMABUF_READBACK
       "Enable optional GBM DMA-BUF to CPU readback for QEMU Display1"
       ON)

include(CTest)
find_package(Threads REQUIRED)
find_package(ZLIB REQUIRED)

set(QMDP_WARNINGS
    $<$<CXX_COMPILER_ID:GNU,Clang>:-Wall;-Wextra;-Wpedantic;-Wconversion;-Wshadow>
)
set(QMDP_SANITIZERS)
if(QMDP_ENABLE_SANITIZERS AND CMAKE_CXX_COMPILER_ID MATCHES "GNU|Clang")
    list(APPEND QMDP_SANITIZERS
        -fsanitize=address,undefined
        -fno-omit-frame-pointer
    )
endif()


function(qmdp_target_defaults target)
    target_compile_options(${target} PRIVATE ${QMDP_WARNINGS} ${QMDP_SANITIZERS})
    if(QMDP_SANITIZERS)
        target_link_options(${target} PRIVATE ${QMDP_SANITIZERS})
    endif()
endfunction()

add_library(qmdp_core
    src/capture/cpu_framebuffer.cpp
    src/capture/mapped_region.cpp
    src/core/audio_fifo.cpp
    src/core/pixel_format.cpp
    src/core/resize_coalescer.cpp
    src/core/session.cpp
    src/core/lossless_ui.cpp
    src/core/console_input.cpp
    src/core/console_input_device.cpp
    src/core/parameter_sets.cpp
    src/core/v4l2_encoder.cpp
)
target_include_directories(qmdp_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_link_libraries(qmdp_core PUBLIC Threads::Threads ZLIB::ZLIB)
qmdp_target_defaults(qmdp_core)

add_library(qmdp_pipeline
    src/pipeline/desktop_session.cpp
)
target_include_directories(qmdp_pipeline PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_link_libraries(qmdp_pipeline PUBLIC qmdp_core Threads::Threads)
qmdp_target_defaults(qmdp_pipeline)

add_library(qmdp_software
    src/software/cpu_frame_sink.cpp
    src/software/ffmpeg_software_adapter.cpp
)
target_include_directories(qmdp_software PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_link_libraries(qmdp_software PUBLIC qmdp_core Threads::Threads)
qmdp_target_defaults(qmdp_software)

add_library(qmdp_mock
    src/mock/mock_qemu_display.cpp
    src/mock/mock_media_adapter.cpp
)
target_include_directories(qmdp_mock PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_link_libraries(qmdp_mock PUBLIC qmdp_core Threads::Threads)
qmdp_target_defaults(qmdp_mock)

add_executable(qmdp_demo src/demo/main.cpp)
target_link_libraries(qmdp_demo PRIVATE qmdp_core qmdp_mock Threads::Threads)
qmdp_target_defaults(qmdp_demo)

if(QMDP_BUILD_DBUS)
    # Minimal CI images commonly provide libsystemd.so.0 without
    # libsystemd-dev. src/compat/sd_bus_compat.h declares the small stable ABI
    # subset used by this MVP when the official header is unavailable.
    find_file(QMDP_SYSTEMD_LIBRARY
        NAMES libsystemd.so libsystemd.so.0
        PATHS
            /lib
            /lib64
            /lib/x86_64-linux-gnu
            /lib/aarch64-linux-gnu
            /usr/lib
            /usr/lib64
            /usr/lib/x86_64-linux-gnu
            /usr/lib/aarch64-linux-gnu
    )
    if(NOT QMDP_SYSTEMD_LIBRARY)
        message(FATAL_ERROR "QMDP_BUILD_DBUS=ON but libsystemd could not be found")
    endif()

    add_library(qmdp_dbus
        src/dbus/sd_bus.cpp
        src/qemu/qemu_dbus_display.cpp
    )
    target_include_directories(qmdp_dbus PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
    target_link_libraries(qmdp_dbus PUBLIC
        qmdp_core Threads::Threads ${QMDP_SYSTEMD_LIBRARY}
    )
    qmdp_target_defaults(qmdp_dbus)

    if(QMDP_ENABLE_DMABUF_READBACK)
        find_package(PkgConfig QUIET)
        if(PkgConfig_FOUND)
            pkg_check_modules(QMDP_GBM QUIET IMPORTED_TARGET gbm)
            pkg_check_modules(QMDP_DRM QUIET IMPORTED_TARGET libdrm)
            pkg_check_modules(QMDP_EPOXY QUIET IMPORTED_TARGET epoxy)
        endif()
        if(TARGET PkgConfig::QMDP_GBM AND TARGET PkgConfig::QMDP_DRM AND
           TARGET PkgConfig::QMDP_EPOXY)
            target_sources(qmdp_dbus PRIVATE
                src/capture/dmabuf_readback.cpp
            )
            target_link_libraries(qmdp_dbus PRIVATE
                PkgConfig::QMDP_GBM
                PkgConfig::QMDP_DRM
                PkgConfig::QMDP_EPOXY
            )
            target_compile_definitions(qmdp_dbus PUBLIC QMDP_HAS_GBM=1 QMDP_HAS_EGL_READBACK=1)
        else()
            message(STATUS "QMDP DMA-BUF readback disabled: GBM/libdrm/libepoxy development files were not found")
        endif()
    endif()
endif()

if(QMDP_BUILD_TOOLS AND QMDP_BUILD_DBUS)
    add_executable(qemu-display-probe tools/qemu_display_probe.cpp)
    target_link_libraries(qemu-display-probe PRIVATE
        qmdp_dbus qmdp_pipeline qmdp_software Threads::Threads
    )
    qmdp_target_defaults(qemu-display-probe)

    find_library(QMDP_OPUS_LIBRARY NAMES opus)
    if(QMDP_OPUS_LIBRARY)
        if(NOT PkgConfig_FOUND)
            find_package(PkgConfig QUIET)
        endif()
        if(PkgConfig_FOUND)
            pkg_check_modules(QMDP_AVCODEC QUIET IMPORTED_TARGET libavcodec)
            pkg_check_modules(QMDP_AVUTIL QUIET IMPORTED_TARGET libavutil)
            pkg_check_modules(QMDP_SWSCALE QUIET IMPORTED_TARGET libswscale)
        endif()
        add_executable(qsm-direct-media-worker
            tools/qsm_direct_media_worker.cpp
        )
        target_link_libraries(qsm-direct-media-worker PRIVATE
            qmdp_dbus qmdp_pipeline qmdp_core Threads::Threads ${QMDP_OPUS_LIBRARY}
        )
        # LXC container console: capture a headless wlroots compositor (sway)
        # hosting the container's desktop session.  Optional so the VM-only
        # worker still builds where Wayland development files are absent.
        if(PkgConfig_FOUND)
            pkg_check_modules(QMDP_WAYLAND_CLIENT QUIET IMPORTED_TARGET wayland-client)
            pkg_check_modules(QMDP_XKBCOMMON QUIET IMPORTED_TARGET xkbcommon)
        endif()
        find_program(QMDP_WAYLAND_SCANNER wayland-scanner)
        if(TARGET PkgConfig::QMDP_WAYLAND_CLIENT AND TARGET PkgConfig::QMDP_XKBCOMMON AND QMDP_WAYLAND_SCANNER)
            enable_language(C)  # wayland-scanner emits C protocol glue
            set(QMDP_WLR_PROTOCOL_DIR ${CMAKE_CURRENT_SOURCE_DIR}/protocols/wlroots)
            set(QMDP_WLR_GENERATED_DIR ${CMAKE_CURRENT_BINARY_DIR}/generated/wlroots)
            file(MAKE_DIRECTORY ${QMDP_WLR_GENERATED_DIR})
            set(QMDP_WLR_GENERATED_SOURCES)
            foreach(protocol
                    ext-foreign-toplevel-list-v1
                    ext-image-capture-source-v1
                    ext-image-copy-capture-v1
                    wlr-screencopy-unstable-v1
                    wlr-virtual-pointer-unstable-v1
                    wlr-output-management-unstable-v1
                    virtual-keyboard-unstable-v1)
                set(xml ${QMDP_WLR_PROTOCOL_DIR}/${protocol}.xml)
                set(header ${QMDP_WLR_GENERATED_DIR}/${protocol}-client-protocol.h)
                set(code ${QMDP_WLR_GENERATED_DIR}/${protocol}-protocol.c)
                add_custom_command(
                    OUTPUT ${header} ${code}
                    COMMAND ${QMDP_WAYLAND_SCANNER} client-header ${xml} ${header}
                    COMMAND ${QMDP_WAYLAND_SCANNER} private-code ${xml} ${code}
                    DEPENDS ${xml}
                    COMMENT "wayland-scanner ${protocol}"
                    VERBATIM)
                list(APPEND QMDP_WLR_GENERATED_SOURCES ${header} ${code})
            endforeach()
            add_library(qmdp_wlroots STATIC
                src/wlroots/wlroots_display.cpp
                ${QMDP_WLR_GENERATED_SOURCES}
            )
            target_include_directories(qmdp_wlroots PRIVATE ${QMDP_WLR_GENERATED_DIR})
            target_link_libraries(qmdp_wlroots PUBLIC qmdp_core Threads::Threads
                PRIVATE PkgConfig::QMDP_WAYLAND_CLIENT PkgConfig::QMDP_XKBCOMMON)
            target_compile_definitions(qmdp_wlroots PUBLIC QMDP_HAS_WLROOTS=1)
            qmdp_target_defaults(qmdp_wlroots)
            target_link_libraries(qsm-direct-media-worker PRIVATE qmdp_wlroots)
        else()
            message(STATUS "qsm direct worker: wayland-client/xkbcommon/wayland-scanner absent; LXC console capture disabled")
        endif()
        # In-process H.264/HEVC encoding supports live bitrate feedback and
        # requested recovery IDRs with libx264, NVENC, QSV and VA-API. VA-API
        # rate changes reopen only the codec, retaining the hardware device.
        if(TARGET PkgConfig::QMDP_AVCODEC AND TARGET PkgConfig::QMDP_AVUTIL AND
           TARGET PkgConfig::QMDP_SWSCALE)
            target_link_libraries(qsm-direct-media-worker PRIVATE
                PkgConfig::QMDP_AVCODEC
                PkgConfig::QMDP_AVUTIL
                PkgConfig::QMDP_SWSCALE
            )
            target_compile_definitions(qsm-direct-media-worker PRIVATE QMDP_HAS_LIBAVCODEC=1)
        else()
            message(STATUS "qsm direct worker: libavcodec development files absent; software fallback uses ffmpeg(1)")
        endif()
        qmdp_target_defaults(qsm-direct-media-worker)
    else()
        message(STATUS "qsm direct media worker disabled: libopus was not found")
    endif()

    # Standalone fake QEMU service for a real cross-process message-bus test.
    add_library(qmdp_testing
        src/testing/fake_qemu_service.cpp
    )
    target_include_directories(qmdp_testing PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
    target_link_libraries(qmdp_testing PUBLIC
        qmdp_dbus qmdp_core Threads::Threads ${QMDP_SYSTEMD_LIBRARY}
    )
    qmdp_target_defaults(qmdp_testing)

    add_executable(qmdp-fake-qemu tools/fake_qemu_dbus.cpp)
    target_link_libraries(qmdp-fake-qemu PRIVATE qmdp_testing)
    qmdp_target_defaults(qmdp-fake-qemu)
endif()

if(BUILD_TESTING)
    find_package(Python3 COMPONENTS Interpreter)

    if(Python3_Interpreter_FOUND)
        execute_process(COMMAND ${Python3_EXECUTABLE} -c
            "import aiohttp, aiortc; assert aiortc.__version__.startswith('1.11.')"
            RESULT_VARIABLE QSM_STANDALONE_PYTHON_READY
            OUTPUT_QUIET ERROR_QUIET)
        if(QSM_STANDALONE_PYTHON_READY EQUAL 0)
            add_test(NAME qsm_standalone_console
                COMMAND ${Python3_EXECUTABLE} -m unittest discover
                    -s ${CMAKE_CURRENT_SOURCE_DIR}/tests/standalone -v)
            set_tests_properties(qsm_standalone_console PROPERTIES
                ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 30)
        endif()
        add_test(NAME qsm_lossless_ui_protocol
            COMMAND ${Python3_EXECUTABLE} -m unittest discover
                -s ${CMAKE_CURRENT_SOURCE_DIR}/tests/browser_bridge -p test_lossless_ui.py -v)
        set_tests_properties(qsm_lossless_ui_protocol PROPERTIES
            ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 20)
        if(QSM_STANDALONE_PYTHON_READY EQUAL 0)
            # The bridge imports aiortc/av; the SCTP receive backport targets aiortc 1.11.
            add_test(NAME qsm_sctp_ordered_delivery
                COMMAND ${Python3_EXECUTABLE} -m unittest discover
                    -s ${CMAKE_CURRENT_SOURCE_DIR}/tests/browser_bridge -p test_sctp_receive.py -v)
            set_tests_properties(qsm_sctp_ordered_delivery PROPERTIES
                ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 20)
        endif()
        add_test(NAME qsm_browser_input_state
            COMMAND ${Python3_EXECUTABLE} -m unittest discover
                -s ${CMAKE_CURRENT_SOURCE_DIR}/tests/browser_bridge -p test_input_state.py -v)
        set_tests_properties(qsm_browser_input_state PROPERTIES
            ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 20)
        add_test(NAME qsm_signal_endpoint
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/signal/test_endpoint.py)
        set_tests_properties(qsm_signal_endpoint PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_gateway
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/signal/test_gateway.py)
        set_tests_properties(qsm_gateway PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_shared_display
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_shared_display.py -v)
        set_tests_properties(qsm_shared_display PROPERTIES TIMEOUT 20)
        add_test(
            NAME qsm_direct_guest_channel
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qsm_guest_channel.py
                -v
        )
        set_tests_properties(qsm_direct_guest_channel PROPERTIES TIMEOUT 20)
        add_test(
            NAME qsm_file_session
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_file_session.py
        )
        set_tests_properties(qsm_file_session PROPERTIES TIMEOUT 90)
        add_test(NAME qsm_desktop_metadata
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qsm_desktop_metadata.py -v)
        set_tests_properties(qsm_desktop_metadata PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_desktop_files
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qsm_desktop_files.py -v)
        set_tests_properties(qsm_desktop_files PROPERTIES TIMEOUT 240)
        add_test(NAME qsm_desktop_effects
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_desktop_effects.py -v)
        set_tests_properties(qsm_desktop_effects PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_qt_input_geometry
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qt_input_geometry.py -v)
        set_tests_properties(qsm_qt_input_geometry PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_lxc_guest_packages
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_lxc_guest_packages.py -v)
        set_tests_properties(qsm_lxc_guest_packages PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_apt_guest_manifest
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_apt_guest_manifest.py)
        set_tests_properties(qsm_apt_guest_manifest PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_desktop_priority
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qsm_desktop_priority.py -v)
        set_tests_properties(qsm_desktop_priority PROPERTIES TIMEOUT 20)
        add_test(NAME qsm_desktop_metadata_wire
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qsm_desktop_wire.py -v)
        set_tests_properties(qsm_desktop_metadata_wire PROPERTIES TIMEOUT 30)

        add_test(
            NAME qsm_direct_guest_package
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_qsm_desktop_package.py
                -v
        )
        set_tests_properties(qsm_direct_guest_package PROPERTIES TIMEOUT 30)

        add_test(
            NAME qsm_direct_encoder_probe
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_direct_encoder_probe.py
                -v
        )
        set_tests_properties(qsm_direct_encoder_probe PROPERTIES TIMEOUT 20)

        add_test(
            NAME qsm_direct_terminal_autoprovision
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_direct_terminal_autoprovision.py
                -v
        )
        set_tests_properties(qsm_direct_terminal_autoprovision PROPERTIES TIMEOUT 20)

        add_test(
            NAME qsm_direct_terminal_vm_sound
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_direct_terminal_vm_sound.py
                -v
        )
        set_tests_properties(qsm_direct_terminal_vm_sound PROPERTIES TIMEOUT 20)

        add_test(
            NAME qsm_direct_api_service_integration
            COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_direct_api_service_integration.py
                -v
        )
        set_tests_properties(qsm_direct_api_service_integration PROPERTIES TIMEOUT 20)

        find_program(QSM_DIRECT_NODE_EXECUTABLE node)
        if(QSM_DIRECT_NODE_EXECUTABLE)
            add_test(NAME qsm_kwin_guest_metadata
                COMMAND ${QSM_DIRECT_NODE_EXECUTABLE}
                    ${CMAKE_CURRENT_SOURCE_DIR}/tests/direct_guest/test_kwin_metadata.mjs)
            add_test(NAME qsm_signal_endpoint_browser
                COMMAND ${QSM_DIRECT_NODE_EXECUTABLE}
                    ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_signal_endpoint.mjs)
            add_test(
                NAME qsm_direct_pve_console_overlay
                COMMAND ${QSM_DIRECT_NODE_EXECUTABLE}
                    ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_direct_console_overlay.mjs
            )
            set_tests_properties(qsm_direct_pve_console_overlay PROPERTIES TIMEOUT 20)
            add_test(NAME qsm_two_console_headless
                COMMAND ${Python3_EXECUTABLE} -m unittest discover
                    -s ${CMAKE_CURRENT_SOURCE_DIR}/tests/browser_bridge -p test_two_console_headless.py -v)
            set_tests_properties(qsm_two_console_headless PROPERTIES
                ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 60)
            foreach(browser_test file_manager exact_ui decoded_presentation local_cursor receiver_playout video_presentation video_received pointer_pacing touch_gestures keyboard_state keyboard_capture mouse_state host_shortcuts resize_refusal resize_reference media_policy_save guest_clipboard_platform guest_channel_args display_state webos_back_click)
                add_test(NAME qsm_${browser_test}
                    COMMAND ${QSM_DIRECT_NODE_EXECUTABLE}
                        ${CMAKE_CURRENT_SOURCE_DIR}/tests/proxmox_pve9/test_${browser_test}.mjs)
                set_tests_properties(qsm_${browser_test} PROPERTIES TIMEOUT 20)
            endforeach()
        endif()
    endif()

    add_executable(qmdp_core_tests tests/core_tests.cpp)
    add_executable(qmdp_lossless_ui_tests tests/lossless_ui_tests.cpp)
    target_link_libraries(qmdp_lossless_ui_tests PRIVATE qmdp_core)
    qmdp_target_defaults(qmdp_lossless_ui_tests)
    add_test(NAME qmdp_lossless_ui_tests COMMAND qmdp_lossless_ui_tests)
    target_link_libraries(qmdp_core_tests PRIVATE qmdp_core qmdp_pipeline Threads::Threads)
    qmdp_target_defaults(qmdp_core_tests)
    add_test(NAME qmdp_core_tests COMMAND qmdp_core_tests)
    add_executable(qmdp_console_input_tests tests/console_input_tests.cpp)
    target_link_libraries(qmdp_console_input_tests PRIVATE qmdp_core Threads::Threads)
    qmdp_target_defaults(qmdp_console_input_tests)
    add_test(NAME qmdp_console_input_tests COMMAND qmdp_console_input_tests)
    add_executable(qmdp_parameter_sets_tests tests/parameter_sets_tests.cpp)
    target_link_libraries(qmdp_parameter_sets_tests PRIVATE qmdp_core)
    qmdp_target_defaults(qmdp_parameter_sets_tests)
    add_test(NAME qmdp_parameter_sets_tests COMMAND qmdp_parameter_sets_tests)

    if(QMDP_BUILD_DBUS)
        add_library(qmdp_test_support
            tests/support/mock_qemu_dbus_server.cpp
        )
        target_include_directories(qmdp_test_support PUBLIC
            ${CMAKE_CURRENT_SOURCE_DIR}/src
            ${CMAKE_CURRENT_SOURCE_DIR}/tests
        )
        target_link_libraries(qmdp_test_support PUBLIC
            qmdp_dbus qmdp_core Threads::Threads ${QMDP_SYSTEMD_LIBRARY}
        )
        target_compile_definitions(qmdp_test_support PRIVATE _GNU_SOURCE)
        qmdp_target_defaults(qmdp_test_support)

        add_executable(qmdp_dbus_integration_tests
            tests/dbus_integration_tests.cpp
        )
        target_include_directories(qmdp_dbus_integration_tests PRIVATE
            ${CMAKE_CURRENT_SOURCE_DIR}/tests
        )
        target_link_libraries(qmdp_dbus_integration_tests PRIVATE
            qmdp_dbus qmdp_pipeline qmdp_software qmdp_test_support
            Threads::Threads
        )
        qmdp_target_defaults(qmdp_dbus_integration_tests)
        add_test(NAME qmdp_dbus_integration_tests
                 COMMAND qmdp_dbus_integration_tests)
        set_tests_properties(qmdp_dbus_integration_tests PROPERTIES TIMEOUT 15)

        if(QMDP_BUILD_TOOLS)
            add_executable(qmdp_dbus_selftest tools/qmdp_dbus_selftest.cpp)
            target_include_directories(qmdp_dbus_selftest PRIVATE
                ${CMAKE_CURRENT_SOURCE_DIR}/tests
            )
            target_link_libraries(qmdp_dbus_selftest PRIVATE
                qmdp_dbus qmdp_pipeline qmdp_software qmdp_test_support
                Threads::Threads
            )
            qmdp_target_defaults(qmdp_dbus_selftest)

            find_program(QMDP_FFMPEG_EXECUTABLE ffmpeg)
            if(QMDP_FFMPEG_EXECUTABLE)
                add_test(
                    NAME qmdp_no_gpu_ffmpeg_selftest
                    COMMAND qmdp_dbus_selftest
                        --output ${CMAKE_BINARY_DIR}/ctest-selftest
                        --duration-ms 800
                )
                set_tests_properties(qmdp_no_gpu_ffmpeg_selftest
                    PROPERTIES TIMEOUT 20)
            endif()

            find_program(QMDP_DBUS_RUN_SESSION_EXECUTABLE dbus-run-session)
            if(QMDP_DBUS_RUN_SESSION_EXECUTABLE AND
               TARGET qmdp-fake-qemu AND TARGET qemu-display-probe)
                add_test(
                    NAME qmdp_message_bus_map_e2e
                    COMMAND ${CMAKE_CURRENT_SOURCE_DIR}/tests/run_message_bus_e2e.sh
                        $<TARGET_FILE:qmdp-fake-qemu>
                        $<TARGET_FILE:qemu-display-probe>
                        ${CMAKE_BINARY_DIR}/message-bus-map-e2e
                        map
                )
                set_tests_properties(qmdp_message_bus_map_e2e
                    PROPERTIES TIMEOUT 20)

                add_test(
                    NAME qmdp_message_bus_inline_e2e
                    COMMAND ${CMAKE_CURRENT_SOURCE_DIR}/tests/run_message_bus_e2e.sh
                        $<TARGET_FILE:qmdp-fake-qemu>
                        $<TARGET_FILE:qemu-display-probe>
                        ${CMAKE_BINARY_DIR}/message-bus-inline-e2e
                        inline
                )
                set_tests_properties(qmdp_message_bus_inline_e2e
                    PROPERTIES TIMEOUT 20)
            endif()

            if(QMDP_ENABLE_REAL_QEMU_E2E AND TARGET qemu-display-probe)
                find_program(QMDP_QEMU_SYSTEM_X86_64_EXECUTABLE qemu-system-x86_64)
                find_program(QMDP_AS_EXECUTABLE as)
                find_program(QMDP_LD_EXECUTABLE ld)
                find_program(QMDP_FFPROBE_EXECUTABLE ffprobe)
                if(QMDP_DBUS_RUN_SESSION_EXECUTABLE AND
                   QMDP_QEMU_SYSTEM_X86_64_EXECUTABLE AND
                   QMDP_AS_EXECUTABLE AND
                   QMDP_LD_EXECUTABLE AND
                   QMDP_FFPROBE_EXECUTABLE)
                    add_test(
                        NAME qmdp_real_qemu_e2e
                        COMMAND ${CMAKE_CURRENT_SOURCE_DIR}/tests/run_real_qemu_e2e.sh
                            $<TARGET_FILE:qemu-display-probe>
                            ${CMAKE_BINARY_DIR}/real-qemu-e2e
                            ${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/qmdp_vga_smoke.S
                            relative
                            ${QMDP_QEMU_SYSTEM_X86_64_EXECUTABLE}
                            ${QMDP_AS_EXECUTABLE}
                            ${QMDP_LD_EXECUTABLE}
                            ${QMDP_FFPROBE_EXECUTABLE}
                    )
                    set_tests_properties(qmdp_real_qemu_e2e PROPERTIES TIMEOUT 30)

                    add_test(
                        NAME qmdp_real_qemu_absolute_e2e
                        COMMAND ${CMAKE_CURRENT_SOURCE_DIR}/tests/run_real_qemu_e2e.sh
                            $<TARGET_FILE:qemu-display-probe>
                            ${CMAKE_BINARY_DIR}/real-qemu-absolute-e2e
                            ${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/qmdp_vga_smoke.S
                            absolute
                            ${QMDP_QEMU_SYSTEM_X86_64_EXECUTABLE}
                            ${QMDP_AS_EXECUTABLE}
                            ${QMDP_LD_EXECUTABLE}
                            ${QMDP_FFPROBE_EXECUTABLE}
                    )
                    set_tests_properties(qmdp_real_qemu_absolute_e2e
                        PROPERTIES TIMEOUT 30)

                    # Register the accelerator gate only on a node that
                    # explicitly exposes NVIDIA's encode device. The test
                    # itself performs a real FFmpeg/NVENC initialization, so
                    # a mounted device node is merely a prerequisite for
                    # registration, never evidence of success.
                    if(EXISTS "/dev/nvidia0")
                        add_test(
                            NAME qmdp_real_qemu_nvenc_e2e
                            COMMAND ${CMAKE_COMMAND} -E env
                                QMDP_REAL_QEMU_VIDEO_ENCODER=h264_nvenc
                                ${CMAKE_CURRENT_SOURCE_DIR}/tests/run_real_qemu_e2e.sh
                                $<TARGET_FILE:qemu-display-probe>
                                ${CMAKE_BINARY_DIR}/real-qemu-nvenc-e2e
                                ${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/qmdp_vga_smoke.S
                                relative
                                ${QMDP_QEMU_SYSTEM_X86_64_EXECUTABLE}
                                ${QMDP_AS_EXECUTABLE}
                                ${QMDP_LD_EXECUTABLE}
                                ${QMDP_FFPROBE_EXECUTABLE}
                        )
                        set_tests_properties(qmdp_real_qemu_nvenc_e2e
                            PROPERTIES TIMEOUT 30)
                    endif()

                endif()
            endif()
        endif()
    endif()
endif()
