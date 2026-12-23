import argparse
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

import psycopg
from conftest import Tenant
from pg_harness import create_database, start_cluster

# Exercise production hold, inbox, poster and release on a persistent counter per worker.
CYCLE = """
DO $$
DECLARE
    tenant uuid := current_setting('usagegate.org_id')::uuid;
    rid uuid;
BEGIN
    FOR i IN 1..250 LOOP
        rid := gen_random_uuid();
        PERFORM ug_admit(tenant, rid, rid, decode(repeat('00',32),'hex'), '{}',
                         i, 'provisional','p','a','m',600,NULL);
        INSERT INTO event_inbox (org_id,event_id,received_at,instance_id,local_seq,
            sequence,reservation_id,kind,payload,payload_hash)
        VALUES (tenant, gen_random_uuid(), ug_now(), rid::text, 1, 1, rid,
            'reservation_abandoned','{}',decode(repeat('00',32),'hex'));
    END LOOP;
    IF ug_process_batch(tenant,250,'settle') <> 250 THEN
        RAISE EXCEPTION 'incomplete posting';
    END IF;
    IF EXISTS (SELECT FROM budget_counters WHERE org_id = tenant
               AND (held_nano,spent_nano,uncertain_nano) <> (0,0,0)) THEN
        RAISE EXCEPTION 'counter residue';
    END IF;
END $$;
"""


def run(tenant: Tenant, count: int) -> None:
    tenant.node(1000000)
    with psycopg.connect(tenant.database.app_dsn, autocommit=True) as conn:
        conn.execute("SELECT set_config('usagegate.org_id',%s,false)", (str(tenant.org_id),))
        conn.execute("SET plan_cache_mode = force_custom_plan")
        for _ in range(count // 250):
            conn.execute(CYCLE)
    if tenant.query("SELECT count(*) AS n FROM reservations WHERE state='RELEASED'") != [
        {"n": count}
    ]:
        raise RuntimeError("release mismatch")
    if tenant.audit():
        raise RuntimeError("audit mismatch")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cycles", type=int, default=1000000)
    args = parser.parse_args()
    if args.cycles <= 0 or args.cycles % 1000:
        parser.error("use a positive multiple of 1000")
    cluster = start_cluster()
    try:
        db = create_database(cluster)
        tenants = [Tenant(db) for _ in range(4)]
        start = monotonic()
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(run, tenants, [args.cycles // 4] * 4))
        print(args.cycles, "cycles, zero residue,", monotonic() - start, "s")
    finally:
        cluster.stop()


if __name__ == "__main__":
    main()
