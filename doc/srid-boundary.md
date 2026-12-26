# DuckDB ↔ MEOS reference system boundary

How MobilityDuck carries the SRID of a spatial value across the boundary between MEOS, where every value carries its own SRID, and DuckDB, where a coordinate reference system (CRS) belongs to a type and never to a value.

## The two models

MEOS stores the SRID inside each value: a `tgeompoint`, a `geomset`, an `stbox` or a `GSERIALIZED` geometry each carry one, and MEOS raises `Operation on mixed SRID` when the operands of one operation disagree.

DuckDB, from v1.5 on, states a CRS as a modifier of the `GEOMETRY` type, `GEOMETRY('EPSG:25832')`, and a geometry value holds none: its storage is ISO WKB, which has no SRID field, and the CRS of a column, a cast or a function result is the same for every row. The spatial extension, GeoParquet, Iceberg and Arrow follow the same rule, and DuckDB v2.0 keeps it, so no DuckDB version gives a value its own SRID.

A value MEOS answers therefore keeps its SRID only while the type DuckDB gives it states that SRID. MobilityDuck keeps it there: in the type of the column, and from the column in the type of every geometry a function answers.

## The types that state a CRS

Every type whose values carry an SRID takes a CRS as its modifier: the spatial temporal types (`tgeompoint`, `tgeogpoint`, `tgeometry`, `tgeography`, `trgeometry`, `tnpoint`, `tpose`, `tcbuffer`, …), the spatial sets (`geomset`, `geogset`, `npointset`, …), the spatial base values of MEOS (`npoint`, `pose`, `cbuffer`, …) and `stbox`. The list is the catalog's: the types MobilityDB declares `SRID(<type>)` over, the temporal types whose bounding box is one of them, and the spatial sets (`srid_types` in `tools/codegen_duck_udfs.py`). `GEOMETRY` and `GEOGRAPHY` are DuckDB's own types and keep DuckDB's own modifier.

```sql
CREATE TABLE trips (id INTEGER, trip TGEOMPOINT('EPSG:25832'));
SELECT typeof(trip) FROM trips;                -- tgeompoint('EPSG:25832')
```

The modifier is a CRS identifier, `'EPSG:<code>'` or `'OGC:CRS84'`, or an EPSG code alone, `TGEOMPOINT(25832)`. An EPSG code is kept as `EPSG:<code>`, so both spellings name one type. A CRS that names no EPSG code (another authority, a WKT or PROJJSON definition) states no SRID MEOS reads, and the type is refused. A type without a modifier, `TGEOMPOINT`, states no CRS, and its values keep their own SRID as they always do.

## What a function answers

A function answering a `GEOMETRY` (or a list of geometries) from a spatial value of a typed column answers a `GEOMETRY` of the same CRS:

```sql
SELECT typeof(trajectory(trip)) FROM trips;    -- GEOMETRY('EPSG:25832')
SELECT typeof(startValue(trip)) FROM trips;    -- GEOMETRY('EPSG:25832')
```

The CRS is fixed when the query is bound, from the types of the arguments, as DuckDB fixes every result type. Two typed spatial arguments stating different CRSs are refused at bind time, `Operation on mixed SRID`. A function whose arguments state no CRS answers a plain `GEOMETRY`, as before.

Only the spatial types of MobilityDuck pass their CRS to a result. A typed `GEOMETRY` argument does not: a function from geometries to a geometry, among them `setSRID` and `transform`, which answer another SRID than their argument's, answers a plain `GEOMETRY`.

An argument's CRS reaches MEOS the other way too: a typed `GEOMETRY` or a typed spatial argument hands MEOS the SRID its type states, and MEOS raises when it disagrees with another operand of the call.

## When the SRID is checked

The SRID a type states is checked wherever a value is read into that type or out of it:

- a cast into a typed type, from text or from binary (`'SRID=4326;Point(1 1)@2020-01-01'::TGEOMPOINT('EPSG:25832')`), raises when the value's SRID differs from the type's;
- every geometry a function answers under a typed result raises when its SRID differs from the type's, so a value of another SRID in a typed column surfaces as an error, never as a geometry labelled with a CRS it is not in.

DuckDB calls no cast between a type and the same type with a modifier: a plain `tgeompoint` and a `tgeompoint('EPSG:25832')` compare equal (`ExtensionTypeInfo::Equals` treats a type without modifiers as equal to any modifier of the same type). Storing the result of a function, which states no CRS, into a typed column therefore runs no check at that moment; the value is checked when a geometry is read from it. This holds in DuckDB v1.5.6 and v2.0 alike.

## GeoJSON and the CRS

`asGeoJSON`, MEOS's writer under MobilityDB's name, writes the CRS a typed geometry states:

```sql
SELECT asGeoJSON(CAST('POINT(1 2)'::GEOMETRY AS GEOMETRY('EPSG:25832')));
-- {"type":"Point","crs":{"type":"name","properties":{"name":"EPSG:25832"}},"coordinates":[1,2]}
```

DuckDB's `ST_AsGeoJSON` follows RFC 7946, which has no `crs` member, and writes none for any geometry. A client that needs the CRS in the GeoJSON of a trajectory, as an OGC Moving Features document does, writes `asGeoJSON(trajectory(trip))` over a typed column.

## What this boundary does not do

- It gives no value its own SRID in DuckDB: DuckDB has no place for one.
- It answers DuckDB's `GEOMETRY`, never a geometry type of MEOS's own in its place, so that every other extension a user loads reads the result: MobilityDuck adds to the types of the host and replaces none.
- It does not guess a CRS for an untyped value: an untyped column answers untyped geometries.

## Version

The boundary is built on DuckDB v1.5.6, the version MobilityDuck supports: `ExtensionLoader::RegisterType` with a bind function for the modifier, and the bind callback of a scalar function for the result type. DuckDB v2.0 keeps the same model and the same equality of a type with and without modifiers.

## Testing

`test/sql/srid_boundary.test` covers the type with each spelling of its modifier, the refused modifiers, the CRS of the results of `trajectory`, `startValue` and `valueAtTimestamp` over a typed column, the plain results over an untyped one, the bind-time refusal of two CRSs, the casts that raise, the value of another SRID that raises when read, the round trip through a database file, and `asGeoJSON` writing the CRS:

```sh
build/release/test/unittest "test/sql/srid_boundary.test"
```

## See also

- [`doc/geography-boundary.md`](geography-boundary.md): the boundary of the geodetic geography.
- [`doc/raster-boundary.md`](raster-boundary.md): the reference system of a raster, read as `EPSG:<code>`.
- MobilityDB manual, chapter "Portable Queries and the Functions of Each Engine", section MobilityDuck.
