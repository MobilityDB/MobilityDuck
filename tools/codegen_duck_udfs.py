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

"""
MobilityDuck UDF generator — projects the MEOS-API catalog (meos-idl.json) into
DuckDB C++ scalar-UDF registrations. MIRRORS the MobilitySpark generator
(tools/codegen_spark_udfs.py, which mirrors JMEOS FunctionsGenerator) — same
catalog, same classify()/supported() selection logic — but emits DuckDB C++
instead of Java, and marshals via the in-process BLOB path (BlobToTemporal /
TemporalToBlob) instead of hex-WKB, since MobilityDuck links MEOS in-process.

North star: bindings are GENERATED from the catalog; this replaces hand-written
UDFs (generate-then-retire). Scope = scalar functions with the tractable
arg/return shapes and the aggregates of the catalog's `aggregates` section
(#gen_aggregates); table functions, casts and full per-type polymorphism
expansion are the documented next increments.

Usage: python3 tools/codegen_duck_udfs.py <path-to-meos-idl.json> [out.cpp]
"""
import collections
import json, sys, re, os, zlib
from collections import defaultdict, Counter

def catalog_path():
    """The catalog the generator reads, as #main resolves it: the first positional argument, else
    the staged tools/catalog/meos-idl.json."""
    pos = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return pos[0] if pos else os.path.join(root, "tools/catalog/meos-idl.json")

CATALOG = json.load(open(catalog_path()))

def whole_release(cat):
    """The function MEOS states frees any memory it returns (meos_free): of the releases the catalog's
    functions state, the one whose one argument is a void * it frees, as MEOS-API's ownership states
    the release of a caller-owned result of one allocation; a typed releaser (skiplist_free) takes its
    own type. The run stops where the catalog states none or several."""
    by_name = {f["name"]: f for f in cat["functions"]}
    found = sorted({r for f in cat["functions"] if (r := f.get("release")) in by_name
                    and [(q["canonical"], q.get("ownership")) for q in by_name[r]["params"]]
                    == [("void *", "freed")]})
    if len(found) != 1:
        sys.exit(f"codegen_duck_udfs.py: the catalog states {len(found)} functions freeing any memory "
                 f"MEOS returns ({', '.join(found)}), where one frees every value the binding releases")
    return found[0]

# The function freeing a value MEOS returns, read from the catalog (#whole_release)
RELEASE = whole_release(CATALOG)

def is_type_support(f):
    """Whether catalog function `f` backs a type support function of a SQL type, `<type>_in`,
    `<type>_out`, `<type>_recv` or `<type>_send` (a signature's typeSupport). Its C name is
    plumbing the dialect never names (rule 3 of MobilityDB's doc/contributing/io/00-INDEX.md):
    the surface reaches it through its portable reader or writer alone."""
    return any(s.get("typeSupport") for s in (f or {}).get("sqlSignatures") or [])

def is_aggregate_support(f):
    """Whether catalog function `f` is a step an aggregate is built from, its transition, combine,
    final, serialize or deserialize function (a signature's aggregateSupport), as #is_type_support
    reads a type's. The surface reaches it through its aggregate (#gen_aggregates), never as a
    scalar."""
    return any(s.get("aggregateSupport") for s in (f or {}).get("sqlSignatures") or [])

# The SQL names of the type support functions (a signature's typeSupport), which the surface
# never registers: the names a CREATE TYPE binds as its input, output, receive and send.
TYPE_SUPPORT_NAMES = {s.get("sqlName") or f.get("sqlfn") for f in CATALOG["functions"]
                      for s in f.get("sqlSignatures") or [] if s.get("typeSupport")}

# The SQL types each function is the input of (a signature's typeSupport `input`), read from the
# catalog as loaded, before #main narrows a function's signatures to its portable name.
INPUT_OF = {}
for _f in CATALOG["functions"]:
    for _s in _f.get("sqlSignatures") or []:
        if _s.get("typeSupport") == "input" and _s["ret"] not in INPUT_OF.get(_f["name"], []):
            INPUT_OF.setdefault(_f["name"], []).append(_s["ret"])

# The portable reader of each SQL type: the SQL name the type's input function (a signature's
# typeSupport `input`) takes over text in its other signature (intset_in as intsetFromText), read
# from the catalog as loaded, as #INPUT_OF is. The cast from text to the type runs it.
TEXT_READER = {}
for _f in CATALOG["functions"]:
    _sigs = _f.get("sqlSignatures") or []
    for _t in {_s["ret"] for _s in _sigs if _s.get("typeSupport") == "input"}:
        for _s in _sigs:
            if (not _s.get("typeSupport") and _s.get("ret") == _t and _s.get("args") == ["text"]
                    and _s.get("sqlName")):
                TEXT_READER.setdefault(_t, _s["sqlName"])

# The output function of each SQL type (a signature's typeSupport `output`): (the SQL type, the C
# function, its first parameter, the names of the others but the size it states, the arguments
# the signature binds, or the function when all its signatures bind the same), read from the
# catalog as loaded, as #INPUT_OF is. The cast from the type
# to text runs it (#catalog_output_casts).
OUTPUT_OF = []
for _f in CATALOG["functions"]:
    _ps = _f.get("params") or []
    for _s in _f.get("sqlSignatures") or []:
        if _s.get("typeSupport") == "output" and len(_s.get("args") or []) == 1 and _ps:
            OUTPUT_OF.append((_s["args"][0], _f["name"], _ps[0],
                              [_p["name"] for _p in _ps[1:]
                               if " ".join(_p["cType"].split()) != "size_t *"],
                              dict(_s.get("boundArgs")
                                   or (_f.get("shape") or {}).get("boundArgs") or {})))

def type_support_name(name):
    """Whether the SQL name `name` is the name of a type support function (#TYPE_SUPPORT_NAMES)."""
    return name in TYPE_SUPPORT_NAMES

# The overloads a generated unit defines for a string writer whose size no shape reads.
STRING_SIZE_OVERLOADS = []
# The type support writers (#is_type_support) whose size is folded: the shapes call them through
# SizedCall (#sized_calls), so a generated unit defines nothing under their C name.
SIZED_CALL = set()

def sized_calls(text):
    """The generated C++ `text` with every call of a writer of #SIZED_CALL, at the arity the
    shapes call it (`stbox_out(s, a2)`, `::cbuffer_out(p0, 15)`), made through SizedCall
    (`SizedCall(::stbox_out, s, a2)`), which reads the size the writer states."""
    if not SIZED_CALL:
        return text
    names = "|".join(sorted(map(re.escape, SIZED_CALL)))
    return re.sub(r"(?<![\w:])(?:::)?(%s)\(" % names, r"SizedCall(::\1, ", text)

def fold_string_sizes(catalog):
    """Take out of ``catalog`` the ``size_t *`` of a public ``char *`` writer, and any literal a
    wrapper binds to it, as #project_bound_tail forwards a function at the arity SQL calls it.
    The shapes hold the string in a SizedString, which TakeCString reads for that size. A type
    support writer (#is_type_support) is called through SizedCall (#sized_calls); any other writer
    gets in STRING_SIZE_OVERLOADS the overload that answers the string with its size at the arity
    left. A hex writer keeps its size, which #container_wkb reads, and so does a writer the SQL
    does not name (no sqlfn), which no shape emits."""
    for f in catalog["functions"]:
        shape = f.get("shape") or {}
        outs = shape.get("outParams") or []
        size = next((p for p in f["params"] if p["name"] in outs
                     and " ".join(p["cType"].split()) == "size_t *"), None)
        if (size is None or f.get("api") != "public" or "hex" in f["name"]
                or not f.get("sqlfn")
                or " ".join(f["returnType"]["c"].split()) != "char *"):
            continue
        inputs = [p for p in f["params"] if p is not size]
        if is_type_support(f) and f["params"][-1] is size:
            SIZED_CALL.add(f["name"])
        else:
            decl = ", ".join("%s p%d" % (p["cType"], i) for i, p in enumerate(inputs))
            call = ", ".join("&size" if p is size else "p%d" % inputs.index(p)
                             for p in f["params"])
            STRING_SIZE_OVERLOADS.append(
                "inline SizedString %s(%s) {\n    size_t size = 0;\n    char *s = ::%s(%s);\n"
                "    return SizedString(s, size);\n}\n"
                % (f["name"], decl, f["name"], call))
        f["params"] = inputs
        shape["outParams"] = [o for o in outs if o != size["name"]]
        for holder in [shape] + (f.get("sqlSignatures") or []):
            (holder.get("boundArgs") or {}).pop(size["name"], None)

# The C parameters of each function as the catalog states them, before #fold_string_sizes takes a
# writer's size out: the prototype #gen_meos_declarations writes is the header's own
C_PARAMS = {f["name"]: [p["cType"] for p in f["params"]] for f in CATALOG["functions"]}
fold_string_sizes(CATALOG)

# The licence banner, copied from tools/license/banner.txt; a generated file
# opens with it and one empty line, as MobilityDB's h3pg_import/extract.py
# writes its MDB_LICENSE
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "license",
                       "banner.txt"), encoding="utf-8") as _fh:
    LICENSE_BANNER = _fh.read()
MDB_LICENSE = LICENSE_BANNER + "\n"

# The type maps below are keyed on a slot's `canonical`, the spelling the catalog states for
# every slot: a width as its C standard type (int32_t, int64_t, float, double), a structure by
# its name, and the names PostgreSQL declares (TimestampTz, DateADT, text, Jsonb, ...) kept as
# they are, each defined in the catalog's `typedefs` list. A type of its own over a width, the
# cell ids H3Index, Quadbin and S2CellId, is the slot's `typedef` over the canonical uint64_t
# (CELL_TYPEDEF). The C prototype a forwarder re-declares is the slot's `cType`, the spelling
# of the header, as it is a declaration and not a mapping.
TYPEDEFS = {t["name"]: t["canonical"] for t in CATALOG.get("typedefs") or []}

def spelt(c):
    # The canonical `c` without its `const` and `struct` keywords (the 14l catalog renders
    # canonical types as e.g. `const struct Temporal *`); word-boundary so type names that
    # merely contain the substring are untouched. It is the C type a generated declaration
    # writes for a value of the slot, as the catalog spells it.
    return re.sub(r'\s+', ' ', re.sub(r'\b(const|struct)\b', '', c or '')).strip()

def norm(c):
    # The key the type maps read for canonical `c`: #spelt with a C `int` read as the width
    # it is, int32_t, the canonical of a slot a header spells by PostgreSQL's int32, so one
    # key serves a slot whichever of the two the header writes; `unsigned int` stays as it
    # is. #base reads the same key.
    return re.sub(r'(?<!unsigned )\bint\b', 'int32_t', spelt(c))

def base(canon):
    t = norm(canon)
    if "(*" in t or "()" in t or t.endswith("**"):
        return "__INTERNAL__"
    return t.replace("*", "").strip()

# ---- How MobilityDuck carries each MEOS C type ----
# A value of a MEOS C type travels as a DuckDB BLOB-backed type holding its memory image, the
# copy and the size of the block the C type is laid in, which the catalog states for each SQL
# type (sqlTypes[*].image, MEOS-API parser/sqltypes.py): IMAGE reads it, and #image_marshallers
# emits from it the marshallers BlobTo<stem> and <stem>ToBlob. What a DuckDB extension adds to it
# is HOST: the DuckDB logical type a value of the C type is registered as, and the stem of its
# marshallers. A C type HOST names must be one the catalog carries by its image.
HOST = {  # MEOS C type -> (DuckDB LogicalType, marshaller stem)
    "Temporal":  ("MD_TEMPORAL", "Temporal"),
    "Set":       ("LogicalType::BLOB", "Set"),
    "Span":      ("LogicalType::BLOB", "Span"),
    "SpanSet":   ("LogicalType::BLOB", "SpanSet"),
    "STBox":     ("LogicalType::BLOB", "Stbox"),
    "TPCBox":    ("TpcboxType::tpcbox()", "Tpcbox"),
    "TBox":      ("LogicalType::BLOB", "Tbox"),
    "Cbuffer":   ("CbufferTypes::cbuffer()", "Cbuffer"),
    "Jsonb":     ("TJsonbTypes::jsonb()", "Jsonb"),
    "JsonPath":  ("TJsonbTypes::jsonpath()", "Jsonpath"),
    "Pcpoint":   ("TPcpointTypes::pcpoint()", "Pcpoint"),
    "Pcpatch":   ("TPcpatchTypes::pcpatch()", "Pcpatch"),
    "Npoint":    ("NpointTypes::npoint()", "Npoint"),
    "Pose":      ("PoseTypes::pose()", "Pose"),
    "PoseChain": ("PosechainTypes::posechain()", "Posechain"),
    "Nsegment":  ("NpointTypes::nsegment()", "Nsegment"),
    "Raquet":    ("RaquetTypes::raquet()", "Raquet"),
    "Raster":    ("RasterTypes::raster()", "Raster"),
}
# The subtypes of a temporal value, each carried as the temporal value it is: a function may take
# or answer a TInstant *, TSequence * or TSequenceSet *, whose SQL type is the temporal type.
TEMPORAL_SUBTYPES = ("TInstant", "TSequence", "TSequenceSet")

def image_of_ctypes():
    """{C type: the image the catalog's sqlTypes state for it}, the one image of a C type every
    SQL type it stands for shares."""
    out = {}
    for sql, t in sorted((CATALOG.get("sqlTypes") or {}).items()):
        c, im = t.get("cType"), t.get("image")
        if c and im:
            if out.setdefault(c, im) != im:
                raise SystemExit(f"sqlTypes states two images for C type {c}: {out[c]} and {im}")
    return out

IMAGE = image_of_ctypes()
for _c in HOST:
    if _c not in IMAGE:
        raise SystemExit(f"the catalog's sqlTypes state no memory image for C type {_c}, "
                         "which MobilityDuck carries by its image")

def image_size(c, var):
    """The C++ size of the image of the value `var` of C type `c`: sizeof(c) for a type laid in a
    fixed block (sqlTypes image.sizeBytes), else the catalog's size function."""
    im = IMAGE[c]
    return f"sizeof({c})" if "sizeBytes" in im else f"{im['size']}({var})"

# %s = the per-row input string_t (arg) / the MEOS pointer (ret).
PTR_IN = {c: (lt, f"BlobTo{stem}(%s)") for c, (lt, stem) in HOST.items()}
PTR_IN.update({c: PTR_IN["Temporal"] for c in TEMPORAL_SUBTYPES})
PTR_RET = {c: (lt, f"{stem}ToBlob(result, %s)") for c, (lt, stem) in HOST.items()}
PTR_RET.update({c: PTR_RET["Temporal"] for c in TEMPORAL_SUBTYPES})

# The MEOS functions the conversions between DuckDB's values and MEOS's call (#CONVERT_TEMPLATE),
# each public in the catalog, or the generation stops, as JMEOS's MeosConvert and MEOS.NET's
# MEOSConvert are written through the MEOS functions stating a value's parts.
CONVERT_FUNCTIONS = ("unix_days_to_date", "date_to_unix_days", "unix_us_to_timestamptz",
                     "timestamptz_to_unix_us", "date_is_finite", "timestamp_is_finite",
                     "interval_to_parts", "interval_from_parts", "interval_in", "timestamptz_in",
                     "date_in", "geo_from_ewkb", "geo_as_ewkb")

# The conversions between the time and geometry values of DuckDB and those of MEOS.
CONVERT_TEMPLATE = fr'''/* The casts between the time types of DuckDB and those of MEOS. Each converts through a MEOS
 * conversion of the counts from the Unix epoch, which DuckDB's types count from too, and builds
 * the value with the constructor of its type, as the casts of the other bindings do: a value
 * MEOS cannot state raises its error, which MobilityduckMeosErrorHandler throws. DuckDB and MEOS
 * both hold the infinities of a timestamp and a date, each as its own count, so an infinity maps
 * to the other side's through date_is_finite and timestamp_is_finite and MEOS's own reading of
 * 'infinity', never through a count. */

/* The infinity of a MEOS timestamp, as MEOS reads it */
inline TimestampTz MeosTimestampInfinity(bool positive) {{
    static const TimestampTz pos = timestamptz_in("infinity", -1);
    static const TimestampTz neg = timestamptz_in("-infinity", -1);
    return positive ? pos : neg;
}}

/* The infinity of a MEOS date, as MEOS reads it */
inline DateADT MeosDateInfinity(bool positive) {{
    static const DateADT pos = date_in("infinity");
    static const DateADT neg = date_in("-infinity");
    return positive ? pos : neg;
}}

// DuckDB → MEOS
inline int32_t ToMeosDate(duckdb::date_t d) {{
    if (!Date::IsFinite(d))
        return MeosDateInfinity(d == date_t::infinity());
    return unix_days_to_date(d.days);
}}

inline int64_t ToMeosTimestamp(duckdb::timestamp_t ts) {{
    if (!Timestamp::IsFinite(ts))
        return MeosTimestampInfinity(ts == timestamp_t::infinity());
    return unix_us_to_timestamptz(Timestamp::GetEpochMicroSeconds(ts));
}}

// MEOS → DuckDB
inline duckdb::date_t FromMeosDate(int32_t meos_date) {{
    if (!date_is_finite(meos_date))
        return meos_date > 0 ? date_t::infinity() : date_t::ninfinity();
    return date_t(date_to_unix_days(meos_date));
}}

inline duckdb::timestamp_t FromMeosTimestamp(int64_t meos_ts) {{
    if (!timestamp_is_finite(meos_ts))
        return meos_ts > 0 ? timestamp_t::infinity() : timestamp_t::ninfinity();
    return Timestamp::FromEpochMicroSeconds(timestamptz_to_unix_us(meos_ts));
}}

/* A MEOS interval as a DuckDB interval_t, through interval_to_parts: both hold months, days and
 * microseconds */
inline interval_t IntervalToIntervalt(MeosInterval *interval) {{
    int32 months, days;
    int64 micros;
    interval_to_parts(interval, &months, &days, &micros);
    interval_t duckdb_interval;
    duckdb_interval.months = months;
    duckdb_interval.days = days;
    duckdb_interval.micros = micros;
    return duckdb_interval;
}}

/* A DuckDB interval_t as a MEOS interval, through interval_from_parts */
inline MeosInterval IntervaltToInterval(interval_t duckdb_interval) {{
    MeosInterval *p = interval_from_parts(duckdb_interval.months, duckdb_interval.days,
        duckdb_interval.micros);
    MeosInterval meos_interval = *p;
    {RELEASE}(p);
    return meos_interval;
}}

/* A DuckDB interval passed as the `const Interval *` a MEOS function reads: the unnamed object built
 * at the argument converts through #IntervaltToInterval and lives to the end of the call's full expression,
 * so a generated call reads `f(t, MeosIntervalArg(a2))` with no statement of its own, as
 * #DuckDBToMeosTimestamp marshals a timestamp argument in one expression */
struct MeosIntervalArg {{
    MeosInterval v;
    explicit MeosIntervalArg(interval_t duckdb_interval) : v(IntervaltToInterval(duckdb_interval)) {{}}
    operator const MeosInterval *() const {{ return &v; }}
}};

/* An interval SQL literal (a parameter's DEFAULT '0 minutes') passed as the `const Interval *` a
 * MEOS function reads, parsed by the MEOS interval_in as the SQL default is, released at the end
 * of the call's full expression, as #MeosIntervalArg passes a column value */
struct MeosIntervalLiteral {{
    MeosInterval *p;
    explicit MeosIntervalLiteral(const char *text) : p(interval_in(text, -1)) {{}}
    ~MeosIntervalLiteral() {{ {RELEASE}(p); }}
    MeosIntervalLiteral(const MeosIntervalLiteral &) = delete;
    MeosIntervalLiteral &operator=(const MeosIntervalLiteral &) = delete;
    operator const MeosInterval *() const {{ return p; }}
}};

/* A jsonb SQL literal (a parameter's DEFAULT '{{}}') passed as the `const Jsonb *` a MEOS function
 * reads, parsed by the MEOS jsonb_in, as #MeosIntervalLiteral passes an interval */
struct MeosJsonbLiteral {{
    Jsonb *p;
    explicit MeosJsonbLiteral(const char *text) : p(jsonb_in(text)) {{}}
    ~MeosJsonbLiteral() {{ {RELEASE}(p); }}
    MeosJsonbLiteral(const MeosJsonbLiteral &) = delete;
    MeosJsonbLiteral &operator=(const MeosJsonbLiteral &) = delete;
    operator const Jsonb *() const {{ return p; }}
}};

/* A DuckDB timestamp_tz_t as the MEOS timestamptz a generated call passes, through
 * #ToMeosTimestamp */
inline timestamp_tz_t DuckDBToMeosTimestamp(timestamp_tz_t duckdb_ts) {{
    timestamp_tz_t meos_ts;
    meos_ts.value = ToMeosTimestamp(timestamp_t(duckdb_ts.value));
    return meos_ts;
}}

/* A MEOS timestamptz as a DuckDB timestamp_tz_t, through #FromMeosTimestamp */
inline timestamp_tz_t MeosToDuckDBTimestamp(timestamp_tz_t meos_ts) {{
    timestamp_tz_t duckdb_ts;
    duckdb_ts.value = FromMeosTimestamp(meos_ts.value).value;
    return duckdb_ts;
}}

inline GSERIALIZED* GeometryToGSerialized(string_t geometry_blob, int32_t srid) {{
    vector<data_t> wkb_buffer;
    MobilityDuckGeometryToWKB(geometry_blob, wkb_buffer);
    if (wkb_buffer.empty()) {{
        throw InvalidInputException("Failed to convert GEOMETRY to WKB: buffer is empty");
    }}
    const uint8_t *wkb_data = wkb_buffer.data();
    size_t wkb_size = wkb_buffer.size();
    GSERIALIZED *gs = geo_from_ewkb(wkb_data, wkb_size, (int32)srid);
    if (!gs) {{
        throw InvalidInputException("Failed to parse WKB into a geometry");
    }}
    return gs;
}}

/**
 * The SRID the coordinate reference system of a type states, or 0 when the type states none:
 * the CRS of a GEOMETRY, of a list of geometries, or of a spatial type of MobilityDuck. DuckDB
 * keeps a CRS on the type, never on a value, so a typed GEOMETRY('EPSG:n') states n for every
 * row, and the caller passes it to GeometryToGSerialized in place of the SRID it would otherwise
 * take, for MEOS to test against the other values of the call. A CRS naming no EPSG code
 * (another authority, a definition with no identifier) states no SRID MEOS reads, and is refused
 * rather than read as none.
 */
inline int32_t GeometryCrsSrid(const LogicalType &type) {{
    // a list of geometries states the CRS of its element type
    if (type.id() == LogicalTypeId::LIST) {{
        return GeometryCrsSrid(ListType::GetChildType(type));
    }}
    if (type.id() == LogicalTypeId::BLOB) {{
        const string crs = SpatialTypeCrs(type);
        return crs.empty() ? 0 : CrsIdentifierSrid(crs, type.GetAlias());
    }}
    if (type.id() != LogicalTypeId::GEOMETRY || !GeoType::HasCRS(type)) {{
        return 0;
    }}
    return CrsIdentifierSrid(GeoType::GetCRS(type).GetIdentifier(), "GEOMETRY");
}}

inline string_t GSerializedToGeometry(const GSERIALIZED *gs, ArenaAllocator &arena, Vector &result) {{
    if (!gs) {{
        throw InvalidInputException("Null GSERIALIZED input");
    }}
    // a result whose type states a CRS holds geometries of its SRID alone
    const int32_t crs = GeometryCrsSrid(result.GetType());
    if (crs != 0 && geo_srid(gs) != crs) {{
        throw InvalidInputException("Operation on mixed SRID: a geometry of SRID %d where its type states %s",
                                    geo_srid(gs), result.GetType().ToString());
    }}

    size_t ewkb_size = 0;
    auto *ewkb_data = geo_as_ewkb(gs, 0, &ewkb_size);
    if (!ewkb_data || ewkb_size == 0) {{
        throw InvalidInputException("Failed to convert GSERIALIZED to EWKB");
    }}

    // DuckDB core reads EWKB itself: it drops the SRID and writes the
    // little-endian ISO WKB its GEOMETRY type stores, so a loadable extension
    // needs none of the spatial extension's code for this conversion.
    (void)arena;
    string_t blob;
    const string_t ewkb(const_char_ptr_cast(ewkb_data), static_cast<uint32_t>(ewkb_size));
    try {{
        Geometry::FromBinary(ewkb, blob, result, /*strict=*/true);
    }} catch (...) {{
        {RELEASE}(ewkb_data);
        throw;
    }}
    {RELEASE}(ewkb_data);
    return blob;
}}

inline string_t GSerializedToGeometry(const GSERIALIZED *gs, ExpressionState &state, Vector &result) {{
    ArenaAllocator arena(BufferAllocator::Get(state.GetContext()));
    return GSerializedToGeometry(gs, arena, result);
}}
'''

def gen_convert(catalog, out_path):
    """Write src/include/generated/meos_convert.hpp: #CONVERT_TEMPLATE, after checking that the
    catalog states each function of #CONVERT_FUNCTIONS public."""
    public = {f["name"] for f in catalog["functions"] if f.get("api") == "public"}
    missing = [f for f in CONVERT_FUNCTIONS if f not in public]
    if missing:
        raise SystemExit("the catalog states no public %s, which the conversions between DuckDB's "
                         "values and MEOS's call" % ", ".join(missing))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # BINDING-HEADER-PARSE-OK: writes a generated header; reads nothing
    open(out_path, "w").write(MDB_LICENSE +
        "// GENERATED by tools/codegen_duck_udfs.py — do not edit by hand.\n"
        "// The conversions between the time and geometry values of DuckDB and those of MEOS.\n\n"
        "#pragma once\n\n"
        "#include <algorithm>\n"
        '#include "generated/meos_declarations.hpp"\n'
        '#include "generated/meos_types.hpp"\n'
        '#include "duckdb/common/allocator.hpp"\n'
        '#include "duckdb/common/string_util.hpp"\n'
        '#include "duckdb/common/types/date.hpp"\n'
        '#include "duckdb/common/types/geometry_crs.hpp"\n'
        '#include "duckdb/common/types/timestamp.hpp"\n'
        '#include "duckdb/common/vector.hpp"\n'
        '#include "duckdb/execution/expression_executor_state.hpp"\n'
        '#include "duckdb/storage/arena_allocator.hpp"\n'
        '#include "duckdb_version_compat.hpp"\n\n'
        "namespace duckdb {\n\n" + CONVERT_TEMPLATE + "\n} // namespace duckdb\n")

def gen_marshallers(out_path):
    """Write src/include/generated/meos_marshallers.hpp: #image_marshallers, which every generated
    unit includes, as does a hand-written engine module reading a stored value (the index scans)."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # BINDING-HEADER-PARSE-OK: writes a generated header; reads nothing
    open(out_path, "w").write(MDB_LICENSE +
        "// GENERATED by tools/codegen_duck_udfs.py — do not edit by hand.\n"
        "// The DuckDB value of every C type the binding carries, as the memory image the catalog's\n"
        "// sqlTypes state.\n\n"
        "#pragma once\n\n"
        "#include <cstdlib>\n#include <cstring>\n#include <string>\n"
        '#include "duckdb/common/exception.hpp"\n'
        '#include "duckdb/common/types/vector.hpp"\n'
        '#include "generated/meos_declarations.hpp"\n\n'
        "namespace duckdb {\n\n" + image_marshallers() + "\n} // namespace duckdb\n")

def image_marshallers():
    """The marshallers of every C type HOST names, each carrying a value as the memory image the
    catalog states: <stem>ToBlob writes the block (its size #image_size) and frees it with
    meos_free, the release the catalog states for a value MEOS returns, <stem>ToBlobN maps a
    NULL result to SQL NULL, and BlobTo<stem> copies the stored bytes into a block of its own,
    which MEOS reads aligned, refusing a stored value of another size where the size is fixed."""
    out = []
    for c, (_, stem) in HOST.items():
        im = IMAGE[c]
        fixed = im.get("sizeBytes")
        size = f"{fixed} bytes" if fixed else im["size"]
        out.append(f"// {c}: its memory image ({im['copy']} / {size}), as the catalog's sqlTypes state it.\n")
        if fixed:
            out.append(f'static_assert(sizeof({c}) == {fixed}, "the catalog lays a {c} in {fixed} bytes");\n')
        out.append(
            f"inline string_t {stem}ToBlob(Vector &result, {c} *v) {{\n"
            f"    string_t out = StringVector::AddStringOrBlob(result, (const char *)v, {image_size(c, 'v')});\n"
            f"    {RELEASE}(v);\n    return out;\n}}\n"
            f"inline string_t {stem}ToBlobN(Vector &result, {c} *v, ValidityMask &mask, idx_t idx) {{\n"
            f"    if (!v) {{ mask.SetInvalid(idx); return string_t(); }}\n    return {stem}ToBlob(result, v);\n}}\n"
            f"inline {c} *BlobTo{stem}(string_t blob) {{\n")
        if fixed:
            out.append(
                f"    if (blob.GetSize() != sizeof({c})) {{\n"
                f"        throw InvalidInputException(\"A {c} value is {fixed} bytes, and this one holds \" +\n"
                f"            std::to_string(blob.GetSize()));\n    }}\n")
        out.append(
            "    size_t sz = blob.GetSize();\n"
            "    uint8_t *copy = (uint8_t *)malloc(sz);\n"
            "    memcpy(copy, blob.GetData(), sz);\n"
            f"    return reinterpret_cast<{c} *>(copy);\n}}\n")
    return "".join(out)
# The temporal-family pointer returns that marshal as one DuckDB temporal handle. A MEOS
# accessor/cast can return a concrete subtype pointer (TInstant */TSequence */TSequenceSet *
# — e.g. startInstant, tintSeqSet) but the wire representation and the SQL result type are the
# base temporal type of the input (the subtype is erased in SQL), so they emit exactly like a
# `Temporal *` return; the C++ subtype pointer is upcast to `Temporal *` before marshalling.
TEMPORAL_PTR_RET = {k for k, v in PTR_RET.items() if v[0] == "MD_TEMPORAL"}
# Base-value pointer returns: a family's BASE value (Cbuffer today; Npoint/Pose/... follow),
# neither a temporal handle nor a container. A Temporal<T> Accessor such as startValue/endValue
# returns the base value via the per-type MEOS symbol (tcbuffer_start_value -> Cbuffer *) and is
# marshalled by the base-value blob marshaller ({Base}ToBlobN). Derived from PTR_RET so adding a
# base value there (with its type + {Base}ToBlobN marshaller) auto-enables its accessors.
_CONTAINER_PTR_RET = {"Set", "Span", "SpanSet", "STBox", "TBox"}
BASEVAL_PTR_RET = set(PTR_RET) - TEMPORAL_PTR_RET - _CONTAINER_PTR_RET
# Base-value pointer ARGS: the mirror of BASEVAL_PTR_RET on the input side — a family's BASE
# value passed by pointer (Cbuffer today; Pose/Npoint/... when their PTR_IN entry + DuckDB type
# land), as opposed to the temporal handles and the collection/box pointers (owned by other
# shapes). This is the 2nd operand of the uniform (Temporal<T>, T) -> Temporal<T> range-point
# restriction (atValue/minusValue) for the pointer-valued base families; marshalled via PTR_IN
# and freed after the MEOS call.
_CONTAINER_PTR_IN = {"Temporal", "TInstant", "TSequence", "TSequenceSet",
                     "Set", "Span", "SpanSet", "STBox", "TBox"}
BASEVAL_PTR_IN = set(PTR_IN) - _CONTAINER_PTR_IN
# Scalar (by-value) args/returns -> (DuckDB LogicalType, C++ scalar type)
SCALAR = {
    "int32_t":      ("LogicalType::INTEGER",  "int32_t"),
    # uint32 (the PG hash width) registers as the unsigned UINTEGER — see the
    # SCALAR_RET_CPP note below. The uint64 cell ids keep the CELL_UINT path.
    "uint32_t":     ("LogicalType::UINTEGER", "uint32_t"),
    # NB: uint64_t is deliberately NOT a generic SCALAR arg/return. A bare uint64 in
    # ARG position is a Tcell<T> cell-id base value (h3index/quadbin) already typed by
    # the CELL_BASEVAL comparison shape; adding it here makes a SECOND shape emit those
    # comparisons -> a duplicate Gen_ body (compile error: redefinition). The only
    # uint64 surface is *_hash_extended's (Temporal, seed) -> uint64, handled by
    # shape_binary via SCALAR_ARG / SCALAR_RET_CPP (UBIGINT); supported() lets the
    # SCALAR_ARG seed through even though arg_type has no generic uint64 mapping.
    "int64_t":      ("LogicalType::BIGINT",   "int64_t"),
    # float4 is the C float, DuckDB's FLOAT
    "float":        ("LogicalType::FLOAT",    "float"),
    "double":       ("LogicalType::DOUBLE",   "double"),
    "bool":         ("LogicalType::BOOLEAN",  "bool"),
    "TimestampTz":  ("LogicalType::TIMESTAMP_TZ", "timestamp_tz_t"),
    "DateADT":      ("LogicalType::DATE",     "date_t"),
}
# The SCALAR SQL return types, keyed by the name the catalog reads out of the CREATE FUNCTION
# `RETURNS` clause. A registration answers the type MobilityDB DECLARES, not the type the C kernel
# happens to return: one SQL name is commonly served by several typed kernels whose C returns differ
# while every declaration agrees, so keying on C splits one declared type into several registered
# ones — nad_tint_tint / nad_tbigint_tbigint / nad_tfloat_tfloat return int / int64 / double against
# `nearestApproachDistance(...) RETURNS float` for all three.
# The spellings are the ones the catalog actually carries, counted over it rather than assumed: a
# type is written several ways in the SQL sources (float 115, float8 11, double precision 6;
# integer 98, int 2), and a map missing one silently leaves those functions on the C type.
# Deliberately NOT SQL_BASE_TO_DUCK: that map carries the container types, which these two scalar
# paths must never register. `cstring` / `internal` / `record` are I/O and plumbing shapes with no
# scalar rendering and are excluded for the same reason.
# The C returns whose DuckDB rendering OUTRANKS the SQL declaration, because PostgreSQL has no
# unsigned SQL type to declare and says `integer`/`bigint` for want of one (SCALAR_RET_CPP states
# the consequence: a signed registration is range-checked by DuckDB and flips the sign of a hash
# at or above 2**31). Derived from the C type, not from a name.
UNSIGNED_C_RET = {"uint32_t", "uint64_t"}
# The declared scalar types whose conversion from a C return is a PLAIN CAST, and the executor C++
# type each one needs. The declaration outranks the C type only here: a declared text / date /
# timestamp needs a marshaller (TakeText, FromMeosDate, TakeTimestamp), which the per-C-type
# branches already answer, and a cast would discard.
NUMERIC_DUCK_CPP = {"LogicalType::INTEGER": "int32_t", "LogicalType::BIGINT": "int64_t",
                    "LogicalType::DOUBLE": "double", "LogicalType::BOOLEAN": "bool"}
NUMERIC_C_RET = {"int32_t", "int64_t", "double", "bool"}
SQL_SCALAR_RET = {"integer": "LogicalType::INTEGER", "int": "LogicalType::INTEGER",
                  "bigint": "LogicalType::BIGINT",
                  "float": "LogicalType::DOUBLE", "float8": "LogicalType::DOUBLE",
                  "double precision": "LogicalType::DOUBLE",
                  "boolean": "LogicalType::BOOLEAN", "text": "LogicalType::VARCHAR",
                  "date": "LogicalType::DATE", "timestamptz": "LogicalType::TIMESTAMP_TZ"}
OUTPRIM = {"int32_t *": "LogicalType::INTEGER", "int64_t *": "LogicalType::BIGINT",
           "uint64_t *": "LogicalType::UBIGINT",
           "double *": "LogicalType::DOUBLE", "bool *": "LogicalType::BOOLEAN",
           "TimestampTz *": "LogicalType::TIMESTAMP_TZ", "DateADT *": "LogicalType::DATE",
           "text **": "LogicalType::VARCHAR"}
# Out-param C pointer -> (by-value local the folded MEOS call writes into, DuckDB executor cpp).
# A uint64 cell id is written as the uint64_t its UBIGINT-backed cell type holds.
OUTPARAM_LOCAL = {"int32_t *": ("int", "int32_t"), "int64_t *": ("int64_t", "int64_t"),
                  "uint64_t *": ("uint64_t", "uint64_t"), "double *": ("double", "double"),
                  "bool *": ("bool", "bool"), "TimestampTz *": ("TimestampTz", "timestamp_tz_t"),
                  "DateADT *": ("DateADT", "date_t"), "text **": ("text *", "string_t")}
# Out-param C pointer -> the conversion its local needs on return, where a cast would not do: a
# MEOS timestamp counts from 2000, a DuckDB one from 1970 (TakeTimestamp, as #scalar_ret4 returns
# a by-value TimestampTz), and an owned text is copied into the result vector and freed
# (TakeText, as #scalar_ret4 returns a text *). A MEOS date counts from 2000 too (FromMeosDate, as
# #scalar_ret4 returns a by-value DateADT). The others are returned by the cast.
OUTPARAM_TAKE = {"TimestampTz *": "TakeTimestamp(%s)", "DateADT *": "FromMeosDate((int32_t) %s)",
                 "text **": "TakeText(result, %s)"}

# `base()` answers the sentinel for a DOUBLE pointer, so an out-param written `T **out` — the
# shape MEOS uses to hand back an owned value beside a bool "was there one" — never resolves
# through it. Strip the out-star and read the pointed-to type.
def outptr_base(canon):
    """The PTR_RET base a `T **` out-param hands back, else None."""
    n = norm(canon)
    if not n.endswith("**"):
        return None
    b = base(n[:-1].strip())
    return b if b in PTR_RET else None

def classify(f):
    """Mirror of the Spark generator: split params into (in_params, out_canon|None).
    Drops a trailing size_t* buffer-length out-param; on bool/void return with a
    single trailing writable pointer, that pointer is the out-param."""
    params = list(f["params"])
    if params and "const" not in params[-1]["canonical"] and norm(params[-1]["canonical"]) == "size_t *":
        params = params[:-1]
    rt = norm(f["returnType"]["canonical"])
    if rt in ("bool", "void") and params:
        lastc = params[-1]["canonical"]; lastn = norm(lastc)
        writable = "const" not in lastc and lastn.endswith("*")
        others = [p for p in params[:-1] if "const" not in p["canonical"]
                  and norm(p["canonical"]).endswith("*")
                  and (norm(p["canonical"]) in OUTPRIM or base(p["canonical"]) in PTR_RET
                       or outptr_base(p["canonical"]))]
        if writable and not others and (lastn in OUTPRIM or base(lastc) in PTR_RET
                                        or outptr_base(lastc)):
            return params[:-1], lastc
        # an owned geometry handed back (tgeo_value_n's GSERIALIZED **result), in a retired
        # group, where no hand registration of the same signature remains
        if writable and not others and lastn == "GSERIALIZED **" and retired(f):
            return params[:-1], lastc
    return params, None

def arg_type(canon, fname=None):
    """(duck_type, marshal_expr_or_None) for an input param, else None if unmappable.

    `fname` is what resolves a by-value cell id, which the type alone cannot: `uint64_t`
    is the h3index and quadbin cell id, `unsigned long` the s2cell one, and both spellings
    are equally an ordinary hash seed. Only the owning function says which, so the ARGUMENT
    side reads the scope exactly as `ret_type` already reads it for a bare cell-id RETURN.
    A caller that passes no name leaves the cell id unmappable, so no other shape's view of
    a uint64 changes.
    """
    nc = norm(canon); b = base(canon)
    if b in CELL_UINT and "*" not in nc and fname:
        sc = reg_scope(fname)
        if sc and sc[0] == "types" and len(sc[1]) == 1 and sc[1][0] in CELL_BASEVAL:
            return (CELL_BASEVAL[sc[1][0]], None)
    if b in PTR_IN and nc.endswith("*"):
        return PTR_IN[b]
    if b in SCALAR and "*" not in nc:
        dt, _ = SCALAR[b]
        return (dt, None)               # by-value scalar
    if b == "char" and nc.count("*") == 1:
        return ("LogicalType::VARCHAR", None)
    if b == "text" and nc.endswith("*"):
        return ("LogicalType::VARCHAR", None)
    if b == "nullHandleType" and "*" not in nc:
        return ("LogicalType::VARCHAR", None)
    if b == "Interval" and nc.count("*") == 1:   # a duration: by-value INTERVAL (#shape_arg)
        return ("LogicalType::INTERVAL", None)
    return None

def outprim_ret3(f, out_canon):
    """(registration LogicalType, out-param local C type, executor RET) for a scalar out-param —
    the out-param counterpart of scalar_ret4, and ONE decision for the same reason: ret_type and
    emit_body_outparam must not disagree about the type, or DuckDB meets the wrong vector.

    The declared SQL type outranks the C pointer under the same two conditions as scalar_ret4 (a
    plain numeric cast, and not an unsigned C quantity PostgreSQL can only declare signed)."""
    n = norm(out_canon)
    cloc, cpp = OUTPARAM_LOCAL[n]
    # a Tcell<T> cell id handed back (valueAtTimestamp(tquadbin, timestamptz)) is its cell type,
    # UBIGINT-backed, as the binary out-param fold types valueN (#shape_binary)
    sc = reg_scope(f["name"])
    if base(out_canon) in CELL_UINT and sc and sc[0] == "types" and sc[1] and len(sc[1]) == 1 \
            and sc[1][0] in CELL_BASEVAL:
        return (CELL_BASEVAL[sc[1][0]], cloc, cpp)
    sr = SQL_SCALAR_RET.get(f.get("sqlReturnType"))
    if sr and sr in NUMERIC_DUCK_CPP and base(out_canon) not in UNSIGNED_C_RET \
            and cpp in NUMERIC_DUCK_CPP.values():
        return (sr, cloc, NUMERIC_DUCK_CPP[sr])
    return (OUTPRIM[n], cloc, cpp)

def ret_type(f, out_canon):
    """(duck_ret_type, kind) where kind in {ptr,scalar,outprim,outptr}. None if unmappable."""
    if out_canon is not None:
        n = norm(out_canon)
        if n in OUTPRIM:           return (outprim_ret3(f, out_canon)[0], "outprim")
        if base(out_canon) in PTR_RET:  return (PTR_RET[base(out_canon)][0], "outptr")
        ob = outptr_base(out_canon)
        if ob:                          return (PTR_RET[ob][0], "outptr")
        # an owned geometry handed back, which #classify reads as an out-param in a retired group
        if n == "GSERIALIZED **":       return ("MobilityDuckGeometryType()", "outgeo")
        return None
    rc = f["returnType"]["canonical"]; nc = norm(rc); b = base(rc)
    if b in PTR_RET and nc.endswith("*"):  return (PTR_RET[b][0], "ptr")
    if b in CELL_UINT and "*" not in nc:   # a bare uint64 RETURN: either a Tcell<T> cell id or a hash
        sc = reg_scope(f["name"])          # (checked here, not via SCALAR, so uint64 is NOT a generic
        if sc and sc[0] == "types" and len(sc[1]) == 1 and sc[1][0] in CELL_BASEVAL:  # scalar ARG — that
            return (CELL_BASEVAL[sc[1][0]], "scalar")   # would shadow the cell comparisons). A single
        return ("LogicalType::UBIGINT", "scalar")       # cell type -> its cell DuckDB type; any other
                                                         # uint64 (*_hash_extended) -> native UBIGINT.
    if b in SCALAR and "*" not in nc:      return (SCALAR[b][0], "scalar")
    if b == "GSERIALIZED" and nc.endswith("*"):  # owned geometry -> DuckDB GEOMETRY (geo marshaller)
        return ("MobilityDuckGeometryType()", "geo")
    if b == "Interval" and nc.endswith("*"):  # owned ptr -> by-value interval_t (TakeInterval)
        return ("LogicalType::INTERVAL", "scalar")
    if b == "text" and nc.endswith("*"):       # owned text* varlena -> VARCHAR (TakeText)
        return ("LogicalType::VARCHAR", "scalar")
    if b == "char" and nc.endswith("*"):       # owned C-string -> VARCHAR (TakeCString)
        return ("LogicalType::VARCHAR", "scalar")
    return None

# The temporal type families the BINDING registers as DuckDB types (SoT = the binding's
# RegisterType calls in src/). A generated UDF is in scope only when EVERY type family its
# name references is registered; a name that references an as-yet-unregistered family
# (e.g. tcbuffer_to_tfloat, tbigint_to_th3index, tgeompoint_to_tnpoint, ttext_to_tjsonb)
# would register under the wrong DuckDB type / be uncallable, and would drag an unused MEOS
# module — so it is OUT OF SCOPE until that family's fast-follow wave registers the type,
# at which point moving the token into REGISTERED_FAMILIES re-includes it automatically.
# CODEGEN-REGULAR-EXCEPTION: registered-type-scope CLASSIFICATION — a positive allowlist
# (= the binding's RegisterType set), reason-audited in main() as "unregistered-family";
# NOT a skip-to-pass family filter. When a family is registered, add its token here.
REGISTERED_FAMILIES = {
    "temporal", "tnumber", "tint", "tbigint", "tfloat", "tbool", "ttext",
    "tgeompoint", "tgeogpoint", "tgeometry", "tgeography", "tgeo", "tspatial", "tquadbin",
    "tcbuffer", "cbuffer", "th3index", "h3index",
    "tjsonb", "jsonb",
    "tpcpoint", "pcpoint", "tpcpatch", "pcpatch",
    "tnpoint", "npoint", "nsegment",
    "tpose", "pose", "trgeometry", "trgeo", "tposechain", "posechain",
    "ts2cell", "s2cell",
}
# Every temporal family token the catalog function names use; those NOT in REGISTERED_FAMILIES
# are the fast-follow families whose DuckDB type the binding does not register yet.
KNOWN_FAMILIES = REGISTERED_FAMILIES | {
    "th3index", "tnpoint", "tpose", "trgeometry", "trgeo", "tpcpoint", "tpcpatch",
    "tjsonb", "npoint", "nsegment", "pose", "pcpoint", "pcpatch", "jsonb", "h3index",
    # A token missing here makes the gate blind, not strict: it can only reject a
    # name whose family token it knows, so an unlisted family rides in on a name
    # whose OTHER token happens to be unregistered, and emits the moment that one
    # registers. tposechain_to_tpose was rejected only for naming the then-
    # unregistered tpose, and reached the compiler once tpose registered.
}
def unregistered_family_ref(name):
    """The first unregistered family token the name references, else None (in scope)."""
    bad = (set(name.split("_")) & KNOWN_FAMILIES) - REGISTERED_FAMILIES
    return sorted(bad)[0] if bad else None

# Param-name tokens that denote a SPECIFIC temporal family (vs the generic `temp`/`temp1`/
# `inst`/... used for same-type operands). Read straight from the catalog `params[].name`.
_PARAM_FAMILY_TOK = re.compile(
    r'^(tpoint|tfloat|tgeo|tnpoint|tcbuffer|tnumber|tint|tbigint|tbool|ttext'
    r'|tgeompoint|tgeogpoint|tgeometry|tgeography)')
def hetero_temporal_args(f):
    """True when a function's operands are ALL generic `Temporal *` in the C signature but
    the catalog param NAMES denote two or more DISTINCT temporal families (e.g.
    tcbuffer_make(tpoint, tfloat) -> tcbuffer). Such a function cannot be typed per-argument
    from the current catalog — the C args are polymorphic and there are no per-overload
    sqlSignatures — so the single-family specialization would register WRONG argument types.
    Excluded until the catalog carries per-arg SQL types (Track B); reachable meanwhile via
    the text-I/O cast the binding registers by hand."""
    tps = [p for p in (f.get("params") or [])
           if base(p.get("canonical", "")) == "Temporal" and norm(p.get("canonical", "")).endswith("*")]
    if len(tps) < 2:
        return False
    fams = set()
    for p in tps:
        m = _PARAM_FAMILY_TOK.match(p.get("name") or "")
        if m:
            fams.add(m.group(1))
    return len(fams) >= 2

def supported(f):
    """Reason string if NOT emittable (mirrors Spark's supported()), else None."""
    name = f["name"]
    # The catalog states the classification in `api`, derived from the @ingroup tag:
    # public where a group exists and is not an internal one, internal otherwise —
    # and a function stating NO group is internal. Reading the group's NAME instead
    # re-derives that rule and gets the no-group case backwards: the string test finds
    # nothing to match, so an internal function passes as public and a call to it is
    # emitted against a symbol only a private header declares (trgeometry_merge, which
    # broke the extension build). Read what the catalog decided.
    if f.get("api") != "public":
        return "internal"
    if not f.get("sqlfn"):
        return "no-sqlfn"            # not user-facing SQL surface
    # type I/O machinery (in/out/send/recv) — these are the VARCHAR/binary CASTS, registered
    # via RegisterCastFunctions, NOT standalone scalar UDFs. The real text fns are asText/interp.
    if type_support_name(f.get("sqlfn")):
        return "io-cast"
    # registered-type scope: a UDF touching a family whose DuckDB type is not registered yet
    # is out of scope until its fast-follow wave (see REGISTERED_FAMILIES above).
    u = unregistered_family_ref(name)
    if u is not None:
        return "unregistered-family:" + u
    # heterogeneous generic-Temporal operands the catalog can't type per-arg yet (Track B)
    if hetero_temporal_args(f):
        return "hetero-temporal-args"
    in_params, out = classify(f)
    if ret_type(f, out) is None:
        return "ret:" + spelt(f["returnType"]["canonical"])
    for p in in_params:
        # A by-value uint64 is either a cell id or a hash seed, and the two need opposite
        # answers. `arg_type` resolves the cell id from the function's own scope, which
        # leaves the *_hash_extended seed: it has no cell scope, so it stays unmappable
        # here even though shape_binary marshals it via SCALAR_ARG. Accept it for those
        # functions alone.
        # An enum MEOS reads from its name (interpType, through interptype_from_string) is a
        # text in a retired group, as #shape_arg marshals it
        if arg_type(p["canonical"], f["name"]) is None and not (
                base(p["canonical"]) in SCALAR_ARG and "*" not in norm(p["canonical"])
                and name.endswith("_hash_extended")) and not (
                retired(f) and base(p["canonical"]) in ENUM_READER
                and "*" not in norm(p["canonical"])):
            return "arg:" + spelt(p["canonical"])
    return None

def family(f):
    """Type-family bucket for file organization (compile-flag gating). Mirrors the
    by-family convention; uses the @ingroup group if present, else the source file."""
    g = f.get("group") or ""
    if g.startswith("meos_"): return g[len("meos_"):]
    return (f.get("file") or "meos").replace(".h", "")

# ---------------- Full executor-body emit (COMPILABLE POC subset) ----------------
# Subset guaranteed to compile against the hand binding's helpers:
#   - exactly ONE input param,
#   - arg is a generic `const Temporal *`  (marshalled via BlobToTemporal),
#   - return is Temporal* (TemporalToBlob) or a by-value scalar (int/int64/double/bool).
# Registered for EVERY temporal DuckDB type via TemporalTypes::AllTypes() — the same
# polymorphism the hand binding uses. (Spans/sets/boxes/binary/out-params = next increment.)
SCALAR_RET_CPP = {"int32_t": ("int32_t", "LogicalType::INTEGER"),
                  "int64_t": ("int64_t", "LogicalType::BIGINT"),
                  # The MEOS *_hash functions return uint32 (PG hash width) and
                  # must register as UINTEGER, not a signed INTEGER that flips
                  # the sign of hashes >= 2**31 (DuckDB RANGE-CHECKS the cast, it
                  # does NOT bit-reinterpret the way PG/C does; PG only *declares*
                  # integer because it lacks unsigned SQL types). The uint64
                  # *_hash_extended value returns UBIGINT analogously (native
                  # unsigned, holds the full uint64 hash; the seed arg is UBIGINT
                  # too — see SCALAR_ARG). uint64 cell ids keep the CELL_UINT path.
                  "uint32_t": ("uint32_t", "LogicalType::UINTEGER"),
                  "uint64_t": ("uint64_t", "LogicalType::UBIGINT"),
                  "float": ("float", "LogicalType::FLOAT"),
                  "double": ("double", "LogicalType::DOUBLE"),
                  "bool": ("bool", "LogicalType::BOOLEAN")}
# By-value scalar returns the TEMPORAL detectors accept: the identity-marshalled ones
# (SCALAR_RET_CPP) plus the time types that need a conversion on return (TimestampTz via
# TakeTimestamp, DateADT via FromMeosDate — handled in scalar_emit3/scalar_ret_duck).
BYVAL_RET = set(SCALAR_RET_CPP) | {"TimestampTz", "DateADT"}

def is_pred_int(f):
    """ever_*/always_* return MEOS `int` but are semantically BOOLEAN (everEq answers
    'is it EVER equal?' = a single bool, vs teq = a pointwise tbool). The spatial
    ever/always relationships (catalog group `*_rel_ever`/`*_rel_always`: aDisjoint,
    eContains, eCovers, eIntersects, eTouches, eDwithin, ...) are the same shape — a
    scalar `int` 0/1 that is a SQL BOOLEAN — but their names are the bare a*/e* form, so
    key on the catalog group too (mirrors the increment-18 geo-comparison BOOLEAN rule).
    The `*Pairs` array variants return `int *` (a SETOF) and are excluded by the no-`*`
    guard."""
    rc = f["returnType"]["canonical"]
    if base(rc) != "int32_t" or "*" in norm(rc):
        return False
    return (re.match(r'(ever|always)_', f["name"]) is not None
            or re.search(r'_rel_(ever|always)$', f.get("group") or "") is not None)

def scalar_ret4(f):
    """(registration LogicalType, call-var C type, executor RET, return expr) for a by-value
    scalar return — ONE decision, so the type a registration DECLARES and the type its executor
    WRITES cannot disagree. DuckDB raises `Expected vector of type X, but found vector of type Y`
    when they do, so scalar_ret_duck and scalar_emit3 are both projections of this tuple.

    The catalog's declared SQL return type outranks the C one for a NUMERIC return, read first
    exactly as ret_temporal_type reads it for a temporal return: several typed kernels commonly
    serve one SQL name with differing C returns while every declaration agrees, and keying on C
    splits one declared type into several registered ones. The conversion is a plain cast, so the
    executor carries the declared type while the MEOS call keeps its own.

    TWO CASES KEEP THE C TYPE, each for a stated reason and neither by name:
    - an UNSIGNED C return (UNSIGNED_C_RET). PostgreSQL has no unsigned SQL type, so a uint32 hash
      is DECLARED `integer` there for want of one; registering that signed makes DuckDB range-check
      the cast and flip the sign of every hash at or above 2**31 (see SCALAR_RET_CPP). The
      declaration records PostgreSQL's limitation, the C type records the quantity.
    - a return needing a MARSHALLER rather than a cast (Interval / TimestampTz / DateADT / text /
      char). Those branches already answer the declared type, and their conversion is a helper call
      a numeric cast would discard."""
    if is_pred_int(f):
        return ("LogicalType::BOOLEAN", "int32_t", "bool", "(r != 0)")
    rb = base(f["returnType"]["canonical"])
    if rb == "Interval":
        return ("LogicalType::INTERVAL", "MeosInterval *", "interval_t", "TakeInterval(r)")
    if rb == "TimestampTz":
        return ("LogicalType::TIMESTAMP_TZ", "TimestampTz", "timestamp_tz_t", "TakeTimestamp(r)")
    if rb == "DateADT":
        return ("LogicalType::DATE", "DateADT", "date_t", "FromMeosDate((int32_t) r)")
    if rb == "text":
        return ("LogicalType::VARCHAR", "text *", "string_t", "TakeText(result, r)")
    if rb == "char":         # const char* = borrowed/static (no free); char* = owned (free)
        if "const" in (f["returnType"]["canonical"] or ""):
            return ("LogicalType::VARCHAR", "const char *", "string_t",
                    "StringVector::AddString(result, r)")
        return ("LogicalType::VARCHAR", "SizedString", "string_t", "TakeCString(result, r)")
    ct = SCALAR_RET_CPP[rb][0]
    sr = SQL_SCALAR_RET.get(f.get("sqlReturnType"))
    if sr and sr in NUMERIC_DUCK_CPP and rb not in UNSIGNED_C_RET and rb in NUMERIC_C_RET:
        cpp = NUMERIC_DUCK_CPP[sr]
        return (sr, ct, cpp, f"({cpp}) r")
    return (SCALAR_RET_CPP[rb][1], ct, ct, "r")

def scalar_ret_duck(f):
    """DuckDB registration return type for a by-value scalar return."""
    return scalar_ret4(f)[0]

def scalar_emit3(f):
    """(call_var_ctype, executor_RET, return_expr), paired with scalar_ret_duck by construction."""
    return scalar_ret4(f)[1:]

# The test on the by-value result `r` under which a MEOS function has no answer, by the encoding
# the catalog states for it (`shape.noAnswer`): a signed number answering -1 (the three-valued
# predicates, the measures and distances), a cell identifier answering 0, an SRID answering
# SRID_INVALID. A pointer result (`null`) and a bool writing its value through an out-parameter
# (`false`) are tested where those paths read the pointer and the flag.
def no_answer_test(f):
    """The test on `r` under which `f` has no answer to give, else None: the comparison and
    evaluated value the catalog states in shape.noAnswerTest."""
    test = (f.get("shape") or {}).get("noAnswerTest")
    return f"r {test['op']} {test['value']}" if test else None

def scalar_exec(f, rett, rexpr):
    """(executor method, extra lambda parameters, lambda return annotation, return statement) for
    a by-value scalar return. Where the catalog states the result can be absent, the executor is
    ExecuteWithNulls and the row is NULL on the guard, as #emit_geo_temporal states `r < 0` for
    its three-valued predicates; everywhere else the plain executor returns the value."""
    guard = no_answer_test(f)
    if guard is None:
        return ("Execute", "", "", f"return {rexpr};")
    return ("ExecuteWithNulls", ", ValidityMask &mask, idx_t idx", f" -> {rett}",
            f"if ({guard}) {{ mask.SetInvalid(idx); return {rett}(); }}\n"
            f"            return {rexpr};")

# By-value/owned-scalar return marshalling keyed by the MEOS return base type — used by the
# container (set/span) u_scalar branches so they handle time/Interval returns like the
# temporal detectors do. (call_var_ctype, executor_RET, return_expr).
def byval_ret3(e):
    if e == "Interval":     return ("MeosInterval *", "interval_t", "TakeInterval(r)")
    if e == "TimestampTz":  return ("TimestampTz", "timestamp_tz_t", "TakeTimestamp(r)")
    if e == "DateADT":      return ("DateADT", "date_t", "FromMeosDate((int32_t) r)")
    if e == "text":         return ("text *", "string_t", "TakeText(result, r)")
    if e == "char":         return ("SizedString", "string_t", "TakeCString(result, r)")
    return (SCALAR_RET_CPP[e][0], SCALAR_RET_CPP[e][0], "r")
def byval_ret_duck(e):
    return {"Interval": "LogicalType::INTERVAL", "TimestampTz": "LogicalType::TIMESTAMP_TZ",
            "DateADT": "LogicalType::DATE", "text": "LogicalType::VARCHAR"}.get(
                e, SCALAR_RET_CPP[e][1] if e in SCALAR_RET_CPP else None)

# C-name prefix -> the concrete DuckDB temporal type(s) a fn registers for.
# Core binding temporal types are TINT/TFLOAT/TBOOL/TTEXT (TBIGINT/geo = separate
# families, gated elsewhere). "all" = the generic AllTypes() loop.
CORE_TYPES = {
    "tint":   ["TemporalTypes::tint()"],
    "tbigint":["TemporalTypes::tbigint()"],
    "tfloat": ["TemporalTypes::tfloat()"],
    "tbool":  ["TemporalTypes::tbool()"],
    "ttext":  ["TemporalTypes::ttext()"],
}

def lattice_members(cls):
    """The temporal types of the class `cls` of the catalog's object model, as their catalog names
    in MeosType order: `objectModel.lattice[cls].temptypes`, which MEOS-API reads from the
    predicate the class names (`tnumber_type` for TNumber), as #catalog_collection_bases reads the
    collection types from the type relations."""
    name_of = {"T_" + t.upper(): t for t in CATALOG["temporalTypes"]}
    return [name_of[t] for t in CATALOG["objectModel"]["lattice"][cls]["temptypes"]]

# The temporal numbers are the members of the TNumber class
CORE_TYPES["tnumber"] = [CORE_TYPES[t][0] for t in lattice_members("TNumber")]
# Geo TEMPORAL types are Temporal* blobs (BlobToTemporal works). Accessor class names
# are inconsistent in the hand binding (verified live: TgeompointType/TgeogpointType/
# TGeometryTypes/TGeographyTypes) — used as-is; canonical type names from meos_catalog.c.
# Functions with GSERIALIZED*/Geo* args or returns auto-EXCLUDE (supported() rejects them),
# so only the Temporal-only geo shapes (tgeo×tgeo comparison) emit here.
GEO_TYPES = {
    "tgeompoint": "TgeompointType::tgeompoint()", "tgeogpoint": "TgeogpointType::tgeogpoint()",
    "tgeometry":  "TGeometryTypes::tgeometry()",  "tgeography": "TGeographyTypes::tgeography()",
}
GEO_ALLTYPES = list(GEO_TYPES.values())
# The concrete DuckDB accessors the generic temporal track can emit, keyed by the catalog
# SQL type name: the 5 core types (TemporalTypes::AllTypes()) plus the 4 geo types (the
# second emit loop). Ordered so the generated registrations come out canonically (core
# order, then geo). Accessor strings reuse GEO_TYPES / TO_TYPE verbatim.
SIG_TEMPORAL_ACC = {
    "tint":       "TemporalTypes::tint()",     "tbigint":    "TemporalTypes::tbigint()",
    "tbool":      "TemporalTypes::tbool()",     "tfloat":     "TemporalTypes::tfloat()",
    "ttext":      "TemporalTypes::ttext()",
    "tgeompoint": "TgeompointType::tgeompoint()", "tgeogpoint": "TgeogpointType::tgeogpoint()",
    "tgeometry":  "TGeometryTypes::tgeometry()",  "tgeography": "TGeographyTypes::tgeography()",
    "tcbuffer":   "CbufferTypes::tcbuffer()",      "th3index":   "H3indexTypes::th3index()",
    "tquadbin":   "QuadbinTypes::tquadbin()",      "ts2cell":    "S2cellTypes::ts2cell()",
    "tjsonb":     "TJsonbTypes::tjsonb()",
    "tpcpoint":   "TPcpointTypes::tpcpoint()",     "tpcpatch":   "TPcpatchTypes::tpcpatch()",
    "tnpoint":    "NpointTypes::tnpoint()",      "tpose":      "PoseTypes::tpose()",
    "trgeometry": "TrgeometryTypes::trgeometry()",
    "tposechain": "PosechainTypes::tposechain()",
}

# The TSpatial<T> subtypes whose box is an STBox: the members of the TSpatial class of the
# catalog's object model that `temporalTypes` gives the `stbox` bounding box. The point clouds
# are spatial and carry a TPCBox, so the STBox surface looped over this list is not theirs. A
# family in this list inherits the abstract `tspatial_*` surface (SRID/setSRID/transform/asText/
# asEWKT/atStbox) and the generic Temporal<T> surface: it is looped alongside the geo types by the
# `tspatial_*` scope and the generic-temporal "all" writer, and a new spatial family MEOS adds
# reaches it from the catalog. Distinct from GEO_ALLTYPES, which stays geo-only for the `tgeo`
# supertype (geometry+geography) and the geometry-argument spatial relationships.
SPATIAL_ALLTYPES = [SIG_TEMPORAL_ACC[t] for t in lattice_members("TSpatial")
                    if CATALOG["temporalTypes"][t]["bbox"] == "stbox"]

# The catalog entry for a function name, so a NAME-keyed scope rule can still consult the
# catalog's own `sqlSignatures` -- populated in main() from the same catalog the surface is
# generated against. reg_scope() takes a name (it is called from a dozen shape functions that
# hold only the name), and threading the whole function dict through all of them would churn
# every call site to reach one branch, so the lookup lives here instead.
FN_BY_NAME = {}

def reg_scope(name):
    """('all', None) generic | ('types', [accessors]) specific | None = not core family.
    Resolves the temporal type from the MobilityDB naming convention: a PREFIX
    (temporal_*/tint_*/...) OR a same-type SUFFIX (e.g. tand_tbool_tbool,
    distance_tfloat_tfloat, ever_eq_temporal_temporal). Mixed-type suffixes are
    skipped (ambiguous)."""
    # Bounding-box TOPOLOGICAL ops (same/contains/contained/overlaps/adjacent) have
    # TYPE-DEPENDENT bbox semantics, so MobilityDB backs each bbox shape with a distinct
    # MEOS function: the generic *_temporal_temporal compares ONLY the time bbox, *_tnumber_
    # tnumber the value+time (tbox), *_tspatial_tspatial the space+time (stbox). The generic
    # C signature is `(Temporal *, Temporal *)`, so the plain name-token heuristic below would
    # scope *_temporal_temporal to ("all") temporal types — registering the TIME-ONLY op for
    # number and spatial types too. Since DuckDB overload resolution is last-registration-wins
    # among the alias-BLOB overloads, that generic then SHADOWS the correct value-/space-aware
    # backing (proven: ~=/same_bbox/@>/… on tgeompoint × tgeompoint silently compared only time).
    # Scope each explicitly to the types whose bbox it actually models:
    #   • *_temporal_temporal  -> tbool, ttext            (bbox = tstzspan, purely temporal)
    #   • *_tnumber_tnumber     -> tint, tfloat, tbigint   (bbox = tbox; all three are tnumber_type
    #                                                        per meos_catalog.c:1234, tbigint incl.)
    #   • *_tspatial_tspatial   -> the 4 geo types         (handled by the tspatial/tgeo rules below)
    _bbox_topo = re.match(r'^(?:same|contains|contained|overlaps|adjacent)_(\w+)$', name)
    if _bbox_topo:
        base = _bbox_topo.group(1)
        if base == "temporal_temporal":
            return ("types", CORE_TYPES["tbool"] + CORE_TYPES["ttext"])
        if base == "tnumber_tnumber":
            return ("types", CORE_TYPES["tnumber"])
    # A subtype accessor (tinstant_timestamptz behind getTimestamp) is generic over the temporal
    # types as a temporal_* one is; the catalog's sqlSignatures then narrow it to the declared set
    # (#sig_declared_accs), and MEOS checks the subtype itself.
    if name.startswith(("temporal_", "tinstant_", "tsequence_", "tsequenceset_")):
        return ("all", None)
    # A `<src>_to_<dst>` CONVERSION names its OPERAND with the PREFIX and its RESULT with the
    # suffix, so the `_<type>` token searches below must not read the target as the operand
    # family: `trgeometry_to_tpose` takes a trgeometry, and `_tpose(?=_|$)` matches its tail.
    # Resolve a conversion on its source alone; ret_temporal_type() already maps the target.
    if "_to_" in name:
        src = name.split("_to_")[0]
        if src in TO_TYPE:
            return ("types", [TO_TYPE[src]])
    # The temporal numbers are tint, tbigint and tfloat; which of them a tnumber_* function is
    # declared over is the catalog's to say, read as the tspatial_* prefix reads it below
    # (#sig_declared_accs), keeping the CORE_TYPES list where the catalog declares none of them.
    # A signature over another type is not this kernel's: tnumber_angular_difference carries the
    # tgeompoint signatures of the SQL name it shares with tpoint_angular_difference.
    if name.startswith("tnumber_"):
        numbers = CORE_TYPES["tint"] + CORE_TYPES["tbigint"] + CORE_TYPES["tfloat"]
        declared = [a for a in sig_declared_accs(FN_BY_NAME.get(name) or {}) or [] if a in numbers]
        return ("types", declared or CORE_TYPES["tnumber"])
    for pre, accs in CORE_TYPES.items():
        if name.startswith(pre + "_"):
            return ("types", accs)
    # geo temporal types: a specific <geotype>_* prefix, or the generic "tgeo" token
    # (ever_eq_tgeo_tgeo) -> all 4 geo types. geometry-coupled variants auto-exclude.
    for pre, acc in GEO_TYPES.items():
        if name.startswith(pre + "_"):
            return ("types", [acc])
    # the abstract point supertype tpoint_* covers both point subtypes (getX/azimuth/
    # speed/... live under this MEOS name); geometry-coupled variants auto-exclude.
    if name.startswith("tpoint_"):
        return ("types", [GEO_TYPES["tgeompoint"], GEO_TYPES["tgeogpoint"]])
    # the abstract spatial supertype tspatial_* covers the spatial temporal types with
    # type-preserving results (setSRID/transform/transformPipeline preserve the operand type;
    # asText/asEWKT return text); geometry-coupled variants auto-exclude. This is the
    # TSpatial<T> inherited surface.
    # ⛔ WHICH types it covers is the CATALOG's to say, not this list's. Being spatial makes a
    # family ELIGIBLE for the surface; it does not mean MobilityDB publishes every tspatial_*
    # kernel over it. The cell indexes are the proof: MobilityDB CREATE FUNCTIONs asText for
    # them over the GENERIC `Temporal_as_text` and declares asEWKT/SRID/setSRID/transform for
    # them nowhere, so a blanket registration binds them to a kernel whose own sqlSignatures
    # exclude them -- and tspatial_as_text/as_ewkt/transform then raise "Unknown output
    # function in WKT format for type: <cell>" from inside MEOS, on a call MobilityDB never
    # makes. Defer to the declared signature set, keeping the blanket only when the catalog
    # states nothing (sig_declared_accs answers None), which is its documented fallback.
    # ⛔ The catalog restriction applies to the `tspatial_` PREFIX only -- the NAMED inherited
    # functions. The `_tspatial_tspatial` SUFFIX names are the positional/topological
    # OPERATORS (front/back/left/right/over*), carried by @sqlop rather than @sqlfn, and their
    # sqlSignatures are sparse: reading a sparse list as authoritative deletes 132 working
    # operator registrations. An operator keeps the blanket.
    if name.startswith("tspatial_"):
        declared = sig_declared_accs(FN_BY_NAME.get(name) or {})
        return ("types", declared or SPATIAL_ALLTYPES)
    if re.search(r'_tspatial(?=_|$)', name):
        return ("types", SPATIAL_ALLTYPES)
    # the geo supertype tgeo covers ONLY geometry+geography (NOT cbuffer/other spatial types).
    # Both spellings, as for every other family here: a `tgeo_*` PREFIX (tgeo_stboxes,
    # tgeo_split_n_stboxes) and a `_tgeo` token anywhere (ever_eq_tgeo_tgeo).
    if name.startswith("tgeo_") or re.search(r'_tgeo(?=_|$)', name):
        return ("types", GEO_ALLTYPES)
    # the circular-buffer temporal family (its own gated spatial type, NOT one of the geo
    # types): a tcbuffer_* prefix, or a _tcbuffer token anywhere (ever_eq_tcbuffer_tcbuffer,
    # tdwithin_tcbuffer_tcbuffer, contains_tcbuffer_tcbuffer). GSERIALIZED/Datum-coupled
    # variants auto-exclude on their unmarshallable arg.
    if name.startswith("tcbuffer_") or re.search(r'_tcbuffer(?=_|$)', name):
        return ("types", ["CbufferTypes::tcbuffer()"])
    # the H3 temporal cell index (its own gated spatial type): a th3index_* prefix, or a
    # _th3index token anywhere (ever_eq_h3index_th3index, teq_th3index_th3index). The static
    # h3index/h3indexset-coupled variants auto-exclude on their unmarshallable arg/return.
    if name.startswith("th3index_") or re.search(r'_th3index(?=_|$)', name):
        return ("types", ["H3indexTypes::th3index()"])
    # the CARTO QUADBIN temporal cell index (its own gated spatial type, sibling of th3index):
    # a tquadbin_* prefix, or a _tquadbin token anywhere. The static quadbin/quadbinset-coupled
    # variants auto-exclude on their unmarshallable arg/return.
    if name.startswith("tquadbin_") or re.search(r'_tquadbin(?=_|$)', name):
        return ("types", ["QuadbinTypes::tquadbin()"])
    # the Google S2 temporal cell index (its own gated spatial type, sibling of
    # tquadbin and th3index): a ts2cell_* prefix, or a _ts2cell token anywhere. The
    # static s2cell/s2cellset-coupled variants auto-exclude on their unmarshallable
    # arg/return.
    if name.startswith("ts2cell_") or re.search(r'_ts2cell(?=_|$)', name):
        return ("types", ["S2cellTypes::ts2cell()"])
    # the DGGS cell-index operations MobilityDB backs with ONE shared kernel over the cell
    # indexes (tcellindex_get_resolution/cell_area/cell_to_parent/cell_to_boundary/
    # cell_to_point/is_valid_cell). The kernel carries no family token of its own, and which
    # families it serves is NOT uniform: a family that answers a slot from its own kernel is
    # absent from this one (cellToPoint is quadbin alone, h3 answering it geodetically from
    # th3index_to_tgeogpoint), and the returns differ per family (cellToBoundary is tgeometry
    # for quadbin and tgeography for h3). No name heuristic expresses that, so defer to the
    # catalog: "all" hands the function to sig_declared_accs, which registers exactly the
    # overloads MobilityDB CREATE FUNCTIONs.
    if name.startswith("tcellindex_") or re.search(r'_tcellindex(?=_|$)', name):
        return ("all", None)
    # the temporal JSONB family (its own gated non-spatial type): a tjsonb_* prefix, or a
    # _tjsonb token anywhere. The base-jsonb-value-coupled variants (startValue/atValue with a
    # Jsonb arg/return) auto-exclude on their unmarshallable Jsonb arg/return until the base
    # value type + marshaller land; the temporal-only surface (comparisons, restrictions by
    # temporal, transforms) emits here.
    if name.startswith("tjsonb_") or re.search(r'_tjsonb(?=_|$)', name):
        return ("types", ["TJsonbTypes::tjsonb()"])
    # the temporal pointcloud families (their own gated types): a tpcpoint_*/tpcpatch_*
    # prefix, or a _tpcpoint/_tpcpatch token anywhere. The base pcpoint/pcpatch-value-coupled
    # accessors marshal via the Pcpoint/Pcpatch varlena marshaller; geometry-coupled variants
    # auto-exclude on their unmarshallable arg/return.
    if name.startswith("tpcpoint_") or re.search(r'_tpcpoint(?=_|$)', name):
        return ("types", ["TPcpointTypes::tpcpoint()"])
    if name.startswith("tpcpatch_") or re.search(r'_tpcpatch(?=_|$)', name):
        return ("types", ["TPcpatchTypes::tpcpatch()"])
    # the temporal rigid-body pose family (its own gated spatial type): a tpose_* prefix, or a
    # _tpose token anywhere (ever_eq_tpose_tpose, teq_tpose_tpose). The base pose value marshals
    # via the Pose varlena marshaller; geometry- and geopose-coupled variants auto-exclude on
    # their unmarshallable arg/return.
    if name.startswith("tpose_") or re.search(r'_tpose(?=_|$)', name):
        return ("types", ["PoseTypes::tpose()"])
    # the temporal rigid geometry (its own gated spatial type, base value `pose`): a
    # trgeometry_*/trgeo_* prefix, or a _trgeometry/_trgeo token anywhere. rgeo has ONE leaf, so
    # `trgeo` is the file/helper abbreviation of the same family, not a superclass over others.
    # GSERIALIZED-coupled variants auto-exclude on their unmarshallable arg/return.
    if (name.startswith("trgeometry_") or name.startswith("trgeo_")
            or re.search(r'_trgeometry(?=_|$)', name) or re.search(r'_trgeo(?=_|$)', name)):
        return ("types", ["TrgeometryTypes::trgeometry()"])
    # the temporal pose chain (its own gated spatial type, base value `posechain`): a
    # tposechain_* prefix, or a _tposechain token anywhere. Its value is a fixed-size varlena,
    # so unlike trgeometry it rides the generic Temporal<T> surface rather than owning one.
    if name.startswith("tposechain_") or re.search(r'_tposechain(?=_|$)', name):
        return ("types", ["PosechainTypes::tposechain()"])
    # the temporal network point (base value `npoint`), read as #tposechain_ reads its family
    if name.startswith("tnpoint_") or re.search(r'_tnpoint(?=_|$)', name):
        return ("types", ["NpointTypes::tnpoint()"])
    # temporal-type token ANYWHERE in the name (always_eq_tint_int, ever_lt_tfloat_tfloat,
    # tdistance_tfloat_tfloat, teq_temporal_temporal). Skip if >1 DISTINCT temporal type
    # appears (mixed/ambiguous) — geo tokens (tgeompoint/tgeo/th3index/tnpoint) aren't in
    # the set, so geo/extended fns correctly fall through to None (their own gated family).
    toks = re.findall(r'_(temporal|tnumber|tint|tbigint|tfloat|tbool|ttext)(?=_|$)', name)
    if toks:
        if len(set(toks)) > 1:
            return None
        t1 = toks[0]
        if t1 == "temporal":
            return ("all", None)
        return ("types", CORE_TYPES[t1])
    # A retired group's function no name rule scopes (bearing_tpoint_point names its point
    # operands, not a family) takes the temporal types its signatures declare, as the
    # restriction groups take theirs (#sig_declared_accs)
    f = FN_BY_NAME.get(name)
    if f is not None and retired(f):
        accs = sig_declared_accs(f)
        if accs:
            return ("types", accs)
    return None  # tbigint_*/tgeompoint_*/etc. belong to their own (gated) family file

# Output DuckDB type for a TEMPORAL-returning fn (the return-type-from-name lever):
# a `*_to_t<x>` conversion CHANGES type -> the target accessor; otherwise the fn
# PRESERVES its input type -> the arg's accessor (passed in).
TO_TYPE = {"tint": "TemporalTypes::tint()", "tbigint": "TemporalTypes::tbigint()",
           "tfloat": "TemporalTypes::tfloat()",
           "tbool": "TemporalTypes::tbool()", "ttext": "TemporalTypes::ttext()",
           "tgeometry": "TGeometryTypes::tgeometry()", "tgeography": "TGeographyTypes::tgeography()",
           "tgeompoint": "TgeompointType::tgeompoint()", "tgeogpoint": "TgeogpointType::tgeogpoint()",
           "tcbuffer": "CbufferTypes::tcbuffer()", "th3index": "H3indexTypes::th3index()",
           "tquadbin": "QuadbinTypes::tquadbin()", "ts2cell": "S2cellTypes::ts2cell()",
           "tjsonb": "TJsonbTypes::tjsonb()",
           "tpcpoint": "TPcpointTypes::tpcpoint()", "tpcpatch": "TPcpatchTypes::tpcpatch()",
           "tnpoint": "NpointTypes::tnpoint()", "tpose": "PoseTypes::tpose()",
           "trgeometry": "TrgeometryTypes::trgeometry()",
           "tposechain": "PosechainTypes::tposechain()"}
def ret_temporal_type(name, arg_acc, group="", sql_ret=None):
    # A single, unambiguous SQL return subtype from the catalog names the output
    # temporal type directly (the catalog is the SoT). The name heuristics below are
    # the fallback for functions the catalog leaves input-polymorphic (sqlReturnTypeAll),
    # where the return preserves the input type via arg_acc.
    if sql_ret and sql_ret in TO_TYPE:
        return TO_TYPE[sql_ret]
    # temporal comparison ops (teq/tne/tlt/tle/tgt/tge_*) return a tbool, NOT the input type
    if re.match(r't(eq|ne|lt|le|gt|ge)_', name):
        return "TemporalTypes::tbool()"
    # temporal spatial relationships (catalog group `*_rel_temp`: tContains/tDisjoint/
    # tIntersects/tTouches/tDwithin) answer a pointwise predicate over time -> a tbool, not
    # the operand geo type (mirrors the teq->tbool rule and the *_rel_ever scalar-BOOLEAN one).
    if re.search(r'_rel_temp$', group or ""):
        return "TemporalTypes::tbool()"
    # the temporal distance tDistance(a,b) is always a tfloat — whatever the operands
    # (tnumber or tgeo); the generic MEOS `Temporal *` return doesn't carry that, so the
    # name carries it (mirrors the teq->tbool rule above).
    if re.match(r'tdistance_', name):
        return "TemporalTypes::tfloat()"
    # `<x>_to_<y>` conversions CHANGE type to the target -> the `_to_` suffix names it
    # (geo targets tgeometry/tgeography/tgeompoint/tgeogpoint added alongside the base ones).
    m = re.search(r'_to_(tint|tbigint|tfloat|tbool|ttext|tgeometry|tgeography|tgeompoint|tgeogpoint|tcbuffer|tpose|trgeometry|tposechain)$', name)
    return TO_TYPE[m.group(1)] if m else arg_acc

def sig_declared_accs(f):
    """The exact temporal-operand types this GENERIC (`Temporal *`) function is CREATE
    FUNCTION'd for, read from the catalog's per-overload `sqlSignatures` (the SoT) — so the
    generic AllTypes()+geo blanket registration is replaced by the catalog-declared type set
    (minInstant/maxInstant land on the four ordered types, not all nine; tintInst on tint
    alone). The mechanical replacement for the name/return heuristics on generic functions.
    Returns the accessor list in canonical order, or None when the catalog carries no
    signature for the function (keep the generic loop as the fallback)."""
    sigs = f.get("sqlSignatures")
    if not sigs:
        return None
    have = {a for s in sigs for a in s["args"] if a in SIG_TEMPORAL_ACC}
    return [SIG_TEMPORAL_ACC[t] for t in SIG_TEMPORAL_ACC if t in have] or None

def sig_tt_pairs(f):
    """[(first accessor, second accessor, declared temporal return accessor or None, commuted,
    SQL name)] for each signature the catalog declares over two temporal operands, as
    #container_scalar_sigs reads them for a container pair. A pair of two types
    (tDistance(trgeometry, tgeompoint)) cannot be read off one scope type, and both C parameters
    are `Temporal *`, so the commuted pair (tDistance(tgeompoint, trgeometry)) states its order
    through sqlArgParams, the C parameters in SQL order, reversed against the kernel's own. The
    name is the one the signature declares: contains_tjsonb_tjsonb answers
    tjsonbContains(tjsonb, tjsonb) and, its operands swapped, tjsonbContained(tjsonb, tjsonb)."""
    ins, _out = classify(f)
    cnames = [p.get("name") for p in ins]
    out = []
    for s in f.get("sqlSignatures") or []:
        a = s.get("args") or []
        if len(a) != 2 or not all(x in SIG_TEMPORAL_ACC for x in a):
            continue
        rev = s.get("sqlArgParams") == cnames[::-1]
        out.append((SIG_TEMPORAL_ACC[a[0]], SIG_TEMPORAL_ACC[a[1]],
                    SIG_TEMPORAL_ACC.get(s.get("ret")), rev, s.get("sqlName") or f["sqlfn"]))
    return out

def sig_commuted_accs(f):
    """The temporal operand types of the signatures the catalog declares in the commuted order
    of a two-parameter kernel (nearestApproachDistance(stbox, trgeometry) over
    nad_trgeometry_stbox(temp, box)): their sqlArgParams reverse the C parameters, as
    #sig_tt_pairs reads them for a temporal pair."""
    ins, _out = classify(f)
    cnames = [p.get("name") for p in ins]
    if len(cnames) != 2:
        return []
    have = {s["args"][1] for s in f.get("sqlSignatures") or []
            if len(s.get("args") or []) == 2 and s.get("sqlArgParams") == cnames[::-1]
            and s["args"][1] in SIG_TEMPORAL_ACC}
    return [SIG_TEMPORAL_ACC[t] for t in SIG_TEMPORAL_ACC if t in have]

def sig_only_commuted(f, acc):
    """True when every two-argument signature over the temporal type of accessor `acc` declares
    the commuted order, and one does, read as #sig_commuted_accs reads that order: the form of
    concat_tjsonb_jsonb binding invert to INVERT answers tConcat(jsonb, tjsonb) alone, so its
    kernel's own order registers nothing."""
    ins, _out = classify(f)
    cnames = [p.get("name") for p in ins]
    if len(cnames) != 2:
        return False
    over = [s for s in f.get("sqlSignatures") or []
            if len(s.get("args") or []) == 2 and any(SIG_TEMPORAL_ACC.get(x) == acc for x in s["args"])]
    return bool(over) and all(s.get("sqlArgParams") == cnames[::-1] for s in over)

def sig_geo_first(f):
    """Which operand a geometry-and-temporal function takes FIRST **in SQL**, read from the
    catalog's `sqlSignatures`: True geometry-first, False temporal-first, None when the declared
    overloads do not agree on one order (or name no such pair).

    The C parameter order answers a different question. A MobilityDB wrapper is free to read its
    arguments in the opposite order and swap them into the MEOS call — `Tpose_apply_geo` reads
    `(geometry, tpose)` and calls `tpose_apply_geo(temp, body)` — so the kernel's order is the
    KERNEL's, and only the signature states the surface's. Where every declared overload agrees on
    one order, that order IS the surface; registering the C one instead publishes a signature
    MobilityDB does not declare. Where the overloads declare BOTH orders (the commuted wrapper
    pairs, `tDistance(trgeometry, geometry)` beside `tDistance(geometry, trgeometry)`) there is no
    single answer, so the caller keeps its own choice and the second order stays unregistered."""
    def _geo(t):
        return t.startswith("geometry") or t.startswith("geography")
    orders = set()
    for s in (f.get("sqlSignatures") or []):
        a = s.get("args") or []
        if len(a) < 2:
            continue
        if _geo(a[0]) and a[1] in SIG_TEMPORAL_ACC:
            orders.add(True)
        elif a[0] in SIG_TEMPORAL_ACC and _geo(a[1]):
            orders.add(False)
    return orders.pop() if len(orders) == 1 else None

def sig_geo_accs(f, geo_first):
    """The temporal accessors the catalog declares for ONE operand order, in canonical order,
    or None where it declares that order for no type.

    `sig_declared_accs` unions the types across every overload, which is the right answer while a
    backing is registered in a single order. A backing declaring BOTH orders needs them apart: the
    commuted overload is registered for the types ITS OWN signatures name, never for the union."""
    def _geo(t):
        return t.startswith("geometry") or t.startswith("geography")
    have = set()
    for s in (f.get("sqlSignatures") or []):
        a = s.get("args") or []
        if len(a) < 2:
            continue
        if geo_first and _geo(a[0]) and a[1] in SIG_TEMPORAL_ACC:
            have.add(a[1])
        elif not geo_first and a[0] in SIG_TEMPORAL_ACC and _geo(a[1]):
            have.add(a[0])
    return [SIG_TEMPORAL_ACC[t] for t in SIG_TEMPORAL_ACC if t in have] or None

# ---------------- SET family (additive; the temporal path is left untouched) ----------------
# Self-contained Blob<->Set marshalling reuses the hand binding's exact method
# (malloc+memcpy in; set_mem_size out). Per-element accessors mirror CORE_TYPES.
# The bases whose set types carry a hand-written function surface of their own (SpatialSetType),
# registered per declared signature rather than by the set loops
HAND_SET_BASES = ("geom", "geog")

def catalog_collection_bases(cat, role):
    """The base values whose `role` collection types (set, span or spanset) the binding registers,
    in the order of those collection types in the catalog's MeosType enum: every base to which the
    catalog's type relations give one (`typeRelations.byBase[<base>].<role>`, which MEOS-API reads
    from MEOS_RELTYPE_CATALOG), named as its collection type is named less the role suffix
    (intset -> int, tstzspanset -> tstz), so a base MEOS gives a collection type reaches the
    binding with no edit here. It answers per role what #typereg_members answered by filtering the
    set bases on the enum."""
    enum = next(e for e in cat["enums"] if e["name"] == "MeosType")
    order = {v["name"]: v["value"] for v in enum["values"]}
    types = [r[role] for r in cat["typeRelations"]["byBase"].values() if r.get(role)]
    bases = [t[:-len(role)] for t in sorted(types, key=lambda t: order["T_" + t.upper()])]
    return [b for b in bases if role != "set" or b not in HAND_SET_BASES]

# The base values whose set types the binding registers, in canonical order. ONE list serves both
# the set type registration below and the name-scoping maps here, so a base can never be
# registered as a type while its family functions stay unscoped; the span and span set families
# read their own relations (SPAN_BASES, SPANSET_BASES).
BASE_ORDER = catalog_collection_bases(CATALOG, "set")
SET_TYPES = {b + "set": "SetTypes::%sset()" % b for b in BASE_ORDER}
SPAN_BASES = catalog_collection_bases(CATALOG, "span")
SPAN_TYPES = {b + "span": "SpanTypes::%sspan()" % b for b in SPAN_BASES}
SPANSET_BASES = catalog_collection_bases(CATALOG, "spanset")
SPANSET_TYPES = {b + "spanset": "SpansetTypes::%sspanset()" % b for b in SPANSET_BASES}

# The element LogicalType per base value. A core base names a DuckDB built-in; a base the binding
# registers itself names that type's accessor, which generated/meos_types.hpp declares
# (#gen_type_structs). Every base the catalog gives a set (#catalog_set_bases) needs its entry here, and the check below this map refuses one that has
# none rather than leave its set unregistered.
BASE_LOGICAL = {
    "int": "LogicalType::INTEGER", "bigint": "LogicalType::BIGINT",
    "float": "LogicalType::DOUBLE", "text": "LogicalType::VARCHAR",
    "date": "LogicalType::DATE", "tstz": "LogicalType::TIMESTAMP_TZ",
    "jsonb": "TJsonbTypes::jsonb()", "cbuffer": "CbufferTypes::cbuffer()",
    "npoint": "NpointTypes::npoint()", "h3index": "H3indexTypes::h3index()",
    "quadbin": "QuadbinTypes::quadbin()",
    "s2cell": "S2cellTypes::s2cell()",
    "pose": "PoseTypes::pose()", "posechain": "PosechainTypes::posechain()",
    "pcpoint": "TPcpointTypes::pcpoint()", "pcpatch": "TPcpatchTypes::pcpatch()",
    "raquet": "RaquetTypes::raquet()",
    "raster": "RasterTypes::raster()",
}
_UNNAMED_BASES = [b for b in BASE_ORDER if b not in BASE_LOGICAL]
if _UNNAMED_BASES:
    raise SystemExit("the catalog gives a set to %s, whose element type BASE_LOGICAL does not name"
                     % ", ".join(_UNNAMED_BASES))
# The base values no set type holds: MEOS declares no T_<BASE>SET for them, so they stay out of
# BASE_ORDER, which SET_TYPES and the set type registration read, and take the base-value arms
# alone. raquet, the raster tile, is one, and raster, MEOS's raster, another.
BASE_ONLY = ["raquet", "raster"]
def set_reg_scope(name):
    """('all',None) for generic set_* | ('types',[acc]) for <elem>set_* | None."""
    if name.startswith("set_"):
        return ("all", None)
    for pre, acc in SET_TYPES.items():
        if name.startswith(pre + "_") or name == pre:
            return ("types", [acc])
    return None
def ret_set_type(name, arg_acc):
    # The set type the catalog declares for the set this registration reads, read as
    # declared_element_pairs reads a signature's `ret`: jsonbset_pretty answers a textset,
    # jsonbset_array_length an intset and npointset_routes a bigintset, none of them the set
    # they read. The generic loop (`type`) registers over every set type and keeps its own.
    f = FN_BY_NAME.get(name)
    if f and arg_acc != "type":
        for s in f.get("sqlSignatures") or []:
            if (s.get("args") and SET_SIG_ACC.get(s["args"][0]) == arg_acc
                    and SET_SIG_ACC.get(s.get("ret"))):
                return SET_SIG_ACC[s["ret"]]
    # `*_to_<settype>` conversion CHANGES type -> target; else preserve the arg's set type.
    m = re.search(r'_to_(%s)$' % '|'.join(SET_TYPES), name)
    return SET_TYPES[m.group(1)] if m else arg_acc

# The geometry and geography sets, whose element GSERIALIZED has no base value marshaller of the
# set loops (BASE_LOGICAL): the generic set loops over SetTypes::AllTypes() do not reach them, and
# the functions over them register per declared signature through the maps below.
GEO_SET_TYPES = {"geomset": "SpatialSetType::geomset()", "geogset": "SpatialSetType::geogset()"}

# SQL set-type name -> the Duck accessor a declared signature registers over.
SET_SQL_TO_ACC = {**SET_TYPES, **GEO_SET_TYPES}

# The set type a declared (set, scalar) -> set signature names: the registered set types.
SET_SIG_ACC = {**SET_TYPES, **GEO_SET_TYPES}

def declared_element_pairs(f, setfirst):
    """[(set accessor, result accessor, None)] for the two-argument signatures the catalog declares
    for f, reading the set at the position the body reads it; None when it declares none.

    The set a (Set, scalar) -> Set kernel works on is the one its signature names, not the set of
    its scalar: h3_uncompact_cells takes a resolution over an h3indexset, and jsonbset_delete a key
    over a jsonbset, and neither integer nor text is an element of the set it reads."""
    two = [s for s in (f.get("sqlSignatures") or []) if len(s["args"]) == 2]
    if not two:
        return None
    pos = 0 if setfirst else 1
    out = []
    for s in two:
        acc, rett = SET_SIG_ACC.get(s["args"][pos]), SET_SIG_ACC.get(s["ret"])
        if acc and rett and (acc, rett, None) not in out:
            out.append((acc, rett, None))
    return out

def set_scalar_param_sigs(f):
    """For a 2-arg (Set, scalar)->Set function, decide from the catalog sqlSignatures
    whether arg2 is a fixed PARAM (precision/SRID) rather than a set ELEMENT, and if so
    return the [(set accessor, ret accessor)] over the catalog-declared set types.

    The mechanical tell: a scalar param keeps the SAME arg2 SQL type across overloads
    whose set arg1 differs (round: (floatset,integer)+(geomset,integer); setSRID/
    transform: (geomset,integer)+(geogset,integer)), whereas a genuine element-add has
    arg2 co-vary with the set base (setUnion: (geomset,geometry)+(cbufferset,cbuffer)).
    So the set type must come from the signature (floatset), NOT be inferred from the
    element scalar (which wrongly yields intset). Returns the (possibly empty) core-type
    list when arg2 is a param; None when it is an element (keep the element path)."""
    sigs = f.get("sqlSignatures")
    two = [s for s in (sigs or []) if len(s["args"]) == 2]
    if len(two) < 2:
        return None
    by_arg2 = defaultdict(set)
    for s in two:
        by_arg2[s["args"][1]].add(s["args"][0])
    if not any(len(sets) >= 2 for sets in by_arg2.values()):
        return None                                   # arg2 co-varies -> element-add
    out = []
    for s in two:
        acc = SET_SQL_TO_ACC.get(s["args"][0])
        if acc:
            defs = s.get("argDefaults") or [None] * len(s["args"])
            out.append((acc, SET_SQL_TO_ACC.get(s["ret"], acc), defs[1]))
    return out                                        # may be [] (only extended sets)

def trailing_default_cpp(f):
    """The C++ argument the trailing SQL DEFAULT of f stands for, typed by the parameter it
    defaults (#forward_literal: an enum's NULL is its member of value 0, a timestamp goes through
    its parser), else the untyped literal of #sql_default_to_cpp."""
    raw = trailing_arg_default(f)
    for s in f.get("sqlSignatures") or []:
        defs = s.get("argDefaults") or []
        if defs and defs[-1] is not None:
            k = len(s["args"]) - 1
            if k < len(f["params"]):
                v = forward_literal(f["params"][k], raw)
                if v is not None:
                    return v
            break
    return sql_default_to_cpp(raw)

def sql_default_to_cpp(val):
    """A SQL DEFAULT literal -> the C++ literal to substitute for the omitted argument.
    NULL -> nullptr, TRUE/FALSE -> true/false, a numeric literal (0/15/0.0) verbatim."""
    u = val.strip().upper()
    return {"NULL": "nullptr", "TRUE": "true", "FALSE": "false"}.get(u, val.strip())

def trailing_arg_default(f):
    """The SQL default of the LAST argument if the catalog declares one uniformly across
    overloads (round -> '0', degrees -> 'FALSE'), else None. This is the value to substitute
    when emitting the shorter overload of a SQL-optional trailing argument."""
    defs = {s["argDefaults"][-1] for s in (f.get("sqlSignatures") or []) if s.get("argDefaults")}
    return next(iter(defs)) if len(defs) == 1 and None not in defs else None

# A MEOS function whose last by-value parameter every SQL signature fixes to one literal: some
# signatures bind it (`boundArgs`, the planar overloads of tdistance binding spheroid to true)
# and the others declare it as a trailing argument with that literal as its default (the
# geodetic overloads, `spheroid boolean DEFAULT true`). Every call MobilityDB declares is then
# answered by the function with that literal, so the surface registers it at the shorter
# arity, through a forwarding overload of the same name that supplies the literal. It reads
# the default as #trailing_arg_default reads it and the binding as #_build_tail reads a
# function-wide `shape.boundArgs`, here stated per signature. The shapes read the projected
# record and emit their usual call; FORWARDED holds the overloads the generated units define.
FORWARDED = []
BOUND_TAIL_SQL = {"bool": "boolean", "int32_t": "integer", "double": "float"}

def project_bound_tail(f, fixed=()):
    """The record of f without its last SQL-facing parameter, when every sqlSignature fixes that
    parameter to the same literal and at least one binds it; else None. A binding the catalog
    states for the whole function (`shape.boundArgs`, every signature agreeing) is projected
    only for a parameter named in `fixed`, the ones this rule already found fixed per
    signature elsewhere in the catalog (spheroid, bound by tdwithin as by tdistance), so the
    functions whose whole-function binding the shapes read through #_build_tail keep it. The
    forwarding overload is appended to FORWARDED."""
    sigs = f.get("sqlSignatures") or []
    params = f.get("params") or []
    shape = f.get("shape") or {}
    outs = set(shape.get("outParams") or [])
    if not sigs:
        return None
    inputs = [p for p in params if p.get("name") not in outs]
    if not inputs:
        return None
    last = inputs[-1]
    sqlt = BOUND_TAIL_SQL.get(base(last["canonical"]))
    if sqlt is None or "*" in norm(last["canonical"]):
        return None
    whole = shape.get("boundArgs")
    if whole:
        if set(whole) != {last["name"]} or last["name"] not in fixed:
            return None
        if any(s.get("boundArgs") or s.get("argDefaults") for s in sigs):
            return None
        sigs = [dict(s, boundArgs=dict(whole)) for s in sigs]
    lits, binds, newsigs = set(), False, []
    for s in sigs:
        bound = s.get("boundArgs") or {}
        defs = s.get("argDefaults")
        if bound:
            if set(bound) != {last["name"]} or defs:
                return None
            lits.add(bound[last["name"]]); binds = True
            ns = {k: v for k, v in s.items() if k != "boundArgs"}
        elif defs and defs[-1] is not None and s["args"] and s["args"][-1] == sqlt:
            if any(d is not None for d in defs[:-1]):
                return None
            lits.add(defs[-1])
            ns = {k: v for k, v in s.items() if k != "argDefaults"}
            ns["args"] = s["args"][:-1]
        else:
            return None
        # the order of the arguments names the parameters the record keeps
        if ns.get("sqlArgParams"):
            ns["sqlArgParams"] = [nm for nm in ns["sqlArgParams"] if nm != last["name"]]
        newsigs.append(ns)
    if not binds or len(lits) != 1:
        return None
    lit = sql_default_to_cpp(str(MACRO_VALUES.get(next(iter(lits)), next(iter(lits)))))
    g = dict(f)
    g["params"] = [p for p in params if p is not last]
    g["sqlSignatures"] = newsigs
    if whole:
        g["shape"] = {k: v for k, v in shape.items() if k != "boundArgs"}
    decl = ", ".join("%s p%d" % (p["cType"], i) for i, p in enumerate(g["params"]))
    call = ", ".join(lit if p is last else "p%d" % g["params"].index(p) for p in params)
    FORWARDED.append("inline %s %s(%s) {\n    return ::%s(%s);\n}\n"
                     % (f["returnType"]["c"], f["name"], decl, f["name"], call))
    PROJECTED_TAIL[f["name"]] = f      # the longer call, for #keep_declared_tail
    return g

PROJECTED_TAIL = {}

def keep_declared_tail(f):
    """[record] for the longer call of a function #project_bound_tail shortened: the catalog's own
    record, its signatures those declaring the projected parameter (with a default) stripped of
    the default, named `<fn>_full` and forwarded to the MEOS function as #project_signature_forms
    forwards a form; [] otherwise. The binary shape registers the one of a spatial accessor and
    #shape_tgeoarr the one of a *Pairs function, over the types its signatures declare; any other
    is `asDeclared`, placed by #shape_sig_call alone, since the shapes over two temporal values
    register a type of the family the longer call does not declare."""
    orig = PROJECTED_TAIL.get(f["name"])
    if orig is None:
        return []
    accessor = retired(orig) and orig.get("group") == "meos_geo_accessor"
    sigs = [{k: v for k, v in s.items() if k != "argDefaults"}
            for s in orig.get("sqlSignatures") or [] if s.get("argDefaults")]
    if not sigs:
        return []
    g = dict(orig, name=orig["name"] + "_full", sqlSignatures=sigs)
    pairs = shape_tgeoarr(g)
    g["asDeclared"] = not accessor and not (pairs and pairs[0] == "pairs")
    decl = ", ".join("%s p%d" % (re.sub(r"\bInterval\b", "MeosInterval", p["cType"]), i)
                     for i, p in enumerate(orig["params"]))
    call = ", ".join("p%d" % i for i in range(len(orig["params"])))
    FORWARDED.append("inline %s %s(%s) {\n    return ::%s(%s);\n}\n"
                     % (orig["returnType"]["c"], g["name"], decl, orig["name"], call))
    FN_BY_NAME.setdefault(g["name"], g)
    return [g]

# A signature the generic kernel (temporal_*) and a type's own kernel both declare is answered by the
# type's own, as the MobilityDB wrapper they share dispatches it: Temporal_instants calls
# trgeometry_instants for a trgeometry and temporal_instants for every other type, and the generic
# kernel cannot read a rigid geometry's reference geometry ("Cannot access geometry from temporal
# rigid geometry"). The generic record keeps the other signatures, as #project_signature_forms
# keeps the ones a form does not take.
GENERIC_PREFIXES = ("temporal_", "tinstant_", "tsequence_", "tsequenceset_")
def yield_to_type_kernels(fns):
    """fns with every signature a non-generic public function also declares on a temporal operand
    (the operand the wrapper dispatches on) removed from the generic records; a generic record
    left with no signature is dropped."""
    # A reader of a retired I/O group answers the temporal type it reads the same way
    # (tintFromMFJSON is tint_from_mfjson's, the generic temporal_from_mfjson reading the type
    # from its result): its signature (text) -> tint is keyed by its result
    own = {(s.get("sqlName") or f["sqlfn"], tuple(s["args"]))
           for f in fns if f.get("api") == "public" and f.get("sqlfn")
           and not f["name"].startswith(GENERIC_PREFIXES)
           for s in f.get("sqlSignatures") or []
           if s["args"] and s["args"][0] in SIG_TEMPORAL_ACC}
    own |= {(s.get("sqlName") or f["sqlfn"], tuple(s["args"]), s["ret"])
            for f in fns if f.get("api") == "public" and f.get("sqlfn") and retired(f)
            and not f["name"].startswith(GENERIC_PREFIXES)
            for s in f.get("sqlSignatures") or []
            if s.get("ret") in SIG_TEMPORAL_ACC and s["args"] in (["text"], ["bytea"])}
    out = []
    for f in fns:
        sigs = f.get("sqlSignatures") or []
        if not f["name"].startswith(GENERIC_PREFIXES) or not sigs or not f.get("sqlfn"):
            out.append(f); continue
        keep = [s for s in sigs if (s.get("sqlName") or f["sqlfn"], tuple(s["args"])) not in own
                and (s.get("sqlName") or f["sqlfn"], tuple(s["args"]), s.get("ret")) not in own]
        if len(keep) == len(sigs):
            out.append(f)
        elif keep:
            out.append(dict(f, sqlSignatures=keep))
    return out

def forward_literal(p, raw):
    """The C++ argument a SQL literal stands for in a call to a parameter of p's type, as the
    defaulted-ternary branch of the registration loop passes a default (#emit_defaulted_ternary):
    a duration, timestamp or jsonb through the MEOS parser of its type, a text as the text it
    spells (the zone's 'UTC'), a by-value literal as itself
    (#sql_default_to_cpp, a MEOS macro read through MACRO_VALUES); None for a type with no such
    literal."""
    b, n = base(p["canonical"]), norm(p["canonical"])
    text = str(raw).strip().strip("'")
    # an enum member and a null pointer are literals of their own, as JMEOS's _bound_literal
    # passes them (tools/codegen_jvm.py): `interp` LINEAR, `maxt` NULL
    if "*" not in n and text in ENUM_MEMBERS.get(b, ()):
        return text
    # an enum the SQL leaves NULL is the member of value 0 the catalog states (interp NULL is
    # INTERP_NONE, as Temporal_as_tsequenceset reads a NULL interpolation)
    if "*" not in n and text.upper() == "NULL" and b in ENUM_ZERO:
        return ENUM_ZERO[b]
    # an enum the SQL names in text (tsample's interp DEFAULT 'discrete'), read through the reader
    # #shape_arg reads its argument with
    if "*" not in n and b in ENUM_READER:
        return '%s("%s")' % (ENUM_READER[b], text)
    if "*" in n and text == "NULL":
        return "NULL"
    if b == "Interval" and n.count("*") == 1:
        return 'MeosIntervalLiteral("%s")' % text
    if b == "Jsonb" and n.count("*") == 1:
        return 'MeosJsonbLiteral("%s")' % text.replace('"', '\\"')
    if b == "text" and n.count("*") == 1:
        return 'MeosTextLiteral("%s")' % text
    if b == "TimestampTz" and "*" not in n:
        return 'timestamptz_in("%s", -1)' % text
    if b == "DateADT" and "*" not in n:
        return 'date_in("%s")' % text
    if b in SCALAR_ARG and "*" not in n:
        return sql_default_to_cpp(str(MACRO_VALUES.get(raw, raw)))
    return None

# A signature form the shapes cannot reach through the record they are given: a parameter one
# signature binds and another does not (segmentMinDuration binds atleast to true where
# segmentMaxDuration binds it to false, and stops(tgeompoint, interval) binds maxdist where
# stops(tgeompoint, float, interval) takes it), or two or more trailing arguments a call omits
# (stops(tgeompoint) takes the defaults of both). Each form is its own record without those
# parameters, forwarded with their literals as #project_bound_tail forwards one, under a name the
# generated units alone define; the function keeps the signatures that bind nothing. Gated on
# retired(f), as #shape_outparam is: the forms appear where the hand registrations are deleted.
def project_signature_forms(f):
    """[records] standing for f: f itself (unless every signature binds a parameter) and one
    record per distinct set of fixed parameters, or [f] when no signature needs one."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return [f]
    sigs = f.get("sqlSignatures") or []
    params = f.get("params") or []
    shape = f.get("shape") or {}
    outs = set(shape.get("outParams") or [])
    inputs = [p for p in params if p.get("name") not in outs and p.get("name") not in
              (shape.get("boundArgs") or {})]
    # The parameters the wrapper binds for the whole function join those a signature binds, as
    # JMEOS merges them (#signatures in tools/codegen_jvm.py): appendSequence passes expand false
    # and appendInstant maxdist 0.0, maxt NULL and expand false beside its interpolation. A
    # function whose own shape reads the whole-function binding (#shape_bound_tail,
    # #shape_text_array, #shape_outparam) keeps it there.
    whole = shape.get("boundArgs") or {}
    if whole and (shape_bound_tail(f) or shape_text_array(f) or shape_outparam(f)):
        whole = {}

    def sql_order(ps):
        # the parameters in the order the SQL arguments fill them, where the function states one
        # order for all its signatures (`shape.sqlArgParams`): asGeoJSON(geometry,
        # maxdecimaldigits, options) fills geo_as_geojson's maxdd before its option, so its
        # defaults 9 and 8 are maxdd's and option's. An order a signature states is read where
        # the call is emitted (#sql_arg_positions: stboxX)
        order = shape.get("sqlArgParams") or []
        if not {p["name"] for p in ps} <= set(order):
            return ps
        return sorted(ps, key=lambda p: order.index(p["name"]))

    forms, keep = {}, []
    for s in sigs:
        bound = {**whole, **(s.get("boundArgs") or {})}
        sqlin = sql_order([p for p in inputs if p["name"] not in bound])
        if len(sqlin) != len(s["args"]):
            return [f]
        defs = s.get("argDefaults") or [None] * len(s["args"])
        nbinds = s.get("nullDefaultBinds") or {}
        tails = [0] if bound else []
        k = 0
        while k < len(defs) and defs[len(defs) - 1 - k] is not None:
            k += 1
            # A signature binding nothing keeps the function, whose calls the catalog places
            # (#sig_call_forms) register each shorter form, an omitted argument whose default is
            # NULL passing what its wrapper passes for a NULL argument (`nullDefaultBinds`):
            # addBand(raster, raster) is raster_add_band_raster taking fromband 1 and toindex 0
            # there, and a form stated here would register it twice.
            if k >= 2 and (bound or not any(str(i) in nbinds
                                            for i in range(len(defs) - k, len(defs)))):
                tails.append(k)
        if not bound:
            keep.append(s)
        # An omitted argument whose default is NULL passes what its wrapper passes for a NULL
        # argument (`nullDefaultBinds`, keyed by the position of the SQL argument), as JMEOS reads
        # it (#_null_default_signatures in tools/codegen_jvm.py).
        for k in tails:
            fixed = dict(bound)
            for i, p in enumerate(sqlin[len(sqlin) - k:]):
                pos = len(defs) - k + i
                if str(defs[pos]).strip().upper() == "NULL" and str(pos) in nbinds:
                    fixed.update(nbinds[str(pos)])
                else:
                    fixed[p["name"]] = defs[pos]
            key = tuple(sorted(fixed.items()))
            ns = {kk: v for kk, v in s.items() if kk not in ("boundArgs", "argDefaults")}
            ns["args"] = s["args"][:len(s["args"]) - k]
            if not k and s.get("argDefaults"):
                ns["argDefaults"] = s["argDefaults"]
            ns.setdefault("sqlName", s.get("sqlName") or f["sqlfn"])
            forms.setdefault(key, []).append(ns)
    if not forms:
        return [f]
    # the signatures binding nothing keep the function, under the one name they declare when it
    # is not the function's (shiftScaleTime(tint, interval, interval), where shiftTime and
    # scaleTime bind a NULL shift or duration)
    kept_names = {s.get("sqlName") or f["sqlfn"] for s in keep}
    sqlfn = kept_names.pop() if len(kept_names) == 1 else f["sqlfn"]
    out = [dict(f, sqlSignatures=keep, sqlfn=sqlfn)] if keep else []
    names = Counter("_".join(k for k, _v in key) for key in forms)
    # every form is checked before any is recorded: a form left in FN_BY_NAME by a projection
    # that then answers [f] claims the signatures f keeps, and a signature two public functions
    # claim registers nothing
    allits = {}
    for key, fsigs in forms.items():
        fixed = dict(key)
        lits = {p["name"]: forward_literal(p, fixed[p["name"]]) for p in params if p["name"] in fixed}
        if None in lits.values() or len({s["sqlName"] for s in fsigs}) != 1:
            return [f]
        allits[key] = lits
    for key, fsigs in forms.items():
        fixed = dict(key)
        lits = allits[key]
        suffix = "_".join(k for k, _v in key)
        if names[suffix] > 1:
            suffix = "_".join("%s_%s" % (k, re.sub(r"\W", "", str(v)).lower()) for k, v in key)
        # A subtype operand (appendInstant's `const TInstant *inst`) is taken as the temporal
        # value the shapes read and cast to its subtype in the forwarded call
        # the forwarding overload takes its arguments in their SQL order and calls the function
        # in its C order
        kept = sql_order([p for p in params if p["name"] not in fixed])
        sub = {p["name"] for p in kept if base(p["canonical"]) in TEMPORAL_CBASES - {"Temporal"}
               and norm(p["canonical"]).endswith("*")}
        g = dict(f, name="%s_%s" % (f["name"], suffix), sqlfn=fsigs[0]["sqlName"],
                 params=[dict(p, canonical=re.sub(r"\bT(Instant|Sequence|SequenceSet)\b",
                                                  "Temporal", p["canonical"]),
                              cType=re.sub(r"\bT(Instant|Sequence|SequenceSet)\b", "Temporal",
                                           p["cType"]))
                         if p["name"] in sub else p for p in kept],
                 sqlSignatures=fsigs)
        # MEOS's Interval is MeosInterval inside namespace duckdb, as #scalar_ret4 spells it
        decl = ", ".join("%s p%d" % (re.sub(r"\bInterval\b", "MeosInterval", p["cType"]), i)
                         for i, p in enumerate(g["params"]))
        call = ", ".join(lits[p["name"]] if p["name"] in lits
                         else ("(%s) p%d" % (p["cType"], kept.index(p)) if p["name"] in sub
                               else "p%d" % kept.index(p))
                         for p in params)
        FORWARDED.append("inline %s %s(%s) {\n    return ::%s(%s);\n}\n"
                         % (f["returnType"]["c"], g["name"], decl, f["name"], call))
        # a form resolves by its own name as the function it stands for does (#reg_scope)
        FN_BY_NAME.setdefault(g["name"], g)
        out.append(g)
    return out

# Macro name -> value, from the catalog's `macros`: a literal a PG wrapper binds is spelled as
# the MEOS macro (OUT_DEFAULT_DECIMAL_DIGITS), whose value the catalog states. Filled in main().
MACRO_VALUES = {}
# Enum name -> its members, and enum name -> the public MEOS function reading it from its name
# (interptype_from_string), from the catalog's `enums` and `functions`, as JMEOS's _enum_parsers
# reads them (tools/codegen_jvm.py). Filled in main().
ENUM_MEMBERS = {}
# Enum name -> its member of value 0, the one a SQL NULL stands for (INTERP_NONE). Filled in main().
ENUM_ZERO = {}
ENUM_READER = {}

def declared_receiver_accs(f):
    """The accessors of the types f's own SQL signatures take first, through
    TEMPORAL_TO_CONTAINER_ACC, the type-support signatures a type's CREATE TYPE binds left out:
    the receivers of a template writer (span_out writes asText of intspan, floatspan, ...),
    which neither a single type nor a name scope states. The twin of #declared_text_sigs, which
    reads the declared set receivers through SET_SIG_ACC."""
    accs = []
    for s in f.get("sqlSignatures") or []:
        a = TEMPORAL_TO_CONTAINER_ACC.get(s["args"][0]) if s.get("args") else None
        if a and not s.get("typeSupport") and a not in accs:
            accs.append(a)
    return accs

def set_text_by_declared(f):
    """Whether the text renderings of set function f register over the set types its own text
    signatures declare (#declared_text_sigs): a function no name scopes, and a template writer
    the `set_` prefix would scope over every set type (set_out writes asText of the alphanumeric
    sets, spatialset_as_text that of the spatial ones), as sig_declared_accs narrows the
    temporal loop's "all"."""
    sc = set_reg_scope(f["name"])
    return sc is None or (sc[0] == "all" and bool(declared_text_sigs(f)))

def declared_text_sigs(f):
    """[(set accessor, two, one)] for the text signatures the catalog declares for f over the set
    types a declared signature can name (SET_SIG_ACC, as declared_element_pairs reads them): two
    where the digit count is an argument, one where the one-argument form answers, declared alone
    (asText(pcpointset)) or through the count's SQL default (asText(cbufferset, integer DEFAULT
    15)). geomset and geogset carry a hand-written text surface of their own and are left to it.
    A type-support signature a type's CREATE TYPE binds (set_out's cbufferset_out) declares no
    text rendering: the type's asText is another function's (spatialset_as_text)."""
    out = []
    for s in f.get("sqlSignatures") or []:
        acc = SET_SIG_ACC.get(s["args"][0]) if s["args"] else None
        if not acc or s.get("typeSupport"):
            continue
        n = len(s["args"])
        dflt = (s.get("argDefaults") or [None] * n)[-1] if n == 2 else None
        out.append((acc, n == 2, n == 1 or dflt is not None))
    return out

def text_arities(f):
    """(two, one) for a text rendering (X, scalar) -> char *: `two` is True when the catalog
    declares the two-argument SQL form, `one` the value the one-argument form binds the scalar
    to (the trailing argument's SQL default, else the literal a one-argument signature binds),
    or None when no one-argument form is declared. The registered arities are the declared ones:
    asText(floatset, integer DEFAULT 15) is both, asText(jsonbset) the second alone."""
    sigs = [s for s in (f.get("sqlSignatures") or [])
            if s.get("sqlName", f.get("sqlfn")) == f.get("sqlfn")]
    two = any(len(s["args"]) == 2 for s in sigs)
    one = trailing_arg_default(f)
    if one is None:
        for s in sigs:
            bound = list((s.get("boundArgs") or {}).values())
            if len(s["args"]) == 1 and len(bound) == 1:
                one = str(MACRO_VALUES.get(bound[0], bound[0]))
                break
    return two, one

def emit_defaulted_unary(name, blobto, toblob, ctype, dval):
    """The shorter (X)->X overload of an (X, scalar-param DEFAULT)->X blob-container function
    (set/span/spanset): a UnaryExecutor body calling the MEOS fn with the default substituted."""
    return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::Execute<string_t, string_t>(args.data[0], result, args.size(),\n"
            f"        [&](string_t a) {{\n"
            f"            {ctype} *s = {blobto}(a);\n            {ctype} *r = {name}(s, {dval});\n            free(s);\n"
            f"            return {toblob}(result, r);\n        }});\n}}\n")

def emit_defaulted_unary_temporal(name, subcast, dval):
    """The shorter (temporal)->temporal overload — NULL-safe like emit_body_binary's temporal
    kind (MEOS NULL -> SQL NULL via TemporalToBlobN), with the SQL default substituted."""
    return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
            f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            Temporal *r = {subcast}{name}(t, {dval});\n            free(t);\n"
            f"            return TemporalToBlobN(result, r, mask, idx);\n"
            f"        }});\n}}\n")

def emit_defaulted_ternary(f, kind, arg2, dval):
    """The shorter (Temporal, scalar)->X overload of a (Temporal, scalar, scalar-param
    DEFAULT)->X function (tquadbin(tgeompoint, integer[, borderInc boolean DEFAULT TRUE])): the
    body of #emit_body_ternary with the trailing default substituted, over a BinaryExecutor, as
    #emit_defaulted_unary_temporal is the shorter overload of a binary function."""
    name = f["name"]; dt2, cpp2, _ = arg2
    pre, e2, post = _arg2_marshal(arg2[2])
    subcast = "" if base(f["returnType"]["canonical"]) == "Temporal" else "(Temporal *) "
    if kind == "temporal":
        return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, string_t>("
                f"args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}Temporal *r = {subcast}{name}(t, {e2}, {dval});\n            {post}free(t);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    ctype, rett, _rx = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, _rx)
    return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::{ex}<string_t, {cpp2}, {rett}>("
            f"args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t in, {cpp2} a2{prm}){ann} {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            {pre}{ctype} r = {name}(t, {e2}, {dval});\n            {post}free(t);\n"
            f"            {ret}\n"
            f"        }});\n}}\n")

def emit_defaulted_unary_temporal_scalar(f, dval):
    """The shorter (Temporal)->scalar overload of a (Temporal, scalar-param DEFAULT)->scalar
    function (duration(temporal[,boolean]), asText/asEWKT(tspatial[,int])): a UnaryExecutor
    calling the MEOS fn with the trailing default substituted, marshalling the by-value/owned
    scalar return exactly like emit_body's scalar branch (scalar_emit3)."""
    name = f["name"]
    cct, rett, rexpr = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, rexpr)
    return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::{ex}<string_t, {rett}>(args.data[0], result, args.size(),\n"
            f"        [&](string_t in{prm}){ann} {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            {cct} r = {name}(t, {dval});\n            free(t);\n"
            f"            {ret}\n"
            f"        }});\n}}\n")

def emit_defaulted_unary_geo(f, dval):
    """The shorter (Temporal)->geometry overload of a (Temporal, scalar-param DEFAULT)->geometry
    function (traversedArea(tgeometry[, unary_union boolean DEFAULT FALSE])), as
    #emit_defaulted_unary_temporal_scalar is the shorter overload of a scalar one: the owned
    geometry marshalled and freed as #emit_body's geo branch marshals it."""
    name = f["name"]
    return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &state, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
            f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            GSERIALIZED *r = {name}(t, {dval});\n"
            f"            free(t);\n"
            f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
            f"            string_t out = GSerializedToGeometry(r, state, result);\n"
            f"            {RELEASE}(r);\n"
            f"            return out;\n"
            f"        }});\n}}\n")

# Element scalar type -> the Set type it implies (for contains/contained/left/...
# predicates the set type is picked by the element, not the name). Only the
# already-marshalled scalars (text/date deferred — need new marshalling).
ELEM_TO_SET = {
    "int32_t": "SetTypes::intset()",
    "int64_t": "SetTypes::bigintset()", "double": "SetTypes::floatset()",
    "TimestampTz": "SetTypes::tstzset()", "DateADT": "SetTypes::dateset()",
    "text": "SetTypes::textset()",
}
def selem(p):
    """The set-element key for a predicate scalar arg, or None. By-value scalars
    (int/double/date/tstz) OR an owned `text *` varlena."""
    b = base(p["canonical"]); ptr = norm(p["canonical"]).endswith("*")
    if b == "text" and ptr: return "text"
    if b in ELEM_TO_SET and not ptr: return b
    return None
def shape_set(f):
    """Set-family shapes. Returns (kind, duck_ret) or None.
      - element-typed predicates (accessor from the scalar element type, NOT the name):
        (Set,scalar)->bool / (scalar,Set)->bool  [contains/contained/left/right/over*]
      - name-scoped (set_reg_scope): unary (Set)->Set|scalar, binary (Set,Set)->bool|Set"""
    if supported(f) is not None: return None
    # aggregate transition/final/combine internals are NOT scalar UDFs (separate shape)
    if is_aggregate_support(f): return None
    # a cell id a set answers (startValue(quadbinset)) is the static cell surface's, which types
    # it as its cell; claiming it here as well would emit its body twice
    if shape_static_cell(f): return None
    ins, out = classify(f)
    if out is not None: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    setp = lambda p: base(p["canonical"]) == "Set" and norm(p["canonical"]).endswith("*")
    if len(ins) == 2 and rb == "bool" and "*" not in rn:
        e0, e1 = selem(ins[0]), selem(ins[1])
        if setp(ins[0]) and e1: return ("setsc:" + e1, "LogicalType::BOOLEAN")
        if setp(ins[1]) and e0: return ("scset:" + e0, "LogicalType::BOOLEAN")
    # generic (Set,Set)->Set|bool — base-typed (register over AllTypes), NOT name-scoped:
    # the C names are <op>_set_set (union/minus/intersection/contains/overlaps/...), which the
    # name-based set_reg_scope misses. Mirror shape_span's contp detection.
    if len(ins) == 2 and setp(ins[0]) and setp(ins[1]):
        if rb == "Set" and rn.endswith("*"):  return ("b_set", "LogicalType::BLOB")
        if rb == "bool" and "*" not in rn:    return ("b_bool", "LogicalType::BOOLEAN")
    # (Set, scalar element) -> Set : setUnion/setMinus/setIntersection with an element value,
    # in either operand order. MobilityDB declares both — setIntersection(bigint, bigintset)
    # beside setIntersection(bigintset, bigint) — and the bool-returning branch above already
    # carries the pair as setsc/scset, so the Set-returning one carries it the same way rather
    # than emitting one direction and silently dropping the other.
    if len(ins) == 2 and rb == "Set" and rn.endswith("*"):
        e0, e1 = selem(ins[0]), selem(ins[1])
        if setp(ins[0]) and e1: return ("setsc_set:" + e1, "LogicalType::BLOB")
        if setp(ins[1]) and e0: return ("scset_set:" + e0, "LogicalType::BLOB")
    # (Set, scalar PARAM) -> Set where arg2 is NOT a set element (degrees(floatset, bool)):
    # a same-set-type return whose trailing scalar is a fixed param, name-scoped to its set
    # (<elem>set_*). Distinct from the element-add setsc_set above (arg2 co-varies there).
    if (len(ins) == 2 and setp(ins[0]) and rb == "Set" and rn.endswith("*")
            and not selem(ins[1]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and set_reg_scope(f["name"])):
        return ("setcsc:" + base(ins[1]["canonical"]), "LogicalType::BLOB")
    # (Set, by-value uint64 seed) -> uint64 hash (set_hash_extended); name-scoped like setcsc.
    if (len(ins) == 2 and setp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == "uint64_t" and "*" not in rn
            and set_reg_scope(f["name"])):
        return ("bsc:" + base(ins[1]["canonical"]), "LogicalType::UBIGINT")
    # (Set, scalar PARAM) -> owned C string: the text rendering a set publishes with its digit
    # count (asText(floatset, integer)), as shape_span's u2text arm renders a span; name-scoped
    # like setcsc, or else scoped by the set types its signatures declare, as the generic
    # spatialset_as_text is for cbufferset, poseset, posechainset, pcpointset and pcpatchset.
    # The kind names the declared arity: u2text when the two-argument form is declared (its
    # one-argument form, if any, follows from the default), u2text_d when only the one-argument
    # form is, bound to the literal its signature passes (asText(jsonbset)).
    if (len(ins) == 2 and setp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == "char" and rn.endswith("*")
            and (set_reg_scope(f["name"]) or declared_text_sigs(f))):
        two, one = text_arities(f)
        if two:
            return ("u2text:" + base(ins[1]["canonical"]), "LogicalType::VARCHAR")
        if one is not None:
            return ("u2text_d:" + str(sql_default_to_cpp(one)), "LogicalType::VARCHAR")
        return None
    if set_reg_scope(f["name"]) is None: return None
    if len(ins) == 1 and setp(ins[0]):
        if rb == "Set" and rn.endswith("*"):       return ("u_set", "LogicalType::BLOB")
        if rb in BYVAL_RET and "*" not in rn: return ("u_scalar:" + rb, byval_ret_duck(rb))
        if rb in ("text", "char") and rn.endswith("*"): return ("u_scalar:" + rb, "LogicalType::VARCHAR")
        # (Set) -> the family base value a set of it holds (cbufferset_start_value -> Cbuffer *),
        # the set twin of #shape_emittable's baseval arm; `const` returns are borrowed peeks.
        if (rb in BASEVAL_PTR_RET and rn.endswith("*")
                and "const" not in f["returnType"]["canonical"]):
            return ("u_baseval:" + rb, PTR_RET[rb][0])
        return None
    return None

def emit_set(f, kind):
    name = f["name"]
    if kind.startswith("u2text:"):  # (Set, by-value scalar) -> owned C string (asText), as emit_span
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':', 1)[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2) {{\n"
                f"            Set *s = BlobToSet(a);\n            SizedString r = {name}(s, {marsh});\n            free(s);\n"
                f"            return TakeCString(result, r);\n        }});\n}}\n")
    if kind.startswith("u2text_d:"):  # the same, with the scalar bound to its SQL DEFAULT
        dflt = kind.split(':', 1)[1]
        return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::Execute<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t a) {{\n"
                f"            Set *s = BlobToSet(a);\n            SizedString r = {name}(s, {dflt});\n            free(s);\n"
                f"            return TakeCString(result, r);\n        }});\n}}\n")
    if kind.startswith("setsc:"):   # (Set, scalar) -> bool
        e = kind.split(':')[1]
        if e == "text":
            return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                    f"    EnsureMeosThreadInitialized();\n"
                    f"    BinaryExecutor::Execute<string_t, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
                    f"        [&](string_t a, string_t a2) {{\n"
                    f"            Set *s = BlobToSet(a);\n            text *t2 = MakeText(a2);\n"
                    f"            bool r = {name}(s, t2);\n            {RELEASE}(t2); free(s);\n"
                    f"            return r;\n        }});\n}}\n")
        _dt, cpp2, marsh = SCALAR_ARG[e]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, bool>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2) {{\n"
                f"            Set *s = BlobToSet(a);\n            bool r = {name}(s, {marsh});\n            free(s);\n"
                f"            return r;\n        }});\n}}\n")
    if kind.startswith("setsc_set:"):   # (Set, scalar element) -> Set
        # An element operation answers the EMPTY set as a NULL pointer — setMinus('{3}', 3) and
        # setIntersection('{1}', 2) both do — so the result marshals through SetToBlobN, which
        # maps that NULL to SQL NULL. The (Set,Set) twin above already answers NULL for the same
        # emptiness; Execute + SetToBlob raises "Null pointer not allowed" instead.
        e = kind.split(':')[1]
        if e == "text":
            return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                    f"    EnsureMeosThreadInitialized();\n"
                    f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                    f"        [&](string_t a, string_t a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                    f"            Set *s = BlobToSet(a);\n            text *t2 = MakeText(a2);\n"
                    f"            Set *r = {name}(s, t2);\n            {RELEASE}(t2); free(s);\n"
                    f"            return SetToBlobN(result, r, mask, idx);\n        }});\n}}\n")
        _dt, cpp2, marsh = SCALAR_ARG[e]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Set *s = BlobToSet(a);\n            Set *r = {name}(s, {marsh});\n            free(s);\n"
                f"            return SetToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    if kind.startswith("scset_set:"):   # (scalar element, Set) -> Set
        # The reversed operand order of setsc_set above, and NULL-safe for the same reason: the
        # empty result arrives as a NULL pointer, which SetToBlobN carries to SQL NULL.
        e = kind.split(':')[1]
        if e == "text":
            return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                    f"    EnsureMeosThreadInitialized();\n"
                    f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                    f"        [&](string_t a1, string_t b, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                    f"            text *t1 = MakeText(a1);\n            Set *s = BlobToSet(b);\n"
                    f"            Set *r = {name}(t1, s);\n            {RELEASE}(t1); free(s);\n"
                    f"            return SetToBlobN(result, r, mask, idx);\n        }});\n}}\n")
        _dt, cpp1, marsh = SCALAR_ARG[e]; marsh = marsh.replace("a2", "a1")
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<{cpp1}, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&]({cpp1} a1, string_t b, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Set *s = BlobToSet(b);\n            Set *r = {name}({marsh}, s);\n            free(s);\n"
                f"            return SetToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    if kind.startswith("setcsc:"):  # (Set, by-value scalar param) -> Set (degrees(floatset, bool))
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':')[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2) {{\n"
                f"            Set *s = BlobToSet(a);\n            Set *r = {name}(s, {marsh});\n            free(s);\n"
                f"            return SetToBlob(result, r);\n        }});\n}}\n")
    if kind.startswith("bsc:"):     # (Set, by-value uint64 seed) -> uint64 hash (set_hash_extended)
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':')[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, uint64_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2) {{\n"
                f"            Set *s = BlobToSet(a);\n            uint64_t r = {name}(s, {marsh});\n            free(s);\n"
                f"            return r;\n        }});\n}}\n")
    if kind.startswith("scset:"):   # (scalar, Set) -> bool
        e = kind.split(':')[1]
        if e == "text":
            return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                    f"    EnsureMeosThreadInitialized();\n"
                    f"    BinaryExecutor::Execute<string_t, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
                    f"        [&](string_t a1, string_t b) {{\n"
                    f"            text *t1 = MakeText(a1);\n            Set *s = BlobToSet(b);\n"
                    f"            bool r = {name}(t1, s);\n            {RELEASE}(t1); free(s);\n"
                    f"            return r;\n        }});\n}}\n")
        _dt, cpp1, marsh = SCALAR_ARG[e]; marsh = marsh.replace("a2", "a1")
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<{cpp1}, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&]({cpp1} a1, string_t b) {{\n"
                f"            Set *s = BlobToSet(b);\n            bool r = {name}({marsh}, s);\n            free(s);\n"
                f"            return r;\n        }});\n}}\n")
    if kind == "u_set":             # (Set) -> Set (pointer return; MEOS NULL -> SQL NULL)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Set *s = BlobToSet(in);\n            Set *r = {name}(s);\n            free(s);\n"
                f"            return SetToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    if kind.startswith("u_scalar:"):
        cct, rett, rexpr = byval_ret3(kind.split(':')[1])
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::Execute<string_t, {rett}>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in) {{\n"
                f"            Set *s = BlobToSet(in);\n            {cct} r = {name}(s);\n            free(s);\n"
                f"            return {rexpr};\n        }});\n}}\n")
    if kind.startswith("u_baseval:"):   # (Set) -> base value ptr, as emit_body_unary's baseval
        rb = kind.split(":", 1)[1]
        rb = PTR_RET[rb][1].split("(", 1)[0][:-len("ToBlob")]
        cct = norm(f["returnType"]["canonical"])
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Set *s = BlobToSet(in);\n            {cct} r = {name}(s);\n            free(s);\n"
                f"            return {rb}ToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    if kind == "b_set":             # (Set,Set) -> Set (pointer return; MEOS NULL -> SQL NULL)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, string_t b, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Set *s1 = BlobToSet(a);\n            Set *s2 = BlobToSet(b);\n"
                f"            Set *r = {name}(s1, s2);\n            free(s1); free(s2);\n"
                f"            return SetToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    else:  # b_bool
        inner = (f"            bool r = {name}(s1, s2);\n            free(s1); free(s2);\n            return r;")
        rett = "bool"
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::Execute<string_t, string_t, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t a, string_t b) {{\n"
            f"            Set *s1 = BlobToSet(a);\n            Set *s2 = BlobToSet(b);\n{inner}\n        }});\n}}\n")

# Tcell<T> cell-id base value. A cell id is a type of its own over a width: the catalog states
# its slot as canonical `uint64_t` with `typedef` naming the cell (H3Index, Quadbin, S2CellId),
# and CELL_TYPEDEF names the DuckDB type of each, the UBIGINT-backed cell type its family
# registers. CELL_UINT is the width those slots carry, read from the catalog, so a cell id is
# recognised by the width the catalog states for it and never by a spelling assumed here. A
# per-type cell accessor (th3index_start_value; reg_scope keys the single cell temporal type)
# answers the cell type CELL_BASEVAL names for its temporal type, and #check_cell_slots stops
# the generator when that type is not the one the slot's `typedef` names.
CELL_TYPEDEF = {
    "H3Index": "H3indexTypes::h3index()",
    "Quadbin": "QuadbinTypes::quadbin()",
    "S2CellId": "S2cellTypes::s2cell()",
}
CELL_UINT = {norm(p["canonical"]).replace("*", "").strip() for f in CATALOG["functions"]
             for p in f["params"] + [f["returnType"]] if p.get("typedef") in CELL_TYPEDEF}
CELL_BASEVAL = {
    "H3indexTypes::th3index()": "H3indexTypes::h3index()",
    "QuadbinTypes::tquadbin()": "QuadbinTypes::quadbin()",
    "S2cellTypes::ts2cell()": "S2cellTypes::s2cell()",
}

def shape_emittable(f):
    """Guaranteed-compilable AND correctly-scoped subset, or None.
    To avoid emitting a wrong registration we take only the UNAMBIGUOUS shapes:
      - scalar return (int/int64/double/bool) — correct for any temporal type; OR
      - Temporal return from a GENERIC `temporal_*` transform — preserves temptype,
        so ret==arg type is correct (conversions *_to_t* that CHANGE type are
        excluded here; they need return-type-from-name = a later increment)."""
    if supported(f) is not None:
        return None
    ins, out = classify(f)
    if out is not None or len(ins) != 1:
        return None
    # The operand is a temporal value of any subtype (TEMPORAL_CBASES): a TInstant/TSequence/
    # TSequenceSet operand reads the same blob and is passed cast to its type (#emit_body).
    if base(ins[0]["canonical"]) not in TEMPORAL_CBASES or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    sc = reg_scope(f["name"])
    if sc is None:
        return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    # A `const` temporal-pointer return is a BORROWED pointer into the input (MEOS `_p`/peek
    # accessors, e.g. temporal_max_inst_p) — freeing the input or the result is a use-after-free,
    # and every such peek has an owned non-const sibling with the same @sqlfn (temporal_max_instant).
    # Take only the owned (non-const) return so the body's free(t)+TemporalToBlob stays correct.
    if rb in TEMPORAL_PTR_RET and rn.endswith("*") and "const" not in f["returnType"]["canonical"]:
        return ("temporal", "MD_TEMPORAL")   # ret type resolved per-accessor via ret_temporal_type
    # Tcell<T> cell-id base value: a per-type cell accessor (reg_scope keys the single cell
    # temporal type) returns the collapsed uint64 cell id -> the family's cell DuckDB type
    # (startValue/endValue on th3index -> h3index()). Checked BEFORE the generic by-value
    # scalar branch so a uint64 cell id keeps its cell type (BYVAL_RET now includes uint64
    # for *_hash_extended). See CELL_BASEVAL.
    if rb in CELL_UINT and "*" not in rn and sc[0] == "types" and len(sc[1]) == 1 \
            and sc[1][0] in CELL_BASEVAL:
        return ("cellscalar", CELL_BASEVAL[sc[1][0]])
    if rb in BYVAL_RET and "*" not in rn:
        return ("scalar:" + rb, scalar_ret_duck(f))
    if rb in ("Interval", "text", "char") and rn.endswith("*"):   # owned-pointer scalar return (duration / text / cstring)
        return ("scalar:" + rb, scalar_ret_duck(f))
    # base-value pointer return (Temporal<T> accessor: startValue/endValue -> the family base value,
    # e.g. tcbuffer_start_value -> Cbuffer *). reg_scope keys the per-type MEOS symbol to its own
    # family (tcbuffer_ prefix -> tcbuffer only), so no cross-type over-registration; the owned
    # pointer is marshalled + freed by {Base}ToBlobN. `const` returns are borrowed peeks — excluded.
    if rb in BASEVAL_PTR_RET and rn.endswith("*") and "const" not in f["returnType"]["canonical"]:
        return ("baseval:" + rb, PTR_RET[rb][0])
    # spatial accessor returning a geometry (TSpatial<T>: convexHull -> the family's hull
    # GSERIALIZED). The owned GSERIALIZED marshals to the DuckDB GEOMETRY via the geo helper
    # (inverse of GeometryToGSerialized); reg_scope keys the per-type symbol to its own family.
    if rb == "GSERIALIZED" and rn.endswith("*") and "const" not in f["returnType"]["canonical"]:
        # The geo temporal types carry a HAND geometry-accessor layer (twCentroid/convexHull on
        # tgeompoint/tgeogpoint/tgeometry/tgeography); a bare generated name double-registers
        # against it. Emit only for the non-geo spatial families (tcbuffer, …) whose geometry
        # accessors have no hand reg, until the geo hand layer is retired; a retired group's
        # (meos_geo_accessor) is the geo hand layer's replacement.
        if sc[0] == "types" and set(sc[1]).issubset(set(GEO_ALLTYPES)) and not retired(f):
            return None
        return ("geo", "MobilityDuckGeometryType()")
    return None

def emit_body(f, kind):
    """The unary body of #emit_body_binary's family, with a subtype operand (TInstant */TSequence */
    TSequenceSet *) passed cast to its type -- the operand-side twin of the `subcast` a subtype
    return takes below: the blob reads as a Temporal *, and the MEOS function checks the subtype."""
    src = emit_body_unary(f, kind)
    ob = base(f["params"][0]["canonical"]) if f.get("params") else "Temporal"
    if ob != "Temporal" and ob in TEMPORAL_CBASES:
        src = src.replace(f"{f['name']}(t)", f"{f['name']}(({ob} *) t)")
    return src

def emit_body_unary(f, kind):
    name, sqlfn = f["name"], f["sqlfn"]
    # A concrete subtype return (TInstant */TSequence */TSequenceSet *) upcasts to Temporal *
    # before the uniform temporal marshalling; a plain Temporal * return needs no cast.
    subcast = "" if base(f["returnType"]["canonical"]) == "Temporal" else "(Temporal *) "
    if kind == "temporal":          # (Temporal) -> Temporal (pointer return; MEOS NULL -> SQL NULL)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            Temporal *r = {subcast}{name}(t);\n"
                f"            free(t);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n"
                f"        }});\n}}\n")
    if kind.startswith("baseval:"):   # (Temporal) -> base value ptr (startValue/endValue -> Cbuffer *)
        rb = kind.split(":", 1)[1]    # {Base}ToBlobN owns the free + NULL-safe marshalling
        # The marshaller is the one PTR_RET states for the C type, NULL-safe: PoseChain marshals
        # through PosechainToBlob, which the C type does not spell.
        rb = PTR_RET[rb][1].split("(", 1)[0][:-len("ToBlob")]
        cct = norm(f["returnType"]["canonical"])   # e.g. "Cbuffer *"
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {cct} r = {name}(t);\n"
                f"            free(t);\n"
                f"            return {rb}ToBlobN(result, r, mask, idx);\n"
                f"        }});\n}}\n")
    if kind == "cellscalar":   # (Temporal) -> uint64 cell id -> UBIGINT-backed cell DuckDB type
        # The cell DuckDB type (h3index()/quadbin()/s2cell()) is UBIGINT-backed, so the uint64
        # cell id writes as the uint64_t it is.
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::Execute<string_t, uint64_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in) -> uint64_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            uint64_t r = {name}(t);\n"
                f"            free(t);\n"
                f"            return r;\n"
                f"        }});\n}}\n")
    if kind == "geo":   # (Temporal) -> owned GSERIALIZED -> DuckDB GEOMETRY (freed after marshalling)
        cct = norm(f["returnType"]["canonical"])   # "GSERIALIZED *"
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &state, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {cct} r = {name}(t);\n"
                f"            free(t);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            string_t out = GSerializedToGeometry(r, state, result);\n"
                f"            {RELEASE}(r);\n"
                f"            return out;\n"
                f"        }});\n}}\n")
    cct, rett, rexpr = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, rexpr)
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::{ex}<string_t, {rett}>(args.data[0], result, args.size(),\n"
            f"        [&](string_t in{prm}){ann} {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            {cct} r = {name}(t);\n"
            f"            free(t);\n"
            f"            {ret}\n"
            f"        }});\n}}\n")

# 2nd-arg scalar marshalling for binary Temporal+scalar fns: base -> (duck arg type, cpp type, MEOS-call expr from `a2`)
SCALAR_ARG = {
    "int32_t":     ("LogicalType::INTEGER", "int32_t", "a2"),
    "int64_t":     ("LogicalType::BIGINT",  "int64_t", "a2"),
    "uint64_t":    ("LogicalType::UBIGINT", "uint64_t", "a2"),  # *_hash_extended seed (native unsigned)
    "float":       ("LogicalType::FLOAT",   "float",   "a2"),
    "double":      ("LogicalType::DOUBLE",  "double",  "a2"),
    "bool":        ("LogicalType::BOOLEAN", "bool",    "a2"),
    "TimestampTz": ("LogicalType::TIMESTAMP_TZ", "timestamp_tz_t", "DuckDBToMeosTimestamp(a2).value"),
    "DateADT":     ("LogicalType::DATE", "date_t", "ToMeosDate(a2)"),  # single-expr, no lifecycle
}
# The VARCHAR half of a shape argument, beside SCALAR_ARG's by-value half: a C string, and the
# null-handling enum MEOS itself parses from one. MobilityDB spells the latter `null_handle text`
# (mobilitydb/sql/json/454_tjsonb_jsonfuncs.in.sql), and the public MEOS parser the catalog states
# for it (ENUM_READER, read in main()) does the mapping, so the binding carries no name table.
VARCHAR_ARG = {
    "char":           ("LogicalType::VARCHAR", "string_t", "a2.GetString().c_str()"),
    "nullHandleType": ("LogicalType::VARCHAR", "string_t",
                       "null_handle_type_from_string(a2.GetString().c_str())"),
}
def shape_arg(p):
    """The (duck_type, cpp_local, marshal_expr) triple for a by-value or VARCHAR argument."""
    bb = base(p["canonical"]); nn = norm(p["canonical"])
    if bb in SCALAR_ARG and "*" not in nn:
        return SCALAR_ARG[bb]
    if bb == "nullHandleType" and "*" not in nn:
        return VARCHAR_ARG[bb]
    # any other enum MEOS reads from its name, through the reader the catalog states
    if bb in ENUM_READER and "*" not in nn:
        return ("LogicalType::VARCHAR", "string_t", "%s(a2.GetString().c_str())" % ENUM_READER[bb])
    if bb == "char" and nn.count("*") == 1:
        return VARCHAR_ARG[bb]
    # A duration MEOS reads as `const Interval *`, passed in one expression as SCALAR_ARG's
    # TimestampTz is: MeosIntervalArg converts the DuckDB interval for the length of the call.
    if bb == "Interval" and nn.count("*") == 1:
        return ("LogicalType::INTERVAL", "interval_t", "MeosIntervalArg(a2)")
    return None

def scalar_arg_for(f, p):
    """The SCALAR_ARG triple for a by-value argument, with a cell id typed as its own cell type.

    `SCALAR_ARG["uint64_t"]` is the `*_hash_extended` SEED, a native UBIGINT. A `Tcell<T>`
    cell id is the same C type and a DIFFERENT DuckDB one, and only the function's own
    registration scope separates them — which is what `arg_type` and the out-param branch
    of `shape_binary` already read. Taking the seed's triple for a cell id registers
    `eEq(th3index, UBIGINT)` where the family declares `eEq(th3index, h3index)`, so the
    call no longer resolves. Only the DuckDB type moves; the C local and the marshal
    expression are the seed's, because the value IS a uint64 either way.
    """
    t = shape_arg(p)
    if t is None:
        return None
    if base(p["canonical"]) in CELL_UINT and "*" not in norm(p["canonical"]):
        sc = reg_scope(f["name"])
        if sc and sc[0] == "types" and len(sc[1]) == 1 and sc[1][0] in CELL_BASEVAL:
            # A cell type is a UBIGINT alias, so its vector is uint64_t, the C type of the
            # cell id; the seed's local and marshal expression read it as they are.
            return (CELL_BASEVAL[sc[1][0]], "uint64_t", "a2")
    # A signed integer argument is registered as the SQL type every signature declares for it
    # when that type is no wider than the C one, as #scalar_ret4 registers a numeric return:
    # tbigint_value_n reads its position as an int64 where valueN(tbigint, integer) is declared,
    # and the int32 the registration reads widens into it.
    if base(p["canonical"]) in SQL_INT_WIDTH and "*" not in norm(p["canonical"]):
        names = [q["name"] for q in f.get("params") or []]
        k = names.index(p["name"]) if p["name"] in names else None
        sigs = f.get("sqlSignatures") or []
        decl = {s["args"][k] if k is not None and k < len(s["args"]) else None for s in sigs}
        if len(decl) == 1:
            d = decl.pop()
            if d in SQL_INT_ARG and SQL_INT_WIDTH[d] < SQL_INT_WIDTH[base(p["canonical"])]:
                return SQL_INT_ARG[d]
    return t
# The signed integer widths, by C type and by SQL declaration, and the SCALAR_ARG triple each
# declaration registers.
SQL_INT_WIDTH = {"int32_t": 32, "int64_t": 64, "integer": 32, "bigint": 64}
SQL_INT_ARG = {"integer": SCALAR_ARG["int32_t"], "bigint": SCALAR_ARG["int64_t"]}

def shape_binary(f):
    """Binary Temporal + by-value-scalar shape (BinaryExecutor). Same correctness
    rules as shape_emittable: scalar return OR generic same-type temporal return."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if len(ins) != 2: return None
    if base(ins[0]["canonical"]) != "Temporal" or not norm(ins[0]["canonical"]).endswith("*"): return None
    b2 = base(ins[1]["canonical"]); n2 = norm(ins[1]["canonical"])
    is_text2 = (b2 == "text" and n2.endswith("*"))   # owned text* arg via MakeText
    is_baseptr2 = (b2 in BASEVAL_PTR_IN and n2.endswith("*"))  # base value by pointer (Cbuffer, ...)
    # a duration, as #shape_arg passes it; gated on retired(f) as #shape_outparam is, so the
    # generated form appears where the hand registration of the same signature is deleted
    is_dur2 = (b2 == "Interval" and n2.count("*") == 1 and retired(f))
    # an enum read from its name (setInterp's interpType) and a C string (trgeometrySeq's
    # interpolation), as #shape_arg marshals them, likewise gated on retired(f)
    is_named2 = retired(f) and ((b2 in ENUM_READER and "*" not in n2)
                                or (b2 == "char" and n2.count("*") == 1))
    if not is_text2 and not is_baseptr2 and not is_dur2 and not is_named2 and \
            (b2 not in SCALAR_ARG or "*" in n2):
        return None
    sc = reg_scope(f["name"])
    if sc is None: return None
    if is_text2:
        arg2 = ("LogicalType::VARCHAR", "string_t", "__TEXT__")
    elif is_baseptr2:                                 # marshal via PTR_IN (BlobTo<Base>) + free after
        arg2 = (PTR_IN[b2][0], "string_t", "__PTRFREE__:" + b2)
    else:
        arg2 = scalar_arg_for(f, ins[1])
    if out is not None:
        # Out-param fold: bool <name>(Temporal, <scalar>, <base *out>) -> the folded base value.
        # The inherited Temporal<T> value accessor valueN (meos_temporal_accessor). Only a
        # concrete scalar out-param is folded here; the generic `Datum *` overload (temporal_value_n)
        # drops out (varying per-type return) so exactly the per-type <t>_value_n emit, once each.
        no = norm(out)
        if no == "GSERIALIZED **":                   # an owned geometry (#classify)
            return ("outgeo", "MobilityDuckGeometryType()", arg2)
        if no not in OUTPARAM_LOCAL: return None
        if sc[0] == "types" and sc[1] and len(sc[1]) == 1 and sc[1][0] in CELL_BASEVAL:
            dret = CELL_BASEVAL[sc[1][0]]            # Tcell<T> cell-id base value (h3index/quadbin)
        else:
            dret = OUTPRIM[no]
        return ("outval:" + no, dret, arg2)
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb in TEMPORAL_PTR_RET and rn.endswith("*"):
        return ("temporal", "MD_TEMPORAL", arg2)
    if rb in BYVAL_RET and "*" not in rn:
        return ("scalar:" + rb, scalar_ret_duck(f), arg2)
    if rb in ("Interval", "text", "char") and rn.endswith("*"):   # owned-pointer scalar return
        return ("scalar:" + rb, scalar_ret_duck(f), arg2)
    # an owned geometry (traversedArea(tgeometry, boolean)) in a retired group, as #emit_body
    # returns one for a single temporal operand
    if (retired(f) and rb == "GSERIALIZED" and rn.endswith("*")
            and "const" not in f["returnType"]["canonical"]):
        return ("geo", "MobilityDuckGeometryType()", arg2)
    return None

def emit_body_binary_rev(f, kind, arg2):
    """The body of #emit_body_binary in the commuted order a declared signature states
    (nearestApproachDistance(cbuffer, tcbuffer) over nad_tcbuffer_cbuffer(temp, cb), its
    sqlArgParams reversing the C parameters), as `Gen_<fn>_rev`, as #emit_temporal_box emits its
    commuted body: the executor reads the second operand off the first vector and the temporal off
    the second, and the call keeps the kernel's own order."""
    name, cpp2 = f["name"], arg2[1]
    body = emit_body_binary(f, kind, arg2)
    return (body.replace(f"Gen_{name}(", f"Gen_{name}_rev(", 1)
                .replace(f"<string_t, {cpp2},", f"<{cpp2}, string_t,", 1)
                .replace(f"(string_t in, {cpp2} a2", f"({cpp2} a2, string_t in", 1))

def emit_body_binary(f, kind, arg2):
    name = f["name"]; dt2, cpp2, marsh = arg2
    is_text = (marsh == "__TEXT__")
    is_ptr = marsh.startswith("__PTRFREE__:")   # base value by pointer: marshal via BlobTo<Base>, then free
    if is_text:
        pre, call2, post = "text *a2t = MakeText(a2);\n            ", "a2t", f"{RELEASE}(a2t); "
    elif is_ptr:
        pb = marsh.split(":", 1)[1]
        pre, call2, post = f"{pb} *a2p = {PTR_IN[pb][1] % 'a2'};\n            ", "a2p", "free(a2p); "
    else:
        pre, call2, post = "", marsh, ""
    if kind.startswith("outval:"):  # bool <name>(t, a2, &v) -> the folded base value (valueN); false -> SQL NULL
        loc, exec_cpp = OUTPARAM_LOCAL[kind.split(":", 1)[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, {exec_cpp}>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, ValidityMask &mask, idx_t idx) -> {exec_cpp} {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}{loc} v;\n"
                f"            bool ok = {name}(t, {call2}, &v);\n            {post}free(t);\n"
                f"            if (!ok) {{ mask.SetInvalid(idx); return {exec_cpp}(); }}\n"
                f"            return {OUTPARAM_TAKE.get(kind.split(':', 1)[1], '(' + exec_cpp + ') %s') % 'v'};\n"
                f"        }});\n}}\n")
    subcast = "" if base(f["returnType"]["canonical"]) == "Temporal" else "(Temporal *) "
    if kind == "temporal":          # pointer return -> NULL-safe (MEOS NULL -> SQL NULL)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}Temporal *r = {subcast}{name}(t, {call2});\n            {post}free(t);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n"
                f"        }});\n}}\n")
    if kind == "outgeo":            # bool <name>(t, a2, &gs) -> the owned geometry; false -> SQL NULL
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &state, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}GSERIALIZED *v = NULL;\n"
                f"            bool ok = {name}(t, {call2}, &v);\n            {post}free(t);\n"
                f"            if (!ok || !v) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            string_t out = GSerializedToGeometry(v, state, result);\n"
                f"            {RELEASE}(v);\n"
                f"            return out;\n"
                f"        }});\n}}\n")
    if kind == "geo":               # owned GSERIALIZED return -> DuckDB GEOMETRY, as #emit_body does
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &state, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}GSERIALIZED *r = {name}(t, {call2});\n            {post}free(t);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            string_t out = GSerializedToGeometry(r, state, result);\n"
                f"            {RELEASE}(r);\n"
                f"            return out;\n"
                f"        }});\n}}\n")
    ctype, rett, _rx = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, _rx)
    inner = f"{pre}{ctype} r = {name}(t, {call2});\n            {post}free(t);\n            {ret}"
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::{ex}<string_t, {cpp2}, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t in, {cpp2} a2{prm}){ann} {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            {inner}\n"
            f"        }});\n}}\n")

def shape_ternary(f):
    """Ternary Temporal + 2 by-value scalars (TernaryExecutor). Same correctness rules."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) != 3: return None
    if base(ins[0]["canonical"]) != "Temporal" or not norm(ins[0]["canonical"]).endswith("*"): return None
    a2 = shape_arg(ins[1]); a3 = shape_arg(ins[2])
    # A box as the second argument (atStbox(tgeompoint, stbox, boolean DEFAULT TRUE)), registered
    # as its own type and decoded and freed per row as #emit_body_binary decodes a base value;
    # gated on retired(f) as #shape_binary gates a duration
    b2 = base(ins[1]["canonical"]); n2 = norm(ins[1]["canonical"])
    if a2 is None and b2 in BOX_MARSH and n2.count("*") == 1 and retired(f):
        a2 = (BOX_MARSH[b2][1], "string_t", "__PTRFREE__:" + b2)
    # A set, span or span set the same way (deleteTime(tint, tstzset, boolean DEFAULT TRUE)),
    # registered as the SQL type every signature declares for it (#CONT_SQL_ACC)
    if a2 is None and b2 in CONT_BLOBTO and n2.count("*") == 1 and retired(f):
        t2 = {s["args"][1] for s in f.get("sqlSignatures") or [] if len(s.get("args") or []) > 1}
        acc2 = CONT_SQL_ACC[b2].get(next(iter(t2))) if len(t2) == 1 else None
        if acc2:
            a2 = (acc2, "string_t", "__PTRFREE__:" + b2)
    if a2 is None or a3 is None: return None
    if reg_scope(f["name"]) is None: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    # An owned temporal return of any subtype (TEMPORAL_PTR_RET: stops answers a TSequenceSet *),
    # upcast in the body as #emit_body_unary upcasts a unary one
    if rb in TEMPORAL_PTR_RET and rn.endswith("*") and "const" not in f["returnType"]["canonical"]:
        return ("temporal", "MD_TEMPORAL", a2, a3)
    if rb in BYVAL_RET and "*" not in rn:
        return ("scalar:" + rb, scalar_ret_duck(f), a2, a3)
    # an owned text (asMFJSON(tint, integer, integer)), as #shape_binary answers one
    if retired(f) and rb in ("text", "char") and rn.endswith("*"):
        return ("scalar:" + rb, scalar_ret_duck(f), a2, a3)
    return None

def _arg2_marshal(marsh):
    """(statement before the call, the call's argument, statement after it) for the second
    argument: a pointer is decoded and freed around the call as #emit_body_binary does it,
    any other argument is its marshal expression."""
    if marsh.startswith("__PTRFREE__:"):
        pb = marsh.split(":", 1)[1]
        return (f"{pb} *a2p = {PTR_IN[pb][1] % 'a2'};\n            ", "a2p", "free(a2p); ")
    return ("", marsh, "")

def emit_body_ternary(f, kind, arg2, arg3):
    name = f["name"]; dt2, cpp2, _ = arg2; dt3, cpp3, _ = arg3
    pre, e2, post = _arg2_marshal(arg2[2])
    e3 = arg3[2].replace("a2", "a3")   # SCALAR_ARG marshal is templated on "a2"
    subcast = "" if base(f["returnType"]["canonical"]) == "Temporal" else "(Temporal *) "
    if kind == "temporal":          # ternary -> Temporal (NULL-safe pointer return)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    TernaryExecutor::ExecuteWithNulls<string_t, {cpp2}, {cpp3}, string_t>("
                f"args.data[0], args.data[1], args.data[2], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, {cpp3} a3, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}Temporal *r = {subcast}{name}(t, {e2}, {e3});\n            {post}free(t);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    ctype, rett, _rx = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, _rx)
    inner = f"{pre}{ctype} r = {name}(t, {e2}, {e3});\n            {post}free(t);\n            {ret}"
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    TernaryExecutor::{ex}<string_t, {cpp2}, {cpp3}, {rett}>("
            f"args.data[0], args.data[1], args.data[2], result, args.size(),\n"
            f"        [&](string_t in, {cpp2} a2, {cpp3} a3{prm}){ann} {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            {inner}\n"
            f"        }});\n}}\n")

# A MEOS function whose C signature is WIDER than the SQL surface: the PG wrapper binds some
# parameters to literals (`shape.boundArgs`, e.g. `tjsonbObjectField` binds `astext` to false and
# `tjsonbObjectFieldText` binds it to true over the same kernel), and any parameter the SQL surface
# DOES expose past the first two is a further argument. Each one is a column like the operands, so
# it is read on every row — DuckDB has no quaternary executor, so the body walks the rows over the
# unified format of every column (#_row_frame_open), as #emit_row_out does — and a row where any
# argument is NULL answers NULL, as the STRICT functions MobilityDB declares do.
VARY_ARG = {   # second column: (duck_type, cpp_local, "expr from the local", "cleanup or ''")
    "text":   ("LogicalType::VARCHAR", "string_t", "MakeText(%s)", RELEASE),
    "int32_t": ("LogicalType::INTEGER", "int32_t",  "%s", ""),
    "double": ("LogicalType::DOUBLE",  "double",   "%s", ""),
    "bool":   ("LogicalType::BOOLEAN", "bool",     "%s", ""),
}
SETTING_ARG = {  # trailing column: (duck_type, cpp_type, vector type, "expr from the vector value")
    "bool":           ("LogicalType::BOOLEAN", "bool",     "bool",     "%s"),
    "int32_t":        ("LogicalType::INTEGER", "int32_t",  "int32_t",  "%s"),
    "double":         ("LogicalType::DOUBLE",  "double",   "double",   "%s"),
    "nullHandleType": ("LogicalType::VARCHAR", "nullHandleType", "string_t",
                       "null_handle_type_from_string(%s.GetString().c_str())"),
}
def _vary(p):
    b = base(p["canonical"]); n = norm(p["canonical"])
    if b == "text" and n.endswith("*"): return VARY_ARG["text"]
    if b in VARY_ARG and b != "text" and "*" not in n: return VARY_ARG[b]
    # A value the binding registers as its own BLOB type (jsonpath, cbuffer, …) arrives as a
    # string_t and marshals through the same helper every other shape uses for it.
    if b in PTR_IN and n.endswith("*") and n.count("*") == 1:
        dt, expr = PTR_IN[b]
        if dt != "MD_TEMPORAL":
            return (dt, "string_t", expr, "free")
    # Any other by-value scalar the shapes already marshal — a timestamp and a date carry a
    # conversion, which is why they are read from SCALAR_ARG rather than assumed to pass through.
    if b in SCALAR_ARG and "*" not in n:
        dt, cpp, expr = SCALAR_ARG[b]
        return (dt, cpp, expr.replace("a2", "%s"), "")
    return None

# A further argument that is a POINTER: read on its row and freed after the call.
def _const_ptr(p):
    b = base(p["canonical"]); n = norm(p["canonical"])
    if b in PTR_IN and n.endswith("*") and n.count("*") == 1:
        dt, expr = PTR_IN[b]
        if dt != "MD_TEMPORAL":
            return (dt, b, expr)
    return None

# ── the tail a shape carries after its leading operands ────────────────────────────────
# A MEOS parameter past the leading operands is one of three things, and both shapes below
# read them the same way: a literal the PG wrapper binds (`shape.boundArgs`), a by-value
# per-call setting, or a pointer-valued one. Keeping the reading in one place is what lets a
# new argument kind reach every shape at once.
def _build_tail(params, bound):
    """[(kind, payload)] for the parameters after the leading operands, or None if one of
    them is a kind no shape can carry."""
    tail = []
    for p in params:
        nm = p.get("name")
        if nm in bound:
            tail.append(("lit", bound[nm])); continue
        st = SETTING_ARG.get(base(p["canonical"])) if "*" not in norm(p["canonical"]) else None
        if st is not None:
            tail.append(("col", st)); continue
        pt = _const_ptr(p)
        if pt is None: return None
        tail.append(("ptr", pt))
    return tail

def _tail_sig(tail):
    """The DuckDB types the tail exposes — a bound literal is emitted, never exposed."""
    return [st[0] for k, st in tail if k in ("col", "ptr")]

def _row_get(cpp, col):
    """The value of column `col` on the current row, read from its unified format."""
    return f"UnifiedVectorFormat::GetData<{cpp}>(u[{col}])[ri[{col}]]"

def _emit_tail_rows(L, tail, col=2):
    """Append the reads of `tail` on the current row to `L`; answer (call arguments, pointers
    to free after the call). A further argument is a column like the operands, so it is read on
    every row rather than once for the chunk."""
    call, frees = [], []
    for kindi, payload in tail:
        if kindi == "lit":
            call.append(payload); continue
        if kindi == "ptr":
            _d, cbase_, marshal = payload
            L.append(f"            {cbase_} *c{col} = {marshal % _row_get('string_t', col)};")
            frees.append(f"{release_of(marshal)}(c{col})")
        else:
            _d, ctype, cpp, cexpr = payload
            L.append(f"            {ctype} c{col} = {cexpr % _row_get(cpp, col)};")
        call.append(f"c{col}")
        col += 1
    return call, frees

def _row_frame_open(L, k, rett):
    """Open the walk over the rows of a body with `k` argument columns, as #emit_row_out walks
    them: a row where any argument is NULL answers NULL, and the lines that follow, up to
    #_close_body, compute the value of one row and `return` it, writing `mask` and `idx`."""
    L += [f"    const idx_t rows = args.size();",
          f"    UnifiedVectorFormat u[{k}];",
          f"    for (idx_t c = 0; c < {k}; c++) args.data[c].ToUnifiedFormat(rows, u[c]);",
          "    result.SetVectorType(VectorType::FLAT_VECTOR);",
          f"    auto out = FlatVector::GetData<{rett}>(result);",
          "    auto &mask = FlatVector::Validity(result);",
          "    for (idx_t idx = 0; idx < rows; idx++) {",
          f"        idx_t ri[{k}];",
          "        bool valid = true;",
          f"        for (idx_t c = 0; c < {k}; c++) {{",
          "            ri[c] = u[c].sel->get_index(idx);",
          "            valid = valid && u[c].validity.RowIsValid(ri[c]);",
          "        }",
          "        if (!valid) { mask.SetInvalid(idx); continue; }",
          f"        out[idx] = [&]() -> {rett} {{"]

def _close_body(L):
    """Close the walk over the rows, then the function."""
    L += ["        }();", "    }", "}", ""]
    return "\n".join(L)

def release_of(marshal):
    """The function freeing the block the marshalling `marshal` of a pointer argument answers:
    free for a BlobTo<stem> copy, the binding's own block (#image_marshallers), and #RELEASE,
    the release the catalog states, for every other one, a value a MEOS function returns
    (#GeometryToGSerialized, MakeText, GeogFromGeometry)."""
    return "free" if marshal.lstrip("( ").startswith("BlobTo") else RELEASE

def _frees(frees):
    """The calls freeing the pointer arguments, each item a call #release_of names."""
    return "".join(f" {x};" for x in frees)

def shape_bound_tail(f):
    """(Temporal *, varying, <bound literals and per-call settings...>) -> Temporal *.

    The SQL surface is `sqlSignatures.args`; every C parameter the wrapper binds is emitted as
    its literal rather than exposed. Exposing a bound parameter would publish a signature
    MobilityDB does not declare."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) < 4: return None
    if base(ins[0]["canonical"]) != "Temporal" or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    bound = ((f.get("shape") or {}).get("boundArgs") or {})
    if not bound: return None            # without the literal the tail cannot be emitted
    v = _vary(ins[1])
    if v is None: return None
    tail = _build_tail(ins[2:], bound)
    if tail is None: return None
    if not any(k == "col" for k, _ in tail): return None
    if reg_scope(f["name"]) is None: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if not (rb == "Temporal" and rn.endswith("*")): return None
    # the registered signature is the type, the varying arg, then each exposed setting
    sig = [v[0]] + _tail_sig(tail)
    return ("temporal", "MD_TEMPORAL", v, tail, sig)

def emit_body_bound_tail(f, kind, vary, tail, sig):
    name = f["name"]
    _dt, cpp2, expr2, cleanup = vary
    L = [f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{",
         "    EnsureMeosThreadInitialized();"]
    _row_frame_open(L, len(sig) + 1, "string_t")
    L += [f"            Temporal *t = BlobToTemporal({_row_get('string_t', 0)});",
          f"            {cpp2} a2 = {_row_get(cpp2, 1)};"]
    call, frees = _emit_tail_rows(L, tail)
    tailargs = "".join(", " + a for a in call)
    lead = expr2 % "a2"
    if cleanup:
        L += [f"            auto p2 = {lead};",
              f"            Temporal *r = {name}(t, p2{tailargs});",
              f"            free(t); {cleanup}(p2);{_frees(frees)}"]
    else:
        L += [f"            Temporal *r = {name}(t, {lead}{tailargs});",
              f"            free(t);{_frees(frees)}"]
    L += ["            return TemporalToBlobN(result, r, mask, idx);"]
    return _close_body(L)

def shape_text_array(f):
    """(Temporal *, text **elems, int count, <bound literals and settings...>) -> Temporal *,
    and the same over a set or a base value (Set *, Jsonb *).

    A `text **` and the `int` that follows it are ONE SQL argument — MobilityDB declares
    `text[]` (`sqlSignatures.args`), so DuckDB registers LIST(VARCHAR) and the count is
    supplied by the list's own length rather than exposed."""
    ins, out = classify(f)
    if out is not None or len(ins) < 3: return None
    # The path array reads the same over a SET and a base value as over a temporal —
    # MobilityDB declares `jsonbsetExtractPath(jsonbset, text[], text)` and
    # `jsonbSet(jsonb, text[], jsonb, boolean)` beside `tjsonbExtractPath(tjsonb, ...)` —
    # so the operand family is what varies, not the shape. A set scopes through
    # set_reg_scope (`jsonbset_*` -> SetTypes::jsonbset()), which is a different map from the
    # temporal reg_scope: reg_scope answers None for EVERY `jsonbset_*` name, including the
    # ones the set shapes already emit, so reading it for a set operand rejects the family.
    # A base value scopes to its own type (PTR_IN), as #shape_baseval_scalar registers it.
    ob = base(ins[0]["canonical"])
    if ob not in ("Temporal", "Set") and ob not in BASEVAL_PTR_IN:
        return None
    if not norm(ins[0]["canonical"]).endswith("*"):
        return None
    # `base()` answers the sentinel for a double pointer, so the test reads the normalised
    # spelling: a `text **` is the path/keys array MobilityDB declares as `text[]`.
    if norm(ins[1]["canonical"]).replace(" ", "") != "text**":
        return None
    if not (base(ins[2]["canonical"]) == "int32_t" and "*" not in norm(ins[2]["canonical"])):
        return None
    sigs = f.get("sqlSignatures") or []
    if not any("text[]" in (sg.get("args") or []) for sg in sigs):
        return None                      # the SQL surface is the SoT for the pairing
    # A trailing argument with an SQL default (jsonbSet's create_missing, jsonbInsert's after,
    # tjsonbExtractPath's null_handle) gives a shorter form this shape cannot register; over a
    # temporal or a base value the function goes to #shape_sig_call, whose #sig_call_forms
    # registers every form the defaults allow, as it does for jsonbSetLax. #shape_sig_call
    # reads no set operand, so a set keeps its full form here.
    if ob != "Set" and \
            any(d is not None for sg in sigs for d in (sg.get("argDefaults") or [])):
        return None
    # A kernel whose signatures name MORE THAN ONE SQL function is the shared generic behind a
    # family (`tjsonb_exists_array` carries both tjsonbExistsAny and tjsonbExistsAll, selected by
    # the `any` flag it binds). Each of those names has its own dedicated kernel, so registering
    # the generic too would register one DuckDB signature twice — which the extension refuses at
    # LOAD, on a green build.
    if len({sg.get("sqlName") for sg in sigs if sg.get("sqlName")}) > 1:
        return None
    bound = ((f.get("shape") or {}).get("boundArgs") or {})
    tail = _build_tail(ins[3:], bound)
    if tail is None: return None
    if ob in ("Temporal", "Set") and \
            (set_reg_scope if ob == "Set" else reg_scope)(f["name"]) is None:
        return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    # The operand family and the result family are the same one: a set path operation answers a
    # set (`jsonbset_extract_path` -> `Set *`), a temporal one a temporal, a base value its own
    # type (`jsonb_set` -> `Jsonb *`). Accepting a crossed pair would emit a body marshalling the
    # result through the wrong `*ToBlobN`.
    if not (rb == ob and rn.endswith("*")): return None
    if ob in BASEVAL_PTR_IN and ob not in PTR_RET: return None
    sig = ["LogicalType::LIST(LogicalType::VARCHAR)"] + _tail_sig(tail)
    if ob in BASEVAL_PTR_IN:
        return ("base:" + ob, PTR_RET[ob][0], tail, sig)
    # `MD_SET` is the set counterpart of the `MD_TEMPORAL` sentinel: the registration resolves it
    # per registered accessor, so the result reads as `jsonbset` rather than the raw BLOB the
    # value travels in. Registering the storage type instead builds green and passes the suite
    # while `asText(jsonbsetExtractPath(...))` answers "No function matches asText(BLOB)".
    return (("set", "MD_SET") if ob == "Set" else ("temporal", "MD_TEMPORAL")) + (tail, sig)

def text_array_default_forms(f, tail):
    """[(tail, sig)] for each shorter form a #shape_text_array function's trailing SQL defaults
    allow, the omitted arguments passing the literals their defaults name (#sig_call_literal), as
    #sig_call_forms states them for a function #shape_sig_call registers; [] otherwise."""
    ins, _out = classify(f)
    params = ins[3:]
    bound = ((f.get("shape") or {}).get("boundArgs") or {})
    exposed = [i for i, p in enumerate(params) if p.get("name") not in bound]
    sigs = [s for s in f.get("sqlSignatures") or [] if "text[]" in (s.get("args") or [])]
    if len(sigs) != 1:
        return []
    defs = sigs[0].get("argDefaults") or []
    if len(defs) != len(sigs[0]["args"]) or len(defs) != 2 + len(exposed):
        return []
    forms, cur = [], list(tail)
    for j in range(len(exposed) - 1, -1, -1):
        d = defs[2 + j]
        if d is None:
            break
        lit = sig_call_literal(params[exposed[j]], d)
        if lit is None:
            break
        cur = list(cur)
        cur[exposed[j]] = ("lit", lit)
        forms.append((cur, ["LogicalType::LIST(LogicalType::VARCHAR)"] + _tail_sig(cur)))
    return forms

def emit_body_text_array(f, kind, tail, sig, sfx=""):
    name = f["name"]
    L = [f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{",
         "    EnsureMeosThreadInitialized();",
         "    auto &lst = args.data[1]; lst.Flatten(args.size());",
         "    auto &child = ListVector::GetEntry(lst);",
         "    child.Flatten(ListVector::GetListSize(lst));"]
    # The operand and result marshal through the family the shape resolved: a set reads with
    # BlobToSet and answers through SetToBlobN, a temporal with BlobToTemporal/TemporalToBlobN,
    # a base value with its own PTR_IN reader and {Base}ToBlobN (BlobToJsonb/JsonbToBlobN).
    if kind.startswith("base:"):
        ctype = kind.split(":", 1)[1]
        blob_in = PTR_IN[ctype][1].split("(", 1)[0]
        blob_out = PTR_RET[ctype][1].split("(", 1)[0] + "N"
    else:
        ctype, blob_in, blob_out = (("Set", "BlobToSet", "SetToBlobN") if kind == "set"
                                    else ("Temporal", "BlobToTemporal", "TemporalToBlobN"))
    _row_frame_open(L, len(sig) + 1, "string_t")
    L += [f"            {ctype} *t = {blob_in}({_row_get('string_t', 0)});",
          "            int n = 0;",
          f"            text **elems = ListToTextArr(child, {_row_get('list_entry_t', 1)}, &n);"]
    call, frees = _emit_tail_rows(L, tail)
    tailargs = "".join(", " + a for a in call)
    L += [f"            {ctype} *r = {name}(t, elems, n{tailargs});",
          f"            free(t); FreeTextArr(elems, n);{_frees(frees)}",
          f"            return {blob_out}(result, r, mask, idx);"]
    return _close_body(L)

def shape_outparam(f):
    """(Temporal *, [varying], <settings...>) with a trailing out-parameter -> that value.

    MEOS hands an owned result back through a trailing pointer beside a bool saying whether
    there is one, so the SQL surface is the value and the false answer is SQL NULL.

    Gated on retired(f): the hand layer registers these accessors today, so the generated form
    appears exactly where the hand one is deleted and the two never both register a name."""
    if not retired(f): return None
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is None or not ins: return None
    rt = ret_type(f, out)
    if rt is None: return None
    dret, kind = rt
    if kind not in ("outprim", "outptr"): return None
    if base(ins[0]["canonical"]) != "Temporal" or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    bound = ((f.get("shape") or {}).get("boundArgs") or {})
    rest, v = ins[1:], None
    if rest and rest[0].get("name") not in bound:
        v = _vary(rest[0])
        if v is not None: rest = rest[1:]
    tail = _build_tail(rest, bound)
    if tail is None: return None
    if reg_scope(f["name"]) is None: return None
    sig = ([v[0]] if v else []) + _tail_sig(tail)
    return ("outparam", dret, kind, v, tail, sig, out)

def shape_cont_outparam(f):
    """([argument marshals], registration type, out local, executor type) for a retired group's
    set, span or span set followed by by-value arguments, handing its value back through a
    trailing scalar out-parameter (valueN(intset, integer), dateN(datespanset, integer)): the
    container counterpart of #shape_outparam, the false answer SQL NULL. None otherwise."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    if supported(f) is not None:
        return None
    ins, out = classify(f)
    if out is None or not ins or cont_out_ret4(f, out) is None:
        return None
    if base(ins[0]["canonical"]) not in CONT_BLOBTO or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    tail = [shape_arg(p) for p in ins[1:]]
    if None in tail:
        return None
    dt, cloc, cpp, _give = cont_out_ret4(f, out)
    return (tail, dt, cloc, cpp, out)

def cont_out_ret4(f, out):
    """(registration LogicalType, out local C type, executor type, C++ expression giving the value
    in `o`) for the out-parameter of #shape_cont_outparam, or None: ONE decision both the shape and
    #emit_cont_outparam read, as #outprim_ret3 is for a scalar. A scalar is its #outprim_ret3
    triple; the base value of another family (valueN(cbufferset, integer) -> Cbuffer **) is the
    pointer #emit_body_outparam's outptr arm hands back, marshalled and freed by PTR_RET."""
    n = norm(out)
    if n in OUTPRIM:
        dt, cloc, cpp = outprim_ret3(f, out)
        # a cell id handed back (valueN(quadbinset, integer)) is the cell type its signature
        # declares, UBIGINT-backed, as #shape_static_cell types the start and end values
        if base(out) in CELL_UINT and f.get("sqlReturnType") in CELL_SQL:
            dt = CELL_SQL[f["sqlReturnType"]]
        return (dt, cloc, cpp, OUTPARAM_TAKE.get(n, f"({cpp}) %s") % "o")
    ob = outptr_base(out)
    if ob in BASEVAL_PTR_RET:
        return (PTR_RET[ob][0], f"{ob} *", "string_t", PTR_RET[ob][1] % "o")
    # an owned geometry handed back (valueN(geomset, integer)), written as the GEOMETRY a
    # geometry result is (#static_cell_ret) and freed by #emit_cont_outparam
    if n == "GSERIALIZED **":
        return ("MobilityDuckGeometryType()", "GSERIALIZED *", "string_t",
                "GSerializedToGeometry(o, state, result)")
    return None

def emit_cont_outparam(f, tail, cloc, cpp, out):
    """The per-row body of #shape_cont_outparam, read as #emit_nary_scalars reads its operands,
    the value returned as #emit_body_outparam returns an out-parameter (OUTPARAM_TAKE)."""
    name = f["name"]; n = 1 + len(tail)
    cb = base(classify(f)[0][0]["canonical"])
    give = cont_out_ret4(f, out)[3]
    geo = norm(out) == "GSERIALIZED **"
    state = "state" if geo else ""
    L = [f"static void Gen_{name}(DataChunk &args, ExpressionState &{state}, Vector &result) {{",
         "    EnsureMeosThreadInitialized();",
         "    const idx_t rows = args.size();",
         f"    for (idx_t c = 0; c < {n}; c++) args.data[c].Flatten(rows);",
         "    auto in0 = FlatVector::GetData<string_t>(args.data[0]);"]
    for k, (_dt, c, _m) in enumerate(tail, start=1):
        L.append(f"    auto in{k} = FlatVector::GetData<{c}>(args.data[{k}]);")
    L += [f"    auto out = FlatVector::GetData<{cpp}>(result);",
          "    auto &outv = FlatVector::Validity(result);",
          "    for (idx_t i = 0; i < rows; i++) {",
          "        bool valid = true;",
          f"        for (idx_t c = 0; c < {n}; c++)",
          "            if (!FlatVector::Validity(args.data[c]).RowIsValid(i)) { valid = false; break; }",
          "        if (!valid) { outv.SetInvalid(i); continue; }",
          f"        {cb} *x0 = {CONT_BLOBTO[cb]}(in0[i]);",
          f"        {cloc} o = ({cloc}) 0;"]
    call = ", ".join(["x0"] + [m.replace("a2", f"in{k}[i]") for k, (_d, _c, m) in enumerate(tail, start=1)]
                     + ["&o"])
    L += [f"        bool ok = {name}({call});",
          "        free(x0);",
          "        if (!ok) { outv.SetInvalid(i); continue; }",
          f"        out[i] = {give};"]
    if geo:
        L.append(f"        {RELEASE}(o);")
    L += ["    }",
          "    if (rows == 1) result.SetVectorType(VectorType::CONSTANT_VECTOR);",
          "}", ""]
    return "\n".join(L)

def emit_body_outparam(f, dret, kind, vary, tail, sig, out_canon):
    name = f["name"]
    L = [f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{",
         "    EnsureMeosThreadInitialized();"]
    if kind == "outptr":
        ob = base(out_canon) if base(out_canon) in PTR_RET else outptr_base(out_canon)
        decl, rett = f"{ob} *o = NULL;", "string_t"
        give, empty = "return %s;" % (PTR_RET[ob][1] % "o"), "return string_t();"
    else:
        _dt, cloc, cpp = outprim_ret3(f, out_canon)   # paired with ret_type by construction
        decl, rett = f"{cloc} o = ({cloc}) 0;", cpp
        give = "return %s;" % (OUTPARAM_TAKE.get(norm(out_canon), f"({cpp}) %s") % "o")
        empty = f"return {cpp}();"
    _row_frame_open(L, len(sig) + 1, rett)
    L += [f"            Temporal *t = BlobToTemporal({_row_get('string_t', 0)});"]
    if vary:
        _dt, cpp2, expr2, cleanup = vary
        lead = expr2 % "a2"
        L += [f"            {cpp2} a2 = {_row_get(cpp2, 1)};"]
    else:
        lead, cleanup = None, ""
    call, frees = _emit_tail_rows(L, tail, col=(2 if vary else 1))
    tailargs = "".join(", " + a for a in call)
    L += [f"            {decl}"]
    if vary and cleanup:
        L += [f"            auto p2 = {lead};",
              f"            bool ok = {name}(t, p2{tailargs}, &o);",
              f"            free(t); {cleanup}(p2);{_frees(frees)}"]
    elif vary:
        L += [f"            bool ok = {name}(t, {lead}{tailargs}, &o);",
              f"            free(t);{_frees(frees)}"]
    else:
        L += [f"            bool ok = {name}(t{tailargs}, &o);", f"            free(t);{_frees(frees)}"]
    L += [f"            if (! ok) {{ mask.SetInvalid(idx); {empty} }}",
          f"            {give}"]
    return _close_body(L)

def shape_binary_tt(f):
    """Binary Temporal + Temporal (both via BlobToTemporal) — the big 2-arg shape
    (comparisons, boolean ops, distance, etc.). Both args same temporal type."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) != 2: return None
    if not all(base(p["canonical"]) == "Temporal" and norm(p["canonical"]).endswith("*") for p in ins):
        return None
    if reg_scope(f["name"]) is None: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb == "Temporal" and rn.endswith("*"):
        return ("temporal", "MD_TEMPORAL")
    if rb in BYVAL_RET and "*" not in rn:
        return ("scalar:" + rb, scalar_ret_duck(f))
    # A retired group's pair also answers an instant (nearestApproachInstant) and an owned
    # geometry (shortestLine), as #emit_body answers them for one temporal operand
    if retired(f) and rn.endswith("*") and "const" not in f["returnType"]["canonical"]:
        if rb == "TInstant":
            return ("temporal", "MD_TEMPORAL")
        if rb == "GSERIALIZED":
            return ("geo", "MobilityDuckGeometryType()")
    return None

def emit_binary_tt(f, kind, rev=False, dflt=None):
    """The body of a temporal pair. `rev` reads the operands off the vectors in the commuted
    order a declared signature states (its sqlArgParams reverse the C parameters), emitted as
    `Gen_<fn>_rev` beside `Gen_<fn>`; both make the same call. `dflt` is the C++ literal of a
    trailing SQL default, the shorter call of a pair with a third argument (insert(tint, tint)
    for insert(tint, tint, connect boolean DEFAULT TRUE)), emitted as `Gen_<fn>_d` as
    #emit_defaulted_ternary emits the shorter call of a ternary."""
    name = f["name"]
    sfx = "_rev" if rev else ("_d" if dflt is not None else "")
    tail = "" if dflt is None else ", " + dflt
    call = f"{name}(t2, t1{tail})" if rev else f"{name}(t1, t2{tail})"
    if kind == "temporal":          # (Temporal,Temporal) -> Temporal (NULL-safe pointer return)
        return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in1, string_t in2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t1 = BlobToTemporal(in1);\n            Temporal *t2 = BlobToTemporal(in2);\n"
                f"            Temporal *r = (Temporal *) {call};\n            free(t1); free(t2);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    if kind == "geo":               # (Temporal,Temporal) -> owned GSERIALIZED -> DuckDB GEOMETRY
        return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &state, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in1, string_t in2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t1 = BlobToTemporal(in1);\n            Temporal *t2 = BlobToTemporal(in2);\n"
                f"            GSERIALIZED *r = {call};\n            free(t1); free(t2);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            string_t out = GSerializedToGeometry(r, state, result);\n"
                f"            {RELEASE}(r);\n"
                f"            return out;\n        }});\n}}\n")
    ctype, rett, _rx = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, _rx)
    inner = f"{ctype} r = {call};\n            free(t1); free(t2);\n            {ret}"
    return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::{ex}<string_t, string_t, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t in1, string_t in2{prm}){ann} {{\n"
            f"            Temporal *t1 = BlobToTemporal(in1);\n"
            f"            Temporal *t2 = BlobToTemporal(in2);\n"
            f"            {inner}\n"
            f"        }});\n}}\n")

def shape_binary_tt_scalar(f):
    """Two Temporal blobs + one trailing by-value scalar (TernaryExecutor over two
    Temporal args and a scalar). E.g. temporal_lcss_distance(Temporal,Temporal,double)
    — the similarity distance with a threshold. Same correctness rules as binary_tt."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) != 3: return None
    if not all(base(ins[i]["canonical"]) == "Temporal" and norm(ins[i]["canonical"]).endswith("*")
               for i in (0, 1)):
        return None
    b3 = base(ins[2]["canonical"])
    if "*" in norm(ins[2]["canonical"]): return None
    # a retired group's third argument may also be an enum read from its name (#shape_arg)
    a3 = SCALAR_ARG.get(b3) or (shape_arg(ins[2]) if retired(f) and b3 in ENUM_READER else None)
    if a3 is None: return None
    if reg_scope(f["name"]) is None: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb == "Temporal" and rn.endswith("*"):
        return ("temporal", "MD_TEMPORAL", a3)
    if rb in BYVAL_RET and "*" not in rn:
        return ("scalar:" + rb, scalar_ret_duck(f), a3)
    return None

def emit_binary_tt_scalar(f, kind, arg3):
    name = f["name"]; dt3, cpp3, e3 = arg3     # SCALAR_ARG marshal is templated on "a2"
    if kind == "temporal":          # (Temporal,Temporal,scalar) -> Temporal (NULL-safe)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    TernaryExecutor::ExecuteWithNulls<string_t, string_t, {cpp3}, string_t>("
                f"args.data[0], args.data[1], args.data[2], result, args.size(),\n"
                f"        [&](string_t in1, string_t in2, {cpp3} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t1 = BlobToTemporal(in1);\n            Temporal *t2 = BlobToTemporal(in2);\n"
                f"            Temporal *r = {name}(t1, t2, {e3});\n            free(t1); free(t2);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    ctype, rett, _rx = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, _rx)
    inner = f"{ctype} r = {name}(t1, t2, {e3});\n            free(t1); free(t2);\n            {ret}"
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    TernaryExecutor::{ex}<string_t, string_t, {cpp3}, {rett}>("
            f"args.data[0], args.data[1], args.data[2], result, args.size(),\n"
            f"        [&](string_t in1, string_t in2, {cpp3} a2{prm}){ann} {{\n"
            f"            Temporal *t1 = BlobToTemporal(in1);\n"
            f"            Temporal *t2 = BlobToTemporal(in2);\n"
            f"            {inner}\n"
            f"        }});\n}}\n")

def shape_geo_temporal(f):
    """Geometry-argument spatial relationships: one Temporal blob + one GSERIALIZED
    (geometry) blob, optional trailing double. The geometry is marshalled
    GeometryToGSerialized(blob, tspatial_srid(t)) — its SRID comes from the sibling
    temporal arg. Covers the
    geo spatial relationships eContains/eIntersects/eDwithin/... (group *_rel_ever: MEOS
    `int` tri-state, ret<0 -> SQL NULL, else BOOLEAN) and tContains/tIntersects/tDwithin/...
    (group *_rel_temp: Temporal tbool). supported() rejects the GSERIALIZED arg, so the
    non-arg eligibility checks are applied directly here."""
    name = f["name"]
    if name.startswith("meos_internal") or (f.get("group") or "").startswith("meos_internal"):
        return None
    if not f.get("sqlfn") or type_support_name(f.get("sqlfn")):
        return None
    if unregistered_family_ref(name) is not None:
        return None
    ins, out = classify(f)
    if out is not None or len(ins) not in (2, 3):
        return None
    bs = [base(p["canonical"]) for p in ins]
    # first two args = exactly one Temporal* and one GSERIALIZED* (either order), both ptrs
    if sorted(bs[:2]) != ["GSERIALIZED", "Temporal"]:
        return None
    if not all(norm(ins[i]["canonical"]).endswith("*") for i in (0, 1)):
        return None
    # The SQL operand order, when the catalog states one, OVERRIDES the C parameter order: the
    # wrapper, not the kernel, decides what the surface looks like (sig_geo_first).
    geo_first = (bs[0] == "GSERIALIZED")
    _declared_first = sig_geo_first(f)
    if _declared_first is not None:
        geo_first = _declared_first
    has_dbl = len(ins) == 3
    if has_dbl and (base(ins[2]["canonical"]) != "double" or "*" in norm(ins[2]["canonical"])):
        return None
    # A geo spatial-RELATIONSHIP backing (group *_rel_ever / *_rel_temp) is admitted even when
    # the name heuristic leaves it unscoped: the point-specific _tpoint_geo touches carry no
    # reg_scope token (etouches_tpoint_geo -> None), yet they are the correct trajectory-based
    # backing for temporal points. Its exact per-type scope comes from the catalog sqlSignatures
    # in gen_cpp (sig_declared_accs), not this heuristic.
    if reg_scope(name) is None and not re.search(r'_rel_(ever|temp)$', f.get("group") or ""):
        return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb == "Temporal" and rn.endswith("*"):
        return ("temporal", "MD_TEMPORAL", geo_first, has_dbl)
    if rb == "int32_t" and "*" not in rn:      # ea tri-state -> nullable BOOLEAN
        return ("scalar", scalar_ret_duck(f), geo_first, has_dbl)
    # A retired group's geometry pair also answers a distance (nearestApproachDistance), an
    # instant (nearestApproachInstant) and an owned geometry (shortestLine)
    if retired(f):
        if rb == "double" and "*" not in rn:
            return ("double", scalar_ret_duck(f), geo_first, has_dbl)
        if rn.endswith("*") and "const" not in f["returnType"]["canonical"]:
            if rb == "TInstant":
                return ("temporal", "MD_TEMPORAL", geo_first, has_dbl)
            if rb == "GSERIALIZED":
                return ("geo", "MobilityDuckGeometryType()", geo_first, has_dbl)
    return None

def emit_geo_temporal(f, kind, geo_first, has_dbl, suffix=""):
    name = f["name"]
    # TWO INDEPENDENT ORDERS. `geo_first` is the SQL one — which vector the registration binds to
    # which operand, so the lambda reads its arguments in it. The MEOS call keeps the KERNEL's own
    # parameter order, a separate fact and the only one the C signature admits: where the wrapper
    # swaps (tpose_apply_geo takes the temporal first and backs applyPose(geometry, tpose)) the two
    # differ, and driving both from one flag passes a GSERIALIZED * where a Temporal * is expected.
    ins, _out = classify(f)
    c_geo_first = base(ins[0]["canonical"]) == "GSERIALIZED"
    decl = "string_t in_g, string_t in_t" if geo_first else "string_t in_t, string_t in_g"
    call_args = "gs, t" if c_geo_first else "t, gs"
    # When the temporal operand is geodetic, coerce the geometry to geography so the
    # planar/geodetic flags + bbox match before the MEOS call (MEOS correctly errors on a
    # mixed planar/geodetic pair). DuckDB has a single GEOMETRY type, so this cross-argument
    # coercion is the binding's job; the SRID likewise comes from the sibling temporal.
    # A geometry whose type states a CRS is read in its SRID, which MEOS tests against the
    # temporal's (GeometryCrsSrid); one stating none takes the temporal's
    marshal = ("            Temporal *t = BlobToTemporal(in_t);\n"
               "            GSERIALIZED *gs = GeometryToGSerialized(in_g, crs_g ? crs_g : tspatial_srid(t));\n"
               "            if (MEOS_FLAGS_GET_GEODETIC(t->flags)) {\n"
               "                GSERIALIZED *gs_geog = geom_to_geog(gs);\n"
               f"                {RELEASE}(gs); gs = gs_geog;\n"
               "            }\n")
    freeing = f"            free(t); {RELEASE}(gs);\n"
    if has_dbl:               # (Temporal,geometry,double) or (geometry,Temporal,double)
        exec_head = ("TernaryExecutor::ExecuteWithNulls<string_t, string_t, double, {ret}>("
                     "args.data[0], args.data[1], args.data[2], result, args.size(),")
        lam_decl = decl + ", double d, ValidityMask &mask, idx_t idx"
        call = f"{name}({call_args}, d)"
    else:                     # (Temporal,geometry) or (geometry,Temporal)
        exec_head = ("BinaryExecutor::ExecuteWithNulls<string_t, string_t, {ret}>("
                     "args.data[0], args.data[1], result, args.size(),")
        lam_decl = decl + ", ValidityMask &mask, idx_t idx"
        call = f"{name}({call_args})"
    state = ""
    if kind == "temporal":    # -> Temporal tbool (NULL-safe pointer return)
        head = exec_head.format(ret="string_t"); rett = "string_t"
        body = (f"            Temporal *r = (Temporal *) {call};\n{freeing}"
                f"            return TemporalToBlobN(result, r, mask, idx);\n")
    elif kind == "geo":       # -> owned GSERIALIZED -> DuckDB GEOMETRY, as #emit_body marshals it
        head = exec_head.format(ret="string_t"); rett = "string_t"; state = "state"
        body = (f"            GSERIALIZED *r = {call};\n{freeing}"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            string_t out = GSerializedToGeometry(r, state, result);\n"
                f"            {RELEASE}(r);\n"
                f"            return out;\n")
    elif kind == "double":    # -> double, NULL on the guard the catalog states (#scalar_exec)
        ctype, rett, rexpr = scalar_emit3(f)
        head = exec_head.format(ret=rett)
        guard = no_answer_test(f)
        test = (f"            if ({guard}) {{ mask.SetInvalid(idx); return {rett}(); }}\n"
                if guard else "")
        body = f"            {ctype} r = {call};\n{freeing}{test}            return {rexpr};\n"
    else:                     # ea int -> nullable BOOLEAN (hand semantics: ret<0 -> SQL NULL)
        head = exec_head.format(ret="bool"); rett = "bool"
        body = (f"            int r = {call};\n{freeing}"
                f"            if (r < 0) {{ mask.SetInvalid(idx); return false; }}\n"
                f"            return r != 0;\n")
    return (f"static void Gen_{name}{suffix}(DataChunk &args, ExpressionState &{state}, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    const int32_t crs_g = GeometryCrsSrid(args.data[{0 if geo_first else 1}].GetType());\n"
            f"    {head}\n"
            f"        [&]({lam_decl}) -> {rett} {{\n{marshal}{body}        }});\n}}\n")

# ---- array-return struct shape: C array-of-structs + int* count -> DuckDB LIST(STRUCT) ----
# Driven ENTIRELY by the catalog: shape.arrayReturn (from MEOS-API shapeinfer) marks the
# array return, lengthFrom.name identifies the count out-param, and the returned struct's
# fields come from the catalog `structs` table. The similarity *Path fns (frechet/dtw) are
# the instance: (Temporal, Temporal) -> Match* + int* count -> LIST(STRUCT(i,j)). The body
# mirrors the hand RunSimilarityPath; the type mirrors temporal.cpp's path_type. STRUCTS is
# populated from the catalog in main().
STRUCTS = {}
# Keyed on the field's `canonical`, as the slot maps are; a field type neither carries stops the
# generator (#path_field) rather than being read as an integer.
PATH_LT  = {"int32_t": "LogicalType::INTEGER",
            "int64_t": "LogicalType::BIGINT",
            "double": "LogicalType::DOUBLE", "bool": "LogicalType::BOOLEAN"}
PATH_CPP = {"int32_t": "int32_t", "int64_t": "int64_t", "double": "double",
            "bool": "bool"}

def field_canonical(rb, fl):
    """The `canonical` of field `fl` of structure `rb`, which the type maps of a structure's
    fields key on, as #norm reads a slot's; a catalog that states none for it stops the
    generator, which has no other spelling to map."""
    if "canonical" not in fl:
        raise SystemExit("structure %s: field %s states no canonical type (the catalog predates "
                         "the field canonical of MEOS-API #240)" % (rb, fl["name"]))
    return norm(fl["canonical"])

def path_field(rb, fl):
    """(DuckDB type, C++ type) of field `fl` of the path structure `rb`, from PATH_LT/PATH_CPP."""
    c = field_canonical(rb, fl)
    if c not in PATH_LT:
        raise SystemExit("structure %s: field %s of type %s has no DuckDB column type"
                         % (rb, fl["name"], c))
    return PATH_LT[c], PATH_CPP[c]

def path_logical_type(rb, flds):
    members = ", ".join('{"%s", %s}' % (fl["name"], path_field(rb, fl)[0])
                        for fl in flds)
    return "LogicalType::LIST(LogicalType::STRUCT({%s}))" % members

def shape_path(f):
    """Binary Temporal+Temporal whose catalog shape.arrayReturn returns a C array of a known
    struct (+ int* count out-param) -> a DuckDB LIST(STRUCT(...)). The frechet/dtw *Path fns.
    NOTE: this shape's struct-pointer return is exactly what supported() rejects ('ret:Match *'),
    so we apply only the user-facing eligibility checks here, not the standard ret/arg gate."""
    name = f["name"]
    if name.startswith("meos_internal") or (f.get("group") or "").startswith("meos_internal"):
        return None
    if not f.get("sqlfn") or type_support_name(f.get("sqlfn")):
        return None
    ar = (f.get("shape") or {}).get("arrayReturn")
    if not ar: return None
    rb = base(f["returnType"]["canonical"])
    flds = (STRUCTS.get(rb) or {}).get("fields")
    if not flds: return None                       # only struct-element arrays handled here
    lf = ar.get("lengthFrom") or {}
    if lf.get("kind") != "param" or not lf.get("name"): return None
    ins = [p for p in f["params"] if p.get("name") != lf["name"]]   # drop the count out-param
    # the longer call of #keep_declared_tail states a boolean after the two temporal values
    if f.get("asDeclared") and len(ins) == 3 and norm(ins[2]["canonical"]) == "bool":
        ins = ins[:2]
    if len(ins) != 2: return None
    if not all(base(p["canonical"]) == "Temporal" and norm(p["canonical"]).endswith("*") for p in ins):
        return None
    if reg_scope(f["name"]) is None: return None
    return ("path", path_logical_type(rb, flds))

def emit_path_table(f):
    """DuckDB TABLE function for a catalog array-return-struct fn (the canonical SETOF surface,
    e.g. frechetDistancePath -> RETURNS SETOF warp). Mirrors the hand SimilarityPath bind/init/exec;
    return schema + per-row marshalling are field-driven from the catalog struct (warp/Match).
    The longer call of #keep_declared_tail reads its boolean after the two temporal values."""
    name = f["name"]; sqlfn = f["sqlfn"]
    flag = bool(f.get("asDeclared"))
    nargs = 3 if flag else 2
    nulls = " || ".join("input.inputs[%d].IsNull()" % k for k in range(nargs))
    expects = ("two non-null temporal arguments and a non-null boolean" if flag else
               "two non-null temporal arguments")
    rb = base(f["returnType"]["canonical"]); flds = STRUCTS[rb]["fields"]
    state_cols = "".join(f"    std::vector<{path_field(rb, fl)[1]}> col{i};\n"
                         for i, fl in enumerate(flds))
    ret_types  = ", ".join(path_field(rb, fl)[0] for fl in flds)
    names_list = ", ".join('"%s"' % fl["name"] for fl in flds)
    reserve = "".join(f"            state->col{i}.reserve(count);\n" for i in range(len(flds)))
    fill    = "".join(f"                state->col{i}.push_back(path[k].{fl['name']});\n"
                      for i, fl in enumerate(flds))
    out_decls = "".join(f"    auto out{i} = FlatVector::GetData<{path_field(rb, fl)[1]}>(output.data[{i}]);\n"
                        for i, fl in enumerate(flds))
    out_fill  = "".join(f"        out{i}[k] = state.col{i}[state.idx + k];\n" for i in range(len(flds)))
    return (
f"struct PathBind_{name} : public TableFunctionData {{ string_t a, b;{' bool c;' if flag else ''} }};\n"
f"struct PathState_{name} : public GlobalTableFunctionState {{\n"
f"    idx_t idx = 0;\n{state_cols}}};\n"
f"static unique_ptr<FunctionData> PathBindFn_{name}(ClientContext &, TableFunctionBindInput &input,\n"
f"        vector<LogicalType> &return_types, vector<string> &names) {{\n"
f"    if (input.inputs.size() != {nargs} || {nulls})\n"
f"        throw BinderException(\"{sqlfn}: expects {expects}\");\n"
f"    auto bind = make_uniq<PathBind_{name}>();\n"
f"    bind->a = StringValue::Get(input.inputs[0]);\n"
f"    bind->b = StringValue::Get(input.inputs[1]);\n"
f"{'    bind->c = BooleanValue::Get(input.inputs[2]);' + chr(10) if flag else ''}"
f"    return_types = {{{ret_types}}};\n"
f"    names = {{{names_list}}};\n"
f"    return std::move(bind);\n}}\n"
f"static unique_ptr<GlobalTableFunctionState> PathInit_{name}(ClientContext &context, TableFunctionInitInput &input) {{\n"
f"    EnsureMeosThreadInitialized(context);\n"
f"    auto &bind = input.bind_data->Cast<PathBind_{name}>();\n"
f"    auto state = make_uniq<PathState_{name}>();\n"
f"    Temporal *t1 = BlobToTemporal(bind.a);\n"
f"    Temporal *t2 = BlobToTemporal(bind.b);\n"
f"    int count = 0;\n"
f"    {rb} *path = {name}(t1, t2, {'bind.c, ' if flag else ''}&count);\n"
f"    free(t1); free(t2);\n"
f"    if (path) {{\n{reserve}"
f"        for (int k = 0; k < count; k++) {{\n{fill}        }}\n"
f"        {RELEASE}(path);\n    }}\n"
f"    return std::move(state);\n}}\n"
f"static void PathExec_{name}(ClientContext &, TableFunctionInput &input, DataChunk &output) {{\n"
f"    auto &state = input.global_state->Cast<PathState_{name}>();\n"
f"    idx_t total = state.col0.size();\n"
f"    idx_t count = MinValue<idx_t>(STANDARD_VECTOR_SIZE, total - state.idx);\n"
f"{out_decls}    for (idx_t k = 0; k < count; k++) {{\n{out_fill}    }}\n"
f"    state.idx += count;\n    output.SetCardinality(count);\n}}\n")

# ---- general array-return shape: <elem>* + int* count -> DuckDB LIST(<elem-duck>) ----
# The flat-LIST general case of shape_path (which handles the LIST(STRUCT) *Path structs).
# Entirely catalog-driven: shape.arrayReturn carries the element type (from MEOS-API shapeinfer)
# and lengthFrom.name the trailing int* count out-param. Element marshalling is ONE boundary
# table keyed on the canonical element type (zero heuristics): a scalar element goes to a typed
# child vector; a text* element to a VARCHAR child (each varlena freed); a MEOS value-type struct
# (Span/STBox/TBox) to a BLOB child by sizeof (the array is freed once, elements are inline).
# elem canonical(normalized) -> (LIST child LogicalType, child C++ type, per-element marshal stmt)
ARRAY_ELEM = {
    "int32_t":     ("LogicalType::INTEGER",      "int32_t",        "cd[off + j] = arr[j];"),
    "int64_t":     ("LogicalType::BIGINT",       "int64_t",        "cd[off + j] = arr[j];"),
    # Tcell<T> cell id (uint64_t) is a uint64_t child, matching the UBIGINT-backed cell alias;
    # the LIST's LOGICAL element type is the cell alias (array_ret_duck).
    "uint64_t":    ("LogicalType::UBIGINT",      "uint64_t",       "cd[off + j] = arr[j];"),
    "double":      ("LogicalType::DOUBLE",       "double",         "cd[off + j] = arr[j];"),
    "bool":        ("LogicalType::BOOLEAN",      "bool",           "cd[off + j] = arr[j];"),
    # date/timestamp elements carry the MEOS (PG) epoch: convert to the DuckDB epoch with the
    # same helpers the scalar-return bodies use (TakeTimestamp / FromMeosDate), never a raw cast.
    "TimestampTz": ("LogicalType::TIMESTAMP_TZ", "timestamp_tz_t", "cd[off + j] = TakeTimestamp(arr[j]);"),
    "DateADT":     ("LogicalType::DATE",         "date_t",         "cd[off + j] = FromMeosDate((int32_t) arr[j]);"),
    "text *":      ("LogicalType::VARCHAR", "string_t", "cd[off + j] = TakeText(child_vector, arr[j]);"),
    # An owned temporal (the copies temporal_instants/temporal_sequences/temporal_segments hand
    # back) is stored and freed as a temporal result is (TemporalToBlob); the LIST's logical
    # element is the temporal type the signature declares (array_ret_duck).
    "TInstant *":  ("LogicalType::BLOB", "string_t",
                    "cd[off + j] = TemporalToBlob(child_vector, (Temporal *) arr[j]);"),
    "TSequence *": ("LogicalType::BLOB", "string_t",
                    "cd[off + j] = TemporalToBlob(child_vector, (Temporal *) arr[j]);"),
    # and the temporal values makeSimple hands back, its pieces of any subtype
    "Temporal *":  ("LogicalType::BLOB", "string_t",
                    "cd[off + j] = TemporalToBlob(child_vector, arr[j]);"),
}
# and the values laid inline in the array, a C type the catalog lays in a fixed block (sqlTypes
# image.sizeBytes): each element is its image, the array freed once
ARRAY_ELEM.update({
    c: ("LogicalType::BLOB", "string_t",
        f"cd[off + j] = StringVector::AddStringOrBlob(child_vector, (const char *) &arr[j], {image_size(c, 'arr[j]')});")
    for c in HOST if "sizeBytes" in IMAGE[c]})
# and the base values of the other families a set of them hands back (getValues(cbufferset) ->
# Cbuffer **), each stored and freed by the marshaller PTR_RET states for it, as the owned
# temporal elements above are by TemporalToBlob
ARRAY_ELEM.update({
    f"{b} *": ("LogicalType::BLOB", "string_t",
               f"cd[off + j] = {PTR_RET[b][1].split('(', 1)[0]}(child_vector, arr[j]);")
    for b in sorted(BASEVAL_PTR_RET)})
# container-input family (base of the single non-count param) -> (C container type, Blob->container fn)
ARRAY_IN = {c: (c, f"BlobTo{stem}") for c, (_, stem) in HOST.items()}
ARRAY_IN.update({c: ARRAY_IN["Temporal"] for c in TEMPORAL_SUBTYPES})
# a geometry is DuckDB's own GEOMETRY, read with SRID 0 (#emit_array)
ARRAY_IN["GSERIALIZED"] = ("GSERIALIZED", "GeometryToGSerialized")

def shape_tgeoarr(f):
    """The NxN set-set functions take two arrays-of-temporal (const Temporal ** + int count) pairs.
    Two catalog shapes are emitted as DuckDB scalars over LIST(<geo>) x LIST(<geo>):
      minDistance(tgeo[],tgeo[]) -> double                 = ('scalar_double',)
      the *Pairs SRFs: int* flattened [i,j] pairs + int* count (+ double dist, + SpanSet*** periods)
        -> LIST(STRUCT(i,j[,periods]))                      = ('pairs', has_dist, has_periods)
    The Temporal** args make base()=='__INTERNAL__' so every other shape rejects them, so this shape
    applies its own eligibility checks. The *Pairs result is a scalar LIST(STRUCT) (UNNEST to rows),
    NOT a table fn: the BerlinMOD q06/q10 args are per-row collect_list LISTs, which a DuckDB table
    fn (bind-time-const args) cannot take without LATERAL."""
    name = f["name"]
    if name.startswith("meos_internal") or (f.get("group") or "").startswith("meos_internal"):
        return None
    if not f.get("sqlfn") or type_support_name(f.get("sqlfn")):
        return None
    ps = f["params"]
    def is_temp_arr(p): return norm(p["canonical"]) == "Temporal **"
    def is_int(p): return base(p["canonical"]) == "int32_t" and "*" not in norm(p["canonical"])
    # both forms begin (const Temporal ** arr1, int count1, const Temporal ** arr2, int count2)
    if len(ps) < 4 or not (is_temp_arr(ps[0]) and is_int(ps[1]) and is_temp_arr(ps[2]) and is_int(ps[3])):
        return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if len(ps) == 4 and rb == "double" and "*" not in rn:
        return ("scalar_double",)
    # *Pairs: int* return with a catalog arrayReturn (flattened index pairs) + int* count out-param
    ar = (f.get("shape") or {}).get("arrayReturn")
    if ar and rb == "int32_t" and rn.endswith("*"):
        pnames = [p.get("name") for p in ps]
        return ("pairs", "dist" in pnames, "periods" in pnames)
    return None

def emit_tgeoarr_scalar(f):
    """DuckDB scalar over two LIST(temporal-blob) args -> double (minDistance). Each LIST row is
    marshalled to a fresh Temporal** via ListToTemporalArr, the MEOS kernel called, the arrays freed."""
    name = f["name"]
    ex, prm, _ann, ret = scalar_exec(f, "double", "r")
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    auto &lv1 = args.data[0]; auto &lv2 = args.data[1];\n"
f"    auto &child1 = ListVector::GetEntry(lv1); child1.Flatten(ListVector::GetListSize(lv1));\n"
f"    auto &child2 = ListVector::GetEntry(lv2); child2.Flatten(ListVector::GetListSize(lv2));\n"
f"    BinaryExecutor::{ex}<list_entry_t, list_entry_t, double>(\n"
f"        lv1, lv2, result, args.size(),\n"
f"        [&](list_entry_t le1, list_entry_t le2{prm}) -> double {{\n"
f"            int n1, n2;\n"
f"            RefuseNullElement(child2, le2);\n"
f"            const Temporal **a1 = ListToTemporalArr(child1, le1, &n1);\n"
f"            const Temporal **a2 = ListToTemporalArr(child2, le2, &n2);\n"
f"            double r = {name}(a1, n1, a2, n2);\n"
f"            FreeTemporalArr(a1, n1); FreeTemporalArr(a2, n2);\n"
f"            {ret}\n"
f"        }});\n}}\n")

def shape_temporal_array(f):
    """The temporal types of the arrays MobilityDB declares for a retired group's
    (Temporal **arr, int count) -> Temporal * function (merge(tint[]), the catalog's inputArrays
    naming the array and its count), each a LIST of temporal blobs read as #emit_tgeoarr_scalar
    reads its two; an element type a type's own kernel declares (trgeometry_merge_array) is left
    to it, as #yield_to_type_kernels leaves a scalar signature. None when f is no such function."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    ins, out = classify(f)
    ia = (f.get("shape") or {}).get("inputArrays") or []
    if out is not None or len(ins) != 2 or len(ia) != 1:
        return None
    if norm(ins[0]["canonical"]) != "Temporal **" or ia[0].get("param") != ins[0]["name"]:
        return None
    if (ia[0].get("lengthFrom") or {}).get("name") != ins[1]["name"]:
        return None
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    if rb != "Temporal" or not rn.endswith("*") or reg_scope(f["name"]) is None:
        return None
    def elems(g):
        return {a[:-2] for s in g.get("sqlSignatures") or [] for a in (s.get("args") or [])[:1]
                if a.endswith("[]") and a[:-2] in SIG_TEMPORAL_ACC}
    own = set()
    if f["name"].startswith(GENERIC_PREFIXES):
        for g in FN_BY_NAME.values():
            if (g is not f and g.get("api") == "public" and g.get("sqlfn") == f["sqlfn"]
                    and not g["name"].startswith(GENERIC_PREFIXES)):
                own |= elems(g)
    have = elems(f) - own
    return [t for t in SIG_TEMPORAL_ACC if t in have] or None

def emit_temporal_array(f):
    """DuckDB scalar over one LIST(temporal-blob) -> a temporal value (merge(tint[])): the LIST row
    is marshalled to a fresh array by ListToTemporalArr, as #emit_tgeoarr_scalar marshals its two,
    the MEOS kernel called and the array freed."""
    name = f["name"]
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    auto &lv = args.data[0];\n"
f"    auto &child = ListVector::GetEntry(lv); child.Flatten(ListVector::GetListSize(lv));\n"
f"    UnaryExecutor::ExecuteWithNulls<list_entry_t, string_t>(lv, result, args.size(),\n"
f"        [&](list_entry_t le, ValidityMask &mask, idx_t idx) -> string_t {{\n"
f"            int n;\n"
f"            const Temporal **a = ListToTemporalArr(child, le, &n);\n"
f"            Temporal *r = {name}((Temporal **) a, n);\n"
f"            FreeTemporalArr(a, n);\n"
f"            return TemporalToBlobN(result, r, mask, idx);\n"
f"        }});\n}}\n")

def ctor_duck_type(sqlt):
    """The DuckDB type of an argument or the return of a container constructor: a base value or a
    span (SQL_BASE_TO_DUCK), a set or a span set, or a LIST of one."""
    if sqlt.endswith("[]"):
        inner = ctor_duck_type(sqlt[:-2])
        return "LogicalType::LIST(%s)" % inner if inner else None
    # a base value of another family (cbuffer), a cell (h3index), a geometry or a geography (both
    # a DuckDB GEOMETRY), and a geometry set
    return (SQL_BASE_TO_DUCK.get(sqlt) or SET_TYPES.get(sqlt) or SPANSET_TYPES.get(sqlt)
            or GEO_SET_TYPES.get(sqlt) or BASE_LOGICAL.get(sqlt) or CELL_SQL.get(sqlt)
            or ("MobilityDuckGeometryType()" if sqlt in ("geometry", "geography") else None))

def span_operand(f, p, k):
    """The #shape_arg triple of a span operand at argument k, typed as #scalar_arg_for types an
    integer, by the one SQL type every signature declares there (tbox(integer, tstzspan),
    stbox(geometry, tstzspan)); None for any other operand or for signatures that disagree. The
    marshal decodes the blob into a span the emitter frees after the call (#hoist_span_operands)."""
    if base(p["canonical"]) != "Span" or norm(p["canonical"]).count("*") != 1:
        return None
    decl = {(s.get("args") or [])[k] if k < len(s.get("args") or []) else None
            for s in f.get("sqlSignatures") or []}
    if len(decl) != 1:
        return None
    d = decl.pop()
    return (SPAN_TYPES[d], "string_t", "BlobToSpan(a2)") if d in SPAN_TYPES else None

def hoist_span_operands(args, indent):
    """The arguments of a call with each span operand decoded into a local and freed after the
    call, as #emit_nary_scalars decodes and frees its first operand x0: (the lines declaring the
    locals, the arguments, the lines freeing them). `args` holds each argument's marshal
    expression already read at the row."""
    decl, call, free_ = [], [], []
    # a geometry and a temporal value are decoded and freed the same way (#shape_nary_scalars)
    owned = (("BlobToSpan(", "Span"), ("GeometryToGSerialized(", "GSERIALIZED"),
             ("BlobToTemporal(", "Temporal"))
    for k, a in enumerate(args):
        ct = next((c for pre, c in owned if a.startswith(pre)), None)
        if ct is not None:
            decl.append(f"{indent}{ct} *p{k} = {a};")
            call.append(f"p{k}")
            free_.append(f"{indent}{release_of(a)}(p{k});")
        else:
            call.append(a)
    return decl, call, free_

def shape_container_make(f):
    """A retired group's public constructor of a set, a span, a span set or a box: ('scalars', [the
    #shape_arg triple of each parameter], None, ret) for one taking by-value values and durations
    only (intspan_make, the bin of a value tstzspan_get_bin, the tile of a value tbox_get_value_tile),
    ('basearr', C element, (DuckDB type, C++ element, marshal), ret) for one taking the base values
    of a SQL array with their count (intset_make, textset_make), ('spanarr', 'Span', None, ret) for
    one taking spans (spanset_make). The array is the catalog's `inputArrays`, read from a LIST as
    #shape_temporal_array reads one; None otherwise."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    if rb not in ("Set", "Span", "SpanSet", "TBox", "STBox") or not rn.endswith("*") \
            or "const" in f["returnType"]["canonical"]:
        return None
    ps = f.get("params") or []
    ia = (f.get("shape") or {}).get("inputArrays") or []
    if not ia:
        # a by-value value, or a duration read as #shape_arg reads one, and past the first a span
        # (tbox(integer, tstzspan)) as #span_operand reads one
        def _value(p):
            b, n = base(p["canonical"]), norm(p["canonical"])
            return (b in SCALAR_ARG and "*" not in n) or (b == "Interval" and n.count("*") == 1)
        if not ps or not _value(ps[0]):
            return None
        # a cell id (h3index_to_set) is read from the uint64_t vector of its UBIGINT-backed cell
        # type, as #scalar_arg_for reads one
        cell0 = base(ps[0]["canonical"]) in CELL_UINT and "*" not in norm(ps[0]["canonical"])
        info = [("LogicalType::UBIGINT", "uint64_t", "a2") if cell0 else shape_arg(ps[0])]
        for k, p in enumerate(ps[1:], start=1):
            t = shape_arg(p) if _value(p) else span_operand(f, p, k)
            if t is None:
                return None
            info.append(t)
        # every signature names one argument per parameter: a constructor whose parameters the
        # catalog binds (stbox_make behind stboxX) is not read argument by argument
        if any(len(s.get("args") or []) != len(ps) for s in f.get("sqlSignatures") or []):
            return None
        return ("scalars", info, None, rb)
    if rb in ("TBox", "STBox"):
        return None
    if len(ia) != 1 or len(ps) != 2 or ia[0].get("param") != ps[0]["name"] \
            or (ia[0].get("lengthFrom") or {}).get("name") != ps[1]["name"]:
        return None
    n0 = norm(ps[0]["canonical"]).replace("const ", "").strip()
    if n0 == "text **":
        return ("basearr", "text *", ("LogicalType::VARCHAR", "string_t", "MakeText(a2)"), rb)
    b0 = base(ps[0]["canonical"])
    # the base values of another family or the geometries of a SQL array, as pointers each read
    # from its blob (jsonbset_make, geoset_make), or as the fixed-size structs a blob copies
    # (cbufferset_make, npointset_make)
    if n0.endswith("**"):
        b2 = base(n0[:-1])
        if b2 in BASEVAL_PTR_IN or b2 == "GSERIALIZED":
            return ("ptrarr", b2, None, rb)
        return None
    if n0.count("*") != 1:
        return None
    if b0 == "Span":
        return ("spanarr", "Span", None, rb)
    if b0 in BASEVAL_PTR_IN:
        return ("structarr", b0, None, rb)
    # a cell id (h3indexset_make), whose cell type is a UBIGINT alias: its vector holds the
    # uint64_t id, as #scalar_arg_for reads one
    if b0 in CELL_UINT:
        return ("basearr", b0, ("LogicalType::UBIGINT", "uint64_t", "a2"), rb)
    if b0 in SCALAR_ARG:
        return ("basearr", spelt(ps[0]["canonical"]).replace("*", "").strip(), SCALAR_ARG[b0], rb)
    return None

def emit_value_array_make(f, kind, b0, rb):
    """The body of a set built from a SQL array of base values of another family or of
    geometries (#shape_container_make's ptrarr and structarr): each element read from its blob as
    #base_operand reads one (BlobToCbuffer, GeometryToGSerialized), into an array of pointers or
    of the structs they point to, the array and its elements freed after the call. A NULL element
    raises PostgreSQL's message for it, as the other arrays do."""
    name = f["name"]
    writer = PTR_RET[rb][1] % "r"
    read = ("GeometryToGSerialized(cd[le.offset + j], crs0)" if b0 == "GSERIALIZED"
            else PTR_IN[b0][1] % "cd[le.offset + j]")
    if kind == "ptrarr":
        decl = f"{b0} **arr = ({b0} **) malloc(sizeof({b0} *) * (n > 0 ? n : 1));"
        put = f"arr[j] = {read};"
        release = f"for (int j = 0; j < got; j++) {release_of(read)}(arr[j]); "
        cast = "(%s) " % f["params"][0]["canonical"]
    else:
        decl = f"{b0} *arr = ({b0} *) malloc(sizeof({b0}) * (n > 0 ? n : 1));"
        put = f"{b0} *v = {read};\n                arr[j] = *v;\n                {release_of(read)}(v);"
        release = ""
        cast = ""
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    auto &lv = args.data[0];\n"
f"    auto &child = ListVector::GetEntry(lv); child.Flatten(ListVector::GetListSize(lv));\n"
f"    auto cd = FlatVector::GetData<string_t>(child);\n"
f"    auto &cv = FlatVector::Validity(child);\n"
+ (f"    const int32_t crs0 = GeometryCrsSrid(lv.GetType());\n" if b0 == "GSERIALIZED" else "") +
f"    UnaryExecutor::ExecuteWithNulls<list_entry_t, string_t>(lv, result, args.size(),\n"
f"        [&](list_entry_t le, ValidityMask &mask, idx_t idx) -> string_t {{\n"
f"            int n = (int) le.length, got = 0;\n"
f"            {decl}\n"
f"            for (int j = 0; j < n; j++, got++) {{\n"
f"                if (!cv.RowIsValid(le.offset + j)) {{\n"
f"                    {release}free(arr);\n"
f"                    throw InvalidInputException(\"null array element not allowed in this context\");\n"
f"                }}\n"
f"                {put}\n"
f"            }}\n"
f"            {rb} *r = {name}({cast}arr, n);\n"
f"            {release}free(arr);\n"
f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
f"            return {writer};\n"
f"        }});\n}}\n")

def ctor_forms(f, s, kind):
    """The (number of SQL arguments read, body suffix) forms a signature registers: the full one and,
    for by-value values whose last argument carries a SQL default, the form without it
    (span(integer, integer, boolean) beside the four-argument form). A defaulted tail of two or more
    arguments is a function of its own, which #project_signature_forms derives
    (intspan_make_lower_inc_upper_inc for span(integer, integer)), so it is not repeated here."""
    n = len(s.get("args") or [])
    forms = [(n, "")]
    defs = s.get("argDefaults") or []
    if kind == "scalars" and len(defs) == n and n and defs[n - 1] is not None:
        forms.append((n - 1, "_a%d" % (n - 1)))
    return forms

def sql_arg_positions(f):
    """The C parameter each SQL argument of f fills, by position: the catalog's sqlArgParams (the
    C parameters in the order the wrapper reads the SQL arguments for them), as #shape_sig_call
    reads it, the C order where no signature states one. Every signature registered from one body
    reads its arguments in one order; the run stops where two state different ones."""
    names = [p["name"] for p in f["params"]]
    orders = {tuple(o) for s in f.get("sqlSignatures") or []
              if (o := s.get("sqlArgParams")) and sorted(o) == sorted(names)} or {tuple(names)}
    if len(orders) != 1:
        sys.exit("%s: its signatures state %d orders of their SQL arguments"
                 % (f["name"], len(orders)))
    return [names.index(nm) for nm in orders.pop()]

def emit_container_make(f, kind, info, rb, k=None):
    """The body of #shape_container_make. The by-value form reads every argument per row as
    #emit_nary_scalars does, and passes the SQL default of each argument past the first `k`. The
    array forms read a LIST as #emit_temporal_array does into an array of the C element: a base
    value through its SCALAR_ARG marshal or MakeText, a span copied from its blob as the hand
    constructor copied one. A NULL element raises PostgreSQL's own message for it
    (deconstruct_array); MEOS refuses an empty array (ensure_positive)."""
    name = f["name"]
    writer = PTR_RET[rb][1] % "r"
    if kind == "scalars":
        ps = f["params"]
        n = len(ps)
        k = n if k is None else k
        sfx = "" if k == n else "_a%d" % k
        defs = next((s.get("argDefaults") for s in f.get("sqlSignatures") or []
                     if s.get("argDefaults")), None) or [None] * n
        # SQL argument j fills the C parameter at[j], which the catalog's sqlArgParams states
        # where the two orders differ, as #shape_sig_call reads it: stboxX(xmin, ymin, xmax,
        # ymax, srid) fills stbox_make's srid last and its ymin before its xmax
        at = sql_arg_positions(f)
        L = [f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{",
             "    EnsureMeosThreadInitialized();",
             "    const idx_t rows = args.size();",
             f"    for (idx_t c = 0; c < {k}; c++) args.data[c].Flatten(rows);"]
        for j in range(k):
            L.append(f"    auto in{j} = FlatVector::GetData<{info[at[j]][1]}>(args.data[{j}]);")
        L += ["    auto out = FlatVector::GetData<string_t>(result);",
              "    auto &outv = FlatVector::Validity(result);",
              "    for (idx_t i = 0; i < rows; i++) {",
              "        bool valid = true;",
              f"        for (idx_t c = 0; c < {k}; c++)",
              "            if (!FlatVector::Validity(args.data[c]).RowIsValid(i)) { valid = false; break; }",
              "        if (!valid) { outv.SetInvalid(i); continue; }"]
        sql = {c: j for j, c in enumerate(at)}
        call = [info[c][2].replace("a2", f"in{sql[c]}[i]") if sql[c] < k
                else forward_literal(ps[c], defs[sql[c]]) for c in range(n)]
        decl, call, free_ = hoist_span_operands(call, "        ")
        L += decl
        L += [f"        {rb} *r = {name}({', '.join(call)});"] + free_
        L += ["        if (!r) { outv.SetInvalid(i); continue; }",
              f"        out[i] = {writer};",
              "    }",
              "}"]
        return "\n".join(L) + "\n"
    if kind in ("ptrarr", "structarr"):
        return emit_value_array_make(f, kind, info[0], rb)
    elem, conv = info if kind == "basearr" else ("Span", None)
    cpp = "string_t" if kind == "spanarr" else conv[1]
    if kind == "spanarr":
        put = ("if (a2.GetSize() != sizeof(Span)) { free(arr); "
               "throw InvalidInputException(\"Invalid span in the input array\"); }\n"
               "                memcpy(&arr[j], a2.GetData(), sizeof(Span));")
    else:
        put = f"arr[j] = {conv[2]};"
    free_elems = (f"for (int j = 0; j < got; j++) {release_of(conv[2])}(arr[j]); "
                  if elem == "text *" else "")
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    auto &lv = args.data[0];\n"
f"    auto &child = ListVector::GetEntry(lv); child.Flatten(ListVector::GetListSize(lv));\n"
f"    auto cd = FlatVector::GetData<{cpp}>(child);\n"
f"    auto &cv = FlatVector::Validity(child);\n"
f"    UnaryExecutor::ExecuteWithNulls<list_entry_t, string_t>(lv, result, args.size(),\n"
f"        [&](list_entry_t le, ValidityMask &mask, idx_t idx) -> string_t {{\n"
f"            int n = (int) le.length, got = 0;\n"
f"            {elem} *arr = ({elem} *) malloc(sizeof({elem}) * (n > 0 ? n : 1));\n"
f"            for (int j = 0; j < n; j++, got++) {{\n"
f"                if (!cv.RowIsValid(le.offset + j)) {{\n"
f"                    {free_elems}free(arr);\n"
f"                    throw InvalidInputException(\"null array element not allowed in this context\");\n"
f"                }}\n"
f"                auto a2 = cd[le.offset + j];\n"
f"                {put}\n"
f"            }}\n"
f"            {rb} *r = {name}(arr, n);\n"
f"            {free_elems}free(arr);\n"
f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
f"            return {writer};\n"
f"        }});\n}}\n")

def shape_unnest(f):
    """(engine name, [temporal accessors], value DuckDB type, value writer, C element) for a
    function the catalog declares set-returning under the name the other engines take
    (`altSqlName`, the `@altsqlfn temporalUnnest` of Temporal_unnest):
    `SpanSet **<t>_unnest(const Temporal *, <v> **values, int *count)`, one row per distinct value
    with its time. The writer stores `values[k]` into the value column the way the scalar, text,
    geometry and base-value returns store theirs (TakeText, GSerializedToGeometry,
    <Base>ToBlob); a cell id as the cellscalar return writes it into its UBIGINT-backed cell type.
    None otherwise."""
    if f.get("api") != "public":
        return None
    sigs = [s for s in f.get("sqlSignatures") or [] if s.get("retSet") and s.get("altSqlName")]
    ps = f.get("params") or []
    if not sigs or len(ps) != 3 or norm(f["returnType"]["canonical"]) != "SpanSet **":
        return None
    if base(ps[0]["canonical"]) != "Temporal" or norm(ps[2]["canonical"]) != "int32_t *":
        return None
    names = {s["altSqlName"] for s in sigs}
    if len(names) != 1:
        return None
    vt = re.sub(r"^struct\s+", "", norm(ps[1]["canonical"]))
    if not vt.endswith("**"):
        return None
    elem = vt[:-1].strip()                        # what values points to: int *, text **, ...
    eb = elem.rstrip(" *")                        # base() reads a `T **` as internal
    accs = [SIG_TEMPORAL_ACC[s["args"][0]] for s in sigs if s["args"][0] in SIG_TEMPORAL_ACC]
    if not accs:
        return None
    byval = {"int32_t *": ("int32_t", "LogicalType::INTEGER"), "int64_t *": ("int64_t", "LogicalType::BIGINT"),
             "double *": ("double", "LogicalType::DOUBLE"), "bool *": ("bool", "LogicalType::BOOLEAN")}
    if elem == "uint64_t *":
        if len(accs) != 1 or accs[0] not in CELL_BASEVAL:
            return None
        byval[elem] = ("uint64_t", CELL_BASEVAL[accs[0]])
    if elem in byval:
        cpp, dt = byval[elem]
        write = f"FlatVector::GetData<{cpp}>(v0)[i] = ({cpp}) x;"
    elif elem == "text **":
        dt, write = "LogicalType::VARCHAR", "FlatVector::GetData<string_t>(v0)[i] = TakeText(v0, x);"
    elif eb == "GSERIALIZED" and elem.endswith("**"):
        dt = "MobilityDuckGeometryType()"
        write = f"FlatVector::GetData<string_t>(v0)[i] = GSerializedToGeometry(x, arena, v0); {RELEASE}(x);"
    elif eb in PTR_RET and elem.endswith("**"):
        dt = PTR_RET[eb][0]
        write = "FlatVector::GetData<string_t>(v0)[i] = %s;" % (PTR_RET[eb][1].replace("result", "v0") % "x")
    else:
        return None
    return (next(iter(names)), accs, dt, write,
            re.sub(r"^struct\s+", "", spelt(ps[1]["canonical"]))[:-2].strip())

def emit_unnest(f, name, dt, write, ctype):
    """The bind, local state and in-out function of #shape_unnest's table function, after the
    splits of src/temporal/temporal.cpp (TemporalSplitInOut): the temporal value comes from a
    literal or from a LATERAL column, as MobilityDB's unnest takes either; each input row makes
    the one MEOS call when the output reaches it, and its rows are handed out a vector at a time,
    each value and time freed as it is written; the state frees what was never read. A NULL
    temporal value has no row, as the strict unnest of MobilityDB answers none."""
    n = f["name"]
    S = f"Unnest_{n}"
    geo = "GSerializedToGeometry" in write
    lines = [
        f"struct {S}State : public LocalTableFunctionState {{",
        f"    {ctype} *values = nullptr; SpanSet **times = nullptr; int count = 0; int idx = 0;",
        "    idx_t row = 0; bool loaded = false;",
        "    void Release() {",
        "        for (int k = idx; k < count; k++) {",
    ]
    if ctype.endswith("*"):
        lines.append(f"            {RELEASE}(values[k]);")
    lines += [
        f"            {RELEASE}(times[k]);",
        "        }",
        f"        {RELEASE}(values); {RELEASE}(times);",
        "        values = nullptr; times = nullptr; count = 0; idx = 0;",
        "    }",
        f"    ~{S}State() {{ Release(); }}",
        "};",
        f"static unique_ptr<FunctionData> {S}BindFn(ClientContext &, TableFunctionBindInput &,",
        "                                          vector<LogicalType> &types, vector<string> &names) {",
        f"    types = {{{dt}, SpansetTypes::tstzspanset()}};",
        "    names = {\"value\", \"time\"};",
        "    return make_uniq<TableFunctionData>();",
        "}",
        f"static unique_ptr<LocalTableFunctionState> {S}InitFn(ExecutionContext &context, TableFunctionInitInput &,",
        "                                          GlobalTableFunctionState *) {",
        "    EnsureMeosThreadInitialized(context.client);",
        f"    return make_uniq<{S}State>();",
        "}",
        f"static OperatorResultType {S}InOutFn(ExecutionContext &, TableFunctionInput &data, DataChunk &input,",
        "                                          DataChunk &output) {",
        f"    auto &st = data.local_state->Cast<{S}State>();",
        "    auto &v0 = output.data[0]; auto &v1 = output.data[1];",
    ]
    if geo:
        lines.append("    ArenaAllocator arena(Allocator::DefaultAllocator());")
    lines += [
        "    idx_t i = 0;",
        "    while (i < STANDARD_VECTOR_SIZE) {",
        "        if (!st.loaded) {",
        "            if (st.row >= input.size()) {",
        "                if (i > 0) {",
        "                    output.SetCardinality(i);",
        "                    return OperatorResultType::HAVE_MORE_OUTPUT;",
        "                }",
        "                st.row = 0;",
        "                return OperatorResultType::NEED_MORE_INPUT;",
        "            }",
        "            UnifiedVectorFormat in;",
        "            input.data[0].ToUnifiedFormat(input.size(), in);",
        "            auto r = in.sel->get_index(st.row);",
        "            if (in.validity.RowIsValid(r)) {",
        "                Temporal *t = BlobToTemporal(UnifiedVectorFormat::GetData<string_t>(in)[r]);",
        f"                st.times = {n}(t, &st.values, &st.count);",
        "                free(t);",
        "                if (!st.times) st.count = 0;",
        "            }",
        "            st.loaded = true;",
        "        }",
        "        if (st.idx >= st.count) {",
        "            st.Release();",
        "            st.loaded = false;",
        "            st.row++;",
        "            continue;",
        "        }",
        f"        {ctype} x = st.values[st.idx];",
        f"        {write}",
        "        SpanSet *ss = st.times[st.idx];",
        "        FlatVector::GetData<string_t>(v1)[i] = StringVector::AddStringOrBlob(v1, (const char *) ss, spanset_mem_size(ss));",
        f"        {RELEASE}(ss);",
        "        st.idx++; i++;",
        "    }",
        "    output.SetCardinality(i);",
        "    return OperatorResultType::HAVE_MORE_OUTPUT;",
        "}",
        f"static TableFunction {S}Table(const LogicalType &type) {{",
        f"    TableFunction fn(\"{name}\", {{type}}, nullptr, {S}BindFn, nullptr, {S}InitFn);",
        f"    fn.in_out_function = {S}InOutFn;",
        "    return fn;",
        "}",
        "",
    ]
    return "\n".join(lines)

def shape_set_unnest(f):
    """(engine name, [set accessors], element DuckDB type, element C type, element writer) for a
    function the catalog declares set-returning over a set under the name the other engines take
    (`altSqlName`, the `@altsqlfn setUnnest` of Set_unnest): `<elem> *<set>_values(const Set *,
    int *count)`, one row per value of the set. The writer stores the value `x` into the column
    `v0` the way #emit_array stores an element of getValues (ARRAY_ELEM), and a geometry as
    #shape_unnest stores one. None otherwise."""
    if f.get("api") != "public":
        return None
    ps = f.get("params") or []
    if len(ps) != 2 or base(ps[0]["canonical"]) != "Set" or norm(ps[1]["canonical"]) != "int32_t *":
        return None
    sigs = [s for s in f.get("sqlSignatures") or []
            if s.get("retSet") and s.get("altSqlName") and len(s.get("args") or []) == 1]
    names = {s["altSqlName"] for s in sigs}
    if len(names) != 1:
        return None
    ec = re.sub(r"^struct\s+", "", norm(f["returnType"]["canonical"]))
    if not ec.endswith("*"):
        return None
    ec = ec[:-1].strip()                       # what the array holds: int, text *, Cbuffer *, ...
    if ec == "GSERIALIZED *":
        write = f"FlatVector::GetData<string_t>(v0)[i] = GSerializedToGeometry(x, arena, v0); {RELEASE}(x);"
    elif ec in ARRAY_ELEM:
        _lt, ccpp, marsh = ARRAY_ELEM[ec]
        write = (marsh.replace("cd[off + j]", "FlatVector::GetData<%s>(v0)[i]" % ccpp)
                 .replace("arr[j]", "x").replace("child_vector", "v0"))
    else:
        return None
    accs = []
    for s in sigs:
        acc = SET_SIG_ACC.get(s["args"][0])
        dt = ("MobilityDuckGeometryType()" if s["ret"] in ("geometry", "geography")
              else SQL_BASE_TO_DUCK.get(s["ret"]) or BASE_LOGICAL.get(s["ret"]))
        if acc and dt:
            accs.append((acc, dt))
    if not accs or len({dt for _a, dt in accs}) != 1:
        return None
    return (next(iter(names)), [a for a, _dt in accs], accs[0][1],
            re.sub(r"^struct\s+", "", spelt(f["returnType"]["canonical"]))[:-1].strip(), write)

def emit_set_unnest(f, name, dt, ctype, write):
    """The bind, local state and in-out function of #shape_set_unnest's table function, as
    #emit_unnest builds temporalUnnest's: the set comes from a literal or from a LATERAL column,
    each input row makes the one MEOS call when the output reaches it, and its values are handed
    out a vector at a time in the order of the set, each freed as it is written; the state frees
    what was never read. A NULL set has no row, as the strict unnest of MobilityDB answers none.
    The column is named unnest, as PostgreSQL names the column of SELECT * FROM unnest(set)."""
    n = f["name"]
    S = f"SetUnnest_{n}"
    geo = "GSerializedToGeometry" in write
    lines = [
        f"struct {S}State : public LocalTableFunctionState {{",
        f"    {ctype} *values = nullptr; int count = 0; int idx = 0;",
        "    idx_t row = 0; bool loaded = false;",
        "    void Release() {",
    ]
    if ctype.endswith("*"):
        lines += ["        for (int k = idx; k < count; k++) {",
                  f"            {RELEASE}(values[k]);",
                  "        }"]
    lines += [
        f"        {RELEASE}(values);",
        "        values = nullptr; count = 0; idx = 0;",
        "    }",
        f"    ~{S}State() {{ Release(); }}",
        "};",
        f"static unique_ptr<FunctionData> {S}BindFn(ClientContext &, TableFunctionBindInput &,",
        "                                          vector<LogicalType> &types, vector<string> &names) {",
        f"    types = {{{dt}}};",
        "    names = {\"unnest\"};",
        "    return make_uniq<TableFunctionData>();",
        "}",
        f"static unique_ptr<LocalTableFunctionState> {S}InitFn(ExecutionContext &context, TableFunctionInitInput &,",
        "                                          GlobalTableFunctionState *) {",
        "    EnsureMeosThreadInitialized(context.client);",
        f"    return make_uniq<{S}State>();",
        "}",
        f"static OperatorResultType {S}InOutFn(ExecutionContext &, TableFunctionInput &data, DataChunk &input,",
        "                                          DataChunk &output) {",
        f"    auto &st = data.local_state->Cast<{S}State>();",
        "    auto &v0 = output.data[0];",
    ]
    if geo:
        lines.append("    ArenaAllocator arena(Allocator::DefaultAllocator());")
    lines += [
        "    idx_t i = 0;",
        "    while (i < STANDARD_VECTOR_SIZE) {",
        "        if (!st.loaded) {",
        "            if (st.row >= input.size()) {",
        "                if (i > 0) {",
        "                    output.SetCardinality(i);",
        "                    return OperatorResultType::HAVE_MORE_OUTPUT;",
        "                }",
        "                st.row = 0;",
        "                return OperatorResultType::NEED_MORE_INPUT;",
        "            }",
        "            UnifiedVectorFormat in;",
        "            input.data[0].ToUnifiedFormat(input.size(), in);",
        "            auto r = in.sel->get_index(st.row);",
        "            if (in.validity.RowIsValid(r)) {",
        "                Set *s = BlobToSet(UnifiedVectorFormat::GetData<string_t>(in)[r]);",
        f"                st.values = {n}(s, &st.count);",
        "                free(s);",
        "                if (!st.values) st.count = 0;",
        "            }",
        "            st.loaded = true;",
        "        }",
        "        if (st.idx >= st.count) {",
        "            st.Release();",
        "            st.loaded = false;",
        "            st.row++;",
        "            continue;",
        "        }",
        f"        {ctype} x = st.values[st.idx];",
        f"        {write}",
        "        st.idx++; i++;",
        "    }",
        "    output.SetCardinality(i);",
        "    return OperatorResultType::HAVE_MORE_OUTPUT;",
        "}",
        f"static TableFunction {S}Table(const LogicalType &type) {{",
        f"    TableFunction fn(\"{name}\", {{type}}, nullptr, {S}BindFn, nullptr, {S}InitFn);",
        f"    fn.in_out_function = {S}InOutFn;",
        "    return fn;",
        "}",
        "",
    ]
    return "\n".join(lines)

# ── the tiles of a box: a set-returning function of (index, tile) rows ─────────────────────
# MobilityDB declares timeTiles, valueTiles, valueTimeTiles, spaceTiles and spaceTimeTiles as
# SETOF index_tbox / index_stbox (`CREATE TYPE index_tbox AS (index integer, tile tbox)`); the
# catalog states it per signature (`retSet`, `columns` reading the ordinal and the return), with the
# SQL defaults (`argDefaults`) and the arguments a short form binds (`boundArgs`, the sizes a
# one-size form leaves at 0). PostgreSQL and DuckDB call a set-returning function in FROM
# (Unnesting), so each declared form is a table function whose bind keeps the
# arguments, whose init makes the one MEOS call and whose exec hands the rows out. A literal
# default is read in init, the time origin through
# the MEOS parser in the session time zone as MobilityDB reads it.
TILE_BOX_IN = {"TBox": ("BlobToTbox", "TboxType::tbox()", None),
               "STBox": ("BlobToStbox", "StboxType::stbox()", "srid")}
TILE_BOX_OUT = {"TBox": "TboxToBlob", "STBox": "StboxToBlob"}
# The (name, argument types) of every tile form registered: a form a trailing SQL default
# allows is also a record of #project_signature_forms, and calls the same function with the
# same literals, so it is registered once.
TILE_REGISTERED = set()


def _tile_arg(p):
    """(DuckDB type, C expression over the Value `v`) for a tile argument, or None."""
    b, n = base(p["canonical"]), norm(p["canonical"])
    if b == "Interval" and n.count("*") == 1:
        return ("LogicalType::INTERVAL", "MeosIntervalArg(v.GetValue<interval_t>())")
    if b == "text" and n.count("*") == 1:
        return ("LogicalType::VARCHAR", "MeosTextLiteral(string_t(StringValue::Get(v)))")
    if b == "GSERIALIZED" and n.count("*") == 1:
        return ("MobilityDuckGeometryType()", None)
    if b in SCALAR_ARG and "*" not in n:
        dt, cpp, expr = SCALAR_ARG[b]
        return (dt, expr.replace("a2", "v.GetValue<%s>()" % cpp))
    return None


def shape_box_tiles(f):
    """[(sqlSignature, inputs, bound)] for a retired group's public function answering the tiles of
    a box as a set of (index, tile) rows; None otherwise."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    eb = base((ar.get("element") or {}).get("canonical") or "")
    lf = (ar.get("lengthFrom") or {}).get("name")
    if eb not in TILE_BOX_OUT or not lf:
        return None
    ps = [p for p in f.get("params") or [] if p.get("name") != lf]
    if not ps or base(ps[0]["canonical"]) not in TILE_BOX_IN:
        return None
    forms = []
    for s in f.get("sqlSignatures") or []:
        cols = s.get("columns") or []
        if not s.get("retSet") or [c.get("from") for c in cols] != ["ordinal", "return"]:
            return None
        bound = s.get("boundArgs") or {}
        ins = [p for p in ps if p["name"] not in bound]
        if len(ins) != len(s.get("args") or []):
            return None
        if any(_tile_arg(p) is None for p in ins[1:]):
            return None
        forms.append((s, ins, bound))
    return forms or None


def emit_box_tiles(f, tag, s, ins, bound, k):
    """The bind, init and exec of one form of #shape_box_tiles, reading the first `k` declared
    arguments and the SQL default of the others."""
    name = f["name"]
    ps = [p for p in f["params"] if p.get("name") != f["shape"]["arrayReturn"]["lengthFrom"]["name"]]
    b0 = base(ps[0]["canonical"])
    blobto, _acc, srid = TILE_BOX_IN[b0]
    eb = base(f["shape"]["arrayReturn"]["element"]["canonical"])
    S = f"Tiles_{name}_{tag}"
    defs = s.get("argDefaults") or [None] * len(ins)
    L = [f"struct {S}Bind : public TableFunctionData {{ vector<Value> in; }};",
         f"struct {S}State : public GlobalTableFunctionState {{",
         f"    {eb} *tiles = nullptr; int count = 0; idx_t idx = 0;",
         f"    ~{S}State() {{ {RELEASE}(tiles); }}",
         "};",
         f"static unique_ptr<FunctionData> {S}BindFn(ClientContext &, TableFunctionBindInput &input,",
         "                                          vector<LogicalType> &types, vector<string> &names) {",
         f"    auto b = make_uniq<{S}Bind>();",
         "    for (auto &v : input.inputs) {",
         f"        if (v.IsNull()) throw BinderException(\"{f['sqlfn']}: expects non-null arguments\");",
         "        b->in.push_back(v);",
         "    }",
         f"    types = {{LogicalType::INTEGER, {TILE_BOX_IN[eb][1]}}};",
         "    names = {\"index\", \"tile\"};",
         "    return std::move(b);",
         "}",
         f"static unique_ptr<GlobalTableFunctionState> {S}InitFn(ClientContext &context, TableFunctionInitInput &input) {{",
         "    EnsureMeosThreadInitialized(context);",
         f"    auto &b = input.bind_data->Cast<{S}Bind>();",
         f"    auto st = make_uniq<{S}State>();",
         "    std::string a0 = StringValue::Get(b.in[0]);",
         f"    {b0} *x0 = {blobto}(string_t(a0.data(), (uint32_t) a0.size()));"]
    geos, call = [], []
    byname = {p["name"]: i for i, p in enumerate(ins)}
    for p in ps:
        nm = p["name"]
        if p is ps[0]:
            call.append("x0"); continue
        if nm in bound:
            call.append(str(bound[nm])); continue
        i = byname[nm]
        dt, expr = _tile_arg(p)
        if dt == "MobilityDuckGeometryType()":
            g = f"g{i}"
            sr = "x0->srid" if srid else "0"
            if i < k:
                L.append(f"    std::string {g}_blob = StringValue::Get(b.in[{i}]);")
                L.append(f"    GSERIALIZED *{g} = GeometryToGSerialized(string_t({g}_blob.data(), "
                         f"(uint32_t) {g}_blob.size()), {sr});")
            else:
                lit = str(defs[i]).strip().strip("'")
                L.append(f"    GSERIALIZED *{g} = geom_in(\"{lit}\", -1);")
            geos.append(g); call.append(g); continue
        if i < k:
            L.append(f"    auto c{i} = [&]() {{ auto &v = b.in[{i}]; return {expr}; }};")
            call.append(f"c{i}()")
        else:
            lit = forward_literal(p, defs[i])
            if lit is None:
                raise ValueError(f"{name}: no literal for {nm}")
            call.append(lit)
    L += [f"    st->tiles = {name}({', '.join(call)}, &st->count);",
          f"    free(x0);" + "".join(f" {RELEASE}({g});" for g in geos),
          "    if (!st->tiles) st->count = 0;",
          "    return std::move(st);",
          "}",
          f"static void {S}ExecFn(ClientContext &, TableFunctionInput &input, DataChunk &output) {{",
          f"    auto &st = input.global_state->Cast<{S}State>();",
          "    idx_t rows = MinValue<idx_t>(STANDARD_VECTOR_SIZE, (idx_t) st.count - st.idx);",
          "    auto &v1 = output.data[1];",
          "    for (idx_t i = 0; i < rows; i++, st.idx++) {",
          "        FlatVector::GetData<int32_t>(output.data[0])[i] = (int32_t) st.idx + 1;",
          f"        FlatVector::GetData<string_t>(v1)[i] = StringVector::AddStringOrBlob(v1, "
          f"(const char *) &st.tiles[st.idx], sizeof({eb}));",
          "    }",
          "    output.SetCardinality(rows);",
          "}",
          ""]
    return "\n".join(L)

# ── the pieces of a temporal value with the bins MEOS writes back: (bins..., piece) rows ──────
# MobilityDB declares timeSplit, valueSplit, valueTimeSplit, spaceSplit and spaceTimeSplit as SETOF
# a composite of the bins and the piece (`CREATE TYPE time_tint AS (time timestamptz, temp tint)`);
# the C function returns the pieces and hands each bin array back through an out-parameter
# (`outputArrays`), with the count. The catalog states per signature which array fills each column
# (`columns`, `from` naming the out-parameter or the return), the SQL defaults (`argDefaults`) and
# the sizes a short form binds (`boundArgs`). Each callable form is a table function in-out over
# its input rows, as the temporal value of a LATERAL call is a column: each row makes the one MEOS
# call when the output reaches it, and its rows are handed out a vector at a time, each bin and
# piece freed as it is written. The signatures that differ only in the temporal type share one
# body, which reads that type from its TableFunctionInfo. MobilityDB's functions are STRICT, so a
# NULL argument has no row.
SPLIT_REGISTERED = set()
SPLIT_BODIES = {}  # split_body_key -> the name of the body emitted for it
# The C element of a bin array -> (the C++ type of its column's vector, the conversion of `x`, None
# for a by-value element stored as #shape_unnest stores one)
SPLIT_BIN = {"TimestampTz": ("timestamp_tz_t", "TakeTimestamp(x)"), "int32_t": ("int32_t", None),
             "int64_t": ("int64_t", None), "double": ("double", None),
             "uint64_t": ("uint64_t", None)}


def _split_arg(p, sqlt):
    """(DuckDB type, C++ type of the vector, the C expression over `a2`, freed) for an argument of a
    split, `sqlt` the SQL type the signature declares for it; None otherwise."""
    b, n = base(p["canonical"]), norm(p["canonical"])
    if b == "Interval" and n.count("*") == 1:
        return ("LogicalType::INTERVAL", "interval_t", "MeosIntervalArg(a2)", False)
    if b == "text" and n.count("*") == 1:
        return ("LogicalType::VARCHAR", "string_t", "MeosTextLiteral(a2)", False)
    if b == "GSERIALIZED" and n.count("*") == 1 and sqlt in ("geometry", "geography"):
        return ("MobilityDuckGeometryType()", "string_t",
                "GeogFromGeometry(a2)" if sqlt == "geography" else "GeometryToGSerialized(a2, 0)", True)
    if b in SCALAR_ARG and "*" not in n:
        dt, cpp, expr = SCALAR_ARG[b]
        return (dt, cpp, expr, False)
    return None


def _split_bin(f, oname, col):
    """(DuckDB type, C element, the write of element `x` into column vector `v`, element freed) for
    the column a bin array `oname` fills; None otherwise."""
    p = next((q for q in f["params"] if q["name"] == oname), None)
    if p is None:
        return None
    n = re.sub(r"^struct\s+", "", norm(p["canonical"]))
    if not n.endswith("**"):
        return None
    elem = n[:-2].strip()
    if elem == "GSERIALIZED *" and col["type"] in ("geometry", "geography"):
        return ("MobilityDuckGeometryType()", elem,
                f"FlatVector::GetData<string_t>(v)[i] = GSerializedToGeometry(x, arena, v); {RELEASE}(x);", True)
    # a cell of a grid (h3index, quadbin, s2cell) is a base type of its own, as a cast names it
    dt = SQL_BASE_TO_DUCK.get(col["type"]) or CAST_TYPE.get(col["type"])
    if elem in SPLIT_BIN and dt:
        cpp, conv = SPLIT_BIN[elem]
        return (dt, re.sub(r"^struct\s+", "", spelt(p["canonical"]))[:-2].strip(),
                f"FlatVector::GetData<{cpp}>(v)[i] = {conv or '(%s) x' % cpp};", False)
    return None


def shape_split(f):
    """[(sqlSignature, inputs, bound, bins)] for a retired group's public function answering the
    pieces of a temporal value with the bins it hands back through out-parameters, `bins` the
    (column, marshal) of each bin column in the declared order; None otherwise."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    sh = f.get("shape") or {}
    ar = sh.get("arrayReturn") or {}
    if norm((ar.get("element") or {}).get("canonical") or "") != "Temporal *":
        return None
    lf = (ar.get("lengthFrom") or {}).get("name")
    outs = [o.get("param") for o in sh.get("outputArrays") or []]
    if not lf or not outs:
        return None
    ps = [p for p in f.get("params") or [] if p["name"] != lf and p["name"] not in outs]
    if not ps or base(ps[0]["canonical"]) != "Temporal":
        return None
    forms = []
    for s in f.get("sqlSignatures") or []:
        cols = s.get("columns") or []
        froms = [c.get("from") for c in cols]
        if not s.get("retSet") or froms[-1:] != ["return"] or sorted(froms[:-1]) != sorted(outs):
            return None
        args = s.get("args") or []
        if not args or args[0] not in SIG_TEMPORAL_ACC or cols[-1].get("type") != args[0]:
            return None
        bound = s.get("boundArgs") or {}
        ins = [p for p in ps if p["name"] not in bound]
        if len(ins) != len(args):
            return None
        if any(_row_arg(p, t) is None for p, t in zip(ins[1:], args[1:])):
            return None
        bins = [(c, _split_bin(f, c["from"], c)) for c in cols[:-1]]
        if any(m is None for _c, m in bins):
            return None
        forms.append((s, ins, bound, bins))
    return forms or None


def split_body_key(f, s, bound, bins):
    """What a body of #shape_split depends on beyond the temporal type and the column names it reads
    from its info: the parameters bound, the declared arguments and defaults, the bin types."""
    return (f["name"], tuple(sorted(bound.items())), tuple(s["args"][1:]),
            tuple(str(a) for a in s.get("argDefaults") or []), tuple(m[0] for _c, m in bins))


def emit_split(f, S, s, ins, bound, bins):
    """The info, bind, local state and in-out function of the forms of a signature of #shape_split:
    each reads the arguments its call passes and the SQL default of the others, and the info holds
    the temporal type and the column names. A function stating in `rowsFunction` the one that finds
    its rows gives DuckDB their number when its arguments are constant: the bind reads them as the
    in-out function reads a row. A call MEOS refuses has no number, its error is of the execution."""
    name = f["name"]
    rows = f.get("rowsFunction")
    args = s["args"]
    defs = s.get("argDefaults") or [None] * len(ins)
    byname = {p["name"]: i for i, p in enumerate(ins)}
    lf = f["shape"]["arrayReturn"]["lengthFrom"]["name"]
    outs = [o["param"] for o in f["shape"]["outputArrays"]]
    slot = {c["from"]: j for j, (c, _m) in enumerate(bins)}
    geo = any(m[0] == "MobilityDuckGeometryType()" for _c, m in bins)
    n = len(ins)
    types = ", ".join([m[0] for _c, m in bins] + ["info.ttype"])
    # the arguments of the call, read from the formats `u` at the positions `r`
    reads = ["Temporal *t = BlobToTemporal(UnifiedVectorFormat::GetData<string_t>(u[0])[r[0]]);"]
    call, frees = ["t"], []
    for p in [q for q in f["params"] if q["name"] != lf and q["name"] not in outs][1:]:
        nm = p["name"]
        if nm in bound:
            call.append(str(bound[nm]))
            continue
        i = byname[nm]
        _dt, cpp, expr, freed = _row_arg(p, args[i])
        e = expr.replace("a2", f"UnifiedVectorFormat::GetData<{cpp}>(u[{i}])[r[{i}]]")
        if defs[i] is not None:
            if freed and args[i] in ("geometry", "geography"):
                d = '%s("%s", -1)' % ("geog_in" if args[i] == "geography" else "geom_in",
                                      str(defs[i]).strip().strip("'"))
            else:
                d = forward_literal(p, defs[i])
                if d is None or freed or base(p["canonical"]) == "Interval":
                    raise ValueError(f"{name}: no literal for {nm}")
            e = f"(k > {i} ? {e} : {d})"
        if freed:
            reads.append(f"auto *g{i} = {e};")
            frees.append(f"{release_of(expr)}(g{i})")
            call.append(f"g{i}")
        else:
            call.append(e)
    L = [f"struct {S}Info : public TableFunctionInfo {{",
         f"    {S}Info(LogicalType t, vector<string> n) : ttype(std::move(t)), names(std::move(n)) {{}}",
         "    LogicalType ttype;",
         "    vector<string> names;",
         "};",
         f"struct {S}State : public LocalTableFunctionState {{",
         "    Temporal **parts = nullptr; int count = 0; int idx = 0;"]
    ptr = lambda c: c + ("" if c.endswith("*") else " ")  # noqa: E731 -- `GSERIALIZED **`, `int *`
    L += [f"    {ptr(m[1])}*b{j} = nullptr;" for j, (_c, m) in enumerate(bins)]
    L += ["    idx_t row = 0; bool loaded = false;",
          "    void Release() {",
          "        for (int k = idx; k < count; k++) {",
          f"            {RELEASE}(parts[k]);"]
    L += [f"            {RELEASE}(b{j}[k]);" for j, (_c, m) in enumerate(bins) if m[3]]
    L += ["        }",
          f"        {RELEASE}(parts);" + "".join(f" {RELEASE}(b{j});" for j in range(len(bins))),
          "        parts = nullptr;" + "".join(f" b{j} = nullptr;" for j in range(len(bins)))
          + " count = 0; idx = 0;",
          "    }",
          f"    ~{S}State() {{ Release(); }}",
          "};"]
    if rows:
        L += [f"struct {S}Data : public TableFunctionData {{",
              "    bool counted = false; idx_t rows = 0;",
              "};",
              f"static unique_ptr<NodeStatistics> {S}RowsFn(ClientContext &, const FunctionData *bind_data) {{",
              f"    auto &data = bind_data->Cast<{S}Data>();",
              "    return data.counted ? make_uniq<NodeStatistics>(data.rows, data.rows) : make_uniq<NodeStatistics>();",
              "}"]
    L += [f"static unique_ptr<FunctionData> {S}BindFn(ClientContext &{'context' if rows else ''}, "
          "TableFunctionBindInput &input,",
          "                                          vector<LogicalType> &types, vector<string> &names) {",
          f"    auto &info = input.info->Cast<{S}Info>();",
          f"    types = {{{types}}};",
          "    names = info.names;"]
    if rows:
        L += [f"    auto data = make_uniq<{S}Data>();",
              "    const idx_t k = input.inputs.size();",
              "    if (k == 0) return std::move(data);",
              "    EnsureMeosThreadInitialized(context);",
              "    vector<Vector> args;",
              f"    UnifiedVectorFormat u[{n}];",
              f"    idx_t r[{n}];",
              "    bool valid = true;",
              "    for (idx_t c = 0; c < k; c++) args.emplace_back(input.inputs[c]);",
              "    for (idx_t c = 0; c < k; c++) {",
              "        args[c].ToUnifiedFormat(1, u[c]);",
              "        r[c] = u[c].sel->get_index(0);",
              "        valid = valid && u[c].validity.RowIsValid(r[c]);",
              "    }",
              "    if (valid) {",
              "        try {"]
        L += [f"            {x}" for x in reads]
        L += [f"            Set *s = {rows}({', '.join(call)});",
              "            free(t);" + _frees(frees),
              "            data->rows = s ? set_num_values(s) : 0;",
              f"            {RELEASE}(s);",
              "        } catch (const InvalidInputException &) {",
              "            return std::move(data);",
              "        }",
              "    }",
              "    data->counted = true;",
              "    return std::move(data);"]
    else:
        L.append("    return make_uniq<TableFunctionData>();")
    L += ["}",
          f"static unique_ptr<LocalTableFunctionState> {S}InitFn(ExecutionContext &context, TableFunctionInitInput &,",
          "                                          GlobalTableFunctionState *) {",
          "    EnsureMeosThreadInitialized(context.client);",
          f"    return make_uniq<{S}State>();",
          "}",
          f"static OperatorResultType {S}InOutFn(ExecutionContext &, TableFunctionInput &data, DataChunk &input,",
          "                                          DataChunk &output) {",
          f"    auto &st = data.local_state->Cast<{S}State>();"]
    if geo:
        L.append("    ArenaAllocator arena(Allocator::DefaultAllocator());")
    L += ["    idx_t i = 0;",
          "    while (i < STANDARD_VECTOR_SIZE) {",
          "        if (!st.loaded) {",
          "            if (st.row >= input.size()) {",
          "                if (i > 0) {",
          "                    output.SetCardinality(i);",
          "                    return OperatorResultType::HAVE_MORE_OUTPUT;",
          "                }",
          "                st.row = 0;",
          "                return OperatorResultType::NEED_MORE_INPUT;",
          "            }",
          "            const idx_t k = input.ColumnCount();",
          f"            UnifiedVectorFormat u[{n}];",
          f"            idx_t r[{n}];",
          "            bool valid = true;",
          "            for (idx_t c = 0; c < k; c++) {",
          "                input.data[c].ToUnifiedFormat(input.size(), u[c]);",
          "                r[c] = u[c].sel->get_index(st.row);",
          "                valid = valid && u[c].validity.RowIsValid(r[c]);",
          "            }",
          "            if (valid) {"]
    L += [f"                {x}" for x in reads]
    call += [f"&st.b{slot[o]}" for o in outs] + ["&st.count"]
    L += [f"                st.parts = {name}({', '.join(call)});",
          "                free(t);" + _frees(frees),
          "                if (!st.parts) st.count = 0;",
          "            }",
          "            st.loaded = true;",
          "        }",
          "        if (st.idx >= st.count) {",
          "            st.Release();",
          "            st.loaded = false;",
          "            st.row++;",
          "            continue;",
          "        }"]
    for j, (_c, m) in enumerate(bins):
        L += ["        {",
              f"            auto &v = output.data[{j}];",
              f"            {ptr(m[1])}x = st.b{j}[st.idx];",
              f"            {m[2]}",
              "        }"]
    L += ["        {",
          f"            auto &v = output.data[{len(bins)}];",
          "            Temporal *x = st.parts[st.idx];",
          "            FlatVector::GetData<string_t>(v)[i] = StringVector::AddStringOrBlob(v, (const char *) x, "
          "temporal_mem_size(x));",
          f"            {RELEASE}(x);",
          "        }",
          "        st.idx++; i++;",
          "    }",
          "    output.SetCardinality(i);",
          "    return OperatorResultType::HAVE_MORE_OUTPUT;",
          "}",
          f"static TableFunction {S}Table(TableFunction fn, const LogicalType &t, vector<string> names) {{",
          f"    fn.bind = {S}BindFn;",
          f"    fn.init_local = {S}InitFn;",
          f"    fn.in_out_function = {S}InOutFn;",
          *([f"    fn.cardinality = {S}RowsFn;"] if rows else []),
          f"    fn.function_info = make_shared_ptr<{S}Info>(t, std::move(names));",
          "    return fn;",
          "}",
          ""]
    return "\n".join(L)

# ── one row of values MEOS writes back: a composite answered as a STRUCT ──────────────────────
# MobilityDB declares asMVTGeom as RETURNS geom_times (`CREATE TYPE geom_times AS (geom geometry,
# times bigint[])`): tpoint_as_mvtgeom answers whether the value meets the bounds and hands the
# geometry back through one out-parameter and the times through an array and its count, which the
# catalog states per signature (`columns`, `from` naming each out-parameter, an array column typed
# `T[]` read whole). The scalar reads the arguments its call passes and the SQL default of the
# others, as #emit_split reads them, and a call that meets nothing, or a NULL argument (the function
# is STRICT), answers NULL.


def _row_arg(p, sqlt):
    """#_split_arg, and a box or another value a blob carries (`PTR_IN`) as the declared SQL type."""
    a = _split_arg(p, sqlt)
    if a is not None:
        return a
    b, n = base(p["canonical"]), norm(p["canonical"])
    dt = SQL_BASE_TO_DUCK.get(sqlt) or SET_TYPES.get(sqlt)
    if n.count("*") == 1 and b in PTR_IN and PTR_IN[b][0] != "MD_TEMPORAL" and dt:
        return (dt, "string_t", PTR_IN[b][1] % "a2", True)
    return None


def _row_col(f, col, arrays, lenp):
    """(DuckDB type, C type of the out-parameter's target, kind, element C++ type) for a column of
    #shape_row_out: a geometry handed back alone, or an array of by-value elements read whole. A
    column the catalog states `from: return` is the function's own result, a geometry here."""
    if col.get("from") == "return":
        rt = norm(f["returnType"]["canonical"])
        if rt == "GSERIALIZED *" and col["type"] in ("geometry", "geography"):
            return ("MobilityDuckGeometryType()", rt, "geo", None)
        return None
    p = next((q for q in f["params"] if q["name"] == col.get("from")), None)
    if p is None:
        return None
    n = re.sub(r"^struct\s+", "", norm(p["canonical"]))
    if not n.endswith("**"):
        return None
    tgt = n[:-1].strip()
    if p["name"] in arrays:
        elem = tgt[:-1].strip()
        et = col["type"][:-2] if col["type"].endswith("[]") else None
        dt = SQL_BASE_TO_DUCK.get(et or "")
        if not lenp or elem not in SPLIT_BIN or SPLIT_BIN[elem][1] or not dt:
            return None
        return (f"LogicalType::LIST({dt})", tgt, "list", SPLIT_BIN[elem][0])
    if tgt == "GSERIALIZED *" and col["type"] in ("geometry", "geography"):
        return ("MobilityDuckGeometryType()", tgt, "geo", None)
    return None


def shape_row_out(f):
    """[(sqlSignature, inputs, columns)] for a retired group's public function answering one row of
    values it hands back through out-parameters, with a bool stating whether there is one; None
    otherwise. `columns` holds the (column, marshal) of each declared column."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    # The row exists when the bool answers true, or when the result a column takes `from: return`
    # is not null (tpoint_as_mvtgeom answers its geometry and hands back its times).
    from_return = any(c.get("from") == "return" for s in f.get("sqlSignatures") or []
                      for c in s.get("columns") or [])
    if norm(f["returnType"]["canonical"]) != "bool" and not from_return:
        return None
    sh = f.get("shape") or {}
    outs = sh.get("outParams") or []
    arrays = {o.get("param") for o in sh.get("outputArrays") or []}
    sigs = f.get("sqlSignatures") or []
    if not sigs or not outs:
        return None
    forms = []
    for s in sigs:
        cols = s.get("columns") or []
        froms = [c.get("from") for c in cols]
        if (s.get("retSet") or not cols or not set(froms) - {"return"} <= set(outs)
                or s.get("boundArgs")):
            return None
        rest = [o for o in outs if o not in froms]
        lenp = rest[0] if len(rest) == 1 and arrays else None
        if (arrays and not lenp) or (not arrays and rest):
            return None
        ms = [(c, _row_col(f, c, arrays, lenp)) for c in cols]
        if any(m is None for _c, m in ms):
            return None
        ins = [p for p in f["params"] if p["name"] not in outs]
        args = s.get("args") or []
        if len(ins) != len(args) or args[0] not in SIG_TEMPORAL_ACC or base(ins[0]["canonical"]) != "Temporal":
            return None
        if any(_row_arg(p, a) is None for p, a in zip(ins[1:], args[1:])):
            return None
        forms.append((s, ins, ms))
    return forms or None


def emit_row_out(f, tag, s, ins, ms):
    """The scalar of a signature of #shape_row_out, over every argument count its defaults allow."""
    name = f["name"]
    args = s["args"]
    defs = s.get("argDefaults") or [None] * len(ins)
    n = len(ins)
    outs = f["shape"]["outParams"]
    geo = any(m[2] == "geo" for _c, m in ms)
    L = [f"static void Gen_{name}_{tag}(DataChunk &args, ExpressionState &, Vector &result) {{",
         "    EnsureMeosThreadInitialized();",
         "    const idx_t rows = args.size(), k = args.ColumnCount();",
         f"    UnifiedVectorFormat u[{n}];",
         "    for (idx_t c = 0; c < k; c++) args.data[c].ToUnifiedFormat(rows, u[c]);",
         "    result.SetVectorType(VectorType::FLAT_VECTOR);",
         "    auto &cols = StructVector::GetEntries(result);",
         "    auto &valid_out = FlatVector::Validity(result);"]
    if geo:
        L.append("    ArenaAllocator arena(Allocator::DefaultAllocator());")
    empty = "".join(f" FlatVector::GetData<list_entry_t>(*cols[{j}])[i] = list_entry_t{{ListVector::GetListSize(*cols[{j}]), 0}};"
                    for j, (_c, m) in enumerate(ms) if m[2] == "list")
    L += ["    for (idx_t i = 0; i < rows; i++) {",
          f"        idx_t r[{n}];",
          "        bool valid = true;",
          "        for (idx_t c = 0; c < k; c++) {",
          "            r[c] = u[c].sel->get_index(i);",
          "            valid = valid && u[c].validity.RowIsValid(r[c]);",
          "        }",
          f"        if (!valid) {{ valid_out.SetInvalid(i);{empty} continue; }}",
          "        Temporal *t = BlobToTemporal(UnifiedVectorFormat::GetData<string_t>(u[0])[r[0]]);"]
    call, frees = ["t"], []
    for i, p in enumerate(ins[1:], 1):
        _dt, cpp, expr, freed = _row_arg(p, args[i])
        e = expr.replace("a2", f"UnifiedVectorFormat::GetData<{cpp}>(u[{i}])[r[{i}]]")
        if defs[i] is not None:
            d = forward_literal(p, defs[i])
            if d is None or freed:
                raise ValueError(f"{name}: no literal for {p['name']}")
            e = f"(k > {i} ? {e} : {d})"
        if freed:
            L.append(f"        auto *x{i} = {e};")
            frees.append(f"{release_of(expr)}(x{i})")
            call.append(f"x{i}")
        else:
            call.append(e)
    tgt = {c["from"]: m[1] for c, m in ms}
    lenp = next((o for o in outs if o not in tgt), None)
    for o in outs:
        if o in tgt:
            L.append(f"        {tgt[o]}{'' if tgt[o].endswith('*') else ' '}o_{o} = nullptr;")
    if lenp:
        L.append(f"        int o_{lenp} = 0;")
    call += [f"&o_{o}" for o in outs]
    # A column taken `from: return` is the result itself, and the row exists when it is not null
    found = (f"        bool found = {name}({', '.join(call)});" if "return" not in tgt else
             f"        {tgt['return']}o_return = {name}({', '.join(call)}); bool found = o_return != nullptr;")
    L += [found,
          "        free(t);" + _frees(frees),
          "        if (!found" + "".join(f" || !o_{c['from']}" for c, m in ms if m[2] == "geo") + ") {",
          "            valid_out.SetInvalid(i);" + "".join(f" {RELEASE}(o_{o});" for o in outs if o in tgt) + empty,
          "            continue;",
          "        }"]
    for j, (c, m) in enumerate(ms):
        o = c["from"]
        if m[2] == "geo":
            L += ["        {",
                  f"            auto &v = *cols[{j}];",
                  f"            FlatVector::GetData<string_t>(v)[i] = GSerializedToGeometry(o_{o}, arena, v);",
                  f"            {RELEASE}(o_{o});",
                  "        }"]
        else:
            L += ["        {",
                  f"            auto &v = *cols[{j}];",
                  "            idx_t off = ListVector::GetListSize(v);",
                  f"            ListVector::Reserve(v, off + o_{lenp});",
                  f"            auto d = FlatVector::GetData<{m[3]}>(ListVector::GetEntry(v));",
                  f"            for (int e = 0; e < o_{lenp}; e++) d[off + e] = ({m[3]}) o_{o}[e];",
                  f"            FlatVector::GetData<list_entry_t>(v)[i] = list_entry_t{{off, (idx_t) o_{lenp}}};",
                  f"            ListVector::SetListSize(v, off + o_{lenp});",
                  f"            {RELEASE}(o_{o});",
                  "        }"]
    L += ["    }",
          "    if (args.AllConstant()) result.SetVectorType(VectorType::CONSTANT_VECTOR);",
          "}",
          ""]
    return "\n".join(L)


# ── the boxes of a spatial value and the tile of a point: one scalar per row ───────────────
# spaceBoxes and spaceTimeBoxes answer stbox[] from a spatial temporal value, its sizes, an origin
# geometry, a time origin and two flags; getSpaceTile and getSpaceTimeTile answer one stbox from a
# point. Their signatures differ in the sizes a one-size form binds (`boundArgs`) and share the
# trailing SQL defaults (`argDefaults`), as the tiles of a box do, so each form reads the first
# `k` declared arguments per row and passes the bound and defaulted ones as literals. A geometry
# past the first operand is read in the SRID of the first, as the hand executors read the
# origin: tspatial_srid of a temporal value, 0 for a geometry.
def shape_box_scalars(f):
    """[(first kind, [(sigs, ins, bound)]), ret kind] for a retired group's public function
    answering stbox[] from a spatial temporal value, its tail other than the split-into-N count
    #shape_array takes, or one stbox from a geometry followed by a geometry; None otherwise.
    Signatures with the same tail and the same bindings share one body. #shape_array refuses what
    this takes, so each form registers once."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    ps = [p for p in f.get("params") or [] if p.get("name") != lf]
    if len(ps) < 2:
        return None
    b0, n0 = base(ps[0]["canonical"]), norm(ps[0]["canonical"])
    if n0.count("*") != 1 or b0 not in ("Temporal", "GSERIALIZED"):
        return None
    if ar:
        if base((ar.get("element") or {}).get("canonical") or "") != "STBox" or not lf \
                or b0 != "Temporal":
            return None
        if all(norm(p["canonical"]) == "int32_t" for p in ps[1:]) and len(ps) == 2:
            return None                          # #shape_array's split-into-N tail
        ret = "list"
    else:
        rc = f.get("returnType") or {}
        if base(rc.get("canonical") or "") != "STBox" or norm(rc["canonical"]).count("*") != 1 \
                or b0 != "GSERIALIZED" or not any(base(p["canonical"]) == "GSERIALIZED"
                                                   for p in ps[1:]):
            return None
        ret = "box"
    groups = {}
    for s in f.get("sqlSignatures") or []:
        if s.get("retSet"):
            return None
        bound = s.get("boundArgs") or {}
        ins = [p for p in ps if p["name"] not in bound]
        args = s.get("args") or []
        if len(ins) != len(args) or any(_tile_arg(p) is None for p in ins[1:]):
            return None
        if b0 == "Temporal" and args[0] not in SIG_TEMPORAL_ACC:
            return None
        if b0 == "GSERIALIZED" and args[0] != "geometry":
            return None
        key = (tuple(args[1:]), tuple(sorted(bound.items())), tuple(s.get("argDefaults") or []))
        groups.setdefault(key, (s, ins, bound, []))[3].append(args[0])
    if not groups:
        return None
    return ("temporal" if b0 == "Temporal" else "geo", list(groups.values()), ret)


def emit_box_scalars(f, first, tag, s, ins, bound, k, ret):
    """The per-row body of one form of #shape_box_scalars reading the first `k` declared
    arguments, the others from their SQL defaults."""
    name = f["name"]
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    ps = [p for p in f["params"] if p.get("name") != lf]
    defs = s.get("argDefaults") or [None] * len(ins)
    byname = {p["name"]: i for i, p in enumerate(ins)}
    L = [f"static void Gen_{name}_{tag}(DataChunk &args, ExpressionState &, Vector &result) {{",
         "    EnsureMeosThreadInitialized();",
         "    const idx_t rows = args.size();",
         f"    for (idx_t c = 0; c < {k}; c++) args.data[c].Flatten(rows);",
         "    auto &outv = FlatVector::Validity(result);"]
    # the SRID the type of each geometry argument states, 0 if none (GeometryCrsSrid); among
    # geometries alone, one stating none takes the first stated one, as #emit_nary_scalars
    gidx = ([0] if first != "temporal" else []) + [
        byname[p["name"]] for p in ps[1:] if p["name"] not in bound
        and byname[p["name"]] < k and base(p["canonical"]) == "GSERIALIZED"]
    for gi in gidx:
        L.append(f"    const int32_t crs{gi} = GeometryCrsSrid(args.data[{gi}].GetType());")
    if first != "temporal":
        L.append("    const int32_t crs_any = %s;" % ("".join(
            f"crs{gi} ? crs{gi} : " for gi in gidx) + "0"))
    if ret == "list":
        L += ["    auto list_entries = FlatVector::GetData<list_entry_t>(result);",
              "    idx_t off = 0;"]
    else:
        L.append("    auto out = FlatVector::GetData<string_t>(result);")
    L += ["    for (idx_t i = 0; i < rows; i++) {",
          "        bool valid = true;",
          f"        for (idx_t c = 0; c < {k}; c++)",
          "            if (!FlatVector::Validity(args.data[c]).RowIsValid(i)) { valid = false; break; }",
          "        if (!valid) {",
          "            outv.SetInvalid(i);" + (" list_entries[i] = list_entry_t{off, 0};"
                                              if ret == "list" else ""),
          "            continue;",
          "        }",
          "        string_t a0 = FlatVector::GetData<string_t>(args.data[0])[i];"]
    if first == "temporal":
        L += ["        Temporal *x0 = BlobToTemporal(a0);",
              "        int32_t srid0 = tspatial_srid(x0);"]
        free_x0 = "free(x0);"
    else:
        L += ["        GSERIALIZED *x0 = GeometryToGSerialized(a0, crs_any);",
              "        int32_t srid0 = crs_any;"]
        free_x0 = f"{RELEASE}(x0);"
    call, geos = ["x0"], []
    for p in ps[1:]:
        nm = p["name"]
        if nm in bound:
            call.append(str(bound[nm]))
            continue
        i = byname[nm]
        bb = base(p["canonical"])
        if bb == "GSERIALIZED":
            g = f"g{i}"
            if i < k:
                L.append(f"        GSERIALIZED *{g} = GeometryToGSerialized("
                         f"FlatVector::GetData<string_t>(args.data[{i}])[i], crs{i} ? crs{i} : srid0);")
            else:
                lit = str(defs[i]).strip().strip("'")
                L.append(f"        GSERIALIZED *{g} = geom_in(\"{lit}\", -1);")
            geos.append(g)
            call.append(g)
            continue
        if i >= k:
            lit = forward_literal(p, defs[i])
            if lit is None:
                raise ValueError(f"{name}: no literal for {nm}")
            call.append(lit)
        else:
            _dt, cpp, expr, _freed = _split_arg(p, s["args"][i])
            call.append(expr.replace("a2", f"FlatVector::GetData<{cpp}>(args.data[{i}])[i]"))
    frees = free_x0 + "".join(f" {RELEASE}({g});" for g in geos)
    if ret == "list":
        L += ["        int count = 0;",
              f"        STBox *arr = {name}({', '.join(call)}, &count);",
              f"        {frees}",
              "        int n = (arr && count > 0) ? count : 0;",
              "        ListVector::Reserve(result, off + n);",
              "        ListVector::SetListSize(result, off + n);",
              "        list_entries[i] = list_entry_t{off, (uint64_t) n};",
              "        if (n > 0) {",
              "            auto &child_vector = ListVector::GetEntry(result);",
              "            child_vector.SetVectorType(VectorType::FLAT_VECTOR);",
              "            auto *cd = FlatVector::GetData<string_t>(child_vector);",
              "            for (int j = 0; j < n; ++j) { %s }" % ARRAY_ELEM["STBox"][2],
              "            off += n;",
              "        }",
              f"        {RELEASE}(arr);"]
    else:
        L += [f"        STBox *r = {name}({', '.join(call)});",
              f"        {frees}",
              "        if (!r) { outv.SetInvalid(i); continue; }",
              "        out[i] = %s;" % (PTR_RET["STBox"][1] % "r")]   # frees r
    L += ["    }", "}", ""]
    return "\n".join(L)


def box_tile_forms(s, ins):
    """The numbers of declared arguments a signature registers: all of them, and each shorter
    form its trailing SQL defaults allow."""
    n = len(ins)
    defs = s.get("argDefaults") or [None] * n
    ks = [n]
    k = n
    while k > 1 and defs[k - 1] is not None:
        k -= 1
        ks.append(k)
    return ks

def shape_nary_scalars(f):
    """(first operand kind, [scalar marshals], return kind) for a retired group's function whose
    first operand is a temporal value or a geometry, followed by three or more by-value scalars,
    answering a temporal value or a geometry (rotate(tgeompoint, float, float, float), affine over
    twelve), past the three operands DuckDB's executors take; None otherwise. The shape reads every
    operand per row, as the hand Tgeo_affine_12 executor does, and answers NULL for any NULL one.
    It also reads the operands no other shape takes beside a temporal value or a geometry: a
    duration, an enum read from its name, a text, a second geometry or temporal value, an array of
    geometries first, a by-value result of a geometry and a geometry handed back through an
    out-parameter."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    ins, out = classify(f)
    if not ins:
        return None
    b0, n0 = base(ins[0]["canonical"]), norm(ins[0]["canonical"])
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    # a set, span or span set followed by up to two arguments a value takes, answering a set, span
    # or span set: shiftScale(intspan, integer, integer), shiftScale(tstzset, interval, interval),
    # and a container of another kind, span(intspanset) -> intspan, spanN(intspanset, integer),
    # dates(datespanset) -> dateset
    # (an array of boxes with its count, round(stbox[], integer), is not one container: the
    # catalog's `inputArrays` names it, and #shape_sig_call reads it as a LIST)
    arrs = {a.get("param") for a in (f.get("shape") or {}).get("inputArrays") or []}
    if out is None and b0 in CONT_BLOBTO and n0.endswith("*") and len(ins) <= 3 \
            and ins[0]["name"] not in arrs:
        # a span past the first answering a box is a period (tbox(intspan, tstzspan)), read as
        # #span_operand reads one
        tail = [shape_arg(p) or (span_operand(f, p, k) if rb in ("TBox", "STBox") else None)
                for k, p in enumerate(ins[1:], start=1)]
        if None in tail or rb not in CONT_BLOBTO or not rn.endswith("*") \
                or "const" in f["returnType"]["canonical"]:
            return None
        # its own kind back, from nothing or one by-value scalar, is #shape_set's and
        # #shape_span's (shift(intspan, integer)); a duration is this shape's (shift(tstzspan,
        # interval))
        if rb == b0 and (len(ins) == 1 or (len(ins) == 2 and base(ins[1]["canonical"]) in SCALAR_ARG
                                           and "*" not in norm(ins[1]["canonical"]))):
            return None
        return ("cont:" + b0, tail, "cont:" + rb)
    # an array of geometries with its count (collect(geometry[]), makeLine(geometry[])), the
    # array and its length the catalog's `inputArrays` names, read from a LIST of GEOMETRY
    arr = ((f.get("shape") or {}).get("inputArrays") or [None])[0]
    if n0.replace("*", "").strip() == "GSERIALIZED" and n0.endswith("**") and arr and len(ins) >= 2 \
            and arr.get("param") == ins[0]["name"] \
            and (arr.get("lengthFrom") or {}).get("name") == ins[1]["name"] \
            and base(ins[1]["canonical"]) == "int32_t" and "*" not in norm(ins[1]["canonical"]):
        # an array of geographies alone (geoUnion(geography[])) is a gap: its LIST of GEOMETRY is
        # the one of the geometries, whose function (geoUnion(geometry[])) it would replace
        if not any((s.get("args") or [None])[0] == "geometry[]"
                   for s in f.get("sqlSignatures") or []):
            return None
        first, ins = "geoarr", [ins[0]] + ins[2:]
    elif not n0.endswith("*") or n0.endswith("**") or b0 not in ("Temporal", "GSERIALIZED"):
        return None
    else:
        first = "temporal" if b0 == "Temporal" else "geo"
    # a geometry handed back through an out-parameter, the call answering whether there is one
    # (geoMeasure(tgeompoint, tfloat, boolean) over tpoint_tfloat_to_geomeas)
    if out is not None and not (norm(out) == "GSERIALIZED **"
                                and norm(f["returnType"]["canonical"]) == "bool"):
        return None
    # a temporal value with fewer scalars is the unary, binary and ternary shapes'; one with a
    # geometry or a second temporal value among them, or a geometry handed back, is this one's
    # where no other shape takes it (rotate(tgeompoint, float, geometry)); a geometry, which no
    # other shape takes first, is this one's whatever its scalars (reverse(geometry))
    if first == "temporal" and len(ins) < 4:
        later = {base(p["canonical"]) for p in ins[1:] if norm(p["canonical"]).count("*") == 1}
        if not (later & {"GSERIALIZED", "Temporal"} or out is not None):
            return None
        if any(s(f) for s in (shape_binary, shape_ternary, shape_geo_temporal, shape_binary_tt,
                              shape_binary_tt_scalar, shape_outparam)):
            return None
    sigs = f.get("sqlSignatures") or []
    tail = []
    for k, p in enumerate(ins[1:], start=1):
        bb, nn = base(p["canonical"]), norm(p["canonical"])
        # the period of a geometry's box (stbox(geometry, tstzspan)), read as #span_operand reads one
        sp = span_operand(f, p, k) if first == "geo" and rb == "STBox" else None
        if sp is not None:
            tail.append(sp)
            continue
        # a geometry, read in the SRID its type states (crs<k>, #emit_nary_scalars), else in the
        # SRID of the temporal value beside it as #emit_geo_temporal reads one, else in SRID 0, and
        # freed after the call (#hoist_span_operands)
        if bb == "GSERIALIZED" and nn.count("*") == 1:
            srid = (f"crs{k} ? crs{k} : tspatial_srid(x0)" if first == "temporal"
                    else f"crs{k} ? crs{k} : crs_any")
            tail.append(("MobilityDuckGeometryType()", "string_t",
                         "GeometryToGSerialized(a2, %s)" % srid))
            continue
        # a temporal value, typed by the one SQL type every signature declares there
        # (geoMeasure(tgeompoint, tfloat, boolean)) and freed after the call
        if bb == "Temporal" and nn.count("*") == 1:
            decl = {s["args"][k] for s in sigs if len(s.get("args") or []) == len(ins)}
            acc = SIG_TEMPORAL_ACC.get(decl.pop()) if len(decl) == 1 else None
            if acc is None:
                return None
            tail.append((acc, "string_t", "BlobToTemporal(a2)"))
            continue
        # a by-value scalar, a duration, an enum read from its name or a text, as #shape_arg
        # reads one (tsample(tint, interval, timestamptz, text), buffer(geometry, float, text))
        sa = shape_arg(p)
        if sa is None:
            return None
        tail.append(sa)
    if out is not None:
        return (first, tail, "geo:out")
    # a by-value result of a geometry or an array of them (numPoints(geometry),
    # distance(geometry, geometry)), as #scalar_ret4 types and writes it
    if first != "temporal" and rb in SCALAR_RET_CPP and "*" not in rn:
        return (first, tail, "scalar")
    if not rn.endswith("*") or "const" in f["returnType"]["canonical"]:
        return None
    if rb in TEMPORAL_PTR_RET:
        ret = "temporal"
    elif rb == "GSERIALIZED":
        ret = "geo"
    elif rb in CONT_BLOBTO and first == "geo":
        # the box of a geometry (stbox(geometry)), typed by the signature as a container is
        ret = "cont:" + rb
    elif rb == "char" and first in ("temporal", "geo"):
        # the text of a temporal value (asMFJSON(tfloat, integer, integer, integer)) or of a
        # geometry (asText(geometry, integer), relate(geometry, geometry)), the size of a sized
        # writer folded by #fold_string_sizes as asMFJSON's is
        ret = "text"
    else:
        return None
    return (first, tail, ret)

def emit_nary_scalars(f, first, tail, ret, dval=None):
    """The per-row body of #shape_nary_scalars: every operand flattened and read at the row, a
    temporal operand decoded by BlobToTemporal and a geometry by GeometryToGSerialized with SRID 0
    as #emit_geo_pair_out reads one, the result marshalled as #emit_body returns it. With `dval`,
    the shorter `Gen_<fn>_d` the trailing SQL default answers, that literal in the last
    argument's place, as #emit_defaulted_ternary is the shorter body of a ternary one."""
    name = f["name"]
    sfx = "_d" if dval is not None else ""
    if dval is not None:
        tail = tail[:-1]
    n = 1 + len(tail)
    # a by-value result is written in the type #scalar_ret4 registers it as
    _sreg, sct, scpp, sexpr = scalar_ret4(f) if ret == "scalar" else (None, None, "string_t", None)
    L = [f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &state, Vector &result) {{",
         "    EnsureMeosThreadInitialized();",
         "    const idx_t rows = args.size();",
         f"    for (idx_t c = 0; c < {n}; c++) args.data[c].Flatten(rows);"]
    if first == "geoarr":
        L += ["    auto in0 = ListVector::GetData(args.data[0]);",
              "    auto &ch0 = ListVector::GetEntry(args.data[0]);",
              "    ch0.Flatten(ListVector::GetListSize(args.data[0]));",
              "    auto ch0d = FlatVector::GetData<string_t>(ch0);",
              "    auto &ch0v = FlatVector::Validity(ch0);"]
    else:
        L.append("    auto in0 = FlatVector::GetData<string_t>(args.data[0]);")
    # the SRID the type of each geometry operand states, 0 if none (GeometryCrsSrid)
    if first in ("geo", "geoarr"):
        L.append("    const int32_t crs0 = GeometryCrsSrid(args.data[0].GetType());")
    geos = [0] if first in ("geo", "geoarr") else []
    for k, (dt, cpp, _m) in enumerate(tail, start=1):
        L.append(f"    auto in{k} = FlatVector::GetData<{cpp}>(args.data[{k}]);")
        if dt == "MobilityDuckGeometryType()":
            L.append(f"    const int32_t crs{k} = GeometryCrsSrid(args.data[{k}].GetType());")
            geos.append(k)
    # Among geometries alone, one whose type states no CRS states nothing, and takes the SRID
    # the first of them stating one states; two stating different ones are MEOS's to refuse
    if first in ("geo", "geoarr"):
        L.append("    const int32_t crs_any = %s;" % ("".join(
            f"crs{k} ? crs{k} : " for k in geos) + "0"))
    L += [f"    auto out = FlatVector::GetData<{scpp}>(result);",
          "    auto &outv = FlatVector::Validity(result);",
          "    for (idx_t i = 0; i < rows; i++) {",
          "        bool valid = true;",
          f"        for (idx_t c = 0; c < {n}; c++)",
          "            if (!FlatVector::Validity(args.data[c]).RowIsValid(i)) { valid = false; break; }",
          "        if (!valid) { outv.SetInvalid(i); continue; }"]
    free_x0 = ["        free(x0);"]
    if first == "temporal":
        L.append("        Temporal *x0 = BlobToTemporal(in0[i]);")
    elif first.startswith("cont:"):
        cb = first.split(":", 1)[1]
        L.append(f"        {cb} *x0 = {CONT_BLOBTO[cb]}(in0[i]);")
    elif first == "geoarr":
        # the geometries of the list, a NULL one refused with PostgreSQL's message as
        # #shape_sig_call refuses it, and no geometry answering NULL as the SQL function does
        # (count == 0)
        L += ["        const list_entry_t le0 = in0[i];",
              "        GSERIALIZED **x0 = (GSERIALIZED **) malloc(sizeof(GSERIALIZED *) * (le0.length + 1));",
              "        int n0 = 0;",
              "        for (idx_t j = 0; j < le0.length; j++) {",
              "            if (!ch0v.RowIsValid(le0.offset + j)) {",
              f"                for (int e = 0; e < n0; e++) {RELEASE}(x0[e]);",
              "                free(x0);",
              "                throw InvalidInputException(\"null array element not allowed in "
              "this context\");",
              "            }",
              "            x0[n0++] = GeometryToGSerialized(ch0d[le0.offset + j], crs_any);",
              "        }",
              "        if (n0 == 0) { free(x0); outv.SetInvalid(i); continue; }"]
        free_x0 = [f"        for (int j = 0; j < n0; j++) {RELEASE}(x0[j]);", "        free(x0);"]
    else:
        L.append("        GSERIALIZED *x0 = GeometryToGSerialized(in0[i], crs_any);")
        free_x0 = [f"        {RELEASE}(x0);"]
    decl, args_, free_ = hoist_span_operands(
        ["x0"] + (["n0"] if first == "geoarr" else [])
        + [m.replace("a2", f"in{k}[i]") for k, (_d, _c, m) in enumerate(tail, start=1)]
        + ([dval] if dval is not None else []), "        ")
    L += decl
    call = ", ".join(args_)
    if ret.startswith("cont:"):
        cb = ret.split(":", 1)[1]
        L += [f"        {cb} *r = {name}({call});"] + free_ + free_x0 + [
              "        if (!r) { outv.SetInvalid(i); continue; }",
              "        out[i] = %s;" % (PTR_RET[cb][1] % "r")]
    elif ret == "temporal":
        L += [f"        Temporal *r = (Temporal *) {name}({call});"] + free_ + free_x0 + [
              "        if (!r) { outv.SetInvalid(i); continue; }",
              "        out[i] = TemporalToBlob(result, r);"]
    elif ret == "text":
        # a writer keeping its size (#fold_string_sizes leaves a hex writer's, asHexWKB(geometry,
        # text)) is handed a slot it fills and no one reads, as raster_band_pixel_type is
        ps_ = f.get("params") or []
        sized = (ps_ and "const" not in ps_[-1]["canonical"]
                 and norm(ps_[-1]["canonical"]) == "size_t *")
        call_ = call + (", UnreadSize()" if sized else "")
        L += [f"        char *r = {name}({call_});"] + free_ + free_x0 + [
              "        if (!r) { outv.SetInvalid(i); continue; }",
              "        out[i] = StringVector::AddString(result, r);",
              f"        {RELEASE}(r);"]
    elif ret == "scalar":
        guard = no_answer_test(f)
        L += [f"        {sct} r = {name}({call});"] + free_ + free_x0
        if guard:
            L.append(f"        if ({guard}) {{ outv.SetInvalid(i); continue; }}")
        L.append(f"        out[i] = {sexpr};")
    elif ret == "geo:out":
        # the geometry handed back through the last parameter, NULL where the call finds none
        L += ["        GSERIALIZED *r = NULL;",
              f"        bool found = {name}({call}, &r);"] + free_ + free_x0 + [
              "        if (!found || !r) { outv.SetInvalid(i); continue; }",
              "        out[i] = GSerializedToGeometry(r, state, result);",
              f"        {RELEASE}(r);"]
    else:
        L += [f"        GSERIALIZED *r = {name}({call});"] + free_ + free_x0 + [
              "        if (!r) { outv.SetInvalid(i); continue; }",
              "        out[i] = GSerializedToGeometry(r, state, result);",
              f"        {RELEASE}(r);"]
    L += ["    }",
          "    if (rows == 1) result.SetVectorType(VectorType::CONSTANT_VECTOR);",
          "}", ""]
    return "\n".join(L)

def shape_geo_pair_out(f):
    """(DuckDB return, C local) for a retired group's (const GSERIALIZED *, const GSERIALIZED *,
    <scalar> *result) -> bool function (bearing(geometry, geometry) over bearing_point_point), the
    by-value result the out-parameter hands back as #shape_binary folds one; None otherwise."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    ins, out = classify(f)
    if out is None or len(ins) != 2 or norm(out) not in OUTPARAM_LOCAL:
        return None
    if not all(base(p["canonical"]) == "GSERIALIZED" and norm(p["canonical"]).endswith("*")
               for p in ins):
        return None
    return (OUTPRIM[norm(out)], OUTPARAM_LOCAL[norm(out)])

def emit_geo_pair_out(f, local):
    """Two geometries, each read as #emit_geo_temporal reads one; with no temporal operand to
    take an SRID from, each is read in the SRID its type states, one stating none in the SRID the
    other's states, and both in SRID 0, the planar plane DuckDB's GEOMETRY stands for, when
    neither states one (GeometryCrsSrid)."""
    name = f["name"]; ctype, ecpp = local
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    const int32_t crs0 = GeometryCrsSrid(args.data[0].GetType());\n"
f"    const int32_t crs1 = GeometryCrsSrid(args.data[1].GetType());\n"
f"    const int32_t crs_any = crs0 ? crs0 : crs1;\n"
f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, {ecpp}>(args.data[0], args.data[1], result, args.size(),\n"
f"        [&](string_t in1, string_t in2, ValidityMask &mask, idx_t idx) -> {ecpp} {{\n"
f"            GSERIALIZED *g1 = GeometryToGSerialized(in1, crs0 ? crs0 : crs_any);\n"
f"            GSERIALIZED *g2 = GeometryToGSerialized(in2, crs1 ? crs1 : crs_any);\n"
f"            {ctype} v;\n"
f"            bool ok = {name}(g1, g2, &v);\n"
f"            {RELEASE}(g1); {RELEASE}(g2);\n"
f"            if (!ok) {{ mask.SetInvalid(idx); return {ecpp}(); }}\n"
f"            return ({ecpp}) v;\n"
f"        }});\n}}\n")

def pairs_spheroid(f):
    """Whether a *Pairs record of #shape_tgeoarr takes the boolean stating the spheroid: the longer
    call #keep_declared_tail keeps does, the one #project_bound_tail shortened does not."""
    return any(p["name"] == "spheroid" for p in f["params"])

def emit_pairs_scalar(f, has_dist, has_periods):
    """DuckDB scalar over two LIST(temporal-blob) args (+ optional double dist) -> a
    LIST(STRUCT(i INTEGER, j INTEGER[, periods TSTZSPANSET])) (the NxN *Pairs SRFs). The MEOS kernel
    returns a flattened [i0,j0,i1,j1,...] int array of `count` index pairs (+ for the t-variants a
    parallel SpanSet** of `count` tstzspansets); each row is reshaped into a DuckDB LIST(STRUCT) that
    UNNEST expands to rows. Mirrors emit_array's Reserve/SetListSize LIST-build over a STRUCT child.
    An index is the kernel's plus the `offset` the catalog states on its column, read from the
    signatures' `columns` as #sig_call_rows reads its own: the position of the element in its list.
    A NULL distance answers NULL, as a NULL list does. The call stating whether the distance is
    measured on the spheroid takes that boolean after the distance (#keep_declared_tail)."""
    name = f["name"]
    offsets = {tuple(c.get("offset", 0) for c in s["columns"] if c["name"] in ("i", "j"))
               for s in f["sqlSignatures"]}
    if len(offsets) != 1 or len(min(offsets)) != 2:
        sys.exit("%s: its signatures state no one offset of i and j: %s" % (name, sorted(offsets)))
    off_i, off_j = (" + %d" % o if o else "" for o in min(offsets))
    dist_flat = ("    args.data[2].Flatten(row_count);\n"
                 "    auto dd = FlatVector::GetData<double>(args.data[2]);\n"
                 "    auto &dv = FlatVector::Validity(args.data[2]);\n") if has_dist else ""
    dist_null = " || !dv.RowIsValid(r)" if has_dist else ""
    dist_arg  = "dd[r], " if has_dist else ""
    if pairs_spheroid(f):
        dist_flat += ("    args.data[3].Flatten(row_count);\n"
                      "    auto sd = FlatVector::GetData<bool>(args.data[3]);\n"
                      "    auto &sv0 = FlatVector::Validity(args.data[3]);\n")
        dist_null += " || !sv0.RowIsValid(r)"
        dist_arg += "sd[r], "
    per_decl  = "        SpanSet **periods = nullptr;\n" if has_periods else ""
    per_arg   = ", &periods" if has_periods else ""
    per_field = "            auto &pv = *sf[2];\n" if has_periods else ""
    per_fill  = ("                FlatVector::GetData<string_t>(pv)[off + k] = SpanSetToBlob(pv, periods[k]);\n"
                 if has_periods else "")
    # Each periods[k] SpanSet* is consumed+freed by SpanSetToBlob above; free only the outer array.
    per_free  = f"        if (periods) {RELEASE}(periods);\n" if has_periods else ""
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    idx_t row_count = args.size();\n"
f"    auto &lv1 = args.data[0]; auto &lv2 = args.data[1];\n"
f"    lv1.Flatten(row_count); lv2.Flatten(row_count);\n"
f"    auto le1 = FlatVector::GetData<list_entry_t>(lv1);\n"
f"    auto le2 = FlatVector::GetData<list_entry_t>(lv2);\n"
f"    auto &v1 = FlatVector::Validity(lv1);\n"
f"    auto &v2 = FlatVector::Validity(lv2);\n"
f"    auto &child1 = ListVector::GetEntry(lv1); child1.Flatten(ListVector::GetListSize(lv1));\n"
f"    auto &child2 = ListVector::GetEntry(lv2); child2.Flatten(ListVector::GetListSize(lv2));\n"
f"{dist_flat}"
f"    auto list_entries = FlatVector::GetData<list_entry_t>(result);\n"
f"    auto &result_validity = FlatVector::Validity(result);\n"
f"    idx_t off = 0;\n"
f"    for (idx_t r = 0; r < row_count; r++) {{\n"
f"        if (!v1.RowIsValid(r) || !v2.RowIsValid(r){dist_null}) {{\n"
f"            result_validity.SetInvalid(r); list_entries[r] = list_entry_t{{off, 0}}; continue;\n"
f"        }}\n"
f"        int n1, n2;\n"
f"        RefuseNullElement(child2, le2[r]);\n"
f"        const Temporal **a1 = ListToTemporalArr(child1, le1[r], &n1);\n"
f"        const Temporal **a2 = ListToTemporalArr(child2, le2[r], &n2);\n"
f"        int cnt = 0;\n"
f"{per_decl}"
f"        int *res = {name}(a1, n1, a2, n2, {dist_arg}&cnt{per_arg});\n"
f"        FreeTemporalArr(a1, n1); FreeTemporalArr(a2, n2);\n"
f"        int n = (res && cnt > 0) ? cnt : 0;\n"
f"        ListVector::Reserve(result, off + n);\n"
f"        ListVector::SetListSize(result, off + n);\n"
f"        list_entries[r] = list_entry_t{{off, (uint64_t) n}};\n"
f"        if (n > 0) {{\n"
f"            auto &sv = ListVector::GetEntry(result);\n"
f"            auto &sf = StructVector::GetEntries(sv);\n"
f"            auto id = FlatVector::GetData<int32_t>(*sf[0]);\n"
f"            auto jd = FlatVector::GetData<int32_t>(*sf[1]);\n"
f"{per_field}"
f"            for (int k = 0; k < n; k++) {{\n"
f"                id[off + k] = res[2 * k]{off_i};\n"
f"                jd[off + k] = res[2 * k + 1]{off_j};\n"
f"{per_fill}"
f"            }}\n"
f"            off += n;\n"
f"        }}\n"
f"        if (res) {RELEASE}(res);\n"
f"{per_free}"
f"        result_validity.SetValid(r);\n"
f"    }}\n"
f"    if (row_count == 1) result.SetVectorType(VectorType::CONSTANT_VECTOR);\n"
f"}}\n")

def _acc_sqlname(acc):
    """The canonical SQL type name inside an accessor string, e.g. SetTypes::intset() -> intset,
    TemporalTypes::tbool() -> tbool (the meos_catalog.c lowercase name the sqlSignatures key on)."""
    if acc == "MobilityDuckGeometryType()":
        return "geometry"
    m = re.search(r'::(\w+)\(\)', acc)
    return m.group(1) if m else acc

def _sig_ret_for(f, sqlname, tail=()):
    """The catalog sqlSignature return for the overload whose args are `sqlname` followed by `tail`,
    else None. `tail` names the fixed scalar SQL types trailing the container argument: empty for a
    plain array accessor (`spans(tgeompoint)`), ("integer",) for the split-into-N accessors
    (`splitNStboxes(tgeompoint, integer)`)."""
    want = [sqlname, *tail]
    for s in (f.get("sqlSignatures") or []):
        if s.get("args") == want:
            return s.get("ret")
    return None

def sig_declared_ret(f, acc, arity):
    """The DuckDB return accessor the catalog declares for the overload taking `acc` first at
    `arity` arguments, else None. `ret_temporal_type` answers the OPERAND'S OWN TYPE for a
    Temporal->Temporal function, which holds only where the family is CLOSED under the
    operation; where MobilityDB says the answer leaves the family the catalog is the SoT --
    centroid(tgeometry) is tgeompoint, cellToBoundary(th3index) is tgeography,
    minDistSimplify(tgeography,float) is tgeometry, tDistance(tint,tint) is tint. Only an
    UNAMBIGUOUS match counts (one signature on that operand at that arity), so a shape the
    catalog describes with several overloads keeps the heuristic. A signature answers for a
    shorter arity whose omitted trailing arguments all carry a default, read from argDefaults as
    #trailing_arg_default reads them: the shorter form is the same SQL function,
    tprecision(tint, interval) a tfloat as tprecision(tint, interval, timestamptz) is."""
    def _callable_at(s):
        args = s.get("args") or []
        defs = s.get("argDefaults") or [None] * len(args)
        return len(args) == arity or (len(args) > arity and all(d is not None for d in defs[arity:]))
    on = [s for s in (f.get("sqlSignatures") or [])
          if (s.get("args") or [None])[0] == _acc_sqlname(acc) and _callable_at(s)]
    if len(on) == 1 and on[0].get("ret") in SIG_TEMPORAL_ACC:
        return SIG_TEMPORAL_ACC[on[0]["ret"]]
    return None

def array_tail_sql(f, n):
    """The SQL types of the `n` scalar arguments after an array-return's container, as the
    signatures returning an array declare them, read from the same signatures and with the same
    filter as #array_declared_accs; () without any, None when no array signature takes `n` of
    them or the signatures disagree."""
    if not n:
        return ()
    tails = {tuple(s["args"][1:]) for s in f.get("sqlSignatures") or []
             if len(s.get("args") or []) == 1 + n and (s.get("ret") or "").endswith("[]")}
    return tails.pop() if len(tails) == 1 else None

def box_query_tail(f, ins):
    """The query box after an array-return's container, as `(C box type, {container accessor:
    (box SQL type, box accessor)})`, each container paired with the box its own array-returning
    signature declares (mergeQuerySpans(intset, intspan), mergeQuerySpans(floatset, floatspan));
    None when the one argument after the container is not a box read through its pointer."""
    if len(ins) != 2:
        return None
    p = ins[1]
    b = base(p["canonical"])
    if b not in ("Span", "STBox", "TBox") or norm(p["canonical"]).count("*") != 1:
        return None
    geo = base(ins[0]["canonical"]) == "GSERIALIZED"
    m = {**SET_TYPES, **SPAN_TYPES, **SPANSET_TYPES, **SIG_TEMPORAL_ACC}
    pairs = {}
    for s in f.get("sqlSignatures") or []:
        a = s.get("args") or []
        if len(a) != 2 or not (s.get("ret") or "").endswith("[]"):
            continue
        tacc = CONT_SQL_ACC[b].get(a[1])
        # DuckDB's one GEOMETRY type stands for the geometry and geography signatures alike, as
        # #shape_array reads a geometry container
        cacc = ("MobilityDuckGeometryType()" if geo and a[0] in ("geometry", "geography")
                else m.get(a[0]))
        if tacc and cacc:
            pairs.setdefault(cacc, (a[1], tacc))
    return (b, pairs) if pairs else None

def array_tail_params(f):
    """The scalar parameters after an array-return's container, its count parameter left out,
    split as #shape_array splits them (`ins[1:]`)."""
    lf = ((f.get("shape") or {}).get("arrayReturn") or {}).get("lengthFrom") or {}
    return [p for p in f["params"] if p.get("name") != lf.get("name")][1:]

def array_declared_accs(f, tail=()):
    """The registered DuckDB accessors this array-return is CREATE FUNCTION'd for, from the catalog
    sqlSignatures whose SQL return is an array (`<base>[]`). Extended/unregistered arg types map to
    no accessor and drop out. This is the SoT for a generic (scope='all') array-return's type set,
    excluding types whose canonical return is NOT an array (e.g. set_spans over textset: no sig).
    `tail` matches the fixed scalar arguments after the container, as in _sig_ret_for."""
    m = {**SET_TYPES, **SPAN_TYPES, **SPANSET_TYPES, **SIG_TEMPORAL_ACC,
         **CONT_SQL_ACC["TBox"], **CONT_SQL_ACC["STBox"]}
    out = []
    want_len = 1 + len(tail)
    for s in (f.get("sqlSignatures") or []):
        args = s.get("args", [])
        if len(args) != want_len or list(args[1:]) != list(tail):
            continue
        if not (s.get("ret") or "").endswith("[]"):
            continue
        a = m.get(args[0])
        if a and a not in out:
            out.append(a)
    return out

# The DuckDB LIST child LOGICAL type, keyed on the canonical SQL array element (the sig ret base).
# Struct-blob elements use the NAMED span/box type (BLOB-backed, but typed so results display /
# typeof / cast like the hand surface), not a raw BLOB. Physical marshalling stays keyed on the C
# element (ARRAY_ELEM); this only fixes the LOGICAL element type per the catalog sqlSignatures.
SQL_BASE_TO_DUCK = {
    "integer": "LogicalType::INTEGER", "bigint": "LogicalType::BIGINT", "float": "LogicalType::DOUBLE",
    "boolean": "LogicalType::BOOLEAN", "text": "LogicalType::VARCHAR", "date": "LogicalType::DATE",
    "timestamptz": "LogicalType::TIMESTAMP_TZ", "interval": "LogicalType::INTERVAL",
    **SPAN_TYPES, "tbox": "TboxType::tbox()", "stbox": "StboxType::stbox()",
    "tpcbox": "TpcboxType::tpcbox()", "nsegment": "NpointTypes::nsegment()",
}

# The DuckDB type of each SQL type a cast of the catalog names: those of #SQL_BASE_TO_DUCK, the
# temporal, set and span set types, the base values of #BASE_LOGICAL under their SQL names, and
# the geometry. A SQL type DuckDB carries in no type of its own (geography, box2d, box3d,
# PostgreSQL's ranges) is absent, and so are the casts naming it.
CAST_TYPE = {
    **SQL_BASE_TO_DUCK, **TO_TYPE, **SET_SQL_TO_ACC, **SPANSET_TYPES,
    **{{"int": "integer", "tstz": "timestamptz"}.get(b, b): acc for b, acc in BASE_LOGICAL.items()},
    "geometry": "MobilityDuckGeometryType()",
}

def catalog_casts():
    """[(source accessor, target accessor, SQL function, source, target)] of the casts DuckDB
    registers: first the cast from text to each type, through the type's input function
    (#TEXT_READER), then every cast of the catalog's sqlCasts that runs a MEOS function, in its
    order. A cast taking the type modifier, which a DuckDB column does not carry, and a cast over a
    type #CAST_TYPE does not name are left out, and of two casts DuckDB would hold as one pair the
    first is kept. DuckDB types a quoted literal as text, where PostgreSQL leaves it unknown and
    reads it with the type's input function, so the input function takes the pair from text, over
    a cast MobilityDB declares from text through another function (set(text), a set of the one
    value, which the function form keeps)."""
    out, seen = [], set()
    for typ in sorted(TEXT_READER):
        s, t = CAST_TYPE["text"], CAST_TYPE.get(typ)
        if not t or (s, t) in seen:
            continue
        seen.add((s, t))
        out.append((s, t, TEXT_READER[typ], "text", typ))
    for c in CATALOG.get("sqlCasts") or []:
        if "function" not in c or c.get("typmod"):
            continue
        s, t = CAST_TYPE.get(c["source"]), CAST_TYPE.get(c["target"])
        if not s or not t or (s, t) in seen:
            continue
        seen.add((s, t))
        out.append((s, t, c["sqlFunction"]["name"], c["source"], c["target"]))
    return out

def catalog_casts_text():
    """RegisterGeneratedCasts: each cast of #catalog_casts through #RegisterCatalogCast, which
    runs the scalar function the generated surface registers under the cast's SQL function"""
    lines = "".join('    RegisterCatalogCast(loader, %s, %s, "%s");  // %s -> %s\n' % c
                    for c in catalog_casts())
    return ("void RegisterGeneratedOutputCasts(ExtensionLoader &loader);\n\n"
            "void RegisterGeneratedCasts(ExtensionLoader &loader) {\n"
            "    RegisterGeneratedOutputCasts(loader);\n" + lines + "}\n")

def catalog_output_casts():
    """[(source accessor, source SQL type, C function, C++ argument type, its read, whether the
    read allocates, bound arguments)] of the casts to text: each SQL type casts to text through
    its output function (a signature's typeSupport `output`), as PostgreSQL's cast to text runs
    the type's output function, with the arguments its signature binds (`maxdd` to
    OUT_DEFAULT_DECIMAL_DIGITS). A type #CAST_TYPE does not name, and an output function reading
    an argument its signature does not bind or a value no marshaller reads, are left out."""
    out = []
    for sqlt, name, p0, rest, bound in OUTPUT_OF:
        b, n = base(p0["canonical"]), norm(p0["canonical"])
        if n.count("*") == 1 and b in PTR_IN:
            cpp, read, owned = "string_t", PTR_IN[b][1] % "in", True
        elif "*" not in n and b in SCALAR_ARG:
            cpp, read, owned = SCALAR_ARG[b][1], "in", False
        else:
            continue
        acc = CAST_TYPE.get(sqlt)
        if not acc or any(r not in bound for r in rest):
            continue
        vals = tuple(str(MACRO_VALUES.get(bound[r], bound[r])) for r in rest)
        out.append((acc, sqlt, name, cpp, read, owned, vals))
    return out

def output_cast_executor(name, cpp, read, owned, vals):
    """The name and body of the executor of a cast to text through the output function `name`,
    called with the arguments its signature binds, as #emit_defaulted_unary_temporal_scalar
    calls a string writer with its default, a NULL string being SQL NULL"""
    ex = "Gen_cast_out_%s%s" % (name, "".join("_" + re.sub(r"\W", "_", v) for v in vals))
    call = ", ".join(("v",) + vals)
    body = (f"static void {ex}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::ExecuteWithNulls<{cpp}, string_t>(args.data[0], result, args.size(),\n"
            f"        [&]({cpp} in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            f"            auto v = {read};\n"
            f"            SizedString r = ::{name}({call});\n"
            + (f"            {release_of(read)}(v);\n" if owned else "")
            + "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
            "            return TakeCString(result, r);\n"
            "        });\n}\n")
    return ex, body

def output_casts_unit():
    """(the bodies, the registering function) of the casts to text of #catalog_output_casts: an
    executor per output function and bound arguments, and RegisterGeneratedOutputCasts, which
    registers it for each type through #RegisterScalarCast"""
    bodies, regs = {}, []
    for acc, sqlt, name, cpp, read, owned, vals in catalog_output_casts():
        ex, body = output_cast_executor(name, cpp, read, owned, vals)
        bodies.setdefault(ex, body)
        # The executor reads the session's time zone as a registered scalar does
        regs.append("    RegisterScalarCast(loader, %s, LogicalType::VARCHAR, "
                    "FollowingSessionTimezone(%s));  // %s -> text\n" % (acc, ex, sqlt))
    hio_bodies, hio_regs = host_text_casts()
    for ex, body in hio_bodies.items():
        bodies.setdefault(ex, body)
    bin_bodies, bin_regs = binary_casts()
    for ex, body in bin_bodies.items():
        bodies.setdefault(ex, body)
    return ("".join(bodies.values()),
            "void RegisterGeneratedOutputCasts(ExtensionLoader &loader) {\n" + "".join(regs)
            + "".join(hio_regs) + "".join(bin_regs) + "}\n")

# The C++ value of a DuckDB integer storage a binary cast reads or writes
BINARY_CAST_CPP = {"UBIGINT": "uint64_t", "BIGINT": "int64_t"}

def binary_casts():
    """({executor: body}, [registration]) of the casts the catalog's sqlCasts declare without a
    function (`binary`), each reading the bits of its source as its target, as PostgreSQL's CREATE
    CAST ... WITHOUT FUNCTION does: those MobilityDB declares from a cell to bigint, the 64 bits of
    the cell, stored as a UBIGINT (#own_types), read signed. The cast is explicit, as every cast of
    #catalog_casts is. A binary cast between storages this binding does not hold as one integer
    of 64 bits stops the generation, since reading its bits needs a rule no catalog field states."""
    storage = {t: p for t, _, p in own_types(CATALOG)}
    storage["bigint"] = "BIGINT"
    bodies, regs = {}, []
    for c in CATALOG.get("sqlCasts") or []:
        if not c.get("binary"):
            continue
        s, t = c["source"], c["target"]
        cs, ct = BINARY_CAST_CPP.get(storage.get(s)), BINARY_CAST_CPP.get(storage.get(t))
        if not cs or not ct:
            raise SystemExit("binary cast %s -> %s: storages %s, %s are not 64-bit integers"
                             % (s, t, storage.get(s), storage.get(t)))
        ex = "Gen_cast_binary_%s_%s" % (s, t)
        bodies[ex] = (f"static void {ex}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                      f"    EnsureMeosThreadInitialized();\n"
                      f"    UnaryExecutor::Execute<{cs}, {ct}>(args.data[0], result, args.size(),\n"
                      f"        []({cs} v) -> {ct} {{ return static_cast<{ct}>(v); }});\n}}\n")
        regs.append("    RegisterScalarCast(loader, %s, %s, %s);  // %s -> %s\n"
                    % (CAST_TYPE[s], CAST_TYPE[t], ex, s, t))
    return bodies, regs

def host_text_io():
    """[(accessor, SQL type, C type, reader, writer, reader arguments, writer arguments)] of each
    type the binding registers as its own (#own_types) whose input or output function the
    catalog does not state (no signature of typeSupport `input` or `output`): a type MobilityDB
    takes from its host (h3index of h3-pg, jsonb and jsonpath of PostgreSQL, pcpoint and pcpatch
    of pgPointcloud, raster of PostGIS raster). The catalog's typeEncodings names the text reader
    and writer of its C type (`in`, `out`) and the value each further argument takes (`in_aux`,
    `out_aux`), as #_struct_text_io and #_io_args of MEOS.NET's tools/codegen.py read them; a
    reader or writer with an argument no default answers is left out, as they leave it. A type
    whose input function has no signature over text (#TEXT_READER), pose and raquet, reads a text
    through its input function itself, as PostgreSQL reads a literal of the type."""
    has_in = {t for ts in INPUT_OF.values() for t in ts}
    input_fn = {t: fn for fn, ts in INPUT_OF.items() for t in ts}
    has_out = {s for s, *_ in OUTPUT_OF}
    encodings = CATALOG.get("typeEncodings") or {}
    fns = {f["name"]: f for f in CATALOG["functions"]}

    def args(fn, aux):
        """The arguments after the first the catalog's defaults give `fn`, the size it states
        of its string left to SizedCall, or None when one has no default"""
        names = [p["name"] for p in (fns.get(fn) or {}).get("params") or []
                 if " ".join(p["cType"].split()) != "size_t *"][1:]
        dflt = {a["name"]: a.get("default") for a in aux or []}
        if not fns.get(fn) or any(dflt.get(n) is None for n in names):
            return None
        return tuple(str(MACRO_VALUES.get(dflt[n], dflt[n])) for n in names)

    out = []
    for t, cls, _ in own_types(CATALOG):
        if t in has_in and t in has_out and t in TEXT_READER:
            continue
        c = CATALOG["sqlTypes"][t]["cType"]
        enc = encodings.get(c) or {}
        if t not in has_in:
            reader = enc.get("in")
            rargs = args(reader, enc.get("in_aux")) if reader else None
        elif t not in TEXT_READER:
            reader = input_fn[t]
            rargs = args(reader, [])
        else:
            reader, rargs = None, None
        wargs = args(enc["out"], enc.get("out_aux")) if t not in has_out and enc.get("out") else None
        out.append(("%s::%s()" % (cls, t), t, c, reader if rargs is not None else None,
                    enc.get("out") if wargs is not None else None, rargs, wargs))
    return out

def host_text_casts():
    """({executor: body}, [registration]) of the casts of #host_text_io between text and each
    type: the cast from text runs the reader, the cast to text the writer, each called with the
    arguments typeEncodings states, as #output_cast_executor calls an output function. A writer
    stating the size of its string is called through SizedCall, which reads it."""
    bodies, regs = {}, []
    for acc, t, c, reader, writer, rargs, wargs in host_text_io():
        if reader:
            ex = "Gen_cast_in_%s" % reader
            call = ", ".join(("in.GetString().c_str()",) + rargs)
            if c in CELL_TYPEDEF:
                body = (f"static void {ex}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                        f"    EnsureMeosThreadInitialized();\n"
                        f"    UnaryExecutor::Execute<string_t, uint64_t>(args.data[0], result, args.size(),\n"
                        f"        [&](string_t in) -> uint64_t {{\n"
                        f"            return ::{reader}({call});\n"
                        f"        }});\n}}\n")
            else:
                body = (f"static void {ex}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                        f"    EnsureMeosThreadInitialized();\n"
                        f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                        f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                        f"            {c} *r = ::{reader}({call});\n"
                        f"            return {HOST[c][1]}ToBlobN(result, r, mask, idx);\n"
                        f"        }});\n}}\n")
            bodies[ex] = body
            regs.append("    RegisterScalarCast(loader, LogicalType::VARCHAR, %s, %s);  // text -> %s\n"
                        % (acc, ex, t))
        if writer:
            if c in CELL_TYPEDEF:
                cpp, read, owned = "uint64_t", "in", False
            else:
                cpp, read, owned = "string_t", PTR_IN[c][1] % "in", True
            ex = "Gen_cast_out_%s%s" % (writer, "".join("_" + re.sub(r"\W", "_", v) for v in wargs))
            call = ", ".join(("v",) + wargs)
            sized = " ".join((C_PARAMS.get(writer) or [""])[-1].split()) == "size_t *"
            body = (f"static void {ex}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                    f"    EnsureMeosThreadInitialized();\n"
                    f"    UnaryExecutor::ExecuteWithNulls<{cpp}, string_t>(args.data[0], result, args.size(),\n"
                    f"        [&]({cpp} in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                    f"            auto v = {read};\n"
                    + (f"            SizedString r = SizedCall(::{writer}, {call});\n" if sized else
                       f"            SizedString r = ::{writer}({call});\n")
                    + (f"            {release_of(read)}(v);\n" if owned else "")
                    + "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
                    "            return TakeCString(result, r);\n"
                    "        });\n}\n")
            bodies[ex] = body
            regs.append("    RegisterScalarCast(loader, %s, LogicalType::VARCHAR, "
                        "FollowingSessionTimezone(%s));  // %s -> text\n" % (acc, ex, t))
    return bodies, regs

def array_ret_duck(f, acc, tail=()):
    """The DuckDB LIST return type for this array-return on input accessor `acc`, from the catalog
    sqlSignature (e.g. spans(intset)->intspan[] -> LIST(SpanTypes::intspan())). None if not an
    array sig or the element type is not mapped (deferred). `tail` selects the overload with the
    fixed scalar arguments trailing the container, as in _sig_ret_for."""
    # Tcell<T> cell-id array: LIST of the cell alias (getValues(tquadbin)->LIST(quadbin)); the
    # canonical <cell>set SQL return maps to a DuckDB LIST here (see the cell branch in shape_array).
    # GATE on the ELEMENT being a cell uint64 — a cell temporal's timestamps()/other array accessors
    # keep their own element type (e.g. LIST(TIMESTAMP_TZ)), so acc-in-CELL_BASEVAL alone is not enough.
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    ec = norm((ar.get("element") or {}).get("canonical") or (ar.get("element") or {}).get("c") or "")
    if ec in CELL_UINT and acc in CELL_BASEVAL:
        return "LogicalType::LIST(%s)" % CELL_BASEVAL[acc]
    r = _sig_ret_for(f, _acc_sqlname(acc), tail) or ""
    if not r.endswith("[]"):
        return None
    # the base value of another family is its registered type (cbuffer[] -> LIST(cbuffer))
    d = SQL_BASE_TO_DUCK.get(r[:-2]) or SIG_TEMPORAL_ACC.get(r[:-2]) or BASE_LOGICAL.get(r[:-2])
    return "LogicalType::LIST(%s)" % d if d else None

def shape_array(f):
    """Flat array-return -> DuckDB LIST(<elem>). Like shape_path, the trailing int* count arg
    makes supported() reject it (arg:int *), so gate on user-facing eligibility + a marshallable
    container input, not the standard arg gate. Returns ('array', elem_canon, in_base, accs, tail)
    or None, where `tail` is the fixed scalar SQL args after the container — () for a plain
    accessor, ("integer",) for the split-into-N family. Geo/extended element types
    (GSERIALIZED*/Cbuffer*/...) are not in ARRAY_ELEM -> deferred, as are the array-returns whose
    extra arguments are not a single by-value int (*Pairs, table-fn shapes).

    CANONICAL GATE (the catalog sqlSignatures are the SoT): a LIST overload is emitted for an input
    type ONLY where MobilityDB's SQL surface returns a SQL array (`<base>[]`) for it. Several MEOS
    accessors carry @sqlfn=getValues but their canonical SQL return is a spanset/set, not an array
    (getValues(tint)->intspanset via Tnumber_valuespans; getValues(ttext)->textset), so no LIST
    overload is emitted for them."""
    name = f["name"]
    if name.startswith("meos_internal") or (f.get("group") or "").startswith("meos_internal"):
        return None
    sqlfn = f.get("sqlfn")
    if not sqlfn or type_support_name(sqlfn):
        return None
    if name.endswith("_p"):
        return None                       # internal pointer-preserving twin (temporal_sequences_p)
    ar = (f.get("shape") or {}).get("arrayReturn")
    if not ar:
        return None
    # The boxes of a spatial temporal value in a retired group are #shape_box_scalars's, which
    # registers every form the SQL defaults allow (timeBoxes(tgeompoint, interval, timestamptz,
    # boolean) among them); taking them here too registers the full form and the projected
    # shorter ones (#project_signature_forms) a second time
    if shape_box_scalars(f):
        return None
    # NB: no STRUCTS-fields exclusion here — the MEOS value-type structs Span/STBox/TBox ARE handled
    # (as opaque BLOB elements, in ARRAY_ELEM); the LIST(STRUCT) path structs (Match/warp) are routed
    # out below because their element is not in ARRAY_ELEM (shape_path handles those separately).
    lf = ar.get("lengthFrom") or {}
    if lf.get("kind") != "param" or not lf.get("name"):
        return None
    ec = norm((ar.get("element") or {}).get("canonical") or (ar.get("element") or {}).get("c") or "")
    if ec not in ARRAY_ELEM:
        return None
    ins = [p for p in f["params"] if p.get("name") != lf["name"]]
    # The container, plus the fixed by-value scalars that follow it. One trailing `int` is the
    # split-into-N family (splitNStboxes/splitNSpans/splitNTboxes and their splitEachN twins):
    # the same array-return over the same container, parameterised by how many boxes to produce
    # or how many elements to merge per box. Anything else after the container is a different
    # shape and stays out (the *Pairs / table-fn forms).
    if not ins:
        return None
    # The scalars after the container are read as the multi-argument shapes read theirs
    # (scalar_arg_for), and named by the SQL types the array-returning signatures declare for
    # them: one integer for the split-into-N family, a size, an origin and a border flag for the
    # bins of a span (bins(intspan, integer, integer, boolean) -> intspan[]).
    tailp = ins[1:]
    # A query box after the container, its type following the container's in each signature: the
    # boxes of a value merged for the extents a query box states (mergeQuerySpans, mergeQueryTboxes,
    # mergeQueryStboxes), registered once per (container, box) pair its signatures declare
    bq = box_query_tail(f, ins)
    if bq is not None:
        ib = base(ins[0]["canonical"])
        if (ib not in ARRAY_IN or not norm(ins[0]["canonical"]).endswith("*")
                or (ib == "GSERIALIZED" and not retired(f))):
            return None
        return ("array", ec, ib, list(bq[1]), ("box",) + bq)
    targs = [scalar_arg_for(f, p) for p in tailp]
    if any(t is None for t in targs):
        return None
    tail = array_tail_sql(f, len(tailp))
    if tail is None or any(SQL_BASE_TO_DUCK.get(s) != t[0] for s, t in zip(tail, targs)):
        return None
    ib = base(ins[0]["canonical"])
    # A cell id first, by value: the array a static cell function answers over the cell types its
    # signatures declare with an array return (quadbinCellToTile(quadbin) -> integer[])
    if ib in CELL_UINT and "*" not in norm(ins[0]["canonical"]) and not tail:
        accs = [CELL_SQL[s["args"][0]] for s in f.get("sqlSignatures") or []
                if len(s.get("args") or []) == 1 and s["args"][0] in CELL_SQL
                and (s.get("ret") or "").endswith("[]")]
        return ("array", ec, "cell", accs, tail) if accs else None
    # A geometry first, in a retired group: DuckDB's one GEOMETRY type stands for the geometry and
    # geography signatures alike, read with SRID 0 as #emit_nary_scalars reads one
    # (stboxes(geometry), splitNStboxes(geometry, integer))
    if ib == "GSERIALIZED" and retired(f) and norm(ins[0]["canonical"]).endswith("*"):
        want = [*tail]
        if any((s.get("args") or [None])[0] in ("geometry", "geography")
               and list((s.get("args") or [])[1:]) == want for s in f.get("sqlSignatures") or []):
            return ("array", ec, ib, ["MobilityDuckGeometryType()"], tail)
        return None
    if ib not in ARRAY_IN or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    sc = (set_reg_scope(name) if ib == "Set" else spanset_reg_scope(name) if ib == "SpanSet"
          else span_reg_scope(name) if ib == "Span"
          else box_reg_scope(CONT_SQL_ACC[ib][ib.lower()])(name) if ib in ("STBox", "TBox")
          else reg_scope(name))
    if sc is None:
        return None
    scope, accs = sc
    # Tcell<T> cell-id array (tquadbin_values/th3index_values): the canonical MobilityDB SQL return
    # is a <cell>set, which MobilityDuck surfaces as LIST(<cell>) — matching the hand contract and the
    # getValues(set)->LIST(base) / getValues(tbool)->LIST(boolean) precedent. Element is uint64_t
    # (CELL_UINT); the <cell>set sig does not end in "[]", so it must bypass the array-sig filter.
    if ec in CELL_UINT and scope == "types" and len(accs) == 1 and accs[0] in CELL_BASEVAL:
        return ("array", ec, ib, accs, tail)
    # The catalog sqlSignatures are the SoT for the type set, for a family-scoped accessor as much
    # as for a generic one: each signature is the CREATE FUNCTION MobilityDB actually declares, so a
    # family whose MEOS accessor is named for a supertype (tgeo_stboxes, declared for tcbuffer and
    # tpose besides the 4 geo types) registers exactly the types it serves. The name-derived scope
    # above stays the family gate (None = not a core family) and still selects the cell branch; it
    # does not narrow the type set, which would drop the declared types its prefix does not name.
    accs = array_declared_accs(f, tail)
    if not accs:
        return None
    return ("array", ec, ib, accs, tail)

def emit_array(f, ec, ib, tail=()):
    """The Gen_<name> body: marshal the container in, call the MEOS accessor with a local count,
    and build a DuckDB LIST from the returned <elem>* array (per-element marshal from ARRAY_ELEM).
    Reserve grows the child capacity to the running total; GetEntry is re-fetched after Reserve.
    A non-empty `tail` adds the split-into-N argument: a second INTEGER vector read per row and
    passed through to the accessor, NULL in either argument yielding a NULL list."""
    name = f["name"]
    if ib == "cell":
        # a by-value cell id, read as the uint64 a cell type carries in DuckDB
        read_in = "        uint64_t in = FlatVector::GetData<uint64_t>(in_vec)[i];\n"
        free_in = ""
    else:
        cbase, blobto = ARRAY_IN[ib]
        decode = f"{blobto}(blob, 0)" if ib == "GSERIALIZED" else f"{blobto}(blob)"
        read_in = (f"        string_t blob = FlatVector::GetData<string_t>(in_vec)[i];\n"
                   f"        {cbase} *in = {decode};\n")
        free_in = f"        {release_of(decode)}(in);\n"
    _lt, ccpp, marsh = ARRAY_ELEM[ec]
    retc = spelt(f["returnType"]["canonical"])         # e.g. "TimestampTz *", "text **", "Span *"
    # One vector per scalar after the container, read per row through its #scalar_arg_for triple
    # and passed in the order the function declares it; a NULL in any of them answers a NULL list.
    # The first keeps the n_vec / n_arg names of the split-into-N count.
    # A query box (#box_query_tail) is read from its BLOB as every box argument is, and freed
    # after the call; otherwise the tail is the by-value scalars below
    box = tail[1] if tail and tail[0] == "box" else None
    targs = ([] if box else
             [scalar_arg_for(f, p) for p in array_tail_params(f)] if tail else [])
    nm = (["q"] if box else
          ["n" if k == 1 else f"n{k}" for k in range(1, len(targs) + 1)])
    n_vec = "".join(f"    auto &{v}_vec = args.data[{k}];\n"
                    f"    {v}_vec.Flatten(row_count);\n" for k, v in enumerate(nm, start=1))
    n_null = "".join(f" || {v}_vec.GetValue(i).IsNull()" for v in nm)
    if box:
        n_read = (f"        string_t q_blob = FlatVector::GetData<string_t>(q_vec)[i];\n"
                  f"        {box} *q_arg = {CONT_BLOBTO[box]}(q_blob);\n")
        call_args = "in, q_arg, &count"
        free_in += "        free(q_arg);\n"
    else:
        n_read = "".join(f"        {cpp} {v}_arg = FlatVector::GetData<{cpp}>({v}_vec)[i];\n"
                         for v, (_dt, cpp, _m) in zip(nm, targs))
        call_args = ", ".join(["in"] + [m.replace("a2", f"{v}_arg")
                                        for v, (_dt, _cpp, m) in zip(nm, targs)] + ["&count"])
    return (
f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
f"    EnsureMeosThreadInitialized();\n"
f"    auto &in_vec = args.data[0];\n"
f"    idx_t row_count = args.size();\n"
f"    in_vec.Flatten(row_count);\n"
f"{n_vec}"
f"    auto &result_validity = FlatVector::Validity(result);\n"
f"    auto list_entries = FlatVector::GetData<list_entry_t>(result);\n"
f"    idx_t off = 0;\n"
f"    for (idx_t i = 0; i < row_count; ++i) {{\n"
f"        if (in_vec.GetValue(i).IsNull(){n_null}) {{ result_validity.SetInvalid(i); continue; }}\n"
f"{read_in}"
f"{n_read}"
f"        int count = 0;\n"
f"        {retc} arr = {name}({call_args});\n"
f"{free_in}"
f"        int n = (arr && count > 0) ? count : 0;\n"
f"        ListVector::Reserve(result, off + n);\n"
f"        ListVector::SetListSize(result, off + n);\n"
f"        list_entries[i] = list_entry_t{{off, (uint64_t) n}};\n"
f"        if (n > 0) {{\n"
f"            auto &child_vector = ListVector::GetEntry(result);\n"
f"            child_vector.SetVectorType(VectorType::FLAT_VECTOR);\n"
f"            auto *cd = FlatVector::GetData<{ccpp}>(child_vector);\n"
f"            for (int j = 0; j < n; ++j) {{ {marsh} }}\n"
f"            off += n;\n"
f"        }}\n"
f"        if (arr) {RELEASE}(arr);\n"
f"        result_validity.SetValid(i);\n"
f"    }}\n"
f"}}\n")

# Temporal + box (STBox/TBox) -> bool: the spatiotemporal/numeric topological predicates
# (contains/overlaps/contained/adjacent/same/left/right/... between a temporal and a box).
# Mixed-arg shape (one Temporal blob + one box blob); temporal scope from reg_scope
# (tspatial->geo for STBox, tnumber->{tint,tfloat} for TBox).
BOX_MARSH = {"STBox":  ("BlobToStbox",  "StboxType::stbox()"),
             "TBox":   ("BlobToTbox",   "TboxType::tbox()"),
             "TPCBox": ("BlobToTpcbox", "TpcboxType::tpcbox()")}
def shape_temporal_box(f):
    """Temporal + box -> a scalar. The topological predicates answer bool and the
    nearest approach answers a distance; both marshal the box the same way, so the
    return the MEOS function declares is carried through the shape rather than
    fixed to one of them. A tri-state ever/always int is NOT one of these — it is
    a bool the comparison shapes own, so is_pred_int keeps it out."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) != 2: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if "*" in rn: return None
    if rb == "bool":
        ret = "bool"
    elif rb in SCALAR_RET_CPP and not is_pred_int(f):
        ret = rb
    else:
        return None
    # A function the catalog states can have no answer (`shape.noAnswer`), a distance with no
    # nearest approach, answers NULL on its #no_answer_test, as the PostgreSQL wrapper does.
    if no_answer_test(f):
        ret = "sentinel:" + ret
    b0 = base(ins[0]["canonical"]); n0 = norm(ins[0]["canonical"])
    b1 = base(ins[1]["canonical"]); n1 = norm(ins[1]["canonical"])
    if not (n0.endswith("*") and n1.endswith("*")): return None
    sc = reg_scope(f["name"])
    if sc is None or sc[0] != "types": return None
    if b0 == "Temporal" and b1 in BOX_MARSH: return (f"tb_r:{b1}:{ret}", sc[1])  # (Temporal, Box)
    if b1 == "Temporal" and b0 in BOX_MARSH: return (f"tb_l:{b0}:{ret}", sc[1])  # (Box, Temporal)
    return None

def box_ret3(f, ret_key):
    """(registration LogicalType, MEOS-call C type, executor RET) for a Temporal x box scalar —
    the third paired decision, for the same reason as scalar_ret4 and outprim_ret3.

    The C type stays on the CALL and on the sentinel test: the no-distance sentinel is the maximum
    of the type MEOS returns, so testing it against the declared type would compare against the
    wrong maximum. The conversion happens after the test."""
    ccpp = "bool" if ret_key == "bool" else SCALAR_RET_CPP[ret_key][0]
    dflt = "LogicalType::BOOLEAN" if ret_key == "bool" else SCALAR_RET_CPP[ret_key][1]
    sr = SQL_SCALAR_RET.get(f.get("sqlReturnType"))
    if sr and sr in NUMERIC_DUCK_CPP and ret_key not in UNSIGNED_C_RET and ret_key in NUMERIC_C_RET:
        return (sr, ccpp, NUMERIC_DUCK_CPP[sr])
    return (dflt, ccpp, ccpp)

def emit_temporal_box(f, kind, rev=False):
    """The body of a temporal and a box. `rev` reads them off the vectors in the commuted order a
    declared signature states (nearestApproachDistance(stbox, trgeometry) over
    nad_trgeometry_stbox(temp, box)) and keeps the kernel's own call order, emitted as
    `Gen_<fn>_rev` beside `Gen_<fn>` as #emit_container_scalar emits a commuted container pair."""
    name = f["name"]; parts = kind.split(":")
    side, box = parts[0], parts[1]
    sentinel = parts[2] == "sentinel"
    ret = parts[-1]
    blobto = BOX_MARSH[box][0]
    _dt, cpp, ecpp = box_ret3(f, ret)   # paired with the registration by construction
    call = f"{name}(t, bx)" if side == "tb_r" else f"{name}(bx, t)"
    read_tb = (side == "tb_r") != rev   # the temporal sits on the first vector
    marshal = (f"            Temporal *t = BlobToTemporal(a);\n            {box} *bx = {blobto}(b);\n"
               if read_tb else
               f"            {box} *bx = {blobto}(a);\n            Temporal *t = BlobToTemporal(b);\n")
    frees = "free(t); free(bx);" if read_tb else "free(bx); free(t);"
    sfx = "_rev" if rev else ""
    if not sentinel:
        body = (f"{marshal}            {cpp} r = {call};\n            {frees}\n"
                f"            return ({ecpp}) r;")
        return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, string_t, {ecpp}>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, string_t b) {{\n{body}\n        }});\n}}\n")
    # The test of #no_answer_test reads the type MEOS RETURNS; the conversion to the declared type
    # happens after it, never before it.
    body = (f"{marshal}            {cpp} r = {call};\n            {frees}\n"
            f"            if ({no_answer_test(f)}) {{ mask.SetInvalid(idx); return {ecpp}(); }}\n"
            f"            return ({ecpp}) r;")
    return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, {ecpp}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t a, string_t b, ValidityMask &mask, idx_t idx) -> {ecpp} {{\n{body}\n        }});\n}}\n")

# Temporal + span -> bool: topological predicates across the value (numspan) or time
# (tstzspan) dimension. numspan PAIRS to the tnumber's value type; tstzspan is fixed and
# applies to every temporal type. ALL_TEMPORAL_ACCS = the full temporal type set (core + all
# spatial subtypes via SPATIAL_ALLTYPES, so a new spatial family inherits the time-restriction
# surface atTime/minusTime/deleteTime over tstzspan/tstzset/tstzspanset).
# A family whose VALUE LAYOUT makes the generic walker wrong owns its own temporal surface and
# must NOT take the blanket: trgeometry appends its reference geometry to the varlena, so a
# generic `temporal_*` op would drop it — which is why MEOS publishes a `trgeometry_*` counterpart
# for each. Such a family stays in SPATIAL_ALLTYPES (it IS spatial, so the `tspatial_*` surface —
# SRID/transform/setSRID and the box operators — reaches it) but is excluded from the generic
# Temporal<T> blanket loop, where it would ALSO collide with its own counterpart: DuckDB refuses
# the extension at load with "Failed to add new function overloads to function <name>".
OWNS_TEMPORAL_SURFACE = {"TrgeometryTypes::trgeometry()"}
GENERIC_BLANKET_SPATIAL = [t for t in SPATIAL_ALLTYPES if t not in OWNS_TEMPORAL_SURFACE]

def shape_temporal_span(f):
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) != 2: return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb == "bool" and "*" not in rn:        retk = "bool"
    elif rb == "Temporal" and rn.endswith("*"): retk = "T"   # at/minus span -> same temporal type
    else: return None
    b0 = base(ins[0]["canonical"]); n0 = norm(ins[0]["canonical"])
    b1 = base(ins[1]["canonical"]); n1 = norm(ins[1]["canonical"])
    if not (n0.endswith("*") and n1.endswith("*")): return None
    # The container the other operand carries, in either order. A BOX is admissible only where
    # the function answers a temporal value, which is a restriction: `shape_temporal_box` owns
    # the pairings of a temporal value with a box that answer a SCALAR — the topological
    # predicates and the nearest approach. Claiming those here too emits their body TWICE, which
    # the compiler rejects as a redefinition; a registration set cannot show it, because two
    # identical registrations collapse in a set while two definitions do not.
    conts = RESTRICT_CONT_BLOB if retk == "T" else CONT_BLOB
    if b0 == "Temporal" and b1 in conts:   side, cont = "ts_r", b1
    elif b1 == "Temporal" and b0 in conts: side, cont = "ts_l", b0
    else: return None
    # WHICH overloads exist is the catalog's statement, so a function the catalog declares none
    # for is not claimed here. Reading the function NAME to decide instead answers a question a
    # name cannot: it admitted whatever spelling it matched whether or not the extension declares
    # an overload, and turned away every restriction spelled otherwise — which is why a second
    # shape existed to catch them, and why the two had to agree on which claimed what.
    if not any(len(s.get("args") or ()) == 2 for s in (f.get("sqlSignatures") or ())):
        return None
    return (side + ":" + cont + ":" + retk, None)

CONT_BLOB = {"Span": "BlobToSpan", "Set": "BlobToSet", "SpanSet": "BlobToSpanSet"}
def emit_temporal_span(f, kind):
    name = f["name"]; side, cont, retk = kind.split(":"); blob = RESTRICT_CONT_BLOB[cont]
    # retk == "T": a restriction (atTime/minusTime etc.) that removes everything is a
    # NULL-safe MEOS outcome -> must map to SQL NULL via ExecuteWithNulls/TemporalToBlobN
    if retk == "T":
        ret_c, ret_s, rett = "Temporal *r = ", "return TemporalToBlobN(result, r, mask, idx);", "string_t"
        lam_args = "string_t a, string_t b, ValidityMask &mask, idx_t idx) -> string_t"
        executor = "ExecuteWithNulls"
    else:
        ret_c, ret_s, rett = "bool r = ", "return r;", "bool"
        lam_args = "string_t a, string_t b)"
        executor = "Execute"
    if side == "ts_r":   # (Temporal, Container)
        body = (f"            Temporal *t = BlobToTemporal(a);\n            {cont} *cc = {blob}(b);\n"
                f"            {ret_c}{name}(t, cc);\n            free(t); free(cc);\n            {ret_s}")
    else:                # (Container, Temporal)
        body = (f"            {cont} *cc = {blob}(a);\n            Temporal *t = BlobToTemporal(b);\n"
                f"            {ret_c}{name}(cc, t);\n            free(cc); free(t);\n            {ret_s}")
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::{executor}<string_t, string_t, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&]({lam_args} {{\n{body}\n        }});\n}}\n")

# ---- Temporal -> container conversion (timeSpan/valueSpan/tbox), sqlSignatures-DRIVEN ----
# A unary `Temporal -> Span/SpanSet/TBox/STBox` cast (timeSpan=temporal_to_tstzspan,
# valueSpan=tnumber_to_span, tbox=tnumber_to_tbox). Registration is a PURE PROJECTION of the
# catalog sqlSignatures — each overload's (temporal arg type -> container ret type) is read
# straight from the catalog, so no name is read to decide it. The container return
# marshals via PTR_RET (SpanToBlob/TboxToBlob/...), already present.
SQL_CONTAINER_ACC = {
    **SPAN_TYPES, **SPANSET_TYPES,
    "tbox": "TboxType::tbox()", "stbox": "StboxType::stbox()",
    "tpcbox": "TpcboxType::tpcbox()",
}
# The boxes a C array holds by value (const STBox *boxarr), each the fixed-size bytes its
# blob is, as StboxToBlob and TboxToBlob write one
BOX_BYVAL = {"STBox", "TBox", "TPCBox"}
# The set a temporal value answers its values as (getValues=temporal_valueset over every temporal
# type, valueSet over the temporal numbers) resolves as #declared_element_pairs resolves a declared
# set: through SET_SIG_ACC, and the spatial sets through the types their own unit registers
# (SpatialSetType). Only the result is named here:
# the functions over geomset and geogset keep that unit's surface.
TEMPORAL_TO_CONTAINER_ACC = {**SQL_CONTAINER_ACC, **SET_SIG_ACC,
                             "geomset": "SpatialSetType::geomset()",
                             "geogset": "SpatialSetType::geogset()"}
def shape_temporal_to_container(f):
    """(Temporal) -> Set/Span/SpanSet/TBox/STBox conversion, registered per catalog sqlSignature.
    Returns (Cbase, [(arg_acc, ret_acc)...]) over the overloads whose BOTH types are registered,
    or None (no sqlSignatures / unmappable / not this shape) -> the fn is left to the hand layer."""
    if supported(f) is not None:
        return None
    ins, out = classify(f)
    if out is not None or len(ins) != 1:
        return None
    if base(ins[0]["canonical"]) != "Temporal" or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb not in ("Set", "Span", "SpanSet", "TBox", "STBox") or not rn.endswith("*"):
        return None
    # Each overload keeps the SQL name its signature states, as the temporal-by-span pairs do
    # (#shape_temporal_span): temporal_valueset is getValues over most types and valueSet over
    # the temporal numbers.
    pairs = []
    for s in (f.get("sqlSignatures") or []):
        if len(s["args"]) != 1:
            continue
        aacc = SIG_TEMPORAL_ACC.get(s["args"][0]); racc = TEMPORAL_TO_CONTAINER_ACC.get(s.get("ret"))
        trip = (aacc, racc, s.get("sqlName") or f["sqlfn"])
        if aacc and racc and trip not in pairs:
            pairs.append(trip)
    return (rb, pairs) if pairs else None

def emit_temporal_to_container(f, rb):
    name = f["name"]; toblob = PTR_RET[rb][1] % "r"      # 'SpanToBlob(result, r)'
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
            f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n            {rb} *r = {name}(t);\n            free(t);\n"
            f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
            f"            return {toblob};\n        }});\n}}\n")

# The containers a two-operand restriction takes as its other operand, and the accessors their SQL
# type names resolve to. The marshalling map extends CONT_BLOB with the box types
# (BlobToTbox/BlobToStbox already emitted); the accessor map spans the sets, the spans and the
# boxes alike, because which of them an overload takes is the catalog's statement rather than a
# property of the shape. `shape_temporal_span` reads both: one shape covers every two-operand
# restriction, over either operand order and returning a temporal value or a boolean. The
# 3-operand box restrictions (atStbox with a border bool) are a separate shape.
RESTRICT_CONT_BLOB = {**CONT_BLOB, "TBox": "BlobToTbox", "STBox": "BlobToStbox",
                      "TPCBox": "BlobToTpcbox"}
# The spatial and h3 sets are operands too (atValues(tgeompoint, geomset)), under the types
# #TEMPORAL_TO_CONTAINER_ACC answers them as.
FINITE_SUBSET_ACC = {**SET_TYPES, **SQL_CONTAINER_ACC,
                     "geomset": "SpatialSetType::geomset()",
                     "geogset": "SpatialSetType::geogset()"}

def shape_scalar_first(f):
    """(by-value scalar, Temporal) — the mirror of shape_binary. Covers the scalar-first
    overloads the hand registers (ever_eq_int_tint, teq_int_tint, …)."""
    if supported(f) is not None: return None
    ins, out = classify(f)
    if out is not None or len(ins) != 2: return None
    b1 = base(ins[0]["canonical"]); n1 = norm(ins[0]["canonical"])
    is_text1 = (b1 == "text" and n1.endswith("*"))   # owned text* arg via MakeText
    if not is_text1 and (b1 not in SCALAR_ARG or "*" in n1): return None
    if base(ins[1]["canonical"]) != "Temporal" or not norm(ins[1]["canonical"]).endswith("*"): return None
    if reg_scope(f["name"]) is None: return None
    arg1 = (("LogicalType::VARCHAR", "string_t", "__TEXT__") if is_text1
            else scalar_arg_for(f, ins[0]))
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    if rb == "Temporal" and rn.endswith("*"):       return ("temporal", "MD_TEMPORAL", arg1)
    if rb in BYVAL_RET and "*" not in rn:           return ("scalar:" + rb, scalar_ret_duck(f), arg1)
    return None

def emit_scalar_first(f, kind, arg1):
    name = f["name"]; _dt, cpp1, marsh = arg1; marsh = marsh.replace("a2", "a1")
    is_text = (marsh == "__TEXT__")
    pre = "text *a1t = MakeText(a1);\n            " if is_text else ""
    call1 = "a1t" if is_text else marsh
    post = f"{RELEASE}(a1t); " if is_text else ""
    if kind == "temporal":          # (scalar,Temporal) -> Temporal (NULL-safe pointer return)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<{cpp1}, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&]({cpp1} a1, string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            Temporal *t = BlobToTemporal(in);\n"
                f"            {pre}Temporal *r = {name}({call1}, t);\n            {post}free(t);\n"
                f"            return TemporalToBlobN(result, r, mask, idx);\n        }});\n}}\n")
    ctype, rett, _rx = scalar_emit3(f)
    ex, prm, ann, ret = scalar_exec(f, rett, _rx)
    inner = f"{pre}{ctype} r = {name}({call1}, t);\n            {post}free(t);\n            {ret}"
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::{ex}<{cpp1}, string_t, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&]({cpp1} a1, string_t in{prm}){ann} {{\n"
            f"            Temporal *t = BlobToTemporal(in);\n"
            f"            {inner}\n"
            f"        }});\n}}\n")

# ---------------- SPAN family (additive; Set/temporal paths untouched) ----------------
# Span is a FIXED-size struct (sizeof(Span), verified span_functions.cpp). This increment
# = the generic (Span,Span)->bool|Span surface over SpanTypes::AllTypes() (span topology /
# comparison / union-intersection-minus). Element predicates (Span,scalar) = next increment.
# Element scalar -> the Span type it implies (accessors verified lowercase, span.hpp;
# canonical names from meos_catalog.c: intspan/bigintspan/floatspan/datespan/tstzspan).
ELEM_TO_SPAN = {
    "int32_t": "SpanTypes::intspan()",
    "int64_t": "SpanTypes::bigintspan()", "double": "SpanTypes::floatspan()",
    "DateADT": "SpanTypes::datespan()", "TimestampTz": "SpanTypes::tstzspan()",
}
def span_reg_scope(name):
    if name.startswith("span_"): return ("all", None)
    for pre, acc in SPAN_TYPES.items():
        if name.startswith(pre + "_") or name == pre: return ("types", [acc])
    return None
def ret_span_type(name, arg_acc):
    m = re.search(r'_to_(%s)$' % '|'.join(SPAN_TYPES), name)
    return SPAN_TYPES[m.group(1)] if m else arg_acc

# SpanSet mirrors Span (varlena -> spanset_mem_size; SpansetTypes accessors verified
# lowercase spanset.hpp + meos_catalog.c). Same shapes -> handled by the SAME collection
# machinery (shape_coll/emit_coll) via a descriptor, so SpanSet is added without duplication.
ELEM_TO_SPANSET = {
    "int32_t": "SpansetTypes::intspanset()",
    "int64_t": "SpansetTypes::bigintspanset()", "double": "SpansetTypes::floatspanset()",
    "DateADT": "SpansetTypes::datespanset()", "TimestampTz": "SpansetTypes::tstzspanset()",
}
def spanset_reg_scope(name):
    if name.startswith("spanset_"): return ("all", None)
    for pre, acc in SPANSET_TYPES.items():
        if name.startswith(pre + "_") or name == pre: return ("types", [acc])
    return None
def ret_spanset_type(name, arg_acc):
    m = re.search(r'_to_(%s)$' % '|'.join(SPANSET_TYPES), name)
    return SPANSET_TYPES[m.group(1)] if m else arg_acc

# Collection-family descriptors (Span + SpanSet share ALL shape logic).
# A set operation may answer a container OTHER than its operand's (a span minus a value is a span
# SET), so the result is marshalled and typed by the RETURN base, never by the operand descriptor.
# MEOS names a per-value set-operation entry after the VALUE'S TYPE — intersection_span_int,
# minus_timestamptz_spanset — so the element is a token of the function name. That is what separates
# a set operation on a value from a container function whose trailing int means something else:
# spanset_span_n takes an INDEX and spanset_make a COUNT, and neither names a type. Without this the
# element map alone reads any trailing int as an element and registers `spanN(intspanset, INTEGER)`,
# which is wrong for every other span set.
ELEM_NAME_TOKEN = {"int32_t": "int", "int64_t": "bigint", "double": "float",
                   "DateADT": "date", "TimestampTz": "timestamptz"}
RET_CONT_TOBLOB = {"Span": "SpanToBlob", "SpanSet": "SpanSetToBlob"}
RET_CONT_ACC = {"Span": ELEM_TO_SPAN, "SpanSet": ELEM_TO_SPANSET}
SPAN_C    = dict(cbase="Span",    blobto="BlobToSpan",    toblob="SpanToBlob",
                 elem=ELEM_TO_SPAN,    scope=span_reg_scope,    ret=ret_span_type,
                 alltypes="SpanTypes::AllTypes()")
SPANSET_C = dict(cbase="SpanSet", blobto="BlobToSpanSet", toblob="SpanSetToBlob",
                 elem=ELEM_TO_SPANSET, scope=spanset_reg_scope, ret=ret_spanset_type,
                 alltypes="SpansetTypes::AllTypes()")
# Box families: SINGLE type each (no AllTypes loop, no element predicates). Fixed-size
# struct -> sizeof(STBox)/sizeof(TBox) (verified single_tile_getters.cpp). Reuse the same
# (X,X)->bool|X shape machinery via the descriptor; the loop registers the concrete accessor.
def box_reg_scope(single):
    """The scope of a box function, the counterpart of #span_reg_scope for a container of one
    type: a box function names no type the way intspan_lower does, so it is scoped to its box when
    its group is retired. The accessors and transformations of tbox and stbox (hasX, getSpace,
    round, expandValue) then reach the arms a span reaches through its name, and the box groups
    the hand layer still registers stay out."""
    return lambda n: (("types", [single]) if n in FN_BY_NAME and retired(FN_BY_NAME[n])
                      else None)
STBOX_C = dict(cbase="STBox", blobto="BlobToStbox", toblob="StboxToBlob",
               elem={}, scope=box_reg_scope("StboxType::stbox()"), ret=lambda n, a: a,
               single="StboxType::stbox()")
TBOX_C  = dict(cbase="TBox",  blobto="BlobToTbox",  toblob="TboxToBlob",
               elem={}, scope=box_reg_scope("TboxType::tbox()"), ret=lambda n, a: a,
               single="TboxType::tbox()")
TPCBOX_C = dict(cbase="TPCBox", blobto="BlobToTpcbox", toblob="TpcboxToBlob",
                elem={}, scope=None, ret=lambda n, a: a, single="TpcboxType::tpcbox()")

# BASE VALUE containers: the base types the binding registers itself, each a single DuckDB type
# carrying one MEOS value behind a BLOB alias — the same shape as a box, so they reach the surface
# through the same descriptor machinery. The C struct name is the one datum a lowercase base does
# not spell (PoseChain against posechain), so it is stated here and checked against the catalog in
# main(); the marshallers and the DuckDB accessor follow from the base name and BASE_LOGICAL.
# Bases carrying their value BY VALUE rather than behind a pointer have no blob to marshal and are
# absent: quadbin and h3index are the eight bytes of the Datum, so they take no descriptor here.
BASE_CBASE = {"jsonb": "Jsonb", "cbuffer": "Cbuffer", "npoint": "Npoint", "pose": "Pose",
              "posechain": "PoseChain", "pcpoint": "Pcpoint", "pcpatch": "Pcpatch",
              "raquet": "Raquet", "raster": "Raster"}
BASEVAL_C = [dict(cbase=BASE_CBASE[b], blobto="BlobTo" + b.capitalize(),
                  toblob=b.capitalize() + "ToBlob", elem={}, scope=None,
                  ret=(lambda n, a: a), single=BASE_LOGICAL[b])
             for b in BASE_ORDER + BASE_ONLY if b in BASE_CBASE]
def shape_span(f, C=SPAN_C):
    if supported(f) is not None: return None
    if is_aggregate_support(f): return None
    ins, out = classify(f)
    if out is not None: return None
    cb = C["cbase"]
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    contp = lambda p: base(p["canonical"]) == cb and norm(p["canonical"]).endswith("*")
    sel = lambda p: base(p["canonical"]) if (base(p["canonical"]) in C["elem"] and "*" not in norm(p["canonical"])) else None
    # unary (X)->X | scalar  (lower/upper/width, ceil/floor; name-scoped; boxes have no scope)
    if len(ins) == 1 and contp(ins[0]):
        if C["scope"] is None or C["scope"](f["name"]) is None:
            # A single-type container out of scope (tpcbox, a base value: scope=None, or a box
            # function whose group is not retired) has no name-scoped accessor map, so a bare
            # relax here would pull in its whole scalar-accessor group, which the hand layer
            # registers. Carve out ONLY the bare unary `hash` -> uint32 accessor by sqlfn, gated
            # on C.get("single") so this never fires for Span/SpanSet (which reach hash via their
            # own scope above).
            if (C.get("single") and f.get("sqlfn") == "hash"
                    and rb in BYVAL_RET and "*" not in rn):
                return ("u_scalar:" + rb, byval_ret_duck(rb))
            return None
        if rb == cb and rn.endswith("*"):           return ("u_span", "LogicalType::BLOB")
        if rb in BYVAL_RET and "*" not in rn:       return ("u_scalar:" + rb, byval_ret_duck(rb))
        if rb == "Interval" and rn.endswith("*"):   return ("u_scalar:Interval", "LogicalType::INTERVAL")
        # (X) -> owned C string: the text rendering a span or span set publishes (asText), as
        # shape_set's unary arm renders a set.
        if rb in ("text", "char") and rn.endswith("*"): return ("u_scalar:" + rb, "LogicalType::VARCHAR")
        # (X) -> owned geometry: the geometry a box spans (geometry(stbox))
        if rb == "GSERIALIZED" and rn.endswith("*"):  return ("u_geo", "MobilityDuckGeometryType()")
        return None
    if len(ins) != 2: return None
    # element predicates: (X, scalar)->bool / (scalar, X)->bool (contains/left/...)
    if rb == "bool" and "*" not in rn:
        if contp(ins[0]) and sel(ins[1]): return ("setsc:" + sel(ins[1]), "LogicalType::BOOLEAN")
        if contp(ins[1]) and sel(ins[0]): return ("scset:" + sel(ins[0]), "LogicalType::BOOLEAN")
    # (X, by-value scalar) -> owned Interval (e.g. duration(spanset, bool)); scope-gated.
    if (contp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == "Interval" and rn.endswith("*")
            and C["scope"] is not None and C["scope"](f["name"]) is not None):
        return ("u2iv:" + base(ins[1]["canonical"]), "LogicalType::INTERVAL")
    # (X, by-value scalar) -> by-value scalar (area(stbox, boolean) -> float); scope-gated as u2iv
    if (contp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb in BYVAL_RET and "*" not in rn
            and rb != "bool" and C["scope"] is not None and C["scope"](f["name"]) is not None):
        return ("u2sc:%s:%s" % (base(ins[1]["canonical"]), rb), byval_ret_duck(rb))
    # (X, by-value uint64 seed) -> uint64 hash (span_hash_extended/spanset_hash_extended);
    # scope-gated like u2iv. A single-type container out of scope carves out ONLY hashExtended
    # by sqlfn below (mirrors the unary hash carve-out above) so the rest of its
    # scalar-accessor group stays out of scope.
    if (contp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == "uint64_t" and "*" not in rn
            and C["scope"] is not None and C["scope"](f["name"]) is not None):
        return ("bsc:" + base(ins[1]["canonical"]), "LogicalType::UBIGINT")
    if (contp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == "uint64_t" and "*" not in rn
            and C.get("single") and f.get("sqlfn") == "hashExtended"):
        return ("bsc:" + base(ins[1]["canonical"]), "LogicalType::UBIGINT")
    # (X, scalar PARAM) -> owned C string: the text renderings a value publishes (asText/asEWKT).
    # The MEOS entry always takes the maxdd int while the canonical SQL gives that argument a
    # DEFAULT, so the shorter arity is emitted beside it from the catalog's own default rather than
    # from a constant here. No scope gate: the arm is bounded by the shape itself.
    if (contp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == "char" and rn.endswith("*")):
        two, one = text_arities(f)
        if two:
            return ("u2text:" + base(ins[1]["canonical"]), "LogicalType::VARCHAR")
        if one is not None:
            return ("u2text_d:" + str(sql_default_to_cpp(one)), "LogicalType::VARCHAR")
        return None
    # (X, scalar PARAM) -> X : a same-container return whose scalar is NOT an element
    # (floatspan_round/floatspanset_round's precision integer). Name-scoped (<elem>span_round
    # -> that container type), so the round=float-only base-value scoping falls out.
    if (contp(ins[0]) and base(ins[1]["canonical"]) in SCALAR_ARG
            and "*" not in norm(ins[1]["canonical"]) and rb == cb and rn.endswith("*")
            and C["scope"] is not None and C["scope"](f["name"]) is not None):
        return ("csc:" + base(ins[1]["canonical"]), "type")
    # (X, base value) / (base value, X) -> a container: the set operations between a container and
    # one value (spanIntersection/spanMinus/spanUnion and their span-set twins). The RESULT container
    # is named by the return type and typed by the SAME base value as the operand, so a datespan
    # minus a date answers a datespanset. MEOS publishes each operand order as its own entry, so both
    # are emitted. This sits AFTER the same-container arm above on purpose: that one is name-scoped
    # (`floatspan_round` carries a precision int, not an element) and these carry no name scope, so
    # the two are disjoint by construction rather than by ordering luck.
    if rb in RET_CONT_TOBLOB and rn.endswith("*"):
        _tok = lambda b: ELEM_NAME_TOKEN.get(b) in f["name"].split("_")
        if contp(ins[0]) and sel(ins[1]) and _tok(sel(ins[1])):
            return ("cval:%s:%s" % (sel(ins[1]), rb), "type")
        if contp(ins[1]) and sel(ins[0]) and _tok(sel(ins[0])):
            return ("valc:%s:%s" % (sel(ins[0]), rb), "type")
    # mixed container (Span, SpanSet) / (SpanSet, Span) -> bool : the span<->spanset
    # positional operators (left/right/overleft/overright span_spanset|spanset_span).
    # A 1-D span and its spanset order on the same axis, but the two operands are
    # DIFFERENT containers, so the same-base (X,X) case below skips them. Marshal each
    # operand as its own container; drive the concrete type pairs from sqlSignatures.
    # Detect once under Span (cbase=="Span") so it is emitted exactly once, not per-C.
    if (cb == "Span" and rb == "bool" and "*" not in rn
            and norm(ins[0]["canonical"]).endswith("*") and norm(ins[1]["canonical"]).endswith("*")):
        b0, b1 = base(ins[0]["canonical"]), base(ins[1]["canonical"])
        if {b0, b1} == {"Span", "SpanSet"}:
            return ("b_mix:%s_%s" % (b0.lower(), b1.lower()), "LogicalType::BOOLEAN")
    # two collections -> a collection of another type: the union and the difference of two spans,
    # which answer a span set, and the set operations between a span and a span set in either
    # order (spanUnion(intspan, intspanset), spansetMinus(intspanset, intspan)). Detected once
    # under Span, as b_mix is, and registered over the types each declared signature names; the
    # operations whose operands and result are one container are the (X,X) -> X arm below.
    if (cb == "Span" and rb in RET_CONT_TOBLOB and rn.endswith("*")
            and "const" not in f["returnType"]["canonical"]
            and norm(ins[0]["canonical"]).endswith("*") and norm(ins[1]["canonical"]).endswith("*")):
        b0, b1 = base(ins[0]["canonical"]), base(ins[1]["canonical"])
        if {b0, b1} <= {"Span", "SpanSet"} and not b0 == b1 == rb:
            return ("b_cont:%s_%s:%s" % (b0.lower(), b1.lower(), rb), "type")
    # generic (X,X) -> bool|X
    if not (contp(ins[0]) and contp(ins[1])): return None
    if rb == cb and rn.endswith("*"):  return ("b_span", "type")
    if rb == "bool" and "*" not in rn:     return ("b_bool", "LogicalType::BOOLEAN")
    return None

def emit_span(f, kind, C=SPAN_C):
    name = f["name"]; cb, bt, tb = C["cbase"], C["blobto"], C["toblob"]
    if kind.startswith("b_mix:"):   # (Span,SpanSet)/(SpanSet,Span) -> bool
        t0, t1 = kind.split(':', 1)[1].split('_')     # "span"/"spanset" in operand order
        BT = {"span": "BlobToSpan", "spanset": "BlobToSpanSet"}
        CT = {"span": "Span", "spanset": "SpanSet"}
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, string_t b) {{\n"
                f"            {CT[t0]} *x = {BT[t0]}(a);\n            {CT[t1]} *y = {BT[t1]}(b);\n"
                f"            bool r = {name}(x, y);\n            free(x); free(y);\n"
                f"            return r;\n        }});\n}}\n")
    if kind.startswith("b_cont:"):  # (Span|SpanSet, Span|SpanSet) -> Span|SpanSet of another type
        ops, rbase = kind.split(':')[1:]
        t0, t1 = ops.split('_')
        BT = {"span": "BlobToSpan", "spanset": "BlobToSpanSet"}
        CT = {"span": "Span", "spanset": "SpanSet"}
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, string_t b, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            {CT[t0]} *x = {BT[t0]}(a);\n            {CT[t1]} *y = {BT[t1]}(b);\n"
                f"            {rbase} *r = {name}(x, y);\n            free(x); free(y);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            return {RET_CONT_TOBLOB[rbase]}(result, r);\n        }});\n}}\n")
    if kind.startswith("setsc:"):   # (X, scalar) -> bool
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':')[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, bool>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2) {{\n"
                f"            {cb} *s = {bt}(a);\n            bool r = {name}(s, {marsh});\n            free(s);\n"
                f"            return r;\n        }});\n}}\n")
    if kind.startswith("scset:"):   # (scalar, X) -> bool
        _dt, cpp1, marsh = SCALAR_ARG[kind.split(':')[1]]; marsh = marsh.replace("a2", "a1")
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<{cpp1}, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&]({cpp1} a1, string_t b) {{\n"
                f"            {cb} *s = {bt}(b);\n            bool r = {name}({marsh}, s);\n            free(s);\n"
                f"            return r;\n        }});\n}}\n")
    if kind == "u_span":            # (X) -> X (pointer return; MEOS NULL = empty -> SQL NULL)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            {cb} *s = {bt}(in);\n            {cb} *r = {name}(s);\n            free(s);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            return {tb}(result, r);\n        }});\n}}\n")
    if kind.startswith("u_scalar:"):  # (X) -> scalar (by-value, time-converted, or owned Interval*)
        # NULL on the guard the catalog states (volume(stbox) answers DBL_MAX for no extent),
        # through #scalar_exec as the temporal shapes read it
        cct, rett, rexpr = byval_ret3(kind.split(':')[1])
        meth, extra, ann, ret_stmt = scalar_exec(f, rett, rexpr)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::{meth}<string_t, {rett}>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in{extra}){ann} {{\n"
                f"            {cb} *s = {bt}(in);\n            {cct} r = {name}(s);\n            free(s);\n"
                f"            {ret_stmt}\n        }});\n}}\n")
    if kind.startswith("u2sc:") or kind.startswith("u2sc_d:"):
        # (X, by-value scalar) -> by-value scalar (area(stbox, boolean)), the counterpart of the
        # u2iv arm for a by-value answer, NULL on the catalog's guard (#scalar_exec); the _d form
        # passes the SQL default of the trailing argument, as the u2text_d arm passes its digits
        _k, ab, rb_ = kind.split(':')[:3]
        cct, rett, rexpr = byval_ret3(rb_)
        meth, extra, ann, ret_stmt = scalar_exec(f, rett, rexpr)
        if _k == "u2sc_d":
            dflt = kind.split(':', 3)[3]
            return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                    f"    EnsureMeosThreadInitialized();\n"
                    f"    UnaryExecutor::{meth}<string_t, {rett}>(args.data[0], result, args.size(),\n"
                    f"        [&](string_t in{extra}){ann} {{\n"
                    f"            {cb} *s = {bt}(in);\n            {cct} r = {name}(s, {dflt});\n"
                    f"            free(s);\n            {ret_stmt}\n        }});\n}}\n")
        _dt, cpp2, marsh = SCALAR_ARG[ab]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::{meth}<string_t, {cpp2}, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2{extra}){ann} {{\n"
                f"            {cb} *s = {bt}(in);\n            {cct} r = {name}(s, {marsh});\n"
                f"            free(s);\n            {ret_stmt}\n        }});\n}}\n")
    if kind == "u_geo":             # (X) -> owned geometry (geometry(stbox)), as #emit_body_unary
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &state, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            {cb} *s = {bt}(in);\n            GSERIALIZED *r = {name}(s);\n            free(s);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            string_t out = GSerializedToGeometry(r, state, result);\n"
                f"            {RELEASE}(r);\n"
                f"            return out;\n        }});\n}}\n")
    if kind.startswith("cval:") or kind.startswith("valc:"):
        # (X, base value) / (base value, X) -> a container. MEOS answers NULL where the operation
        # leaves nothing (a span minus a value it does not hold), which is SQL NULL, so this reads
        # the result through ExecuteWithNulls rather than dereferencing it.
        _k, eb, rbase = kind.split(':', 2)
        _dt, cpp2, marsh = SCALAR_ARG[eb]
        rtb = RET_CONT_TOBLOB[rbase]
        first_is_cont = _k == "cval"
        t0, t1 = ("string_t", cpp2) if first_is_cont else (cpp2, "string_t")
        a0, a1 = ("a", "a2") if first_is_cont else ("a1", "b")
        cont_arg, val_marsh = (("a", marsh) if first_is_cont
                               else ("b", marsh.replace("a2", "a1")))
        call = f"{name}(s, {val_marsh})" if first_is_cont else f"{name}({val_marsh}, s)"
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<{t0}, {t1}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&]({t0} {a0}, {t1} {a1}, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            {cb} *s = {bt}({cont_arg});\n"
                f"            {rbase} *r = {call};\n            free(s);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            return {rtb}(result, r);\n        }});\n}}\n")
    if kind.startswith("u2text:"):  # (X, by-value scalar) -> owned C string (asText/asEWKT)
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':', 1)[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, {cpp2} a2) {{\n"
                f"            {cb} *s = {bt}(a);\n            SizedString r = {name}(s, {marsh});\n            free(s);\n"
                f"            return TakeCString(result, r);\n        }});\n}}\n")
    if kind.startswith("u2text_d:"):  # the same, with the scalar bound to its SQL DEFAULT
        dflt = kind.split(':', 1)[1]
        return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::Execute<string_t, string_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t a) {{\n"
                f"            {cb} *s = {bt}(a);\n            SizedString r = {name}(s, {dflt});\n            free(s);\n"
                f"            return TakeCString(result, r);\n        }});\n}}\n")
    if kind.startswith("u2iv_d:"):  # the same, with the scalar bound to its SQL DEFAULT
        dflt = kind.split(':', 2)[2]
        return (f"static void Gen_{name}_d(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    UnaryExecutor::Execute<string_t, interval_t>(args.data[0], result, args.size(),\n"
                f"        [&](string_t in) {{\n"
                f"            {cb} *s = {bt}(in);\n            MeosInterval *r = {name}(s, {dflt});\n            free(s);\n"
                f"            return TakeInterval(r);\n        }});\n}}\n")
    if kind.startswith("u2iv:"):    # (X, by-value scalar) -> owned Interval (duration(spanset,bool))
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':')[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, interval_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2) {{\n"
                f"            {cb} *s = {bt}(in);\n            MeosInterval *r = {name}(s, {marsh});\n            free(s);\n"
                f"            return TakeInterval(r);\n        }});\n}}\n")
    if kind.startswith("bsc:"):     # (X, by-value uint64 seed) -> uint64 hash (X_hash_extended)
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':')[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::Execute<string_t, {cpp2}, uint64_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2) {{\n"
                f"            {cb} *s = {bt}(in);\n            uint64_t r = {name}(s, {marsh});\n            free(s);\n"
                f"            return r;\n        }});\n}}\n")
    if kind.startswith("csc:"):     # (X, by-value scalar param) -> X (round(floatspan, integer))
        _dt, cpp2, marsh = SCALAR_ARG[kind.split(':')[1]]
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, {cpp2}, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in, {cpp2} a2, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            {cb} *s = {bt}(in);\n            {cb} *r = {name}(s, {marsh});\n            free(s);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            return {tb}(result, r);\n        }});\n}}\n")
    if kind == "b_span":            # (X,X) -> X (pointer return; MEOS NULL = empty -> SQL NULL)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t a, string_t b, ValidityMask &mask, idx_t idx) -> string_t {{\n"
                f"            {cb} *s1 = {bt}(a);\n            {cb} *s2 = {bt}(b);\n"
                f"            {cb} *r = {name}(s1, s2);\n            free(s1); free(s2);\n"
                f"            if (!r) {{ mask.SetInvalid(idx); return string_t(); }}\n"
                f"            return {tb}(result, r);\n        }});\n}}\n")
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::Execute<string_t, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t a, string_t b) {{\n"
            f"            {cb} *s1 = {bt}(a);\n            {cb} *s2 = {bt}(b);\n"
            f"            bool r = {name}(s1, s2);\n            free(s1); free(s2);\n            return r;\n"
            f"        }});\n}}\n")

# ---------------- CONTAINER SCALARS: a number between two containers ----------------
# distance(intspan, intspan) -> integer, setDistance(tstzset, timestamptz) -> float: a by-value
# number between a set, span or span set and a second container or one base value. The C name
# carries no scope the name-keyed rules read, and the operand order the SQL surface declares is not
# always the C one -- distance(integer, intspan) and distance(intspan, integer) are one kernel,
# distance_span_int -- so the registrations come from the catalog's own sqlSignatures: each
# signature registers once, over the body whose operand order it spells, and a signature spelling
# neither order reaches no surface. The return is the declared one (scalar_ret4), so the bigint set
# distance MobilityDB declares `float` registers DOUBLE while the kernel keeps its int64.
# Admitted by @ingroup: the distances, and the comparators' `cmp`, whose eq/ne/lt/le/gt/ge
# siblings the set, span and box loops already register over every type.
CONTAINER_SCALAR_GROUPS = {"meos_setspan_dist", "meos_setspan_comp",
                           "meos_box_comp", "meos_geo_box_comp"}
# The boxes are containers of one type each: the out-parameter accessors (xMin(tbox)), the
# conversions to and from a span or a set (intspan(tbox), tbox(intset)) and the duration
# transformations (shiftTime(stbox, interval, interval)) of a retired box group reach the
# container arms, typed by the signatures MobilityDB declares.
CONT_BLOBTO = {"Set": "BlobToSet", "Span": "BlobToSpan", "SpanSet": "BlobToSpanSet",
               "TBox": "BlobToTbox", "STBox": "BlobToStbox"}
CONT_SQL_ACC = {"Set": SET_SIG_ACC, "Span": SPAN_TYPES, "SpanSet": SPANSET_TYPES,
                "TBox": {"tbox": "TboxType::tbox()"}, "STBox": {"stbox": "StboxType::stbox()"}}
def shape_container_scalar(f):
    """The C operands as [("C", Set|Span|SpanSet) | ("E", base)] for a by-value number between two
    containers or a container and one base value, else None. The distance between two time
    values is an interval, which MEOS returns owned and #scalar_ret4 marshals through
    TakeInterval, as it does for the duration of a span."""
    if f.get("group") not in CONTAINER_SCALAR_GROUPS or supported(f) is not None:
        return None
    ins, out = classify(f)
    if out is not None or len(ins) != 2:
        return None
    rb = base(f["returnType"]["canonical"])
    rn = norm(f["returnType"]["canonical"])
    interval = rb == "Interval" and rn.endswith("*") and rn.count("*") == 1
    if not interval and (rb not in NUMERIC_C_RET or rb == "bool" or "*" in rn):
        return None
    ops = []
    for p in ins:
        b, n = base(p["canonical"]), norm(p["canonical"])
        if b in CONT_BLOBTO and n.endswith("*"):
            ops.append(("C", b))
        elif b in ELEM_TO_SPAN and "*" not in n:
            ops.append(("E", b))
        else:
            return None
    return ops if any(k == "C" for k, _b in ops) else None

def container_scalar_sigs(f, ops):
    """[(duck argument types, reversed, SQL name)] for each declared signature: one spelling the C
    operand order, or the reversed one a commuted SQL form declares, under the name the signature
    declares (spanDistance(intspan, intspanset) beside spansetDistance(intspanset, intspan) over
    distance_intspanset_intspan). A position naming a type this surface does not register drops
    its signature. A base value matches where the DuckDB type of its SQL name is the one its C type
    marshals through."""
    def duck(op, sqlt):
        k, b = op
        if k == "C":
            return CONT_SQL_ACC[b].get(sqlt)
        return SCALAR_ARG[b][0] if SQL_BASE_TO_DUCK.get(sqlt) == SCALAR_ARG[b][0] else None
    out = []
    for s in f.get("sqlSignatures") or []:
        a = s.get("args") or []
        if len(a) != 2:
            continue
        fwd = [duck(ops[0], a[0]), duck(ops[1], a[1])]
        rev = [duck(ops[1], a[0]), duck(ops[0], a[1])]
        name = s.get("sqlName") or f["sqlfn"]
        if all(fwd):
            out.append((fwd, False, name))
        elif all(rev):
            out.append((rev, True, name))
    return out

def emit_container_scalar(f, ops, rev):
    """The body for one operand order: `Gen_<fn>` reads the operands off the vectors in the C order,
    `Gen_<fn>_rev` in the commuted order its SQL form declares; both make the same call."""
    name = f["name"]
    _reg, ct, rett, rexpr = scalar_ret4(f)
    held = [1, 0] if rev else [0, 1]        # held[v] = the C operand vector v carries
    vt = lambda k, b: "string_t" if k == "C" else SCALAR_ARG[b][1]
    t0, t1 = vt(*ops[held[0]]), vt(*ops[held[1]])
    decls, call, frees = [], [], []
    for i, (k, b) in enumerate(ops):
        v = held.index(i)
        if k == "C":
            decls.append(f"            {b} *x{i} = {CONT_BLOBTO[b]}(a{v});\n")
            call.append(f"x{i}")
            frees.append(f"free(x{i});")
        else:
            call.append(SCALAR_ARG[b][2].replace("a2", f"a{v}"))
    sfx = "_rev" if rev else ""
    return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::Execute<{t0}, {t1}, {rett}>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&]({t0} a0, {t1} a1) {{\n"
            + "".join(decls) +
            f"            {ct} r = {name}({', '.join(call)});\n"
            f"            {' '.join(frees)}\n"
            f"            return {rexpr};\n        }});\n}}\n")

# ---- canonical names only — NO coexistence prefix, ever ----
# The North Star binding has ZERO hand-written UDFs, so there is nothing to coexist
# with: the generator OWNS every canonical name it emits, and the hand registration it
# would duplicate is DELETED in the same change (generate + delete-hand, suite-proved).
# There is no g_ transition prefix — a generated function IS the binding's function.
# RETIRED_GROUPS lists @ingroup families whose hand registrations are fully deleted, so
# the retire-safety check below verifies the generator covers every @sqlfn of each
# (dropping none). It gates SAFETY (per-family, suite-verified), not naming; naming is
# always the canonical @sqlfn.
RETIRED_GROUPS = {# The restrictions of the temporal values, the temporal points and the rigid
                  # geometries: atStbox and minusStbox reach the ternary shape with a box argument.
                  "meos_temporal_restrict", "meos_geo_restrict", "meos_rgeo_restrict",
                  # The distances of the rigid geometries: a pair of two temporal types registers
                  # its declared signatures (#sig_tt_pairs), and a pair or a geometry pair answers
                  # a distance, an instant and a geometry as well as a temporal value.
                  "meos_rgeo_dist",
                  "meos_temporal_modif", "meos_rgeo_modif",
                  "meos_geo_accessor",
                  "meos_geo_dist", "meos_pose_dist", "meos_npoint_dist", "meos_cbuffer_dist",
                  "meos_temporal_dist",
                  # The transformations of the temporal values and their families: rotate,
                  # transscale and affine reach #shape_nary_scalars, setInterp its enum read from
                  # its name, makeSimple the array return of temporal values.
                  "meos_temporal_transf", "meos_geo_base_transf", "meos_geo_transf",
                  "meos_rgeo_transf", "meos_cbuffer_transf", "meos_pose_transf",
                  "meos_posechain_transf",
                  # The bin and the tile that contain a value: getBin over the five span types,
                  # getValueTile, getTBoxTimeTile, getValueTimeTile and getStboxTimeTile, by
                  # #shape_container_make from their values and durations.
                  "meos_setspan_bin", "meos_temporal_analytics_tile", "meos_geo_tile",
                  # the tiles of a box as (index, tile) rows (#shape_box_tiles), the boxes of a
                  # spatial value and the tile of a point (#shape_box_scalars)
                  "meos_geo_bbox_split", "meos_rgeo_tile",
                  # a trip split by the cells of a grid (#shape_split): h3Split, quadbinSplit and
                  # s2Split
                  "meos_h3_latlng", "meos_quadbin_conversion", "meos_s2cell_conversion",
                  # the set and span transformations: shiftScale and the duration forms of shift,
                  # scale, expand and tprecision reach #shape_nary_scalars' container arm
                  "meos_setspan_transf",
                  # the set and span accessors: a span set's spans and dates reach the container
                  # arm of #shape_nary_scalars, the N-th value #shape_cont_outparam
                  "meos_setspan_accessor",
                  # the set and span conversions: span over a set, spanset over a set or a span
                  "meos_setspan_conversion",
                  # the set and span I/O: the typed text parsers and the WKB writers and reader of
                  # the containers the group parses (#container_from_text, #container_wkb,
                  # #container_from_wkb)
                  "meos_setspan_inout",
                  # the I/O of the point cloud boxes and of the sets of H3 cells: the readers over
                  # text (tpcboxFromText, h3indexsetFromText) the cast from text runs
                  # (#catalog_casts)
                  "meos_pointcloud_box_inout", "meos_h3_set_inout",
                  # the accessors of the rigid geometries and the quadbin cells
                  "meos_rgeo_accessor", "meos_quadbin_accessor",
                  # the boxes of a geometry: a geometry first operand reaches #shape_array
                  "meos_geo_base_bbox",
                  # the coordinate reference systems of the SRIDs (srs_srid, srid_srs)
                  "meos_geo_base_srid",
                  # the relationships of two geometries or two geographies (contains, covers,
                  # disjoint, dwithin, intersects, relate, touches): a geometry first operand and a
                  # second one reach #shape_nary_scalars, as distance(geometry, geometry) does
                  "meos_geo_base_rel",
                  # the text of an array of geometries (geoarr_as_text, geoarr_as_ewkt)
                  "meos_geo_base_inout",
                  # the version of the MEOS the binding links (meos_version, meos_full_version)
                  "meos_misc",
                  # the accessors of the circular buffers, network points, poses, pose chains, point
                  # clouds and H3 and S2 cells
                  "meos_cbuffer_accessor", "meos_npoint_accessor",
                  "meos_pose_accessor", "meos_posechain_accessor",
                  "meos_pointcloud_accessor", "meos_h3_accessor", "meos_s2cell_accessor",
                  # the accessors of the sets of those families: startValue, endValue and valueN
                  # (#shape_set's u_baseval, #shape_cont_outparam's base value out-parameter)
                  "meos_cbuffer_set_accessor", "meos_json_set_accessor", "meos_npoint_set_accessor",
                  "meos_pointcloud_set_accessor", "meos_pose_set_accessor",
                  "meos_posechain_set_accessor",
                  # and of the cell sets, whose valueN hands its cell back through an out-parameter
                  # (#shape_cont_outparam), the start and end values reaching #shape_static_cell
                  "meos_quadbin_set_accessor", "meos_h3_set_accessor", "meos_s2cell_set_accessor",
                  # the operations over the elements of a jsonb set, the boxes of a temporal point
                  # cloud and the poses of a pose chain, among them the arrays MEOS writes the
                  # length of (#sig_call_counted)
                  "meos_json_set_json", "meos_pointcloud_bbox_split",
                  "meos_posechain_base_accessor",
                  # and their text input: <family>setFromText and FromEWKT (#container_from_text)
                  "meos_cbuffer_set_inout", "meos_json_set_inout", "meos_npoint_set_inout",
                  "meos_pointcloud_set_inout", "meos_pose_set_inout", "meos_posechain_set_inout",
                  "meos_quadbin_set_inout", "meos_s2cell_set_inout",
                  # the constructors of the sets, spans and span sets (#shape_container_make)
                  "meos_setspan_constructor",
                  # the restrictions of a temporal circular buffer, network point and pose to and
                  # outside a spatiotemporal box (atStbox, minusStbox)
                  "meos_cbuffer_restrict", "meos_npoint_restrict", "meos_pose_restrict",
                  # the simplifications: minTimeDeltaSimplify's duration reaches #shape_arg
                  "meos_temporal_analytics_simplify",
                  # the splits of a set, a span set and a temporal value into N spans or boxes
                  "meos_setspan_bbox_split", "meos_temporal_bbox_split",
                  # The JSON value accessors: valueAtTimestamp reaches the out-parameter shape,
                  # and its SQL surface answers jsonb the way MobilityDB declares it.
                  "meos_json_accessor",
                  "meos_temporal_analytics_similarity", "meos_temporal_comp_temp",
                  "meos_geo_rel_ever", "meos_geo_rel_temp",
                  "meos_geo_bbox_topo",
                  "meos_temporal_math", "meos_temporal_comp_ever",
                  # Temporal conversions: the tnumber temporal->temporal casts (tint/tbigint/
                  # tfloat) come from shape_emittable; timeSpan/valueSpan/tbox come from
                  # shape_temporal_to_container (sqlSignatures-driven). Retire the group as one
                  # wave once every @sqlfn is generated.
                  "meos_temporal_conversion",
                  # The temporal value-comparison surface (eEq/aEq/eNe/aNe + tEq/tNe)
                  # for every spatial family is generated from the same comp shape as the
                  # base temporal_comp_* groups (geo×T, T×geo literal regs + the T×T
                  # AllTypes loop that includes tgeometry/tgeography). Retire the whole
                  # surface as one wave so the safety ledger fails the build if a future
                  # catalog change ever drops a family's comparison coverage.
                  "meos_geo_comp_ever", "meos_geo_comp_temp",
                  "meos_cbuffer_comp_ever", "meos_cbuffer_comp_temp",
                  "meos_h3_comp_ever", "meos_h3_comp_temp",
                  "meos_npoint_comp_ever", "meos_npoint_comp_temp",
                  "meos_pose_comp_ever", "meos_pose_comp_temp",
                  "meos_rgeo_comp_ever", "meos_rgeo_comp_temp",
                  "meos_json_comp_ever", "meos_json_comp_temp",
                  # Set/span/spanset relative-position operators (left/right/before/after +
                  # over*, value and time axes) — generated from the span/set shapes incl the
                  # mixed span<->spanset case; the hand span_left/set_left + operator regs are
                  # deleted in the same wave.
                  "meos_setspan_pos",
                  # Set/span/spanset topological operators (contains/contained/overlaps/
                  # adjacent + @>/<@/&&/-|-) — bare names + operators from the span/set shapes,
                  # both argument orders incl the symmetric adjacent(value, span); the hand
                  # set_contains/span_contains snake + operator regs are deleted.
                  "meos_setspan_topo",
                  # Temporal bounding-box topological operators (contains/contained/
                  # overlaps/same/adjacent + @>/<@/&&/~=/-|-) for temporal × temporal,
                  # temporal × tstzspan, and tnumber × {numspan, tbox} — generated from
                  # the box/span shapes; the hand temporal_* snake aliases and the mixed
                  # cross-product operator regs in temporal.cpp are deleted.
                  "meos_temporal_bbox_topo",
                  # Set/span/spanset distance (distance/setDistance + <->) in both operand
                  # orders, from shape_container_scalar; the hand span_distance/set_distance
                  # registrations and their executors are deleted.
                  "meos_setspan_dist",
                  # Set/span/spanset comparison (eq/ne/lt/le/gt/ge/cmp + = <> < <= > >=): the
                  # bare names and operators come from the set and span loops, cmp from
                  # shape_container_scalar; the hand set_eq/span_eq/spanset_eq... are deleted.
                  "meos_setspan_comp",
                  # The temporal accessors (getValue/getValues/valueSet/getTimestamp/instants/
                  # segmentMinDuration...), one signature per type MobilityDB declares, the set
                  # results from temporal_valueset; every hand accessor registration is deleted.
                  "meos_temporal_accessor",
                  # The box accessors, transformations, conversions, set operations and I/O of
                  # tbox and stbox
                  "meos_box_accessor", "meos_geo_box_accessor",
                  "meos_box_transf", "meos_geo_box_transf",
                  # the SRID of an stbox: SRID, setSRID, transform and transformPipeline
                  "meos_geo_box_srid",
                  "meos_box_conversion", "meos_geo_box_conversion",
                  "meos_box_set", "meos_geo_box_set",
                  "meos_box_inout", "meos_geo_box_inout",
                  # The box constructors: tbox and stbox from a value, a span, a timestamp, a
                  # period, a geometry and their pairs
                  "meos_box_constructor", "meos_geo_box_constructor",
                  # The box comparisons (cmp, = <> < <= > >=, eq .. ge, hash, hashExtended) and
                  # the topological and position operators of tbox and stbox: the bare names and
                  # the operators from the (X,X)->bool arm of the box loops, cmp from
                  # shape_container_scalar
                  "meos_box_comp", "meos_geo_box_comp",
                  "meos_box_bbox_topo", "meos_geo_box_topo",
                  "meos_box_bbox_pos", "meos_geo_box_pos",
                  # The temporal constructors: a temporal value from a value and a timestamp, a
                  # set, a span or a span set, and the sequence constructors over an array
                  "meos_temporal_constructor", "meos_geo_constructor",
                  "meos_json_constructor", "meos_pointcloud_constructor",
                  "meos_h3_constructor", "meos_quadbin_constructor", "meos_s2cell_constructor",
                  # The functions of the temporal JSON values, each the computation of one
                  # operation (tjsonbObjectField, tjsonbPathExists and tjsonbPathExistsTz over one C
                  # function binding its tz), called as the catalog places their arguments
                  "meos_json_json",
                  # The temporal I/O: <type>FromText, FromEWKT, FromMFJSON, FromBinary, FromEWKB,
                  # FromHexEWKB, FromHexWKB and asText, asEWKT, asMFJSON, asBinary, asEWKB,
                  # asHexEWKB, asHexWKB, one signature per type MobilityDB declares
                  "meos_temporal_inout", "meos_geo_inout", "meos_json_inout",
                  "meos_pointcloud_inout",
                  # The temporal leftovers: tsample, whenTrue, the conversions of the temporal
                  # points (stbox, asMVTGeom, geoMeasure) and the native geometry operations
                  # collect(geometry[]) and distance(geometry, geometry)
                  "meos_temporal_analytics_reduction", "meos_temporal_bool",
                  "meos_geo_conversion", "meos_geo_base_spatial", "meos_geo_base_dist",
                  # The functions of the base types: round(float, integer) and the shorter form
                  # its SQL default allows
                  "meos_base_types",
                  # The geometry and geography sets: their text and WKB I/O, constructors,
                  # conversions, accessors and SRID, over the signatures declared for geomset and
                  # geogset (GEO_SET_TYPES)
                  "meos_geo_set_inout", "meos_geo_set_constructor", "meos_geo_set_conversion",
                  "meos_geo_set_accessor", "meos_geo_set_srid",
                  # The set of one base value of every other family, set(cbuffer) .. set(s2cell)
                  # (#shape_static_retired), and the set of their array (#shape_container_make)
                  "meos_cbuffer_set_conversion", "meos_h3_set_conversion",
                  "meos_json_set_conversion", "meos_npoint_set_conversion",
                  "meos_pointcloud_set_conversion", "meos_pose_set_conversion",
                  "meos_posechain_set_conversion", "meos_quadbin_set_conversion",
                  "meos_s2cell_set_conversion",
                  "meos_cbuffer_set_constructor", "meos_h3_set_constructor",
                  "meos_json_set_constructor", "meos_npoint_set_constructor",
                  # The route operators of a temporal network point, one public function per
                  # signature and argument order: overlapsRid, containsRid, containedRid, sameRid
                  "meos_npoint_route",
                  "meos_pointcloud_set_constructor", "meos_pose_set_constructor",
                  "meos_posechain_set_constructor", "meos_quadbin_set_constructor",
                  "meos_s2cell_set_constructor",
                  # What a point cloud schema states: its SRID, compression and number of
                  # dimensions over the pcid that names it (#shape_static_retired)
                  "meos_pointcloud_schema_cache",
                  # The raster tile raquet: its text and WKB I/O, constructors, accessors,
                  # comparisons and box, and the sampling of a tile or a raster file along a
                  # trajectory, over the signatures MobilityDB declares for raquet
                  "meos_raster", "meos_raster_base_accessor", "meos_raster_base_constructor",
                  "meos_raster_base_inout", "meos_raster_base_comp",
                  "meos_raster_base_conversion", "meos_raster_base_transf",
                  # The arithmetic of a raster with a raster or a number, in either order:
                  # rasterAdd, rasterSub, rasterMul, rasterDiv and the operators + - * /
                  "meos_raster_base_math",
                  # The transformations and the SRID of one circular buffer, network point, pose
                  # or pose chain: round, poseInverse, setSRID, transform and transformPipeline
                  "meos_cbuffer_base_transf", "meos_cbuffer_base_srid",
                  "meos_npoint_base_transf",
                  "meos_pose_base_transf", "meos_pose_base_srid",
                  "meos_posechain_base_transf", "meos_posechain_base_srid",
                  "meos_json_base_accessor", "meos_json_base_transf",
                  # the text, WKB and MF-JSON I/O of the temporal circular buffers, network
                  # points, poses, pose chains, rigid geometries and cells, and of the circular
                  # buffer, network point, pose and pose chain values: <type>FromText, FromEWKT,
                  # FromMFJSON, FromBinary, FromEWKB, FromHexWKB, FromHexEWKB and their writers
                  "meos_cbuffer_inout", "meos_npoint_inout", "meos_pose_inout",
                  "meos_posechain_inout", "meos_rgeo_inout", "meos_h3_inout",
                  "meos_quadbin_inout", "meos_s2cell_inout",
                  "meos_cbuffer_base_inout", "meos_npoint_base_inout", "meos_pose_base_inout",
                  "meos_posechain_base_inout"}
# @sqlfn names in a RETIRED group that the generator legitimately does NOT emit and that the
# hand keeps on purpose (a documented generator-shape gap, NOT a silent drop). Anything else
# uncovered in a retired group is a build-FATAL retire-safety error (see the validation below).
# The NxN *Pairs relations (ever/always int*->LIST(STRUCT(i,j)); temporal + SpanSet*** periods)
# are now GENERATED as scalar LIST(STRUCT) UDFs via shape_tgeoarr/emit_pairs_scalar (the 'pairs'
# form), over exactly the catalog sqlSignature geo types, so they are covered by construction —
# no longer listed here. Empty: every @sqlfn of a retired group is generated.
# unnest: DuckDB's own unnest cannot be overloaded, so the temporal unnest registers under the
# name the catalog gives the other engines, temporalUnnest (#shape_unnest).
# box2d and box3d: PostGIS's box types, which DuckDB does not have, so box2d(stbox) and
# box3d(stbox) answer no type this surface registers; no hand registration answers them either.
# stboxX: the catalog gives stbox_make, whose eleven parameters the SQL constructor fills from
# five arguments, the flags through boundArgs and the SRID read last in SQL and fourth in C; no
# shape reads that mapping, and no hand registration answers stboxX either.
# setValues reads its values as a two-dimensional array whose dimensions give the width and height
# of the block, which no SQL argument of its signature fills, so the catalog places none of
# raster_set_values's C parameters width, height and noset; the JVM surfaces leave it out too.
# The text, binary and GeoJSON readers and writers of a geometry or geography are PostGIS's, and
# DuckDB's spatial extension answers them for a DuckDB geometry (ST_GeomFromText, ST_AsGeoJSON),
# as PostGIS answers them for MobilityDB; meos_geo_base_inout is retired for the text of an array
# of geometries (geoarr_as_text, geoarr_as_ewkt), which neither answers.
RETIRE_UNCOVERED_OK = {"unnest", "box2d", "box3d", "stboxX",
                       "setValues",
                       "asGeoJSON", "geometryFromText", "geographyFromText",
                       "geometryFromBinary", "geographyFromBinary", "geometryFromHexWKB",
                       "geographyFromHexWKB", "geometryFromGeoJSON", "geographyFromGeoJSON"}
def retired(f):
    return (f.get("group") or "") in RETIRED_GROUPS

# The ledger of the public SQL functions no registration reaches (#check_sql_gaps), beside this
# generator as JMEOS keeps tools/sql-surface-gaps.txt beside its own.
SQL_GAPS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sql-surface-gaps.txt")
SQL_GAPS_HEADER = (
    "# The calls of the public SQL functions of the catalog no MobilityDuck registration answers.\n"
    "# A line is name<TAB>reason for a function no registration reaches, and name(arguments)<TAB>reason\n"
    "# for a signature, or a shorter call its trailing defaults allow, that none answers though one\n"
    "# reaches the name. The reason is the argument DuckDB has no type for, the one #supported gives\n"
    "# for the MEOS function, or `not emitted` where no shape emits it, then the MEOS function.\n"
    "# Written by codegen_duck_udfs.py --rebaseline-gaps; a call missing from it fails the\n"
    "# generation, and so does one it lists that a registration answers.\n")
# A registration of the extension: the name a ScalarFunction, TableFunction, AggregateFunction or
# PragmaFunction, or a set of them, is constructed under.
_REGISTRATION = re.compile(r'\b(?:Scalar|Table|Aggregate|Pragma)Function(?:Set)?\s*'
                           r'(?:[A-Za-z_]\w*\s*)?[({]\s*"([^"]+)"')

# The DuckDB type of each SQL type of an argument beside those a cast names (#CAST_TYPE).
SIGNATURE_TYPE = {**CAST_TYPE, "jsonpath": "TJsonbTypes::jsonpath()", "bytea": "LogicalType::BLOB",
                  "double precision": "LogicalType::DOUBLE"}

def signature_type(t):
    """The accessor a registration states for the SQL type `t`, an array the LIST of its element;
    None for a type DuckDB does not have (geography). A modifier (geometry(Point)) is left out,
    as #catalog_casts leaves it out."""
    t = re.sub(r"\(.*?\)", "", t.strip())
    if t.endswith("[]"):
        e = signature_type(t[:-2])
        return "LogicalType::LIST(%s)" % e if e else None
    return SIGNATURE_TYPE.get(t)

def registered_signatures(text):
    """{lowered name: {tuple of argument accessors}} of the scalar and table functions the C++
    `text` registers, beside the names #_REGISTRATION reads. DuckDB compares names without case.
    A registration over `type` stands for one of each type its loop names, those it lists or for
    `AllTypes()` of a class the accessors of the class in #SIGNATURE_TYPE, or of each type the
    calls of its helper (SetUnnest_geoset_valuesTable) pass."""
    out = defaultdict(set)
    loops = []
    for m in re.finditer(r"for \(auto &type : (.*)\) \{", text):
        cls = re.fullmatch(r"(\w+)::AllTypes\(\)", m.group(1))
        loops.append((m.start(), sorted({a for a in SIGNATURE_TYPE.values()
                                         if a.startswith(cls.group(1) + "::")}) if cls
                      else re.findall(r"\w+::\w+\(\)", m.group(1))))
    for m in re.finditer(r"static TableFunction (\w+)\(const LogicalType &type\)", text):
        loops.append((m.start(), re.findall(r"\b%s\((\w+::\w+\(\))\)" % m.group(1), text)))
    loops.sort()
    for m in re.finditer(r'\b(?:Scalar|Table)Function\s*(?:[A-Za-z_]\w*\s*)?\(\s*"([^"]+)"\s*,\s*\{', text):
        args, depth, cur, i = [], 0, "", m.end()
        while depth or text[i] != "}":
            c = text[i]
            depth += (c in "({") - (c in ")}")
            if c == "," and not depth:
                args.append(cur)
                cur = ""
            else:
                cur += c
            i += 1
        if cur.strip():
            args.append(cur)
        args = tuple(a.strip() for a in args)
        over = [types for at, types in loops if at < m.start()][-1] if "type" in args else [None]
        for t in over:
            out[m.group(1).lower()].add(tuple(t if a == "type" else a for a in args))
    return out

def registered_aggregates(text):
    """{lowered name: {tuple of argument accessors}} of the aggregates the C++ `text` registers, as
    #gen_aggregates writes a set and the functions added to it."""
    out, name = defaultdict(set), None
    for m in re.finditer(r'AggregateFunctionSet set\("([^"]+)"\)|'
                         r'set\.AddFunction\(MeosAggregate<\w+>::Function\(\{(.*?)\}, ', text):
        if m.group(1):
            name = m.group(1).lower()
        else:
            out[name].add(tuple(a.strip() for a in m.group(2).split(",")))
    return out

def aggregate_gaps(d, text, unreached):
    """{call: reason} of the catalog's aggregates no registration of `text` answers, each read
    under the name DuckDB calls it by (`altSqlName` where it has one). A scalar function holding
    the aggregate's name answers none of them. A name in `unreached` is listed whole."""
    regs, gaps = registered_aggregates(text), {}
    for a in d.get("aggregates") or []:
        sql = a.get("args") or []
        accs = tuple(AGG_SQL_TYPE.get(t) or signature_type(t) for t in sql)
        if a["sqlName"] in unreached or accs in regs.get((a.get("altSqlName") or a["sqlName"]).lower(), ()):
            continue
        untyped = sorted({t for t, acc in zip(sql, accs) if acc is None})
        why = "no DuckDB type: " + ", ".join(untyped) if untyped else "aggregate not emitted"
        gaps["%s(%s)" % (a["sqlName"], ", ".join(sql))] = "%s: %s" % (why, a["transition"]["meos"])
    return gaps

def argument_type(f, s, k):
    """The accessor a registration states for argument `k` of signature `s` of `f`: that of the
    rows its `inputShape` lays out (#sig_call_block, #sig_call_struct_rows), that of the structure
    its SQL type stands for (#struct_row), else the one of its SQL type (#signature_type)."""
    t = s["args"][k]
    layout = (s.get("inputShape") or {}).get(str(k))
    if layout:
        byname = {p["name"]: p for p in f.get("params") or []}
        rows = sig_call_block(byname, layout, t, k) or sig_call_struct_rows(byname, layout, t, k)
        if rows:
            return rows["dt"]
    row = struct_row(t)
    return row[1] if row else signature_type(t)

def signature_gaps(d, text, reached):
    """{call: reason} of the calls of the functions #check_sql_gaps reads that no registration of
    `text` answers though one reaches the name: each SQL signature, and each shorter call its
    trailing defaults allow. A step of an aggregate and a type support function are no calls."""
    regs, gaps = registered_signatures(text), {}
    for f in d["functions"]:
        if (f.get("vendored") or f.get("api") != "public" or not f.get("sqlfn")
                or f.get("sqlfnBackingOnly") or type_support_name(f["sqlfn"])):
            continue
        for s in f.get("sqlSignatures") or []:
            if s.get("aggregateSupport") or s.get("typeSupport"):
                continue
            nm = s.get("sqlName") or f["sqlfn"]
            forms = [regs.get(n.lower(), ()) for n in (nm, s.get("altSqlName") or nm)]
            if nm not in reached and not any(forms):
                continue
            omitted = 0
            for v in reversed(s.get("argDefaults") or []):
                if v is None:
                    break
                omitted += 1
            for k in range(len(s["args"]) - omitted, len(s["args"]) + 1):
                sql = s["args"][:k]
                accs = tuple(argument_type(f, s, j) for j in range(k))
                if any(accs in r for r in forms):
                    continue
                untyped = sorted({a for a, acc in zip(sql, accs) if acc is None})
                why = ("no DuckDB type: " + ", ".join(untyped) if untyped
                       else supported(f) or "not emitted")
                gaps.setdefault("%s(%s)" % (nm, ", ".join(sql)), "%s: %s" % (why, f["name"]))
    return gaps

def check_sql_gaps(d, src_dir, rebaseline):
    """Rule 1 of MobilityDB's generation plan, for a binding that is its SQL layer alone: every
    public catalog function with a SQL name is registered, by a generated unit or by hand, or is
    listed in #SQL_GAPS with its reason, an outcome invariant as JMEOS's check_ledger states one
    for Spark and Flink. The surface is each public, non-vendored function's `sqlfn`, less the
    names a registration never carries: a backing-only tag, a type support function
    (#type_support_name), and an aggregate's transition, combine, final, serialize and
    deserialize functions, the plumbing of the aggregate, which is reached under the aggregate's
    own `sqlName` instead. A name is reached under the one DuckDB calls it by (`altSqlName`) too.
    Under a name a registration reaches, a call none answers is a gap of its own (#signature_gaps,
    #aggregate_gaps). The registrations are read off the sources under `src_dir` that the
    build compiles, generated and hand-written alike (#_REGISTRATION)."""
    roles = ("transition", "combine", "final", "serialize", "deserialize")
    plumbing = {a[r]["sqlName"] for a in d.get("aggregates", []) for r in roles if a.get(r)}
    names = defaultdict(list)
    for f in d["functions"]:
        nm = f.get("sqlfn")
        if (f.get("vendored") or f.get("api") != "public" or not nm or f.get("sqlfnBackingOnly")
                or type_support_name(nm) or f.get("sqlAggRole") or nm in plumbing):
            continue
        names[nm].append(f)
    for a in d.get("aggregates", []):
        names.setdefault(a["sqlName"], [])
    reached, texts = set(), []
    for root, _, files in os.walk(src_dir):
        for fn in files:
            if fn.endswith(".cpp"):
                with open(os.path.join(root, fn), errors="ignore") as fh:
                    texts.append(fh.read())
                reached.update(_REGISTRATION.findall(texts[-1]))
    aggs = {a["sqlName"]: a for a in d.get("aggregates", [])}
    # The names DuckDB calls a function or an aggregate by in place of the one MobilityDB gives it
    # (temporalUnnest for unnest, wAvgAgg for wAvg)
    alts = defaultdict(set)
    for nm, fs in names.items():
        alts[nm] = {s["altSqlName"] for f in fs for s in f.get("sqlSignatures") or []
                    if s.get("altSqlName")}
        if nm in aggs and aggs[nm].get("altSqlName"):
            alts[nm].add(aggs[nm]["altSqlName"])
    gaps = {}
    for nm, fs in sorted(names.items()):
        if nm in reached or alts[nm] & reached:
            continue
        if not fs:
            gaps[nm] = "aggregate not emitted: " + aggs[nm]["transition"]["meos"]
            continue
        why = sorted({supported(f) or "not emitted" for f in fs})
        gaps[nm] = ", ".join(why) + ": " + ", ".join(sorted(f["name"] for f in fs))
    unreached = len(gaps)
    gaps.update(aggregate_gaps(d, "\n".join(texts), set(gaps)))
    gaps.update(signature_gaps(d, "\n".join(texts), reached))
    if rebaseline:
        with open(SQL_GAPS, "w") as fh:
            fh.write(SQL_GAPS_HEADER + "".join(f"{nm}\t{gaps[nm]}\n" for nm in sorted(gaps)))
        print(f"sql surface: ledger rewritten, {unreached} of {len(names)} public SQL names unreached, "
              f"{len(gaps) - unreached} calls of the others")
        return
    known = set()
    if os.path.exists(SQL_GAPS):
        with open(SQL_GAPS) as fh:
            known = {ln.split("\t")[0].strip() for ln in fh if ln.strip() and not ln.startswith("#")}
    new, stale = sorted(set(gaps) - known), sorted(known - set(gaps))
    if new or stale:
        if new:
            print(f"FATAL: {len(new)} public SQL call(s) no registration answers and "
                  f"{os.path.basename(SQL_GAPS)} does not list; generate each, or record it with "
                  f"--rebaseline-gaps:", file=sys.stderr)
            for nm in new[:40]:
                print(f"   {nm}\t{gaps[nm]}", file=sys.stderr)
        if stale:
            print(f"FATAL: {len(stale)} call(s) {os.path.basename(SQL_GAPS)} lists are answered or "
                  f"gone; shrink it with --rebaseline-gaps: {', '.join(stale[:40])}",
                  file=sys.stderr)
        sys.exit(1)
    print(f"sql surface: {len(names) - unreached} of {len(names)} public SQL names registered, "
          f"{unreached} in the ledger, with {len(gaps) - unreached} calls of the others")
TEMPORAL_CBASES = {"Temporal", "TInstant", "TSequence", "TSequenceSet"}
def reg_name(nm, f):
    return nm            # canonical always; the g_ coexistence prefix is removed for good
def reg_names(f, sqlfn, aliases, argsig=None):
    """The SQL names a function registers under: its sqlfn, the portable bare
    alias for its operator (the cross-engine RFC dialect), and the operator symbol
    itself so DuckDB exposes the operator like MobilityDB. The doxygen `@`-escape on
    the operator (`\\@>`) is normalized to the bare symbol (`@>`)."""
    op = (f.get("sqlop") or "").replace("\\", "")
    # A backing-only @sqlfn (the shared bbox-topological tag same_bbox/contains_bbox/…,
    # classified in the catalog by MEOS-API) is NOT a deployed SQL name — MobilityDB exposes
    # only the operator's bare portable alias + the operator. Register the public bare name,
    # never the `_bbox` backing tag. (catalog SoT: sqlfnBackingOnly / publicSqlName.)
    names = [] if f.get("sqlfnBackingOnly") else [sqlfn]
    bare = aliases.get(op) if aliases else None
    # The portable aliases name operators over the temporal type families (the catalog's
    # portableAliases.scope.inScopeTypeFamilies), and a set, span or span set is none of them. A
    # function over no temporal operand that states its own public SQL name keeps that name:
    # <-> between two spans is `distance`, while `tDistance`, the alias <-> carries, is declared
    # only over temporal values.
    if bare and names and not any(base(p["canonical"]) in TEMPORAL_CBASES
                                  for p in f.get("params") or []):
        bare = None
    if bare and bare not in names:
        names.append(bare)
    # The operator symbol is registered only when DuckDB can parse it in an operator
    # position. Three things put it out of reach:
    #   - `::`, the cast syntax, which the parser reads as a cast to a type and never as a
    #     call; a function under that name is one no query reaches;
    #   - a name containing '#', which the lexer rejects in any operator position;
    #   - an arity past 2, since operator syntax is unary or binary. MobilityDB binds
    #     such an operator to its OWN 2-argument wrapper (`->` is `tjsonbObjectFieldOpr`,
    #     not the 3-argument `tjsonbObjectField`), so registering the symbol on the wider
    #     function would publish a name no operator syntax reaches.
    # Either way the function stays reachable through its bare name.
    wide = argsig is not None and len([x for x in argsig.strip("{}").split(",") if x.strip()]) > 2
    if op and op != "::" and "#" not in op and not wide and op not in names:
        names.append(op)
    return names

# Output organization mirrors the canonical generator family (JMEOS FunctionsGenerator /
# Spark codegen_spark_udfs.py): every emitted body + registration is bucketed by its
# doxygen @ingroup GROUP, so a function lands in the same place across tools and the
# surface is browseable by the MEOS reference-manual structure. GReg captures the group
# of every appended line WITHOUT touching the 20 per-shape append call-sites — STATE["grp"]
# is set once per emitted function at the top of each emission loop.
STATE = {"grp": "meos_ungrouped"}

# How many translation units the UDF surface is emitted as. Fixed rather than derived so the
# file list in CMakeLists.txt is stable across regenerations; raising it costs nothing but a
# CMake line, and past the core count of the build machine it buys nothing.
GENERATED_CHUNKS = 16
# The whole emitted surface, for the post-generation invariants -- which read what was WRITTEN
# rather than what was intended, and so have to see every unit.
GENERATED_TEXT = []
# The text every unit opens with, up to its anonymous namespace: the includes and the marshalling
# helpers, which #gen_aggregates opens its own unit with as well.
PREAMBLE = []
class GReg:
    """A list whose .append() also records the current @ingroup group (STATE['grp'])."""
    def __init__(self): self.items = []          # list of (group, line)
    def append(self, line): self.items.append((STATE["grp"], line))
    def by_group(self):
        d = defaultdict(list)
        for g, line in self.items: d[g].append(line)
        return d
    def __len__(self): return len(self.items)

# ---- Temporal constructor / transform NAME FAMILY (per-sqlName over the core types) ----
# One base-type-generic MEOS wrapper backs a per-type SQL name FAMILY: temporal_as_tinstant is
# exposed as tintInst/tbigintInst/.../ttextInst, tsequence_make as tintSeq/..., etc. The catalog
# sqlSignatures carry each overload's own `sqlName`, so the generator registers every core-type name
# from the catalog rather than the single representative. Scoped to the 5 CORE
# types (TemporalTypes::AllTypes) — the geo/cbuffer constructors live in their own family files, so
# emitting them here would double-register. This self-contained path (like the NxN `ga` path) REPLACES
# the hand loop in src/temporal/temporal.cpp; the hand loop is deleted in the same wave to avoid a
# bare-name collision. tsequenceset_make_gaps is NOT included yet (needs DuckDB->MEOS Interval
# marshalling; absent from the hand loop today, so deferring it is a pure follow-on, no regression).
CORE_CTOR_ACC = {
    "tint": "TemporalTypes::tint()", "tbigint": "TemporalTypes::tbigint()",
    "tbool": "TemporalTypes::tbool()", "tfloat": "TemporalTypes::tfloat()",
    "ttext": "TemporalTypes::ttext()",
    "tgeompoint": "TgeompointType::tgeompoint()",
    "tgeogpoint": "TgeogpointType::tgeogpoint()",
}
TEMPORAL_CTOR = {
    "temporal_as_tinstant":     "to_inst",     # <t>Inst(<t>)
    "temporal_as_tsequence":    "to_seq",      # <t>Seq(<t>[, text interp])
    "temporal_as_tsequenceset": "to_seqset",   # <t>SeqSet(<t>[, text interp])
    "tsequence_make":           "make_seq",    # <t>Seq(<t>[][, text, bool, bool])
    "tsequenceset_make":        "make_seqset", # <t>SeqSet(<t>[])
    "tsequenceset_make_gaps":   "make_gaps",   # <t>SeqSetGaps(<t>[][, interval maxt, float maxdist, text])
    "temporal_from_hexwkb":     "from_hexwkb", # <t>FromHexWKB(text)
}
def shape_temporal_ctor(f):
    """The kind of #TEMPORAL_CTOR a public function is; an internal one (temporal_from_mfjson,
    behind the typed public readers tintFromMFJSON .. ts2cellFromMFJSON) is not bound, as
    #supported rejects it."""
    return TEMPORAL_CTOR.get(f["name"]) if f.get("api") == "public" else None

def ctor_arg_slot(a, acc):
    """A catalog SQL arg type -> the DuckDB LogicalType slot for a constructor overload."""
    if a.endswith("[]"): return f"LogicalType::LIST({acc})"
    if a == "text":      return "LogicalType::VARCHAR"
    if a == "boolean":   return "LogicalType::BOOLEAN"
    if a == "interval":  return "LogicalType::INTERVAL"
    if a == "float":     return "LogicalType::DOUBLE"
    return acc                                  # the temporal operand itself

# The Gen_<fn> body per kind. The transforms
# read an optional VARCHAR interp from data[1]; the array makes marshal the LIST child into a fresh
# Temporal** (ListToTemporalArr), reinterpret to TInstant**/TSequence**, call the MEOS kernel, and
# free. Without an interpolation the array makes take the default of the instants' type, linear
# where it supports one and step otherwise, the SQL default each signature declares.
_CTOR_BODY = {
  "to_inst":
    "static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
    "    EnsureMeosThreadInitialized();\n"
    "    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
    "        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
    "            Temporal *t = BlobToTemporal(in);\n"
    "            Temporal *r = (Temporal *) temporal_as_tinstant(t);\n"
    "            free(t);\n"
    "            return TemporalToBlobN(result, r, mask, idx);\n"
    "        }});\n"
    "}}\n",
  "to_seq":     None,   # filled below (shares the transform template)
  "to_seqset":  None,
  "make_seq":
    "static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
    "    EnsureMeosThreadInitialized();\n"
    "    auto rc = args.size();\n"
    "    auto &arr = args.data[0]; arr.Flatten(rc);\n"
    "    auto &child = ListVector::GetEntry(arr);\n"
    "    child.Flatten(ListVector::GetListSize(arr));\n"
    "    interpType interp = INTERP_NONE;\n"
    "    bool lower_inc = true, upper_inc = true;\n"
    "    if (args.ColumnCount() > 1) {{ auto &c = args.data[1]; c.Flatten(rc); Value v = c.GetValue(0); if (!v.IsNull()) interp = interptype_from_string(v.ToString().c_str()); }}\n"
    "    if (args.ColumnCount() > 2) {{ auto &c = args.data[2]; c.Flatten(rc); Value v = c.GetValue(0); if (!v.IsNull()) lower_inc = v.GetValue<bool>(); }}\n"
    "    if (args.ColumnCount() > 3) {{ auto &c = args.data[3]; c.Flatten(rc); Value v = c.GetValue(0); if (!v.IsNull()) upper_inc = v.GetValue<bool>(); }}\n"
    "    UnaryExecutor::ExecuteWithNulls<list_entry_t, string_t>(arr, result, rc,\n"
    "        [&](list_entry_t le, ValidityMask &mask, idx_t idx) -> string_t {{\n"
    "            int n = 0;\n"
    "            const Temporal **a = ListToTemporalArr(child, le, &n);\n"
    "            interpType ip = interp != INTERP_NONE ? interp :\n"
    "                (n > 0 && temptype_supports_linear((MeosType) a[0]->temptype) ? LINEAR : STEP);\n"
    "            TSequence *seq = tsequence_make((TInstant **) a, n, lower_inc, upper_inc, ip, true);\n"
    "            string_t out = TemporalToBlobN(result, (Temporal *) seq, mask, idx);\n"
    "            FreeTemporalArr(a, n);\n"
    "            return out;\n"
    "        }});\n"
    "}}\n",
  "make_seqset":
    "static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
    "    EnsureMeosThreadInitialized();\n"
    "    auto rc = args.size();\n"
    "    auto &arr = args.data[0]; arr.Flatten(rc);\n"
    "    auto &child = ListVector::GetEntry(arr);\n"
    "    child.Flatten(ListVector::GetListSize(arr));\n"
    "    UnaryExecutor::ExecuteWithNulls<list_entry_t, string_t>(arr, result, rc,\n"
    "        [&](list_entry_t le, ValidityMask &mask, idx_t idx) -> string_t {{\n"
    "            int n = 0;\n"
    "            const Temporal **a = ListToTemporalArr(child, le, &n);\n"
    "            TSequenceSet *ss = tsequenceset_make((TSequence **) a, n, true);\n"
    "            string_t out = TemporalToBlobN(result, (Temporal *) ss, mask, idx);\n"
    "            FreeTemporalArr(a, n);\n"
    "            return out;\n"
    "        }});\n"
    "}}\n",
  # <t>SeqSetGaps(<t>[][, interval maxt, float maxdist, text interp]): split the array of instants
  # into sequences at temporal gaps > maxt and/or value gaps > maxdist. Optional args mirror the PG
  # wrapper defaults (maxdist -1.0 = ignore value gaps, maxt NULL = ignore time gaps, interp default
  # from the instants' type); the per-type arg subset (bool/text: only maxt; float: adds a text interp) comes
  # from the catalog signatures, so the same body serves every callable arity.
  "make_gaps":
    "static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
    "    EnsureMeosThreadInitialized();\n"
    "    auto rc = args.size();\n"
    "    auto &arr = args.data[0]; arr.Flatten(rc);\n"
    "    auto &child = ListVector::GetEntry(arr);\n"
    "    child.Flatten(ListVector::GetListSize(arr));\n"
    "    interpType interp = INTERP_NONE;\n"
    "    MeosInterval maxt_val; bool has_maxt = false; double maxdist = -1.0;\n"
    "    if (args.ColumnCount() > 1) {{ auto &c = args.data[1]; c.Flatten(rc); Value v = c.GetValue(0); if (!v.IsNull()) {{ maxt_val = IntervaltToInterval(v.GetValue<interval_t>()); has_maxt = true; }} }}\n"
    "    if (args.ColumnCount() > 2) {{ auto &c = args.data[2]; c.Flatten(rc); Value v = c.GetValue(0); if (!v.IsNull()) maxdist = v.GetValue<double>(); }}\n"
    "    if (args.ColumnCount() > 3) {{ auto &c = args.data[3]; c.Flatten(rc); Value v = c.GetValue(0); if (!v.IsNull()) interp = interptype_from_string(v.ToString().c_str()); }}\n"
    "    const MeosInterval *maxt = has_maxt ? &maxt_val : NULL;\n"
    "    UnaryExecutor::ExecuteWithNulls<list_entry_t, string_t>(arr, result, rc,\n"
    "        [&](list_entry_t le, ValidityMask &mask, idx_t idx) -> string_t {{\n"
    "            int n = 0;\n"
    "            const Temporal **a = ListToTemporalArr(child, le, &n);\n"
    "            interpType ip = interp != INTERP_NONE ? interp :\n"
    "                (n > 0 && temptype_supports_linear((MeosType) a[0]->temptype) ? LINEAR : STEP);\n"
    "            TSequenceSet *ss = tsequenceset_make_gaps((TInstant **) a, n, ip, maxt, maxdist);\n"
    "            string_t out = TemporalToBlobN(result, (Temporal *) ss, mask, idx);\n"
    "            FreeTemporalArr(a, n);\n"
    "            return out;\n"
    "        }});\n"
    "}}\n",
  # <t>FromHexWKB(text): parse a hex-encoded WKB string into a temporal. The WKB is
  # self-describing, so the kernel needs no temptype.
  "from_hexwkb":
    "static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
    "    EnsureMeosThreadInitialized();\n"
    "    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
    "        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
    "            Temporal *r = temporal_from_hexwkb(in.GetString().c_str());\n"
    "            return TemporalToBlobN(result, r, mask, idx);\n"
    "        }});\n"
    "}}\n",
}
_CTOR_TRANSFORM = (
    "static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
    "    EnsureMeosThreadInitialized();\n"
    "    interpType interp = INTERP_NONE;\n"
    "    if (args.ColumnCount() > 1) {{ auto &c = args.data[1]; c.Flatten(args.size()); Value v = c.GetValue(0); if (!v.IsNull()) interp = interptype_from_string(v.ToString().c_str()); }}\n"
    "    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
    "        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
    "            Temporal *t = BlobToTemporal(in);\n"
    "            Temporal *r = (Temporal *) {meos}(t, interp);\n"
    "            free(t);\n"
    "            return TemporalToBlobN(result, r, mask, idx);\n"
    "        }});\n"
    "}}\n")
def emit_temporal_ctor(f, kind):
    fn = f["name"]
    if kind == "to_seq":
        return _CTOR_TRANSFORM.format(fn=fn, meos="temporal_as_tsequence")
    if kind == "to_seqset":
        return _CTOR_TRANSFORM.format(fn=fn, meos="temporal_as_tsequenceset")
    return _CTOR_BODY[kind].format(fn=fn)

# ---- Temporal constructors from a base value and a time value ----
# tint(integer, timestamptz), tfloat(float, tstzspan, text), tgeompoint(geometry, tstzspanset, text),
# tpcpoint(pcpoint, tstzset), ...: a retired group's public function over a base value and a
# timestamp, a set, a span or a span set, with an interpolation past them, answering a temporal
# value. Each signature MobilityDB declares registers under its own name, argument types and
# result, with the shorter form its trailing default allows.
TIME_OPERAND = {  # C base of the time operand -> (C++ local of its vector, marshal of `a2`, freed)
    "TimestampTz": ("timestamp_tz_t", "DuckDBToMeosTimestamp(a2).value", False),
    "Set":         ("string_t", "BlobToSet(a2)", True),
    "Span":        ("string_t", "BlobToSpan(a2)", True),
    "SpanSet":     ("string_t", "BlobToSpanSet(a2)", True),
}
def base_operand(p, sqlt):
    """(DuckDB type, C++ local of its vector, marshal of `a2`, freed) of the base value of a
    temporal constructor, `sqlt` the SQL type the signature declares for it; None otherwise. A
    geography is the DuckDB GEOMETRY read as geodetic, as MobilityDB's geography input is."""
    b, n = base(p["canonical"]), norm(p["canonical"])
    if "*" not in n and b in SCALAR_ARG and b != "TimestampTz":
        d = SQL_BASE_TO_DUCK.get(sqlt)
        return (d, SCALAR_ARG[b][1], "a2", False) if d else None
    if n.count("*") != 1:
        return None
    if b == "text" and sqlt == "text":
        return ("LogicalType::VARCHAR", "string_t", "MakeText(a2)", True)
    if b == "GSERIALIZED" and sqlt.startswith(("geometry", "geography")):
        # a geometry takes the SRID its type states, which the caller puts in place of CRS
        # (GeometryCrsSrid, 0 when the type states none)
        geog = sqlt.startswith("geography")
        return ("MobilityDuckGeometryType()", "string_t",
                "GeogFromGeometry(a2)" if geog else "GeometryToGSerialized(a2, CRS)", True)
    if b in PTR_IN and PTR_IN[b][0] != "MD_TEMPORAL":
        return (PTR_IN[b][0], "string_t", PTR_IN[b][1] % "a2", True)
    return None

def shape_temporal_from_base(f):
    """A retired group's public constructor of a temporal value from a base value and a time
    value: [(the registered name, [DuckDB argument types], the result accessor, the marshal of the
    base value)] per callable form, with the marshal of the time value and whether the C function
    reads the interpolation; None for any other function. A geometry and a geography reach one C
    function (tgeoinst_make backs tgeometry and tgeography) and differ in their marshal. A signature
    whose interpolation the C function does not read (tpcpoint(pcpoint, tstzspan, text), over
    tpcpointseq_from_base_tstzspan, which constructs the step sequence) reads the text and refuses
    any other interpolation than its default."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    if rb not in ("TInstant", "TSequence", "TSequenceSet") or rn.count("*") != 1:
        return None
    ps = f.get("params") or []
    if len(ps) not in (2, 3):
        return None
    tb, tn = base(ps[1]["canonical"]), norm(ps[1]["canonical"])
    if tb not in TIME_OPERAND or tn.count("*") != (0 if tb == "TimestampTz" else 1):
        return None
    has_interp = len(ps) == 3
    if has_interp and (base(ps[2]["canonical"]) != "interpType" or "*" in norm(ps[2]["canonical"])):
        return None
    sigs = f.get("sqlSignatures") or []
    if not sigs:
        return None
    forms = []
    for s in sigs:
        args, defs = s.get("args") or [], s.get("argDefaults") or []
        if len(args) not in (2, 3) or s.get("ret") not in SIG_TEMPORAL_ACC:
            return None
        if len(args) == 3 and args[2] != "text":
            return None
        if len(args) == 2 and has_interp:
            return None
        v = base_operand(ps[0], args[0])
        t = ctor_duck_type(args[1])
        if v is None or t is None:
            return None
        dflt = defs[2] if len(args) == 3 and len(defs) == 3 else None
        if len(args) == 3 and dflt is None and not has_interp:
            return None
        name = s.get("sqlName") or f["sqlfn"]
        acc = SIG_TEMPORAL_ACC[s["ret"]]
        forms.append((name, [v[0], t], acc, v))
        if len(args) == 3:
            forms.append((name, [v[0], t, "LogicalType::VARCHAR"], acc, v))
    return (forms, TIME_OPERAND[tb], has_interp)

def from_base_suffix(value):
    """The suffix of the body #emit_temporal_from_base writes for a base value marshal: none for
    the plain one, `_geog` for the geography read from a DuckDB GEOMETRY."""
    return "_geog" if value[2].startswith("GeogFromGeometry") else ""

def emit_temporal_from_base(f, value, time_, has_interp):
    """The body of #shape_temporal_from_base: each argument read per row, the operands decoded
    and freed after the call, the interpolation read from its text where the call states it and
    from its SQL default otherwise. One body serves every form, as #emit_temporal_ctor's do: a
    signature's default reaches the body as the third column's absence."""
    name = f["name"]
    sigs = f.get("sqlSignatures") or []
    dflt = next((s["argDefaults"][2] for s in sigs
                 if len(s.get("args") or []) == 3 and len(s.get("argDefaults") or []) == 3), None)
    dlit = str(dflt).strip().strip("'") if dflt is not None else None
    L = [f"static void Gen_{name}{from_base_suffix(value)}(DataChunk &args, ExpressionState &, "
         "Vector &result) {",
         "    EnsureMeosThreadInitialized();",
         "    const idx_t rows = args.size();",
         "    const idx_t ncol = args.ColumnCount();",
         "    for (idx_t c = 0; c < ncol; c++) args.data[c].Flatten(rows);",
         f"    auto in0 = FlatVector::GetData<{value[1]}>(args.data[0]);",
         f"    auto in1 = FlatVector::GetData<{time_[0]}>(args.data[1]);",
         "    auto in2 = ncol > 2 ? FlatVector::GetData<string_t>(args.data[2]) : nullptr;",
         "    auto out = FlatVector::GetData<string_t>(result);",
         "    auto &outv = FlatVector::Validity(result);",
         "    for (idx_t i = 0; i < rows; i++) {",
         "        bool valid = true;",
         "        for (idx_t c = 0; c < ncol; c++)",
         "            if (!FlatVector::Validity(args.data[c]).RowIsValid(i)) { valid = false; break; }",
         "        if (!valid) { outv.SetInvalid(i); continue; }"]
    call = []
    if dlit is not None:
        L.append(f'        interpType interp = in2 ? interptype_from_string(in2[i].GetString().c_str())'
                 f' : interptype_from_string("{dlit}");')
        if not has_interp:
            L += [f'        if (interp != interptype_from_string("{dlit}"))',
                  f'            throw NotImplementedException("{f["sqlfn"]} constructs the {dlit} '
                  f'interpolation only");']
    if "CRS" in value[2]:
        # the SRID the type of the geometry states (#base_operand)
        L.insert(L.index("    auto out = FlatVector::GetData<string_t>(result);"),
                 "    const int32_t crs0 = GeometryCrsSrid(args.data[0].GetType());")
    L.append(f"        auto v0 = {value[2].replace('a2', 'in0[i]').replace('CRS', 'crs0')};")
    L.append(f"        auto v1 = {time_[1].replace('a2', 'in1[i]')};")
    call = ["v0", "v1"] + (["interp"] if has_interp else [])
    L.append(f"        Temporal *r = (Temporal *) {name}({', '.join(call)});")
    if value[3]:
        L.append(f"        {release_of(value[2])}(v0);")
    if time_[2]:
        L.append(f"        {release_of(time_[1])}(v1);")
    L += ["        if (!r) { outv.SetInvalid(i); continue; }",
          "        out[i] = TemporalToBlob(result, r);",
          "    }",
          "}"]
    return "\n".join(L) + "\n"

# ---- Set/Span/SpanSet FromHexWKB parsers (per-element-type NAME FAMILY) ----
# The base-type-generic MEOS wrappers set_from_hexwkb/span_from_hexwkb/spanset_from_hexwkb back a
# per-element-type SQL name family (intsetFromHexWKB, intspanFromHexWKB, ...). Same shape as the
# temporal from_hexwkb: a NUL-terminated hex string parses into the container, marshalled to a BLOB.
# The WKB is self-describing, so the kernel needs no element type. Core element types only; the
# spatial set elements (geo/cbuffer/npoint/...) are registered in their own family files once their
# Duck set type lands.
CONTAINER_FROM_HEXWKB = {
    "set_from_hexwkb":     "Set",
    "span_from_hexwkb":    "Span",
    "spanset_from_hexwkb": "SpanSet",
}
CONTAINER_FROMHEX_ACC = {**SET_TYPES, **GEO_SET_TYPES, **SQL_CONTAINER_ACC}
_CFH_SERIALIZE = {
    "Set":     "            return SetToBlobN(result, r, mask, idx);\n",
    "Span":    "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
               "            return SpanToBlob(result, r);\n",
    "SpanSet": "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
               "            return SpanSetToBlob(result, r);\n",
    "TBox":    "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
               "            return TboxToBlob(result, r);\n",
    "STBox":   "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
               "            return StboxToBlob(result, r);\n",
    "Temporal": "            return TemporalToBlobN(result, r, mask, idx);\n",
}
# The readers and writers of a temporal value take the arms of the containers: its text, MF-JSON
# and WKB readers (tint_in, tgeompoint_from_mfjson, temporal_from_wkb) answer it from a C string
# or from bytes, its WKB writers (temporal_as_wkb, tspatial_as_ewkb, tspatial_as_hexewkb) write it
# with the variant its endian names, registered over the temporal types each signature declares.
# The decoder extends #CONT_BLOBTO and the accessors #CONTAINER_FROMHEX_ACC with the temporal
# entries of #SIG_TEMPORAL_ACC.
IO_BLOBTO = {**CONT_BLOBTO, "Temporal": "BlobToTemporal"}
def io_acc(cont):
    """The SQL type -> DuckDB accessor map a reader or writer of `cont` registers over: the one of
    #CONTAINER_FROMHEX_ACC, or #SIG_TEMPORAL_ACC for a temporal value."""
    return SIG_TEMPORAL_ACC if cont == "Temporal" else CONTAINER_FROMHEX_ACC
def type_input(f):
    """(type, DuckDB accessor) when f is the input function of a type this surface registers, the
    public function reading it from one C string that the catalog marks as the type's input
    (#INPUT_OF: intspan_in, tgeompoint_in, cbuffer_in), else None. A container or a temporal value is typed through #io_acc, a
    base value through the accessor its #PTR_RET entry names, which names the type itself
    (CbufferTypes::cbuffer())."""
    if f.get("api") != "public":
        return None
    ps = f.get("params") or []
    if len(ps) != 1 or norm(ps[0]["canonical"]) != "char *":
        return None
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    if not rn.endswith("*") or "const" in f["returnType"]["canonical"]:
        return None
    for t in INPUT_OF.get(f["name"], []):
        acc = reader_acc(rb, t)
        if acc:
            return (t, acc)
    return None

def base_value_acc(rb, t):
    """The DuckDB accessor of the base value `rb` (Cbuffer) when it is the type `t` (cbuffer), the
    one its #PTR_RET entry names; None otherwise."""
    acc = (PTR_RET.get(rb) or (None,))[0]
    return acc if acc and re.search(r'::%s\(\)$' % re.escape(t), acc) else None

def reader_acc(cont, t):
    """The DuckDB accessor a reader answering `cont` as the SQL type `t` registers its result as:
    the one #io_acc gives a container or a temporal value, the one #base_value_acc gives a base
    value (cbufferFromText, cbufferFromBinary answering a cbuffer)."""
    return io_acc(cont).get(t) if cont in IO_BLOBTO else base_value_acc(cont, t)

def cfh_serialize(cont):
    """The lines serializing the result `r` of a reader answering `cont`: the container or
    temporal arm of #_CFH_SERIALIZE, or a base value (cbuffer_in) serialized as #PTR_RET states
    it, NULL for no value."""
    return _CFH_SERIALIZE.get(cont) or (
        "            if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
        "            return %s;\n" % (PTR_RET[cont][1] % "r"))

def container_from_text(f):
    """The container a retired group's public parser answers from one C string, the shape the
    names of #CONTAINER_FROM_HEXWKB share (set_from_hexwkb, intsetFromHexWKB), derived instead
    of named, so the typed parsers (intset_in, intsetFromText) take #emit_container_from_hexwkb
    too: Set, Span, SpanSet, a box or a temporal value; and the input function of every type
    (#type_input), retired or not, which answers the function form of its cast; None
    otherwise."""
    if f.get("api") != "public" or not f.get("sqlfn"):
        return None
    ps = f.get("params") or []
    if len(ps) != 1 or norm(ps[0]["canonical"]) != "char *":
        return None
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    if type_input(f):
        return rb
    if not retired(f) or rb not in IO_BLOBTO or not rn.endswith("*") \
            or "const" in f["returnType"]["canonical"]:
        return None
    return rb

def emit_container_from_hexwkb(f, cont):
    fn = f["name"]
    ser = cfh_serialize(cont)
    return ("static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            "    EnsureMeosThreadInitialized();\n"
            "    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
            "        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            "            {cont} *r = {fn}(in.GetString().c_str());\n"
            "{ser}"
            "        }});\n"
            "}}\n").format(fn=fn, cont=cont, ser=ser)

def container_wkb(f):
    """(kind, container) for a retired group's container writer, (const <C> *, uint8_t variant,
    size_t *size) answering WKB bytes (set_as_wkb, asBinary) or hex (set_as_hexwkb, asHexWKB),
    kind "bin" or "hex"; None otherwise."""
    if not retired(f) or f.get("api") != "public":
        return None
    ps = [p for p in f.get("params") or [] if norm(p["canonical"]) != "size_t *"]
    if len(ps) != 2 or base(ps[0]["canonical"]) not in IO_BLOBTO or norm(ps[1]["canonical"]) != "uint8_t":
        return None
    rn = norm(f["returnType"]["canonical"])
    kind = {"uint8_t *": "bin", "char *": "hex"}.get(rn)
    return (kind, base(ps[0]["canonical"])) if kind else None

def emit_container_wkb(f, kind, cont):
    """The writer of #container_wkb: one body serves the call without
    the endian and the call with it, the endian read by wkb_variant_from_endian (the reader of
    the variant, ENUM_READER), the bytes or the hex copied out and freed."""
    fn = f["name"]
    blobto = IO_BLOBTO[cont]
    if kind == "bin":
        rty, give = "uint8_t", "StringVector::AddStringOrBlob(result, (const char *) w, sz)"
    else:
        rty, give = "char", "StringVector::AddString(result, w)"
    body = ("                {cont} *x = {blobto}(in);\n"
            "                size_t sz = 0;\n"
            "                {rty} *w = {fn}(x, {variant}, &sz);\n"
            "                free(x);\n"
            "                if (!w) {{ mask.SetInvalid(idx); return string_t(); }}\n"
            "                string_t out = {give};\n"
            f"                {RELEASE}(w);\n"
            "                return out;\n")
    two = body.format(cont=cont, blobto=blobto, rty=rty, fn=fn, give=give,
                      variant="wkb_variant_from_endian(endian.GetString().c_str())")
    one = body.format(cont=cont, blobto=blobto, rty=rty, fn=fn, give=give,
                      variant="wkb_variant_from_endian(\"\")")
    return ("static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            "    EnsureMeosThreadInitialized();\n"
            "    if (args.ColumnCount() > 1) {{\n"
            "        BinaryExecutor::ExecuteWithNulls<string_t, string_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
            "            [&](string_t in, string_t endian, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            "{two}"
            "            }});\n"
            "    }} else {{\n"
            "        UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
            "            [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            "{one}"
            "            }});\n"
            "    }}\n"
            "}}\n").format(fn=fn, two=two, one=one)

def container_from_wkb(f):
    """The container, temporal value or base value a retired group's reader answers from WKB
    bytes, (const uint8_t *, size_t) (set_from_wkb, intsetFromBinary, cbuffer_from_wkb), as
    #container_from_text answers one from a C string; None otherwise."""
    if not retired(f) or f.get("api") != "public":
        return None
    ps = f.get("params") or []
    if len(ps) != 2 or norm(ps[0]["canonical"]) != "uint8_t *" or norm(ps[1]["canonical"]) != "size_t":
        return None
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    if (rb not in IO_BLOBTO and rb not in PTR_RET) or not rn.endswith("*") \
            or "const" in f["returnType"]["canonical"]:
        return None
    return rb

def emit_container_from_wkb(f, cont):
    """The reader of #container_from_wkb, the bytes read as #emit_container_from_hexwkb reads its
    string, the result serialized as it serializes one."""
    fn = f["name"]
    return ("static void Gen_{fn}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            "    EnsureMeosThreadInitialized();\n"
            "    UnaryExecutor::ExecuteWithNulls<string_t, string_t>(args.data[0], result, args.size(),\n"
            "        [&](string_t in, ValidityMask &mask, idx_t idx) -> string_t {{\n"
            "            {cont} *r = {fn}((const uint8_t *) in.GetData(), (size_t) in.GetSize());\n"
            "{ser}"
            "        }});\n"
            "}}\n").format(fn=fn, cont=cont, ser=cfh_serialize(cont))

def prefilter_signature(f):
    """(DuckDB argument types, DuckDB result type, whether the geometry operand is a geography) of
    the first signature the catalog declares for `f` whose every type names a registered type: a
    geometry or geography, a set or a cell (#ctor_duck_type), a temporal (SIG_TEMPORAL_ACC) or a
    boolean; None when it declares none."""
    acc = lambda t: (ctor_duck_type(t) or SIG_TEMPORAL_ACC.get(t)
                     or ("LogicalType::BOOLEAN" if t == "boolean" else None))
    for s in f.get("sqlSignatures") or []:
        args = [acc(t) for t in s.get("args") or []]
        ret = acc(s.get("ret") or "")
        if args and all(args) and ret:
            return args, ret, "geography" in s["args"]
    return None

def shape_cell_prefilter(f):
    """The cell-set prefilter shapes the generic paths miss, for every cell family alike, keyed on
    the C shape and typed by the function's declared signature (#prefilter_signature):
      - (GSERIALIZED*, int) -> Set*: the cells covering a geometry or a geography
        (geoToH3Set, geoToQuadbinSet, geoToS2Set). The generic arg_type has no
        GSERIALIZED marshaller, and the geo-temporal path (shape_geo_temporal) sources the SRID
        from a temporal argument these lack.
      - (GSERIALIZED*, int) -> uint64_t: the one cell of a geometry, the same marshalling with a
        UBIGINT-backed cell result.
      - (Set*, Temporal*) -> int and its (Temporal*, Set*) mirror: eEqual of a cell set and a
        temporal cell, the trip-in-cells prefilter, an `int` tri-state (ret < 0 -> SQL NULL) that
        shape_set does not match (it keys on (Set, scalar) and (Set, Set)).
    Returns (kind, argument types, result type, geography) or None."""
    if not f.get("sqlfn"):
        return None
    # geoToH3Set is rejected by supported() ONLY on its GSERIALIZED arg (marshalled here);
    # geoToH3Cell ONLY on its scalar uint64_t return (marshalled here into
    # h3index/UBIGINT); the cell-vs-temporal comparisons ONLY on their uint64_t scalar arg
    # (marshalled here, same convention); eEq(h3indexset,th3index) passes
    # supported() outright. Any OTHER unsupported reason -> skip.
    sup = supported(f)
    if sup is not None and "GSERIALIZED" not in sup and sup not in ("ret:uint64_t", "arg:uint64_t"):
        return None
    ins, out = classify(f)
    if out is not None or len(ins) != 2:
        return None
    b0, b1 = base(ins[0]["canonical"]), base(ins[1]["canonical"])
    rb, rn = base(f["returnType"]["canonical"]), norm(f["returnType"]["canonical"])
    ptr = lambda p: norm(p["canonical"]).endswith("*")
    # The resolution is a 32-bit integer however MEOS spells it (`int` or the `int32` of the
    # SQL-exposed integer convention), which #norm reads as the one key int32_t.
    kind = None
    if (b0 == "GSERIALIZED" and ptr(ins[0]) and b1 == "int32_t"
            and "*" not in norm(ins[1]["canonical"])):
        if rb == "Set" and rn.endswith("*"):
            kind = "geo2set"
        elif rb == "uint64_t" and "*" not in rn:
            kind = "geo2scalar"
    elif (ptr(ins[0]) and ptr(ins[1]) and {b0, b1} == {"Set", "Temporal"}
            and rb == "int32_t" and "*" not in rn):
        kind = "settemp_ebool" if b0 == "Set" else "tempset_ebool"
    # The cell-vs-temporal comparisons belong to the GENERIC binary shape, which reaches
    # them now that `arg_type` resolves a by-value cell id from the function's own scope.
    # Claiming them here too emits a second body under the same name, and the compiler is
    # what says so: `redefinition of Gen_ever_eq_h3index_th3index`.
    if kind is None:
        return None
    sig = prefilter_signature(f)
    return (kind,) + sig if sig else None

def emit_cell_prefilter(f, kind, geog):
    name = f["name"]
    # a geography is the DuckDB GEOMETRY read as geodetic, as #base_operand reads one; a geometry
    # takes the SRID its type states, else WGS84, the system every cell grid is defined in
    gs = ("GeogFromGeometry(in_g)" if geog
          else "GeometryToGSerialized(in_g, crs_g ? crs_g : 4326)")
    crs = ("" if geog else
           "    const int32_t crs_g = GeometryCrsSrid(args.data[0].GetType());\n")
    if kind == "geo2set":   # (geometry or geography, int) -> cell set
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"{crs}"
                f"    BinaryExecutor::Execute<string_t, int32_t, string_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in_g, int32_t res) {{\n"
                f"            GSERIALIZED *gs = {gs};\n"
                f"            Set *r = {name}(gs, res);\n"
                f"            {RELEASE}(gs);\n"
                f"            return SetToBlob(result, r);\n"
                f"        }});\n}}\n")
    if kind == "geo2scalar":   # (geometry or geography, int) -> cell (UBIGINT)
        return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
                f"    EnsureMeosThreadInitialized();\n"
                f"{crs}"
                f"    BinaryExecutor::Execute<string_t, int32_t, uint64_t>(args.data[0], args.data[1], result, args.size(),\n"
                f"        [&](string_t in_g, int32_t res) {{\n"
                f"            GSERIALIZED *gs = {gs};\n"
                f"            uint64_t r = {name}(gs, res);\n"
                f"            {RELEASE}(gs);\n"
                f"            return r;\n"
                f"        }});\n}}\n")
    # (cell set, temporal cell) or its mirror -> int tri-state -> nullable BOOLEAN
    first, second = ("in_s", "in_t") if kind == "settemp_ebool" else ("in_t", "in_s")
    call = "s, t" if kind == "settemp_ebool" else "t, s"
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    BinaryExecutor::ExecuteWithNulls<string_t, string_t, bool>(args.data[0], args.data[1], result, args.size(),\n"
            f"        [&](string_t {first}, string_t {second}, ValidityMask &mask, idx_t idx) {{\n"
            f"            Set *s = BlobToSet(in_s);\n"
            f"            Temporal *t = BlobToTemporal(in_t);\n"
            f"            int r = {name}({call});\n"
            f"            free(s); free(t);\n"
            f"            if (r < 0) {{ mask.SetInvalid(idx); return false; }}\n"
            f"            return r != 0;\n"
            f"        }});\n}}\n")

def shape_baseval_scalar(f):
    """(BaseValue*)->by-value scalar: the base-value UNARY accessors — a cbuffer/npoint/
    nsegment value in, a scalar out (radius/route/position/SRID/hash/pitch/...). The base
    value is marshalled via BlobTo<Base> (PTR_IN) and freed; registered over the base
    accessor type. Base values are not Temporal/geo, so no other shape catches them.
    Returns (baseCName, retBase) or None."""
    if supported(f) is not None:
        return None
    ins, out = classify(f)
    if out is not None or len(ins) != 1:
        return None
    bb = base(ins[0]["canonical"])
    if bb not in BASEVAL_PTR_IN or not norm(ins[0]["canonical"]).endswith("*"):
        return None
    rb = base(f["returnType"]["canonical"]); rn = norm(f["returnType"]["canonical"])
    # a cell id the signature declares (quadbin(raquet)) is its cell type, which #shape_sig_call
    # reads from the signature, not the unsigned integer of its C type
    if rb in CELL_UINT and f.get("sqlReturnType") in CELL_SQL:
        return None
    if rb in BYVAL_RET and "*" not in rn:
        return (bb, rb)
    return None

def emit_baseval_scalar(f, bb, rb):
    name = f["name"]; marshal = PTR_IN[bb][1] % "in"
    cct, rett, rexpr = byval_ret3(rb)
    ex, prm, ann, ret = scalar_exec(f, rett, rexpr)
    return (f"static void Gen_{name}(DataChunk &args, ExpressionState &, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n"
            f"    UnaryExecutor::{ex}<string_t, {rett}>(args.data[0], result, args.size(),\n"
            f"        [&](string_t in{prm}){ann} {{\n"
            f"            {bb} *v = {marshal};\n            {cct} r = {name}(v);\n"
            f"            {release_of(marshal)}(v);\n"
            f"            {ret}\n        }});\n}}\n")

# ---------------- STATIC cell surface: h3index / quadbin / s2cell with no temporal operand ----------------
# A cell index is carried BY VALUE, the eight bytes of an H3Index / Quadbin / S2CellId, which C spells
# `uint64_t` or `unsigned long` and which is equally an ordinary hash seed. The temporal cell surface
# resolves which one a parameter is from the function's registration scope (arg_type), but a static
# function has no temporal operand and so no scope: reg_scope answers None for every `h3_*`,
# `quadbin_*` and `s2cell_*` kernel, and supported() rejects its cell argument. What does state the
# type is the catalog's own sqlSignatures, which spell each position in the SQL type MobilityDB
# declares -- `cellToParent(quadbin, integer)` -- so this shape reads every argument and the result
# from the signature and the C parameter list together, and registers one overload per signature.
# A cell type is a UBIGINT alias, so its vector is uint64_t, the C type of the cell id, read into
# the MEOS call and written back as it is.
CELL_SQL = {_acc_sqlname(v): v for v in CELL_BASEVAL.values()}         # h3index / quadbin / s2cell

def srid_types(cat):
    """The types that carry an SRID, read from the catalog as #catalog_collection_bases reads the
    collection types: a type over which MobilityDB declares SRID(<type>), a temporal type whose
    bounding box (temporalTypes[t].bbox) is one of those, and a spatial set
    (typeRelations.predicates.spatialset_type), whose bounding box is an stbox. A cell set and a
    temporal cell carry the SRID of their box; a cell value carries none, its grid fixing it."""
    decl = {s["args"][0] for f in cat["functions"] for s in f.get("sqlSignatures") or []
            if (s.get("sqlName") or f.get("sqlfn")) == "SRID" and s.get("args")}
    pred = cat["typeRelations"]["predicates"]
    boxed = {t for t, v in cat["temporalTypes"].items() if v.get("bbox") in decl}
    sets = set(pred.get("spatialset_type", [])) if "stbox" in decl else set()
    return decl | boxed | sets

# The spatial types the rule decides, as the catalog classes them (spatial_basetype,
# spatialset_type, tspatial_type), less PostGIS's geometry and geography, whose SRID is their own;
# those of them without an SRID (#srid_types) have none of the E forms of the I/O functions,
# which write and read the SRID: asEWKT, asEWKB, asHexEWKB and <type>FromEWKT, FromEWKB,
# FromHexEWKB.
_PRED = CATALOG["typeRelations"]["predicates"]
NO_SRID_TYPES = ((set(_PRED.get("spatial_basetype", [])) | set(_PRED.get("spatialset_type", []))
                  | set(_PRED.get("tspatial_type", []))) - set(_PRED.get("geo_basetype", []))
                 - srid_types(CATALOG))
_EFORM_WRITER = re.compile(r'^as(?:EWKT|EWKB|HexEWKB)$')
_EFORM_READER = re.compile(r'^(\w+)From(?:EWKT|EWKB|HexEWKB)$')
def no_srid_eform(line):
    """True when the registration `line` is an E form of a type #NO_SRID_TYPES names: a writer
    over it (asEWKT(h3index)), its type the one #_acc_sqlname reads from the first argument, or a
    reader answering it (h3indexFromEWKB). The registration is read as the shape_sig_call pass of
    #main reads one, by the same `ScalarFunction("<name>", {<arguments>}` match."""
    m = re.search(r'ScalarFunction\("([^"]+)", \{([^}]*)\}', line)
    if not m:
        return False
    if _EFORM_WRITER.match(m.group(1)):
        return _acc_sqlname(m.group(2).split(",")[0].strip()) in NO_SRID_TYPES
    r = _EFORM_READER.match(m.group(1))
    return bool(r) and r.group(1) in NO_SRID_TYPES

def static_cell_arg(p, sqlt, i, wide=False):
    """(DuckDB type, executor C++ type, MEOS-call expression, pre-call lines, post-call lines) for
    argument `i`, whose C parameter is `p` and whose declared SQL type is `sqlt`; None if unmappable.
    With `wide`, as #shape_static_retired reads them, a text, a geometry or geography and a base
    value behind a pointer are read as #base_operand reads the base value of a constructor, into a
    local freed after the call."""
    b, n, v = base(p["canonical"]), norm(p["canonical"]), "a%d" % i
    if wide and n.count("*") == 1 and b not in ("Set", "Span", "SpanSet", "char"):
        bo = base_operand(p, sqlt)
        if bo is None:
            return None
        dt, _cpp, marsh, _freed = bo
        loc = "p%d" % i
        return (dt, "string_t", loc, "%s *%s = %s;\n            "
                % (b, loc, marsh.replace("a2", v).replace("CRS", "crs%d" % i)),
                "%s(%s); " % (release_of(marsh), loc))
    if b in CELL_UINT and "*" not in n:
        if sqlt in CELL_SQL:
            return (CELL_SQL[sqlt], "uint64_t", v, "", "")
        if b in SCALAR_ARG:                  # the *_hash_extended seed, a native UBIGINT
            dt, cpp, _ = SCALAR_ARG[b]
            return (dt, cpp, v, "", "")
        return None
    if "*" not in n and b in SCALAR_ARG:
        dt, cpp, ex = SCALAR_ARG[b]
        return (dt, cpp, ex.replace("a2", v), "", "")
    if "*" not in n and b == "uint32_t" and sqlt in SQL_SCALAR_RET:
        # A resolution or tile coordinate: MEOS takes it unsigned, MobilityDB declares it `integer`.
        return (SQL_SCALAR_RET[sqlt], "int32_t", "static_cast<uint32_t>(%s)" % v, "", "")
    if b == "char" and n.count("*") == 1 and sqlt == "text":
        return ("LogicalType::VARCHAR", "string_t", "%s.GetString().c_str()" % v, "", "")
    if b in ("Set", "Span") and n.endswith("*"):
        acc = SET_SIG_ACC.get(sqlt) if b == "Set" else SQL_BASE_TO_DUCK.get(sqlt)
        if not acc:
            return None
        loc = "p%d" % i
        return (acc, "string_t", loc,
                "%s *%s = %s;\n            " % (b, loc, PTR_IN[b][1] % v), "free(%s); " % loc)
    return None

def static_cell_ret(f, sqlr):
    """(DuckDB type, executor C++ type, C type of the MEOS result, return lines, NULL-able) for the
    result of `f` declared as SQL type `sqlr`; None if unmappable."""
    rc = f["returnType"]["canonical"]; b, n = base(rc), norm(rc)
    if b in CELL_UINT and "*" not in n:
        if sqlr in CELL_SQL:
            return (CELL_SQL[sqlr], "uint64_t", "uint64_t", "return r;", False)
        # A bare uint64 that is not a cell is the *_hash_extended value (native unsigned).
        return ("LogicalType::UBIGINT", "uint64_t", "uint64_t", "return r;", False)
    if b == "Set" and n.endswith("*"):
        acc = SET_SIG_ACC.get(sqlr)
        if not acc:
            return None
        return (acc, "string_t", "Set *", "return SetToBlobN(result, r, mask, idx);", True)
    if b == "STBox" and n.endswith("*"):
        return (SQL_BASE_TO_DUCK["stbox"], "string_t", "STBox *",
                "if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
                "            return StboxToBlob(result, r);", True)
    if b == "GSERIALIZED" and n.endswith("*"):
        return ("MobilityDuckGeometryType()", "string_t", "GSERIALIZED *",
                "if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
                "            string_t out = GSerializedToGeometry(r, state, result);\n"
                f"            {RELEASE}(r);\n            return out;", True)
    if b == "char" and n.endswith("*"):
        dt, cct, rett, rexpr = scalar_ret4(f)
        return (dt, rett, cct, "if (!r) { mask.SetInvalid(idx); return string_t(); }\n"
                "            return %s;" % rexpr, True)
    if b in BYVAL_RET and "*" not in n:
        dt, cct, rett, rexpr = scalar_ret4(f)
        guard = no_answer_test(f)
        if guard is not None:
            return (dt, rett, cct, "if (%s) { mask.SetInvalid(idx); return %s(); }\n"
                    "            return %s;" % (guard, rett, rexpr), True)
        return (dt, rett, cct, "return %s;" % rexpr, False)
    return None

def shape_static_cell(f):
    """[(sqlSignature, [arg tuples], ret tuple)] for a static cell function, else None. One entry per
    declared signature the marshalling reaches. A signature of `set` returning a set type is
    skipped: #shape_container_make registers that constructor (`set(h3index)` over
    h3index_to_set), reading the cell id from its UBIGINT-backed vector."""
    if f.get("api") != "public" or not f.get("sqlfn"):
        return None
    if type_support_name(f["sqlfn"]):
        return None
    if reg_scope(f["name"]) is not None or unregistered_family_ref(f["name"]) is not None:
        return None
    ins, out = classify(f)
    if out is not None or not 1 <= len(ins) <= 3:
        return None
    # What makes a function part of the static cell surface is a by-value cell id among its C
    # operands or as its C result. A function over cell SETS alone (set_eq, union_set_set over
    # quadbinset) is a set-family kernel whose body the set loop already emits; claiming it here
    # would emit that body twice.
    byval_cell = lambda c: base(c) in CELL_UINT and "*" not in norm(c)
    if not (any(byval_cell(p["canonical"]) for p in ins) or byval_cell(f["returnType"]["canonical"])):
        return None
    sigs = []
    for s in f.get("sqlSignatures") or []:
        if len(s["args"]) != len(ins):
            continue
        # The C type alone cannot say a uint64 is a cell -- set_hash_extended answers a uint64 hash
        # over a set -- so a position counts only where the signature ALSO declares a cell type.
        if not (any(byval_cell(p["canonical"]) and t in CELL_SQL for p, t in zip(ins, s["args"]))
                or (byval_cell(f["returnType"]["canonical"]) and s["ret"] in CELL_SQL)):
            continue
        if s.get("sqlName", f["sqlfn"]) == "set" and s["ret"] in SET_TYPES:
            continue
        args = [static_cell_arg(p, t, i) for i, (p, t) in enumerate(zip(ins, s["args"]))]
        ret = static_cell_ret(f, s["ret"])
        if ret is None or any(a is None for a in args):
            continue
        sigs.append((s, args, ret))
    return sigs or None

def shape_static_retired(f):
    """[(sqlSignature, [arg tuples], ret tuple)] for a public function of a retired group over no
    temporal value that no other shape emits, one entry per declared signature #static_cell_arg
    (wide) and #static_cell_ret marshal: round(float, integer), set(text), set(cbuffer),
    set(h3index), SRID(geomset), startValue(geomset). #gen_cpp asks it last, of the functions with
    no body yet, so it never takes a function from another shape."""
    if not retired(f) or f.get("api") != "public" or not f.get("sqlfn"):
        return None
    if type_support_name(f["sqlfn"]):
        return None
    if unregistered_family_ref(f["name"]) is not None:
        return None
    ins, out = classify(f)
    if out is not None or not 1 <= len(ins) <= 3:
        return None
    if any(base(p["canonical"]) in TEMPORAL_CBASES for p in ins):
        return None
    # a set read or answered (the sets of the families and of geometries, set(text)), or a
    # function of by-value numbers alone answering a number or a text (round(float, integer),
    # pointCloudSchemaCompression(integer))
    is_set = lambda c: base(c) == "Set" and norm(c).endswith("*")
    byval = lambda c: "*" not in norm(c) and (base(c) in SCALAR_ARG or base(c) in BYVAL_RET)
    is_text = lambda c: base(c) == "char" and norm(c).endswith("*")
    rc = f["returnType"]["canonical"]
    if not (any(is_set(p["canonical"]) for p in ins) or is_set(rc)
            or (all(byval(p["canonical"]) for p in ins) and (byval(rc) or is_text(rc)))):
        return None
    sigs = []
    for s in f.get("sqlSignatures") or []:
        if len(s["args"]) != len(ins) or s.get("typeSupport"):
            continue
        args = [static_cell_arg(p, t, i, wide=True) for i, (p, t) in enumerate(zip(ins, s["args"]))]
        ret = static_cell_ret(f, s["ret"])
        if ret is None or any(a is None for a in args):
            continue
        sigs.append((s, args, ret))
    return sigs or None

def emit_static_cell(f, args, ret, sfx="", dval=None):
    """The body of a static function, Gen_<fn><sfx>: `sfx` names a second body of the same function
    whose operands marshal otherwise (a geography where the first reads a geometry). With `dval`,
    the shorter body Gen_<fn><sfx>_d its trailing SQL default answers, that literal in the last
    argument's place, as #emit_nary_scalars passes one."""
    if dval is not None:
        args, sfx = args[:-1], sfx + "_d"
    name, n = f["name"], len(args)
    ex = {1: "UnaryExecutor", 2: "BinaryExecutor", 3: "TernaryExecutor"}[n]
    _dt, rett, cct, rlines, nulls = ret
    tps = ", ".join(a[1] for a in args)
    vecs = ", ".join("args.data[%d]" % i for i in range(n))
    params = ", ".join("%s a%d" % (a[1], i) for i, a in enumerate(args))
    pre, post = "".join(a[3] for a in args), "".join(a[4] for a in args)
    call = ", ".join([a[2] for a in args] + ([dval] if dval is not None else []))
    state = "state" if "GSerializedToGeometry" in rlines else ""
    if nulls:
        head = (f"    {ex}::ExecuteWithNulls<{tps}, {rett}>({vecs}, result, args.size(),\n"
                f"        [&]({params}, ValidityMask &mask, idx_t idx) -> {rett} {{\n")
    else:
        head = (f"    {ex}::Execute<{tps}, {rett}>({vecs}, result, args.size(),\n"
                f"        [&]({params}) -> {rett} {{\n")
    # the SRID the type of each geometry operand states (#base_operand)
    crs = "".join(f"    const int32_t crs{i} = GeometryCrsSrid(args.data[{i}].GetType());\n"
                  for i, a in enumerate(args) if f"crs{i}" in a[3])
    return (f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &{state}, Vector &result) {{\n"
            f"    EnsureMeosThreadInitialized();\n{crs}{head}"
            f"            {pre}{cct} r = {name}({call});\n"
            + (f"            {post}\n" if post else "")
            + f"            {rlines}\n        }});\n}}\n")

# ---------------- Calls placed by the catalog: one body per declared signature ----------------
# A public function of a retired group that no shape above emits is called the way its PostgreSQL
# wrapper calls it, which the catalog states: the C parameter each SQL argument fills (`sqlArgParams`,
# else the C parameters in order), the pointer and length pairs one SQL argument fills (a bytea
# fills a byte string and its size, an array of a base value fills the array and its count:
# `inputArrays`), the parameters MEOS writes back (`outParams`), the literal a parameter no
# argument fills takes (`boundArgs`), and the value a NULL argument binds (`nullDefaultBinds`). A
# signature whose parameters these leave unfilled registers nothing.

def sig_call_block(byname, layout, t, k):
    """The marshalling of SQL argument `k`, a block of rows declared as SQL type `t`, into the C
    parameters its `inputShape` `layout` names (#attach_input_shapes of MEOS-API): `values`, its
    elements row by row, `rows` and `columns`, `count`, and `nulls`, true for a NULL element, or
    `nullElement`, the value a NULL element passes. It reads each row as the list of numbers or
    booleans of #sig_call_arg reads a list, one level deeper, and setValues reads its values and
    its flags so. MobilityDB's wrapper reads an array of one or two dimensions
    (raster_block_extract), and DuckDB states the dimensions in the type, so the block is a list
    of rows, each row a list of the same length, as PostgreSQL refuses rows of different
    lengths; an empty block, which PostgreSQL reads as an array of no dimension, is refused as
    the wrapper refuses it. The lines declaring what the call reads are `decl`, those reading
    the row `body`; None if the elements are no numbers or booleans of the type `t` names."""
    vp = byname.get(layout.get("values"))
    if vp is None or not t.endswith("[]"):
        return None
    eb = base(norm(vp["canonical"]).rstrip("*").strip())
    if eb not in ("double", "bool") or BOUND_TAIL_SQL.get(eb) != t[:-2]:
        return None
    dt, cpp, _ = SCALAR_ARG[eb]
    nulls, null_elem = layout.get("nulls"), layout.get("nullElement")
    if nulls is None and null_elem is None:
        return None
    # a std::vector<bool> holds no array of bool, so the booleans lie in an array of their own
    if eb == "bool":
        buf, data = "unique_ptr<bool[]> v%d;" % k, "v%d.get()" % k
        alloc = "v%d.reset(new bool[(size_t) r%d * c%d]());" % (k, k, k)
    else:
        buf, data = "vector<double> v%d;" % k, "v%d.data()" % k
        alloc = "v%d.assign((size_t) r%d * c%d, 0.0);" % (k, k, k)
    decl = ["int r%d = 0, c%d = 0;" % (k, k), buf, "unique_ptr<bool[]> u%d;" % k]
    if null_elem is not None:
        on_null = "v%d[e] = %s;" % (k, "true" if str(null_elem).strip().lower() == "true"
                                     else "false")
    else:
        on_null = "u%d[e] = true;" % k
    body = ["const list_entry_t le%d = in%d[i];" % (k, k),
            "r%d = (int) le%d.length;" % (k, k),
            "for (idx_t j = 0; j < le%d.length; j++) {" % k,
            "    if (!ch%dv.RowIsValid(le%d.offset + j))" % (k, k),
            "        throw InvalidInputException(\"null array element not allowed in this context\");",
            "    const int w = (int) ch%dd[le%d.offset + j].length;" % (k, k),
            "    if (j == 0) c%d = w;" % k,
            "    else if (w != c%d)" % k,
            "        throw InvalidInputException(\"multidimensional arrays must have array "
            "expressions with matching dimensions\");",
            "}",
            "if (r%d == 0 || c%d == 0)" % (k, k),
            "    throw InvalidInputException(\"An array of values of a block of pixels has one "
            "or two dimensions, not 0\");",
            alloc,
            "u%d.reset(new bool[(size_t) r%d * c%d]());" % (k, k, k),
            "for (int j = 0; j < r%d; j++) {" % k,
            "    const list_entry_t row = ch%dd[le%d.offset + j];" % (k, k),
            "    for (int q = 0; q < c%d; q++) {" % k,
            "        const idx_t e = (idx_t) j * c%d + q;" % k,
            "        if (!gc%dv.RowIsValid(row.offset + q)) { %s continue; }" % (k, on_null),
            "        v%d[e] = gc%dd[row.offset + q];" % (k, k),
            "    }",
            "}"]
    cexpr = {vp["name"]: data}
    if nulls is not None:
        cexpr[nulls] = "u%d.get()" % k
    for key, ex in (("rows", "r%d" % k), ("columns", "c%d" % k), ("count", "r%d * c%d" % (k, k))):
        if layout.get(key):
            cexpr[layout[key]] = ex
    return dict(kind="block", dt="LogicalType::LIST(LogicalType::LIST(%s))" % dt,
                cpp="list_entry_t", elem_cpp=cpp, decl=decl, body=body, pre=decl + body,
                post=[], cexpr=cexpr)

def sig_call_struct_rows(byname, layout, t, k):
    """The marshalling of SQL argument `k`, an array of rows of the structure the C parameter its
    `inputShape` `layout` names as `values` points to (#attach_declared_signatures of MEOS-API),
    into that array and the parameter `count` names: a LIST(STRUCT) whose keys are the fields'
    `sqlName`, in the order the header declares them, each field read as #struct_row reads one,
    a string held in a std::string the call outlives. A NULL field the catalog states `nullable`
    passes the null pointer; any other is refused, as the NOT NULL column of the table the row
    stands for refuses it (MobilityDB's pointcloud_dimensions). None when a field states no
    `sqlName` or has a type no field reader takes."""
    vp, cnt = byname.get(layout.get("values")), layout.get("count")
    if vp is None or not cnt or not t.endswith("[]") or set(layout) - {"values", "count"}:
        return None
    rb = base(vp["canonical"])
    flds = (STRUCTS.get(rb) or {}).get("fields")
    if rb != t[:-2] or norm(vp["canonical"]).count("*") != 1 or not flds:
        return None
    members, fields, store, reads = [], [], [], []
    for j, fl in enumerate(flds):
        c, key = field_canonical(rb, fl), fl.get("sqlName")
        if not key:
            return None
        if c == "char *":
            dt, cpp = "LogicalType::VARCHAR", "string_t"
            store.append("vector<std::string> t%d_%d(le%d.length);" % (k, j, k))
            value = "t%d_%d[e].c_str()" % (k, j)
            read = ["t%d_%d[e] = sf%d_%d[le%d.offset + e].GetString();" % (k, j, k, j, k)]
        elif c in STRUCT_FIELD:
            dt, cpp = STRUCT_FIELD[c]
            value = "sf%d_%d[le%d.offset + e]" % (k, j, k)
            read = []
        else:
            return None
        members.append('{"%s", LogicalType(%s)}' % (key, dt))
        fields.append((fl["name"], cpp))
        valid = "sf%d_%dv.RowIsValid(le%d.offset + e)" % (k, j, k)
        if fl.get("nullable"):
            reads += ["if (%s) {" % valid] + ["    " + x for x in read] + [
                "    v%d[e].%s = %s;" % (k, fl["name"], value), "}"]
        else:
            reads += ["if (!%s)" % valid,
                      "    throw InvalidInputException(\"%s: field %s is NULL\");" % (t[:-2], key)]
            reads += read + ["v%d[e].%s = %s;" % (k, fl["name"], value)]
    pre = (["const list_entry_t le%d = in%d[i];" % (k, k),
            "vector<%s> v%d(le%d.length);" % (rb, k, k)] + store +
           ["for (idx_t e = 0; e < le%d.length; e++) {" % k] +
           ["    if (!ch%dv.RowIsValid(le%d.offset + e))" % (k, k),
            "        throw InvalidInputException(\"null array element not allowed in this "
            "context\");"] +
           ["    " + x for x in reads] + ["}"])
    return dict(kind="structlist", dt="LogicalType::LIST(LogicalType::STRUCT({%s}))"
                % ", ".join(members), cpp="list_entry_t", fields=fields, pre=pre, post=[],
                cexpr={vp["name"]: "v%d.data()" % k, cnt: "(int) le%d.length" % k})

def sig_call_arg(f, p, t, k, arrays, lenp):
    """The marshalling of SQL argument `k`, declared as SQL type `t`, into C parameter `p` (and, for
    a pointer and length pair, into the length parameter `lenp`): a dict with the DuckDB type `dt`,
    the C++ type of its vector `cpp`, the lines decoding it `pre`, the C expressions of the
    parameters it fills `cexpr` (name -> expression), the lines freeing what it decoded `post`, and
    its `kind`; None if no marshalling reaches it."""
    b, n, v = base(p["canonical"]), norm(p["canonical"]), "in%d[i]" % k
    a = arrays.get(p["name"])
    if a is not None:
        elem = norm((a.get("element") or {}).get("canonical") or "")
        ln = lenp["cType"] if lenp else None
        if lenp is None:
            return None
        if elem == "uint8_t" and t == "bytea":
            return dict(kind="bytes", dt="LogicalType::BLOB", cpp="string_t", pre=[], post=[],
                        cexpr={p["name"]: "(const uint8_t *) %s.GetData()" % v,
                               lenp["name"]: "(%s) %s.GetSize()" % (ln, v)})
        # a list of texts (the path or the keys of jsonbExtractPathText and jsonbExistsAny), read
        # as #emit_body_text_array reads one (ListToTextArr) and freed with its elements
        if elem == "text *" and t == "text[]":
            return dict(kind="textlist", dt="LogicalType::LIST(LogicalType::VARCHAR)",
                        cpp="list_entry_t",
                        pre=["int ne%d = 0;" % k,
                             "text **v%d = ListToTextArr(ch%d, %s, &ne%d);" % (k, k, v, k)],
                        post=["FreeTextArr(v%d, ne%d);" % (k, k)],
                        cexpr={p["name"]: "v%d" % k, lenp["name"]: "(%s) ne%d" % (ln, k)})
        eb = base(elem)
        acc = BASE_LOGICAL.get(t[:-2]) if t.endswith("[]") else None
        if eb in BASEVAL_PTR_IN and elem.endswith("*") and acc and PTR_IN[eb][0] == acc:
            # the elements of the list, a NULL one refused with PostgreSQL's message as the list
            # of temporal values below refuses it; an empty list still hands MEOS an allocated
            # array, as PostgreSQL does, so MEOS answers for its count, not for a NULL pointer
            pre = ["const list_entry_t le%d = %s;" % (k, v),
                   "vector<%s *> v%d;" % (eb, k),
                   "v%d.reserve(le%d.length + 1);" % (k, k),
                   "for (idx_t j = 0; j < le%d.length; j++) {" % k,
                   "    if (!ch%dv.RowIsValid(le%d.offset + j)) {" % (k, k),
                   "        for (auto *e : v%d) free(e);" % k,
                   "        throw InvalidInputException(\"null array element not allowed in "
                   "this context\");",
                   "    }",
                   "    v%d.push_back(%s);" % (k, PTR_IN[eb][1] % ("ch%dd[le%d.offset + j]" % (k, k))),
                   "}"]
            return dict(kind="list", dt="LogicalType::LIST(%s)" % acc, cpp="list_entry_t", pre=pre,
                        post=["for (auto *e : v%d) free(e);" % k],
                        cexpr={p["name"]: "(%s) v%d.data()" % (p["cType"], k),
                               lenp["name"]: "(%s) v%d.size()" % (ln, k)})
        # a list of temporal values (tspatialarr_as_text over tgeompoint[]) or of geometries
        # (geoarr_as_text over geometry[]), each element a temporal value by BlobToTemporal or a
        # geometry with the SRID it states; a NULL element raises PostgreSQL's message for it, as
        # temparr_extract and datumarr_extract ask deconstruct_array no NULL flags, and as the
        # list of numbers below raises it. A list of geographies would be the DuckDB GEOMETRY
        # list of the geometries, so it is left to them
        tacc = SIG_TEMPORAL_ACC.get(t[:-2]) if t.endswith("[]") else None
        if (eb in TEMPORAL_CBASES and elem.endswith("*") and tacc) or \
                (eb == "GSERIALIZED" and elem.endswith("*") and t == "geometry[]"):
            geo = eb == "GSERIALIZED"
            # the geometries of a list share the CRS the type of the list states
            read = ("GeometryToGSerialized(ch%dd[le%d.offset + j], crs%d)" % (k, k, k) if geo
                    else "BlobToTemporal(ch%dd[le%d.offset + j])" % (k, k))
            pre = ["const list_entry_t le%d = %s;" % (k, v),
                   "vector<%s *> v%d;" % ("GSERIALIZED" if geo else "Temporal", k),
                   "v%d.reserve(le%d.length + 1);" % (k, k),
                   "for (idx_t j = 0; j < le%d.length; j++) {" % k,
                   "    if (!ch%dv.RowIsValid(le%d.offset + j)) {" % (k, k),
                   "        for (auto *e : v%%d) %s(e);" % release_of(read) % k,
                   "        throw InvalidInputException(\"null array element not allowed in "
                   "this context\");",
                   "    }",
                   "    v%d.push_back(%s);" % (k, read),
                   "}"]
            return dict(kind="list", cpp="list_entry_t", pre=pre, crs=geo,
                        dt="LogicalType::LIST(%s)" % ("MobilityDuckGeometryType()" if geo else tacc),
                        post=["for (auto *e : v%%d) %s(e);" % release_of(read) % k],
                        cexpr={p["name"]: "(%s) v%d.data()" % (p["cType"], k),
                               lenp["name"]: "(%s) v%d.size()" % (ln, k)})
        # a list of boxes or spans handed over as the C array of their values (stboxarr_round, the
        # periods of raster_value_series), each element the bytes StboxToBlob or SpanToBlob writes, a NULL one refused as the
        # list of base values above refuses it
        bacc = SQL_CONTAINER_ACC.get(t[:-2]) if t.endswith("[]") else None
        if "*" not in elem and (eb in BOX_BYVAL or eb == "Span") and bacc:
            pre = ["const list_entry_t le%d = %s;" % (k, v),
                   "vector<%s> v%d;" % (eb, k),
                   "v%d.reserve(le%d.length + 1);" % (k, k),
                   "for (idx_t j = 0; j < le%d.length; j++) {" % k,
                   "    if (!ch%dv.RowIsValid(le%d.offset + j))" % (k, k),
                   "        throw InvalidInputException(\"null array element not allowed in "
                   "this context\");",
                   "    %s e;" % eb,
                   "    memcpy(&e, ch%dd[le%d.offset + j].GetData(), sizeof(%s));" % (k, k, eb),
                   "    v%d.push_back(e);" % k,
                   "}"]
            return dict(kind="list", dt="LogicalType::LIST(%s)" % bacc, cpp="list_entry_t", pre=pre,
                        post=[],
                        cexpr={p["name"]: "(%s) v%d.data()" % (p["cType"], k),
                               lenp["name"]: "(%s) v%d.size()" % (ln, k)})
        # a list of numbers or booleans, the SQL type of its elements the one BOUND_TAIL_SQL
        # names for the C element or another name of it (double precision[] of pcpoint); a NULL element raises PostgreSQL's message for it, as
        # deconstruct_array raises it where datumarr_extract asks no NULL flags, and as
        # #emit_value_array_make raises it
        if (eb in SCALAR_ARG and "*" not in elem and t.endswith("[]")
                and eb in BOUND_TAIL_SQL
                and signature_type(BOUND_TAIL_SQL[eb]) == signature_type(t[:-2])):
            dt, cpp, _ = SCALAR_ARG[eb]
            pre = ["const list_entry_t le%d = %s;" % (k, v),
                   "vector<%s> v%d;" % (cpp, k),
                   "v%d.reserve(le%d.length + 1);" % (k, k),
                   "for (idx_t j = 0; j < le%d.length; j++) {" % k,
                   "    if (!ch%dv.RowIsValid(le%d.offset + j))" % (k, k),
                   "        throw InvalidInputException(\"null array element not allowed in "
                   "this context\");",
                   "    v%d.push_back(ch%dd[le%d.offset + j]);" % (k, k, k),
                   "}"]
            return dict(kind="list", dt="LogicalType::LIST(%s)" % dt, cpp="list_entry_t",
                        elem_cpp=cpp, pre=pre, post=[],
                        cexpr={p["name"]: "(%s) v%d.data()" % (p["cType"], k),
                               lenp["name"]: "(%s) v%d.size()" % (ln, k)})
        return None
    if n.count("*") == 1 and b in TEMPORAL_CBASES:
        acc = SIG_TEMPORAL_ACC.get(t)
        if not acc:
            return None
        # a subtype parameter (asGeoPoseStreamElement's `const TInstant *inst`) takes the value cast to it,
        # as MobilityDB's wrapper passes it; MEOS tests the subtype and refuses another
        return dict(kind="ptr", dt=acc, cpp="string_t",
                    pre=["Temporal *p%d = BlobToTemporal(%s);" % (k, v)], post=["free(p%d);" % k],
                    cexpr={p["name"]: "p%d" % k if b == "Temporal" else "(%s *) p%d" % (b, k)})
    if n.count("*") == 1 and b in PTR_IN:
        # or the SQL type the pointer's own DuckDB type is named after (jsonpath for JsonPath,
        # TJsonbTypes::jsonpath()), a type no base, span or set map carries
        acc = (BASE_LOGICAL.get(t) or SQL_BASE_TO_DUCK.get(t) or SET_SIG_ACC.get(t)
               or SPANSET_TYPES.get(t)
               or (PTR_IN[b][0] if PTR_IN[b][0].endswith("::%s()" % t) else None))
        if not acc or (b in BASEVAL_PTR_IN and PTR_IN[b][0] != acc):
            return None
        return dict(kind="ptr", dt=acc, cpp="string_t",
                    pre=["%s *p%d = %s;" % (b, k, PTR_IN[b][1] % v)], post=["free(p%d);" % k],
                    cexpr={p["name"]: "p%d" % k})
    if b == "GSERIALIZED" and n.count("*") == 1 and t == "geometry":
        # a DuckDB geometry, read with the SRID of the value the call reads it against, which
        # #shape_sig_call puts in place of SRID (#SIG_SRID_OF)
        return dict(kind="geo", dt="MobilityDuckGeometryType()", cpp="string_t",
                    pre=["GSERIALIZED *p%d = GeometryToGSerialized(%s, SRID);" % (k, v)],
                    post=[f"{RELEASE}(p%d);" % k], cexpr={p["name"]: "p%d" % k})
    if b == "char" and n.count("*") == 1 and t == "text":
        return dict(kind="cstr", dt="LogicalType::VARCHAR", cpp="string_t",
                    pre=["std::string s%d = %s.GetString();" % (k, v)], post=[],
                    cexpr={p["name"]: "s%d.c_str()" % k})
    if b == "text" and n.count("*") == 1 and t == "text":
        return dict(kind="ptr", dt="LogicalType::VARCHAR", cpp="string_t",
                    pre=["text *p%d = MakeText(%s);" % (k, v)], post=[f"{RELEASE}(p%d);" % k],
                    cexpr={p["name"]: "p%d" % k})
    sr = struct_row(t) if n.count("*") == 1 else None
    if sr and sr[0] == b:
        # a row of the fields of a structure (#struct_row) read into one on the stack, a NULL
        # field reading as 0, as MobilityDB's record_bandstats reads a summarystats record
        pre = ["%s s%d{};" % (b, k)] + [
            "if (sf%d_%dv.RowIsValid(i)) s%d.%s = sf%d_%d[i];" % (k, j, k, fl, k, j)
            for j, (fl, _cpp) in enumerate(sr[2])]
        return dict(kind="struct", dt=sr[1], cpp=None, fields=sr[2], pre=pre, post=[],
                    cexpr={p["name"]: "&s%d" % k})
    # an interval MEOS reads through a pointer (timestamptz_shift), passed for the one call
    if b == "Interval" and n.count("*") == 1 and t == "interval":
        return dict(kind="byval", dt="LogicalType::INTERVAL", cpp="interval_t", pre=[], post=[],
                    cexpr={p["name"]: "MeosIntervalArg(%s)" % v})
    if "*" in n:
        return None
    if b in CELL_UINT and t in CELL_SQL:
        return dict(kind="byval", dt=CELL_SQL[t], cpp="uint64_t", pre=[], post=[],
                    cexpr={p["name"]: v})
    if b in ENUM_READER and t == "text":
        return dict(kind="byval", dt="LogicalType::VARCHAR", cpp="string_t", pre=[], post=[],
                    cexpr={p["name"]: "%s(%s.GetString().c_str())" % (ENUM_READER[b], v)})
    # An unsigned 64-bit parameter a signature declares bigint, as a Raquet file stores the
    # QUADBIN cell of a block: registered as the bigint the signature names and passed as its
    # 64 bits, as MobilityDB's wrapper passes `(Quadbin) PG_GETARG_INT64` (raquetFromRow)
    if b == "uint64_t" and t == "bigint":
        return dict(kind="byval", dt="LogicalType::BIGINT", cpp="int64_t", pre=[], post=[],
                    cexpr={p["name"]: "(uint64_t) %s" % v})
    if b in SCALAR_ARG and SQL_SCALAR_RET.get(t) == SCALAR_ARG[b][0]:
        dt, cpp, ex = SCALAR_ARG[b]
        return dict(kind="byval", dt=dt, cpp=cpp, pre=[], post=[],
                    cexpr={p["name"]: ex.replace("a2", v)})
    # an unsigned 32-bit parameter a signature declares integer, as the scalar shapes read one
    # (#static_cell_arg): the pcid of meos_pc_schema_register_dims
    if b == "uint32_t" and t == "integer":
        return dict(kind="byval", dt="LogicalType::INTEGER", cpp="int32_t", pre=[], post=[],
                    cexpr={p["name"]: "static_cast<uint32_t>(%s)" % v})
    return None

# The SRID of a value a #shape_sig_call geometry argument is read against, by its C base type
SIG_SRID_OF = {"Raster": "raster_srid(p%d)", "Set": "spatialset_srid(p%d)",
               "STBox": "stbox_srid(p%d)", "Temporal": "tspatial_srid(p%d)",
               "Cbuffer": "cbuffer_srid(p%d)", "Pose": "pose_srid(p%d)",
               "PoseChain": "posechain_srid(p%d)"}
# Of those, the values whose flags state planar or geodetic coordinates
GEODETIC_FLAGS = {"Temporal", "STBox"}

def sig_call_literal(p, raw):
    """The C argument SQL literal `raw` stands for in C parameter `p` (#forward_literal, and a C
    string for a text), else None."""
    b, n = base(p["canonical"]), norm(p["canonical"])
    if b == "char" and n.count("*") == 1:
        text = str(raw).strip()
        if text.upper() == "NULL":
            return None
        return '"%s"' % text.strip("'").replace("\\", "\\\\").replace('"', '\\"')
    if b in CELL_UINT and "*" not in n:
        lit = str(raw).strip()
        return None if lit.upper() == "NULL" else "static_cast<uint64_t>(%s)" % lit
    # an unsigned number, passed as the argument of its type is (pcid of tpcbox_make, DEFAULT 0)
    if b == "uint32_t" and "*" not in n:
        lit = str(raw).strip()
        return "static_cast<uint32_t>(%s)" % lit if lit.isdigit() else None
    # a text MEOS reads (handle_null of jsonbSetLax, DEFAULT 'use_json_null'), a NULL one the null
    # pointer Tjsonb_set_common passes for tjsonbSet
    if b == "text" and n.count("*") == 1 and "const" in p["canonical"]:
        text = str(raw).strip()
        if text.upper() == "NULL":
            return "NULL"
        return 'MeosTextLiteral("%s")' % text.strip("'").replace("\\", "\\\\").replace('"', '\\"')
    return forward_literal(p, raw)

# The DuckDB type and the C++ type of its vector of a column of rows a set-returning signature
# states (#sig_call_rows), by the SQL type of the column; a field is assigned to its column as
# #emit_path_table assigns one, the C++ type of the column converting it
ROW_COLUMN = {"double precision": ("LogicalType::DOUBLE", "double"),
              "float": ("LogicalType::DOUBLE", "double"),
              "integer": ("LogicalType::INTEGER", "int32_t"),
              "bigint": ("LogicalType::BIGINT", "int64_t"),
              "boolean": ("LogicalType::BOOLEAN", "bool")}

# The DuckDB type and the C++ type of its vector of a field of a structure carried as a row
# (#struct_row), by the C type of the field; a uint32_t count is a BIGINT, as PostgreSQL keeps it
STRUCT_FIELD = {"uint32_t": ("LogicalType::BIGINT", "int64_t"),
                "int32_t": ("LogicalType::INTEGER", "int32_t"),
                "double": ("LogicalType::DOUBLE", "double"),
                "bool": ("LogicalType::BOOLEAN", "bool")}
# The structure each SQL type carried as a row stands for, {SQL type: structure}, filled on first
# use from FN_BY_NAME (#struct_row)
STRUCT_ROWS = {}

def struct_row(sql):
    """(structure, DuckDB STRUCT type, [(field, C++ type of its vector)]) of SQL type `sql` when it
    stands for a structure of the catalog's structs whose fields are all scalars, the SQL result of
    a public function answering a pointer to it and a type no other marshalling reads, as JMEOS
    carries such a type as the row of its fields (#_struct_rows in tools/codegen_jvm.py): PostGIS's
    summarystats is the row of the BandStats raster_summary_stats answers. None otherwise. Filled
    as #sig_claims fills SIG_CLAIMS."""
    if not STRUCT_ROWS:
        known = set(BASE_LOGICAL) | set(SQL_BASE_TO_DUCK) | set(SET_SIG_ACC) | set(SIG_TEMPORAL_ACC)
        for g in FN_BY_NAME.values():
            rb, rn = base(g["returnType"]["canonical"]), norm(g["returnType"]["canonical"])
            flds = (STRUCTS.get(rb) or {}).get("fields")
            if (g.get("api") != "public" or rn.count("*") != 1 or not flds
                    or any(field_canonical(rb, fl) not in STRUCT_FIELD for fl in flds)):
                continue
            for t in g.get("sqlSignatures") or []:
                if t.get("ret") and t["ret"] not in known and not t.get("retSet"):
                    STRUCT_ROWS.setdefault(t["ret"], rb)
        STRUCT_ROWS.setdefault("", None)
    rb = STRUCT_ROWS.get(sql)
    if not rb:
        return None
    flds = STRUCTS[rb]["fields"]
    # each field type a LogicalType built from its id: the pair of a member binds a reference to
    # what it is given, and bound to the static constexpr LogicalType::BIGINT it asks for a
    # definition of the constant beside the one libduckdb links, which the linker refuses
    dt = "LogicalType::STRUCT({%s})" % ", ".join(
        '{"%s", LogicalType(%s)}' % (fl["name"], STRUCT_FIELD[field_canonical(rb, fl)][0])
        for fl in flds)
    return rb, dt, [(fl["name"], STRUCT_FIELD[field_canonical(rb, fl)][1]) for fl in flds]

def struct_row_lines(sr, src, idx):
    """(its count fields, the lines writing the empty row, the lines writing the fields of the
    structure `src` points to) at row `idx` of the STRUCT vector whose children are `cols`, for a
    row of #struct_row `sr`, each field written into its child as #emit_row_out writes a column.
    A structure that counts nothing states no statistic: its row is the one MobilityDB's
    bandstats_record writes for it, as PostGIS's ST_SummaryStats answers a band whose every pixel
    is nodata, its count fields 0 and its other fields NULL."""
    rb, _dt, flds = sr
    ctype = {x["name"]: field_canonical(rb, x) for x in STRUCTS[rb]["fields"]}
    counts = [(j, fl) for j, (fl, _cpp) in enumerate(flds) if ctype[fl] == "uint32_t"]
    empty = (["for (idx_t j = 0; j < cols.size(); j++) FlatVector::SetNull(*cols[j], %s, true);"
              % idx] +
             ["FlatVector::Validity(*cols[%d]).SetValid(%s);" % (j, idx) for j, _fl in counts] +
             ["FlatVector::GetData<int64_t>(*cols[%d])[%s] = 0;" % (j, idx) for j, _fl in counts])
    writes = ["FlatVector::GetData<%s>(*cols[%d])[%s] = %s->%s;" % (cpp, j, idx, src, fl)
              for j, (fl, cpp) in enumerate(flds)]
    return [fl for _j, fl in counts], empty, writes

def sig_call_rows(f, s, outs):
    """(DuckDB type, C++ type of the result vector, the call and result lines, out-parameter
    expressions) for a set-returning signature whose `columns` read fields of the structures of
    the C array the function returns, its length written through the out-parameter
    `arrayReturn.lengthFrom` names: a LIST(STRUCT(columns)) a query UNNESTs into the rows, as the
    *Pairs scalars answer theirs (#emit_pairs_scalar). Each field is read by its name from the
    structure the MEOS header declares, as #emit_path_table reads the fields of a Match; a
    geometry is written into its column as #emit_body writes one; the array is freed by the
    `<structure>_arr_free` MEOS publishes for it, which frees what its fields hold
    (geomval_arr_free, pixel_arr_free), else by free. A NULL array answers no row, as the
    set-returning wrapper returns none. None when a column reads no field of the returned
    structures or a type no column reader takes."""
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    rb = base(f["returnType"]["canonical"])
    if not lf or [p["name"] for p in outs] != [lf] or not norm(f["returnType"]["canonical"]).endswith("*"):
        return None
    members, writes = [], []
    for c, col in enumerate(s.get("columns") or []):
        fld, t = col.get("field"), col.get("type")
        if col.get("from") != "return" or not fld:
            return None
        if t == "geometry":
            members.append('{"%s", MobilityDuckGeometryType()}' % col["name"])
            writes.append("FlatVector::GetData<string_t>(*ents[%d])[off + j] = "
                          "GSerializedToGeometry(r[j].%s, state, *ents[%d]);" % (c, fld, c))
        elif t in ROW_COLUMN:
            dt, cpp = ROW_COLUMN[t]
            # a LogicalType built from the id: the pair of a member binds a reference to what it
            # is given, and bound to the static constexpr LogicalType::DOUBLE it asks for a
            # definition of the constant beside the one libduckdb links, which the MinGW linker
            # refuses
            members.append('{"%s", LogicalType(%s)}' % (col["name"], dt))
            writes.append("FlatVector::GetData<%s>(*ents[%d])[off + j] = r[j].%s;"
                          % (cpp, c, fld))
        else:
            return None
    if not members:
        return None
    fr = "%s_arr_free" % rb.lower()
    release = ("%s(r, cnt);" % fr if (FN_BY_NAME.get(fr) or {}).get("api") == "public"
               else f"{RELEASE}(r);")
    rwrite = (["const idx_t off = ListVector::GetListSize(result);",
               "if (!r) cnt = 0;",
               "ListVector::Reserve(result, off + cnt);",
               "auto &ents = StructVector::GetEntries(ListVector::GetEntry(result));",
               "for (int j = 0; j < cnt; j++) {"] + ["    " + w for w in writes] +
              ["}",
               "ListVector::SetListSize(result, off + cnt);",
               "out[i] = list_entry_t{off, idx_t(cnt)};",
               "if (r) %s" % release])
    return ("LogicalType::LIST(LogicalType::STRUCT({%s}))" % ", ".join(members), "list_entry_t",
            ["int cnt = 0;", "%s *r = CALL;" % rb], rwrite, {lf: "&cnt"})

def sig_call_elements(f, s, outs):
    """(DuckDB type, C++ type of the result vector, the call and result lines, out-parameter
    expressions) for a signature answering one row whose `columns` read the elements of the C array
    the function returns (`element`), its length written through the out-parameter
    `arrayReturn.lengthFrom` names: the STRUCT of its columns, as MobilityDB declares quaternion as
    the row (W, X, Y, Z) and ypr as (yaw, pitch, roll). A NULL array is a NULL row. None when a
    column names no element or a type no column reader takes."""
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    cols = s.get("columns") or []
    elem = norm((ar.get("element") or {}).get("canonical") or "")
    if not lf or not cols or [p["name"] for p in outs] != [lf] or elem not in ELEMENT_C:
        return None
    if any(c.get("from") != "return" or c.get("element") is None
           or ROW_COLUMN.get(c.get("type"), (None, None))[1] != ELEMENT_C[elem] for c in cols):
        return None
    dt = "LogicalType::STRUCT({%s})" % ", ".join(
        '{"%s", LogicalType(%s)}' % (c["name"], ROW_COLUMN[c["type"]][0]) for c in cols)
    return (dt, None, ["int cnt = 0;", "%s *r = CALL;" % elem],
            ["auto &cols = StructVector::GetEntries(result);",
             "if (!r || cnt < %d) { %s(r); FlatVector::SetNull(result, i, true); continue; }"
             % (1 + max(c["element"] for c in cols), RELEASE)] +
            ["FlatVector::GetData<%s>(*cols[%d])[i] = r[%d];" % (ELEMENT_C[elem], j, c["element"])
             for j, c in enumerate(cols)] + [f"{RELEASE}(r);"], {lf: "&cnt"})

# The C element of an array #sig_call_elements reads -> the C++ type of the column holding it
ELEMENT_C = {"double": "double"}

def set_elem(t, celem):
    """(DuckDB type, writer) of an element of C type `celem` in a column of SQL type `t` of
    #sig_call_set: a text through TakeText, a base value through the {Base}ToBlob of PTR_RET, each
    writing into the vector it is given and freeing the element; None for another element."""
    b, n = base(celem), norm(celem)
    if n.count("*") != 1:
        return None
    if b == "text" and t == "text":
        return ("LogicalType::VARCHAR", "TakeText")
    # a C string a text writer answers (tspatialarr_as_text, one per value of the array it is
    # given), freed by TakeCString as the single writers' strings are
    if b == "char" and t == "text":
        return ("LogicalType::VARCHAR", "TakeCString")
    # a temporal value (temparr_round over tfloat[]), freed by TemporalToBlob
    if b in TEMPORAL_PTR_RET and SIG_TEMPORAL_ACC.get(t):
        return (SIG_TEMPORAL_ACC[t], "TemporalToBlob")
    acc = BASE_LOGICAL.get(t)
    if b in BASEVAL_PTR_RET and acc and PTR_RET[b][0] == acc:
        return (acc, PTR_RET[b][1].split("(", 1)[0])
    return None

def sig_call_set(f, s, outs):
    """(DuckDB type, C++ type of the result vector, the call and result lines, out-parameter
    expressions) for a set-returning signature whose rows are the elements of the C array the
    function returns and of the arrays it writes back (`outputArrays`), all of the length
    `arrayReturn.lengthFrom` names: a LIST of the values of its one column (jsonbArrayElements,
    jsonbObjectKeys), or a LIST(STRUCT(columns)) of its rows (jsonbEach), a query UNNESTs into
    the rows as it UNNESTs those of #sig_call_rows. A NULL element is a NULL value, as MobilityDB's
    jsonb_srf_next returns it (the value of jsonbEachText for a JSON null); each element is freed
    by its writer (#set_elem), the arrays by free, and a NULL array answers no row. None when an
    element is of a type no writer takes."""
    shp = f.get("shape") or {}
    ar = shp.get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    oa = [a["param"] for a in shp.get("outputArrays") or []]
    rn = norm(f["returnType"]["canonical"])
    if not lf or sorted(p["name"] for p in outs) != sorted([lf] + oa) or not rn.endswith("**"):
        return None
    byname = {p["name"]: p for p in outs}
    single = not s.get("columns")
    cols = s.get("columns") or [{"name": None, "type": s.get("ret"), "from": "return"}]
    rcall, outx, members, writes, frees = ["int cnt = 0;"], {lf: "&cnt"}, [], [], [f"{RELEASE}(r);"]
    for c, col in enumerate(cols):
        src = col.get("from")
        if col.get("field"):
            return None
        if src == "return":
            celem, var = (ar.get("element") or {}).get("canonical") or "", "r"
        elif src in oa:
            on = norm(byname[src]["canonical"])
            if not on.endswith("***"):
                return None
            celem, var = on[:-2].strip(), "o%d" % c
            rcall.append("%s *%s = NULL;" % (celem, var))
            outx[src] = "&%s" % var
            frees.append(f"{RELEASE}(%s);" % var)
        else:
            return None
        el = set_elem(col.get("type"), celem)
        if el is None:
            return None
        dt, writer = el
        vec = "ent" if single else "*ents[%d]" % c
        members.append('{"%s", LogicalType(%s)}' % (col.get("name"), dt))
        writes += ["    if (%s[j]) FlatVector::GetData<string_t>(%s)[off + j] = %s(%s, %s[j]);"
                   % (var, vec, writer, vec, var),
                   "    else FlatVector::SetNull(%s, off + j, true);" % vec]
    if single:
        dt = "LogicalType::LIST(%s)" % el[0]
        entry = "auto &ent = ListVector::GetEntry(result);"
    else:
        dt = "LogicalType::LIST(LogicalType::STRUCT({%s}))" % ", ".join(members)
        entry = "auto &ents = StructVector::GetEntries(ListVector::GetEntry(result));"
    rcall.append("%s r = CALL;" % rn)
    rwrite = (["const idx_t off = ListVector::GetListSize(result);",
               "if (!r) cnt = 0;",
               "ListVector::Reserve(result, off + cnt);",
               entry,
               "for (int j = 0; j < cnt; j++) {"] + writes +
              ["}",
               "ListVector::SetListSize(result, off + cnt);",
               "out[i] = list_entry_t{off, idx_t(cnt)};"] + frees)
    return (dt, "list_entry_t", rcall, rwrite, outx)

def sig_call_shaped(f, s, outs, cexpr):
    """(DuckDB type, C++ type of the result vector, the call and result lines, out-parameter
    expressions) for a signature returning a SQL array of numbers its `arrayShape` lays out from
    the C array the function returns, the sibling of #sig_call_rows for an array of rows, each list
    built as #emit_array builds one: rows of the length `rowLength` calls for (raster_width of the
    raster, read before the operands are freed), each a LIST(DOUBLE) of a LIST, an element NULL
    where the output array `nulls` names is true. dumpValues(raster, integer, boolean) answers the
    values of a band as its rows, as raster_values_array lays them out for PostgreSQL. A NULL array
    answers NULL. None when the shape names a call on a parameter no argument fills, or another
    layout."""
    shp = s.get("arrayShape") or {}
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    rl = shp.get("rowLength") or {}
    elem = norm((ar.get("element") or {}).get("canonical") or "")
    if (not lf or elem != "double" or s.get("ret") != "double precision[]" or not rl.get("call")
            or any(a not in cexpr for a in rl.get("args") or [])):
        return None
    nulls = shp.get("nulls")
    names = {p["name"] for p in outs}
    if names != {lf} | ({nulls} if nulls else set()):
        return None
    call = "%s(%s)" % (rl["call"], ", ".join(cexpr[a] for a in rl["args"]))
    rcall = ["int cnt = 0;"] + (["bool *nul = NULL;"] if nulls else []) + \
            ["double *r = CALL;", "const int w = r ? %s : 0;" % call]
    rwrite = ["if (!r) { outv.SetInvalid(i); continue; }",
              "const int nrows = w > 0 ? cnt / w : 0;",
              "const idx_t off = ListVector::GetListSize(result);",
              "ListVector::Reserve(result, off + nrows);",
              "auto &inner = ListVector::GetEntry(result);",
              "const idx_t ioff = ListVector::GetListSize(inner);",
              "ListVector::Reserve(inner, ioff + cnt);",
              "auto ient = FlatVector::GetData<list_entry_t>(inner);",
              "auto &vals = ListVector::GetEntry(inner);",
              "auto vdat = FlatVector::GetData<double>(vals);",
              "auto &vval = FlatVector::Validity(vals);",
              "for (int k = 0; k < nrows; k++)",
              "    ient[off + k] = list_entry_t{ioff + idx_t(k) * idx_t(w), idx_t(w)};",
              "for (int j = 0; j < cnt; j++) {",
              "    vdat[ioff + j] = r[j];"] + \
             (["    if (nul && nul[j]) vval.SetInvalid(ioff + j);"] if nulls else []) + \
             ["}",
              "ListVector::SetListSize(inner, ioff + cnt);",
              "ListVector::SetListSize(result, off + nrows);",
              "out[i] = list_entry_t{off, idx_t(nrows)};",
              f"{RELEASE}(r);"] + ([f"{RELEASE}(nul);"] if nulls else [])
    outx = {lf: "&cnt"}
    if nulls:
        outx[nulls] = "&nul"
    return ("LogicalType::LIST(LogicalType::LIST(LogicalType::DOUBLE))", "list_entry_t",
            rcall, rwrite, outx)

def sig_call_mapped(f, s, outs, cexpr):
    """(DuckDB type, C++ type of the result vector, the call and result lines, out-parameter
    expressions) for a signature answering a SQL array of base values from the C array of pointers
    the function returns, of the length `arrayReturn.lengthFrom` names when that is a parameter an
    argument fills rather than one MEOS writes back: the count of the list it reads, as
    round(cbuffer[], integer) answers one value per value given. A LIST of the elements, each
    written by its {Base}ToBlob (#set_elem) and a NULL element a NULL value; an empty list answers
    NULL without the call, as MobilityDB's wrapper answers an empty array, and so does a NULL
    array. None for another result."""
    ar = (f.get("shape") or {}).get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    sqlr, rn = s.get("ret") or "", norm(f["returnType"]["canonical"])
    if outs or not lf or lf not in cexpr or not sqlr.endswith("[]"):
        return None
    # an array of boxes held by value (stboxarr_round answering stbox[]), each element written as
    # the bytes of one box, as StboxToBlob writes one, the array freed whole
    rel = norm((ar.get("element") or {}).get("canonical") or "")
    bacc = SQL_CONTAINER_ACC.get(sqlr[:-2])
    if rel in BOX_BYVAL and rn == rel + " *" and bacc:
        rcall = ["const int cnt = %s;" % cexpr[lf],
                 "%s r = cnt > 0 ? CALL : NULL;" % rn]
        rwrite = ["if (!r) { outv.SetInvalid(i); continue; }",
                  "const idx_t off = ListVector::GetListSize(result);",
                  "ListVector::Reserve(result, off + cnt);",
                  "auto &ent = ListVector::GetEntry(result);",
                  "for (int j = 0; j < cnt; j++)",
                  "    FlatVector::GetData<string_t>(ent)[off + j] = StringVector::AddStringOrBlob("
                  "ent, (const char *) &r[j], sizeof(%s));" % rel,
                  "ListVector::SetListSize(result, off + cnt);",
                  "out[i] = list_entry_t{off, idx_t(cnt)};",
                  f"{RELEASE}(r);"]
        return ("LogicalType::LIST(%s)" % bacc, "list_entry_t", rcall, rwrite, {})
    if not rn.endswith("**"):
        return None
    el = set_elem(sqlr[:-2], (ar.get("element") or {}).get("canonical") or "")
    if el is None:
        return None
    dt, writer = el
    rcall = ["const int cnt = %s;" % cexpr[lf],
             "%s r = cnt > 0 ? CALL : NULL;" % rn]
    rwrite = ["if (!r) { outv.SetInvalid(i); continue; }",
              "const idx_t off = ListVector::GetListSize(result);",
              "ListVector::Reserve(result, off + cnt);",
              "auto &ent = ListVector::GetEntry(result);",
              "for (int j = 0; j < cnt; j++) {",
              "    if (r[j]) FlatVector::GetData<string_t>(ent)[off + j] = %s(ent, r[j]);" % writer,
              "    else FlatVector::SetNull(ent, off + j, true);",
              "}",
              "ListVector::SetListSize(result, off + cnt);",
              "out[i] = list_entry_t{off, idx_t(cnt)};",
              f"{RELEASE}(r);"]
    return ("LogicalType::LIST(%s)" % dt, "list_entry_t", rcall, rwrite, {})

def sig_call_counted(f, s, outs, cexpr):
    """(DuckDB type, C++ type of the result vector, the call and result lines, out-parameter
    expressions) for a signature answering a SQL array from the C array the function returns, its
    length written through the one out-parameter `arrayReturn.lengthFrom` names, the sibling of
    #sig_call_mapped for a length MEOS writes back: the number of the cluster of each geometry
    (clusterKMeans, clusterDBSCAN), one collection per cluster (clusterIntersecting,
    clusterWithin), a boolean per element of a set (jsonbsetExists), a box or a span held by
    value as the bytes of one (tpcboxes, bins) or a base value written by its {Base}ToBlob (poses). An element equal to the `nullElement` its
    `arrayShape` states is NULL, as clusterDBSCAN answers a noise point; an unsigned element is
    read as an integer only where that value is stated, since MEOS marks a missing one with the
    greatest uint32_t. An empty list answers NULL without the call, as MobilityDB's wrappers answer
    an empty array, and so does a NULL array. A geometry is written with the state of the call
    (#sig_call_rows) and freed after. None for another result or layout."""
    shp = f.get("shape") or {}
    ar = shp.get("arrayReturn") or {}
    lf = (ar.get("lengthFrom") or {}).get("name")
    layout = s.get("arrayShape") or {}
    lens = [a["lengthFrom"]["name"] for a in shp.get("inputArrays") or []
            if (a.get("lengthFrom") or {}).get("kind") == "param"]
    if (not lf or [p["name"] for p in outs] != [lf] or set(layout) - {"nullElement"}
            or any(n not in cexpr for n in lens)):
        return None
    elem = norm((ar.get("element") or {}).get("canonical") or "")
    rn, marker = norm(f["returnType"]["canonical"]), layout.get("nullElement")
    sqle = s["ret"][:-2] if (s.get("ret") or "").endswith("[]") else None
    if (base(elem) in ("int32_t", "uint32_t") and "*" not in elem and s.get("ret") == "integer[]"
            and (base(elem) == "int32_t" or marker is not None)):
        dt = "LogicalType::INTEGER"
        suffix = "U" if base(elem) == "uint32_t" else ""
        writes = (["    if (r[j] == %s%s) FlatVector::SetNull(ent, off + j, true);" % (marker, suffix),
                   "    else FlatVector::GetData<int32_t>(ent)[off + j] = int32_t(r[j]);"]
                  if marker is not None else
                  ["    FlatVector::GetData<int32_t>(ent)[off + j] = int32_t(r[j]);"])
    elif marker is not None:
        return None
    elif elem == "bool" and s.get("ret") == "boolean[]":
        dt = "LogicalType::BOOLEAN"
        writes = ["    FlatVector::GetData<bool>(ent)[off + j] = r[j];"]
    elif (elem in BOX_BYVAL or elem == "Span") and rn == elem + " *" and SQL_CONTAINER_ACC.get(sqle):
        dt = SQL_CONTAINER_ACC[sqle]
        writes = ["    FlatVector::GetData<string_t>(ent)[off + j] = StringVector::AddStringOrBlob("
                  "ent, (const char *) &r[j], sizeof(%s));" % elem]
    elif rn.endswith("**") and set_elem(sqle, elem):
        dt, writer = set_elem(sqle, elem)
        writes = ["    if (r[j]) FlatVector::GetData<string_t>(ent)[off + j] = %s(ent, r[j]);" % writer,
                  "    else FlatVector::SetNull(ent, off + j, true);"]
    elif rn == "GSERIALIZED **" and s.get("ret") == "geometry[]":
        dt = "MobilityDuckGeometryType()"
        writes = ["    FlatVector::GetData<string_t>(ent)[off + j] = "
                  "GSerializedToGeometry(r[j], state, ent);",
                  f"    {RELEASE}(r[j]);"]
    else:
        return None
    rcall = ["int cnt = 0;",
             "%s r = %s;" % (rn, "%s > 0 ? CALL : NULL" % " && ".join(cexpr[n] for n in lens)
                             if lens else "CALL")]
    rwrite = (["if (!r) { outv.SetInvalid(i); continue; }",
               "const idx_t off = ListVector::GetListSize(result);",
               "ListVector::Reserve(result, off + cnt);",
               "auto &ent = ListVector::GetEntry(result);",
               "for (int j = 0; j < cnt; j++) {"] + writes +
              ["}",
               "ListVector::SetListSize(result, off + cnt);",
               "out[i] = list_entry_t{off, idx_t(cnt)};",
               f"{RELEASE}(r);"])
    return ("LogicalType::LIST(%s)" % dt, "list_entry_t", rcall, rwrite, {lf: "&cnt"})

def sig_call_ret(f, s, outs, cexpr=None):
    """(DuckDB type, C++ type of the result vector, the call and result lines, where `CALL` stands
    for the call) for the result of `f` declared as `s["ret"]`, its out-parameters `outs` read back;
    None if no marshalling reaches it. `cexpr` maps each C parameter an argument fills to its C
    expression, for a result whose shape calls on one (#sig_call_shaped)."""
    if s.get("retSet") and s.get("columns"):
        return sig_call_rows(f, s, outs) or sig_call_set(f, s, outs)
    if s.get("retSet"):
        return sig_call_set(f, s, outs)
    if any(c.get("element") is not None for c in s.get("columns") or []):
        return sig_call_elements(f, s, outs)
    counted = sig_call_counted(f, s, outs, cexpr or {})
    if counted:
        return counted
    if s.get("arrayShape"):
        return sig_call_shaped(f, s, outs, cexpr or {})
    mapped = sig_call_mapped(f, s, outs, cexpr or {})
    if mapped:
        return mapped
    rc = f["returnType"]["canonical"]
    rb, rn, sqlr = base(rc), norm(rc), s.get("ret")
    sizes = [p for p in outs if norm(p["canonical"]) == "size_t *"]
    vals = [p for p in outs if norm(p["canonical"]) != "size_t *"]
    null = "outv.SetInvalid(i); continue;"
    if vals:
        # a value handed back beside a flag stating there is one (bandNoDataValue)
        if len(vals) != 1 or sizes or rn != "bool":
            return None
        on = norm(vals[0]["canonical"])
        dt = SQL_SCALAR_RET.get(sqlr)
        if on not in OUTPARAM_LOCAL or dt is None or OUTPRIM.get(on) != dt:
            return None
        cloc, cpp = OUTPARAM_LOCAL[on]
        return (dt, cpp, ["%s v{};" % cloc,
                          "bool found = CALL;"], ["if (!found) { %s }" % null,
                                                  "out[i] = %s;" % (OUTPARAM_TAKE[on] % "v"
                                                                    if on in OUTPARAM_TAKE else
                                                                    "(%s) v" % cpp)],
                {vals[0]["name"]: "&v"})
    if len(sizes) > 1:
        return None
    if sizes:
        # a byte string or a text with its length (pixels, asBinary, asHexWKB)
        size = {sizes[0]["name"]: "&sz"}
        if rn == "uint8_t *" and sqlr == "bytea":
            return ("LogicalType::BLOB", "string_t", ["size_t sz = 0;", "uint8_t *r = CALL;"],
                    ["if (!r) { %s }" % null,
                     "out[i] = StringVector::AddStringOrBlob(result, (const char *) r, sz);",
                     f"{RELEASE}(r);"], size)
        if rn == "char *" and sqlr == "text":
            return ("LogicalType::VARCHAR", "string_t", ["size_t sz = 0;", "char *r = CALL;"],
                    ["if (!r) { %s }" % null, "out[i] = StringVector::AddString(result, r);",
                     f"{RELEASE}(r);"], size)
        return None
    sr = struct_row(sqlr) if rn.count("*") == 1 and "const" not in rc else None
    if sr and sr[0] == rb:
        # the row of the fields of the structure MEOS answers (#struct_row_lines), the structure
        # freed after. A structure counting nothing (raster_summary_stats over a band none of
        # whose pixels carries a value) is the empty row, as the aggregate's Write writes it and
        # MobilityDB's wrapper writes it from a count of 0; so is none, MEOS having raised no
        # error
        counts, empty, writes = struct_row_lines(sr, "r", "i")
        nothing = "".join(" || r->%s == 0" % fl for fl in counts)
        return (sr[1], None, ["%s *r = CALL;" % rb],
                ["auto &cols = StructVector::GetEntries(result);",
                 "if (!r%s) {" % nothing] + ["    " + x for x in empty] +
                [f"    {RELEASE}(r);", "    continue;", "}"] + writes + [f"{RELEASE}(r);"], {})
    if rn.endswith("*") and "const" not in rc:
        if rb in TEMPORAL_PTR_RET:
            acc = SIG_TEMPORAL_ACC.get(sqlr)
            if not acc:
                return None
            return (acc, "string_t", ["Temporal *r = (Temporal *) CALL;"],
                    ["if (!r) { %s }" % null, "out[i] = TemporalToBlob(result, r);"], {})
        if rb in PTR_RET and rb not in TEMPORAL_PTR_RET:
            acc = (BASE_LOGICAL.get(sqlr) or SQL_BASE_TO_DUCK.get(sqlr) or SET_SIG_ACC.get(sqlr)
                   or SPANSET_TYPES.get(sqlr) or SIGNATURE_TYPE.get(sqlr))
            if not acc or (rb in BASEVAL_PTR_RET and PTR_RET[rb][0] != acc):
                return None
            return (acc, "string_t", ["%s *r = CALL;" % rb],
                    ["if (!r) { %s }" % null, "out[i] = %s;" % (PTR_RET[rb][1] % "r")], {})
        # a geometry MEOS answers, freed once written
        if rb == "GSERIALIZED" and sqlr == "geometry":
            return ("MobilityDuckGeometryType()", "string_t", ["GSERIALIZED *r = CALL;"],
                    ["if (!r) { %s }" % null, "out[i] = GSerializedToGeometry(r, state, result);",
                     f"{RELEASE}(r);"], {})
        # the distance between two times (distance_tstzspan_temporal)
        if rb == "Interval" and sqlr == "interval":
            return ("LogicalType::INTERVAL", "interval_t", ["MeosInterval *r = CALL;"],
                    ["if (!r) { %s }" % null, "out[i] = TakeInterval(r);"], {})
        if rb == "char" and sqlr == "text":
            return ("LogicalType::VARCHAR", "string_t", ["SizedString r = CALL;"],
                    ["if (!r) { %s }" % null, "out[i] = TakeCString(result, r);"], {})
        if rb == "text" and sqlr == "text":
            return ("LogicalType::VARCHAR", "string_t", ["text *r = CALL;"],
                    ["if (!r) { %s }" % null, "out[i] = TakeText(result, r);"], {})
        return None
    if "*" in rn:
        return None
    if rb in CELL_UINT and sqlr in CELL_SQL:
        return (CELL_SQL[sqlr], "uint64_t", ["uint64_t r = CALL;"], ["out[i] = r;"], {})
    # a fallible predicate, -1 on error, 1 or 0 otherwise (eRasterValue)
    if rb == "int32_t" and sqlr == "boolean":
        return ("LogicalType::BOOLEAN", "bool", ["int r = CALL;"],
                ["if (r < 0) { %s }" % null, "out[i] = (r != 0);"], {})
    if rb in BYVAL_RET:
        dt, cct, rett, rexpr = scalar_ret4(f)
        guard = no_answer_test(f)
        return (dt, rett, ["%s r = CALL;" % cct],
                (["if (%s) { %s }" % (guard, null)] if guard else []) + ["out[i] = %s;" % rexpr], {})
    return None

# The public functions declaring each SQL signature, (name, argument types) -> count, filled on
# first use from FN_BY_NAME.
SIG_CLAIMS = Counter()

def sig_claims(s, f):
    """How many public functions declare signature `s` of `f`: more than one when the PostgreSQL
    wrapper picks the kernel from the value (nearestApproachDistance(tbox, tbox) over
    nad_tboxint_tboxint, nad_tboxbigint_tboxbigint and nad_tboxfloat_tboxfloat), so the signature
    names no single function to call."""
    if not SIG_CLAIMS:
        for g in FN_BY_NAME.values():
            if g.get("api") == "public" and g.get("sqlfn"):
                for t in g.get("sqlSignatures") or []:
                    SIG_CLAIMS[((t.get("sqlName") or g["sqlfn"]).lower(), tuple(t["args"]))] += 1
    return SIG_CLAIMS[((s.get("sqlName") or f["sqlfn"]).lower(), tuple(s["args"]))]

def shape_sig_call(f):
    """[(signature, [argument marshallings], parameter literals, NULL binds, result)] for a public
    function, one entry per declared signature the catalog places on its C parameters (see the
    section comment) and no other public function declares; None if none. #gen_cpp asks it last,
    of every function, for the signatures no shape before it registers."""
    if f.get("api") != "public" or not f.get("sqlfn"):
        return None
    if type_support_name(f["sqlfn"]) or unregistered_family_ref(f["name"]):
        return None
    # the rows of a *Path function are the TABLE function #emit_path_table registers
    if shape_path(f):
        return None
    shape = f.get("shape") or {}
    ps = f.get("params") or []
    byname = {p["name"]: p for p in ps}
    outn = set(shape.get("outParams") or [])
    if ps and norm(ps[-1]["canonical"]) == "size_t *" and "const" not in ps[-1]["canonical"]:
        outn.add(ps[-1]["name"])
    arrays = {a["param"]: a for a in shape.get("inputArrays") or []
              if (a.get("lengthFrom") or {}).get("kind") == "param"}
    lenof = {a["lengthFrom"]["name"]: a["param"] for a in arrays.values()}
    outs = [p for p in ps if p["name"] in outn]
    facing = [p for p in ps if p["name"] not in outn and p["name"] not in lenof]
    plans = []
    for s in f.get("sqlSignatures") or []:
        if s.get("typeSupport") or s.get("aggregateSupport") or sig_claims(s, f) > 1:
            continue
        # a set-returning signature with a name of its own in the other engines (unnest over a set,
        # setUnnest) is the table function #emit_set_unnest or #shape_unnest registers
        if s.get("retSet") and s.get("altSqlName"):
            continue
        # the C parameters in order, but for those the signature binds to a literal (tz of
        # tjsonbPathExists and tjsonbPathExistsTz, one C function under two SQL names) or the
        # function binds for every signature (geodetic of pose_make_2d)
        sbound = {**(shape.get("boundArgs") or {}), **(s.get("boundArgs") or {})}
        # A wrapper may read an argument declared DEFAULT NULL as two C parameters, its value and
        # a flag stating whether it is given: the flag takes `presentBinds` when the argument is
        # given and `nullDefaultBinds` when it is NULL or left out, as JMEOS reads them
        # (#signatures in tools/codegen_jvm.py). addBand(rast, index, pixeltype, initialvalue,
        # nodataval) passes its nodata value and has_nodata true, and the call leaving the nodata
        # value out passes 0.0 and false.
        present = {int(kk): b for kk, b in (s.get("presentBinds") or {}).items()}
        flags = {cn for b in present.values() for cn in b}
        # a block of rows (`inputShape`, #sig_call_block) fills its values and the parameters of
        # its size, count and NULL elements, which take no argument of their own
        blocks = {int(kk): lay for kk, lay in (s.get("inputShape") or {}).items()}
        shaped = {v for lay in blocks.values() for key, v in lay.items()
                  if key not in ("values", "nullElement")}
        order = (s.get("sqlArgParams") or shape.get("sqlArgParams")
                 or [p["name"] for p in facing
                     if p["name"] not in sbound and p["name"] not in flags
                     and p["name"] not in shaped])
        if len(order) != len(s["args"]) or any(nm not in byname for nm in order):
            continue
        bound = {}
        # the length of an array the signature binds takes its literal too (clip(rast, geom)
        # binds bands NULL and nbands 0); the length of an array an argument fills comes with it
        for p in ps:
            if (p["name"] in outn or p["name"] in order or p["name"] in flags
                    or p["name"] in shaped
                    or (p["name"] in lenof and lenof[p["name"]] in order)):
                continue
            lit = sbound.get(p["name"])
            lit = sig_call_literal(p, lit) if lit is not None else None
            if lit is None:
                bound = None        # a parameter no argument fills and no literal binds
                break
            bound[p["name"]] = lit
        if bound is None:
            continue
        args = []
        for k, (nm, t) in enumerate(zip(order, s["args"])):
            if k in blocks:
                # a block of numbers or booleans, else an array of rows of a structure
                args.append((sig_call_block(byname, blocks[k], t, k)
                             or sig_call_struct_rows(byname, blocks[k], t, k))
                            if blocks[k].get("values") == nm else None)
                continue
            lenp = byname.get((arrays.get(nm) or {}).get("lengthFrom", {}).get("name", ""))
            args.append(sig_call_arg(f, byname[nm], t, k, arrays, lenp))
        if any(a is None for a in args):
            continue
        # GeometryToGSerialized reads the WKB of a DuckDB geometry, which carries no SRID, so a
        # geometry argument whose type states no CRS takes the SRID of the one value of the call
        # that states one, as the geo shapes take the SRID of the temporal value
        # (#shape_geo_temporal): clip(rast, geom) reads geom in the SRID of rast, and
        # distance(geom, pose) reads it after the pose. Among geometries alone it takes the SRID
        # another of them states, and 0 when none does, as #emit_geo_pair_out reads two; a network
        # point or segment is read off a geometry in the SRID of the network. One whose
        # type states a CRS is read in its SRID (crs<k>, #emit_sig_call), which MEOS tests against
        # that value's.
        srcs = [k for k, (nm, a) in enumerate(zip(order, args))
                if a["kind"] == "ptr" and base(byname[nm]["canonical"]) in SIG_SRID_OF]
        geos = [k for k, a in enumerate(args) if a["kind"] == "geo"]
        if geos and len(srcs) > 1:
            continue
        for k in geos:
            others = "".join("crs%d ? crs%d : " % (g, g) for g in [k] + [g for g in geos if g != k])
            src = (SIG_SRID_OF[base(byname[order[srcs[0]]]["canonical"])] % srcs[0] if srcs else
                   "get_srid_ways()" if base(f["returnType"]["canonical"]) in ("Npoint", "Nsegment")
                   else "0")
            args[k] = dict(args[k], late=bool(srcs), pre=[
                x.replace("SRID", ("crs%d ? crs%d : " % (k, k) if srcs else others) + src)
                for x in args[k]["pre"]])
            # beside a geodetic value the geometry is a geography, as #emit_geo_temporal reads it
            if srcs and base(byname[order[srcs[0]]]["canonical"]) in GEODETIC_FLAGS:
                args[k]["pre"] += [
                    "if (MEOS_FLAGS_GET_GEODETIC(p%d->flags)) {" % srcs[0],
                    "    GSERIALIZED *geog%d = geom_to_geog(p%d);" % (k, k),
                    f"    {RELEASE}(p%d);" % k,
                    "    p%d = geog%d;" % (k, k), "}"]
        for k, binds in present.items():
            lits = {cn: sig_call_literal(byname[cn], lit) for cn, lit in binds.items()
                    if cn in byname}
            if k >= len(args) or len(lits) != len(binds) or None in lits.values():
                args = None
                break
            args[k] = dict(args[k], cexpr={**args[k]["cexpr"], **lits})
        if args is None:
            continue
        # the value a NULL argument binds: a literal for a by-value argument, a NULL pointer for a
        # pointer or a text the wrapper passes as NULL (customextent and pixeltype of mapAlgebra),
        # whose decoding the NULL row then skips
        nb = {}
        for kk, binds in (s.get("nullDefaultBinds") or {}).items():
            k = int(kk)
            if (k < len(args) and args[k]["kind"] in ("ptr", "cstr") and len(args[k]["pre"]) == 1
                    and set(binds) == set(args[k]["cexpr"])
                    and all(str(lit).strip().upper() == "NULL" for lit in binds.values())):
                lhs, rhs = args[k]["pre"][0].rstrip(";").split(" = ", 1)
                empty = "nullptr" if args[k]["kind"] == "ptr" else "std::string()"
                args[k] = dict(args[k], pre=["%s = n%d ? %s : %s;" % (lhs, k, empty, rhs)])
                nb[k] = {cn: "nullptr" for cn in binds}
                continue
            # a list the wrapper passes as its array and its length when the argument is NULL
            # (valueCount's searchvalues NULL and nsearch 0): a NULL row reads no element, its
            # vector staying declared for the call and the release
            if (k < len(args) and args[k]["kind"] == "list"
                    and set(binds) == set(args[k]["cexpr"])):
                lits = {cn: sig_call_literal(byname[cn], lit) for cn, lit in binds.items()
                        if cn in byname}
                if len(lits) != len(binds) or None in lits.values():
                    nb = None
                    break
                decl = [x for x in args[k]["pre"] if x.startswith("vector<")]
                body = [x for x in args[k]["pre"] if not x.startswith("vector<")]
                args[k] = dict(args[k], pre=decl + ["if (!n%d) {" % k] +
                               ["    " + x for x in body] + ["}"])
                nb[k] = lits
                continue
            # a list of texts the wrapper passes as NULL (the creation options of asGDALRaster,
            # asTIFF, asPNG and asJPEG): a NULL array has no elements, so its length is 0 whether
            # or not the catalog binds it, and the NULL row reads no list; FreeTextArr releases
            # the NULL array of length 0 as it releases any other
            if (k < len(args) and args[k]["kind"] == "textlist"
                    and set(binds) <= set(args[k]["cexpr"])
                    and all(str(binds[cn]).strip().upper() == "NULL"
                            for cn in binds if "**" in byname[cn]["canonical"])
                    and all(str(binds[cn]).strip() == "0"
                            for cn in binds if "**" not in byname[cn]["canonical"])):
                decl, read = args[k]["pre"]
                lhs, rhs = read.rstrip(";").split(" = ", 1)
                args[k] = dict(args[k], pre=[decl, "%s = n%d ? nullptr : %s;" % (lhs, k, rhs)])
                nb[k] = {cn: ("nullptr" if "**" in byname[cn]["canonical"] else "0")
                         for cn in args[k]["cexpr"]}
                continue
            # a block the wrapper passes as no array when the argument is NULL (the flags of
            # setValues: noset NULL, nosetwidth and nosetheight 0): the NULL row reads no block,
            # as the list above, its values and sizes declared for the call
            if (k < len(args) and args[k]["kind"] == "block"
                    and set(binds) <= set(args[k]["cexpr"])):
                lits = {cn: sig_call_literal(byname[cn], lit) for cn, lit in binds.items()
                        if cn in byname}
                if len(lits) != len(binds) or None in lits.values():
                    nb = None
                    break
                args[k] = dict(args[k], pre=args[k]["decl"] + ["if (!n%d) {" % k] +
                               ["    " + x for x in args[k]["body"]] + ["}"])
                nb[k] = lits
                continue
            if k >= len(args) or args[k]["kind"] != "byval":
                nb = None
                break
            lits = {cn: sig_call_literal(byname[cn], lit) for cn, lit in binds.items() if cn in byname}
            if len(lits) != len(binds) or None in lits.values() or set(lits) != set(args[k]["cexpr"]):
                nb = None
                break
            nb[k] = lits
        if nb is None:
            continue
        # a pointer MEOS takes NULL for (`shape.nullable`, the @nullable of its @param) is passed
        # NULL for a NULL argument, as MobilityDB's wrapper passes the value jsonbSetLax sets,
        # rather than answering NULL; the NULL row reads it as a NULL bind is read above
        for k, nm in enumerate(order):
            if (nm in (shape.get("nullable") or []) and k not in nb and args[k]["kind"] == "ptr"
                    and len(args[k]["pre"]) == 1):
                lhs, rhs = args[k]["pre"][0].rstrip(";").split(" = ", 1)
                args[k] = dict(args[k], pre=["%s = n%d ? nullptr : %s;" % (lhs, k, rhs)])
                nb[k] = {nm: "nullptr"}
        ret = sig_call_ret(f, s, outs, {cn: e for a in args for cn, e in a["cexpr"].items()})
        if ret is None:
            continue
        paired = sig_call_paired(f, order, args, arrays)
        if paired:
            args[0] = dict(args[0], pre=paired + args[0]["pre"])
        plans.append((s, order, args, bound, nb, ret))
    return plans or None

def sig_call_paired(f, order, args, arrays):
    """The lines a call reading two arrays of one length opens with (the rasters of a series and
    their periods, raster_value_series): the elements are paired by position, so a NULL element
    raises PostgreSQL's message for it, rather than being left out, and two lengths that differ
    are refused, as MobilityDB's raster_series_spans refuses them. They precede every argument
    read, so nothing is held when one raises."""
    pairs, L = defaultdict(list), []
    for k, nm in enumerate(order):
        if args[k]["kind"] == "list" and nm in arrays:
            pairs[arrays[nm]["lengthFrom"]["name"]].append(k)
    for ks in pairs.values():
        if len(ks) < 2:
            continue
        for k in ks:
            L += ["for (idx_t j = 0; j < in%d[i].length; j++)" % k,
                  "    if (!ch%dv.RowIsValid(in%d[i].offset + j))" % (k, k),
                  "        throw InvalidInputException(\"null array element not allowed in "
                  "this context\");"]
        for k in ks[1:]:
            L += ["if (in%d[i].length != in%d[i].length)" % (ks[0], k),
                  "    throw InvalidInputException(\"%s: the arrays %s and %s state one element "
                  "each per position: %%d and %%d elements\", (int) in%d[i].length, "
                  "(int) in%d[i].length);" % (f["sqlfn"], order[ks[0]], order[k], ks[0], k)]
    return L

def sig_call_forms(f, plan):
    """[(number of arguments, {C parameter: literal} of the omitted ones)] a signature registers:
    the full form, and each shorter one its trailing SQL defaults allow, an omitted argument taking
    the value its NULL binds or the literal its default names."""
    s, order, args, _bound, nb, _ret = plan
    n = len(args)
    byname = {p["name"]: p for p in f.get("params") or []}
    defs = s.get("argDefaults") or [None] * n
    forms, lits = [(n, {})], {}
    for k in range(n - 1, -1, -1):
        d = defs[k] if k < len(defs) else None
        if d is None:
            break
        if k in nb and str(d).strip().upper() == "NULL":
            add = dict(nb[k])
        elif len(args[k]["cexpr"]) == 1:
            cn = next(iter(args[k]["cexpr"]))
            lit = sig_call_literal(byname[cn], d)
            if lit is None:
                break
            add = {cn: lit}
        else:
            break
        lits = {**lits, **add}
        forms.append((k, dict(lits)))
    return forms

def emit_sig_call(f, plan, sfx, nargs, omitted):
    """The per-row body of a #shape_sig_call form, Gen_<fn><sfx>, reading its first `nargs`
    arguments, the omitted ones taking their literals, as #emit_nary_scalars reads each operand."""
    s, order, args, bound, nb, ret = plan
    name = f["name"]
    args = args[:nargs]
    dt, rcpp, rcall, rwrite, outx = ret
    # the state a geometry, the result or a column of its rows (#sig_call_rows), is written with
    state = "state" if any("GSerializedToGeometry(" in x for x in rwrite) else ""
    L = [f"static void Gen_{name}{sfx}(DataChunk &args, ExpressionState &{state}, Vector &result) {{",
         "    EnsureMeosThreadInitialized();",
         "    const idx_t rows = args.size();"]
    # a function of no argument (meos_version) has no column to flatten
    if nargs:
        L.append(f"    for (idx_t c = 0; c < {nargs}; c++) args.data[c].Flatten(rows);")
    for k, a in enumerate(args):
        if a["kind"] == "list":
            L += [f"    auto in{k} = ListVector::GetData(args.data[{k}]);",
                  f"    auto &ch{k} = ListVector::GetEntry(args.data[{k}]);",
                  f"    ch{k}.Flatten(ListVector::GetListSize(args.data[{k}]));",
                  f"    auto ch{k}d = FlatVector::GetData<{a.get('elem_cpp', 'string_t')}>(ch{k});",
                  f"    auto &ch{k}v = FlatVector::Validity(ch{k});"]
        elif a["kind"] == "textlist":
            L += [f"    auto in{k} = ListVector::GetData(args.data[{k}]);",
                  f"    auto &ch{k} = ListVector::GetEntry(args.data[{k}]);",
                  f"    ch{k}.Flatten(ListVector::GetListSize(args.data[{k}]));"]
        elif a["kind"] == "block":
            # the rows of a block, each a list, and their elements (#sig_call_block)
            L += [f"    auto in{k} = ListVector::GetData(args.data[{k}]);",
                  f"    auto &ch{k} = ListVector::GetEntry(args.data[{k}]);",
                  f"    ch{k}.Flatten(ListVector::GetListSize(args.data[{k}]));",
                  f"    auto ch{k}d = ListVector::GetData(ch{k});",
                  f"    auto &ch{k}v = FlatVector::Validity(ch{k});",
                  f"    auto &gc{k} = ListVector::GetEntry(ch{k});",
                  f"    gc{k}.Flatten(ListVector::GetListSize(ch{k}));",
                  f"    auto gc{k}d = FlatVector::GetData<{a['elem_cpp']}>(gc{k});",
                  f"    auto &gc{k}v = FlatVector::Validity(gc{k});"]
        elif a["kind"] == "structlist":
            # the rows of an array of a structure and the children of their fields
            # (#sig_call_struct_rows)
            L += [f"    auto in{k} = ListVector::GetData(args.data[{k}]);",
                  f"    auto &ch{k} = ListVector::GetEntry(args.data[{k}]);",
                  f"    ch{k}.Flatten(ListVector::GetListSize(args.data[{k}]));",
                  f"    auto &ch{k}v = FlatVector::Validity(ch{k});",
                  f"    auto &se{k} = StructVector::GetEntries(ch{k});"]
            for j, (_fl, cpp) in enumerate(a["fields"]):
                L += [f"    auto sf{k}_{j} = FlatVector::GetData<{cpp}>(*se{k}[{j}]);",
                      f"    auto &sf{k}_{j}v = FlatVector::Validity(*se{k}[{j}]);"]
        elif a["kind"] == "struct":
            # the children of a row of the fields of a structure (#struct_row)
            L.append(f"    auto &se{k} = StructVector::GetEntries(args.data[{k}]);")
            for j, (_fl, cpp) in enumerate(a["fields"]):
                L += [f"    auto sf{k}_{j} = FlatVector::GetData<{cpp}>(*se{k}[{j}]);",
                      f"    auto &sf{k}_{j}v = FlatVector::Validity(*se{k}[{j}]);"]
        else:
            L.append(f"    auto in{k} = FlatVector::GetData<{a['cpp']}>(args.data[{k}]);")
        if a["kind"] == "geo" or a.get("crs"):
            L.append(f"    const int32_t crs{k} = GeometryCrsSrid(args.data[{k}].GetType());")
    # a row of a structure has no vector of its own to write (#sig_call_ret), and a NULL row
    # takes its fields with it
    if rcpp:
        L += [f"    auto out = FlatVector::GetData<{rcpp}>(result);",
              "    auto &outv = FlatVector::Validity(result);"]
    null = "outv.SetInvalid(i)" if rcpp else "FlatVector::SetNull(result, i, true)"
    L.append("    for (idx_t i = 0; i < rows; i++) {")
    for k in range(nargs):
        if k in nb:
            L.append(f"        const bool n{k} = !FlatVector::Validity(args.data[{k}]).RowIsValid(i);")
        else:
            L.append(f"        if (!FlatVector::Validity(args.data[{k}]).RowIsValid(i)) {{ {null}; continue; }}")
    cexpr = dict(bound)
    cexpr.update(omitted)
    pre, post = [], []
    # a geometry read in the SRID of another value of the call is read after it
    for a in sorted(args, key=lambda a: bool(a.get("late"))):
        pre += a["pre"]
    for k, a in enumerate(args):
        post += a["post"]
        for cn, ex in a["cexpr"].items():
            cexpr[cn] = ("(n%d ? %s : %s)" % (k, nb[k][cn], ex)) if k in nb else ex
    cexpr.update(outx)
    call = "%s(%s)" % (name, ", ".join(cexpr[p["name"]] for p in f.get("params") or []))
    L += ["        " + x for x in pre]
    L += ["        " + x.replace("CALL", call) for x in rcall]
    L += ["        " + x for x in post]
    L += ["        " + x for x in rwrite]
    L += ["    }",
          "    if (rows == 1) result.SetVectorType(VectorType::CONSTANT_VECTOR);",
          "}", ""]
    return "\n".join(L)

def gen_cpp(fns, out_path, aliases=None):
    bodies, generic_regs, specific_regs = GReg(), GReg(), GReg()
    set_bodies, set_generic_regs, set_specific_regs = GReg(), GReg(), GReg()
    span_bodies, span_generic_regs, span_specific_regs = GReg(), GReg(), GReg()
    spanset_generic_regs = GReg(); box_regs = GReg()
    temporal_box_bodies, temporal_box_regs = GReg(), GReg()
    n_un = n_bin = n_ter = n_set = n_span = 0
    as_declared = [f for f in fns if f.get("asDeclared")]      # #keep_declared_tail
    fns = [f for f in fns if not f.get("asDeclared")]
    for f in fns:
        tfb = shape_temporal_from_base(f)
        if tfb:
            # A temporal value from a base value and a time value, registered per declared
            # signature with the shorter form of its trailing default (#shape_temporal_from_base)
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            forms, time_, has_interp = tfb
            emitted_values = []
            for nm, slots, acc, value in forms:
                if value not in emitted_values:
                    emitted_values.append(value)
                    bodies.append(emit_temporal_from_base(f, value, time_, has_interp))
                specific_regs.append(
                    f'    RegisterMeosFunction(loader, ScalarFunction('
                    f'"{reg_name(nm, f)}", {{{", ".join(slots)}}}, {acc}, '
                    f'Gen_{f["name"]}{from_base_suffix(value)}));')
            continue
        tc = shape_temporal_ctor(f)
        if tc:
            # Temporal constructor / transform NAME FAMILY: one Gen_<fn> body, registered per
            # core-type sqlName over each callable arity (the catalog argDefaults give the shorter
            # overloads). Self-contained (own body + regs + continue), so the generic shapes below
            # never also emit these — the bare names are owned here and by the retired hand loop.
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            fn = f["name"]
            bodies.append(emit_temporal_ctor(f, tc))
            # a reader of a retired I/O group (tcbufferFromHexWKB) reads every temporal type its
            # signatures declare, the transforms and constructors the core types
            # and the transforms of a retired group every type theirs declare (tgeometryInst,
            # tpcpatchSeq, tjsonbSeqSet)
            ctor_acc = (SIG_TEMPORAL_ACC if tc in ("from_hexwkb", "from_mfjson", "to_inst",
                                                   "to_seq", "to_seqset") and retired(f)
                        else CORE_CTOR_ACC)
            for s in f.get("sqlSignatures", []):
                # The registered SQL/return type is the RESULT temporal type (the parsers
                # take a text/blob arg, the constructors an operand of the same type).
                # The constructors over an array of a retired group register for every temporal
                # type the signatures declare (tgeometrySeq, tpcpointSeq, tcbufferSeqSet); the
                # transforms and parsers stay on the types ctor_acc names.
                arr = (s.get("args") or [""])[0].endswith("[]")
                acc = (SIG_TEMPORAL_ACC if retired(f) and arr else ctor_acc).get(s["ret"])
                if not acc:
                    continue    # non-core (geo/cbuffer) -> registered in its own family file
                nm = s.get("sqlName", f["sqlfn"])
                argd = s.get("argDefaults") or [None] * len(s["args"])
                required = sum(1 for d in argd if d is None)
                for k in range(required, len(s["args"]) + 1):
                    slots = ", ".join(ctor_arg_slot(s["args"][i], acc) for i in range(k))
                    specific_regs.append(
                        f'    RegisterMeosFunction(loader, ScalarFunction('
                        f'"{reg_name(nm, f)}", {{{slots}}}, {acc}, Gen_{fn}));')
            continue
        cont = CONTAINER_FROM_HEXWKB.get(f["name"]) or container_from_text(f)
        if cont:
            # Set/Span/SpanSet FromHexWKB NAME FAMILY: one Gen_<fn> body, registered per core
            # element-type sqlName over the single VARCHAR (hex) argument. Self-contained
            # (own body + regs + continue) like the temporal constructor branch above.
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            fn = f["name"]
            bodies.append(emit_container_from_hexwkb(f, cont))
            # the names the signatures declare (intsetFromText), where the group is retired
            for s in (f.get("sqlSignatures", []) if retired(f) else []):
                acc = reader_acc(cont, s["ret"])
                if not acc:
                    continue    # spatial element (geo/cbuffer/npoint/...) -> its own family file
                nm = s.get("sqlName") or f["sqlfn"]
                # a type I/O name (cbufferset_in over cstring) is PostgreSQL's type support and is
                # not registered, as the WKB family below skips intset_send
                if s.get("typeSupport"):
                    continue
                specific_regs.append(
                    f'    RegisterMeosFunction(loader, ScalarFunction('
                    f'"{reg_name(nm, f)}", {{LogicalType::VARCHAR}}, {acc}, Gen_{fn}));')
            # The input function of a type (#type_input) also answers the function form of its
            # cast, T(text), which MobilityDB answers for every type as PostgreSQL does
            # (stbox('STBOX X((1,2),(3,4))') beside 'STBOX X((1,2),(3,4))'::stbox), named by the
            # type it reads
            tin = type_input(f)
            if tin:
                specific_regs.append(
                    f'    RegisterMeosFunction(loader, ScalarFunction('
                    f'"{tin[0]}", {{LogicalType::VARCHAR}}, {tin[1]}, Gen_{fn}));')
            continue
        # the WKB writers and reader of a set, span or span set (asBinary, asHexWKB,
        # intsetFromBinary), registered per declared signature under its own name over the core
        # container types, as the FromHexWKB family above; a type I/O name (intset_send) is
        # PostgreSQL's type support and is not registered
        cw, cr = container_wkb(f), container_from_wkb(f)
        if cw or cr:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            fn = f["name"]
            bodies.append(emit_container_wkb(f, *cw) if cw else emit_container_from_wkb(f, cr))
            wseen = set()
            for s in f.get("sqlSignatures", []):
                nm = s.get("sqlName") or f["sqlfn"]
                if s.get("typeSupport"):
                    continue
                # the spans and span sets this group parses itself (a typed <type>_in beside the
                # writer: intspan_in .. tstzspanset_in), every set, the sets of the other families
                # and of geometries among them (asBinary(cbufferset), geomsetFromBinary), and
                # every temporal value, whose readers and writers the temporal, spatial, JSON and
                # point cloud I/O groups retire together, over each type declared; a base value
                # (cbufferFromBinary, rasterFromBinary) is the one type its accessor names
                cio = cw[1] if cw else cr
                tname = (s.get("args") or [None])[0] if cw else s.get("ret")
                own = FN_BY_NAME.get(f"{tname}_in")
                if cio in IO_BLOBTO and cio not in ("Temporal", "Set") \
                        and (not own or own.get("group") != f.get("group")):
                    continue
                if cw:
                    acc = io_acc(cio).get((s.get("args") or [None])[0])
                    rty = "LogicalType::BLOB" if cw[0] == "bin" else "LogicalType::VARCHAR"
                    defs = s.get("argDefaults") or []
                    forms = [[acc]] + ([[acc, "LogicalType::VARCHAR"]]
                                       if len(s.get("args") or []) == 2 else [])
                    if len(s.get("args") or []) == 2 and not (defs and defs[-1] is not None):
                        forms = forms[1:]
                else:
                    acc = reader_acc(cio, s.get("ret"))
                    rty, forms = acc, [["LogicalType::BLOB"]]
                if not acc:
                    continue    # spatial element (geo/cbuffer/npoint/...) -> its own family file
                for args_ in forms:
                    reg = (f'    RegisterMeosFunction(loader, ScalarFunction('
                           f'"{reg_name(nm, f)}", {{{", ".join(args_)}}}, {rty}, Gen_{fn}));')
                    if reg not in wseen:
                        wseen.add(reg)
                        specific_regs.append(reg)
            continue
        # STATIC cell functions (h3index/quadbin/s2cell with no temporal operand): one Gen_<fn>
        # body, registered over every declared signature whose marshalling matches the body's.
        # Self-contained (own body + regs + continue): supported() rejects the by-value cell
        # argument, so none of the shapes below claims these.
        stc = shape_static_cell(f)
        if stc:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            fn = f["name"]
            _s0, args0, ret0 = stc[0]
            bodies.append(emit_static_cell(f, args0, ret0))
            body_key = ([a[1] for a in args0], ret0[1])
            for s, sargs, sret in stc:
                if ([a[1] for a in sargs], sret[1]) != body_key:
                    continue            # a signature the one body does not marshal
                slots = ", ".join(a[0] for a in sargs)
                for nm in reg_names(f, s.get("sqlName", f["sqlfn"]), aliases, "{%s}" % slots):
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{{slots}}}, {sret[0]}, Gen_{fn}));')
                # the input function of a cell (quadbin_in) answers the function form of its
                # cast, quadbin(text), as #type_input's types do
                if fn == s.get("ret", "") + "_in" and slots == "LogicalType::VARCHAR":
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{s["ret"]}", {{{slots}}}, {sret[0]}, Gen_{fn}));')
            continue
        # Base-value UNARY scalar accessors (Cbuffer/Npoint/Nsegment radius/route/
        # position/SRID/hash/...): a base value in, a scalar out. Self-contained (own
        # body + regs + continue); base values aren't Temporal/geo so the shapes below
        # never also emit them.
        bvsc = shape_baseval_scalar(f)
        if bvsc:
            bb, rbb = bvsc
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            fn = f["name"]
            bodies.append(emit_baseval_scalar(f, bb, rbb))
            argt = PTR_IN[bb][0]; dret_bv = byval_ret_duck(rbb)
            for nm in reg_names(f, f["sqlfn"], aliases):
                specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                     f'"{reg_name(nm, f)}", {{{argt}}}, {dret_bv}, Gen_{fn}));')
            continue
        # an array of temporal values (merge(tint[])), registered over the element types its
        # signatures declare, as the NxN array shapes below register theirs
        _arr = shape_temporal_array(f)
        if _arr:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            bodies.append(emit_temporal_array(f)); n_un += 1
            for t_ in _arr:
                a_ = SIG_TEMPORAL_ACC[t_]
                for nm in reg_names(f, f["sqlfn"], aliases):
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{LogicalType::LIST({a_})}}, {a_}, '
                                         f'Gen_{f["name"]}));')
            continue
        # a set, span or span set built from its values: one registration per declared signature,
        # and per shorter form its trailing SQL defaults allow (#ctor_forms)
        _mk = shape_container_make(f)
        if _mk:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            kind, el, conv, rb_ = _mk
            info = el if kind == "scalars" else (el, conv)
            emitted, taken = set(), set()
            for s in f.get("sqlSignatures") or []:
                ret_ = ctor_duck_type(s.get("ret") or "")
                argt = [ctor_duck_type(a) for a in s.get("args") or []]
                if ret_ is None or None in argt:
                    continue
                for k, sfx in ctor_forms(f, s, kind):
                    # a signature whose DuckDB arguments an earlier one takes registers nothing:
                    # set(geography[]) reads the GEOMETRY list set(geometry[]) reads
                    nms = [reg_name(nm, f) for nm in reg_names(f, s.get("sqlName") or f["sqlfn"], aliases)]
                    if all((nm.lower(), tuple(argt[:k])) in taken for nm in nms):
                        continue
                    if sfx not in emitted:
                        emitted.add(sfx)
                        bodies.append(emit_container_make(f, kind, info, rb_, k)); n_un += 1
                    for nm in nms:
                        if (nm.lower(), tuple(argt[:k])) in taken:
                            continue
                        taken.add((nm.lower(), tuple(argt[:k])))
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{nm}", {{{", ".join(argt[:k])}}}, {ret_}, '
                                             f'Gen_{f["name"]}{sfx}));')
            continue
        # a set-returning function the other engines call by its `altSqlName` (temporalUnnest):
        # a table function over the types its signatures declare, as the path tables are
        _un = shape_unnest(f)
        if _un:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            un_name, un_accs, un_dt, un_write, un_ctype = _un
            bodies.append(emit_unnest(f, un_name, un_dt, un_write, un_ctype))
            S_ = f"Unnest_{f['name']}"
            for a in un_accs:
                specific_regs.append(f'    loader.RegisterFunction({S_}Table({a}));')
            continue
        # the tiles of a box, one (index, tile) row each (timeTiles, spaceTimeTiles): a table function
        # per declared form, its shorter forms the trailing SQL defaults allow
        _bt = shape_box_tiles(f)
        if _bt:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            for j, (s_, ins_, bound_) in enumerate(_bt):
                for k_ in box_tile_forms(s_, ins_):
                    tag = f"s{j}_a{k_}"
                    S_ = f"Tiles_{f['name']}_{tag}"
                    types_ = [TILE_BOX_IN[base(ins_[0]["canonical"])][1]] + \
                             [_tile_arg(p)[0] for p in ins_[1:k_]]
                    nms = [reg_name(nm, f) for nm in reg_names(f, s_.get("sqlName") or f["sqlfn"], aliases)
                           if (reg_name(nm, f), tuple(types_)) not in TILE_REGISTERED]
                    if not nms:
                        continue
                    bodies.append(emit_box_tiles(f, tag, s_, ins_, bound_, k_))
                    for nm in nms:
                        TILE_REGISTERED.add((nm, tuple(types_)))
                        specific_regs.append(f'    loader.RegisterFunction(TableFunction("{nm}", '
                                             f'{{{", ".join(types_)}}}, {S_}ExecFn, {S_}BindFn, {S_}InitFn));')
            continue
        # one row of values handed back through out-parameters (asMVTGeom): a STRUCT scalar per
        # declared signature, over every argument count its defaults allow
        _ro = shape_row_out(f)
        if _ro:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            for j, (s_, ins_, ms_) in enumerate(_ro):
                tag = f"row{j}"
                rt_ = "LogicalType::STRUCT({%s})" % ", ".join(
                    '{"%s", %s}' % (c["name"], m[0]) for c, m in ms_)
                acc_ = SIG_TEMPORAL_ACC[s_["args"][0]]
                regs_ = []
                for k_ in box_tile_forms(s_, ins_):
                    types_ = tuple([acc_] + [_row_arg(p, a)[0] for p, a in zip(ins_[1:k_], s_["args"][1:k_])])
                    for nm in reg_names(f, s_.get("sqlName") or f["sqlfn"], aliases):
                        if (reg_name(nm, f), types_) not in SPLIT_REGISTERED:
                            regs_.append((reg_name(nm, f), types_))
                if not regs_:
                    continue
                bodies.append(emit_row_out(f, tag, s_, ins_, ms_))
                for nm, types_ in regs_:
                    SPLIT_REGISTERED.add((nm, types_))
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{nm}", {{{", ".join(types_)}}}, {rt_}, Gen_{f["name"]}_{tag}));')
            continue
        # the pieces of a temporal value with their bins (timeSplit, spaceTimeSplit): a table
        # function in-out per declared form, one body per form over every temporal type
        _sp = shape_split(f)
        if _sp:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            for s_, ins_, bound_, bins_ in _sp:
                acc_ = SIG_TEMPORAL_ACC[s_["args"][0]]
                key_ = split_body_key(f, s_, bound_, bins_)
                cols_ = ", ".join('"%s"' % c["name"] for c in s_["columns"])
                for k_ in box_tile_forms(s_, ins_):
                    S_ = f"Split_{f['name']}_{len(SPLIT_BODIES)}" if key_ not in SPLIT_BODIES else None
                    types_ = [acc_] + [_row_arg(p, t)[0] for p, t in zip(ins_[1:k_], s_["args"][1:k_])]
                    nms = [reg_name(nm, f) for nm in reg_names(f, s_.get("sqlName") or f["sqlfn"], aliases)
                           if (reg_name(nm, f), tuple(types_)) not in SPLIT_REGISTERED]
                    if not nms:
                        continue
                    if S_:
                        SPLIT_BODIES[key_] = S_
                        bodies.append(emit_split(f, S_, s_, ins_, bound_, bins_))
                    for nm in nms:
                        SPLIT_REGISTERED.add((nm, tuple(types_)))
                        specific_regs.append(f'    loader.RegisterFunction({SPLIT_BODIES[key_]}Table(TableFunction('
                                             f'"{nm}", {{{", ".join(types_)}}}, nullptr), {acc_}, {{{cols_}}}));')
            continue
        # the boxes of a spatial value and the tile of a point (spaceBoxes, getSpaceTile): a scalar
        # per declared form over the first operand types its signatures name
        _bs = shape_box_scalars(f)
        if _bs:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            first_, groups_, ret_ = _bs
            rt_ = "LogicalType::LIST(StboxType::stbox())" if ret_ == "list" else "StboxType::stbox()"
            for j, (s_, ins_, bound_, firsts_) in enumerate(groups_):
                accs_ = ([SIG_TEMPORAL_ACC[a] for a in firsts_] if first_ == "temporal"
                         else ["MobilityDuckGeometryType()"])
                for k_ in box_tile_forms(s_, ins_):
                    tag = f"s{j}_a{k_}"
                    tail_ = [_tile_arg(p)[0] for p in ins_[1:k_]]
                    sql_ = s_.get("sqlName") or f["sqlfn"]
                    regs_ = []
                    for acc in accs_:
                        types_ = tuple([acc] + tail_)
                        for nm in reg_names(f, sql_, aliases):
                            if (reg_name(nm, f), types_) not in TILE_REGISTERED:
                                regs_.append((reg_name(nm, f), types_))
                    if not regs_:
                        continue
                    bodies.append(emit_box_scalars(f, first_, tag, s_, ins_, bound_, k_, ret_))
                    for nm, types_ in regs_:
                        TILE_REGISTERED.add((nm, types_))
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{nm}", {{{", ".join(types_)}}}, {rt_}, Gen_{f["name"]}_{tag}));')
            continue
        # a temporal value or a geometry followed by three or more scalars (rotate, affine),
        # registered over the types its signatures declare, as the restriction groups' are
        _nary = shape_nary_scalars(f)
        if _nary:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            first, tail, ret = _nary
            bodies.append(emit_nary_scalars(f, first, tail, ret)); n_ter += 1
            rest = "".join(", " + t[0] for t in tail)
            if first == "geo" and ret.startswith("cont:"):
                # one GEOMETRY stands for the geometry and geography signatures alike, as
                # #shape_array reads a geometry first; the container is the one the first
                # declared signature answers (the box both declare, the geomset of set(geometry)
                # where set(geography) answers a geogset), one registration per argument list
                rcb = ret.split(":", 1)[1]
                rs = [CONT_SQL_ACC[rcb].get(s.get("ret")) for s in f.get("sqlSignatures") or []
                      if len(s.get("args") or []) == 1 + len(tail)]
                pairs = [("MobilityDuckGeometryType()", r, [f["sqlfn"]])
                         for r in [x for x in rs if x][:1]]
            elif first in ("geo", "geoarr") and ret in ("geo", "geo:out"):
                pairs = [("MobilityDuckGeometryType()" if first == "geo"
                          else "LogicalType::LIST(MobilityDuckGeometryType())",
                          "MobilityDuckGeometryType()", [f["sqlfn"]])]
            elif first in ("geo", "geoarr"):
                # the signatures over a geometry, under their own names and results: a
                # temporal value typed by the signature (tgeompoint(geometry)), a by-value result
                # as #scalar_ret4 registers it (numPoints(geometry), distance(geometry, geometry)),
                # a text as the temporal arm below types one (asText(geometry, integer));
                # the geography signatures read a geodetic value DuckDB's GEOMETRY does not carry
                a0 = ("MobilityDuckGeometryType()" if first == "geo"
                      else "LogicalType::LIST(MobilityDuckGeometryType())")
                pairs, seen_ = [], set()
                for s in f.get("sqlSignatures") or []:
                    if (s.get("args") or [None])[0] != ("geometry" if first == "geo" else "geometry[]") \
                            or len(s["args"]) != 1 + len(tail):
                        continue
                    r = (scalar_ret4(f)[0] if ret == "scalar" else
                         "LogicalType::VARCHAR" if ret == "text" else
                         SIG_TEMPORAL_ACC.get(s.get("ret")))
                    nm0 = s.get("sqlName") or f["sqlfn"]
                    if r and (nm0, r) not in seen_:
                        seen_.add((nm0, r))
                        pairs.append((a0, r, [nm0]))
            elif first.startswith("cont:"):
                # the operand's and the return's container types per declared signature, as
                # #container_scalar_sigs reads one (CONT_SQL_ACC), under the signature's own name
                # (shiftScale(tstzspan, interval, interval) beside the shift and scale its
                # siblings bind; span(intspanset) answering intspan); a trailing SQL default also
                # registers the shorter form through Gen_<fn>_d (tprecision(tstzset, interval))
                acc_ = CONT_SQL_ACC[first.split(":", 1)[1]]
                racc_ = CONT_SQL_ACC[ret.split(":", 1)[1]]
                short = "".join(", " + t[0] for t in tail[:-1])
                dflt, seen = None, set()
                for s in f.get("sqlSignatures") or []:
                    if len(s.get("args") or []) != 1 + len(tail) or s["args"][0] not in acc_ \
                            or s.get("ret") not in racc_:
                        continue
                    a, r = acc_[s["args"][0]], racc_[s["ret"]]
                    nm0 = s.get("sqlName") or f["sqlfn"]
                    defs = s.get("argDefaults") or []
                    forms = [(rest, "")]
                    if defs and defs[-1] is not None and not any(d is not None for d in defs[:-1]):
                        lit = forward_literal(classify(f)[0][-1], defs[-1])
                        if lit is not None:
                            dflt = lit
                            forms.append((short, "_d"))
                    for rr, sfx in forms:
                        for nm in reg_names(f, nm0, aliases, "{x%s}" % rr):
                            reg = (f'    RegisterMeosFunction(loader, ScalarFunction('
                                   f'"{reg_name(nm, f)}", {{{a}{rr}}}, {r}, Gen_{f["name"]}{sfx}));')
                            if reg not in seen:
                                seen.add(reg)
                                specific_regs.append(reg)
                if dflt is not None:
                    bodies.append(emit_nary_scalars(f, first, tail, ret, dflt))
                continue
            else:
                _sc = reg_scope(f["name"])
                accs_ = sig_declared_accs(f) or (_sc[1] if _sc and _sc[0] == "types" else None) or []
                pairs = []
                for a in accs_:
                    r = ("MobilityDuckGeometryType()" if ret in ("geo", "geo:out") else
                         "LogicalType::VARCHAR" if ret == "text" else
                         (sig_declared_ret(f, a, 1 + len(tail))
                          or ret_temporal_type(f["name"], a, f.get("group"), f.get("sqlReturnType"))))
                    # under the name its signatures at this arity declare (geoMeasure, where the
                    # function's other signatures are geometry(tgeompoint))
                    at = [s for s in f.get("sqlSignatures") or []
                          if len(s.get("args") or []) == 1 + len(tail)]
                    nms = sorted({s.get("sqlName") or f["sqlfn"] for s in at
                                  if s["args"][0] == _acc_sqlname(a)})
                    if at and not nms:
                        continue    # a type no signature at this arity takes first
                    pairs.append((a, r, nms or [f["sqlfn"]]))
            # a trailing SQL default also registers the shorter form through Gen_<fn>_d, as the
            # container arm above does (extendedKalmanFilter(tfloat, float, float, float)); the
            # defaults before it are the shorter records #project_signature_forms forwards
            # (asMFJSON(tfloat, integer, integer) here, asMFJSON(tfloat, integer) there)
            forms, dflt = [(rest, "")], None
            for s in f.get("sqlSignatures") or []:
                defs = s.get("argDefaults") or []
                if len(s.get("args") or []) == 1 + len(tail) and defs and defs[-1] is not None:
                    dflt = forward_literal(classify(f)[0][-1], defs[-1])
                    break
            if dflt is not None:
                forms.append(("".join(", " + t[0] for t in tail[:-1]), "_d"))
                bodies.append(emit_nary_scalars(f, first, tail, ret, dflt))
            for a, r, nms in pairs:
                for rr, sfx in forms:
                    for nm in [x for nm0 in nms for x in reg_names(f, nm0, aliases, "{x%s}" % rr)]:
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {{{a}{rr}}}, {r}, Gen_{f["name"]}{sfx}));')
            continue
        # a set, span or span set handing its value back through an out-parameter
        # (valueN(intset, integer)), registered over the container type each signature declares
        _cop = shape_cont_outparam(f)
        if _cop:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            ctail, cdt, ccloc, ccpp, cout = _cop
            bodies.append(emit_cont_outparam(f, ctail, ccloc, ccpp, cout)); n_bin += 1
            cacc = CONT_SQL_ACC[base(classify(f)[0][0]["canonical"])]
            crest = "".join(", " + t[0] for t in ctail)
            cseen = set()
            for s in f.get("sqlSignatures") or []:
                if len(s.get("args") or []) != 1 + len(ctail) or s["args"][0] not in cacc:
                    continue
                for nm in reg_names(f, s.get("sqlName") or f["sqlfn"], aliases, "{x%s}" % crest):
                    reg = (f'    RegisterMeosFunction(loader, ScalarFunction('
                           f'"{reg_name(nm, f)}", {{{cacc[s["args"][0]]}{crest}}}, {cdt}, Gen_{f["name"]}));')
                    if reg not in cseen:
                        cseen.add(reg)
                        specific_regs.append(reg)
            continue
        # two geometries handing back a by-value result (bearing(geometry, geometry))
        _gpo = shape_geo_pair_out(f)
        if _gpo:
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            bodies.append(emit_geo_pair_out(f, _gpo[1])); n_bin += 1
            for nm in reg_names(f, f["sqlfn"], aliases):
                specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                     f'"{reg_name(nm, f)}", {{MobilityDuckGeometryType(), '
                                     f'MobilityDuckGeometryType()}}, {_gpo[0]}, Gen_{f["name"]}));')
            continue
        u = shape_emittable(f); b = None if u else shape_binary(f); t = None if (u or b) else shape_ternary(f)
        tt = None if (u or b or t) else shape_binary_tt(f)
        tts = None if (u or b or t or tt) else shape_binary_tt_scalar(f)
        sf = None if (u or b or t or tt or tts) else shape_scalar_first(f)
        gt = None if (u or b or t or tt or tts or sf) else shape_geo_temporal(f)
        ga = None if (u or b or t or tt or tts or sf or gt) else shape_tgeoarr(f)
        pp = None if (u or b or t or tt or tts or sf or gt or ga) else shape_path(f)
        op = None if (u or b or t or tt or tts or sf or gt or ga or pp) else shape_outparam(f)
        bt = None if (u or b or t or tt or tts or sf or gt or ga or pp or op) else shape_bound_tail(f)
        ta = None if (u or b or t or tt or tts or sf or gt or ga or pp or bt) else shape_text_array(f)
        if not u and not b and not t and not tt and not tts and not sf and not gt and not ga and not pp and not op and not bt and not ta:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        sqlfn, fn = f["sqlfn"], f["name"]
        scope, accs = reg_scope(fn) or ("types", None)
        # A generic (`Temporal *`) function whose name carries no type is scoped "all" by
        # reg_scope and blanket-registered over AllTypes()+geo. When the catalog declares its
        # concrete overloads, register over exactly that set instead (the SoT) — dropping the
        # over-registrations (minInstant on tbool/geo, tintInst on all nine). Per-type C fns
        # keep their name scope (the type is in the canonical MEOS symbol, not a heuristic).
        if scope == "all":
            _declared = sig_declared_accs(f)
            if _declared is not None:
                scope, accs = "types", _declared
        # Geo spatial-RELATIONSHIP predicates (group *_rel_ever / *_rel_temp) have NON-UNIFORM
        # per-type support that the `_tgeo`/`_tpoint` name heuristic cannot express and over-expands:
        #   eTouches/eContains/eCovers -> tgeometry only (points use the trajectory-based _tpoint_geo
        #     for touches; are undefined for the others); eIntersects/eDisjoint -> all four geo types;
        #     eDwithin -> mixed; the _tgeo_tgeo T x T forms mirror this.
        # The catalog sqlSignatures are the SoT for exactly which temporal types each backing is
        # CREATE FUNCTION'd over -> scope every relationship backing (both the Temporal x geometry and
        # the Temporal x Temporal shapes) by them. This stops the generic _tgeo_geo from shadowing the
        # point types, binds the point-specific _tpoint_geo to tgeompoint, and drops the fabricated
        # geodetic/cross-type overloads MEOS never declares. The restrictions read the same SoT: tgeo_at_geom
        # and tpoint_at_geom both carry atGeometry, and only their declared types keep one of them per
        # signature; atStbox is declared over neither tgeography nor the other geodetic forms.
        # The spatial accessors read it too: tgeo_traversed_area is named for every geo type and
        # declared over tgeometry and tgeography alone.
        if re.search(r'_(rel_(ever|temp)|restrict)$', f.get("group") or "") or \
                (f.get("group") or "") == "meos_geo_accessor":
            _gaccs = sig_declared_accs(f)
            if _gaccs is not None:
                scope, accs = "types", _gaccs
        if u:
            kind, dret = u; n_un += 1
            bodies.append(emit_body(f, kind))
            argsig = "{type}" if scope == "all" else None
            spec_sig = "{%s}"
        elif b:
            kind, dret, arg2 = b; n_bin += 1
            # a retired kernel declared over each of its types in the commuted order alone
            # (#sig_only_commuted) registers no call in its own order, so only its commuted
            # body (Gen_<fn>_rev) is emitted
            if not (scope != "all" and retired(f) and accs
                    and all(sig_only_commuted(f, a) for a in accs)):
                bodies.append(emit_body_binary(f, kind, arg2))
            argsig = "{type, %s}" % arg2[0]
            spec_sig = "{%%s, %s}" % arg2[0]
        elif t:
            kind, dret, arg2, arg3 = t; n_ter += 1
            bodies.append(emit_body_ternary(f, kind, arg2, arg3))
            argsig = "{type, %s, %s}" % (arg2[0], arg3[0])
            spec_sig = "{%%s, %s, %s}" % (arg2[0], arg3[0])
        elif op:
            _k, dret, okind, vary, tail, sig, ocanon = op; n_un += 1
            bodies.append(emit_body_outparam(f, dret, okind, vary, tail, sig, ocanon))
            _rest = "".join(", %s" % x for x in sig)
            argsig = "{type%s}" % _rest
            spec_sig = "{%%s%s}" % _rest
        elif bt:
            kind, dret, vary, tail, sig = bt; n_ter += 1
            bodies.append(emit_body_bound_tail(f, kind, vary, tail, sig))
            _rest = "".join(", %s" % x for x in sig[1:])
            argsig = "{type, %s%s}" % (sig[0], _rest)
            spec_sig = "{%%s, %s%s}" % (sig[0], _rest)
        elif ta:
            kind, dret, tail, sig = ta; n_ter += 1
            # `scope, accs` above reads reg_scope, which resolves TEMPORAL scope and answers
            # None for every set name; the set operand takes the set map the shape already
            # cleared it on, the way the set emit paths below read set_reg_scope.
            # A base value registers over its own type alone.
            if kind == "set":
                scope, accs = set_reg_scope(fn)
            elif kind.startswith("base:"):
                scope, accs = "types", [PTR_IN[kind.split(":", 1)[1]][0]]
            bodies.append(emit_body_text_array(f, kind, tail, sig))
            _rest = "".join(", %s" % x for x in sig[1:])
            argsig = "{type, %s%s}" % (sig[0], _rest)
            spec_sig = "{%%s, %s%s}" % (sig[0], _rest)
            # A set operand reaches no #shape_sig_call, so the forms its trailing SQL defaults
            # allow (jsonbsetExtractPath without its null handling, jsonbsetInsert without its
            # `after`) are registered here, each its own body Gen_<fn>_v<k>
            if kind == "set":
                for k, (ftail, fsig) in enumerate(text_array_default_forms(f, tail), 1):
                    bodies.append(emit_body_text_array(f, kind, ftail, fsig, sfx="_v%d" % k))
                    _frest = "".join(", %s" % x for x in fsig)
                    for a in accs:
                        for nm in reg_names(f, sqlfn, aliases, None):
                            specific_regs.append(
                                f'    RegisterMeosFunction(loader, ScalarFunction('
                                f'"{reg_name(nm, f)}", {{{a}{_frest}}}, '
                                f'{ret_set_type(fn, a)}, Gen_{fn}_v{k}));')
        elif tt:
            kind, dret = tt; n_bin += 1
            bodies.append(emit_binary_tt(f, kind))
            argsig = "{type, type}"
            spec_sig = "{%s, %s}"
        elif tts:
            kind, dret, arg3 = tts; n_ter += 1
            bodies.append(emit_binary_tt_scalar(f, kind, arg3))
            argsig = "{type, type, %s}" % arg3[0]
            spec_sig = "{%%s, %%s, %s}" % arg3[0]
        elif sf:
            kind, dret, arg1 = sf; n_bin += 1
            bodies.append(emit_scalar_first(f, kind, arg1))
            argsig = "{%s, type}" % arg1[0]
            spec_sig = "{%s, %%s}" % arg1[0]
        elif gt:
            kind, dret, geo_first, has_dbl = gt
            if has_dbl: n_ter += 1
            else: n_bin += 1
            bodies.append(emit_geo_temporal(f, kind, geo_first, has_dbl))
            slots = ["MobilityDuckGeometryType()", "%s"] if geo_first else ["%s", "MobilityDuckGeometryType()"]
            if has_dbl: slots.append("LogicalType::DOUBLE")
            spec_sig = "{" + ", ".join(slots) + "}"       # geo rels are always scope=='types'
            argsig = spec_sig.replace("%s", "type")
        elif ga:
            # NxN array-of-temporal scalars over LIST(<geo>) x LIST(<geo>), registered over exactly
            # the element geo types the catalog CREATE FUNCTION's them for (sqlSignatures = SoT).
            # Self-contained (own registration + continue), like the table-fn path. Two forms:
            #   minDistance -> DOUBLE ; the *Pairs SRFs -> LIST(STRUCT(i,j[,periods])) (UNNEST to rows).
            n_bin += 1
            have = set()
            for s in (f.get("sqlSignatures") or []):
                for a in s.get("args", []):
                    bt = a[:-2] if a.endswith("[]") else a
                    if bt in SIG_TEMPORAL_ACC:
                        have.add(bt)
            elems = [SIG_TEMPORAL_ACC[t] for t in SIG_TEMPORAL_ACC if t in have]
            if ga[0] == "scalar_double":
                bodies.append(emit_tgeoarr_scalar(f))
                for a in elems:
                    for nm in reg_names(f, sqlfn, aliases):
                        specific_regs.append(
                            f'    RegisterMeosFunction(loader, ScalarFunction('
                            f'"{reg_name(nm, f)}", {{LogicalType::LIST({a}), LogicalType::LIST({a})}}, '
                            f'LogicalType::DOUBLE, Gen_{fn}));')
            else:
                _pk, has_dist, has_periods = ga
                bodies.append(emit_pairs_scalar(f, has_dist, has_periods))
                sfields = '{"i", LogicalType::INTEGER}, {"j", LogicalType::INTEGER}'
                if has_periods:
                    sfields += ', {"periods", SpansetTypes::tstzspanset()}'
                rett = f"LogicalType::LIST(LogicalType::STRUCT({{{sfields}}}))"
                for a in elems:
                    slots = f"LogicalType::LIST({a}), LogicalType::LIST({a})"
                    if has_dist:
                        slots += ", LogicalType::DOUBLE"
                    if pairs_spheroid(f):
                        slots += ", LogicalType::BOOLEAN"
                    for nm in reg_names(f, sqlfn, aliases):
                        specific_regs.append(
                            f'    RegisterMeosFunction(loader, ScalarFunction('
                            f'"{reg_name(nm, f)}", {{{slots}}}, {rett}, Gen_{fn}));')
            continue
        else:
            # array-return-struct shape -> the canonical SETOF surface = a DuckDB TABLE function
            # (registered via loader.RegisterFunction, NOT the scalar path). Over AllTypes + geo
            # via the {type, type} placeholder the writer wraps in its AllTypes/geo loops.
            n_bin += 1
            bodies.append(emit_path_table(f))
            # The NAME scope, not the sqlSignatures-narrowed one: the generic `temporal_*`
            # path function keeps its blanket registration exactly as before.
            _psc = reg_scope(fn) or ("all", None)
            for nm in reg_names(f, sqlfn, aliases):
                if _psc[0] == "all":
                    generic_regs.append(
                        f'        loader.RegisterFunction(TableFunction("{reg_name(nm, f)}", {{type, type}}, '
                        f'PathExec_{fn}, PathBindFn_{fn}, PathInit_{fn}));')
                else:
                    # A family that owns its own path table function registers over ITS OWN
                    # type, like the scalar branch below. The {type, type} placeholder rides
                    # the AllTypes + spatial loops, so emitting a family function there
                    # registers it for every temporal type and COLLIDES with the generic one
                    # on each: DuckDB refuses the extension at load with "Failed to add new
                    # function overloads to function <name>: function already exists".
                    for acc in _psc[1] or []:
                        specific_regs.append(
                            f'    loader.RegisterFunction(TableFunction("{reg_name(nm, f)}", {{{acc}, {acc}}}, '
                            f'PathExec_{fn}, PathBindFn_{fn}, PathInit_{fn}));')
            continue
        # Names to register: the native sqlfn + any portable bare-name alias the pin
        # assigns to this fn's operator (catalog portableAliases is the SoT — invent
        # nothing). The alias reuses the SAME backing body ([[aliases-reuse-backing]]).
        # A retired group's temporal pair registers exactly the pairs MobilityDB declares, the
        # commuted one through `Gen_<fn>_rev`: one scope type for both operands would put
        # tdistance_trgeometry_tpoint over (trgeometry, trgeometry), the pair of
        # tdistance_trgeometry_trgeometry
        _ttpairs = sig_tt_pairs(f) if (tt and retired(f)) else None
        if _ttpairs and any(p[0] != p[1] or p[3] for p in _ttpairs):
            if any(p[3] for p in _ttpairs):
                bodies.append(emit_binary_tt(f, kind, rev=True))
            for a0, a1, ra, rv, snm in _ttpairs:
                _r = (ra or ret_temporal_type(fn, a0, f.get("group"), f.get("sqlReturnType"))
                      if dret == "MD_TEMPORAL" else dret)
                # the operator is the function's: a signature under another name
                # (tjsonbContained, contains_tjsonb_tjsonb over its operands swapped) takes
                # that name alone, never the operator of the name it computes
                for nm in (reg_names(f, snm, aliases, argsig) if snm == sqlfn else [snm]):
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{{a0}, {a1}}}, {_r}, '
                                         f'Gen_{fn}{"_rev" if rv else ""}));')
            continue
        names = reg_names(f, sqlfn, aliases, argsig)
        if scope == "all":
            rett = (ret_temporal_type(fn, "type", f.get("group"), f.get("sqlReturnType")) if dret == "MD_TEMPORAL"
                    else ret_set_type(fn, "type") if dret == "MD_SET" else dret)
            for nm in names:
                generic_regs.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                    f'"{reg_name(nm, f)}", {argsig}, {rett}, Gen_{fn}));')
        else:
            for a in accs:
                # a retired binary kernel declared over this type in the commuted order alone
                # registers that order below (Gen_<fn>_rev), never its own
                if b and retired(f) and sig_only_commuted(f, a):
                    continue
                sig = spec_sig % ((a,) * spec_sig.count("%s"))   # 1 or 2 accessor slots
                r2 = (ret_temporal_type(fn, a, f.get("group"), f.get("sqlReturnType")) if dret == "MD_TEMPORAL"
                      else ret_set_type(fn, a) if dret == "MD_SET" else dret)
                if dret == "MD_TEMPORAL":
                    r2 = sig_declared_ret(f, a, sig.count(",") + 1) or r2
                # a retired group's signature of the same arguments under another name
                # (rotate(tgeompoint, float) beside rotateZ(tgeompoint, float), both over
                # tgeo_rotate_z) registers under that name too
                more = sorted({s["sqlName"] for s in f.get("sqlSignatures") or []
                               if retired(f) and s.get("sqlName") and s["sqlName"] != sqlfn
                               and (s.get("args") or [None])[0] == _acc_sqlname(a)
                               and len(s["args"]) == sig.count(",") + 1}) if not u else []
                for nm in names + [x for m in more for x in reg_names(f, m, aliases, argsig)
                                   if x not in names]:
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {sig}, {r2}, Gen_{fn}));')
        # THE COMMUTED OVERLOAD. Six geo backings are CREATE FUNCTION'd in BOTH operand orders
        # over one MEOS kernel — `tDistance(trgeometry, geometry)` beside
        # `tDistance(geometry, trgeometry)` — because MobilityDB gives each order its own PG
        # wrapper and the commuted one swaps the arguments into the same call
        # (`Tdistance_geo_trgeometry` -> `tdistance_trgeometry_geo`). `sig_geo_first` answers None
        # there, so the block above registers the kernel's order alone and the declared commuted
        # signature reaches no surface. Emit it as its own body: one `Gen_<fn>_rev` beside
        # `Gen_<fn>`, over exactly the types THAT order declares (`sig_geo_accs`), never the union.
        # ⛔ A SECOND BODY, NOT A SECOND REGISTRATION OF THE FIRST: the two differ in which vector
        # carries which operand, and re-emitting one `Gen_` name is a C++ redefinition the load
        # refuses.
        if gt:
            _commuted = not geo_first
            _caccs = sig_geo_accs(f, _commuted)
            if _caccs and sig_geo_first(f) is None:
                bodies.append(emit_geo_temporal(f, kind, _commuted, has_dbl, suffix="_rev"))
                _cslots = ["MobilityDuckGeometryType()", "%s"] if _commuted \
                    else ["%s", "MobilityDuckGeometryType()"]
                if has_dbl:
                    _cslots.append("LogicalType::DOUBLE")
                _cspec = "{" + ", ".join(_cslots) + "}"
                _cnames = reg_names(f, sqlfn, aliases, _cspec.replace("%s", "type"))
                for a in _caccs:
                    _csig = _cspec % ((a,) * _cspec.count("%s"))
                    _cr = (ret_temporal_type(fn, a, f.get("group"), f.get("sqlReturnType"))
                           if dret == "MD_TEMPORAL" else dret)
                    if dret == "MD_TEMPORAL":
                        _cr = sig_declared_ret(f, a, _csig.count(",") + 1) or _cr
                    for nm in _cnames:
                        specific_regs.append(
                            f'    RegisterMeosFunction(loader, ScalarFunction('
                            f'"{reg_name(nm, f)}", {_csig}, {_cr}, Gen_{fn}_rev));')
        # A retired group's binary kernel declared in both orders (nearestApproachDistance over
        # (tcbuffer, cbuffer) and (cbuffer, tcbuffer), one MEOS function) registers the commuted
        # order through `Gen_<fn>_rev`, as the box and the geometry pairs do (#sig_commuted_accs)
        if b and retired(f) and not kind.startswith("outval:") and kind != "outgeo":
            _raccs = sig_commuted_accs(f)
            if _raccs:
                bodies.append(emit_body_binary_rev(f, kind, arg2))
                for a in _raccs:
                    _r = ((sig_declared_ret(f, a, 2)
                           or ret_temporal_type(fn, a, f.get("group"), f.get("sqlReturnType")))
                          if dret == "MD_TEMPORAL" else dret)
                    for nm in reg_names(f, sqlfn, aliases, argsig):
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {{{arg2[0]}, {a}}}, {_r}, Gen_{fn}_rev));')
        # A (temporal, scalar-param DEFAULT)->temporal fn (round's precision integer DEFAULT 0)
        # is callable at the shorter arity; emit the (temporal)->temporal overload with the
        # catalog default substituted, over the same types.
        if b and kind == "temporal" and dret == "MD_TEMPORAL" and trailing_arg_default(f):
            dflt = trailing_default_cpp(f)
            subcast = "" if base(f["returnType"]["canonical"]) == "Temporal" else "(Temporal *) "
            bodies.append(emit_defaulted_unary_temporal(fn, subcast, dflt))
            if scope == "all":
                rett = ret_temporal_type(fn, "type", f.get("group"), f.get("sqlReturnType"))
                for nm in names:
                    generic_regs.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{type}}, {rett}, Gen_{fn}_d));')
            else:
                for a in accs:
                    r2 = ret_temporal_type(fn, a, f.get("group"), f.get("sqlReturnType"))
                    r2 = sig_declared_ret(f, a, 1) or r2
                    for nm in names:
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {{{a}}}, {r2}, Gen_{fn}_d));')
        # A (temporal, scalar, scalar-param DEFAULT)->X fn (tquadbin(tgeompoint, integer[,
        # borderInc DEFAULT TRUE])) is callable one argument shorter too: the same overload one
        # position up, the binary body with the trailing default substituted.
        if t and trailing_arg_default(f):
            # The default reaches the kernel the way the argument it stands for does: a by-value
            # scalar as its C++ literal, a text argument through the marshalling its column takes
            # (null_handle_type_from_string of 'raise_exception'), the literal as its string_t, a
            # timestamptz or interval literal through the MEOS parser of its type, which reads it
            # as the SQL default is read (a timestamptz in the session's zone).
            _raw = trailing_arg_default(f)
            _a3 = t[3]
            if _a3[1] == "string_t":
                _lit = '"%s"' % _raw.strip().strip("'")
                dflt = _a3[2].replace("a2", "string_t(%s)" % _lit)
            elif _a3[1] == "timestamp_tz_t":
                dflt = 'timestamptz_in("%s", -1)' % _raw.strip().strip("'")
            elif _a3[1] == "interval_t":
                dflt = 'MeosIntervalLiteral("%s")' % _raw.strip().strip("'")
            else:
                dflt = sql_default_to_cpp(_raw)
            bodies.append(emit_defaulted_ternary(f, kind, arg2, dflt))
            if scope == "all":
                rett = (ret_temporal_type(fn, "type", f.get("group"), f.get("sqlReturnType"))
                        if dret == "MD_TEMPORAL" else dret)
                for nm in names:
                    generic_regs.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{type, {arg2[0]}}}, {rett}, Gen_{fn}_d));')
            else:
                for a in accs:
                    r2 = dret
                    if dret == "MD_TEMPORAL":
                        r2 = (sig_declared_ret(f, a, 2)
                              or ret_temporal_type(fn, a, f.get("group"), f.get("sqlReturnType")))
                    for nm in names:
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {{{a}, {arg2[0]}}}, {r2}, Gen_{fn}_d));')
        # The shorter call of a retired group's temporal pair with a defaulted third argument
        # (insert(tint, tint) for insert(tint, tint, connect boolean DEFAULT TRUE)), registered
        # over the same pairs as the full call, as the ternary's above
        if tts and retired(f) and trailing_arg_default(f) and arg3[1] not in ("string_t",):
            dflt = trailing_default_cpp(f)
            bodies.append(emit_binary_tt(f, kind, dflt=dflt))
            for a in (accs if scope != "all" else []):
                r2 = dret
                if dret == "MD_TEMPORAL":
                    r2 = (sig_declared_ret(f, a, 2)
                          or ret_temporal_type(fn, a, f.get("group"), f.get("sqlReturnType")))
                for nm in names:
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{{a}, {a}}}, {r2}, Gen_{fn}_d));')
        # Same shorter-arity overload for a (Temporal, scalar-param DEFAULT)->SCALAR fn
        # (duration(temporal[,boolean]) DEFAULT FALSE; asText/asEWKT(tspatial[,int]) DEFAULT 15):
        # the 1-arg form is canonical SQL but geo-only-hand today — generate it for every type
        # so a new family inherits it too. The return type is the fixed scalar dret.
        if b and kind.startswith("scalar:") and trailing_arg_default(f):
            dflt = trailing_default_cpp(f)
            bodies.append(emit_defaulted_unary_temporal_scalar(f, dflt))
            if scope == "all":
                for nm in names:
                    generic_regs.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{type}}, {dret}, Gen_{fn}_d));')
            else:
                for a in accs:
                    for nm in names:
                        specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
        # the same shorter overload of a geometry-returning one (traversedArea(tgeometry))
        if b and kind == "geo" and trailing_arg_default(f) and scope != "all":
            dflt = trailing_default_cpp(f)
            bodies.append(emit_defaulted_unary_geo(f, dflt))
            for a in accs:
                for nm in names:
                    specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
    # CONTAINER SCALARS — one registration per declared signature, over the body whose operand
    # order it spells (shape_container_scalar).
    for f in fns:
        ops = shape_container_scalar(f)
        if ops is None:
            continue
        sigs = container_scalar_sigs(f, ops)
        if not sigs:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        n_set += 1
        fn = f["name"]
        dret = scalar_ret4(f)[0]
        for rev in sorted({r for _a, r, _n in sigs}):
            set_bodies.append(emit_container_scalar(f, ops, rev))
        for (a0, a1), rev, sqlnm in sigs:
            body = f"Gen_{fn}_rev" if rev else f"Gen_{fn}"
            for nm in reg_names(f, sqlnm, aliases):
                set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{{a0}, {a1}}}, {dret}, {body}));')
    # SET family — separate loop (the temporal path above is untouched).
    for f in fns:
        s = shape_set(f)
        if s is None:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        kind, dret = s
        # (Set, scalar PARAM)->Set (round/setSRID/transform): the 2nd arg is a precision/
        # SRID, not a set element, so the set type comes from the catalog signature, not the
        # element scalar. Skip entirely when the catalog declares only extended (non-core)
        # sets -> no body emitted (else an unused static), no registration.
        sp = set_scalar_param_sigs(f) if kind.startswith("setsc_set:") else None
        if sp is not None and not sp:
            continue
        # (Set, scalar element)->Set whose declared signatures name only sets this surface does not
        # register: no body, no registration, as for the scalar-param case above.
        ep = (declared_element_pairs(f, kind.startswith("setsc_set:"))
              if sp is None and kind.startswith(("setsc_set:", "scset_set:")) else None)
        if ep is not None and not ep:
            continue
        n_set += 1
        set_bodies.append(emit_set(f, kind))
        fn, sqlfn = f["name"], f["sqlfn"]
        # portable bare-name alias; normalize the doxygen `@`-escape (sqlop "\@>" -> "@>").
        names = reg_names(f, sqlfn, aliases)
        # element-typed predicates: accessor from the scalar element type, BOOLEAN ret.
        if kind.startswith("setsc_set:") or kind.startswith("scset_set:"):
            # (Set, scalar element) -> Set, and its reversed (scalar element, Set) order. The
            # registered signature follows the C parameter order so it matches the emitted body.
            b = kind.split(':')[1]
            scd = "LogicalType::VARCHAR" if b == "text" else SCALAR_ARG[b][0]
            setfirst = kind.startswith("setsc_set:")
            # scalar-param: register over the catalog-declared core set types (round->floatset);
            # element-add: register over the set each declared signature names
            # (setUnion(intset, integer)->intset, jsonbsetDelete(jsonbset, text)->jsonbset); a
            # function the catalog declares no signature for takes the element's set type.
            pairs = sp if sp is not None else (ep or [(ELEM_TO_SET[b], ELEM_TO_SET[b], None)])
            dflt = next((d for *_, d in pairs if d is not None), None)
            for acc, rett, _d in pairs:
                sig = f"{{{acc}, {scd}}}" if setfirst else f"{{{scd}, {acc}}}"
                for nm in names:
                    set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {sig}, {rett}, Gen_{fn}));')
            # A SQL-optional trailing param (round's precision DEFAULT 0) is callable at the
            # shorter arity; emit the (Set)->Set overload with the catalog default substituted.
            if dflt is not None:
                set_bodies.append(emit_defaulted_unary(fn, "BlobToSet", "SetToBlob", "Set", sql_default_to_cpp(dflt)))
                for acc, rett, _d in pairs:
                    for nm in names:
                        set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                 f'"{reg_name(nm, f)}", {{{acc}}}, {rett}, Gen_{fn}_d));')
            continue
        if kind.startswith("u2text_d:"):   # (Set)->text alone: asText(jsonbset), its digit count bound
            if set_text_by_declared(f):   # scoped by its declared signatures
                for a, _two, one in declared_text_sigs(f):
                    if one:
                        for nm in names:
                            set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                     f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
                continue
            scope, accs = set_reg_scope(fn)
            acc_list = ["type"] if scope == "all" else accs
            sink = set_generic_regs if scope == "all" else set_specific_regs
            for a in acc_list:
                for nm in names:
                    sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
            continue
        if kind.startswith("u2text:"):   # (Set, scalar PARAM)->text: asText(floatset, integer)
            scd = SCALAR_ARG[kind.split(':', 1)[1]][0]
            _, dflt = text_arities(f)
            if dflt is not None:
                set_bodies.append(emit_set(f, "u2text_d:" + str(sql_default_to_cpp(dflt))))
            if set_text_by_declared(f):   # scoped by its declared signatures, each at its arity
                for a, two, one in declared_text_sigs(f):
                    for nm in names:
                        if two:
                            set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                     f'"{reg_name(nm, f)}", {{{a}, {scd}}}, {dret}, Gen_{fn}));')
                        if one:
                            set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                     f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
                continue
            scope, accs = set_reg_scope(fn)
            acc_list = ["type"] if scope == "all" else accs
            sink = set_generic_regs if scope == "all" else set_specific_regs
            for a in acc_list:
                for nm in names:
                    sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                f'"{reg_name(nm, f)}", {{{a}, {scd}}}, {dret}, Gen_{fn}));')
                    if dflt is not None:
                        sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                    f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
            continue
        if kind.startswith("setcsc:"):   # (Set, scalar PARAM)->Set: degrees(floatset, bool)
            b = kind.split(':')[1]; scd = SCALAR_ARG[b][0]
            scope, accs = set_reg_scope(fn)
            dflt = trailing_arg_default(f)
            if dflt is not None:
                set_bodies.append(emit_defaulted_unary(fn, "BlobToSet", "SetToBlob", "Set",
                                                       sql_default_to_cpp(dflt)))
            acc_list = ["type"] if scope == "all" else accs
            sink = set_generic_regs if scope == "all" else set_specific_regs
            for a in acc_list:
                for nm in names:
                    sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                f'"{reg_name(nm, f)}", {{{a}, {scd}}}, {a}, Gen_{fn}));')
                    if dflt is not None:
                        sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                    f'"{reg_name(nm, f)}", {{{a}}}, {a}, Gen_{fn}_d));')
            continue
        if kind.startswith("setsc:") or kind.startswith("scset:"):
            b = kind.split(':')[1]; acc = ELEM_TO_SET[b]
            scd = "LogicalType::VARCHAR" if b == "text" else SCALAR_ARG[b][0]
            sig = "{%s, %s}" % (acc, scd) if kind.startswith("setsc:") else "{%s, %s}" % (scd, acc)
            for nm in names:
                set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {sig}, LogicalType::BOOLEAN, Gen_{fn}));')
            continue
        if kind.startswith("bsc:"):   # (Set, by-value uint64 seed) -> uint64 hash: name-scoped 2-arg {type, UBIGINT}
            argdt = SCALAR_ARG[kind.split(':')[1]][0]
            scope, accs = set_reg_scope(fn)
            if scope == "all":
                for nm in names:
                    set_generic_regs.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                            f'"{reg_name(nm, f)}", {{type, {argdt}}}, {dret}, Gen_{fn}));')
            else:
                for a in accs:
                    for nm in names:
                        set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                 f'"{reg_name(nm, f)}", {{{a}, {argdt}}}, {dret}, Gen_{fn}));')
            continue
        sc = set_reg_scope(fn)
        scope, accs = sc if sc else ("all", None)   # b_set/b_bool (<op>_set_set) -> over AllTypes
        nargs = len(classify(f)[0])
        # A function the `set_` prefix scopes over every set type registers over the set types its
        # own signatures declare when it declares them, as sig_declared_accs narrows the temporal
        # loop: set_out's bound one-argument asText reads the alphanumeric sets, the spatial ones
        # being spatialset_as_text's. The geometry and geography sets keep their loop below.
        if scope == "all":
            _declared = []
            for s in f.get("sqlSignatures") or []:
                a = SET_TYPES.get(s["args"][0]) if s.get("args") else None
                if a and not s.get("typeSupport") and len(s["args"]) == nargs and a not in _declared:
                    _declared.append(a)
            if _declared and len(_declared) < len(SET_TYPES):
                scope, accs = "types", _declared
        argsig = "{type}" if nargs == 1 else "{type, type}"
        spec_sig = "{%s}" if nargs == 1 else "{%s, %s}"
        if scope == "all":
            rett = ret_set_type(fn, "type") if dret == "LogicalType::BLOB" else dret
            for nm in names:
                set_generic_regs.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {argsig}, {rett}, Gen_{fn}));')
            # the geometry and geography sets, which SetTypes::AllTypes() does not hold, over the
            # signatures declared for them (memSize(geomset), setUnion(geogset, geogset))
            for s in f.get("sqlSignatures") or []:
                ga = [GEO_SET_TYPES.get(a) for a in s["args"]]
                if len(ga) != nargs or None in ga:
                    continue
                r2 = GEO_SET_TYPES.get(s.get("ret")) if dret == "LogicalType::BLOB" else dret
                if r2 is None:
                    continue
                for nm in names:
                    set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {{{", ".join(ga)}}}, {r2}, Gen_{fn}));')
        else:
            for a in accs:
                sig = spec_sig % ((a,) * spec_sig.count("%s"))
                r2 = ret_set_type(fn, a) if dret == "LogicalType::BLOB" else dret
                for nm in names:
                    set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {sig}, {r2}, Gen_{fn}));')
    # COLLECTION families (Span + SpanSet) — ONE machinery via descriptor (shape_span/emit_span
    # take C). Per-container generic list (its own AllTypes loop); specific list shared.
    # A base VALUE container reaches functions an earlier pass already emits — `pose_hash` is
    # emitted by the unary pass, while `stbox_hash` reaches the surface only through the bare-hash
    # carve-out below. Whether a container owns a function is therefore not a property of the
    # container: it is whether anything emitted it yet. Read that from the bodies already written
    # rather than restating it as a per-descriptor flag, so a future container inherits the rule.
    _already = {m for acc in (bodies, set_bodies, span_bodies)
                for _g, _line in acc.items
                for m in re.findall(r'\bstatic void Gen_([A-Za-z0-9_]+)\(', _line)}
    for C in [SPAN_C, SPANSET_C, STBOX_C, TBOX_C, TPCBOX_C] + BASEVAL_C:
        gen = {"Span": span_generic_regs, "SpanSet": spanset_generic_regs}.get(C["cbase"])
        for f in fns:
            if f["name"] in _already:
                continue
            s = shape_span(f, C)
            if s is None:
                continue
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            kind, dret = s; n_span += 1
            span_bodies.append(emit_span(f, kind, C))
            fn, sqlfn = f["name"], f["sqlfn"]
            names = reg_names(f, sqlfn, aliases)
            # element predicates: accessor from the scalar element type, BOOLEAN ret (type-specific).
            if kind.startswith("setsc:") or kind.startswith("scset:"):
                b = kind.split(':')[1]; acc = C["elem"][b]; scd = SCALAR_ARG[b][0]
                sig = "{%s, %s}" % (acc, scd) if kind.startswith("setsc:") else "{%s, %s}" % (scd, acc)
                for nm in names:
                    span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                              f'"{reg_name(nm, f)}", {sig}, LogicalType::BOOLEAN, Gen_{fn}));')
                continue
            # mixed span<->spanset positional: typed per the catalog sqlSignatures
            # (intspan x intspanset, ...); accessors from the span + spanset type maps.
            if kind.startswith("b_mix:"):
                _accmap = {**SPAN_TYPES, **SPANSET_TYPES}
                _seen = set()
                for s in (f.get("sqlSignatures") or []):
                    a0, a1 = _accmap.get(s["args"][0]), _accmap.get(s["args"][1])
                    if not (a0 and a1):
                        continue
                    sig = "{%s, %s}" % (a0, a1)
                    if sig in _seen:
                        continue
                    _seen.add(sig)
                    for nm in names:
                        span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                  f'"{reg_name(nm, f)}", {sig}, LogicalType::BOOLEAN, Gen_{fn}));')
                continue
            # set operation between two collections answering a third: one registration per
            # declared signature, its operands and result typed by the span and span set maps
            if kind.startswith("b_cont:"):
                _accmap = {**SPAN_TYPES, **SPANSET_TYPES}
                _seen = set()
                for s in (f.get("sqlSignatures") or []):
                    a0, a1 = _accmap.get(s["args"][0]), _accmap.get(s["args"][1])
                    racc = _accmap.get(s.get("ret"))
                    if not (a0 and a1 and racc):
                        continue
                    for nm in reg_names(f, s.get("sqlName") or sqlfn, aliases):
                        reg = (f'    RegisterMeosFunction(loader, ScalarFunction('
                               f'"{reg_name(nm, f)}", {{{a0}, {a1}}}, {racc}, Gen_{fn}));')
                        if reg not in _seen:
                            _seen.add(reg)
                            span_specific_regs.append(reg)
                continue
            # container-and-value set operation: the operand is the container this element names,
            # and the result is the container the RETURN type names for that same element.
            if kind.startswith("cval:") or kind.startswith("valc:"):
                _k, eb, rbase = kind.split(':', 2)
                acc = C["elem"][eb]; scd = SCALAR_ARG[eb][0]
                racc = RET_CONT_ACC[rbase].get(eb)
                if racc is None:
                    continue
                sig = "{%s, %s}" % (acc, scd) if _k == "cval" else "{%s, %s}" % (scd, acc)
                for nm in names:
                    span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                              f'"{reg_name(nm, f)}", {sig}, {racc}, Gen_{fn}));')
                continue
            # text rendering alone at one argument: the digit count bound to the literal the
            # declared signature passes, as the set loop registers asText(jsonbset).
            if kind.startswith("u2text_d:"):
                acc = C.get("single") or (C["scope"](fn) or (None, []))[1] or declared_receiver_accs(f)
                accs_here = [acc] if isinstance(acc, str) else list(acc)
                for a in accs_here:
                    for nm in names:
                        span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                  f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
                continue
            # text rendering: the (X, int) form the MEOS entry declares, plus the shorter arity
            # the canonical SQL reaches through that argument's DEFAULT.
            if kind.startswith("u2text:"):
                acc = C.get("single") or (C["scope"](fn) or (None, []))[1] or declared_receiver_accs(f)
                accs_here = [acc] if isinstance(acc, str) else list(acc)
                scd = SCALAR_ARG[kind.split(':', 1)[1]][0]
                for a in accs_here:
                    for nm in names:
                        span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                  f'"{reg_name(nm, f)}", {{{a}, {scd}}}, {dret}, Gen_{fn}));')
                _, dflt = text_arities(f)
                if dflt is not None:
                    span_bodies.append(emit_span(f, "u2text_d:" + str(sql_default_to_cpp(dflt)), C))
                    for a in accs_here:
                        for nm in names:
                            span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                      f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
                continue
            # unary (X)->X|scalar: name-scoped (X_*→AllTypes, <elem>X_*→accessor).
            if kind in ("u_span", "u_geo") or kind.startswith("u_scalar:"):
                if C.get("single"):   # box hash carve-out: single type, concrete accessor
                    acc = C["single"]; r = acc if kind == "u_span" else dret
                    for nm in names:
                        box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{{acc}}}, {r}, Gen_{fn}));')
                    continue
                scope, accs = C["scope"](fn)
                if scope == "all":
                    rett = C["ret"](fn, "type") if kind == "u_span" else dret
                    for nm in names:
                        gen.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                   f'"{reg_name(nm, f)}", {{type}}, {rett}, Gen_{fn}));')
                else:
                    for a in accs:
                        r2 = C["ret"](fn, a) if kind == "u_span" else dret
                        for nm in names:
                            span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                      f'"{reg_name(nm, f)}", {{{a}}}, {r2}, Gen_{fn}));')
                continue
            # (X, by-value scalar)->Interval: name-scoped, 2-arg sig {acc, argtype}.
            if kind.startswith("u2iv:"):
                argdt = SCALAR_ARG[kind.split(':')[1]][0]
                scope, accs = C["scope"](fn)
                # the shorter form the SQL default of the trailing argument allows
                # (duration(tstzspanset) beside duration(tstzspanset, boolean)), as u2sc below
                dflt = trailing_arg_default(f)
                if dflt is not None:
                    span_bodies.append(emit_span(f, "u2iv_d:%s:%s" % (
                        kind.split(':', 1)[1], sql_default_to_cpp(dflt)), C))
                if scope == "all":
                    for nm in names:
                        gen.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                   f'"{reg_name(nm, f)}", {{type, {argdt}}}, {dret}, Gen_{fn}));')
                        if dflt is not None:
                            gen.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                       f'"{reg_name(nm, f)}", {{type}}, {dret}, Gen_{fn}_d));')
                else:
                    for a in accs:
                        for nm in names:
                            span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                      f'"{reg_name(nm, f)}", {{{a}, {argdt}}}, {dret}, Gen_{fn}));')
                            if dflt is not None:
                                span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                          f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
                continue
            # (X, by-value scalar)->by-value scalar: name-scoped as u2iv, 2-arg sig {acc, argtype},
            # plus the shorter {acc} through Gen_<fn>_d when the trailing argument has a SQL
            # default (area(stbox) beside area(stbox, boolean)), as the csc arm registers round
            if kind.startswith("u2sc:"):
                argdt = SCALAR_ARG[kind.split(':')[1]][0]
                scope, accs = C["scope"](fn)
                dflt = trailing_arg_default(f)
                if dflt is not None:
                    span_bodies.append(emit_span(f, "u2sc_d:%s:%s" % (
                        kind.split(':', 1)[1], sql_default_to_cpp(dflt)), C))
                for a in (["type"] if scope == "all" else accs):
                    sink = gen if scope == "all" else span_specific_regs
                    for nm in names:
                        sink.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                    f'"{reg_name(nm, f)}", {{{a}, {argdt}}}, {dret}, Gen_{fn}));')
                        if dflt is not None:
                            sink.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{{a}}}, {dret}, Gen_{fn}_d));')
                continue
            # (X, by-value uint64 seed)->uint64 hash: name-scoped, 2-arg sig {acc, UBIGINT}.
            if kind.startswith("bsc:"):
                argdt = SCALAR_ARG[kind.split(':')[1]][0]
                if C.get("single"):   # box hashExtended carve-out: single type, concrete accessor
                    acc = C["single"]
                    for nm in names:
                        box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{{acc}, {argdt}}}, {dret}, Gen_{fn}));')
                    continue
                scope, accs = C["scope"](fn)
                if scope == "all":
                    for nm in names:
                        gen.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                   f'"{reg_name(nm, f)}", {{type, {argdt}}}, {dret}, Gen_{fn}));')
                else:
                    for a in accs:
                        for nm in names:
                            span_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                                      f'"{reg_name(nm, f)}", {{{a}, {argdt}}}, {dret}, Gen_{fn}));')
                continue
            # (X, scalar PARAM)->X: floatspan(set)_round. Name-scoped 2-arg {X, argtype}->X;
            # plus the shorter {X}->X overload when the trailing scalar has a SQL default.
            if kind.startswith("csc:"):
                argdt = SCALAR_ARG[kind.split(':')[1]][0]
                scope, accs = C["scope"](fn)
                # a typed kernel serving the declared signatures of a sibling type registers over
                # each type they name (intspan_expand answers expand(datespan, integer) too)
                if scope != "all":
                    _cmap = {**SPAN_TYPES, **SPANSET_TYPES}
                    _decl = [_cmap.get(s["args"][0]) for s in f.get("sqlSignatures") or []
                             if len(s["args"]) == 2 and s.get("ret") == s["args"][0]]
                    if _decl and all(_decl):
                        accs = list(dict.fromkeys(_decl))
                dflt = trailing_arg_default(f)
                if dflt is not None:
                    span_bodies.append(emit_defaulted_unary(fn, C["blobto"], C["toblob"], C["cbase"],
                                                            sql_default_to_cpp(dflt)))
                acc_list = ["type"] if scope == "all" else accs
                sink = gen if scope == "all" else span_specific_regs
                for a in acc_list:
                    for nm in names:
                        sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                    f'"{reg_name(nm, f)}", {{{a}, {argdt}}}, {a}, Gen_{fn}));')
                        if dflt is not None:
                            sink.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                                        f'"{reg_name(nm, f)}", {{{a}}}, {a}, Gen_{fn}_d));')
                continue
            # generic (X,X)->bool|X.
            if C.get("single"):   # box: single type, concrete accessor (no AllTypes loop)
                acc = C["single"]; r = acc if kind == "b_span" else dret
                for nm in names:
                    box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                    f'"{reg_name(nm, f)}", {{{acc}, {acc}}}, {r}, Gen_{fn}));')
            else:
                rett = "type" if kind == "b_span" else dret   # (X,X)->X preserves the type
                for nm in names:
                    gen.append(f'        RegisterMeosFunction(loader, ScalarFunction('
                               f'"{reg_name(nm, f)}", {{type, type}}, {rett}, Gen_{fn}));')
    # Temporal + box (STBox/TBox) -> bool: spatiotemporal/numeric topological predicates,
    # registered over the temporal accessors from reg_scope × the single box accessor.
    for f in fns:
        s = shape_temporal_box(f)
        if s is None:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        kind, accs = s; n_bin += 1
        temporal_box_bodies.append(emit_temporal_box(f, kind))
        fn, sqlfn = f["name"], f["sqlfn"]
        names = reg_names(f, sqlfn, aliases)
        kparts = kind.split(":")
        box_acc = BOX_MARSH[kparts[1]][1]
        ret_key = kparts[-1]
        dret = box_ret3(f, ret_key)[0]
        for a in accs:
            sig = "{%s, %s}" % (a, box_acc) if kind.startswith("tb_r:") else "{%s, %s}" % (box_acc, a)
            for nm in names:
                temporal_box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {sig}, {dret}, Gen_{fn}));')
        # A retired group's kernel declared in both orders (nearestApproachDistance over
        # (trgeometry, stbox) and (stbox, trgeometry), one MEOS function) registers the commuted
        # order through `Gen_<fn>_rev`, as the geometry pair does
        _raccs = sig_commuted_accs(f) if retired(f) else []
        if _raccs:
            temporal_box_bodies.append(emit_temporal_box(f, kind, rev=True))
            for a in _raccs:
                sig = "{%s, %s}" % (box_acc, a) if kind.startswith("tb_r:") else "{%s, %s}" % (a, box_acc)
                for nm in names:
                    temporal_box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                             f'"{reg_name(nm, f)}", {sig}, {dret}, Gen_{fn}_rev));')
    # Temporal x span -> bool: numspan PAIRS to the tnumber value type (tint↔intspan,
    # tfloat↔floatspan); tstzspan is fixed and registered over every temporal type.
    for f in fns:
        s = shape_temporal_span(f)
        if s is None:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        kind, _ = s; n_bin += 1
        temporal_box_bodies.append(emit_temporal_span(f, kind))
        fn, sqlfn = f["name"], f["sqlfn"]; side, cont, retk = kind.split(":")
        span_first = (side == "ts_l")
        names = reg_names(f, sqlfn, aliases)
        # THE OPERAND PAIRING IS THE CATALOG'S. Each `sqlSignatures` entry IS one CREATE
        # FUNCTION overload, so its two argument types name the temporal type and the
        # container that pair, for exactly the overloads the extension declares.
        # Reading that pairing off the function NAME answers a different question and gets
        # three things wrong at once. It cannot see which temporal types an overload set
        # covers, so the time arm took a BLANKET list that omits tjsonb, tpcpatch and
        # tpcpoint, while the value arm took a two-entry table that omits tbigint, having
        # no bigintspan row at all. And it cannot see that a family owning its own time
        # restriction — trgeometry does, its varlena appending the reference geometry the
        # generic walker would drop — must register over its own type alone, so that had
        # to be re-derived from a type scope beside it. The catalog states all three where
        # the SQL is declared, which is the same move that retired the class-prefix list
        # from the array-return shape.
        # The overload states its SQL name too. One kernel backs overloads of several names:
        # `before_temporal_tstzspan` is `tboxBefore` over the temporal numbers, `stboxBefore`
        # over the spatiotemporal types, `tpcboxBefore` over the point clouds and `spanBefore`
        # over the rest, the class of the bounding box each temporal type carries. The
        # kernel's own sqlfn names one of them, so each overload registers under its own.
        pairs = []
        for s in f.get("sqlSignatures") or ():
            args = s.get("args") or ()
            if len(args) != 2:
                continue
            tname, cname = (args[1], args[0]) if span_first else (args[0], args[1])
            tacc, cacc = SIG_TEMPORAL_ACC.get(tname), FINITE_SUBSET_ACC.get(cname)
            if tacc and cacc:
                pairs.append((cacc, tacc, s.get("sqlName") or sqlfn))
        for spacc, tacc, signame in pairs:
            sig = "{%s, %s}" % (tacc, spacc) if not span_first else "{%s, %s}" % (spacc, tacc)
            rett = tacc if retk == "T" else "LogicalType::BOOLEAN"   # at/minus span preserves type
            for nm in (names if signame == sqlfn else reg_names(f, signame, aliases)):
                temporal_box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {sig}, {rett}, Gen_{fn}));')
    # Temporal -> container conversion (timeSpan/valueSpan/tbox), sqlSignatures-driven — the
    # per-overload (temporal arg type -> container ret type) comes straight from the catalog
    # rather than from a name. Gated on retired(f): emit+register only for a group being retired
    # as a coherent wave, so a not-yet-migrated hand @sqlfn (getTime/getValues/stbox/whenTrue,
    # other groups) is never double-registered against its hand reg.
    for f in fns:
        if not retired(f):
            continue
        s = shape_temporal_to_container(f)
        if s is None:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        rb, pairs = s; n_un += 1
        fn, sqlfn = f["name"], f["sqlfn"]
        temporal_box_bodies.append(emit_temporal_to_container(f, rb))
        names = reg_names(f, sqlfn, aliases)
        for aacc, racc, signame in pairs:
            for nm in (names if signame == sqlfn else reg_names(f, signame, aliases)):
                temporal_box_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                         f'"{reg_name(nm, f)}", {{{aacc}}}, {racc}, Gen_{fn}));')
    # Include order mirrors the hand .cpp files (meos_wrapper + common FIRST, before
    # anything pulls duckdb::Interval into scope; all outside `namespace duckdb`).
    src = ("// GENERATED by tools/codegen_duck_udfs.py from the MEOS-API catalog — DO NOT EDIT.\n"
           '#include "generated/meos_declarations.hpp"\n'
           '#include "duckdb_version_compat.hpp"\n'  # MobilityDuckGeometryType()
           '#include "duckdb.hpp"\n'
           'using namespace duckdb;\n'
           '#include "generated/meos_types.hpp"\n'    # every type of the binding (#gen_type_structs)
           '#include "duckdb_version_compat.hpp"\n'   # MobilityDuckGeometryType() (DuckDB core GEOMETRY)
           '#include "generated/meos_convert.hpp"\n'  # the time and geometry values (#gen_convert)
           '#include "mobilityduck/meos_registration.hpp"\n'
           '#include "duckdb/function/scalar_function.hpp"\n'
           '#include "duckdb/main/extension/extension_loader.hpp"\n'
           '#include "duckdb/common/vector_operations/unary_executor.hpp"\n'
           '#include "duckdb/common/vector_operations/binary_executor.hpp"\n'
           '#include "duckdb/common/vector_operations/ternary_executor.hpp"\n'
           '#include "generated/meos_marshallers.hpp"\n'  # the image of every C type (#gen_marshallers)
           '#include <cfloat>\n#include <cstring>\n#include <cstdlib>\n#include <limits>\n#include <type_traits>\n\n'
           "namespace duckdb {\nnamespace {\n"
           "// Array-of-temporal (LIST(blob)) INPUT marshalling for the NxN set-set functions\n"
           "// (minDistance(tgeo[],tgeo[]) etc.). Reads a DuckDB LIST row's child BLOBs into a fresh\n"
           "// Temporal** (each element malloc'd by BlobToTemporal); the caller frees via FreeTemporalArr.\n"
           "// A list holding a NULL element is refused as MobilityDB refuses the array, before anything\n"
           "// is allocated: a function over two lists tests the second before it reads the first.\n"
           "inline void RefuseNullElement(Vector &child, list_entry_t le) {\n"
           "    auto &valid = FlatVector::Validity(child);\n"
           "    for (idx_t i = 0; i < le.length; i++)\n"
           "        if (!valid.RowIsValid(le.offset + i))\n"
           "            throw InvalidInputException(\"null array element not allowed in this context\");\n}\n"
           "inline const Temporal **ListToTemporalArr(Vector &child, list_entry_t le, int *count) {\n"
           "    RefuseNullElement(child, le);\n"
           "    auto data = FlatVector::GetData<string_t>(child);\n"
           "    int n = (int) le.length;\n"
           "    const Temporal **arr = (const Temporal **) malloc(sizeof(Temporal *) * (n > 0 ? n : 1));\n"
           "    for (idx_t i = 0; i < le.length; i++) arr[i] = BlobToTemporal(data[le.offset + i]);\n"
           "    *count = n;\n    return arr;\n}\n"
           "inline void FreeTemporalArr(const Temporal **arr, int n) {\n"
           "    for (int i = 0; i < n; i++) free((void *) arr[i]);\n    free((void *) arr);\n}\n"
           ""
           "// A MEOS text* from a DuckDB VARCHAR, through MEOS's cstring_to_text; caller frees. A\n"
           "// VARCHAR holding a NUL byte is refused, as PostgreSQL refuses one in a text.\n"
           "inline text *MakeText(string_t s) {\n"
           "    const std::string str(s.GetData(), s.GetSize());\n"
           "    if (str.find('\\0') != std::string::npos)\n"
           "        throw InvalidInputException(\"invalid byte sequence for encoding \\\"UTF8\\\": 0x00\");\n"
           "    return cstring_to_text(str.c_str());\n}\n"
           "// A geography from a DuckDB GEOMETRY, read as geodetic in the default SRID as MobilityDB\n"
           "// reads a geography literal; caller frees.\n"
           "inline GSERIALIZED *GeogFromGeometry(string_t blob) {\n"
           "    GSERIALIZED *gs = GeometryToGSerialized(blob, 0);\n"
           "    GSERIALIZED *geog = geom_to_geog(gs);\n"
           f"    {RELEASE}(gs);\n    return geog;\n}}\n"
           "// text** from a DuckDB LIST(VARCHAR); the caller frees via FreeTextArr. A NULL\n"
           "// element is a NULL text*, the NULL of the SQL array MEOS reads as PostgreSQL does.\n"
           "inline text **ListToTextArr(Vector &child, list_entry_t le, int *count) {\n"
           "    auto data = FlatVector::GetData<string_t>(child);\n"
           "    auto &valid = FlatVector::Validity(child);\n"
           "    int n = (int) le.length;\n"
           "    text **arr = (text **) malloc(sizeof(text *) * (n > 0 ? n : 1));\n"
           "    for (idx_t i = 0; i < le.length; i++)\n"
           "        arr[i] = valid.RowIsValid(le.offset + i) ? MakeText(data[le.offset + i]) : nullptr;\n"
           "    *count = n;\n    return arr;\n}\n"
           "inline void FreeTextArr(text **arr, int n) {\n"
           f"    for (int i = 0; i < n; i++) {RELEASE}(arr[i]);\n    free(arr);\n}}\n"
           "// A text, a SQL literal (a parameter's DEFAULT 'use_json_null') or the value of an argument,\n"
           "// passed as the `const text *` a MEOS function reads, released at the end of the call's\n"
           "// full expression, as MeosIntervalLiteral passes an interval one.\n"
           "struct MeosTextLiteral {\n"
           "    text *p;\n"
           "    explicit MeosTextLiteral(string_t s) : p(MakeText(s)) {}\n"
           f"    ~MeosTextLiteral() {{ {RELEASE}(p); }}\n"
           "    MeosTextLiteral(const MeosTextLiteral &) = delete;\n"
           "    MeosTextLiteral &operator=(const MeosTextLiteral &) = delete;\n"
           "    operator const text *() const { return p; }\n"
           "};\n"
           "// Convert an owned MEOS Interval* to a DuckDB interval_t and free it.\n"
           "inline interval_t TakeInterval(MeosInterval *iv) {\n"
           f"    interval_t out = IntervalToIntervalt(iv);\n    {RELEASE}(iv);\n    return out;\n}}\n"
           "// MEOS TimestampTz (PG epoch micros) -> DuckDB timestamp_tz_t.\n"
           "inline timestamp_tz_t TakeTimestamp(TimestampTz r) {\n"
           "    timestamp_tz_t ts; ts.value = (int64_t) r; return MeosToDuckDBTimestamp(ts);\n}\n"
           "// Owned MEOS text* -> DuckDB VARCHAR string_t, through MEOS's text_to_cstring; frees the text*.\n"
           "inline string_t TakeText(Vector &result, text *t) {\n"
           "    char *s = text_to_cstring(t);\n"
           "    string_t out = StringVector::AddString(result, s);\n"
           f"    {RELEASE}(s);\n"
           f"    {RELEASE}(t);\n    return out;\n}}\n"
           f"// Owned MEOS C-string (NUL-terminated) -> DuckDB VARCHAR; frees it with {RELEASE}. A size counts\n"
           "// the terminator; a writer stating none is read by its terminator.\n"
           "inline string_t TakeCString(Vector &result, SizedString s) {\n"
           "    string_t out = s.size ? StringVector::AddString(result, s.s, s.size - 1)\n"
           "                          : StringVector::AddString(result, s.s);\n"
           f"    {RELEASE}(s.s);\n    return out;\n}}\n"
           "// A type support writer of MEOS called at the arity the shapes call it, the size it\n"
           "// states read into the SizedString (#SIZED_CALL of the generator).\n"
           "template <typename... P, typename... A>\n"
           "inline SizedString SizedCall(char *(*f)(P...), A... a) {\n"
           "    size_t size = 0;\n    char *s = f(a..., &size);\n"
           "    return SizedString(s, size);\n}\n\n"
           )
    if STRING_SIZE_OVERLOADS:
        # At global scope, beside the writers they overload, where `::f(...)` in a forwarding
        # overload finds them, and before any include brings DuckDB's Interval and Timestamp in
        # scope beside the MEOS types they name.
        src = src.replace('#include "generated/meos_declarations.hpp"\n',
                          '#include "generated/meos_declarations.hpp"\n\n'
                          "// The string writers at the arity the shapes call them, each size left\n"
                          "// unread (fold_string_sizes).\n"
                          + "".join(STRING_SIZE_OVERLOADS) + "\n", 1)
    if FORWARDED:
        src += ("// The functions whose last parameter every SQL signature fixes to one literal, at the\n"
                "// arity the SQL surface calls them (project_bound_tail).\n"
                + "".join(FORWARDED) + "\n")
    PREAMBLE[:] = [src]

    # ---- ARRAY-RETURN family: <elem>* + int* count -> LIST(<elem>) (getValues/timestamps/
    # spans/tboxes). Standalone pass because these span Set/Temporal/SpanSet inputs and because
    # supported() rejects them (the trailing int* count arg), so they are disjoint from the family
    # loops above. Registration reuses each input family's scope + writer loop; the LIST child type
    # is fixed per fn by the catalog element type. ----
    for f in fns:
        a = shape_array(f)
        if a is None:
            continue
        _tag, ec, ib, accs, tail = a
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        fn, sqlfn = f["name"], f["sqlfn"]
        names = reg_names(f, sqlfn, aliases)
        if ib == "Set":
            set_bodies.append(emit_array(f, ec, ib, tail)); n_set += 1; spec_sink = set_specific_regs
        else:
            (span_bodies if ib == "SpanSet" else bodies).append(emit_array(f, ec, ib, tail))
            if ib == "SpanSet": n_span += 1
            else: n_un += 1
            spec_sink = specific_regs
        # The registered signature carries the container plus one DuckDB type per `tail` entry
        # (the split-into-N count), matching the catalog overload the return type is read from.
        box = tail[2] if tail and tail[0] == "box" else None
        sig_tail = "" if box else "".join(", " + SQL_BASE_TO_DUCK[t] for t in tail)
        for acc in accs:                                    # sig-declared canonical types; per-acc LIST type
            # a query box (#box_query_tail) is the one its container's signature declares
            if box:
                sig_tail = ", " + box[acc][1]
            ret = array_ret_duck(f, acc, (box[acc][0],) if box else tail)
            if ret is None:
                continue
            for nm in names:
                spec_sink.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                 f'"{reg_name(nm, f)}", {{{acc}{sig_tail}}}, {ret}, Gen_{fn}));')

    # ---- cell-set prefilter: geoTo<Cell>Set, geoTo<Cell>, eEqual(<cell>set, t<cell>) ----
    # The shapes the generic paths miss (geometry argument read in a fixed system; (Set, Temporal)
    # tri-state), for every cell family alike, each registered over the types its declared
    # signature names.
    for f in fns:
        cpf = shape_cell_prefilter(f)
        if cpf is None:
            continue
        kind, args, rett, geog = cpf
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        set_bodies.append(emit_cell_prefilter(f, kind, geog)); n_set += 1
        fn = f["name"]
        names = reg_names(f, f["sqlfn"], aliases)
        sig = "{%s}" % ", ".join(args)
        for nm in names:
            set_specific_regs.append(f'    RegisterMeosFunction(loader, ScalarFunction('
                                     f'"{reg_name(nm, f)}", {sig}, {rett}, Gen_{fn}));')

    # The functions of a retired group over no temporal value that no shape above emits, one
    # registration per declared signature the body marshals (#shape_static_retired), as the
    # static cell functions register theirs
    _emitted = {m for acc in (bodies, set_bodies, span_bodies, temporal_box_bodies)
                for _g, _line in acc.items
                for m in re.findall(r'\bstatic void Gen_([A-Za-z0-9_]+)\(', _line)}
    for f in fns:
        if f["name"] in _emitted:
            continue
        stc = shape_static_retired(f)
        if not stc:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        fn = f["name"]
        # one body per way of marshalling the operands and the result (a geometry and a
        # geography read apart), the first Gen_<fn>, the next Gen_<fn>_v1, ...
        # A signature whose DuckDB arguments another one already takes registers nothing: a
        # geography is read as a GEOMETRY, so set(geography) would answer the call set(geometry)
        # answers. The shorter form a trailing SQL default allows registers beside the full one.
        body_of, taken = {}, set()
        for s, sargs, sret in stc:
            key = (tuple(a[1:] for a in sargs), sret[1:])
            n_ = len(sargs)
            dflt = (s.get("argDefaults") or [None] * n_)[-1] if n_ > 1 else None
            forms = [(sargs, None)] + ([(sargs[:-1], sql_default_to_cpp(dflt))] if dflt is not None else [])
            for nm in reg_names(f, s.get("sqlName", f["sqlfn"]), aliases,
                                "{%s}" % ", ".join(a[0] for a in sargs)):
                for fargs, dv in forms:
                    slots = ", ".join(a[0] for a in fargs)
                    if (reg_name(nm, f).lower(), slots) in taken:
                        continue
                    taken.add((reg_name(nm, f).lower(), slots))
                    if key not in body_of:
                        body_of[key] = "" if not body_of else "_v%d" % len(body_of)
                    bkey = (key, dv)
                    if bkey not in body_of:
                        body_of[bkey] = body_of[key] + ("_d" if dv is not None else "")
                        bodies.append(emit_static_cell(f, sargs, sret, body_of[key], dv))
                    specific_regs.append(
                        f'    RegisterMeosFunction(loader, ScalarFunction('
                        f'"{reg_name(nm, f)}", {{{slots}}}, {sret[0]}, Gen_{fn}{body_of[bkey]}));')

    # a set-returning function over a set the other engines call by its `altSqlName`
    # (setUnnest): a table function over the set types its signatures declare. The typed
    # <set>_values functions also answer getValues, which an earlier arm emits, so they are read
    # here in a pass of their own
    for f in fns:
        _su = shape_set_unnest(f)
        if not _su:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        su_name, su_accs, su_dt, su_ctype, su_write = _su
        bodies.append(emit_set_unnest(f, su_name, su_dt, su_ctype, su_write))
        for a in su_accs:
            specific_regs.append(f'    loader.RegisterFunction(SetUnnest_{f["name"]}Table({a}));')

    # The signatures no shape above registers, each called as the catalog places its arguments
    # (#shape_sig_call): those of a function no shape emits, and those a shape leaves out of a
    # function it emits, whose bodies then take a suffix of their own. A signature whose name and
    # DuckDB arguments another registration already takes registers nothing, as DuckDB refuses a
    # second one.
    _made = {m for acc in (bodies, set_bodies, span_bodies, temporal_box_bodies)
             for _g, _line in acc.items
             for m in re.findall(r'\bstatic void Gen_([A-Za-z0-9_]+)\(', _line)}
    _regd = registered_signatures("".join(
        "for (auto &type : %s) {\n" % over + "".join(_line + "\n" for _g, _line in acc.items)
        for over, acc in (("TemporalTypes::AllTypes()", generic_regs),
                          ("std::vector<LogicalType>{%s}" % ", ".join(GENERIC_BLANKET_SPATIAL),
                           generic_regs),
                          ("SetTypes::AllTypes()", set_generic_regs),
                          ("SpanTypes::AllTypes()", span_generic_regs),
                          ("SpansetTypes::AllTypes()", spanset_generic_regs),
                          ("", specific_regs), ("", set_specific_regs), ("", span_specific_regs),
                          ("", box_regs), ("", temporal_box_regs))))
    for f in fns + as_declared:
        if f.get("asDeclared") and shape_path(f):
            # a table function as its shorter call is one, over the declared operand types
            STATE["grp"] = f.get("group") or "meos_ungrouped"
            fn = f["name"]
            bodies.append(emit_path_table(f))
            for s in f["sqlSignatures"]:
                slots = ", ".join([SIG_TEMPORAL_ACC[a] for a in s["args"][:2]] + ["LogicalType::BOOLEAN"])
                specific_regs.append(
                    f'    loader.RegisterFunction(TableFunction("{reg_name(f["sqlfn"], f)}", {{{slots}}}, '
                    f'PathExec_{fn}, PathBindFn_{fn}, PathInit_{fn}));')
            continue
        plans = shape_sig_call(f)
        if not plans:
            continue
        STATE["grp"] = f.get("group") or "meos_ungrouped"
        fn = f["name"]
        nbody = 0
        for plan in plans:
            s, _order, sargs, _bound, nb, sret = plan
            for nargs, omitted in sig_call_forms(f, plan):
                dts = tuple(a["dt"] for a in sargs[:nargs])
                slots = ", ".join(dts)
                names = [nm for nm in reg_names(f, s.get("sqlName", f["sqlfn"]), aliases,
                                                "{%s}" % slots)
                         if dts not in _regd[reg_name(nm, f).lower()]]
                if not names:
                    continue
                sfx = ("_s%d" % nbody if fn in _made else
                       "" if nbody == 0 else "_v%d" % nbody)
                nbody += 1
                bodies.append(emit_sig_call(f, plan, sfx, nargs, omitted))
                for nm in names:
                    _regd[reg_name(nm, f).lower()].add(dts)
                    sf = (f'ScalarFunction("{reg_name(nm, f)}", {{{slots}}}, {sret[0]}, '
                          f'Gen_{fn}{sfx})')
                    if any(k < nargs for k in nb):
                        # a NULL argument binds a value rather than answering NULL, so the
                        # function reads its NULL arguments itself
                        specific_regs.append(
                            f'    {{ ScalarFunction sf = {sf}; '
                            f'sf.null_handling = FunctionNullHandling::SPECIAL_HANDLING; '
                            f'RegisterMeosFunction(loader, sf); }}')
                    else:
                        specific_regs.append(
                            f'    RegisterMeosFunction(loader, {sf});')

    # No E form is registered over a type without an SRID (#no_srid_eform)
    for acc in (generic_regs, specific_regs, set_generic_regs, set_specific_regs,
                span_generic_regs, span_specific_regs, temporal_box_regs):
        acc.items = [(g, line) for g, line in acc.items if not no_srid_eform(line)]

    # ---- bodies, sectioned by @ingroup group (one section per group) ----
    body_by_grp = defaultdict(list)
    for acc in (bodies, set_bodies, span_bodies, temporal_box_bodies):
        for g, b in acc.items:
            body_by_grp[g].append(b)
    body_section = ""
    for g in sorted(body_by_grp):
        body_section += "\n// ===== @ingroup %s =====\n" % g + "\n".join(body_by_grp[g]) + "\n"

    # ---- one RegisterGenerated_<group>() per @ingroup group + a registerAll aggregator ----
    # Mirrors the canonical generators' one-unit-per-group structure (Spark GeneratedUdfs_<group>
    # + registerAll). Each generic slot keeps its own type loop; specific/box/tbox at fn level.
    tgen, tspec = generic_regs.by_group(), specific_regs.by_group()
    sgen, sspec = set_generic_regs.by_group(), set_specific_regs.by_group()
    spgen, spspec = span_generic_regs.by_group(), span_specific_regs.by_group()
    ssgen, boxg = spanset_generic_regs.by_group(), box_regs.by_group()
    tboxg = temporal_box_regs.by_group()
    reg_groups = sorted(set(tgen) | set(tspec) | set(sgen) | set(sspec) | set(spgen)
                        | set(spspec) | set(ssgen) | set(boxg) | set(tboxg))
    def _loop(header, lines):
        return ("    " + header + "\n" + "\n".join("        " + l.strip() for l in lines)
                + "\n    }\n")
    def _flat(lines):
        return "".join("    " + l.strip() + "\n" for l in lines)
    grp_fn, grp_call = {}, {}
    for g in reg_groups:
        fname = "RegisterGenerated_" + re.sub(r"[^A-Za-z0-9_]", "_", g)
        b = "void %s(ExtensionLoader &loader) {\n" % fname
        if tgen.get(g):
            b += _loop("for (auto &type : TemporalTypes::AllTypes()) {", tgen[g])
            # the generic Temporal<T> surface registers over the spatial subtypes too (geo +
            # tcbuffer + future) — a spatial family inherits every generic temporal op by being
            # in SPATIAL_ALLTYPES, not via incidental BLOB-alias coercion.
            b += _loop("for (auto &type : std::vector<LogicalType>{" + ", ".join(GENERIC_BLANKET_SPATIAL) + "}) {", tgen[g])
        b += _flat(tspec.get(g, []))
        if sgen.get(g): b += _loop("for (auto &type : SetTypes::AllTypes()) {", sgen[g])
        b += _flat(sspec.get(g, []))
        if spgen.get(g): b += _loop("for (auto &type : SpanTypes::AllTypes()) {", spgen[g])
        b += _flat(spspec.get(g, []))
        if ssgen.get(g): b += _loop("for (auto &type : SpansetTypes::AllTypes()) {", ssgen[g])
        b += _flat(boxg.get(g, []))
        b += _flat(tboxg.get(g, []))
        b += "}\n"
        grp_fn[g] = "\n" + b
        grp_call[g] = "    %s(loader);" % fname

    # ---- one translation unit per chunk of groups ----
    # A single unit of every group is a 21797-line, 3.5-minute, 2.8 GB compile that the build
    # waits on with one core busy, and it is compiled twice -- once into the static library and
    # once into the loadable extension. A group is self-contained: its registrations name only
    # the bodies emitted under the same @ingroup, so a chunk carries its groups' bodies and their
    # RegisterGenerated_<group> functions and needs nothing from a sibling unit. The chunk count
    # is fixed rather than derived so that the file list CMake compiles is stable across
    # regenerations.
    chunk_dir = os.path.dirname(out_path) or "."
    stem = os.path.splitext(os.path.basename(out_path))[0]
    units = []
    for g in sorted(set(body_by_grp) | set(reg_groups)):
        text = ""
        if body_by_grp.get(g):
            text += "\n// ===== @ingroup %s =====\n" % g + "\n".join(body_by_grp[g]) + "\n"
        units.append((g, text, grp_fn.get(g, ""), grp_call.get(g)))
    # The casts to text land in a unit as a group does, since their executors read the values
    # with the marshallers every unit carries; RegisterGeneratedCasts calls them
    oc_bodies, oc_fn = output_casts_unit()
    units.append(("meos_output_casts", "\n// ===== casts to text =====\n" + oc_bodies + "\n", oc_fn, None))
    # A group's unit is a hash of its name alone, so a change to one group rewrites only the
    # unit that group lands in and every other unit keeps its bytes: the compiler cache then
    # serves them, where a packing by size moves groups between units whenever one grows and
    # rewrites them all. Sixteen units hold the largest one near the size of the units a packing
    # by size gives eight.
    bins = [[] for _ in range(GENERATED_CHUNKS)]
    for u in units:
        bins[zlib.crc32(u[0].encode()) % GENERATED_CHUNKS].append(u)

    written, chunk_texts = [], []
    for k, unit_list in enumerate(bins):
        chunk = src
        chunk += "".join(u[1] for u in unit_list)
        chunk += "} // anonymous\n"
        chunk += "".join(u[2] for u in unit_list)
        chunk += "\n} // namespace duckdb\n"
        path = os.path.join(chunk_dir, "%s_%d.cpp" % (stem, k))
        open(path, "w").write(MDB_LICENSE + sized_calls(chunk))
        written.append(path)
        chunk_texts.append(chunk)

    # The entry point every caller already knows, which now only calls the chunks.
    # ⛔ THE ORDER THESE ARE CALLED IN IS THE ORDER THE OVERLOADS RESOLVE IN. DuckDB picks among
    # the candidates of an operator by the order they were registered, so `intset - 2` binds to
    # set-minus-value only while the set group registers before its rivals. The groups are named
    # here one by one, in the order a single unit registers them, so which unit each one is
    # emitted into cannot move a binding.
    decls = "".join("void %s(ExtensionLoader &loader);\n"
                    % ("RegisterGenerated_" + re.sub(r"[^A-Za-z0-9_]", "_", g))
                    for g in reg_groups)
    master = (src.split("namespace duckdb {")[0]
              + '#include "%s_extension.hpp"\n\n' % BINDING.lower()
              + "namespace duckdb {\n\n" + decls
              + "void RegisterGeneratedBindingVersion(ExtensionLoader &loader);\n"
              + "\nvoid RegisterGeneratedTemporalUdfs(ExtensionLoader &loader) {\n"
              + "\n".join("    RegisterGenerated_%s(loader);" % re.sub(r"[^A-Za-z0-9_]", "_", g)
                           for g in reg_groups)
              + "\n    RegisterGeneratedBindingVersion(loader);"
              + "\n}\n\n" + binding_version() + "\n" + catalog_casts_text() + "\n" + gen_own_types(CATALOG, out_path)
              + "\n} // namespace duckdb\n")
    open(out_path, "w").write(MDB_LICENSE + sized_calls(master))
    GENERATED_TEXT.append(master + "".join(chunk_texts))
    n_reg = (len(generic_regs) + len(specific_regs) + len(set_generic_regs)
             + len(set_specific_regs) + len(span_generic_regs) + len(span_specific_regs)
             + len(spanset_generic_regs) + len(box_regs) + len(temporal_box_regs))
    return n_un, n_bin, n_ter, n_reg, n_set, n_span

# ---------------------------------------------------------------------------
# Collection type registration (set / span / spanset) generated from the
# catalog MeosType enum. The RegisterType / AllTypes / accessor set plus the
# alias->MeosType and Get{Child,Set,Base}Type mappings are uniform macro
# boilerplate whose ONLY per-family variation is the (base-value x container)
# grid — which the catalog enum encodes exactly. Deriving the type list from
# T_<BASE><SUFFIX> membership makes the orthogonality mechanical: a base that
# has no span (text) simply produces no accessor, so a phantom textspan() can
# never be fabricated. The base LogicalType per base value is the same fixed
# map the hand code used.
# suffix (longest first so spanset wins over span), class, mapping struct, DEFINE
# macro, and whether the family carries the spanset-only Set/Base child mappings.
TYPEREG_FAMILIES = [
    dict(suffix="spanset", cls="SpansetTypes", mapping="SpansetTypeMapping",
         macro="DEFINE_SPAN_SET_TYPE", child="span", spanset_extra=True),
    dict(suffix="span", cls="SpanTypes", mapping="SpanTypeMapping",
         macro="DEFINE_SPAN_TYPE", child="base", spanset_extra=False),
    dict(suffix="set", cls="SetTypes", mapping="SetTypeMapping",
         macro="DEFINE_SET_TYPE", child="base", spanset_extra=False),
]

def typereg_members(enum_names, suffix):
    """Bases (in canonical order) whose `suffix` collection type the catalog's type relations
    state (#catalog_collection_bases) and the enum declares."""
    bases = {"set": BASE_ORDER, "span": SPAN_BASES, "spanset": SPANSET_BASES}[suffix]
    return [b for b in bases if ("T_" + (b + suffix).upper()) in enum_names]

def emit_typereg_family(fam, enum_names):
    cls, mp, suf, macro = fam["cls"], fam["mapping"], fam["suffix"], fam["macro"]
    bases = typereg_members(enum_names, suf)
    names = [b + suf for b in bases]                       # e.g. intspanset
    L = []
    L.append(f"// --- {cls}: {len(names)} type(s) from the catalog MeosType enum ---")
    L.append(f"#define {macro}(NAME)                                          \\")
    L.append(f"    LogicalType {cls}::NAME() {{                               \\")
    L.append( "        auto type = LogicalType(LogicalTypeId::BLOB);          \\")
    L.append( "        type.SetAlias(#NAME);                                  \\")
    L.append( "        return type;                                           \\")
    L.append( "    }")
    for n in names:
        L.append(f"{macro}({n})")
    L.append(f"#undef {macro}")
    L.append("")
    L.append(f"void {cls}::RegisterTypes(ExtensionLoader &loader) {{")
    crs = crs_types(CATALOG)
    for n in names:
        L.append(register_type_line(n, f"{n}()", crs))
    L.append("}")
    L.append("")
    L.append(f"const std::vector<LogicalType> &{cls}::AllTypes() {{")
    L.append("    static std::vector<LogicalType> types = {")
    L.append("        " + ", ".join(f"{n}()" for n in names))
    L.append("    };")
    L.append("    return types;")
    L.append("}")
    L.append("")
    L.append(f"MeosType {mp}::GetMeosTypeFromAlias(const std::string &alias) {{")
    L.append("    static const std::unordered_map<std::string, MeosType> alias_to_type = {")
    L.append("        " + ", ".join(f'{{"{n}", T_{n.upper()}}}' for n in names))
    L.append("    };")
    L.append("    auto it = alias_to_type.find(alias);")
    L.append("    return it != alias_to_type.end() ? it->second : T_UNKNOWN;")
    L.append("}")
    L.append("")
    # GetChildType: spanset -> the sibling span type; set/span -> the base LogicalType.
    L.append(f"LogicalType {mp}::GetChildType(const LogicalType &type) {{")
    L.append("    auto alias = type.ToString();")
    for b, n in zip(bases, names):
        rhs = f"SpanTypes::{b}span()" if fam["child"] == "span" else BASE_LOGICAL[b]
        L.append(f'    if (alias == "{n}") return {rhs};')
    L.append('    throw NotImplementedException("GetChildType: unsupported alias: " + alias);')
    L.append("}")
    if fam["spanset_extra"]:
        L.append("")
        L.append(f"LogicalType {mp}::GetSetType(const LogicalType &type) {{")
        L.append("    auto alias = type.ToString();")
        for b, n in zip(bases, names):
            L.append(f'    if (alias == "{n}") return SetTypes::{b}set();')
        L.append('    throw NotImplementedException("GetSetType: unsupported alias: " + alias);')
        L.append("}")
        L.append("")
        L.append(f"LogicalType {mp}::GetBaseType(const LogicalType &type) {{")
        L.append("    auto alias = type.ToString();")
        for b, n in zip(bases, names):
            L.append(f'    if (alias == "{n}") return {BASE_LOGICAL[b]};')
        L.append('    throw NotImplementedException("GetBaseType: unsupported alias: " + alias);')
        L.append("}")
    L.append("")
    return "\n".join(L)

def own_types(catalog):
    """[(SQL type, accessor class, DuckDB physical type)] of the types the binding registers
    beside the collections of #TYPEREG_FAMILIES: each type of the catalog's sqlTypes the MeosType
    enum declares whose accessor (#CAST_TYPE, else #HOST by its C type) is the accessor of the
    class named after it, `TemporalTypes::tint()`; DuckDB's own types map to a LogicalType and
    fall out. A value the catalog stores by value is the 64 bits of a cell, a UBIGINT, and any
    other a BLOB holding its memory image, as #image_marshallers reads it."""
    enum = [e for e in catalog.get("enums", []) if e["name"] == "MeosType"][0]
    enum_names = {v["name"] for v in enum["values"]}
    collections_ = {f["cls"] for f in TYPEREG_FAMILIES}
    out = []
    for t, st in sorted(catalog.get("sqlTypes", {}).items()):
        if "T_" + t.upper() not in enum_names:
            continue
        acc = CAST_TYPE.get(t) or HOST.get(st.get("cType"), ("",))[0]
        m = re.match(r"(\w+)::(\w+)\(\)$", acc or "")
        if not m or m.group(2) != t or m.group(1) in collections_:
            continue
        out.append((t, m.group(1), "UBIGINT" if st.get("byValue") else "BLOB"))
    return out

def snake(cls):
    """`TJsonbTypes` -> `t_jsonb_types`: the file stem of a class's generated accessors"""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", cls).lower()

# The name of this binding, as it answers its own version. Every other spelling of the version pair
# derives from it (#binding_version).
BINDING = "MobilityDuck"

def binding_version():
    """The C++ of the version of this binding, under its own name, beside the version of the MEOS it
    links (meosVersion, meosFullVersion, generated from the catalog), as every binding of MEOS
    answers both (GoMEOS GomeosVersion, PyMEOS pymeos_version, JMEOS jmeos_version). From #BINDING
    come the SQL names <binding>Version and <binding>FullVersion, in the camelCase of every SQL name,
    and the class of the extension, <Binding>Extension, whose Version() answers the version DuckDB's
    build states for it. The version answers "<Binding> <version>", or "<Binding>" alone for a
    build that states none, and the full version answers it followed by meos_full_version's string,
    read through the SizedString of the string writers (#fold_string_sizes)."""
    lower = BINDING.lower()
    extension = lower.capitalize() + "Extension"
    return "\n".join([
        "// The version of %s under its own name, and that version followed by the full" % BINDING,
        "// version of the MEOS it links.",
        "static std::string BindingVersion() {",
        "    const std::string version = %s().Version();" % extension,
        '    return version.empty() ? std::string("%s") : "%s " + version;' % (BINDING, BINDING),
        "}",
        "",
        "static void Gen_binding_version(DataChunk &args, ExpressionState &, Vector &result) {",
        "    EnsureMeosThreadInitialized();",
        "    result.Reference(Value(BindingVersion()));",
        "}",
        "",
        "static void Gen_binding_full_version(DataChunk &args, ExpressionState &, Vector &result) {",
        "    EnsureMeosThreadInitialized();",
        "    SizedString meos = meos_full_version();",
        '    const std::string out = BindingVersion() + ", " + meos.s;',
        f"    {RELEASE}(meos.s);",
        "    result.Reference(Value(out));",
        "}",
        "",
        "void RegisterGeneratedBindingVersion(ExtensionLoader &loader) {",
        '    RegisterMeosFunction(loader, ScalarFunction("%sVersion", {}, LogicalType::VARCHAR,'
        % lower,
        "        Gen_binding_version));",
        '    RegisterMeosFunction(loader, ScalarFunction("%sFullVersion", {}, LogicalType::VARCHAR,'
        % lower,
        "        Gen_binding_full_version));",
        "}",
        ""])

def gen_own_types(catalog, out_path):
    """The text of RegisterGeneratedTypes, registering each type of #own_types under its SQL name,
    which the entry unit carries beside RegisterGeneratedCasts: that unit names every class of
    #gen_type_structs already."""
    types = own_types(catalog)
    crs = crs_types(catalog)
    return ("void RegisterGeneratedTypes(ExtensionLoader &loader) {\n"
            + "".join(register_type_line(t, "%s::%s()" % (c, t), crs) + "\n" for t, c, _ in types)
            + "}\n")

def crs_types(catalog):
    """The types that take a coordinate reference system as their modifier,
    TGEOMPOINT('EPSG:25832'): the types that carry an SRID (#srid_types), but not the geometry and
    geography whose CRS is DuckDB's own modifier."""
    return srid_types(catalog) - set(catalog["typeRelations"]["predicates"]["geo_basetype"])

def register_type_line(t, accessor, crs):
    """The registration of the type t under its SQL name, as #gen_own_types writes it, binding the
    CRS modifier (#BindSpatialCrsType) of a type of #crs_types."""
    return '    loader.RegisterType("%s", %s%s);' % (t, accessor, ", BindSpatialCrsType" if t in crs else "")

# The helpers of a type stating a coordinate reference system, which #gen_type_structs writes into
# meos_types.hpp for every unit registering a type: DuckDB keeps a CRS on the type, never on a
# value, so a column of type TGEOMPOINT('EPSG:25832') states EPSG:25832 for every row. The CRS of a
# GEOMETRY is read by #CONVERT_TEMPLATE's GeometryCrsSrid, which calls these.
CRS_TYPE_HELPERS = r'''/**
 * The SRID a coordinate reference system names, EPSG:n or OGC:CRS84. A CRS naming no EPSG code
 * (another authority, a definition with no identifier) states no SRID MEOS reads, and is refused
 * rather than read as none.
 */
inline int32_t CrsIdentifierSrid(const string &id, const string &type_name) {
    const string upper = StringUtil::Upper(id);
    string code;
    if (StringUtil::StartsWith(upper, "EPSG:")) {
        code = id.substr(5);
    } else if (upper == "OGC:CRS84") {
        return 4326;
    } else {
        code = id;
    }
    if (!code.empty() && code.size() <= 9 &&
        std::all_of(code.begin(), code.end(), [](char c) { return c >= '0' && c <= '9'; })) {
        return (int32_t) std::stoi(code);
    }
    throw InvalidInputException("The coordinate reference system '%s' of a %s names no EPSG code", id, type_name);
}

/**
 * The coordinate reference system the type of a spatial value of MobilityDuck states as its
 * modifier, or the empty string when the type states none.
 */
inline string SpatialTypeCrs(const LogicalType &type) {
    if (type.id() != LogicalTypeId::BLOB || !type.HasAlias() || !type.HasExtensionInfo()) {
        return string();
    }
    const auto &modifiers = type.GetExtensionInfo()->modifiers;
    if (modifiers.size() != 1 || modifiers[0].value.IsNull()) {
        return string();
    }
    return StringValue::Get(modifiers[0].value);
}

/**
 * The type of a spatial value of MobilityDuck stating the coordinate reference system its
 * modifier names, TGEOMPOINT('EPSG:25832') or TGEOMPOINT(25832), and with no modifier the type
 * itself. An EPSG code is kept as EPSG:n, so that both spellings name one type.
 */
inline LogicalType BindSpatialCrsType(BindLogicalTypeInput &input) {
    const string &name = input.base_type.GetAlias();
    if (input.modifiers.empty()) {
        return input.base_type;
    }
    if (input.modifiers.size() != 1) {
        throw BinderException("The type %s takes one modifier, its coordinate reference system", name);
    }
    const Value &modifier = input.modifiers[0].GetValue();
    string crs;
    if (modifier.type().IsIntegral()) {
        crs = "EPSG:" + modifier.ToString();
    } else if (modifier.type().id() == LogicalTypeId::VARCHAR) {
        crs = StringValue::Get(modifier);
    } else {
        throw BinderException("The modifier of the type %s is a coordinate reference system, not a %s",
                              name, modifier.type().ToString());
    }
    const int32_t srid = CrsIdentifierSrid(crs, name);
    crs = StringUtil::Upper(crs) == "OGC:CRS84" ? string("OGC:CRS84") : "EPSG:" + std::to_string(srid);
    // a copy sharing the catalog's type information would stamp the CRS on the plain type itself
    LogicalType type = input.base_type.DeepCopy();
    auto info = make_uniq<ExtensionTypeInfo>();
    info->modifiers.emplace_back(Value(crs));
    // the type prints as it is written, tgeompoint('EPSG:25832')
    info->modifiers.back().label = "'" + crs + "'";
    type.SetExtensionInfo(std::move(info));
    return type;
}
'''

def gen_type_structs(catalog, enum, out_path):
    """Write src/include/generated/meos_types.hpp: the class of every type the binding registers,
    which every unit naming a type includes. A collection family of #TYPEREG_FAMILIES declares its
    accessors, AllTypes and RegisterTypes, defined in generated_type_registration.cpp, with its
    mapping class; each class of #own_types defines its accessors in place, and AllTypes lists
    them in the order of the MeosType enum."""
    enum_names = {v["name"] for v in enum["values"]}
    order = {v["name"]: i for i, v in enumerate(enum["values"])}
    L = ["// GENERATED by tools/codegen_duck_udfs.py — do not edit by hand.",
         "// The class of every type the binding registers, from the catalog's MeosType enum and",
         "// sqlTypes.",
         "",
         "#pragma once",
         "",
         "#include <string>",
         "#include <vector>",
         '#include "duckdb/common/exception.hpp"',
         '#include "duckdb/common/string_util.hpp"',
         '#include "duckdb/common/types.hpp"',
         '#include "duckdb/function/scalar_function.hpp"',
         '#include "duckdb/main/extension/extension_loader.hpp"',
         "#include <duckdb/parser/parsed_data/create_scalar_function_info.hpp>",
         "#include <algorithm>",
         '#include "duckdb/common/extension_type_info.hpp"',
         '#include "duckdb/parser/parsed_data/create_type_info.hpp"',
         '#include "generated/meos_declarations.hpp"',
         "",
         "namespace duckdb {",
         ""]
    L += CRS_TYPE_HELPERS.split("\n")
    for fam in TYPEREG_FAMILIES:
        names = [b + fam["suffix"] for b in typereg_members(enum_names, fam["suffix"])]
        L.append("struct %s {" % fam["cls"])
        L += ["    static LogicalType %s();" % n for n in names]
        L.append("    static const std::vector<LogicalType> &AllTypes();")
        L.append("    static void RegisterTypes(ExtensionLoader &loader);")
        L += ["};", "", "struct %s {" % fam["mapping"],
              "    static MeosType GetMeosTypeFromAlias(const std::string &alias);",
              "    static LogicalType GetChildType(const LogicalType &type);"]
        if fam["spanset_extra"]:
            L += ["    static LogicalType GetBaseType(const LogicalType &type);",
                  "    static LogicalType GetSetType(const LogicalType &type);"]
        L += ["};", ""]
    types = own_types(catalog)
    for c in dict.fromkeys(c for _, c, _ in types):
        mine = sorted(((t, phys) for t, cc, phys in types if cc == c),
                      key=lambda tp: order["T_" + tp[0].upper()])
        L.append("struct %s {" % c)
        for t, phys in mine:
            L += ["    static LogicalType %s() {" % t,
                  "        LogicalType type(LogicalTypeId::%s);" % phys,
                  '        type.SetAlias("%s");' % t,
                  "        return type;",
                  "    }"]
        L += ["    static const std::vector<LogicalType> &AllTypes() {",
              "        static const std::vector<LogicalType> types = {%s};"
              % ", ".join("%s()" % t for t, _ in mine),
              "        return types;",
              "    }",
              "};",
              ""]
    L.append("} // namespace duckdb")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # BINDING-HEADER-PARSE-OK: writes a generated header; reads nothing
    open(out_path, "w").write(MDB_LICENSE + "\n".join(L) + "\n")

def gen_type_registration(catalog, out_path):
    enum = [e for e in catalog.get("enums", []) if e["name"] == "MeosType"][0]
    enum_names = {v["name"] for v in enum["values"]}
    parts = [
        "// GENERATED by tools/codegen_duck_udfs.py — do not edit by hand.",
        "// Collection type registration (set / span / spanset). The type list of",
        "// each family is the (base-value x container) grid the catalog MeosType",
        "// enum declares, so the orthogonality is mechanical and phantom-free.",
        "",
        '#include "generated/meos_declarations.hpp"',
        '#include "generated/meos_types.hpp"',
        '#include "duckdb/main/extension/extension_loader.hpp"',
        "#include <unordered_map>",
        "",
        "namespace duckdb {",
        "",
    ]
    for fam in TYPEREG_FAMILIES:
        parts.append(emit_typereg_family(fam, enum_names))
    parts.append("} // namespace duckdb")
    open(out_path, "w").write(MDB_LICENSE + "\n".join(parts))
    inc_dir = os.path.join(os.path.dirname(os.path.dirname(out_path)), "include", "generated")
    gen_type_structs(catalog, enum, os.path.join(inc_dir, "meos_types.hpp"))
    # The set types the enum admits and the set names the UDF surface scopes by must be the same
    # list: a type registered without its name scope leaves its whole family unbound, and a scope
    # without a type names an accessor that does not compile. Both read BASE_ORDER, so this states
    # the invariant rather than checking two independent lists.
    reg_sets = {b + "set" for b in typereg_members(enum_names, "set")}
    if reg_sets != set(SET_TYPES):
        raise SystemExit("set type registration and SET_TYPES disagree: "
                         "registered-only %s, scoped-only %s"
                         % (sorted(reg_sets - set(SET_TYPES)), sorted(set(SET_TYPES) - reg_sets)))
    counts = {f["cls"]: len(typereg_members(enum_names, f["suffix"])) for f in TYPEREG_FAMILIES}
    return counts

TEMPORAL_COVERING_HEADER = """#pragma once

#include <string>

namespace duckdb {

/* A covering column TemporalParquet declares for a temporal column: the struct
 * column <column><column_suffix> carries the bounds named in `bounds` */
struct TemporalCovering {
    const char *key;               /* bbox, tspan or vspan; nullptr ends a list */
    const char *column_suffix;     /* the suffix naming the struct column */
    const char *const *bounds;     /* the bound names, ended by nullptr */
};

/* The TemporalParquet description a temporal base type fixes */
struct TemporalCoveringType {
    const char *base_type;
    const char *edges;                 /* GeoParquet edges, nullptr when the base fixes none */
    const TemporalCovering *coverings; /* ended by a covering whose key is nullptr */
};

/* Return the description of @p base_type, or nullptr for a type TemporalParquet
 * gives no covering (src/generated/generated_temporal_covering.cpp) */
const TemporalCoveringType *TemporalCoveringOf(const std::string &base_type);

} // namespace duckdb
"""

def gen_temporal_covering_header(out_path):
    """Write src/include/generated/temporal_covering.hpp: the classes of the table
    #gen_temporal_covering writes and the function returning its entry for a base type."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # BINDING-HEADER-PARSE-OK: writes a generated header; reads nothing
    open(out_path, "w").write(MDB_LICENSE +
        "// GENERATED by tools/codegen_duck_udfs.py — do not edit by hand.\n"
        "// The TemporalParquet description of a temporal base type.\n\n" + TEMPORAL_COVERING_HEADER)

def gen_temporal_covering(catalog, out_path):
    """Emit the TemporalParquet description of each temporal base type temporalFooter writes.

    The covering keys, the struct-column suffixes and the bounds each covering carries come from
    the catalog's temporalCovering descriptor (MEOS-API meta/temporal-covering.json), in the order
    it gives them. A field the descriptor conditions on a property of the value (`when`, the z
    bounds of a 3D value) is left out: temporalFooter reads only the base type of a column, so it
    states only what the base type fixes. The GeoParquet edges come from the catalog's
    temporalTypes: a geometry base is planar and a geography base spherical, the counterparts of the
    Parquet GEOMETRY and GEOGRAPHY logical types."""
    cov = catalog.get("temporalCovering") or {}
    by_type = cov.get("byType") or {}
    if not by_type:
        raise SystemExit("the catalog carries no temporalCovering: derive it from the MEOS-API "
                         "repository root, where run.py finds meta/temporal-covering.json")
    ttypes = catalog.get("temporalTypes", {})
    edges_of_base = {"geometry": "planar", "geography": "spherical"}
    unknown = sorted(t for t in by_type if t not in ttypes)
    if unknown:
        raise SystemExit("temporalCovering lists types absent from temporalTypes: %s" % unknown)
    # A type whose base fixes edges but that has no covering would lose its edges silently.
    uncovered = sorted(t for t, v in ttypes.items()
                       if v.get("base") in edges_of_base and t not in by_type)
    if uncovered:
        raise SystemExit("temporal types with a geometry or geography base and no covering: %s"
                         % uncovered)
    ident = lambda s: re.sub(r"[^A-Za-z0-9]", "_", s).upper()
    lines = [
        "// GENERATED by tools/codegen_duck_udfs.py — do not edit by hand.",
        "// The TemporalParquet covering of each temporal base type the catalog's",
        "// temporalCovering descriptor lists, and the GeoParquet edges its base type",
        "// fixes: a geometry base is planar and a geography base spherical.",
        "",
        '#include "generated/temporal_covering.hpp"',
        "",
        "namespace duckdb {",
        "",
        "namespace {",
        "",
    ]
    entries = []
    for t, entry in by_type.items():
        rows = []
        for c in entry["coverings"]:
            template = c["column"]
            if not template.startswith("{col}"):
                raise SystemExit("covering %r of %s names the column %r, not {col}<suffix>"
                                 % (c["key"], t, template))
            bounds = [f["name"] for f in c["fields"] if "when" not in f]
            arr = "BOUNDS_%s_%s" % (ident(t), ident(c["key"]))
            lines.append("const char *const %s[] = {%s, nullptr};"
                         % (arr, ", ".join('"%s"' % b for b in bounds)))
            rows.append('    {"%s", "%s", %s},' % (c["key"], template[len("{col}"):], arr))
        lines.append("const TemporalCovering COVERINGS_%s[] = {" % ident(t))
        lines += rows
        lines += ["    {nullptr, nullptr, nullptr}};", ""]
        edges = edges_of_base.get(ttypes[t].get("base"))
        entries.append('    {"%s", %s, COVERINGS_%s},'
                       % (t, '"%s"' % edges if edges else "nullptr", ident(t)))
    lines.append("const TemporalCoveringType TEMPORAL_COVERING_TYPES[] = {")
    lines += entries
    lines += ["};", "", "} // namespace", "",
              "const TemporalCoveringType *TemporalCoveringOf(const std::string &base_type) {",
              "    for (const auto &entry : TEMPORAL_COVERING_TYPES) {",
              "        if (base_type == entry.base_type) return &entry;",
              "    }",
              "    return nullptr;",
              "}",
              "",
              "} // namespace duckdb",
              ""]
    open(out_path, "w").write(MDB_LICENSE + "\n".join(lines))
    return len(entries)


# What a call of MEOS reads beside the declarations: a string with the size its writer states, the
# size slot of a writer whose size the call does not read, and the MEOS names of the time types,
# which DuckDB's own Interval and Timestamp would otherwise hide.
DECLARATION_HELPERS = """// A string of MEOS with the size its writer states, terminator included, or 0 from a writer
// stating none.
struct SizedString {
    char *s;
    size_t size;
    SizedString(char *str, size_t str_size = 0) : s(str), size(str_size) {}
    operator char *() const { return s; }
};

// The size a string writer of MEOS states and a call does not read: MEOS refuses a
// null size, and this slot lasts for the expression calling the writer.
struct UnreadSize {
    size_t size = 0;
    operator size_t *() { return &size; }
};

// The MEOS time types, named apart from DuckDB's Interval and Timestamp
using MeosInterval = ::Interval;
using MeosTimestamp = ::Timestamp;
"""

def gen_meos_declarations(catalog, out_path):
    """The MEOS surface every unit reaches, from the catalog alone, as #gen_index_search_ops emits
    the index search: rule 3 of MobilityDB's generation plan. Every header the catalog states, the
    `include` path under the install include directory of each struct, enum, callback and
    non-vendored function, is included, `meos.h` first, the other headers building on it; every
    non-vendored function is then declared from its catalog signature, so no list of headers
    decides what a unit can call. generated/meos_declarations.hpp, which every unit includes before any
    DuckDB header, includes this one, so each MEOS header is parsed before duckdb::Interval comes
    into scope: a MEOS header a unit parses first after it reads `Interval` as ambiguous. The name
    is parenthesized, `(name)(...)`, which keeps a function-like macro of the same name
    (SET_BBOX_PTR of meos_internal.h) from expanding over the declaration; a variadic function
    (meos_error) ends in `...`."""
    heads = {e["include"] for sec in ("structs", "enums", "callbacks")
             for e in catalog.get(sec, []) if e.get("include")}
    heads |= {f["include"] for f in catalog["functions"]
              if not f.get("vendored") and f.get("include")}
    heads = sorted(heads, key=lambda h: (h != "meos.h", h))
    decls = []
    for f in sorted((f for f in catalog["functions"] if not f.get("vendored")),
                    key=lambda f: f["name"]):
        params = list(C_PARAMS[f["name"]])
        if f.get("variadic"):
            params.append("...")
        decls.append(f'extern {f["returnType"]["c"]} ({f["name"]})({", ".join(params) or "void"});')
    lines = ["// GENERATED by tools/codegen_duck_udfs.py from the MEOS-API catalog — DO NOT EDIT.",
             "#pragma once", "", "#include <cstddef>", "#include <cstdint>", "", 'extern "C" {']
    lines += [f"#include <{h}>" for h in heads]
    lines += [""] + decls + ["}", "", DECLARATION_HELPERS]
    open(out_path, "w").write(MDB_LICENSE + "\n".join(lines))
    return len(heads), len(decls)


def gen_index_search_ops(catalog, out_path):
    """The index search each operator name asks of an in-memory index, from the catalog's
    per-signature `indexSearch` {columnLeft, columnRight} (MEOS-API docs/index-search.md), as
    #gen_temporal_covering emits the covering from the catalog's temporalCovering. A signature is
    reached under its SQL name and under its operator's symbol, the symbol read from the doc
    comment of its columnLeft value in the catalog's IndexSearchOp enum ("..., `&<` operator").
    A name answering two different pairs fails generation: one name routes one way."""
    enum = next((e for e in catalog.get("enums", []) if e.get("name") == "IndexSearchOp"), None)
    if enum is None:
        raise SystemExit("FATAL: the catalog carries no IndexSearchOp enum")
    symbol = {}
    for v in enum["values"]:
        m = re.search(r"`([^`]+)`\s+operator", v.get("doc") or "")
        if not m:
            raise SystemExit("FATAL: IndexSearchOp %s names no operator in its doc" % v["name"])
        symbol[v["name"]] = m.group(1)
    routes = {}
    for f in catalog["functions"]:
        for sig in f.get("sqlSignatures") or []:
            ix = sig.get("indexSearch")
            if not ix:
                continue
            pair = (ix["columnLeft"], ix.get("columnRight"))
            for name in (symbol[ix["columnLeft"]], sig.get("sqlName") or f["sqlfn"]):
                routes.setdefault(name, set()).add(pair)
    clash = sorted(n for n, pairs in routes.items() if len(pairs) > 1)
    if clash:
        raise SystemExit("FATAL: names routed to two index searches: %s" % ", ".join(clash))
    lines = [
        "// GENERATED by tools/codegen_duck_udfs.py from the MEOS-API catalog — DO NOT EDIT.",
        "// The index search of every operator name, `column <name> query` and `query <name> column`,",
        "// from the per-signature indexSearch of the catalog.",
        "#pragma once",
        "",
        "#include \"generated/meos_declarations.hpp\"",
        "",
        "namespace duckdb {",
        "",
        "//! A name an in-memory index answers and the MEOS search it asks for. A predicate is read as",
        "//! `column <name> query`; with the query on the left it asks for `commuted`, and an operator",
        "//! whose MobilityDB declaration has no COMMUTATOR (the overlapping orderings) has none, so a",
        "//! predicate written that way is answered by a scan.",
        "struct IndexOperatorEntry {",
        "\tconst char *name;",
        "\t//! The search of `column <name> query`",
        "\tIndexSearchOp direct;",
        "\t//! True when `query <name> column` has a search",
        "\tbool has_commuted;",
        "\t//! The search of `query <name> column`, meaningful only when has_commuted",
        "\tIndexSearchOp commuted;",
        "};",
        "",
        "static constexpr IndexOperatorEntry INDEX_OPERATORS[] = {",
    ]
    for name in sorted(routes):
        left, right = next(iter(routes[name]))
        lines.append('    {"%s", %s, %s, %s},' % (name, left, "true" if right else "false",
                                                  right or left))
    lines += ["};", "", "} // namespace duckdb", ""]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    open(out_path, "w").write(MDB_LICENSE + "\n".join(lines))
    return len(routes)

# ── aggregates: the catalog's `aggregates` section ──
# An aggregate of the catalog states, per CREATE AGGREGATE of MobilityDB, its argument and result
# types, the type of its state, and the public MEOS function of each role it defines: transition,
# combine and final. Each one registers as a #MeosAggregate (src/include/mobilityduck/
# meos_aggregate.hpp) over an operations struct written here, which decodes the arguments of a
# row, calls the roles and encodes the result; the template holds what is common to every one,
# the release of the states and the gathering of the rows of an aggregate stating no combine.
# The rules are JMEOS's (#_catalog_aggregates of tools/codegen_jvm.py): the SQL arguments after
# the first pair with the transition's parameters after its state in the order of the signature
# the aggregate names (its sqlArgParams), a parameter that signature binds takes its literal, an
# aggregate is registered under its `altSqlName` where it has one, since DuckDB holds a scalar
# and an aggregate of one name in one catalog slot, and under its own name otherwise.

# The DuckDB type of each SQL type an aggregate takes or answers. A SQL type absent from it is one
# the binding registers no type for (geography), and an aggregate over it is left out, but for a
# result carried as the row of the fields of a structure (#struct_row, summarystats).
AGG_SQL_TYPE = {**SIG_TEMPORAL_ACC, **SET_SIG_ACC, **SQL_CONTAINER_ACC, **SQL_BASE_TO_DUCK, **CELL_SQL,
                **{b: acc for b, acc in BASE_LOGICAL.items() if not acc.startswith("LogicalType::")},
                "geometry": "MobilityDuckGeometryType()",
                "geomset": "SpatialSetType::geomset()", "geogset": "SpatialSetType::geogset()"}
# The C++ type a column of each SQL scalar type holds; every other type is a blob (string_t).
AGG_SQL_PHYSICAL = {"integer": "int32_t", "bigint": "int64_t", "float": "double", "boolean": "bool",
                    "date": "date_t", "timestamptz": "timestamp_tz_t", "interval": "interval_t",
                    **{c: "uint64_t" for c in CELL_SQL}}
# The C value of a by-value parameter from the column value `v`: (field type, expression).
AGG_BYVALUE = {"int32_t": ("int32_t", "v"), "int64_t": ("int64_t", "v"),
               "double": ("double", "v"), "bool": ("bool", "v"),
               "uint64_t": ("uint64_t", "(uint64_t) v"),
               "TimestampTz": ("TimestampTz", "(TimestampTz) DuckDBToMeosTimestamp(v).value"),
               "DateADT": ("DateADT", "ToMeosDate(v)")}
# The encoder of a result of each C type into a DuckDB blob, releasing it.
AGG_WRITE = {**{b: e for b, (_, e) in PTR_RET.items()}, "TPCBox": "TpcboxToBlob(result, %s)"}


def _agg_literal(p, lit):
    """The C++ literal of a bound or defaulted parameter, or None."""
    b = base(p["canonical"])
    if lit.strip().upper() == "NULL":
        return "nullptr" if "*" in norm(p["canonical"]) else None
    if b in ENUM_MEMBERS:
        return lit if lit in ENUM_MEMBERS[b] else None
    if b in AGG_BYVALUE:
        return sql_default_to_cpp(lit)
    return None


def _agg_input(p, sql, k):
    """How SQL argument k of type `sql` reaches the C parameter p: (fields, decode, call, free)
    with `v` the column value in decode, or None."""
    canon, b = norm(p["canonical"]), base(p["canonical"])
    a = "row.a%d" % k
    if "*" in canon:
        if b in PTR_IN and AGG_SQL_PHYSICAL.get(sql) is None:
            dec = PTR_IN[b][1] % "v"
            ft = "Temporal" if PTR_IN[b][0] == "MD_TEMPORAL" else b
            call = a if ft == b else "(const %s *) %s" % (b, a)
            return ["%s *a%d;" % (ft, k)], "%s = %s;" % (a, dec), call, "%s(%s);" % (release_of(dec), a)
        if b == "GSERIALIZED" and sql == "geometry":
            return (["GSERIALIZED *a%d;" % k], "%s = GeometryToGSerialized(v, 0);" % a, a,
                    f"{RELEASE}(%s);" % a)
        if b == "text" and sql == "text":
            return ["text *a%d;" % k], "%s = MakeText(v);" % a, a, f"{RELEASE}(%s);" % a
        if b == "char" and sql == "text":
            return ["char *a%d;" % k], "%s = strdup(v.GetString().c_str());" % a, a, "free(%s);" % a
        if b == "Interval" and sql == "interval":
            return (["MeosInterval a%d;" % k, "bool a%d_set;" % k],
                    "%s = IntervaltToInterval(v); %s_set = true;" % (a, a),
                    "(%s_set ? &%s : nullptr)" % (a, a), "")
        return None
    if b in ENUM_READER and sql == "text":
        return (["%s a%d;" % (b, k)], "%s = %s(v.GetString().c_str());" % (a, ENUM_READER[b]),
                a, "")
    if b in AGG_BYVALUE and sql in AGG_SQL_PHYSICAL:
        ft, e = AGG_BYVALUE[b]
        return ["%s a%d;" % (ft, k)], "%s = %s;" % (a, e), a, ""
    return None


def _agg_ops(n, a, fns_by_name):
    """The operations struct of catalog aggregate `a`, numbered n, or (None, reason)."""
    roles = {r: (a.get(r) or {}).get("meos") for r in ("transition", "combine", "final")}
    args, ret, stype = a.get("args") or [], a["ret"], a["stype"]
    if not args:
        return None, "no argument"
    sr = None if ret in AGG_SQL_TYPE else struct_row(ret)
    for t in args + [ret]:
        if t not in AGG_SQL_TYPE and not (t == ret and sr):
            return None, "type %s" % t
    if any(r and r not in fns_by_name for r in roles.values()):
        return None, "role not in the catalog"
    tf = fns_by_name[roles["transition"]]
    gathers = not roles["combine"]
    params = tf.get("params") or []
    state_c = base(params[0]["canonical"])
    vis = params[1:]
    sig = next((s for s in tf.get("sqlSignatures") or [] if s.get("args") == [stype] + args), {})
    bound = {**((tf.get("shape") or {}).get("boundArgs") or {}), **(sig.get("boundArgs") or {})}
    bound = {n: v for n, v in bound.items() if n in {p["name"] for p in vis}}
    walk = [i for i, p in enumerate(vis) if p["name"] not in bound]
    order = sig.get("sqlArgParams") or (tf.get("shape") or {}).get("sqlArgParams")
    if order:
        at = {p["name"]: i for i, p in enumerate(vis)}
        if set(order) <= set(at) and sorted(at[n] for n in order) == walk:
            walk = [at[n] for n in order]
    if len(walk) != len(args):
        return None, "arity"
    call = [None] * len(vis)
    for i, p in enumerate(vis):
        if p["name"] in bound:
            call[i] = _agg_literal(p, bound[p["name"]])
            if call[i] is None:
                return None, "bound %s" % bound[p["name"]]
    nullable = set((tf.get("shape") or {}).get("nullable") or [])
    null_binds = sig.get("nullDefaultBinds") or {}
    fields, checks, decodes, frees = [], [], [], []
    for k, (i, sql) in enumerate(zip(walk, args)):
        p = vis[i]
        got = _agg_input(p, sql, k)
        if got is None:
            return None, "argument %s/%s" % (sql, norm(p["canonical"]))
        fl, dec, c, fr = got
        fields += fl
        call[i] = c
        if fr:
            frees.append(fr)
        phys = AGG_SQL_PHYSICAL.get(sql, "string_t")
        checks.append("        idx_t j%d = fmt[%d].sel->get_index(i);\n"
                      "        bool n%d = !fmt[%d].validity.RowIsValid(j%d);" % (k, k, k, k, k))
        get = "UnifiedVectorFormat::GetData<%s>(fmt[%d])[j%d]" % (phys, k, k)
        # A NULL argument: the first skips the row, as a strict transition does; another takes
        # the value the wrapper binds for it (nullDefaultBinds), or a NULL pointer where the
        # parameter admits one, and otherwise skips the row
        if k == 0:
            null = "return false;"
        else:
            lit = (null_binds.get(str(k + 1)) or {}).get(p["name"])
            lit = _agg_literal(p, lit) if lit is not None else None
            if lit is not None and fl[0].startswith("MeosInterval"):
                null = "row.a%d_set = false;" % k
            elif lit is not None:
                null = "row.a%d = %s;" % (k, lit)
            elif p["name"] in nullable and "*" in norm(p["canonical"]):
                null = ("row.a%d_set = false;" % k if fl[0].startswith("MeosInterval")
                        else "row.a%d = nullptr;" % k)
            else:
                null = "return false;"
        # Every skip is decided before anything is decoded, so a skipped row allocates nothing
        if null == "return false;":
            checks.append("        if (n%d) return false;" % k)
            decodes.append("        { auto &v = %s; %s }" % (get, dec))
        else:
            decodes.append("        if (n%d) { %s } else { auto &v = %s; %s }" % (k, null, get, dec))
    ff = fns_by_name.get(roles["final"]) if roles["final"] else None
    # A final the catalog states frees or replaces its state consumes it; any other keeps it,
    # and the state is released after the final, as PyMEOS-CFFI and JMEOS read the same field
    keeps = bool(ff and ff.get("params") and ff["params"][0].get("ownership") not in ("freed", "replaced"))
    res_c = base((ff or tf)["returnType"]["canonical"])
    # A final answering a truth value (raster_same_alignment_finalfn) hands no value of MEOS back
    flag = bool(ff) and norm(ff["returnType"]["canonical"]) == "bool" and ret == "boolean"
    if not flag and ((sr[0] != res_c) if sr else (res_c not in AGG_WRITE)):
        return None, "result %s" % res_c
    cast = lambda fn, i: "static_cast<%s>" % norm(fn["params"][i]["canonical"])  # noqa: E731
    name = "AggOps_%d" % n
    L = ["struct %s {" % name,
         "    struct Row {", *("        %s" % f for f in fields), "    };",
         "    static constexpr idx_t ARITY = %d;" % len(args),
         "    static constexpr bool GATHERS = %s;" % ("true" if gathers else "false"),
         "    static constexpr bool HAS_FINAL = %s;" % ("true" if ff else "false"),
         "    static constexpr bool KEEPS = %s;" % ("true" if keeps else "false"),
         "    static bool Read(UnifiedVectorFormat fmt[], idx_t i, Row &row) {",
         *checks, *decodes, "        return true;", "    }",
         "    static void *Transition(void *s, Row &row) {",
         "        return %s(%s(s)%s);" % (tf["name"], cast(tf, 0), "".join(", " + c for c in call)),
         "    }",
         "    static void Free(Row &row) {",
         *("        %s" % fr for fr in frees),
         "        (void) row;", "    }"]
    if roles["combine"]:
        cf = fns_by_name[roles["combine"]]
        L += ["    static void *Combine(void *a, void *b) {",
              "        return %s(%s(a), %s(b));" % (cf["name"], cast(cf, 0), cast(cf, 1)), "    }"]
        # A combine that reads its second state answers a copy of it where the first is NULL. One
        # the catalog states consumes it (temporal_tmax_combinefn) answers the state itself, whose
        # copy is then the one its serialize and deserialize make
        if cf["params"][1].get("ownership") not in ("freed", "replaced"):
            L += ["    static void *Copy(void *s) {",
                  "        return %s(nullptr, %s(s));" % (cf["name"], cast(cf, 1)), "    }"]
        else:
            ser, des = (fns_by_name.get((a.get(r) or {}).get("meos")) for r in ("serialize", "deserialize"))
            if not ser or not des:
                return None, "no copy of a state"
            L += ["    static void *Copy(void *s) {", "        size_t size;",
                  "        auto *bytes = %s(%s(s), &size);" % (ser["name"], cast(ser, 0)),
                  "        void *copy = %s(bytes, size);" % des["name"],
                  "        meos_free(bytes);", "        return copy;", "    }"]
    else:
        L += ["    static void *Combine(void *, void *) {", "        return nullptr;", "    }",
              "    static void *Copy(void *) {", "        return nullptr;", "    }"]
    # A structure carried as a row (#struct_row_lines): where the final answers none over a state,
    # having raised no error, the rows read counted nothing (raster_summary_stats_finalfn), and the
    # answer is the empty row MobilityDB's final writes, a structure counting nothing standing for
    # it until Write; no row read leaves no state, and the answer NULL
    counts, empty, writes = struct_row_lines(sr, "x", "i") if sr else ([], [], [])
    if ff and counts:
        L += ["    static %s *Empty() {" % res_c, "        static %s empty {};" % res_c,
              "        return &empty;", "    }",
              "    static void *Final(void *s) {",
              "        %s *r = %s(%s(s));" % (res_c, ff["name"], cast(ff, 0)),
              "        return r ? r : Empty();", "    }"]
    elif flag:
        # one of two static values stands for the answer until Write, and none is released
        L += ["    static void *Final(void *s) {",
              "        static bool answers[2] = {false, true};",
              "        return &answers[%s(%s(s)) ? 1 : 0];" % (ff["name"], cast(ff, 0)), "    }"]
    elif ff:
        L += ["    static void *Final(void *s) {",
              "        return %s(%s(s));" % (ff["name"], cast(ff, 0)), "    }"]
    else:
        L += ["    static void *Final(void *s) {", "        return s;", "    }"]
    if sr:
        L += ["    static void Write(Vector &result, idx_t i, void *r) {",
              "        auto *x = static_cast<%s *>(r);" % res_c,
              "        auto &cols = StructVector::GetEntries(result);"]
        if counts:
            L += ["        if (%s) {" % " && ".join("x->%s == 0" % fl for fl in counts),
                  *("            %s" % w for w in empty),
                  "        } else {", *("            %s" % w for w in writes), "        }"]
        else:
            L += ["        %s" % w for w in writes]
        L += ["        Drop(x);", "    }"]
    elif flag:
        L += ["    static void Write(Vector &result, idx_t i, void *r) {",
              "        FlatVector::GetData<bool>(result)[i] = *static_cast<bool *>(r);", "    }"]
    else:
        L += ["    static void Write(Vector &result, idx_t i, void *r) {",
              "        FlatVector::GetData<string_t>(result)[i] = %s;"
              % (AGG_WRITE[res_c] % ("static_cast<%s *>(r)" % res_c)), "    }"]
    # What Final answers is a value MEOS returns, released with meos_free, but for the empty
    # structure a counting final answers in place of none
    L += ["    static void Drop(void *) {", "    }", "};", ""] if flag else [
          "    static void Drop(void *r) {",
          f"        if (r != Empty()) {RELEASE}(r);" if ff and counts else f"        {RELEASE}(r);",
          "    }", "};", ""]
    reg = "MeosAggregate<%s>::Function({%s}, %s)" % (
        name, ", ".join(AGG_SQL_TYPE[t] for t in args), sr[1] if sr else AGG_SQL_TYPE[ret])
    return ("\n".join(L), reg, state_c), None


def gen_aggregates(d, out_path, scalars):
    """Write one unit registering every aggregate of the catalog's `aggregates` section that the
    binding's types reach, grouped into one function set per name, and answer
    (registered, {reason: count}) for what is left out. `scalars` holds the folded names of the
    scalar functions the surface registers: an aggregate sharing one is a load failure, so it
    stops the generation."""
    fns_by_name = {f["name"]: f for f in d["functions"]}
    sets, left, seen, bodies = defaultdict(list), Counter(), set(), []
    for a in d.get("aggregates") or []:
        name = a.get("altSqlName") or a["sqlName"]
        key = (name.lower(), tuple(a.get("args") or []))
        if key in seen:
            continue
        got, why = _agg_ops(len(bodies), a, fns_by_name)
        if got is None:
            left[why] += 1
            continue
        seen.add(key)
        body, reg, _ = got
        bodies.append(body)
        sets[name].append(reg)
    clash = sorted(n for n in sets if n.lower() in scalars)
    if clash:
        raise SystemExit("an aggregate and a scalar share a name, which DuckDB keeps in one "
                         "catalog slot: %s" % ", ".join(clash))
    regs = []
    for name in sorted(sets, key=str.lower):
        regs.append("    {\n        AggregateFunctionSet set(\"%s\");" % name)
        regs += ["        set.AddFunction(%s);" % r for r in sets[name]]
        regs.append("        RegisterMeosFunction(loader, std::move(set));\n    }")
    text = (PREAMBLE[0].replace('#include "mobilityduck/meos_registration.hpp"\n',
                                '#include "mobilityduck/meos_registration.hpp"\n'
                                '#include "mobilityduck/meos_aggregate.hpp"\n', 1)
            + "\n".join(bodies) + "} // anonymous\n\n"
            + "// The aggregates of the MEOS catalog, one function set per name.\n"
            + "void RegisterGeneratedAggregates(ExtensionLoader &loader) {\n"
            + "\n".join(regs) + "\n}\n\n} // namespace duckdb\n")
    open(out_path, "w").write(MDB_LICENSE + sized_calls(text))
    return sum(len(v) for v in sets.values()), len(sets), left


def check_cell_slots(fns):
    """Stop the generator where the catalog names a type of its own over a width that no DuckDB
    type maps, or where a cell id would be typed as a cell other than the one its slot's
    `typedef` names: a slot whose `typedef` CELL_TYPEDEF lacks, a uint64 slot of a function
    scoped to one cell temporal type (CELL_BASEVAL, as #ret_type and #arg_type type it) or
    declared a cell type by a signature (CELL_SQL, as #static_cell_arg and #static_cell_ret type
    it) whose `typedef` names another cell or none. The mirror of the `BASE_CBASE` check of
    #main: a catalog the maps do not match reports here instead of emitting a mistyped UDF."""
    bad = []
    for f in fns:
        slots = list(f.get("params") or []) + [f["returnType"]]
        for p in slots:
            td = p.get("typedef")
            if td is not None and td not in CELL_TYPEDEF:
                bad.append("%s: slot %s names typedef %s, which no DuckDB type maps"
                           % (f["name"], p.get("name", "<return>"), td))
        if f.get("api") != "public" or not f.get("sqlfn"):
            continue
        sc = reg_scope(f["name"])
        if sc and sc[0] == "types" and len(sc[1]) == 1 and sc[1][0] in CELL_BASEVAL:
            want = CELL_BASEVAL[sc[1][0]]
            for p in slots:
                if base(p["canonical"]) in CELL_UINT and CELL_TYPEDEF.get(p.get("typedef")) != want:
                    bad.append("%s: slot %s (%s) is typed %s by its scope, its typedef is %s"
                               % (f["name"], p.get("name", "<return>"), p["canonical"], want,
                                  p.get("typedef")))
        params = f.get("params") or []
        for s in f.get("sqlSignatures") or []:
            args = s.get("args") or []
            pairs = list(zip(params, args)) if len(args) == len(params) else []
            pairs.append((f["returnType"], s.get("ret")))
            for p, t in pairs:
                if (t in CELL_SQL and base(p["canonical"]) in CELL_UINT
                        and "*" not in norm(p["canonical"])
                        and CELL_TYPEDEF.get(p.get("typedef")) != CELL_SQL[t]):
                    bad.append("%s: slot %s (%s) is declared %s, its typedef is %s"
                               % (f["name"], p.get("name", "<return>"), p["canonical"], t,
                                  p.get("typedef")))
    if bad:
        raise SystemExit("cell types the catalog does not support:\n   " + "\n   ".join(bad))

def unmapped_types(reasons):
    """The C types of the `arg:`/`ret:` exclusions of #supported, each with its count, a function
    it excludes and, for a name PostgreSQL declares, its definition in the catalog's `typedefs`,
    so the report states every type the maps do not carry instead of a bare count."""
    out = []
    for (kind, t), (n, fn) in sorted(reasons.items(), key=lambda x: (-x[1][0], x[0])):
        d = TYPEDEFS.get(base(t))
        out.append("%s %s%s x%d (e.g. %s)"
                   % (kind, t, " (%s = %s)" % (base(t), d) if d else "", n, fn))
    return out

def main():
    global RETIRED_GROUPS
    pos = [a for a in sys.argv[1:] if not a.startswith("--")]
    # --rebaseline-gaps rewrites #SQL_GAPS from what the generation leaves unreached
    rebaseline_gaps = "--rebaseline-gaps" in sys.argv[1:]
    for fl in [a for a in sys.argv[1:] if a.startswith("--")]:
        if fl.startswith("--retire="):
            RETIRED_GROUPS = {x for x in fl[len("--retire="):].split(",") if x}
        # (the --prefix / g_ coexistence flag is removed for good — names are always canonical)
    # Default to the in-repo vendored catalog at a STABLE path (mirrors JMEOS's
    # codegen/input/meos-idl.json, overwritten in place on each base refresh — no
    # per-SHA filename, no PIN marker). Provenance is the vcpkg portfile REF + the
    # regen commit message, never a versioned catalog copy.
    out = pos[1] if len(pos) > 1 else None
    d = CATALOG
    fns = d["functions"]
    # BASE_CBASE names each base value type's C struct, the one datum the lowercase base does not
    # spell. Read it back from the catalog rather than trusting the spelling: the struct a base's
    # own functions take as their first pointer argument IS that base's C type, so a rename
    # upstream reports here instead of silently emitting a container that matches nothing.
    for _b, _cb in BASE_CBASE.items():
        _seen = collections.Counter(
            base(f["params"][0]["canonical"]) for f in fns
            if f["name"].startswith(_b + "_") and f.get("params")
            and norm(f["params"][0]["canonical"]).endswith("*"))
        if not _seen or _seen.most_common(1)[0][0] != _cb:
            raise SystemExit("BASE_CBASE[%r] = %r does not match the catalog: %s"
                             % (_b, _cb, _seen.most_common(3) or "no pointer-carried function"))
    # struct layouts (e.g. Match {i,j}) for the array-return LIST(STRUCT) shape — from the catalog.
    STRUCTS.update({s["name"]: s for s in d.get("structs", [])})
    # macro values, so a literal a PG wrapper binds by macro name renders as its value.
    MACRO_VALUES.update({m["name"]: m["value"] for m in d.get("macros", []) if "value" in m})
    ENUM_MEMBERS.update({e["name"]: {v["name"] for v in e.get("values") or []}
                         for e in d.get("enums", [])})
    ENUM_ZERO.update({e["name"]: v["name"] for e in d.get("enums", []) for v in e.get("values") or []
                      if v.get("value") == 0})
    # An enum is read from its name; so is a by-value C type no SQL scalar carries and one public
    # function reads from a string, which the SQL text stands for: the WKB variant every writer
    # takes, read from its endian by wkb_variant_from_endian. The rule is JMEOS's
    # (_enum_parsers in tools/codegen_jvm.py).
    _readers = defaultdict(list)
    for _f in fns:
        _ps = _f.get("params") or []
        _rt = norm(_f["returnType"]["canonical"])
        if (_f.get("api") == "public" and len(_ps) == 1 and norm(_ps[0]["canonical"]) == "char *"
                and "*" not in _rt):
            _readers[_rt].append(_f["name"])
    for _rt, _names in _readers.items():
        if _rt in ENUM_MEMBERS or (len(_names) == 1 and _rt not in SCALAR_ARG):
            ENUM_READER.setdefault(_rt, _names[0])
    # An enum VARCHAR_ARG and SETTING_ARG carry as its name (nullHandleType) parses through the
    # reader the catalog states (nullhandletype_from_string), as shape_arg reads every other enum.
    for _e, _reader in ENUM_READER.items():
        if _e in VARCHAR_ARG:
            VARCHAR_ARG[_e] = VARCHAR_ARG[_e][:2] + ("%s(a2.GetString().c_str())" % _reader,)
        if _e in SETTING_ARG:
            SETTING_ARG[_e] = SETTING_ARG[_e][:3] + ("%s(%%s.GetString().c_str())" % _reader,)
    # A typed text or binary output names two wrappers, its type's I/O function and its asText
    # (tint_out: `#Temporal_out(), #Temporal_as_text()`), so its first wrapper's SQL name is an
    # I/O name, which supported() drops as a cast, while one of its signatures carries the SQL name
    # the surface registers. Such a function takes that name when its signatures carry exactly
    # one non-I/O name, and keeps that name's signatures only.
    for f in fns:
        if not type_support_name(f.get("sqlfn")):
            continue
        sigs = f.get("sqlSignatures") or []
        other = {s.get("sqlName") for s in sigs
                 if s.get("sqlName") and not s.get("typeSupport")}
        if len(other) == 1:
            f["sqlfn"] = other.pop()
            f["sqlSignatures"] = [s for s in sigs if s.get("sqlName") == f["sqlfn"]]
    # A last parameter every signature fixes to one literal leaves the SQL surface: the shapes
    # see the shorter record, and the generated units forward it with the literal.
    projected = {f["name"]: project_bound_tail(f) for f in fns}
    fixed = {p["name"] for f in fns if projected[f["name"]]
             for p in f["params"] if p not in projected[f["name"]]["params"]}
    fns = [projected[f["name"]] or project_bound_tail(f, fixed) or f for f in fns]
    # A projected function keeps the longer call too, over the signatures that
    # declare the parameter (length(tgeogpoint, boolean DEFAULT true), where a false asks for the
    # sphere): its own record #keep_declared_tail forwards under another name, without the
    # default, so the shorter call stays the projected record's alone.
    fns = fns + [k for f in fns for k in keep_declared_tail(f)]
    fns = [g for f in fns for g in project_signature_forms(f)]
    fns = yield_to_type_kernels(fns)
    # name -> catalog entry, so the name-keyed scope rules can read the function's own
    # sqlSignatures (the tspatial_* surface asks which types MobilityDB declares it for).
    FN_BY_NAME.update({f["name"]: f for f in fns})
    check_cell_slots(fns)
    # portable bare-name renderings: operator (@sqlop) -> bareName, straight from the
    # catalog's portableAliases (itself generated from the MEOS doxygen @sqlop tags +
    # the comparison dialect). The SoT; nothing invented here.
    aliases = {}
    for fam in (d.get("portableAliases", {}).get("families", {}) or {}).values():
        for e in fam:
            aliases[e["operator"]] = e["bareName"]
    emittable, reasons, by_fam = [], Counter(), defaultdict(list)
    untyped = {}
    for f in fns:
        why = supported(f)
        if why is None:
            emittable.append(f); by_fam[family(f)].append(f)
        else:
            reasons[why.split(":")[0]] += 1
            kind, _, t = why.partition(":")
            if kind in ("arg", "ret"):
                n, fn = untyped.get((kind, t), (0, f["name"]))
                untyped[(kind, t)] = (n + 1, fn)
    sqlfns = [f for f in fns if f.get("sqlfn")]
    print(f"catalog: {len(fns)} fns, {len(sqlfns)} with sqlfn")
    print(f"EMITTABLE (POC scalar shapes): {len(emittable)}")
    print("top exclusion reasons:", dict(reasons.most_common(8)))
    print("C types the scalar shapes do not map (arg/ret exclusions):")
    for line in unmapped_types(untyped):
        print("   " + line)
    print(f"families: {len(by_fam)} ->", dict(sorted(((k, len(v)) for k, v in by_fam.items()), key=lambda x:-x[1])[:10]))
    poc = [f for f in fns if shape_emittable(f)]
    print(f"\nCOMPILABLE-POC subset (unary generic-Temporal*, full bodies): {len(poc)}")
    if out:
        nu, nb, nt, nr, ns, nsp = gen_cpp(fns, out, aliases)
        print(f"wrote {nu} unary + {nb} binary + {nt} ternary + {ns} set + {nsp} span UDF bodies, {nr} registrations -> {out}")
        # Collection type registration (set/span/spanset) — the (base x container)
        # grid straight from the catalog MeosType enum, emitted as a sibling file.
        treg = os.path.join(os.path.dirname(out), "generated_type_registration.cpp")
        tc = gen_type_registration(d, treg)
        print(f"wrote collection type registration {tc} -> {treg}")
        gen_convert(d, os.path.join(os.path.dirname(os.path.dirname(out)), "include",
                                    "generated", "meos_convert.hpp"))
        marsh = os.path.join(os.path.dirname(os.path.dirname(out)), "include", "generated",
                             "meos_marshallers.hpp")
        gen_marshallers(marsh)
        print(f"wrote the marshallers of {len(HOST)} C types -> {marsh}")
        # The TemporalParquet description temporalFooter writes, from the catalog's
        # temporalCovering descriptor and temporalTypes, emitted as a sibling file.
        tcov = os.path.join(os.path.dirname(out), "generated_temporal_covering.cpp")
        ncov = gen_temporal_covering(d, tcov)
        gen_temporal_covering_header(os.path.join(os.path.dirname(os.path.dirname(out)),
                                                  "include", "generated", "temporal_covering.hpp"))
        print(f"wrote the TemporalParquet covering of {ncov} temporal types -> {tcov}")
        # The index search of every operator name, from the catalog's per-signature indexSearch,
        # emitted beside the hand-written routing that reads it (src/include/index).
        isearch = os.path.join(os.path.dirname(os.path.dirname(out)), "include", "generated",
                               "index_search_ops.hpp")
        nis = gen_index_search_ops(d, isearch)
        print(f"wrote the index search of {nis} operator names -> {isearch}")
        # The MEOS surface every unit reaches, its headers and declarations from the catalog,
        # which every unit includes first.
        mdecl = os.path.join(os.path.dirname(isearch), "meos_declarations.hpp")
        nh, nd = gen_meos_declarations(d, mdecl)
        print(f"wrote {nd} MEOS declarations over {nh} catalog headers -> {mdecl}")
        # The aggregates of the catalog, emitted as a sibling unit.
        agg = os.path.join(os.path.dirname(out), "generated_aggregates.cpp")
        scalars = {n.lower() for n in re.findall(r'ScalarFunction\("([^"]+)"', GENERATED_TEXT[0])}
        na, nn, agg_left = gen_aggregates(d, agg, scalars)
        print(f"wrote {na} aggregates under {nn} names -> {agg}; left out: {dict(agg_left)}")
        # Regularity invariant (build-failing): MEOS keeps locale/collation, session
        # timezone, PROJ context and RNGs in thread-local storage, so every UDF body
        # must run EnsureMeosThreadInitialized() before any MEOS call. Verify it for
        # every emitted body so a future emit path cannot silently drop the guard.
        generated_text = GENERATED_TEXT[0]
        body_section = "".join(part.split("} // anonymous")[0]
                               for part in generated_text.split("// GENERATED by"))
        unguarded = [b.split("(")[0] for b in body_section.split("\nstatic void Gen_")[1:]
                     if "EnsureMeosThreadInitialized" not in b]
        if unguarded:
            print(f"FATAL: {len(unguarded)} generated UDF body(ies) reach MEOS without the "
                  f"per-thread MEOS-init guard:", file=sys.stderr)
            for u in unguarded[:20]:
                print("   Gen_" + u, file=sys.stderr)
            sys.exit(1)
        print(f"per-thread MEOS-init guard: all {nu + nb + nt + ns + nsp} generated bodies verified")
        # Retire-safety guards (build-failing) — the two retire traps, read off the actual
        # generated output so they cannot be reasoned-away by hand.
        gentext = generated_text
        emitted = Counter(re.findall(r'(?:Scalar|Table)Function\("([^"]+)"', gentext))
        # TRAP 1 (split name): a name emitted BOTH bare and g_-prefixed means a RETIRED group and
        # a NON-retired group share it (bare here, g_ there) -> a query finds only one. The shared
        # bare/operator dialect must be retired as a coherent wave (add the sibling groups).
        split = sorted(n for n in emitted if not n.startswith("g_") and ("g_" + n) in emitted)
        if split:
            print(f"FATAL: retire trap 1 (split name) — {len(split)} name(s) emitted BOTH bare and "
                  f"g_-prefixed: a retired group shares them with a non-retired group. Retire the "
                  f"whole shared-name wave together (add the sibling @ingroup groups to "
                  f"RETIRED_GROUPS):", file=sys.stderr)
            for n in split[:20]:
                print(f"   {n}  (also g_{n})", file=sys.stderr)
            sys.exit(1)
        # TRAP 2 (uncovered): every @sqlfn of a RETIRED group must be emitted (bare) — else
        # retiring it DROPS that function. A genuine, documented generator-shape gap kept by the
        # hand goes in RETIRE_UNCOVERED_OK (with a reason); anything else is a real coverage gap.
        retired_sqlfns = defaultdict(set)
        for f in fns:
            # A backing-only @sqlfn (sqlfnBackingOnly, e.g. the bbox-topological same_bbox/
            # contains_bbox tags) is NEVER a deployed SQL name — the generator emits its bare
            # publicSqlName (same/~=/contains/@>/...) instead. So it cannot be dropped by a retire;
            # exclude it from the coverage check (covered-by-construction, generalizes to any group).
            # A type I/O name (intset_recv, intset_send) is PostgreSQL's type support, which this
            # surface never registers, as #supported drops it; the function's other signatures
            # (intsetFromBinary, asBinary) are what the shapes emit. A step of an aggregate
            # (setUnionTransition) is reached through its aggregate (#is_aggregate_support).
            if (f.get("group") in RETIRED_GROUPS) and f.get("sqlfn") and not f.get("sqlfnBackingOnly") \
                    and not type_support_name(f["sqlfn"]) and not is_aggregate_support(f):
                retired_sqlfns[f["group"]].add(f["sqlfn"])
        uncovered = [(g, nm) for g, nms in retired_sqlfns.items() for nm in sorted(nms)
                     if emitted.get(nm, 0) == 0 and nm not in RETIRE_UNCOVERED_OK]
        if uncovered:
            print(f"FATAL: retire trap 2 (uncovered) — {len(uncovered)} @sqlfn function(s) of a "
                  f"RETIRED group are NOT generated, so retiring drops them. Generate them (close "
                  f"the shape gap), or add to RETIRE_UNCOVERED_OK with a reason if genuinely kept "
                  f"by hand pending a catalog/shape fix:", file=sys.stderr)
            for g, nm in uncovered[:20]:
                print(f"   {g}: {nm}", file=sys.stderr)
            sys.exit(1)
        print(f"retire-safety: {len(RETIRED_GROUPS)} retired group(s) verified "
              f"(no split names, every @sqlfn generated or documented)")
        # Rule 1 over every public group, read off the written sources (src/generated, src)
        check_sql_gaps(d, os.path.dirname(os.path.dirname(os.path.abspath(out))), rebaseline_gaps)
    # sample emitted registrations (the shape; full emit = next increment)
    print("\n=== sample generated registrations (first 6) ===")
    for f in emittable[:6]:
        ins, out = classify(f)
        argts = ", ".join(arg_type(p["canonical"], f["name"])[0] for p in ins)
        rt, kind = ret_type(f, out)
        print(f'  // {f["sqlfn"]}  <- {f["name"]}  ({kind})')
        print(f'  RegisterMeosFunction(loader, ScalarFunction("{f["sqlfn"]}", '
              f'{{{argts}}}, {rt}, Gen_{f["name"]}));')
    return emittable, by_fam

if __name__ == "__main__":
    main()
