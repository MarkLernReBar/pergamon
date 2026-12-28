from __future__ import annotations

import pytest
from pydantic import ValidationError

from pergamon.prospect_identity import ListingRecord, compare_listings, host, phone
from pergamon.resolution import Resolution


def row(**fields: object) -> ListingRecord:
    fields.setdefault("name", "Acme Plumbing")
    return ListingRecord.model_validate(fields)


# ---------------------------------------------------------------------------
# Typed contracts
# ---------------------------------------------------------------------------


def test_listing_record_trims_and_keeps_unknown_apart_from_mismatch() -> None:
    record = ListingRecord.model_validate(
        {"name": "  Acme Plumbing  ", "website": "  ", "city": " Chicago "}
    )
    assert record.name == "Acme Plumbing"
    assert record.website is None
    assert record.city == "Chicago"
    with pytest.raises(ValidationError):
        ListingRecord.model_validate({"name": "Acme", "postal_code": "60601"})


def test_result_is_typed_resolution_with_reason() -> None:
    result = compare_listings(row(), row())
    assert isinstance(result, Resolution)
    assert result.status in {"match", "different", "unresolved"}
    assert result.reason


# ---------------------------------------------------------------------------
# host and phone anchors
# ---------------------------------------------------------------------------


def test_host_normalizes_spellings() -> None:
    assert host("https://www.acmeplumbing.com/contact") == "acmeplumbing.com"
    assert host("acmeplumbing.com") == "acmeplumbing.com"
    assert host("WWW.ACMEPLUMBING.COM") == "acmeplumbing.com"
    assert host("http://acmeplumbing.com:8080") == "acmeplumbing.com"
    assert host("www.acmeplumbing.com.") == "acmeplumbing.com"
    assert host("shop.acmeplumbing.com") == "shop.acmeplumbing.com"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "https://",
        "localhost",
        "https://[invalid",
        "tel:3125550142",
        "192.168.1.1",
        "not a url",
    ],
)
def test_host_rejects_non_domains(value: str) -> None:
    assert host(value) is None


def test_phone_spellings_agree() -> None:
    for value in (
        "(312) 555-0142",
        "312.555.0142",
        "+1 312 555 0142",
        "13125550142",
        "312-555-0142",
        "312-555-0142 ext. 204",
        "312-555-0142 x204",
        "(312) 555-0142 #204",
    ):
        assert phone(value) == "3125550142"


@pytest.mark.parametrize(
    "value", ["", "   ", "call us", "204", "1-800-FLOWERS", "1234567890123456789"]
)
def test_phone_rejects_unusable_values(value: str) -> None:
    assert phone(value) is None


# ---------------------------------------------------------------------------
# Confirmed positives
# ---------------------------------------------------------------------------


def test_primary_dallas_pair_links_by_street_phone_and_domain() -> None:
    result = compare_listings(
        row(
            name="Clarke Kent Plumbing",
            address="4200 Travis St, Dallas, TX 75205",
            phone="(214) 555-0142",
            website="https://www.clarkekentplumbing.com/services",
        ),
        row(
            name="Clarke Kent Plumbing, LLC",
            address="4200 Travis Street",
            city="Dallas",
            state="TX",
            phone="214.555.0142",
            website="clarkekentplumbing.com",
        ),
    )
    assert result.status == "match"
    assert "full site address" in result.reason


def test_same_full_street_and_name_with_different_phone_links() -> None:
    result = compare_listings(
        row(name="Clarke Kent Plumbing", address="4200 Travis St, Austin, TX 78701"),
        row(
            name="Clarke Kent Plumbing",
            address="4200 Travis St, Austin, TX 78701",
            phone="(512) 555-0199",
        ),
    )
    assert result.status == "match"
    assert "full site address" in result.reason


def test_phone_join_allows_one_sided_legal_form() -> None:
    result = compare_listings(
        row(name="Acme Plumbing, LLC", phone="(312) 555-0142"),
        row(name="Acme Plumbing", phone="312.555.0142"),
    )
    assert result.status == "match"
    assert "local phone" in result.reason


def test_domain_join_with_agreeing_locality() -> None:
    result = compare_listings(
        row(
            name="Acme Plumbing LLC",
            website="https://www.acmeplumbing.com/contact",
            city="Chicago",
            state="IL",
        ),
        row(name="Acme Plumbing", website="acmeplumbing.com", state="Illinois"),
    )
    assert result.status == "match"
    assert "acmeplumbing.com" in result.reason


@pytest.mark.parametrize(
    ("left_name", "right_name"),
    [
        ("Smith & Sons Plumbing", "Smith and Sons Plumbing"),
        ("Müller Bäckerei GmbH", "Mueller Baeckerei GmbH"),
        ("The Screen Shop", "Screen Shop"),
        ("First Street Bakery", "1st Street Bakery"),
        ("Smith and Sons LLC (dba Acme Plumbing)", "Smith and Sons"),
        ("Joe's Pizza Co.", "Joes Pizza Company"),
    ],
)
def test_name_variants_join_with_independent_support(left_name: str, right_name: str) -> None:
    result = compare_listings(
        row(name=left_name, phone="(312) 555-0142"),
        row(name=right_name, phone="(312) 555-0142"),
    )
    assert result.status == "match"


def test_structured_locality_completes_a_street_only_address() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", address="1200 W Madison St", city="Chicago", state="IL"),
        row(name="Acme Plumbing", address="1200 W Madison St, Chicago, IL"),
    )
    assert result.status == "match"
    assert "full site address" in result.reason


# ---------------------------------------------------------------------------
# Collisions and conflicts
# ---------------------------------------------------------------------------


def test_same_brand_url_never_joins_two_branches() -> None:
    result = compare_listings(
        row(
            name="McDonald's",
            website="https://www.mcdonalds.com/us/en-us/location.html",
            city="Chicago",
            state="IL",
        ),
        row(name="McDonald's", website="mcdonalds.com", city="Houston", state="TX"),
    )
    assert result.status == "different"
    assert "conflicting" in result.reason


def test_same_name_different_street_addresses_is_different() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", address="100 Main St, Chicago, IL 60601"),
        row(name="Acme Plumbing", address="200 Oak St, Chicago, IL 60601"),
    )
    assert result.status == "different"


def test_location_conflict_defeats_a_shared_phone() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", city="Chicago", state="IL", phone="(312) 555-0142"),
        row(name="Acme Plumbing", city="Dallas", state="TX", phone="(312) 555-0142"),
    )
    assert result.status == "different"


def test_same_city_name_in_different_states_conflicts() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", city="Springfield", state="IL"),
        row(name="Acme Plumbing", city="Springfield", state="MO"),
    )
    assert result.status == "different"


def test_asserted_legal_forms_over_disjoint_cores_are_different() -> None:
    result = compare_listings(
        row(name="Acme Plumbing LLC", phone="(312) 555-0142"),
        row(name="Barker Electric Inc", phone="(312) 555-0142"),
    )
    assert result.status == "different"
    assert "different business names" in result.reason


def test_suite_difference_is_a_different_site() -> None:
    result = compare_listings(
        row(name="Bright Dental", address="100 Main St Ste 200, Chicago, IL"),
        row(name="Bright Dental", address="100 Main St Ste 300, Chicago, IL"),
    )
    assert result.status == "different"


def test_location_and_name_variants_that_still_agree() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", city="St. Louis", state="MO", phone="(314) 555-0142"),
        row(
            name="Acme Plumbing",
            city="Saint Louis",
            state="Missouri",
            phone="(314) 555-0142",
        ),
    )
    assert result.status == "match"


# ---------------------------------------------------------------------------
# Chain and franchise traps
# ---------------------------------------------------------------------------


def test_never_name_only_even_in_the_same_city() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", city="Chicago", state="IL"),
        row(name="Acme Plumbing", city="Chicago", state="IL"),
    )
    assert result.status == "unresolved"
    assert "no independent site anchor" in result.reason


def test_disjoint_unasserted_names_stay_unresolved() -> None:
    result = compare_listings(
        row(name="Joe's Pizza", phone="(312) 555-0142"),
        row(name="Joes Pizzeria Napoletana", phone="(312) 555-0142"),
    )
    assert result.status == "unresolved"


def test_platform_host_is_never_a_firm_domain() -> None:
    result = compare_listings(
        row(
            name="Acme Plumbing",
            website="https://www.facebook.com/acmeplumbing",
            city="Chicago",
            state="IL",
        ),
        row(name="Acme Plumbing", website="facebook.com/acmeplumbing", city="Chicago", state="IL"),
    )
    assert result.status == "unresolved"
    assert "platform or directory page" in result.reason


@pytest.mark.parametrize("host", ["localsearch.com", "local.yahoo.com", "allbiz.com"])
def test_a_page_in_a_business_directory_is_no_website_of_a_firm(host: str) -> None:
    listed = row(name="Acme Plumbing", website=f"https://www.{host}/a", city="Chicago", state="IL")
    other = row(name="Acme Plumbing", website=f"https://{host}/b", city="Chicago", state="IL")
    result = compare_listings(listed, other)
    assert result.status == "unresolved"
    assert "platform or directory page" in result.reason


def test_shared_toll_free_number_does_not_identify_a_site() -> None:
    result = compare_listings(
        row(name="Midwest Hotels", phone="+1 800 555 0199", city="Chicago", state="IL"),
        row(name="Midwest Hotels", phone="800-555-0199", city="Chicago", state="IL"),
    )
    assert result.status == "unresolved"
    assert "toll-free" in result.reason


def test_shared_brand_domain_needs_locality_on_both_listings() -> None:
    result = compare_listings(
        row(name="McDonald's", website="mcdonalds.com", city="Chicago", state="IL"),
        row(name="McDonald's", website="mcdonalds.com"),
    )
    assert result.status == "unresolved"
    assert "locality" in result.reason


def test_subdomains_are_never_fuzzy_equal() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", website="shop.acmeplumbing.com", city="Chicago", state="IL"),
        row(name="Acme Plumbing", website="acmeplumbing.com", city="Chicago", state="IL"),
    )
    assert result.status == "unresolved"
    assert "hosts differ" in result.reason


# ---------------------------------------------------------------------------
# Missing values stay unknown, not mismatches
# ---------------------------------------------------------------------------


def test_missing_name_is_unresolved_even_with_a_matching_phone() -> None:
    result = compare_listings(
        row(name="", phone="(312) 555-0142"),
        row(name="Acme Plumbing", phone="(312) 555-0142"),
    )
    assert result.status == "unresolved"
    assert "no usable business name" in result.reason


def test_missing_anchors_are_reported_as_gaps() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", phone="(312) 555-0142", website="acmeplumbing.com"),
        row(name="Acme Plumbing"),
    )
    assert result.status == "unresolved"
    assert "no phone number on one listing" in result.reason
    assert "no website on one listing" in result.reason


def test_unparseable_address_is_unknown_not_mismatch() -> None:
    result = compare_listings(
        row(name="Acme Plumbing", address="By the river", city="Chicago", state="IL"),
        row(name="Acme Plumbing", address="100 Main St, Chicago, IL"),
    )
    assert result.status == "unresolved"
    assert "not comparable" in result.reason


def test_po_box_never_confirms_a_site_but_a_phone_still_does() -> None:
    boxed = dict(address="PO Box 123", city="Chicago", state="IL")
    result = compare_listings(row(**boxed), row(**boxed))
    assert result.status == "unresolved"

    with_phone = dict(boxed, phone="(312) 555-0142")
    result = compare_listings(row(**with_phone), row(**with_phone))
    assert result.status == "match"
    assert "local phone" in result.reason


# ---------------------------------------------------------------------------
# Anchor spelling compatibility
# ---------------------------------------------------------------------------


def test_local_foreign_spellings_never_fabricate_agreement() -> None:
    result = compare_listings(
        row(name="Bright Dental", phone="020 7946 0958"),
        row(name="Bright Dental", phone="+44 20 7946 0958"),
    )
    assert result.status == "unresolved"
    assert "phone numbers differ" in result.reason


def test_spelled_out_state_does_not_move_the_city_into_the_street() -> None:
    allbiz = row(
        address="8719 Diplomacy Row, Dallas, TX 75247",
        city="Dallas",
        state="Texas",
        country="United States",
    )
    directory = row(
        address="8719 Diplomacy Row, Dallas, TX, 75247, US", city="Dallas", state="TX", country="US"
    )
    assert compare_listings(allbiz, directory).status == "match"
