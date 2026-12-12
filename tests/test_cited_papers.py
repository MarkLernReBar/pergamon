import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.papers import PaperRoute, interpret


def test_byline_and_publication_type_limit_the_search():
    route = interpret("Find the journal article 'Science in the City' by Lin Walker")
    assert isinstance(route, PaperRoute)
    assert route.calls[0].options["filter"] == "type:journal-article"
    assert route.authors == ["Walker"]
    search = interpret("Search for Alvarez and Smith’s 1984 paper and give its PMID.")
    assert isinstance(search, PaperRoute)
    assert search.calls[0].options["query"] == "Alvarez[Author] AND Smith[Author] AND 1984[dp]"


def test_edition_question_uses_registry_and_keeps_a_recovery_route():
    route = interpret("What journal published DOI 10.5555/EXAMPLE?")
    assert isinstance(route, PaperRoute) and route.doi == "10.5555/example"
    assert [c.provider for c in route.calls] == ["crossref"]
    assert route.alternatives[0].provider == "openalex"
    assert all(c.require_doi == route.doi for c in route.calls + route.alternatives)


def test_doi_join_keeps_conflicting_dates_and_rejects_an_unrelated_result(settings):
    doi = "10.5555/ab"
    other_doi = doi

    openalex_date = "2001-06-12"

    def handler(request: httpx.Request):
        if request.url.host == "api.crossref.org":
            return httpx.Response(
                200,
                json={
                    "message": {
                        "DOI": doi,
                        "title": ["A study."],
                        "published": {"date-parts": [[2001, 5]]},
                        "issued": {"date-parts": [[2001, 5]]},
                    }
                },
            )
        assert request.url.host == "api.openalex.org"
        return httpx.Response(
            200,
            json={
                "id": "https://openalex.org/W1234",
                "doi": "https://doi.org/" + other_doi,
                "display_name": "A study",
                "title": "A study",
                "publication_date": openalex_date,
            },
        )

    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    ) as api:

        def submit():
            return (
                api.post(
                    "/v1/ask",
                    json={
                        "question": "Compare indexes and give the work ID for DOI 10.5555/AB.",
                        "fresh": True,
                    },
                )
                .raise_for_status()
                .json()
            )

        result = submit()
        assert result["status"] == "partial"
        (row,) = result["rows"]
        assert row["links"]["openalex"]["status"] == "match"
        assert set(row["conflicts"]) == {"published_at"}
        assert {x["source"] for x in row["conflicts"]["published_at"]} == {0, 1}
        assert row["fields"]["issued"]["value"] == {"date-parts": [[2001, 5]]}
        assert row["fields"]["published_at"]["value"] == "2001-05"
        openalex_date = "2001-05-12"
        compatible = submit()
        assert not compatible["rows"][0]["conflicts"]
        assert compatible["rows"][0]["fields"]["openalex_published_at"]["value"].startswith(
            openalex_date
        )
        other_doi = "10.5555/other"
        different = submit()
        assert different["sources"][1]["excluded"] == 1
        assert different["rows"][0]["gaps"]["work_id"]
        assert not different["rows"][0]["links"]
