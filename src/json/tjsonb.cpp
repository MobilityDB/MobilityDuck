/*****************************************************************************
 *
 * This MobilityDB code is provided under The PostgreSQL License.
 * Copyright (c) 2016-2026, Université libre de Bruxelles and MobilityDB
 * contributors
 *
 * MobilityDB includes portions of PostGIS version 3 source code released
 * under the GNU General Public License (GPLv2 or later).
 * Copyright (c) 2001-2026, PostGIS contributors
 *
 * Permission to use, copy, modify, and distribute this software and its
 * documentation for any purpose, without fee, and without a written
 * agreement is hereby granted, provided that the above copyright notice and
 * this paragraph and the following two paragraphs appear in all copies.
 *
 * IN NO EVENT SHALL UNIVERSITE LIBRE DE BRUXELLES BE LIABLE TO ANY PARTY FOR
 * DIRECT, INDIRECT, SPECIAL, INCIDENTAL, OR CONSEQUENTIAL DAMAGES, INCLUDING
 * LOST PROFITS, ARISING OUT OF THE USE OF THIS SOFTWARE AND ITS DOCUMENTATION,
 * EVEN IF UNIVERSITE LIBRE DE BRUXELLES HAS BEEN ADVISED OF THE POSSIBILITY
 * OF SUCH DAMAGE.
 *
 * UNIVERSITE LIBRE DE BRUXELLES SPECIFICALLY DISCLAIMS ANY WARRANTIES,
 * INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY
 * AND FITNESS FOR A PARTICULAR PURPOSE. THE SOFTWARE PROVIDED HEREUNDER IS ON
 * AN "AS IS" BASIS, AND UNIVERSITE LIBRE DE BRUXELLES HAS NO OBLIGATIONS TO
 * PROVIDE MAINTENANCE, SUPPORT, UPDATES, ENHANCEMENTS, OR MODIFICATIONS.
 *
 *****************************************************************************/

#include "json/tjsonb.hpp"
#include "temporal/temporal_blob.hpp"
#include "temporal/span.hpp"
#include "temporal/temporal_functions.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/common/extension_type_info.hpp"
#include "mobilityduck/meos_registration.hpp"
#include "time_util.hpp"

#include "meos_wrapper_simple.hpp"

/* Jsonb comes from the MEOS headers (opaque pointer here). Forward-declare only
 * the MEOS entry points this file calls. */
extern "C" {
    extern Temporal  *tjsonb_in(const char *str);
    extern TInstant  *tjsonbinst_make(const Jsonb *jsonb, TimestampTz t);
    extern TSequence *tjsonbseq_from_base_tstzspan(const Jsonb *jsonb, const Span *sp);
    extern Jsonb     *tjsonb_start_value(const Temporal *temp);
    extern Jsonb     *tjsonb_end_value(const Temporal *temp);
    extern bool       tjsonb_value_at_timestamptz(const Temporal *temp, TimestampTz t,
                                                  bool strict, Jsonb **value);
}

namespace duckdb {

/* ------------------------------------------------------------------
 * Constructors
 * ------------------------------------------------------------------ */

/* ------------------------------------------------------------------
 * Value accessors
 * ------------------------------------------------------------------ */

/* Tjsonb_start_value / Tjsonb_end_value retired: startValue/endValue are now
 * generated (return the jsonb base value, rendered via the jsonb->VARCHAR cast). */

/* ------------------------------------------------------------------
 * Registration
 * ------------------------------------------------------------------ */

void TJsonbTypes::RegisterScalarFunctions(ExtensionLoader &loader) {
    /* Constructors: tjsonb(jsonb, timestamptz | tstzset | tstzspan | tstzspanset) and
     * tjsonbSeq are generated (meos_json_constructor, meos_temporal_constructor), and so are
     * timeSpan, tempSubtype, interp, merge, tjsonbInst, tjsonbSeq and tjsonbSeqSet over a tjsonb
     * (meos_temporal_transf) and its value accessors (meos_json_accessor). */
}

} // namespace duckdb
