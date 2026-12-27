# PyRTKLIB -- A bridge between AI and GNSS.

## News

### v0.3.0 — Zero-Copy NumPy, Memory-Safe `CArray`, Full Windows Path Support & RTKLIB `v2.4.3-b34` Submodule

**`v0.3.0` is a major architectural upgrade** that completely rebuilds `pyrtklib` around **strict memory safety**, a **brand-new zero-copy NumPy-native interface**, and **first-class cross-platform / Windows file path support**. Earlier versions exposed raw C pointer wrappers (`Arr1D*` / `Arr2D*` and `.ptr`) without bounds or lifetime protection—where out-of-range indexing, C `realloc`, or `freeobs` / `freenav` could easily trigger segmentation faults, use-after-free, or memory leaks—and failed on Windows forward-slash wildcards, non-ASCII/Chinese paths, or paths longer than 260 characters. Starting in `v0.3.0`, numeric fields and buffers work directly as zero-copy `numpy.ndarray` views (including vectorized struct column views such as `obs.data.P` and `obs.data.SNR`), struct arrays use bounds-checked `CArray` containers backed by AddressSanitizer-verified reference-counted buffer leases, file APIs natively accept `pathlib.Path` and Unicode/long Windows paths, and functions accept structs, slices, `pyrtklib.zeros(...)`, and `bytearray` directly **without `.ptr`**. **New code should adopt the modern NumPy + `zeros()` + `pathlib.Path` interface**; the old `Arr1D*` / `Arr2D*` constructors and `.ptr` accessors are **retained solely for backward compatibility**.

1. **Unmodified [`tomojitakasu/RTKLIB` `v2.4.3-b34`](https://github.com/tomojitakasu/RTKLIB) Git submodule** with automated AST-based binding generation (`gen_rtk.py`), complete PEP 561 `.pyi` type stubs (`py.typed`), and non-intrusive build-time shims (macOS high baud rates, bounds-safe `strsetopt`, 8 MB server worker stacks, and first-iteration `pntpos` atmosphere variable initialization).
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
   - Prebuilt wheels for **Python 3.8–3.14** across Linux (`x86_64`), macOS (`arm64` & `x86_64`), and Windows (`amd64`), powered by `pybind11 v3.0.4`.

### 2025.10.03
We now support python 3.12 and 3.13. And we roughly adapt pyrtklib5 binding to [rtklib_demo5 2.5.0 EX](https://github.com/rtklibexplorer/RTKLIB). But it's not fully tested. Please kindly report issue when you have trouble. And we have a more pythonic frontend called [TASGNSS](https://github.com/PolyU-TASLAB/TASGNSS). Feel free to have try.

Our paper has been successfully published in *IEEE Transactions on Intelligent Transportation Systems*! If you find our tool useful, please cite our paper, thanks so much!
```latex
@ARTICLE{10965937,
  author={Hu, Runzhi and Xu, Penghui and Zhong, Yihan and Wen, Weisong},
  journal={IEEE Transactions on Intelligent Transportation Systems}, 
  title={pyrtklib: An Open-Source Package for Tightly Coupled Deep Learning and GNSS Integration for Positioning in Urban Canyons}, 
  year={2025},
  volume={26},
  number={7},
  pages={10652-10662},
  keywords={Global navigation satellite system;Deep learning;Python;Artificial intelligence;Weight measurement;Satellites;Receivers;Mathematical models;Training;Position measurement;Artificial intelligence;deep learning;GNSS;RTKLIB},
  doi={10.1109/TITS.2025.3552691}}
```

Note that Python 3.6 and 3.7 will be no longer supported in the future possible update, while Python 3.12 and 3.13 are now officially supported.

| Python | Linux(After 2010) | Macos Sonoma(M1) | Macos Ventura(Intel)| Windows |
| :----: | :----: | :----: | :----: | :----: |
| 3.6 | &#x274C; | &#x274C; | &#x274C; |  &#x2705; |
| 3.7 | &#x2705; | &#x274C; | &#x274C; |  &#x2705; |
| 3.8 | &#x2705; | &#x2705; | &#x2705; |  &#x2705; |
| 3.9 | &#x2705; | &#x2705; | &#x2705; |  &#x2705; |
| 3.10 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.11 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.12 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.13 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |


### 2024.10.25

1. We opensourced a new light urban dataset with LOS/NLOS label and other sensor data. Please find and play in [KLTDatset](https://github.com/ebhrz/KLTDataset).

2. We optimized the file structure, and put the example script to the example folder to avoid error importing issue. The example observation data is also uploaded to the folder.

### 2024.09.23

The preprint version of our paper ***pyrtklib*: An open-source package for tightly coupled deep learning and GNSS integration for positioning in urban canyons** is now available on [arxiv](https://arxiv.org/abs/2409.12996).

We would greatly appreciate it if you could cite our work:
```latex
@misc{hu2024pyrtklibopensourcepackagetightly,
      title={pyrtklib: An open-source package for tightly coupled deep learning and GNSS integration for positioning in urban canyons}, 
      author={Runzhi Hu and Penghui Xu and Yihan Zhong and Weisong Wen},
      year={2024},
      eprint={2409.12996},
      archivePrefix={arXiv},
      primaryClass={cs.LG},
      url={https://arxiv.org/abs/2409.12996}, 
}
```

### 2024.09.22 v0.2.7 Experimental Features - Tightly coupled deep learning and GNSS integration
1. **A tightly coupled deep learning and GNSS integration subsystem** is currently under development and several useful functions are implemented(e.g. weight least squares in rtk_util.py)! For more details, please refer to the dev repo [TDL-GNSS](https://github.com/ebhrz/TDL-GNSS).

2. A **File Wrapper** has been introduced to manage the context of file descriptors. In previous versions, the file handler lacked proper context management. In this version, the "FILE*" parameters are replaced by a `FileWrapper`. For more details, refer to the definition in `cbind.h`. Additionally, the previous expansion `const char *filename, const char *mode` is still supported.

   Here is an example: Suppose you need to use an RTCM stream from an NTRIP server, and the file may be updated frequently. We can use the following program to create a `FileWrapper`:

   ```python
   import pyrtklib as prl
   
   def get_rtcmf(rtcm, fp):
       ret = 1
       while ret != -2:
           ret = prl.input_rtcm3f(rtcm, fp)
       fp.cleareof()  # Clears EOF to continue reading
       return rtcm
   
   rtcm = prl.rtcm_t()
   prl.init_rtcm(rtcm)
   eph_file = prl.FileWrapper("eph.rtcm3", "rb")
   get_rtcmf(rtcm, eph_file)
   ```
    Note that the cleareof() method uses clearerr() to reset the EOF status of file reading, allowing the program to continue reading from where it left off rather than starting from the beginning.

### 2024.07.10 Add windows support

The release packages now are built with github actions. And windows support is testing. They are available on linux, macos, and windows now. If you find any bug, please submit issues.

| Python | Linux(After 2010) | Macos Sonoma(M1) | Macos Ventura(Intel)| Windows |
| :----: | :----: | :----: | :----: | :----: |
| 3.6 | &#x274C; | &#x274C; | &#x274C; |  &#x2705; |
| 3.7 | &#x2705; | &#x274C; | &#x274C; |  &#x2705; |
| 3.8 | &#x2705; | &#x2705; | &#x2705; |  &#x2705; |
| 3.9 | &#x2705; | &#x2705; | &#x2705; |  &#x2705; |
| 3.10 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.11 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |

### 2024.07.08 v0.2.6 Bug fix

* The attributions about PRNQZS and PRNIRN are set to the right number now.
* In cbind.h, I forgot to allocate one more byte for string to store '\0', thus segmentation fault may occur in function "convertChar" (I met several times). Besides, in convertType, the copy size is not correct and only the first object is copied. All the bugs now have been fixed.

### 2023.11.23 v0.2.5 Optimize the folder structure

In previous versions, the .so file is directly in site-packages folder, which is disgusting. To let the code editor can make use of the .pyi, the .so file is moved, and is loaded by the init.py file now.

### 2023.11.07 v0.2.4 Update the rtklib to 2.4.3 b34

I found that there is a more recent branch on rtklib, thus I update the rtklib to 2.4.3 b34.

* The support number of Beidou up to 63
* No implementation functions are deleted. I don't know why they remain in the source code.
  * readfcb
  * init_cmr
  * free_cmr
  * update_cmr
* And these files are deleted
  * delete pyrtklib/rtksrc/qzslex.c
  * delete pyrtklib/rtksrc/rcv/gw10.c
  * delete pyrtklib/rtksrc/rcv/rcvlex.c

### 2023.11.05 v0.2.3 Bug fix and code optimization

This version contains follow updates:

1. Using template binding functions to replace binding macros.
2. Arr1Dchar now has an own constructor and can be constructed from a python string.
   ```python
   output_path = Arr1Dchar("pyexample_output.txt")
   ```
3. Now all the pointer member in structure has a setter function, you can directly modify it like:
   ```python
   obs = obs_t()
   data = Arr1Dobsd_t(100)
   obs.data = data
   obs.n = len(data)
   obs.nmax = obs.n
   ```
   But it's not recommended to do so, because this may lead memory leakage. Many pointers in rtklib may refer to anther variable, thus, call free() to directly clear it may cause other problems. Please make sure you won't modify it too often.
4. obs.set_data() has been removed.
5. "FILE*" params in functions (input_ubxf, input_rawf e.g.) is devided into "const char *filename, const char *mode", the file open operation will be processed in the overloaded function. Here is an example.
   ```python
   raw = raw_t()
   ret = input_rawt(raw,STRFMT_UBX,Arr1Dchar("example.ubx"),Arr1Dchar("rb"))
   ```
6. Fix a serious bug on MacOS in rtkcmn.c. On MacOS (or BSD), _POSIX_C_SOURCE should larger than 199309, or the function strtok_r will have a different behavior, and make segmentation fault.
7. Optimized the example.

### 2023.10.14 Install via pip

**Big Progress!!!!**

Now you can install it via pip
```
pip install pyrtklib
```

## Introduction
This is a Python binding for [RTKLIB](https://github.com/tomojitakasu/RTKLIB), the most popular GNSS-RTK positioning C library. However, many researchers are currently using Python for research, especially in deep learning field. Thus, we implement this Python interface of RTKLIB to build a bridge between Python and positioning. By means of RTKLIB, you can easily read data from rinex file and process the positioning using the methods provided by RTKLIB, such as SPP, RTK, PPP.

If you want to use the rtklib deeply, please refer to the [point position example](https://github.com/IPNL-POLYU/pyrtklib/blob/main/example/example_pntpos.py).

If you just need the result, please refer to the [post position example](https://github.com/IPNL-POLYU/pyrtklib/blob/main/example/example_postpos.py).

**If you want to use the rtklib version based on [rtklibexplorer/rtklib_demo5](https://github.com/rtklibexplorer/RTKLIB), please refer to [pyrtklib_demo5](https://github.com/IPNL-POLYU/pyrtklib_demo5).**

### Why pyrtklib?

| Project | [pyrtklib](https://github.com/IPNL-POLYU/pyrtklib) | [rtklib-py](https://github.com/rtklibexplorer/rtklib-py) | [pyRTKLib](https://github.com/alainmuls/pyRTKLib/) |
| :----: | :----: | :----: | :----: |
| Author  | Runzhi Hu | Tim Everett | Alain Muls|
| Implementation Method| C++ with pybind11 | Pure python | Directly use rtklib binary |
| pros    | All functions and structures in rtklib are available.| Modern and easy interface| easy to plot |
| cons | Interfaces are in C style, need further wrapping for convenience | No support for BDS, and only supports PPK solutions currently.| More focus on plotting, can't be used for deep process of positioning |
| Installation| pip install | git clone | git clone|


<table>
<tr sytle="font-size:10px">
<td width='50%' style="vertical-align:top;">

![Python Code](https://github.com/IPNL-POLYU/pyrtklib/blob/main/image/rtkpy.png?raw=true)

</td>
<td width='50%' style="vertical-align:top;">

![C Code](https://github.com/IPNL-POLYU/pyrtklib/blob/main/image/rtkc.png?raw=true)

</td>
</tr>
</table>



## Installation
### Install Via Pip (**Recommend**)
```
pip install pyrtklib
```
The package relies on both system version and python version. The release packages are built with github actions. They are available on linux, macos, and windows now.


| Python | Linux (`manylinux_x86_64`) | macOS Apple Silicon (`arm64`) | macOS Intel (`x86_64`) | Windows (`amd64`) |
| :----: | :----: | :----: | :----: | :----: |
| 3.8 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.9 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.10 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.11 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.12 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.13 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |
| 3.14 | &#x2705; | &#x2705; | &#x2705; | &#x2705; |


### NumPy and RTKLIB 0.3.0

Numeric views share memory with the underlying struct. Use native-endian,
writable contiguous output buffers. Matrix routines such as `matmul` and
`lsq` accept C- and Fortran-order 2D matrices. Fortran-order arrays avoid a
layout conversion. Flat buffers retain RTKLIB's column-major convention.
Use a nonempty epoch of at most `MAXOBS` observations per receiver and
supply required outputs, including `lsq`'s covariance matrix.

`rtk.P` and `rtk.Pa` are Fortran-order 2D covariance views (`rtk.P[i, j]`,
`rtk.P[i, :]`, or `np.asarray(rtk.P)`); single-integer/1D slice indexing
(`rtk.P[k]`) and `.ptr` are retained for legacy flat column-major access.
Running stream and RTK servers expose thread-safe read-only byte/config
snapshots (`strsvr.buff`, `strsvr.pbuf`, `strsvr.conv`, `rtksvr.buff`,
`rtksvr.pbuf`, `rtksvr.sbuf`), and `gis.data` returns detached layer lists.

### File paths

Pass a string or a `pathlib.Path` to file readers, `FileWrapper` and
`postpos`. Existing byte strings and `Arr1Dchar` inputs still work.
On Windows, either slash works for local files, including Unicode names and
wildcard patterns. Use `"D:/data/test.obs"` or a raw string such as
`r"D:\data\test.obs"` to avoid Python escape sequences.

Relative paths start at the current working directory. For data beside a
script, use `Path(__file__).resolve().parent / "data" / "test.obs"`.
In a notebook, check `Path.cwd()` or supply an absolute path. On Windows,
a missing RINEX input issues a warning with the resolved path. On Linux
and macOS the original status-only behavior and native filename matching
are preserved. Check the return code and record counts for each read.

RTKLIB still uses fixed-size path buffers. Keep input and expanded paths
under 1024 encoded bytes and leave room for generated output suffixes.
This limit does not apply to direct `FileWrapper` calls.
Compressed files require the corresponding external tools on PATH.

### Build from source

Use Python 3.8 or newer, CMake 3.15 or newer, and C99 and C++17 compilers.
The RTKLIB source is a pinned Git submodule. For an existing checkout, run
`git submodule update --init --recursive` before building.

```shell
git clone --recurse-submodules https://github.com/IPNL-POLYU/pyrtklib.git
cd pyrtklib
python -m pip install .
```
Then you can use this lib by importing it.
```python
from pyrtklib import *
```
## Key Feature & Usage (`v0.3.0`)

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
   snr_raw = obs.data.SNR * prl.SNR_UNIT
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

3. **Safe bounds checking & lifetime management**:
   - All `Arr1D<Struct>` / `Arr2D<Struct>` views (`obs.data`, `nav.eph`, `rtk.ssat`, slices `obs.data[i:j]`, and iterators) check bounds (`IndexError` on out-of-range indices, negative indexing supported) and pin underlying C buffers automatically across `realloc` or `freeobs`/`freenav`.
   - Writable `char*` output arguments (such as `pntpos` `msg` or `satno2id` `id`) accept `Arr1Dchar(n)` / `bytearray`; read-only `const char*` inputs accept standard Python `str`.

For complete examples, see [`example/example_pntpos.py`](https://github.com/IPNL-POLYU/pyrtklib/blob/main/example/example_pntpos.py) and [`example/example_postpos.py`](https://github.com/IPNL-POLYU/pyrtklib/blob/main/example/example_postpos.py).

## Citation
If you find this tool useful, you can cite our paper as:
```latex
@ARTICLE{10965937,
  author={Hu, Runzhi and Xu, Penghui and Zhong, Yihan and Wen, Weisong},
  journal={IEEE Transactions on Intelligent Transportation Systems}, 
  title={pyrtklib: An Open-Source Package for Tightly Coupled Deep Learning and GNSS Integration for Positioning in Urban Canyons}, 
  year={2025},
  volume={26},
  number={7},
  pages={10652-10662},
  keywords={Global navigation satellite system;Deep learning;Python;Artificial intelligence;Weight measurement;Satellites;Receivers;Mathematical models;Training;Position measurement;Artificial intelligence;deep learning;GNSS;RTKLIB},
  doi={10.1109/TITS.2025.3552691}}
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
