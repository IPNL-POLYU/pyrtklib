"""Path handling at the Python and RTKLIB boundaries."""
import os
from pathlib import Path
import shutil
import sys
import warnings

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if os.environ.get("PYRTKLIB_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(ROOT))

import pyrtklib as r


def test_rinex_paths(tmp_path, monkeypatch):
    folder = tmp_path / "香港 GNSS 数据"
    folder.mkdir()
    src = ROOT / "example/data/F9P_211203_061807.obs"
    target = folder / "流动站 01.obs"
    shutil.copyfile(src, target)
    monkeypatch.chdir(tmp_path)
    variants = [target, target.as_posix(), target.relative_to(tmp_path),
                "./" + target.relative_to(tmp_path).as_posix(),
                os.fsencode(target), r.Arr1Dchar(str(target)), folder / "流动站 *.obs"]
    if os.name == "nt":
        variants.append(str(folder) + "/" + target.name)
    ref = r.obs_t()
    assert r.readrnx(str(src), 1, "", ref, None, None) == 1 and ref.n > 0
    for path in variants:
        obs = r.obs_t()
        assert r.readrnx(path, 1, "", obs, None, None) == 1
        assert obs.n == ref.n
        np.testing.assert_array_equal(obs.data.P, ref.data.P)
    timed = r.obs_t()
    assert r.readrnxt(target, 1, r.gtime_t(), r.gtime_t(), 0., "", timed, None, None) == 1
    assert timed.n == ref.n
    assert Path.cwd() == tmp_path


def test_expansion_and_file_outputs(tmp_path, monkeypatch):
    folder = tmp_path / "测站 A"
    folder.mkdir()
    monkeypatch.chdir(folder)
    mat = np.eye(2)
    first = folder / "坐标1.txt"
    second = folder / "坐标2.txt"
    r.matfprint(mat, 2, 2, 6, 2, first, "w")
    with r.FileWrapper(Path("..") / folder.name / second.name, "w") as fp:
        r.matfprint(mat, 2, 2, 6, 2, fp)
    assert first.read_bytes() == second.read_bytes() != b""
    files = []
    assert r.expath((folder / "坐标*.txt").as_posix(), files, 4) == 2
    assert list(map(Path, files)) == [first, second]
    assert r.expath(folder / "坐标*.txt", files, 1) == 1
    options = folder / "选项.conf"
    assert r.saveopts(options, "w", "test", r.sysopts) == 1
    assert r.loadopts(options, r.sysopts) == 1


def test_missing_and_invalid_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    obs = r.obs_t()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert r.readrnx(Path("missing.obs"), 1, "", obs, None, None) == 0
    if os.name == "nt":
        assert any(str(tmp_path / "missing.obs") in str(w.message) for w in caught)
    else:
        assert not caught
    assert obs.n == 0
    with pytest.raises(ValueError, match="NUL"):
        r.readrnx("file.obs\0suffix", 1, "", obs, None, None)
    with pytest.raises(ValueError, match="1023"):
        r.readrnx("测" * 350, 1, "", obs, None, None)


@pytest.mark.skipif(os.name != "nt", reason="Windows native wildcard diagnostics")
def test_bracket_directory_is_not_a_glob(tmp_path):
    folder = tmp_path / "[实验] A"
    folder.mkdir()
    (folder / "坏文件.obs").write_bytes(b"invalid RINEX")
    pattern = folder / "*.obs"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert r.readrnx(pattern, 1, "", r.obs_t(), None, None) == 0
        assert r.readrnxt(pattern, 1, r.gtime_t(), r.gtime_t(), 0., "", r.obs_t(), None, None) == 0
        assert r.readrnxc(pattern, r.nav_t()) == 0
    with pytest.warns(RuntimeWarning, match="no matching file"):
        assert r.readrnx(folder / "*.missing", 1, "", r.obs_t(), None, None) == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows ANSI code page")
def test_ansi_rinex_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Use the actual ANSI code page, including GBK on Chinese Windows.
    for text in ("测站", "é", "日"):
        try:
            encoded = text.encode("mbcs")
        except UnicodeEncodeError:
            continue
        if encoded.decode("mbcs", "replace") == text and encoded != text.encode():
            break
    else:
        pytest.skip("No distinct ANSI encoding available")
    folder = Path(text)
    folder.mkdir()
    bad = folder / "invalid.obs"
    bad.write_bytes(b"invalid RINEX")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert r.readrnx(str(bad).encode("mbcs"), 1, "", r.obs_t(), None, None) == 0
    missing = folder / "missing.obs"
    with pytest.warns(RuntimeWarning, match="no matching file") as messages:
        assert r.readrnx(str(missing).encode("mbcs"), 1, "", r.obs_t(), None, None) == 0
    assert str(missing.absolute()) in str(messages[0].message)
    valid = folder / (text + ".obs")
    shutil.copyfile(ROOT / "example/data/F9P_211203_061807.obs", valid)
    pattern = str(folder / (text + "*.obs")).encode("mbcs")
    obs = r.obs_t()
    assert r.readrnx(pattern, 1, "", obs, None, None) == 1 and obs.n > 0


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length paths")
def test_windows_long_path(tmp_path):
    folder = tmp_path
    while len(str(folder)) < 270:
        folder /= "nested directory"
    # Python itself may require the extended prefix on the test host.
    # Pass the ordinary, unprefixed name to the binding.
    physical = Path("\\\\?\\" + str(folder))
    physical.mkdir(parents=True)
    src = ROOT / "example/data/F9P_211203_061807.obs"
    shutil.copyfile(src, physical / "测试.obs")
    for path in (folder / "测试.obs", folder / "*.obs"):
        obs = r.obs_t()
        assert r.readrnx(path, 1, "", obs, None, None) == 1
        assert obs.n > 0


def test_postpos_path_list(tmp_path):
    folder = tmp_path / "定位结果 A"
    folder.mkdir()
    src = ROOT / "example/data"
    rover = folder / "接收机.obs"
    shutil.copyfile(src / "F9P_211203_061807.obs", rover)
    nav = src / "BRDC00IGS_R_20213370000_01D_MN.rnx"
    output = folder / "后处理.pos"
    options = r.prcopt_default
    options.mode = r.PMODE_SINGLE
    options.navsys = r.SYS_ALL
    assert r.postpos(r.gtime_t(), r.gtime_t(), 0., 0., options, r.solopt_default,
                     r.filopt_t(), [rover, nav.as_posix()], 2, output, "", "") == 0
    assert output.stat().st_size > 0
    solutions = r.solbuf_t()
    assert r.readsol([output], 1, solutions) == 1
    assert solutions.n > 0
    kml = folder / "位置.kml"
    args = ((folder / "*.pos").as_posix(), kml, r.gtime_t(), r.gtime_t(), 0., 0)
    if r.__name__ == "pyrtklib5":
        args += (0, "KLT")
    assert r.convkml(*args, np.zeros(3), 1, 1, 0, 0) == 0
    assert kml.stat().st_size > 0


@pytest.mark.skipif(not shutil.which("gzip"), reason="RTKLIB requires external gzip")
def test_compressed_observations(tmp_path):
    import gzip

    src = ROOT / "example/data/F9P_211203_061807.obs"
    target = tmp_path / "中文 station.obs.gz"
    with src.open("rb") as source, gzip.open(target, "wb") as compressed:
        shutil.copyfileobj(source, compressed)
    obs = r.obs_t()
    assert r.readrnx(target, 1, "", obs, None, None) == 1
    assert obs.n > 0
    assert not target.with_suffix("").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX filename semantics")
def test_posix_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    name = Path(r"folder\name.txt")
    with r.FileWrapper(name, "w") as fp:
        assert fp.is_open()
    assert name.is_file() and not Path("folder/name.txt").exists()
    # The native matcher folds the case of the filename, including the suffix.
    shutil.copyfile(ROOT / "example/data/F9P_211203_061807.obs", "Receiver.OBS")
    for path in ("receiver.obs", Path("receiver.*"), b"receiver.obs\0"):
        obs = r.obs_t()
        assert r.readrnx(path, 1, "", obs, None, None) == 1
        assert obs.n > 0
    files = []
    assert r.expath("*.obs", files, 0) == 0 and not files
    slots = [""] * (r.MAXEXFILE + 1)
    assert r.expath("*.obs", slots, len(slots)) == 1
    assert slots[0] == "Receiver.OBS"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux filesystem limits")
def test_linux_native_file_paths(tmp_path):
    # FileWrapper forwards to fopen, bypassing the fixed RTKLIB path buffers.
    folder = tmp_path
    while len(os.fsencode(folder)) < 1050:
        folder /= "nested-directory" * 6
    folder.mkdir(parents=True)
    target = folder / "output.dat"
    with r.FileWrapper(target, "wb") as fp:
        assert fp.is_open()
    r.matfprint(np.eye(2), 2, 2, 6, 2, str(target), "w")
    assert target.stat().st_size > 0
    raw = os.fsencode(tmp_path) + b"/station-\xff.obs"
    with open(raw, "wb") as fp:
        fp.write(b"data")
    for path in (raw, Path(os.fsdecode(raw))):
        with r.FileWrapper(path) as fp:
            assert fp.is_open()
