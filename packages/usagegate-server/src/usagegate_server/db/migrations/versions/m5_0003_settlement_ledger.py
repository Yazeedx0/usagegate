import re
from pathlib import Path

from alembic import op

# M5 — ingestion, settlement poster, double-entry ledger (ADR-0020).
#
# Facts are applied as a *set*: every fact upserts a monotone attempt row, and the reservation's
# state is then recomputed from its attempts and flags (ug_reservation_apply). Order, batching
# and duplication therefore cannot change the final state or the balances (R6, I2, I3).
#
# One function (ug_reservation_apply) serves the poster, the deadline sweeper, the provisional
# policy job and operator resolution. It updates the reservation and writes its journal and
# transition, and returns the counter/lease deltas. ug_apply_parts applies a whole batch's
# deltas once per key, in the canonical lock order of ADR-0019: per key ascending, the key's
# leases by lease_id, then its counter, and finally the rollup rows in sorted order.
#
# Money: every amount is an integer nano-USD. Charges are rounded once per settled attempt
# (R-b) by the server's pricing engine before they reach SQL; SQL only adds and subtracts.
#
# New SQLSTATE: UGLED unbalanced or invalid ledger entry.

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TABLES = r"""
-- ---------------------------------------------------------------- configuration columns
ALTER TABLE orgs ADD COLUMN uncertain_settle_after_seconds integer NOT NULL DEFAULT 259200
    CHECK (uncertain_settle_after_seconds >= 1);
CREATE POLICY owner_cross_org_read ON orgs FOR SELECT TO usagegate_owner USING (true);

ALTER TABLE reservations
    ADD COLUMN charged_nano bigint NOT NULL DEFAULT 0 CHECK (charged_nano >= 0),
    ADD COLUMN uncertain_nano bigint NOT NULL DEFAULT 0 CHECK (uncertain_nano >= 0),
    ADD COLUMN provisional_nano bigint NOT NULL DEFAULT 0 CHECK (provisional_nano >= 0),
    ADD COLUMN written_off_nano bigint NOT NULL DEFAULT 0 CHECK (written_off_nano >= 0),
    ADD COLUMN overdraft_nano bigint NOT NULL DEFAULT 0 CHECK (overdraft_nano >= 0),
    ADD COLUMN declared_attempts integer NULL CHECK (declared_attempts >= 0),
    ADD COLUMN abandoned boolean NOT NULL DEFAULT false,
    ADD COLUMN release_proof text NULL CHECK (release_proof IN ('no_dispatch_intent')),
    ADD COLUMN resolution text NULL CHECK (resolution IN ('provisional', 'aggregate_zero_case',
                                                          'operator_writeoff')),
    ADD COLUMN uncertain_at timestamptz NULL,
    ADD COLUMN provisional_journal_id uuid NULL,
    ADD COLUMN writeoff_journal_id uuid NULL;
-- Orphan settlements (async-failover loss) are recorded without a hold: bound 0, flagged.
ALTER TABLE reservations DROP CONSTRAINT reservations_bound_nano_check;
ALTER TABLE reservations ADD CONSTRAINT reservations_bound_nano_check
    CHECK (bound_nano BETWEEN 0 AND 1000000000000000000
           AND (bound_nano >= 1 OR 'orphan' = ANY (flags)));
-- Reservations already UNCERTAIN under M3/M4 start their policy clock at the upgrade.
ALTER TABLE reservations NO FORCE ROW LEVEL SECURITY;
UPDATE reservations SET uncertain_nano = hold_nano, uncertain_at = ug_now()
WHERE state = 'UNCERTAIN';
ALTER TABLE reservations FORCE ROW LEVEL SECURITY;
CREATE INDEX reservations_uncertain_since ON reservations (org_id, uncertain_at)
    WHERE state IN ('UNCERTAIN', 'PARTIAL');
CREATE INDEX reservations_uncertain_global ON reservations (uncertain_at)
    WHERE state IN ('UNCERTAIN', 'PARTIAL');

ALTER TABLE reservation_transitions DROP CONSTRAINT reservation_transitions_cause_kind_check;
ALTER TABLE reservation_transitions ADD CONSTRAINT reservation_transitions_cause_kind_check
    CHECK (cause_kind IN ('admit', 'topup', 'extend', 'deadline', 'settle', 'provisional',
                          'resolve', 'orphan'));

-- Attempts: the server-side record of what is known about each billable attempt.
ALTER TABLE attempts
    ADD COLUMN charged_nano bigint NOT NULL DEFAULT 0 CHECK (charged_nano >= 0),
    ADD COLUMN posted_nano bigint NOT NULL DEFAULT 0 CHECK (posted_nano >= 0),
    ADD COLUMN provider text NULL,
    ADD COLUMN pricing jsonb NULL,
    ADD COLUMN unpriced_code text NULL,
    ADD COLUMN outcome_event_id uuid NULL;

-- Escrow leases: settlement debits move reserved -> consumed; compaction moves consumed into
-- the counter's spent (ARCHITECTURE §4.3). EL2 gains the compacted term.
ALTER TABLE escrow_leases
    ADD COLUMN compacted_nano bigint NOT NULL DEFAULT 0 CHECK (compacted_nano >= 0),
    ADD COLUMN last_compacted_at timestamptz NULL;
ALTER TABLE escrow_leases DROP CONSTRAINT escrow_lease_conservation;
ALTER TABLE escrow_leases ADD CONSTRAINT escrow_lease_conservation
    CHECK (granted_nano = amount_nano + returned_nano + expired_nano + compacted_nano);
ALTER TABLE escrow_lease_events DROP CONSTRAINT escrow_lease_events_kind_check;
ALTER TABLE escrow_lease_events ADD CONSTRAINT escrow_lease_events_kind_check
    CHECK (kind IN ('grant', 'refill', 'return', 'expire', 'compact'));
CREATE INDEX escrow_leases_uncompacted ON escrow_leases (org_id, last_compacted_at)
    WHERE consumed_nano > 0;
CREATE INDEX escrow_leases_uncompacted_global ON escrow_leases (last_compacted_at)
    WHERE consumed_nano > 0;

ALTER TABLE budget_counters
    ADD COLUMN provisional_nano bigint NOT NULL DEFAULT 0 CHECK (provisional_nano >= 0),
    ADD CONSTRAINT budget_counters_provisional_within_spent
        CHECK (provisional_nano <= spent_nano);

-- ---------------------------------------------------------------- ingestion (DATA_MODEL §2.5)
-- Not partitioned in M5: uniqueness of (org_id, event_id) (I2) cannot be enforced across range
-- partitions without the partition key. Partitioning needs a deduplication design of its own and
-- is deferred until measurements justify it.
CREATE TABLE event_inbox (
    org_id             uuid NOT NULL REFERENCES orgs (org_id),
    event_id           uuid NOT NULL,
    received_at        timestamptz NOT NULL,
    instance_id        text NOT NULL CHECK (instance_id ~ '^[A-Za-z0-9._:-]{1,96}$'),
    local_seq          bigint NOT NULL CHECK (local_seq >= 1),
    sequence           bigint NOT NULL CHECK (sequence >= 1),
    reservation_id     uuid NOT NULL,
    kind               text NOT NULL CHECK (kind IN ('attempt_intent', 'attempt_finished',
                                                     'reservation_abandoned',
                                                     'reservation_settled',
                                                     'reservation_released')),
    attempt_no         integer NULL CHECK (attempt_no >= 1),
    payload            jsonb NOT NULL,
    payload_hash       bytea NOT NULL CHECK (length(payload_hash) = 32),
    priced             jsonb NULL,
    posted_at          timestamptz NULL,
    quarantined_reason text NULL,
    retry_after        timestamptz NULL,
    PRIMARY KEY (org_id, event_id),
    CHECK (quarantined_reason IS NULL OR posted_at IS NOT NULL)
);
CREATE INDEX event_inbox_pending ON event_inbox (org_id, received_at, event_id)
    WHERE posted_at IS NULL;
CREATE INDEX event_inbox_pending_global ON event_inbox (received_at) WHERE posted_at IS NULL;
CREATE INDEX event_inbox_by_reservation ON event_inbox (org_id, reservation_id);
CREATE INDEX event_inbox_by_instance ON event_inbox (org_id, instance_id, local_seq);

-- Intact-spool evidence (FAILURE_SEMANTICS §2.3): the highest local sequence the server holds.
CREATE TABLE spool_instances (
    org_id         uuid NOT NULL REFERENCES orgs (org_id),
    instance_id    text NOT NULL,
    first_seen     timestamptz NOT NULL,
    last_seen      timestamptz NOT NULL,
    max_acked_seq  bigint NOT NULL CHECK (max_acked_seq >= 0),
    PRIMARY KEY (org_id, instance_id)
);

-- Global registry of response classes verified as non-billable (E4, gate G3). Empty until the
-- controlled experiments of M6 populate it: until then every 4xx/429 outcome is uncertain.
CREATE TABLE non_billable_registry (
    provider        text NOT NULL,
    api             text NOT NULL,
    http_status     integer NOT NULL CHECK (http_status BETWEEN 400 AND 499),
    error_type      text NOT NULL,
    status          text NOT NULL CHECK (status = 'VERIFIED'),
    experiment_ids  text[] NOT NULL CHECK (cardinality(experiment_ids) > 0),
    verified_at     timestamptz NOT NULL,
    expires_at      timestamptz NOT NULL,
    PRIMARY KEY (provider, api, http_status, error_type)
);

ALTER TABLE non_billable_registry ENABLE ROW LEVEL SECURITY;
ALTER TABLE non_billable_registry FORCE ROW LEVEL SECURITY;
CREATE POLICY registry_owner ON non_billable_registry TO usagegate_owner USING (true);

-- ---------------------------------------------------------------- ledger (DATA_MODEL §2.6)
CREATE TABLE ledger_accounts (
    org_id      uuid NOT NULL REFERENCES orgs (org_id),
    account_id  uuid NOT NULL,
    kind        text NOT NULL CHECK (kind IN ('budget_spend', 'provider_payable',
                                              'provisional_charge', 'writeoff',
                                              'uncertain_clearing')),
    ref         text NOT NULL DEFAULT '',
    PRIMARY KEY (org_id, account_id),
    UNIQUE (org_id, kind, ref)
);

-- evidence_class E3 (aggregate provider billing) and the adjustment accounts arrive with
-- reconciliation (M10), together with invariant L4.
CREATE TABLE journal (
    org_id          uuid NOT NULL REFERENCES orgs (org_id),
    journal_id      uuid NOT NULL,
    posted_at       timestamptz NOT NULL,
    effective_at    timestamptz NOT NULL,
    source_kind     text NOT NULL CHECK (source_kind IN ('event', 'policy', 'operator',
                                                         'correction')),
    source_id       text NOT NULL CHECK (length(source_id) BETWEEN 1 AND 200),
    reason          text NOT NULL CHECK (length(reason) BETWEEN 1 AND 500),
    evidence_class  text NOT NULL CHECK (evidence_class IN ('E1', 'provisional_policy',
                                                            'operator')),
    reservation_id  uuid NULL,
    correction_of   uuid NULL,
    PRIMARY KEY (org_id, journal_id),
    UNIQUE (org_id, source_kind, source_id),
    FOREIGN KEY (org_id, correction_of) REFERENCES journal (org_id, journal_id),
    CHECK ((source_kind = 'correction') = (correction_of IS NOT NULL))
);
CREATE INDEX journal_by_reservation ON journal (org_id, reservation_id);

CREATE TABLE postings (
    org_id          uuid NOT NULL,
    journal_id      uuid NOT NULL,
    leg             integer NOT NULL CHECK (leg >= 1),
    account_id      uuid NOT NULL,
    amount_nano     bigint NOT NULL CHECK (amount_nano <> 0),
    reservation_id  uuid NULL,
    attempt_no      integer NULL,
    pricing         jsonb NULL,
    exact_amount    text NULL,
    PRIMARY KEY (org_id, journal_id, leg),
    FOREIGN KEY (org_id, journal_id) REFERENCES journal (org_id, journal_id),
    FOREIGN KEY (org_id, account_id) REFERENCES ledger_accounts (org_id, account_id)
);
CREATE INDEX postings_by_reservation ON postings (org_id, reservation_id);
CREATE INDEX postings_by_account ON postings (org_id, account_id);

-- L1: append-only for every role, enforced by privileges and by trigger.
CREATE TRIGGER ledger_accounts_append_only BEFORE UPDATE OR DELETE ON ledger_accounts
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER journal_append_only BEFORE UPDATE OR DELETE ON journal
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER postings_append_only BEFORE UPDATE OR DELETE ON postings
    FOR EACH ROW EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER ledger_accounts_no_truncate BEFORE TRUNCATE ON ledger_accounts
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER journal_no_truncate BEFORE TRUNCATE ON journal
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();
CREATE TRIGGER postings_no_truncate BEFORE TRUNCATE ON postings
    FOR EACH STATEMENT EXECUTE FUNCTION ug_refuse_mutation();

-- L2: every journal has at least two legs and they sum to zero, checked at commit.
CREATE FUNCTION ug_check_journal_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_sum numeric;
    v_legs integer;
BEGIN
    SELECT coalesce(sum(amount_nano), 0), count(*) INTO v_sum, v_legs
    FROM postings WHERE org_id = NEW.org_id AND journal_id = NEW.journal_id;
    IF v_legs < 2 OR v_sum <> 0 THEN
        RAISE EXCEPTION 'journal % is not balanced (% legs, sum %)', NEW.journal_id, v_legs, v_sum
            USING ERRCODE = 'UGLED';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER postings_balanced AFTER INSERT ON postings
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ug_check_journal_balanced();
CREATE FUNCTION ug_check_journal_has_legs() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM postings WHERE org_id = NEW.org_id
                   AND journal_id = NEW.journal_id) THEN
        RAISE EXCEPTION 'journal % has no postings', NEW.journal_id USING ERRCODE = 'UGLED';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER journal_has_legs AFTER INSERT ON journal
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ug_check_journal_has_legs();

-- Rollups are a projection of the journal (L5), keyed by the reservation's admission hour.
CREATE TABLE spend_hourly (
    org_id            uuid NOT NULL REFERENCES orgs (org_id),
    bucket            timestamptz NOT NULL,
    node_id           uuid NOT NULL,
    scope_key         text NOT NULL,
    provider          text NOT NULL,
    model             text NOT NULL,
    certain_nano      bigint NOT NULL DEFAULT 0 CHECK (certain_nano >= 0),
    provisional_nano  bigint NOT NULL DEFAULT 0 CHECK (provisional_nano >= 0),
    PRIMARY KEY (org_id, bucket, node_id, scope_key, provider, model)
);

-- Outbox rows are written in the settling transaction; delivery arrives with M11.
CREATE TABLE alert_outbox (
    org_id        uuid NOT NULL REFERENCES orgs (org_id),
    alert_id      uuid NOT NULL,
    dedup_key     text NOT NULL,
    kind          text NOT NULL,
    payload       jsonb NOT NULL,
    created_at    timestamptz NOT NULL,
    delivered_at  timestamptz NULL,
    PRIMARY KEY (org_id, alert_id),
    UNIQUE (org_id, dedup_key)
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['event_inbox', 'spool_instances', 'ledger_accounts', 'journal',
                             'postings', 'spend_hourly', 'alert_outbox']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I '
            'USING (org_id = current_setting(''usagegate.org_id'')::uuid) '
            'WITH CHECK (org_id = current_setting(''usagegate.org_id'')::uuid)', t);
    END LOOP;
END $$;
CREATE POLICY owner_cross_org_read ON event_inbox FOR SELECT TO usagegate_owner USING (true);

-- ---------------------------------------------------------------- state machine guard
-- FINANCIAL_INVARIANTS §2.2, plus the two never-hide-spend corrections: late billing evidence
-- after a release proof, and billing evidence for an unadmitted (denied) call.
CREATE OR REPLACE FUNCTION ug_reservation_state_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state = NEW.state THEN
        RETURN NEW;
    END IF;
    IF NEW.deadline IS NULL AND (OLD.state, NEW.state) IN (
        ('HELD', 'DENIED'), ('HELD', 'UNCERTAIN'), ('HELD', 'SETTLED_EXACT'),
        ('HELD', 'PARTIAL'), ('HELD', 'RELEASED'),
        ('UNCERTAIN', 'PARTIAL'), ('UNCERTAIN', 'SETTLED_EXACT'), ('UNCERTAIN', 'RELEASED'),
        ('UNCERTAIN', 'PROVISIONAL'), ('UNCERTAIN', 'SETTLED_RESOLVED'),
        ('PARTIAL', 'SETTLED_EXACT'), ('PARTIAL', 'PROVISIONAL'),
        ('PARTIAL', 'SETTLED_RESOLVED'),
        ('PROVISIONAL', 'SETTLED_EXACT'), ('PROVISIONAL', 'SETTLED_RESOLVED'),
        ('PROVISIONAL', 'RELEASED'),
        ('SETTLED_RESOLVED', 'SETTLED_EXACT'),
        ('RELEASED', 'SETTLED_EXACT'), ('RELEASED', 'PARTIAL'),
        ('DENIED', 'SETTLED_EXACT'), ('DENIED', 'PARTIAL')) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'illegal reservation transition % -> %', OLD.state, NEW.state
        USING ERRCODE = 'UGSTA';
END $$;

CREATE OR REPLACE FUNCTION ug_escrow_lease_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'escrow leases are never deleted' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.org_id, NEW.lease_id, NEW.node_id, NEW.scope_key, NEW.window_id, NEW.holder,
        NEW.granted_at)
       IS DISTINCT FROM (OLD.org_id, OLD.lease_id, OLD.node_id, OLD.scope_key, OLD.window_id,
                         OLD.holder, OLD.granted_at) THEN
        RAISE EXCEPTION 'escrow lease identity and ownership are immutable' USING ERRCODE = 'UGSTA';
    END IF;
    IF OLD.state <> NEW.state AND NOT (
        (OLD.state = 'ACTIVE' AND NEW.state IN ('DRAINING', 'CLOSED'))
        OR (OLD.state = 'DRAINING' AND NEW.state = 'CLOSED')) THEN
        RAISE EXCEPTION 'illegal escrow lease transition % -> %', OLD.state, NEW.state
            USING ERRCODE = 'UGSTA';
    END IF;
    IF NEW.granted_nano < OLD.granted_nano OR NEW.returned_nano < OLD.returned_nano
       OR NEW.expired_nano < OLD.expired_nano OR NEW.compacted_nano < OLD.compacted_nano THEN
        RAISE EXCEPTION 'escrow lease cumulative amounts never decrease' USING ERRCODE = 'UGSTA';
    END IF;
    RETURN NEW;
END $$;
"""

HELPERS = r"""
-- ---------------------------------------------------------------- helpers
CREATE TYPE ug_part AS (
    node_id uuid, scope_key text, window_id text, lease_id uuid,
    d_held bigint, d_spent bigint, d_uncertain bigint, d_provisional bigint,
    l_consumed bigint, l_free bigint, l_uncertain bigint);
CREATE TYPE ug_rollup_part AS (
    bucket timestamptz, node_id uuid, scope_key text, provider text, model text,
    certain bigint, provisional bigint);
CREATE TYPE ug_apply_out AS (parts ug_part[], rollups ug_rollup_part[], changed boolean);

CREATE FUNCTION ug_add_flag(p_flags text[], p_flag text) RETURNS text[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN p_flag = ANY (p_flags) THEN p_flags ELSE array_append(p_flags, p_flag) END
$$;

-- Overlap of two half-open integer intervals [a_lo, a_hi) and [b_lo, b_hi).
CREATE FUNCTION ug_overlap(a_lo bigint, a_hi bigint, b_lo bigint, b_hi bigint) RETURNS bigint
LANGUAGE sql IMMUTABLE AS $$
    SELECT greatest(0, least(a_hi, b_hi) - greatest(a_lo, b_lo))
$$;

CREATE FUNCTION ug_alert(p_org uuid, p_kind text, p_dedup text, p_payload jsonb) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO alert_outbox (org_id, alert_id, dedup_key, kind, payload, created_at)
    VALUES (p_org, gen_random_uuid(), p_dedup, p_kind, p_payload, ug_now())
    ON CONFLICT (org_id, dedup_key) DO NOTHING
$$;

CREATE FUNCTION ug_account(p_org uuid, p_kind text, p_ref text DEFAULT '') RETURNS uuid
LANGUAGE plpgsql AS $$
DECLARE
    v uuid;
BEGIN
    SELECT account_id INTO v FROM ledger_accounts
    WHERE org_id = p_org AND kind = p_kind AND ref = p_ref;
    IF v IS NULL THEN
        INSERT INTO ledger_accounts (org_id, account_id, kind, ref)
        VALUES (p_org, gen_random_uuid(), p_kind, p_ref)
        ON CONFLICT (org_id, kind, ref) DO NOTHING
        RETURNING account_id INTO v;
        IF v IS NULL THEN  -- a concurrent creator committed first
            SELECT account_id INTO v FROM ledger_accounts
            WHERE org_id = p_org AND kind = p_kind AND ref = p_ref;
        END IF;
    END IF;
    RETURN v;
END $$;

-- Append one balanced journal entry. Returns NULL (and writes nothing) when the (kind, id)
-- source already posted: a replay never repeats a financial effect (I3).
-- p_legs: [{account_id, amount_nano, attempt_no?, pricing?, exact?}, ...], debit positive.
CREATE FUNCTION ug_post_journal(p_org uuid, p_source_kind text, p_source_id text, p_reason text,
                                p_evidence text, p_reservation uuid, p_effective timestamptz,
                                p_correction_of uuid, p_legs jsonb, p_now timestamptz)
RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE
    v_id uuid := gen_random_uuid();
    v_inserted uuid;
BEGIN
    INSERT INTO journal (org_id, journal_id, posted_at, effective_at, source_kind, source_id,
                         reason, evidence_class, reservation_id, correction_of)
    VALUES (p_org, v_id, p_now, p_effective, p_source_kind, p_source_id, p_reason, p_evidence,
            p_reservation, p_correction_of)
    ON CONFLICT (org_id, source_kind, source_id) DO NOTHING
    RETURNING journal_id INTO v_inserted;
    IF v_inserted IS NULL THEN
        RETURN NULL;
    END IF;
    INSERT INTO postings (org_id, journal_id, leg, account_id, amount_nano, reservation_id,
                          attempt_no, pricing, exact_amount)
    SELECT p_org, v_id, l.ord, l.account_id, l.amount_nano, p_reservation, l.attempt_no,
           l.pricing, l.exact
    FROM ROWS FROM (jsonb_to_recordset(p_legs)
         AS (account_id uuid, amount_nano bigint, attempt_no integer, pricing jsonb,
               exact text)) WITH ORDINALITY AS l(
                   account_id, amount_nano, attempt_no, pricing, exact, ord);
    RETURN v_id;
END $$;

-- Two-leg journal moving p_amount (> 0) from the credit account to the debit account.
CREATE FUNCTION ug_post_transfer(p_org uuid, p_source_kind text, p_source_id text,
                                 p_reason text, p_evidence text, p_reservation uuid,
                                 p_effective timestamptz, p_correction_of uuid,
                                 p_debit uuid, p_credit uuid, p_amount bigint, p_now timestamptz)
RETURNS uuid LANGUAGE sql AS $$
    SELECT ug_post_journal(
        p_org, p_source_kind, p_source_id, p_reason, p_evidence, p_reservation, p_effective,
        p_correction_of,
        jsonb_build_array(jsonb_build_object('account_id', p_debit, 'amount_nano', p_amount),
                          jsonb_build_object('account_id', p_credit, 'amount_nano', -p_amount)),
        p_now)
$$;
"""

FACTS = r"""
-- ---------------------------------------------------------------- fact handlers
-- Applies one inbox fact to the attempt rows and reservation flags. Monotone and idempotent:
--   rank: uncertain 1 < not_dispatched = rejected_unbilled 2 < lower_bound 3 < exact 4.
-- A fact only replaces lesser knowledge. Billing evidence replaces a non-billable claim (never
-- hide spend, flagged); a conflicting second exact settlement is quarantined, first wins.
-- Returns NULL, or the reason the fact was quarantined.
CREATE FUNCTION ug_apply_event(p_org uuid, e event_inbox, p_now timestamptz) RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    r reservations;
    a attempts;
    v_intent uuid;
    v_outcome text;
    v_old_rank integer;
    v_new_rank integer;
    v_charge bigint := 0;
    v_pricing jsonb;
    v_unpriced text;
    v_proof jsonb;
    v_evidence jsonb;
    v_ok boolean;
    v_declared integer;
BEGIN
    SELECT * INTO r FROM reservations WHERE org_id = p_org AND reservation_id = e.reservation_id;

    IF e.kind = 'attempt_intent' OR e.kind = 'attempt_finished' THEN
        v_intent := (e.payload ->> 'intent_id')::uuid;
        INSERT INTO attempts (org_id, reservation_id, attempt_no, intent_id, started_at)
        VALUES (p_org, e.reservation_id, e.attempt_no, v_intent, p_now)
        ON CONFLICT DO NOTHING;
        SELECT * INTO a FROM attempts
        WHERE org_id = p_org AND reservation_id = e.reservation_id
          AND attempt_no = e.attempt_no;
        IF NOT FOUND OR a.intent_id <> v_intent THEN
            RETURN 'intent_conflict';
        END IF;
        IF e.kind = 'attempt_intent' THEN
            RETURN NULL;
        END IF;

        v_outcome := e.payload ->> 'outcome';
        IF v_outcome IN ('exact', 'lower_bound') THEN
            IF e.priced ->> 'status' = 'priced' THEN
                v_charge := (e.priced ->> 'settled_nano')::bigint;
                v_pricing := e.priced -> 'record';
            ELSE
                -- Provider-reported usage the catalog cannot price is exposure, never zero.
                v_outcome := 'uncertain';
                v_unpriced := coalesce(e.priced ->> 'code', 'unpriced');
                PERFORM ug_alert(p_org, 'unpriced_usage', 'unpriced:' || e.event_id,
                    jsonb_build_object('reservation_id', e.reservation_id,
                                       'attempt_no', e.attempt_no, 'code', v_unpriced,
                                       'reason', e.priced ->> 'reason'));
            END IF;
        ELSIF v_outcome = 'rejected_unbilled' THEN
            IF EXISTS (SELECT 1 FROM non_billable_registry g
                       WHERE g.provider = r.provider AND g.api = r.api
                         AND g.http_status = (e.payload ->> 'http_status')::integer
                         AND g.error_type = e.payload ->> 'error_class'
                         AND g.expires_at > p_now) THEN
                v_proof := jsonb_build_object('kind', 'registry_non_billable',
                                              'http_status', e.payload -> 'http_status',
                                              'error_class', e.payload -> 'error_class');
            ELSE
                v_outcome := 'uncertain';  -- G3: a 4xx/429 is billable until verified otherwise
            END IF;
        ELSIF v_outcome = 'not_dispatched' THEN
            v_proof := jsonb_build_object('kind', 'not_dispatched');
        END IF;

        v_new_rank := CASE v_outcome WHEN 'uncertain' THEN 1 WHEN 'not_dispatched' THEN 2
                      WHEN 'rejected_unbilled' THEN 2 WHEN 'lower_bound' THEN 3 ELSE 4 END;
        v_old_rank := CASE coalesce(a.outcome, '') WHEN '' THEN 0 WHEN 'uncertain' THEN 1
                      WHEN 'not_dispatched' THEN 2 WHEN 'rejected_unbilled' THEN 2
                      WHEN 'lower_bound' THEN 3 ELSE 4 END;
        IF v_new_rank = 4 AND (v_charge < a.charged_nano
           OR (v_old_rank = 4 AND v_charge <> a.charged_nano)) THEN
            PERFORM ug_alert(p_org, 'conflicting_settlement', 'conflict:' || e.event_id,
                jsonb_build_object('reservation_id', e.reservation_id,
                                   'attempt_no', e.attempt_no, 'kept_nano', a.charged_nano,
                                   'quarantined_nano', v_charge));
            RETURN 'conflicting_settlement';
        END IF;
        IF v_new_rank > v_old_rank
           OR (v_new_rank = 3 AND v_old_rank = 3 AND v_charge > a.charged_nano) THEN
            IF a.outcome IN ('not_dispatched', 'rejected_unbilled')
               AND v_outcome IN ('lower_bound', 'exact') THEN
                UPDATE reservations SET flags = ug_add_flag(flags, 'release_contradicted')
                WHERE org_id = p_org AND reservation_id = e.reservation_id;
                PERFORM ug_alert(p_org, 'release_contradicted',
                                 'release_contradicted:' || e.reservation_id,
                    jsonb_build_object('reservation_id', e.reservation_id,
                                       'attempt_no', e.attempt_no));
            END IF;
            UPDATE attempts
            SET outcome = v_outcome, finished_at = p_now,
                http_status = (e.payload ->> 'http_status')::integer,
                provider_request_id = e.payload ->> 'provider_request_id',
                error_class = e.payload ->> 'error_class', usage = e.payload -> 'usage',
                proof = v_proof, charged_nano = v_charge, pricing = v_pricing,
                unpriced_code = v_unpriced,
                provider = coalesce(e.payload #>> '{usage,provider}', r.provider),
                outcome_event_id = e.event_id
            WHERE org_id = p_org AND reservation_id = e.reservation_id
              AND attempt_no = e.attempt_no;
        END IF;
        RETURN NULL;

    ELSIF e.kind = 'reservation_abandoned' THEN
        UPDATE reservations SET abandoned = true
        WHERE org_id = p_org AND reservation_id = e.reservation_id;
        RETURN NULL;

    ELSIF e.kind = 'reservation_settled' THEN
        v_declared := (e.payload ->> 'attempts')::integer;
        IF r.declared_attempts IS NOT NULL AND r.declared_attempts <> v_declared THEN
            RETURN 'conflicting_declaration';
        END IF;
        UPDATE reservations SET declared_attempts = v_declared
        WHERE org_id = p_org AND reservation_id = e.reservation_id;
        RETURN NULL;

    ELSIF e.kind = 'reservation_released' THEN
        -- no_dispatch_intent: only an intact adopted spool, covering everything the server has
        -- acknowledged for that instance, is evidence that nothing was dispatched (§2.3).
        v_evidence := e.payload -> 'evidence';
        SELECT si.max_acked_seq <= (v_evidence ->> 'highest_local_seq')::bigint INTO v_ok
        FROM spool_instances si
        WHERE si.org_id = p_org AND si.instance_id = v_evidence ->> 'spool_instance_id';
        IF NOT coalesce(v_ok, false)
           OR (v_evidence ->> 'integrity_ok')::boolean IS NOT TRUE
           OR (v_evidence ->> 'gap_free')::boolean IS NOT TRUE THEN
            RETURN 'release_evidence_insufficient';
        END IF;
        UPDATE reservations SET release_proof = 'no_dispatch_intent'
        WHERE org_id = p_org AND reservation_id = e.reservation_id;
        RETURN NULL;
    END IF;
    RETURN 'unknown_kind';
END $$;
"""

APPLY = r"""
-- ---------------------------------------------------------------- reservation apply
-- Recomputes one reservation's accounting from its attempts and flags, then moves it to the
-- target state: counter/lease deltas are *returned* (ug_apply_parts applies them per batch);
-- the reservation row, its transition, journal entries and alerts are written here.
--
-- Target (T certain spent, U uncertain, P provisional, W written off; H the hold):
--   all attempts known and exact/non-billable -> SETTLED_EXACT (T) or RELEASED (0)
--   call closed or deadline passed            -> PARTIAL (T > 0) or UNCERTAIN, U = max(H - T, 0)
--   policy clock elapsed (resolution)         -> PROVISIONAL, P = max(H - T, 0)
--   operator evidence                         -> SETTLED_RESOLVED, W = max(H - T, 0) for write-offs
-- Certain charges never decrease the state (R6); spend above the hold is recorded as overdraft
-- and is never refused (R3). The first exit from HELD also settles the escrow lease part:
-- consumed (spent), expired (uncertain) and free capacity are split by interval overlap.
CREATE FUNCTION ug_reservation_apply(p_org uuid, p_rid uuid, p_now timestamptz, p_cause text,
                                     p_trigger uuid, p_expire boolean DEFAULT false,
                                     p_resolution text DEFAULT NULL,
                                     p_detail jsonb DEFAULT '{}')
RETURNS ug_apply_out
LANGUAGE plpgsql AS $$
DECLARE
    r reservations;
    v_parts ug_part[] := '{}';
    v_rolls ug_rollup_part[] := '{}';
    v_none ug_apply_out := ROW('{}'::ug_part[], '{}'::ug_rollup_part[], false);
    v_C bigint; v_posted bigint; v_known integer; v_open boolean; v_unresolved boolean;
    v_claimed boolean; v_has_exact boolean; v_closed boolean; v_resolved boolean;
    v_release boolean;
    v_s1 text; v_T1 bigint; v_U1 bigint := 0; v_P1 bigint := 0; v_W1 bigint := 0; v_res text;
    v_H bigint; v_O bigint := 0; v_Tu bigint;
    v_T0 bigint; v_U0 bigint; v_P0 bigint; v_W0 bigint;
    v_chain jsonb := '[]'; v_flags text[]; v_bucket timestamptz;
    v_seq integer; v_j uuid; v_legs jsonb;
    v_prov_j uuid; v_write_j uuid;
    k record; v_l bigint; v_lc bigint; v_lu bigint; v_lf bigint; v_dc bigint; v_du bigint;
BEGIN
    SELECT * INTO r FROM reservations WHERE org_id = p_org AND reservation_id = p_rid FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'reservation % not found', p_rid USING ERRCODE = 'UGNTF';
    END IF;
    v_H := r.hold_nano; v_T0 := r.charged_nano; v_U0 := r.uncertain_nano;
    v_P0 := r.provisional_nano; v_W0 := r.written_off_nano;

    SELECT coalesce(sum(a.charged_nano), 0), coalesce(sum(a.posted_nano), 0),
           count(*) FILTER (WHERE a.outcome IS NOT NULL
                            AND a.attempt_no <= coalesce(r.declared_attempts, 0)),
           coalesce(bool_or(a.outcome IS NULL), false),
           coalesce(bool_or(a.outcome IN ('uncertain', 'lower_bound')), false),
           coalesce(bool_or(a.outcome IN ('exact', 'lower_bound', 'uncertain')), false),
           coalesce(bool_or(a.outcome = 'exact'), false)
    INTO v_C, v_posted, v_known, v_open, v_unresolved, v_claimed, v_has_exact
    FROM attempts a WHERE a.org_id = p_org AND a.reservation_id = p_rid;

    IF r.state = 'DENIED' AND v_C = 0 THEN
        RETURN v_none;
    END IF;
    v_closed := r.declared_attempts IS NOT NULL AND v_known = r.declared_attempts
                AND NOT v_open;
    v_resolved := v_closed AND NOT v_unresolved;
    v_release := v_C = 0 AND NOT v_claimed AND NOT v_open
                 AND (v_resolved OR r.abandoned OR r.release_proof IS NOT NULL);
    v_res := coalesce(p_resolution, r.resolution);

    IF v_resolved AND v_has_exact THEN
        v_s1 := 'SETTLED_EXACT'; v_T1 := v_C; v_res := NULL;
    ELSIF r.state = 'SETTLED_EXACT' THEN
        v_s1 := r.state; v_T1 := v_C; v_res := NULL;
    ELSIF v_release AND r.state IN ('HELD', 'UNCERTAIN', 'PROVISIONAL') THEN
        v_s1 := 'RELEASED'; v_T1 := 0; v_res := NULL;
    ELSIF r.state = 'RELEASED' AND v_C = 0 THEN
        RETURN v_none;
    ELSIF r.state = 'HELD' AND NOT v_closed AND NOT p_expire AND v_res IS NULL THEN
        RETURN v_none;
    ELSE
        v_T1 := v_C;
        IF v_res = 'provisional' THEN
            v_s1 := 'PROVISIONAL'; v_P1 := greatest(v_H - v_T1, 0);
        ELSIF v_res IN ('aggregate_zero_case', 'operator_writeoff') THEN
            v_s1 := 'SETTLED_RESOLVED';
            v_W1 := CASE WHEN v_res = 'operator_writeoff' THEN greatest(v_H - v_T1, 0) ELSE 0 END;
        ELSE
            v_s1 := CASE WHEN v_T1 > 0 THEN 'PARTIAL' ELSE 'UNCERTAIN' END;
            v_U1 := greatest(v_H - v_T1, 0); v_res := NULL;
        END IF;
    END IF;
    IF v_s1 = r.state AND v_T1 = v_T0 AND v_U1 = v_U0 AND v_P1 = v_P0 AND v_W1 = v_W0 THEN
        RETURN v_none;
    END IF;
    v_O := greatest(v_T1 - v_H, 0);

    -- ------------------------------------------------------------ counter and lease deltas
    IF r.state = 'HELD' THEN
        v_Tu := least(v_T1, v_H);
        FOR k IN
            SELECT c.elem AS elem, (c.elem ->> 'node_id')::uuid AS node_id,
                   c.elem ->> 'scope_key' AS scope_key, c.elem ->> 'window_id' AS window_id,
                   (c.elem ->> 'lease_id')::uuid AS lease_id,
                   coalesce((c.elem ->> 'lease_nano')::bigint, 0) AS lease_nano
            FROM jsonb_array_elements(r.chain) WITH ORDINALITY AS c (elem, ord) ORDER BY c.ord
        LOOP
            v_l := k.lease_nano;
            v_lc := ug_overlap(0, v_l, 0, v_Tu);
            v_lu := ug_overlap(0, v_l, v_Tu, v_Tu + v_U1);
            v_lf := ug_overlap(0, v_l, v_Tu + v_U1, v_H);
            v_dc := ug_overlap(v_l, v_H, 0, v_Tu);
            v_du := ug_overlap(v_l, v_H, v_Tu, v_Tu + v_U1);
            v_parts := v_parts || ROW(k.node_id, k.scope_key, k.window_id, k.lease_id,
                                      -(v_H - v_l), v_dc + v_O, v_du, 0::bigint,
                                      v_lc, v_lf, v_lu)::ug_part;
            v_chain := v_chain || CASE WHEN k.lease_id IS NULL THEN k.elem
                ELSE k.elem || jsonb_build_object('lease_consumed_nano', v_lc) END;
        END LOOP;
    ELSE
        v_chain := r.chain;
        FOR k IN SELECT (c.elem ->> 'node_id')::uuid AS node_id,
                        c.elem ->> 'scope_key' AS scope_key, c.elem ->> 'window_id' AS window_id
                 FROM jsonb_array_elements(r.chain) AS c (elem)
        LOOP
            v_parts := v_parts || ROW(k.node_id, k.scope_key, k.window_id, NULL::uuid, 0::bigint,
                                      (v_T1 + v_P1) - (v_T0 + v_P0), v_U1 - v_U0, v_P1 - v_P0,
                                      0::bigint, 0::bigint, 0::bigint)::ug_part;
        END LOOP;
    END IF;
    IF v_T1 <> v_T0 OR v_P1 <> v_P0 THEN
        v_bucket := date_trunc('hour', r.created_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC';
        FOR k IN SELECT (c.elem ->> 'node_id')::uuid AS node_id,
                        c.elem ->> 'scope_key' AS scope_key
                 FROM jsonb_array_elements(r.chain) AS c (elem)
        LOOP
            v_rolls := v_rolls || ROW(v_bucket, k.node_id, k.scope_key, r.provider,
                                      r.model_requested, v_T1 - v_T0, v_P1 - v_P0)::ug_rollup_part;
        END LOOP;
    END IF;

    -- ------------------------------------------------------------ ledger
    v_seq := ug_next_seq(p_org, p_rid);
    IF v_C <> v_posted THEN
        SELECT jsonb_agg(l.leg ORDER BY l.attempt_no, l.ord) INTO v_legs FROM (
            SELECT a.attempt_no, 1 AS ord,
                   jsonb_build_object('account_id', ug_account(p_org, 'budget_spend', ''),
                                      'amount_nano', a.charged_nano - a.posted_nano,
                                      'attempt_no', a.attempt_no, 'pricing', a.pricing,
                                      'exact', a.pricing ->> 'exact_total') AS leg
            FROM attempts a WHERE a.org_id = p_org AND a.reservation_id = p_rid
              AND a.charged_nano <> a.posted_nano
            UNION ALL
            SELECT a.attempt_no, 2,
                   jsonb_build_object('account_id',
                                      ug_account(p_org, 'provider_payable',
                                                 coalesce(a.provider, r.provider)),
                                      'amount_nano', a.posted_nano - a.charged_nano,
                                      'attempt_no', a.attempt_no)
            FROM attempts a WHERE a.org_id = p_org AND a.reservation_id = p_rid
              AND a.charged_nano <> a.posted_nano) l;
        v_j := ug_post_journal(
            p_org, CASE WHEN p_trigger IS NULL THEN 'policy' ELSE 'event' END,
            CASE WHEN p_trigger IS NULL THEN p_rid::text || ':' || v_seq || ':certain'
                 ELSE p_trigger::text END,
            'certain charge from provider-reported usage', 'E1', p_rid, r.created_at, NULL,
            v_legs, p_now);
        IF v_j IS NULL THEN
            RAISE EXCEPTION 'certain charge of % was already posted', p_rid USING ERRCODE = 'UGLED';
        END IF;
        UPDATE attempts SET posted_nano = charged_nano
        WHERE org_id = p_org AND reservation_id = p_rid AND charged_nano <> posted_nano;
    END IF;
    v_prov_j := r.provisional_journal_id; v_write_j := r.writeoff_journal_id;
    IF v_P1 > v_P0 THEN
        v_prov_j := ug_post_transfer(p_org, 'policy', p_rid || ':' || v_seq || ':provisional',
            'policy accrual of an unresolved uncertain charge', 'provisional_policy', p_rid,
            r.created_at, NULL, ug_account(p_org, 'provisional_charge', ''),
            ug_account(p_org, 'uncertain_clearing', ''), v_P1 - v_P0, p_now);
    ELSIF v_P1 < v_P0 THEN
        PERFORM ug_post_transfer(p_org, 'correction',
            p_rid || ':' || v_seq || ':provisional_reversal',
            'reversal of a provisional entry', 'provisional_policy', p_rid, r.created_at,
            r.provisional_journal_id, ug_account(p_org, 'uncertain_clearing', ''),
            ug_account(p_org, 'provisional_charge', ''), v_P0 - v_P1, p_now);
    END IF;
    IF v_W1 > v_W0 THEN
        v_write_j := ug_post_transfer(p_org, 'operator', p_rid || ':' || v_seq || ':writeoff',
            'operator write-off of an uncertain charge', 'operator', p_rid, r.created_at, NULL,
            ug_account(p_org, 'writeoff', ''), ug_account(p_org, 'uncertain_clearing', ''),
            v_W1 - v_W0, p_now);
    ELSIF v_W1 < v_W0 THEN
        PERFORM ug_post_transfer(p_org, 'correction',
            p_rid || ':' || v_seq || ':writeoff_reversal',
            'reversal of a write-off', 'operator', p_rid, r.created_at, r.writeoff_journal_id,
            ug_account(p_org, 'uncertain_clearing', ''), ug_account(p_org, 'writeoff', ''),
            v_W0 - v_W1, p_now);
    END IF;

    -- ------------------------------------------------------------ reservation, transition
    v_flags := r.flags;
    IF v_O > 0 THEN
        v_flags := ug_add_flag(v_flags, 'overdraft');
        PERFORM ug_alert(p_org, 'overdraft', 'overdraft:' || p_rid || ':' || v_O,
            jsonb_build_object('reservation_id', p_rid, 'hold_nano', v_H, 'charged_nano', v_T1,
                               'overdraft_nano', v_O));
    END IF;
    IF r.state = 'DENIED' THEN
        v_flags := ug_add_flag(v_flags, 'dispatched_after_denial');
        PERFORM ug_alert(p_org, 'dispatched_after_denial', 'denied_dispatch:' || p_rid,
            jsonb_build_object('reservation_id', p_rid, 'charged_nano', v_T1));
    END IF;
    UPDATE reservations
    SET state = v_s1, denied_node = NULL, charged_nano = v_T1, uncertain_nano = v_U1,
        provisional_nano = v_P1,
        written_off_nano = v_W1, overdraft_nano = v_O, deadline = NULL, chain = v_chain,
        flags = v_flags,
        resolution = CASE WHEN v_s1 IN ('PROVISIONAL', 'SETTLED_RESOLVED') THEN v_res END,
        uncertain_at = CASE WHEN v_s1 IN ('UNCERTAIN', 'PARTIAL')
                            THEN coalesce(uncertain_at, p_now) ELSE uncertain_at END,
        terminal_at = CASE WHEN v_s1 IN ('SETTLED_EXACT', 'RELEASED', 'SETTLED_RESOLVED')
                           THEN coalesce(terminal_at, p_now) ELSE terminal_at END,
        provisional_journal_id = v_prov_j, writeoff_journal_id = v_write_j
    WHERE org_id = p_org AND reservation_id = p_rid;
    INSERT INTO reservation_transitions (org_id, reservation_id, seq, from_state, to_state,
                                         cause_kind, cause_id, at, detail)
    VALUES (p_org, p_rid, v_seq, r.state, v_s1, p_cause, p_trigger::text, p_now,
            jsonb_build_object(
                'hold_nano', v_H, 'deadline', r.deadline, 'overdraft_nano', v_O,
                'from', jsonb_build_object('charged', v_T0, 'uncertain', v_U0,
                                           'provisional', v_P0, 'written_off', v_W0),
                'to', jsonb_build_object('charged', v_T1, 'uncertain', v_U1,
                                         'provisional', v_P1, 'written_off', v_W1))
            || p_detail);
    RETURN ROW(v_parts, v_rolls, true)::ug_apply_out;
END $$;

-- ---------------------------------------------------------------- batch application
-- Applies the deltas of many reservations once per key, in the canonical lock order of
-- ADR-0019: keys ascending; per key the referenced leases by lease_id, then the counter.
-- Lease free capacity returns to the lease while it is ACTIVE, else to the counter.
CREATE FUNCTION ug_apply_parts(p_org uuid, p_parts ug_part[], p_rollups ug_rollup_part[],
                               p_now timestamptz)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    k record;
    l record;
    el escrow_leases;
    v_held bigint; v_unc bigint; v_escrow bigint; v_ret bigint; v_seq integer; v_amount bigint;
    v_close boolean;
BEGIN
    FOR k IN
        SELECT x.node_id, x.scope_key, x.window_id, sum(x.d_held)::bigint AS d_held,
               sum(x.d_spent)::bigint AS d_spent, sum(x.d_uncertain)::bigint AS d_unc,
               sum(x.d_provisional)::bigint AS d_prov
        FROM unnest(p_parts) x GROUP BY x.node_id, x.scope_key, x.window_id
        ORDER BY x.node_id, x.scope_key, x.window_id
    LOOP
        PERFORM 1 FROM escrow_leases el2
        WHERE el2.org_id = p_org AND el2.lease_id IN (
            SELECT x.lease_id FROM unnest(p_parts) x
            WHERE x.node_id = k.node_id AND x.scope_key = k.scope_key
              AND x.window_id = k.window_id AND x.lease_id IS NOT NULL)
        ORDER BY el2.lease_id FOR UPDATE;
        PERFORM 1 FROM budget_counters bc
        WHERE bc.org_id = p_org AND bc.node_id = k.node_id AND bc.scope_key = k.scope_key
          AND bc.window_id = k.window_id
        FOR UPDATE;
        v_held := k.d_held; v_unc := k.d_unc; v_escrow := 0;
        FOR l IN
            SELECT x.lease_id, sum(x.l_consumed)::bigint AS lc, sum(x.l_free)::bigint AS lf,
                   sum(x.l_uncertain)::bigint AS lu
            FROM unnest(p_parts) x
            WHERE x.node_id = k.node_id AND x.scope_key = k.scope_key
              AND x.window_id = k.window_id AND x.lease_id IS NOT NULL
            GROUP BY x.lease_id ORDER BY x.lease_id
        LOOP
            SELECT * INTO el FROM escrow_leases WHERE org_id = p_org AND lease_id = l.lease_id;
            v_ret := CASE WHEN el.state = 'ACTIVE' THEN 0 ELSE l.lf END;
            v_amount := el.amount_nano - l.lu - v_ret;
            v_seq := el.event_seq;
            IF l.lu > 0 THEN
                v_seq := v_seq + 1;
                INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind, amount_nano, at,
                                                 detail)
                VALUES (p_org, l.lease_id, v_seq, 'expire', l.lu, p_now,
                        jsonb_build_object('cause', 'uncertain'));
            END IF;
            IF v_ret > 0 THEN
                v_seq := v_seq + 1;
                INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind, amount_nano, at,
                                                 detail)
                VALUES (p_org, l.lease_id, v_seq, 'return', v_ret, p_now,
                        jsonb_build_object('reason', 'released_hold'));
            END IF;
            v_close := el.state = 'DRAINING' AND v_amount = 0;
            UPDATE escrow_leases
            SET reserved_nano = reserved_nano - (l.lc + l.lf + l.lu),
                consumed_nano = consumed_nano + l.lc,
                free_nano = free_nano + CASE WHEN el.state = 'ACTIVE' THEN l.lf ELSE 0 END,
                amount_nano = v_amount, expired_nano = expired_nano + l.lu,
                returned_nano = returned_nano + v_ret, event_seq = v_seq,
                state = CASE WHEN v_close THEN 'CLOSED' ELSE state END,
                closed_at = CASE WHEN v_close THEN p_now ELSE closed_at END
            WHERE org_id = p_org AND lease_id = l.lease_id;
            v_held := v_held - l.lu - v_ret;
            v_escrow := v_escrow + l.lu + v_ret;
            v_unc := v_unc + l.lu;
        END LOOP;
        UPDATE budget_counters
        SET held_nano = held_nano + v_held, spent_nano = spent_nano + k.d_spent,
            uncertain_nano = uncertain_nano + v_unc,
            provisional_nano = provisional_nano + k.d_prov, escrow_nano = escrow_nano - v_escrow
        WHERE org_id = p_org AND node_id = k.node_id AND scope_key = k.scope_key
          AND window_id = k.window_id;
    END LOOP;

    -- Negative reversal deltas cannot be proposed INSERT rows (CHECK precedes conflict).
    FOR k IN
        SELECT x.bucket, x.node_id, x.scope_key, x.provider, x.model,
               sum(x.certain)::bigint AS certain, sum(x.provisional)::bigint AS provisional
        FROM unnest(p_rollups) x
        GROUP BY x.bucket, x.node_id, x.scope_key, x.provider, x.model
        ORDER BY x.bucket, x.node_id, x.scope_key, x.provider, x.model
    LOOP
        INSERT INTO spend_hourly (org_id, bucket, node_id, scope_key, provider, model,
                                  certain_nano, provisional_nano)
        VALUES (p_org, k.bucket, k.node_id, k.scope_key, k.provider, k.model, 0, 0)
        ON CONFLICT DO NOTHING;
        UPDATE spend_hourly SET certain_nano = certain_nano + k.certain,
            provisional_nano = provisional_nano + k.provisional
        WHERE org_id = p_org AND bucket = k.bucket AND node_id = k.node_id
          AND scope_key = k.scope_key AND provider = k.provider AND model = k.model;
    END LOOP;
END $$;
"""

WORKERS = r"""
-- Restricted to the owner. Persist the evidence alongside the financial transition.
CREATE FUNCTION ug_resolve_reservation(p_org uuid, p_rid uuid, p_resolution text,
                                        p_justification text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    result ug_apply_out;
    ts timestamptz := ug_now();
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_resolution IS NULL OR p_resolution NOT IN ('aggregate_zero_case','operator_writeoff')
       OR coalesce(btrim(p_justification), '') = '' THEN
        RAISE EXCEPTION 'resolution requires evidence' USING ERRCODE = 'UGARG';
    END IF;
    PERFORM 1 FROM reservations WHERE org_id = p_org AND reservation_id = p_rid
        AND state IN ('UNCERTAIN','PARTIAL','PROVISIONAL') FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'reservation is not unresolved' USING ERRCODE = 'UGSTA';
    END IF;
    result := ug_reservation_apply(p_org, p_rid, ts, 'resolve', NULL, false, p_resolution,
        jsonb_build_object('resolution', p_resolution, 'justification', p_justification,
                           'actor', session_user));
    PERFORM ug_apply_parts(p_org, result.parts, result.rollups, ts);
END $$;
CREATE FUNCTION ug_compact(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE plpgsql SET lock_timeout = '1s' AS $$
DECLARE
    l escrow_leases;
    ts timestamptz := ug_now();
    n integer := 0;
    closing boolean;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'batch limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    FOR l IN SELECT * FROM escrow_leases WHERE org_id = p_org AND consumed_nano > 0
        ORDER BY node_id, scope_key, window_id, lease_id LIMIT p_limit FOR UPDATE SKIP LOCKED
    LOOP
        closing := l.state = 'DRAINING' AND l.amount_nano = l.consumed_nano;
        UPDATE escrow_leases SET consumed_nano = 0, amount_nano = amount_nano - l.consumed_nano,
            compacted_nano = compacted_nano + l.consumed_nano, last_compacted_at = ts,
            state = CASE WHEN closing THEN 'CLOSED' ELSE state END,
            closed_at = CASE WHEN closing THEN ts ELSE closed_at END, event_seq = event_seq + 1
        WHERE org_id = p_org AND lease_id = l.lease_id;
        INSERT INTO escrow_lease_events (org_id, lease_id, seq, kind, amount_nano, at, detail)
        VALUES (p_org, l.lease_id, l.event_seq + 1, 'compact', l.consumed_nano, ts, '{}');
        UPDATE budget_counters SET held_nano = held_nano - l.consumed_nano,
            escrow_nano = escrow_nano - l.consumed_nano, spent_nano = spent_nano + l.consumed_nano
        WHERE org_id = p_org AND node_id = l.node_id AND scope_key = l.scope_key
          AND window_id = l.window_id;
        n := n + 1;
    END LOOP;
    RETURN n;
END $$;
GRANT EXECUTE ON FUNCTION ug_compact(uuid, integer) TO usagegate_app;
CREATE OR REPLACE FUNCTION ug_escrow_audit(p_org uuid)
RETURNS TABLE (check_name text, subject text, expected numeric, actual numeric)
LANGUAGE plpgsql STABLE AS $$
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    RETURN QUERY
    WITH parts AS (
        SELECT e.node_id, e.scope_key, e.window_id, e.lease_id, r.state, r.hold_nano,
               r.uncertain_nano, r.charged_nano, r.provisional_nano,
               coalesce(e.lease_nano, 0) AS lease_nano
        FROM reservations r,
             jsonb_to_recordset(r.chain)
                 AS e (node_id uuid, scope_key text, window_id text, lease_id uuid,
                       lease_nano bigint)
        WHERE r.org_id = p_org
    ), by_key AS (
        SELECT p.node_id, p.scope_key, p.window_id,
               sum(CASE WHEN p.state = 'HELD' THEN p.hold_nano - p.lease_nano ELSE 0 END) direct,
               sum(p.uncertain_nano) uncertain, sum(p.provisional_nano) provisional,
               sum(p.charged_nano + p.provisional_nano) spent
        FROM parts p GROUP BY 1, 2, 3
    ), leases AS (
        SELECT el.node_id, el.scope_key, el.window_id, sum(el.amount_nano) amount,
               sum(el.consumed_nano) consumed
        FROM escrow_leases el WHERE el.org_id = p_org AND el.state <> 'CLOSED'
        GROUP BY 1, 2, 3
    ), expected AS (
        SELECT bc.node_id, bc.scope_key, bc.window_id, bc.held_nano, bc.uncertain_nano,
               bc.spent_nano, bc.escrow_nano, bc.provisional_nano,
               coalesce(k.spent, 0) - coalesce(l.consumed, 0) AS want_spent,
               coalesce(k.provisional, 0) AS want_provisional,
               coalesce(k.direct, 0) + coalesce(l.amount, 0) AS want_held,
               coalesce(k.uncertain, 0) AS want_uncertain, coalesce(l.amount, 0) AS want_escrow
        FROM budget_counters bc
        LEFT JOIN by_key k USING (node_id, scope_key, window_id)
        LEFT JOIN leases l USING (node_id, scope_key, window_id)
        WHERE bc.org_id = p_org
    ), reserved AS (
        SELECT p.lease_id, sum(p.lease_nano) AS amount FROM parts p
        WHERE p.state = 'HELD' AND p.lease_id IS NOT NULL GROUP BY 1
    )
    SELECT 'counter_held', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_held, x.held_nano::numeric
    FROM expected x WHERE x.want_held <> x.held_nano
    UNION ALL
    SELECT 'counter_uncertain', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_uncertain, x.uncertain_nano::numeric
    FROM expected x WHERE x.want_uncertain <> x.uncertain_nano
    UNION ALL
    SELECT 'counter_escrow', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_escrow, x.escrow_nano::numeric
    FROM expected x WHERE x.want_escrow <> x.escrow_nano
    UNION ALL
    SELECT 'counter_spent', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_spent, x.spent_nano::numeric
    FROM expected x WHERE x.spent_nano <> x.want_spent
    UNION ALL
    SELECT 'counter_provisional', x.node_id || '/' || x.scope_key || '/' || x.window_id,
           x.want_provisional, x.provisional_nano::numeric
    FROM expected x WHERE x.provisional_nano <> x.want_provisional
    UNION ALL
    SELECT 'lease_reserved', el.lease_id::text, coalesce(rs.amount, 0), el.reserved_nano::numeric
    FROM escrow_leases el LEFT JOIN reserved rs USING (lease_id)
    WHERE el.org_id = p_org AND coalesce(rs.amount, 0) <> el.reserved_nano
    UNION ALL
    SELECT 'lease_events', el.lease_id::text, el.granted_nano::numeric,
           coalesce((SELECT sum(ev.amount_nano) FROM escrow_lease_events ev
                     WHERE ev.org_id = p_org AND ev.lease_id = el.lease_id
                       AND ev.kind IN ('grant', 'refill')), 0)
    FROM escrow_leases el
    WHERE el.org_id = p_org AND el.granted_nano <> coalesce(
        (SELECT sum(ev.amount_nano) FROM escrow_lease_events ev
         WHERE ev.org_id = p_org AND ev.lease_id = el.lease_id
           AND ev.kind IN ('grant', 'refill')), 0);
END $$;

CREATE FUNCTION ug_process_batch(p_org uuid, p_limit integer, p_mode text)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER
SET search_path = usagegate, pg_temp
SET lock_timeout = '1s'
AS $$
DECLARE
    ts timestamptz := ug_now();
    ids uuid[];
    rid uuid;
    e event_inbox;
    reason text;
    cause_id uuid;
    result ug_apply_out;
    parts ug_part[] := '{}';
    rolls ug_rollup_part[] := '{}';
    n integer := 0;
BEGIN
    PERFORM set_config('usagegate.org_id', p_org::text, true);
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'batch limit out of range' USING ERRCODE = 'UGARG';
    END IF;
    IF p_mode = 'settle' THEN
        SELECT array_agg(q.event_id) INTO ids FROM (
            SELECT i.event_id FROM event_inbox i
            JOIN reservations r USING (org_id, reservation_id)
            WHERE i.org_id = p_org AND i.posted_at IS NULL
              AND (i.retry_after IS NULL OR i.retry_after <= ts)
            ORDER BY i.received_at, i.event_id LIMIT p_limit FOR UPDATE OF i SKIP LOCKED
        ) q;
    ELSIF p_mode NOT IN ('deadline', 'provisional') OR p_mode IS NULL THEN
        RAISE EXCEPTION 'invalid batch mode' USING ERRCODE = 'UGARG';
    END IF;

    FOR rid IN
        SELECT r.reservation_id FROM reservations r
        WHERE r.org_id = p_org AND CASE p_mode
            WHEN 'settle' THEN r.reservation_id IN (
                SELECT i.reservation_id FROM event_inbox i
                WHERE i.org_id = p_org AND i.event_id = ANY(ids))
            WHEN 'deadline' THEN r.state = 'HELD' AND r.deadline <= ts
            ELSE r.state IN ('UNCERTAIN','PARTIAL') AND r.uncertain_at <= ts -
                (SELECT make_interval(secs => uncertain_settle_after_seconds)
                 FROM orgs WHERE org_id = p_org)
        END
        ORDER BY CASE p_mode WHEN 'deadline' THEN r.deadline
                            WHEN 'provisional' THEN r.uncertain_at END, r.reservation_id
        LIMIT p_limit FOR UPDATE SKIP LOCKED
    LOOP
        cause_id := NULL;
        IF p_mode = 'settle' THEN
            FOR e IN SELECT i.* FROM event_inbox i WHERE i.org_id = p_org
                AND i.reservation_id = rid AND i.event_id = ANY(ids)
                ORDER BY i.sequence, i.event_id
            LOOP
                reason := ug_apply_event(p_org, e, ts);
                UPDATE event_inbox SET posted_at = ts, quarantined_reason = reason
                WHERE org_id = p_org AND event_id = e.event_id;
                cause_id := e.event_id;
                n := n + 1;
            END LOOP;
        ELSE
            n := n + 1;
        END IF;
        result := ug_reservation_apply(p_org, rid, ts, p_mode, cause_id,
            p_mode = 'deadline', CASE WHEN p_mode = 'provisional' THEN p_mode END);
        parts := parts || result.parts;
        rolls := rolls || result.rollups;
    END LOOP;
    PERFORM ug_apply_parts(p_org, parts, rolls, ts);
    RETURN n;
END $$;

CREATE OR REPLACE FUNCTION ug_sweep(p_org uuid, p_limit integer) RETURNS integer
LANGUAGE sql AS $$ SELECT ug_process_batch(p_org, p_limit, 'deadline') $$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA usagegate FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ug_process_batch(uuid, integer, text) TO usagegate_app;
GRANT SELECT, INSERT ON event_inbox TO usagegate_app;
GRANT SELECT ON ledger_accounts, journal, postings, spend_hourly, alert_outbox TO usagegate_app;
GRANT SELECT, INSERT, UPDATE ON spool_instances TO usagegate_app;
"""


def upgrade() -> None:
    for sql in (TABLES, HELPERS, FACTS, APPLY, WORKERS):
        op.get_bind().exec_driver_sql(sql, execution_options={"no_parameters": True})


DOWNGRADE = r"""
-- Fail closed across all tenants. These changes are transactional and hold exclusive
-- locks until rollback or the tables are dropped.
DO $$
DECLARE t text; occupied boolean;
BEGIN
    FOREACH t IN ARRAY ARRAY['event_inbox','spool_instances','ledger_accounts','journal',
        'postings','spend_hourly','alert_outbox','non_billable_registry']
    LOOP
        EXECUTE format('ALTER TABLE %I NO FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('SELECT EXISTS (SELECT FROM %I)', t) INTO occupied;
        IF occupied THEN
            RAISE EXCEPTION 'cannot downgrade: % contains M5 data', t;
        END IF;
    END LOOP;
END $$;
ALTER TABLE orgs NO FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
    IF EXISTS (SELECT FROM orgs WHERE uncertain_settle_after_seconds <> 259200) THEN
        RAISE EXCEPTION 'cannot downgrade: custom settlement policy';
    END IF;
END $$;
ALTER TABLE orgs FORCE ROW LEVEL SECURITY;
DROP POLICY owner_cross_org_read ON orgs;
ALTER TABLE orgs DROP COLUMN uncertain_settle_after_seconds;
DROP FUNCTION ug_resolve_reservation, ug_process_batch, ug_compact,
    ug_apply_parts, ug_reservation_apply,
    ug_apply_event, ug_post_transfer, ug_post_journal, ug_account, ug_alert,
    ug_overlap, ug_add_flag;
DROP TYPE ug_apply_out, ug_rollup_part, ug_part;
DROP TABLE postings, journal, ledger_accounts, spend_hourly, alert_outbox, event_inbox,
    spool_instances, non_billable_registry;
DROP FUNCTION ug_check_journal_balanced, ug_check_journal_has_legs;
ALTER TABLE budget_counters DROP COLUMN provisional_nano;
ALTER TABLE escrow_lease_events DROP CONSTRAINT escrow_lease_events_kind_check,
    ADD CHECK (kind IN ('grant','refill','return','expire'));
ALTER TABLE escrow_leases DROP COLUMN compacted_nano, DROP COLUMN last_compacted_at,
    ADD CONSTRAINT escrow_lease_conservation
        CHECK (granted_nano = amount_nano + returned_nano + expired_nano);
ALTER TABLE attempts DROP COLUMN charged_nano, DROP COLUMN posted_nano, DROP COLUMN provider,
    DROP COLUMN pricing, DROP COLUMN unpriced_code, DROP COLUMN outcome_event_id;
ALTER TABLE reservation_transitions DROP CONSTRAINT reservation_transitions_cause_kind_check,
    ADD CHECK (cause_kind IN ('admit','topup','extend','deadline'));
ALTER TABLE reservations DROP CONSTRAINT reservations_bound_nano_check,
    ADD CHECK (bound_nano BETWEEN 1 AND 1000000000000000000),
    DROP COLUMN charged_nano, DROP COLUMN uncertain_nano, DROP COLUMN provisional_nano,
    DROP COLUMN written_off_nano, DROP COLUMN overdraft_nano, DROP COLUMN declared_attempts,
    DROP COLUMN abandoned, DROP COLUMN release_proof, DROP COLUMN resolution,
    DROP COLUMN uncertain_at, DROP COLUMN provisional_journal_id, DROP COLUMN writeoff_journal_id;
"""


def downgrade() -> None:
    for filename, functions in (
        ("m3_0001_admission_core.py", ("ug_reservation_state_guard",)),
        ("m4_0002_escrow_leases.py", ("ug_escrow_lease_guard", "ug_sweep", "ug_escrow_audit")),
    ):
        source = Path(__file__).with_name(filename).read_text()
        for name in functions:
            match = re.search(rf"^CREATE FUNCTION {name}\(.*?^END \$\$;", source, re.M | re.S)
            if not match:
                raise RuntimeError(f"missing function {name} in {filename}")
            op.execute(match.group().replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    op.execute(DOWNGRADE)
