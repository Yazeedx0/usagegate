import re
from pathlib import Path

from alembic import op

# Customer budget plans, lazy materialization and versioned active-window transitions.


revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.execute(r"""
    -- Window revisions preserve existing counters and leases. A window change creates a
    -- new logical window namespace on the same node instead of reinterpreting history.
    ALTER TABLE budget_nodes ADD COLUMN window_revision integer NOT NULL DEFAULT 0;

    CREATE FUNCTION ug_budget_window_revision() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        prev budget_nodes;
    BEGIN
        IF NEW.version > 1 THEN
            SELECT * INTO prev FROM budget_nodes
            WHERE org_id=NEW.org_id AND node_id=NEW.node_id AND version=NEW.version-1;
            IF FOUND THEN
                IF (NEW.window_kind,NEW.window_tz,NEW.window_seconds,NEW.window_anchor)
                   IS DISTINCT FROM
                   (prev.window_kind,prev.window_tz,prev.window_seconds,prev.window_anchor) THEN
                    NEW.window_revision := prev.window_revision + 1;
                ELSE
                    NEW.window_revision := prev.window_revision;
                END IF;
            END IF;
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER budget_window_revision BEFORE INSERT ON budget_nodes
        FOR EACH ROW EXECUTE FUNCTION ug_budget_window_revision();

    -- Superseded by the revision namespace; old counters remain valid historical records.
    DROP TRIGGER IF EXISTS ug_check_window ON budget_counters;
    DROP FUNCTION IF EXISTS ug_check_window_version();

    CREATE TABLE customer_plans (
        org_id uuid NOT NULL REFERENCES orgs(org_id),
        plan_id uuid NOT NULL,
        version integer NOT NULL CHECK(version>=1),
        name text NOT NULL CHECK(length(name) BETWEEN 1 AND 256),
        timezone text NOT NULL DEFAULT 'UTC',
        day_limit_nano bigint NULL CHECK(day_limit_nano BETWEEN 0 AND 1000000000000000000),
        week_limit_nano bigint NULL CHECK(week_limit_nano BETWEEN 0 AND 1000000000000000000),
        month_limit_nano bigint NULL CHECK(month_limit_nano BETWEEN 0 AND 1000000000000000000),
        strict boolean NOT NULL DEFAULT false,
        parent_id uuid NULL,
        valid_from timestamptz NOT NULL DEFAULT ug_now(),
        valid_to timestamptz NULL,
        PRIMARY KEY(org_id,plan_id,version),
        CHECK(day_limit_nano IS NOT NULL OR week_limit_nano IS NOT NULL
              OR month_limit_nano IS NOT NULL)
    );
    CREATE UNIQUE INDEX customer_plans_current ON customer_plans(org_id,plan_id)
        WHERE valid_to IS NULL;

    CREATE TABLE customers (
        org_id uuid NOT NULL REFERENCES orgs(org_id),
        customer_id uuid NOT NULL DEFAULT gen_random_uuid(),
        external_id text NOT NULL CHECK(length(external_id) BETWEEN 1 AND 256),
        plan_id uuid NOT NULL,
        version integer NOT NULL DEFAULT 1 CHECK(version>=1),
        status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended')),
        timezone text NULL,
        overrides jsonb NOT NULL DEFAULT '{}'::jsonb CHECK(jsonb_typeof(overrides)='object'),
        created_at timestamptz NOT NULL DEFAULT ug_now(),
        updated_at timestamptz NOT NULL DEFAULT ug_now(),
        applied_config jsonb NULL,
        PRIMARY KEY(org_id,external_id),
        UNIQUE(org_id,customer_id)
    );
    CREATE INDEX customers_plan ON customers(org_id,plan_id);

    CREATE TABLE customer_nodes (
        org_id uuid NOT NULL,
        customer_id uuid NOT NULL,
        window_kind text NOT NULL CHECK(window_kind IN ('day','week','month')),
        node_id uuid NOT NULL,
        PRIMARY KEY(org_id,customer_id,window_kind),
        FOREIGN KEY(org_id,customer_id) REFERENCES customers(org_id,customer_id)
    );

    DO $$
    DECLARE t text;
    BEGIN
        FOREACH t IN ARRAY ARRAY['customer_plans','customers','customer_nodes']
        LOOP
            EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',t);
            EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY',t);
            EXECUTE format(
                'CREATE POLICY tenant_isolation ON %I '
                'USING(org_id=current_setting(''usagegate.org_id'')::uuid) '
                'WITH CHECK(org_id=current_setting(''usagegate.org_id'')::uuid)',t);
        END LOOP;
    END $$;

    -- Materialize and synchronize a customer's effective plan without manual node creation.
    -- Existing nodes are versioned in place (limit/suspension) or given a new window_revision
    -- (timezone/kind/strict/parent), keeping every previous counter, hold and lease intact.
    CREATE FUNCTION ug_sync_customer(p_org uuid, p_external text, p_at timestamptz)
    RETURNS void LANGUAGE plpgsql AS $$
    DECLARE
        c customers;
        p customer_plans;
        v_timezone text;
        v_suspended boolean;
        v_config jsonb;
        v_limits jsonb := '{}'::jsonb;
        k text;
        v_limit bigint;
        v_node_id uuid;
        v_node budget_nodes;
        v_old budget_nodes;
        v_version integer;
        v_name text;
        v_selector jsonb;
        v_same_window boolean;
        v_k record;
        v_override text;
    BEGIN
        PERFORM set_config('usagegate.org_id',p_org::text,true);
        SELECT * INTO c FROM customers
        WHERE org_id=p_org AND external_id=p_external FOR UPDATE;
        IF NOT FOUND THEN
            RETURN;
        END IF;
        SELECT * INTO p FROM customer_plans
        WHERE org_id=p_org AND plan_id=c.plan_id AND valid_to IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'customer plan % is not active',c.plan_id USING ERRCODE='UGNOB';
        END IF;
        v_timezone := coalesce(c.timezone,p.timezone);
        v_suspended := c.status='suspended';
        v_selector := jsonb_build_object('customer',p_external);

        FOREACH k IN ARRAY ARRAY['day','week','month'] LOOP
            v_override := c.overrides->>k;
            IF v_override IS NOT NULL THEN
                v_limit := v_override::bigint;
            ELSE
                v_limit := CASE k WHEN 'day' THEN p.day_limit_nano
                                  WHEN 'week' THEN p.week_limit_nano
                                  ELSE p.month_limit_nano END;
            END IF;
            IF v_limit IS NOT NULL THEN
                v_limits := v_limits || jsonb_build_object(k,v_limit);
            END IF;
        END LOOP;
        v_config := jsonb_build_object(
            'plan_id',p.plan_id,'plan_version',p.version,'customer_version',c.version,
            'timezone',v_timezone,'suspended',v_suspended,'parent',p.parent_id,
            'strict',p."strict",'limits',v_limits);
        IF c.applied_config = v_config THEN
            RETURN;
        END IF;

        FOREACH k IN ARRAY ARRAY['day','week','month'] LOOP
            v_limit := NULLIF(v_limits->>k,'')::bigint;
            SELECT node_id INTO v_node_id FROM customer_nodes
            WHERE org_id=p_org AND customer_id=c.customer_id AND window_kind=k;
            v_node := NULL;
            IF v_node_id IS NOT NULL THEN
                SELECT * INTO v_node FROM budget_nodes
                WHERE org_id=p_org AND node_id=v_node_id AND valid_to IS NULL;
            END IF;

            IF v_limit IS NULL THEN
                IF FOUND AND v_node.node_id IS NOT NULL THEN
                    FOR v_k IN SELECT scope_key,window_id FROM budget_counters
                        WHERE org_id=p_org AND node_id=v_node_id
                          AND (window_end IS NULL OR window_end>p_at)
                    LOOP
                        PERFORM ug_escrow_drain_key(p_org,v_node_id,v_k.scope_key,
                            v_k.window_id,'reconfigured',p_at,true,NULL,false);
                    END LOOP;
                    UPDATE budget_nodes SET valid_to=p_at
                    WHERE org_id=p_org AND node_id=v_node_id AND valid_to IS NULL;
                    DELETE FROM customer_nodes
                    WHERE org_id=p_org AND customer_id=c.customer_id AND window_kind=k;
                END IF;
                CONTINUE;
            END IF;

            v_name := 'customer:' || left(p_external,230) || ':' || k;
            IF v_node.node_id IS NULL THEN
                DELETE FROM customer_nodes
                WHERE org_id=p_org AND customer_id=c.customer_id AND window_kind=k;
                v_node_id := gen_random_uuid();
                PERFORM ug_create_node(p_org,v_node_id,p.parent_id,v_name,v_selector,
                    v_limit,k,v_timezone,NULL,NULL,p."strict");
                IF v_suspended THEN
                    PERFORM ug_configure_node(p_org,v_node_id,v_limit,'off',NULL,NULL,NULL,true);
                END IF;
                INSERT INTO customer_nodes(org_id,customer_id,window_kind,node_id)
                VALUES(p_org,c.customer_id,k,v_node_id);
            ELSE
                v_same_window := v_node.window_kind=k AND v_node.window_tz=v_timezone
                    AND v_node.window_seconds IS NULL AND v_node.window_anchor IS NULL;
                IF v_same_window AND v_node."strict"=p."strict"
                   AND v_node.parent_id IS NOT DISTINCT FROM p.parent_id
                   AND v_node.selector=v_selector THEN
                    IF v_node.limit_nano<>v_limit OR v_node.suspended<>v_suspended
                       OR v_node.escrow<>'off' THEN
                        PERFORM ug_configure_node(p_org,v_node_id,v_limit,'off',
                            NULL,NULL,NULL,v_suspended);
                    END IF;
                ELSE
                    UPDATE budget_nodes SET valid_to=p_at
                    WHERE org_id=p_org AND node_id=v_node_id AND valid_to IS NULL
                    RETURNING * INTO v_old;
                    v_version := v_old.version + 1;
                    INSERT INTO budget_nodes(org_id,node_id,version,parent_id,name,selector,
                        limit_nano,window_kind,window_tz,window_seconds,window_anchor,strict,
                        valid_from,escrow,escrow_grant_nano,escrow_exact_threshold_nano,
                        escrow_idle_seconds,suspended)
                    VALUES(p_org,v_node_id,v_version,p.parent_id,v_name,v_selector,v_limit,
                        k,v_timezone,NULL,NULL,p."strict",p_at,'off',NULL,NULL,NULL,
                        v_suspended);
                    IF v_same_window THEN
                        UPDATE budget_counters SET limit_nano=v_limit,
                            config_version=v_version,suspended=v_suspended
                        WHERE org_id=p_org AND node_id=v_node_id
                          AND (window_end IS NULL OR window_end>p_at);
                    END IF;
                END IF;
            END IF;
        END LOOP;

        UPDATE customers SET applied_config=v_config
        WHERE org_id=p_org AND customer_id=c.customer_id;
    END $$;

    DROP FUNCTION ug_resolve_chain(uuid,jsonb,timestamptz);
    CREATE FUNCTION ug_resolve_chain_base(p_org uuid,p_tags jsonb,p_at timestamptz)
    RETURNS TABLE (node_id uuid,scope_key text,matched boolean,strict boolean,
                   limit_nano bigint,window_id text,window_start timestamptz,
                   window_end timestamptz,version integer,suspended boolean,escrow boolean,
                   escrow_grant_nano bigint,escrow_exact_threshold_nano bigint,
                   escrow_idle_seconds integer)
    LANGUAGE sql STABLE AS $$
        WITH RECURSIVE current_nodes AS (
            SELECT * FROM budget_nodes n WHERE n.org_id=p_org AND n.valid_to IS NULL
        ), applicable AS (
            SELECT n.* FROM current_nodes n
            WHERE n.parent_id IS NULL AND NOT EXISTS (
                SELECT 1 FROM jsonb_each_text(n.selector) s(k,v)
                WHERE s.v<>'*' AND NOT (p_tags ? s.k AND p_tags->>s.k=s.v))
            UNION ALL
            SELECT n.* FROM current_nodes n JOIN applicable p ON n.parent_id=p.node_id
            WHERE NOT EXISTS (
                SELECT 1 FROM jsonb_each_text(n.selector) s(k,v)
                WHERE s.v<>'*' AND NOT (p_tags ? s.k AND p_tags->>s.k=s.v))
        ), matched_nodes AS (
            SELECT n.node_id FROM applicable n
            WHERE EXISTS (
                SELECT 1 FROM jsonb_each_text(n.selector) s(k,v) WHERE s.v='*')
            OR NOT EXISTS (
                SELECT 1 FROM jsonb_each_text(n.selector) s(k,v)
                WHERE NOT (p_tags ? s.k AND (s.v='*' OR p_tags->>s.k=s.v)))
        ), walk(node_id,matched) AS (
            SELECT m.node_id,true FROM matched_nodes m
            UNION
            SELECT n.parent_id,false FROM walk w
            JOIN current_nodes n ON n.node_id=w.node_id WHERE n.parent_id IS NOT NULL
        )
        SELECT n.node_id,
            CASE
                WHEN EXISTS (SELECT 1 FROM jsonb_each_text(n.selector) s(k,v)
                             WHERE s.v='*' AND NOT p_tags ? s.k) THEN NULL
                ELSE coalesce((SELECT jsonb_object_agg(s.k,p_tags->>s.k)::text
                    FROM jsonb_each_text(n.selector) s(k,v) WHERE s.v='*'),'')
            END AS scope_key,
            bool_or(w.matched),n.strict,n.limit_nano,
            win.window_id || CASE WHEN n.window_revision>0
                                  THEN ':'||'r'||n.window_revision ELSE '' END,
            win.window_start,win.window_end,n.version,n.suspended,n.escrow='on',
            n.escrow_grant_nano,n.escrow_exact_threshold_nano,n.escrow_idle_seconds
        FROM walk w JOIN current_nodes n ON n.node_id=w.node_id
        CROSS JOIN LATERAL ug_window(n.window_kind,n.window_tz,n.window_seconds,
            n.window_anchor,p_at) win
        GROUP BY n.node_id,n.selector,n.strict,n.limit_nano,win.window_id,win.window_start,
            win.window_end,n.version,n.suspended,n.escrow,n.escrow_grant_nano,
            n.escrow_exact_threshold_nano,n.escrow_idle_seconds,n.window_revision
    $$;

    CREATE FUNCTION ug_resolve_chain(p_org uuid,p_tags jsonb,p_at timestamptz)
    RETURNS TABLE (node_id uuid,scope_key text,matched boolean,strict boolean,
                   limit_nano bigint,window_id text,window_start timestamptz,
                   window_end timestamptz,version integer,suspended boolean,escrow boolean,
                   escrow_grant_nano bigint,escrow_exact_threshold_nano bigint,
                   escrow_idle_seconds integer)
    LANGUAGE plpgsql VOLATILE AS $$
    DECLARE
        v_customer text;
    BEGIN
        PERFORM set_config('usagegate.org_id',p_org::text,true);
        IF EXISTS (SELECT 1 FROM customer_plans WHERE org_id=p_org AND valid_to IS NULL)
           OR EXISTS (SELECT 1 FROM customers WHERE org_id=p_org) THEN
            v_customer := p_tags->>'customer';
            IF v_customer IS NULL OR v_customer='' THEN
                RAISE EXCEPTION 'a customer identity is required for this organization'
                    USING ERRCODE='UGNOB';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM customers WHERE org_id=p_org
                           AND external_id=v_customer) THEN
                RAISE EXCEPTION 'unknown customer %',v_customer USING ERRCODE='UGNOB';
            END IF;
            PERFORM ug_sync_customer(p_org,v_customer,p_at);
        END IF;
        RETURN QUERY SELECT * FROM ug_resolve_chain_base(p_org,p_tags,p_at);
    END $$;

    GRANT SELECT,INSERT,UPDATE ON customer_plans,customers TO usagegate_app;
    GRANT SELECT,INSERT,UPDATE,DELETE ON customer_nodes TO usagegate_app;
    GRANT EXECUTE ON FUNCTION ug_sync_customer(uuid,text,timestamptz),
        ug_resolve_chain_base(uuid,jsonb,timestamptz),
        ug_resolve_chain(uuid,jsonb,timestamptz) TO usagegate_app;
    """)


def downgrade() -> None:
    source = Path(__file__).with_name("m4_0002_escrow_leases.py").read_text()
    match = re.search(
        r"^CREATE FUNCTION ug_resolve_chain\(p_org uuid.*?^\$\$;",
        source,
        re.MULTILINE | re.DOTALL,
    )
    if not match:
        raise RuntimeError("cannot restore ug_resolve_chain")
    op.execute(r"""
    DROP FUNCTION ug_resolve_chain(uuid,jsonb,timestamptz);
    DROP FUNCTION ug_resolve_chain_base(uuid,jsonb,timestamptz);
    DROP FUNCTION ug_sync_customer(uuid,text,timestamptz);
    DROP TABLE customer_nodes,customers,customer_plans;
    DROP TRIGGER budget_window_revision ON budget_nodes;
    DROP FUNCTION ug_budget_window_revision();
    ALTER TABLE budget_nodes DROP COLUMN window_revision;
    CREATE FUNCTION ug_check_window_version() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF EXISTS (SELECT FROM budget_nodes a JOIN budget_nodes b USING(org_id,node_id)
        WHERE a.org_id=NEW.org_id AND a.node_id=NEW.node_id AND a.version=OLD.config_version
          AND b.version=NEW.config_version AND
          (a.window_kind,a.window_tz,a.window_seconds,a.window_anchor) IS DISTINCT FROM
          (b.window_kind,b.window_tz,b.window_seconds,b.window_anchor)) THEN
        RAISE EXCEPTION 'retry admission after window change' USING ERRCODE='40001';
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER ug_check_window BEFORE UPDATE OF config_version ON budget_counters
    FOR EACH ROW WHEN (OLD.config_version IS DISTINCT FROM NEW.config_version)
    EXECUTE FUNCTION ug_check_window_version();
    """)
    op.execute(match.group(0))
    op.execute(
        "GRANT EXECUTE ON FUNCTION ug_resolve_chain(uuid,jsonb,timestamptz) TO usagegate_app"
    )
