"""Regression tests for pointer compatibility and native worker lifetimes."""
import gc
import os
from pathlib import Path
import struct
import sys
import time

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if os.environ.get("PYRTKLIB_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(ROOT))

import pyrtklib as r


def test_linear_covariance_and_explicit_matrix_indexing():
    obj = r.rtk_t()
    assert obj.P is None and obj.Pa is None
    r.rtkinit(obj, r.prcopt_default)
    for matrix, n in ((obj.P, obj.nx), (obj.Pa, obj.na)):
        if n == 0:
            assert matrix is None or matrix.size == 0
            continue
        assert matrix.shape == (n, n) and matrix.flags.f_contiguous
        matrix[0] = 42
        assert matrix.ptr == 42 and np.count_nonzero(matrix) == 1
        matrix[np.int64(n)] = 3
        matrix[-1] = 6
        assert matrix[0, 1] == 3 and matrix[-1, -1] == 6
        matrix[1:3] = [7, 8]
        np.testing.assert_array_equal(matrix[:3], [42, 7, 8])
        assert np.shares_memory(matrix, matrix[:3])
        assert matrix[0, :].shape == (n,)
        assert matrix.T[0].shape == (n,)
        assert matrix[:, :][0].shape == (n,)
        assert np.asarray(matrix)[0].shape == (n,)
        with pytest.raises(IndexError):
            matrix[n*n] = 0
        with pytest.raises(IndexError):
            _ = matrix[-n*n-1]
    saved = obj.P
    assert obj.x.ptr == obj.x[0]
    r.rtkfree(obj)
    assert saved[0] == 42 and saved[0, 1] == 3
    r.rtkinit(obj, r.prcopt_default)
    assert obj.P[0] == 0
    assert not np.shares_memory(obj.P, saved)
    r.rtkfree(obj)


@pytest.mark.parametrize("cls, fields", [
    (r.raw_t, ("rcv_data",)), (r.stream_t, ("port", "lock")),
    (r.gisd_t, ("data",)), (r.opt_t, ("var",)),
    (r.rtksvr_t, ("thread", "lock")), (r.strsvr_t, ("thread", "lock")),
])
def test_skip_without_shadowing(cls, fields):
    obj = cls()
    for field in fields:
        assert not hasattr(cls, field) and not hasattr(obj, field)
        with pytest.raises(AttributeError):
            setattr(obj, field, bytearray(16))
        assert field not in vars(obj)
    obj.user_tag = "ordinary Python attribute"
    assert obj.user_tag.startswith("ordinary")


def test_server_null_slots_and_assignment():
    s = r.strsvr_t()
    assert s.buff is None and s.pbuf is None and s.conv == (None,) * 16
    rt = r.rtksvr_t()
    assert rt.buff == rt.pbuf == (None,) * 3 and rt.sbuf == (None,) * 2
    for obj, fields in ((s, ("buff", "pbuf", "conv")), (rt, ("buff", "sbuf", "pbuf")),
                        (r.gis_t(), ("data",))):
        for field in fields:
            with pytest.raises(AttributeError):
                setattr(obj, field, None)
            assert field not in vars(obj)
    with pytest.raises(IndexError):
        _ = rt.buff[3]
    with pytest.raises(IndexError):
        _ = rt.pbuf[0, 0]
    for n in (-1, 16):
        with pytest.raises(ValueError):
            r.strsvrinit(s, n)
    r.strsvrstop(s, None)
    r.rtksvrstop(rt, None)


def _wait_for_bytes(get, payload):
    deadline = time.monotonic() + 5.
    while time.monotonic() < deadline:
        data = get()
        if data is not None and len(data) >= len(payload):
            assert data.tobytes() == payload
            assert data.dtype == np.uint8 and not data.flags.writeable
            with pytest.raises(ValueError):
                data.setflags(write=True)
            return data
        time.sleep(.01)
    pytest.fail("No complete byte snapshot")


def test_stream_server_file_snapshots(tmp_path):
    path = tmp_path / "source.bin"
    payload = bytes(range(128))
    path.write_bytes(payload)
    svr = r.strsvr_t()
    r.strsvrinit(svr, 1)
    opts = np.array([0, 1000, 100, 4096, 10, 0, 0, 0], dtype=np.int32)
    streams = np.array([r.STR_FILE, r.STR_NONE], dtype=np.int32)
    conv = r.strconvnew(r.STRFMT_RTCM3, r.STRFMT_RTCM3, "1005(1)", 1, 0, "")
    for iteration in range(2):
        converters = [conv]
        assert r.strsvrstart(svr, opts, streams, [str(path), ""], None,
                             converters, None, None, None) == 1
        try:
            converters.clear()
            gc.collect()
            saved = _wait_for_bytes(lambda: svr.pbuf, payload)
            assert svr.npb == len(payload)
            assert svr.buff.tobytes() == payload
            assert len(svr.conv) == 16 and svr.conv[1] is None
            config = svr.conv[0]
            assert config.itype == r.STRFMT_RTCM3
            assert config is not conv
            with pytest.raises(ValueError):
                r.strconvfree(conv)
        finally:
            r.strsvrstop(svr, None)
        assert svr.pbuf is None and svr.buff is None and svr.conv[0] is None
        assert saved.tobytes() == payload and config.otype == r.STRFMT_RTCM3
    r.strconvfree(conv)


def test_rtk_server_file_slots(tmp_path):
    src = tmp_path / "input.bin"
    payload = bytes(range(64))
    src.write_bytes(payload)
    svr = r.rtksvr_t()
    assert r.rtksvrinit(svr) == 1
    previous = svr.rtk.P
    previous[0] = 81
    solopts = r.solopt_t.array(2)
    solopts[0] = solopts[1] = r.solopt_default
    streams = np.array([r.STR_FILE] + [r.STR_NONE] * 7, dtype=np.int32)
    formats = np.full(3, r.STRFMT_RTCM3, dtype=np.int32)
    err = r.Arr1Dchar(256)
    assert r.rtksvrstart(svr, 10, 64, streams, [str(src)] + [""]*7, formats, 0,
                         None, None, None, 0, 0, None, r.prcopt_default,
                         solopts, None, err) == 1, err.ptr
    try:
        row = _wait_for_bytes(lambda: svr.pbuf[0], payload)
        assert svr.pbuf[0, 3] == 3 and svr.npb[0] == len(payload)
        assert len(svr.pbuf[1]) == len(svr.pbuf[2]) == 0
        assert len(svr.buff) == 3 and len(svr.sbuf) == 2
        assert all(not b.flags.writeable for b in svr.buff + svr.sbuf)
        assert previous[0] == 81
    finally:
        r.rtksvrstop(svr, None)
    r.rtksvrfree(svr)
    assert svr.pbuf == (None,) * 3
    assert row.tobytes() == payload and previous[0] == 81


def test_gis_detached_list(tmp_path):
    def header(words):
        return struct.pack(">7i", 9994, 0, 0, 0, 0, 0, words) + struct.pack("<ii8d", 1000, 1, *([0.]*8))
    src = tmp_path / "points.shp"
    src.write_bytes(header(78) + b"".join(struct.pack(">ii", i, 10)
                    + struct.pack("<idd", 1, 114.+i, 22.) for i in [1, 2]))
    src.with_suffix(".shx").write_bytes(header(58) + struct.pack(">4i", 50, 10, 64, 10))
    gis = r.gis_t()
    assert gis.data == (None,) * r.MAXGISLAYER
    for index in (-1, r.MAXGISLAYER):
        with pytest.raises(IndexError):
            r.gis_read(str(src), gis, index)
    assert r.gis_read(str(src), gis, 1) == 1
    head = gis.data[1]
    assert isinstance(head, r.gisd_t) and head.type == head.next.type == 1
    assert head.next.next is None and not hasattr(head, "data")
    head.type = 42
    assert gis.data[1].type == 1
    r.gis_free(gis)
    r.gis_free(gis)
    assert gis.data[1] is None
    del gis
    gc.collect()
    assert head.next.type == 1
