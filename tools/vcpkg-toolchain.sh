#!/usr/bin/env bash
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

# vcpkg-toolchain.sh — export VCPKG_TOOLCHAIN_PATH for a local build of MobilityDuck, sourced by
# the BUILD_CMD of tools/refresh.conf.
#
# The build resolves MEOS through the vcpkg toolchain: without one, cmake fails at
# find_package(MEOS) before compiling a line. The vcpkg checkout must hold the builtin-baseline
# commit vcpkg.json pins, since an older checkout has no version entry for the ports that baseline
# pins and fails before configuring. A preset VCPKG_TOOLCHAIN_PATH is held to the same test; then,
# in order, a checkout named after the baseline ($HOME/vcpkg-<baseline8>), $HOME/src/vcpkg,
# $HOME/vcpkg and /opt/vcpkg. CI needs none of this: DuckDB's distribution pipeline provides
# its own vcpkg.
#
# Usage (from the repository root): . tools/vcpkg-toolchain.sh

BASELINE="$(sed -n 's/.*"builtin-baseline": *"\([0-9a-f]*\)".*/\1/p' vcpkg.json | head -1)"
if [ -n "${VCPKG_TOOLCHAIN_PATH:-}" ] && [ -n "$BASELINE" ]; then
  preset="${VCPKG_TOOLCHAIN_PATH%/scripts/buildsystems/vcpkg.cmake}"
  if ! git -C "$preset" merge-base --is-ancestor "$BASELINE" HEAD 2>/dev/null; then
    echo "vcpkg-toolchain: preset VCPKG_TOOLCHAIN_PATH ($preset) lacks baseline ${BASELINE:0:8}; looking for one that holds it" >&2
    unset VCPKG_TOOLCHAIN_PATH
  fi
fi
if [ -z "${VCPKG_TOOLCHAIN_PATH:-}" ]; then
  for c in "$HOME/vcpkg-${BASELINE:0:8}" "$HOME/src/vcpkg" "$HOME/vcpkg" "/opt/vcpkg"; do
    [ -f "$c/scripts/buildsystems/vcpkg.cmake" ] || continue
    [ -z "$BASELINE" ] || git -C "$c" merge-base --is-ancestor "$BASELINE" HEAD 2>/dev/null || continue
    export VCPKG_TOOLCHAIN_PATH="$c/scripts/buildsystems/vcpkg.cmake"
    break
  done
fi
if [ -z "${VCPKG_TOOLCHAIN_PATH:-}" ]; then
  echo "vcpkg-toolchain: no vcpkg checkout holds baseline ${BASELINE:0:8}; set VCPKG_TOOLCHAIN_PATH" >&2
  return 3 2>/dev/null || exit 3
fi
