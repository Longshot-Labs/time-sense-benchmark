# Qt needs xcb to use pytest's virtual display. Offscreen GLX fails when pytest closes it.
# Install missing Debian 12 xcb libraries (including Qt 6.5+'s libxcb-cursor0) idempotently on
# any qutebrowser image lacking them, and defer pytest-xvfb < 3.0 teardown to atexit so Xvfb
# stays alive until Qt/QApplication finishes shutting down.
USER root
ADD --checksum=sha256:f323194cb04cd4e5ae064fafec39db6dcf8a431cbd65a0bc53fa6c359862d8ff \
    https://deb.debian.org/debian/pool/main/x/xcb-util-wm/libxcb-icccm4_0.4.1-1.1_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:a475522faef7672ca065fdcd2594bc755bfcc4d819909f9d944e8c002b4460d1 \
    https://deb.debian.org/debian/pool/main/x/xcb-util-image/libxcb-image0_0.4.0-2_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:aed1436db9a3e63b10d00c4ed16248b5c82b5dd2963a83a761f406af65eb4b49 \
    https://deb.debian.org/debian/pool/main/x/xcb-util-keysyms/libxcb-keysyms1_0.4.0-1+b2_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:be4b38a63e65c84e2f1322f044d05a9baa677e0f3dc68b742a0a109a3ff40ae9 \
    https://deb.debian.org/debian/pool/main/x/xcb-util-renderutil/libxcb-render-util0_0.3.9-1+b1_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:29c32cc76be9393f409378be79a0f534b9f07dea06ae52fa80a7f27e298de239 \
    https://deb.debian.org/debian/pool/main/libx/libxcb/libxcb-render0_1.15-1_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:e0d0e31db4d72e2f7246d40edc6bd75e0249ae3138839e60a268db7da40a6ae2 \
    https://deb.debian.org/debian/pool/main/libx/libxcb/libxcb-shape0_1.15-1_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:4c48af51fb2ac1be0490067e7450aeda27bf6c6c395165de02199eee4835336f \
    https://deb.debian.org/debian/pool/main/x/xcb-util/libxcb-util1_0.4.0-1+b1_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:2932300acae42ebc22e026e1abf0c8926621dae5a6b7a3eb400aace88b4ec22c \
    https://deb.debian.org/debian/pool/main/libx/libxcb/libxcb-xinerama0_1.15-1_amd64.deb /tmp/qt-xcb/
ADD --checksum=sha256:a4b3c32dc008275ffcacccc1c77c030f01aad38e232e05d5ad116b76656c607c \
    https://deb.debian.org/debian/pool/main/x/xcb-util-cursor/libxcb-cursor0_0.1.4-1_amd64.deb /tmp/qt-xcb/
RUN set -eu; \
    xcbs=$(find /usr -name libqxcb.so 2>/dev/null || true); \
    if ! ldconfig -p | grep -q 'libxcb-icccm\.so\.4'; then \
        dpkg -i /tmp/qt-xcb/*.deb; \
    elif [ -n "$xcbs" ] && ldd $xcbs | grep -q 'libxcb-cursor\.so\.0 => not found'; then \
        dpkg -i /tmp/qt-xcb/libxcb-cursor0_*.deb; \
    fi; \
    rm -rf /tmp/qt-xcb; \
    for xcb in $xcbs; do \
        if ldd "$xcb" | grep -q 'not found'; then \
            ldd "$xcb" >&2; exit 1; \
        fi; \
    done; \
    python3 -c 'import pathlib, py_compile, sys; \
old = "def pytest_unconfigure(config):\n    if getattr(config, \x27xvfb\x27, None) is not None:\n        config.xvfb.stop()"; \
new = "import atexit as _ts_atexit\n_ts_xvfb_instances = []\ndef _ts_shutdown_xvfb():\n    while _ts_xvfb_instances:\n        _ts_xvfb_instances.pop().stop()\n_ts_atexit.register(_ts_shutdown_xvfb)\n\ndef pytest_unconfigure(config):\n    if getattr(config, \x27xvfb\x27, None) is not None:\n        _ts_xvfb_instances.append(config.xvfb)"; \
exec("for arg in sys.argv[1:]:\n p = pathlib.Path(arg); src = p.read_text()\n if old in src: p.write_text(src.replace(old, new, 1)); py_compile.compile(str(p), doraise=True)")' \
        $(find /usr -name pytest_xvfb.py 2>/dev/null || true)
RUN set -eu; \
    repo=$(cd /work/repo && pwd -P); \
    printf 'export PYTHONPATH="%s${PYTHONPATH:+:$PYTHONPATH}"\n' "$repo" > /etc/timesense-env.sh; \
    if [ -f "$repo/pytest.ini" ] && _ao=$(grep -Em1 '^addopts[[:space:]]*=' "$repo/pytest.ini" 2>/dev/null) \
        && { printf '%s' "$_ao" | grep -Eq '(^|[=[:space:]])--faulthandler-timeout' \
        || { printf '%s' "$_ao" | grep -Eq '(^|[=[:space:]])--strict([[:space:]]|$)' \
        && python3 -c 'import _pytest.deprecated as d; raise SystemExit(0 if hasattr(d, "STRICT_OPTION") else 1)' 2>/dev/null; }; }; then \
        printf 'case " ${PYTEST_ADDOPTS:-} " in *" --override-ini=addopts="*|*" -o addopts="*) ;; *) export PYTEST_ADDOPTS="${PYTEST_ADDOPTS:+${PYTEST_ADDOPTS} }--override-ini=addopts=" ;; esac\n' >> /etc/timesense-env.sh; \
    fi; \
    if [ -f "$repo/qutebrowser/qt/machinery.py" ] \
        && grep -q '^_DEFAULT_WRAPPER = "PyQt5"' "$repo/qutebrowser/qt/machinery.py" \
        && python3 -c 'import importlib.util as u; raise SystemExit(0 if u.find_spec("PyQt6") and not u.find_spec("PyQt5") else 1)' 2>/dev/null; then \
        printf 'export QUTE_QT_WRAPPER="${QUTE_QT_WRAPPER:-PyQt6}" PYTEST_QT_API="${PYTEST_QT_API:-pyqt6}"\n' >> /etc/timesense-env.sh; \
    fi; \
    chmod 0644 /etc/timesense-env.sh
USER 1000:1000
ENV QT_QPA_PLATFORM="xcb;offscreen"
