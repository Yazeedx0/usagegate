import pytest
from hypothesis import given
from hypothesis import strategies as st

from usagegate_devtools.sql_rules import append_only_mutation_findings, session_setting_findings

TABLES = frozenset({"journal", "postings", "reservation_transitions", "audit_log"})


class TestSessionSettings:
    @pytest.mark.parametrize(
        "sql",
        [
            "SET usagegate.org_id = 'x'",
            "set usagegate.org_id to 'x'",
            "SET SESSION usagegate.org_id = 'x'",
            "SET ROLE usagegate_app",
            "BEGIN; SET search_path TO public; COMMIT",
            "-- leading comment\nSET statement_timeout = 0",
            "/* block */ SET work_mem = '64MB'",
            "RESET usagegate.org_id",
            "RESET ALL",
            "SELECT set_config('usagegate.org_id', %s, false)",
            "SELECT set_config('usagegate.org_id', %s, FALSE)",
            "SELECT set_config('usagegate.org_id', %s, %s)",
            "SELECT set_config('usagegate.org_id', :org, :is_local)",
            "SELECT set_config('usagegate.org_id', %s)",
            "SELECT set_config('usagegate.org_id', %s, true",
        ],
    )
    def test_reports_session_scoped_settings(self, sql: str) -> None:
        assert session_setting_findings(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "SET LOCAL usagegate.org_id = 'x'",
            "set local statement_timeout = '200ms'",
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
            "SET CONSTRAINTS ALL DEFERRED",
            "SELECT set_config('usagegate.org_id', %s, true)",
            "SELECT set_config('usagegate.org_id', %s, TRUE)",
            "SELECT set_config('usagegate.org_id', 'a,b(c)', true)",
            "SELECT set_config('usagegate.org_id', 'it''s, fine', true)",
            "SELECT set_config('usagegate.org_id', lower(concat(%s, ',')), true)",
            "UPDATE budget_counters SET held_nano = held_nano + %s",
            "INSERT INTO t (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET a = 2",
            "SELECT 1",
        ],
    )
    def test_accepts_transaction_local_settings(self, sql: str) -> None:
        assert session_setting_findings(sql) == []

    @given(
        spacing=st.text(alphabet=" \t\n", min_size=0, max_size=3),
        keyword=st.sampled_from(["true", "TRUE", "True", "'true'"]),
    )
    def test_is_local_true_is_accepted_regardless_of_spacing_and_case(
        self, spacing: str, keyword: str
    ) -> None:
        sql = f"SELECT set_config({spacing}'k',{spacing}%s,{spacing}{keyword}{spacing})"
        assert session_setting_findings(sql) == []

    @given(
        spacing=st.text(alphabet=" \t\n", min_size=0, max_size=3),
        keyword=st.sampled_from(["false", "FALSE", "0", "'f'", "%s", "$3", "NULL"]),
    )
    def test_anything_but_literal_true_is_reported(self, spacing: str, keyword: str) -> None:
        sql = f"SELECT set_config({spacing}'k',{spacing}%s,{spacing}{keyword}{spacing})"
        assert session_setting_findings(sql)


class TestAppendOnlyMutation:
    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE postings SET amount_nano = 0",
            "update ONLY journal set reason = 'x'",
            'UPDATE public."postings" SET amount_nano = 0',
            "DELETE FROM reservation_transitions WHERE org_id = %s",
            "delete from only audit_log",
            "WITH x AS (SELECT 1) DELETE FROM journal",
            "TRUNCATE postings",
            "TRUNCATE TABLE budget_counters, journal RESTART IDENTITY",
            "MERGE INTO postings USING src ON true WHEN MATCHED THEN DELETE",
            "INSERT INTO journal (a) VALUES (1) ON CONFLICT (a) DO UPDATE SET a = 2",
            "ALTER TABLE postings DISABLE TRIGGER postings_append_only",
            "ALTER TABLE IF EXISTS public.journal DISABLE TRIGGER ALL",
            "DROP TRIGGER IF EXISTS append_only ON postings",
        ],
    )
    def test_reports_mutation(self, sql: str) -> None:
        assert append_only_mutation_findings(sql, TABLES)

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO postings (org_id, amount_nano) VALUES (%s, %s)",
            "INSERT INTO journal (a) VALUES (1) ON CONFLICT DO NOTHING",
            "SELECT * FROM postings FOR UPDATE SKIP LOCKED",
            "UPDATE postings_archive SET x = 1",
            "UPDATE budget_counters SET held_nano = 0",
            "DELETE FROM event_inbox WHERE posted_at < now()",
            "TRUNCATE budget_counters",
            "ALTER TABLE postings ENABLE TRIGGER ALL",
            "CREATE TRIGGER append_only BEFORE UPDATE ON postings EXECUTE FUNCTION f()",
            "-- UPDATE postings SET x = 1\nSELECT 1",
        ],
    )
    def test_accepts_non_mutating_statements(self, sql: str) -> None:
        assert append_only_mutation_findings(sql, TABLES) == []

    def test_reports_each_mutation_in_a_multi_statement_string(self) -> None:
        sql = "UPDATE postings SET a = 1; DELETE FROM journal; SELECT 1"
        assert len(append_only_mutation_findings(sql, TABLES)) == 2
