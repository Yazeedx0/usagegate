-- Optional read-only progress snapshot from the disposable benchmark database.
SELECT json_build_object(
    'at', clock_timestamp(),
    'analyzed', last_autoanalyze,
    'live', n_live_tup,
    'idx_entries', idx_tup_read,
    'idx_scans', i.idx_scan,
    'queries', (
        SELECT json_object_agg(left(query, 25),
            json_build_array(calls, round(total_exec_time::numeric,2), shared_blks_hit))
        FROM pg_stat_statements
        WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
        AND userid='usagegate_app'::regrole
        AND (query LIKE 'SELECT * FROM ug_admit(%'
            OR query LIKE 'SELECT bc.node_id, bc.limit_nano%'
            OR query LIKE 'UPDATE budget_counters bc SET held_nano%')
    )
)
FROM pg_stat_user_tables t JOIN pg_stat_user_indexes i USING(relid)
WHERE t.relname='budget_counters';
