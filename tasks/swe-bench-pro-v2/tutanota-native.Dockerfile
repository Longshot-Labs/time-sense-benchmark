# tutao/tutanota builds native keytar/better-sqlite3 addons via node-gyp during tests.
# Pin Node v18.20.8 headers for images lacking /root/.cache/node-gyp/18.20.8 and make
# those two native addon directories writable by UID 1000 for offline builds.
USER root
ADD --checksum=sha256:10ef9e563840b5be0f291a114afb726523178ee5f51d23bf532d28f22c23bce9 \
    https://nodejs.org/download/release/v18.20.8/node-v18.20.8-headers.tar.gz /tmp/node-v18.20.8-headers.tar.gz
RUN set -eu; \
    if [ -f /work/repo/buildSrc/nativeLibraryProvider.js ]; then \
        node_ver="$(node -v)"; node_ver="${node_ver#v}"; \
        if [ "$node_ver" = "18.20.8" ] && [ ! -d "$HOME/.cache/node-gyp/18.20.8/include" ]; then \
            mkdir -p "$HOME/.cache/node-gyp/18.20.8"; \
            tar -xzf /tmp/node-v18.20.8-headers.tar.gz -C "$HOME/.cache/node-gyp/18.20.8" --strip-components=1; \
            printf '9\n' > "$HOME/.cache/node-gyp/18.20.8/installVersion"; \
            chown -R 1000:1000 "$HOME/.cache"; \
        fi; \
        test -d "$HOME/.cache/node-gyp/$node_ver/include"; \
        for mod in /work/repo/node_modules/keytar /work/repo/node_modules/better-sqlite3; do \
            if [ -d "$mod" ]; then chown -R 1000:1000 "$mod"; fi; \
        done; \
    fi; \
    rm -f /tmp/node-v18.20.8-headers.tar.gz
USER 1000:1000
