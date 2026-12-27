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

#include "duckdb/function/table_function.hpp"
#include "duckdb/function/table/table_scan.hpp"

namespace duckdb {

class Index;

struct BoxIndexScanBindData : public TableFunctionData {
    //! The operation of a nearest-neighbour scan, which reads the index incrementally and ranks
    //! its candidates by recomputing the distance; every other operation materialises its hits.
    static constexpr const char *NN_OPERATION = "|=|";

    DuckTableEntry &table;
    BoxIndex &index;
    idx_t limit;
    unique_ptr<void, void(*)(void*)> query_box;  
    size_t query_box_size;  
    string operation;
    //! True when the query is the LEFT argument of the predicate. An operator whose two
    //! sides play different roles asks the index for its commuted operation then.
    bool query_on_left;
    
    BoxIndexScanBindData(DuckTableEntry &table, BoxIndex &index, idx_t limit, 
                           void* query_box_ptr, size_t box_size, const string &operation,
                           bool query_on_left)
        : table(table), index(index), limit(limit), 
          query_box(query_box_ptr, free), query_box_size(box_size), operation(operation),
          query_on_left(query_on_left) {}

};

struct BoxIndexScanFunction {
	//! The scan function of a tree, named after it: rtree or sptree.
	static TableFunction GetFunction(const string &tree_name);
};

} 
