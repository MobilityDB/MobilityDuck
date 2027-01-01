# MobilityDuck generation

MobilityDuck is a projection of the MEOS-API catalog (`meos-idl.json`), derived from MobilityDB,
onto DuckDB: this repository generates its SQL surface from it. This document states the rule every
MobilityDB binding follows, as MobilityDB's
[`doc/contributing/generation/BINDINGS.md`](https://github.com/MobilityDB/MobilityDB/blob/master/doc/contributing/generation/BINDINGS.md)
writes it, and how MobilityDuck meets each part of it.

## The generators

- `tools/codegen_duck_udfs.py` writes the SQL surface, the units of `src/generated/`, the
  declarations `src/include/generated/meos_declarations.hpp`, the class of every type the binding
  registers `src/include/generated/meos_types.hpp`, the DuckDB value of every C type it carries
  `src/include/generated/meos_marshallers.hpp`, the conversions between the time and geometry values
  of DuckDB and MEOS `src/include/generated/meos_convert.hpp`, the TemporalParquet description of a
  temporal base type `src/include/generated/temporal_covering.hpp` and the ledger
  `tools/sql-surface-gaps.txt` (`GEN_PATHS` of `tools/refresh.conf`). After a change that reaches or
  leaves out a public SQL function, the ledger is rewritten with
  `python3 tools/codegen_duck_udfs.py tools/catalog/meos-idl.json src/generated/generated_temporal_udfs.cpp --rebaseline-gaps`
  and committed with the change.
- `tools/refresh-from-master.sh` derives the catalog at `_MEOS_REF` through MEOS-API's
  `refresh-binding.sh` (`tools/refresh.conf`), from the headers a libmeos build installs as the
  refresh workflow does, runs `tools/codegen_duck_udfs.py`, builds the extension and runs its suite.
  `tools/catalog/meos-idl.json` is derived from the commit `vcpkg_ports/meos/portfile.cmake` records
  as `_MEOS_REF`, the commit libmeos is built from, by MEOS-API's `provision-meos` action over the
  headers libmeos installs (`build-libmeos: "true"`). The source-tree headers are not parsed:
  MobilityDB's install folds some of them into others, so a catalog of the source tree names headers
  no unit includes. The catalog is staged, not committed; `.github/workflows/meos-surface-refresh.yml`
  derives it from MobilityDB master daily, regenerates the surface and advances `_MEOS_REF` in one
  pull request.

## The rule, part by part

1. **A binding binds every catalog function of an enabled family.** MobilityDuck is its SQL layer
   alone, so every public catalog function with a SQL name is registered, by a generated unit or by
   hand, or is listed in `tools/sql-surface-gaps.txt` with the reason the generator gives for it. Under
   a name a registration reaches, so is each signature, and each shorter call its trailing defaults
   allow, that no registration answers: `tpcbox(tpcpoint)` beside `tpcbox(text)`. Each generation
   checks the registrations against the catalog: a call missing from the ledger fails it, and so does
   a call the ledger lists that a registration answers. An aggregate is reached under its
   own name, its transition, combine, final, serialize and deserialize functions being its plumbing.
   The libmeos the port builds enables every family (`-DALL=ON`).
2. **A binding has two layers.** MobilityDuck has no low-level layer of its own: its SQL surface is
   the user-facing layer and leaves out the functions the catalog does not state as public (`api`).
3. **A function is declared from its catalog signature.** The generator writes
   `src/include/generated/meos_declarations.hpp`: with C linkage, every header the catalog states, by
   its `include` path under the install include directory, then every non-vendored function declared
   from its catalog signature, and the string helpers and MEOS time types the calls read. Every unit
   includes it before any DuckDB header, so each MEOS header is parsed before a DuckDB name such as
   `duckdb::Interval` comes into scope. No list of headers decides what a unit calls, and the generator reads no header:
   `scripts/meos-include-audit.py`, a step of the source audits, refuses a MEOS header a unit names.
4. **A binding generates from the catalog of the MEOS it builds against.** The catalog and libmeos
   come from the same commit, `_MEOS_REF`, and the refresh workflow moves both together.
5. **A binding's object layer is generated from the catalog's object model.** MobilityDuck has no
   object layer: a SQL engine's surface is its functions, types and casts, all generated from the
   catalog.

6. **A call owns its arguments.** The error handler raises an error of MEOS as a DuckDB exception,
   which leaves the call at once. A value the call reads is held by a `CopyOwned` (a copy of stored
   bytes) or a `MeosOwned` (a value MEOS returns), released at the end of its scope whether the
   call answers or raises, so an emitter writes no release of an argument; releasing an owned
   value by hand does not compile. `mobilityduck/meos_owned.hpp` states the owners and names
   nothing of DuckDB, for any binding written in C++ to use.

## What is written by hand

The engine integration the catalog cannot state: the R-tree and SP-tree index modules, the raster
boundary and data cube, the Parquet footer, the collation binding, and the registrations of
MobilityDuck's own functions (`temporalFooter`, `pointCloudSchemaRegister`). Item D9.16 of MobilityDB's implementation plan states each part.
`mobilityduckVersion` and `mobilityduckFullVersion` are generated (`binding_version` in
`tools/codegen_duck_udfs.py`): their names come from the binding's name, as every binding of MEOS
answers its own version beside `meosVersion` and `meosFullVersion`.
