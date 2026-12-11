#!/bin/bash
# Expects to run as root (workflow uses 'sudo bash' on the runner; Docker runs as root).

set -e
arch=$(uname -m)

apt-get update

# AWS CLI (apt package not available on Ubuntu 24.04 ARM64; fall back to pip)
apt-get install -y -q --no-install-recommends awscli || \
    python3 -m pip install --break-system-packages awscli 2>/dev/null || \
    python3 -m pip install awscli 2>/dev/null || true

# Bullseye apt cmake is 3.18. Legacy Docker jobs source linux_armv7_bullseye_cmake.sh
# first and install one PyPI manylinux_2_31 cmake; do not add the apt package as well.
. /etc/os-release
if [ "${VERSION_CODENAME:-}" = "bullseye" ]; then
  apt-get install -y build-essential
else
  apt-get install -y cmake build-essential
fi

# PyGObject needs build dependencies https://pygobject.readthedocs.io/en/latest/getting_started.html
# Install both dev packages (for building) and runtime libraries (for auditwheel repair)
apt-get install -y libgirepository1.0-dev gcc libcairo2-dev pkg-config libglib2.0-dev
# Wheels build against the interpreter on PATH (the Docker images ship CPython in /usr/local),
# so the distro headers only help builds that target the distro python. They are uninstallable
# on the bullseye armhf images: those carry libpython3.9-stdlib from bullseye-security, which no
# longer exists on archive.debian.org, while main only offers the matching -dev at 3.9.2-1.
apt-get install -y python3-dev || echo "python3-dev has no installable version here; skipping"
# gir1.2-gtk-4.0 not available on all distros/architectures (e.g. Debian armhf)
apt-get install -y gir1.2-gtk-4.0 || true
# Try to install girepository-2.0 packages if available (may not exist in older distros)
apt-get install -y libgirepository-2.0-dev libgirepository-2.0-0 libcairo-gobject2 || true

# dbus-python needs build dependecies
apt-get install -y dbus libdbus-1-dev libdbus-glib-1-dev libdbus-1-3
apt-get install -y --no-install-recommends dbus-tests

# Pillow needs comprehensive image processing libraries
apt-get install -y \
    libjpeg-dev \
    libpng-dev \
    libtiff5-dev \
    zlib1g-dev \
    libfreetype6-dev \
    liblcms2-dev \
    libwebp-dev \
    libopenjp2-7-dev \
    libfribidi-dev \
    libharfbuzz-dev \
    libxcb1-dev

# Set PKG_CONFIG_PATH to include system directories for all ARM builds
# Include both ARM64 and ARMv7 paths plus standard locations
export PKG_CONFIG_PATH="/usr/lib/aarch64-linux-gnu/pkgconfig:/usr/lib/arm-linux-gnueabihf/pkgconfig:/usr/lib/pkgconfig:/usr/share/pkgconfig:${PKG_CONFIG_PATH:-}"
echo "export PKG_CONFIG_PATH=\"$PKG_CONFIG_PATH\"" >> ~/.bashrc

# Export to GitHub Actions environment if available
if [ -n "$GITHUB_ENV" ]; then
    echo "PKG_CONFIG_PATH=$PKG_CONFIG_PATH" >> $GITHUB_ENV
fi

# ARM64 native runners (cryptography and other Rust/maturin sdists with --no-build-isolation)
if [ "$arch" == "aarch64" ]; then
    apt-get install -y libssl-dev libffi-dev gcc
    if ! apt-get install -y rustc cargo; then
        curl --proto '=https' --tlsv1.3 -sSf https://sh.rustup.rs | bash -s -- -y
    fi
    if [ -d "$HOME/.cargo/bin" ] && [ -n "$GITHUB_ENV" ]; then
        echo "CARGO_HOME=$HOME/.cargo" >> "$GITHUB_ENV"
        echo "RUSTUP_HOME=$HOME/.rustup" >> "$GITHUB_ENV"
        echo "PATH=$HOME/.cargo/bin:$PATH" >> "$GITHUB_ENV"
    fi
fi

#Only ARMv7
if [ "$arch" == "armv7l" ]; then
    # pip cache permissions to avoid warnings
    mkdir -p /github/home/.cache/pip || true
    chown -R $USER:$USER /github/home/.cache/pip || true

    # ARMv7 specific packages (not already installed globally)
    apt-get install -y gobject-introspection

    # Optional GObject introspection extras: names vary by distro (e.g. gobject-introspection-dev
    # is Ubuntu; Debian uses libgirepository1.0-dev only, already installed above). Install when
    # available so we don't fail on Debian (Docker) where these packages do not exist.
    apt-get install -y gobject-introspection-dev 2>/dev/null || true
    apt-get install -y libgirepository-dev 2>/dev/null || true
    apt-get install -y gobject-introspection-1.0-dev 2>/dev/null || true

    # Install GIR (GObject Introspection Repository) packages that might provide girepository-2.0
    # May not be available on all Debian/ARMv7 images
    apt-get install -y gir1.2-glib-2.0 gir1.2-gtk-3.0 || true

    # Additional dbus packages for ARMv7 (Debian uses libdbus-1-dev, not dbus-1-dev/dbus-1-doc)
    apt-get install -y --reinstall libdbus-1-dev pkg-config || true
    apt-get install -y dbus-1-dev dbus-1-doc 2>/dev/null || true

    # Try to install additional dbus development packages
    apt-get install -y libdbus-glib-1-dev || true

    # Force update pkg-config cache
    ldconfig

    # cryptography needs Rust
    # clean the container Rust installation to be sure right interpreter is used
    # Package names/versions vary by image (e.g. libstd-rust-1.48 may not exist)
    apt remove --auto-remove --purge rust-gdb rustc libstd-rust-dev libstd-rust-1.48 2>/dev/null || true
    # install Rust dependencies
    apt-get install -y libssl-dev libffi-dev gcc musl-dev
    # Match linux_armv7_docker_prepare.sh: Bookworm armhf has libffi.so.8 only; binary cffi wheels
    # may still dlopen libffi.so.7 (pip build isolation, piwheels/PyPI manylinux tags).
    for _ffi_libdir in /usr/lib/arm-linux-gnueabihf /usr/lib/arm-linux-gnueabi; do
      if [ -d "$_ffi_libdir" ] && [ -f "$_ffi_libdir/libffi.so.8" ] && [ ! -e "$_ffi_libdir/libffi.so.7" ]; then
        ln -sfn libffi.so.8 "$_ffi_libdir/libffi.so.7"
        ldconfig 2>/dev/null || true
        break
      fi
    done
    # install Rust
    curl --proto '=https' --tlsv1.3 -sSf https://sh.rustup.rs | bash -s -- -y
    . $HOME/.cargo/env
fi
