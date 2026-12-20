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

#include "duckdb/catalog/catalog_entry/duck_table_entry.hpp"
#include "duckdb/catalog/dependency_list.hpp"
#include "duckdb/common/mutex.hpp"
#include "duckdb/function/function_set.hpp"
#include "duckdb/optimizer/matcher/expression_matcher.hpp"
#include "duckdb/planner/expression_iterator.hpp"
#include "duckdb/planner/operator/logical_get.hpp"
#include "duckdb/storage/table/scan_state.hpp"
#include "duckdb/transaction/duck_transaction.hpp"
#include "duckdb/transaction/local_storage.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/catalog/catalog_entry/duck_index_entry.hpp"
#include "duckdb/storage/data_table.hpp"

#include <limits>
#include <queue>
#include <utility>

#include "index/sptree_module.hpp"
#include "generated/meos_marshallers.hpp"
#include "index/sptree_index_scan.hpp"
#include "mobilityduck/meos_registration.hpp"

namespace duckdb {

BindInfo TSPTreeIndexScanBindInfo(const optional_ptr<FunctionData> bind_data_p) {
	auto &bind_data = bind_data_p->Cast<TSPTreeIndexScanBindData>();
	return BindInfo(bind_data.table);
}

//-------------------------------------------------------------------------
// Global State
//-------------------------------------------------------------------------
struct SPTreeIndexScanGlobalState : public GlobalTableFunctionState {
	DataChunk all_columns;
	vector<idx_t> projection_ids;
	ColumnFetchState fetch_state;
	TableScanState local_storage_state;
	vector<StorageIndex> column_ids;

	unique_ptr<IndexScanState> index_state;
	Vector row_ids = Vector(LogicalType::ROW_TYPE);

	//! A nearest-neighbour scan ranks its candidates before it can emit any of them, so the rows
	//! are gathered once and then handed out in chunks.
	vector<row_t> nearest;
	idx_t nearest_position = 0;
	bool nearest_gathered = false;
};

//! The distance the query orders by, measured against the value a row holds rather than the box
//! the index stored for it. The index knows which of the two it built, and every `|=|` overload
//! over a box funnels into one of them — the temporal value carries its own type.
static double ExactDistance(MeosType bbox_type, const string_t &value, const void *query_box) {
	Temporal *temp = BlobToTemporal(value);
	if (!temp) {
		return std::numeric_limits<double>::max();
	}
	// A temporal number answers its nearest approach in its OWN base type, and nad_tnumber_tbox
	// hands back a Datum carrying it. Assigning that Datum to a double converts its bit pattern,
	// so the typed MEOS entry for the temporal's type is what reads it -- each one unwraps the
	// same Datum with the DatumGet for its type. nad_tgeo_stbox already answers a double.
	double distance;
	if (bbox_type == T_TBOX) {
		const auto *box = static_cast<const TBox *>(query_box);
		switch (static_cast<MeosType>(temp->temptype)) {
		case T_TINT:
			distance = static_cast<double>(nad_tint_tbox(temp, box));
			break;
		case T_TBIGINT:
			distance = static_cast<double>(nad_tbigint_tbox(temp, box));
			break;
		case T_TFLOAT:
			distance = nad_tfloat_tbox(temp, box);
			break;
		default:
			distance = std::numeric_limits<double>::max();
			break;
		}
	} else {
		distance = nad_tgeo_stbox(temp, static_cast<const STBox *>(query_box), true);
	}
	free(temp);
	return distance;
}

//! The k nearest rows, in order. The cursor yields candidates by a bound on the distance, so a
//! candidate is ranked by recomputing the distance to the value the row holds, and reading stops
//! once the bound passes the k-th distance held — every unread candidate is at least that far.
static void GatherNearest(ClientContext &context, const TSPTreeIndexScanBindData &bind_data,
                          SPTreeIndexScanGlobalState &state) {
	auto &sptree_index = bind_data.index.Cast<TSPTreeIndex>();
	auto &transaction = DuckTransaction::Get(context, bind_data.table.catalog);
	const idx_t k = bind_data.limit;

	// The recheck reads the INDEXED column, which the query need not select, so it fetches on its
	// own column list rather than through the plan's projection.
	const auto indexed_column = sptree_index.GetColumnIds()[0];
	vector<StorageIndex> fetch_columns;
	fetch_columns.emplace_back(
	    bind_data.table.GetColumn(LogicalIndex(indexed_column)).StorageOid());
	DataChunk value_chunk;
	value_chunk.Initialize(Allocator::Get(context),
	                       {bind_data.table.GetColumn(LogicalIndex(indexed_column)).Type()});
	Vector candidate_ids(LogicalType::ROW_TYPE);
	ColumnFetchState fetch_state;

	// Ordered worst-first, so the k-th distance held is always at the front.
	std::priority_queue<std::pair<double, row_t>> best;
	row_t row_id = 0;
	double bound = 0;
	while (k > 0 && sptree_index.NNScanNext(*state.index_state, row_id, bound)) {
		if (best.size() >= k && bound >= best.top().first) {
			break;
		}
		FlatVector::GetData<row_t>(candidate_ids)[0] = row_id;
		value_chunk.Reset();
		bind_data.table.GetStorage().Fetch(transaction, value_chunk, fetch_columns, candidate_ids, 1,
		                                   fetch_state);
		if (value_chunk.size() == 0 || FlatVector::IsNull(value_chunk.data[0], 0)) {
			continue;
		}
		const auto value = FlatVector::GetData<string_t>(value_chunk.data[0])[0];
		best.emplace(ExactDistance(sptree_index.GetBboxType(), value, bind_data.query_box.get()),
		             row_id);
		if (best.size() > k) {
			best.pop();
		}
	}

	state.nearest.resize(best.size());
	for (idx_t i = best.size(); i > 0; i--) {
		state.nearest[i - 1] = best.top().second;
		best.pop();
	}
	state.nearest_gathered = true;
}

static unique_ptr<GlobalTableFunctionState> SPTreeIndexScanInitGlobal(ClientContext &context,
                                                                    TableFunctionInitInput &input) {												
	auto &bind_data = input.bind_data->Cast<TSPTreeIndexScanBindData>();

	auto result = make_uniq<SPTreeIndexScanGlobalState>();

	
	auto &local_storage = LocalStorage::Get(context, bind_data.table.catalog);
	result->column_ids.reserve(input.column_ids.size());

	for (auto &id : input.column_ids) {
		storage_t col_id = id;
		if (id != DConstants::INVALID_INDEX) {
			col_id = bind_data.table.GetColumn(LogicalIndex(id)).StorageOid();
		}
		result->column_ids.emplace_back(col_id);
	}

	// The scan declares projection pushdown, so when the plan reads a column it
	// does not return — the indexed column under `WHERE g && ...` while the query
	// selects another — the fetch covers every scanned column and the output holds
	// only the projected ones. Fetch into a chunk of the scanned types and let the
	// output reference the projected subset, as the built-in table scan does; the
	// execute path below already follows that shape once projection_ids is set.
	if (input.CanRemoveFilterColumns()) {
		result->projection_ids = input.projection_ids;
		const auto &columns = bind_data.table.GetColumns();
		vector<LogicalType> scanned_types;
		for (const auto &col_idx : input.column_indexes) {
			if (col_idx.IsRowIdColumn()) {
				// Constructed by value: binding the constexpr member by reference
				// pulls a second definition of it into the extension archive.
				scanned_types.push_back(LogicalType(LogicalType::ROW_TYPE));
			} else {
				scanned_types.push_back(columns.GetColumn(col_idx.ToLogical()).Type());
			}
		}
		result->all_columns.Initialize(context, scanned_types);
	}

	// Initialize the storage scan state
	result->local_storage_state.Initialize(result->column_ids, context, input.filters);
	local_storage.InitializeScan(bind_data.table.GetStorage(), result->local_storage_state.local_state, input.filters);

	// Initialize index scan - works for both stbox and tstzspan
	if (bind_data.query_box) {
        auto &sptree_index = bind_data.index.Cast<TSPTreeIndex>();
        // A nearest-neighbour query reads the tree incrementally; every other operation
        // materialises its hits up front.
        result->index_state = bind_data.operation == TSPTreeIndexScanBindData::NN_OPERATION
            ? sptree_index.InitializeNNScan(bind_data.query_box.get(), bind_data.query_box_size)
            : sptree_index.InitializeScan(bind_data.query_box.get(), bind_data.query_box_size,
                                          bind_data.operation, bind_data.query_on_left);
    }
    
	return std::move(result);
}

//-------------------------------------------------------------------------
// Execute
//-------------------------------------------------------------------------
static void SPTreeIndexScanExecute(ClientContext &context, TableFunctionInput &data_p, DataChunk &output) {

	auto &bind_data = data_p.bind_data->Cast<TSPTreeIndexScanBindData>();

	auto &state = data_p.global_state->Cast<SPTreeIndexScanGlobalState>();

	auto &transaction = DuckTransaction::Get(context, bind_data.table.catalog);

	idx_t row_count = 0;
	if (bind_data.operation == TSPTreeIndexScanBindData::NN_OPERATION) {
		if (!state.nearest_gathered) {
			GatherNearest(context, bind_data, state);
		}
		const auto row_ids = FlatVector::GetData<row_t>(state.row_ids);
		while (state.nearest_position < state.nearest.size() && row_count < STANDARD_VECTOR_SIZE) {
			row_ids[row_count++] = state.nearest[state.nearest_position++];
		}
	} else {
		row_count = bind_data.index.Cast<TSPTreeIndex>().Scan(*state.index_state, state.row_ids);
	}

	if (row_count == 0) {
		output.SetCardinality(0);
		return;
	}
	if (state.projection_ids.empty()) {
		bind_data.table.GetStorage().Fetch(transaction, output, state.column_ids, state.row_ids, row_count,
		                                   state.fetch_state);
		return;
	}

	state.all_columns.Reset();

	bind_data.table.GetStorage().Fetch(transaction, state.all_columns, state.column_ids, state.row_ids, row_count,
	                                   state.fetch_state);

	output.ReferenceColumns(state.all_columns, state.projection_ids);

}


//-------------------------------------------------------------------------
// Get Function
//-------------------------------------------------------------------------
TableFunction TSPTreeIndexScanFunction::GetFunction() {
	TableFunction func("mobility sptree index", {}, SPTreeIndexScanExecute);
	func.init_global = SPTreeIndexScanInitGlobal;
    
    func.get_bind_info = TSPTreeIndexScanBindInfo;
    
    func.projection_pushdown = true;
    func.filter_pushdown = false; 
	return func;
}

// -------------------------------------------------------------------------
// Register
// -------------------------------------------------------------------------
void TSPTreeModule::RegisterIndexScan(ExtensionLoader &loader) {
	RegisterMeosFunction(loader, TSPTreeIndexScanFunction::GetFunction());
}

} 
