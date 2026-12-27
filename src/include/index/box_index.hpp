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

#include "duckdb/execution/index/bound_index.hpp"
#include "duckdb_version_compat.hpp"
#include "duckdb/main/extension/extension_loader.hpp"
#include "duckdb/execution/index/index_pointer.hpp"
#include "duckdb/execution/index/fixed_size_allocator.hpp"
#include "duckdb/common/case_insensitive_map.hpp"
#include "duckdb/optimizer/matcher/expression_matcher.hpp"
#include "generated/meos_declarations.hpp"
#include "index/box_tree.hpp"


namespace duckdb {

//! A DuckDB index over the bounding box of one column. Its two index types, TRTREE and
//! TSPTREE, differ in the MEOS tree that holds the boxes and in nothing else.
class BoxIndex : public BoundIndex {
public:
    static constexpr const char *RTREE_TYPE_NAME = "TRTREE";
    static constexpr const char *SPTREE_TYPE_NAME = "TSPTREE";

    BoxIndex(const string &name, const string &index_type, IndexConstraintType constraint_type,
               const vector<column_t> &column_ids, TableIOManager &table_io_manager,
               const vector<unique_ptr<Expression>> &unbound_expressions,
               AttachedDatabase &db,
               const case_insensitive_map_t<Value> &options,
               const IndexStorageInfo &info);

    ~BoxIndex();

    static unique_ptr<BoundIndex> CreateRTree(CreateIndexInput &input) {
        return Create(RTREE_TYPE_NAME, input);
    }
    static unique_ptr<BoundIndex> CreateSPTree(CreateIndexInput &input) {
        return Create(SPTREE_TYPE_NAME, input);
    }

    //! Binds the indexes of a table and visits those of this class, the TRTREE ones first,
    //! until the callback answers true.
    static void ScanTable(ClientContext &context, DataTableInfo &table_info,
                          const std::function<bool(BoxIndex &)> &callback);

    //! The name of the tree in a query plan: rtree or sptree.
    string TreeName() const {
        return GetIndexType() == RTREE_TYPE_NAME ? "rtree" : "sptree";
    }

    static PhysicalOperator &CreatePlan(PlanIndexInput &input);

    ErrorData Insert(IndexLock &lock, DataChunk &data, Vector &row_ids) override;

    void Delete(IndexLock &lock, DataChunk &entries, Vector &row_identifiers) override;

    ErrorData Append(IndexLock &lock, DataChunk &entries, Vector &row_identifiers) override;

    void Construct(DataChunk &expression_result, Vector &row_identifiers);

    //! Gather what Construct derives instead of inserting it, so that the whole
    //! entry set reaches the tree in one bulk build. Index creation scans the
    //! table in chunks; a tree grown chunk by chunk takes the depth its entries
    //! arrived in, which for an ordered column is one level per entry.
    void BeginBulkConstruct();
    //! Build the tree from everything gathered since BeginBulkConstruct.
    ErrorData FinishBulkConstruct();

    //! Resets all index storage, clearing the index entirely
    void ResetStorage(IndexLock &index_lock) override;

    bool MergeIndexes(IndexLock &state, BoundIndex &other_index) override;

    void Vacuum(IndexLock &lock) override;

    idx_t GetInMemorySize(IndexLock &state) override;

    // BoundIndex states verification and description as two entry points.
    void Verify(IndexLock &state) override;
    string ToString(IndexLock &state, bool display_ascii = false) override;

    void VerifyAllocations(IndexLock &lock) override;

    void VerifyBuffers(IndexLock &lock) override;

    //! Writes the index to the database file, and returns the information
    //! required to read it back.
    IndexStorageInfo SerializeToDisk(QueryContext context, const case_insensitive_map_t<Value> &options) override;

    //! Returns the index buffers and the information required to read them back,
    //! for serialization to the WAL.
    IndexStorageInfo SerializeToWAL(const case_insensitive_map_t<Value> &options) override;

    string GetConstraintViolationMessage(VerifyExistenceType verify_type, idx_t failed_index,
                                       DataChunk &input) override;

    //! Open a scan of the index for `operation` against `query_blob`. `query_on_left` names the
    //! operand order of the predicate the scan answers, which decides the operation an operator
    //! whose two sides play different roles asks the index for (see index_search_ops.hpp).
    unique_ptr<IndexScanState> InitializeScan(const void* query_blob, size_t blob_size,
                                              const string &operation, bool query_on_left) const;

    vector<row_t> Search(const void *query_box, IndexSearchOp op) const;


    idx_t Scan(IndexScanState &state, Vector &result) const;

    //! Open a nearest-neighbour scan of the index around `query_blob`. Unlike InitializeScan,
    //! which materialises every hit up front, this reads the tree incrementally: the caller
    //! stops when it has enough, and the rest of the tree is never visited.
    unique_ptr<IndexScanState> InitializeNNScan(const void *query_blob, size_t blob_size) const;

    //! The next row of a nearest-neighbour scan, in order of the distance to the STORED BOX.
    //! That distance is a LOWER BOUND on the distance to the value the row holds, so it orders
    //! the candidates but does not rank them: a caller that needs the true nearest must
    //! recompute the distance and keep reading while `lower_bound` stays below the k-th exact
    //! distance it holds. Returns false once the index is exhausted.
    bool NNScanNext(IndexScanState &state, row_t &row_id, double &lower_bound) const;

    bool TryMatchDistanceFunction(const unique_ptr<Expression> &expr, vector<reference<Expression>> &bindings) const;

    //! Whether the expression is the nearest-neighbour distance between this index's column and a
    //! box of the kind the index stores. Kept apart from the matcher above: a distance an ORDER BY
    //! ranks by and a predicate the index answers are different questions, and one matcher
    //! answering both would admit `|=|` into the filter path, where the scan evaluates no filter
    //! and would drop it. Returns false for an index whose boxes no `|=|` is defined against.
    bool TryMatchNearestFunction(Expression &expr, vector<reference<Expression>> &bindings) const;

    MeosType GetBboxType() const { return bbox_type_; }
    size_t GetBboxSize() const { return bbox_size_; }



private:
    static unique_ptr<BoundIndex> Create(const string &index_type, CreateIndexInput &input) {
        return make_uniq<BoxIndex>(input.name, index_type, input.constraint_type, input.column_ids,
                                   input.table_io_manager, input.unbound_expressions, input.db, input.options,
                                   input.storage_info);
    }

    //! A MEOS tree is an opaque C structure without a (de)serialization
    //! API, so the index cannot be persisted node by node the way the ART is.
    //! Instead, we keep the (bounding box, row id) pairs that were fed to the tree
    //! in a chain of fixed-size segments allocated through DuckDB's own
    //! FixedSizeAllocator. Those segments are what is written to the database file
    //! and to the WAL, and the MEOS tree is rebuilt from them on load.
    //!
    //! A segment starts with an 8-byte IndexPointer to the next segment (zero
    //! metadata terminates the chain), followed by an 8-byte entry count, and then
    //! the entries themselves. One entry is a row id followed by the raw bytes of
    //! its bounding box.
    static constexpr idx_t ENTRY_SEGMENT_HEADER_SIZE = 2 * sizeof(idx_t);
    //! The size we aim for when packing entries into a segment.
    static constexpr idx_t ENTRY_SEGMENT_TARGET_SIZE = 4096;

    //! Sets up the entry allocator and, if info holds a previously serialized
    //! chain, replays the entries into the (empty) MEOS tree.
    void InitEntryStorage(const IndexStorageInfo &info);
    //! Appends one (bounding box, row id) pair to the segment chain.
    void RecordEntry(const void *box, row_t row_id);
    //! Re-inserts all serialized entries into the MEOS tree.
    void ReplayEntries();
    //! Tombstones the persisted entries of the given row ids.
    void TombstoneEntries(const unordered_set<row_t> &removed);
    //! Marks a persisted entry as deleted. Real row ids are never negative.
    static constexpr row_t TOMBSTONE_ROW_ID = -1;
    //! The part of the serialization that the disk and the WAL path share.
    IndexStorageInfo PrepareSerialize(const case_insensitive_map_t<Value> &options);

    case_insensitive_map_t<Value> options_;

    unique_ptr<ExpressionMatcher> function_matcher;
    unique_ptr<ExpressionMatcher> MakeFunctionMatcher() const;

    unique_ptr<ExpressionMatcher> nearest_matcher;
    unique_ptr<ExpressionMatcher> MakeNearestMatcher() const;

    unique_ptr<BoxTree> tree_;

    MeosType bbox_type_;
    size_t bbox_size_;
    LogicalType column_type_;

    //! Row ids deleted since the tree was built. MEOS has no removal entry
    //! point, so the row stays in the tree and every search filters it out.
    unordered_set<row_t> deleted_;
    //! Serialized (bounding box, row id) entries backing the MEOS tree.
    unique_ptr<FixedSizeAllocator> entry_allocator_;
    //! First and last segment of the entry chain.
    IndexPointer entry_head_;
    IndexPointer entry_tail_;
    //! The size of one entry, of one segment, and the entries per segment.
    bool bulk_construct_ = false;
    vector<data_t> bulk_boxes_;
    vector<int64_t> bulk_ids_;
    idx_t entry_size_ = 0;
    idx_t entries_per_segment_ = 0;
    idx_t segment_size_ = 0;
    //! The number of entries in the last segment, and in the whole chain.
    idx_t tail_count_ = 0;
    idx_t entry_count_ = 0;

    size_t current_size_ = 0;
    size_t current_capacity_ = 0;
    StorageLock rwlock;
    atomic<idx_t> index_size = {0};

};

struct BoxIndexModule {
    static void RegisterIndexTypes(ExtensionLoader &loader);
    static void RegisterIndexScan(ExtensionLoader &loader);
    static void RegisterScanOptimizer(ExtensionLoader &loader);
    static void RegisterJoinOptimizer(ExtensionLoader &loader);
};

} // namespace duckdb
