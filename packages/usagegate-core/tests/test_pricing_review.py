from datetime import timedelta
from fractions import Fraction

from catalog_fixtures import T0, T1, T2, catalog, multiplier, rule

from usagegate_core.pricing import ChangeKind, VerificationStatus, cross_check, diff_catalogs

AS_OF = T1

CURRENT = catalog(
    [
        rule("in", "input.uncached", "3"),
        rule("out", "output.text", "15"),
    ],
    [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
)


class TestChangeReview:
    def test_scheduled_price_change_is_auto_applicable(self) -> None:
        proposed = catalog(
            [
                rule("in", "input.uncached", "3", end=T2),  # old period now ends in the future
                rule("in-2", "input.uncached", "2", start=T2),  # successor starts in the future
                rule("out", "output.text", "15"),
            ],
            [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
            version="2",
        )
        changes = diff_catalogs(CURRENT, proposed, as_of=AS_OF)
        assert [(c.kind, c.requires_approval, c.reason) for c in changes] == [
            (ChangeKind.CHANGED, False, "period end or provenance change only"),  # from 2026
            (ChangeKind.ADDED, False, "new price period"),  # from 2027
        ]

    def test_editing_an_existing_price_requires_approval(self) -> None:
        changes = diff_catalogs(
            CURRENT,
            catalog(
                [rule("in", "input.uncached", "2.9"), rule("out", "output.text", "15")],
                [multiplier("batch", "batch", "0.5", when={"batch": "true"})],
                version="2",
            ),
            as_of=AS_OF,
        )
        (change,) = changes
        assert change.kind is ChangeKind.CHANGED
        assert change.requires_approval
        assert "changes the price" in change.reason

    def test_removal_and_backdated_addition_require_approval(self) -> None:
        changes = diff_catalogs(
            CURRENT,
            catalog(
                [
                    rule("in", "input.uncached", "3"),
                    rule("out", "output.text", "15", end=T0 + timedelta(days=30)),
                    rule("out-2", "output.text", "12", start=T0 + timedelta(days=30)),
                ],
                [],
                version="2",
            ),
            as_of=AS_OF,
        )
        by_reason = {c.reason: c.requires_approval for c in changes}
        assert by_reason == {
            "retroactively ends a price period": True,
            "backdated price period": True,
            "removes a price period": True,
        }

    def test_multiplier_factor_change_requires_approval(self) -> None:
        changes = diff_catalogs(
            CURRENT,
            catalog(
                [rule("in", "input.uncached", "3"), rule("out", "output.text", "15")],
                [multiplier("batch", "batch", "0.6", when={"batch": "true"})],
                version="2",
            ),
            as_of=AS_OF,
        )
        (change,) = changes
        assert change.requires_approval
        assert "multiplier batch" in change.subject

    def test_identical_catalogs_have_no_changes(self) -> None:
        assert diff_catalogs(CURRENT, CURRENT, as_of=AS_OF) == ()


class TestCrossCheck:
    def test_equal_prices_in_different_unit_blocks_agree(self) -> None:
        per_thousand = catalog(
            [
                rule("in", "input.uncached", "0.003", unit_block=1_000),
                rule("out", "output.text", "15"),
            ],
            catalog_id="reference",
        )
        assert cross_check(CURRENT, [per_thousand], at=AS_OF) == ()

    def test_mismatch_and_missing_are_both_reported(self) -> None:
        reference = catalog([rule("in", "input.uncached", "2.5")], catalog_id="reference")
        found = {d.dimension: d for d in cross_check(CURRENT, [reference], at=AS_OF)}
        assert set(found) == {"input.uncached", "output.text"}
        assert found["input.uncached"].primary.base == Fraction(3_000)  # nano per token
        assert found["input.uncached"].reference is not None
        assert found["input.uncached"].reference.base == Fraction(2_500)
        assert found["output.text"].reference is None

    def test_agreement_never_changes_verification_status(self) -> None:
        reference = catalog(
            [rule("in", "input.uncached", "3"), rule("out", "output.text", "15")],
            catalog_id="reference",
        )
        assert cross_check(CURRENT, [reference], at=AS_OF) == ()
        assert {r.provenance.verification for r in CURRENT.rules} == {
            VerificationStatus.UPSTREAM_UNVERIFIED
        }
