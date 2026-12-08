#!/bin/bash

set -e

arch=$(uname -m)

# No Homebrew GTK/PyGObject stack: no ESP-IDF branch requires PyGObject on macOS, and on
# Intel Homebrew builds gtk4's dependencies (LLVM, Rust, ...) from source for hours.

# Only MacOS x86_64 additional dependencies
if [ "$arch" == "x86_64" ]; then
    echo "x86_64 additional dependencies"
    # cryptography 49+ has no PyPI wheel; CI builds from sdist against OpenSSL 4 (see README).
    # shellcheck source=os_dependencies/macos_openssl4_intel.sh
    source "$(dirname "$0")/macos_openssl4_intel.sh"
fi

# Only MacOS M1 additional dependencies
if [ "$arch" == "arm64" ]; then
    echo "M1 additional dependencies"
fi
