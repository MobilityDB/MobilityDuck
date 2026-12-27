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

#include "index/box_tree.hpp"

#include "duckdb/common/exception.hpp"
#include "duckdb/common/exception/binder_exception.hpp"
#include "duckdb/common/string_util.hpp"

namespace duckdb {

namespace {

//------------------------------------------------------------------------------
// The MEOS R-tree
//------------------------------------------------------------------------------

class MeosRTreeCursor final : public BoxTreeCursor {
public:
    explicit MeosRTreeCursor(RTreeNNCursor *cursor_p) : cursor(cursor_p) {
    }
    ~MeosRTreeCursor() override {
        if (cursor) {
            rtree_nn_cursor_close(cursor);
        }
    }
    bool Next(int64_t &id, double &distance) override {
        return cursor && rtree_nn_cursor_next(cursor, &id, &distance);
    }

private:
    RTreeNNCursor *cursor;
};

class MeosRTree final : public BoxTree {
public:
    MeosRTree(RTree *tree_p, MeosType bbox_type_p) : tree(tree_p), bbox_type(bbox_type_p) {
        if (!tree) {
            throw InternalException("Failed to create MEOS RTree");
        }
    }
    ~MeosRTree() override {
        rtree_free(tree);
    }

    bool Insert(const void *box, int64_t id) override {
        switch (bbox_type) {
        case T_STBOX:
            return rtree_insert_stbox(tree, static_cast<const STBox *>(box), id);
        case T_TBOX:
            return rtree_insert_tbox(tree, static_cast<const TBox *>(box), id);
        default:
            return rtree_insert_span(tree, static_cast<const Span *>(box), id);
        }
    }

    bool Load(const void *boxes, const int64_t *ids, int count) override {
        switch (bbox_type) {
        case T_STBOX:
            return rtree_load_stbox(tree, static_cast<const STBox *>(boxes), ids, count);
        case T_TBOX:
            return rtree_load_tbox(tree, static_cast<const TBox *>(boxes), ids, count);
        default:
            return rtree_load_span(tree, static_cast<const Span *>(boxes), ids, count);
        }
    }

    int Search(IndexSearchOp op, const void *query_box, MeosArray *ids) const override {
        switch (bbox_type) {
        case T_STBOX:
            return rtree_search_stbox(tree, op, static_cast<const STBox *>(query_box), ids);
        case T_TBOX:
            return rtree_search_tbox(tree, op, static_cast<const TBox *>(query_box), ids);
        default:
            return rtree_search_span(tree, op, static_cast<const Span *>(query_box), ids);
        }
    }

    unique_ptr<BoxTreeCursor> OpenCursor(const void *query_box) const override {
        switch (bbox_type) {
        case T_STBOX:
            return make_uniq<MeosRTreeCursor>(rtree_nn_cursor_open_stbox(tree, static_cast<const STBox *>(query_box)));
        case T_TBOX:
            return make_uniq<MeosRTreeCursor>(rtree_nn_cursor_open_tbox(tree, static_cast<const TBox *>(query_box)));
        default:
            return make_uniq<MeosRTreeCursor>(rtree_nn_cursor_open_span(tree, static_cast<const Span *>(query_box)));
        }
    }

private:
    RTree *tree;
    MeosType bbox_type;
};

//------------------------------------------------------------------------------
// The MEOS space-partitioning tree
//------------------------------------------------------------------------------

class MeosSPTreeCursor final : public BoxTreeCursor {
public:
    explicit MeosSPTreeCursor(SPNNCursor *cursor_p) : cursor(cursor_p) {
    }
    ~MeosSPTreeCursor() override {
        if (cursor) {
            sptree_nn_cursor_close(cursor);
        }
    }
    bool Next(int64_t &id, double &distance) override {
        return cursor && sptree_nn_cursor_next(cursor, &id, &distance);
    }

private:
    SPNNCursor *cursor;
};

class MeosSPTree final : public BoxTree {
public:
    MeosSPTree(SPTree *tree_p, MeosType bbox_type_p) : tree(tree_p), bbox_type(bbox_type_p) {
        if (!tree) {
            throw InternalException("Failed to create MEOS SPTree");
        }
    }
    ~MeosSPTree() override {
        sptree_free(tree);
    }

    bool Insert(const void *box, int64_t id) override {
        switch (bbox_type) {
        case T_STBOX:
            return sptree_insert_stbox(tree, static_cast<const STBox *>(box), id);
        case T_TBOX:
            return sptree_insert_tbox(tree, static_cast<const TBox *>(box), id);
        default:
            return sptree_insert_span(tree, static_cast<const Span *>(box), id);
        }
    }

    bool Load(const void *boxes, const int64_t *ids, int count) override {
        switch (bbox_type) {
        case T_STBOX:
            return sptree_load_stbox(tree, static_cast<const STBox *>(boxes), ids, count);
        case T_TBOX:
            return sptree_load_tbox(tree, static_cast<const TBox *>(boxes), ids, count);
        default:
            return sptree_load_span(tree, static_cast<const Span *>(boxes), ids, count);
        }
    }

    int Search(IndexSearchOp op, const void *query_box, MeosArray *ids) const override {
        switch (bbox_type) {
        case T_STBOX:
            return sptree_search_stbox(tree, op, static_cast<const STBox *>(query_box), ids);
        case T_TBOX:
            return sptree_search_tbox(tree, op, static_cast<const TBox *>(query_box), ids);
        default:
            return sptree_search_span(tree, op, static_cast<const Span *>(query_box), ids);
        }
    }

    unique_ptr<BoxTreeCursor> OpenCursor(const void *query_box) const override {
        switch (bbox_type) {
        case T_STBOX:
            return make_uniq<MeosSPTreeCursor>(sptree_nn_cursor_open_stbox(tree, static_cast<const STBox *>(query_box)));
        case T_TBOX:
            return make_uniq<MeosSPTreeCursor>(sptree_nn_cursor_open_tbox(tree, static_cast<const TBox *>(query_box)));
        default:
            return make_uniq<MeosSPTreeCursor>(sptree_nn_cursor_open_span(tree, static_cast<const Span *>(query_box)));
        }
    }

private:
    SPTree *tree;
    MeosType bbox_type;
};

//------------------------------------------------------------------------------
// The empty tree of a box type
//------------------------------------------------------------------------------

RTree *EmptyRTree(MeosType bbox_type) {
    switch (bbox_type) {
    case T_STBOX:
        return rtree_create_stbox();
    case T_TBOX:
        return rtree_create_tbox();
    case T_TSTZSPAN:
        return rtree_create_tstzspan();
    case T_INTSPAN:
        return rtree_create_intspan();
    case T_BIGINTSPAN:
        return rtree_create_bigintspan();
    case T_FLOATSPAN:
        return rtree_create_floatspan();
    case T_DATESPAN:
        return rtree_create_datespan();
    default:
        throw InternalException("No MEOS RTree over bounding boxes of type %d", static_cast<int>(bbox_type));
    }
}

SPTree *EmptySPTree(MeosType bbox_type, SPTreeKind kind) {
    switch (bbox_type) {
    case T_STBOX:
        return sptree_create_stbox(kind);
    case T_TBOX:
        return sptree_create_tbox(kind);
    case T_TSTZSPAN:
        return sptree_create_tstzspan(kind);
    case T_INTSPAN:
        return sptree_create_intspan(kind);
    case T_BIGINTSPAN:
        return sptree_create_bigintspan(kind);
    case T_FLOATSPAN:
        return sptree_create_floatspan(kind);
    case T_DATESPAN:
        return sptree_create_datespan(kind);
    default:
        throw InternalException("No MEOS SPTree over bounding boxes of type %d", static_cast<int>(bbox_type));
    }
}

SPTreeKind KindFromOptions(const case_insensitive_map_t<Value> &options) {
    auto entry = options.find("kind");
    if (entry == options.end()) {
        return SPTREE_QUADTREE;
    }
    auto kind_name = StringUtil::Lower(entry->second.ToString());
    if (kind_name == "quadtree") {
        return SPTREE_QUADTREE;
    }
    if (kind_name == "kdtree") {
        return SPTREE_KDTREE;
    }
    throw BinderException("TSPTREE index kind must be quadtree or kdtree. Got: " + kind_name);
}

} // namespace

unique_ptr<BoxTree> BoxTree::CreateRTree(MeosType bbox_type) {
    return make_uniq<MeosRTree>(EmptyRTree(bbox_type), bbox_type);
}

unique_ptr<BoxTree> BoxTree::CreateSPTree(MeosType bbox_type, const case_insensitive_map_t<Value> &options) {
    return make_uniq<MeosSPTree>(EmptySPTree(bbox_type, KindFromOptions(options)), bbox_type);
}

} // namespace duckdb
