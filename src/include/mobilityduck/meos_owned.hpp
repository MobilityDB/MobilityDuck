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

/**
 * @file
 * @brief The ownership of the values a binding exchanges with MEOS
 *
 * A value a call reads is held by an #Owned, which releases it when its scope ends, whether the
 * call answers or the error handler of the binding raises the error of MEOS as an exception.
 *
 * Nothing here depends on the host of a binding: the host states how a block is released, as the
 * `Release` of #Owned.
 */

#pragma once

#include <cstddef>
#include <cstdlib>
#include <type_traits>
#include <utility>
#include <vector>

namespace meos_cpp {

/* A block the binding allocates with malloc */
struct FreeRelease {
	static void Call(void *p) {
		free(p);
	}
};

/**
 * A block released when its scope ends. It reads as the pointer it holds wherever a named value
 * is read; a temporary gives its pointer by #get alone, for a call that ends before the temporary
 * does, so that no pointer is kept past the block. Releasing one by hand does not compile.
 */
template <class T, class Release = FreeRelease>
class Owned {
public:
	Owned() = default;
	Owned(std::nullptr_t) {
	}
	explicit Owned(T *p) : p_(p) {
	}
	Owned(Owned &&other) noexcept : p_(other.release()) {
	}
	/* The owner of a `const T` takes the block of the owner of a `T` */
	template <class U, class = typename std::enable_if<std::is_convertible<U *, T *>::value>::type>
	Owned(Owned<U, Release> &&other) noexcept : p_(other.release()) {
	}
	Owned &operator=(Owned &&other) noexcept {
		if (this != &other) {
			reset(other.release());
		}
		return *this;
	}
	Owned(const Owned &) = delete;
	Owned &operator=(const Owned &) = delete;
	~Owned() {
		reset();
	}

	T *get() const {
		return p_;
	}
	operator T *() const & {
		return p_;
	}
	operator T *() const && = delete;
	T *operator->() const {
		return p_;
	}

	/* Give the block to a caller that releases it */
	T *release() {
		T *p = p_;
		p_ = nullptr;
		return p;
	}
	void reset(T *p = nullptr) {
		T *old = p_;
		p_ = p;
		if (old) {
			Release::Call(const_cast<void *>(static_cast<const void *>(old)));
		}
	}

	friend void free(const Owned &) = delete;
	friend void meos_free(const Owned &) = delete;

private:
	T *p_ = nullptr;
};

/* An array of pointers MEOS reads, holding the blocks they point to; an element may be null */
template <class T, class Release = FreeRelease>
class OwnedArray {
public:
	void push_back(Owned<T, Release> value) {
		pointers_.push_back(value.get());
		values_.push_back(std::move(value));
	}
	void reserve(size_t n) {
		pointers_.reserve(n);
		values_.reserve(n);
	}
	T **data() {
		return pointers_.data();
	}
	T *operator[](size_t i) const {
		return pointers_[i];
	}
	size_t size() const {
		return pointers_.size();
	}
	bool empty() const {
		return pointers_.empty();
	}

private:
	std::vector<T *> pointers_;
	std::vector<Owned<T, Release>> values_;
};

} // namespace meos_cpp
