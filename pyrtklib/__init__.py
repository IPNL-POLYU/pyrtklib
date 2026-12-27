try:
    from . import pyrtklib as _ext
except ImportError:  # legacy layout fallback
    from .Release import pyrtklib as _ext

from ._compat import COMPAT_ARRAY_CLASSES, RtkNDArray, install_pointer_compat, make_zeros_factory

_DYNAMIC_DEFAULTS = {
    "prcopt_default": "_get_prcopt_default",
    "solopt_default": "_get_solopt_default",
}

_INTERNAL_PREFIXES = ("_get_prcopt_default", "_get_solopt_default", "_rtk_zeros")

__all__ = []
for _name in dir(_ext):
    if _name.startswith("__") or _name in _INTERNAL_PREFIXES:
        continue
    globals()[_name] = getattr(_ext, _name)
    __all__.append(_name)

for _name, _cls in COMPAT_ARRAY_CLASSES.items():
    globals()[_name] = _cls
    __all__.append(_name)

install_pointer_compat(_ext)
zeros = make_zeros_factory(_ext)
__all__.append("zeros")
__all__.append("RtkNDArray")

for _name in _DYNAMIC_DEFAULTS:
    if hasattr(_ext, _DYNAMIC_DEFAULTS[_name]):
        __all__.append(_name)


def __getattr__(name):
    getter_name = _DYNAMIC_DEFAULTS.get(name)
    if getter_name is not None and hasattr(_ext, getter_name):
        return getattr(_ext, getter_name)()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
