-- On a fresh benchmark database only. The caller rolls back this entire fixture.
SET LOCAL search_path = usagegate;
INSERT INTO orgs (org_id,name) VALUES ('00000000-0000-0000-0000-000000000001','plans');
SET LOCAL ROLE usagegate_app;
SELECT set_config('usagegate.org_id','00000000-0000-0000-0000-000000000001',true);
SET LOCAL plan_cache_mode = force_generic_plan;
INSERT INTO budget_nodes(org_id,node_id,version,name,limit_nano,window_kind)
SELECT current_setting('usagegate.org_id')::uuid,md5(i::text)::uuid,1,'node',100000,'lifetime'
FROM generate_series(1,3) i;

PREPARE locking(uuid,uuid[],text[],text[]) AS
SELECT bc.node_id,bc.limit_nano,bc.held_nano,bc.uncertain_nano,bc.spent_nano
FROM budget_counters bc JOIN unnest($2,$3,$4) k(n,s,w)
  ON bc.org_id=$1 AND bc.node_id=k.n AND bc.scope_key=k.s AND bc.window_id=k.w
ORDER BY bc.node_id,bc.scope_key,bc.window_id FOR UPDATE OF bc;
PREPARE increment(uuid,uuid[],text[],text[]) AS
UPDATE budget_counters bc SET held_nano=bc.held_nano+1
FROM unnest($2,$3,$4) k(n,s,w)
WHERE bc.org_id=$1 AND bc.node_id=k.n AND bc.scope_key=k.s AND bc.window_id=k.w;

-- First use while there is only one three-key chain. Keep the session and plan.
INSERT INTO budget_counters(org_id,node_id,scope_key,window_id,limit_nano)
SELECT org_id,node_id,'','lifetime',limit_nano FROM budget_nodes;
-- MEASURE
INSERT INTO budget_counters(org_id,node_id,scope_key,window_id,limit_nano)
SELECT current_setting('usagegate.org_id')::uuid,md5('3')::uuid,i::text,'lifetime',100000
FROM generate_series(1,10000) i;
-- MEASURE
RESET ROLE;
ANALYZE usagegate.budget_counters;
SET LOCAL ROLE usagegate_app;
-- MEASURE
