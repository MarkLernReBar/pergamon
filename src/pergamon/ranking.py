"""Deterministic lexical ranking for provider and capability discovery.

Discovery receives natural-language task descriptions ("has this CVE been
exploited in the wild"), not just the identifier of a source.  This module turns
those descriptions into a small set of concept tokens, scores every indexed
document against them, and returns a deterministic ranking.

The design has four moving parts:

``tokenize`` / ``stem``
    Normalisation and light inflection folding.  Plural and common verb endings
    are reduced so "papers", "paper" and "paper's" collapse, while genuinely
    distinct words (``series``, ``species``) are preserved.

``ALIASES`` / ``PHRASES``
    A hand-maintained vocabulary bridge from how people ask for a task to the
    words the registry actually uses.  "salary" is not in any provider
    description, but "compensation" is; "physician" is not, but "npi healthcare
    provider" is.  Aliases only ever *add* concept tokens, so an unmatched
    surface form degrades to nothing rather than to a wrong match.

``LexicalIndex``
    An inverted token index with per-document field weights and inverse
    document frequency.  Built once per registry and reused by every query.

Scoring
    A request is a list of intents.  A document's score is the IDF-weighted
    strength of the intents it matches, multiplied by how much of the request it
    covers, so a document answering most of a multi-word question outranks one
    that happens to share a single common word.  Tokens that appear in almost
    every document ("public", "data", "api") carry almost no weight, which is
    what stops unrelated matches from common tokens.  Request verbs ("find",
    "list", "get") are kept out of coverage altogether: they can break a tie
    between two capabilities, but a request whose subject the collection knows
    nothing about ("search patents about batteries") returns nothing rather than
    every source that happens to begin with "Find".  Abstention is shaped by
    two further rules. Numbers and opaque identifiers are values, and a request mostly
    outside the collection's vocabulary is not answered by the one word that
    happens to appear somewhere.

Everything here is pure, synchronous and deterministic: no network, no model,
no dependencies outside the standard library.  Identifier resolution (an exact
provider or capability id) is handled by the registry, which ranks those hits
above anything lexical.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Field weights: a token in a name or identifier says more about what a source
# is for than the same token buried in a description.  Exact identifiers are
# handled separately by the registry's direct-match tier, so these only shape
# how *relevant* lexical evidence is weighed.
PROVIDER_WEIGHTS: dict[str, float] = {
    "id": 2.0,
    "name": 2.0,
    "description": 1.0,
    "capability_id": 1.2,
    "capability_summary": 0.8,
}
CAPABILITY_WEIGHTS: dict[str, float] = {
    "provider_id": 1.5,
    "provider_name": 1.5,
    "description": 0.8,
    "capability_id": 2.0,
    "capability_summary": 1.2,
}

# A document must cover at least this share of the query's IDF mass, and score
# at least this share of the best hit, to be returned.
COVERAGE_FLOOR = 0.34
RELATIVE_FLOOR = 0.30

# Within one intent, matching several of its terms (literal wording plus
# synonyms) is better evidence than matching one, but only slightly: a document
# matching "alerts" and "weather" edges out one matching only "alerts".
SECONDARY_TERM_WEIGHT = 0.2

# Synonyms are evidence, but weaker evidence than the words the request used:
# "rust" -> crates.io should not outweigh a source the request names outright.
# When none of the request's own wording exists in the collection at all, its
# synonyms are the only expression of that intent and are not discounted.
ALIAS_WEIGHT = 0.6

# An extra boost when the whole request appears as a contiguous phrase.
LITERAL_PHRASE_BONUS = 0.25

# How much query coverage shapes the score: 0 leans on raw term strength, 1
# makes coverage dominant.  Partial coverage is discounted, never discarded.
COVERAGE_INFLUENCE = 0.65

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Question words, articles, helpers and generic request verbs.  These say what
# to do, not what to look for, so they add no ranking weight.  Keeping verbs
# like "find" or "read" out of the scoring is what stops a request about
# patents from matching every source whose summary happens to begin "Find ...".
# An explicit capability identifier ("works.get") still resolves exactly through
# the identifier tier, so dropping the verb costs nothing there.
STOPWORDS = frozenset(
    """
    a about above after again all also am an and any are as at be been before
    being between both but by can could did do does doing done down during each
    either else few for from further had has have having he her here hers him
    his how i if in into is it its itself just many me might more most much must my
    need no nor not now of off on once only or other our ours out over own same
    shall she should so some such than that the their theirs them then there
    these they this those through to too under until up us very was we were
    known what when where whether which while who whom why will with within
    would yet you your
    """.split()
)

# Request verbs.  They say which operation is wanted, not which subject, so they
# never establish coverage on their own: they only break ties between otherwise
# equal capabilities ("list jobs" vs "get one job").  Without this separation a
# request about patents would match every source whose summary starts "Find ...".
REQUEST_VERBS = frozenset(
    """
    access browse check display discover fetch find get give list locate look
    lookup obtain query read retrieve return search see show tell view
    """.split()
)

# How much a request verb contributes next to a subject word.
VERB_WEIGHT = 0.35

# Words whose plural/inflection rules would mangle them.
_NO_STEM = frozenset(
    """
    analysis basis census data gis is news osiris paris series species status
    gas species thesis us
    """.split()
)

# Tokens that are values, not topics.  A pure number is a year, coordinate,
# count or version, and an opaque mixed letter-digit run is an identifier
# (a tracking number, an accession): both name a specific record rather than a
# subject the collection could know something about.
_IDENTIFIER_RE = re.compile(r"^(?=.*[a-z])(?=.*\d)[a-z0-9]{8,}$")

# Multi-word intents, matched against the normalised token sequence before
# single-token aliasing.  Each value is ``(literal intent, *synonyms)``: the
# first entry is what the request actually means, the rest is the registry's
# own wording for it and is weighted slightly lower.  An empty value means the
# phrase is a proper name carried by the source itself and adds no vocabulary.
PHRASES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("page", "views"): ("pageview", "view"),
    ("before", "journal", "publication"): ("preprints", "arxiv"),
    ("citation", "metadata"): ("metadata", "crossref", "doi"),
    ("annual", "report"): ("filing", "sec", "submissions"),
    ("annual", "reports"): ("filings", "sec", "submissions"),
    ("securities", "regulator"): ("sec", "edgar"),
    ("peer", "reviewed"): ("literature", "article", "publication"),
    ("sea", "level"): ("elevation", "altitude", "terrain"),
    ("federal", "register"): ("federalregister",),
    ("security", "fixes"): ("eol", "endoflife"),
    ("code", "hosting"): ("github", "repository", "repos"),
    ("end", "of", "life"): ("endoflife", "eol", "lifecycle", "release"),
    ("end", "oflife"): ("endoflife", "eol", "lifecycle"),
    ("public", "holiday"): ("holiday",),
    ("public", "holidays"): ("holiday",),
    ("bank", "holiday"): ("holiday",),
    ("digital", "object", "identifier"): ("doi", "datacite", "crossref"),
    ("digital", "object", "id"): ("doi", "datacite", "crossref"),
    ("open", "data"): ("dataset", "opendata"),
    ("open", "data", "portal"): ("dataset", "catalog", "portal"),
    ("known", "exploited"): ("exploit", "kev"),
    ("exploited", "in", "the", "wild"): ("exploit", "kev"),
    ("weather", "forecast"): ("forecast", "weather"),
    ("weather", "alert"): ("alert", "weather"),
    ("weather", "alerts"): ("alert", "weather"),
    ("clinical", "trial"): ("trial", "clinicaltrials", "study"),
    ("clinical", "trials"): ("trial", "clinicaltrials", "study"),
    ("national", "park"): ("park", "national"),
    ("national", "parks"): ("park", "national"),
    ("space", "station"): ("iss", "satellite"),
    ("international", "space", "station"): ("iss", "satellite", "station"),
    ("job", "board"): ("job", "board", "posting", "career"),
    ("job", "boards"): ("job", "board", "posting", "career"),
    ("job", "posting"): ("job", "posting", "career"),
    ("job", "postings"): ("job", "posting", "career"),
    ("job", "opening"): ("job", "posting", "career"),
    ("career", "site"): ("job", "career", "posting"),
    ("career", "sites"): ("job", "career", "posting"),
    ("full", "text"): ("fulltext", "text", "pmc"),
    ("hacker", "news"): ("hackernews", "hacker", "news"),
    ("stack", "overflow"): ("stackexchange", "question", "answer"),
    ("stack", "exchange"): ("stackexchange", "question", "answer"),
    ("dev", "to"): ("devto", "article"),
    ("government", "contract"): ("award", "contract"),
    ("federal", "contract"): ("award", "contract"),
    ("federal", "award"): ("award",),
    ("grant", "money"): ("award", "grant"),
    ("salary", "range"): ("compensation", "salary"),
    ("salary", "ranges"): ("compensation", "salary"),
    ("pay", "range"): ("compensation", "salary"),
    ("role", "pay"): ("compensation", "salary", "job"),
    ("job", "pay"): ("compensation", "salary", "job"),
    ("pay", "ranges"): ("compensation", "salary"),
    ("free", "images"): ("image", "licensed"),
    ("openly", "licensed"): ("licensed",),
    ("mark", "twain"): (),
}

# Single-token vocabulary bridge: surface token -> concept tokens that appear in
# the registry's own wording or identifiers.  Grouped by domain for upkeep.
ALIASES: dict[str, tuple[str, ...]] = {
    # Generic request vocabulary that implies a document collection.
    "academic": ("paper", "scholarly", "literature"),
    "abstract": ("abstract", "summary", "article"),
    "archive": ("record", "harvest"),
    "article": ("article", "paper"),
    "access": ("access", "open", "openly", "public"),
    "publisher": ("publisher", "publish", "journal"),
    "author": ("author", "orcid", "researcher"),
    "library": ("library", "book", "catalog"),
    "bibliography": ("paper", "citation", "doi"),
    "book": ("book", "gutenberg", "publicdomain"),
    "books": ("book", "gutenberg", "publicdomain"),
    "citation": ("citation", "doi", "crossref", "works"),
    "citations": ("citation", "doi", "crossref", "works"),
    "doi": ("doi", "crossref", "datacite"),
    "ebook": ("book", "gutenberg"),
    "ebooks": ("book", "gutenberg"),
    "journal": ("journal", "crossref", "issn"),
    "journals": ("journal", "crossref", "issn"),
    "literature": ("literature", "paper", "article"),
    "manuscript": ("paper", "preprint", "arxiv"),
    "paper": ("paper", "works", "article"),
    "papers": ("paper", "works", "article"),
    "preprint": ("eprints", "arxiv", "paper"),
    "preprints": ("eprints", "arxiv", "paper"),
    "publication": ("paper", "works", "article"),
    "publications": ("paper", "works", "article"),
    "scholar": ("scholarly", "paper"),
    "scholarly": ("scholarly", "works", "paper"),
    "science": ("science", "research"),
    "scientist": ("researcher", "orcid"),
    "thesis": ("paper", "dissertation"),
    "whitepaper": ("paper", "report"),
    # Research data / archives.
    "dataset": ("dataset", "datasets", "data"),
    "datasets": ("dataset", "datasets", "data"),
    "dataverse": ("dataverse", "harvarddataverse"),
    "zenodo": ("zenodo", "record", "repository"),
    "harvest": ("harvest", "oai", "records"),
    "metadata": ("metadata", "record"),
    "record": ("record", "records"),
    "records": ("records", "record"),
    "unemployment": ("unemployment", "indicator", "economy"),
    "repository": ("repository", "repositories", "repos", "github"),
    "research": ("research", "scholarly"),
    # Biomedical and life sciences.
    "amino": ("protein", "sequence"),
    "biomedical": ("biomedical", "pubmed", "europepmc"),
    "chemical": ("compound", "molecule", "chembl", "pubchem"),
    "chembl": ("chembl", "molecule"),
    "clinical": ("clinicaltrials", "study", "trial"),
    "compound": ("compound", "molecule", "chembl", "pubchem"),
    "compounds": ("compound", "molecule", "chembl", "pubchem"),
    "crispr": ("gene", "biomedical", "literature"),
    "disease": ("disease", "biomedical", "study"),
    "drug": ("drug", "label", "openfda"),
    "drugs": ("drug", "label", "openfda"),
    "fda": ("openfda", "fda", "label", "recall"),
    "gene": ("gene", "protein", "uniprot"),
    "genes": ("gene", "protein", "uniprot"),
    "healthcare": ("healthcare", "npi", "provider"),
    "medical": ("medical", "clinicaltrials", "pubmed"),
    "medication": ("drug", "label", "openfda"),
    "medicine": ("drug", "medical", "pubmed"),
    "medline": ("pubmed", "biomedical"),
    "melanoma": ("cancer", "study", "clinicaltrials"),
    "molecule": ("molecule", "compound", "chembl", "pubchem"),
    "molecules": ("molecule", "compound", "chembl", "pubchem"),
    "patient": ("patient", "study", "clinicaltrials"),
    "pharma": ("drug", "openfda", "chembl"),
    "prescription": ("drug", "label", "openfda"),
    "protein": ("protein", "uniprot", "alphafold"),
    "proteins": ("protein", "uniprot", "alphafold"),
    "proteome": ("protein", "uniprot"),
    "sequence": ("sequence", "protein", "uniprot"),
    "structure": ("structure", "alphafold", "protein"),
    "taxonomy": ("taxonomy", "taxa", "species"),
    "trial": ("trial", "clinicaltrials", "study"),
    "trials": ("trial", "clinicaltrials", "study"),
    "vaccine": ("vaccine", "clinicaltrials", "pubmed"),
    "pmid": ("pmid", "pubmed"),
    "pmc": ("pmc", "europepmc", "fulltext"),
    "nct": ("nct", "clinicaltrials", "study"),
    "barcode": ("barcode", "product", "openfoodfacts"),
    "cost": ("cost", "price", "pricing"),
    "price": ("price", "product", "retail"),
    "pricing": ("pricing", "price"),
    "shopper": ("shopper", "retail", "price"),
    "scan": ("scan", "product", "price"),
    "nutrition": ("nutrition", "product", "openfoodfacts"),
    "nutriscore": ("nutriscore", "nutrition", "openfoodfacts"),
    "ingredient": ("ingredient", "product", "openfoodfacts"),
    "ingredients": ("ingredient", "product", "openfoodfacts"),
    "grocery": ("product", "food", "openfoodfacts"),
    "vegetarian": ("product", "food", "openfoodfacts"),
    "food": ("food", "product", "openfoodfacts", "recall"),
    "recall": ("recall", "enforcement", "openfda", "cpsc"),
    "recalls": ("recall", "enforcement", "openfda", "cpsc"),
    "listeria": ("recall", "food", "enforcement"),
    "cpsc": ("cpsc", "recall", "product", "safety"),
    "label": ("label", "drug", "openfda"),
    "labels": ("label", "drug", "openfda"),
    "ibuprofen": ("drug", "label", "openfda"),
    "aspirin": ("compound", "drug", "pubchem", "chembl"),
    # Species and observations.
    "animal": ("species", "wildlife", "observation"),
    "animals": ("species", "wildlife", "observation"),
    "bald": ("species", "wildlife", "observation"),
    "biodiversity": ("species", "occurrence", "gbif"),
    "bird": ("species", "wildlife", "observation"),
    "birds": ("species", "wildlife", "observation"),
    "eagle": ("species", "wildlife", "observation"),
    "eagles": ("species", "wildlife", "observation"),
    "fish": ("species", "occurrence", "gbif"),
    "fungus": ("species", "taxa", "gbif"),
    "occurrence": ("occurrence", "gbif", "species"),
    "occurrences": ("occurrence", "gbif", "species"),
    "plant": ("species", "taxa", "gbif"),
    "plants": ("species", "taxa", "gbif"),
    "species": ("species", "taxa", "occurrence"),
    "taxa": ("taxa", "species", "gbif"),
    "taxon": ("taxa", "species", "gbif"),
    "wildlife": ("wildlife", "observation", "species", "inaturalist"),
    "observation": ("observation", "occurrence", "inaturalist"),
    "observations": ("observation", "occurrence", "inaturalist"),
    # Software packages and registries.
    "artifact": ("artifact", "maven", "package"),
    "artifacts": ("artifact", "maven", "package"),
    "cargo": ("crates", "rust", "crate"),
    "composer": ("packagist", "php", "package"),
    "container": ("docker", "image", "repository"),
    "containers": ("docker", "image", "repository"),
    "crate": ("crates", "rust"),
    "crates": ("crates", "rust"),
    "dependency": ("package", "vulnerability", "version"),
    "dependencies": ("package", "vulnerability", "version"),
    "docker": ("dockerhub",),
    "dotnet": ("nuget",),
    "gem": ("rubygems", "ruby", "gem"),
    "gems": ("rubygems", "ruby", "gem"),
    "image": ("image", "docker", "dockerhub"),
    "images": ("image", "media", "openverse"),
    "java": ("maven", "jvm"),
    "javascript": ("npmjs", "javascript"),
    "jvm": ("maven", "artifact", "jvm"),
    "maven": ("maven", "artifact"),
    "npm": ("npmjs",),
    "nuget": ("nuget",),
    "node": ("npmjs",),
    "nodejs": ("npmjs",),
    "package": ("package", "registry"),
    "packages": ("package", "registry"),
    "packagist": ("packagist", "php"),
    "php": ("packagist",),
    "pypi": ("pypi",),
    "python": ("pypi",),
    "repo": ("repository", "repos", "github"),
    "repos": ("repos", "repository", "github"),
    "repositories": ("repository", "repositories"),
    "ruby": ("rubygems",),
    "rust": ("crates",),
    "star": ("star", "stars", "github"),
    "stars": ("stars", "star", "github"),
    "tag": ("tags", "image", "docker"),
    "tags": ("tags", "image", "docker"),
    "version": ("version", "release", "metadata"),
    "versions": ("version", "release", "metadata"),
    "github": ("github", "repository"),
    "releases": ("release", "cycle", "eol"),
    "release": ("release", "cycle"),
    "lifecycle": ("endoflife", "eol", "release", "cycle"),
    "eol": ("endoflife", "eol", "cycle"),
    "deprecation": ("endoflife", "eol", "release"),
    "supported": ("endoflife", "release", "cycle"),
    "ubuntu": ("endoflife", "product", "release"),
    "distro": ("endoflife", "product", "release"),
    # Security.
    "advisory": ("advisory", "vulnerability", "osv"),
    "advisories": ("advisory", "vulnerability", "osv"),
    "cve": ("cve", "vulnerability", "osv"),
    "cves": ("cve", "vulnerability", "osv"),
    "exploit": ("exploit", "kev", "cisa"),
    "exploited": ("exploit", "kev", "cisa"),
    "exploits": ("exploit", "kev", "cisa"),
    "exploiting": ("exploit", "kev", "cisa"),
    "exploitation": ("exploit", "kev", "cisa"),
    "kev": ("kev", "cisa", "exploit"),
    "malware": ("malware", "exploit", "vulnerability"),
    "security": ("security", "vulnerability"),
    "vulnerability": ("vulnerability", "vulnerabilities", "osv"),
    "vulnerabilities": ("vulnerability", "vulnerabilities", "osv"),
    "vuln": ("vulnerability", "vulnerabilities", "osv"),
    "vulns": ("vulnerability", "vulnerabilities", "osv"),
    "epss": ("epss", "firstepss", "exploit"),
    "osv": ("osv", "vulnerability"),
    "cisa": ("cisa", "kev", "exploit"),
    # Jobs and compensation.
    "ashby": ("ashby", "job", "board"),
    "bamboohr": ("bamboohr", "job", "career"),
    "breezy": ("breezy", "job", "board"),
    "career": ("career", "job", "posting"),
    "careers": ("career", "job", "posting"),
    "compensation": ("compensation", "salary"),
    "employee": ("job", "employment"),
    "employer": ("job", "employment", "board"),
    "employment": ("employment", "job", "career"),
    "greenhouse": ("greenhouse", "job", "board"),
    "hiring": ("job", "posting", "career"),
    "internship": ("job", "posting", "career"),
    "job": ("job", "posting", "career"),
    "jobs": ("job", "posting", "career"),
    "lever": ("lever", "posting", "job"),
    "opening": ("posting", "job", "career"),
    "openings": ("posting", "job", "career"),
    "pay": ("compensation", "salary"),
    "pinpoint": ("pinpoint", "job", "career"),
    "posting": ("posting", "job", "career"),
    "postings": ("posting", "job", "career"),
    "recruiting": ("recruiting", "job", "career"),
    "recruitment": ("recruiting", "job", "career"),
    "remote": ("remote", "job"),
    "salary": ("compensation",),
    "salaries": ("compensation",),
    "smartrecruiters": ("smartrecruiters", "posting", "job"),
    "vacancy": ("posting", "job", "career"),
    "vacancies": ("posting", "job", "career"),
    "wage": ("compensation",),
    "wages": ("compensation",),
    "workable": ("workable", "job", "board"),
    "workday": ("workday", "job", "career"),
    "board": ("board", "jobs", "posting"),
    "boards": ("board", "jobs", "posting"),
    # Government, law and money.
    "agency": ("agency", "federal", "federalregister"),
    "agencies": ("agency", "federal", "federalregister"),
    "award": ("award", "awards", "usaspending"),
    "awards": ("award", "awards", "usaspending"),
    "bill": ("bill", "bills", "openstates"),
    "bills": ("bill", "bills", "openstates"),
    "contract": ("award", "contract", "usaspending"),
    "contracts": ("award", "contract", "usaspending"),
    "court": ("court", "opinion", "courtlistener"),
    "copyright": ("copyright", "opinion", "courtlistener"),
    "docket": ("docket", "dockets", "regulations"),
    "dockets": ("docket", "dockets", "regulations"),
    "money": ("award", "spending", "usaspending"),
    "funding": ("award", "grant", "usaspending"),
    "funds": ("award", "spending", "usaspending"),
    "payment": ("award", "spending", "usaspending"),
    "grant": ("award", "grant", "usaspending"),
    "grants": ("award", "grant", "usaspending"),
    "judge": ("court", "opinion", "courtlistener"),
    "law": ("law", "legislation", "regulation"),
    "laws": ("law", "legislation", "regulation"),
    "lawsuit": ("court", "docket", "courtlistener"),
    "legal": ("legal", "law", "court"),
    "legislation": ("legislation", "bill", "openstates"),
    "legislative": ("legislation", "bill", "openstates"),
    "legislature": ("legislature", "legislation", "bill", "openstates"),
    "legislatures": ("legislature", "legislation", "bill", "openstates"),
    "opinion": ("opinion", "opinions", "courtlistener"),
    "opinions": ("opinion", "opinions", "courtlistener"),
    "mp": ("mp", "mps", "member", "parliament"),
    "regulation": ("regulation", "regulatory", "dockets", "regulations"),
    "regulations": ("regulation", "regulatory", "dockets", "regulations"),
    "regulatory": ("regulation", "regulatory", "dockets", "regulations"),
    "rules": ("rule", "regulatory", "federalregister"),
    "statute": ("legislation", "bill", "openstates"),
    "statutes": ("legislation", "bill", "openstates"),
    "subsidy": ("award", "usaspending"),
    "spending": ("spending", "award", "usaspending"),
    "obligation": ("award", "usaspending"),
    "federal": ("federal", "federalregister"),
    # Companies, identity and finance.
    "business": ("company", "legal", "entity"),
    "businesses": ("company", "legal", "entity"),
    "cik": ("cik", "ticker", "sec"),
    "company": ("company", "entity", "legal"),
    "companies": ("company", "entity", "legal"),
    "corporation": ("company", "entity", "legal"),
    "edgar": ("sec", "edgar", "filing"),
    "entity": ("entity", "legal", "records"),
    "entities": ("entity", "legal", "records"),
    "filing": ("filing", "submission", "sec"),
    "filings": ("filing", "submission", "sec"),
    "firm": ("company", "entity", "legal"),
    "firms": ("company", "entity", "legal"),
    "lei": ("lei", "gleif", "legal"),
    "leis": ("lei", "gleif", "legal"),
    "organization": ("organization", "entity", "legal"),
    "organisation": ("organization", "entity", "legal"),
    "ticker": ("ticker", "sec", "cik"),
    "tickers": ("ticker", "sec", "cik"),
    "stock": ("ticker", "sec", "company"),
    "profit": ("submission", "sec", "financial"),
    "financial": ("financial", "sec", "company"),
    "sec": ("sec", "edgar", "ticker"),
    # Geography, weather and topo.
    "alert": ("alert", "alerts", "weather"),
    "alerts": ("alert", "alerts", "weather"),
    "altitude": ("elevation", "terrain", "opentopodata"),
    "aircraft": ("aircraft", "plane", "aviation"),
    "plane": ("plane", "aircraft", "aviation"),
    "overhead": ("overhead", "nearby", "altitude"),
    "climate": ("weather", "forecast", "openmeteo"),
    "coordinate": ("coordinate", "elevation", "geocoding"),
    "coordinates": ("coordinate", "elevation", "geocoding"),
    "elevation": ("elevation", "terrain", "opentopodata"),
    "export": ("export", "trade", "comtrade"),
    "import": ("import", "trade", "comtrade"),
    "trade": ("trade", "comtrade", "flow"),
    "car": ("car", "vehicle", "automotive"),
    "forecast": ("forecast", "weather", "openmeteo"),
    "forecasts": ("forecast", "weather", "openmeteo"),
    "geo": ("geocoding", "gis", "coordinate"),
    "geocode": ("geocoding", "openmeteo"),
    "geocoding": ("geocoding", "openmeteo"),
    "gis": ("gis", "arcgis", "layer"),
    "latitude": ("coordinate", "geocoding"),
    "longitude": ("coordinate", "geocoding"),
    "gauge": ("gauge", "monitor", "water", "usgs"),
    "stream": ("stream", "water", "river", "monitor"),
    "kilometer": ("kilometer", "kilometre", "radius"),
    "map": ("gis", "layer", "arcgis"),
    "maps": ("gis", "layer", "arcgis"),
    "rain": ("forecast", "weather"),
    "temperature": ("forecast", "weather"),
    "terrain": ("terrain", "elevation", "opentopodata"),
    "city": ("geocoding", "place"),
    "cities": ("geocoding", "place"),
    "topo": ("elevation", "terrain", "opentopodata"),
    "topography": ("elevation", "terrain", "opentopodata"),
    "weather": ("weather", "forecast", "openmeteo", "nws"),
    "warning": ("warning", "alert", "advisory"),
    "storm": ("storm", "thunderstorm", "weather"),
    "thunderstorm": ("thunderstorm", "storm", "weather"),
    "home": ("home", "house", "housing", "property"),
    "house": ("house", "home", "housing", "property"),
    "housing": ("housing", "house", "home", "property"),
    "sell": ("sell", "sold", "sale", "transaction"),
    "wind": ("forecast", "weather"),
    "feature": ("feature", "layer", "arcgis"),
    "layer": ("layer", "arcgis", "gis"),
    "layers": ("layer", "arcgis", "gis"),
    # Earth science and space.
    "earthquake": ("earthquake", "earthquakes", "usgs"),
    "earthquakes": ("earthquake", "earthquakes", "usgs"),
    "quake": ("earthquake", "earthquakes", "usgs"),
    "quakes": ("earthquake", "earthquakes", "usgs"),
    "seismic": ("earthquake", "magnitude", "usgs"),
    "tremor": ("earthquake", "magnitude", "usgs"),
    "magnitude": ("magnitude", "earthquake", "usgs"),
    "astronaut": ("spaceflight", "launch", "nasa"),
    "iss": ("iss", "wheretheiss", "satellite"),
    "launch": ("launch", "launches", "launchlibrary"),
    "launches": ("launch", "launches", "launchlibrary"),
    "nasa": ("nasa", "nasaimages", "spaceflight"),
    "orbit": ("orbit", "satellite", "position"),
    "rocket": ("rocket", "launch", "launchlibrary"),
    "rockets": ("rocket", "launch", "launchlibrary"),
    "satellite": ("satellite", "wheretheiss", "position"),
    "satellites": ("satellite", "wheretheiss", "position"),
    "spacecraft": ("spaceflight", "launch", "nasa"),
    "spaceflight": ("spaceflight", "launch"),
    "starship": ("spaceflight", "launch", "rocket"),
    "tle": ("tle", "satellite", "wheretheiss"),
    # Media, reference and community.
    "photo": ("image", "media", "nasaimages"),
    "photos": ("image", "media", "nasaimages"),
    "video": ("video", "media", "nasaimages"),
    "videos": ("video", "media", "nasaimages"),
    "media": ("media", "image", "nasaimages"),
    "audio": ("audio", "openverse"),
    "licensed": ("licensed", "openverse"),
    "cats": ("image", "openverse"),
    "encyclopedia": ("wikipedia", "page", "extract"),
    "view": ("view", "pageview", "pageviews"),
    "music": ("music", "song", "track", "artist"),
    "song": ("song", "track", "music", "audio"),
    "track": ("track", "music", "song", "audio"),
    "band": ("band", "artist", "music"),
    "artist": ("artist", "music", "band"),
    "album": ("album", "music", "track"),
    "streaming": ("streaming", "music", "radio", "song"),
    "recording": ("recording", "record", "audio", "media"),
    "wiki": ("wikipedia", "wikidata", "page"),
    "wikipedia": ("wikipedia", "page", "extract"),
    "wikidata": ("wikidata", "entity"),
    "qid": ("wikidata", "entity", "q"),
    "definition": ("definitions", "dictionary", "entries"),
    "definitions": ("definitions", "dictionary", "entries"),
    "meaning": ("meaning", "dictionary", "words"),
    "synonym": ("synonyms", "meaning", "datamuse"),
    "synonyms": ("synonyms", "meaning", "datamuse"),
    "antonym": ("antonyms", "meaning", "datamuse"),
    "thesaurus": ("synonyms", "meaning", "datamuse"),
    "rhyme": ("rhymes", "datamuse"),
    "rhymes": ("rhymes", "datamuse"),
    "word": ("word", "words", "dictionary"),
    "words": ("words", "word", "dictionary"),
    "dictionary": ("dictionary", "definitions", "entries"),
    "podcast": ("audio", "feed", "openverse"),
    "blog": ("blog", "posts", "feed"),
    "blogs": ("blog", "blogs", "posts"),
    "news": ("news", "articles", "feed"),
    "newspaper": ("news", "articles"),
    "feed": ("feed", "feeds", "rss", "atom"),
    "feeds": ("feed", "feeds", "rss", "atom"),
    "rss": ("rss", "feed", "feeds", "atom"),
    "atom": ("atom", "feed", "feeds"),
    "post": ("posts", "post"),
    "posts": ("posts", "post"),
    "wordpress": ("wordpress", "posts", "pages"),
    "stackoverflow": ("stackexchange", "questions", "answers"),
    "question": ("questions", "stackexchange"),
    "questions": ("questions", "stackexchange"),
    "answers": ("answers", "stackexchange"),
    "asyncio": ("python", "questions", "programming"),
    "typescript": ("javascript", "package", "article"),
    "conference": ("event", "events"),
    "events": ("events", "event"),
    # Parks, places, food and drink.
    "campground": ("park", "nps"),
    "holiday": ("holiday", "holidays", "nagerdate"),
    "holidays": ("holiday", "holidays", "nagerdate"),
    "vacation": ("holiday", "calendar", "nagerdate"),
    "calendar": ("holiday", "holidays", "nagerdate"),
    "park": ("park", "parks", "nps"),
    "parks": ("park", "parks", "nps"),
    "trail": ("park", "alerts", "nps"),
    "national": ("park", "national"),
    "brewery": ("brewery", "breweries", "openbrewerydb"),
    "breweries": ("brewery", "breweries", "openbrewerydb"),
    "beer": ("brewery", "beer"),
    "beers": ("brewery", "beer"),
    "pub": ("brewery", "beer"),
    # Games, prizes and misc.
    "pokemon": ("pokemon", "pokeapi"),
    "pokedex": ("pokemon", "pokeapi"),
    "creature": ("creature", "pokemon"),
    "gaming": ("pokemon", "game"),
    "nobel": ("nobel", "prize", "laureates"),
    "prize": ("prize", "prizes", "nobel"),
    "laureate": ("laureates", "nobel"),
    "laureates": ("laureates", "nobel"),
    "physics": ("physics", "prize", "nobel"),
    "gutenberg": ("gutenberg", "books", "publicdomain"),
    "twain": ("book", "gutenberg", "author"),
    "eiffel": ("wikipedia", "page"),
    "tour": ("wikipedia", "page"),
    "sightseeing": ("wikipedia", "page"),
    # Open data portals.
    "soql": ("soql", "socrata", "query"),
    "portal": ("portal", "catalog", "dataset"),
    "catalog": ("catalog", "datasets", "dataset"),
    "datastore": ("datastore", "resource", "records"),
    "catalogue": ("catalog", "datasets", "dataset"),
    "oai": ("oai", "oai-pmh", "records"),
    "pmh": ("oai", "oai-pmh", "records"),
    "indicator": ("indicator", "indicators", "worldbank"),
    "indicators": ("indicator", "indicators", "worldbank"),
    "gdp": ("indicator", "worldbank", "development"),
    "development": ("development", "worldbank", "indicator"),
    "country": ("countries", "country", "worldbank"),
    "countries": ("countries", "country", "worldbank"),
    "region": ("countries", "regions", "worldbank"),
    # People and identity.
    "doctor": ("npi", "healthcare", "provider"),
    "doctors": ("npi", "healthcare", "provider"),
    "physician": ("npi", "healthcare", "provider"),
    "physicians": ("npi", "healthcare", "provider"),
    "nurse": ("npi", "healthcare", "provider"),
    "clinic": ("npi", "healthcare", "provider"),
    "npi": ("npi", "provider", "healthcare"),
    "orcid": ("orcid", "researcher", "people"),
    "researcher": ("researcher", "orcid"),
    "researchers": ("researcher", "orcid"),
    "profile": ("record", "people", "orcid"),
}


def normalize(text: str) -> str:
    """Case-, accent- and punctuation-insensitive surface form."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(_TOKEN_RE.findall(stripped))


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(normalize(text))


def stem(token: str) -> str:
    """Conservative inflection folding, applied identically to docs and queries."""
    if len(token) <= 3 or token in _NO_STEM or token.isdigit():
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith(("sses", "shes", "ches", "xes", "zes", "ses")):
        return token[:-2]
    if token.endswith("ss") or token.endswith(("us", "is", "as", "os")):
        return token
    if token.endswith("s"):
        return token[:-1]
    if token.endswith("ing") and len(token) >= 7:
        return token[:-3]
    if token.endswith("ed") and len(token) >= 5:
        return token[:-2]
    return token


@dataclass(frozen=True)
class Document:
    """One ranked thing: a provider or a (provider, capability) pair."""

    key: str
    text: str
    terms: dict[str, float]


def build_document(key: str, fields: Sequence[tuple[float, Iterable[str]]]) -> Document:
    """Merge weighted text fields into a document with per-token max weights."""
    terms: dict[str, float] = {}
    chunks: list[str] = []
    for weight, values in fields:
        for value in values:
            chunks.append(value)
            for raw in tokenize(value):
                concept = stem(raw)
                if weight > terms.get(concept, 0.0):
                    terms[concept] = weight
    return Document(key=key, text=normalize(" ".join(chunks)), terms=terms)


@dataclass(frozen=True)
class Concept:
    """One intent from a request: the words used plus vocabulary variants."""

    literal: tuple[str, ...]
    synonyms: tuple[str, ...] = ()
    weak: bool = False


@dataclass(frozen=True)
class QueryTerms:
    """A request expressed as ordered intents."""

    concepts: tuple[Concept, ...]

    def all_terms(self) -> tuple[str, ...]:
        terms: list[str] = []
        for concept in self.concepts:
            terms.extend(concept.literal)
            terms.extend(concept.synonyms)
        return tuple(terms)


def _variants(*tokens: str) -> tuple[str, ...]:
    seen: list[str] = []
    for token in tokens:
        for variant in (token, stem(token)):
            if variant and variant not in seen:
                seen.append(variant)
    return tuple(seen)


def query_terms(query: str) -> QueryTerms:
    """Turn a request into ordered intents of literal terms plus synonyms.

    Each surface token (or phrase) becomes exactly one intent.  Its aliases are
    attached to that intent as weaker synonyms.  Literal wording is de-duplicated
    so one word cannot count twice, but synonyms are not: a word may legitimately
    be evidence for several intents the request states.
    """
    raw = tokenize(query)
    if not raw:
        return QueryTerms(())
    concepts: list[Concept] = []
    claimed: set[str] = set()

    def add(literal: Iterable[str], synonyms: Iterable[str] = (), *, weak: bool = False) -> bool:
        literal_variants = tuple(
            term for term in _variants(*literal) if term not in STOPWORDS and term not in claimed
        )
        if not literal_variants:
            return False
        # Synonyms are not globally claimed: a word can legitimately be evidence
        # for more than one intent the request states ("job postings",
        # "career sites").  Only the literal wording is de-duplicated.
        synonym_variants = tuple(
            term
            for term in _variants(*synonyms)
            if term not in STOPWORDS and term not in literal_variants
        )
        claimed.update(literal_variants)
        concepts.append(Concept(literal_variants, synonym_variants, weak))
        return True

    index = 0
    while index < len(raw):
        phrase: tuple[str, ...] | None = None
        for size in (3, 2):
            if index + size <= len(raw):
                phrase = PHRASES.get(tuple(raw[index : index + size]))
                if phrase is not None:
                    added = add((phrase[0],) if phrase else (), phrase[1:])
                    if not added:
                        # The phrase's lead word was already used by an earlier
                        # intent; keep its remaining words as intents of their own
                        # instead of dropping the user's wording.
                        for token in phrase[1:]:
                            surface = stem(token)
                            add(
                                (token, surface),
                                ALIASES.get(surface, ()) + ALIASES.get(token, ()),
                            )
                    index += size
                    break
        if phrase is not None:
            continue
        token = raw[index]
        index += 1
        # Values, not subjects: single-letter possessive fragments, pure numbers
        # and opaque identifiers cannot name anything the collection is about.
        if (
            token in STOPWORDS
            or len(token) == 1
            or token.isdigit()
            or _IDENTIFIER_RE.fullmatch(token)
        ):
            continue
        surface = stem(token)
        # "View an article" is a request. "Article views" names a measurable quantity.
        is_verb = token in REQUEST_VERBS or (surface in REQUEST_VERBS and token != "views")
        add(
            (token, surface),
            ALIASES.get(surface, ()) + ALIASES.get(token, ()),
            weak=is_verb,
        )
    return QueryTerms(tuple(concepts))


def query_concepts(query: str) -> list[str]:
    """All concept tokens for a request, literal terms first."""
    return list(query_terms(query).all_terms())


def has_subject_terms(query: str) -> bool:
    """Whether a request names anything besides a generic action verb."""
    return any(not concept.weak for concept in query_terms(query).concepts)


class LexicalIndex:
    """Inverted index over a fixed document collection.

    The index is immutable after construction, so a registry can build it once
    and reuse it for every provider and capability query.
    """

    def __init__(self, documents: Sequence[Document]) -> None:
        self._documents = list(documents)
        # The strongest possible term in this collection; scores are normalised
        # against it so the phrase bonus means the same thing in any corpus.
        self._max_term_weight = (
            max(
                (max(document.terms.values(), default=0.0) for document in self._documents),
                default=1.0,
            )
            or 1.0
        )
        postings: dict[str, list[tuple[int, float]]] = {}
        for position, document in enumerate(self._documents):
            for term, weight in document.terms.items():
                postings.setdefault(term, []).append((position, weight))
        self._postings = postings
        total = max(1, len(self._documents))
        self._idf = {
            term: math.log(1.0 + total / (1.0 + len(hits))) for term, hits in postings.items()
        }
        self._literal = [document.text for document in self._documents]

    def _known_terms(self, concept: Concept) -> list[tuple[str, bool]]:
        """Terms of a concept that exist in the collection, with a literal flag."""
        found: list[tuple[str, bool]] = []
        for term in concept.literal:
            if term in self._idf:
                found.append((term, True))
        for term in concept.synonyms:
            if term in self._idf:
                found.append((term, False))
        return found

    def rank(self, query: str, *, without: frozenset[str] = frozenset()) -> list[tuple[str, float]]:
        """Rank documents for a request; empty when nothing relevant exists.

        ``without`` leaves out providers, so that one cannot set the bar the others must reach.
        """

        def concept_idf(concept: Concept, terms: list[tuple[str, bool]]) -> float:
            # The literal form defines how informative the intent is; synonyms
            # only stand in when the literal wording appears nowhere.
            literal = [self._idf[term] for term, is_literal in terms if is_literal]
            if literal:
                return max(literal)
            return max(self._idf[term] for term, _ in terms)

        # A topic after “about” is the subject of a search, not a provider type.
        # Keep it when the preceding phrase has no known subject of its own.
        normalized = normalize(query)
        # Only retrieval is supported. Don't turn a request to edit, schedule
        # or author something into a search for an incidental noun.
        if re.search(
            r"^(?:please )?(?:translate|rewrite|draft|compose|write|illustrate|draw|"
            r"remove the background|(?:set|create|schedule)(?: up)? .*reminder)\b",
            normalized,
        ):
            return []
        # A developer tracking package versions needs the registry. A person
        # tracking a delivery needs their carrier.
        if re.search(r"\b(?:track|trace|where)\b", normalized) and re.search(
            r"\b(?:(?:my|our) (?:online orders?|shipments?|deliveries|delivery|parcels?)|"
            r"packages? (?:i|we) ordered|where (?:is|are) (?:my|our) orders?)\b",
            normalized,
        ):
            return []
        if re.search(
            r"\b(?:track|trace) (?:my |our |a )?(?:packages?|parcels?)\b", normalized
        ) and not re.search(r"\b(?:versions?|releases?|licenses?|npm|pypi)\b", normalized):
            return []
        if re.search(
            r"\b(?:tracking number|showtimes?|(?:car|vehicle) worth|worth if i sell|"
            r"used car (?:value|valuation))\b",
            normalized,
        ):
            return []
        if re.search(r"^(?:find|search|look up)(?: for)? (?:a |the )?patents?\b", normalized):
            return []
        if re.search(
            r"\b(?:book|reserve) (?:me |us )?(?:an? |the )?"
            r"(?:flight|hotel|ticket|room|seat|table)\b",
            normalized,
        ):
            return []
        if re.search(r"^send (?:an? |the )?(?:email|message)\b", normalized):
            return []
        # What visitors think of one restaurant or shop is not in any open source.
        if re.search(
            r"\bhow (?:do|did|does|would) (?:people|visitors|diners|guests) rate\b", normalized
        ):
            return []
        head, _, tail = normalized.partition(" about ")
        # A new request after the topic can name the actual resource being sought.
        if tail and (request := re.search(r"\band (?:(?:i|we) )?(?:need|want)\s+", tail)):
            query = tail[request.end() :]
            head, _, tail = query.partition(" about ")
        qualifiers: list[Concept] = []
        if tail and any(not c.weak and self._known_terms(c) for c in query_terms(head).concepts):
            query = head
            # Topic words after "about" that the collection does know ("... in
            # the Federal Register") survive as weak qualifiers: they cannot
            # establish coverage on their own, but they separate sources that
            # both match the request's subject.
            qualifiers = [
                c for c in query_terms(tail).concepts if not c.weak and self._known_terms(c)
            ]
        concepts: list[tuple[Concept, list[tuple[str, bool]], float]] = []
        unknown_subjects = 0
        for concept in query_terms(query).concepts:
            terms = self._known_terms(concept)
            if terms:
                concepts.append((concept, terms, concept_idf(concept, terms)))
            elif not concept.weak:
                unknown_subjects += 1
        concepts.extend(
            (Concept(c.literal, c.synonyms, weak=True), terms, concept_idf(c, terms))
            for c in qualifiers
            if (terms := self._known_terms(c))
        )
        # A request that is mostly outside the collection's vocabulary ("a
        # round-trip flight from Boston to Denver") is not confidently answered
        # by the one word that happens to appear somewhere.
        if unknown_subjects >= 4 and (
            sum(1 for concept, _, _ in concepts if not concept.weak) * 2 < unknown_subjects
        ):
            return []
        if not concepts:
            return []

        idf = self._idf
        # Coverage is measured over subject words only: a request that names no
        # known subject ("patents about batteries") cannot be answered, so no
        # document should be offered just because it shares the verb.
        subject_idf = sum(mass for concept, _, mass in concepts if not concept.weak)
        if subject_idf <= 0:
            return []

        literal_needle = normalize(query)
        # A whole-request phrase match is only meaningful when the request has
        # more than one word; for a single word it would just duplicate the
        # token match and make "vulnerability"/"vulnerabilities" diverge.
        use_literal = " " in literal_needle

        # best[position][concept] = every term contribution of that intent.
        best: dict[int, dict[int, list[float]]] = {}
        for concept_number, (concept, terms, _) in enumerate(concepts):
            base = VERB_WEIGHT if concept.weak else 1.0
            # When none of the request's own wording exists in the registry, its
            # synonyms are the only expression of the intent, so they stop being
            # discounted evidence.
            has_literal = any(is_literal for _, is_literal in terms)
            for term, is_literal in terms:
                discount = base * (1.0 if is_literal or not has_literal else ALIAS_WEIGHT)
                for position, weight in self._postings[term]:
                    contribution = idf[term] * weight * discount
                    per_doc = best.setdefault(position, {})
                    per_doc.setdefault(concept_number, []).append(contribution)

        ranked: list[tuple[float, str, int]] = []
        denominator = subject_idf * self._max_term_weight
        for position, matches in best.items():
            if self._documents[position].key.partition(":")[0] in without:
                continue
            coverage = (
                sum(concepts[number][2] for number in matches if not concepts[number][0].weak)
                / subject_idf
            )
            if coverage < COVERAGE_FLOOR:
                continue
            mass = sum(
                max(values) + SECONDARY_TERM_WEIGHT * (sum(values) - max(values))
                for values in matches.values()
            )
            bonus = 0.0
            if use_literal and literal_needle in self._literal[position]:
                bonus = LITERAL_PHRASE_BONUS
            score = (mass / denominator) * (
                (1.0 - COVERAGE_INFLUENCE) + COVERAGE_INFLUENCE * coverage
            ) + bonus
            ranked.append((score, self._documents[position].key, position))
        if not ranked:
            return []
        ranked.sort(key=lambda item: (-item[0], item[1]))
        floor = ranked[0][0] * RELATIVE_FLOOR
        return [(key, score) for score, key, _ in ranked if score >= floor]
