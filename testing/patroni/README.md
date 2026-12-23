# Patroni test cluster

Three PostgreSQL 17 hosts managed by Patroni, plus one etcd, for local failover tests only. The
passwords are generated for each run and the containers are removed at the end.

`packages/usagegate-server/benchmarks/b4_patroni.py` builds the image, starts the cluster with its
own container and network names, and runs the rounds:

```sh
# One round per scenario, synchronous mode only
uv run python packages/usagegate-server/benchmarks/b4_patroni.py --rounds 1 --modes sync --out b4_patroni.json
```

Results and method: [docs/benchmarks/B4_FAILOVER.md](../../docs/benchmarks/B4_FAILOVER.md#with-patroni).
