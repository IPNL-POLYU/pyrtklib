"""Backward-compatible NumPy array subclasses and unified zeros() factory."""
import numpy as np


class RtkNDArray(np.ndarray):
    """Thin np.ndarray subclass adding `.ptr` scalar read and `type(arr)(n)` construction."""
    _default_dtype = np.dtype(np.float64)

    def __new__(cls, shape_or_n, *args, **kwargs):
        dtype = kwargs.pop("dtype", cls._default_dtype)
        if isinstance(shape_or_n, (int, np.integer)) and not args:
            shape = (int(shape_or_n),)
        elif (
            isinstance(shape_or_n, (int, np.integer))
            and len(args) == 1
            and isinstance(args[0], (int, np.integer))
        ):
            shape = (int(shape_or_n), int(args[0]))
        else:
            shape = tuple(shape_or_n)
        obj = np.ndarray.__new__(cls, shape, dtype=dtype)
        obj.fill(0)
        return obj

    @property
    def ptr(self):
        return self.flat[0].item()

    def deepcopy(self, length=None):
        if length is None:
            return self.copy()
        return self.ravel()[:length].copy().view(type(self))


class _StateArray(RtkNDArray):
    """RTKLIB state storage. A single covariance index is a Fortran offset."""

    def __array_finalize__(self, parent):
        # Slices, transposes, ufunc results and copies follow NumPy indexing.
        self._linear = False

    def _flat_key(self, key):
        if not self._linear or self.ndim != 2:
            return False
        return isinstance(key, (int, np.integer, slice)) and not isinstance(key, (bool, np.bool_))

    def __getitem__(self, key):
        if self._flat_key(key):
            return np.asarray(self).ravel(order="F")[key]
        return super().__getitem__(key)

    def __setitem__(self, key, value):
        if self._flat_key(key):
            np.asarray(self).ravel(order="F")[key] = value
        else:
            super().__setitem__(key, value)

    def deepcopy(self, length=None):
        if length is None:
            return self.copy()
        return np.asarray(self).ravel(order="F")[:length].copy().view(RtkNDArray)


class _BufferSlots(tuple):
    """Independent slots, also accepting the old [slot, byte] spelling."""

    def __getitem__(self, key):
        if isinstance(key, tuple) and len(key) == 2:
            row = super().__getitem__(key[0])
            if row is None:
                raise IndexError("Unallocated server buffer")
            return row[key[1]]
        return super().__getitem__(key)


def _state_property(native):
    def get(owner):
        raw = native.__get__(owner)
        if raw is None:
            return None
        view = raw.view(_StateArray)
        view._linear = raw.ndim == 2
        return view

    return property(get, doc=native.__doc__)


def install_pointer_compat(ext):
    if not getattr(ext.rtk_t, "_has_state_views", False):
        for name in ("P", "Pa", "x", "xa"):
            setattr(ext.rtk_t, name, _state_property(getattr(ext.rtk_t, name)))
        for name in ("buff", "sbuf", "pbuf"):
            native = getattr(ext.rtksvr_t, name)
            setattr(ext.rtksvr_t, name, property(
                lambda obj, field=native: _BufferSlots(field.__get__(obj))))
        ext.rtk_t._has_state_views = True


def _make_array_cls(name, dtype):
    class _TypedRtkArray(RtkNDArray):
        _default_dtype = np.dtype(dtype)

    _TypedRtkArray.__name__ = name
    _TypedRtkArray.__qualname__ = name
    return _TypedRtkArray


_SCALAR_ARRAY_SPECS = {
    "double": np.float64,
    "long double": np.longdouble,
    "float": np.float32,
    "int": np.int32,
    "unsigned int": np.uint32,
    "short": np.int16,
    "unsigned short": np.uint16,
    "long": np.dtype("long"),
    "unsigned long": np.dtype("ulong"),
    "signed char": np.int8,
    "unsigned char": np.uint8,
    "int8_t": np.int8,
    "uint8_t": np.uint8,
    "int16_t": np.int16,
    "uint16_t": np.uint16,
    "int32_t": np.int32,
    "uint32_t": np.uint32,
    "int64_t": np.int64,
    "uint64_t": np.uint64,
}

COMPAT_ARRAY_CLASSES = {}
for _cname, _dtype in _SCALAR_ARRAY_SPECS.items():
    COMPAT_ARRAY_CLASSES[f"Arr1D{_cname}"] = _make_array_cls(f"Arr1D{_cname}", _dtype)
    COMPAT_ARRAY_CLASSES[f"Arr2D{_cname}"] = _make_array_cls(f"Arr2D{_cname}", _dtype)

_PY_TO_DTYPE = {
    float: np.float64,
    int: np.int32,
    np.float64: np.float64,
    np.float32: np.float32,
    np.int32: np.int32,
    np.int64: np.int64,
    np.int16: np.int16,
    np.int8: np.int8,
    np.uint32: np.uint32,
    np.uint64: np.uint64,
    np.uint16: np.uint16,
    np.uint8: np.uint8,
}


def make_zeros_factory(ext_module):
    _c_zeros = getattr(ext_module, "_rtk_zeros", None)

    def zeros(type_or_n, shape_or_m):
        # Preserve RTKLIB's zeros(int n, int m) when both arguments are ints.
        if isinstance(type_or_n, (int, np.integer)) and isinstance(shape_or_m, (int, np.integer)):
            if _c_zeros is not None:
                return _c_zeros(int(type_or_n), int(shape_or_m))
            return np.zeros((int(type_or_n), int(shape_or_m)), dtype=np.float64, order="F")

        # Numeric dtype factory -> zero-initialized NumPy ndarray
        if type_or_n in _PY_TO_DTYPE or isinstance(type_or_n, np.dtype):
            dtype = _PY_TO_DTYPE.get(type_or_n, type_or_n)
            return np.zeros(shape_or_m, dtype=dtype)

        # String/char buffer factory
        if type_or_n is bytes or type_or_n is str:
            return ext_module.Arr1Dchar(int(shape_or_m))

        # Struct array factory -> CArray<Struct>
        if hasattr(type_or_n, "array"):
            return type_or_n.array(shape_or_m)

        arr1d_name = f"Arr1D{getattr(type_or_n, '__name__', '')}"
        arr2d_name = f"Arr2D{getattr(type_or_n, '__name__', '')}"
        if isinstance(shape_or_m, (int, np.integer)):
            cls = getattr(ext_module, arr1d_name, None)
            if cls is not None:
                return cls(int(shape_or_m))
        elif isinstance(shape_or_m, tuple) and len(shape_or_m) == 2:
            cls = getattr(ext_module, arr2d_name, None)
            if cls is not None:
                return cls(int(shape_or_m[0]), int(shape_or_m[1]))

        raise TypeError(f"Unsupported type for zeros(): {type_or_n!r}")

    return zeros
