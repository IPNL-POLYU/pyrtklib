#!/usr/bin/env python3
"""
Automated AST-based pybind11 binding generator for RTKLIB / RTKLIB demo5.

Features:
  - Reads the shared C source list (`rtk_sources.txt`) used by CMake.
  - Scans all compiled `.c` files to build the set of defined non-static symbols
    (skipping unimplemented header declarations) AND computes the transitive
    call graph of functions that allocate/reallocate/free heap memory so
    borrow-promotion and exposed-buffer retirement are 100% automatic.
  - Preprocesses `rtklib.h` via `pcpp` (preferred) or system C preprocessor
    (`cl /EP`, `gcc -E`, `clang -E`) using the same macros as CMake, then parses
    pure C99 AST with `pycparser` (zero fragile regex line slicing).
  - Emits:
      * Zero-copy NumPy buffers for fixed numeric arrays (1D-4D) and known-dim
        dynamic numeric pointers (column-major BLAS layout for `rtk.P` / `rtk.Pa`).
      * Strict zero-copy writable buffer receivers (`MutBuf<T>`, rejecting `str`
        for output `char*`) and flexible read-only receivers (`ConstBuf<T>`)
        with nullability & minimum buffer length validation.
      * Safe `CArray<T>` / `CArray2D<T>` containers with clamped dynamic lazy views,
        strided zero-copy NumPy column views, deep-copy `.copy()` / value assignment,
        root-owner Python keepalives, pure-C++ `shared_ptr` borrow registry,
        automatic copy-on-realloc + exposed-pointer retirement, and stop-on-delete
        for active server threads (`rtksvr_t`, `strsvr_t`).
      * `py::module_local()` on all bound types so `pyrtklib` and `pyrtklib5`
        can be imported in the same Python process.
      * `FileWrapper` + `(path, mode)` dual overloads for `FILE*` functions.
      * AST-verified PEP 561 `.pyi` type stubs.
"""

from __future__ import annotations

import argparse
import ast as py_ast
import keyword
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Set, Tuple

import pycparser
from pycparser import c_ast, c_generator

# ---------------------------------------------------------------------------
# Metadata tables (version-agnostic; only applied when struct/field exists)
# ---------------------------------------------------------------------------

# Dynamic struct array fields:
# (struct_name, field_name) -> (elem_type, count_expr, cap_expr_or_None, fallback_c_cap_expr)
DYNAMIC_STRUCT_FIELDS: Dict[Tuple[str, str], Tuple[str, str, Optional[str], str]] = {
    ("obs_t", "data"): ("obsd_t", "o.n", "o.nmax", "MAXOBS"),
    ("erp_t", "data"): ("erpd_t", "o.n", "o.nmax", "0"),
    ("pcvs_t", "pcv"): ("pcv_t", "o.n", "o.nmax", "0"),
    ("tle_t", "data"): ("tled_t", "o.n", "o.nmax", "0"),
    ("sbs_t", "msgs"): ("sbsmsg_t", "o.n", "o.nmax", "0"),
    ("nav_t", "eph"): ("eph_t", "o.n", "o.nmax", "(MAXSAT * 4)"),
    ("nav_t", "geph"): ("geph_t", "o.ng", "o.ngmax", "(MAXPRNGLO * 2)"),
    ("nav_t", "seph"): ("seph_t", "o.ns", "o.nsmax", "(NSATSBS * 2)"),
    ("nav_t", "peph"): ("peph_t", "o.ne", "o.nemax", "0"),
    ("nav_t", "pclk"): ("pclk_t", "o.nc", "o.ncmax", "0"),
    ("nav_t", "alm"): ("alm_t", "o.na", "o.namax", "MAXSAT"),
    ("nav_t", "tec"): ("tec_t", "o.nt", "o.ntmax", "0"),
    ("solbuf_t", "data"): ("sol_t", "o.n", "o.nmax", "0"),
    ("solstatbuf_t", "data"): ("solstat_t", "o.n", "o.nmax", "0"),
    ("rtcm_t", "dgps"): ("dgps_t", "MAXSAT", None, "MAXSAT"),
}

# Dynamic numeric pointer fields: (struct_name, field_name) -> (elem_ctype, kind, dims_exprs, readonly)
# kind: "1d", "2d_f", "2d_c", "3d_f"
DYNAMIC_NUMERIC_FIELDS: Dict[Tuple[str, str], Tuple[str, str, Tuple[str, ...], bool]] = {
    ("rtk_t", "x"): ("double", "1d", ("o.nx",), False),
    ("rtk_t", "P"): ("double", "2d_f", ("o.nx", "o.nx"), False),
    ("rtk_t", "xa"): ("double", "1d", ("o.na",), False),
    ("rtk_t", "Pa"): ("double", "2d_f", ("o.na", "o.na"), False),
    ("tec_t", "data"): ("double", "3d_f", ("o.ndata[0]", "o.ndata[1]", "o.ndata[2]"), False),
    ("tec_t", "rms"): ("float", "3d_f", ("o.ndata[0]", "o.ndata[1]", "o.ndata[2]"), False),
    ("gis_poly_t", "pos"): ("double", "2d_c", ("o.npnt", "3"), False),
    ("gis_polygon_t", "pos"): ("double", "2d_c", ("o.npnt", "3"), False),
    ("sbsigpband_t", "y"): ("short", "1d", ("(o.bite >= o.bits ? o.bite - o.bits + 1 : 0)",), True),
}

# Functions returning newly heap-allocated numeric arrays wrapped in capsule-owned ndarray.
HEAP_ARRAY_RETURNS: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {
    "mat": ("double", "2d_f", ("n", "m")),
    "imat": ("int", "2d_f", ("n", "m")),
    "zeros": ("double", "2d_f", ("n", "m")),
    "eye": ("double", "2d_f", ("n", "n")),
}

# Functions returning a pointer into a container argument -> keep_alive<0, arg_1based_idx>
RETURN_KEEP_ALIVE_ARG: Dict[str, int] = {
    "getsol": 1,
    "searchpcv": 4,
    "searchopt": 2,
}

# Functions whose file/files parameter should normalize '/' -> '\\' on Win32
# (works around RTKLIB expath()'s backslash-only strrchr without modifying submodule).
WIN_NORM_PATH_PARAMS: Dict[str, Set[str]] = {
    "readrnx": {"file"},
    "readrnxt": {"file"},
    "readrnxc": {"file"},
    "readsp3": {"file"},
    "readtec": {"file"},
    "readpcv": {"file"},
    "readerp": {"file"},
    "readdcb": {"file"},
    "readnav": {"file"},
    "savenav": {"file"},
    "loadopts": {"file"},
    "saveopts": {"file"},
    "sbsreadmsg": {"file"},
    "sbsreadmsgt": {"file"},
    "readsol": {"files"},
    "readsolt": {"files"},
    "readsolstat": {"files"},
    "readsolstatt": {"files"},
    "tle_read": {"file"},
    "tle_name_read": {"file"},
    "gis_read": {"file"},
    "expath": {"path"},
    "postpos": {"infile", "outfile"},
    "convrnx": {"file", "ofile"},
    "convkml": {"infile", "outfile"},
    "convgpx": {"infile", "outfile"},
    "convcsv": {"infile", "outfile"},
    "createdir": {"path"},
    "reppath": {"path"},
    "reppaths": {"path"},
    "strsetdir": {"dir"},
    "stropen": {"path"},
    "rtksvropenstr": {"path"},
    **{fn: {"file"} for fn in ("read_leaps", "readpos", "readblq", "traceopen",
                              "opengeoid", "loaddatump", "rtk_uncompress", "readsap",
                              "rtkopenstat", "getstapos", "dl_readurls", "dl_readstas")},
}

# Explicit lifecycle functions needing custom borrow/retire-aware wrappers.
CUSTOM_FREE_FUNCTIONS = {
    "freeobs",
    "freenav",
    "freesolbuf",
    "freesolstatbuf",
    "rtkfree",
    "rtksvrfree",
    "free_raw",
    "free_rnxctr",
    "free_rtcm",
    "free_pcvs",
    "gis_free",
    "strconvnew",
    "strconvfree",
}

# Structs with heap/OS ownership (used to decide prepare_struct_for_c calls).
OWNING_STRUCT_TYPES = {
    "obs_t",
    "nav_t",
    "erp_t",
    "pcvs_t",
    "tle_t",
    "tec_t",
    "sbs_t",
    "solbuf_t",
    "solstatbuf_t",
    "rtk_t",
    "gis_poly_t",
    "gis_polygon_t",
    "rnxctr_t",
    "rtcm_t",
    "raw_t",
    "rtksvr_t",
    "strsvr_t",
    "stream_t",
    "strconv_t",
    "gis_t",
}

# Pointer parameters explicitly allowed to be None (NULL in RTKLIB C code).
# All other pointer parameters reject None with a clean Python ValueError instead of crashing.
NULLABLE_PARAMS: Dict[str, Set[str]] = {
    "readrnx": {"opt", "obs", "nav", "sta"},
    "readrnxt": {"opt", "obs", "nav", "sta"},
    "readdcb": {"sta"},
    "outrnxobsh": {"nav", "sta"},
    "outrnxnavh": {"nav"},
    "outrnxgnavh": {"nav"},
    "outrnxhnavh": {"nav"},
    "outrnxlnavh": {"nav"},
    "outrnxqnavh": {"nav"},
    "outrnxcnavh": {"nav"},
    "outrnxinavh": {"nav"},
    "pntpos": {"azel", "ssat"},
    "satsys": {"prn"},
    "satexclude": {"opt"},
    "sat2freq": {"nav"},
    "getcodepri": {"opt"},
    "time2gpst": {"week"},
    "time2gst": {"week"},
    "time2bdt": {"week"},
    "eci2ecef": {"gmst"},
    "satazel": {"azel"},
    "tropmapf": {"mapfw"},
    "sunmoonpos": {"rsun", "rmoon", "gmst"},
    "tidedisp": {"erp", "odisp"},
    "tle_pos": {"name", "satno", "desig", "erp"},
    "peph2pos": {"var"},
    "pephclk": {"nav", "dts", "varc"},
    "getsysopts": {"popt", "sopt", "fopt"},
    "setsysopts": {"prcopt", "solopt", "filopt"},
    "saveopts": {"comment"},
    "postpos": {"rov", "base"},
    "convkml": {"outfile"},
    "convgpx": {"outfile"},
    "convcsv": {"outfile"},
    "outsol": {"rb"},
    "outsols": {"rb"},
    "outnmea_gsa": {"ssat"},
    "outnmea_gsv": {"ssat"},
    "strstat": {"msg"},
    "strstatx": {"msg"},
    "strsum": {"inb", "inr", "outb", "outr"},
    "strsvrstart": {"cmds_priodic", "logs", "conv", "cmds", "cmds_periodic", "nmeapos"},
    "strsvrstop": {"cmds"},
    "strsvrstat": {"stat", "log_stat", "byte", "bps", "msg"},
    "rtksvrstart": {"cmds", "cmds_periodic", "rcvopts", "nmeapos", "moni"},
    "rtksvrstop": {"cmds"},
    "rtksvropenstr": {"solopt", "prcopt"},
    "rtksvrmark": {"name", "comment"},
    "reppath": {"rov", "base"},
    "reppaths": {"rov", "base"},
    "decode_frame": {"eph", "alm", "ion", "utc"},
    "decode_gal_inav": {"eph", "ion", "utc"},
    "decode_gal_fnav": {"eph", "ion", "utc"},
    "decode_bds_d1": {"eph", "ion", "utc"},
    "decode_bds_d2": {"eph", "utc"},
    "decode_glostr": {"geph", "utc"},
    "decode_irn_nav": {"eph", "ion", "utc"},
    "dl_exec": {"stas", "dir", "usr", "pwd", "proxy", "fp"},
    "dl_test": {"stas", "dir", "fp"},
    "searchpcv": {"type"},
}

# Null-padded char** / Struct** array lengths when Python caller passes None
# (prevents RTKLIB `for (i=0; i<N; i++) if (cmds[i])` from dereferencing NULL!).
NULL_PAD_ARRAY_PARAMS: Dict[Tuple[str, str], int] = {
    ("rtksvrstart", "cmds"): 3,
    ("rtksvrstart", "cmds_periodic"): 3,
    ("rtksvrstart", "rcvopts"): 3,
    ("rtksvrstop", "cmds"): 3,
    ("strsvrstart", "logs"): 16,
    ("strsvrstart", "conv"): 16,
    ("strsvrstart", "cmds"): 16,
    ("strsvrstart", "cmds_periodic"): 16,
    ("strsvrstart", "cmds_priodic"): 16,
    ("strsvrstop", "cmds"): 16,
}

# Minimum element / byte count expressions for pointer & buffer arguments.
# Evaluated in C++ inside the generated wrapper (may reference integer params like `n`, `m`, `k`).
MIN_SIZE_RULES: Dict[Tuple[str, str], str] = {
    # Coordinate & vector transforms
    ("ecef2pos", "r"): "3",
    ("ecef2pos", "pos"): "3",
    ("pos2ecef", "pos"): "3",
    ("pos2ecef", "r"): "3",
    ("ecef2enu", "pos"): "3",
    ("ecef2enu", "r"): "3",
    ("ecef2enu", "e"): "3",
    ("enu2ecef", "pos"): "3",
    ("enu2ecef", "e"): "3",
    ("enu2ecef", "r"): "3",
    ("covenu", "pos"): "3",
    ("covenu", "P"): "9",
    ("covenu", "Q"): "9",
    ("covecef", "pos"): "3",
    ("covecef", "Q"): "9",
    ("covecef", "P"): "9",
    ("xyz2enu", "pos"): "3",
    ("xyz2enu", "E"): "9",
    ("deg2dms", "dms"): "3",
    ("dms2deg", "dms"): "3",
    ("cross3", "a"): "3",
    ("cross3", "b"): "3",
    ("cross3", "c"): "3",
    ("normv3", "a"): "3",
    ("normv3", "b"): "3",
    ("geodist", "rs"): "3",
    ("geodist", "rr"): "3",
    ("geodist", "e"): "3",
    ("satazel", "pos"): "3",
    ("satazel", "e"): "3",
    ("satazel", "azel"): "2",
    ("eci2ecef", "erpv"): "4",
    ("eci2ecef", "U"): "9",
    ("eci2ecef", "gmst"): "1",
    ("sunmoonpos", "erpv"): "4",
    ("sunmoonpos", "rsun"): "3",
    ("sunmoonpos", "rmoon"): "3",
    ("sunmoonpos", "gmst"): "1",
    # Time & sat ID formatting
    ("epoch2time", "ep"): "6",
    ("time2epoch", "ep"): "6",
    ("time2epoch_n", "ep"): "6",
    ("time2str", "s"): "static_cast<std::size_t>(n > 0 ? 21 + (n > 12 ? 12 : n) : 20)",
    ("time2str", "str"): "static_cast<std::size_t>(n > 0 ? 21 + (n > 12 ? 12 : n) : 20)",
    ("satno2id", "id"): "4",
    ("sat2code", "code"): "4",
    ("time2gpst", "week"): "1",
    ("time2gst", "week"): "1",
    ("time2bdt", "week"): "1",
    ("satsys", "prn"): "1",
    ("peph2pos", "rs"): "6",
    ("peph2pos", "dts"): "2",
    ("peph2pos", "var"): "1",
    ("sbssatcorr", "var"): "1",
    ("convrnx", "ofile"): "9",
    ("postpos", "infile"): "static_cast<std::size_t>(n)",
    **{(fn, "files"): "static_cast<std::size_t>(nfile)"
       for fn in ("readsol", "readsolt", "readsolstat", "readsolstatt")},
    **{(fn, param): size
       for fn in ("lambda", "lambda_search", "lambda_reduction")
       for param, size in {"a": "n", "Q": "n * n", "Z": "n * n", "F": "n * m", "s": "m"}.items()},
    # Matrix & linear algebra
    ("dot", "a"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("dot", "b"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("norm", "a"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("matcpy", "A"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("matcpy", "B"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("matmul", "tr"): "2",
    ("matmul", "A"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("matmul", "B"): "(m > 0 && k > 0 ? static_cast<std::size_t>(m) * static_cast<std::size_t>(k) : 0)",
    ("matmul", "C"): "(n > 0 && k > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(k) : 0)",
    ("matmulp", "tr"): "2",
    ("matmulp", "A"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("matmulp", "B"): "(m > 0 && k > 0 ? static_cast<std::size_t>(m) * static_cast<std::size_t>(k) : 0)",
    ("matmulp", "C"): "(n > 0 && k > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(k) : 0)",
    ("matmulm", "tr"): "2",
    ("matmulm", "A"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("matmulm", "B"): "(m > 0 && k > 0 ? static_cast<std::size_t>(m) * static_cast<std::size_t>(k) : 0)",
    ("matmulm", "C"): "(n > 0 && k > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(k) : 0)",
    ("matinv", "A"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    ("solve", "tr"): "1",
    ("solve", "A"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    ("solve", "Y"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("solve", "X"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("lsq", "A"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("lsq", "y"): "(m > 0 ? static_cast<std::size_t>(m) : 0)",
    ("lsq", "x"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("lsq", "Q"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    ("filter", "x"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("filter", "P"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    ("filter", "H"): "(n > 0 && m > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(m) : 0)",
    ("filter", "v"): "(m > 0 ? static_cast<std::size_t>(m) : 0)",
    ("filter", "R"): "(m > 0 ? static_cast<std::size_t>(m) * static_cast<std::size_t>(m) : 0)",
    ("smoother", "xf"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("smoother", "Qf"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    ("smoother", "xb"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("smoother", "Qb"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    ("smoother", "xs"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("smoother", "Qs"): "(n > 0 ? static_cast<std::size_t>(n) * static_cast<std::size_t>(n) : 0)",
    # Atmosphere, tides, ephemeris & positioning
    ("tropmodel", "pos"): "3",
    ("tropmodel", "azel"): "2",
    ("tropmapf", "pos"): "3",
    ("tropmapf", "azel"): "2",
    ("tropmapf", "mapfw"): "1",
    ("tropcorr", "pos"): "3",
    ("tropcorr", "azel"): "2",
    ("tropcorr", "trp"): "1",
    ("tropcorr", "var"): "1",
    ("ionmodel", "ion"): "8",
    ("ionmodel", "pos"): "3",
    ("ionmodel", "azel"): "2",
    ("ionmapf", "pos"): "3",
    ("ionmapf", "azel"): "2",
    ("ionppp", "pos"): "3",
    ("ionppp", "azel"): "2",
    ("ionppp", "pppos"): "3",
    ("iontec", "pos"): "3",
    ("iontec", "azel"): "2",
    ("iontec", "delay"): "1",
    ("iontec", "var"): "1",
    ("ionocorr", "pos"): "3",
    ("ionocorr", "azel"): "2",
    ("ionocorr", "ion"): "1",
    ("ionocorr", "var"): "1",
    ("tidedisp", "rr"): "3",
    ("tidedisp", "odisp"): "66",
    ("tidedisp", "dr"): "3",
    ("readblq", "odisp"): "66",
    ("satpos", "rs"): "6",
    ("satpos", "dts"): "2",
    ("satpos", "var"): "1",
    ("satpos", "svh"): "1",
    ("satposs", "obs"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("satposs", "rs"): "(n > 0 ? static_cast<std::size_t>(6 * n) : 0)",
    ("satposs", "dts"): "(n > 0 ? static_cast<std::size_t>(2 * n) : 0)",
    ("satposs", "var"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("satposs", "svh"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("pntpos", "obs"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("pntpos", "azel"): "(n > 0 ? static_cast<std::size_t>(2 * n) : 0)",
    ("pntpos", "ssat"): "MAXSAT",
    ("pntpos", "msg"): "64",
    ("rtkpos", "obs"): "(nobs > 0 ? static_cast<std::size_t>(nobs) : 0)",
    ("pppos", "obs"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("outrnxobsb", "obs"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("traceobs", "obs"): "(n > 0 ? static_cast<std::size_t>(n) : 0)",
    ("dops", "azel"): "(ns > 0 ? static_cast<std::size_t>(2 * ns) : 0)",
    ("dops", "dop"): "4",
    # Solution & options formatting
    ("opt2str", "str"): "32",
    ("opt2buf", "buff"): "64",
    ("outsols", "buff"): "64",
    ("outsols", "rb"): "3",
    ("outsolexs", "buff"): "64",
    ("outsolexs", "ssat"): "MAXSAT",
    ("outsolheads", "buff"): "64",
    ("outprcopts", "buff"): "64",
    ("outnmea_rmc", "buff"): "128",
    ("outnmea_gga", "buff"): "128",
    ("outnmea_gsa", "buff"): "128",
    ("outnmea_gsa", "ssat"): "MAXSAT",
    ("outnmea_gsv", "buff"): "128",
    ("outnmea_gsv", "ssat"): "MAXSAT",
    # Servers
    ("rtksvrstart", "strs"): "8",
    ("rtksvrstart", "paths"): "8",
    ("rtksvrstart", "formats"): "3",
    ("rtksvrstart", "format"): "3",
    ("rtksvrstart", "nmeapos"): "3",
    ("rtksvrstart", "solopt"): "2",
    ("rtksvrstart", "errmsg"): "64",
    ("rtksvrsstat", "sstat"): "MAXSTRRTK",
    ("rtksvrsstat", "msg"): "64",
    ("strsetopt", "opt"): "8",
    ("strsvrstart", "opts"): "8",
    ("strsvrstart", "nmeapos"): "3",
}

NUMERIC_SCALAR_TYPES = {
    "double",
    "float",
    "long double",
    "int",
    "unsigned int",
    "short",
    "unsigned short",
    "long",
    "unsigned long",
    "long long",
    "unsigned long long",
    "signed char",
    "unsigned char",
    "int8_t",
    "uint8_t",
    "int16_t",
    "uint16_t",
    "int32_t",
    "uint32_t",
    "int64_t",
    "uint64_t",
    "time_t",
    "size_t",
}

NUMERIC_TO_NP = {
    "double": "float",
    "float": "float",
    "long double": "float",
    "int": "int",
    "unsigned int": "int",
    "short": "int",
    "unsigned short": "int",
    "long": "int",
    "unsigned long": "int",
    "long long": "int",
    "unsigned long long": "int",
    "signed char": "int",
    "unsigned char": "int",
    "int8_t": "int",
    "uint8_t": "int",
    "int16_t": "int",
    "uint16_t": "int",
    "int32_t": "int",
    "uint32_t": "int",
    "int64_t": "int",
    "uint64_t": "int",
    "time_t": "int",
    "size_t": "int",
}

SKIP_MACROS = {
    "RTKLIB_H",
    "EXPORT",
    "THREADLOCAL",
    "rtklib_thread_t",
    "rtklib_lock_t",
    "strtok_r",
    "_POSIX_C_SOURCE",
    "_DARWIN_C_SOURCE",
    "WIN32",
    "WIN_DLL",
    "WIN_STATIC",
    "DLL",
}

STRUCT_TAG_ALIAS = {
    "gisd_tag": "gisd_t",
}

C_GEN = c_generator.CGenerator()

# ---------------------------------------------------------------------------
# 1. C Source Symbol Table & Transitive Heap-Mutator Call Graph Extractor
# ---------------------------------------------------------------------------


def strip_c_comments_and_strings(text: str) -> str:
    pattern = re.compile(
        r"//.*?$|/\*.*?\*/|\'(?:\\.|[^\\\'])*\'|\"(?:\\.|[^\\\"])*\"",
        re.DOTALL | re.MULTILINE,
    )

    def repl(m: re.Match) -> str:
        s = m.group(0)
        if s.startswith("//"):
            return ""
        if s.startswith("/*"):
            return "\n" * s.count("\n")
        return '""' if s.startswith('"') else "''"

    return re.sub(pattern, repl, text)


def analyze_c_sources(rtk_src_dir: pathlib.Path, source_list: List[str]) -> Tuple[Set[str], Set[str]]:
    """
    Scan all compiled .c files and return:
      1. `defined`: all top-level non-static function definitions
      2. `heap_mutators`: transitive closure of C functions that call `realloc`,
         `free`, `malloc`, `calloc`, or decode into fixed-capacity struct buffers
         (`input_rtcm*`, `input_raw*`, `decode_*`).
    """
    defined: Set[str] = set()
    call_graph: Dict[str, Set[str]] = {}
    ctrl_keywords = {"if", "for", "while", "switch", "else", "do", "return", "sizeof"}

    for rel in source_list:
        path = rtk_src_dir / rel
        if not path.exists():
            print(f"[warn] source file missing: {path}", file=sys.stderr)
            continue
        raw = path.read_text(encoding="utf-8", errors="replace")
        cleaned = strip_c_comments_and_strings(raw)

        depth = 0
        pp_depth_stack: List[int] = []
        buf: List[str] = []
        cur_fn: Optional[str] = None
        cur_is_static = False
        body_buf: List[str] = []

        for line in cleaned.splitlines():
            sline = line.strip()
            if sline.startswith("#"):
                pm = re.match(r"^#\s*(if|ifdef|ifndef|elif|else|endif)\b", sline)
                if pm:
                    kw = pm.group(1)
                    if kw in ("if", "ifdef", "ifndef"):
                        pp_depth_stack.append(depth)
                    elif kw in ("elif", "else") and pp_depth_stack:
                        depth = pp_depth_stack[-1]
                    elif kw == "endif" and pp_depth_stack:
                        pp_depth_stack.pop()
                continue
            for ch in line:
                if ch == "{":
                    if depth == 0:
                        header_txt = "".join(buf)
                        last_semi = header_txt.rfind(";")
                        if last_semi != -1:
                            header_txt = header_txt[last_semi + 1 :]
                        candidate = header_txt.strip()
                        cur_fn = None
                        cur_is_static = bool(re.search(r"\bstatic\b", candidate))
                        if candidate and not re.match(r"^(typedef|struct|enum|union)\b", candidate):
                            paren_idx = candidate.find("(")
                            if paren_idx != -1:
                                head = candidate[:paren_idx].strip()
                                m = re.search(r"\b([A-Za-z_]\w*)\s*$", head)
                                if m:
                                    name = m.group(1)
                                    if name not in ctrl_keywords and "=" not in head:
                                        cur_fn = name
                                        if not cur_is_static:
                                            defined.add(name)
                        buf.clear()
                        body_buf.clear()
                    else:
                        body_buf.append(ch)
                    depth += 1
                elif ch == "}":
                    if depth > 0:
                        depth -= 1
                    if depth == 0:
                        if cur_fn:
                            btxt = "".join(body_buf)
                            callees = {
                                cm.group(1)
                                for cm in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", btxt)
                                if cm.group(1) not in ctrl_keywords
                            }
                            call_graph.setdefault(cur_fn, set()).update(callees)
                        cur_fn = None
                        buf.clear()
                        body_buf.clear()
                    else:
                        body_buf.append(ch)
                elif depth == 0:
                    if ch == ";":
                        buf.clear()
                    else:
                        buf.append(ch)
                else:
                    body_buf.append(ch)
            if depth == 0:
                buf.append(" ")
            else:
                body_buf.append(" ")

    # Seed mutators ONLY with true dynamic-field reallocators / struct lifecycle freers
    # (NOT malloc/calloc/free used by temporary local `mat()`/`zeros()` workspaces!).
    mutators: Set[str] = {
        "realloc",
        "freeobs",
        "freenav",
        "freesolbuf",
        "freesolstatbuf",
        "free_pcvs",
        "free_raw",
        "free_rtcm",
        "free_rnxctr",
        "rtkfree",
        "rtksvrfree",
        "gis_free",
    }

    changed = True
    while changed:
        changed = False
        for fn, callees in call_graph.items():
            if fn not in mutators and (callees & mutators):
                mutators.add(fn)
                changed = True

    return defined, mutators


def extract_defined_symbols(rtk_src_dir: pathlib.Path, source_list: List[str]) -> Set[str]:
    defined, _ = analyze_c_sources(rtk_src_dir, source_list)
    return defined


# ---------------------------------------------------------------------------
# 2. Macro Constant Extractor (respects #if/#ifdef/#ifndef/#elif/#else/#endif)
# ---------------------------------------------------------------------------


def _eval_pp_expr(expr: str, macros: Dict[str, Optional[str]]) -> bool:
    expr = expr.strip()
    if not expr:
        return False

    def replace_defined(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        return "1" if name in macros else "0"

    expr = re.sub(r"\bdefined\s*\(\s*(\w+)\s*\)|\bdefined\s+(\w+)", replace_defined, expr)
    expr = expr.replace("&&", " and ").replace("||", " or ")
    expr = re.sub(r"!(?!=)", " not ", expr)

    def repl_id(m: re.Match) -> str:
        tok = m.group(0)
        if tok in ("and", "or", "not"):
            return tok
        if tok in macros:
            val = macros[tok]
            return val if val else "1"
        return "0"

    expr = re.sub(r"\b[A-Za-z_]\w*\b", repl_id, expr)
    expr = re.sub(r"\b(\d+)[uUlL]+\b", r"\1", expr)
    try:
        return bool(eval(expr, {"__builtins__": {}}, {}))
    except Exception:
        return False


def extract_macro_constants(hdr_path: pathlib.Path, active_defines: List[str]) -> List[Tuple[str, str]]:
    """Extract object-like constant macros active under the given defines."""
    text = hdr_path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"\\\r?\n", "", text)

    def strip_comments(m: re.Match) -> str:
        s = m.group(0)
        if s.startswith("//") or s.startswith("/*"):
            return ""
        return s

    text = re.sub(
        r"//.*?$|/\*.*?\*/|\'(?:\\.|[^\\\'])*\'|\"(?:\\.|[^\\\"])*\"",
        strip_comments,
        text,
        flags=re.DOTALL | re.MULTILINE,
    )

    macros: Dict[str, Optional[str]] = {d: "1" for d in active_defines}
    stack: List[Tuple[bool, bool]] = []
    results: List[Tuple[str, str]] = []
    seen: Set[str] = set()

    def is_active() -> bool:
        return all(p for p, _ in stack)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("#"):
            continue
        m = re.match(r"^#\s*(\w+)\s*(.*)$", line)
        if not m:
            continue
        directive, rest = m.group(1), m.group(2).strip()

        if directive == "ifdef":
            parent = is_active()
            cond = rest.split()[0] in macros if rest else False
            stack.append((parent and cond, cond))
        elif directive == "ifndef":
            parent = is_active()
            cond = rest.split()[0] not in macros if rest else False
            stack.append((parent and cond, cond))
        elif directive == "if":
            parent = is_active()
            cond = _eval_pp_expr(rest, macros) if parent else False
            stack.append((parent and cond, cond))
        elif directive == "elif":
            if not stack:
                continue
            _, taken = stack.pop()
            parent = is_active()
            cond = (not taken) and parent and _eval_pp_expr(rest, macros)
            stack.append((cond, taken or cond))
        elif directive == "else":
            if not stack:
                continue
            _, taken = stack.pop()
            parent = is_active()
            stack.append((parent and not taken, True))
        elif directive == "endif":
            if stack:
                stack.pop()
        elif directive == "define" and is_active():
            dm = re.match(r"^([A-Za-z_]\w*)(\()?(\s+.*)?$", rest)
            if not dm:
                continue
            name = dm.group(1)
            is_func_like = dm.group(2) == "("
            val = (dm.group(3) or "").strip()
            if is_func_like:
                continue
            macros[name] = val
            if not val or name in SKIP_MACROS or name in seen:
                continue
            bad_tokens = (
                "__declspec",
                "__thread",
                "_Thread_local",
                "__attribute__",
                "HANDLE",
                "CRITICAL_SECTION",
                "pthread_",
                "strtok_",
                "struct ",
                "typedef ",
                "sizeof",
                "EXPORT",
                "extern ",
            )
            if any(bt in val for bt in bad_tokens):
                continue
            if re.match(r'^[\s0-9a-zA-Z_+\-*/%()<>|&~^.,"\':\\]+$', val):
                val_no_str = re.sub(r'"(?:\\.|[^\\"])*"', "", val)
                val_no_num = re.sub(r"\b0[xX][0-9a-fA-F]+[uUlL]*\b", "", val_no_str)
                val_no_num = re.sub(r"\b\d+(?:\.\d*)?(?:[eE][+-]?\d+)?[fFlLuU]*\b", "", val_no_num)
                ids = re.findall(r"\b[A-Za-z_]\w*\b", val_no_num)
                if all(i in seen for i in ids):
                    results.append((name, val))
                    seen.add(name)

    return results


# ---------------------------------------------------------------------------
# 3. Header Preprocessing & Pure AST Parsing
# ---------------------------------------------------------------------------

FAKE_PREAMBLE = """
typedef long time_t;
typedef long size_t;
typedef void FILE;
typedef char* va_list;
typedef signed char int8_t;
typedef unsigned char uint8_t;
typedef short int16_t;
typedef unsigned short uint16_t;
typedef int int32_t;
typedef unsigned int uint32_t;
typedef long long int64_t;
typedef unsigned long long uint64_t;
typedef int pthread_t;
typedef int pthread_mutex_t;
"""


def _find_msvc_vcvars() -> Optional[pathlib.Path]:
    candidates = [
        pathlib.Path(r"C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"),
        pathlib.Path(r"C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"),
        pathlib.Path(r"C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat"),
        pathlib.Path(r"C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Auxiliary\Build\vcvars64.bat"),
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _strip_gcc_attributes(code: str) -> str:
    while "__attribute__" in code:
        new_code = re.sub(
            r"__attribute__\s*\(\((?:[^()]|\([^()]*\))*\)\)", "", code
        )
        if new_code == code:
            break
        code = new_code
    return code


def preprocess_header(hdr_path: pathlib.Path, active_defines: List[str]) -> str:
    raw = hdr_path.read_text(encoding="utf-8", errors="replace")
    stripped = re.sub(r"^\s*#\s*include\s*<[^>]+>.*$", "", raw, flags=re.MULTILINE)
    src = FAKE_PREAMBLE + stripped

    # 1. Try pcpp if available (pure Python, identical across all OSes).
    try:
        import io
        from pcpp import Preprocessor  # type: ignore

        pp = Preprocessor()
        for d in active_defines:
            pp.define(f"{d} 1")
        pp.parse(src, source=str(hdr_path))
        buf = io.StringIO()
        pp.write(buf)
        out = buf.getvalue()
        out = re.sub(r"^\s*#.*$", "", out, flags=re.MULTILINE)
        return _strip_gcc_attributes(out)
    except ImportError:
        pass

    # 2. Try gcc / clang if on PATH.
    for cc in ("gcc", "clang"):
        exe = shutil.which(cc)
        if exe:
            with tempfile.TemporaryDirectory() as td:
                inp = pathlib.Path(td) / "rtklib_in.h"
                inp.write_text(src, encoding="utf-8")
                args = [exe, "-E", "-P", "-undef", "-std=c99"] + [f"-D{d}=1" for d in active_defines] + [str(inp)]
                res = subprocess.run(args, capture_output=True, text=True)
                if res.returncode == 0:
                    return _strip_gcc_attributes(res.stdout)

    # 3. Try MSVC cl.exe /EP /u.
    cl_exe = shutil.which("cl")
    vcvars = _find_msvc_vcvars()
    if cl_exe or vcvars:
        with tempfile.TemporaryDirectory() as td:
            inp = pathlib.Path(td) / "rtklib_in.h"
            inp.write_text(src, encoding="utf-8")
            defs = " ".join(f"/D{d}=1" for d in active_defines)
            if cl_exe:
                res = subprocess.run(
                    [cl_exe, "/nologo", "/EP", "/u"] + [f"/D{d}=1" for d in active_defines] + [str(inp)],
                    capture_output=True,
                    text=True,
                )
            else:
                bat = pathlib.Path(td) / "run_pp.bat"
                bat.write_text(
                    f'@echo off\r\ncall "{vcvars}" >nul\r\ncl /nologo /EP /u {defs} "{inp}"\r\n',
                    encoding="utf-8",
                )
                res = subprocess.run([str(bat)], capture_output=True, text=True)
            if res.returncode == 0:
                return _strip_gcc_attributes(res.stdout)
            raise RuntimeError(f"MSVC preprocessing failed: {res.stderr}")

    raise RuntimeError(
        "No C preprocessor found. Install `pcpp` (`pip install pcpp`), gcc/clang, or MSVC BuildTools."
    )


# ---------------------------------------------------------------------------
# 4. Recursive AST Type Representation
# ---------------------------------------------------------------------------


class TypeInfo:
    def __init__(
        self,
        base: str,
        ptr_depth: int = 0,
        dims: Optional[List[str]] = None,
        is_const: bool = False,
        ptr_is_const: bool = False,
        is_func_ptr: bool = False,
        is_struct_tag: bool = False,
        is_unsigned: bool = False,
        raw_decl: Optional[c_ast.Node] = None,
    ):
        self.base = base
        self.ptr_depth = ptr_depth
        self.dims = dims if dims is not None else []
        self.is_const = is_const
        self.ptr_is_const = ptr_is_const
        self.is_func_ptr = is_func_ptr
        self.is_struct_tag = is_struct_tag
        self.is_unsigned = is_unsigned
        self.raw_decl = raw_decl

    def normalized_base(self) -> str:
        if self.is_struct_tag and self.base in STRUCT_TAG_ALIAS:
            return STRUCT_TAG_ALIAS[self.base]
        return self.base

    def is_numeric_scalar(self) -> bool:
        return self.normalized_base() in NUMERIC_SCALAR_TYPES

    def is_char(self) -> bool:
        return self.normalized_base() == "char"

    def is_void(self) -> bool:
        return self.normalized_base() == "void"

    def __repr__(self) -> str:
        c = "const " if self.is_const else ""
        p = "*" * self.ptr_depth
        d = "".join(f"[{x}]" for x in self.dims)
        return f"TypeInfo({c}{self.normalized_base()}{p}{d})"


def _normalize_id_type(names: List[str]) -> str:
    joined = " ".join(names)
    if joined == "unsigned char":
        return "unsigned char"
    if joined == "signed char":
        return "signed char"
    if joined == "long long int" or joined == "long long":
        return "long long"
    if joined == "unsigned long long int" or joined == "unsigned long long":
        return "unsigned long long"
    if joined == "short int":
        return "short"
    if joined == "unsigned short int":
        return "unsigned short"
    if joined == "long int":
        return "long"
    if joined == "unsigned long int":
        return "unsigned long"
    return joined


def parse_type_node(node: c_ast.Node) -> TypeInfo:
    """Recursively dissect a pycparser type AST node (outer-to-inner array dims)."""
    dims: List[str] = []
    ptr_depth = 0
    ptr_is_const = False
    cur = node

    while True:
        if isinstance(cur, c_ast.ArrayDecl):
            dim_expr = C_GEN.visit(cur.dim).strip() if cur.dim is not None else ""
            dims.append(dim_expr)
            cur = cur.type
        elif isinstance(cur, c_ast.PtrDecl):
            if ptr_depth == 0 and "const" in (cur.quals or []):
                ptr_is_const = True
            ptr_depth += 1
            cur = cur.type
        elif isinstance(cur, c_ast.FuncDecl):
            return TypeInfo("void", ptr_depth=ptr_depth, dims=dims, is_func_ptr=True, raw_decl=node)
        elif isinstance(cur, c_ast.TypeDecl):
            is_const = "const" in (cur.quals or [])
            inner = cur.type
            if isinstance(inner, c_ast.IdentifierType):
                base = _normalize_id_type(inner.names)
                return TypeInfo(
                    base=base,
                    ptr_depth=ptr_depth,
                    dims=dims,
                    is_const=is_const,
                    ptr_is_const=ptr_is_const,
                    is_unsigned=("unsigned" in inner.names),
                    raw_decl=node,
                )
            if isinstance(inner, c_ast.Struct):
                return TypeInfo(
                    base=inner.name or "",
                    ptr_depth=ptr_depth,
                    dims=dims,
                    is_const=is_const,
                    ptr_is_const=ptr_is_const,
                    is_struct_tag=True,
                    raw_decl=node,
                )
            if isinstance(inner, c_ast.Enum):
                return TypeInfo(
                    base="int",
                    ptr_depth=ptr_depth,
                    dims=dims,
                    is_const=is_const,
                    ptr_is_const=ptr_is_const,
                    raw_decl=node,
                )
            return TypeInfo("void", ptr_depth=ptr_depth, dims=dims, is_func_ptr=True, raw_decl=node)
        else:
            return TypeInfo("void", ptr_depth=ptr_depth, dims=dims, is_func_ptr=True, raw_decl=node)


# ---------------------------------------------------------------------------
# 5. Binding Emitter (C++ & .pyi)
# ---------------------------------------------------------------------------


def _safe_ident(name: str) -> str:
    if keyword.iskeyword(name) or name in ("None", "True", "False"):
        return name + "_"
    return name


def _py_alias_names(name: str) -> List[str]:
    """Return [name] normally, or [name, name + '_'] if name is a Python keyword."""
    if keyword.iskeyword(name):
        return [name, name + "_"]
    return [name]


def _eval_const_int_expr(expr: str) -> Optional[int]:
    if not expr:
        return None
    if re.match(r"^[\d\s+\-*/()]+$", expr):
        try:
            v = int(eval(expr, {"__builtins__": {}}, {}))
            return v if v > 0 else None
        except Exception:
            return None
    return None


def _gen_struct_release_hooks(structs: List[dict], funcs_by_name: Dict[str, dict]) -> str:
    struct_map = {s["name"]: s for s in structs}
    rtksvr_fields = {f["name"] for f in struct_map.get("rtksvr_t", {}).get("fields", [])}
    strsvrstop_const = (
        "strsvrstop" in funcs_by_name
        and len(funcs_by_name["strsvrstop"]["params"]) > 1
        and funcs_by_name["strsvrstop"]["params"][1]["type"].is_const
    )
    rtksvrstop_const = (
        "rtksvrstop" in funcs_by_name
        and len(funcs_by_name["rtksvrstop"]["params"]) > 1
        and funcs_by_name["rtksvrstop"]["params"][1]["type"].is_const
    )
    strsvr_cmd_t = "const char*" if strsvrstop_const else "char*"
    rtksvr_cmd_t = "const char*" if rtksvrstop_const else "char*"

    lines = [
        "// Specialized traits, release, deep-clone, and pre-C-call preparation hooks.",
        """template <typename ElemT>
inline void clone_counted_field(ElemT*& dst_ptr, int& dst_n, int& dst_nmax,
                                ElemT* const& src_ptr, int src_n, int src_nmax,
                                std::size_t fallback_c_cap = 0, std::size_t min_alloc = 0) {
    if (!src_ptr) {
        dst_ptr = nullptr;
        dst_n = 0;
        dst_nmax = 0;
        return;
    }
    std::size_t live = rtkbind::clamp_dynamic_len(src_ptr, src_n, src_nmax, fallback_c_cap);
    std::size_t cap = (std::max)({live, src_nmax > 0 ? static_cast<std::size_t>(src_nmax) : live, min_alloc});
    if (const auto* bi = rtkbind::find_borrow(reinterpret_cast<void**>(const_cast<ElemT**>(&src_ptr)))) {
        cap = (std::max)(bi->count, min_alloc);
        live = (std::min)(live, bi->count);
    }
    if (cap == 0) {
        dst_ptr = nullptr;
        dst_n = 0;
        dst_nmax = 0;
        return;
    }
    dst_ptr = rtkbind::clone_pod_buffer(src_ptr, live, cap);
    dst_n = static_cast<int>(live);
    dst_nmax = static_cast<int>(cap);
}""",
    ]

    def emit_trait(sname: str, has_owned: bool, copyable: bool):
        if sname not in struct_map:
            return
        ho = "true" if has_owned else "false"
        cp = "true" if copyable else "false"
        lines.append(
            f"template <> struct StructTraits<{sname}> {{ "
            f"static constexpr bool has_owned = {ho}; "
            f"static constexpr bool copyable = {cp}; }};"
        )

    copyable_owning = [
        "obs_t", "erp_t", "pcvs_t", "tle_t", "tec_t", "sbs_t",
        "nav_t", "solbuf_t", "solstatbuf_t", "rtk_t",
        "gis_poly_t", "gis_polygon_t", "rnxctr_t", "rtcm_t", "raw_t",
    ]
    noncopyable_owning = ["rtksvr_t", "strsvr_t", "stream_t", "strconv_t", "gis_t", "gisd_t"]

    for s in copyable_owning:
        emit_trait(s, True, True)
    for s in noncopyable_owning:
        emit_trait(s, True, False)

    # Simple single-buffer counted structs
    counted_specs = [
        ("obs_t", "obsd_t", "data", "MAXOBS"),
        ("erp_t", "erpd_t", "data", "0"),
        ("pcvs_t", "pcv_t", "pcv", "0"),
        ("tle_t", "tled_t", "data", "0"),
        ("sbs_t", "sbsmsg_t", "msgs", "0"),
        ("solbuf_t", "sol_t", "data", "0"),
        ("solstatbuf_t", "solstat_t", "data", "0"),
    ]
    for sname, etype, fname, fb_cap in counted_specs:
        if sname not in struct_map:
            continue
        lines.append(f"""template <> inline void release_struct_owned<{sname}>({sname}* p, py::handle owner) {{
    if (!p) return;
    rtkbind::release_field(p->{fname}, &p->n, &p->nmax, owner);
}}
template <> inline void clone_struct_owned<{sname}>({sname}* dst, const {sname}& src) {{
    *dst = src;
    clone_counted_field<{etype}>(dst->{fname}, dst->n, dst->nmax, src.{fname}, src.n, src.nmax, {fb_cap});
}}
template <> inline void prepare_struct_for_c<{sname}>({sname}* p, py::handle owner, bool will_realloc) {{
    if (!p) return;
    rtkbind::promote_if_borrowed(p->{fname}, p->n, &p->nmax, owner, {fb_cap}, 0, will_realloc);
}}
template <> inline void clamp_struct_counts<{sname}>({sname}* p) {{
    if (!p) return;
    rtkbind::clamp_field_count(p->{fname}, p->n, p->nmax, {fb_cap});
}}""")

    if "tec_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<tec_t>(tec_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_field(p->data, nullptr, nullptr, owner);
    rtkbind::release_field(p->rms, nullptr, nullptr, owner);
    p->ndata[0] = p->ndata[1] = p->ndata[2] = 0;
}
template <> inline void clone_struct_owned<tec_t>(tec_t* dst, const tec_t& src) {
    *dst = src;
    std::size_t ntot = (src.ndata[0] > 0 && src.ndata[1] > 0 && src.ndata[2] > 0)
                           ? static_cast<std::size_t>(src.ndata[0]) *
                             static_cast<std::size_t>(src.ndata[1]) *
                             static_cast<std::size_t>(src.ndata[2])
                           : 0;
    dst->data = rtkbind::clone_pod_buffer(src.data, ntot, ntot);
    dst->rms = rtkbind::clone_pod_buffer(src.rms, ntot, ntot);
}""")

    if "nav_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<nav_t>(nav_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_field(p->eph, &p->n, &p->nmax, owner);
    rtkbind::release_field(p->geph, &p->ng, &p->ngmax, owner);
    rtkbind::release_field(p->seph, &p->ns, &p->nsmax, owner);
    rtkbind::release_field(p->peph, &p->ne, &p->nemax, owner);
    rtkbind::release_field(p->pclk, &p->nc, &p->ncmax, owner);
    rtkbind::release_field(p->alm, &p->na, &p->namax, owner);
    rtkbind::release_tec_field(p->tec, p->nt, p->ntmax, owner);
    rtkbind::release_struct_owned(&p->erp, owner);
}
template <> inline void clone_struct_owned<nav_t>(nav_t* dst, const nav_t& src) {
    *dst = src;
    clone_counted_field<eph_t>(dst->eph, dst->n, dst->nmax, src.eph, src.n, src.nmax, MAXSAT * 4);
    clone_counted_field<geph_t>(dst->geph, dst->ng, dst->ngmax, src.geph, src.ng, src.ngmax, MAXPRNGLO * 2);
    clone_counted_field<seph_t>(dst->seph, dst->ns, dst->nsmax, src.seph, src.ns, src.nsmax, NSATSBS * 2);
    clone_counted_field<peph_t>(dst->peph, dst->ne, dst->nemax, src.peph, src.ne, src.nemax, 0);
    clone_counted_field<pclk_t>(dst->pclk, dst->nc, dst->ncmax, src.pclk, src.nc, src.ncmax, 0);
    clone_counted_field<alm_t>(dst->alm, dst->na, dst->namax, src.alm, src.na, src.namax, MAXSAT);
    clone_counted_field<tec_t>(dst->tec, dst->nt, dst->ntmax, src.tec, src.nt, src.ntmax, 0);
    if (dst->tec) {
        for (int i = 0; i < dst->nt; ++i) {
            rtkbind::clone_struct_owned(&dst->tec[i], src.tec[i]);
        }
    }
    rtkbind::clone_struct_owned(&dst->erp, src.erp);
}
template <> inline void prepare_struct_for_c<nav_t>(nav_t* p, py::handle owner, bool will_realloc) {
    if (!p) return;
    rtkbind::promote_if_borrowed(p->eph, p->n, &p->nmax, owner, MAXSAT * 4, 0, will_realloc);
    rtkbind::promote_if_borrowed(p->geph, p->ng, &p->ngmax, owner, MAXPRNGLO * 2, 0, will_realloc);
    rtkbind::promote_if_borrowed(p->seph, p->ns, &p->nsmax, owner, NSATSBS * 2, 0, will_realloc);
    rtkbind::promote_if_borrowed(p->peph, p->ne, &p->nemax, owner, 0, 0, will_realloc);
    rtkbind::promote_if_borrowed(p->pclk, p->nc, &p->ncmax, owner, 0, 0, will_realloc);
    rtkbind::promote_if_borrowed(p->alm, p->na, &p->namax, owner, MAXSAT, 0, will_realloc);
    rtkbind::promote_if_borrowed(p->tec, p->nt, &p->ntmax, owner, 0, 0, will_realloc);
    rtkbind::prepare_struct_for_c(&p->erp, owner, will_realloc);
}
template <> inline void clamp_struct_counts<nav_t>(nav_t* p) {
    if (!p) return;
    rtkbind::clamp_field_count(p->eph, p->n, p->nmax, MAXSAT * 4);
    rtkbind::clamp_field_count(p->geph, p->ng, p->ngmax, MAXPRNGLO * 2);
    rtkbind::clamp_field_count(p->seph, p->ns, p->nsmax, NSATSBS * 2);
    rtkbind::clamp_field_count(p->peph, p->ne, p->nemax, 0);
    rtkbind::clamp_field_count(p->pclk, p->nc, p->ncmax, 0);
    rtkbind::clamp_field_count(p->alm, p->na, p->namax, MAXSAT);
    rtkbind::clamp_field_count(p->tec, p->nt, p->ntmax, 0);
    rtkbind::clamp_struct_counts(&p->erp);
}""")

    if "rtk_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<rtk_t>(rtk_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_field(p->x, nullptr, nullptr, owner);
    rtkbind::release_field(p->P, nullptr, nullptr, owner);
    rtkbind::release_field(p->xa, nullptr, nullptr, owner);
    rtkbind::release_field(p->Pa, nullptr, nullptr, owner);
    p->nx = p->na = 0;
}
template <> inline void clone_struct_owned<rtk_t>(rtk_t* dst, const rtk_t& src) {
    *dst = src;
    std::size_t nx = src.nx > 0 ? static_cast<std::size_t>(src.nx) : 0;
    std::size_t na = src.na > 0 ? static_cast<std::size_t>(src.na) : 0;
    dst->x = rtkbind::clone_pod_buffer(src.x, nx, nx);
    dst->P = rtkbind::clone_pod_buffer(src.P, nx * nx, nx * nx);
    dst->xa = rtkbind::clone_pod_buffer(src.xa, na, na);
    dst->Pa = rtkbind::clone_pod_buffer(src.Pa, na * na, na * na);
}""")

    for gpoly in ("gis_poly_t", "gis_polygon_t"):
        if gpoly in struct_map:
            lines.append(f"""template <> inline void release_struct_owned<{gpoly}>({gpoly}* p, py::handle owner) {{
    if (!p) return;
    rtkbind::release_field(p->pos, &p->npnt, nullptr, owner);
}}
template <> inline void clone_struct_owned<{gpoly}>({gpoly}* dst, const {gpoly}& src) {{
    *dst = src;
    std::size_t np = src.npnt > 0 ? static_cast<std::size_t>(src.npnt) * 3 : 0;
    dst->pos = rtkbind::clone_pod_buffer(src.pos, np, np);
    if (!dst->pos) dst->npnt = 0;
}}""")

    if "rnxctr_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<rnxctr_t>(rnxctr_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_struct_owned(&p->obs, owner);
    rtkbind::release_struct_owned(&p->nav, owner);
}
template <> inline void clone_struct_owned<rnxctr_t>(rnxctr_t* dst, const rnxctr_t& src) {
    *dst = src;
    clone_counted_field<obsd_t>(dst->obs.data, dst->obs.n, dst->obs.nmax, src.obs.data, src.obs.n, src.obs.nmax, MAXOBS, src.obs.data ? MAXOBS : 0);
    rtkbind::clone_struct_owned(&dst->nav, src.nav);
}
template <> inline void prepare_struct_for_c<rnxctr_t>(rnxctr_t* p, py::handle owner, bool will_realloc) {
    if (!p) return;
    rtkbind::promote_if_borrowed(p->obs.data, p->obs.n, &p->obs.nmax, owner, MAXOBS, MAXOBS, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.eph, p->nav.n, &p->nav.nmax, owner, MAXSAT * 2, MAXSAT * 2, will_realloc);
    if (MAXPRNGLO > 0) rtkbind::promote_if_borrowed(p->nav.geph, p->nav.ng, &p->nav.ngmax, owner, MAXPRNGLO, MAXPRNGLO, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.seph, p->nav.ns, &p->nav.nsmax, owner, NSATSBS * 2, NSATSBS * 2, will_realloc);
}
template <> inline void clamp_struct_counts<rnxctr_t>(rnxctr_t* p) {
    if (!p) return;
    rtkbind::clamp_struct_counts(&p->obs);
    rtkbind::clamp_struct_counts(&p->nav);
}""")

    if "rtcm_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<rtcm_t>(rtcm_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_struct_owned(&p->obs, owner);
    rtkbind::release_struct_owned(&p->nav, owner);
    rtkbind::unbind_nonowning_field(p->dgps, owner);
}
template <> inline void clone_struct_owned<rtcm_t>(rtcm_t* dst, const rtcm_t& src) {
    *dst = src;
    clone_counted_field<obsd_t>(dst->obs.data, dst->obs.n, dst->obs.nmax, src.obs.data, src.obs.n, src.obs.nmax, MAXOBS, src.obs.data ? MAXOBS : 0);
    rtkbind::clone_struct_owned(&dst->nav, src.nav);
    dst->dgps = nullptr;
}
template <> inline void prepare_struct_for_c<rtcm_t>(rtcm_t* p, py::handle owner, bool will_realloc) {
    if (!p) return;
    rtkbind::promote_if_borrowed(p->obs.data, p->obs.n, &p->obs.nmax, owner, MAXOBS, MAXOBS, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.eph, p->nav.n, &p->nav.nmax, owner, MAXSAT * 2, MAXSAT * 2, will_realloc);
    if (MAXPRNGLO > 0) rtkbind::promote_if_borrowed(p->nav.geph, p->nav.ng, &p->nav.ngmax, owner, MAXPRNGLO, MAXPRNGLO, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.seph, p->nav.ns, &p->nav.nsmax, owner, 0, 0, will_realloc);
}
template <> inline void clamp_struct_counts<rtcm_t>(rtcm_t* p) {
    if (!p) return;
    rtkbind::clamp_struct_counts(&p->obs);
    rtkbind::clamp_struct_counts(&p->nav);
}""")

    if "raw_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<raw_t>(raw_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_struct_owned(&p->obs, owner);
    rtkbind::release_struct_owned(&p->obuf, owner);
    rtkbind::release_struct_owned(&p->nav, owner);
    if (p->rcv_data) {
        free_raw(p);
    }
}
template <> inline void clone_struct_owned<raw_t>(raw_t* dst, const raw_t& src) {
    if (src.rcv_data != nullptr) {
        throw py::type_error("raw_t with active receiver-dependent state cannot be copied");
    }
    *dst = src;
    clone_counted_field<obsd_t>(dst->obs.data, dst->obs.n, dst->obs.nmax, src.obs.data, src.obs.n, src.obs.nmax, MAXOBS, src.obs.data ? MAXOBS : 0);
    clone_counted_field<obsd_t>(dst->obuf.data, dst->obuf.n, dst->obuf.nmax, src.obuf.data, src.obuf.n, src.obuf.nmax, MAXOBS, src.obuf.data ? MAXOBS : 0);
    rtkbind::clone_struct_owned(&dst->nav, src.nav);
}
template <> inline void prepare_struct_for_c<raw_t>(raw_t* p, py::handle owner, bool will_realloc) {
    if (!p) return;
    rtkbind::promote_if_borrowed(p->obs.data, p->obs.n, &p->obs.nmax, owner, MAXOBS, MAXOBS, will_realloc);
    rtkbind::promote_if_borrowed(p->obuf.data, p->obuf.n, &p->obuf.nmax, owner, MAXOBS, MAXOBS, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.eph, p->nav.n, &p->nav.nmax, owner, MAXSAT * 2, MAXSAT * 2, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.alm, p->nav.na, &p->nav.namax, owner, MAXSAT, MAXSAT, will_realloc);
    rtkbind::promote_if_borrowed(p->nav.seph, p->nav.ns, &p->nav.nsmax, owner, NSATSBS * 2, NSATSBS * 2, will_realloc);
    if (MAXPRNGLO > 0) rtkbind::promote_if_borrowed(p->nav.geph, p->nav.ng, &p->nav.ngmax, owner, MAXPRNGLO, MAXPRNGLO, will_realloc);
}
template <> inline void clamp_struct_counts<raw_t>(raw_t* p) {
    if (!p) return;
    rtkbind::clamp_struct_counts(&p->obs);
    rtkbind::clamp_struct_counts(&p->obuf);
    rtkbind::clamp_struct_counts(&p->nav);
}""")

    if "stream_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<stream_t>(stream_t* p, py::handle) {
    if (!p) return;
    if (p->port != nullptr) {
        strclose(p);
    }
}""")

    if "strconv_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<strconv_t>(strconv_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::release_struct_owned(&p->rtcm, owner);
    rtkbind::release_struct_owned(&p->out, owner);
    rtkbind::release_struct_owned(&p->raw, owner);
}""")

    if "strsvr_t" in struct_map:
        lines.append(f"""template <> inline void release_struct_owned<strsvr_t>(strsvr_t* p, py::handle) {{
    if (!p) return;
    if (p->thread != 0) {{
        {strsvr_cmd_t} null_cmds[16] = {{nullptr}};
        if (PyGILState_Check()) {{
            py::gil_scoped_release nogil;
            strsvrstop(p, null_cmds);
        }} else {{
            strsvrstop(p, null_cmds);
        }}
        p->thread = 0;
    }}
    for (int i = 0; i < p->nstr && i < 16; ++i) {{
        if (p->stream[i].port != nullptr) strclose(&p->stream[i]);
        if (p->strlog[i].port != nullptr) strclose(&p->strlog[i]);
    }}
    if (p->buff) {{ std::free(p->buff); p->buff = nullptr; }}
    if (p->pbuf) {{ std::free(p->pbuf); p->pbuf = nullptr; }}
    for (int i = 0; i < 16; ++i) p->conv[i] = nullptr;
    rtkbind::forget_server(p);
}}""")

    if "rtksvr_t" in struct_map:
        pcvsr_line = "    rtkbind::release_struct_owned(&p->pcvsr, owner);\n" if "pcvsr" in rtksvr_fields else ""
        lines.append(f"""template <> inline void release_struct_owned<rtksvr_t>(rtksvr_t* p, py::handle owner) {{
    if (!p) return;
    if (p->thread != 0) {{
        {rtksvr_cmd_t} null_cmds[3] = {{nullptr, nullptr, nullptr}};
        if (PyGILState_Check()) {{
            py::gil_scoped_release nogil;
            rtksvrstop(p, null_cmds);
        }} else {{
            rtksvrstop(p, null_cmds);
        }}
        p->thread = 0;
    }}
    rtkbind::release_struct_owned(&p->nav, owner);
    for (int i = 0; i < 3; ++i) {{
        for (int j = 0; j < MAXOBSBUF; ++j) {{
            rtkbind::release_struct_owned(&p->obs[i][j], owner);
        }}
        rtkbind::release_struct_owned(&p->raw[i], owner);
        rtkbind::release_struct_owned(&p->rtcm[i], owner);
        if (p->buff[i]) {{ std::free(p->buff[i]); p->buff[i] = nullptr; }}
        if (p->pbuf[i]) {{ std::free(p->pbuf[i]); p->pbuf[i] = nullptr; }}
    }}
    for (int i = 0; i < 2; ++i) {{
        if (p->sbuf[i]) {{ std::free(p->sbuf[i]); p->sbuf[i] = nullptr; }}
    }}
    for (int i = 0; i < MAXSTRRTK; ++i) {{
        if (p->stream[i].port != nullptr) strclose(&p->stream[i]);
    }}
{pcvsr_line}    rtkbind::release_struct_owned(&p->rtk, owner);
    rtkbind::unbind_nonowning_field(p->moni, owner);
    rtkbind::forget_server(p);
}}""")

    if "gis_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<gis_t>(gis_t* p, py::handle) {
    if (!p) return;
    gis_free(p);
}""")

    if "gisd_t" in struct_map:
        lines.append("""template <> inline void release_struct_owned<gisd_t>(gisd_t* p, py::handle owner) {
    if (!p) return;
    rtkbind::unbind_nonowning_field(p->next, owner);
}""")

    return "\n".join(lines) + "\n\n"


# Buffer slots refer to completed copies published by the C worker.
SNAPSHOT_FIELDS = {
    ("strsvr_t", "buff"): ("server_bytes(&o, 0, 1)", "Optional[np.ndarray]"),
    ("strsvr_t", "pbuf"): ("server_bytes(&o, 3, 1)", "Optional[np.ndarray]"),
    ("strsvr_t", "conv"): ("server_converters(o)", "tuple[Optional[strconv_t], ...]"),
    ("rtksvr_t", "buff"): ("server_bytes(&o, 0, 3)", "tuple[Optional[np.ndarray], ...]"),
    ("rtksvr_t", "pbuf"): ("server_bytes(&o, 3, 3)", "tuple[Optional[np.ndarray], ...]"),
    ("rtksvr_t", "sbuf"): ("server_bytes(&o, 6, 2)", "tuple[Optional[np.ndarray], ...]"),
    ("gis_t", "data"): ("gis_layers(o)", "tuple[Optional[gisd_t], ...]"),
}

# These fields determine bounds or lifetime. Never give out a writable
# column that could bypass the corresponding property on an element.
MANAGED_FIELDS = {
    "rtk_t": {"nx", "na"},
    "strsvr_t": {"state", "nstr", "npb", "buffsize"},
    "rtksvr_t": {"state", "nb", "npb", "nsb", "buffsize"},
}


def _gen_carray_column_props(struct: dict, struct_names: Set[str]) -> Tuple[str, List[str]]:
    sname = struct["name"]
    lines: List[str] = []
    col_pyi: List[str] = []
    for fld in struct["fields"]:
        fname = fld["name"]
        ti: TypeInfo = fld["type"]
        if ti.is_func_ptr or ti.ptr_depth > 0:
            continue
        base = ti.normalized_base()
        if not ti.is_numeric_scalar() or base == "time_t":
            continue
        if len(ti.dims) <= 2:
            col_pyi.append(f"    @property\n    def {_safe_ident(fname)}(self) -> np.ndarray: ...")
        for py_fname in _py_alias_names(fname):
            if fname in MANAGED_FIELDS.get(sname, ()):
                lines.append(
                    f'        c.def_property_readonly("{py_fname}", [](py::object self) {{ '
                    f'return rtkbind::managed_column<{sname}>(self, "{py_fname}", {ti.dims[0] if ti.dims else 0}); }});'
                )
            elif len(ti.dims) == 0:
                lines.append(
                    f'        c.def_property_readonly("{py_fname}", [](py::object self) {{ '
                    f'return rtkbind::make_col_1d<{sname}, {base}>(self, self.cast<const rtkbind::CArray<{sname}>&>(), offsetof({sname}, {fname})); }});'
                )
            elif len(ti.dims) == 1:
                lines.append(
                    f'        c.def_property_readonly("{py_fname}", [](py::object self) {{ '
                    f'return rtkbind::make_col_2d<{sname}, {base}>(self, self.cast<const rtkbind::CArray<{sname}>&>(), offsetof({sname}, {fname}), {ti.dims[0]}); }});'
                )
            elif len(ti.dims) == 2:
                lines.append(
                    f'        c.def_property_readonly("{py_fname}", [](py::object self) {{ '
                    f'return rtkbind::make_col_3d<{sname}, {base}>(self, self.cast<const rtkbind::CArray<{sname}>&>(), offsetof({sname}, {fname}), {ti.dims[0]}, {ti.dims[1]}); }});'
                )
    return "\n".join(lines), col_pyi


def _gen_struct_binding(struct: dict, struct_names: Set[str]) -> Tuple[str, List[str]]:
    sname = struct["name"]
    pyi_lines = [f"class {sname}:"]
    pyi_lines.append("    def __init__(self) -> None: ...")
    pyi_lines.append(f"    def copy(self) -> {sname}: ...")
    pyi_lines.append("    @staticmethod")
    pyi_lines.append(f"    def array(length: int) -> Arr1D{sname}: ...")
    pyi_lines.append("    @property")
    pyi_lines.append(f"    def ptr(self) -> {sname}: ...")

    lines = [
        f'    py::class_<{sname}, std::unique_ptr<{sname}, rtkbind::StructDeleter<{sname}>>>(m, "{sname}", py::dynamic_attr(), py::module_local())',
        f"        .def(py::init([]() {{ return std::unique_ptr<{sname}, rtkbind::StructDeleter<{sname}>>(new {sname}{{}}); }}))",
        f'        .def("copy", [](const {sname}& o) {{ return rtkbind::copy_struct_unique<{sname}>(o); }})',
        f'        .def_static("array", [](py::ssize_t n) {{ return rtkbind::CArray<{sname}>(n); }}, py::arg("length"))',
        f'        .def_property_readonly("ptr", [](py::object self) {{ return self; }})',
    ]

    # Keep dynamic attributes used by ownership anchors, but reject shadow
    # assignments to C members deliberately omitted from the Python surface.
    skipped = [f["name"] for f in struct["fields"]
               if f["type"].is_func_ptr or f["name"] in ("lock", "thread")
               and sname in ("stream_t", "strsvr_t", "rtksvr_t")
               or (f["type"].ptr_depth and f["type"].is_void())]
    if skipped:
        condition = " || ".join(f'name == "{name}"' for name in skipped)
        lines.append(
            f'        .def("__setattr__", [](py::object self, py::str key, py::object val) {{\n'
            f'            const auto name = key.cast<std::string>();\n'
            f'            if ({condition}) throw py::attribute_error("{sname} does not expose native field " + name);\n'
            f'            if (PyObject_GenericSetAttr(self.ptr(), key.ptr(), val.ptr()) < 0) throw py::error_already_set();\n'
            f'        }})'
        )

    for fld in struct["fields"]:
        fname = fld["name"]
        ti: TypeInfo = fld["type"]
        base = ti.normalized_base()

        if ti.is_func_ptr:
            continue

        if (sname, fname) in SNAPSHOT_FIELDS:
            expr, annotation = SNAPSHOT_FIELDS[sname, fname]
            lines.append(f'        .def_property_readonly("{fname}", [](const {sname}& o) {{ return rtkbind::{expr}; }})')
            pyi_lines.append(f"    @property\n    def {fname}(self) -> {annotation}: ...")
            continue

        if fname in MANAGED_FIELDS.get(sname, ()):
            if ti.dims:
                slot = {"nb": 0, "npb": 3, "nsb": 6}[fname]
                getter = f'rtkbind::server_counts(&o, {slot}, {ti.dims[0]})'
            elif fname == "npb":
                getter = "rtkbind::server_count(&o, 3)"
            else:
                getter = f"o.{fname}"
            annotation = "np.ndarray" if ti.dims else "int"
            lines.append(f'        .def_property_readonly("{fname}", [](const {sname}& o) {{ return {getter}; }})')
            pyi_lines.append(f"    @property\n    def {fname}(self) -> {annotation}: ...")
            continue

        # 1. Dynamic struct array pointers (15 fields with clamped lazy view + borrow table + BufferLease)
        if (sname, fname) in DYNAMIC_STRUCT_FIELDS and ti.ptr_depth == 1:
            elem_t, cnt_expr, cap_expr, fb_cap = DYNAMIC_STRUCT_FIELDS[(sname, fname)]
            cap_arg = f"&o.{cap_expr.split('.', 1)[1]}" if cap_expr else "nullptr"
            cap_val_expr = cap_expr if cap_expr else "-1"
            cnt_arg = f"&o.{cnt_expr.split('.', 1)[1]}" if cnt_expr.startswith("o.") else "nullptr"
            lines.append(
                f'        .def_property("{fname}",\n'
                f'            py::cpp_function([](py::object self) {{\n'
                f'                auto& o = self.cast<{sname}&>();\n'
                f'                void** _key = reinterpret_cast<void**>(&o.{fname});\n'
                f'                auto _carray_owner = rtkbind::get_borrowed_backing_owner(_key);\n'
                f'                std::shared_ptr<void> _init_lease = (!o.{fname} || rtkbind::is_borrowed(_key))\n'
                f'                    ? nullptr\n'
                f'                    : std::static_pointer_cast<void>(rtkbind::acquire_lease(o.{fname}));\n'
                f'                py::object _view = py::cast(rtkbind::CArray<{elem_t}>::from_lazy(\n'
                f'                    [&o]() -> std::pair<{elem_t}*, std::size_t> {{\n'
                f'                        std::size_t _clamped = rtkbind::clamp_dynamic_len(o.{fname}, ({cnt_expr}), ({cap_val_expr}), static_cast<std::size_t>({fb_cap}));\n'
                f'                        return {{o.{fname}, _clamped}};\n'
                f'                    }},\n'
                f'                    _key,\n'
                f'                    0, -1, false, std::move(_carray_owner), std::move(_init_lease)));\n'
                f'                rtkbind::attach_root_owner(_view, self);\n'
                f'                return _view;\n'
                f'            }}, py::keep_alive<0, 1>()),\n'
                f'            py::cpp_function([](py::object self, py::object val) {{\n'
                f'                auto& o = self.cast<{sname}&>();\n'
                f'                rtkbind::set_dynamic_struct_field<{sname}, {elem_t}>(self, o.{fname}, {cnt_arg}, {cap_arg}, val);\n'
                f'            }}))'
            )
            pyi_lines.append(f"    {fname}: Arr1D{elem_t}")
            continue

        # 2. Known-dimension dynamic numeric pointers (rtk.x, rtk.P column-major, tec.data, etc.)
        if (sname, fname) in DYNAMIC_NUMERIC_FIELDS and ti.ptr_depth == 1:
            elem_t, kind, dims, readonly = DYNAMIC_NUMERIC_FIELDS[(sname, fname)]
            ro_str = "true" if readonly else "false"
            if kind == "1d":
                lines.append(
                    f'        .def_property_readonly("{fname}", [](py::object self) {{\n'
                    f'            auto& o = self.cast<{sname}&>();\n'
                    f'            return rtkbind::make_dyn_array_1d<{elem_t}>(const_cast<{elem_t}*>(o.{fname}), {dims[0]}, self, {ro_str});\n'
                    f'        }})'
                )
            elif kind == "2d_f":
                lines.append(
                    f'        .def_property_readonly("{fname}", [](py::object self) {{\n'
                    f'            auto& o = self.cast<{sname}&>();\n'
                    f'            return rtkbind::make_dyn_matrix_f<{elem_t}>(const_cast<{elem_t}*>(o.{fname}), {dims[0]}, {dims[1]}, self, {ro_str});\n'
                    f'        }})'
                )
            elif kind == "2d_c":
                lines.append(
                    f'        .def_property_readonly("{fname}", [](py::object self) {{\n'
                    f'            auto& o = self.cast<{sname}&>();\n'
                    f'            return rtkbind::make_dyn_matrix_c<{elem_t}>(const_cast<{elem_t}*>(o.{fname}), {dims[0]}, {dims[1]}, self, {ro_str});\n'
                    f'        }})'
                )
            elif kind == "3d_f":
                lines.append(
                    f'        .def_property_readonly("{fname}", [](py::object self) {{\n'
                    f'            auto& o = self.cast<{sname}&>();\n'
                    f'            return rtkbind::make_dyn_array_3d_f<{elem_t}>(const_cast<{elem_t}*>(o.{fname}), {dims[0]}, {dims[1]}, {dims[2]}, self, {ro_str});\n'
                    f'        }})'
                )
            pyi_lines.append(f"    @property\n    def {fname}(self) -> Optional[np.ndarray]: ...")
            continue

        # 3. const char* field (e.g., opt_t::name, opt_t::comment)
        if ti.ptr_depth == 1 and len(ti.dims) == 0 and ti.is_char() and ti.is_const:
            lines.append(
                f'        .def_property_readonly("{fname}", [](const {sname}& o) -> py::object {{\n'
                f'            return o.{fname} ? py::object(py::str(o.{fname})) : py::none();\n'
                f'        }})'
            )
            pyi_lines.append(f"    @property\n    def {fname}(self) -> Optional[str]: ...")
            continue

        # 4. Single struct pointer field (self-ref gisd_t::next, rtksvr_t::moni)
        if ti.ptr_depth == 1 and len(ti.dims) == 0 and base in struct_names:
            lines.append(
                f'        .def_property("{fname}",\n'
                f'            py::cpp_function([]({sname}& o) -> {base}* {{ return o.{fname}; }}, py::return_value_policy::reference_internal, py::keep_alive<0, 1>()),\n'
                f'            py::cpp_function([](py::object self, py::object val) {{\n'
                f'                auto& o = self.cast<{sname}&>();\n'
                f'                void** _key = reinterpret_cast<void**>(&o.{fname});\n'
                f'                if (val.is_none()) {{\n'
                f'                    o.{fname} = nullptr;\n'
                f'                    rtkbind::unregister_borrow(_key);\n'
                f'                    rtkbind::clear_borrow_py_anchor(self, _key);\n'
                f'                }} else {{\n'
                f'                    o.{fname} = &val.cast<{base}&>();\n'
                f'                    rtkbind::register_borrow(_key, o.{fname}, 1);\n'
                f'                    rtkbind::set_borrow_py_anchor(self, _key, val);\n'
                f'                }}\n'
                f'            }}))'
            )
            pyi_lines.append(f"    {fname}: Optional[{base}]")
            continue

        # 5. Skip opaque void* / unknown raw pointers & pointer arrays
        if ti.ptr_depth > 0:
            continue

        # 6. Fixed-size char arrays
        if ti.is_char() and len(ti.dims) == 1:
            d0 = ti.dims[0]
            lines.append(
                f'        .def_property("{fname}",\n'
                f'            [](const {sname}& o) {{ return rtkbind::fixed_cstr(o.{fname}, {d0}); }},\n'
                f'            []({sname}& o, const std::string& v) {{ rtkbind::set_fixed_cstr(o.{fname}, {d0}, v); }})'
            )
            pyi_lines.append(f"    {fname}: str")
            continue

        if ti.is_char() and len(ti.dims) == 2:
            d0, d1 = ti.dims[0], ti.dims[1]
            lines.append(
                f'        .def_property_readonly("{fname}", py::cpp_function([]({sname}& o) {{\n'
                f'            return rtkbind::CharMatrixView(&o.{fname}[0][0], {d0}, {d1});\n'
                f'        }}, py::keep_alive<0, 1>()))'
            )
            pyi_lines.append(f"    @property\n    def {fname}(self) -> CharMatrixView: ...")
            continue

        if ti.is_char() and len(ti.dims) == 3:
            d0, d1, d2 = ti.dims[0], ti.dims[1], ti.dims[2]
            lines.append(
                f'        .def_property_readonly("{fname}", [](const {sname}& o) {{\n'
                f'            py::list outer;\n'
                f'            for (int _i = 0; _i < ({d0}); ++_i) {{\n'
                f'                py::list inner;\n'
                f'                for (int _j = 0; _j < ({d1}); ++_j) {{\n'
                f'                    inner.append(rtkbind::fixed_cstr(o.{fname}[_i][_j], {d2}));\n'
                f'                }}\n'
                f'                outer.append(inner);\n'
                f'            }}\n'
                f'            return outer;\n'
                f'        }})'
            )
            pyi_lines.append(f"    @property\n    def {fname}(self) -> list[list[str]]: ...")
            continue

        # 7. Fixed-size numeric arrays (1D-4D) -> zero-copy NumPy view with root owner as base!
        if ti.is_numeric_scalar() and len(ti.dims) >= 1:
            shape_list = ", ".join(f"static_cast<py::ssize_t>({d})" for d in ti.dims)
            total_expr = " * ".join(f"static_cast<std::size_t>({d})" for d in ti.dims)
            ptr_expr = f"o.{fname}" + "[0]" * (len(ti.dims) - 1)
            for py_fname in _py_alias_names(fname):
                lines.append(
                    f'        .def_property("{py_fname}",\n'
                    f'            [](py::object self) {{\n'
                    f'                auto& o = self.cast<{sname}&>();\n'
                    f'                py::object _root = rtkbind::root_owner_of(self);\n'
                    f'                return rtkbind::make_array_c<{base}>({{{shape_list}}}, {ptr_expr}, _root.is_none() ? py::handle(self) : py::handle(_root));\n'
                    f'            }},\n'
                    f'            []({sname}& o, py::handle val) {{\n'
                    f'                rtkbind::copy_into_fixed_numeric<{base}>({ptr_expr}, {total_expr}, val);\n'
                    f'            }})'
                )
            pyi_lines.append(f"    {_safe_ident(fname)}: np.ndarray")
            continue

        # 8. Fixed-size 1D struct array -> CArray<T> non-owning view with keep_alive + root owner
        if base in struct_names and len(ti.dims) == 1:
            d0 = ti.dims[0]
            lines.append(
                f'        .def_property_readonly("{fname}", py::cpp_function([](py::object self) {{\n'
                f'            auto& o = self.cast<{sname}&>();\n'
                f'            py::object _v = py::cast(rtkbind::CArray<{base}>::from_raw(o.{fname}, static_cast<std::size_t>({d0})));\n'
                f'            rtkbind::attach_root_owner(_v, self);\n'
                f'            return _v;\n'
                f'        }}, py::keep_alive<0, 1>()))'
            )
            pyi_lines.append(f"    @property\n    def {fname}(self) -> Arr1D{base}: ...")
            continue

        # 9. Fixed-size 2D struct array -> CArray2D<T> non-owning view with keep_alive + root owner
        if base in struct_names and len(ti.dims) == 2:
            d0, d1 = ti.dims[0], ti.dims[1]
            lines.append(
                f'        .def_property_readonly("{fname}", py::cpp_function([](py::object self) {{\n'
                f'            auto& o = self.cast<{sname}&>();\n'
                f'            py::object _v = py::cast(rtkbind::CArray2D<{base}>::from_raw(&o.{fname}[0][0], static_cast<std::size_t>({d0}), static_cast<std::size_t>({d1})));\n'
                f'            rtkbind::attach_root_owner(_v, self);\n'
                f'            return _v;\n'
                f'        }}, py::keep_alive<0, 1>()))'
            )
            pyi_lines.append(f"    @property\n    def {fname}(self) -> Arr2D{base}: ...")
            continue

        # 10. Scalar field or nested struct value field (skip lock/thread)
        if base in ("pthread_t", "pthread_mutex_t", "rtklib_thread_t", "rtklib_lock_t"):
            continue

        if len(ti.dims) == 0:
            safe_f = _safe_ident(fname)
            if base in struct_names:
                # Nested struct value field: attach _root_owner on read, deep assign_struct on write!
                for py_fname in _py_alias_names(fname):
                    lines.append(
                        f'        .def_property("{py_fname}",\n'
                        f'            py::cpp_function([](py::object self) {{\n'
                        f'                auto& o = self.cast<{sname}&>();\n'
                        f'                py::object _child = py::cast(&o.{fname}, py::return_value_policy::reference);\n'
                        f'                rtkbind::attach_root_owner(_child, self);\n'
                        f'                return _child;\n'
                        f'            }}, py::keep_alive<0, 1>()),\n'
                        f'            py::cpp_function([](py::object self, const {base}& v) {{\n'
                        f'                auto& o = self.cast<{sname}&>();\n'
                        f'                rtkbind::assign_struct(o.{fname}, v, self);\n'
                        f'            }}))'
                    )
                pyi_lines.append(f"    {safe_f}: {base}")
            else:
                for py_fname in _py_alias_names(fname):
                    lines.append(f'        .def_readwrite("{py_fname}", &{sname}::{fname})')
                if ti.is_char():
                    pyi_lines.append(f"    {safe_f}: int")
                else:
                    pyi_lines.append(f"    {safe_f}: {NUMERIC_TO_NP.get(base, 'Any')}")

    lines[-1] += ";"
    return "\n".join(lines) + "\n\n", pyi_lines


def _gen_custom_free_wrappers(funcs_by_name: Dict[str, dict]) -> Tuple[str, List[str]]:
    defs: List[str] = []
    pyi: List[str] = []

    if "freeobs" in funcs_by_name:
        defs.append(
            """    m.def("freeobs", [](py::object obs_obj) {
        obs_t* obs = rtkbind::extract_struct_ptr<obs_t>(obs_obj, "obs", true, 1);
        if (!obs) return;
        rtkbind::release_struct_owned(obs, obs_obj);
    }, py::arg("obs"));"""
        )
        pyi.append("def freeobs(obs: Optional[obs_t]) -> None: ...")

    if "freenav" in funcs_by_name:
        defs.append(
            """    m.def("freenav", [](py::object nav_obj, int opt) {
        nav_t* nav = rtkbind::extract_struct_ptr<nav_t>(nav_obj, "nav", true, 1);
        if (!nav) return;
        if (opt & 0x01) rtkbind::release_field(nav->eph, &nav->n, &nav->nmax, nav_obj);
        if (opt & 0x02) rtkbind::release_field(nav->geph, &nav->ng, &nav->ngmax, nav_obj);
        if (opt & 0x04) rtkbind::release_field(nav->seph, &nav->ns, &nav->nsmax, nav_obj);
        if (opt & 0x08) rtkbind::release_field(nav->peph, &nav->ne, &nav->nemax, nav_obj);
        if (opt & 0x10) rtkbind::release_field(nav->pclk, &nav->nc, &nav->ncmax, nav_obj);
        if (opt & 0x20) rtkbind::release_field(nav->alm, &nav->na, &nav->namax, nav_obj);
        if (opt & 0x40) rtkbind::release_tec_field(nav->tec, nav->nt, nav->ntmax, nav_obj);
    }, py::arg("nav"), py::arg("opt"));"""
        )
        pyi.append("def freenav(nav: Optional[nav_t], opt: int) -> None: ...")

    if "freesolbuf" in funcs_by_name:
        defs.append(
            """    m.def("freesolbuf", [](py::object sb_obj) {
        solbuf_t* sb = rtkbind::extract_struct_ptr<solbuf_t>(sb_obj, "solbuf", true, 1);
        if (!sb) return;
        rtkbind::release_struct_owned(sb, sb_obj);
    }, py::arg("solbuf"));"""
        )
        pyi.append("def freesolbuf(solbuf: Optional[solbuf_t]) -> None: ...")

    if "freesolstatbuf" in funcs_by_name:
        defs.append(
            """    m.def("freesolstatbuf", [](py::object sb_obj) {
        solstatbuf_t* sb = rtkbind::extract_struct_ptr<solstatbuf_t>(sb_obj, "statbuf", true, 1);
        if (!sb) return;
        rtkbind::release_struct_owned(sb, sb_obj);
    }, py::arg("statbuf"));"""
        )
        pyi.append("def freesolstatbuf(statbuf: Optional[solstatbuf_t]) -> None: ...")

    if "rtkfree" in funcs_by_name:
        defs.append(
            """    m.def("rtkfree", [](py::object rtk_obj) {
        rtk_t* rtk = rtkbind::extract_struct_ptr<rtk_t>(rtk_obj, "rtk", true, 1);
        if (!rtk) return;
        rtkbind::release_struct_owned(rtk, rtk_obj);
    }, py::arg("rtk"));"""
        )
        pyi.append("def rtkfree(rtk: Optional[rtk_t]) -> None: ...")

    if "rtksvrfree" in funcs_by_name:
        defs.append(
            """    m.def("rtksvrfree", [](py::object svr_obj) {
        rtksvr_t* svr = rtkbind::extract_struct_ptr<rtksvr_t>(svr_obj, "svr", true, 1);
        if (!svr) return;
        rtkbind::release_struct_owned(svr, svr_obj);
    }, py::arg("svr"));"""
        )
        pyi.append("def rtksvrfree(svr: Optional[rtksvr_t]) -> None: ...")

    if "free_raw" in funcs_by_name:
        defs.append(
            """    m.def("free_raw", [](py::object raw_obj) {
        raw_t* raw = rtkbind::extract_struct_ptr<raw_t>(raw_obj, "raw", true, 1);
        if (!raw) return;
        rtkbind::release_struct_owned(raw, raw_obj);
    }, py::arg("raw"));"""
        )
        pyi.append("def free_raw(raw: Optional[raw_t]) -> None: ...")

    if "free_rnxctr" in funcs_by_name:
        defs.append(
            """    m.def("free_rnxctr", [](py::object rnx_obj) {
        rnxctr_t* rnx = rtkbind::extract_struct_ptr<rnxctr_t>(rnx_obj, "rnx", true, 1);
        if (!rnx) return;
        rtkbind::release_struct_owned(rnx, rnx_obj);
    }, py::arg("rnx"));"""
        )
        pyi.append("def free_rnxctr(rnx: Optional[rnxctr_t]) -> None: ...")

    if "free_rtcm" in funcs_by_name:
        defs.append(
            """    m.def("free_rtcm", [](py::object rtcm_obj) {
        rtcm_t* rtcm = rtkbind::extract_struct_ptr<rtcm_t>(rtcm_obj, "rtcm", true, 1);
        if (!rtcm) return;
        rtkbind::release_struct_owned(rtcm, rtcm_obj);
    }, py::arg("rtcm"));"""
        )
        pyi.append("def free_rtcm(rtcm: Optional[rtcm_t]) -> None: ...")

    if "free_pcvs" in funcs_by_name:
        defs.append(
            """    m.def("free_pcvs", [](py::object pcvs_obj) {
        pcvs_t* pcvs = rtkbind::extract_struct_ptr<pcvs_t>(pcvs_obj, "pcvs", true, 1);
        if (!pcvs) return;
        rtkbind::release_struct_owned(pcvs, pcvs_obj);
    }, py::arg("pcvs"));"""
        )
        pyi.append("def free_pcvs(pcvs: Optional[pcvs_t]) -> None: ...")

    if "gis_free" in funcs_by_name:
        defs.append(
            """    m.def("gis_free", [](py::object gis_obj) {
        gis_t* gis = rtkbind::extract_struct_ptr<gis_t>(gis_obj, "gis", true, 1);
        if (!gis) return;
        rtkbind::release_struct_owned(gis, gis_obj);
    }, py::arg("gis"));"""
        )
        pyi.append("def gis_free(gis: Optional[gis_t]) -> None: ...")

    if "strconvnew" in funcs_by_name:
        defs.append(
            """    m.def("strconvnew", [](int itype, int otype, py::object msgs_obj, int staid, int stasel, py::object opt_obj)
        -> std::unique_ptr<strconv_t, rtkbind::StructDeleter<strconv_t>> {
        rtkbind::ConstBuf<char> msgs(msgs_obj, "msgs", false);
        rtkbind::ConstBuf<char> opt(opt_obj, "opt", true);
        strconv_t* raw = ::strconvnew(itype, otype, msgs.get(), staid, stasel, opt.get() ? opt.get() : "");
        if (!raw) return nullptr;
        std::unique_ptr<strconv_t, rtkbind::StructDeleter<strconv_t>> out(new strconv_t(*raw));
        std::free(raw);
        // Upstream strconvnew uses raw malloc() without zeroing nav fields untouched by init_rtcm/init_raw.
        auto zero_uninit_nav = [](nav_t& n, bool keep_alm, bool keep_seph) {
            if (!keep_seph) { n.seph = nullptr; n.ns = n.nsmax = 0; }
            n.peph = nullptr; n.ne = n.nemax = 0;
            n.pclk = nullptr; n.nc = n.ncmax = 0;
            if (!keep_alm) { n.alm = nullptr; n.na = n.namax = 0; }
            n.tec = nullptr; n.nt = n.ntmax = 0;
            n.erp.data = nullptr; n.erp.n = n.erp.nmax = 0;
        };
        zero_uninit_nav(out->rtcm.nav, false, false);
        zero_uninit_nav(out->out.nav, false, false);
        zero_uninit_nav(out->raw.nav, true, true);
        return out;
    }, py::arg("itype"), py::arg("otype"), py::arg("msgs"), py::arg("staid"), py::arg("stasel"), py::arg("opt"));"""
        )
        pyi.append("def strconvnew(itype: int, otype: int, msgs: str, staid: int, stasel: int, opt: Optional[str]) -> Optional[strconv_t]: ...")

    if "strconvfree" in funcs_by_name:
        defs.append(
            """    m.def("strconvfree", [](py::object conv_obj) {
        strconv_t* conv = rtkbind::extract_struct_ptr<strconv_t>(conv_obj, "conv", true, 1);
        if (!conv) return;
        if (rtkbind::converter_busy(conv)) throw py::value_error("Stop the stream server before freeing its converter");
        rtkbind::release_struct_owned(conv, conv_obj);
    }, py::arg("conv"));"""
        )
        pyi.append("def strconvfree(conv: Optional[strconv_t]) -> None: ...")

    return "\n".join(defs) + "\n", pyi


def _param_min_size_expr(fname: str, pname: str, ti: TypeInfo) -> str:
    if (fname, pname) in MIN_SIZE_RULES:
        return MIN_SIZE_RULES[(fname, pname)]
    # Automatic fixed-size C array parameter size (e.g. `int sat[MAXSAT]`, `double odisp[2][11][3]`)
    if len(ti.dims) >= 1 and all(d for d in ti.dims):
        return " * ".join(f"static_cast<std::size_t>({d})" for d in ti.dims)
    return "0"


def _gen_func_binding(
    fn: dict,
    struct_names: Set[str],
    heap_mutators: Set[str],
) -> Tuple[Optional[str], List[str], Optional[str]]:
    """Return (cpp_code, pyi_lines, skip_reason)."""
    fname = fn["name"]
    ret_ti: TypeInfo = fn["ret"]
    params: List[dict] = fn["params"]
    fn_may_realloc = fname in heap_mutators

    if fn["is_varargs"]:
        return None, [], "varargs"

    if ret_ti.is_func_ptr:
        return None, [], "func_ptr return"
    if ret_ti.ptr_depth > 1:
        return None, [], "double-pointer return"
    if ret_ti.ptr_depth == 1 and ret_ti.normalized_base() == "void":
        return None, [], "void* return"
    if ret_ti.ptr_depth == 1 and ret_ti.normalized_base() == "FILE":
        return None, [], "FILE* return"

    # Special heap-allocating matrix helpers (mat/imat/zeros/eye)
    if fname in HEAP_ARRAY_RETURNS:
        elem_t, kind, dims = HEAP_ARRAY_RETURNS[fname]
        py_name = "_rtk_zeros" if fname == "zeros" else fname
        param_sig = ", ".join(f"{p['type'].normalized_base()} {p['name']}" for p in params)
        if kind == "2d_f" and len(dims) == 2:
            d0, d1 = dims
            code = (
                f'    m.def("{py_name}", []({param_sig}) -> py::object {{\n'
                f'        if ({d0} <= 0 || {d1} <= 0) return py::none();\n'
                f'        rtkbind::check_matrix_extent({d0}, {d1});\n'
                f'        {elem_t}* _p = {fname}({", ".join(p["name"] for p in params)});\n'
                f'        if (!_p) return py::none();\n'
                f'        py::capsule _free_cap(_p, std::free);\n'
                f'        return rtkbind::make_array_f<{elem_t}>({{static_cast<py::ssize_t>({d0}), static_cast<py::ssize_t>({d1})}}, _p, _free_cap);\n'
                f'    }});'
            )
            pyi_sig = ", ".join(f"{p['name']}: int" for p in params)
            return code, [f"def {py_name}({pyi_sig}) -> Optional[np.ndarray]: ..."], None

    has_file_idx: List[int] = []
    for idx, p in enumerate(params):
        ti: TypeInfo = p["type"]
        if ti.is_func_ptr:
            return None, [], "func_ptr param"
        if ti.ptr_depth > 2:
            return None, [], "triple+ pointer param"
        if ti.normalized_base() == "void" and ti.ptr_depth > 0:
            return None, [], "void* param"
        if ti.normalized_base() == "FILE" and ti.ptr_depth == 1:
            has_file_idx.append(idx)
        elif ti.ptr_depth == 2 and not (ti.is_char() or ti.is_numeric_scalar() or ti.normalized_base() in struct_names):
            return None, [], f"unsupported ** param ({ti})"
        elif ti.ptr_depth == 1 and len(ti.dims) >= 1 and not (ti.is_char() or ti.is_numeric_scalar() or ti.normalized_base() in struct_names):
            return None, [], f"unsupported array-of-ptr param ({ti})"

    def build_overload(file_as_path: bool) -> Tuple[str, str]:
        sig_parts: List[str] = []
        scalar_checked_lines: List[str] = []
        extract_lines: List[str] = []
        post_extract_lines: List[str] = []
        call_args: List[str] = []
        py_args_meta: List[str] = []
        pyi_parts: List[str] = []
        struct_ptr_vars: List[Tuple[int, str, str, TypeInfo]] = []

        if fname in ("pntpos", "pppos", "satposs", "rtkpos"):
            count = "nobs" if fname == "rtkpos" else "n"
            limit = "2 * MAXOBS" if fname in ("satposs", "rtkpos") else "MAXOBS"
            scalar_checked_lines.append(
                f'        if ({count} <= 0 || {count} > {limit}) throw py::value_error("Invalid observation count for {fname}");'
            )
            obs_idx = next(i for i, p in enumerate(params) if p["name"] == "obs")
            check_rcv = "true" if fname == "rtkpos" else "false"
            post_extract_lines.append(f"        rtkbind::check_observations(_sp_{obs_idx}, {count}, {check_rcv});")
        if fname == "postpos":
            scalar_checked_lines.append('        if (n <= 0 || n > 1000) throw py::value_error("Expected 1 to 1000 input files");')
        if fname in ("readsol", "readsolt", "readsolstat", "readsolstatt"):
            scalar_checked_lines.append('        if (nfile < 0) throw py::value_error("Negative file count");')
        if fname in ("satpos", "peph2pos", "sbssatcorr", "code2bias"):
            scalar_checked_lines.append('        if (sat < 1 || sat > MAXSAT) throw py::value_error("Invalid satellite number");')
        if fname == "code2bias":
            # demo5 indexes a MAXCODE-wide table by code, then an NFREQ axis.
            scalar_checked_lines.append('        if (code <= 0 || code >= MAXCODE || code2idx(sys, code) >= NFREQ) return 0.0;')
        # Check only the products actually indexed by this function.
        shapes = {
            "matcpy": ("nm",), "matinv": ("nn",), "smoother": ("nn",),
            "solve": ("nn", "nm"), "lsq": ("nn", "nm"), "filter": ("nn", "nm", "mm"),
            "lambda": ("nn", "nm"), "lambda_search": ("nn", "nm"), "lambda_reduction": ("nn",),
            **{fn: ("nm", "mk", "nk") for fn in ("matmul", "matmulp", "matmulm")},
        }.get(fname, ())
        for rows, cols in shapes:
            scalar_checked_lines.append(f"        rtkbind::check_matrix_extent({rows}, {cols});")

        for idx, p in enumerate(params):
            raw_pname = p["name"] or f"arg{idx}"
            pname = _safe_ident(raw_pname)
            ti: TypeInfo = p["type"]
            base = ti.normalized_base()
            is_ptr_like = (ti.ptr_depth > 0) or (len(ti.dims) > 0)
            eff_ptr_depth = ti.ptr_depth + (1 if len(ti.dims) > 0 else 0)
            allow_none = raw_pname in NULLABLE_PARAMS.get(fname, set())
            allow_none_cpp = "true" if allow_none else "false"
            min_sz_expr = _param_min_size_expr(fname, raw_pname, ti)
            if allow_none and ti.is_char() and eff_ptr_depth == 1 and (
                (fname in ("readrnx", "readrnxt") and pname == "opt") or
                (fname in ("postpos", "reppath", "reppaths") and pname in ("rov", "base"))
            ):
                extract_lines.append(f'        if ({pname}.is_none()) {pname} = py::str("");')

            # FILE* parameter
            if base == "FILE" and ti.ptr_depth == 1:
                if file_as_path:
                    sig_parts.append(f"py::object {pname}_path, const std::string& {pname}_mode")
                    extract_lines.append(f"        rtkbind::FileWrapper _fw_{idx}({pname}_path, {pname}_mode.c_str());")
                    call_args.append(f"_fw_{idx}.get()")
                    py_args_meta.append(f'py::arg("{pname}_path"), py::arg("{pname}_mode")')
                    pyi_parts.append(f"{pname}_path: _Path, {pname}_mode: str")
                else:
                    if allow_none:
                        sig_parts.append(f"py::object {pname}")
                        extract_lines.append(
                            f"        FILE* _fp_{idx} = {pname}.is_none() ? nullptr : {pname}.cast<rtkbind::FileWrapper&>().get();"
                        )
                        call_args.append(f"_fp_{idx}")
                        pyi_parts.append(f"{pname}: Optional[FileWrapper]")
                    else:
                        sig_parts.append(f"rtkbind::FileWrapper& {pname}")
                        call_args.append(f"{pname}.get()")
                        pyi_parts.append(f"{pname}: FileWrapper")
                    py_args_meta.append(f'py::arg("{pname}")')
                continue

            # Double-pointer or array-of-pointers (`char **`, `const char *[]`, `double **`, `Struct **`)
            if ti.ptr_depth >= 2 or (ti.ptr_depth == 1 and len(ti.dims) >= 1):
                null_pad = NULL_PAD_ARRAY_PARAMS.get((fname, raw_pname), 0)
                if ti.is_char():
                    if fname in ("expath", "reppaths") and idx == 1:
                        sig_parts.append(f"py::object {pname}")
                        extract_lines.append(f"        rtkbind::PathResults results({pname}, nmax);")
                        call_args.append("results.get()")
                        pyi_parts.append(f"{pname}: list[str]")
                        py_args_meta.append(f'py::arg("{pname}")')
                        continue
                    norm_flag = "true" if raw_pname in WIN_NORM_PATH_PARAMS.get(fname, set()) else "false"
                    sig_parts.append(f"py::object {pname}")
                    if ti.is_const:
                        extract_lines.append(
                            f'        rtkbind::ConstCharPtrArray _cp_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr}, {norm_flag}, {null_pad});'
                        )
                        call_args.append(f"_cp_{idx}.get()")
                    else:
                        extract_lines.append(
                            f'        rtkbind::MutCharPtrArray _cp_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr}, {norm_flag}, {null_pad});'
                        )
                        call_args.append(f"_cp_{idx}.get()")
                    items = "Sequence[_Path]" if norm_flag == "true" else "list[str]"
                    pyi_parts.append(f"{pname}: Optional[{items}]" if allow_none else f"{pname}: {items}")
                elif base in struct_names:
                    sig_parts.append(f"py::object {pname}")
                    extract_lines.append(
                        f'        rtkbind::StructPtrArray<{base}> _spa_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr}, {null_pad});'
                    )
                    call_args.append(f"_spa_{idx}.get()")
                    pyi_parts.append(f"{pname}: Optional[Union[list[Optional[{base}]], Arr1D{base}]]")
                else:
                    sig_parts.append(f"py::object {pname}")
                    extract_lines.append(
                        f'        rtkbind::PtrPtrArray<{base}> _pp_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr});'
                    )
                    call_args.append(f"_pp_{idx}.get()")
                    pyi_parts.append(f"{pname}: Optional[list[list[{NUMERIC_TO_NP.get(base, 'Any')}]]]")
                py_args_meta.append(f'py::arg("{pname}")')
                continue

            # Multi-dim fixed array param (e.g., `double odisp[2][11][3]`)
            if ti.ptr_depth == 0 and len(ti.dims) >= 2 and ti.is_numeric_scalar():
                inner_dims = "".join(f"[{d}]" for d in ti.dims[1:])
                sig_parts.append(f"py::object {pname}")
                if ti.is_const:
                    extract_lines.append(
                        f'        rtkbind::ConstBuf<{base}> _buf_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr});'
                    )
                    call_args.append(f"reinterpret_cast<const {base}(*){inner_dims}>(const_cast<{base}*>(_buf_{idx}.get()))")
                else:
                    extract_lines.append(
                        f'        rtkbind::MutBuf<{base}> _buf_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr});'
                    )
                    call_args.append(f"reinterpret_cast<{base}(*){inner_dims}>(_buf_{idx}.get())")
                py_args_meta.append(f'py::arg("{pname}")')
                pyi_parts.append(f"{pname}: Optional[np.ndarray]" if allow_none else f"{pname}: np.ndarray")
                continue

            # Single pointer or 1D array param
            if is_ptr_like and eff_ptr_depth == 1:
                if base in struct_names:
                    struct_min = min_sz_expr if (fname, raw_pname) in MIN_SIZE_RULES or len(ti.dims) >= 1 else "1"
                    sig_parts.append(f"py::object {pname}")
                    extract_lines.append(
                        f'        {base}* _sp_{idx} = rtkbind::extract_struct_ptr<{base}>({pname}, "{pname}", {allow_none_cpp}, {struct_min});'
                    )
                    call_args.append(f"_sp_{idx}")
                    py_args_meta.append(f'py::arg("{pname}")')
                    t_annot = f"Union[{base}, Arr1D{base}]"
                    pyi_parts.append(f"{pname}: Optional[{t_annot}]" if allow_none else f"{pname}: {t_annot}")
                    struct_ptr_vars.append((idx, base, pname, ti))
                    continue
                if ti.is_char():
                    sig_parts.append(f"py::object {pname}")
                    # Note: RTKLIB 2.4.3 forgot `const` on `postpos(..., char *outfile, ...)`
                    if ti.is_const or (fname == "postpos" and raw_pname == "outfile"):
                        if raw_pname in WIN_NORM_PATH_PARAMS.get(fname, set()):
                            # Stream endpoints may be URLs. Normalize file streams only.
                            normalize = {"stropen": ", type == STR_FILE",
                                         "rtksvropenstr": ", str == STR_FILE"}.get(fname, "")
                            if allow_none and raw_pname == "outfile":
                                extract_lines.append(f'        if ({pname}.is_none()) {pname} = py::str("");')
                            extract_lines.append(f'        rtkbind::NormPath _cb_{idx}({pname}, "{pname}", {allow_none_cpp}{normalize});')
                            call_args.append(f"_cb_{idx}.get()" if ti.is_const else f"_cb_{idx}.get_mut()")
                        else:
                            extract_lines.append(
                                f'        rtkbind::ConstBuf<char> _cb_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr});'
                            )
                            call_args.append(f"_cb_{idx}.get()")
                        t_annot = "_Path" if raw_pname in WIN_NORM_PATH_PARAMS.get(fname, set()) else "Union[str, bytes, Arr1Dchar]"
                        pyi_parts.append(f"{pname}: Optional[{t_annot}]" if allow_none else f"{pname}: {t_annot}")
                    else:
                        char_min = min_sz_expr if min_sz_expr != "0" else "1"
                        extract_lines.append(
                            f'        rtkbind::MutBuf<char> _cb_{idx}({pname}, "{pname}", {allow_none_cpp}, {char_min});'
                        )
                        call_args.append(f"_cb_{idx}.get()")
                        t_annot = "Union[Arr1Dchar, bytearray, np.ndarray]"
                        pyi_parts.append(f"{pname}: Optional[{t_annot}]" if allow_none else f"{pname}: {t_annot}")
                    py_args_meta.append(f'py::arg("{pname}")')
                    continue
                if ti.is_numeric_scalar():
                    sig_parts.append(f"py::object {pname}")
                    layout = ", true" if shapes else ""
                    if ti.is_const:
                        extract_lines.append(
                            f'        rtkbind::ConstBuf<{base}> _nb_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr}{layout});'
                        )
                    else:
                        extract_lines.append(
                            f'        rtkbind::MutBuf<{base}> _nb_{idx}({pname}, "{pname}", {allow_none_cpp}, {min_sz_expr});'
                        )
                        if shapes:
                            extract_lines.append(f"        _nb_{idx}.column_major();")
                    call_args.append(f"_nb_{idx}.get()")
                    py_args_meta.append(f'py::arg("{pname}")')
                    pyi_parts.append(f"{pname}: Optional[np.ndarray]" if allow_none else f"{pname}: np.ndarray")
                    continue

            # By-value scalar or struct parameter
            sig_parts.append(f"{base} {pname}")
            call_args.append(pname)
            py_args_meta.append(f'py::arg("{pname}")')
            if base in struct_names:
                pyi_parts.append(f"{pname}: {base}")
            else:
                pyi_parts.append(f"{pname}: {NUMERIC_TO_NP.get(base, 'Any')}")

        # Pre-init cleanups (prevent leaks, stale borrow state, or UAF on re-init!)
        is_fixed_decoder = fname.startswith(("input_", "decode_rtcm", "decode_raw")) or fname == "open_rnxctr"
        if fname in ("rtkinit", "initsolbuf", "init_raw", "init_rtcm", "init_rnxctr", "rtksvrinit", "strsvrinit") and struct_ptr_vars:
            idx0, _, py0, _ = struct_ptr_vars[0]
            post_extract_lines.append(f"        if (_sp_{idx0}) rtkbind::release_struct_owned(_sp_{idx0}, {py0});")
        else:
            # Generic borrow promotion, capacity clamping, & active-lease detachment for non-const owning struct args!
            for idx_s, base_s, py_s, ti_s in struct_ptr_vars:
                if not ti_s.is_const and base_s in OWNING_STRUCT_TYPES:
                    if fn_may_realloc:
                        if fname in ("addsol", "inputsol") and base_s == "solbuf_t":
                            post_extract_lines.append(
                                f"        if (_sp_{idx_s}) rtkbind::prepare_struct_for_c(_sp_{idx_s}, {py_s}, (_sp_{idx_s}->n >= _sp_{idx_s}->nmax));"
                            )
                        else:
                            post_extract_lines.append(
                                f"        if (_sp_{idx_s}) rtkbind::prepare_struct_for_c(_sp_{idx_s}, {py_s}, true);"
                            )
                    elif is_fixed_decoder and base_s in ("rtcm_t", "raw_t", "rnxctr_t"):
                        post_extract_lines.append(
                            f"        if (_sp_{idx_s}) rtkbind::prepare_struct_for_c(_sp_{idx_s}, {py_s}, false);"
                        )
                    else:
                        post_extract_lines.append(
                            f"        if (_sp_{idx_s}) rtkbind::clamp_struct_counts(_sp_{idx_s});"
                        )
                elif ti_s.is_const and base_s in OWNING_STRUCT_TYPES:
                    # Even for const struct* inputs, clamp any out-of-bounds user `.n` before C reads!
                    post_extract_lines.append(
                        f"        if (_sp_{idx_s}) rtkbind::clamp_struct_counts(_sp_{idx_s});"
                    )

        # Function-specific semantic safety guards
        if fname in ("rtkpos", "pppos") and struct_ptr_vars:
            idx0 = struct_ptr_vars[0][0]
            post_extract_lines.append(
                f'        if (!_sp_{idx0} || !_sp_{idx0}->x || !_sp_{idx0}->P) throw py::value_error("{fname} requires an initialized rtk_t (call rtkinit first)");'
            )
        elif fname == "readnav":
            for idx_s, base_s, py_s, _ in struct_ptr_vars:
                if base_s == "nav_t":
                    post_extract_lines.append(
                        f"        if (_sp_{idx_s}) {{\n"
                        f"            rtkbind::promote_if_borrowed(_sp_{idx_s}->eph, _sp_{idx_s}->n, &_sp_{idx_s}->nmax, {py_s}, MAXSAT * 4, MAXSAT * 2, true);\n"
                        f"            if (_sp_{idx_s}->n < MAXSAT) _sp_{idx_s}->n = MAXSAT;\n"
                        f"            if (MAXPRNGLO > 0) {{\n"
                        f"                rtkbind::promote_if_borrowed(_sp_{idx_s}->geph, _sp_{idx_s}->ng, &_sp_{idx_s}->ngmax, {py_s}, MAXPRNGLO * 2, MAXPRNGLO, true);\n"
                        f"                if (_sp_{idx_s}->ng < MAXPRNGLO) _sp_{idx_s}->ng = MAXPRNGLO;\n"
                        f"            }}\n"
                        f"        }}"
                    )
        elif fname == "savenav":
            for idx_s, base_s, _, _ in struct_ptr_vars:
                if base_s == "nav_t":
                    post_extract_lines.append(
                        f"        if (!_sp_{idx_s} || rtkbind::clamp_dynamic_len(_sp_{idx_s}->eph, (std::max)(_sp_{idx_s}->n, _sp_{idx_s}->nmax), _sp_{idx_s}->nmax, MAXSAT * 4) < MAXSAT ||\n"
                        f"            (MAXPRNGLO > 0 && rtkbind::clamp_dynamic_len(_sp_{idx_s}->geph, (std::max)(_sp_{idx_s}->ng, _sp_{idx_s}->ngmax), _sp_{idx_s}->ngmax, MAXPRNGLO * 2) < MAXPRNGLO)) {{\n"
                        f'            throw py::value_error("savenav requires fixed-slot nav_t buffers with len(eph) >= MAXSAT and len(geph) >= MAXPRNGLO");\n'
                        f"        }}"
                    )
        elif fname in ("searchopt", "loadopts", "saveopts"):
            for idx_s, base_s, py_s, _ in struct_ptr_vars:
                if base_s == "opt_t":
                    post_extract_lines.append(
                        f"        if (_sp_{idx_s} != sysopts) {{\n"
                        f"            bool _ok_opt = false;\n"
                        f"            if (py::isinstance<rtkbind::CArray<opt_t>>({py_s})) {{\n"
                        f"                auto [_op, _on] = {py_s}.cast<const rtkbind::CArray<opt_t>&>().ptr_and_len();\n"
                        f"                for (std::size_t _oi = 0; _oi < _on; ++_oi) {{\n"
                        f"                    if (!_op[_oi].name) break;\n"
                        f"                    if (_op[_oi].name[0] == '\\0') {{ _ok_opt = true; break; }}\n"
                        f"                }}\n"
                        f"            }}\n"
                        f'            if (!_ok_opt) throw py::value_error("{fname} requires an opt_t table with non-null names terminated by empty name \'\'");\n'
                        f"        }}"
                    )
        elif fname == "gis_read":
            scalar_checked_lines.append('        if (layer < 0 || layer >= MAXGISLAYER) throw py::index_error("GIS layer out of range");')
            post_extract_lines.append('        if (std::strlen(_cb_0.get()) > 1019) throw py::value_error("GIS path too long");')
        elif fname == "strsvrstart":
            post_extract_lines.extend([
                '        if (rtkbind::server_running(_sp_0)) return 0;',
                '        if (_sp_0->nstr < 1 || _sp_0->nstr > 16) throw py::value_error("Call strsvrinit first");',
                '        const auto count = static_cast<size_t>(_sp_0->nstr);',
                '        rtkbind::check_min_size(_nb_2.size(), count, "strs");',
                '        rtkbind::check_min_size(_cp_3.size(), count, "paths");',
                '        rtkbind::check_strings(_cp_3.get(), count, MAXSTRPATH);',
                '        rtkbind::check_strings(_cp_4.get(), count, MAXSTRPATH);',
                '        rtkbind::check_strings(_cp_7.get(), count, MAXRCVCMD);',
                '        auto session = std::make_unique<rtkbind::ServerSession>((std::max)(4096, _nb_1.get()[3]), _spa_5.pins());',
                '        for (size_t i = 0; i + 1 < count; ++i) {',
                '            auto c = _spa_5.get()[i];',
                '            if (c && (!c->rtcm.obs.data || !c->out.obs.data || rtkbind::converter_busy(c)))',
                '                throw py::value_error("Expected an initialized, unused stream converter");',
                '            session->converters[i] = c;',
                '        }',
                '        std::free(_sp_0->buff); _sp_0->buff = nullptr;',
                '        std::free(_sp_0->pbuf); _sp_0->pbuf = nullptr;',
            ])
        elif fname == "rtksvrstart":
            post_extract_lines.extend([
                '        if (rtkbind::server_running(_sp_0)) return 0;',
                '        if (!_sp_0->nav.eph || !_sp_0->obs[0][0].data) throw py::value_error("Call rtksvrinit first");',
                '        if (_sp_0->buff[0]) throw py::value_error("Reinitialize after a failed start");',
                '        buffsize = (std::max)(4096, buffsize);',
                '        rtkbind::check_strings(_cp_4.get(), 8, MAXSTRPATH);',
                '        rtkbind::check_strings(_cp_8.get(), 3, MAXRCVCMD);',
                '        rtkbind::check_strings(_cp_9.get(), 3, (std::min)(sizeof(_sp_0->raw[0].opt), sizeof(_sp_0->rtcm[0].opt)));',
                '        char empty_option[] = "";',
                '        for (int i = 0; i < 3; ++i) if (!_cp_9.get()[i]) _cp_9.get()[i] = empty_option;',
                '        double zero_pos[3] = {};',
                '        char error[MAXSTRPATH+128] = {};',
                '        auto session = std::make_unique<rtkbind::ServerSession>(buffsize, moni);',
                '        rtkbind::release_struct_owned(&_sp_0->rtk, svr);',
            ])
            call_args[12] = "(_nb_12.get() ? _nb_12.get() : zero_pos)"
            call_args[16] = "error"
        elif fname in ("strsvrstop", "rtksvrstop"):
            post_extract_lines.append("        if (!rtkbind::server_running(_sp_0)) return;")
        if fname == "strsvrinit":
            scalar_checked_lines.append('        if (nout < 0 || nout > 15) throw py::value_error("Expected 0 to 15 output streams");')

        body_lines = scalar_checked_lines + extract_lines + post_extract_lines

        # Return handling
        ret_base = ret_ti.normalized_base()
        call_expr = f"{fname}({', '.join(call_args)})"
        extra_policies: List[str] = []
        if fname in ("expath", "reppaths"):
            body_lines.append(f"        return results.write_back({call_expr});")
            ret_cpp = ret_pyi = "int"
        elif fname in ("reppath", "rtk_uncompress"):
            call_args[1] = "output"
            body_lines.append("        char output[MAXSTRPATH] = {};")
            body_lines.append(f"        int status = {fname}({', '.join(call_args)});")
            body_lines.append('        if (*output) {')
            body_lines.append('            rtkbind::check_min_size(_cb_1.size(), std::strlen(output)+1, "output path");')
            body_lines.append('            std::strcpy(_cb_1.get(), output);')
            body_lines.append('        }')
            body_lines.append('        return status;')
            ret_cpp = ret_pyi = "int"
        elif fname in ("readrnx", "readrnxt", "readrnxc"):
            body_lines.append(f'        return _cb_0.read_status({call_expr}, "{fname}");')
            ret_cpp = ret_pyi = "int"
        elif fname in ("strsvrstart", "rtksvrstart"):
            body_lines.append(f"        int ok = rtkbind::start_server(_sp_0, std::move(session), [&]() {{ return {call_expr}; }});")
            if fname == "rtksvrstart":
                body_lines.append("        rtkbind::set_fixed_cstr(_cb_16.get(), _cb_16.size(), error);")
                body_lines.append("        if (!ok) _sp_0->moni = nullptr;")
            body_lines.append("        return ok;")
            ret_cpp = ret_pyi = "int"
        elif ret_ti.is_void() and ret_ti.ptr_depth == 0:
            body_lines.append(f"        {call_expr};")
            if fname in ("strsvrstop", "rtksvrstop"):
                body_lines.append("        _sp_0->thread = 0;")
                if fname == "rtksvrstop":
                    body_lines.append("        _sp_0->moni = nullptr;")
                else:
                    body_lines.append("        for (auto& c : _sp_0->conv) c = nullptr;")
                body_lines.append("        rtkbind::forget_server(_sp_0);")
            ret_cpp = "void"
            ret_pyi = "None"
        elif ret_ti.ptr_depth == 1 and ret_ti.is_char():
            body_lines.append(f"        const char* _res = {call_expr};")
            body_lines.append("        return _res ? py::object(py::str(_res)) : py::none();")
            ret_cpp = "py::object"
            ret_pyi = "Optional[str]"
        elif ret_ti.ptr_depth == 1 and ret_base in struct_names:
            body_lines.append(f"        {ret_base}* _res = {call_expr};")
            body_lines.append("        if (!_res) return py::none();")
            body_lines.append("        py::object _out = py::cast(_res, py::return_value_policy::reference);")
            if fname == "getsol" and struct_ptr_vars:
                body_lines.append(
                    f"        if (_sp_{struct_ptr_vars[0][0]}) rtkbind::attach_lease_attr(_out, rtkbind::get_field_lease(_sp_{struct_ptr_vars[0][0]}->data));"
                )
            elif fname == "searchpcv":
                pcvs_v = [idx_s for idx_s, b_s, _, _ in struct_ptr_vars if b_s == "pcvs_t"]
                if pcvs_v:
                    body_lines.append(
                        f"        if (_sp_{pcvs_v[0]}) rtkbind::attach_lease_attr(_out, rtkbind::get_field_lease(_sp_{pcvs_v[0]}->pcv));"
                    )
            body_lines.append("        return _out;")
            ret_cpp = "py::object"
            ret_pyi = f"Optional[{ret_base}]"
            if fname in RETURN_KEEP_ALIVE_ARG:
                extra_policies.append(f"py::keep_alive<0, {RETURN_KEEP_ALIVE_ARG[fname]}>()")
        elif ret_ti.ptr_depth == 1 and ret_ti.is_numeric_scalar():
            body_lines.append(f"        {ret_base}* _res = const_cast<{ret_base}*>({call_expr});")
            body_lines.append("        return _res ? py::object(py::array_t<" + ret_base + ">({0}, _res)) : py::none();")
            ret_cpp = "py::object"
            ret_pyi = "Optional[np.ndarray]"
        else:
            body_lines.append(f"        return {call_expr};")
            ret_cpp = ret_base
            ret_pyi = ret_base if ret_base in struct_names else NUMERIC_TO_NP.get(ret_base, "Any")

        args_meta_str = (", " + ", ".join(py_args_meta)) if py_args_meta else ""
        pol_str = (", " + ", ".join(extra_policies)) if extra_policies else ""
        cpp_defs = []
        for py_fn_name in _py_alias_names(fname):
            cpp_defs.append(
                f'    m.def("{py_fn_name}", []({", ".join(sig_parts)}) -> {ret_cpp} {{\n'
                + "\n".join(body_lines)
                + f"\n    }}{args_meta_str}{pol_str});"
            )
        cpp = "\n".join(cpp_defs)
        pyi = f"def {_safe_ident(fname)}({', '.join(pyi_parts)}) -> {ret_pyi}: ..."
        return cpp, pyi

    cpp_blocks = []
    pyi_lines = []
    c1, p1 = build_overload(file_as_path=False)
    cpp_blocks.append(c1)
    pyi_lines.append(p1)
    if has_file_idx:
        c2, p2 = build_overload(file_as_path=True)
        cpp_blocks.append(c2)
        pyi_lines.insert(0, "@overload")
        pyi_lines.append("@overload")
        pyi_lines.append(p2)

    return "\n".join(cpp_blocks), pyi_lines, None


def _gen_globals(globals_list: List[dict], struct_names: Set[str]) -> Tuple[str, List[str]]:
    lines: List[str] = []
    pyi: List[str] = []
    for g in globals_list:
        gname = g["name"]
        ti: TypeInfo = g["type"]
        base = ti.normalized_base()

        if gname == "prcopt_default":
            lines.append(
                '    m.def("_get_prcopt_default", []() { return std::unique_ptr<prcopt_t, rtkbind::StructDeleter<prcopt_t>>(new prcopt_t(prcopt_default)); });'
            )
            pyi.append("prcopt_default: prcopt_t")
        elif gname == "solopt_default":
            lines.append(
                '    m.def("_get_solopt_default", []() { return std::unique_ptr<solopt_t, rtkbind::StructDeleter<solopt_t>>(new solopt_t(solopt_default)); });'
            )
            pyi.append("solopt_default: solopt_t")
        elif gname == "chisqr":
            lines.append(
                '    m.attr("chisqr") = rtkbind::make_const_array_c<double>({100}, chisqr, m);'
            )
            pyi.append("chisqr: np.ndarray")
        elif gname == "igpband1":
            lines.append(
                '    m.attr("igpband1") = rtkbind::CArray2D<sbsigpband_t>::from_raw(const_cast<sbsigpband_t*>(&igpband1[0][0]), 9, 8, true);'
            )
            pyi.append("igpband1: Arr2Dsbsigpband_t")
        elif gname == "igpband2":
            lines.append(
                '    m.attr("igpband2") = rtkbind::CArray2D<sbsigpband_t>::from_raw(const_cast<sbsigpband_t*>(&igpband2[0][0]), 2, 5, true);'
            )
            pyi.append("igpband2: Arr2Dsbsigpband_t")
        elif gname == "formatstrs":
            lines.append(
                """    {
        py::list _fmts;
        for (int _i = 0; formatstrs[_i] != nullptr; ++_i) _fmts.append(py::str(formatstrs[_i]));
        m.attr("formatstrs") = _fmts;
    }"""
            )
            pyi.append("formatstrs: list[str]")
        elif gname == "sysopts":
            lines.append(
                """    {
        std::size_t _cnt = 0;
        while (sysopts[_cnt].name != nullptr && sysopts[_cnt].name[0] != '\\0') {
#if defined(NFREQ) && (NFREQ < 4)
            // Upstream RTKLIB demo5 v2.5.1 declares `static char snrmask_[NFREQ][1024]`
            // with NFREQ=3, but includes `pos1-snrmask_L6` pointing to `snrmask_[3]`.
            // Redirecting that single pointer here prevents a 1 KB global buffer overflow
            // in loadopts/saveopts without modifying the upstream submodule or NFREQ!
            static char s_snrmask_l6_pad[1024] = "";
            if (std::strcmp(sysopts[_cnt].name, "pos1-snrmask_L6") == 0) {
                sysopts[_cnt].var = s_snrmask_l6_pad;
            }
#endif
            ++_cnt;
        }
        m.attr("sysopts") = rtkbind::CArray<opt_t>::from_raw(sysopts, _cnt, true);
    }"""
            )
            pyi.append("sysopts: Arr1Dopt_t")
        elif base in struct_names and len(ti.dims) == 0:
            lines.append(f'    m.attr("{gname}") = py::cast(&{gname}, py::return_value_policy::reference);')
            pyi.append(f"{gname}: {base}")
    return "\n".join(lines) + "\n", pyi


# ---------------------------------------------------------------------------
# 6. AST Collection & Main Driver
# ---------------------------------------------------------------------------


def collect_ast(ast: c_ast.FileAST):
    structs: List[dict] = []
    struct_names: Set[str] = set()
    funcs: List[dict] = []
    globals_list: List[dict] = []

    seen_gtime = False
    for node in ast.ext:
        if isinstance(node, c_ast.Typedef):
            if node.name == "gtime_t":
                seen_gtime = True
            if not seen_gtime:
                continue
            if isinstance(node.type, c_ast.TypeDecl) and isinstance(node.type.type, c_ast.Struct):
                st = node.type.type
                if not st.decls:
                    continue
                fields = []
                for decl in st.decls:
                    if not decl.name:
                        continue
                    ti = parse_type_node(decl.type)
                    fields.append({"name": decl.name, "type": ti})
                structs.append({"name": node.name, "fields": fields})
                struct_names.add(node.name)
        elif isinstance(node, c_ast.Decl):
            if not seen_gtime:
                continue
            if isinstance(node.type, c_ast.FuncDecl):
                params: List[dict] = []
                is_varargs = False
                if node.type.args and node.type.args.params:
                    for p in node.type.args.params:
                        if isinstance(p, c_ast.EllipsisParam):
                            is_varargs = True
                            continue
                        pti = parse_type_node(p.type)
                        if pti.is_void() and pti.ptr_depth == 0 and p.name is None:
                            continue
                        params.append({"name": p.name or "", "type": pti})
                ret_ti = parse_type_node(node.type.type)
                funcs.append({
                    "name": node.name,
                    "ret": ret_ti,
                    "params": params,
                    "is_varargs": is_varargs,
                })
            else:
                gti = parse_type_node(node.type)
                globals_list.append({"name": node.name, "type": gti})

    return structs, struct_names, funcs, globals_list


def generate_bindings(
    module_name: str,
    rtk_src_dir: pathlib.Path,
    sources_txt: pathlib.Path,
    out_cpp: pathlib.Path,
    out_pyi: pathlib.Path,
    active_defines: List[str],
    emit_app_shims: bool = False,
):
    hdr_path = rtk_src_dir / "rtklib.h"
    if not hdr_path.exists():
        raise FileNotFoundError(f"rtklib.h not found at {hdr_path}")

    source_list = [
        line.strip()
        for line in sources_txt.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    print(f"[gen_rtk] Module: {module_name}")
    print(f"[gen_rtk] Scanning {len(source_list)} C source files in {rtk_src_dir} ...")
    defined_symbols, heap_mutators = analyze_c_sources(rtk_src_dir, source_list)
    print(
        f"[gen_rtk] Found {len(defined_symbols)} non-static function definitions "
        f"({len(defined_symbols & heap_mutators)} transitive heap/decoder mutators)."
    )

    macros = extract_macro_constants(hdr_path, active_defines)
    print(f"[gen_rtk] Extracted {len(macros)} constant macros.")

    pp_code = preprocess_header(hdr_path, active_defines)
    parser = c_parser_instance()
    ast = parser.parse(pp_code, filename=str(hdr_path))
    structs, struct_names, funcs, globals_list = collect_ast(ast)
    print(f"[gen_rtk] Parsed {len(structs)} structs, {len(funcs)} functions, {len(globals_list)} globals.")

    funcs_by_name: Dict[str, dict] = {}
    skipped_unimpl: List[str] = []
    skipped_sig: List[Tuple[str, str]] = []
    kept_funcs: List[dict] = []
    for fn in funcs:
        name = fn["name"]
        if name not in defined_symbols:
            skipped_unimpl.append(name)
            continue
        if name in funcs_by_name:
            continue
        funcs_by_name[name] = fn
        kept_funcs.append(fn)

    print(f"[gen_rtk] Skipping {len(skipped_unimpl)} unimplemented header declarations: {', '.join(skipped_unimpl)}")

    shims_cpp = ""
    if emit_app_shims:
        shims_cpp = """
// Application callbacks & zero-submodule-edit bounds-safe strsetopt shim for RTKLIB 2.4.3-b34.
extern "C" {
    int showmsg(const char* format, ...) { (void)format; return 0; }
    void settspan(gtime_t ts, gtime_t te) { (void)ts; (void)te; }
    void settime(gtime_t time) { (void)time; }

    extern void _rtk_orig_strsetopt(const int* opt);
    void strsetopt(const int* opt) {
        int padded[8] = {0};
        if (opt) {
            for (int i = 0; i < 5; ++i) padded[i] = opt[i];
        }
        _rtk_orig_strsetopt(padded);
    }
}
"""
    bias_init = ""
    if module_name == "pyrtklib5":
        shims_cpp += '\nextern "C" void pyrtklib5_init_bias_table(void);\n'
        bias_init = "\n    pyrtklib5_init_bias_table();"
    cpp_parts: List[str] = []
    cpp_parts.append(
        f"""// Auto-generated by gen_rtk.py -- DO NOT EDIT MANUALLY.
#include <pybind11/pybind11.h>
#include <pybind11/numpy.h>
#include <pybind11/stl.h>
#include "rtklib.h"
#include "cbind.h"
#include "server_fields.h"

namespace py = pybind11;
{shims_cpp}
namespace rtkbind {{
{_gen_struct_release_hooks(structs, funcs_by_name)}}} // namespace rtkbind

PYBIND11_MODULE({module_name}, m) {{{bias_init}
    m.doc() = "RTKLIB Python interface (zero-copy NumPy & safe CArray)";
    m.attr("NULL") = py::none();
    rtkbind::bind_core_helpers(m);

    // Constant macros
"""
    )

    pyi_parts: List[str] = [
        "# Auto-generated by gen_rtk.py -- DO NOT EDIT MANUALLY.",
        "from __future__ import annotations",
        "from typing import Any, Iterator, Optional, Sequence, Union, overload",
        "from os import PathLike",
        '_Path = Union[str, bytes, PathLike, "Arr1Dchar"]',
        "import numpy as np",
        "",
        "NULL: None",
        "",
        "class FileWrapper:",
        "    def __init__(self, filename: _Path, mode: str = 'r') -> None: ...",
        "    def cleareof(self) -> None: ...",
        "    def close(self) -> None: ...",
        "    def is_open(self) -> bool: ...",
        "    def __enter__(self) -> FileWrapper: ...",
        "    def __exit__(self, *args: Any) -> None: ...",
        "",
        "class Arr1Dchar:",
        "    @overload",
        "    def __init__(self, length: int) -> None: ...",
        "    @overload",
        "    def __init__(self, s: str) -> None: ...",
        "    def __len__(self) -> int: ...",
        "    def __getitem__(self, i: int) -> str: ...",
        "    def __setitem__(self, i: int, val: Union[str, int]) -> None: ...",
        "    def __str__(self) -> str: ...",
        "    def str(self) -> str: ...",
        "    @property",
        "    def ptr(self) -> str: ...",
        "    def copy(self) -> Arr1Dchar: ...",
        "    def deepcopy(self, length: int = -1) -> Arr1Dchar: ...",
        "",
        "CharBuffer = Arr1Dchar",
        "",
        "class CharMatrixView:",
        "    def __len__(self) -> int: ...",
        "    def __getitem__(self, i: int) -> str: ...",
        "    def __setitem__(self, i: int, val: str) -> None: ...",
        "    def __iter__(self) -> Iterator[str]: ...",
        "",
    ]

    for mname, mval in macros:
        cpp_parts.append(f'    m.attr("{mname}") = {mval};\n')
        if mval.startswith('"'):
            pyi_parts.append(f"{mname}: str")
        elif any(c in mval for c in (".", "e", "E", "PI", "D2R", "R2D", "CLIGHT", "SC2RAD", "P2_")):
            pyi_parts.append(f"{mname}: float")
        else:
            pyi_parts.append(f"{mname}: int")

    pyi_parts.append("")
    cpp_parts.append("\n    // Struct definitions\n")
    for s in structs:
        scpp, spyi = _gen_struct_binding(s, struct_names)
        cpp_parts.append(scpp)
        pyi_parts.extend(spyi)
        pyi_parts.append("")

    cpp_parts.append("    // Struct array containers with zero-copy strided NumPy column views\n")
    for s in structs:
        sname = s["name"]
        cols_cpp, cols_pyi = _gen_carray_column_props(s, struct_names)
        cpp_parts.append(
            f'    rtkbind::bind_carray<{sname}>(m, "{sname}", [](auto& c) {{\n'
            f"{cols_cpp}\n"
            f"    }});\n"
        )
        pyi_parts.extend([
            f"class Arr1D{sname}_iter:",
            f"    def __iter__(self) -> Arr1D{sname}_iter: ...",
            f"    def __next__(self) -> {sname}: ...",
            "",
            f"class Arr1D{sname}:",
            "    def __init__(self, length: int) -> None: ...",
            "    def __len__(self) -> int: ...",
            "    def __bool__(self) -> bool: ...",
            "    @overload",
            f"    def __getitem__(self, i: int) -> {sname}: ...",
            "    @overload",
            f"    def __getitem__(self, s: slice) -> Arr1D{sname}: ...",
            f"    def __setitem__(self, i: int, val: {sname}) -> None: ...",
            f"    def __iter__(self) -> Iterator[{sname}]: ...",
            "    @property",
            f"    def ptr(self) -> Arr1D{sname}: ...",
            f"    def copy(self) -> Arr1D{sname}: ...",
            f"    def deepcopy(self, length: int = -1) -> Arr1D{sname}: ...",
        ] + cols_pyi + [
            "",
            f"class Arr2D{sname}_iter:",
            f"    def __iter__(self) -> Arr2D{sname}_iter: ...",
            f"    def __next__(self) -> Arr1D{sname}: ...",
            "",
            f"class Arr2D{sname}:",
            "    def __init__(self, rows: int, cols: int) -> None: ...",
            "    def __len__(self) -> int: ...",
            "    @property",
            "    def shape(self) -> tuple[int, int]: ...",
            "    @overload",
            f"    def __getitem__(self, idx: tuple[int, int]) -> {sname}: ...",
            "    @overload",
            f"    def __getitem__(self, row: int) -> Arr1D{sname}: ...",
            f"    def __setitem__(self, idx: tuple[int, int], val: {sname}) -> None: ...",
            f"    def __iter__(self) -> Iterator[Arr1D{sname}]: ...",
            "    @property",
            f"    def ptr(self) -> Arr2D{sname}: ...",
            "",
        ])

    cpp_parts.append("\n    // Globals\n")
    gcpp, gpyi = _gen_globals(globals_list, struct_names)
    cpp_parts.append(gcpp)
    pyi_parts.extend(gpyi)
    pyi_parts.append("")

    cpp_parts.append("\n    // Safe lifecycle wrappers\n")
    fcpp, fpyi = _gen_custom_free_wrappers(funcs_by_name)
    cpp_parts.append(fcpp)
    pyi_parts.extend(fpyi)

    cpp_parts.append("\n    // RTKLIB functions\n")
    bound_count = len(fpyi)
    for fn in kept_funcs:
        if fn["name"] in CUSTOM_FREE_FUNCTIONS:
            continue
        code, f_pyi, reason = _gen_func_binding(fn, struct_names, heap_mutators)
        if code is None:
            skipped_sig.append((fn["name"], reason or "unsupported"))
            continue
        cpp_parts.append(code + "\n")
        pyi_parts.extend(f_pyi)
        bound_count += 1

    cpp_parts.append("}\n")

    if skipped_sig:
        print(
            f"[gen_rtk] Skipping {len(skipped_sig)} unsupported signatures: "
            + ", ".join(f"{n}({r})" for n, r in skipped_sig)
        )
    print(f"[gen_rtk] Bound {bound_count} functions, {len(structs)} structs, {len(macros)} macros.")

    cpp_text = "".join(cpp_parts)
    pyi_text = "\n".join(pyi_parts) + "\n"
    py_ast.parse(pyi_text, filename=str(out_pyi))

    if not out_cpp.exists() or out_cpp.read_text(encoding="utf-8") != cpp_text:
        out_cpp.write_text(cpp_text, encoding="utf-8")
    if not out_pyi.exists() or out_pyi.read_text(encoding="utf-8") != pyi_text:
        out_pyi.write_text(pyi_text, encoding="utf-8")

    pkg_dir = out_pyi.parent
    (pkg_dir / "py.typed").write_text("", encoding="utf-8")
    init_pyi_lines = [
        "# Auto-generated by gen_rtk.py -- DO NOT EDIT MANUALLY.",
        "from __future__ import annotations",
        "from typing import Any, Tuple, Type, TypeVar, Union, overload",
        "import numpy as np",
        f"from .{module_name} import *",
        "",
        "_S = TypeVar('_S')",
        "",
        "class RtkNDArray(np.ndarray):",
        "    @property",
        "    def ptr(self) -> Union[int, float]: ...",
        "    def deepcopy(self, length: int | None = None) -> np.ndarray: ...",
        "",
    ]
    for cname in (
        "double", "long double", "float", "int", "unsigned int", "short", "unsigned short",
        "long", "unsigned long", "signed char", "unsigned char",
        "int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t", "int64_t", "uint64_t",
    ):
        safe_cls1 = f"Arr1D{cname}"
        safe_cls2 = f"Arr2D{cname}"
        if " " not in cname:
            init_pyi_lines.append(f"class {safe_cls1}(RtkNDArray):")
            init_pyi_lines.append("    def __new__(cls, length: int) -> " + safe_cls1 + ": ...")
            init_pyi_lines.append(f"class {safe_cls2}(RtkNDArray):")
            init_pyi_lines.append("    def __new__(cls, rows: int, cols: int) -> " + safe_cls2 + ": ...")
    init_pyi_lines.extend([
        "",
        "@overload",
        "def zeros(n: int, m: int) -> np.ndarray: ...",
        "@overload",
        "def zeros(dtype: Union[Type[float], Type[int], np.dtype[Any], Type[np.generic]], shape: Union[int, Tuple[int, ...]]) -> np.ndarray: ...",
        "@overload",
        "def zeros(dtype: Union[Type[str], Type[bytes]], shape: int) -> Arr1Dchar: ...",
        "@overload",
        "def zeros(struct_cls: Type[_S], shape: Union[int, Tuple[int, int]]) -> Any: ...",
        "",
    ])
    init_pyi_text = "\n".join(init_pyi_lines)
    py_ast.parse(init_pyi_text, filename=str(pkg_dir / "__init__.pyi"))
    (pkg_dir / "__init__.pyi").write_text(init_pyi_text, encoding="utf-8")

    print(f"[gen_rtk] Wrote {out_cpp} ({out_cpp.stat().st_size} bytes)")
    print(f"[gen_rtk] Wrote {out_pyi} ({out_pyi.stat().st_size} bytes) + __init__.pyi + py.typed (AST verified)")


def c_parser_instance():
    return pycparser.CParser()


def main():
    repo_root = pathlib.Path(__file__).resolve().parent
    default_pkg = "pyrtklib5" if (repo_root / "pyrtklib5").is_dir() else "pyrtklib"
    default_rtk = repo_root / "third_party" / "RTKLIB" / "src"

    parser = argparse.ArgumentParser(description="Generate pybind11 bindings for RTKLIB.")
    parser.add_argument("--module", default=default_pkg)
    parser.add_argument("--rtk-src", type=pathlib.Path, default=default_rtk)
    parser.add_argument("--sources", type=pathlib.Path, default=repo_root / default_pkg / "rtk_sources.txt")
    parser.add_argument("--out-cpp", type=pathlib.Path, default=repo_root / default_pkg / f"{default_pkg}.cpp")
    parser.add_argument("--out-pyi", type=pathlib.Path, default=repo_root / default_pkg / f"{default_pkg}.pyi")
    parser.add_argument(
        "--define",
        action="append",
        dest="defines",
        default=None,
        help="Preprocessor define (repeatable). Defaults to ENACMP/ENAGAL/ENAGLO/ENAQZS/ENAIRN/TRACE/DLL.",
    )
    parser.add_argument(
        "--emit-app-shims",
        action="store_true",
        help="Emit empty extern \"C\" showmsg/settspan/settime shims in generated .cpp.",
    )
    args = parser.parse_args()
    defines = args.defines or ["ENACMP", "ENAGAL", "ENAGLO", "ENAQZS", "ENAIRN", "TRACE", "DLL"]

    generate_bindings(
        module_name=args.module,
        rtk_src_dir=args.rtk_src,
        sources_txt=args.sources,
        out_cpp=args.out_cpp,
        out_pyi=args.out_pyi,
        active_defines=defines,
        emit_app_shims=args.emit_app_shims or args.module == "pyrtklib",
    )


if __name__ == "__main__":
    main()
