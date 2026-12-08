#!/usr/bin/env bash
# Sourced by ARMv7 Legacy (Bullseye) Docker jobs before ``pip install -r build_requirements.txt``.
#
# One cmake is enough. Bullseye apt cmake is 3.18, and the piwheels cmake wheel needs
# libssl.so.3, so neither can configure argon2-cffi-bindings (CMake >= 3.20). Install
# the PyPI manylinux_2_31 wheel first: it matches Bullseye glibc, does not need
# libssl.so.3, and satisfies the cmake requirement so pip does not download piwheels.
#
# ninja has the same problem: the piwheels binary needs GLIBC_2.34, so meson-python
# reports "Could not find ninja" for dbus-python 1.5.x. meson-python uses ``NINJA``
# instead of adding a ninja build requirement, so isolated builds use this binary too.

if [ -z "${BASH_VERSION:-}" ]; then
  echo "linux_armv7_bullseye_cmake.sh must be sourced from bash" >&2
  return 1 2>/dev/null || exit 1
fi
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  echo "source os_dependencies/linux_armv7_bullseye_cmake.sh" >&2
  exit 1
fi

. /etc/os-release
if [ "${VERSION_CODENAME:-}" != "bullseye" ]; then
  return 0
fi

python -m pip install --no-cache-dir --index-url https://pypi.org/simple --only-binary=:all: "cmake>=3.20" "ninja>=1.10"
_cmake_bin="$(python -c 'import cmake, pathlib; print(pathlib.Path(cmake.__file__).resolve().parent / "data" / "bin")')"
export CMAKE_EXECUTABLE="${_cmake_bin}/cmake"
export PATH="${_cmake_bin}:${PATH}"
unset _cmake_bin
"$CMAKE_EXECUTABLE" --version
NINJA="$(python -c 'import os, ninja; print(os.path.join(ninja.BIN_DIR, "ninja"))')"
export NINJA
"$NINJA" --version
