import os
import pathlib
import re
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import nullcontext
from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext

PKG_NAME = "pyrtklib"


class CMakeExtension(Extension):
    def __init__(self, name, sourcedir=""):
        super().__init__(name, sources=[])
        self.sourcedir = str(pathlib.Path(sourcedir).resolve())


class BuildExt(build_ext):
    def build_extension(self, ext):
        if not isinstance(ext, CMakeExtension):
            return super().build_extension(ext)

        ext_fullpath = pathlib.Path(self.get_ext_fullpath(ext.name)).resolve()
        output_dir = ext_fullpath.parent
        output_dir.mkdir(parents=True, exist_ok=True)

        build_temp = pathlib.Path(self.build_temp).resolve()
        build_temp.mkdir(parents=True, exist_ok=True)
        # Guard against Windows MAX_PATH / CMAKE_OBJECT_PATH_MAX in deep pip-install temp paths
        tmp_ctx = (
            tempfile.TemporaryDirectory(prefix="rtkb_")
            if (os.name == "nt" and len(str(build_temp)) > 70)
            else nullcontext(str(build_temp))
        )

        config = "Debug" if self.debug else "Release"
        pyinc = sysconfig.get_path("include")
        ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or (".pyd" if os.name == "nt" else ".so")

        cmake_args = [
            f"-DPYRTKLIB_OUTPUT_DIR={output_dir}",
            f"-DPYRTKLIB_EXT_SUFFIX={ext_suffix}",
            f"-DCMAKE_BUILD_TYPE={config}",
            f"-DPYTHON_INCLUDE_DIR={pyinc}",
            f"-DPYTHON_EXECUTABLE={sys.executable}",
            f"-DPython_EXECUTABLE={sys.executable}",
            f"-DPYBIND11_PYTHON_VERSION={sys.version_info.major}.{sys.version_info.minor}",
        ]

        if sys.platform == "darwin":
            archs = re.findall(r"-arch\s+(\S+)", os.environ.get("ARCHFLAGS", ""))
            if archs:
                cmake_args.append(f"-DCMAKE_OSX_ARCHITECTURES={';'.join(archs)}")

        if os.name == "nt":
            gen = os.environ.get("CMAKE_GENERATOR", "")
            if not gen or "Visual Studio" in gen:
                cmake_args += ["-A", "x64"]

        build_args = ["--config", config]
        if os.name == "nt":
            build_args += ["--parallel"]
        else:
            build_args += ["--", f"-j{min(os.cpu_count() or 4, 8)}"]

        if not self.dry_run:
            with tmp_ctx as bdir:
                subprocess.check_call(["cmake", ext.sourcedir] + cmake_args, cwd=str(bdir))
                subprocess.check_call(["cmake", "--build", "."] + build_args, cwd=str(bdir))


HERE = pathlib.Path(__file__).resolve().parent

setup(
    name="pyrtklib",
    version="0.3.0",
    description="Python binding for RTKLIB v2.4.3-b34 (zero-copy NumPy & safe CArray)",
    author="Runzhi Hu",
    author_email="run-zhi.hu@connect.polyu.hk",
    url="https://github.com/IPNL-POLYU/pyrtklib",
    packages=["pyrtklib"],
    package_data={
        "pyrtklib": ["pyrtklib.pyi", "__init__.pyi", "py.typed"],
    },
    ext_modules=[CMakeExtension("pyrtklib.pyrtklib", sourcedir=str(HERE / "pyrtklib"))],
    cmdclass={"build_ext": BuildExt},
    install_requires=["numpy"],
    python_requires=">=3.8",
    long_description=(HERE / "readme.md").read_text(encoding="utf-8"),
    long_description_content_type="text/markdown",
)
