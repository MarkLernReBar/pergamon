from __future__ import annotations

import pytest
from pydantic import ValidationError

from pergamon.resolution import EntityInput, Resolution, compare

ADDRESS = "123 Main Street, Springfield, IL 62704"


def compare_pair(left: dict[str, object], right: dict[str, object]) -> Resolution:
    return compare(
        EntityInput.model_validate(left),
        EntityInput.model_validate(right),
    )


def test_entity_input_contract_and_independent_defaults():
    first = EntityInput(name="Alpha LLC")
    second = EntityInput(name="Beta LLC")
    assert first.address is None
    assert first.jurisdiction is None
    assert first.identifiers == {}
    first.identifiers["ein"] = "12-3456789"
    assert second.identifiers == {}


def test_entity_input_rejects_extra_fields():
    with pytest.raises(ValidationError):
        EntityInput(name="Alpha LLC", website="https://example.invalid")


def test_compare_returns_typed_non_empty_result():
    result = compare_pair(
        {"name": "Acme LLC", "address": ADDRESS},
        {"name": "Acme LLC", "address": ADDRESS},
    )
    assert isinstance(result, Resolution)
    assert result.status in {"match", "different", "unresolved"}
    assert result.reason


@pytest.mark.parametrize(
    ("left_name", "right_name"),
    [
        ("Acme Widgets, L.L.C.", "ACME WIDGETS LLC"),
        ("Acme Widgets Incorporated", "Acme Widgets Inc."),
        ("Acme Widgets Corporation", "Acme Widgets Corp"),
        ("Acme Widgets Company", "Acme Widgets Co."),
        ("Acme Widgets Limited", "Acme Widgets Ltd."),
        ("Acme Widgets LP", "Acme Widgets L.P."),
        ("Acme Widgets LLP", "Acme Widgets L.L.P."),
        ("Acme Widgets PLLC", "Acme Widgets P.L.L.C."),
        ("Acme Widgets LC", "Acme Widgets L.C."),
        ("Acme Widgets PC", "Acme Widgets P.C."),
        ("Acme Widgets S.A.", "Acme Widgets SA"),
        ("Acme Widgets S.A.S.", "Acme Widgets SAS"),
        ("Acme Widgets S.A.R.L.", "Acme Widgets SARL"),
        ("Acme Widgets S.A. de C.V.", "Acme Widgets SA de CV"),
        ("Acme Widgets Pty. Ltd.", "Acme Widgets Pty Ltd"),
        ("Acme Widgets Sdn. Bhd.", "Acme Widgets Sdn Bhd"),
        ("Acme Widgets GmbH & Co. KG", "Acme Widgets GmbH and Co KG"),
        ("Smith & Jones LLC", "Smith and Jones LLC"),
        ("O'Reilly & Sons, Inc.", "OReilly and Sons Inc"),
        ("Societe Generale S.A.", "Société Générale SA"),
        ("The Acme Widgets Company", "Acme Widgets Co"),
        ("J.P. Morgan Chase & Co.", "JP Morgan Chase and Company"),
        ("A.B.C. Company", "ABC Co"),
        ("J P Morgan Inc", "JP Morgan Inc"),
        ("U.S. Bank", "US Bank"),
        ("U.S. Bank Inc", "US Bank Inc"),
        ("Acme Widgets LLC d/b/a Widget World", "Acme Widgets LLC"),
        ("Acme Widgets LLC doing business as Widget World", "Acme Widgets L.L.C."),
        ("Acme Widgets LLC aka Widget World", "Acme Widgets LLC"),
        ("Acme Widgets LLC fka Widget World", "Acme Widgets L.L.C."),
        ("Acme Ltda.", "Acme Limitada"),
        ("Acme Pty Ltd", "Acme Proprietary Limited"),
    ],
)
def test_legal_name_spelling_variants_match(left_name: str, right_name: str):
    result = compare_pair(
        {"name": left_name, "address": ADDRESS},
        {"name": right_name, "address": ADDRESS},
    )
    assert result.status == "match", result.reason


@pytest.mark.parametrize(
    ("left_address", "right_address"),
    [
        (
            "123 North Main Street, Springfield, Illinois 62704",
            "123 N. Main St., Springfield, IL 62704-9999",
        ),
        (
            "123 Main St #400, Springfield, IL 62704",
            "123 Main Street Suite 400, Springfield, IL 62704",
        ),
        (
            "123 Mt Vernon St, Springfield, IL 62704",
            "123 Mount Vernon Street, Springfield, IL 62704",
        ),
        (
            "123 Ft Lauderdale Blvd, Springfield, IL 62704",
            "123 Fort Lauderdale Boulevard, Springfield, IL 62704",
        ),
        (
            "123 W St Charles Ave, Springfield, IL 62704",
            "123 West Saint Charles Avenue, Springfield, IL 62704",
        ),
        (
            "One Apple Park Way, Cupertino, CA 95014",
            "1 Apple Park Way, Cupertino, California 95014",
        ),
        (
            "123 Main St, Springfield, IL 62704, USA",
            "123 Main St, Springfield, IL 62704",
        ),
        (
            "123 Main St NE 68105",
            "123 Main Street Northeast, Omaha, NE 68105",
        ),
        (
            "123 Main St, St. Louis, MO 63101",
            "123 Main Street, Saint Louis, Missouri 63101",
        ),
        (
            "123 Main St, Springfield",
            "123 Main Street, Springfield, IL",
        ),
        (
            "123 County Road 5 Springfield IL 62704",
            "123 County Road 5, Springfield, IL 62704",
        ),
        (
            "123 Highway 101 Springfield IL 62704",
            "123 Highway 101, Springfield, IL 62704",
        ),
        (
            "123 Main St, Springfield, IL",
            "123 Main St, Springfield, IL 62704",
        ),
        (
            "123 Main St, Toronto, ON M5V 2T6",
            "123 Main Street, Toronto, Ontario M5V2T6",
        ),
        (
            "Av. Paulista, 1578, Sao Paulo, SP 01310-200",
            "1578 Avenida Paulista, Sao Paulo, SP 01310-200",
        ),
        (
            "Rue Martre, 41, Clichy, 92110",
            "41 Rue Martre, Clichy 92110",
        ),
        (
            "Rue Martre 41, Clichy 92110",
            "41 Rue Martre, Clichy 92110",
        ),
        (
            "41 Rue Martre, 92110 Clichy",
            "41 Rue Martre, Clichy 92110",
        ),
        (
            "Avenida Paulista 1578, Sao Paulo, SP 01310-200",
            "1578 Avenida Paulista, Sao Paulo, SP 01310-200",
        ),
        (
            "SBS Quadra 1 Bloco A, Brasilia, DF 70073-901",
            "SBS Quadra 1 Bloco A, Brasília, DF 70073-901",
        ),
    ],
)
def test_address_spelling_variants_match(left_address: str, right_address: str):
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": left_address},
        {"name": "Acme Widgets LLC", "address": right_address},
    )
    assert result.status == "match", result.reason


@pytest.mark.parametrize(
    ("left_address", "right_address"),
    [
        ("123 Main St, Springfield, IL 62704", "456 Main St, Springfield, IL 62704"),
        ("123 Main St, Springfield, IL 62704", "123 Main St, Chicago, IL 62704"),
        ("123 Main St, Springfield, IL 62704", "123 Main St, Springfield, IN 62704"),
        ("123 Main St, Springfield, IL 62704", "123 Main St, Springfield, IL 62705"),
        (
            "123 Main St, Springfield, IL 62704, Canada",
            "123 Main St, Springfield, IL 62704",
        ),
        (
            "123 Main St, Springfield, IL 62704-1234",
            "123 Main St, Springfield, IL 62704-5678",
        ),
        (
            "123 Main St Ste 400, Springfield, IL 62704",
            "123 Main St Ste 500, Springfield, IL 62704",
        ),
        ("PO Box 123, Springfield, IL 62704", "PO Box 123, Springfield, IL 62704"),
        ("123 Main St", "123 Main St"),
    ],
)
def test_address_conflicts_are_not_matched(left_address: str, right_address: str):
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": left_address},
        {"name": "Acme Widgets LLC", "address": right_address},
    )
    assert result.status == "unresolved", result.reason


@pytest.mark.parametrize(
    ("authority", "left_value", "right_value"),
    [
        ("ein", "12-3456789", "12 345 6789"),
        ("lei", "5493001KJTIIGC8Y1R12", "5493001-kjtiigc8-y1r12"),
        ("uei", "ABCDEF123456", "abcdef-123456"),
        ("cert", "03510", "3510"),
        ("chicago_account", "00123456", "123456"),
    ],
)
def test_identifier_normalization_is_per_authority(
    authority: str, left_value: str, right_value: str
):
    result = compare_pair(
        {
            "name": "Acme LLC",
            "address": "1 A St, Springfield, IL 62704",
            "identifiers": {authority: left_value},
        },
        {
            "name": "Acme",
            "address": "2 B St, Chicago, IL 60601",
            "identifiers": {authority: right_value},
        },
    )
    assert result.status == "match", result.reason


@pytest.mark.parametrize(
    ("authority", "labelled", "plain"),
    [
        ("ein", "EIN 12-3456789", "123456789"),
        ("lei", "LEI: 5493001KJTIIGC8Y1R12", "5493001KJTIIGC8Y1R12"),
        ("uei", "UEI ABCDEF123456", "ABCDEF123456"),
        ("siren", "SIREN 632 012 100", "632012100"),
        ("cnpj", "CNPJ 00.000.000/0001-91", "00000000000191"),
        ("cert", "FDIC Certificate No. 3510", "3510"),
        ("chicago_account", "Account No. 123456", "123456"),
    ],
)
def test_authority_labels_are_normalized_within_the_authority(
    authority: str, labelled: str, plain: str
):
    result = compare_pair(
        {
            "name": "Acme LLC",
            "address": "1 A St, Springfield, IL 62704",
            "identifiers": {authority: labelled},
        },
        {
            "name": "Acme",
            "address": "2 B St, Chicago, IL 60601",
            "identifiers": {authority: plain},
        },
    )
    assert result.status == "match", result.reason


def test_siren_and_cnpj_normalization_accepts_published_formats():
    siren = compare_pair(
        {
            "name": "L'Oreal S.A.",
            "address": "41 Rue Martre, Clichy, 92110",
            "identifiers": {"siren": "632 012 100"},
        },
        {
            "name": "L'Oreal SA",
            "address": "41 rue Martre, Clichy 92110",
            "identifiers": {"siren": "632012100"},
        },
    )
    cnpj = compare_pair(
        {
            "name": "Banco do Brasil S.A.",
            "address": "SBS Quadra 1 Bloco A, Brasilia, DF 70073-901",
            "identifiers": {"cnpj": "00.000.000/0001-91"},
        },
        {
            "name": "Banco do Brasil SA",
            "address": "SBS Quadra 1 Bloco A, Brasilia, DF 70073-901",
            "identifiers": {"cnpj": "00000000000191"},
        },
    )
    assert siren.status == "match", siren.reason
    assert cnpj.status == "match", cnpj.reason


def test_live_public_organizations_resolve_on_known_identifiers():
    apple = compare_pair(
        {
            "name": "Apple Inc.",
            "address": "One Apple Park Way, Cupertino, CA 95014",
            "jurisdiction": "CA",
            "identifiers": {"lei": "5493001KJTIIGC8Y1R12"},
        },
        {
            "name": "Apple Incorporated",
            "address": "1 Apple Park Way, Cupertino, California 95014",
            "jurisdiction": "California",
            "identifiers": {"lei": "5493001kjtiigc8y1r12"},
        },
    )
    microsoft = compare_pair(
        {
            "name": "Microsoft Corporation",
            "address": "One Microsoft Way, Redmond, WA 98052",
            "identifiers": {"ein": "91-1144442"},
        },
        {
            "name": "Microsoft Corp.",
            "address": "1 Microsoft Way, Redmond, Washington 98052",
            "identifiers": {"ein": "911144442"},
        },
    )
    assert apple.status == "match", apple.reason
    assert microsoft.status == "match", microsoft.reason


@pytest.mark.parametrize(
    ("authority", "left_value", "right_value"),
    [
        ("ein", "12-3456789", "12-3456790"),
        ("lei", "5493001KJTIIGC8Y1R12", "HWUPKR0MPOU8FGXBT394"),
        ("uei", "ABCDEF123456", "ABCDEF123457"),
        ("cert", "3510", "3511"),
        ("chicago_account", "123456", "123457"),
        ("cnpj", "00000000000191", "33000167000101"),
    ],
)
def test_conflicting_identifiers_are_different(
    authority: str, left_value: str, right_value: str
):
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {authority: left_value},
        },
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {authority: right_value},
        },
    )
    assert result.status == "different", result.reason


def test_conflict_wins_over_an_agreeing_identifier():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "identifiers": {
                "ein": "12-3456789",
                "lei": "5493001KJTIIGC8Y1R12",
            },
        },
        {
            "name": "Acme Widgets LLC",
            "identifiers": {
                "ein": "123456789",
                "lei": "HWUPKR0MPOU8FGXBT394",
            },
        },
    )
    assert result.status == "different", result.reason
    assert "lei" in result.reason


def test_identifier_agreement_survives_establishment_address_change():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": "1 A St, Springfield, IL 62704",
            "identifiers": {"ein": "12-3456789"},
        },
        {
            "name": "Acme Widgets LLC",
            "address": "2 B St, Chicago, IL 60601",
            "identifiers": {"ein": "123456789"},
        },
    )
    assert result.status == "match", result.reason


def test_identifier_agreement_with_one_sided_legal_form():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": "1 A St, Springfield, IL 62704",
            "identifiers": {"ein": "12-3456789"},
        },
        {
            "name": "Acme Widgets",
            "address": "2 B St, Chicago, IL 60601",
            "identifiers": {"ein": "123456789"},
        },
    )
    assert result.status == "match", result.reason


def test_identifier_agreement_without_name_evidence():
    result = compare_pair(
        {
            "name": "",
            "identifiers": {"lei": "5493001KJTIIGC8Y1R12"},
        },
        {
            "name": "Apple Inc.",
            "identifiers": {"lei": "5493001KJTIIGC8Y1R12"},
        },
    )
    assert result.status == "match", result.reason


def test_identifier_agreement_cannot_override_conflicting_legal_names():
    result = compare_pair(
        {
            "name": "Acme Holdings LLC",
            "identifiers": {"lei": "5493001KJTIIGC8Y1R12"},
        },
        {
            "name": "Acme Widgets LLC",
            "identifiers": {"lei": "5493001KJTIIGC8Y1R12"},
        },
    )
    assert result.status == "unresolved", result.reason


def test_invalid_checksums_are_not_authoritative():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {"siren": "632012101", "cnpj": "00000000000192", "uei": "I00000000000"},
        },
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {"siren": "632012102", "cnpj": "00000000000193", "uei": "O00000000000"},
        },
    )
    assert result.status == "match", result.reason


def test_shape_invalid_identifiers_are_not_authoritative():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {
                "siren": "63201210",
                "cnpj": "0000000000019",
                "uei": "I00000000000",
                "lei": "LEI123",
            },
        },
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {
                "siren": "6320121022",
                "cnpj": "000000000001911",
                "uei": "O00000000000",
                "lei": "LEI456",
            },
        },
    )
    assert result.status == "match", result.reason


def test_all_zero_ein_is_not_authoritative():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {"ein": "00-0000000"},
        },
        {
            "name": "Acme Widgets",
            "address": ADDRESS,
            "identifiers": {"ein": "000000000"},
        },
    )
    assert result.status == "unresolved", result.reason


def test_unknown_identifier_authorities_are_ignored():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {"license": "A-1", "website": "one.invalid"},
        },
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {"license": "B-2", "website": "two.invalid"},
        },
    )
    assert result.status == "match", result.reason


def test_shared_non_authoritative_identifier_does_not_prove_identity():
    result = compare_pair(
        {
            "name": "Alpha Widgets",
            "identifiers": {"license": "same-license"},
        },
        {
            "name": "Beta Widgets",
            "identifiers": {"license": "same-license"},
        },
    )
    assert result.status == "unresolved", result.reason


def test_values_from_different_authorities_are_not_cross_matched():
    result = compare_pair(
        {
            "name": "Alpha Widgets",
            "address": ADDRESS,
            "identifiers": {"cert": "12345"},
        },
        {
            "name": "Beta Widgets",
            "address": ADDRESS,
            "identifiers": {"chicago_account": "12345"},
        },
    )
    assert result.status == "unresolved", result.reason


def test_duplicate_authority_keys_make_the_record_ambiguous():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {
                "lei": "5493001KJTIIGC8Y1R12",
                "LEI": "HWUPKR0MPOU8FGXBT394",
            },
        },
        {
            "name": "Acme Widgets LLC",
            "address": ADDRESS,
            "identifiers": {"lei": "5493001KJTIIGC8Y1R12"},
        },
    )
    assert result.status == "unresolved", result.reason
    assert "lei" in result.reason


def test_compound_legal_suffix_with_common_identifier_matches():
    result = compare_pair(
        {
            "name": "Acme Co",
            "address": "1 A St, Springfield, IL 62704",
            "identifiers": {"ein": "12-3456789"},
        },
        {
            "name": "Acme Company Inc",
            "address": "2 B St, Chicago, IL 60601",
            "identifiers": {"ein": "123456789"},
        },
    )
    assert result.status == "match", result.reason


def test_overlapping_legal_suffixes_without_identifier_are_unresolved():
    result = compare_pair(
        {"name": "Acme Co", "address": ADDRESS},
        {"name": "Acme Company Inc", "address": ADDRESS},
    )
    assert result.status == "unresolved", result.reason


def test_city_locality_without_state_matches_full_state_address():
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": "123 Main St, Springfield"},
        {
            "name": "Acme Widgets LLC",
            "address": "123 Main St, Springfield, IL 62704",
            "jurisdiction": "IL",
        },
    )
    assert result.status == "match", result.reason


@pytest.mark.parametrize(
    ("left_name", "right_name"),
    [
        ("Acme Widgets LLC", "Acme Widgets Inc"),
        ("Acme Widgets LLC", "Acme Widgets Limited"),
        ("Acme Widgets LLC", "Acme Widgets LC"),
        ("Acme Holdings LLC", "Acme Widgets LLC"),
        ("Acme Holdings LLC", "Acme LLC"),
        ("Acme Chicago LLC", "Acme Springfield LLC"),
        ("Acme Operating LLC", "Acme Holdings LLC"),
    ],
)
def test_materially_different_legal_names_are_different(
    left_name: str, right_name: str
):
    result = compare_pair(
        {"name": left_name, "address": ADDRESS},
        {"name": right_name, "address": ADDRESS},
    )
    assert result.status == "different", result.reason


def test_shared_address_does_not_merge_different_legal_names():
    result = compare_pair(
        {"name": "Alpha Holdings LLC", "address": ADDRESS},
        {"name": "Beta Holdings LLC", "address": ADDRESS},
    )
    assert result.status == "different", result.reason


def test_location_qualified_names_do_not_match_on_name_alone():
    result = compare_pair(
        {"name": "Acme LLC (Chicago)", "address": ADDRESS},
        {"name": "Acme LLC (Springfield)", "address": ADDRESS},
    )
    assert result.status == "unresolved", result.reason


def test_shared_address_with_two_trade_names_is_unresolved():
    result = compare_pair(
        {"name": "Joe's Pizza", "address": ADDRESS},
        {"name": "Joe's Tacos", "address": ADDRESS},
    )
    assert result.status == "unresolved", result.reason


def test_one_sided_legal_form_without_identifier_is_unresolved():
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": ADDRESS},
        {"name": "Acme Widgets", "address": ADDRESS},
    )
    assert result.status == "unresolved", result.reason


def test_exact_name_without_legal_form_and_full_address_matches():
    result = compare_pair(
        {"name": "Acme Widgets", "address": ADDRESS},
        {"name": "Acme Widgets", "address": ADDRESS},
    )
    assert result.status == "match", result.reason


def test_jurisdiction_locality_supplies_missing_street_locality():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": "123 Main St",
            "jurisdiction": "Springfield, IL",
        },
        {"name": "Acme Widgets LLC", "address": "123 Main St, Springfield, IL"},
    )
    assert result.status == "match", result.reason


def test_jurisdiction_locality_must_agree_with_other_locality():
    result = compare_pair(
        {
            "name": "Acme Widgets LLC",
            "address": "123 Main St",
            "jurisdiction": "Springfield, IL",
        },
        {"name": "Acme Widgets LLC", "address": "123 Main St, Chicago, IL"},
    )
    assert result.status == "unresolved", result.reason


def test_different_establishments_are_unresolved():
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": "123 Main St, Springfield, IL 62704"},
        {"name": "Acme Widgets LLC", "address": "456 Main St, Springfield, IL 62704"},
    )
    assert result.status == "unresolved", result.reason


def test_same_legal_name_without_address_is_unresolved():
    result = compare_pair(
        {"name": "Acme Widgets LLC"},
        {"name": "Acme Widgets LLC"},
    )
    assert result.status == "unresolved", result.reason


def test_same_legal_name_with_street_only_is_unresolved():
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": "123 Main St"},
        {"name": "Acme Widgets LLC", "address": "123 Main St"},
    )
    assert result.status == "unresolved", result.reason


def test_empty_names_without_identifier_are_unresolved():
    result = compare_pair(
        {"name": "", "address": ADDRESS},
        {"name": "", "address": ADDRESS},
    )
    assert result.status == "unresolved", result.reason


@pytest.mark.parametrize(
    ("left_jurisdiction", "right_jurisdiction"),
    [
        ("Illinois", "IL"),
        ("USA", "United States of America"),
        ("US-IL", "Illinois, USA"),
        ("Illinois", "USA"),
        ("Springfield", "Springfield"),
        ("SP", "Sao Paulo"),
        ("Parana, Brazil", "PR, Brazil"),
        (None, None),
        (None, "IL"),
    ],
)
def test_compatible_jurisdictions_do_not_block_a_match(
    left_jurisdiction: str | None, right_jurisdiction: str | None
):
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": ADDRESS, "jurisdiction": left_jurisdiction},
        {"name": "Acme Widgets LLC", "address": ADDRESS, "jurisdiction": right_jurisdiction},
    )
    assert result.status == "match", result.reason


@pytest.mark.parametrize(
    ("left_jurisdiction", "right_jurisdiction"),
    [
        ("IL", "IN"),
        ("DE", "Germany"),
        ("CA", "Canada"),
        ("USA", "Canada"),
        ("Springfield", "Chicago"),
        ("PA", "Para"),
    ],
)
def test_conflicting_jurisdictions_block_a_name_and_address_match(
    left_jurisdiction: str, right_jurisdiction: str
):
    result = compare_pair(
        {"name": "Acme Widgets LLC", "address": ADDRESS, "jurisdiction": left_jurisdiction},
        {"name": "Acme Widgets LLC", "address": ADDRESS, "jurisdiction": right_jurisdiction},
    )
    assert result.status == "unresolved", result.reason
