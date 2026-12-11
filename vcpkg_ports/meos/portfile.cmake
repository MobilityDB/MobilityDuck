#
# This MobilityDB code is provided under The PostgreSQL License.
# Copyright (c) 2016-2026, Université libre de Bruxelles and MobilityDB
# contributors
#
# MobilityDB includes portions of PostGIS version 3 source code released
# under the GNU General Public License (GPLv2 or later).
# Copyright (c) 2001-2026, PostGIS contributors
#
# Permission to use, copy, modify, and distribute this software and its
# documentation for any purpose, without fee, and without a written
# agreement is hereby granted, provided that the above copyright notice and
# this paragraph and the following two paragraphs appear in all copies.
#
# IN NO EVENT SHALL UNIVERSITE LIBRE DE BRUXELLES BE LIABLE TO ANY PARTY FOR
# DIRECT, INDIRECT, SPECIAL, INCIDENTAL, OR CONSEQUENTIAL DAMAGES, INCLUDING
# LOST PROFITS, ARISING OUT OF THE USE OF THIS SOFTWARE AND ITS DOCUMENTATION,
# EVEN IF UNIVERSITE LIBRE DE BRUXELLES HAS BEEN ADVISED OF THE POSSIBILITY
# OF SUCH DAMAGE.
#
# UNIVERSITE LIBRE DE BRUXELLES SPECIFICALLY DISCLAIMS ANY WARRANTIES,
# INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY
# AND FITNESS FOR A PARTICULAR PURPOSE. THE SOFTWARE PROVIDED HEREUNDER IS ON
# AN "AS IS" BASIS, AND UNIVERSITE LIBRE DE BRUXELLES HAS NO OBLIGATIONS TO
# PROVIDE MAINTENANCE, SUPPORT, UPDATES, ENHANCEMENTS, OR MODIFICATIONS.
#

# MobilityDuck tracks MobilityDB/MobilityDB master, one recorded commit at a time.
# _MEOS_REF is the commit libmeos is built from, and the SAME commit the committed
# generated UDF surface is derived from, so the library and the surface that links
# against it always match one upstream commit.
#
# The refresh workflow (.github/workflows/meos-surface-refresh.yml) advances this
# SHA daily: it derives the catalog from master's tip, regenerates src/generated,
# rewrites the SHA below to the commit it derived from, and opens one pull request
# carrying both. Tracking happens in atomic, reviewable steps rather than
# continuously.
#
# Resolving master's tip here at configure time instead would change the libmeos
# source on every push, which defeats the extension pipeline's ccache (a full
# libmeos recompile per build) and makes two runs of the same commit build different
# sources. A recorded SHA keeps builds reproducible and the cache warm between
# advances.
set(_MEOS_REF "406fe5d7afc77fa9cf339f7466fa046a197485c0")
message(STATUS "MEOS port: building MobilityDB at recorded ${_MEOS_REF}")

# FETCH_REF names the branch (always advertised) so the fetch works even when the
# server does not allow fetching an arbitrary commit SHA directly; REF then checks
# out master's resolved tip from that fetched history.
vcpkg_from_git(
    OUT_SOURCE_PATH SOURCE_PATH
    URL https://github.com/MobilityDB/MobilityDB.git
    REF "${_MEOS_REF}"
    FETCH_REF refs/heads/master
)


# json-c's FindJSON-C.cmake uses hardcoded system hints (/usr/lib, /usr/include)
# that miss vcpkg's installed layout.  Resolve the library and include paths
# explicitly so they are pre-set as cache variables before FindJSON-C runs.
set(_meos_jsonc_lib_candidates
    "${CURRENT_INSTALLED_DIR}/lib/libjson-c.so"
    "${CURRENT_INSTALLED_DIR}/lib/libjson-c.a"
    "${CURRENT_INSTALLED_DIR}/lib/libjson-c${CMAKE_SHARED_LIBRARY_SUFFIX}"
    "${CURRENT_INSTALLED_DIR}/lib/libjson-c${CMAKE_STATIC_LIBRARY_SUFFIX}")
set(_MEOS_JSONC_LIB "")
foreach(_cand IN LISTS _meos_jsonc_lib_candidates)
    if(EXISTS "${_cand}")
        set(_MEOS_JSONC_LIB "${_cand}")
        break()
    endif()
endforeach()
if(NOT _MEOS_JSONC_LIB)
    message(FATAL_ERROR "MEOS port: cannot locate vcpkg-installed libjson-c under ${CURRENT_INSTALLED_DIR}/lib")
endif()
# json-c headers install under include/json-c/; FindJSON-C.cmake searches for
# json.h with PATH_SUFFIXES json-c, so pass the parent include directory.
set(_MEOS_JSONC_INC "${CURRENT_INSTALLED_DIR}/include/json-c")
if(NOT EXISTS "${_MEOS_JSONC_INC}/json.h")
    message(FATAL_ERROR "MEOS port: cannot locate vcpkg-installed json.h under ${CURRENT_INSTALLED_DIR}/include/json-c")
endif()

# USER-APPROVED-PIN-WRITE (2026-06-23): removed the binding's own stale
# vcpkg_replace_string patches that INJECTED Datum accessors into pg_timestamp.h /
# utils/timestamp.h and re-exported add_date_int/add_timestamptz_interval into
# postgres_ext_defs.in.h. PROVEN against a clean `cmake -DMEOS=ON` install: clean
# pg_timestamp.h does not reference Int64GetDatum, the clean libmeos builds without
# these, and consumers reach add_date_int/add_timestamptz_interval by including the
# public leaf headers pg_date.h / pg_timestamp.h (see meos_wrapper_simple.hpp).
# These patches were the contamination that broke the binding's own include path.

vcpkg_cmake_configure(
    SOURCE_PATH "${SOURCE_PATH}"
    OPTIONS
        -DMEOS=ON
        # Activate EVERY optional family so the standalone libmeos matches the full
        # catalog surface the binding generates against (catalog subseteq libmeos).
        # -DALL=ON FORCE-sets every family (ARROW/CBUFFER/H3/JSON/NPOINT/POINTCLOUD/
        # POSE/QUADBIN/RASTER; RGEO follows POSE via CMAKE_DEPENDENT_OPTION). Their
        # external dependencies come from this port's vcpkg.json — H3 from vcpkg h3,
        # RASTER from vcpkg gdal, POINTCLOUD from vcpkg libxml2 + zlib — so they build
        # on every triplet (x64/arm64/osx/wasm) with no system -dev packages, the
        # cross-arch equivalent of provision-meos's apt install set. POINTCLOUD builds
        # its pgPointCloud core (libpc) directly from lib/*.c as a CMake static library
        # with no pg_config (MobilityDB #1370), so -DALL now builds in the vcpkg model.
        -DALL=ON
        "-DJSON-C_LIBRARIES=${_MEOS_JSONC_LIB}"
        "-DJSON-C_INCLUDE_DIRS=${_MEOS_JSONC_INC}"
        # BUILD_SHARED_LIBS is deliberately NOT set here: vcpkg_cmake_configure
        # derives it from the triplet's VCPKG_LIBRARY_LINKAGE, which is static on
        # every triplet this extension is built for. A DuckDB extension ships as
        # one .duckdb_extension file with nowhere to put a sidecar libmeos, so
        # forcing a shared build here produced a binary that referenced
        # @rpath/libmeos.dylib and failed to load anywhere but the CI runner.
        # Build only the MEOS library, the one artifact the extension links, not
        # the MEOS C test binaries.
        -DBUILD_TESTING=OFF
        "-DCMAKE_PROJECT_INCLUDE=${CMAKE_CURRENT_LIST_DIR}/cmake-project-include.cmake"
)

vcpkg_cmake_install()

# The installed meos.pc records the absolute package directory of the machine
# that built it, which makes the package non-relocatable and is what vcpkg's
# post-build check reports. Rewrite its paths relative to the .pc file's own
# location, for the release and the debug variant alike.
vcpkg_fixup_pkgconfig()

# The pc_config.h installed beside pc_api.h defines PROJECT_SOURCE_DIR as the
# pgpointcloud directory of the build tree, an absolute path of the machine
# that built it and a post-build check problem. Only pgpointcloud's CUnit
# tester reads it, to locate its test data, and no installed header or library
# does, so the installed copy leaves it undefined, in the form autoconf writes
# for an undefined value.
set(_meos_pc_config "${CURRENT_PACKAGES_DIR}/include/pointcloud/pc_config.h")
if(EXISTS "${_meos_pc_config}")
    vcpkg_replace_string("${_meos_pc_config}"
        "#define PROJECT_SOURCE_DIR \"[^\"]*\""
        "/* #undef PROJECT_SOURCE_DIR */"
        REGEX)
endif()

# vcpkg keeps one copy of the headers and of share/, taken from the release
# tree; a debug duplicate of either is a post-build check problem. Triplets
# that build only the release configuration never create these, so the removal
# is a no-op there and clears the two problems on the ones that do.
file(REMOVE_RECURSE
    "${CURRENT_PACKAGES_DIR}/debug/include"
    "${CURRENT_PACKAGES_DIR}/debug/share")

# Guard the linkage the extension depends on. A DuckDB extension is distributed
# as one .duckdb_extension file, so a shared libmeos here yields a binary that
# references @rpath/libmeos.dylib (or libmeos.so) and loads only on the machine
# that built it. Fail during the port build, where the cause is obvious, rather
# than when a user downloads the artifact and dlopen reports a missing library.
file(GLOB _meos_shared
    "${CURRENT_PACKAGES_DIR}/lib/libmeos.so*"
    "${CURRENT_PACKAGES_DIR}/lib/libmeos.dylib"
    "${CURRENT_PACKAGES_DIR}/lib/meos.dll")
if(_meos_shared)
    message(FATAL_ERROR
        "MEOS port: a SHARED libmeos was built (${_meos_shared}). The DuckDB "
        "extension links MEOS statically; do not override BUILD_SHARED_LIBS.")
endif()
if(NOT EXISTS "${CURRENT_PACKAGES_DIR}/lib/libmeos.a"
   AND NOT EXISTS "${CURRENT_PACKAGES_DIR}/lib/meos.lib")
    message(FATAL_ERROR
        "MEOS port: no static libmeos was installed under "
        "${CURRENT_PACKAGES_DIR}/lib. The MobilityDB build must honour "
        "BUILD_SHARED_LIBS=OFF.")
endif()

# meos_tls.h is not listed in the upstream install() rules at this pin.
# It is included verbatim by the cmake-generated meos.h; copy it alongside
# the other installed headers.  meos_json.h is installed automatically by
# cmake when JSON=ON (as the stripped export variant).
file(COPY "${SOURCE_PATH}/meos/include/meos_tls.h"
    DESTINATION "${CURRENT_PACKAGES_DIR}/include")

file(MAKE_DIRECTORY "${CURRENT_PACKAGES_DIR}/share/meos")
file(WRITE "${CURRENT_PACKAGES_DIR}/share/meos/MEOSConfig.cmake" [=[
# Minimal imported target for MEOS
if (NOT TARGET MEOS::meos)
  add_library(MEOS::meos UNKNOWN IMPORTED)
  # Look for the library in vcpkg's lib folders
  foreach(_cand meos libmeos)
    if (EXISTS "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.lib")
      set(_meos_lib "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.lib")
    elseif (EXISTS "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.a")
      set(_meos_lib "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.a")
    elseif (EXISTS "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.so")
      set(_meos_lib "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.so")
    elseif (EXISTS "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.dylib")
      set(_meos_lib "${CMAKE_CURRENT_LIST_DIR}/../../lib/${_cand}.dylib")
    endif()
  endforeach()
  if (NOT _meos_lib)
    message(FATAL_ERROR "MEOS library not found in vcpkg package layout.")
  endif()
  set_target_properties(MEOS::meos PROPERTIES
    IMPORTED_LOCATION "${_meos_lib}"
    INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_LIST_DIR}/../../include"
  )
endif()
]=])

file(WRITE "${CURRENT_PACKAGES_DIR}/share/meos/usage" [=[
MEOS installed.

CMake:
  find_package(MEOS CONFIG REQUIRED)
  target_link_libraries(your_target PRIVATE MEOS::meos)
]=])

# MobilityDB is distributed under The PostgreSQL License. Install it where
# every consumer of a vcpkg package reads a licence from, so that a binary
# built against this port can carry the notice the licence requires.
vcpkg_install_copyright(FILE_LIST "${SOURCE_PATH}/LICENSE.txt")
