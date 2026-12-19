# Qt needs xcb to use pytest's virtual display. Offscreen GLX fails when pytest closes it.
# These are the missing Debian 12 libraries and their dependencies.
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
RUN dpkg -i /tmp/qt-xcb/*.deb && rm -r /tmp/qt-xcb
USER 1000:1000
ENV QT_QPA_PLATFORM="xcb;offscreen"
