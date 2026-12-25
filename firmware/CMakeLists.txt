cmake_minimum_required(VERSION 3.16)
# Uses the bundled MIT-licensed FoloToy ESP32-C3 BSP in firmware/components/bsp by default.
# Set SPACELINK_SDK_DIR only if you want to override it with an external BSP checkout.
if(DEFINED ENV{SPACELINK_SDK_DIR})
    set(EXTRA_COMPONENT_DIRS "$ENV{SPACELINK_SDK_DIR}/firmware/components/bsp")
endif()
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(spacelink_voice)
