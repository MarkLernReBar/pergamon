from __future__ import annotations

import json
from pathlib import Path

from build_manifest_pack import capability, item, manifest, path, primitive

OUT = Path("src/pergamon/manifests")

EXTRA = [
    manifest(
        id="nagerdate",
        name="Nager.Date Public Holidays",
        description="List public holidays and available countries from Nager.Date.",
        homepage="https://date.nager.at",
        license="Nager.Date API terms",
        attribution="Nager.Date",
        base_url="https://date.nager.at/api/v3",
        hosts=["date.nager.at"],
        capabilities=[
            capability(
                id="holidays.list",
                summary="List public holidays for a year and country.",
                properties={
                    "year": {"type": "integer", "minimum": 1900, "maximum": 2100},
                    "country": {"type": "string", "pattern": "^[A-Za-z]{2}$"},
                },
                required=["year", "country"],
                path="/PublicHolidays/{year}/{country}",
                data={"holidays": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="event",
                    items_path="$",
                    id={"$concat": [item("date"), "-", item("localName")]},
                    title=item("localName"),
                    fields={
                        "name": item("localName"),
                        "start_at": item("date"),
                        "location": item("countryCode"),
                        "labels": item("types"),
                    },
                ),
            ),
            capability(
                id="countries.list",
                summary="List countries supported by Nager.Date.",
                path="/AvailableCountries",
                data={"countries": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("countryCode"),
                    title=item("name"),
                    fields={"name": item("name"), "entity_type": "country"},
                ),
            ),
        ],
    ),
    manifest(
        id="orcid",
        name="ORCID",
        description="Read public ORCID researcher records.",
        homepage="https://orcid.org",
        license="ORCID public data terms; record-level visibility applies",
        attribution="ORCID",
        base_url="https://pub.orcid.org/v3.0",
        hosts=["pub.orcid.org"],
        capabilities=[
            capability(
                id="people.get",
                summary="Get one public ORCID record.",
                properties={
                    "orcid": {
                        "type": "string",
                        "pattern": "^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$",
                    }
                },
                required=["orcid"],
                path="/{orcid}/record",
                data={"record": path("$")},
                primitive=primitive(
                    kind="person",
                    items_path="$",
                    id=path("orcid-identifier.path"),
                    title=path("person.name.given-names.value"),
                    fields={
                        "name": path("person.name.given-names.value"),
                        "family_name": path("person.name.family-name.value"),
                        "url": path("orcid-identifier.uri"),
                        "summary": path("person.biography.content"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="dockerhub",
        name="Docker Hub",
        description="Search Docker Hub repositories and list image tags.",
        homepage="https://hub.docker.com",
        license="Docker Hub terms; image licenses vary",
        attribution="Docker Hub",
        base_url="https://hub.docker.com/v2",
        hosts=["hub.docker.com"],
        capabilities=[
            capability(
                id="repositories.search",
                summary="Search Docker Hub repositories.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/search/repositories/",
                query={"query": "{query}", "page_size": "{limit}", "page": "{page}"},
                data={"repositories": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="entity",
                    items_path="results",
                    id=item("repo_name"),
                    title=item("repo_name"),
                    fields={
                        "name": item("repo_name"),
                        "entity_type": "container_repository",
                        "summary": item("short_description"),
                    },
                ),
            ),
            capability(
                id="tags.list",
                summary="List tags for a Docker Hub repository.",
                properties={
                    "namespace": {"type": "string", "minLength": 1},
                    "repository": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["namespace", "repository"],
                path="/repositories/{namespace}/{repository}/tags",
                query={"page_size": "{limit}"},
                data={"tags": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="entity",
                    items_path="results",
                    id=item("id"),
                    title=item("name"),
                    fields={"name": item("name"), "entity_type": "container_tag"},
                ),
            ),
        ],
    ),
    manifest(
        id="endoflife",
        name="endoflife.date",
        description="Read product release and end-of-life schedules.",
        homepage="https://endoflife.date",
        license="endoflife.date data and API terms",
        attribution="endoflife.date",
        base_url="https://endoflife.date/api",
        hosts=["endoflife.date"],
        capabilities=[
            capability(
                id="products.get",
                summary="Get release cycles for a product.",
                properties={"product": {"type": "string", "pattern": "^[a-z0-9-]+$"}},
                required=["product"],
                path="/{product}.json",
                data={"releases": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("cycle"),
                    title=item("cycle"),
                    fields={
                        "name": item("cycle"),
                        "entity_type": "product_release",
                        "labels": {"$list": item("latest")},
                    },
                ),
            )
        ],
    ),
    manifest(
        id="osv",
        name="OSV.dev",
        description="Read open-source vulnerability records and query by package.",
        homepage="https://osv.dev",
        license="OSV.dev data and API terms",
        attribution="OSV.dev",
        base_url="https://api.osv.dev/v1",
        hosts=["api.osv.dev"],
        capabilities=[
            capability(
                id="vulnerabilities.get",
                summary="Get one OSV vulnerability by id.",
                properties={"id": {"type": "string", "minLength": 1}},
                required=["id"],
                path="/vulns/{id}",
                data={"vulnerability": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("id"),
                    title=item("summary"),
                    fields={
                        "name": item("id"),
                        "entity_type": "vulnerability",
                        "summary": item("details"),
                        "labels": item("aliases"),
                    },
                ),
            ),
            capability(
                id="vulnerabilities.query",
                summary="Query OSV vulnerabilities by package and version.",
                properties={
                    "package": {"type": "string", "minLength": 1},
                    "ecosystem": {"type": "string", "minLength": 1},
                    "version": {"type": "string", "minLength": 1},
                },
                required=["package", "ecosystem", "version"],
                method="POST",
                path="/query",
                body={
                    "package": {"name": "{package}", "ecosystem": "{ecosystem}"},
                    "version": "{version}",
                },
                data={"vulnerabilities": path("vulns"), "count": {"$length": path("vulns")}},
                primitive=primitive(
                    kind="entity",
                    items_path="vulns",
                    id=item("id"),
                    title=item("summary"),
                    fields={
                        "name": item("id"),
                        "entity_type": "vulnerability",
                        "summary": item("details"),
                        "labels": item("aliases"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="cisa",
        name="CISA Known Exploited Vulnerabilities",
        description="Read CISA's Known Exploited Vulnerabilities catalog.",
        homepage="https://www.cisa.gov/known-exploited-vulnerabilities-catalog",
        license="U.S. Government public data; CISA terms apply",
        attribution="Cybersecurity and Infrastructure Security Agency",
        base_url="https://www.cisa.gov",
        hosts=["www.cisa.gov"],
        capabilities=[
            capability(
                id="kev.list",
                summary="List known exploited vulnerabilities.",
                path="/sites/default/files/feeds/known_exploited_vulnerabilities.json",
                data={"vulnerabilities": path("vulnerabilities"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="entity",
                    items_path="vulnerabilities",
                    id=item("cveID"),
                    title=item("vulnerabilityName"),
                    fields={
                        "name": item("vulnerabilityName"),
                        "entity_type": "known_exploited_vulnerability",
                        "summary": item("shortDescription"),
                        "labels": {"$list": item("vendorProject")},
                    },
                ),
            )
        ],
    ),
    manifest(
        id="firstepss",
        name="FIRST EPSS",
        description="Read Exploit Prediction Scoring System scores for CVEs.",
        homepage="https://www.first.org/epss",
        license="FIRST EPSS terms",
        attribution="FIRST.org",
        base_url="https://api.first.org",
        hosts=["api.first.org"],
        capabilities=[
            capability(
                id="scores.get",
                summary="Get EPSS scores for a CVE.",
                properties={"cve": {"type": "string", "pattern": "^CVE-\\d{4}-\\d{4,}$"}},
                required=["cve"],
                path="/data/v1/epss",
                query={"cve": "{cve}"},
                data={"scores": path("data"), "count": {"$length": path("data")}},
                primitive=primitive(
                    kind="observation",
                    items_path="data",
                    id=item("cve"),
                    title=item("cve"),
                    fields={
                        "metric": "epss",
                        "value": item("epss"),
                        "observed_at": item("date"),
                        "dimensions": {"percentile": item("percentile")},
                    },
                ),
            )
        ],
    ),
    manifest(
        id="devto",
        name="DEV Community",
        description="Read public DEV Community articles and comments.",
        homepage="https://dev.to",
        license="DEV Community terms; author content licenses vary",
        attribution="DEV Community / Forem",
        base_url="https://dev.to/api",
        hosts=["dev.to"],
        capabilities=[
            capability(
                id="articles.search",
                summary="List public DEV articles.",
                properties={
                    "tag": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                path="/articles",
                query={"per_page": "{limit}", "page": "{page}", "tag": "{tag}"},
                data={"articles": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="discussion",
                    items_path="$",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "author": item("user.name"),
                        "url": item("url"),
                        "score": item("positive_reactions_count"),
                        "comment_count": item("comments_count"),
                        "published_at": item("published_at"),
                        "summary": item("description"),
                    },
                ),
            ),
            capability(
                id="articles.get",
                summary="Get one DEV article by id.",
                properties={"id": {"type": "integer", "minimum": 1}},
                required=["id"],
                path="/articles/{id}",
                data={"article": path("$")},
                primitive=primitive(
                    kind="discussion",
                    items_path="$",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "author": item("user.name"),
                        "url": item("url"),
                        "score": item("positive_reactions_count"),
                        "comment_count": item("comments_count"),
                        "published_at": item("published_at"),
                        "summary": item("description"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="inaturalist",
        name="iNaturalist",
        description="Search iNaturalist taxa and wildlife observations.",
        homepage="https://www.inaturalist.org",
        license="iNaturalist terms; observation and media licenses vary",
        attribution="iNaturalist",
        base_url="https://api.inaturalist.org/v1",
        hosts=["api.inaturalist.org"],
        capabilities=[
            capability(
                id="taxa.search",
                summary="Search taxa by scientific or common name.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["query"],
                path="/taxa",
                query={"q": "{query}", "per_page": "{limit}"},
                data={"taxa": path("results"), "count": path("total_results")},
                total_path="total_results",
                primitive=primitive(
                    kind="taxon",
                    items_path="results",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "scientific_name": item("name"),
                        "rank": item("rank"),
                        "labels": {"$list": item("preferred_common_name")},
                    },
                ),
            ),
            capability(
                id="observations.search",
                summary="Search wildlife observations by taxon.",
                properties={
                    "taxon_id": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["taxon_id"],
                path="/observations",
                query={"taxon_id": "{taxon_id}", "per_page": "{limit}"},
                data={"observations": path("results"), "count": path("total_results")},
                total_path="total_results",
                primitive=primitive(
                    kind="observation",
                    items_path="results",
                    id=item("id"),
                    title=item("species_guess"),
                    fields={
                        "metric": "inaturalist_observation",
                        "value": item("quality_grade"),
                        "observed_at": item("observed_on"),
                        "dimensions": {
                            "place": item("place_guess"),
                            "taxon_id": item("taxon.id"),
                        },
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="harvarddataverse",
        name="Harvard Dataverse",
        description="Search Harvard Dataverse research datasets.",
        homepage="https://dataverse.harvard.edu",
        license="Dataverse terms; dataset licenses vary",
        attribution="Harvard Dataverse",
        base_url="https://dataverse.harvard.edu",
        hosts=["dataverse.harvard.edu"],
        capabilities=[
            capability(
                id="datasets.search",
                summary="Search Harvard Dataverse datasets.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "start": {"type": "integer", "minimum": 0, "default": 0},
                },
                required=["query"],
                path="/api/search",
                query={
                    "q": "{query}",
                    "type": "dataset",
                    "per_page": "{limit}",
                    "start": "{start}",
                },
                data={"datasets": path("data.items"), "count": path("data.total_count")},
                total_path="data.total_count",
                primitive=primitive(
                    kind="dataset",
                    items_path="data.items",
                    id=item("global_id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "description": item("description"),
                        "url": item("url"),
                        "publisher": item("publisher"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="nps",
        name="National Park Service",
        description="Search U.S. national parks, alerts, and visitor resources.",
        homepage="https://www.nps.gov",
        license="U.S. Government public data; NPS API terms apply",
        attribution="National Park Service",
        base_url="https://developer.nps.gov/api/v1",
        hosts=["developer.nps.gov"],
        auth={"env": "PERGAMON_NPS_API_KEY", "in": "query", "name": "api_key", "required": True},
        capabilities=[
            capability(
                id="parks.search",
                summary="Search national parks.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "start": {"type": "integer", "minimum": 0, "default": 0},
                },
                required=["query"],
                path="/parks",
                query={"q": "{query}", "limit": "{limit}", "start": "{start}"},
                data={"parks": path("data"), "count": path("total")},
                total_path="total",
                primitive=primitive(
                    kind="place",
                    items_path="data",
                    id=item("parkCode"),
                    title=item("fullName"),
                    fields={
                        "name": item("fullName"),
                        "place_type": "national_park",
                        "url": item("url"),
                        "summary": item("description"),
                        "labels": {"$list": item("states")},
                    },
                ),
            ),
            capability(
                id="alerts.list",
                summary="List park alerts.",
                properties={
                    "park_code": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
                path="/alerts",
                query={"parkCode": "{park_code}", "limit": "{limit}"},
                data={"alerts": path("data"), "count": path("total")},
                total_path="total",
                primitive=primitive(
                    kind="event",
                    items_path="data",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "name": item("title"),
                        "location": item("parkCode"),
                        "summary": item("description"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="regulations",
        name="Regulations.gov",
        description="Search U.S. federal regulatory dockets and documents.",
        homepage="https://www.regulations.gov",
        license="U.S. Government public data; Regulations.gov terms apply",
        attribution="Regulations.gov",
        base_url="https://api.regulations.gov/v4",
        hosts=["api.regulations.gov"],
        auth={
            "env": "PERGAMON_REGULATIONS_API_KEY",
            "in": "query",
            "name": "api_key",
            "required": True,
        },
        capabilities=[
            capability(
                id="documents.search",
                summary="Search regulatory documents.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/documents",
                query={
                    "filter[searchTerm]": "{query}",
                    "page[size]": "{limit}",
                    "page[number]": "{page}",
                },
                data={"documents": path("data"), "count": path("meta.totalElements")},
                total_path="meta.totalElements",
                primitive=primitive(
                    kind="document",
                    items_path="data",
                    id=item("id"),
                    title=item("attributes.title"),
                    fields={
                        "document_type": item("attributes.documentType"),
                        "summary": item("attributes.summary"),
                        "published_at": item("attributes.postedDate"),
                    },
                ),
            )
        ],
    ),
]

for payload in EXTRA:
    if payload["id"] == "orcid":
        payload["capabilities"][0]["request"]["headers"] = {"Accept": "application/json"}
    target = OUT / f"{payload['id']}.json"
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
print(f"Wrote {len(EXTRA)} extra manifests")
