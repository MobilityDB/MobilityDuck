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

#include "duckdb.hpp"
#include "duckdb/common/case_insensitive_map.hpp"
#include "generated/meos_declarations.hpp"

namespace duckdb {

//! A nearest-neighbour traversal of a BoxTree, nearest stored box first.
class BoxTreeCursor {
public:
    virtual ~BoxTreeCursor() = default;
    //! The next entry and the distance to its box; false once the tree is exhausted.
    virtual bool Next(int64_t &id, double &distance) = 0;
};

//! An in-memory MEOS index over boxes of one type: an stbox, a tbox, or a span of any base
//! type. MEOS holds two, an R-tree and a space-partitioning tree, which answer the same
//! operations and differ in how they arrange the boxes.
class BoxTree {
public:
    virtual ~BoxTree() = default;

    virtual bool Insert(const void *box, int64_t id) = 0;
    //! Build the tree from all of its entries at once.
    virtual bool Load(const void *boxes, const int64_t *ids, int count) = 0;
    //! Collect the ids of the entries whose box answers `op` against `query_box`; their number.
    virtual int Search(IndexSearchOp op, const void *query_box, MeosArray *ids) const = 0;
    virtual unique_ptr<BoxTreeCursor> OpenCursor(const void *query_box) const = 0;

    //! An empty R-tree over boxes of the type.
    static unique_ptr<BoxTree> CreateRTree(MeosType bbox_type);
    //! An empty space-partitioning tree over boxes of the type. The `kind` create option
    //! selects how a node divides its region: a quadtree on every dimension at once, a
    //! kdtree on one dimension per level. Both answer the same queries, so the choice is a
    //! performance one.
    static unique_ptr<BoxTree> CreateSPTree(MeosType bbox_type, const case_insensitive_map_t<Value> &options);
};

} // namespace duckdb
