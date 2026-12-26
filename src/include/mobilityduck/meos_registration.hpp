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

#pragma once

#include <algorithm>
#include <string>
#include <utility>

#include "duckdb_version_compat.hpp"
#include "duckdb/common/error_data.hpp"
#include "duckdb/common/operator/cast_operators.hpp"
#include "duckdb/common/vector_operations/unary_executor.hpp"
#include "duckdb/function/cast/default_casts.hpp"
#include "duckdb/function/scalar_function.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/scalar_function_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/schema_catalog_entry.hpp"
#include "duckdb/common/vector_operations/vector_operations.hpp"
#include "duckdb/execution/expression_executor.hpp"
#include "duckdb/execution/expression_executor_state.hpp"
#include "duckdb/planner/expression/bound_constant_expression.hpp"

#include "mobilityduck/meos_thread.hpp"
#include "generated/meos_types.hpp"

namespace duckdb {

/**
 * DuckDB keeps the coordinate reference system of a GEOMETRY on its type, and binds an argument
 * typed GEOMETRY('EPSG:n') to a parameter declared GEOMETRY through a cast that leaves the CRS
 * behind (GeoCastSwitch, src/function/cast/geo_casts.cpp). Binding each GEOMETRY parameter to the
 * type of its argument, as DuckDB's own ST_CRS binds its parameter, keeps the CRS on the vector the
 * function reads, where GeometryCrsSrid (generated/meos_convert.hpp) reads it.
 */
//! A GEOMETRY, or a list of them, whose CRS a parameter of the type keeps
inline bool IsGeometryOrGeometryList(const LogicalType &t) {
	return t.id() == LogicalTypeId::GEOMETRY ||
	       (t.id() == LogicalTypeId::LIST && ListType::GetChildType(t).id() == LogicalTypeId::GEOMETRY);
}

/**
 * A spatial value of MobilityDuck keeps the coordinate reference system its column's type states
 * (TGEOMPOINT('EPSG:25832'), SpatialTypeCrs in generated/meos_types.hpp), and a function answering
 * a GEOMETRY from it answers a GEOMETRY of that CRS, fixed at bind as DuckDB fixes every result
 * type. Two such arguments stating different CRSs are refused here, as MEOS refuses operands of
 * mixed SRID. A typed GEOMETRY argument passes no CRS to the result: a function from geometries to
 * a geometry (setSRID, transform) may answer another SRID than its argument's.
 */
inline bool IsSpatialTypeWithCrs(const LogicalType &t) {
	return !SpatialTypeCrs(t).empty();
}

inline unique_ptr<FunctionData> BindGeometryArgumentTypes(ClientContext &, ScalarFunction &bound_function,
                                                          vector<unique_ptr<Expression>> &arguments) {
	string crs;
	for (idx_t k = 0; k < arguments.size() && k < bound_function.arguments.size(); k++) {
		const LogicalType &declared = bound_function.arguments[k];
		const LogicalType &given = arguments[k]->return_type;
		if (IsGeometryOrGeometryList(declared) && IsGeometryOrGeometryList(given) &&
		    declared.id() == given.id()) {
			bound_function.arguments[k] = given;
		} else if (IsSpatialTypeWithCrs(given) && declared.id() == given.id() &&
		           declared.GetAlias() == given.GetAlias()) {
			bound_function.arguments[k] = given;
			const string given_crs = SpatialTypeCrs(given);
			if (!crs.empty() && crs != given_crs) {
				throw BinderException("Operation on mixed SRID: %s and %s in a call of %s", crs, given_crs,
				                      bound_function.name);
			}
			crs = given_crs;
		}
	}
	if (!crs.empty()) {
		const LogicalType &ret = bound_function.return_type;
		if (ret.id() == LogicalTypeId::GEOMETRY) {
			bound_function.return_type = LogicalType::GEOMETRY(crs);
		} else if (ret.id() == LogicalTypeId::LIST && ListType::GetChildType(ret).id() == LogicalTypeId::GEOMETRY) {
			bound_function.return_type = LogicalType::LIST(LogicalType::GEOMETRY(crs));
		}
	}
	return nullptr;
}

/**
 * A scalar MobilityDuck registers runs on whichever DuckDB worker thread runs the
 * query, and calls MEOS there after the per-thread MEOS initialization
 * (meos_thread.hpp): MEOS parses and prints timestamps, and turns them into
 * dates, in the zone of the session that runs the query. A scalar taking a
 * GEOMETRY and binding none of its own binds each GEOMETRY parameter to the type
 * of its argument, so the CRS reaches the function. A function set is the same
 * scalars under one name. Aggregates register unchanged: they hand values to the
 * query in binary, so no zone enters their results. A table function follows the
 * session's zone in its own init, which DuckDB may run on any worker thread: the
 * tiles read their default time origin and divide time by a duration there.
 */
inline scalar_function_t FollowingSessionTimezone(scalar_function_t orig) {
	return [orig = std::move(orig)](DataChunk &args, ExpressionState &state, Vector &result) {
		EnsureMeosThreadInitialized(state.GetContext());
		orig(args, state, result);
	};
}

inline ScalarFunction FollowingSessionTimezone(ScalarFunction sf) {
	if (!sf.HasBindCallback() &&
	    (IsGeometryOrGeometryList(sf.return_type) ||
	     std::any_of(sf.arguments.begin(), sf.arguments.end(), IsGeometryOrGeometryList))) {
		sf.SetBindCallback(BindGeometryArgumentTypes);
	}
	sf.function = FollowingSessionTimezone(std::move(sf.function));
	return sf;
}

inline void RegisterMeosFunction(ExtensionLoader &loader, ScalarFunction sf) {
	loader.RegisterFunction(FollowingSessionTimezone(std::move(sf)));
}

inline void RegisterMeosFunction(ExtensionLoader &loader, ScalarFunctionSet set) {
	for (auto &function : set.functions) {
		function = FollowingSessionTimezone(std::move(function));
	}
	loader.RegisterFunction(std::move(set));
}

template <class FUNCTION>
inline void RegisterMeosFunction(ExtensionLoader &loader, FUNCTION &&function) {
	loader.RegisterFunction(std::forward<FUNCTION>(function));
}

/**
 * Cast functions are a separate registration path from scalar functions and
 * have no shared execution wrapper, yet they call MEOS just the same (e.g. the
 * VARCHAR -> tgeompoint parse). The original function pointer is stashed in
 * the bound cast data and reached through a trampoline that runs the
 * per-thread MEOS init before delegating. MobilityDuck cast functions do not
 * use cast_data themselves, so forwarding it untouched is safe.
 *
 * A cast sees no ClientContext when it runs. Its local state is made on the
 * thread that runs it, from the context of the query, so it carries the
 * session's zone there.
 */
struct MeosCastData : BoundCastData {
	explicit MeosCastData(cast_function_t orig_p) : orig(orig_p) {
	}
	cast_function_t orig;
	unique_ptr<BoundCastData> Copy() const override {
		return make_uniq<MeosCastData>(orig);
	}
};

struct MeosCastLocalState : FunctionLocalState {
	explicit MeosCastLocalState(std::string zone_p) : zone(std::move(zone_p)) {
	}
	std::string zone;
};

inline unique_ptr<FunctionLocalState> MeosCastInitLocal(CastLocalStateParameters &parameters) {
	return make_uniq<MeosCastLocalState>(parameters.context ? SessionTimezone(*parameters.context)
	                                                        : std::string());
}

inline bool MeosCastTrampoline(Vector &source, Vector &result, idx_t count, CastParameters &parameters) {
	if (parameters.local_state) {
		FollowSessionTimezone(parameters.local_state->Cast<MeosCastLocalState>().zone);
	} else {
		EnsureMeosThreadInitialized();
	}
	auto &data = parameters.cast_data->Cast<MeosCastData>();
	return data.orig(source, result, count, parameters);
}

inline void RegisterMeosCastFunction(ExtensionLoader &loader, const LogicalType &source, const LogicalType &target,
                                     cast_function_t function, int64_t implicit_cast_cost = -1) {
	loader.RegisterCastFunction(
	    source, target, BoundCastInfo(MeosCastTrampoline, make_uniq<MeosCastData>(function), MeosCastInitLocal),
	    implicit_cast_cost);
}

/**
 * A cast MobilityDB declares with CREATE CAST runs the SQL function it names, which the
 * generated surface registers as a scalar function under the same name over the source type,
 * so the cast keeps that scalar function, as #MeosCastData keeps a cast function, and runs it
 * over the source column, with the context of the query from which it reads the time zone.
 */
struct MeosCatalogCastData : BoundCastData {
	explicit MeosCatalogCastData(scalar_function_t function_p, scalar_function_t srid_p = nullptr)
	    : function(std::move(function_p)), srid(std::move(srid_p)) {
	}
	scalar_function_t function;
	//! SRID(<target>), when the target's values carry an SRID its type may state (SpatialTypeCrs)
	scalar_function_t srid;
	unique_ptr<BoundCastData> Copy() const override {
		return make_uniq<MeosCatalogCastData>(function, srid);
	}
};

/**
 * A cast into a type stating a coordinate reference system, TGEOMPOINT('EPSG:25832'), answers
 * values of its SRID alone: the SRID of each value the cast answers, read by SRID(<target>), is
 * tested against the type's, and a value of another SRID raises, as MEOS raises on operands of
 * mixed SRID.
 */
inline void CheckCastSrid(const MeosCatalogCastData &data, Vector &result, idx_t count, ExpressionState &state) {
	if (!data.srid) {
		return;
	}
	const string crs_id = SpatialTypeCrs(result.GetType());
	if (crs_id.empty()) {
		return;
	}
	const int32_t crs = CrsIdentifierSrid(crs_id, result.GetType().GetAlias());
	DataChunk args;
	args.InitializeEmpty({result.GetType()});
	args.data[0].Reference(result);
	args.SetCardinality(count);
	Vector srids(LogicalType::INTEGER, count);
	data.srid(args, state, srids);
	UnifiedVectorFormat fmt;
	srids.ToUnifiedFormat(count, fmt);
	const auto *values = UnifiedVectorFormat::GetData<int32_t>(fmt);
	for (idx_t i = 0; i < count; i++) {
		const idx_t k = fmt.sel->get_index(i);
		if (fmt.validity.RowIsValid(k) && values[k] != crs) {
			throw InvalidInputException("Operation on mixed SRID: a value of SRID %d where its type states %s",
			                            values[k], result.GetType().ToString());
		}
	}
}

/* The local state of a catalog cast: an expression executor over the context of the query,
 * through which the scalar function it runs reads the session's time zone, as
 * #FollowingSessionTimezone reads it for a call */
struct MeosCatalogCastLocalState : FunctionLocalState {
	explicit MeosCatalogCastLocalState(ClientContext &context) : executor(context) {
	}
	ExpressionExecutor executor;
};

inline unique_ptr<FunctionLocalState> MeosCatalogCastInitLocal(CastLocalStateParameters &parameters) {
	if (!parameters.context) {
		return nullptr;
	}
	return make_uniq<MeosCatalogCastLocalState>(*parameters.context);
}

inline bool MeosCatalogCast(Vector &source, Vector &result, idx_t count, CastParameters &parameters) {
	if (!parameters.local_state) {
		throw InternalException("A cast MobilityDB declares runs with the context of its query");
	}
	auto &data = parameters.cast_data->Cast<MeosCatalogCastData>();
	/* The scalar function reads the context of its state, its arguments being the column */
	BoundConstantExpression expr(Value(result.GetType()));
	ExpressionExecutorState root;
	root.executor = &parameters.local_state->Cast<MeosCatalogCastLocalState>().executor;
	ExpressionState state(expr, root);
	DataChunk args;
	args.InitializeEmpty({source.GetType()});
	if (!parameters.error_message) {
		args.data[0].Reference(source);
		args.SetCardinality(count);
		data.function(args, state, result);
		CheckCastSrid(data, result, count, state);
		return true;
	}
	/* A TRY cast, and the optimizer folding a constant (`CAST(cell AS BIGINT) < 0`), pass an
	 * error slot: a row MEOS refuses, an integer encoding no cell, is then a failed row carrying
	 * MEOS's own message, as DuckDB's own casts report one (HandleCastError::AssignError), so
	 * the rows run one at a time; anywhere else the MEOS error stands */
	result.SetVectorType(VectorType::FLAT_VECTOR);
	bool all_converted = true;
	for (idx_t i = 0; i < count; i++) {
		SelectionVector sel(1);
		sel.set_index(0, i);
		DataChunk row;
		row.InitializeEmpty({source.GetType()});
		row.data[0].Slice(source, sel, 1);
		row.SetCardinality(1);
		try {
			Vector one(result.GetType(), 1);
			data.function(row, state, one);
			CheckCastSrid(data, one, 1, state);
			VectorOperations::Copy(one, result, 1, 0, i);
		} catch (std::exception &ex) {
			HandleCastError::AssignError(ErrorData(ex).RawMessage(), parameters);
			FlatVector::SetNull(result, i, true);
			all_converted = false;
		}
	}
	return all_converted;
}

/**
 * Register the cast from source to target that runs the given scalar function over the source
 * column, as #MeosCatalogCast runs it
 */
inline void RegisterScalarCast(ExtensionLoader &loader, const LogicalType &source, const LogicalType &target,
                               scalar_function_t function, scalar_function_t srid = nullptr) {
	loader.RegisterCastFunction(source, target,
	                            BoundCastInfo(MeosCatalogCast,
	                                          make_uniq<MeosCatalogCastData>(std::move(function), std::move(srid)),
	                                          MeosCatalogCastInitLocal),
	                            -1);
}

/**
 * The scalar overload of the given name registered over the type `arg` and answering `ret`, or
 * none: the function a catalog cast runs, and SRID(<type>) for a type whose values carry an SRID
 */
inline scalar_function_t FindScalarCallback(ExtensionLoader &loader, const string &name, const LogicalType &arg,
                                            const LogicalType &ret) {
	auto &db = loader.GetDatabaseInstance();
	auto transaction = CatalogTransaction::GetSystemTransaction(db);
	auto &schema = Catalog::GetSystemCatalog(db).GetSchema(transaction, DEFAULT_SCHEMA);
	auto entry = schema.GetEntry(transaction, CatalogType::SCALAR_FUNCTION_ENTRY, name);
	if (!entry) {
		return nullptr;
	}
	auto &set = entry->Cast<ScalarFunctionCatalogEntry>().functions;
	for (idx_t i = 0; i < set.Size(); i++) {
		auto function = set.GetFunctionByOffset(i);
		if (function.arguments.size() == 1 && function.arguments[0] == arg && function.return_type == ret &&
		    function.HasFunctionCallback()) {
			return function.GetFunctionCallback();
		}
	}
	return nullptr;
}

/**
 * Register the cast from source to target that MobilityDB declares through the SQL function
 * of the given name: the scalar overload of that name registered over the source type and
 * answering the target type. A cast whose function the surface does not register is not
 * registered either; answers whether it was.
 */
inline bool RegisterCatalogCast(ExtensionLoader &loader, const LogicalType &source, const LogicalType &target,
                                const string &name) {
	auto function = FindScalarCallback(loader, name, source, target);
	if (!function) {
		return false;
	}
	RegisterScalarCast(loader, source, target, std::move(function),
	                   FindScalarCallback(loader, "SRID", target, LogicalType::INTEGER));
	return true;
}

} // namespace duckdb
