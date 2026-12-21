# Append to the verified task's FROM line. The build context is empty.
USER root
ENTRYPOINT []
ENV HOME=/home/timesense
# D-Bus needs to resolve the sandbox UID even in images with no default user.
# Keep installed JS dependencies in the base layer when granting write access.
RUN set -eu; \
    if ! grep -q '^[^:]*:[^:]*:1000:' /etc/passwd; then \
        echo 'timesense:x:1000:1000:Time Sense:/home/timesense:/bin/false' >> /etc/passwd; \
    fi; \
    mkdir -p "$HOME" /work /logs/agent /logs/artifacts /logs/verifier; \
    chmod 0777 /logs/agent /logs/artifacts /logs/verifier; \
    cd /app 2>/dev/null || cd /testbed; \
    ln -s "$PWD" /work/repo; \
    git clone --no-local --depth 1 --no-tags --no-checkout . /tmp/base; \
    rm -rf .git; \
    mv /tmp/base/.git .git; \
    rmdir /tmp/base; \
    git remote remove origin; \
    git reset --mixed -q HEAD; \
    git rev-parse HEAD > /etc/timesense-base; \
    : > /etc/timesense-env.sh; \
    chmod 0644 /etc/timesense-env.sh; \
    find . -name node_modules -prune -o -exec chown -h 1000:1000 {} +; \
    if [ -d node_modules ]; then \
        mkdir -p node_modules/.cache; \
        chown 1000:1000 node_modules; \
        chown -R 1000:1000 node_modules/.cache; \
    fi; \
    for cache in node-gyp go-build; do \
        if [ -d "/root/.cache/$cache" ]; then \
            mkdir -p "$HOME/.cache"; \
            cp -a "/root/.cache/$cache" "$HOME/.cache/$cache"; \
        fi; \
    done; \
    chown -R 1000:1000 "$HOME"
# Use a consistent rg, but let the task's own Ruff take precedence.
ADD --checksum=sha256:54268ab4643c00a290a29b0086066d64b3f56236dd805ec64629a86f9bd29fd0 \
    https://github.com/BurntSushi/ripgrep/releases/download/16.0.0/ripgrep-16.0.0-x86_64-unknown-linux-musl.tar.gz /tmp/rg.tar.gz
RUN mkdir -p /opt/ripgrep && tar -xzf /tmp/rg.tar.gz -C /opt/ripgrep --strip-components=1 --no-same-owner \
    ripgrep-16.0.0-x86_64-unknown-linux-musl/rg && rm /tmp/rg.tar.gz
COPY --link --from=ghcr.io/astral-sh/ruff:0.17.7@sha256:4f73d03f5f22c169f1f2231c6e57f2122e2cd3d7079d2dcd373dd56ee8601e99 /ruff /opt/ruff/ruff
ENV PATH="/opt/ripgrep:${PATH}:/opt/ruff"
USER 1000:1000
LABEL timesense.env="1"
RUN id -un >/dev/null && rg --version && ruff --version
