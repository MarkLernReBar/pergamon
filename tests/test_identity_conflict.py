"""A failed checksum cannot make two incompatible domestic numbers disappear."""

import pytest

from pergamon.resolution import EntityInput, compare


@pytest.mark.parametrize(
    ("country", "authority", "first", "second"),
    [
        ("FR", "siren", "632012101", "632012102"),
        ("France", "siren", "SIREN 632 012 101", "632012100"),
        ("BR", "cnpj", "00.000.000/0001-92", "00000000000193"),
    ],
)
def test_incompatible_domestic_registrations_block_an_address_join(
    country, authority, first, second
):
    def entity(value):
        return EntityInput(
            name="Alpine Systems SAS",
            address="21 rue du Lac, 69002 Lyon",
            jurisdiction=country,
            identifiers={authority: value},
        )

    for a, b in ((first, second), (second, first)):
        decision = compare(entity(a), entity(b))
        assert decision.status == "unresolved"
        assert authority in decision.reason and "checksum" in decision.reason


def test_two_equal_but_incorrect_checksums_never_supply_identity_proof():
    company = EntityInput(
        name="Alpine Systems SAS", jurisdiction="FR", identifiers={"siren": "632012101"}
    )
    assert compare(company, company).status == "unresolved"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("River Foods Cooperative", "River Foods Co-op"),
        ("Bell Brothers LLC", "Bell Bros. LLC"),
        ("Martin et Fils SARL", "Martin & Fils SARL"),
    ],
)
def test_equivalent_spelling_still_needs_a_shared_address(left, right):
    a = EntityInput(name=left, address="201 Lake Street, Elgin, IL 60120")
    b = EntityInput(name=right, address=a.address)
    assert compare(a, b).status == "match"
    assert compare(a, b.model_copy(update={"address": None})).status == "unresolved"
    assert compare(a, b.model_copy(update={"name": right + " Holdings LLC"})).status != "match"
