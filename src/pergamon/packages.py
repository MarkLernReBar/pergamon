"""Recover unnamed software projects from registry search and published descriptions."""

from __future__ import annotations

import re
from typing import Literal, NamedTuple

from pergamon.intents import Route, call, software_media
from pergamon.questions import Row
from pergamon.research import RecordCall
from pergamon.run import Pick, Run


class PackageClue(Route):
    """A descriptive clue plus the rule that turns registry hits into one answer.

    ``blend`` carries the two-fragment npm name clue.  ``anchor`` marks a task
    clue: the regular expression a record's own published text must satisfy.
    ``shape`` names the category the question asks for, ``broad`` records that
    the question wants the general-purpose project rather than a format- or
    transport-specific one, and ``standard`` records that it asks for the most
    widely adopted one, which orders candidates by publisher activity.
    """

    registry: Literal["pypi", "crates", "rubygems", "npmjs", "packagist", "nuget"]
    phrase: str
    blend: tuple[str, str] | None = None
    anchor: str | None = None
    shape: str | None = None
    broad: bool = False
    standard: bool = False


def _words(text: str) -> set[str]:
    """Compare stems for inflected topic words across lookup and description."""
    terms = set()
    for word in re.findall("[a-z0-9]{3,}", text.lower()):
        if word.endswith("ing") and len(word) >= 6:
            word = word[:-3]
            if word[-1] == word[-2]:
                word = word[:-1]
        elif word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif not word.endswith(("ss", "us", "is")) and len(word) > 3:
            word = word.removesuffix("s")
        terms.add(word)
    return terms


def _quoted(text: str) -> list[str]:
    return re.findall(r"""(?<!\w)["'“‘]([\w -]{2,100})["'”’](?!\w)""", text)


# --------------------------------------------------------------------------- task clues
# Registry search is a text index over a project's own name and description, so a
# wordy request has to be reduced to the vocabulary that index carries before it
# can be read back.  Each row below is one software capability: the language a
# request uses for it, the terms its registry uses, the words a record must
# publish to be that capability, and the category a request of that shape wants.

_REGISTRIES = {
    "python": "pypi",
    "rust": "crates",
    "ruby": "rubygems",
    "node": "npmjs",
    "php": "packagist",
    "dotnet": "nuget",
}

_ECOSYSTEM_WORDS = frozenset(
    "python pypi pip node npm javascript typescript rust cargo crate crates ruby rubygems gem "
    "gems php packagist composer dotnet net nuget java maven gradle kotlin scala "
    "asp aspnet asp.net".split()
)

_CAPITAL_STOP = frozenset(
    "the a an this that these those it its if in for and or but when where which what who how "
    "give name quote tell list show find is are do does can could should would please also then "
    "let say use using note core pro standard enterprise community plus lite basic modern fast "
    "new simple advanced official open best first top most".split()
)

_FILLER = frozenset(
    "the and for with what which does how its that this from into than most more need needs "
    "want your our their they them has have was were are not but all any can will would could "
    "should about around then there here when where who why one two several job crate package "
    "library project service tool".split()
)

_FORMATS = frozenset(
    "json yaml toml xml html csv sql graphql markdown protobuf msgpack bson parquet avro "
    "ini".split()
)

# Nouns a project uses for itself in its own description, unlike the container
# words (package, crate, gem, dependency) that only name the registry's shelf.
_DESCRIBED_KINDS = frozenset(
    "logger parser framework client runtime server driver engine interface component "
    "toolkit".split()
)

_NOUNS = (
    r"packages?|libraries|library|modules?|crates?|gems?|frameworks?|loggers?|clients?|"
    r"parsers?|runtimes?|servers?|add-?ons?|plugins?|extensions?|sdks?|toolkits?|drivers?|"
    r"engines?|interfaces?|components?|dependencies|dependency|artifacts?|tools?"
)

_KIND = re.compile(rf"\b(?:{_NOUNS})\b")

_QUOTED_AFTER_KIND = re.compile(
    rf"\b(?:{_NOUNS})\s+(?:called\s+|named\s+|titled\s+)?"
    r"(?P<quote>[\"'“‘`])(?P<name>[^\"'”’`\n]{2,80})(?P=quote)",
    re.I,
)

_BROAD = re.compile(
    r"\b(?:general[- ]purpose|generic|all[- ]in[- ]one|standalone|niche|speciali[sz]ed|"
    r"single[- ]purpose|single[- ]transport|single[- ]format)\b"
    # An explicit exclusion of the narrow variant: "not a format-specific one".
    r"|\b(?:not|rather\s+than|instead\s+of|as\s+opposed\s+to)\s+(?:an?\s+|the\s+)?"
    r"[a-z]+[- ]specific\b"
)

# A record that exists to serve another artifact - another library, a host SDK, a
# service endpoint, a vendor platform - is a component of it, not the tool a
# general-purpose request asks for.  The wording varies ("wrapper for X", "an
# adapter which uses X", "for use in the X SDK", "to the X API"), so the check
# reads the structure of the claim rather than listing products.
_COMPONENT_ROLE = re.compile(
    r"\b(?:plugin|add-?on|extension|transport|wrapper|binding|adapter|companion|"
    r"integration|connector|middleware|preset|theme)\b"
    r"[^.?!;]{0,60}?\b(?:for|around|to|on\s+top\s+of|which\s+use[sd]?|that\s+use[sd]?|"
    r"using|by)\s+(?P<target>[\w@./+-]+)"
)

# A component that offers itself for "any backend" states breadth, not a binding.
_QUANTIFIED = frozenset(
    "any all every each both multiple many several different various other others "
    "custom your their its".split()
)

# Code that exists for other code names the category of its consumer instead of
# naming a brand: "for libraries", "for modules to stub out", "for apps".
_SERVES_CODE = re.compile(
    r"\bfor\s+(?:[\w@./-]+\s+){0,2}(?:libraries|packages|apps|applications|modules|sdks?)\b"
)

# A package specifier after a relation always means serving that package.
_SERVES_PACKAGE = re.compile(r"\b(?:for|inside|with|around|to)\s+@[\w.-]+/[\w.-]+")

# A relation whose object is a named artifact: "for use in the Firebase JS SDK",
# "used by Node Slack SDK", "a logger for Kafka", "to the Seq ingestion API".
_BOUND_BY = re.compile(
    r"\b(?:for\s+use\s+(?:in|with)|used\s+by|integrated\s+with|part\s+of|built\s+(?:on|for)|"
    r"for(?:\s+the)?|to\s+the|inside|within)\s+"
    r"(?P<target>[^,.;:?!]{1,60})"
)

# A capitalized name sitting next to a category of somebody else's code is that
# artifact's name: "Microsoft Azure SDK", "VSCode Extensions", "Firebase JS SDK".
_HOST_ARTIFACT = re.compile(
    r"\b(?P<name>[A-Z][\w.+-]*)(?:\s+[A-Za-z][\w.+-]*){0,2}\s+"
    r"(?P<scale>SDK|API|Extensions?|Library|Framework|Toolkit|Platform|Server|Service)\b"
)

# Words that can precede an artifact category without naming one, and words a
# general tool legitimately uses to state the runtime, format or audience it
# supports.  "for Node.js, Firefox and Safari" is a breadth claim, not a binding.
_HOST_GENERIC = frozenset(
    "the a an this that these those any all every each other others own our your their "
    "its just about simple needs general purpose modern fast easy lightweight flexible "
    "powerful unified advanced robust small tiny smart clean minimal secure scalable "
    "production enterprise community open source everyone anyone everybody anybody "
    "developers teams people users".split()
)

_PROTOCOLS = frozenset(
    "http https rest grpc graphql tcp ip udp webrtc websocket json xml yaml csv html sql".split()
)

# Languages and runtimes are what a general tool supports, never what it serves.
_RUNTIMES = frozenset("go golang deno bun kotlin swift dart elixir erlang scala jvm".split())


def _names_other(name: str, own: str) -> bool:
    """Whether a capitalized word names another artifact rather than a feature."""
    folded = name.casefold()
    if (
        len(folded) == 1
        or folded in _HOST_GENERIC
        or folded in _CAPITAL_STOP
        or folded in _FILLER
        or folded in _PROTOCOLS
        or folded in _RUNTIMES
        or folded in _ECOSYSTEM_WORDS
        or folded.removesuffix(".js") in _ECOSYSTEM_WORDS
    ):
        return False
    return folded != own.casefold()


def _bound_target(target: str, own: str) -> bool:
    """Whether a relation's object names a host instead of a supported feature."""
    names = [name for name in re.findall(r"[A-Z][\w.+-]*", target) if _names_other(name, own)]
    # "for Firefox, Chrome and Safari" lists breadth; it names no single host.
    return bool(names) and not (len(names) > 1 and re.search(r",|&|\band\b|\bor\b", target))


def _binds_other(pick: Pick) -> bool:
    """Whether a record's own wording binds it to another artifact.

    Only a broad request asks this question: it wants the general tool, so a
    record that publishes a scope of "for X" or "X's logger" is a component of X.
    """
    text = _text(pick)
    roles = [
        match for match in _COMPONENT_ROLE.finditer(text) if match["target"] not in _QUANTIFIED
    ]
    if roles or _SERVES_CODE.search(text) or _SERVES_PACKAGE.search(text):
        return True
    summary = str(pick.record.facts.get("summary") or "")
    raw = f"{pick.record.title} {summary}"
    own = pick.record.title
    for match in _BOUND_BY.finditer(raw):
        if re.match(r"\s*(?:,|and\b|or\b|&)", raw[match.end() :]):
            continue
        if _bound_target(match["target"], own):
            return True
    return any(_names_other(match["name"], own) for match in _HOST_ARTIFACT.finditer(summary))


# Wording that asks which project practitioners adopt, rather than which one
# happens to publish the words of the description.  The answer then rests on the
# published usage evidence - download activity - instead of description overlap.
_STANDARD = re.compile(
    r"\bde[- ]facto\b|\bcommunity default\b|\b(?:most|more) popular\b|\bwidely used\b|"
    r"\bmost often\b|\boverwhelmingly\b|\bmore than any other\b|\bmature (?:library|package)\b|"
    r"\bdefault (?:choice|package|crate|library|gem)\b|\bmost\b[^.?!]{0,40}\bbuilt\b|"
    r"\b(?:usually|typically|generally|commonly)\b[^.?!;]{0,60}\b(?:use[sd]?|install\w*|"
    r"pull\w*\s+in|adopt\w*|rel(?:y|ies|ied)|depend\w*|cho(?:ose|oses)|pick\w*)\b|"
    r"\b(?:most|more)\b[^.?!;]{0,40}\b(?:use[sd]?|install\w*|pull\w*|adopt\w*|rel(?:y|ies|ied)|"
    r"depend\w*|cho(?:ose|oses)|pick\w*|default\w*\s+to|build\w*\s+(?:on|upon|atop)|"
    r"teams?|projects?|scientists?|developers?|people|users)\b|"
    # "the go-to crate" and "the standard choice" ask for the adopted default.
    r"\bgo-to\b|\bstandard\s+(?:choice|pick|option)\b|"
    # The audience, not the verb, is what makes this a usage claim: "PHP projects
    # usually reach for one package" states adoption whatever verb follows, and
    # the audience may be named before the adverb as well as after it.
    r"\b(?:usually|typically|generally|commonly|normally|most\s+often)\b[^.?!;]{0,60}"
    r"\b(?:projects?|developers?|teams?|programmers?|engineers?|scientists?|analysts?|"
    r"practitioners?|maintainers?|applications?|codebases?)\b|"
    r"\b(?:projects?|developers?|teams?|programmers?|engineers?|scientists?|analysts?|"
    r"practitioners?|maintainers?|applications?|codebases?)\b[^.?!;]{0,40}"
    r"\b(?:usually|typically|generally|commonly|normally|most\s+often)\b|"
    r"\b(?:rely|relies|relied)\s+on\s+(?:the\s+)?(?:most|widely)\b|"
    r"\bmost\s+(?:common|prevalent|usual)\b|\bprevalent\b"
)

# A blend clue only searches the registry when the question reports where the
# name came from.  "Which library fuses the words A and B into one name" asks the
# reader to invent the spelling, so it stays a clarification.  The report is a
# naming act attributed to the project - "was named by fusing", "gained its name
# from" - in any grammatical form of the verb, not a present-tense description.
_NAME_ORIGIN = re.compile(
    r"\b(?:was|were|is|has\s+been)\s+(?:named|called|coined|formed)\b[^.?!;]{0,30}"
    r"\b(?:combin\w*|fus\w*|blend\w*|merg\w*|portmanteau)\b|"
    r"\b(?:took|takes|got|gets|gained|gains|deriv\w+|coin\w*)\b[^.?!;]{0,25}\bnam(?:e|es)\b|"
    r"\bnam(?:e|es)\b[^.?!;]{0,25}\b(?:comes?\s+from|is\s+derived|deriv\w+|coined)\b"
)


class _Concept(NamedTuple):
    trigger: re.Pattern[str]
    terms: str
    anchor: str
    shape: str
    general: bool = False


_CONCEPTS: tuple[_Concept, ...] = (
    _Concept(
        trigger=re.compile(r"\b(?:openapi|swagger)\b"),
        terms="swagger",
        anchor=r"swagger|openapi",
        shape=r"swagger|openapi|\bcomponent\b|\bgenerator\b|\bplugin\b|\badd-?on\b",
    ),
    _Concept(
        trigger=re.compile(
            r"\bseriali[sz]ation\s+(?:framework|crate|library)\b"
            r"(?=[^.!?]*\b(?:most|popular|more than|de[- ]facto)\b)"
        ),
        terms="serialization",
        anchor=r"seriali[sz]|deseriali[sz]",
        shape=r"\bframework\b|\bgeneric\b",
        general=True,
    ),
    _Concept(
        # A data structure converted to JSON and back is a serialization job; the
        # format is the example the request uses, not the project it asks for.
        trigger=re.compile(
            r"\b(?:structs?|data structures?)\b[^.?!;]{0,40}\bjson\b"
            r"|\bjson\b[^.?!;]{0,40}\b(?:structs?|data structures?)\b"
        ),
        terms="serialization",
        anchor=r"seriali[sz]|deseriali[sz]|marshal|\bjson\b",
        shape=r"\bframework\b|\bgeneric\b|\bserializ",
        general=True,
    ),
    _Concept(
        trigger=re.compile(
            r"\bjson\b[^.?!;]{0,40}"
            r"\b(?:serialis|serializ|framework|library|format|pars|read|write|encod|decod)\w*\b"
            r"|\b(?:serialis|serializ)\w*\b[^.?!;]{0,40}\bjson\b"
        ),
        terms="json",
        anchor=r"\bjson\b",
        shape=r"\bframework\b|\bserializ|\blibrary\b",
    ),
    _Concept(
        trigger=re.compile(r"\bhtml\b|\bxml\b"),
        terms="html xml",
        anchor=r"\bhtml\b|\bxml\b",
        shape=r"\bparser\b|\blibrary\b|\btoolkit\b|\breader\b|\bapi\b",
    ),
    _Concept(
        trigger=re.compile(
            r"\b(?:read|write|load|save|store|persist|encode|decode|convert|exchange)\w*\b"
            r"[^.?!;]{0,40}\bformats?\b|\bdata formats?\b|\bseriali[sz]\w*|\bmarshal\w*"
        ),
        terms="serialization deserialization",
        anchor=r"serializ|deserializ|serialis|marshal|encod|decod",
        shape=r"\bframework\b|\blibrary\b|\bserializ|\bcodec\b",
    ),
    _Concept(
        trigger=re.compile(
            r"\basync(?:hronous)?\b[^.?!;]{0,40}\b(?:runtime|executor|networking|i/o)\b"
            r"|\b(?:runtime|executor)\b[^.?!;]{0,40}\basync"
        ),
        terms="async runtime",
        anchor=r"async|asynchronous|non-blocking|event-driven|concurren",
        shape=r"\bruntime\b|\bexecutor\b|\bplatform\b|\bscheduler\b",
    ),
    _Concept(
        trigger=re.compile(
            r"\b(?:pars|handl|accept)\w*\b[^.?!;]{0,40}"
            r"\b(?:flags?|options?|subcommands?|arguments?|switches)\b"
            r"|\b(?:command[- ]line|cli)\b"
        ),
        terms="command line argument parser",
        anchor=r"command[- ]line|argument|\bcli\b",
        shape=r"\bparser\b",
    ),
    _Concept(
        trigger=re.compile(r"\b(?:web|http)\s+(?:framework|server|service|application|api)\b"),
        terms="web framework",
        # "web application framework" is the same claim as "web framework".
        anchor=r"\bweb\b[^.?!;]{0,20}\bframework\b|\bhttp\b|middleware",
        shape=r"\bframework\b|\bserver\b",
    ),
    _Concept(
        trigger=re.compile(
            r"\bhttp\s+(?:client|requests?|library)\b|\bclient\b[^.?!;]{0,25}\bhttp\b"
        ),
        terms="http client",
        anchor=r"\bhttp\b",
        shape=r"\bclient\b|\blibrary\b",
    ),
    _Concept(
        trigger=re.compile(r"\blogs?\b[^.?!;]{0,20}\b(?:to|into)\b|\blogg(?:er|ing|ed)\b"),
        terms="logging",
        anchor=r"\blog",
        shape=r"\blogger\b|\blogging\b|\blogs?\b",
    ),
)


def _text(pick: Pick) -> str:
    """A record's own published wording, its labels and its name, folded for matching."""
    facts = pick.record.facts
    labels = facts.get("labels")
    extra = " ".join(str(value) for value in labels) if isinstance(labels, list) else ""
    return f"{pick.record.title} {facts.get('summary') or ''} {extra}".casefold()


# A clause that rules a feature out is not evidence for any candidate: a project
# that advertises exactly the excluded feature would otherwise score highest for
# the thing the request rejects.
_NEGATED_CLAUSE = re.compile(
    r"\b(?:not|never|no\s+longer|rather\s+than|instead\s+of|excluding|except(?:\s+for)?|"
    r"without|as\s+opposed\s+to)\b[^,.;:?!]*",
    re.I,
)


def _content(question: str) -> set[str]:
    positive = _NEGATED_CLAUSE.sub(" ", question)
    return {
        word for word in _words(positive) if word not in _ECOSYSTEM_WORDS and word not in _FILLER
    }


def _seen(word: str, present: set[str]) -> bool:
    """Count a request word as present when the record carries a longer form of it."""
    if word in present:
        return True
    return len(word) >= 5 and any(
        len(other) >= 5 and (other.startswith(word) or word.startswith(other)) for other in present
    )


def _coverage(question: str, text: str) -> int:
    present = _words(text)
    return sum(1 for word in _content(question) if _seen(word, present))


def _constraints(question: str, anchor: re.Pattern[str]) -> list[str]:
    """Named products the question requires the record to mention.

    Names the capability vocabulary already covers are dropped: they describe the
    job, not the specific project or variant the request insists on.
    """
    found: list[str] = []
    for match in re.finditer(r"\b[A-Z][A-Za-z0-9.+#-]{1,}", question):
        word = match.group(0).casefold().strip(".")
        before = question[: match.start()].rstrip()
        if not before or before[-1] in ".!?:\"'“‘":
            continue
        if (
            word in _CAPITAL_STOP
            or word in _ECOSYSTEM_WORDS
            or word.removesuffix(".js") in _ECOSYSTEM_WORDS
            or anchor.search(word)
        ):
            continue
        if word not in found:
            found.append(word)
    return found[:3]


def _mentions(pick: Pick, constraints: list[str]) -> bool:
    squashed = re.sub(r"[.\s]", "", _text(pick))
    return all(re.sub(r"[.\s]", "", word) in squashed for word in constraints)


def _named_project(question: str) -> str | None:
    """A project the question already names is left to exact lookup.

    A quoted phrase is not a name: no registry identifier contains a space, so a
    multi-word quotation after a category noun is a description the record is
    expected to publish, and the request still has to be resolved by its job.
    """
    for pattern in (
        software_media._SCOPED,
        software_media._COORDINATE,
        software_media._INSTALL_TARGET,
        _QUOTED_AFTER_KIND,
    ):
        if match := pattern.search(question):
            name = " ".join(str(match.group("name")).split())
            if name and " " not in name:
                return name
    return software_media._quoted_name(question)


def _describing_kinds(text: str) -> list[str]:
    """Category nouns from the question that a project would use of itself."""
    found: list[str] = []
    for word in re.findall(r"[a-z]{3,}", text):
        noun = word.removesuffix("s")
        if noun in _DESCRIBED_KINDS and noun not in found:
            found.append(noun)
    return found


def _query(terms: str, describing: list[str], registry: str) -> str:
    """Registries differ in how many words their relevance ranking tolerates."""
    if len(terms.split()) > 1:
        return terms
    room = {"nuget": 2, "rubygems": 2}.get(registry, 4)
    words = terms.split()
    for noun in describing:
        if len(words) >= room:
            break
        if noun not in words:
            words.append(noun)
    return " ".join(words[:room])


def _registry_search(registry: str, words: str) -> RecordCall:
    if registry == "pypi":
        return call("wikipedia", "pages.search", query=f"Python {words}", limit=8)
    if registry == "crates":
        return call("crates", "crates.search", query=words, sort="downloads", limit=20)
    if registry == "rubygems":
        return call("rubygems", "gems.search", query=words)
    return call(registry, "packages.search", query=words, limit=20)


_PURPOSE = re.compile(
    r"\b(?:for|to|when|whenever|while|before|after|during|once|until|without|using|"
    r"with|through|via)\b(?P<clause>[^.?!;:]{2,80})",
    re.I,
)

# Request framing rather than task vocabulary: the audience, what it does with the
# artifact, and the modal frame the sentence puts around that action.  These words
# describe the adopting request, never the job the package performs.
_FRAMING = frozenset(
    "install installs installing installed usage use uses using used adopt adopts "
    "adopting adopted depend depends depending rely relies relying relied choose "
    "chooses choosing pick picks picking reach reaches reaching turn turns turning "
    "work works working need needs needing want wants wanting take takes taking get "
    "gets got build builds building projects project developers developer teams team "
    "programmers engineers scientists analysts practitioners users user applications "
    "programs shops studios people anyone everybody "
    "must should shall will would can could may might ought do does did done have has "
    "had".split()
)


def _job_terms(clause: str) -> list[str]:
    """The task vocabulary of a purpose clause, in the order it is written."""
    clause = re.sub(
        r"^(?:they|we|you|I)\s+(?:touch|tackle|handle|approach|start on|deal with)\s+",
        "", clause.strip(), flags=re.I,
    )
    terms: list[str] = []

    def framing(word: str) -> bool:
        return (
            word in _FILLER or word in _FRAMING or word in _ECOSYSTEM_WORDS or word in _CAPITAL_STOP
        )

    for word in re.findall(r"[a-z][a-z0-9]{2,}", clause.lower()):
        if framing(word) or word in _DESCRIBED_KINDS or _KIND.fullmatch(word):
            continue
        term = next(iter(_words(word)), word)
        if framing(term) or term in terms:
            continue
        terms.append(term)
    return terms


def _role_question(question: str) -> bool:
    """Whether the request describes a job in one ecosystem without naming a project."""
    text = question.casefold()
    if (
        "://" in text
        or software_media._SECURITY.search(text)
        or software_media._ACADEMIC.search(text)
    ):
        return False
    if len(software_media._ecosystems(question)) != 1:
        return False
    return bool(_KIND.search(text)) and _named_project(question) is None


def _task_clue(question: str) -> PackageClue | None:
    text = question.casefold()
    if not _role_question(question):
        return None
    registry = _REGISTRIES.get(software_media._ecosystems(question)[0])
    if registry is None:
        return None
    for concept in _CONCEPTS:
        if not (match := concept.trigger.search(text)):
            continue
        if concept.general and re.search(
            rf"\b(?:{'|'.join(sorted(_FORMATS))})\s+$", text[:match.start()]
        ):
            continue
        words = _query(concept.terms, _describing_kinds(text), registry)
        return PackageClue(
            calls=[_registry_search(registry, words)],
            registry=registry,
            phrase=" ".join(match.group(0).split())[:120],
            anchor=concept.anchor,
            shape=concept.shape,
            broad=concept.general or _BROAD.search(text) is not None,
            standard=_STANDARD.search(text) is not None,
            scope=(
                "Registry search for the described job, checked against each project's own "
                "published description, labels and download activity"
            ),
        )
    return None


def _described_clue(question: str) -> PackageClue | None:
    """When a package is unnamed, extract the work described in the purpose clause."""
    if not _role_question(question):
        return None
    text = question.casefold()
    registry = _REGISTRIES.get(software_media._ecosystems(question)[0])
    if registry is None:
        return None
    clause = _PURPOSE.search(question)
    # The job phrase is what the connective introduces up to the next comma; a
    # single word there names one record ("the record for dome"), not a job.
    phrase = clause["clause"].split(",")[0] if clause else ""
    terms = _job_terms(phrase)[:4]
    if len(terms) < 2:
        return None
    words = _query(" ".join(terms), _describing_kinds(text), registry)
    return PackageClue(
        calls=[_registry_search(registry, words)],
        registry=registry,
        phrase=words[:120],
        anchor="|".join(rf"\b{re.escape(term)}(?:s|es)?\b" for term in terms),
        broad=_BROAD.search(text) is not None,
        standard=_STANDARD.search(text) is not None,
        scope=(
            "Registry search for the job the request states, checked against each "
            "project's own published description and usage evidence"
        ),
    )


def interpret(question: str) -> PackageClue | None:
    if (clue := _task_clue(question)) is not None:
        return clue
    if not (software_media.wants_package_suggestion(question) or _role_question(question)):
        return None
    choices = software_media._ecosystems(question)
    if len(choices) != 1:
        return None
    ecosystem = choices[0]
    text = question.casefold()
    quoted = _quoted(text)
    if (
        ecosystem == "node"
        and len(quoted) == 2
        and re.search(r"\b(?:combin\w*|fus\w+|blend\w+|merg\w+|portmanteau)\b", text)
        and _NAME_ORIGIN.search(text)
    ):
        first, second = quoted
        if all(re.fullmatch("[a-z]{3,30}", part) for part in quoted):
            return PackageClue(
                calls=[call("npmjs", "packages.search", query=first[:2], limit=20)],
                registry="npmjs",
                blend=(first, second),
                phrase=" ".join(quoted),
                scope="Package name fragments checked against npm package families",
            )

    if ecosystem == "ruby" and len(quoted) == 1 and " " in quoted[0]:
        return PackageClue(
            calls=[call("rubygems", "gems.search", query=quoted[0])],
            phrase=quoted[0],
            registry="rubygems",
            scope="Exact phrase in a gem's published description",
        )
    if ecosystem == "python" and (
        topic := re.search(
            r"\b(?:doing|for|supports?|handles?) (?:any |a )?([\w-]+(?: [\w-]+){0,3}?)"
            r"(?: work)? (?:in|using|with) python\b",
            text,
        )
    ):
        phrase = topic[1]
        # The reference page has to carry the job vocabulary itself; the index
        # then confirms the project name.  Without this the words are matched
        # against a lead paragraph that often never uses them.  Connectives are
        # not vocabulary, and a plural in the page still states the same job.
        vocabulary = [
            word
            for word in re.findall(r"[a-z0-9-]{3,}", phrase)
            if word not in _FILLER and word not in _ECOSYSTEM_WORDS
        ]
        return PackageClue(
            calls=[call("wikipedia", "pages.search", query=f"Python {phrase}", limit=8)],
            phrase=phrase,
            registry="pypi",
            anchor="|".join(rf"\b{re.escape(word)}(?:s|es)?\b" for word in vocabulary) or None,
            scope="Project descriptions cross-checked against the Python package index",
        )
    if ecosystem == "node" and (
        topic := re.search(
            r"\b([\w-]+ (?:framework|parser|bundler|compiler|middleware|renderer|client|server))\b",
            text,
        )
    ):
        return PackageClue(
            calls=[call("npmjs", "packages.search", query=topic[1], limit=15)],
            phrase=topic[1],
            registry="npmjs",
            scope="npm descriptions and homepage",
        )
    if ecosystem == "rust" and (topic := re.search(r"\b([a-z-]{4,30}) crate\b", text)):
        # "which crate is it?" refers back to the described job; it names nothing.
        if topic[1] not in ("rust", "cargo", "this", "that", "which", "some"):
            return PackageClue(
                calls=[call("crates", "crates.search", query=topic[1], sort="downloads", limit=20)],
                phrase=topic[1],
                registry="crates",
                scope="Crates sorted by total downloads with a matching description",
            )
    if ecosystem == "php" and (
        topic := re.search(
            r"\bfor (?:application |web |server )?([a-z-]{3,40})(?:,| in| with) php\b", text
        )
    ):
        return PackageClue(
            calls=[call("packagist", "packages.search", query=topic[1], limit=10)],
            phrase=topic[1],
            registry="packagist",
            scope="PHP implementations matching the topic in Packagist",
        )
    return _described_clue(question)


def _summary(p: Pick) -> str:
    return str(p.record.facts.get("summary") or "").casefold()


def _downloads(p: Pick) -> int:
    count = p.record.facts.get("downloads")
    if isinstance(count, dict):
        count = count.get("monthly")
    return count if type(count) is int else -1


def _rank(
    pick: Pick, route: PackageClue, question: str, shape: re.Pattern[str] | None
) -> tuple[int, int, int, int]:
    """Order registry hits by the evidence the question actually asked for."""
    text = _text(pick)
    shaped = 1 if shape is not None and shape.search(text) else 0
    covered = _coverage(question, text)
    specific = len(_FORMATS.intersection(re.findall(r"[a-z]+", text)))
    downloads = _downloads(pick)
    if route.standard and route.broad:
        return (shaped, -specific, downloads, covered)
    if route.standard:
        return (shaped, downloads, covered, -specific)
    if route.broad:
        return (-specific, covered, shaped, downloads)
    return (covered, shaped, -specific, downloads)


def _family_members(picks: list[Pick]) -> list[Pick]:
    """Records named as a suffixed part of another candidate in the same result set.

    A split-out part of a project (``root-core``, ``root_macros``) publishes much
    of the root's wording and is installed whenever the root is, so on usage or
    wording alone it can outrank the project it belongs to.  The naming relation
    is the evidence: it only counts when the root is itself a candidate.
    """
    names = {pick.record.title.lower() for pick in picks}
    return [
        pick
        for pick in picks
        if any(
            pick.record.title.lower().startswith(root + separator)
            for root in names
            for separator in "-_."
        )
    ]


def _basis(route: PackageClue) -> str:
    if route.standard:
        return (
            "Selected as the most downloaded record whose own description covers the job. "
            "Registry download counts include automated installs and cannot establish "
            "market share."
        )
    return (
        "Selected by the wording of the project's own description, labels and download "
        "activity. A record with equal evidence would have been reported as ambiguous."
    )


async def _select(run: Run, route: PackageClue, picks: list[Pick]) -> list[Row]:
    assert route.anchor
    anchor = re.compile(route.anchor)
    matched = [p for p in picks if anchor.search(_text(p))]
    if not matched:
        run.note("No registry record described the requested job.", incomplete=True)
        return []
    constraints = _constraints(run.request.question, anchor)
    if route.broad:
        # A data format in a use case need not appear in a framework's description.
        constraints = [word for word in constraints if word not in _FORMATS]
    if constraints and (narrowed := [p for p in matched if _mentions(p, constraints)]):
        matched = narrowed
    if route.standard and route.registry == "packagist":
        implementations = [
            p for p in matched if not re.search(r"\b(?:interface|bundle|bridge)\b", _summary(p))
        ]
        if implementations:
            matched = implementations
    # A request for the project its audience adopts wants a working implementation.
    # A shared interface, adapter or wrapper of another artifact is a dependency of
    # the projects that do the job, not a project that does it.
    if (route.broad or route.standard) and (
        standalone := [p for p in matched if not _binds_other(p)]
    ):
        matched = standalone
    if route.broad or route.standard:
        parts = _family_members(matched)
        if len(parts) < len(matched):
            matched = [p for p in matched if p not in parts]
    shape = re.compile(route.shape) if route.shape else None
    ordered = sorted(
        matched, key=lambda p: _rank(p, route, run.request.question, shape), reverse=True
    )
    top = _rank(ordered[0], route, run.request.question, shape)
    if len(ordered) > 1 and _rank(ordered[1], route, run.request.question, shape) == top:
        run.note(
            "Several registry records fit the described job and the question does not single "
            "one out.",
            incomplete=True,
        )
        return []
    run.note(_basis(route))
    return [await _package_row(run, route, ordered[0])]


def _project_name(title: str) -> str | None:
    name = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()
    return software_media._normalize(name, "python")


async def _from_reference(run: Run, route: PackageClue, picks: list[Pick]) -> list[Row]:
    """PyPI has no topic search: take the name from a public page, confirm the record."""
    assert route.anchor
    anchor = re.compile(route.anchor)
    # A matching task alone can point to software in a different ecosystem.
    pages = [
        p
        for p in picks
        if re.search(r"\b(?:python|pypi)\b", _text(p)) and anchor.search(_text(p))
    ]
    if not pages:
        run.note("No Python reference page described the requested job.", incomplete=True)
        return []
    question = run.request.question
    ranked = sorted(pages, key=lambda p: _coverage(question, _text(p)), reverse=True)
    for page in ranked[:2]:
        name = _project_name(page.record.title)
        if name is None:
            continue
        details = await run.read(call("pypi", "packages.get", project=name), 1)
        if not details:
            continue
        row = details[0].row()
        row.fields.update({"reference_" + k: cell for k, cell in page.row().fields.items()})
        run.note(
            "Selected from a public reference page that describes the job; the package index "
            "confirms the project name. Other projects doing the same work were not compared."
        )
        return [row]
    run.note("The package index did not confirm a project for that job.", incomplete=True)
    return []


async def _blend(run: Run, clue: PackageClue, picks: list[Pick]) -> list[Row]:
    assert clue.blend
    start, tail = clue.blend
    families: dict[str, Pick] = {}
    for p in picks:
        # Subpackages are discovery hints only. Confirm the root's own registry record.
        name = p.record.title.partition(".")[0]
        if name.endswith(tail) and name[: -len(tail)] in (start, start[:-1]):
            families.setdefault(name, p)
    if len(families) != 1:
        run.note("The fragments did not resolve to one catalog name.", incomplete=True)
        return []
    name, reference = next(iter(families.items()))
    for p in await run.read(
        call("npmjs", "packages.search", query=name, limit=5), 5, columns=("downloads",)
    ):
        if p.record.title == name:
            row = p.row()
            row.fields["name_clue"] = reference.fact("title")
            run.note("Package spelling verified. Name origin remains unknown.")
            return [row]
    return []


async def collect(run: Run, route: PackageClue) -> list[Row]:
    picks = (
        await run.read_many(
            route.calls, 8 if route.registry == "pypi" else 20, columns=("downloads",)
        )
    )[0]
    if route.anchor:
        if route.registry == "pypi":
            return await _from_reference(run, route, picks)
        return await _select(run, route, picks)
    if route.blend:
        return await _blend(run, route, picks)
    words = _words(route.phrase)
    if route.registry == "pypi":
        projects = [
            p
            for p in picks
            if re.fullmatch(r"[\w.-]+", p.record.title, re.ASCII)
            and "python" in _summary(p)
            and words <= _words(_summary(p))
        ]
        if len(projects) != 1:
            run.note("No unique project description. Specify the project name.", incomplete=True)
            return []
        page = projects[0]
        registry = await run.read(
            call("pypi", "packages.get", project=page.record.title.lower()), 1
        )
        if (
            registry
            and registry[0].record.title.casefold() == page.record.title.casefold()
            and words.intersection(_words(_summary(registry[0])))
        ):
            row = registry[0].row()
            row.fields.update({"reference_" + k: cell for k, cell in page.row().fields.items()})
            run.note("The public description and project index agree on this name and topic.")
            return [row]
        run.note("The Python package index did not confirm this project.", incomplete=True)
        return []
    matches = [p for p in picks if words and words <= _words(_summary(p))]
    if route.registry == "rubygems":
        matches = [p for p in matches if route.phrase in _summary(p)]
    if route.registry == "packagist":
        matches = [
            p for p in matches if not re.search(r"\b(?:interface|bundle|bridge)\b", _summary(p))
        ]
    if not matches:
        run.note("No registry description supported the package clues.", incomplete=True)
        return []
    ordered = sorted(matches, key=_downloads, reverse=True)
    if len(ordered) > 1 and _downloads(ordered[0]) == _downloads(ordered[1]):
        run.note("Several projects match the supplied clues.", incomplete=True)
        return []
    pick = ordered[0]
    run.note(
        "Selected by description and downloads on the retrieved page. Registry downloads "
        "include automated installs and cannot establish market share."
    )
    return [await _package_row(run, route, pick)]


async def _package_row(run: Run, route: PackageClue, pick: Pick) -> Row:
    result = pick.row()
    if route.registry == "npmjs" and re.search(
        r"\b(?:homepage|website|site|url|home page|official link)\b", run.request.question, re.I
    ):
        if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", pick.record.title, re.ASCII):
            result.gaps["homepage"] = "No valid registry package name."
            return result
        details = await run.read(call("npmjs", "packages.get", package=pick.record.title), 1)
        if not details or details[0].record.id != pick.record.id:
            result.gaps["homepage"] = "The registry could not confirm this package's homepage."
        else:
            result = details[0].row()
            result.fields["catalog_url"] = pick.fact("url")
            if pick.record.facts.get("downloads"):
                result.fields["downloads"] = pick.fact("facts.downloads")
    return result
