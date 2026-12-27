# Changelog

All notable historical changes and announcements for `pyrtklib` are archived in this file.

---

## v0.3.0 (2026-12)

- Migrated upstream RTKLIB to an unmodified [`tomojitakasu/RTKLIB` `v2.4.3-b34`](https://github.com/tomojitakasu/RTKLIB) Git submodule with automated AST-based binding generation (`gen_rtk.py`), `pybind11 v3.0.4`, PEP 561 `.pyi` type stubs (`py.typed`), and non-intrusive build-time shims (macOS high baud rates, bounds-safe `strsetopt`, 8 MB server worker thread stacks, and first-iteration `pntpos` atmosphere variable initialization).
- Replaced raw pointer wrappers with zero-copy NumPy buffers (`numpy.ndarray` struct field views, strided struct-array column views such as `obs.data.P` / `obs.data.SNR`, and C/F-order 2D matrix support) and AddressSanitizer-verified bounds-checked `CArray` containers (`BufferLease` lifetime tracking, `.copy()`, copy-on-realloc promotion, thread-safe read-only `strsvr_t` / `rtksvr_t` / `gis_t` snapshots, and isolated `prcopt_default` / `solopt_default` copies).
- Added first-class Windows Unicode (`UTF-16`), `>260`-character extended-length path, `/` & `\` wildcard, and `pathlib.Path` (`os.PathLike`) support across all file readers/writers, `FileWrapper`, `postpos`, and `expath`.
- Retained backward compatibility (`zeros()`, legacy `Arr1D*` / `Arr2D*` constructors, `.ptr`, and `_StateArray` 1D/2D `rtk.P` indexing) for `TASGNSS` and `TDL-GNSS`.
- Added prebuilt wheel support for **Python 3.8–3.14** across Linux (`x86_64`), macOS (`arm64` & `x86_64`), and Windows (`amd64`).

---

## 2025.10.03

- Added official Python 3.12 and 3.13 wheel support (deprecating Python 3.6 and 3.7).
- Introduced [`pyrtklib_demo5`](https://github.com/IPNL-POLYU/pyrtklib_demo5) (`rtklib_demo5`) and the Pythonic GNSS frontend [`TASGNSS`](https://github.com/PolyU-TASLAB/TASGNSS).
- Paper published in *IEEE Transactions on Intelligent Transportation Systems* (Vol. 26, No. 7, pp. 10652–10662, 2025, DOI: `10.1109/TITS.2025.3552691`).

## 2024.10.25

- Open-sourced the light-urban GNSS benchmark dataset with LOS/NLOS labels and multi-sensor data in [`KLTDataset`](https://github.com/ebhrz/KLTDataset).
- Reorganized example scripts and sample observation data into the `example/` folder to avoid local import shadowing.

## 2024.09.23

- Released preprint of *pyrtklib: An Open-Source Package for Tightly Coupled Deep Learning and GNSS Integration for Positioning in Urban Canyons* on [arXiv:2409.12996](https://arxiv.org/abs/2409.12996).

## 2024.09.22 — v0.2.7

- Introduced experimental tightly coupled deep learning and GNSS integration support (see [`TDL-GNSS`](https://github.com/ebhrz/TDL-GNSS)).
- Added `FileWrapper` (with `cleareof()`) to manage `FILE*` descriptors safely alongside `(const char *filename, const char *mode)` overloads.

## 2024.07.10

- Automated multi-platform wheel builds via GitHub Actions across Linux, macOS (`arm64` & `x86_64`), and Windows (`amd64`).

## 2024.07.08 — v0.2.6

- Corrected `PRNQZS` and `PRNIRN` macro bindings.
- Fixed missing null-terminator (`'\0'`) allocation in `convertChar` and element copy size in `convertType` inside `cbind.h`.

## 2023.11.23 — v0.2.5

- Moved compiled extension binary inside the `pyrtklib/` package directory so IDEs discover `.pyi` type stubs automatically.

## 2023.11.07 — v0.2.4

- Updated bundled RTKLIB source to `2.4.3 b34` (BeiDou PRN support up to 63) and pruned unimplemented declarations (`readfcb`, `init_cmr`, `free_cmr`, `update_cmr`).

## 2023.11.05 — v0.2.3

- Replaced binding macros with C++ templates, added string constructor for `Arr1Dchar`, added pointer-field setters, added `(filename, mode)` overloads for `FILE*` functions, and fixed macOS `_POSIX_C_SOURCE` `strtok_r` crash.

## 2023.10.14

- Published initial `pyrtklib` package on PyPI (`pip install pyrtklib`).
