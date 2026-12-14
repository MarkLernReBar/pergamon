"""Route package-metadata and public-entertainment questions to registered calls."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue

from pergamon.intents import Route, call
from pergamon.research import RecordCall

if TYPE_CHECKING:
    from pergamon.questions import Row
    from pergamon.run import Pick, Run

# This domain must not absorb papers, books, artwork, banking, jobs or cyber requests.
_SECURITY = re.compile(
    r"\b(?:cves?|vulnerab\w*|malware|exploit\w*|cyber\w*|ransomware|phishing|"
    r"penetration\s+test\w*|pentest\w*|threat\s+actor|zero[- ]day|attack\s+surface)\b",
    re.I,
)
_ACADEMIC = re.compile(
    r"\b(?:preprints?|arxiv|doi|journal|peer[- ]reviewed|manuscripts?|citations?|"
    r"scholarly|literature\s+review)\b"
    r"|\b(?:find|search|show|list|read|locate|look\s+up)\b[^.?!]{0,40}"
    r"\b(?:papers?|articles?)\b"
    r"|\b(?:paper|article)\s+(?:about|on|by|from)\b",
    re.I,
)
_BOOKS = re.compile(r"\b(?:books?|novels?|poems?|poetry|ebooks?|e-books?|audiobooks?)\b", re.I)
_ART = re.compile(
    r"\b(?:artworks?|paintings?|sculptures?|museums?|galleries|canvas|portraits?)\b", re.I
)
_JOBS = re.compile(
    r"\b(?:jobs?|hiring|vacanc\w*|salar\w*|recruit\w*|applicants?|postal\s+codes?|"
    r"zip\s+codes?|bank\s+branch\w*|branch\s+banking)\b",
    re.I,
)
_LOGISTICS = re.compile(
    r"\b(?:track(?:ing)?|shipments?|delivery|deliveries|couriers?|parcels?|postage|"
    r"holidays?|vacations?|hotels?|flights?|tours?)\b",
    re.I,
)

_QUOTES = "\"'`“”‘’"
_QUOTED = re.compile(rf"(?<!\w)[{_QUOTES}]([^{_QUOTES}\n]{{1,120}})[{_QUOTES}]")
_SCOPED = re.compile(r"(?<![\w@])(?P<name>@[\w.-]+/[\w.-]+)")
_COORDINATE = re.compile(
    r"(?<![\w.])(?P<name>[A-Za-z_][\w.-]*:[A-Za-z_][\w.-]*)(?=[\s.,;:!?)]|$)"
)
_NAME = r"[@\w][\w@./:+-]{0,79}"

_COUNT = re.compile(
    r"\b(?:top|first|best|latest|which|what|show|list|give|return)\s+(?:me\s+)?(\d{1,3})\b"
    r"|\b(\d{1,3})\s+(?:[\w.-]+\s+){0,2}(?:results?|records?|packages?|libraries|"
    r"crates?|gems?|shows?|series|teams?|artists?|bands?|albums?|songs?|tracks?|"
    r"films?|movies?|matches?|fixtures?)\b",
    re.I,
)
_COUNT_WORDS = (("half a dozen", 6), ("a couple", 2), ("dozen", 12), ("couple", 2))


def _limit(question: str) -> int | None:
    match = _COUNT.search(question)
    found = int(match.group(1) or match.group(2)) if match else None
    if found is None:
        folded = question.casefold()
        found = next((n for word, n in _COUNT_WORDS if word in folded), None)
    return min(found, 200) if found else None


def _route(calls: list[RecordCall], scope: str, **fields: object) -> Route:
    present = {key: value for key, value in fields.items() if value is not None}
    return Route(calls=calls, scope=scope, **present)


# --------------------------------------------------------------------------- packages

_SOURCES: dict[str, tuple[str, str | None, str, str | None, int, str]] = {
    "python": ("pypi", "packages.get", "project", None, 0, "PyPI package metadata"),
    "node": ("npmjs", "packages.get", "package", "packages.search", 100, "npm package metadata"),
    "rust": ("crates", "crates.get", "crate", "crates.search", 100, "crates.io crate metadata"),
    "ruby": ("rubygems", None, "", "gems.search", 0, "RubyGems gem metadata"),
    "php": ("packagist", None, "", "packages.search", 100, "Packagist package metadata"),
    "dotnet": ("nuget", None, "", "packages.search", 100, "NuGet package metadata"),
    "java": ("maven", None, "", "artifacts.search", 100, "Maven Central artifact metadata"),
}
_ECOSYSTEMS = (
    (r"\b(?:pypi|pip|python)\b", "python"),
    (r"\b(?:npm|node(?:\.js)?|javascript|typescript|js)\b", "node"),
    (r"\b(?:crates?\.io|cargo|rust|rustlang|crates?)\b", "rust"),
    (r"\b(?:rubygems|bundler|ruby|gems?)\b", "ruby"),
    (r"\b(?:packagist|composer|php)\b", "php"),
    (r"(?:^|[^\w])\.net\b|\b(?:asp\.net|dotnet|nuget|c#|csharp)\b", "dotnet"),
    (r"\b(?:maven|gradle|java|kotlin|scala)\b", "java"),
)
_PACKAGE_NOUN = re.compile(
    r"(?:^|\s)(?:packages?|libraries|library|modules?|crates?|gems?|dependencies|"
    r"dependency|artifacts?|sdks?|frameworks?|plugins?|addons?)\b"
)
_METADATA = re.compile(
    r"\b(?:licen[cs]es?|versions?|homepages?|home\s+pages?|websites?|sites?|urls?|"
    r"address(?:es)?|links?|pages?|repository|repos?|source\s+code|purposes?|"
    r"descriptions?|summar(?:y|ies)|titles?|names?|maintain(?:ed|er)?|latest|"
    r"changelogs?|documentation|downloads?|published|what\s+does\s+\S+\s+do|"
    r"describes?|describe|listed|records?)\b",
    re.I,
)
_INSTALL = re.compile(
    r"\b(?:pip|npm|cargo|gem|composer|dotnet|nuget|mvn|maven|gradle)\s+(?:install|add|i)\b",
    re.I,
)
_DISCOVERY = re.compile(
    r"\b(?:find|search|discover|list|show|recommend|browse)\b[^.?!]{0,60}"
    r"\b(?:packages?|libraries|crates?|gems?|modules?)\b"
    r"|\b(?:which|what)\b[^.?!]{0,40}\b(?:packages?|libraries|crates?|gems?)\b",
    re.I,
)
_REGISTRY = re.compile(r"\b(?:pypi|npm|crates\.io|rubygems|packagist|nuget|maven)\b", re.I)
_TOPICAL = re.compile(
    r"\b(?:packages?|libraries|library|crates?|gems?|modules?|module|sdks?|sdk)\s+"
    r"(?:for|about|that|which|related\s+to|dealing\s+with|to|help\s+with|helps\s+with|"
    r"handles?|supports?|provides?|offers?|lists?|works?\s+with|used\s+for|useful\s+for)"
    r"\s+(?P<query>[^?.!]{2,120})",
    re.I,
)
_NAME_FRAMES = (
    re.compile(
        rf"\b(?:pypi|npm|crates\.io)\b.{{0,30}}?\b(?:for|about|of)\s+(?:the\s+)?"
        rf"(?P<name>{_NAME})\s+project\b", re.I
    ),
    re.compile(
        rf"\b(?:packages?|libraries|library|modules?|crates?|gems?|dependencies?|artifacts?|"
        rf"sdks?|frameworks?|plugins?|addons?)\s+(?:called\s+|named\s+|titled\s+)?"
        rf"(?:the\s+)?(?P<name>{_NAME})",
        re.I,
    ),
    re.compile(
        rf"(?<!\w)(?P<name>{_NAME})\s+(?:(?:npm|pypi|crates(?:\.io)?|rubygems|packagist|"
        rf"nuget|maven|python|node(?:\.js)?|rust|ruby|php|java|\.net)\s+)?"
        r"(?:packages?|libraries|library|modules?|crates?|gems?|dependencies?|artifacts?|"
        r"sdks?|frameworks?|plugins?|addons?)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:licen[cs]es?|versions?|homepages?|home\s+pages?|websites?|sites?|urls?|"
        r"address(?:es)?|links?|pages?|repository|repos?|source\s+code|purposes?|"
        r"descriptions?|summar(?:y|ies)|titles?)\s+(?:of|for|does|is)\s+"
        rf"(?:the\s+)?(?P<name>{_NAME})",
        re.I,
    ),
    re.compile(
        rf"(?:\b(?:on|from|at)\s+(?:npm|pypi|crates\.io|rubygems|packagist|nuget|maven)\s+"
        rf"(?:package\s+|gem\s+|crate\s+)?|\b(?:npm|pypi|crates\.io|rubygems|packagist|"
        rf"nuget|maven)\s+(?:project|package|gem|crate|artifact)\s+)"
        rf"(?:called\s+|named\s+)?(?P<name>{_NAME})",
        re.I,
    ),
    re.compile(
        rf"(?<!\w)(?P<name>{_NAME})\s+(?:on|from|at)\s+"
        r"(?:npm|pypi|crates\.io|rubygems|packagist|nuget|maven)\b",
        re.I,
    ),
    re.compile(
        rf"\b(?:python|node(?:\.js)?|rust|ruby|php|java|\.net)\b['’]s\s+(?P<name>{_NAME})",
        re.I,
    ),
)
_INSTALL_TARGET = re.compile(
    r"\b(?:pip[23]?|uv|npm|yarn|pnpm|bun|cargo|gem|composer|dotnet|nuget|mvn|maven|gradle)"
    rf"\s+(?:install|add|get|i)\s+(?:-{{1,2}}[\w-]+\s+)*(?P<name>{_NAME})",
    re.I,
)
_NAMED = re.compile(rf"\b(?:called|named|titled)\s+(?:the\s+)?(?P<name>{_NAME})", re.I)
_PROPER = re.compile(r"(?<![\w.+-])(?P<name>[A-Z][A-Za-z0-9._+-]{1,40})(?![\w.+-])")
_PROPER_TAIL = re.compile(
    r"\s+(?:[\w.+-]+\s+){0,3}(?:packages?|libraries|library|modules?|crates?|gems?|"
    r"artifacts?|sdks?|frameworks?|plugins?|addons?)\b",
    re.I,
)
_VENDOR = re.compile(
    r"(?<![\w])(?P<vendor>[A-Z][A-Za-z0-9&.+-]{1,30})['’]s\s+"
    r"(?:the\s+)?(?P<name>[A-Z][A-Za-z0-9._+-]{1,40})"
)
_FORMATS = frozenset(
    "json xml csv html http https api sql yaml toml rest url uri cli ui sdk jsonl graphql "
    "markdown pdf".split()
)
_VENDOR_STOP = frozenset(
    "a an the this that these those it its my our your their his her one two first last next "
    "some any all each every no not".split()
)
_NAME_STOP = frozenset(
    "a an the this that it its my your our their what which who how why when where is are "
    "was were do does did for from on in at by with to of and or package packages library "
    "libraries module modules crate crates gem gems dependency dependencies artifact "
    "artifacts sdk sdks framework frameworks plugin plugins addon addons python pypi pip "
    "node npm javascript typescript rust cargo ruby rubygems bundler php composer packagist "
    "nuget maven java dotnet net license licence version homepage website site url uri link "
    "page repository repo source purpose description summary title name latest current "
    "software project install using use users developers called named titled best top good "
    "popular available help helps provide provides offer offers handle handles support "
    "supports work works make makes get gets manage manages implement implements parse "
    "parses allow allows enable enables include includes exist exists recommended designed "
    "intended built used run runs list lists show shows search find recommend browse about "
    "related index record records entry entries catalog catalogue registry directory "
    "result results first second third more most less least many few several particular "
    "specific certain another other same different various declare declared define defines "
    "release releases crates.io "
    "specify specifies got bill bills "
    "give gives describe describes carry carries point points reach reaches rely relies "
    "turn turns pull pulls fuse fuses join joins combine combines merge merges form forms "
    "take takes contain contains hold holds return returns write writes read reads print "
    "prints focus focuses power powers web serialization foundational minimalist "
    "unopinionated utility "
    "single full stack build coordinate short long well known famous official common brand "
    "branded itself one-time numeric array scientists server side central free open".split()
)


class PackageRoute(Route):
    """A package lookup that also declares its post-retrieval selection rule.

    ``selection="coordinate"`` means the caller must run :func:`collect`
    instead of the generic first-record lookup: a versioned or vendor-scoped
    catalogue returns several records for one package, so collect keeps one
    row per coordinate (``group:artifact`` or ``vendor/package``), honours
    ``vendor`` when the question names the publisher, and marks remaining
    alternatives as candidates. ``selection="brand"`` prefers the package
    whose one-line description carries the queried brand when the exact-name
    hit is a third-party reuse of that brand. ``collect`` performs its own
    reads and returns rows. Dispatch it before the generic lookup for every
    ``PackageRoute`` whose ``selection`` is not ``None``.
    """

    selection: Literal["coordinate", "brand"] | None = None
    vendor: str | None = None


def _clean(value: str) -> str:
    return value.strip().strip(_QUOTES).strip(" .,;:!?)]}").strip()


def _name(value: str) -> str | None:
    name = _clean(value)
    name = name.removesuffix("'s").removesuffix("’s")
    if (
        not 2 <= len(name) <= 80
        or not re.search(r"\w", name)
        or name.isdigit()
        or name.casefold() in _NAME_STOP
        or name.casefold() in _FORMATS
    ):
        return None
    if name.startswith("@") and "/" not in name:
        return None
    return name


def _identifier(value: str) -> bool:
    """A token shaped like a software identifier, not an ordinary word."""
    return bool(re.search(r"[._/:@+\-]|\d|[a-z][A-Z]", value))


def _ecosystems(question: str) -> list[str]:
    found = [
        (match.start(), eco)
        for pattern, eco in _ECOSYSTEMS
        if (match := re.search(pattern, question, re.I))
    ]
    return list(dict.fromkeys(eco for _, eco in sorted(found)))


def _quoted_name(question: str) -> str | None:
    for quotation in _QUOTED.finditer(question):
        value = _clean(quotation.group(1))
        if " " in value or not (name := _name(value)):
            continue
        before = question[: quotation.start()]
        after = question[quotation.end() :]
        attached = re.search(
            r"(?:packages?|libraries|library|crates?|gems?|artifacts?|modules?|sdks?|"
            r"frameworks?|plugins?)\s+(?:called\s+|named\s+|titled\s+)?"
            r"(?:the\s+)?$",
            before,
            re.I,
        )
        if (
            attached
            or _identifier(name)
            or re.match(
                r"\s+(?:(?:rust|python|node(?:\.js)?|php|java|ruby|\.net)\s+)?"
                r"(?:package|crate|gem|library|artifact|module|sdk)\b",
                after,
                re.I,
            )
        ):
            return name
    return None


def _proper_name(question: str) -> str | None:
    for match in _PROPER.finditer(question):
        value = _name(match.group("name"))
        if not value or value.casefold() in _FORMATS or value.casefold() in _VENDOR_STOP:
            continue
        prefix = question[: match.start()].rstrip()
        if not prefix or prefix[-1] in ".!?\n\"'`“”‘’":
            continue
        if any(re.search(pattern, value, re.I) for pattern, _ in _ECOSYSTEMS):
            continue
        if _PROPER_TAIL.match(question[match.end() :]) and not _abbreviation(value):
            return value
    return None


# Grammatical connectives and other function words are closed classes: they can
# never be the identifier a request names, so a token from one of them in a name
# slot is prose in that position, not a name.
_CONNECTIVE = frozenset(
    "a an the this that these those it its they them their theirs there here he him what "
    "she her hers we us our ours you your yours me my mine who whom whose which when where "
    "why how and or but nor yet so if then than because since while whilst until unless "
    "though although whether as before after during about above across against along amid "
    "among around at behind below beneath beside besides between beyond by down from in "
    "inside into like near of off on onto out outside over past per through throughout till "
    "to toward towards under underneath up upon via with within without versus vs is are was "
    "were be been being am do does did done have has had having can could may might must "
    "shall should will would also just very more most less least such same other another "
    "each every all any both either neither no not only own once again ever never always "
    "often sometimes usually typically generally commonly still already even too rather "
    "quite almost much many few several some one two three first second next last".split()
)


def _prose(value: str) -> bool:
    """Whether a bare lowercase word is sentence wording instead of a literal name."""
    return value[:1].islower() and value.casefold() in _CONNECTIVE


def _abbreviation(value: str) -> bool:
    """Whether a short all-caps token is a technology acronym, not an identifier.

    "ES modules", "JWT tokens" and "UI components" name a technology in front of
    a category noun; a registry identifier is written as a word, a dotted or
    scoped name, or a brand with mixed case.
    """
    return value.isupper() and len(value) <= 3 and not _identifier(value)


_ASKS_WHICH = re.compile(
    r"\b(?:which|what)\s+(?:[\w.#+-]+\s+)?"
    r"(?:projects?|packages?|libraries|library|modules?|crates?|gems?|artifacts?|sdks?)\s+$",
    re.I,
)


_VERSION = r"v?\d+(?:\.\d+)+(?:[.-]?(?:a|b|c|rc|alpha|beta|dev|post)\d*)?"
_RELEASE_FRAMES = (
    # "release 2.5.0 of pydantic", "version 2.5.0 for pydantic"
    re.compile(
        rf"\b(?:release|version|v)\s+(?P<version>{_VERSION})\s+(?:of|for)\s+(?:the\s+)?"
        rf"(?P<name>{_NAME})",
        re.I,
    ),
    # "pydantic==2.5.0", "pydantic version 2.5.0", "pydantic 2.5.0 release"
    re.compile(
        rf"(?<![\w.])(?P<name>[A-Za-z0-9][\w.-]{{1,79}})\s*(?:==|\s+(?:release\s+|version\s+)?)"
        rf"(?P<version>{_VERSION})\b",
        re.I,
    ),
    re.compile(
        rf"(?<![\w.])(?P<name>[A-Za-z0-9][\w.-]{{1,79}})['’]s\s+(?:release\s+|version\s+)?"
        rf"(?P<version>{_VERSION})\b",
        re.I,
    ),
)


def _release(question: str) -> tuple[str, str] | None:
    """The project and the exact version a question asks about, when it states both."""
    for frame in _RELEASE_FRAMES:
        for match in frame.finditer(question):
            name = _name(match.group("name"))
            if name and not _prose(name) and not _abbreviation(name):
                return name, match.group("version").lstrip("vV")
    return None


def _explicit_name(question: str) -> str | None:
    """A project the question names itself, never a broad descriptive clue."""
    if release := _release(question):
        return release[0]
    for pattern in (_INSTALL_TARGET, _SCOPED, _COORDINATE, _VENDOR, _NAMED):
        if (match := pattern.search(question)) and (name := _name(match.group("name"))):
            return name
    if name := _quoted_name(question):
        return name
    if name := _proper_name(question):
        return name
    for pattern in _NAME_FRAMES:
        for match in pattern.finditer(question):
            name = _name(match.group("name"))
            if _ASKS_WHICH.search(question[: match.start("name")]):
                # The first word after "which package" usually describes what it does.
                continue
            if (
                name
                and not (
                    not _identifier(name)
                    and re.match(r"\s+as\s+(?:an?|the)\b", question[match.end("name") :], re.I)
                )
                # "is a validation library for ..." describes the kind of project; an
                # indefinite article introduces a description, not a registry name.
                and not (
                    not _identifier(name)
                    and re.search(
                        r"\b(?:a|an)\s+(?:[\w-]+\s+){0,2}$", question[: match.start("name")], re.I
                    )
                )
                and name.casefold() not in _VENDOR_STOP
                and not _prose(name)
                and not _abbreviation(name)
            ):
                return name
    return None


def _vendor_near(question: str, name: str) -> str | None:
    """The publisher named as a possessive immediately before the project."""
    for match in _VENDOR.finditer(question):
        vendor, candidate = _name(match.group("vendor")), _name(match.group("name"))
        if vendor and candidate and candidate.casefold() == name.casefold():
            if vendor.casefold() not in _NAME_STOP and vendor.casefold() not in _FORMATS:
                return vendor
    return None


def _topical_query(question: str) -> str | None:
    match = _TOPICAL.search(question)
    if not match:
        return None
    query = re.sub(
        r"\s+(?:in|on|for|using|with)\s+(?:python|node(?:\.js)?|rust|ruby|php|java|\.net|"
        r"npm|pypi)\s*$",
        "",
        match.group("query").strip(),
        flags=re.I,
    )
    query = re.sub(r"^(?:parses?|handles?|supports?|implements?)\s+", "", query)
    query = query.strip(" ,;:!?]}\"'`")
    # A closing bracket belongs to the query when it closes one the query opened.
    while query.endswith(")") and query.count(")") > query.count("("):
        query = query[:-1].rstrip()
    return query if 2 <= len(query) <= 120 and query.casefold() not in _NAME_STOP else None


def _topic_request(question: str) -> str | None:
    """A topic vocabulary query, not a metadata clause attached to a package name."""
    query = _topical_query(question)
    if query and re.search(r"\b(?:what|which|how|who|when|where|why)\b", query, re.I):
        return None
    return query


def _package_context(question: str) -> bool:
    ecosystems = _ecosystems(question)
    noun = _PACKAGE_NOUN.search(question)
    metadata = _METADATA.search(question)
    registry = _REGISTRY.search(question)
    scoped = _SCOPED.search(question)
    return bool(
        (
            registry
            and (
                noun
                or metadata
                or re.search(r"\bproject\b", question, re.I)
                or _release(question)
            )
        )
        or (noun and (metadata or _INSTALL.search(question) or _DISCOVERY.search(question)))
        or (ecosystems and noun and metadata)
        or (scoped and metadata)
    )


def _normalize(value: str, ecosystem: str) -> str | None:
    """Validate one candidate against the ecosystem's published name syntax."""
    candidate = _clean(value)
    candidate = candidate.removesuffix("'s").removesuffix("’s")
    if (
        not 2 <= len(candidate) <= 214
        or any(char.isspace() for char in candidate)
        or not re.search(r"\w", candidate)
        or candidate.casefold() in _NAME_STOP
        or candidate.casefold() in _FORMATS
    ):
        return None
    if ecosystem == "python":
        pattern = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
        if not re.fullmatch(pattern, candidate):
            return None
        return re.sub(r"[-_.]+", "-", candidate).lower()
    if ecosystem == "node":
        scoped = r"@[A-Za-z0-9._-]{1,214}/[A-Za-z0-9._-]{1,214}"
        plain = r"[A-Za-z0-9._-]{1,214}"
        if re.fullmatch(scoped, candidate) or re.fullmatch(plain, candidate):
            return candidate.lower()
        return None
    if ecosystem == "rust":
        pattern = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
        return candidate.lower().replace("_", "-") if re.fullmatch(pattern, candidate) else None
    if ecosystem == "ruby":
        pattern = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
        return candidate.lower() if re.fullmatch(pattern, candidate) else None
    if ecosystem == "php":
        full = r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*"
        bare = r"[a-z0-9][a-z0-9._-]*"
        lowered = candidate.lower()
        if re.fullmatch(full, lowered) or re.fullmatch(bare, lowered):
            return lowered
        return None
    if ecosystem == "dotnet":
        pattern = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
        return candidate if re.fullmatch(pattern, candidate) else None
    if ecosystem == "java":
        if ":" in candidate:
            group, _, artifact = candidate.partition(":")
            allowed = r"[A-Za-z0-9_.-]+"
            if re.fullmatch(allowed, group) and re.fullmatch(allowed, artifact):
                return f"{group}:{artifact}"
            return None
        pattern = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
        return candidate.casefold() if re.fullmatch(pattern, candidate) else None
    return None


def _package_route(question: str, suggestion: str | None = None) -> Route | None:
    ecosystems = _ecosystems(question)
    if not _package_context(question) or (
        _LOGISTICS.search(question) and not _REGISTRY.search(question) and not ecosystems
    ):
        return None
    if len(ecosystems) > 3:
        return Route(clarify="Which up to three package ecosystems should I check?")
    limit = _limit(question)
    release = _release(question)
    if release and ecosystems == ["python"]:
        project = _normalize(release[0], "python")
        if project:
            # Only PyPI publishes a record per version; a request for one release is
            # answered from that release, never from the project's latest record.
            return _route(
                [call("pypi", "releases.get", project=project, version=release[1])],
                "PyPI release metadata",
                unique=True,
            )
    named = _explicit_name(question)
    candidate = named
    if candidate is None and (query := _topic_request(question)):
        discovery: list[RecordCall] = []
        for ecosystem in ecosystems[:3]:
            provider, _, _, search, maximum, _ = _SOURCES[ecosystem]
            if not search:
                continue
            topic_options: dict[str, JsonValue] = {"query": query}
            if limit and maximum:
                topic_options["limit"] = min(limit, maximum)
            discovery.append(call(provider, search, **topic_options))
        if discovery:
            return _route(discovery, "Package discovery by topic", limit=limit)
        if ecosystems == ["python"]:
            return Route(unsupported="PyPI supports exact project lookup, not topic search.")
    if candidate is None:
        if not suggestion:
            if ecosystems == ["python"]:
                return Route(clarify="Which PyPI project name should I look up?")
            if ecosystems:
                labels = ", ".join(_SOURCES[eco][5].split()[0] for eco in ecosystems[:3])
                return Route(clarify=f"Which package or topic should I look up on {labels}?")
            return Route(clarify="Which package name should I look up?")
        if not ecosystems:
            return Route(
                clarify="Which package ecosystem should I check for this package?"
            )
        normalized = _normalize(suggestion, ecosystems[0] if len(ecosystems) == 1 else "")
        if normalized is None or len(ecosystems) != 1:
            return Route(
                clarify=(
                    f"{suggestion!r} does not match a published "
                    f"{_SOURCES[ecosystems[0]][5].split()[0]} package name."
                )
            )
        candidate = normalized
    if not ecosystems:
        if candidate.startswith("@") and "/" in candidate:
            ecosystems = ["node"]
        elif ":" in candidate and re.search(r"\b(?:maven|java|artifact)\b", question, re.I):
            ecosystems = ["java"]
        else:
            return Route(
                clarify=(
                    f"Which package ecosystem is {candidate!r} from: PyPI, npm, crates.io, "
                    "RubyGems, Packagist, NuGet or Maven?"
                )
            )
    vendor = _vendor_near(question, candidate) if "java" in ecosystems else None
    calls: list[RecordCall] = []
    subject: str | None = None
    unique: bool | None = None
    selection: Literal["coordinate", "brand"] | None = None
    for ecosystem in ecosystems[:3]:
        provider, get, option, search, maximum, _ = _SOURCES[ecosystem]
        normalized = _normalize(candidate, ecosystem) if candidate else None
        if normalized is None:
            continue
        options: dict[str, JsonValue] = {}
        if get:
            options[option] = normalized
            calls.append(call(provider, get, **options))
        elif search:
            if ecosystem == "java" and ":" not in normalized:
                query = f"a:{normalized}"
                # A group constraint switches Central to version hits. Resolve
                # the vendor against the published group on each artifact instead.
                options["query"] = query
            else:
                options["query"] = normalized
            if limit and maximum:
                options["limit"] = min(limit, maximum)
            calls.append(call(provider, search, **options))
            subject, unique = normalized, True
            if ecosystem == "dotnet":
                selection = "brand"
            elif ecosystem in ("java", "php"):
                selection = "coordinate"
    if not calls:
        return Route(clarify=f"{candidate!r} is not a valid package name in this ecosystem.")
    if len(ecosystems) == 1:
        scope = _SOURCES[ecosystems[0]][5]
    else:
        scope = "Package metadata across named registries"
    if selection is not None:
        return PackageRoute(
            calls=calls,
            scope=scope,
            subject=subject,
            unique=bool(unique),
            limit=limit,
            selection=selection,
            vendor=vendor,
        )
    return _route(calls, scope, subject=subject, unique=unique, limit=limit)


def wants_package_suggestion(question: str) -> bool:
    """True when this is an indirect package lookup with no named project.

    The caller may generate one candidate name and pass it to ``interpret`` as
    ``suggestion=``.  The candidate is never a fact: interpret validates it
    against the ecosystem's name syntax and returns a clarification when it
    does not fit.  Topic discovery and questions that already name a project
    do not ask for a suggestion.
    """
    text = " ".join(question.split())
    if not text or "://" in text:
        return False
    if _SECURITY.search(text) or _ACADEMIC.search(text):
        return False
    if _BOOKS.search(text) and not _ecosystems(text):
        return False
    if _ART.search(text) and not _ecosystems(text):
        return False
    if _JOBS.search(text) and not (_REGISTRY.search(text) or _PACKAGE_NOUN.search(text)):
        return False
    if not _package_context(text) or _explicit_name(text) or _topic_request(text):
        return False
    if not _ecosystems(text):
        return False
    return bool(_METADATA.search(text) or _INSTALL.search(text) or _SCOPED.search(text))


def _maven_title(record_title: str) -> str:
    parts = record_title.split(":")
    return ":".join(parts[:2]) if len(parts) >= 2 else record_title


async def collect(run: Run, route: Route) -> list[Row]:
    """Select package rows for a :class:`PackageRoute` before generic lookup."""
    if not isinstance(route, PackageRoute) or route.selection is None:
        raise ValueError("collect requires a PackageRoute with a selection rule")
    size = min(route.limit or run.request.limit or 10, run.request.limit or 200)
    if len(route.calls) == 1:
        groups = [await run.read(route.calls[0], size)]
    else:
        groups = await run.read_many(route.calls, size)
    picks = [pick for group in groups for pick in group]
    target = route.subject.casefold() if route.subject else None
    if route.selection == "coordinate":
        kept: dict[str, Pick] = {}
        for pick in picks:
            title = pick.record.title
            parts = re.split(r"[:/]", title)
            short = str(pick.record.facts.get("name") or parts[-1]).casefold()
            # A vendor-qualified name is one coordinate: another publisher's package
            # that merely ends in the same name is a different package.
            qualified = bool(target) and "/" in str(target) and "/" in title
            if target and not (
                target == title.casefold()
                or (
                    not qualified
                    and (
                        target == short
                        or target.endswith(":" + short)
                        or target.endswith("/" + short)
                    )
                )
            ):
                continue
            if route.vendor:
                raw_labels = pick.record.facts.get("labels")
                labels = (
                    [value.casefold() for value in raw_labels if isinstance(value, str)]
                    if isinstance(raw_labels, list)
                    else []
                )
                if labels and not any(
                    route.vendor.casefold() in label for label in labels
                ):
                    continue
            key = _maven_title(title).casefold() if ":" in title else title.casefold()
            kept.setdefault(key, pick)
        picks = list(kept.values())
    elif route.selection == "brand" and target:
        def summary(pick: Pick) -> str:
            value = pick.record.facts.get("summary")
            return value.casefold() if isinstance(value, str) else ""

        def name(pick: Pick) -> str:
            return pick.record.title.casefold()

        exact = [pick for pick in picks if target in name(pick)]
        branded = [
            pick
            for pick in picks
            if target in summary(pick) and target not in name(pick)
        ]
        if branded and all(target not in summary(pick) for pick in exact):
            shortest = min(len(name(pick)) for pick in branded)
            picks = [pick for pick in branded if len(name(pick)) == shortest]
        else:
            # A registry identifier is unique: the record whose identifier is the
            # queried name is that package, and records that only contain the name
            # are other packages.
            same = [pick for pick in exact if name(pick) == target]
            picks = same or exact or picks
    if not picks:
        run.note("No publisher record matched the requested package.", incomplete=True)
        return []
    if len(picks) > 1:
        run.note("Several package records remain; supply a registry identifier.", incomplete=True)
    rows = [pick.row() for pick in picks]
    if len(rows) > 1:
        for row in rows:
            for fact in row.fields.values():
                fact.confidence = "candidate"
    return rows


# --------------------------------------------------------------------------- titles

_LEAD_IN = re.compile(
    r"^(?:the\s+)?(?:(?:tv|television)\s+)?(?:show|series|sitcom|program(?:me)?|movie|film|"
    r"documentary|album|mixtape|soundtrack|song|track|single|band|group|artist|singer|"
    r"musician)\s+",
    re.I,
)
_TITLE_END = re.compile(
    r"\s+(?:(?:was|were|is|are|has|had|did|does|do|will|would)\s+(?:released|premiere[ds]?|"
    r"aired|airs?|broadcast|created|produced|directed|published|formed|founded|based|"
    r"starring|written|filmed|cancell?ed|set|made)|(?:premiere[ds]?|first\s+aired|aired|"
    r"airs?|released|came\s+out|comes?\s+out|come\s+out|starring|based\s+on|created\s+by|"
    r"directed\s+by|written\s+by|produced\s+by|featuring|streams?\s+on|available\s+on|"
    r"recorded|sings?|sang|performs?))\b.*$",
    re.I,
)
_TRAILING_WORDS = re.compile(
    r"\s+(?:about|from|based|formed|founded|originated|located|on|in|by|at|for|with|to|"
    r"is|was|are|were)\s*$",
    re.I,
)
_PUNCTUATION = re.compile(r"[.!?,;:]+$")
_CAST = re.compile(
    r"\b(?:starring|who\s+star(?:s|red)?|cast\s+of|the\s+cast|actors?|actress(?:es)?|"
    r"who\s+plays|(?:movie|film|show|series)\s+stars?)\b",
    re.I,
)
_BAD_TITLE = re.compile(
    r"^(?:was|were|is|are|has|had|did|does|do|will|would)\s+(?:released|premiered|aired|"
    r"created|based|starring|directed|written|produced|set|filmed|made|cancell?ed|"
    r"broadcast|available)\b|^(?:in|on|at|for|during|of|released|premiered|starring|"
    r"based|directed|written|produced|set|filmed|made|aired)\s+(?:the\s+)?"
    r"(?:\d{4}|this|that|last|next)\b",
    re.I,
)
_NON_TITLES = frozenset(
    "the a an it this that which what who formed founded established recorded released aired "
    "premiered cancelled canceled playing based upcoming latest".split()
)


def _title(raw: str, *, keep_parenthetical: bool = False) -> str | None:
    value = re.sub(r"\s+", " ", raw).strip()
    value = _LEAD_IN.sub("", value, count=1).strip()
    if value[:1] in _QUOTES and (quoted := _QUOTED.match(value)):
        inner = quoted.group(1).strip(" ,;:")
        return inner if 2 <= len(inner) <= 120 and re.search(r"\w", inner) else None
    value = re.sub(
        r"['’]s\s+(?:hometown|home\s+town|genre|origin|country|style|members?|albums?|"
        r"songs?|year|name|music)\b.*$",
        "",
        value,
        flags=re.I,
    )
    value = re.split(r"(?<=[.!?])\s", value, maxsplit=1)[0]
    value = _TITLE_END.sub("", value)
    if not keep_parenthetical:
        value = re.sub(r"\s*\(\s*(?:19|20)\d{2}\s*\)\s*$", "", value)
    value = _PUNCTUATION.sub("", value.strip(f" {_QUOTES},;:-—–\t"))
    value = _TRAILING_WORDS.sub("", value).strip()
    value = _PUNCTUATION.sub("", value).strip()
    if not 2 <= len(value) <= 120 or not re.search(r"\w", value):
        return None
    return None if value.casefold() in _NON_TITLES or _BAD_TITLE.match(value) else value


def _media_limit(question: str, maximum: int) -> tuple[int | None, dict[str, JsonValue]]:
    limit = _limit(question)
    return limit, {"limit": min(limit, maximum)} if limit else {}


# --------------------------------------------------------------------------- television

_TV = re.compile(
    r"\b(?:tv|television|sitcom)\b|\bthe\s+(?:show|series)\s+(?:[\"'`“”‘’]|[A-Z0-9])"
    r"|\b(?:show|series)\s+(?:called|named|titled)\b"
    r"|\bnetwork\s+(?:aired|airs|broadcast|did|does|is|was|carries)\b",
    re.I,
)
_TV_PATTERNS = (
    re.compile(r"\b(?:which|what)\s+network\s+(?:is|was)\s+(?P<title>[^\n]{1,120}?)\s+on\b", re.I),
    re.compile(
        r"\b(?:which|what)\s+network\s+(?:did|does)\s+(?P<title>[^\n]{1,120}?)\s+"
        r"(?:air|premiere)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:which|what)\s+(?:tv\s+)?network\s+(?:aired|airs|broadcast|carries|showed)\s+"
        r"(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\b(?:tv|television)\s+(?:show|series|programme|program|sitcom)\s+"
        r"(?:called\s+|named\s+|titled\s+)?(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\b(?:show|series|sitcom)\s+(?:called\s+|named\s+|titled\s+)(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(r"\bthe\s+(?:show|series|sitcom)\s+(?P<title>[^\n]{1,120})", re.I),
)


def _tv_route(question: str) -> Route | None:
    if not _TV.search(question):
        return None
    if _CAST.search(question):
        return Route(unsupported="TVMaze supplies title, network and premiere metadata, not cast.")
    title = next(
        (
            cleaned
            for pattern in _TV_PATTERNS
            if (match := pattern.search(question))
            and (cleaned := _title(match.group("title")))
        ),
        None,
    )
    if not title:
        if re.search(r"\bhow\s+many\s+(?:seasons?|episodes?)\b", question, re.I):
            return Route(unsupported="TVMaze shows title and network metadata, not counts.")
        return Route(clarify="Which TV show title should I look up?")
    if re.search(r"\bhow\s+many\s+(?:seasons?|episodes?)\b", question, re.I):
        return Route(unsupported="TVMaze shows title and network metadata, not episode counts.")
    limit, options = _media_limit(question, 20)
    return _route(
        [call("tvmaze", "shows.search", query=title, **options)],
        "TV show title, network and premiere records",
        subject=title,
        unique=True,
        limit=limit,
    )


# --------------------------------------------------------------------------- film

_FILM = re.compile(r"\b(?:movies?|films?|motion\s+picture|documentary)\b", re.I)
_FILMOGRAPHY = re.compile(
    r"\b(?:movies?|films?)\b[^.?!]{0,40}\b(?:direct(?:ed|s)?|star(?:red|s)?|acted|appeared)\b"
    r"|\bhow\s+many\s+(?:movies?|films?)\b",
    re.I,
)
_FILM_PATTERNS = (
    re.compile(
        r"(?P<title>[^,;()\n]{1,100}?)\s*\(\s*(?P<year>(?:19|20)\d{2})\s+(?:movie|film)\s*\)",
        re.I,
    ),
    re.compile(
        r"(?:the\s+)?(?P<year>(?:19|20)\d{2})\s+(?:movie|film)\s+"
        r"(?:called\s+|named\s+|titled\s+)?(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\b(?:movie|film|motion\s+picture|documentary)\s+(?:called\s+|named\s+|titled\s+)?"
        r"(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(r"\bis\s+(?P<title>[^\n]{1,100}?)\s+(?:a|an)\s+(?:movie|film)\b", re.I),
)


def _film_route(question: str) -> Route | None:
    if not _FILM.search(question):
        return None
    if _CAST.search(question):
        return Route(unsupported="iTunes supplies release metadata, not a cast list.")
    if _FILMOGRAPHY.search(question):
        return Route(unsupported="iTunes supplies title metadata, not filmographies.")
    title = year = None
    for pattern in _FILM_PATTERNS:
        match = pattern.search(question)
        if match and (title := _title(match.group("title"), keep_parenthetical=True)):
            year = match.groupdict().get("year")
            break
    if not title:
        return Route(clarify="Which film title should I look up?")
    query = f"{title} {year}" if year and year not in title else title
    limit, options = _media_limit(question, 25)
    return _route(
        [call("itunes", "media.search", query=query, media="movie", **options)],
        "Film release metadata from iTunes",
        subject=title,
        unique=True,
        limit=limit,
    )


# --------------------------------------------------------------------------- music

_BAND_NOISE = re.compile(
    r"\b(?:rubber|elastic|wedding|arm|watch|head|frequency)\s+bands?\b"
    r"|\bbands?\s+(?:gap|structure|width|together|aids?|saw|of)\b",
    re.I,
)
_MUSIC = re.compile(
    r"\b(?:bands?|singers?|musicians?|rappers?|vocalists?|songwriters?|dj|duos?|trios?|"
    r"quartets?|albums?|songs?|mixtapes?|music\s+artists?|recording\s+artists?|"
    r"music\s+groups?|rock\s+groups?|pop\s+groups?|musicbrainz)\b"
    r"|\b(?:who|which|what)\s+(?:artist|singer|band)\s+"
    r"(?:sings|sang|performs|recorded)\b"
    r"|\bwho\s+(?:sings|sang|performs|recorded)\b",
    re.I,
)
_ARTIST_PATTERNS = (
    re.compile(
        r"\b(?:band|group|singer|musician|rapper|vocalist|songwriter|dj|duo|trio|quartet|"
        r"music\s+artist|recording\s+artist)\s+(?!of\b|behind\b)(?:called\s+|named\s+|"
        r"titled\s+)?(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\bthe\s+(?:rock|pop|metal|jazz|punk|indie|folk|country|hip[- ]hop)?\s*"
        r"(?:band|group)\s+(?P<title>[^\n]{1,120})",
        re.I,
    ),
)
_MUSIC_PATTERNS = (
    re.compile(
        r"\bwhat\s+album\s+(?:is|was)\s+(?:the\s+)?(?:song|track)?\s*"
        r"(?P<title>[^\n]{1,120}?)\s+(?:on|from)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:which|what)\s+(?:artist|singer|band)\s+(?:sings|sang|performs|recorded)\s+"
        r"(?:the\s+)?(?:song|track|single)?\s*(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\b(?:album|mixtape|ep|soundtrack)\s+(?:called\s+|named\s+|titled\s+)?"
        r"(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\b(?:song|track|single)\s+(?:called\s+|named\s+|titled\s+)?(?P<title>[^\n]{1,120})",
        re.I,
    ),
    re.compile(
        r"\b(?:who|which|what)\s+(?:sings|sang|performs|recorded|artist\s+sings)\s+"
        r"(?:the\s+)?(?:song|track|single)?\s*(?P<title>[^\n]{1,120})",
        re.I,
    ),
)


def _music_route(question: str) -> Route | None:
    if not _MUSIC.search(question):
        return None
    missing = re.search(
        r"\b(?:members?|line-?up|discography|lead\s+singer|drummer|guitarist|bassist|"
        r"keyboardist|singer\s+of\s+(?:the\s+)?(?:band|group))\b",
        question,
        re.I,
    )
    if missing:
        return Route(unsupported="Artist and band searches do not include line-ups.")
    if re.search(
        r"\bhow\s+many\s+(?:albums?|songs?|tracks?|singles?)\b"
        r"|\b(?:discography|albums?|songs?|tracks?)\s+by\b",
        question,
        re.I,
    ):
        return Route(unsupported="Artist and track searches do not enumerate releases.")
    artist = next(
        (
            cleaned
            for pattern in _ARTIST_PATTERNS
            if (match := pattern.search(question)) and (cleaned := _title(match.group("title")))
        ),
        None,
    )
    track = next(
        (
            cleaned
            for pattern in _MUSIC_PATTERNS
            if (match := pattern.search(question)) and (cleaned := _title(match.group("title")))
        ),
        None,
    )
    undated = re.search(r"\b(?:formed|founded|established)\b", question, re.I) and re.search(
        r"\b(?:when|what\s+year|which\s+year)\b", question, re.I
    )
    if undated and (artist or track):
        return Route(unsupported="Artist and band searches do not include line-ups or dates.")
    if artist and not track:
        limit, options = _media_limit(question, 25)
        return _route(
            [call("musicbrainz", "artists.search", query=artist, **options)],
            "Music artist identity from MusicBrainz",
            subject=artist,
            unique=True,
            limit=limit,
        )
    if not track:
        return Route(clarify="Which music artist, album or song title should I look up?")
    limit, options = _media_limit(question, 25)
    wants_artist = bool(
        re.search(
            r"\bwho\s+(?:sings|sang|performs|recorded)\b|\b(?:artist|singer|band)\b[^.?!]{0,30}"
            r"\b(?:sings?|sang|performs?|recorded)\b",
            question,
            re.I,
        )
    )
    if wants_artist:
        return _route(
            [call("deezer", "tracks.search", query=track, **options)],
            "Song performer and album records",
            alternatives=[call("itunes", "media.search", query=track, media="music", **options)],
            subject=track,
            unique=True,
            limit=limit,
        )
    return _route(
        [call("itunes", "media.search", query=track, media="music", **options)],
        "Album and track release metadata from iTunes",
        subject=track,
        unique=True,
        limit=limit,
    )


# --------------------------------------------------------------------------- sports

_MLB = re.compile(r"\bmlb\b|\bmajor\s+league\s+baseball\b|\bbaseball\b", re.I)
_NHL = re.compile(r"\bnhl\b|\bnational\s+hockey\s+league\b|\bhockey\b", re.I)
_SPORT_NOISE = re.compile(
    r"\b(?:standings|playoffs?|world\s+series|stanley\s+cup|championships?|rosters?|"
    r"schedule|scores?|results?)\b",
    re.I,
)
_TEAM_PATTERNS = (
    re.compile(
        r"\b(?:which|what)\s+(?:mlb|nhl|baseball|hockey)\s+(?:team|franchise|club)\s+"
        r"(?:is|are)\s+based\s+(?:in|at)\s+(?P<title>[^\n]{1,60})",
        re.I,
    ),
    re.compile(
        r"\b(?:which|what)\s+(?:mlb|nhl|baseball|hockey)\s+(?:team|franchise|club)\s+"
        r"(?:is|are|plays?|play|based)\s+(?:in|at|from)\s+(?P<title>[^\n]{1,60})",
        re.I,
    ),
    re.compile(
        r"\b(?:mlb|nhl|baseball|hockey|national\s+hockey\s+league|major\s+league\s+baseball)"
        r"\s+(?:team|franchise|club)\s+(?:called\s+|named\s+)?(?P<title>[^\n]{1,80})",
        re.I,
    ),
    re.compile(
        r"\b(?:the\s+)?(?P<title>[^\n,.;]{1,60}?)\s+(?:baseball|hockey|mlb|nhl)\s+"
        r"(?:team|franchise|club)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:mlb|nhl|baseball|hockey)\s+(?:teams?|franchises?|clubs?)\s+"
        r"(?:in|from|based\s+in|playing\s+in)\s+(?P<title>[^\n]{1,60})",
        re.I,
    ),
)


def _team(raw: str) -> str | None:
    team = _title(raw)
    if not team:
        return None
    team = re.sub(
        r"^(?:(?:does|do|did|is|are|was|were|plays?|play|based)\s+)?(?:in|at|from)\s+",
        "",
        team,
        flags=re.I,
    )
    team = re.sub(r"\s+(?:play|plays|playing)\s+for\s*$", "", team, flags=re.I)
    return team.strip(" ,;:") or None


def _sport_route(question: str) -> Route | None:
    if re.search(
        r"\b(?:players?|pitchers?|goaltenders?|does\s+[\w'’.-]+(?:\s+[\w'’.-]+){0,3}\s+play|"
        r"who\s+plays?)\b",
        question,
        re.I,
    ):
        return Route(unsupported="Only a team directory is available, not player or roster data.")
    if _SPORT_NOISE.search(question):
        return Route(unsupported="Only a team directory is available, not game results.")
    if _MLB.search(question):
        league, scope = "mlb-stats", "MLB team directory"
    elif _NHL.search(question):
        league, scope = "nhl", "NHL team directory"
    else:
        return None
    team = next(
        (
            cleaned
            for pattern in _TEAM_PATTERNS
            if (match := pattern.search(question)) and (cleaned := _team(match.group("title")))
        ),
        None,
    )
    season_match = re.search(r"\b(18|19|20)\d{2}\b", question)
    season = int(season_match.group(0)) if season_match else None
    options: dict[str, JsonValue] = {}
    if team:
        options["query"] = team[:80]
    if league == "mlb-stats" and season and 1876 <= season <= 2100:
        options["season"] = season
    unique = bool(
        team and re.search(r"\b(?:team|franchise|club)\s+(?:called|named)\b", question, re.I)
    )
    return _route(
        [call(league, "teams.search", **options)],
        scope,
        subject=team,
        unique=unique,
        limit=_limit(question),
    )


_SOCCER = re.compile(
    r"\b(?:soccer|bundesliga|fussball|fußball|football|matchday|match\s+day|fixtures?|spieltag)\b",
    re.I,
)
_AMERICAN_FOOTBALL = re.compile(
    r"\b(?:nfl|american\s+football|super\s+bowl|college\s+football)\b", re.I
)
_OTHER_LEAGUE = re.compile(
    r"\b(?:premier\s+league|epl|la\s+liga|serie\s+a|ligue\s+1|champions\s+league|europa\s+league|"
    r"mls|eredivisie|primeira\s+liga|world\s+cup|copa|dfb-?pokal)\b",
    re.I,
)
_LIGA2 = re.compile(r"\b(?:2\.?\s*bundesliga|zweite\s+bundesliga|second\s+bundesliga)\b", re.I)
_LIGA3 = re.compile(r"\b(?:3\.?\s*liga|third\s+liga)\b", re.I)
_BUNDESLIGA = re.compile(r"\bbundesliga\b", re.I)


def _without_fixture_numbers(question: str) -> str:
    text = re.sub(r"\b(?:19|20)\d{2}\s*[-/]\s*\d{2,4}\b", " ", question)
    text = re.sub(
        r"\b(?:matchday|match\s+day|round|week|spieltag)\s*\d{1,2}\b", " ", text, flags=re.I
    )
    text = re.sub(r"\b\d{1,2}\.?\s*(?:spieltag|matchday|round|week)\b", " ", text, flags=re.I)
    return re.sub(r"\b(?:19|20)\d{2}\b", " ", text)


def _soccer_route(question: str) -> Route | None:
    if not _SOCCER.search(question) or _AMERICAN_FOOTBALL.search(question):
        return None
    if _OTHER_LEAGUE.search(question):
        return Route(unsupported="Only German Bundesliga matchdays are available.")
    if re.search(r"\b(?:table|standings|league\s+table)\b", question, re.I):
        return Route(unsupported="This source publishes matchdays, not league tables.")
    if _LIGA2.search(question):
        league, scope = "bl2", "German 2. Bundesliga matches"
    elif _LIGA3.search(question):
        league, scope = "bl3", "German 3. Liga matches"
    elif _BUNDESLIGA.search(question):
        league, scope = "bl1", "German Bundesliga matches"
    else:
        return Route(clarify="Which German league: Bundesliga, 2. Bundesliga or 3. Liga?")
    season_match = re.search(r"\b(20\d{2})\b", question)
    season = int(season_match.group(1)) if season_match else None
    clean = re.sub(r"\b(?:19|20)\d{2}\s*[-/]\s*\d{2,4}\b", " ", question)
    if season is not None and not 2002 <= season <= 2100:
        season = None
    matchday_match = re.search(
        r"\b(?:matchday|match\s+day|round|week|spieltag)\s*(\d{1,2})\b"
        r"|\b(\d{1,2})\.?\s*(?:spieltag|matchday|round|week)\b",
        clean,
        re.I,
    )
    matchday = int(next(g for g in matchday_match.groups() if g)) if matchday_match else None
    if matchday is not None and not 1 <= matchday <= 38:
        return Route(clarify="Which matchday number (1 to 38) should I look up?")
    if season and matchday is None:
        return Route(clarify=f"Which matchday of the {season} season should I look up?")
    if matchday and season is None:
        return Route(clarify=f"Which season year contains matchday {matchday}?")
    options: dict[str, JsonValue] = {"league": league}
    if season and matchday:
        options.update(season=season, matchday=matchday)
        scope = f"{scope} for matchday {matchday} of {season}"
    return _route(
        [call("openliga", "matches.matchday", **options)],
        scope,
        limit=_limit(_without_fixture_numbers(question)),
    )


# --------------------------------------------------------------------------- entry


def interpret(question: str, *, suggestion: str | None = None) -> Route | None:
    text = " ".join(question.split())
    if not text or "://" in text:
        return None
    if _SECURITY.search(text) or _ACADEMIC.search(text):
        return None
    ecosystem = any(re.search(pattern, text, re.I) for pattern, _ in _ECOSYSTEMS)
    if _ART.search(text) and not (_MUSIC.search(text) or _FILM.search(text) or _TV.search(text)):
        return None
    if _BAND_NOISE.search(text) and not re.search(
        r"\b(?:albums?|songs?|singers?|musicians?|rappers?|music|records?)\b", text, re.I
    ):
        return None
    if _BOOKS.search(text) and not (
        _MUSIC.search(text) or _FILM.search(text) or _TV.search(text) or ecosystem
    ):
        return None
    if _JOBS.search(text) and not (
        _DISCOVERY.search(text) or _REGISTRY.search(text) or _PACKAGE_NOUN.search(text)
    ):
        return None
    handlers = (
        _soccer_route,
        _sport_route,
        lambda text: _package_route(text, suggestion),
        _film_route,
        _tv_route,
        _music_route,
    )
    for handler in handlers:
        route = handler(text)
        if route is not None:
            return route
    return None
