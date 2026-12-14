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


# A double-quoted span is a literal wherever it ends (a published description may
# carry commas and apostrophes); a single-quoted one is only a bare word or phrase.
_QUOTATION = re.compile(
    r"""(?<!\w)(?:"([^"\n]{2,160})"|“([^”\n]{2,160})”|['‘]([\w -]{2,100})['’])(?!\w)"""
)


def _quoted(text: str) -> list[str]:
    return [next(group for group in match.groups() if group) for match in _QUOTATION.finditer(text)]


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


_TIED = "Several registry records fit the described job and the question does not single one out."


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


def _legacy_interpret(question: str) -> PackageClue | None:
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
        run.note(_TIED, incomplete=True)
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
    if isinstance(route, PackageIdentity):
        return await _identify(run, route)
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


# --------------------------------------------------------------------------- identity
# A request that identifies one project by what it is, or by a name it states
# loosely, is read the way a person reads a registry: a stated name is a
# candidate until the record behind it publishes the description the request
# gives, and a description is a search whose hits are judged by how much of the
# request their own published text covers.  Nothing here knows a project: the
# evidence is the registry's wording, never a keyword's resemblance to a name.


class PackageIdentity(PackageClue):
    """Resolve the one project a request names or describes.

    ``fallback`` is the interpretation the request would have received without
    this route.  When one exists it runs first and is kept only if the record it
    selects publishes the description the request gives; otherwise the registry
    is read for the stated name and description.
    """

    fallback: Route | None = None
    fallback_first: bool = False


class _Name(NamedTuple):
    text: str
    cue: int  # 1 naming act, 2 apposition, 3 capitalised or identifier-shaped
    variants: tuple[str, ...]

    @property
    def strong(self) -> bool:
        return self.cue <= 2


class _Subject(NamedTuple):
    registry: str
    names: tuple[_Name, ...]
    clauses: tuple[tuple[str, ...], ...]  # content tokens of each descriptive clause
    excluded: frozenset[str]  # identifiers the request rules out
    kinds: frozenset[str]  # stems of the kind of project asked for: parser, client, ...
    quotes: tuple[str, ...] = ()  # multi-word phrases the request quotes as a description
    reach: frozenset[str] = frozenset()  # stems of every content word the request states


_ECOSYSTEM_KEY = {
    "pypi": "python",
    "npmjs": "node",
    "crates": "rust",
    "rubygems": "ruby",
    "packagist": "php",
    "nuget": "dotnet",
}

# Registry reads: (capability, option) for an exact record, and the search call.
_EXACT = {
    "pypi": ("packages.get", "project"),
    "npmjs": ("packages.get", "package"),
    "crates": ("crates.get", "crate"),
}
_SEARCH = {
    "npmjs": "packages.search",
    "crates": "crates.search",
    "rubygems": "gems.search",
    "packagist": "packages.search",
    "nuget": "packages.search",
}

# Closed-class vocabulary of the request itself - how it asks, which attribute it
# wants back and what it calls the thing - never of the project's job.
_REQUEST = frozenset(
    "which what who whom whose where when why how does do did is are was were be been being "
    "has have had can could would should will may might publish publishes published "
    "publisher say says said state states stated list lists listed give gives given tell "
    "tells show shows call calls called itself themselves named name names known describe "
    "describes described describing billed advertised marketed labelled labeled "
    "description descriptions summary summaries record "
    "records entry entries page pages registry registries metadata field fields attribute "
    "attributes licence license licenses licences expression expressions homepage homepages "
    "website websites site sites url urls link links address version versions repository "
    "source maintainer maintainers author authors latest current official exact project "
    "projects package packages provide provides providing offer offers offering carry "
    "carries identify identifies find finds there under download downloads weekly monthly "
    "daily total count many much number".split()
)
_FUNCTION = frozenset("for using used via per".split())
_CONTAINERS = frozenset(
    "library libraries module modules crate crates gem gems dependency dependencies "
    "artifact artifacts".split()
)
_DESCRIPTION_LINE = re.compile(r"\b(?:summary|description|title|tagline)\s+line\b", re.I)
_CLAUSE_BREAK = re.compile(
    r"[,;?!()\[\]]+|:\s|\.\s|\s[-–—]\s|"
    r"\b(?:and|but|so|because|while|whereas)\s+"
    r"(?=(?:what|which|how|where|who|when|it|its|is|does)\b)",
    re.I,
)
# How a request introduces what the project is or does.  A question with none of
# these only asks about an attribute of something else.
_INTRODUCES = re.compile(
    r"\b(?:(?:is|are|was)\s+(?:an?|the|one)|(?:described|billed|advertised|known|marketed)\s+as|"
    r"(?:calls|describes|bills|advertises|labels|presents)\s+(?:itself|themselves)|"
    r"provid(?:e|es|ing)|offers?|gives?|implements?|supports?|handles?|lets?|allows?|"
    r"enables?|supplies|delivers?|wraps?|parses?|renders?|generates?|helps?|used\s+(?:for|to)|"
    r"for|that)\b|^\s*(?:the|an?)\b",
    re.I,
)
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+#_'-]*")
_APPOSITIVE = re.compile(
    r"(?P<head>(?:[A-Z][\w.+#-]*\s+){0,3}[\w@./+#-]{2,}),\s+(?:the|a|an|its)\s"
)
_NAMING = re.compile(
    r"\b(?:known\s+as|dubbed|branded\s+as)\s+(?:the\s+)?"
    r"(?P<run>[\w.+#@/-]+(?:\s+(?:[A-Z][\w.+#-]*|\d[\w.]*)){0,3})"
)
_CAPITALISED = re.compile(
    r"(?<![\w.@/-])(?P<run>[A-Z][\w.+#-]*(?:\s+(?:[A-Z][\w.+#-]*|\d[\w.]*)){0,3})"
)
_IDENTIFIER_SHAPE = re.compile(
    r"\b(?:[a-z]+\d+[a-z\d]*|[a-z0-9]+(?:_[a-z0-9]+)+|[a-z]+[A-Z][A-Za-z]*)\b"
)
_VENDOR_SLASH = re.compile(r"(?<![\w@/.-])[a-z0-9][\w.-]*/[a-z0-9][\w.-]*(?![\w/])")
# The words a request uses for the parts of a coordinate: "give its vendor/name" asks
# for the answer's shape and names no project.
_SLOT = frozenset(
    "vendor name owner repo repository group artifact namespace package project org "
    "organization organisation scope user author publisher id".split()
)
_PLURAL_REQUEST = re.compile(
    # "crates.io" names the registry; only the bare plural asks for several projects.
    r"\b(?:packages|libraries|crates|gems|modules|alternatives|options|candidates)\b(?!\.\w)"
    r"|\b(?:recommend|browse|compare|top|best|rank)\b",
    re.I,
)


def _stop(token: str) -> bool:
    """A token no registry identifier or description is built from."""
    folded = token.casefold().strip(".")
    return (
        folded in _REQUEST
        or folded in _CONTAINERS
        or folded in _FUNCTION
        or folded in software_media._CONNECTIVE
        or folded in _ECOSYSTEM_WORDS
        or folded.removesuffix(".js").removesuffix(".io") in _ECOSYSTEM_WORDS
        or len(folded) < 3
        or folded.isdigit()
    )


def _positive(question: str) -> tuple[str, frozenset[str]]:
    """The question without ruled-out clauses, plus the identifiers those clauses name."""
    excluded: set[str] = set()
    for clause in _NEGATED_CLAUSE.finditer(question):
        for token in re.findall(r"[\w@.+#-]+(?:/[\w.+#-]+)+|[\w.+#-]+", clause.group(0)):
            if any(mark in token.strip(".") for mark in "/.-_"):
                excluded.add(token.casefold().strip(".,"))
    positive = _NEGATED_CLAUSE.sub(" ", question)
    return _DESCRIPTION_LINE.sub(" ", positive), frozenset(excluded)


def _trim(run: str) -> list[str]:
    """Drop grammar, ecosystem labels and acronyms from the edges of a capitalised run."""
    tokens = run.split()

    def edge(token: str) -> bool:
        bare = token.strip(".,")
        if bare.isdigit():
            return False
        return (
            _stop(bare)
            or (bare.isupper() and len(bare) <= 4 and not any(c.isdigit() for c in bare))
            or bare.casefold() in software_media._FORMATS
            or bare.casefold() in software_media._VENDOR_STOP
        )

    while tokens and edge(tokens[0]):
        tokens.pop(0)
    while tokens and edge(tokens[-1]):
        tokens.pop()
    return tokens


def _variants(tokens: list[str], registry: str) -> tuple[str, ...]:
    ecosystem = _ECOSYSTEM_KEY[registry]
    spellings = [tokens[0]] if len(tokens) == 1 else ["".join(tokens), "-".join(tokens)]
    found: list[str] = []
    for spelling in spellings:
        normal = software_media._normalize(spelling, ecosystem)
        if normal and normal not in found:
            found.append(normal)
    return tuple(found)


def _names(positive: str, registry: str) -> list[_Name]:
    found: dict[str, _Name] = {}

    def add(tokens: list[str], cue: int) -> None:
        variants = _variants(tokens, registry) if tokens else ()
        key = re.sub(r"[^a-z0-9]", "", "".join(tokens).casefold())
        if variants and key and (key not in found or cue < found[key].cue):
            found[key] = _Name(" ".join(tokens), cue, variants)

    for match in _NAMING.finditer(positive):
        run = match["run"].split()
        words = run[:1] if run[0][:1].islower() else _trim(match["run"])
        if words and not _stop(words[0]):
            add(words, 1)
    for match in _APPOSITIVE.finditer(positive):
        words = match["head"].split()
        words = words[-1:] if words[-1][:1].islower() else (_trim(match["head"]) or words[-1:])
        if words and not _stop(words[-1]) and words[-1].casefold() not in software_media._FORMATS:
            add(words, 2)
    for match in _CAPITALISED.finditer(positive):
        before = positive[: match.start()].rstrip()
        words = _trim(match["run"])
        if not words or ((not before or before[-1] in ".!?") and len(words) == 1):
            continue
        add(words, 3)
    for match in _IDENTIFIER_SHAPE.finditer(positive):
        if not _stop(match.group(0)):
            add([match.group(0)], 3)
    return sorted(found.values(), key=lambda name: name.cue)[:4]


def _clauses(
    positive: str, names: list[_Name]
) -> tuple[tuple[tuple[str, ...], ...], tuple[str, ...]]:
    """The descriptive clauses of a request, with the project's own name taken out.

    Only a name the request states unmistakably - a naming act or an apposition -
    leaves the description: a capitalised word may equally belong to the
    description itself ("Unit Testing framework"). A single word between commas
    ("SQL Server, MySQL, Sqlite") is no clause but still part of what the request
    says, so it is returned apart as a loose word.
    """
    stated = {
        token.casefold()
        for name in names
        if name.strong
        for token in re.findall(r"[\w.+#@/-]+", name.text)
    }
    found: list[tuple[str, ...]] = []
    loose: list[str] = []
    introduced = False
    # A quoted phrase is one description: its commas separate adjectives of the same
    # project, not clauses, and a phrase of several words can only be a description.
    quotes: list[str] = []

    def lift(match: re.Match[str]) -> str:
        phrase = next(group for group in match.groups() if group)
        if " " in phrase.strip():
            quotes.append(phrase)
            return " "
        return match.group(0)

    rest = _QUOTATION.sub(lift, positive)
    for clause in (*quotes, *_CLAUSE_BREAK.split(rest)):
        tokens = [
            token.strip(".'_-")
            for token in _TOKEN.findall(clause)
            if token.casefold().strip(".'_-") not in stated
        ]
        content = tuple(token for token in tokens if token and not _stop(token))
        if len(content) >= 2:
            found.append(content)
            introduced |= clause in quotes or _INTRODUCES.search(clause) is not None
        elif content:
            loose.extend(content)
    return (tuple(found), tuple(loose)) if introduced else ((), ())


def _stated_name(positive: str) -> bool:
    """Whether the request gives a name the established exact lookup already handles."""
    return bool(
        software_media._INSTALL_TARGET.search(positive)
        or software_media._SCOPED.search(positive)
        or software_media._COORDINATE.search(positive)
        or software_media._NAMED.search(positive)
        or any(
            not all(part in _SLOT for part in match.group(0).casefold().split("/"))
            for match in _VENDOR_SLASH.finditer(positive)
        )
        or software_media._quoted_name(positive)
    )


def _subject(question: str) -> _Subject | None:
    choices = software_media._ecosystems(question)
    registry = _REGISTRIES.get(choices[0]) if len(choices) == 1 else None
    if registry is None:
        return None
    text = " ".join(question.split())
    if (
        "://" in text
        or software_media._SECURITY.search(text)
        or software_media._ACADEMIC.search(text)
        or not software_media._package_context(text)
        or _STANDARD.search(text)
        or _BROAD.search(text)
        or _PLURAL_REQUEST.search(text)
        or software_media._limit(text)
    ):
        return None
    positive, excluded = _positive(text)
    # A quoted word is a name or a fragment of one, never a description: it is
    # looked up as written, or asked about as a fusion, by the established route.
    if _stated_name(positive) or any(
        " " not in software_media._clean(q.group(1))
        for q in software_media._QUOTED.finditer(positive)
    ):
        return None
    names = _names(positive, registry)
    clauses, loose = _clauses(positive, names)
    if not clauses or (registry not in _SEARCH and not names):
        return None
    spoken = " ".join(token for clause in clauses for token in clause).casefold()
    kinds = frozenset(_words(" ".join(_describing_kinds(spoken))))
    quotes = tuple(phrase for phrase in _quoted(positive) if len(phrase.split()) >= 3)
    reach = frozenset(
        _words(" ".join([*(token for clause in clauses for token in clause), *loose]))
    )
    return _Subject(registry, tuple(names), clauses, excluded, kinds, quotes, reach)


def _search_texts(subject: _Subject) -> list[str]:
    """Query texts for the descriptive clauses, then the three most distinctive words."""
    texts = []
    for clause in subject.clauses:
        words = list(dict.fromkeys(token.casefold() for token in clause))[:8]
        texts.append(" ".join(words))
    keywords = sorted({t.casefold() for clause in subject.clauses for t in clause}, key=len)
    if len(keywords) > 3:
        texts.append(" ".join(keywords[-3:]))
    return list(dict.fromkeys(texts))


def _search_call(registry: str, text: str, *, popular: bool = False) -> RecordCall:
    if registry == "rubygems":
        return call(registry, _SEARCH[registry], query=text)
    if popular:
        return call(registry, _SEARCH[registry], query=text, sort="downloads", limit=20)
    return call(registry, _SEARCH[registry], query=text, limit=20)


def _name_calls(subject: _Subject, *, strong: bool, variants: int) -> list[RecordCall]:
    calls: list[RecordCall] = []
    for name in subject.names:
        if name.strong != strong:
            continue
        for variant in name.variants[:variants]:
            if variant.casefold() in subject.excluded:
                continue
            if subject.registry in _EXACT:
                capability, option = _EXACT[subject.registry]
                calls.append(call(subject.registry, capability, **{option: variant}))
            else:
                calls.append(_search_call(subject.registry, variant))
    return calls


def _first_reads(subject: _Subject) -> list[RecordCall]:
    """Stated names, then the descriptions that need no further evidence to try."""
    calls = _name_calls(subject, strong=True, variants=1)[:2]
    if subject.registry in _SEARCH:
        # A published description is indexed as written. Its punctuation carries
        # the phrase boundaries that a bag of its words loses.
        calls.extend(_search_call(subject.registry, phrase) for phrase in subject.quotes[:1])
        clauses = _search_texts(subject)[: len(subject.clauses)]
        calls.extend(_search_call(subject.registry, text) for text in clauses[:2])
        if subject.registry == "crates":
            # Its relevance order misses the long-established project that states the
            # same job in a few words; the same search ordered by use does not.
            calls.append(_search_call(subject.registry, clauses[0], popular=True))
    return calls


def _more_reads(subject: _Subject) -> list[RecordCall]:
    """Every other spelling of every candidate name and the remaining descriptions."""
    calls = _name_calls(subject, strong=True, variants=3)
    calls += _name_calls(subject, strong=False, variants=3)[:2]
    if subject.registry in _SEARCH:
        calls.extend(_search_call(subject.registry, t) for t in _search_texts(subject)[2:][:2])
    first = _first_reads(subject)
    return [c for c in calls if c not in first]


def _identity(question: str, legacy: PackageClue | None) -> PackageIdentity | None:
    subject = _subject(question)
    if subject is None:
        return None
    first = _first_reads(subject)
    # A stated name is the strongest evidence there is, so it is read before the
    # established interpretation is tried.
    stated = any(name.strong for name in subject.names)
    fallback: Route | None = legacy
    if fallback is None:
        generic = software_media.interpret(question)
        fallback = generic if generic is not None and generic.calls else None
    # Only an established task reading is tried first; a plain lookup built from
    # the question's own words is the last resort, not the first.
    use_fallback = isinstance(fallback, PackageClue) and not stated
    if not first and not use_fallback:
        return None
    base = (fallback.calls if use_fallback and fallback else first) or first
    return PackageIdentity(
        calls=list(base),
        alternatives=[c for c in (*first, *(fallback.calls if fallback else [])) if c not in base],
        registry=subject.registry,
        phrase=" ".join(subject.clauses[0])[:120],
        scope=(
            "Registry records for the named or described project, accepted only when "
            "the record's own published text supports the request"
        ),
        fallback=fallback,
        fallback_first=use_fallback,
        **(
            {
                key: getattr(legacy, key)
                for key in ("blend", "anchor", "shape", "broad", "standard")
            }
            if legacy
            else {}
        ),
    )


def _literal(legacy: PackageClue | None, question: str) -> bool:
    """Whether the established reading rests on wording the question quotes.

    Quoted fragments of a name and a quoted phrase from a description are
    literal evidence; they are looked up as written, never re-read as a topic.
    """
    return legacy is not None and (
        legacy.blend is not None
        or (
            legacy.registry == "rubygems"
            and legacy.anchor is None
            and any(" " in quoted for quoted in _quoted(question.casefold()))
        )
    )


def interpret(question: str) -> PackageClue | Route | None:
    legacy = _legacy_interpret(question)
    if _literal(legacy, question):
        return legacy
    if found := _identity(question, legacy) or legacy:
        return found
    # PyPI cannot search descriptions: a request that describes a project without naming
    # it is asked for the name rather than taken for another domain.
    if (
        software_media._ecosystems(question) == ["python"]
        and software_media.wants_package_suggestion(question)
        and (route := software_media._package_route(question)) is not None
        and route.clarify
    ):
        return route
    return None


class _Fit(NamedTuple):
    named: bool
    kind: bool
    coverage: float  # share of the request's words the record's text carries
    hits: int
    tight: float  # share of the record's own words the request carries
    reach: int = 0  # distinct request words the record's text carries
    verbatim: bool = False  # the record publishes a quoted description as written

    @property
    def score(self) -> float:
        """Harmonic mean: a long description that mentions everything is not a better match."""
        both = self.coverage + self.tight
        return 2 * self.coverage * self.tight / both if both else 0.0


def _fold(value: str) -> str:
    """Words only: case, punctuation and spacing do not change what a text says."""
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _bare(title: str) -> str:
    """A record's own name without its publisher scope."""
    return title.rsplit("/", 1)[-1]


def _fit(pick: Pick, subject: _Subject) -> _Fit:
    present = _words(_text(pick))
    best = (0.0, 0)
    for clause in subject.clauses:
        stems = _words(" ".join(clause))
        hits = sum(1 for stem in stems if _seen(stem, present))
        best = max(best, (hits / len(stems), hits)) if stems else best
    summary = {stem for stem in _words(_summary(pick)) if stem not in software_media._CONNECTIVE}
    slugs = {_slug(variant) for name in subject.names for variant in name.variants}
    published = _fold(_summary(pick))
    return _Fit(
        _slug(_bare(pick.record.title)) in slugs,
        all(_seen(kind, present) for kind in subject.kinds),
        best[0],
        best[1],
        best[1] / max(len(summary), 1),
        sum(1 for stem in subject.reach if _seen(stem, present)),
        any(_fold(phrase) in published for phrase in subject.quotes),
    )


def _qualified(fit: _Fit, subject: _Subject) -> bool:
    """Whether a record's own wording supports the request enough to answer it."""
    widest = max(len(clause) for clause in subject.clauses)
    if fit.named:
        return fit.hits >= 1 and fit.coverage >= 0.5
    # A long request carries context words no record repeats; several distinct
    # shared words are then as good as a high proportion.
    return (fit.hits >= min(2, widest) and fit.coverage >= 0.6) or fit.hits >= 4


def _derives(record: str, root: str) -> bool:
    """Whether a record's name is the root's name republished, extended or embedded."""
    name, base = _bare(record).casefold(), _bare(root).casefold()
    if name == base:
        return "/" in record and "/" not in root
    # A republished copy may carry a release number on the root's name: FluentValidation9.
    return bool(re.search(r"(?:^|[-_.])" + re.escape(base) + r"\d*(?:[-_.]|$)", name))


# How far ahead of every other supported record a match must be to stand alone: a
# record that carries nearly all of the description needs less of a lead than one
# that carries only part of it.
_MARGIN_FULL = 0.1
_MARGIN_PARTIAL = 0.25


def _settle(picks: dict[str, Pick], subject: _Subject) -> tuple[list[Pick], str]:
    """Pick the one record the evidence supports, or report why none can be chosen."""
    scored = [
        (pick, fit)
        for pick in picks.values()
        if pick.record.title.casefold() not in subject.excluded
        and _qualified(fit := _fit(pick, subject), subject)
    ]
    if not scored:
        return [], "none"
    if verbatim := [item for item in scored if item[1].verbatim]:
        # The request quotes a description: a record that publishes it as written
        # outranks records that only share some of its words.
        scored = verbatim
    scored.sort(
        key=lambda item: (item[1].named, item[1].kind, item[1].reach, item[1].score), reverse=True
    )
    lead = scored[0][1]
    margin = _MARGIN_FULL if lead.coverage >= 0.8 else _MARGIN_PARTIAL
    tied = [
        (p, f)
        for p, f in scored
        if f.named == lead.named
        and f.kind == lead.kind
        and f.reach == lead.reach
        and f.score >= lead.score - margin
    ]
    if len(tied) == 1:
        return [tied[0][0]], "unique"
    picked, how = _separate(tied)
    if how == "ambiguous":
        # A longer description scores lower than shorter copies of it, yet says as much
        # of what the request states. Those records are equal evidence, so the original
        # or the one in far wider use may stand among them.
        wide = [
            (p, f)
            for p, f in scored
            if (f.named, f.kind, f.reach) == (lead.named, lead.kind, lead.reach)
            and f.coverage >= lead.coverage
        ]
        if len(wide) > len(tied):
            # Even unresolved, the candidates are the roots of those families, not
            # the copies that the shorter descriptions happen to favour.
            return _separate(wide)
    return picked, how


def _separate(tied: list[tuple[Pick, _Fit]]) -> tuple[list[Pick], str]:
    """Separate records of equal support by naming lineage, then by usage."""
    roots = [p for p, _ in tied]
    tied = [
        (p, f)
        for p, f in tied
        if not any(_derives(p.record.title, r.record.title) for r in roots if r is not p)
    ]
    if len(tied) == 1:
        return [tied[0][0]], "lineage"
    ordered = sorted(tied, key=lambda item: _downloads(item[0]), reverse=True)
    top, second = _downloads(ordered[0][0]), _downloads(ordered[1][0])
    if top > 0 and _downloads(ordered[-1][0]) >= 0 and top >= 10 * second:
        return [ordered[0][0]], "usage"
    return [p for p, _ in ordered[:3]], "ambiguous"


def _selected(run: Run, rows: list[Row]) -> list[Pick]:
    """The retrieved records a set of answer rows cite."""
    picks: list[Pick] = []
    for row in rows:
        cell = next(iter(row.fields.values()))
        if cell.source < len(run.report.sources):
            for record in run.report.sources[cell.source].records:
                if record.id == cell.record_id:
                    picks.append(Pick(cell.source, record))
    return picks


async def _identify(run: Run, route: PackageIdentity) -> list[Row]:
    subject = _subject(run.request.question)
    if subject is None:
        return await _defer(run, route)
    pool: dict[str, Pick] = {}
    legacy_rows: list[Row] = []
    noted = 0
    first = _first_reads(subject)

    async def read(calls: list[RecordCall]) -> None:
        if calls:
            for group in await run.read_many(calls, 20, columns=("downloads",)):
                for pick in group:
                    pool.setdefault(pick.record.id, pick)

    chosen: list[Pick] = []
    how = "none"
    if route.fallback_first:
        # The established reading runs first.  It stands if the record it selects
        # publishes the description given and is also what the evidence in the
        # records it retrieved supports; a tie it reports stands unless that
        # evidence can break it.
        noted = len(run.report.coverage.limitations)
        legacy_rows = await _defer(run, route)
        for index, source in enumerate(run.report.sources):
            # Only the registry's own records can answer; a reference page that
            # helped the established reading is not a package.
            if source.call.provider == route.registry:
                for record in source.records:
                    pool.setdefault(record.id, Pick(index, record))
        chosen, how = _settle(pool, subject)
        picks = _selected(run, legacy_rows)
        if _TIED in run.report.coverage.limitations:
            if how == "ambiguous" or not chosen:
                return legacy_rows
        elif legacy_rows and picks and all(
            (fit := _fit(p, subject)).kind
            and _qualified(fit, subject)
            and fit.coverage >= 0.8
            and (fit.verbatim or not subject.quotes)
            for p in picks
        ):
            # Its own text repeats nearly all of the description.  A partial match
            # could be the best of a poor search, so only this one is kept unread.
            agreed = {p.record.id for p in picks} <= {c.record.id for c in chosen}
            if agreed or not chosen:
                if len(picks) == 1 and len(legacy_rows) == 1:
                    return [await _confirmed(run, route, picks[0], legacy_rows[0])]
                return legacy_rows
        _retract(run, noted)
    if not chosen or route.fallback_first:
        await read(first)
        chosen, how = _settle(pool, subject)
    for step in _more_reads(subject):
        if chosen:
            break
        await read([step])
        chosen, how = _settle(pool, subject)
    if not chosen:
        named = [
            pick
            for pick in pool.values()
            if _fit(pick, subject).named and pick.record.title.casefold() not in subject.excluded
        ]
        if named:
            run.note(
                "A record carries the name the request gives, but its own text does not "
                "repeat the description. It is a candidate.",
                incomplete=True,
            )
            return _doubtful([pick.row() for pick in named[:3]])
        if legacy_rows:
            run.note(
                "The selected record's own text does not support the described job.",
                incomplete=True,
            )
            return _doubtful(legacy_rows)
        rows = await _defer(run, route)
        if rows:
            run.note(
                "A name taken from the question's wording matched a record, but no record's "
                "own text supports the description. It is a candidate.",
                incomplete=True,
            )
        return _doubtful(rows)
    rows = [pick.row() for pick in chosen]
    if how != "ambiguous" and subject.quotes and not any(
        _fit(pick, subject).verbatim for pick in chosen
    ):
        run.note(
            "The request quotes a description, and no retrieved record publishes it as "
            "written. The closest records by wording are candidates.",
            incomplete=True,
        )
        return _doubtful(rows)
    if how == "ambiguous":
        run.note(
            "Several records publish equally good support for the request, and none is "
            "clearly the original. They are candidates.",
            incomplete=True,
        )
        return _doubtful(rows)
    run.note(
        {
            "unique": "Selected because the record's own published text supports the request "
            "better than any other record retrieved.",
            "lineage": "Several records publish the same wording. Selected the one the others "
            "are named after or republish.",
            "usage": "Several records publish the same wording. Selected the one with far "
            "higher download activity, which is not proof of origin.",
        }[how]
    )
    return [await _confirmed(run, route, chosen[0])]


def _doubtful(rows: list[Row]) -> list[Row]:
    """Mark rows as candidates: a lead the evidence does not confirm is not an answer."""
    for row in rows:
        for cell in row.fields.values():
            cell.confidence = "candidate"
    return rows


async def _defer(run: Run, route: PackageIdentity) -> list[Row]:
    """Answer from the interpretation the request would have had without this route."""
    fallback = route.fallback
    if isinstance(fallback, PackageIdentity):
        raise ValueError("A fallback cannot be another identity route")
    if isinstance(fallback, PackageClue):
        return await collect(run, fallback)
    if isinstance(fallback, software_media.PackageRoute) and fallback.selection:
        return await software_media.collect(run, fallback)
    if fallback is not None and fallback.calls:
        size = min(fallback.limit or run.request.limit or 10, run.request.limit or 200)
        picks = [p for group in await run.read_many(fallback.calls, size) for p in group]
        target = fallback.subject.casefold() if fallback.subject else None
        if target:
            exact = [p for p in picks if p.record.title.casefold() == target]
            picks = exact or picks
        rows = [pick.row() for pick in picks]
        if fallback.unique and len(rows) > 1:
            run.note("Several candidates remain. Supply a registry identifier.", incomplete=True)
            for row in rows:
                for cell in row.fields.values():
                    cell.confidence = "candidate"
        return rows
    run.note("No registry record supported the request's name or description.", incomplete=True)
    return []


_ATTRIBUTE = re.compile(
    r"\b(?:licen[cs]es?|homepages?|home\s+pages?|websites?|sites?|urls?|links?|"
    r"repository|repos?|source\s+code|versions?|maintain(?:ed|ers?)?|authors?)\b",
    re.I,
)


def _retract(run: Run, kept: int) -> None:
    """Drop the notes of a reading that was set aside, so they do not contradict the answer."""
    notes = run.report.coverage.limitations
    notes[kept:] = [note for note in notes[kept:] if " returned " in note or " · " in note]
    run.incomplete = False


async def _confirmed(
    run: Run, route: PackageIdentity, pick: Pick, row: Row | None = None
) -> Row:
    """Read the project's own record when a search hit lacks the attribute asked for.

    Registry search results carry a name, a summary and usage counts.  Licence,
    homepage, version and maintainer live on the project's record, so a request
    for one of them is answered from that record and only after it confirms the
    same project.
    """
    row = row or pick.row()
    exact = _EXACT.get(route.registry)
    searched = run.report.sources[pick.source].call.capability.endswith(".search")
    if not exact or not searched or not _ATTRIBUTE.search(run.request.question):
        return row
    capability, option = exact
    name = pick.record.title
    if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", name, re.ASCII):
        return row
    details = await run.read(call(route.registry, capability, **{option: name}), 1)
    if not details or details[0].record.id != pick.record.id:
        row.gaps["detail"] = "The registry could not confirm this project's own record."
        return row
    confirmed = details[0].row()
    if pick.record.url:
        confirmed.fields["catalog_url"] = pick.fact("url")
    if pick.record.facts.get("downloads"):
        confirmed.fields["downloads"] = pick.fact("facts.downloads")
    return confirmed
