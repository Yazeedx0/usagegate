import argparse
import json
import math
import os
import time
import tracemalloc

import psycopg

# Measure synthetic rollups in a transaction-local table, isolated from the ledger.


QUERY = """select date_trunc('day',bucket,'UTC'),sum(certain_nano),sum(provisional_nano)
from pg_temp.ug_bench where org_id=1 and node_id=1 and
bucket>=date '2026-01-01' and bucket<date '2026-04-01'
group by 1 order by 1 limit 100"""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--nodes", type=int, default=100)
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    if min(vars(args).values()) < 1:
        parser.error("Positive sizes required")
    with psycopg.connect(os.environ["USAGEGATE_DATABASE_URL"]) as conn:
        conn.execute("set local timezone='UTC'")
        conn.execute(
            """create temporary table ug_bench on commit drop as
            select 1 org_id,1+mod(i,%s) node_id,
            timestamp with time zone '2026-01-01'+mod(i/%s,2160)*interval '1 hour' bucket,
            i::bigint certain_nano,0::bigint provisional_nano
            from generate_series(0,%s::bigint-1) i""",
            (args.nodes, args.nodes, args.rows),
        )
        conn.execute("create index bench_time on pg_temp.ug_bench(org_id,node_id,bucket)")
        conn.execute("analyze pg_temp.ug_bench")
        plan = conn.execute("explain (analyze,buffers,format json) " + QUERY).fetchone()
        times = []
        tracemalloc.start()
        for _ in range(args.samples):
            start = time.perf_counter()
            conn.execute(QUERY).fetchall()
            times.append(1000 * (time.perf_counter() - start))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        print(
            json.dumps(
                dict(
                    vars(args),
                    client_peak_bytes=peak,
                    p95_ms=sorted(times)[math.ceil(args.samples * 0.95) - 1],
                    plan=plan,
                ),
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
