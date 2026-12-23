# Remove untracked Redis state and exclude files Redis regenerates during tests.
RUN git -C /work/repo clean -fd -- appendonly.aof dump.rdb 'temp-*.aof' 'temp-*.rdb' \
        'appendonlydir/appendonly.aof.*' 'appendonlydir/temp-*' && \
    mkdir -p /work/repo/.git/info && \
    printf '/appendonly.aof\n/dump.rdb\n/temp-*.aof\n/temp-*.rdb\n/appendonlydir/appendonly.aof.*\n/appendonlydir/temp-*\n' \
        >> /work/repo/.git/info/exclude
