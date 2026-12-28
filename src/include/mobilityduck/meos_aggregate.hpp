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

#include <cstdlib>
#include <memory>
#include <new>
#include <utility>
#include <vector>

#include "duckdb/common/types/vector.hpp"
#include "duckdb/function/aggregate_function.hpp"

#include "mobilityduck/meos_thread.hpp"

namespace duckdb {

/**
 * An aggregate of the MEOS catalog over its MEOS state, as tools/codegen_duck_udfs.py
 * registers each entry of the catalog's `aggregates` section. The catalog states, per
 * CREATE AGGREGATE of MobilityDB, the public MEOS function of each role: the transition
 * folds the arguments of one row into the state, the combine joins two partial states, the
 * final answers the result. Nothing else is stated per aggregate, so this one template runs
 * every one of them from an operations struct the generator writes per catalog entry:
 *
 *   Row                    the decoded arguments of one row
 *   ARITY                  the number of SQL arguments
 *   GATHERS                true when the aggregate states no combine
 *   HAS_FINAL, KEEPS       whether it states a final, and whether that final keeps its state,
 *                          the catalog stating it neither frees nor replaces it
 *   Read(fmt, i, row)      decode row i into row; false when its first argument is NULL
 *   Transition(state, row) the state with the row folded in
 *   Free(row)              release what Read decoded
 *   Combine(a, b)          the two partial states joined
 *   Copy(state)            a copy of a partial state
 *   Final(state)           the result over the state
 *   Write(result, i, r)    the result r encoded at row i of the result vector, r released
 *   Drop(r)                release a result Final answers, a value MEOS returns
 *
 * A combine answers in the place of its first state, returning it or freeing it for a larger
 * one (set_union_combinefn), except that a skip-list combine answers its second state when the
 * first is empty (temporal_tagg_combinefn): the state it does not answer is released. A final
 * the catalog states frees or replaces its state consumes it (set_union_finalfn,
 * temporal_tagg_finalfn), so a state is released by releasing what its final answers; any
 * other final keeps it (temporal_append_finalfn answers a compact copy), and that state is
 * released after its final.
 *
 * DuckDB joins a partial state into several others where it answers a window, whose frames
 * share the states of a tree, and says so by PRESERVE_INPUT: the source then stays as it is, and
 * a copy of it is joined.
 *
 * An aggregate stating no combine is the constructor of a temporal value fed one row at a
 * time: appendInstantAgg builds a sequence from instants and appendSequenceAgg a sequence set
 * from sequences, each transition accepting a value only after those already folded in time.
 * DuckDB joins partial states and no combine joins two of these, so such an aggregate gathers
 * its rows, a partial state joining another by taking its rows, and folds them when it finishes
 * in the order they reached it, as MobilityDB folds them: the caller states the order,
 * appendInstantAgg(v ORDER BY startTimestamp(v)), which DuckDB applies before the rows reach the
 * aggregate, and MEOS refuses a value earlier than those already folded in.
 */
template <class OPS>
struct MeosAggregate {
	using Row = typename OPS::Row;

	struct FreeRow {
		void operator()(Row *row) const {
			OPS::Free(*row);
			delete row;
		}
	};

	// The gathered rows, which a partial state and those it is joined into share
	using Rows = std::vector<std::shared_ptr<Row>>;

	struct State {
		void *state;
		Rows *rows;
	};

	static idx_t StateSize(const AggregateFunction &) {
		return sizeof(State);
	}

	static void Initialize(const AggregateFunction &, data_ptr_t data) {
		new (data) State {nullptr, nullptr};
	}

	// The state with the row folded in; the row is released either way
	static void Fold(State &s, Row &row) {
		try {
			s.state = OPS::Transition(s.state, row);
		} catch (...) {
			OPS::Free(row);
			throw;
		}
		OPS::Free(row);
	}

	static void Release(void *state) {
		if (!state) {
			return;
		}
		if (!OPS::HAS_FINAL || OPS::KEEPS) {
			meos_free(state);
		} else {
			OPS::Drop(OPS::Final(state));
		}
	}

	static void ReleaseRows(State &s) {
		delete s.rows;
		s.rows = nullptr;
	}

	// The gathered rows folded into the state, in the order they were gathered
	static void FoldGathered(State &s) {
		if (!s.rows) {
			return;
		}
		std::unique_ptr<Rows> rows(s.rows);
		s.rows = nullptr;
		for (auto &row : *rows) {
			s.state = OPS::Transition(s.state, *row);
		}
	}

	static void Update(Vector inputs[], AggregateInputData &, idx_t input_count, Vector &states, idx_t count) {
		EnsureMeosThreadInitialized();
		UnifiedVectorFormat fmt[OPS::ARITY];
		for (idx_t k = 0; k < input_count; k++) {
			inputs[k].ToUnifiedFormat(count, fmt[k]);
		}
		UnifiedVectorFormat sfmt;
		states.ToUnifiedFormat(count, sfmt);
		auto sdata = UnifiedVectorFormat::GetData<State *>(sfmt);
		for (idx_t i = 0; i < count; i++) {
			auto &s = *sdata[sfmt.sel->get_index(i)];
			Row row;
			if (!OPS::Read(fmt, i, row)) {
				continue;
			}
			if (OPS::GATHERS) {
				if (!s.rows) {
					s.rows = new Rows();
				}
				s.rows->push_back(std::shared_ptr<Row>(new Row(std::move(row)), FreeRow()));
			} else {
				Fold(s, row);
			}
		}
	}

	static void Combine(Vector &source, Vector &target, AggregateInputData &input, idx_t count) {
		EnsureMeosThreadInitialized();
		const bool keep = input.combine_type == AggregateCombineType::PRESERVE_INPUT;
		auto src = FlatVector::GetData<State *>(source);
		auto dst = FlatVector::GetData<State *>(target);
		for (idx_t i = 0; i < count; i++) {
			auto &b = *src[i];
			auto &a = *dst[i];
			if (OPS::GATHERS) {
				if (!b.rows) {
					continue;
				}
				if (!a.rows) {
					a.rows = keep ? new Rows(*b.rows) : b.rows;
				} else {
					a.rows->insert(a.rows->end(), b.rows->begin(), b.rows->end());
					if (!keep) {
						delete b.rows;
					}
				}
				if (!keep) {
					b.rows = nullptr;
				}
				continue;
			}
			void *x = a.state;
			void *y = b.state;
			if (keep) {
				y = y ? OPS::Copy(y) : nullptr;
			} else {
				b.state = nullptr;
			}
			if (!x) {
				a.state = y;
				continue;
			}
			if (!y) {
				continue;
			}
			a.state = nullptr;
			void *r = OPS::Combine(x, y);
			Release(r == y ? x : y);
			a.state = r;
		}
	}

	// The result over a state, written at row ridx of a result vector of the given type
	static void Finish(State &s, Vector &result, idx_t ridx, bool constant) {
		if (OPS::GATHERS) {
			FoldGathered(s);
		}
		void *state = s.state;
		s.state = nullptr;
		void *r = !state ? nullptr : OPS::HAS_FINAL ? OPS::Final(state) : state;
		if (state && OPS::KEEPS && r != state) {
			meos_free(state);
		}
		if (!r) {
			if (constant) {
				ConstantVector::SetNull(result, true);
			} else {
				FlatVector::SetNull(result, ridx, true);
			}
			return;
		}
		OPS::Write(result, ridx, r);
	}

	static void Finalize(Vector &states, AggregateInputData &, Vector &result, idx_t count, idx_t offset) {
		EnsureMeosThreadInitialized();
		if (states.GetVectorType() == VectorType::CONSTANT_VECTOR) {
			result.SetVectorType(VectorType::CONSTANT_VECTOR);
			Finish(**ConstantVector::GetData<State *>(states), result, 0, true);
			return;
		}
		result.SetVectorType(VectorType::FLAT_VECTOR);
		auto sdata = FlatVector::GetData<State *>(states);
		for (idx_t i = 0; i < count; i++) {
			Finish(*sdata[i], result, i + offset, false);
		}
	}

	// May not throw: a state left by an error or never finalized is released
	static void Destroy(Vector &states, AggregateInputData &, idx_t count) {
		auto sdata = FlatVector::GetData<State *>(states);
		for (idx_t i = 0; i < count; i++) {
			auto &s = *sdata[i];
			try {
				Release(s.state);
			} catch (...) {
			}
			s.state = nullptr;
			ReleaseRows(s);
		}
	}

	static AggregateFunction Function(const vector<LogicalType> &arguments, const LogicalType &ret) {
		AggregateFunction fn(arguments, ret, StateSize, Initialize, Update, Combine, Finalize,
		                     FunctionNullHandling::SPECIAL_HANDLING, nullptr, nullptr, Destroy);
		// DuckDB drops the ORDER BY written in a call of an aggregate declared not to depend on the
		// order of its rows. The catalog states no such property, and rasterUnion, which keeps the
		// pixel of the last raster, does depend on it, so every aggregate is declared dependent.
		fn.order_dependent = AggregateOrderDependent::ORDER_DEPENDENT;
		return fn;
	}
};

} // namespace duckdb
