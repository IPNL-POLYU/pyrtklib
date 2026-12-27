# PyRTKLIB (`pyrtklib`) — A Bridge Between AI and GNSS

Python bindings for [**RTKLIB `v2.4.3-b34`**](https://github.com/tomojitakasu/RTKLIB) (`tomojitakasu/RTKLIB`), providing zero-copy NumPy views, memory-safe C struct containers, complete `.pyi` type stubs, and cross-platform prebuilt wheels for **Python 3.8–3.14**.

- **RTKLIB demo5 `v2.5.1` backend**: [`pyrtklib_demo5`](https://github.com/IPNL-POLYU/pyrtklib_demo5) (`pip install pyrtklib5`)
- **Pythonic GNSS positioning frontend**: [`TASGNSS`](https://github.com/PolyU-TASLAB/TASGNSS) (`pip install tasgnss`)
- **Tightly coupled Deep Learning + GNSS & benchmark dataset**: [`TDL-GNSS`](https://github.com/ebhrz/TDL-GNSS) · [`KLTDataset`](https://github.com/ebhrz/KLTDataset)
- **Paper**: Published in *IEEE Transactions on Intelligent Transportation Systems* (2025) — see [Citation](#citation).

---

## What's New in `v0.3.0`

**`v0.3.0` is a major architectural upgrade** that completely rebuilds `pyrtklib` around **strict memory safety**, a **brand-new zero-copy NumPy-native interface**, and **first-class cross-platform / Windows file path support**. Earlier versions exposed raw C pointer wrappers (`Arr1D*` / `Arr2D*` and `.ptr`) without bounds or lifetime protection—where out-of-range indexing, C `realloc`, or `freeobs` / `freenav` could easily trigger segmentation faults, use-after-free, or memory leaks—and failed on Windows forward-slash wildcards, non-ASCII/Chinese paths, or paths longer than 260 characters. Starting in `v0.3.0`, numeric fields and buffers work directly as zero-copy `numpy.ndarray` views (including vectorized struct column views such as `obs.data.P` and `obs.data.SNR`), struct arrays use bounds-checked `CArray` containers backed by AddressSanitizer-verified reference-counted buffer leases, file APIs natively accept `pathlib.Path` and Unicode/long Windows paths, and functions accept structs, slices, `pyrtklib.zeros(...)`, and `bytearray` directly **without `.ptr`**. **New code should adopt the modern NumPy + `zeros()` + `pathlib.Path` interface**; the old `Arr1D*` / `Arr2D*` constructors and `.ptr` accessors are **retained solely for backward compatibility**.

1. **Unmodified [`tomojitakasu/RTKLIB` `v2.4.3-b34`](https://github.com/tomojitakasu/RTKLIB) Git submodule** with automated AST-based binding generation (`gen_rtk.py`), `pybind11 v3.0.4`, complete PEP 561 `.pyi` type stubs (`py.typed`), and non-intrusive build-time shims (macOS high baud rates, bounds-safe `strsetopt`, 8 MB server worker stacks, and first-iteration `pntpos` atmosphere variable initialization).
2. **Zero-copy NumPy buffers & C/F matrix support**:
   - Fixed-size and dynamic struct numeric arrays (`sol.rr`, `obsd.P`, `obsd.SNR`, `nav.cbias`, `rtk.x`, column-major `rtk.P`, etc.) return zero-copy `numpy.ndarray` views directly.
   - Struct arrays expose zero-copy strided column views (e.g., `obs.data.P`, `obs.data.SNR`, `solbuf.data.rr`) for vectorized reads and in-place edits.
   - Linear algebra and matrix routines (`matmul`, `matinv`, `matcpy`, `lsq`, `solve`, `filter`, `lambda_`, etc.) accept both C-contiguous and Fortran-contiguous 2D NumPy arrays.
3. **Bounds-checked, memory-safe `CArray` (`Arr1D*` / `Arr2D*`)**:
   - Unified per-buffer reference-counted lifetime leases (`BufferLease`), deep `.copy()` support on data structs, copy-on-realloc promotion for Python-borrowed buffers, thread-safe read-only `strsvr_t` / `rtksvr_t` / `gis_t` snapshots, and safe resource cleanup on `stream_t` / `rtksvr_t` / `strsvr_t` / `strconv_t`.
   - `prcopt_default` and `solopt_default` return fresh isolated copies on access so modifying options never mutates global defaults.
4. **First-class Windows Unicode, long-path & `pathlib.Path` support**:
   - All file readers/writers, `FileWrapper`, `postpos`, and `expath` (which now writes directly back into a Python `list`) accept `pathlib.Path` (`os.PathLike`), `str`, `bytes`, and `Arr1Dchar`.
   - Non-intrusive Win32 wide-character (`UTF-16`) filesystem bridge supports **Chinese / non-ASCII Unicode paths** (plus legacy Windows ANSI/GBK `bytes`), **both `/` and `\` separators** (including `*`/`?` wildcards), **extended-length paths exceeding `MAX_PATH` (260 characters)**, Unicode paths for external `.gz` decompression, and `RuntimeWarning` diagnostics with resolved paths when RINEX files are missing.
5. **Full backward compatibility with [TASGNSS](https://github.com/PolyU-TASLAB/TASGNSS) & [TDL-GNSS](https://github.com/ebhrz/TDL-GNSS)**:
   - Unified factory `pyrtklib.zeros(T, shape)` alongside legacy `Arr1D*` / `Arr2D*` constructors and optional `.ptr`.
   - Prebuilt wheels for **Python 3.8–3.14** across Linux (`x86_64`), macOS (`arm64` & `x86_64`), and Windows (`amd64`).

> Looking for earlier release notes (`v0.2.3`–`v0.2.7`)? See the full [**CHANGELOG.md**](https://github.com/IPNL-POLYU/pyrtklib/blob/main/CHANGELOG.md).

---

## Introduction

`pyrtklib` binds [RTKLIB](https://github.com/tomojitakasu/RTKLIB), the widely adopted open-source GNSS positioning C library, directly to Python—bridging low-level GNSS algorithms (SPP, DGNSS, RTK, PPP) with Python scientific computing and deep learning research.

- For deep step-by-step positioning control, see [`example/example_pntpos.py`](https://github.com/IPNL-POLYU/pyrtklib/blob/main/example/example_pntpos.py).
- For batch RINEX post-processing, see [`example/example_postpos.py`](https://github.com/IPNL-POLYU/pyrtklib/blob/main/example/example_postpos.py).
- **Need the [`rtklibexplorer/RTKLIB`](https://github.com/rtklibexplorer/RTKLIB) (`demo5 v2.5.1`) variant instead?** See [`pyrtklib_demo5`](https://github.com/IPNL-POLYU/pyrtklib_demo5).

### Why `pyrtklib`?

| Project | [`pyrtklib`](https://github.com/IPNL-POLYU/pyrtklib) | [`rtklib-py`](https://github.com/rtklibexplorer/rtklib-py) | [`pyRTKLib`](https://github.com/alainmuls/pyRTKLib/) |
| :----: | :----: | :----: | :----: |
| Author | Runzhi Hu | Tim Everett | Alain Muls |
| Implementation | C/C++ with `pybind11` | Pure Python | Wraps RTKLIB CLI binaries |
| Pros | Full RTKLIB API & structs with zero-copy NumPy & safe memory | Clean pure-Python design | Convenient plotting |
| Cons | Low-level C-style API (pair with [`TASGNSS`](https://github.com/PolyU-TASLAB/TASGNSS) for high-level Pythonic workflows) | No BDS support; PPK-focused | Cannot inspect/modify internal solver steps |
| Installation | `pip install pyrtklib` | `git clone` | `git clone` |

<table>
<tr>
<td width="50%" style="vertical-align:top;">

![Python Code](https://github.com/IPNL-POLYU/pyrtklib/blob/main/image/rtkpy.png?raw=true)

</td>
<td width="50%" style="vertical-align:top;">

![C Code](https://github.com/IPNL-POLYU/pyrtklib/blob/main/image/rtkc.png?raw=true)

</td>
</tr>
</table>

---

## Installation

### Install via `pip` (**Recommended**)

```bash
pip install -U pyrtklib
```

Prebuilt binary wheels are published via GitHub Actions for Linux, macOS, and Windows (Python 3.6 and 3.7 are end-of-life and no longer supported):

| Python | Linux (`manylinux_x86_64`) | macOS Apple Silicon (`arm64`) | macOS Intel (`x86_64`) | Windows (`amd64`) |
| :----: | :----: | :----: | :----: | :----: |
| 3.8 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.9 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.10 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.11 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.12 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.13 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.14 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |

### Build from Source

Requires Python ≥ 3.8, CMake ≥ 3.15, and C99 / C++17 compilers. Upstream RTKLIB is tracked as a pinned Git submodule (for an existing clone, run `git submodule update --init --recursive` first):

```bash
git clone --recurse-submodules https://github.com/IPNL-POLYU/pyrtklib.git
cd pyrtklib
python -m pip install .
```

---

## Key Features & Usage (`v0.3.0`)

RTKLIB relies heavily on in-place pointer side effects (for example, `readrnx(file, rcv, opt, obs, nav, sta)` and `pntpos(obs, n, nav, opt, sol, azel, ssat, msg)` mutate their output structs and numeric buffers directly). Starting in `v0.3.0`, `pyrtklib` combines **zero-copy NumPy buffers** with **bounds-checked `CArray` struct containers** without modifying upstream RTKLIB source code:

1. **Zero-copy NumPy arrays & strided struct column views**:
   ```python
   import numpy as np
   import pyrtklib as prl

   obs = prl.obs_t()
   nav = prl.nav_t()
   sta = prl.sta_t()
   prl.readrnx("example/data/F9P_211203_061807.obs", 1, "", obs, nav, sta)
   prl.readrnx("example/data/BRDC00IGS_R_20213370000_01D_MN.rnx", 1, "", obs, nav, sta)
   prl.sortobs(obs)
   prl.uniqnav(nav)

   # Direct zero-copy strided NumPy views across all observations (obs.n, NFREQ+NEXOBS)
   pseudoranges = obs.data.P
   snr_dbhz = obs.data.SNR * prl.SNR_UNIT
   ```

2. **Point positioning without manual `.ptr` boilerplate (legacy `Arr1D*` / `.ptr` still supported)**:
   ```python
   opt = prl.prcopt_default          # returns a fresh isolated copy
   opt.navsys = prl.SYS_ALL

   m = 10                            # first epoch observation count
   sol = prl.sol_t()
   azel = np.zeros((m, 2), dtype=np.float64)
   ssat = prl.zeros(prl.ssat_t, prl.MAXSAT)
   msg = prl.Arr1Dchar(128)

   ok = prl.pntpos(obs.data[:m], m, nav, opt, sol, azel, ssat, msg)
   print("status:", ok, "ECEF:", sol.rr[:3], "msg:", str(msg))
   ```

3. **Streaming RTCM / Raw files with `FileWrapper`**:
   Functions taking `FILE*` accept either `(filename, mode)` directly or a context-managed `FileWrapper` (whose `.cleareof()` resets `EOF` via `clearerr()` when tailing a growing stream file):
   ```python
   import pyrtklib as prl

   def read_available_rtcm(rtcm, fp):
       ret = 1
       while ret != -2:
           ret = prl.input_rtcm3f(rtcm, fp)
       fp.cleareof()  # Reset EOF to continue reading newly appended bytes later
       return rtcm

   rtcm = prl.rtcm_t()
   prl.init_rtcm(rtcm)
   with prl.FileWrapper("eph.rtcm3", "rb") as eph_file:
       read_available_rtcm(rtcm, eph_file)
   ```

4. **Safe bounds checking & lifetime management**:
   - All `Arr1D<Struct>` / `Arr2D<Struct>` views (`obs.data`, `nav.eph`, `rtk.ssat`, slices `obs.data[i:j]`, and iterators) check bounds (`IndexError` on out-of-range indices, negative indexing supported) and pin underlying C buffers automatically across `realloc` or `freeobs` / `freenav`.
   - Writable `char*` output arguments (such as `pntpos` `msg` or `satno2id` `id`) accept `Arr1Dchar(n)` / `bytearray`; read-only `const char*` inputs accept standard Python `str`.

### NumPy, Matrix & Server Details

Numeric views share memory with the underlying struct. Use native-endian, writable contiguous output buffers. Matrix routines such as `matmul` and `lsq` accept C- and Fortran-order 2D matrices; Fortran-order arrays avoid a layout conversion, and flat buffers retain RTKLIB's column-major convention. Use a nonempty epoch of at most `MAXOBS` observations per receiver and supply required outputs, including `lsq`'s covariance matrix.

`rtk.P` and `rtk.Pa` are Fortran-order 2D covariance views (`rtk.P[i, j]`, `rtk.P[i, :]`, or `np.asarray(rtk.P)`); single-integer/1D slice indexing (`rtk.P[k]`) and `.ptr` are retained for legacy flat column-major access. Running stream and RTK servers expose thread-safe read-only byte/config snapshots (`strsvr.buff`, `strsvr.pbuf`, `strsvr.conv`, `rtksvr.buff`, `rtksvr.pbuf`, `rtksvr.sbuf`), and `gis.data` returns detached layer lists.

### Cross-Platform & Windows File Paths

Pass a `str` or `pathlib.Path` to file readers, `FileWrapper`, `postpos`, and `expath` (existing `bytes` and `Arr1Dchar` inputs remain supported). On Windows, either `/` or `\` works for local files, including Chinese / non-ASCII Unicode names, extended paths (`>260` characters), and wildcard patterns (`"D:/data/*.rnx"` or `r"D:\data\*.rnx"`).

Relative paths resolve from the current working directory; for data beside a script, use `Path(__file__).resolve().parent / "data" / "test.obs"`. On Windows, a missing RINEX input emits a `RuntimeWarning` showing the resolved path, while Linux and macOS preserve upstream RTKLIB's status-only behavior and native filename matching. Keep input and expanded paths for fixed-buffer RTKLIB routines under 1024 UTF-8 bytes (direct `FileWrapper` calls have no 1024-byte limit). Compressed files require the corresponding external decompression tools on `PATH`.

---

## Citation

If you find this package useful in your research, please consider citing our papers:

```latex
@ARTICLE{10965937,
  author={Hu, Runzhi and Xu, Penghui and Zhong, Yihan and Wen, Weisong},
  journal={IEEE Transactions on Intelligent Transportation Systems},
  title={pyrtklib: An Open-Source Package for Tightly Coupled Deep Learning and GNSS Integration for Positioning in Urban Canyons},
  year={2025},
  volume={26},
  number={7},
  pages={10652-10662},
  doi={10.1109/TITS.2025.3552691}
}
```

```latex
@inproceedings{hu2023fisheye,
  title={Fisheye camera aided NLOS exclusion and learning-based pseudorange correction},
  author={Hu, Runzhi and Wen, Weisong and Hsu, Li-ta},
  booktitle={2023 IEEE 26th International Conference on Intelligent Transportation Systems (ITSC)},
  pages={1--8},
  year={2023},
  organization={IEEE}
}
```
