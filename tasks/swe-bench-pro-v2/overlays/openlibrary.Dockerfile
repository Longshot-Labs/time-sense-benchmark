# Keep the bundled auth.yaml available to tests and out of the submitted patch.
RUN mkdir -p /work/repo/.git/info && printf '/auth.yaml\n' >> /work/repo/.git/info/exclude
USER root
RUN set -eu; \
    repo=$(cd /work/repo && pwd -P); \
    printf 'export PYTHONPATH="%s${PYTHONPATH:+:$PYTHONPATH}"\n' "$repo" > /etc/timesense-env.sh; \
    if [ -f "$repo/conf/openlibrary.yml" ]; then \
        printf 'export OL_CONFIG="${OL_CONFIG:-%s/conf/openlibrary.yml}"\n' "$repo" >> /etc/timesense-env.sh; \
    fi; chmod 0644 /etc/timesense-env.sh
USER 1000:1000
