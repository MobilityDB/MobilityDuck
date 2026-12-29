# DuckDB ↔ MEOS geography boundary

A geography is a geometry whose coordinates are a longitude and a latitude, measured on the spheroid of the Earth. MEOS holds geographies and computes every operation on them. This document states what stands for a geography in the SQL of DuckDB, and what changes with the version of DuckDB that has the type.

## The types belong to DuckDB

MobilityDuck registers no `GEOMETRY` and no `GEOGRAPHY`. A geometry or geography is a MEOS value inside a function, and a value of the engine's own type in a column, an argument and a result, as a time is a `TIMESTAMPTZ`. This is the rule of every binding whose engine has the type: section 5.11 of [`doc/specs/meos-bindings-algebra.md`](https://github.com/MobilityDB/MobilityDB/blob/master/doc/specs/meos-bindings-algebra.md) in MobilityDB.

| Type | DuckDB 1.5.6 | Main branch of DuckDB |
|---|---|---|
| `GEOMETRY` | a type of the engine | a type of the engine |
| `GEOGRAPHY` | none | a type of the engine |

A type of the binding with the same name would be a second geography beside the one of DuckDB, and the columns written with it would not be readable as the engine's.

## A geometry beside a geodetic value

DuckDB 1.5.6 has no geography, so a `GEOMETRY` stands for it wherever another operand states that the values are geodetic: a `tgeogpoint` or a `tgeography`. The function converts it with `geom_to_geog` of MEOS before the operation, and the answer is in meters.

```sql
SELECT eDwithin(tgeogpoint '[Point(4.36 50.85)@2026-01-01, Point(4.40 50.85)@2026-01-02]',
  geometry 'Point(4.35 50.85)', 5000);
-- true
SELECT length(tgeogpoint '[Point(0 0)@2026-01-01, Point(1 0)@2026-01-02]');
-- 111319.49079327357
```

A function answering a geography, such as `startValue` or `trajectory` of a `tgeogpoint`, answers a `GEOMETRY` with the same coordinates.

```sql
SELECT typeof(startValue(tgeogpoint 'Point(4 50)@2026-01-01'));
-- GEOMETRY
```

## The functions that wait for the type

A function whose arguments are geographies alone has nothing that states they are geodetic. `area(geography)` and `area(geometry)` have the same name, and over a `GEOMETRY` the answer is the one on the plane:

```sql
SELECT area(geometry 'POLYGON((0 0,1 0,1 1,0 0))');
-- 0.5
```

These functions are absent, and [`tools/sql-surface-gaps.txt`](../tools/sql-surface-gaps.txt) lists each with the reason `no DuckDB type: geography`. They are never registered over a `GEOMETRY` under another name.

## When DuckDB has the type

When MobilityDuck is built for a version of DuckDB that has `GEOGRAPHY`, the generator maps the `geography` of the catalog to it, as it maps `geometry` to `GEOMETRY`. The functions listed as gaps are then registered, and the functions over a geodetic value take and answer a `GEOGRAPHY`. The bytes of a geography do not state that it is geodetic, so the function reads them with `geog_from_ewkb` of MEOS, which its type selects.

The community extension `geography` registers a type also named `GEOGRAPHY`, computed by S2 on the sphere. It is a library beside the engine: its type is no argument of a function of MobilityDuck, and a value passes between the two through WKB.

## Parquet

A column of `GEOMETRY` is a GeoParquet geometry column, with the planar edges of its type. A temporal column beside it states in the `temporal` metadata of TemporalParquet whether it is geodetic, so a `tgeogpoint` read back is a `tgeogpoint`.
