import ast
import ctypes
import ctypes.wintypes as wt
import gc
import inspect
import keyword
import os
import pathlib
import sys
import tempfile

import numpy as np
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG_NAME = "pyrtklib5" if (REPO_ROOT / "pyrtklib5").is_dir() else "pyrtklib"
if os.environ.get("PYRTKLIB_TEST_INSTALLED") != "1" and str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

prl = __import__(PKG_NAME)

DATA_DIR = REPO_ROOT / "example" / "data"
OBS_FILE = str(DATA_DIR / "F9P_211203_061807.obs")
NAV_FILE = str(DATA_DIR / "BRDC00IGS_R_20213370000_01D_MN.rnx")


def _commit_mb() -> float:
    if os.name != "nt":
        return 0.0

    class PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("PageFaultCount", wt.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = wt.HANDLE
    psapi = ctypes.windll.psapi
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
    psapi.GetProcessMemoryInfo.restype = wt.BOOL
    pmc = PMC()
    pmc.cb = ctypes.sizeof(pmc)
    assert psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return pmc.PagefileUsage / (1024.0 * 1024.0)


def _discover_struct_classes():
    structs = []
    for name in sorted(dir(prl)):
        if name.startswith("_") or name.startswith("Arr1D") or name.startswith("Arr2D"):
            continue
        obj = getattr(prl, name)
        if inspect.isclass(obj) and hasattr(obj, "array") and hasattr(obj, "copy"):
            structs.append((name, obj))
    return structs


def test_pyi_stubs_ast_and_symbol_parity():
    pkg_dir = pathlib.Path(prl.__file__).resolve().parent
    ext_pyi = pkg_dir / f"{PKG_NAME}.pyi"
    init_pyi = pkg_dir / "__init__.pyi"
    py_typed = pkg_dir / "py.typed"

    assert ext_pyi.exists(), f"Missing {ext_pyi}"
    assert init_pyi.exists(), f"Missing {init_pyi}"
    assert py_typed.exists(), f"Missing {py_typed}"

    ext_tree = ast.parse(ext_pyi.read_text(encoding="utf-8"), filename=str(ext_pyi))
    init_tree = ast.parse(init_pyi.read_text(encoding="utf-8"), filename=str(init_pyi))

    defined_names = set()
    for tree in (ext_tree, init_tree):
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                defined_names.add(node.name)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                defined_names.add(node.target.id)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        defined_names.add(t.id)

    for sym in prl.__all__:
        if keyword.iskeyword(sym) or " " in sym:
            continue
        assert sym in defined_names, f"Exported symbol {sym!r} missing from .pyi stubs"

    # Keyword aliases: sta_t.del / sta_t.del_ and prl.lambda / prl.lambda_
    sta = prl.sta_t()
    sta.del_[0] = 1.25
    assert getattr(sta, "del")[0] == 1.25
    sta_arr = prl.sta_t.array(2)
    sta_arr[1].del_[2] = 4.5
    assert sta_arr.del_[1, 2] == 4.5
    assert getattr(sta_arr, "del")[1, 2] == 4.5
    assert callable(prl.lambda_) and callable(getattr(prl, "lambda"))


def test_all_structs_and_strided_columns_roundtrip():
    structs = _discover_struct_classes()
    assert len(structs) >= 55

    non_copyable_runtime = {"rtksvr_t", "strsvr_t", "stream_t", "strconv_t", "gis_t", "gisd_t"}
    checked_cols = 0
    for sname, cls in structs:
        s = cls()
        assert s.ptr is s
        if sname in non_copyable_runtime:
            with pytest.raises(TypeError):
                s.copy()
        else:
            s_copy = s.copy()
            assert s_copy is not s and isinstance(s_copy, cls)

        # Read every public attribute on single struct instance
        for attr in dir(s):
            if attr.startswith("__"):
                continue
            _ = getattr(s, attr)

        # Test empty array (n=0) and 3-element array + 2D array + zeros() factory
        empty = cls.array(0)
        assert len(empty) == 0 and not bool(empty) and list(empty) == []
        arr = cls.array(3)
        assert len(arr) == 3 and bool(arr)
        assert len(getattr(prl, f"Arr1D{sname}")(2)) == 2
        a2 = getattr(prl, f"Arr2D{sname}")(2, 3)
        assert a2.shape == (2, 3) and len(a2[1]) == 3
        assert len(prl.zeros(cls, 2)) == 2

        # Verify every strided NumPy column view matches element-by-element offsetof!
        for attr in dir(arr):
            if attr.startswith("_") or attr in ("ptr", "copy", "deepcopy"):
                continue
            if keyword.iskeyword(attr):
                continue
            col_empty = getattr(empty, attr)
            assert isinstance(col_empty, np.ndarray) and col_empty.shape[0] == 0

            col = getattr(arr, attr)
            assert isinstance(col, np.ndarray) and col.shape[0] == 3
            checked_cols += 1

            protected = {
                "rtk_t": {"nx", "na"},
                "strsvr_t": {"state", "nstr", "npb", "buffsize"},
                "rtksvr_t": {"state", "nb", "npb", "nsb", "buffsize"},
            }
            if attr in protected.get(sname, ()):
                assert not col.flags.writeable
                with pytest.raises(ValueError):
                    col[0] = 77
                continue
            # Write distinct sentinel at element index 1 and verify element attribute matches
            if col.ndim == 1:
                val = 77 if np.issubdtype(col.dtype, np.integer) else 19.25
                col[1] = val
                assert np.isclose(getattr(arr[1], attr), val)
                assert getattr(arr[0], attr) == 0
            elif col.ndim == 2 and col.shape[1] > 0:
                idx_c = min(1, col.shape[1] - 1)
                val = 55 if np.issubdtype(col.dtype, np.integer) else -13.75
                col[2, idx_c] = val
                assert np.isclose(getattr(arr[2], attr)[idx_c], val)
            elif col.ndim == 3 and col.shape[1] > 0 and col.shape[2] > 0:
                val = 33 if np.issubdtype(col.dtype, np.integer) else 6.5
                col[1, 0, 0] = val
                assert np.isclose(getattr(arr[1], attr)[0, 0], val)

    assert checked_cols > 250


def test_time_coord_matrix_kalman_and_lambda_ambiguity():
    # 1. Time round-trips
    ep = np.array([2024.0, 7.0, 15.0, 12.0, 34.0, 56.25], dtype=np.float64)
    gt = prl.epoch2time(ep)
    ep_out = np.zeros(6, dtype=np.float64)
    prl.time2epoch(gt, ep_out)
    assert np.allclose(ep, ep_out, atol=1e-6)

    week = np.zeros(1, dtype=np.int32)
    tow = prl.time2gpst(gt, week)
    gt2 = prl.gpst2time(int(week[0]), tow)
    assert abs(prl.timediff(gt, gt2)) < 1e-9

    gt_utc = prl.gpst2utc(gt)
    assert abs(prl.timediff(prl.utc2gpst(gt_utc), gt)) < 1e-9

    sbuf = prl.Arr1Dchar(64)
    prl.time2str(gt, sbuf, 3)
    assert "2024/07/15" in sbuf.ptr
    gt_parsed = prl.gtime_t()
    space_ts = sbuf.ptr.replace("/", " ").replace(":", " ")
    assert prl.str2time(space_ts, 0, len(space_ts), gt_parsed) == 0
    assert abs(prl.timediff(gt, gt_parsed)) < 1e-3

    # 2. Coord & ENU & covariance transforms
    llh = np.array([22.304 * prl.D2R, 114.180 * prl.D2R, 35.0], dtype=np.float64)
    xyz = np.zeros(3, dtype=np.float64)
    prl.pos2ecef(llh, xyz)
    llh2 = np.zeros(3, dtype=np.float64)
    prl.ecef2pos(xyz, llh2)
    assert np.allclose(llh, llh2, atol=1e-9)

    enu_in = np.array([10.0, -25.0, 4.0], dtype=np.float64)
    r_vec = np.zeros(3, dtype=np.float64)
    enu_out = np.zeros(3, dtype=np.float64)
    prl.enu2ecef(llh, enu_in, r_vec)
    prl.ecef2enu(llh, r_vec, enu_out)
    assert np.allclose(enu_in, enu_out, atol=1e-9)

    P_enu = np.diag([4.0, 9.0, 16.0]).astype(np.float64, order="F")
    Q_xyz = np.zeros((3, 3), dtype=np.float64, order="F")
    P_back = np.zeros((3, 3), dtype=np.float64, order="F")
    prl.covecef(llh, P_enu, Q_xyz)
    prl.covenu(llh, Q_xyz, P_back)
    assert np.allclose(P_enu, P_back, atol=1e-9)

    # 2D array param function: tidedisp
    dr = np.zeros(3, dtype=np.float64)
    odisp = np.zeros((6, 11), dtype=np.float64)
    prl.tidedisp(gt_utc, xyz, 1, None, odisp, dr)
    assert np.all(np.isfinite(dr)) and np.linalg.norm(dr) < 2.0

    # 3. Linear algebra, lsq, Kalman filter, smoother
    A = np.array([[2.0, 1.0], [1.0, 3.0]], dtype=np.float64, order="F")
    A_inv = A.copy(order="F")
    assert prl.matinv(A_inv, 2) == 0
    assert np.allclose(A @ A_inv, np.eye(2), atol=1e-12)

    # RTKLIB lsq(A, y, n, m, x, Q): A is n x m (n unknowns, m measurements, column-major -> A_rtk = H.T)
    H = np.array([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], dtype=np.float64)
    y = np.array([1.0, 2.0, 3.0], dtype=np.float64)
    A_rtk = np.asfortranarray(H.T)
    x_lsq = np.zeros(2, dtype=np.float64)
    Q_lsq = np.zeros((2, 2), dtype=np.float64, order="F")
    assert prl.lsq(A_rtk, y, 2, 3, x_lsq, Q_lsq) == 0
    assert np.allclose(x_lsq, [1.0, 2.0], atol=1e-11)

    # Kalman filter: RTKLIB skips states with x[i] == 0.0 (uninitialized marker), so start non-zero
    xf = np.array([0.1, -0.1], dtype=np.float64)
    Pf = np.asfortranarray(np.eye(2, dtype=np.float64) * 10.0)
    Hk = np.asfortranarray(np.eye(2, dtype=np.float64))
    vk = np.array([1.4, -2.4], dtype=np.float64)  # innovation z - x0 -> posterior ~ [1.5, -2.5]
    Rk = np.asfortranarray(np.eye(2, dtype=np.float64) * 0.001)
    assert prl.filter(xf, Pf, Hk, vk, Rk, 2, 2) == 0
    assert np.allclose(xf, [1.5, -2.5], atol=1e-2)

    xs = np.zeros(2, dtype=np.float64)
    Qs = np.zeros((2, 2), dtype=np.float64, order="F")
    assert prl.smoother(xf, Pf, xf, Pf, 2, xs, Qs) == 0
    assert np.allclose(xs, xf, atol=1e-9)

    # 4. LAMBDA integer least-squares ambiguity resolution
    a_flt = np.array([1.04, 2.97, -3.96], dtype=np.float64)
    Q_amb = np.asfortranarray(
        np.array(
            [[0.04, 0.015, -0.01], [0.015, 0.05, 0.01], [-0.01, 0.01, 0.03]],
            dtype=np.float64,
        )
    )
    F_fix = np.zeros((3, 2), dtype=np.float64, order="F")
    s_norm = np.zeros(2, dtype=np.float64)
    assert prl.lambda_(3, 2, a_flt, Q_amb, F_fix, s_norm) == 0
    assert np.allclose(F_fix[:, 0], [1.0, 3.0, -4.0])
    assert s_norm[1] > s_norm[0] > 0.0


def test_stateful_rtkpos_and_reinit_safety():
    obs = prl.obs_t()
    nav = prl.nav_t()
    sta = prl.sta_t()
    assert prl.readrnx(OBS_FILE, 1, "", obs, nav, sta) == 1
    assert prl.readrnx(NAV_FILE, 1, "", obs, nav, sta) == 1
    prl.sortobs(obs)
    prl.uniqnav(nav)

    opt = prl.prcopt_default
    opt.mode = prl.PMODE_SINGLE
    opt.navsys = prl.SYS_ALL

    rtk = prl.rtk_t()
    prl.rtkinit(rtk, opt)
    # Re-init on an already-initialized rtk_t must not leak or crash!
    for _ in range(10):
        prl.rtkinit(rtk, opt)

    # Run rtkpos across first 5 epochs
    idx = 0
    solved = 0
    for _ in range(5):
        t0 = obs.data[idx].time
        m = 0
        while idx + m < obs.n and abs(prl.timediff(obs.data[idx + m].time, t0)) <= 0.05:
            m += 1
        ret = prl.rtkpos(rtk, obs.data[idx : idx + m], m, nav)
        if ret == 1:
            assert rtk.sol.stat == prl.SOLQ_SINGLE
            solved += 1
        idx += m
    assert solved >= 3

    # Verify live zero-copy rtk.x, rtk.P, and rtk.ssat strided columns
    assert rtk.x is not None and rtk.P is not None
    assert rtk.P.flags.f_contiguous
    if rtk.nx > 0:
        rtk.x[0] += 1.0
        assert np.isfinite(rtk.x[0])
    azel_col = rtk.ssat.azel
    assert azel_col.shape == (prl.MAXSAT, 2)
    assert np.any(azel_col[:, 1] > 0)

    sbuf = prl.Arr1Dchar(4096)
    n_chars = prl.rtkoutstat(rtk, sbuf) if PKG_NAME == "pyrtklib" else prl.rtkoutstat(rtk, 1, sbuf)
    assert n_chars >= 0

    # PPP state count
    opt_ppp = prl.prcopt_default
    opt_ppp.mode = prl.PMODE_PPP_KINEMA
    assert prl.pppnx(opt_ppp) > 3

    prl.rtkfree(rtk)
    assert rtk.x is None and rtk.P is None


def test_rtcm3_encode_decode_roundtrip_and_raw_rnxctr():
    # 1. RTCM3 encode (1005 station + 1074 GPS MSM4) -> byte-by-byte decode
    enc = prl.rtcm_t()
    assert prl.init_rtcm(enc) == 1
    # Re-init safety check
    assert prl.init_rtcm(enc) == 1

    enc.staid = 123
    enc.time = prl.gpst2time(2200, 100000.0)
    enc.sta.pos[:] = [-2414266.92, 5386768.99, 2407460.03]

    obs_rec = prl.Arr1Dobsd_t(1)
    obs_rec[0].time = enc.time
    obs_rec[0].sat = prl.satno(prl.SYS_GPS, 5)
    obs_rec[0].rcv = 1
    obs_rec[0].code[0] = prl.CODE_L1C
    obs_rec[0].P[0] = 21456789.12
    obs_rec[0].L[0] = 112756123.45
    obs_rec[0].SNR[0] = 42.0 if PKG_NAME == "pyrtklib5" else int(42.0 / prl.SNR_UNIT)
    enc.obs.data = obs_rec

    assert prl.gen_rtcm3(enc, 1005, 0, 0) == 1
    pkt_1005 = bytes(np.array(enc.buff[: enc.nbyte], dtype=np.uint8))
    assert len(pkt_1005) > 10

    assert prl.gen_rtcm3(enc, 1074, 0, 0) == 1
    pkt_1074 = bytes(np.array(enc.buff[: enc.nbyte], dtype=np.uint8))
    assert len(pkt_1074) > 10

    dec = prl.rtcm_t()
    assert prl.init_rtcm(dec) == 1
    dec.time = enc.time

    codes_1005 = [prl.input_rtcm3(dec, b) for b in pkt_1005]
    assert 5 in codes_1005
    assert np.allclose(dec.sta.pos, enc.sta.pos, atol=1e-3)

    codes_1074 = [prl.input_rtcm3(dec, b) for b in pkt_1074]
    assert 1 in codes_1074
    assert dec.obs.n == 1
    assert dec.obs.data[0].sat == obs_rec[0].sat
    assert abs(dec.obs.data[0].P[0] - obs_rec[0].P[0]) < 0.05

    prl.free_rtcm(enc)
    prl.free_rtcm(dec)
    assert obs_rec[0].sat == prl.satno(prl.SYS_GPS, 5)  # borrowed obs_rec not double-freed!

    # 2. raw_t init / re-init / free across receiver formats
    raw = prl.raw_t()
    for fmt in (prl.STRFMT_UBX, prl.STRFMT_SEPT, prl.STRFMT_OEM4):
        assert prl.init_raw(raw, fmt) == 1
    prl.free_raw(raw)

    # 3. rnxctr_t streaming RINEX reader
    rnx = prl.rnxctr_t()
    assert prl.init_rnxctr(rnx) == 1
    with prl.FileWrapper(OBS_FILE, "r") as fw:
        assert prl.open_rnxctr(rnx, fw) == 1
        ret = prl.input_rnxctr(rnx, fw)
        assert ret == 1 and rnx.obs.n > 0
    prl.free_rnxctr(rnx)


def test_options_solbuf_stream_and_server_lifecycle():
    # 1. Options system
    opt = prl.searchopt("pos1-posmode", prl.sysopts)
    assert opt is not None and opt.name == "pos1-posmode"
    sbuf = prl.Arr1Dchar(256)
    assert prl.opt2str(opt, sbuf) > 0
    assert len(sbuf.ptr) > 0

    with tempfile.TemporaryDirectory() as td:
        opt_file = os.path.join(td, "test.conf")
        prl.resetsysopts()
        assert prl.saveopts(opt_file, "w", "test comment", prl.sysopts) == 1
        assert prl.loadopts(opt_file, prl.sysopts) == 1

        popt = prl.prcopt_t()
        sopt = prl.solopt_t()
        fopt = prl.filopt_t()
        prl.getsysopts(popt, sopt, fopt)
        prl.setsysopts(popt, sopt, fopt)

        # 2. Solution buffer I/O
        sb = prl.solbuf_t()
        prl.initsolbuf(sb, 0, 0)
        # Re-init with borrowed array must safely unbind without leaking
        sb.data = prl.Arr1Dsol_t(2)
        prl.initsolbuf(sb, 0, 0)

        for k in range(5):
            sol = prl.sol_t()
            sol.time = prl.gpst2time(2200, 100.0 + k)
            sol.stat = prl.SOLQ_SINGLE
            sol.ns = 8
            sol.rr[:3] = [-2414266.0 + k, 5386768.0, 2407460.0]
            sol.qr[:3] = [1.0, 1.0, 1.0]
            assert prl.addsol(sb, sol) == 1
        assert sb.n == 5
        assert sb.data.rr.shape == (5, 6)
        assert np.isclose(sb.data.rr[4, 0], -2414262.0)

        prl.freesolbuf(sb)
        assert sb.n == 0

        # 3. File stream write -> read round-trip
        stream_path = os.path.join(td, "stream.bin")
        prl.strinitcom()
        sw = prl.stream_t()
        prl.strinit(sw)
        assert prl.stropen(sw, prl.STR_FILE, prl.STR_MODE_W, stream_path) == 1
        payload = np.arange(32, dtype=np.uint8)
        nw = prl.strwrite(sw, payload, 32)
        assert nw == 32
        prl.strclose(sw)

        sr = prl.stream_t()
        prl.strinit(sr)
        assert prl.stropen(sr, prl.STR_FILE, prl.STR_MODE_R, stream_path) == 1
        rx = np.zeros(32, dtype=np.uint8)
        nr = prl.strread(sr, rx, 32)
        assert nr == 32 and np.array_equal(rx, payload)
        prl.strclose(sr)

    # 4. Stream converter & server init/free
    conv = prl.strconvnew(prl.STRFMT_RTCM3, prl.STRFMT_RTCM3, "1005(1)", 1, 0, "")
    assert conv is not None
    prl.strconvfree(conv)

    strsvr = prl.strsvr_t()
    prl.strsvrinit(strsvr, 1)
    assert hasattr(prl, "strsvrstart")

    rtksvr = prl.rtksvr_t()
    assert prl.rtksvrinit(rtksvr) == 1
    prl.rtksvrfree(rtksvr)


def test_adversarial_buffer_unlock_gc_cycles_and_memory_ceiling():
    # 1. Buffer unlock guarantee when later argument throws TypeError!
    arr = np.zeros(3, dtype=np.float64)
    for _ in range(50):
        with pytest.raises(TypeError):
            prl.ecef2pos(arr, "not_a_writable_float64_buffer")
        with pytest.raises(TypeError):
            prl.lsq(np.zeros((2, 3), dtype=np.float64, order="F"), arr, 2, 3, arr, "bad_Q")
    # If PyBuffer_Release was skipped even once, resize(refcheck=True) raises ValueError!
    arr.resize((12,), refcheck=True)
    assert arr.shape == (12,)

    # 2. `from <pkg> import *` default isolation check
    ns1 = {}
    exec(f"from {PKG_NAME} import *", ns1)
    orig_mode = ns1["prcopt_default"].mode
    ns1["prcopt_default"].mode = prl.PMODE_PPP_STATIC
    ns2 = {}
    exec(f"from {PKG_NAME} import *", ns2)
    assert ns2["prcopt_default"].mode == orig_mode

    # 3. Adversarial GC cycles + chained borrow/reassignment + commit-charge leak check
    for _ in range(10):
        o = prl.obs_t()
        o.self_cycle = o
        o.data = prl.Arr1Dobsd_t(32)
        del o
    gc.collect()
    m0 = _commit_mb()

    for k in range(300):
        o = prl.obs_t()
        o.self_cycle = o
        a1 = prl.Arr1Dobsd_t(64)
        a1[0].time.time = 1700000000 + k
        o.data = a1
        del a1
        t_hold = o.data[0].time
        p_hold = o.data.P
        o.data = prl.Arr1Dobsd_t(16)
        assert t_hold.time == 1700000000 + k
        assert p_hold.shape[0] == 64
        o.data = o.data[2:10]
        assert o.n == 8
        o.data = None
        assert o.n == 0
        del o, t_hold, p_hold
        if k % 50 == 0:
            gc.collect()

    gc.collect()
    m1 = _commit_mb()
    if os.name == "nt":
        assert (m1 - m0) < 2.0, f"Commit charge grew by {m1 - m0:.2f} MB ({m0:.2f} -> {m1:.2f} MB)"


def test_memory_safety_audit_regressions():
    # 1. sysopts exact count (no overrun past "" terminator) and read-only guard
    expected_sysopts = 128 if PKG_NAME == "pyrtklib5" else 112
    assert len(prl.sysopts) == expected_sysopts
    assert all(prl.sysopts[i].name for i in range(len(prl.sysopts)))
    with pytest.raises(TypeError):
        prl.sysopts[0] = prl.opt_t()

    # 2. Deep .copy() & by-value nested struct assignment (no double-free / aliasing)
    obs, nav, _ = prl.obs_t(), prl.nav_t(), prl.sta_t()
    assert prl.readrnx(OBS_FILE, 1, "", obs, nav, None) == 1
    assert prl.readrnx(NAV_FILE, 1, "", obs, nav, None) == 1
    sat0 = int(obs.data[0].sat)
    obs_cp = obs.copy()
    nav_cp = nav.copy()
    obs_cp.data[0].sat = 250
    assert int(obs.data[0].sat) == sat0
    del obs_cp, nav_cp
    gc.collect()
    assert int(obs.data[0].sat) == sat0

    svr = prl.rtksvr_t()
    svr.nav = nav
    raw = prl.raw_t()
    assert prl.init_raw(raw, prl.STRFMT_UBX) == 1
    raw.obs = obs
    arr_obs = prl.Arr1Dobs_t(1)
    arr_obs[0] = obs
    del obs, nav
    gc.collect()
    assert int(arr_obs[0].data[0].sat) == sat0
    prl.free_raw(raw)
    del svr, arr_obs
    gc.collect()

    # 3. Nested struct borrow anchors survive temporary wrapper GC
    rtcm = prl.rtcm_t()
    rtcm.obs.data = prl.Arr1Dobsd_t(4)
    gc.collect()
    rtcm.obs.data[0].sat = 17
    assert int(rtcm.obs.data[0].sat) == 17

    # 4. Lazy view clamping when user inflates .n beyond capacity
    o_clamp = prl.obs_t()
    o_clamp.data = prl.Arr1Dobsd_t(2)
    o_clamp.n = 5000
    assert len(o_clamp.data) == 2
    assert o_clamp.data.P.shape[0] == 2
    with pytest.raises(IndexError):
        _ = o_clamp.data[4999]

    # 5. Retired views stay valid across freeobs, None assignment, rtkfree, re-init, and realloc
    o_ret = prl.obs_t()
    assert prl.readrnx(OBS_FILE, 1, "", o_ret, None, None) == 1
    elem_ref = o_ret.data[0]
    assert prl.readrnx(OBS_FILE, 1, "", o_ret, None, None) == 1
    elem_ref.sat = 33
    assert elem_ref.sat == 33
    prl.freeobs(o_ret)
    elem_ref.sat = 44
    assert elem_ref.sat == 44

    rtk = prl.rtk_t()
    prl.rtkinit(rtk, prl.prcopt_default)
    x_view = rtk.x
    prl.rtkfree(rtk)
    assert prl.dot(x_view, x_view, len(x_view)) == 0.0

    # 6. Idempotent strconvfree & argument validation guards
    conv = prl.strconvnew(prl.STRFMT_RTCM3, prl.STRFMT_RTCM3, "1005(1)", 1, 0, "")
    prl.strconvfree(conv)
    prl.strconvfree(conv)

    with pytest.raises(ValueError):
        prl.ecef2pos(None, np.zeros(3))
    with pytest.raises(ValueError):
        prl.ecef2pos(np.zeros(1), np.zeros(3))
    with pytest.raises(TypeError):
        prl.time2str(prl.gpst2time(2200, 1.0), "", 3)
    with pytest.raises(ValueError):
        prl.rtkinit(prl.rtk_t.array(0), prl.prcopt_default)
    with pytest.raises(ValueError):
        prl.searchopt("pos1-posmode", prl.opt_t.array(2))

    fw = prl.FileWrapper(OBS_FILE, "r")
    fw.close()
    rnx = prl.rnxctr_t()
    prl.init_rnxctr(rnx)
    with pytest.raises(ValueError):
        prl.open_rnxctr(rnx, fw)

    # 7. v2 audit regressions: assign_struct lease retirement (h2/h3), cross-struct C-buffer copy (h11/h12),
    #    user-inflated .n before decoder promote (h4), and zero streaming retire accumulation (h1/h6)
    obs_src = prl.obs_t()
    assert prl.readrnx(OBS_FILE, 1, "", obs_src, None, None) == 1

    raw2 = prl.raw_t()
    assert prl.init_raw(raw2, prl.STRFMT_UBX) == 1
    raw2.obs = obs_src
    d_raw = raw2.obs.data[0]
    raw2.obs = prl.obs_t()
    gc.collect()
    d_raw.sat = 91
    assert d_raw.sat == 91
    prl.free_raw(raw2)

    arr_o = prl.Arr1Dobs_t(1)
    arr_o[0] = obs_src
    d_arr = arr_o[0].data[0]
    arr_o[0] = prl.obs_t()
    gc.collect()
    d_arr.sat = 92
    assert d_arr.sat == 92

    # Cross-struct assignment from lazy C-owned view makes an independent copy (immune to source realloc/free)
    v_lazy = obs_src.data
    assert prl.readrnx(OBS_FILE, 1, "", obs_src, None, None) == 1
    obs_dst = prl.obs_t()
    obs_dst.data = v_lazy[2:20]
    for _ in range(2):
        assert prl.readrnx(OBS_FILE, 1, "", obs_src, None, None) == 1
    prl.freeobs(obs_src)
    gc.collect()
    obs_dst.data[0].sat = 93
    assert obs_dst.data[0].sat == 93

    # User-inflated dec.obs.n before input_rtcm3 must clamp safely without OOB read
    dec2 = prl.rtcm_t()
    assert prl.init_rtcm(dec2) == 1
    _ = dec2.obs.data
    dec2.obs.n = 5000
    prl.input_rtcm3(dec2, 0)
    assert dec2.obs.n <= prl.MAXOBS
    assert not hasattr(dec2, "_retired_buffers")
    prl.free_rtcm(dec2)

    # 8. v3 audit regression (i1): iterator element stays pinned across realloc + lazy view re-resolve
    o_it = prl.obs_t()
    assert prl.readrnx(OBS_FILE, 1, "", o_it, None, None) == 1
    v_it = o_it.data
    it = iter(v_it)
    d_it = next(it)
    for _ in range(3):
        assert prl.readrnx(OBS_FILE, 1, "", o_it, None, None) == 1
    _ = len(v_it)  # re-resolves v_it.live_lease_ to new buffer
    gc.collect()
    d_it.sat = 90
    assert d_it.sat == 90

    # CArray2D __iter__ yields 1D row views cleanly
    a2d = prl.Arr2Dobsd_t(2, 3)
    a2d[1, 2].sat = 77
    rows = list(a2d)
    assert len(rows) == 2 and len(rows[0]) == 3 and rows[1][2].sat == 77
