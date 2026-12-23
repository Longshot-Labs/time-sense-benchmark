# Prefer the checkout over any system installation.
USER root
RUN set -eu; \
    repo=$(cd /work/repo && pwd -P); \
    if [ -d "$repo/test/lib" ]; then \
        printf 'export PYTHONPATH="%s/lib:%s/test/lib${PYTHONPATH:+:$PYTHONPATH}"\n' "$repo" "$repo"; \
    else \
        printf 'export PYTHONPATH="%s/lib${PYTHONPATH:+:$PYTHONPATH}"\n' "$repo"; \
    fi > /etc/timesense-env.sh && chmod 0644 /etc/timesense-env.sh
USER 1000:1000
