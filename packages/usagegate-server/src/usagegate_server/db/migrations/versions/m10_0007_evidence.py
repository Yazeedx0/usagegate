from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.execute("""
    ALTER TABLE journal DROP CONSTRAINT journal_evidence_class_check,
      ADD CHECK(evidence_class IN ('E1','provisional_policy','operator','E3'));
    ALTER TABLE journal DROP CONSTRAINT journal_source_kind_check,
      ADD CHECK(source_kind IN ('event','policy','operator','correction','billing'));
    ALTER TABLE ledger_accounts DROP CONSTRAINT ledger_accounts_kind_check,
      ADD CHECK(kind IN ('budget_spend','provider_payable','provisional_charge','writeoff',
                         'uncertain_clearing','unattributed'));
    CREATE FUNCTION ug_adjust(scope text,source text,at_time timestamptz,amount bigint,
      prior uuid) RETURNS uuid LANGUAGE sql SECURITY DEFINER
      SET search_path=usagegate,pg_temp AS $$
      SELECT ug_post_transfer(org,case when prior is null then 'billing' else 'correction' end,
        source,'Aggregate invoice reconciliation','E3',null,at_time,prior,
        ug_account(org,'unattributed',scope),ug_account(org,'provider_payable',scope),
        amount,ug_now()) FROM (select current_setting('usagegate.org_id')::uuid org) s
      WHERE amount<>0
    $$;
    CREATE FUNCTION ug_evidence_resolution(rid uuid,kind text,reason text) RETURNS void
      LANGUAGE sql SECURITY DEFINER SET search_path=usagegate,pg_temp AS $$
      SELECT ug_resolve_reservation(current_setting('usagegate.org_id')::uuid,rid,kind,reason)
    $$;
    REVOKE ALL ON FUNCTION ug_evidence_resolution FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ug_evidence_resolution TO usagegate_app;
    REVOKE ALL ON FUNCTION ug_adjust FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ug_adjust TO usagegate_app;
    """)


def downgrade() -> None:
    op.execute("""
    DROP FUNCTION ug_adjust;
    DROP FUNCTION ug_evidence_resolution;
    ALTER TABLE journal DROP CONSTRAINT journal_evidence_class_check,
      ADD CHECK(evidence_class IN ('E1','provisional_policy','operator'));
    ALTER TABLE journal DROP CONSTRAINT journal_source_kind_check,
      ADD CHECK(source_kind IN ('event','policy','operator','correction'));
    ALTER TABLE ledger_accounts DROP CONSTRAINT ledger_accounts_kind_check,
      ADD CHECK(kind IN ('budget_spend','provider_payable','provisional_charge','writeoff',
                         'uncertain_clearing'));
    """)
