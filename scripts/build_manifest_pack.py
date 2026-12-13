from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path("src/pergamon/manifests")


def manifest(
    *,
    id: str,
    name: str,
    description: str,
    homepage: str,
    license: str,
    attribution: str,
    base_url: str,
    hosts: list[str],
    capabilities: list[dict[str, Any]],
    auth: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": id,
        "name": name,
        "description": description,
        "homepage": homepage,
        "license": license,
        "attribution": attribution,
        "base_url": base_url,
        "allowed_hosts": hosts,
        "capabilities": capabilities,
    }
    if auth:
        payload["auth"] = auth
    return payload


def capability(
    *,
    id: str,
    summary: str,
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
    method: str = "GET",
    path: str = "",
    query: dict[str, Any] | None = None,
    body: Any = None,
    data: Any = None,
    total_path: str | None = None,
    next_path: str | dict[str, str] | None = None,
    primitive: dict[str, Any] | None = None,
) -> dict[str, Any]:
    request: dict[str, Any] = {"method": method, "path": path}
    if query:
        request["query"] = query
    if body is not None:
        request["body"] = body
    response: dict[str, Any] = {}
    if data is not None:
        response["data"] = data
    if total_path:
        response["total_path"] = total_path
    if next_path:
        response["next_path"] = next_path
    payload: dict[str, Any] = {
        "id": id,
        "summary": summary,
        "input": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
        },
        "request": request,
        "response": response,
    }
    if primitive:
        payload["primitive"] = primitive
    return payload


def primitive(
    *,
    kind: str,
    items_path: str,
    id: Any,
    title: Any,
    fields: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": kind,
        "items_path": items_path,
        "id": id,
        "title": title,
        "fields": fields,
    }


def path(value: str) -> dict[str, str]:
    return {"$path": value}


def item(value: str) -> dict[str, str]:
    return {"$path": value}


MANIFESTS = [
    manifest(
        id="openbrewerydb",
        name="Open Brewery DB",
        description="Search and retrieve breweries by name, city, state, and type.",
        homepage="https://www.openbrewerydb.org",
        license="Open Brewery DB terms; verify redistribution rights",
        attribution="Open Brewery DB",
        base_url="https://api.openbrewerydb.org/v1",
        hosts=["api.openbrewerydb.org"],
        capabilities=[
            capability(
                id="breweries.search",
                summary="Search breweries by name.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/breweries/search",
                query={"query": "{query}", "per_page": "{limit}", "page": "{page}"},
                data={"breweries": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="organization",
                    items_path="$",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "description": item("brewery_type"),
                        "website": item("website_url"),
                        "location": item("city"),
                    },
                ),
            ),
            capability(
                id="breweries.get",
                summary="Get one brewery by id.",
                properties={"id": {"type": "string", "minLength": 1}},
                required=["id"],
                path="/breweries/{id}",
                data={"brewery": path("$")},
                primitive=primitive(
                    kind="organization",
                    items_path="$",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "description": item("brewery_type"),
                        "website": item("website_url"),
                        "location": item("city"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="pokeapi",
        name="PokéAPI",
        description="Read Pokémon, types, and ability records from the open Pokéapi.",
        homepage="https://pokeapi.co",
        license="PokéAPI terms; sprites and game content have separate rights",
        attribution="PokéAPI",
        base_url="https://pokeapi.co/api/v2",
        hosts=["pokeapi.co"],
        capabilities=[
            capability(
                id="pokemon.get",
                summary="Get one Pokémon by name or id.",
                properties={"name": {"type": "string", "minLength": 1}},
                required=["name"],
                path="/pokemon/{name}",
                data={"pokemon": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "pokemon",
                        "url": item("sprites.front_default"),
                    },
                ),
            ),
            capability(
                id="types.get",
                summary="Get one Pokémon type by name.",
                properties={"name": {"type": "string", "minLength": 1}},
                required=["name"],
                path="/type/{name}",
                data={"type": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("id"),
                    title=item("name"),
                    fields={"name": item("name"), "entity_type": "pokemon_type"},
                ),
            ),
        ],
    ),
    manifest(
        id="datamuse",
        name="Datamuse",
        description="Find words by meaning, sound, spelling, synonyms, and rhymes.",
        homepage="https://www.datamuse.com/api/",
        license="Datamuse API terms",
        attribution="Datamuse",
        base_url="https://api.datamuse.com",
        hosts=["api.datamuse.com"],
        capabilities=[
            capability(
                id="words.meanings",
                summary="Find words with a similar meaning.",
                properties={
                    "word": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["word"],
                path="/words",
                query={"ml": "{word}", "max": "{limit}"},
                data={"words": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("word"),
                    title=item("word"),
                    fields={"name": item("word"), "entity_type": "word"},
                ),
            ),
            capability(
                id="words.rhymes",
                summary="Find rhyming words.",
                properties={
                    "word": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["word"],
                path="/words",
                query={"rel_rhy": "{word}", "max": "{limit}"},
                data={"words": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("word"),
                    title=item("word"),
                    fields={"name": item("word"), "entity_type": "word"},
                ),
            ),
            capability(
                id="words.suggestions",
                summary="Autocomplete a word prefix.",
                properties={
                    "prefix": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["prefix"],
                path="/sug",
                query={"s": "{prefix}", "max": "{limit}"},
                data={"suggestions": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("word"),
                    title=item("word"),
                    fields={"name": item("word"), "entity_type": "word"},
                ),
            ),
        ],
    ),
    manifest(
        id="dictionaryapi",
        name="Free Dictionary API",
        description="Look up English word definitions, phonetics, and usage examples.",
        homepage="https://dictionaryapi.dev",
        license="Dictionary API terms; source dictionary rights vary",
        attribution="Free Dictionary API",
        base_url="https://api.dictionaryapi.dev/api/v2",
        hosts=["api.dictionaryapi.dev"],
        capabilities=[
            capability(
                id="entries.get",
                summary="Get dictionary entries for an English word.",
                properties={"word": {"type": "string", "minLength": 1}},
                required=["word"],
                path="/entries/en/{word}",
                data={"entries": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("word"),
                    title=item("word"),
                    fields={"name": item("word"), "entity_type": "dictionary_entry"},
                ),
            )
        ],
    ),
    manifest(
        id="nobelprize",
        name="Nobel Prize Archive",
        description="Search Nobel Prizes and laureate biographies.",
        homepage="https://www.nobelprize.org",
        license="Nobel Prize API terms",
        attribution="Nobel Prize Outreach",
        base_url="https://api.nobelprize.org/2.1",
        hosts=["api.nobelprize.org"],
        capabilities=[
            capability(
                id="laureates.search",
                summary="Search Nobel laureates by name or birth country.",
                properties={
                    "name": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                path="/laureates",
                query={"name": "{name}", "limit": "{limit}", "offset": "{offset}"},
                data={"laureates": path("laureates"), "count": path("meta.count")},
                total_path="meta.count",
                primitive=primitive(
                    kind="person",
                    items_path="laureates",
                    id=item("id"),
                    title=item("knownName.en"),
                    fields={
                        "name": item("knownName.en"),
                        "given_name": item("givenName.en"),
                        "family_name": item("familyName.en"),
                    },
                ),
            ),
            capability(
                id="prizes.search",
                summary="Search Nobel Prizes by year and category.",
                properties={
                    "year": {"type": "integer", "minimum": 1900, "maximum": 2100},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                path="/nobelPrizes",
                query={"nobelPrizeYear": "{year}", "limit": "{limit}"},
                data={"prizes": path("nobelPrizes"), "count": path("meta.count")},
                total_path="meta.count",
                primitive=primitive(
                    kind="entity",
                    items_path="nobelPrizes",
                    id=item("id"),
                    title=item("category.en"),
                    fields={
                        "name": item("category.en"),
                        "entity_type": "nobel_prize",
                        "url": item("url"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="spaceflightnews",
        name="Spaceflight News API",
        description="Search spaceflight news articles, blogs, and reports.",
        homepage="https://www.spaceflightnewsapi.net",
        license="Spaceflight News API terms; article rights remain with publishers",
        attribution="The Space Devs",
        base_url="https://api.spaceflightnewsapi.net/v4",
        hosts=["api.spaceflightnewsapi.net"],
        capabilities=[
            capability(
                id="articles.search",
                summary="Search spaceflight news articles.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                required=["query"],
                path="/articles/",
                query={"search": "{query}", "limit": "{limit}", "offset": "{offset}"},
                data={"articles": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="document",
                    items_path="results",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "document_type": "news_article",
                        "summary": item("summary"),
                        "url": item("url"),
                        "published_at": item("published_at"),
                    },
                ),
            ),
            capability(
                id="blogs.search",
                summary="Search spaceflight blog posts.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["query"],
                path="/blogs/",
                query={"search": "{query}", "limit": "{limit}"},
                data={"articles": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="document",
                    items_path="results",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "document_type": "blog_post",
                        "summary": item("summary"),
                        "url": item("url"),
                        "published_at": item("published_at"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="launchlibrary",
        name="Launch Library 2",
        description="Read upcoming and previous rocket launches and spaceflight events.",
        homepage="https://thespacedevs.com",
        license="The Space Devs API terms",
        attribution="The Space Devs",
        base_url="https://ll.thespacedevs.com/2.2.0",
        hosts=["ll.thespacedevs.com"],
        capabilities=[
            capability(
                id="launches.upcoming",
                summary="List upcoming launches.",
                properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                path="/launch/upcoming/",
                query={"limit": "{limit}", "offset": "{offset}"},
                data={"launches": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="event",
                    items_path="results",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "start_at": item("net"),
                        "end_at": item("window_end"),
                        "location": item("pad.location.name"),
                        "organizer": item("launch_service_provider.name"),
                    },
                ),
            ),
            capability(
                id="events.upcoming",
                summary="List upcoming spaceflight events.",
                properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                path="/event/upcoming/",
                query={"limit": "{limit}"},
                data={"events": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="event",
                    items_path="results",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "start_at": item("date"),
                        "location": item("location"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="wheretheiss",
        name="Where the ISS at?",
        description="Read current and historical ISS positions and TLE data.",
        homepage="https://wheretheiss.at",
        license="Where the ISS at? API terms",
        attribution="wheretheiss.at",
        base_url="https://api.wheretheiss.at/v1",
        hosts=["api.wheretheiss.at"],
        capabilities=[
            capability(
                id="satellites.get",
                summary="Get a satellite's current position.",
                properties={
                    "id": {"type": "integer", "minimum": 1, "default": 25544},
                },
                path="/satellites/{id}",
                data={"satellite": path("$")},
                primitive=primitive(
                    kind="observation",
                    items_path="$",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "metric": "satellite_position",
                        "value": path("$"),
                        "observed_at": item("timestamp"),
                    },
                ),
            ),
            capability(
                id="positions.list",
                summary="Get satellite positions at timestamps.",
                properties={
                    "id": {"type": "integer", "minimum": 1, "default": 25544},
                    "timestamps": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 1,
                        "maxItems": 10,
                    },
                },
                required=["timestamps"],
                path="/satellites/{id}/positions",
                query={"timestamps": "{timestamps}"},
                data={"positions": path("$")},
                primitive=primitive(
                    kind="observation",
                    items_path="$",
                    id=item("timestamp"),
                    title=item("name"),
                    fields={
                        "metric": "satellite_position",
                        "value": path("$"),
                        "observed_at": item("timestamp"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="gutendex",
        name="Gutendex (Project Gutenberg)",
        description="Search Project Gutenberg public-domain books and download links.",
        homepage="https://gutendex.com",
        license="Project Gutenberg public-domain terms; verify per-book rights",
        attribution="Project Gutenberg / Gutendex",
        base_url="https://gutendex.com",
        hosts=["gutendex.com"],
        capabilities=[
            capability(
                id="books.search",
                summary="Search Project Gutenberg books.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/books",
                query={"search": "{query}", "page": "{page}"},
                data={"books": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="document",
                    items_path="results",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "document_type": "book",
                        "authors": {"$map": {"items": path("authors"), "field": "name"}},
                    },
                ),
            )
        ],
    ),
    manifest(
        id="openverse",
        name="Openverse",
        description="Search openly licensed audio and images from Openverse.",
        homepage="https://openverse.org",
        license="Per-item CC licenses; Openverse API terms",
        attribution="Openverse / WordPress Foundation",
        base_url="https://api.openverse.org/v1",
        hosts=["api.openverse.org"],
        capabilities=[
            capability(
                id="audio.search",
                summary="Search openly licensed audio.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/audio/",
                query={"q": "{query}", "page_size": "{page_size}", "page": "{page}"},
                data={"results": path("results"), "count": path("result_count")},
                total_path="result_count",
                primitive=primitive(
                    kind="entity",
                    items_path="results",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "name": item("title"),
                        "entity_type": "open_audio",
                        "url": item("url"),
                    },
                ),
            ),
            capability(
                id="images.search",
                summary=(
                    "Find openly licensed images and photographs by topic, with creator, "
                    "credit line, license and the original source page."
                ),
                properties={
                    "query": {"type": "string", "pattern": r"\S"},
                    "category": {
                        "type": "string", "pattern": "^[a-z_]+$", "description": "For example, photograph."
                    },
                    "license": {
                        "type": "string",
                        "enum": ["by", "by-sa", "by-nd", "by-nc", "by-nc-sa", "by-nc-nd", "cc0", "pdm"],
                    },
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/images/",
                query={
                    "q": "{query}", "category": "{category}", "license": "{license}",
                    "page_size": "{page_size}", "page": "{page}",
                },
                data={
                    "results": path("results"),
                    "count": {"$length": path("results")},
                    "total": path("result_count"),
                },
                total_path="result_count",
                next_path={"current": "page", "count": "page_count"},
                primitive=primitive(
                    kind="document",
                    items_path="results",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "document_type": "image",
                        "url": item("foreign_landing_url"),
                        "authors": {"$list": item("creator")},
                        "attributes": {
                            "creator_url": item("creator_url"),
                            "license": item("license"),
                            "license_version": item("license_version"),
                            "license_url": item("license_url"),
                            "attribution": item("attribution"),
                            "source": item("source"),
                            "image_url": item("url"),
                            "width": item("width"),
                            "height": item("height"),
                        },
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="stackexchange",
        name="Stack Exchange",
        description="Read public Stack Overflow questions and answers.",
        homepage="https://stackexchange.com",
        license="CC BY-SA; Stack Exchange API terms",
        attribution="Stack Exchange contributors",
        base_url="https://api.stackexchange.com/2.3",
        hosts=["api.stackexchange.com"],
        capabilities=[
            capability(
                id="questions.search",
                summary="List recent Stack Overflow questions.",
                properties={
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                path="/questions",
                query={
                    "order": "desc",
                    "sort": "activity",
                    "site": "stackoverflow",
                    "pagesize": "{limit}",
                    "page": "{page}",
                },
                data={"questions": path("items"), "count": {"$length": path("items")}},
                primitive=primitive(
                    kind="discussion",
                    items_path="items",
                    id=item("question_id"),
                    title=item("title"),
                    fields={
                        "author": item("owner.display_name"),
                        "score": item("score"),
                        "comment_count": item("answer_count"),
                        "url": item("link"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="github",
        name="GitHub",
        description="Read public repositories, software releases and users from GitHub.",
        homepage="https://github.com",
        license="GitHub terms; repository licenses vary",
        attribution="GitHub",
        base_url="https://api.github.com",
        hosts=["api.github.com"],
        auth={
            "env": "PERGAMON_GITHUB_TOKEN",
            "in": "header",
            "name": "Authorization",
            "prefix": "Bearer ",
            "required": False,
        },
        capabilities=[
            capability(
                id="repos.get",
                summary="Get one public repository.",
                properties={
                    "owner": {"type": "string", "minLength": 1},
                    "repo": {"type": "string", "minLength": 1},
                },
                required=["owner", "repo"],
                path="/repos/{owner}/{repo}",
                data={"repository": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("id"),
                    title=item("full_name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "repository",
                        "url": item("html_url"),
                        "summary": item("description"),
                        "labels": item("topics"),
                        "attributes": {
                            "stargazers_count": item("stargazers_count"),
                            "forks_count": item("forks_count"),
                            "open_issues_count": item("open_issues_count"),
                            "language": item("language"),
                            "default_branch": item("default_branch"),
                            "archived": item("archived"),
                            "license_spdx": item("license.spdx_id"),
                            "created_at": item("created_at"),
                            "pushed_at": item("pushed_at"),
                        },
                    },
                ),
            ),
            capability(
                id="users.get",
                summary="Get one public GitHub user.",
                properties={"username": {"type": "string", "minLength": 1}},
                required=["username"],
                path="/users/{username}",
                data={"user": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("id"),
                    title=item("login"),
                    fields={
                        "name": item("login"),
                        "entity_type": "github_user",
                        "url": item("html_url"),
                        "summary": item("bio"),
                    },
                ),
            ),
            capability(
                id="releases.latest",
                summary=(
                    "Read a GitHub project's latest published release with version tag, "
                    "publication date and release notes. Excludes drafts and prereleases."
                ),
                properties={
                    "owner": {"type": "string", "pattern": "^[a-zA-Z0-9_-]+$"},
                    "repo": {"type": "string", "pattern": "^[.]*[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$"},
                },
                required=["owner", "repo"],
                path="/repos/{owner}/{repo}/releases/latest",
                data={"release": path("$")},
                primitive=primitive(
                    kind="document",
                    items_path="$",
                    id=item("id"),
                    title=item("tag_name"),
                    fields={
                        "document_type": "software_release",
                        "url": item("html_url"),
                        "content": item("body"),
                        "published_at": item("published_at"),
                        "attributes": {
                            "release_name": item("name"),
                            "tag_name": item("tag_name"),
                        },
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="npmjs",
        name="npm",
        description="Search the npm package registry and retrieve package metadata.",
        homepage="https://www.npmjs.com",
        license="npm terms; package licenses vary",
        attribution="npm",
        base_url="https://registry.npmjs.org",
        hosts=["registry.npmjs.org"],
        capabilities=[
            capability(
                id="packages.get",
                summary="Get one npm package by name.",
                properties={"package": {"type": "string", "minLength": 1}},
                required=["package"],
                path="/{package}/latest",
                data={"package": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("name"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "npm_package",
                        "url": item("homepage"),
                        "summary": item("description"),
                        "labels": item("keywords"),
                    },
                ),
            ),
            capability(
                id="packages.search",
                summary="Search npm packages.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                required=["query"],
                path="/-/v1/search",
                query={"text": "{query}", "size": "{limit}", "from": "{offset}"},
                data={"packages": path("objects"), "count": path("total")},
                total_path="total",
                primitive=primitive(
                    kind="entity",
                    items_path="objects",
                    id=item("package.name"),
                    title=item("package.name"),
                    fields={
                        "name": item("package.name"),
                        "entity_type": "npm_package",
                        "url": item("package.links.npm"),
                        "summary": item("package.description"),
                        "labels": item("package.keywords"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="pypi",
        name="PyPI",
        description="Read Python package metadata from the Python Package Index.",
        homepage="https://pypi.org",
        license="PyPI terms; package licenses vary",
        attribution="Python Package Index",
        base_url="https://pypi.org/pypi",
        hosts=["pypi.org"],
        capabilities=[
            capability(
                id="packages.get",
                summary="Get one PyPI package by project name.",
                properties={"project": {"type": "string", "minLength": 1}},
                required=["project"],
                path="/{project}/json",
                data={"package": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("info.name"),
                    title=item("info.name"),
                    fields={
                        "name": item("info.name"),
                        "entity_type": "pypi_package",
                        "url": item("info.home_page"),
                        "summary": item("info.summary"),
                        "labels": {"$list": item("info.keywords")},
                        "attributes": {
                            "version": item("info.version"),
                            "requires_python": item("info.requires_python"),
                            "license_expression": item("info.license_expression"),
                        },
                    },
                ),
            ),
            capability(
                id="releases.get",
                summary=(
                    "Get metadata and distribution files for one PyPI project version. "
                    "Use the PyPI release feed to find recent versions."
                ),
                properties={
                    "project": {
                        "type": "string",
                        "pattern": r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$",
                    },
                    "version": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._!+-]*$"},
                },
                required=["project", "version"],
                path="/{project}/{version}/json",
                data={"release": path("$")},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("info.release_url"),
                    title={"$concat": [item("info.name"), " ", item("info.version")]},
                    fields={
                        "name": item("info.name"),
                        "entity_type": "pypi_release",
                        "url": item("info.release_url"),
                        "summary": item("info.summary"),
                        "attributes": {
                            "version": item("info.version"),
                            "requires_python": item("info.requires_python"),
                            "license_expression": item("info.license_expression"),
                            "yanked": item("info.yanked"),
                        },
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="crates",
        name="crates.io",
        description="Search Rust crates and retrieve crate metadata.",
        homepage="https://crates.io",
        license="crates.io terms; crate licenses vary",
        attribution="crates.io",
        base_url="https://crates.io/api/v1",
        hosts=["crates.io"],
        capabilities=[
            capability(
                id="crates.search",
                summary="Search Rust crates.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/crates",
                query={"q": "{query}", "per_page": "{limit}", "page": "{page}"},
                data={"crates": path("crates"), "count": path("meta.total")},
                total_path="meta.total",
                primitive=primitive(
                    kind="entity",
                    items_path="crates",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "crate",
                        "url": item("homepage"),
                        "summary": item("description"),
                    },
                ),
            ),
            capability(
                id="crates.get",
                summary="Get one Rust crate by name.",
                properties={"crate": {"type": "string", "minLength": 1}},
                required=["crate"],
                path="/crates/{crate}",
                data={"crate": path("crate")},
                primitive=primitive(
                    kind="entity",
                    items_path="crate",
                    id=item("id"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "crate",
                        "url": item("homepage"),
                        "summary": item("description"),
                    },
                ),
            ),
        ],
    ),
    manifest(
        id="maven",
        name="Maven Central",
        description="Search Maven Central Java/JVM artifacts.",
        homepage="https://central.sonatype.com",
        license="Maven Central terms; artifact licenses vary",
        attribution="Maven Central / Sonatype",
        base_url="https://central.sonatype.com",
        hosts=["central.sonatype.com"],
        capabilities=[
            capability(
                id="artifacts.search",
                summary="Search Maven Central artifacts.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["query"],
                path="/solrsearch/select",
                query={"q": "{query}", "rows": "{limit}", "wt": "json"},
                data={"artifacts": path("response.docs"), "count": path("response.numFound")},
                total_path="response.numFound",
                primitive=primitive(
                    kind="entity",
                    items_path="response.docs",
                    id=item("id"),
                    title=item("id"),
                    fields={
                        "name": item("a"),
                        "entity_type": "maven_artifact",
                        "labels": {"$list": item("g")},
                    },
                ),
            )
        ],
    ),
    manifest(
        id="nuget",
        name="NuGet",
        description="Search the NuGet .NET package registry.",
        homepage="https://www.nuget.org",
        license="NuGet terms; package licenses vary",
        attribution="NuGet",
        base_url="https://azuresearch-usnc.nuget.org",
        hosts=["azuresearch-usnc.nuget.org"],
        capabilities=[
            capability(
                id="packages.search",
                summary="Search NuGet packages.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                required=["query"],
                path="/query",
                query={
                    "q": "{query}",
                    "take": "{limit}",
                    "skip": "{offset}",
                    "prerelease": "false",
                },
                data={"packages": path("data"), "count": path("totalHits")},
                total_path="totalHits",
                primitive=primitive(
                    kind="entity",
                    items_path="data",
                    id=item("id"),
                    title=item("id"),
                    fields={
                        "name": item("id"),
                        "entity_type": "nuget_package",
                        "url": item("projectUrl"),
                        "summary": item("description"),
                        "labels": item("tags"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="packagist",
        name="Packagist",
        description="Search PHP packages and retrieve Packagist metadata.",
        homepage="https://packagist.org",
        license="Packagist terms; package licenses vary",
        attribution="Packagist",
        base_url="https://packagist.org",
        hosts=["packagist.org"],
        capabilities=[
            capability(
                id="packages.search",
                summary="Search Packagist packages.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["query"],
                path="/search.json",
                query={"q": "{query}", "per_page": "{limit}"},
                data={"packages": path("results"), "count": path("total")},
                total_path="total",
                primitive=primitive(
                    kind="entity",
                    items_path="results",
                    id=item("name"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "packagist_package",
                        "url": item("url"),
                        "summary": item("description"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="rubygems",
        name="RubyGems",
        description="Search Ruby gems and retrieve package metadata.",
        homepage="https://rubygems.org",
        license="RubyGems terms; gem licenses vary",
        attribution="RubyGems",
        base_url="https://rubygems.org/api/v1",
        hosts=["rubygems.org"],
        capabilities=[
            capability(
                id="gems.search",
                summary="Search Ruby gems.",
                properties={"query": {"type": "string", "minLength": 1}},
                required=["query"],
                path="/search.json",
                query={"query": "{query}"},
                data={"gems": path("$"), "count": {"$length": path("$")}},
                primitive=primitive(
                    kind="entity",
                    items_path="$",
                    id=item("name"),
                    title=item("name"),
                    fields={
                        "name": item("name"),
                        "entity_type": "ruby_gem",
                        "url": item("project_uri"),
                        "summary": item("info"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="openstates",
        name="Open States",
        description="Search U.S. state legislation and bill records.",
        homepage="https://openstates.org",
        license="Open States terms; source legislature terms vary",
        attribution="Open States",
        base_url="https://v3.openstates.org",
        hosts=["v3.openstates.org"],
        auth={
            "env": "PERGAMON_OPENSTATES_API_KEY",
            "in": "header",
            "name": "X-API-KEY",
            "required": True,
        },
        capabilities=[
            capability(
                id="bills.search",
                summary="Search state bills by jurisdiction and text.",
                properties={
                    "jurisdiction": {"type": "string", "minLength": 2},
                    "query": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                required=["jurisdiction", "query"],
                path="/bills",
                query={"jurisdiction": "{jurisdiction}", "q": "{query}", "per_page": "{limit}"},
                data={"bills": path("results"), "count": path("pagination.total_items")},
                total_path="pagination.total_items",
                primitive=primitive(
                    kind="document",
                    items_path="results",
                    id=item("id"),
                    title=item("title"),
                    fields={
                        "document_type": "bill",
                        "authors": {"$map": {"items": path("sponsors"), "field": "name"}},
                        "url": item("openstates_url"),
                        "published_at": item("first_action_date"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="courtlistener",
        name="CourtListener",
        description="Search U.S. court opinions and dockets from CourtListener.",
        homepage="https://www.courtlistener.com",
        license="CourtListener terms; court records are public",
        attribution="Free Law Project / CourtListener",
        base_url="https://www.courtlistener.com/api/rest/v4",
        hosts=["www.courtlistener.com"],
        auth={
            "env": "PERGAMON_COURTLISTENER_TOKEN",
            "in": "header",
            "name": "Authorization",
            "prefix": "Token ",
            "required": True,
        },
        capabilities=[
            capability(
                id="opinions.search",
                summary="Search court opinions.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/search/",
                query={"q": "{query}", "type": "o", "page": "{page}"},
                data={"opinions": path("results"), "count": path("count")},
                total_path="count",
                primitive=primitive(
                    kind="document",
                    items_path="results",
                    id=item("id"),
                    title=item("caseName"),
                    fields={
                        "document_type": "court_opinion",
                        "url": item("absolute_url"),
                        "summary": item("snippet"),
                        "published_at": item("dateFiled"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="nasaimages",
        name="NASA Image and Video Library",
        description="Search NASA mission images, video, and audio.",
        homepage="https://images.nasa.gov",
        license="NASA media usage guidelines; third-party content may differ",
        attribution="NASA",
        base_url="https://images-api.nasa.gov",
        hosts=["images-api.nasa.gov"],
        capabilities=[
            capability(
                id="media.search",
                summary="Search NASA media assets.",
                properties={
                    "query": {"type": "string", "minLength": 1},
                    "media_type": {
                        "type": "string",
                        "enum": ["image", "video", "audio"],
                        "default": "image",
                    },
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                },
                required=["query"],
                path="/search",
                query={"q": "{query}", "media_type": "{media_type}", "page": "{page}"},
                data={
                    "items": path("collection.items"),
                    "total": path("collection.metadata.total_hits"),
                },
                total_path="collection.metadata.total_hits",
                primitive=primitive(
                    kind="document",
                    items_path="collection.items",
                    id=item("data.0.nasa_id"),
                    title=item("data.0.title"),
                    fields={
                        "document_type": item("data.0.media_type"),
                        "summary": item("data.0.description"),
                        "url": item("href"),
                        "published_at": item("data.0.date_created"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="usgs",
        name="USGS Earthquake Catalog",
        description="Search the USGS earthquake catalog in GeoJSON format.",
        homepage="https://earthquake.usgs.gov",
        license="U.S. Government public data; USGS terms apply",
        attribution="U.S. Geological Survey",
        base_url="https://earthquake.usgs.gov",
        hosts=["earthquake.usgs.gov"],
        capabilities=[
            capability(
                id="earthquakes.search",
                summary="Search earthquakes by time and magnitude.",
                properties={
                    "start_time": {"type": "string", "minLength": 4},
                    "end_time": {"type": "string", "minLength": 4},
                    "min_magnitude": {"type": "number", "minimum": 0, "maximum": 10},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                path="/fdsnws/event/1/query",
                query={
                    "format": "geojson",
                    "starttime": "{start_time}",
                    "endtime": "{end_time}",
                    "minmagnitude": "{min_magnitude}",
                    "limit": "{limit}",
                },
                data={"earthquakes": path("features"), "count": path("metadata.count")},
                total_path="metadata.count",
                primitive=primitive(
                    kind="event",
                    items_path="features",
                    id=item("id"),
                    title=item("properties.title"),
                    fields={
                        "name": item("properties.place"),
                        "location": item("properties.place"),
                    },
                ),
            )
        ],
    ),
    manifest(
        id="nws",
        name="National Weather Service",
        description="Read active U.S. weather alerts from api.weather.gov.",
        homepage="https://www.weather.gov",
        license="U.S. Government public data; NWS terms apply",
        attribution="NOAA / National Weather Service",
        base_url="https://api.weather.gov",
        hosts=["api.weather.gov"],
        capabilities=[
            capability(
                id="alerts.active",
                summary="List active weather alerts by area or event.",
                properties={
                    "area": {"type": "string", "pattern": "^[A-Za-z]{2}$"},
                    "event": {"type": "string", "minLength": 1},
                },
                path="/alerts/active",
                query={"area": "{area}", "event": "{event}"},
                data={"alerts": path("features"), "count": {"$length": path("features")}},
                primitive=primitive(
                    kind="event",
                    items_path="features",
                    id=item("properties.id"),
                    title=item("properties.headline"),
                    fields={
                        "name": item("properties.event"),
                        "start_at": item("properties.onset"),
                        "end_at": item("properties.ends"),
                        "location": item("properties.areaDesc"),
                        "organizer": item("properties.senderName"),
                    },
                ),
            )
        ],
    ),
]


CACHE_TTL = {
    "pokeapi": 86400,
    "datamuse": 86400,
    "dictionaryapi": 86400,
    "nobelprize": 86400,
    "spaceflightnews": 900,
    "launchlibrary": 300,
    "wheretheiss": 30,
    "gutendex": 86400,
    "openverse": 3600,
    "stackexchange": 300,
    "github": 300,
    "npmjs": 3600,
    "pypi": 3600,
    "crates": 3600,
    "maven": 3600,
    "nuget": 3600,
    "packagist": 3600,
    "rubygems": 3600,
    "openstates": 900,
    "courtlistener": 900,
    "nasaimages": 86400,
    "usgs": 300,
    "nws": 60,
    "openbrewerydb": 3600,
}
TIMEOUT = {
    "gutendex": 60,
    "wheretheiss": 45,
    "spaceflightnews": 30,
    "launchlibrary": 30,
    "nasaimages": 30,
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for payload in MANIFESTS:
        if payload["id"] in CACHE_TTL:
            payload["cache_ttl_seconds"] = CACHE_TTL[payload["id"]]
        if payload["id"] in TIMEOUT:
            payload["timeout_seconds"] = TIMEOUT[payload["id"]]
        target = OUT / f"{payload['id']}.json"
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    print(f"Wrote {len(MANIFESTS)} manifests to {OUT}")


if __name__ == "__main__":
    main()
