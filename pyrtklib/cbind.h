#pragma once

#include <pybind11/pybind11.h>
#include <pybind11/numpy.h>
#include <pybind11/stl.h>
#include <pybind11/functional.h>

#include <algorithm>
#include <cctype>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <initializer_list>
#include <limits>
#include <map>
#include <memory>
#include <new>
#include <sstream>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <unordered_map>
#include <utility>
#include <vector>
#ifdef _WIN32
#include "win_paths.h"
#endif

// RTKLIB 2.4.3 defines `#define lock(f) EnterCriticalSection(f)` in rtklib.h,
// which collides with C++ `std::weak_ptr::lock()`. Undefine those C macros here.
#ifdef lock
#undef lock
#endif
#ifdef unlock
#undef unlock
#endif

namespace py = pybind11;

namespace rtkbind {

// ---------------------------------------------------------------------------
// 1. Pure-C++ borrow & per-buffer lease registries (ZERO PyObject* in statics!)
// ---------------------------------------------------------------------------
struct BorrowInfo {
    const void* ptr = nullptr;
    std::size_t count = 0;
    // Pure C++ shared_ptr backing owner (std::free / element deleter) so even
    // nested temporary struct wrappers (`rtcm.obs.data = Arr1Dobsd_t(4)`) stay
    // 100% alive without storing any PyObject* in static C++ globals!
    std::shared_ptr<void> owner;
};

inline std::map<void**, BorrowInfo>& borrowed_map() {
    static std::map<void**, BorrowInfo> m;
    return m;
}

// Per-buffer reference-counted lease for C-malloc'd buffers exposed to Python.
// While the parent struct still owns `ptr`, `detached` is false.
// If C frees or reallocates `ptr` while Python views / element references still
// hold a lease, `release_c_buffer` sets `detached = true` instead of freeing
// immediately; `~BufferLease()` then frees `ptr` the exact instant the last
// Python view dies (zero unbounded `_retired_buffers` accumulation!).
struct BufferLease {
    void* ptr = nullptr;
    bool detached = false;
    explicit BufferLease(void* p) : ptr(p) {}
    ~BufferLease() {
        if (detached && ptr) {
            std::free(ptr);
            ptr = nullptr;
        }
    }
};

inline std::unordered_map<void*, std::weak_ptr<BufferLease>>& lease_map() {
    static std::unordered_map<void*, std::weak_ptr<BufferLease>> m;
    return m;
}

inline std::shared_ptr<BufferLease> acquire_lease(void* ptr) {
    if (!ptr) return nullptr;
    auto& m = lease_map();
    auto it = m.find(ptr);
    if (it != m.end()) {
        if (auto sp = it->second.lock()) return sp;
    }
    auto sp = std::make_shared<BufferLease>(ptr);
    m[ptr] = sp;
    return sp;
}

inline bool has_active_lease(const void* ptr) {
    if (!ptr) return false;
    auto& m = lease_map();
    auto it = m.find(const_cast<void*>(ptr));
    if (it == m.end()) return false;
    if (it->second.expired()) {
        m.erase(it);
        return false;
    }
    return true;
}

inline void release_c_buffer(void* ptr) {
    if (!ptr) return;
    auto& m = lease_map();
    auto it = m.find(ptr);
    if (it != m.end()) {
        auto sp = it->second.lock();
        m.erase(it);
        if (sp) {
            sp->detached = true;
            return;
        }
    }
    std::free(ptr);
}

inline py::capsule make_lease_capsule(std::shared_ptr<void> sp) {
    auto* heap_sp = new std::shared_ptr<void>(std::move(sp));
    return py::capsule(heap_sp, [](void* p) {
        delete static_cast<std::shared_ptr<void>*>(p);
    });
}

inline void attach_lease_attr(py::handle obj, std::shared_ptr<void> sp) {
    if (!obj || obj.is_none() || !sp) return;
    py::capsule cap = make_lease_capsule(std::move(sp));
    if (PyObject_SetAttrString(obj.ptr(), "_buffer_lease", cap.ptr()) != 0) {
        PyErr_Clear();
    }
}

inline void register_borrow(void** field_addr, const void* ptr, std::size_t count,
                            std::shared_ptr<void> owner = nullptr) {
    if (ptr) {
        borrowed_map()[field_addr] = BorrowInfo{ptr, count, std::move(owner)};
    } else {
        borrowed_map().erase(field_addr);
    }
}

inline const BorrowInfo* find_borrow(void** field_addr) {
    auto& m = borrowed_map();
    auto it = m.find(field_addr);
    return it != m.end() ? &it->second : nullptr;
}

inline void unregister_borrow(void** field_addr) {
    borrowed_map().erase(field_addr);
}

inline bool is_borrowed(void** field_addr) {
    return borrowed_map().find(field_addr) != borrowed_map().end();
}

inline void unregister_range(const void* base, std::size_t size) {
    if (!base || size == 0) return;
    auto& m = borrowed_map();
    auto lo = reinterpret_cast<void**>(const_cast<void*>(base));
    auto hi = reinterpret_cast<void**>(
        const_cast<char*>(static_cast<const char*>(base) + size));
    auto it = m.lower_bound(lo);
    while (it != m.end() && it->first < hi) {
        it = m.erase(it);
    }
}

// Walk `_root_owner` chain so nested struct views (`rtcm.obs`, `svr.nav`, `arr[0]`)
// anchor Python keepalives onto the true owning Python object.
inline py::object root_owner_of(py::handle obj) {
    if (!obj || obj.is_none()) return py::none();
    py::object cur = py::reinterpret_borrow<py::object>(obj);
    for (int depth = 0; depth < 8; ++depth) {
        if (!PyObject_HasAttrString(cur.ptr(), "_root_owner")) break;
        py::object next = py::reinterpret_steal<py::object>(
            PyObject_GetAttrString(cur.ptr(), "_root_owner"));
        if (!next || next.is_none() || next.ptr() == cur.ptr()) {
            PyErr_Clear();
            break;
        }
        cur = std::move(next);
    }
    return cur;
}

inline void attach_root_owner(py::handle child, py::handle parent) {
    if (!child || child.is_none() || !parent || parent.is_none()) return;
    py::object root = root_owner_of(parent);
    if (!root || root.is_none() || root.ptr() == child.ptr()) return;
    if (PyObject_SetAttrString(child.ptr(), "_root_owner", root.ptr()) != 0) {
        PyErr_Clear();
    }
}

inline void set_borrow_py_anchor(py::handle owner, void** key, py::handle val) {
    py::object root = root_owner_of(owner);
    if (!root || root.is_none() || !val || val.is_none()) return;
    py::dict d;
    bool found = false;
    if (PyObject_HasAttrString(root.ptr(), "_borrowed_fields")) {
        py::object existing = py::reinterpret_steal<py::object>(
            PyObject_GetAttrString(root.ptr(), "_borrowed_fields"));
        if (existing && py::isinstance<py::dict>(existing)) {
            d = existing.cast<py::dict>();
            found = true;
        } else {
            PyErr_Clear();
        }
    }
    if (!found) {
        if (PyObject_SetAttrString(root.ptr(), "_borrowed_fields", d.ptr()) != 0) {
            PyErr_Clear();
            return;
        }
    }
    d[py::int_(reinterpret_cast<std::uintptr_t>(key))] = val;
}

inline void clear_borrow_py_anchor(py::handle owner, void** key) {
    py::object root = root_owner_of(owner);
    if (!root || root.is_none()) return;
    if (!PyObject_HasAttrString(root.ptr(), "_borrowed_fields")) return;
    py::object existing = py::reinterpret_steal<py::object>(
        PyObject_GetAttrString(root.ptr(), "_borrowed_fields"));
    if (!existing || !py::isinstance<py::dict>(existing)) {
        PyErr_Clear();
        return;
    }
    py::dict d = existing.cast<py::dict>();
    py::int_ k(reinterpret_cast<std::uintptr_t>(key));
    if (d.contains(k)) {
        PyDict_DelItem(d.ptr(), k.ptr());
        PyErr_Clear();
    }
}

template <typename T>
inline std::size_t clamp_dynamic_len(T* const& field, int n, int nmax_or_neg1,
                                     std::size_t fallback_c_cap = 0) {
    if (!field || n <= 0) return 0;
    std::size_t un = static_cast<std::size_t>(n);
    void** key = reinterpret_cast<void**>(const_cast<T**>(&field));
    if (const BorrowInfo* bi = find_borrow(key)) {
        return (std::min)(un, bi->count);
    }
    if (nmax_or_neg1 > 0) {
        return (std::min)(un, static_cast<std::size_t>(nmax_or_neg1));
    }
    if (fallback_c_cap > 0) {
        return (std::min)(un, fallback_c_cap);
    }
    return un;
}

template <typename T>
inline void clamp_field_count(T* const& field, int& count, int nmax_or_neg1,
                              std::size_t fallback_c_cap = 0) {
    if (!field) {
        if (count > 0) count = 0;
        return;
    }
    if (count <= 0) return;
    std::size_t safe_n = clamp_dynamic_len(field, count, nmax_or_neg1, fallback_c_cap);
    if (static_cast<std::size_t>(count) > safe_n) {
        count = static_cast<int>(safe_n);
    }
}

// Generic Copy-on-Realloc / Fixed-Capacity promotion + active-lease detachment.
// - Clamps `count` against actual capacity (`fallback_c_cap` when `cap == 0`, e.g. init_rtcm)
//   so user-inflated `dec.obs.n = 5000` can never trigger an OOB read!
// - Promotes borrowed Python buffers to C-malloc'd buffers sized to at least
//   max(safe_live, cap, borrowed_count, min_alloc).
// - When `will_realloc` is true and an existing C-owned buffer currently has an
//   active Python BufferLease, detaches the old pointer onto its lease (`detached = true`)
//   and gives C a fresh copy; if all views already died, zero extra copies occur!
template <typename T>
inline void promote_if_borrowed(T*& field, int& count, int* cap = nullptr,
                                py::handle owner = py::handle(),
                                std::size_t fallback_c_cap = 0,
                                std::size_t min_alloc = 0,
                                bool will_realloc = true) {
    void** key = reinterpret_cast<void**>(&field);
    auto& m = borrowed_map();
    auto it = m.find(key);

    if (it != m.end()) {
        BorrowInfo info = std::move(it->second);
        m.erase(it);
        std::size_t raw_cnt = count > 0 ? static_cast<std::size_t>(count) : 0;
        std::size_t safe_live = (std::min)(raw_cnt, info.count);
        if (raw_cnt > safe_live) count = static_cast<int>(safe_live);
        std::size_t n_cap = (cap && *cap > 0)
                                ? (std::min)(static_cast<std::size_t>(*cap), info.count)
                                : 0;
        std::size_t n_alloc = (std::max)({safe_live, n_cap, info.count, min_alloc});
        if (field != nullptr && info.ptr == field && n_alloc > 0) {
            T* copy = static_cast<T*>(std::calloc(n_alloc, sizeof(T)));
            if (!copy) throw std::bad_alloc();
            std::size_t n_copy = (std::min)(info.count, n_alloc);
            if (n_copy > 0) {
                std::memcpy(copy, field, n_copy * sizeof(T));
            }
            field = copy;
            if (cap) *cap = static_cast<int>(n_alloc);
        } else if (min_alloc > 0) {
            T* copy = static_cast<T*>(std::calloc(min_alloc, sizeof(T)));
            if (!copy) throw std::bad_alloc();
            field = copy;
            count = 0;
            if (cap) *cap = static_cast<int>(min_alloc);
        } else {
            field = nullptr;
            count = 0;
            if (cap) *cap = 0;
        }
        clear_borrow_py_anchor(owner, key);
        return;
    }

    if (field != nullptr) {
        std::size_t real_cap = (cap && *cap > 0) ? static_cast<std::size_t>(*cap) : fallback_c_cap;
        std::size_t raw_cnt = count > 0 ? static_cast<std::size_t>(count) : 0;
        std::size_t safe_live = (real_cap > 0) ? (std::min)(raw_cnt, real_cap) : raw_cnt;
        if (real_cap > 0 && raw_cnt > real_cap) {
            count = static_cast<int>(real_cap);
        }
        std::size_t cur_cap = (std::max)(safe_live, real_cap);
        bool need_grow = (min_alloc > cur_cap);
        bool need_detach = (will_realloc && has_active_lease(field));
        if (need_grow || need_detach) {
            std::size_t n_alloc = (std::max)({cur_cap, min_alloc, static_cast<std::size_t>(1)});
            T* copy = static_cast<T*>(std::calloc(n_alloc, sizeof(T)));
            if (!copy) throw std::bad_alloc();
            std::size_t n_copy = (std::min)(cur_cap, n_alloc);
            if (n_copy > 0) {
                std::memcpy(copy, field, n_copy * sizeof(T));
            }
            release_c_buffer(field);
            field = copy;
            if (cap && static_cast<int>(n_alloc) > *cap) {
                *cap = static_cast<int>(n_alloc);
            }
        }
    } else if (min_alloc > 0) {
        T* copy = static_cast<T*>(std::calloc(min_alloc, sizeof(T)));
        if (!copy) throw std::bad_alloc();
        field = copy;
        count = 0;
        if (cap) *cap = static_cast<int>(min_alloc);
    } else {
        if (count > 0) count = 0;
    }
}

// Safe free helper: if borrowed, unbind and null without calling C free();
// if C-owned, release via BufferLease (frees immediately unless a live Python view holds a lease!).
template <typename T>
inline void release_field(T*& field, int* count = nullptr, int* cap = nullptr,
                          py::handle owner = py::handle()) {
    void** key = reinterpret_cast<void**>(&field);
    auto& m = borrowed_map();
    auto it = m.find(key);
    if (it != m.end()) {
        m.erase(it);
        field = nullptr;
    } else if (field != nullptr) {
        void* old = field;
        field = nullptr;
        release_c_buffer(old);
    }
    if (count) *count = 0;
    if (cap) *cap = 0;
    clear_borrow_py_anchor(owner, key);
}

// Unbind a non-owning struct pointer field (e.g. rtcm_t::dgps) that may be
// borrowed from Python or point into another C struct (like svr->nav.dgps).
template <typename T>
inline void unbind_nonowning_field(T*& field, py::handle owner = py::handle()) {
    void** key = reinterpret_cast<void**>(&field);
    borrowed_map().erase(key);
    field = nullptr;
    clear_borrow_py_anchor(owner, key);
}

// Specialized helper for nav_t::tec (tec_t elements own data/rms).
template <typename TecT>
inline void release_tec_field(TecT*& field, int& nt, int& ntmax,
                              py::handle owner = py::handle()) {
    void** key = reinterpret_cast<void**>(&field);
    auto& m = borrowed_map();
    auto it = m.find(key);
    if (it != m.end()) {
        m.erase(it);
        field = nullptr;
    } else if (field != nullptr) {
        std::size_t safe_nt = clamp_dynamic_len(field, nt, ntmax, 0);
        for (std::size_t i = 0; i < safe_nt; ++i) {
            if (field[i].data) {
                void* d = field[i].data;
                field[i].data = nullptr;
                release_c_buffer(d);
            }
            if (field[i].rms) {
                void* r = field[i].rms;
                field[i].rms = nullptr;
                release_c_buffer(r);
            }
        }
        void* old = field;
        field = nullptr;
        release_c_buffer(old);
    }
    nt = 0;
    ntmax = 0;
    clear_borrow_py_anchor(owner, key);
}

// Deep-copy helper for dynamically allocated arrays inside owning structs.
template <typename T>
inline T* clone_pod_buffer(const T* src, std::size_t n_copy, std::size_t n_alloc = 0) {
    if (!src) return nullptr;
    std::size_t cap = (std::max)(n_copy, n_alloc);
    if (cap == 0) return nullptr;
    T* out = static_cast<T*>(std::calloc(cap, sizeof(T)));
    if (!out) throw std::bad_alloc();
    if (n_copy > 0) {
        std::memcpy(out, src, (std::min)(n_copy, cap) * sizeof(T));
    }
    return out;
}

template <typename T>
struct StructTraits {
    static constexpr bool has_owned = false;
    static constexpr bool copyable = true;
};

// Overloaded in generated code for owning / runtime structs.
template <typename T>
inline void release_struct_owned(T*, py::handle = py::handle()) {}

template <typename T>
inline void clone_struct_owned(T* dst, const T& src) {
    *dst = src;
}

template <typename T>
inline void prepare_struct_for_c(T*, py::handle = py::handle(), bool /*will_realloc*/ = false) {}

template <typename T>
inline void clamp_struct_counts(T*) {}

template <typename T>
inline void assign_struct(T& dst, const T& src, py::handle owner = py::handle()) {
    if constexpr (!StructTraits<T>::copyable) {
        throw py::type_error("Struct owns active runtime/OS resources and cannot be copied or assigned by value");
    } else {
        if (&dst == &src) return;
        if constexpr (StructTraits<T>::has_owned) {
            release_struct_owned(&dst, owner);
            unregister_range(&dst, sizeof(T));
            clone_struct_owned(&dst, src);
        } else {
            dst = src;
        }
    }
}

template <typename T>
struct StructDeleter {
    void operator()(T* p) const {
        if (!p) return;
        release_struct_owned(p);
        unregister_range(p, sizeof(T));
        delete p;
    }
};

template <typename T>
inline std::unique_ptr<T, StructDeleter<T>> copy_struct_unique(const T& src) {
    if constexpr (!StructTraits<T>::copyable) {
        throw py::type_error("Struct owns active runtime/OS resources and cannot be copied");
    } else {
        std::unique_ptr<T, StructDeleter<T>> out(new T{});
        clone_struct_owned(out.get(), src);
        return out;
    }
}

// ---------------------------------------------------------------------------
// 2. Buffer format matching & strict zero-copy numeric buffer wrappers
// ---------------------------------------------------------------------------
inline void check_observations(const obsd_t* obs, int n, bool relative) {
    int rover = 0, base = 0;
    for (int i = 0; i < n; ++i) {
        if (!obs[i].sat || obs[i].sat > MAXSAT)
            throw py::value_error("Invalid satellite number in observation");
        if (relative) {
            rover += obs[i].rcv == 1;
            base += obs[i].rcv == 2;
        }
    }
    if (relative && (rover > MAXOBS || base > MAXOBS))
        throw py::value_error("Too many observations for one receiver");
}

inline void check_matrix_extent(int rows, int cols) {
    // C uses signed int products. A long vector only needs rows * 1.
    if (rows <= 0 || cols <= 0)
        throw py::value_error("Matrix dimensions must be positive");
    if (rows > (std::numeric_limits<int>::max)() / cols)
        throw py::value_error("Matrix dimensions exceed RTKLIB limits");
}

inline bool format_matches_type(const char* fmt, Py_ssize_t itemsize,
                                char expected_kind, std::size_t expected_size) {
    if (static_cast<std::size_t>(itemsize) != expected_size) return false;
    if (!fmt || !fmt[0]) return false;
    const char* p = fmt;
    if (itemsize > 1 && (*p == '<' || *p == '>' || *p == '!')) {
        const std::uint16_t one = 1;
        const bool little = *reinterpret_cast<const unsigned char*>(&one) == 1;
        if ((*p == '<') != little) return false;
    }
    if (*p == '@' || *p == '=' || *p == '<' || *p == '>' || *p == '!' || *p == '^') {
        ++p;
    }
    char c = *p;
    if (p[1] != '\0') return false;
    if (expected_kind == 'f') {
        if (expected_size == sizeof(float)) return c == 'f';
        if (expected_size == sizeof(double)) return c == 'd';
        if (expected_size == sizeof(long double)) return c == 'g';
        return false;
    }
    if (expected_kind == 'i') {
        return c == 'b' || c == 'h' || c == 'i' || c == 'l' || c == 'q';
    }
    if (expected_kind == 'u') {
        return c == 'B' || c == 'H' || c == 'I' || c == 'L' || c == 'Q';
    }
    if (expected_kind == 'c') {
        return c == 'b' || c == 'B' || c == 'c';
    }
    return false;
}

template <typename T>
constexpr char type_kind() {
    if constexpr (std::is_same_v<std::remove_cv_t<T>, char>) return 'c';
    else if constexpr (std::is_floating_point_v<T>) return 'f';
    else if constexpr (std::is_signed_v<T>) return 'i';
    else return 'u';
}

template <typename T>
const char* expected_dtype_name() {
    using U = std::remove_cv_t<T>;
    if constexpr (std::is_same_v<U, double>) return "float64";
    else if constexpr (std::is_same_v<U, float>) return "float32";
    else if constexpr (std::is_same_v<U, long double>) return "longdouble";
    else if constexpr (std::is_same_v<U, char>) return "char/int8/uint8/bytearray";
    else if constexpr (std::is_same_v<U, signed char>) return "int8";
    else if constexpr (std::is_same_v<U, unsigned char>) return "uint8";
    else if constexpr (std::is_same_v<U, short>) return "int16";
    else if constexpr (std::is_same_v<U, unsigned short>) return "uint16";
    else if constexpr (std::is_same_v<U, int>) return "int32";
    else if constexpr (std::is_same_v<U, unsigned int>) return "uint32";
    else if constexpr (std::is_same_v<U, long>) return sizeof(long) == 4 ? "int32" : "int64";
    else if constexpr (std::is_same_v<U, unsigned long>) return sizeof(unsigned long) == 4 ? "uint32" : "uint64";
    else if constexpr (std::is_same_v<U, long long>) return "int64";
    else if constexpr (std::is_same_v<U, unsigned long long>) return "uint64";
    else return "numeric";
}

inline void check_min_size(std::size_t actual, std::size_t min_elems, const char* arg_name) {
    if (actual < min_elems) {
        std::ostringstream oss;
        oss << "Argument '" << arg_name << "' buffer too small: requires at least "
            << min_elems << " elements, got " << actual;
        throw py::value_error(oss.str());
    }
}

// Strict writable numeric buffer (zero-copy; NO silent forcecast!).
template <typename T>
class MutBuf {
public:
    explicit MutBuf(py::handle obj, const char* arg_name = "arg",
                    bool allow_none = true, std::size_t min_elems = 0) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            ptr_ = nullptr;
            size_ = 0;
            return;
        }
        int rc = PyObject_GetBuffer(
            obj.ptr(), &view_, PyBUF_WRITABLE | PyBUF_ANY_CONTIGUOUS | PyBUF_FORMAT);
        if (rc != 0) {
            PyErr_Clear();
            std::ostringstream oss;
            oss << "Argument '" << arg_name << "' expects a writable contiguous "
                << expected_dtype_name<T>() << " buffer" << (allow_none ? " or None" : "")
                << " (no implicit copy), got " << py::str(py::type::of(obj)).cast<std::string>();
            throw py::type_error(oss.str());
        }
        has_view_ = true;
        if (!format_matches_type(view_.format, view_.itemsize, type_kind<T>(), sizeof(T))) {
            std::ostringstream oss;
            oss << "Argument '" << arg_name << "' expects dtype "
                << expected_dtype_name<T>() << " (itemsize=" << sizeof(T)
                << "), got format='" << (view_.format ? view_.format : "")
                << "' (itemsize=" << view_.itemsize << ")";
            PyBuffer_Release(&view_);
            has_view_ = false;
            throw py::type_error(oss.str());
        }
        ptr_ = static_cast<T*>(view_.buf);
        size_ = view_.itemsize > 0 ? static_cast<std::size_t>(view_.len / view_.itemsize) : 0;
        if (min_elems > 0 && size_ < min_elems) {
            PyBuffer_Release(&view_);
            has_view_ = false;
            check_min_size(size_, min_elems, arg_name);
        }
    }

    // Flat buffers retain their RTKLIB storage convention. Only C-order 2D
    // matrices need a temporary. Copy back under the original writable lease.
    void column_major() {
        if (!has_view_ || view_.ndim != 2 || PyBuffer_IsContiguous(&view_, 'F')) return;
        matrix_.resize(size_);
        const auto rows = view_.shape[0], cols = view_.shape[1];
        for (Py_ssize_t i = 0; i < rows; ++i)
            for (Py_ssize_t j = 0; j < cols; ++j)
                matrix_[j * rows + i] = ptr_[i * cols + j];
    }

    ~MutBuf() {
        if (!matrix_.empty()) {
            const auto rows = view_.shape[0], cols = view_.shape[1];
            for (Py_ssize_t i = 0; i < rows; ++i)
                for (Py_ssize_t j = 0; j < cols; ++j)
                    ptr_[i * cols + j] = matrix_[j * rows + i];
        }
        if (has_view_) {
            PyBuffer_Release(&view_);
        }
    }

    MutBuf(const MutBuf&) = delete;
    MutBuf& operator=(const MutBuf&) = delete;

    T* get() { return matrix_.empty() ? ptr_ : matrix_.data(); }
    std::size_t size() const { return size_; }

private:
    std::vector<T> matrix_;
    Py_buffer view_{};
    bool has_view_ = false;
    T* ptr_ = nullptr;
    std::size_t size_ = 0;
};

// Specialization for writable output char*: REJECTS immutable `str`!
template <>
class MutBuf<char> {
public:
    explicit MutBuf(py::handle obj, const char* arg_name = "arg",
                    bool allow_none = true, std::size_t min_elems = 1) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            ptr_ = nullptr;
            size_ = 0;
            return;
        }
        if (PyUnicode_Check(obj.ptr())) {
            std::ostringstream oss;
            oss << "Output char* argument '" << arg_name
                << "' requires a writable char buffer (Arr1Dchar / bytearray / uint8 ndarray), not immutable str";
            throw py::type_error(oss.str());
        }
        int rc = PyObject_GetBuffer(
            obj.ptr(), &view_, PyBUF_WRITABLE | PyBUF_ANY_CONTIGUOUS | PyBUF_FORMAT);
        if (rc != 0) {
            PyErr_Clear();
            std::ostringstream oss;
            oss << "Argument '" << arg_name
                << "' expects a writable char buffer (Arr1Dchar/bytearray/uint8 ndarray)"
                << (allow_none ? " or None" : "") << ", got "
                << py::str(py::type::of(obj)).cast<std::string>();
            throw py::type_error(oss.str());
        }
        has_view_ = true;
        if (!format_matches_type(view_.format, view_.itemsize, 'c', 1)) {
            std::ostringstream oss;
            oss << "Argument '" << arg_name << "' expects 1-byte char/uint8/int8 buffer, got format='"
                << (view_.format ? view_.format : "") << "' (itemsize=" << view_.itemsize << ")";
            PyBuffer_Release(&view_);
            has_view_ = false;
            throw py::type_error(oss.str());
        }
        ptr_ = static_cast<char*>(view_.buf);
        size_ = static_cast<std::size_t>(view_.len);
        if (min_elems > 0 && size_ < min_elems) {
            PyBuffer_Release(&view_);
            has_view_ = false;
            check_min_size(size_, min_elems, arg_name);
        }
    }

    ~MutBuf() {
        if (has_view_) {
            PyBuffer_Release(&view_);
        }
    }

    MutBuf(const MutBuf&) = delete;
    MutBuf& operator=(const MutBuf&) = delete;

    char* get() const { return ptr_; }
    std::size_t size() const { return size_; }

private:
    Py_buffer view_{};
    bool has_view_ = false;
    char* ptr_ = nullptr;
    std::size_t size_ = 0;
};

// Read-only numeric buffer: zero-copy when dtype & contiguity match; temp copy for list/sequence/cast.
template <typename T>
class ConstBuf {
public:
    explicit ConstBuf(py::handle obj, const char* arg_name = "arg",
                      bool allow_none = true, std::size_t min_elems = 0, bool column_major = false) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            ptr_ = nullptr;
            size_ = 0;
            return;
        }
        int rc = PyObject_GetBuffer(
            obj.ptr(), &view_, PyBUF_ANY_CONTIGUOUS | PyBUF_FORMAT);
        if (rc == 0) {
            if ((!column_major || view_.ndim != 2 || PyBuffer_IsContiguous(&view_, 'F')) &&
                format_matches_type(view_.format, view_.itemsize, type_kind<T>(), sizeof(T))) {
                has_view_ = true;
                ptr_ = static_cast<const T*>(view_.buf);
                size_ = view_.itemsize > 0
                            ? static_cast<std::size_t>(view_.len / view_.itemsize)
                            : 0;
                if (min_elems > 0 && size_ < min_elems) {
                    PyBuffer_Release(&view_);
                    has_view_ = false;
                    check_min_size(size_, min_elems, arg_name);
                }
                return;
            }
            PyBuffer_Release(&view_);
        } else {
            PyErr_Clear();
        }
        try {
            py::module_ np = py::module_::import("numpy");
            py::object arr = np.attr(column_major ? "asfortranarray" : "ascontiguousarray")(
                py::reinterpret_borrow<py::object>(obj),
                py::arg("dtype") = py::dtype::of<T>());
            arr_keep_ = arr;
            py::buffer_info bi = arr.cast<py::buffer>().request();
            ptr_ = static_cast<const T*>(bi.ptr);
            size_ = static_cast<std::size_t>(bi.size);
        } catch (const std::exception&) {
            std::ostringstream oss;
            oss << "Argument '" << arg_name << "' expects a "
                << expected_dtype_name<T>() << " array/sequence"
                << (allow_none ? " or None" : "") << ", got "
                << py::str(py::type::of(obj)).cast<std::string>();
            throw py::type_error(oss.str());
        }
        if (min_elems > 0) {
            check_min_size(size_, min_elems, arg_name);
        }
    }

    ~ConstBuf() {
        if (has_view_) {
            PyBuffer_Release(&view_);
        }
    }

    ConstBuf(const ConstBuf&) = delete;
    ConstBuf& operator=(const ConstBuf&) = delete;

    const T* get() const { return ptr_; }
    std::size_t size() const { return size_; }

private:
    Py_buffer view_{};
    bool has_view_ = false;
    py::object arr_keep_;
    const T* ptr_ = nullptr;
    std::size_t size_ = 0;
};

// Specialization for const char*: accepts None (when allowed), str, bytes, CharBuffer, or 1-byte buffer.
template <>
class ConstBuf<char> {
public:
    explicit ConstBuf(py::handle obj, const char* arg_name = "arg",
                      bool allow_none = true, std::size_t min_elems = 0) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            ptr_ = nullptr;
            size_ = 0;
            return;
        }
        if (PyUnicode_Check(obj.ptr())) {
            Py_ssize_t n = 0;
            const char* s = PyUnicode_AsUTF8AndSize(obj.ptr(), &n);
            if (!s) throw py::error_already_set();
            ptr_ = s;
            size_ = static_cast<std::size_t>(n);
            if (min_elems > 0) check_min_size(size_, min_elems, arg_name);
            return;
        }
        if (PyBytes_Check(obj.ptr())) {
            char* s = nullptr;
            Py_ssize_t n = 0;
            if (PyBytes_AsStringAndSize(obj.ptr(), &s, &n) != 0) throw py::error_already_set();
            ptr_ = s;
            size_ = static_cast<std::size_t>(n);
            if (min_elems > 0) check_min_size(size_, min_elems, arg_name);
            return;
        }
        int rc = PyObject_GetBuffer(
            obj.ptr(), &view_, PyBUF_ANY_CONTIGUOUS | PyBUF_FORMAT);
        if (rc == 0 && format_matches_type(view_.format, view_.itemsize, 'c', 1)) {
            has_view_ = true;
            ptr_ = static_cast<const char*>(view_.buf);
            size_ = static_cast<std::size_t>(view_.len);
            if (min_elems > 0 && size_ < min_elems) {
                PyBuffer_Release(&view_);
                has_view_ = false;
                check_min_size(size_, min_elems, arg_name);
            }
            return;
        }
        if (rc == 0) PyBuffer_Release(&view_);
        else PyErr_Clear();
        throw py::type_error(std::string("Argument '") + arg_name +
                             "' expected str, bytes, CharBuffer, contiguous byte buffer" +
                             (allow_none ? ", or None" : ""));
    }

    ~ConstBuf() {
        if (has_view_) PyBuffer_Release(&view_);
    }

    ConstBuf(const ConstBuf&) = delete;
    ConstBuf& operator=(const ConstBuf&) = delete;

    const char* get() const { return ptr_; }
    std::size_t size() const { return size_; }

private:
    Py_buffer view_{};
    bool has_view_ = false;
    const char* ptr_ = nullptr;
    std::size_t size_ = 0;
};

inline std::string fixed_cstr(const char* s, std::size_t maxlen);

// Convert path-like objects once. Preserve bytes and legacy C buffers.
inline std::string path_string(py::handle obj, const char* arg_name) {
    py::object path;
    if (py::hasattr(obj, "__fspath__")) {
        path = py::reinterpret_steal<py::object>(PyOS_FSPath(obj.ptr()));
        if (!path) throw py::error_already_set();
        obj = path;
    }
#ifndef _WIN32
    // Round-trip POSIX directory entries returned by os.fsdecode(), including
    // surrogate-escaped bytes. A backslash here is a literal filename character.
    if (PyUnicode_Check(obj.ptr())) {
        path = py::reinterpret_steal<py::object>(PyUnicode_EncodeFSDefault(obj.ptr()));
        if (!path) throw py::error_already_set();
        obj = path;
    }
#endif
    ConstBuf<char> cb(obj, arg_name, false);
    auto value = fixed_cstr(cb.get(), cb.size());
    if ((PyUnicode_Check(obj.ptr()) || PyBytes_Check(obj.ptr())) &&
        value.size() < cb.size() &&
        std::any_of(cb.get() + value.size(), cb.get() + cb.size(), [](char c) { return c != '\0'; }))
        throw py::value_error(std::string(arg_name) + " contains an embedded NUL");
    return value;
}

class NormPath {
public:
    explicit NormPath(py::handle obj, const char* arg_name = "arg", bool allow_none = true,
                      bool normalize = true) {
        if (!obj || obj.is_none()) {
            if (!allow_none) throw py::value_error(std::string(arg_name) + " cannot be None");
            return;
        }
        has_val_ = true;
        buf_ = path_string(obj, arg_name);
#ifdef _WIN32
        // expath appends UTF-8 filenames. Avoid mixing them with an ANSI
        // directory prefix from a legacy bytes path.
        if (normalize && !MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, buf_.c_str(), -1, nullptr, 0))
            buf_ = py::bytes(buf_).attr("decode")("mbcs", "replace").cast<std::string>();
#endif
        if (buf_.size() >= MAXSTRPATH)
            throw py::value_error(std::string(arg_name) + " exceeds RTKLIB's path limit of 1023 bytes");
#ifdef _WIN32
        if (normalize) std::replace(buf_.begin(), buf_.end(), '/', '\\');
#endif
    }
    int read_status(int status, const char* function) const {
#ifdef _WIN32
        if (status > 0 || buf_.empty()) return status;
        // A parse failure does not imply a missing file. Use the same wide
        // path and file search as RTKLIB, including its ANSI fallback.
        wchar_t wide[2048], full[2048];
        if (!pyrtk_wpath(buf_.c_str(), wide)) return status;
        WIN32_FIND_DATAW entry;
        HANDLE h = pyrtk_first_file(wide, &entry);
        if (h != INVALID_HANDLE_VALUE) {
            FindClose(h);
            return status;
        }
        DWORD error = GetLastError();
        if (error != ERROR_FILE_NOT_FOUND && error != ERROR_PATH_NOT_FOUND) return status;
        DWORD n = GetFullPathNameW(wide, 2048, full, nullptr);
        auto label = std::wstring(n && n < 2048 ? full : wide);
        auto msg = py::str("{}: no matching file for {}").attr("format")(function, label);
        py::module_::import("warnings").attr("warn")(msg, py::handle(PyExc_RuntimeWarning));
#else
        // Preserve the original status-only contract for POSIX callers.
        (void)function;
#endif
        return status;
    }
    const char* get() const { return has_val_ ? buf_.c_str() : nullptr; }
    char* get_mut() { return has_val_ ? buf_.data() : nullptr; }

private:
    bool has_val_ = false;
    std::string buf_;
};

// ---------------------------------------------------------------------------
// 3. Zero-copy NumPy array helpers (per-buffer lease capsule as ndarray.base!)
// ---------------------------------------------------------------------------
template <typename T>
inline py::object make_readonly(py::array_t<T> arr) {
    py::detail::array_proxy(arr.ptr())->flags &= ~py::detail::npy_api::NPY_ARRAY_WRITEABLE_;
    return std::move(arr);
}

template <typename T>
inline py::array_t<T> make_array_c(const std::vector<py::ssize_t>& shape,
                                   T* ptr, py::handle base) {
    std::vector<py::ssize_t> strides(shape.size());
    py::ssize_t s = static_cast<py::ssize_t>(sizeof(T));
    for (std::size_t i = shape.size(); i-- > 0;) {
        strides[i] = s;
        s *= shape[i];
    }
    return py::array_t<T>(shape, strides, ptr, base);
}

template <typename T>
inline py::array_t<T> make_array_f(const std::vector<py::ssize_t>& shape,
                                   T* ptr, py::handle base) {
    std::vector<py::ssize_t> strides(shape.size());
    py::ssize_t s = static_cast<py::ssize_t>(sizeof(T));
    for (std::size_t i = 0; i < shape.size(); ++i) {
        strides[i] = s;
        s *= shape[i];
    }
    return py::array_t<T>(shape, strides, ptr, base);
}

template <typename T>
inline py::object make_const_array_c(const std::vector<py::ssize_t>& shape,
                                     const T* ptr, py::handle base) {
    auto arr = make_array_c<T>(shape, const_cast<T*>(ptr), base);
    return make_readonly(std::move(arr));
}

template <typename T>
inline py::object make_dyn_array_1d(T* ptr, int n, py::handle base, bool read_only = false) {
    if (!ptr || n < 0) return py::none();
    py::object anchor = read_only
                            ? root_owner_of(base)
                            : py::object(make_lease_capsule(acquire_lease(ptr)));
    py::array_t<T> arr({static_cast<py::ssize_t>(n)}, {static_cast<py::ssize_t>(sizeof(T))}, ptr,
                       anchor.is_none() ? base : py::handle(anchor));
    if (read_only) return make_readonly(std::move(arr));
    return std::move(arr);
}

// Column-major (BLAS) 2D dynamic matrix view (e.g. rtk_t::P, rtk_t::Pa).
template <typename T>
inline py::object make_dyn_matrix_f(T* ptr, int rows, int cols, py::handle base, bool read_only = false) {
    if (!ptr || rows < 0 || cols < 0) return py::none();
    py::object anchor = read_only
                            ? root_owner_of(base)
                            : py::object(make_lease_capsule(acquire_lease(ptr)));
    py::array_t<T> arr(
        {static_cast<py::ssize_t>(rows), static_cast<py::ssize_t>(cols)},
        {static_cast<py::ssize_t>(sizeof(T)), static_cast<py::ssize_t>(rows) * static_cast<py::ssize_t>(sizeof(T))},
        ptr, anchor.is_none() ? base : py::handle(anchor));
    if (read_only) return make_readonly(std::move(arr));
    return std::move(arr);
}

// Row-major 2D dynamic array view (e.g. gis_poly_t::pos [npnt, 3]).
template <typename T>
inline py::object make_dyn_matrix_c(T* ptr, int rows, int cols, py::handle base, bool read_only = false) {
    if (!ptr || rows < 0 || cols < 0) return py::none();
    py::object anchor = read_only
                            ? root_owner_of(base)
                            : py::object(make_lease_capsule(acquire_lease(ptr)));
    py::array_t<T> arr(
        {static_cast<py::ssize_t>(rows), static_cast<py::ssize_t>(cols)},
        {static_cast<py::ssize_t>(cols) * static_cast<py::ssize_t>(sizeof(T)), static_cast<py::ssize_t>(sizeof(T))},
        ptr, anchor.is_none() ? base : py::handle(anchor));
    if (read_only) return make_readonly(std::move(arr));
    return std::move(arr);
}

// Fortran-order 3D dynamic array view (e.g. tec_t::data / rms [ndata[0], ndata[1], ndata[2]]).
template <typename T>
inline py::object make_dyn_array_3d_f(T* ptr, int d0, int d1, int d2, py::handle base, bool read_only = false) {
    if (!ptr || d0 < 0 || d1 < 0 || d2 < 0) return py::none();
    py::object anchor = read_only
                            ? root_owner_of(base)
                            : py::object(make_lease_capsule(acquire_lease(ptr)));
    py::ssize_t sz = static_cast<py::ssize_t>(sizeof(T));
    py::array_t<T> arr(
        {static_cast<py::ssize_t>(d0), static_cast<py::ssize_t>(d1), static_cast<py::ssize_t>(d2)},
        {sz, sz * d0, sz * d0 * d1},
        ptr, anchor.is_none() ? base : py::handle(anchor));
    if (read_only) return make_readonly(std::move(arr));
    return std::move(arr);
}

template <typename T>
inline void copy_into_fixed_numeric(T* dst, std::size_t total_elems, py::handle obj) {
    ConstBuf<T> buf(obj, "value", false, total_elems);
    if (buf.size() != total_elems) {
        std::ostringstream oss;
        oss << "Expected " << total_elems << " elements, got " << buf.size();
        throw py::value_error(oss.str());
    }
    std::memcpy(dst, buf.get(), total_elems * sizeof(T));
}

// ---------------------------------------------------------------------------
// 4. Char helpers (fixed char[N], multi-dim char[M][N], CharBuffer)
// ---------------------------------------------------------------------------
inline std::string fixed_cstr(const char* s, std::size_t maxlen) {
    std::size_t len = 0;
    while (len < maxlen && s[len] != '\0') ++len;
    return std::string(s, len);
}

inline void set_fixed_cstr(char* dst, std::size_t maxlen, const std::string& val) {
    if (maxlen == 0) return;
    std::size_t n = (std::min)(val.size(), maxlen - 1);
    std::memcpy(dst, val.data(), n);
    dst[n] = '\0';
}

class CharBuffer {
public:
    explicit CharBuffer(std::size_t len)
        : len_(len),
          owner_(len > 0 ? static_cast<char*>(std::calloc(len, 1)) : nullptr, std::free) {
        if (len > 0 && !owner_) throw std::bad_alloc();
    }

    explicit CharBuffer(const std::string& s)
        : len_(s.size() + 1),
          owner_(static_cast<char*>(std::calloc(s.size() + 1, 1)), std::free) {
        if (!owner_) throw std::bad_alloc();
        std::memcpy(owner_.get(), s.data(), s.size());
        owner_.get()[s.size()] = '\0';
    }

    CharBuffer(std::shared_ptr<char> owner, std::size_t offset, std::size_t len)
        : len_(len), offset_(offset), owner_(std::move(owner)) {}

    char* data() const { return owner_ ? owner_.get() + offset_ : nullptr; }
    std::size_t size() const { return len_; }

    std::string to_string() const {
        char* p = data();
        if (!p || len_ == 0) return {};
        return fixed_cstr(p, len_);
    }

    std::string get_item_cstr(py::ssize_t i) const {
        py::ssize_t n = static_cast<py::ssize_t>(len_);
        if (i < 0) i += n;
        if (i < 0 || i >= n) throw py::index_error("CharBuffer index out of range");
        return fixed_cstr(data() + i, static_cast<std::size_t>(n - i));
    }

    void set_item(py::ssize_t i, py::handle val) {
        py::ssize_t n = static_cast<py::ssize_t>(len_);
        if (i < 0) i += n;
        if (i < 0 || i >= n) throw py::index_error("CharBuffer index out of range");
        if (py::isinstance<py::str>(val)) {
            std::string s = val.cast<std::string>();
            if (s.empty()) data()[i] = '\0';
            else data()[i] = s[0];
        } else {
            data()[i] = static_cast<char>(val.cast<int>());
        }
    }

    CharBuffer deepcopy(py::ssize_t new_len = -1) const {
        std::size_t n = new_len < 0 ? len_ : static_cast<std::size_t>(new_len);
        CharBuffer out(n);
        if (n > 0 && data()) {
            std::memcpy(out.data(), data(), (std::min)(n, len_));
        }
        return out;
    }

private:
    std::size_t len_ = 0;
    std::size_t offset_ = 0;
    std::shared_ptr<char> owner_;
};

// Mutable view into fixed char[ROWS][COLS] inside a C struct.
class CharMatrixView {
public:
    CharMatrixView(char* base, std::size_t rows, std::size_t cols)
        : base_(base), rows_(rows), cols_(cols) {}

    std::size_t size() const { return rows_; }

    std::string get(py::ssize_t i) const {
        py::ssize_t r = static_cast<py::ssize_t>(rows_);
        if (i < 0) i += r;
        if (i < 0 || i >= r) throw py::index_error("CharMatrixView index out of range");
        return fixed_cstr(base_ + static_cast<std::size_t>(i) * cols_, cols_);
    }

    void set(py::ssize_t i, const std::string& val) {
        py::ssize_t r = static_cast<py::ssize_t>(rows_);
        if (i < 0) i += r;
        if (i < 0 || i >= r) throw py::index_error("CharMatrixView index out of range");
        set_fixed_cstr(base_ + static_cast<std::size_t>(i) * cols_, cols_, val);
    }

private:
    char* base_;
    std::size_t rows_;
    std::size_t cols_;
};

// ---------------------------------------------------------------------------
// 5. FileWrapper (safe FILE* holder; raises ValueError when closed)
// ---------------------------------------------------------------------------
class FileWrapper {
public:
    FileWrapper(py::handle filename, const char* mode) {
        // Direct FILE* calls never pass through RTKLIB's fixed path arrays.
        const auto path = path_string(filename, "filename");
#ifdef _WIN32
        file_ = pyrtk_fopen(path.c_str(), mode);
#else
        file_ = std::fopen(path.c_str(), mode);
#endif
        if (!file_) {
            throw std::runtime_error(std::string("Failed to open file: ") + path);
        }
    }

    ~FileWrapper() { close(); }

    FileWrapper(const FileWrapper&) = delete;
    FileWrapper& operator=(const FileWrapper&) = delete;
    FileWrapper(FileWrapper&& other) noexcept : file_(other.file_) { other.file_ = nullptr; }

    FILE* get() const {
        if (!file_) {
            throw py::value_error("I/O operation on closed FileWrapper");
        }
        return file_;
    }
    bool is_open() const { return file_ != nullptr; }

    void cleareof() {
        if (!file_) throw py::value_error("I/O operation on closed FileWrapper");
        std::clearerr(file_);
    }

    void close() {
        if (file_) {
            std::fclose(file_);
            file_ = nullptr;
        }
    }

private:
    FILE* file_ = nullptr;
};

// ---------------------------------------------------------------------------
// 6. RAII double-pointer wrappers (zero leaks + safe null-padded arrays!)
// ---------------------------------------------------------------------------
// expath/reppaths write full paths into caller-provided slots. Python
// strings are immutable, so allocate native slots and return entries by list.
class PathResults {
    py::list output_;
    std::vector<char> storage_;
    std::vector<char*> slots_;
public:
    PathResults(py::handle output, int count) : output_(output.cast<py::list>()) {
        if (count < 0) throw py::value_error("nmax must be non-negative");
        if (count > MAXEXFILE && static_cast<size_t>(count) > output_.size())
            throw py::value_error("Preallocate the output list for nmax above MAXEXFILE");
        storage_.resize(static_cast<size_t>(count) * MAXSTRPATH);
        for (int i = 0; i < count; ++i) slots_.push_back(storage_.data() + i * MAXSTRPATH);
    }
    char** get() { return slots_.data(); }
    int write_back(int n) {
        auto decode = py::module_::import("os").attr("fsdecode");
        for (int i = 0; i < n; ++i) {
            auto value = decode(py::bytes(slots_[i]));
            if (static_cast<size_t>(i) < output_.size()) output_[i] = value;
            else output_.append(value);
        }
        return n;
    }
};

inline std::vector<std::string> string_list(py::handle obj, const char* name, bool paths) {
    if (!paths) return obj.cast<std::vector<std::string>>();
    if (PyUnicode_Check(obj.ptr()) || PyBytes_Check(obj.ptr()))
        throw py::type_error(std::string(name) + " expects a sequence of paths");
    std::vector<std::string> result;
    for (auto item : py::reinterpret_borrow<py::iterable>(obj))
        result.emplace_back(NormPath(item, name, false).get());
    return result;
}

class ConstCharPtrArray {
public:
    explicit ConstCharPtrArray(py::handle obj, const char* arg_name = "arg",
                               bool allow_none = true, std::size_t min_elems = 0,
                               bool norm_paths = false, std::size_t null_pad_if_none = 0) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            if (null_pad_if_none > 0) {
                ptrs_.assign(null_pad_if_none, nullptr);
            }
            return;
        }
        auto vec = string_list(obj, arg_name, norm_paths);
        if (min_elems > 0) check_min_size(vec.size(), min_elems, arg_name);
        strings_ = std::move(vec);
        ptrs_.reserve(strings_.size() + 1);
        for (const auto& s : strings_) {
            ptrs_.push_back(s.c_str());
        }
        ptrs_.resize((std::max)(ptrs_.size() + 1, null_pad_if_none), nullptr);
    }
    const char** get() { return ptrs_.empty() ? nullptr : ptrs_.data(); }
    std::size_t size() const { return strings_.size(); }

private:
    std::vector<std::string> strings_;
    std::vector<const char*> ptrs_;
};

class MutCharPtrArray {
public:
    explicit MutCharPtrArray(py::handle obj, const char* arg_name = "arg",
                             bool allow_none = true, std::size_t min_elems = 0,
                             bool norm_paths = false, std::size_t null_pad_if_none = 0) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            if (null_pad_if_none > 0) {
                ptrs_.assign(null_pad_if_none, nullptr);
            }
            return;
        }
        auto vec = string_list(obj, arg_name, norm_paths);
        if (min_elems > 0) check_min_size(vec.size(), min_elems, arg_name);
        buffers_.reserve(vec.size());
        ptrs_.reserve(vec.size() + 1);
        for (auto& s : vec) {
            std::vector<char> b(s.begin(), s.end());
            b.push_back('\0');
            buffers_.push_back(std::move(b));
        }
        for (auto& b : buffers_) {
            ptrs_.push_back(b.data());
        }
        ptrs_.resize((std::max)(ptrs_.size() + 1, null_pad_if_none), nullptr);
    }
    char** get() { return ptrs_.empty() ? nullptr : ptrs_.data(); }
    std::size_t size() const { return buffers_.size(); }

private:
    std::vector<std::vector<char>> buffers_;
    std::vector<char*> ptrs_;
};

template <typename T>
class PtrPtrArray {
public:
    explicit PtrPtrArray(py::handle obj, const char* arg_name = "arg",
                         bool allow_none = true, std::size_t min_elems = 0) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            return;
        }
        rows_ = obj.cast<std::vector<std::vector<T>>>();
        if (min_elems > 0) check_min_size(rows_.size(), min_elems, arg_name);
        ptrs_.reserve(rows_.size());
        for (auto& r : rows_) {
            ptrs_.push_back(r.empty() ? nullptr : r.data());
        }
    }
    T** get() { return ptrs_.empty() ? nullptr : ptrs_.data(); }

private:
    std::vector<std::vector<T>> rows_;
    std::vector<T*> ptrs_;
};

// ---------------------------------------------------------------------------
// 7. Unified safe struct array container CArray<T> & CArray2D<T>
// ---------------------------------------------------------------------------
template <typename T>
inline std::shared_ptr<T> alloc_struct_array(std::size_t count) {
    if (count == 0) return nullptr;
    T* p = static_cast<T*>(std::calloc(count, sizeof(T)));
    if (!p) throw std::bad_alloc();
    if constexpr (StructTraits<T>::has_owned) {
        return std::shared_ptr<T>(p, [count](T* ptr) {
            if (!ptr) return;
            for (std::size_t i = 0; i < count; ++i) {
                release_struct_owned(&ptr[i]);
            }
            unregister_range(ptr, count * sizeof(T));
            std::free(ptr);
        });
    } else {
        return std::shared_ptr<T>(p, std::free);
    }
}

template <typename T>
class CArray {
public:
    using value_type = T;
    using Resolver = std::function<std::pair<T*, std::size_t>()>;

    // Self-owning zero-initialized constructor (supports Arr1D<Struct>(n) and type(arr)(n)).
    explicit CArray(py::ssize_t len) {
        if (len < 0) throw py::value_error("Array length must be non-negative");
        len_ = static_cast<std::size_t>(len);
        if (len_ > 0) {
            owner_ = alloc_struct_array<T>(len_);
        }
    }

    // Owning shared slice constructor.
    CArray(std::shared_ptr<T> owner, std::size_t offset, std::size_t len)
        : owner_(std::move(owner)), offset_(offset), len_(len) {}

    // Non-owning raw pointer view (caller must use py::keep_alive<0, 1>()).
    static CArray from_raw(T* ptr, std::size_t len, bool is_const = false) {
        CArray a(0);
        a.raw_ = ptr;
        a.len_ = len;
        a.is_const_ = is_const;
        return a;
    }

    // Dynamic lazy view bound to a parent struct's pointer + length fields.
    static CArray from_lazy(Resolver resolver, void** parent_field_addr = nullptr,
                            std::size_t slice_offset = 0, std::ptrdiff_t slice_len = -1,
                            bool is_const = false,
                            std::shared_ptr<void> carray_backing = nullptr,
                            std::shared_ptr<void> initial_lease = nullptr) {
        CArray a(0);
        a.resolver_ = std::move(resolver);
        a.parent_field_addr_ = parent_field_addr;
        a.offset_ = slice_offset;
        a.slice_len_ = slice_len;
        a.is_const_ = is_const;
        a.carray_backing_ = std::move(carray_backing);
        a.live_lease_ = std::move(initial_lease);
        return a;
    }

    // Non-null ONLY when backed by an immutable-capacity Python CArray shared_ptr
    // (never non-null for C-malloc'd reallocatable buffers owned by another struct!).
    std::shared_ptr<void> carray_owner() const {
        if (owner_) return std::static_pointer_cast<void>(owner_);
        if (parent_field_addr_) {
            if (const BorrowInfo* bi = find_borrow(parent_field_addr_)) {
                return bi->owner;
            }
            return nullptr;
        }
        return carray_backing_;
    }

    // Returns the active lifetime token (either CArray shared_ptr or C-buffer BufferLease)
    // for the buffer most recently resolved by `ptr_and_len()`.
    std::shared_ptr<void> active_lease() const {
        if (auto co = carray_owner()) return co;
        return live_lease_;
    }

    std::pair<T*, std::size_t> ptr_and_len() const {
        if (resolver_) {
            auto [base, live_len] = resolver_();
            if (!base) {
                live_lease_.reset();
                return {nullptr, 0};
            }
            if (parent_field_addr_) {
                if (const BorrowInfo* bi = find_borrow(parent_field_addr_)) {
                    carray_backing_ = bi->owner;
                    live_lease_.reset();
                } else {
                    carray_backing_.reset();
                    live_lease_ = acquire_lease(base);
                }
            }
            if (live_len == 0) return {nullptr, 0};
            if (offset_ >= live_len) return {base + live_len, 0};
            std::size_t avail = live_len - offset_;
            std::size_t eff = (slice_len_ >= 0)
                                  ? (std::min)(static_cast<std::size_t>(slice_len_), avail)
                                  : avail;
            return {base + offset_, eff};
        }
        if (owner_) return {owner_.get() + offset_, len_};
        return {raw_ ? raw_ + offset_ : nullptr, raw_ ? len_ : 0};
    }

    T* data() const { return ptr_and_len().first; }
    std::size_t size() const { return ptr_and_len().second; }
    bool is_const() const { return is_const_; }
    void** parent_field_addr() const { return parent_field_addr_; }

    T& at(py::ssize_t i) const {
        auto [p, n] = ptr_and_len();
        py::ssize_t sn = static_cast<py::ssize_t>(n);
        if (i < 0) i += sn;
        if (i < 0 || i >= sn || !p) {
            throw py::index_error("CArray index out of range");
        }
        return p[i];
    }

    CArray slice(py::slice s) const {
        std::size_t n = size();
        std::size_t start = 0, stop = 0, step = 0, slicelength = 0;
        if (!s.compute(n, &start, &stop, &step, &slicelength)) {
            throw py::error_already_set();
        }
        if (step != 1) {
            throw py::value_error("Non-contiguous slice step != 1 is not supported for CArray");
        }
        if (resolver_) {
            return from_lazy(resolver_, parent_field_addr_,
                             offset_ + start, static_cast<std::ptrdiff_t>(slicelength),
                             is_const_, carray_backing_, live_lease_);
        }
        if (owner_) {
            return CArray(owner_, offset_ + start, slicelength);
        }
        return from_raw(raw_ ? raw_ + offset_ + start : nullptr, slicelength, is_const_);
    }

    CArray deepcopy(py::ssize_t new_len = -1) const {
        if constexpr (!StructTraits<T>::copyable) {
            throw py::type_error("CArray of runtime/OS resource structs cannot be copied");
        } else {
            auto [p, n] = ptr_and_len();
            if (new_len < -1) throw py::value_error("deepcopy length must be >= -1");
            std::size_t dst_n = new_len < 0 ? n : static_cast<std::size_t>(new_len);
            CArray out(static_cast<py::ssize_t>(dst_n));
            if (dst_n > 0 && p && n > 0) {
                std::size_t k = (std::min)(dst_n, n);
                if constexpr (StructTraits<T>::has_owned) {
                    T* dst_p = out.data();
                    for (std::size_t i = 0; i < k; ++i) {
                        clone_struct_owned(&dst_p[i], p[i]);
                    }
                } else {
                    std::memcpy(out.data(), p, k * sizeof(T));
                }
            }
            return out;
        }
    }

private:
    std::shared_ptr<T> owner_;
    mutable std::shared_ptr<void> carray_backing_;
    mutable std::shared_ptr<void> live_lease_;
    T* raw_ = nullptr;
    Resolver resolver_;
    void** parent_field_addr_ = nullptr;
    std::size_t offset_ = 0;
    std::size_t len_ = 0;
    std::ptrdiff_t slice_len_ = -1;
    bool is_const_ = false;
};

template <typename T>
class CArray2D {
public:
    explicit CArray2D(py::ssize_t rows, py::ssize_t cols) {
        if (rows < 0 || cols < 0) throw py::value_error("Dimensions must be non-negative");
        rows_ = static_cast<std::size_t>(rows);
        cols_ = static_cast<std::size_t>(cols);
        std::size_t total = rows_ * cols_;
        if (total > 0) {
            owner_ = alloc_struct_array<T>(total);
        }
    }

    static CArray2D from_raw(T* ptr, std::size_t rows, std::size_t cols, bool is_const = false) {
        CArray2D a(0, 0);
        a.raw_ = ptr;
        a.rows_ = rows;
        a.cols_ = cols;
        a.is_const_ = is_const;
        return a;
    }

    T* data() const { return owner_ ? owner_.get() : raw_; }
    std::size_t rows() const { return rows_; }
    std::size_t cols() const { return cols_; }
    bool is_const() const { return is_const_; }

    T& at(py::ssize_t r, py::ssize_t c) const {
        py::ssize_t sr = static_cast<py::ssize_t>(rows_);
        py::ssize_t sc = static_cast<py::ssize_t>(cols_);
        if (r < 0) r += sr;
        if (c < 0) c += sc;
        if (r < 0 || r >= sr || c < 0 || c >= sc || !data()) {
            throw py::index_error("CArray2D index out of range");
        }
        return data()[static_cast<std::size_t>(r) * cols_ + static_cast<std::size_t>(c)];
    }

    CArray<T> row(py::ssize_t r) const {
        py::ssize_t sr = static_cast<py::ssize_t>(rows_);
        if (r < 0) r += sr;
        if (r < 0 || r >= sr || !data()) {
            throw py::index_error("CArray2D row index out of range");
        }
        T* p = data() + static_cast<std::size_t>(r) * cols_;
        if (owner_) return CArray<T>(owner_, static_cast<std::size_t>(r) * cols_, cols_);
        return CArray<T>::from_raw(p, cols_, is_const_);
    }

private:
    std::shared_ptr<T> owner_;
    T* raw_ = nullptr;
    std::size_t rows_ = 0;
    std::size_t cols_ = 0;
    bool is_const_ = false;
};

// Zero-copy strided NumPy column view helpers for CArray<Struct>.
// Uses a per-buffer lease capsule as ndarray.base whenever available so column views
// release retired buffers immediately on view GC rather than pinning the root struct.
template <typename Struct, typename Elem>
inline py::object make_col_1d(py::object self_obj, const CArray<Struct>& arr, std::size_t offset) {
    auto [p, n] = arr.ptr_and_len();
    if (!p || n == 0) {
        return py::array_t<Elem>(std::vector<py::ssize_t>{static_cast<py::ssize_t>(0)});
    }
    auto lease = arr.active_lease();
    py::object anchor = lease ? py::object(make_lease_capsule(std::move(lease))) : self_obj;
    auto* base = reinterpret_cast<Elem*>(reinterpret_cast<char*>(p) + offset);
    py::array_t<Elem> out(
        {static_cast<py::ssize_t>(n)},
        {static_cast<py::ssize_t>(sizeof(Struct))},
        base, anchor);
    if (arr.is_const()) return make_readonly(std::move(out));
    return std::move(out);
}

template <typename Struct, typename Elem>
inline py::object make_col_2d(py::object self_obj, const CArray<Struct>& arr,
                              std::size_t offset, std::size_t d1) {
    auto [p, n] = arr.ptr_and_len();
    if (!p || n == 0) {
        return py::array_t<Elem>(std::vector<py::ssize_t>{static_cast<py::ssize_t>(0), static_cast<py::ssize_t>(d1)});
    }
    auto lease = arr.active_lease();
    py::object anchor = lease ? py::object(make_lease_capsule(std::move(lease))) : self_obj;
    auto* base = reinterpret_cast<Elem*>(reinterpret_cast<char*>(p) + offset);
    py::array_t<Elem> out(
        {static_cast<py::ssize_t>(n), static_cast<py::ssize_t>(d1)},
        {static_cast<py::ssize_t>(sizeof(Struct)), static_cast<py::ssize_t>(sizeof(Elem))},
        base, anchor);
    if (arr.is_const()) return make_readonly(std::move(out));
    return std::move(out);
}

template <typename Struct, typename Elem>
inline py::object make_col_3d(py::object self_obj, const CArray<Struct>& arr,
                              std::size_t offset, std::size_t d1, std::size_t d2) {
    auto [p, n] = arr.ptr_and_len();
    if (!p || n == 0) {
        return py::array_t<Elem>(std::vector<py::ssize_t>{static_cast<py::ssize_t>(0),
                                  static_cast<py::ssize_t>(d1),
                                  static_cast<py::ssize_t>(d2)});
    }
    auto lease = arr.active_lease();
    py::object anchor = lease ? py::object(make_lease_capsule(std::move(lease))) : self_obj;
    auto* base = reinterpret_cast<Elem*>(reinterpret_cast<char*>(p) + offset);
    py::ssize_t esz = static_cast<py::ssize_t>(sizeof(Elem));
    py::array_t<Elem> out(
        {static_cast<py::ssize_t>(n), static_cast<py::ssize_t>(d1), static_cast<py::ssize_t>(d2)},
        {static_cast<py::ssize_t>(sizeof(Struct)), static_cast<py::ssize_t>(d2) * esz, esz},
        base, anchor);
    if (arr.is_const()) return make_readonly(std::move(out));
    return std::move(out);
}

// ---------------------------------------------------------------------------
// 8. Struct pointer extractor (accepts CArray<T>, single T, or None with bounds!)
// ---------------------------------------------------------------------------
template <typename T>
inline T* extract_struct_ptr(py::handle obj, const char* arg_name = "arg",
                             bool allow_none = true, std::size_t min_elems = 1) {
    if (!obj || obj.is_none()) {
        if (!allow_none) {
            throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
        }
        return nullptr;
    }
    if (py::isinstance<CArray<T>>(obj)) {
        auto& arr = obj.cast<CArray<T>&>();
        auto [p, len] = arr.ptr_and_len();
        if (len < min_elems) {
            std::ostringstream oss;
            oss << "Argument '" << arg_name << "' CArray too small: requires at least "
                << min_elems << " elements, got " << len;
            throw py::value_error(oss.str());
        }
        return len > 0 ? p : nullptr;
    }
    if (py::isinstance<T>(obj)) {
        if (min_elems > 1) {
            std::ostringstream oss;
            oss << "Argument '" << arg_name << "' requires an array of at least "
                << min_elems << " structs, got a single struct";
            throw py::value_error(oss.str());
        }
        return &obj.cast<T&>();
    }
    std::ostringstream oss;
    oss << "Argument '" << arg_name << "' expects a struct instance or CArray"
        << (allow_none ? " or None" : "") << ", got "
        << py::str(py::type::of(obj)).cast<std::string>();
    throw py::type_error(oss.str());
}

// Array of struct pointers (e.g. strconv_t** in strsvrstart).
template <typename T>
class StructPtrArray {
public:
    explicit StructPtrArray(py::handle obj, const char* arg_name = "arg",
                            bool allow_none = true, std::size_t min_elems = 0,
                            std::size_t null_pad_if_none = 0) {
        if (!obj || obj.is_none()) {
            if (!allow_none) {
                throw py::value_error(std::string("Argument '") + arg_name + "' cannot be None");
            }
            if (null_pad_if_none > 0) {
                ptrs_.assign(null_pad_if_none, nullptr);
            }
            return;
        }
        if (py::isinstance<CArray<T>>(obj)) {
            pins_ = py::reinterpret_borrow<py::object>(obj);
            auto& arr = obj.cast<CArray<T>&>();
            auto [p, n] = arr.ptr_and_len();
            if (min_elems > 0) check_min_size(n, min_elems, arg_name);
            std::size_t pad = (std::max)(n, null_pad_if_none);
            ptrs_.assign(pad, nullptr);
            for (std::size_t i = 0; i < n; ++i) ptrs_[i] = p + i;
            return;
        }
        if (PySequence_Check(obj.ptr()) && !PyUnicode_Check(obj.ptr()) && !PyBytes_Check(obj.ptr())) {
            py::tuple seq(py::reinterpret_borrow<py::object>(obj));
            pins_ = seq;
            if (min_elems > 0) check_min_size(static_cast<std::size_t>(seq.size()), min_elems, arg_name);
            std::size_t pad = (std::max)(static_cast<std::size_t>(seq.size()), null_pad_if_none);
            ptrs_.assign(pad, nullptr);
            std::size_t idx = 0;
            for (py::handle item : seq) {
                if (!item.is_none()) {
                    if (py::isinstance<T>(item)) {
                        ptrs_[idx] = &item.cast<T&>();
                    } else {
                        std::ostringstream oss;
                        oss << "Elements of '" << arg_name << "' must be struct instances or None";
                        throw py::type_error(oss.str());
                    }
                }
                ++idx;
            }
            return;
        }
        std::ostringstream oss;
        oss << "Argument '" << arg_name << "' expects a sequence of structs, CArray"
            << (allow_none ? ", or None" : "");
        throw py::type_error(oss.str());
    }

    T** get() { return ptrs_.empty() ? nullptr : ptrs_.data(); }

private:
    std::vector<T*> ptrs_;
    py::object pins_;
public:
    py::object pins() const { return pins_ ? pins_ : py::none(); }
};

// Extract shared_ptr backing owner for a borrowed field directly from BorrowInfo.
inline std::shared_ptr<void> get_borrowed_backing_owner(void** key) {
    if (const BorrowInfo* bi = find_borrow(key)) {
        return bi->owner;
    }
    return nullptr;
}

// Obtain the active lifetime token for a struct's dynamic buffer (either borrowed CArray
// shared_ptr or C-buffer BufferLease).
template <typename T>
inline std::shared_ptr<void> get_field_lease(T*& field) {
    if (!field) return nullptr;
    void** key = reinterpret_cast<void**>(&field);
    if (const BorrowInfo* bi = find_borrow(key)) {
        return bi->owner;
    }
    return acquire_lease(field);
}

// Safe dynamic struct field setter:
// - Self-slice (`obs.data = obs.data[i:j]`): in-place memmove!
// - Backed by a real Python CArray `shared_ptr` (`obs.data = Arr1Dobsd_t(n)`): 100% zero-copy borrow!
// - Lazy/raw view of another struct's C-owned buffer (`o2.data = o1.data[2:50]`): deep-copy into
//   `self_obj`'s own C buffer so reallocating/freeing `o1` can NEVER corrupt `o2`!
template <typename Owner, typename T>
inline void set_dynamic_struct_field(py::object self_obj, T*& field,
                                     int* n_ptr, int* nmax_ptr,
                                     py::object val) {
    void** key = reinterpret_cast<void**>(&field);
    if (val.is_none()) {
        release_field(field, n_ptr, nmax_ptr, self_obj);
        return;
    }
    if (!py::isinstance<CArray<T>>(val)) {
        throw py::type_error("Expected CArray of matching struct type or None");
    }
    CArray<T>& src = val.cast<CArray<T>&>();
    auto [src_ptr, src_len] = src.ptr_and_len();

    // 1. Detect self-slice assignment: obs.data = obs.data[i:j]
    bool same_field = (src.parent_field_addr() == key);
    bool inside_owned = false;
    if (!same_field && !is_borrowed(key) && field != nullptr && src_ptr != nullptr) {
        int cap = 0;
        if (nmax_ptr && *nmax_ptr > 0) cap = *nmax_ptr;
        else if (n_ptr && *n_ptr > 0) cap = *n_ptr;
        if (cap > 0 && src_ptr >= field && src_ptr + src_len <= field + cap) {
            inside_owned = true;
        }
    }
    if (same_field || inside_owned) {
        if (src_ptr != field && src_len > 0 && field != nullptr) {
            std::memmove(field, src_ptr, src_len * sizeof(T));
        }
        if (n_ptr) *n_ptr = static_cast<int>(src_len);
        return;
    }

    if (!src_ptr || src_len == 0) {
        release_field(field, n_ptr, nmax_ptr, self_obj);
        return;
    }

    // 2. If `src` has a real CArray shared_ptr owner, borrow zero-copy;
    //    otherwise (`src` is a view of another struct's C-malloc'd buffer), deep-copy!
    std::shared_ptr<void> c_owner = src.carray_owner();
    if (!c_owner) {
        T* copy = clone_pod_buffer(src_ptr, src_len, src_len);
        release_field(field, n_ptr, nmax_ptr, self_obj);
        field = copy;
        if (n_ptr) *n_ptr = static_cast<int>(src_len);
        if (nmax_ptr) *nmax_ptr = static_cast<int>(src_len);
        return;
    }

    py::object keep = val;
    release_field(field, n_ptr, nmax_ptr, self_obj);
    field = src_ptr;
    if (n_ptr) *n_ptr = static_cast<int>(src_len);
    if (nmax_ptr) *nmax_ptr = static_cast<int>(src_len);
    register_borrow(key, src_ptr, src_len, std::move(c_owner));
    set_borrow_py_anchor(self_obj, key, keep);
}

// ---------------------------------------------------------------------------
// 9. Helper binders for CharBuffer, CharMatrixView, FileWrapper, CArray, CArray2D
//    (All py::module_local() so pyrtklib & pyrtklib5 coexist in one process!)
// ---------------------------------------------------------------------------
inline void bind_core_helpers(py::module_& m) {
    py::class_<FileWrapper>(m, "FileWrapper", py::module_local())
        .def(py::init<py::object, const char*>(), py::arg("filename"), py::arg("mode") = "r")
        .def("cleareof", &FileWrapper::cleareof)
        .def("close", &FileWrapper::close)
        .def("is_open", &FileWrapper::is_open)
        .def("__enter__", [](FileWrapper& self) -> FileWrapper& { return self; },
             py::return_value_policy::reference_internal)
        .def("__exit__", [](FileWrapper& self, py::object, py::object, py::object) { self.close(); });

    py::class_<CharBuffer>(m, "Arr1Dchar", py::buffer_protocol(), py::module_local())
        .def(py::init<std::size_t>(), py::arg("length"))
        .def(py::init<const std::string&>(), py::arg("s"))
        .def_buffer([](CharBuffer& b) -> py::buffer_info {
            return py::buffer_info(
                b.data(), sizeof(char), py::format_descriptor<char>::format(),
                1, {static_cast<py::ssize_t>(b.size())}, {sizeof(char)});
        })
        .def("__len__", &CharBuffer::size)
        .def("__getitem__", &CharBuffer::get_item_cstr)
        .def("__setitem__", &CharBuffer::set_item)
        .def("__str__", &CharBuffer::to_string)
        .def("__repr__", [](const CharBuffer& b) {
            return "Arr1Dchar(" + py::repr(py::str(b.to_string())).cast<std::string>() + ")";
        })
        .def("str", &CharBuffer::to_string)
        .def_property_readonly("ptr", &CharBuffer::to_string)
        .def("copy", [](const CharBuffer& b) { return b.deepcopy(-1); })
        .def("deepcopy", [](const CharBuffer& b) { return b.deepcopy(-1); })
        .def("deepcopy", [](const CharBuffer& b, py::ssize_t n) { return b.deepcopy(n); });

    m.attr("CharBuffer") = m.attr("Arr1Dchar");

    py::class_<CharMatrixView>(m, "CharMatrixView", py::module_local())
        .def("__len__", &CharMatrixView::size)
        .def("__getitem__", &CharMatrixView::get)
        .def("__setitem__", &CharMatrixView::set)
        .def("__iter__", [](const CharMatrixView& v) {
            py::list out;
            for (std::size_t i = 0; i < v.size(); ++i) out.append(v.get(static_cast<py::ssize_t>(i)));
            return out.attr("__iter__")();
        })
        .def("__repr__", [](const CharMatrixView& v) {
            py::list out;
            for (std::size_t i = 0; i < v.size(); ++i) out.append(v.get(static_cast<py::ssize_t>(i)));
            return py::repr(out).cast<std::string>();
        });
}

template <typename T>
struct CArrayIter {
    T* p = nullptr;
    std::size_t i = 0;
    std::size_t n = 0;
    std::shared_ptr<void> lease;
    py::object root;
};

template <typename T>
struct CArray2DIter {
    py::object parent;
    std::size_t i = 0;
    std::size_t rows = 0;
};

template <typename T, typename AddColsFn>
inline void bind_carray(py::module_& m, const char* struct_name, AddColsFn add_cols) {
    static_assert(std::is_standard_layout_v<T>, "RTKLIB struct must have standard layout for offsetof");
    std::string cls1 = std::string("Arr1D") + struct_name;
    std::string iter1 = cls1 + "_iter";
    py::class_<CArrayIter<T>>(m, iter1.c_str(), py::module_local())
        .def("__iter__", [](py::object self) { return self; })
        .def("__next__", [](CArrayIter<T>& it) -> py::object {
            if (it.i >= it.n || !it.p) {
                throw py::stop_iteration();
            }
            py::object child = py::cast(&it.p[it.i++], py::return_value_policy::reference);
            attach_root_owner(child, it.root);
            attach_lease_attr(child, it.lease);
            return child;
        }, py::keep_alive<0, 1>());

    auto c1 = py::class_<CArray<T>>(m, cls1.c_str(), py::dynamic_attr(), py::module_local())
        .def(py::init<py::ssize_t>(), py::arg("length"))
        .def("__len__", &CArray<T>::size)
        .def("__bool__", [](const CArray<T>& a) { return a.size() > 0; })
        .def("__getitem__", [](py::object self_obj, py::ssize_t i) {
            auto& a = self_obj.cast<const CArray<T>&>();
            T& elem = a.at(i);
            py::object child = py::cast(&elem, py::return_value_policy::reference);
            attach_root_owner(child, self_obj);
            attach_lease_attr(child, a.active_lease());
            return child;
        }, py::keep_alive<0, 1>())
        .def("__getitem__", [](py::object self_obj, py::slice s) {
            auto& a = self_obj.cast<const CArray<T>&>();
            py::object out = py::cast(a.slice(s));
            attach_root_owner(out, self_obj);
            return out;
        }, py::keep_alive<0, 1>())
        .def("__setitem__", [](py::object self_obj, py::ssize_t i, const T& v) {
            auto& a = self_obj.cast<CArray<T>&>();
            if (a.is_const()) throw py::type_error("Cannot modify read-only CArray");
            assign_struct(a.at(i), v, self_obj);
        })
        .def("__iter__", [](py::object self_obj) {
            const auto& a = self_obj.cast<const CArray<T>&>();
            auto [p, n] = a.ptr_and_len();
            return CArrayIter<T>{p, 0, n, a.active_lease(), root_owner_of(self_obj)};
        }, py::keep_alive<0, 1>())
        .def_property_readonly("ptr", [](py::object self_obj) { return self_obj; })
        .def("copy", [](const CArray<T>& a) { return a.deepcopy(-1); })
        .def("deepcopy", [](const CArray<T>& a) { return a.deepcopy(-1); })
        .def("deepcopy", [](const CArray<T>& a, py::ssize_t n) { return a.deepcopy(n); });
    add_cols(c1);

    std::string cls2 = std::string("Arr2D") + struct_name;
    std::string iter2 = cls2 + "_iter";
    py::class_<CArray2DIter<T>>(m, iter2.c_str(), py::module_local())
        .def("__iter__", [](py::object self) { return self; })
        .def("__next__", [](CArray2DIter<T>& it) -> py::object {
            if (it.i >= it.rows) {
                throw py::stop_iteration();
            }
            const auto& a = it.parent.template cast<const CArray2D<T>&>();
            py::object out = py::cast(a.row(static_cast<py::ssize_t>(it.i++)));
            attach_root_owner(out, it.parent);
            return out;
        }, py::keep_alive<0, 1>());

    py::class_<CArray2D<T>>(m, cls2.c_str(), py::dynamic_attr(), py::module_local())
        .def(py::init<py::ssize_t, py::ssize_t>(), py::arg("rows"), py::arg("cols"))
        .def("__len__", &CArray2D<T>::rows)
        .def_property_readonly("shape", [](const CArray2D<T>& a) {
            return py::make_tuple(a.rows(), a.cols());
        })
        .def("__getitem__", [](py::object self_obj, py::tuple idx) {
            auto& a = self_obj.cast<const CArray2D<T>&>();
            if (idx.size() != 2) throw py::index_error("Expected 2D index tuple (row, col)");
            T& elem = a.at(idx[0].cast<py::ssize_t>(), idx[1].cast<py::ssize_t>());
            py::object child = py::cast(&elem, py::return_value_policy::reference);
            attach_root_owner(child, self_obj);
            return child;
        }, py::keep_alive<0, 1>())
        .def("__getitem__", [](py::object self_obj, py::ssize_t r) {
            auto& a = self_obj.cast<const CArray2D<T>&>();
            py::object out = py::cast(a.row(r));
            attach_root_owner(out, self_obj);
            return out;
        }, py::keep_alive<0, 1>())
        .def("__setitem__", [](py::object self_obj, py::tuple idx, const T& v) {
            auto& a = self_obj.cast<CArray2D<T>&>();
            if (a.is_const()) throw py::type_error("Cannot modify read-only CArray2D");
            if (idx.size() != 2) throw py::index_error("Expected 2D index tuple (row, col)");
            assign_struct(a.at(idx[0].cast<py::ssize_t>(), idx[1].cast<py::ssize_t>()), v, self_obj);
        })
        .def("__iter__", [](py::object self_obj) {
            const auto& a = self_obj.cast<const CArray2D<T>&>();
            return CArray2DIter<T>{self_obj, 0, a.rows()};
        }, py::keep_alive<0, 1>())
        .def_property_readonly("ptr", [](py::object self_obj) { return self_obj; });
}

} // namespace rtkbind
