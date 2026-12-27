"""Python/C contract regressions, also run against the installed wheel."""
import os
from pathlib import Path
import sys

import numpy as np
import pytest

if os.environ.get("PYRTKLIB_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pyrtklib as r


def test_required_native_arguments():
    a = np.ones(9)
    t, nav = r.gtime_t(), r.nav_t()
    obs = r.obsd_t()
    obs.sat = 1
    with pytest.raises(ValueError):
        r.pntpos(obs, 1, nav, None, r.sol_t(), None, None, r.Arr1Dchar(128))
    with pytest.raises(ValueError):
        r.satpos(t, t, 1, r.EPHOPT_BRDC, nav, a, a, a, None)
    with pytest.raises(ValueError):
        r.ionocorr(t, nav, 1, a, a, r.IONOOPT_BRDC, None, a)
    with pytest.raises(ValueError):
        r.tropcorr(t, nav, a, a, r.TROPOPT_SAAS, a, None)
    with pytest.raises(ValueError):
        r.lsq(a, a, 1, 2, a, None)
    with pytest.raises(ValueError):
        r.lambda_(2, 2, a, a, np.zeros(3), a)
    with pytest.raises(ValueError):
        r.matcpy(a, a, -1, 1)
    vector = np.zeros(50000)
    r.matcpy(vector, np.ones_like(vector), len(vector), 1)
    assert np.all(vector == 1.)


def test_counts_and_satellites():
    nav = r.nav_t()
    for n in (0, -1, 1, r.MAXOBS + 1):
        with pytest.raises(ValueError):
            r.pntpos(r.Arr1Dobsd_t(max(n, 1)), n, nav, r.prcopt_default,
                     r.sol_t(), None, None, r.Arr1Dchar(128))
    with pytest.raises(ValueError):
        r.readsol(["missing"], 2, r.solbuf_t())
    with pytest.raises(ValueError):
        r.postpos(r.gtime_t(), r.gtime_t(), 0., 0., r.prcopt_default, r.solopt_default,
                  r.filopt_t(), ["missing"], 2, "", "", "")


def test_non_native_byte_order():
    a = np.array([1., 2., 3.], dtype=np.dtype("f8").newbyteorder("S"))
    assert r.dot(a, a, 3) == 14.
    week = np.zeros(1, dtype=np.dtype("i4").newbyteorder("S"))
    with pytest.raises(TypeError):
        r.time2gpst(r.gpst2time(2234, 350.), week)
    assert week[0] == 0


@pytest.mark.parametrize("order", ["C", "F"])
def test_matrix_layout(order):
    a = np.array([[1., 2., 3.], [4., 5., 6.]], order=order)
    b = np.array([[1., 2.], [3., 4.], [5., 6.]], order=order)
    c = np.ones((2, 2), order=order)
    if r.__name__ == "pyrtklib":
        r.matmul("NN", 2, 2, 3, 1., a, b, 0., c)
    else:
        r.matmul("NN", 2, 2, 3, a, b, c)
    np.testing.assert_allclose(c, a @ b)
    expected = np.linalg.inv(c)
    assert r.matinv(c, 2) == 0
    np.testing.assert_allclose(c, expected, atol=1e-12)
    flat = np.zeros(6)
    r.matcpy(flat, a, 2, 3)
    np.testing.assert_array_equal(flat, a.ravel(order="F"))
