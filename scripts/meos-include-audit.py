#!/usr/bin/env python3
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

"""Refuse a source file that includes a MEOS header by name.

Usage:
    python3 scripts/meos-include-audit.py [repo-root]

The MEOS surface a unit sees is the one the catalog states: the generator
writes src/include/generated/meos_declarations.hpp, which includes every
header the catalog names by its install path and declares every function
from its catalog signature, and src/include/meos_wrapper_simple.hpp
includes it before any DuckDB header. A unit reaches MEOS through
meos_wrapper_simple.hpp. A `#include <meos_*.h>` written anywhere else is
a hand list of headers: it decides by hand what a unit sees, and parsed
after a DuckDB header it brings MEOS's `Interval` into a scope holding
`duckdb::Interval`.

The audit reads every .cpp and .hpp under src/, the generated units
included, and reports each MEOS include outside those two headers. It
reads no build output, so it answers in seconds.
"""

import re
import sys
from pathlib import Path

MEOS_INCLUDE = re.compile(r'^\s*#\s*include\s*[<"](meos[A-Za-z0-9_]*\.h)[>"]')
ALLOWED = {
    "src/include/meos_wrapper_simple.hpp",
    "src/include/generated/meos_declarations.hpp",
}


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    found = []
    for path in sorted((root / "src").rglob("*")):
        if path.suffix not in (".cpp", ".hpp"):
            continue
        rel = path.relative_to(root).as_posix()
        if rel in ALLOWED:
            continue
        for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            match = MEOS_INCLUDE.match(line)
            if match:
                found.append(f"{rel}:{number}: includes {match.group(1)}")
    if found:
        print("A unit reaches MEOS through meos_wrapper_simple.hpp; these include a MEOS "
              "header by name:")
        print("\n".join(found))
        return 1
    print("meos-include-audit: every unit reaches MEOS through meos_wrapper_simple.hpp")
    return 0


if __name__ == "__main__":
    sys.exit(main())
