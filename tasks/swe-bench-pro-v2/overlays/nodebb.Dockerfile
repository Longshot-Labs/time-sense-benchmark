# Remove untracked Redis state and exclude files Redis regenerates during tests.
RUN git -C /work/repo clean -fd -- appendonly.aof dump.rdb \
        'appendonlydir/appendonly.aof.*' 'appendonlydir/temp-*.aof' && \
    mkdir -p /work/repo/.git/info && \
    printf '/appendonly.aof\n/dump.rdb\n/appendonlydir/appendonly.aof.*\n/appendonlydir/temp-*.aof\n' \
        >> /work/repo/.git/info/exclude
