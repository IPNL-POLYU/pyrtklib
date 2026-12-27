cmake_minimum_required(VERSION 3.15)
project(pyrtklib LANGUAGES C CXX)

set(CMAKE_C_STANDARD 99)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

if(DEFINED PYTHON_INCLUDE_DIR AND NOT "${PYTHON_INCLUDE_DIR}" STREQUAL "")
    message(STATUS "Using python_include_dir from argument: ${PYTHON_INCLUDE_DIR}")
    include_directories(${PYTHON_INCLUDE_DIR})
endif()

if(DEFINED PYTHON_EXECUTABLE AND NOT "${PYTHON_EXECUTABLE}" STREQUAL "")
    set(PYBIND11_PYTHON_EXECUTABLE "${PYTHON_EXECUTABLE}")
endif()

add_subdirectory(pybind11)

set(RTKLIB_SRC_DIR "${PROJECT_SOURCE_DIR}/../third_party/RTKLIB/src")
if(NOT EXISTS "${RTKLIB_SRC_DIR}/rtklib.h")
    message(FATAL_ERROR "RTKLIB submodule not found at ${RTKLIB_SRC_DIR}. Run: git submodule update --init --recursive")
endif()

file(STRINGS "${PROJECT_SOURCE_DIR}/rtk_sources.txt" RTK_SRC_LINES)
set(RTK_SRCS "")
foreach(_line IN LISTS RTK_SRC_LINES)
    string(STRIP "${_line}" _trimmed)
    if(_trimmed AND NOT _trimmed MATCHES "^#")
        list(APPEND RTK_SRCS "${RTKLIB_SRC_DIR}/${_trimmed}")
    endif()
endforeach()

include(server_fields.cmake)

# In b34 rescode() skips atmospheric modelling on iteration zero, but still
# uses both delays and variances. Initialize them as demo5 does. Keep the
# pinned submodule untouched and fail visibly if upstream changes this code.
set(PNTPOS_SOURCE "${RTKLIB_SRC_DIR}/pntpos.c")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${PNTPOS_SOURCE}")
file(READ "${PNTPOS_SOURCE}" PNTPOS_ORIGINAL)
string(REPLACE "double r,freq,dion,dtrp,vmeas,vion,vtrp,rr[3]"
               "double r,freq,dion=0.0,dtrp=0.0,vmeas,vion=0.0,vtrp=0.0,rr[3]"
               PNTPOS_FIXED "${PNTPOS_ORIGINAL}")
if(PNTPOS_FIXED STREQUAL PNTPOS_ORIGINAL)
    message(FATAL_ERROR "Review the first-iteration atmosphere initialization in pntpos.c")
endif()
file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/pntpos.c" CONTENT "${PNTPOS_FIXED}")
list(REMOVE_ITEM RTK_SRCS "${PNTPOS_SOURCE}")
list(APPEND RTK_SRCS "${CMAKE_CURRENT_BINARY_DIR}/pntpos.c")

pybind11_add_module(pyrtklib MODULE NO_EXTRAS ${RTK_SRCS} pyrtklib.cpp)

# Redirect upstream RTKLIB 2.4.3-b34 strsetopt (reads opt[5..7] from 5-int stack array in strsvrstart)
# to a bounds-safe 8-int padded shim in pyrtklib.cpp without editing the submodule.
set_source_files_properties("${RTKLIB_SRC_DIR}/stream.c" PROPERTIES COMPILE_DEFINITIONS "strsetopt=_rtk_orig_strsetopt")

target_include_directories(pyrtklib PRIVATE
    "${RTKLIB_SRC_DIR}"
    "${PROJECT_SOURCE_DIR}"
)

# NOTE: Do NOT define WIN_DLL; binding-side shims provide showmsg/settspan/settime.
target_compile_definitions(pyrtklib PRIVATE
    ENACMP
    ENAGAL
    ENAGLO
    ENAQZS
    ENAIRN
    TRACE
    DLL
)

if(APPLE)
    target_compile_definitions(pyrtklib PRIVATE
        _DARWIN_C_SOURCE
        B460800=460800
        B921600=921600
    )
endif()

if(WIN32)
    target_compile_definitions(pyrtklib PRIVATE WIN32 NOMINMAX)
endif()

if(MSVC)
    target_compile_definitions(pyrtklib PRIVATE _CRT_SECURE_NO_WARNINGS)
    target_compile_options(pyrtklib PRIVATE /bigobj /utf-8)
else()
    # Avoid expensive -O3 inlining across the large generated binding unit.
    # Leave the native GNSS algorithms at the default release optimization.
    if(CMAKE_CXX_COMPILER_ID MATCHES "GNU|Clang")
        target_compile_options(pyrtklib PRIVATE $<$<AND:$<CONFIG:Release>,$<COMPILE_LANGUAGE:CXX>>:-O1>)
    endif()
    if(CMAKE_C_COMPILER_ID MATCHES "GNU|Clang")
        target_compile_options(pyrtklib PRIVATE
            $<$<COMPILE_LANGUAGE:C>:-Wno-unused-but-set-variable -Wno-unused-result -Wpointer-to-int-cast>
        )
    endif()
endif()

if(WIN32)
    target_link_libraries(pyrtklib PRIVATE winmm ws2_32)
else()
    target_link_libraries(pyrtklib PRIVATE m pthread)
endif()

if(DEFINED PYRTKLIB_EXT_SUFFIX AND NOT "${PYRTKLIB_EXT_SUFFIX}" STREQUAL "")
    set_target_properties(pyrtklib PROPERTIES PREFIX "" SUFFIX "${PYRTKLIB_EXT_SUFFIX}")
elseif(WIN32)
    set_target_properties(pyrtklib PROPERTIES PREFIX "" SUFFIX ".pyd")
else()
    set_target_properties(pyrtklib PROPERTIES PREFIX "")
endif()

if(DEFINED PYRTKLIB_OUTPUT_DIR AND NOT "${PYRTKLIB_OUTPUT_DIR}" STREQUAL "")
    foreach(_cfg IN ITEMS "" "_DEBUG" "_RELEASE" "_RELWITHDEBINFO" "_MINSIZEREL")
        set_target_properties(pyrtklib PROPERTIES
            "LIBRARY_OUTPUT_DIRECTORY${_cfg}" "${PYRTKLIB_OUTPUT_DIR}"
            "RUNTIME_OUTPUT_DIRECTORY${_cfg}" "${PYRTKLIB_OUTPUT_DIR}"
        )
    endforeach()
endif()
