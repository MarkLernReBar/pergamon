"""Identify catalog subjects by published song, plot, venue and fixture details."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from pydantic import JsonValue

from pergamon.intents import Route, call
from pergamon.questions import Row
from pergamon.run import Pick, Run

__all__ = ["EntertainmentRoute", "collect", "interpret", "wants_suggestion"]

_QUOTES = "\"'`“”‘’"
_SPACE = re.compile(r"\s+")

# Function words only: anything here is grammar or a category noun, never a
# subject, so a capitalised run made only of these cannot name a work or club.
_STOP = frozenset(
    "a an the and or of for in on at from with to by as is was are were be been "
    "what which who whom whose when where how why this that these those it its "
    "season seasons matchday round final last closing club clubs team teams "
    "franchise league record records catalog catalogue entry number show series "
    "music artist band group".split()
)
_LEAGUE_WORDS = frozenset("baseball hockey soccer football bundesliga liga mlb nhl".split())


def _normal(value: str) -> str:
    """Casefolded ASCII words, so ``München`` and ``Munchen`` compare alike."""
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text.casefold()))


def _without_article(value: str) -> str:
    return re.sub(r"^(?:the|a|an)\s+", "", _normal(value))


def _clean(value: str) -> str | None:
    """Trim a proposal to a query string; keep its words, drop quoting noise."""
    text = _SPACE.sub(" ", value).strip().strip(_QUOTES).strip(" .,;:!?)]}(")
    text = text[:120].strip()
    return text if len(text) >= 2 and re.search(r"\w", text) else None


def _name_score(proposal: str, title: str) -> int:
    """How a publisher title answers a proposed name; 0 means it does not."""
    target, name = _without_article(proposal), _without_article(title)
    if not target or not name:
        return 0
    if target == name:
        return 4
    target_tokens, name_tokens = target.split(), name.split()
    if len(target_tokens) >= 2 and all(token in name_tokens for token in target_tokens):
        return 3
    if all(token in target_tokens for token in name_tokens):
        return 2
    return 0


def _fits(proposal: str, value: str) -> bool:
    """Whether a park/city value is named by the proposal, token for token."""
    wanted = _normal(proposal).split()
    offered = set(_normal(value).split())
    return bool(wanted) and all(token in offered for token in wanted)


# --------------------------------------------------------------------------- cues

_TV_WORK = re.compile(
    r"\b(?:sitcom|tv\s+(?:show|series)|television\s+(?:show|series)|"
    r"(?:show|series|sitcom)\s+(?:follows|is\s+about|centers?\s+on|revolves?\s+around))\b",
    re.I,
)
_TV_CATALOG = re.compile(
    r"\b(?:tv|television)\s+(?:catalog(?:ue)?|database|records?)\b",
    re.I,
)
_TV_ENTRY = re.compile(r"\bentry\s+(?:number|id|identifier)\b", re.I)
_TV_DESCRIBES = re.compile(
    r"\b(?:show|series|sitcom)\b[^.!?]{0,24}\bfollows\b"
    r"|\b(?:show|series|sitcom)\s+(?:is\s+about|centers?\s+on|revolves?\s+around)\b",
    re.I,
)
_TV_ELSEWHERE = re.compile(
    r"\b(?:how\s+many|episodes?|seasons?|cast|starring|who\s+plays|"
    r"which\s+network|what\s+network|aired|airs|premiere[sd]?)\b",
    re.I,
)

_MUSIC_REFERENCE = re.compile(
    r"\b(?:musicbrainz|open\s+music\s+encyclopedia|music\s+encyclopedia|mbid|"
    r"(?:band|artist|group|musician|singer)'?s?\s+page)\b",
    re.I,
)
_MUSIC_IDENTIFIER = re.compile(r"\bartist\s+(?:identifier|id)\b", re.I)
# A bare "artist identifier" is also an art-museum phrase; a music noun separates them.
_MUSIC_NOUN = re.compile(
    r"\b(?:music|band|song|album|singer|musician|recording|quartet|trio|duo|group)\b",
    re.I,
)
_MUSIC_DESCRIPTION = re.compile(
    r"\b(?:quartet|trio|duo|band|group|singer|songwriter|musician|dj)\b"
    r"[^.!?]{0,60}\b(?:behind|recorded|released|sang|sings|performed|formed)\b",
    re.I,
)
_MUSIC_ELSEWHERE = re.compile(
    r"\b(?:who\s+(?:sings|sang|performs|recorded)|album|discography|line-?up|"
    r"members?|how\s+many|track|single|mixtape|soundtrack)\b",
    re.I,
)
_ARTIST_FRAME = re.compile(
    r"\b(?:for|about|of)\s+(?:the\s+)?"
    r"(?P<name>[A-Z][\w'’&.-]*(?:\s+(?:[A-Z][\w'’&.-]*|of|the|and|&))*)"
    r"(?=[,.;:!?]|\s+(?:and|who|which|that|is|was|has|had|with)\b|$)"
)

_FINAL_ROUND = re.compile(r"\b(?:final|last|closing)\s+(?:match\s?day|round|fixtures?)\b", re.I)
_BUNDESLIGA = re.compile(r"\bbundesliga\b", re.I)
_LIGA2 = re.compile(r"\b(?:2\.?\s*bundesliga|zweite\s+bundesliga|second\s+bundesliga)\b", re.I)
_LIGA3 = re.compile(r"\b(?:3\.?\s*liga|third\s+liga)\b", re.I)
_AMERICAN_FOOTBALL = re.compile(r"\b(?:nfl|super\s+bowl|american\s+football)\b", re.I)
# A season of a German league is a double round-robin, so its final round is
# 2 x (clubs - 1): 34 for the two 18-club Bundesligas, 38 for the 20-club 3. Liga.
_ROUNDS: dict[str, int] = {"bl1": 34, "bl2": 34, "bl3": 38}

_MLB = re.compile(r"\b(?:mlb|major\s+league\s+baseball)\b", re.I)
_NHL = re.compile(r"\b(?:nhl|national\s+hockey\s+league)\b", re.I)
_TEAM_FRAME = re.compile(
    r"\b(?:did|does|for|of|named|called|about)\s+(?:the\s+)?"
    r"(?P<name>[A-Z][\w'’&.-]*(?:\s+(?:[A-Z0-9][\w'’&.-]*|\d{1,2}))*)"
    r"(?=[,.;:!?]|\s+(?:compete|play|plays|carry|carries|assign|assigned|"
    r"list|listed|record|records|host|hosted|which|who|and|that)\b|$)"
)
_HOME_PARK = re.compile(
    r"\b(?:calls?|called|named)\s+"
    r"(?P<venue>[A-Z][\w'’&.-]*(?:\s+[A-Z0-9][\w'’&.-]*){0,4})\s+"
    r"(?:its|their|his)\s+home\b",
    re.I,
)
_CITY = re.compile(
    r"\b(?:in|at|from|near)\s+"
    r"(?P<city>[A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,2})"
    r"(?=[?!,.;:]|\s+(?:and|which|who|that|on|with|for|to)\b|$)"
)
_PROPER_RUN = re.compile(r"\b[A-Z][\w'’&.-]*(?:\s+(?:[A-Z][\w'’&.-]*|\d{1,2}))*")
_PLAYERS = re.compile(
    r"\b(?:players?|pitchers?|goaltenders?|rosters?|coaches?|manager|"
    r"does\s+[\w'’.-]+(?:\s+[\w'’.-]+){0,3}\s+play)\b",
    re.I,
)
_SIDE_HOME = re.compile(r"\b(?:hosted|hosts?|hosting|home\s+fixture|at\s+home)\b", re.I)
_SIDE_AWAY = re.compile(
    r"\b(?:away\s+from\s+home|away\s+fixture|on\s+the\s+road|visited|visiting)\b", re.I
)


def _proper_names(text: str) -> list[str]:
    found: list[str] = []
    for match in _PROPER_RUN.finditer(text):
        name = match.group(0).strip(" ,;:.")
        tokens = _normal(name).split()
        if not tokens or all(token in _STOP for token in tokens):
            continue
        if any(token in _LEAGUE_WORDS for token in tokens):
            continue
        if len(tokens) == 1 and len(tokens[0]) < 2:
            continue
        found.append(name)
    return found


def _framed_name(pattern: re.Pattern[str], text: str, group: str = "name") -> str | None:
    match = pattern.search(text)
    if not match:
        return None
    name = match.group(group).strip(" ,;:.")
    tokens = _normal(name).split()
    if not tokens or all(token in _STOP for token in tokens):
        return None
    return name


def _season(text: str) -> int | None:
    match = re.search(r"\b(20\d{2})(?:\s*[-/]\s*\d{2,4})?\b", text)
    if not match:
        return None
    year = int(match.group(1))
    return year if 2002 <= year <= 2100 else None


# --------------------------------------------------------------------------- routes


class EntertainmentRoute(Route):
    """A lookup whose rows must be matched against a named publisher entity.

    ``target`` is the club/work/artist the question or the caller's proposal
    identifies. ``venue`` and ``city`` are identifier clues taken from the
    question itself. ``season``/``matchday``/``side`` place a fixture. None of
    these is evidence: each is checked against publisher records by
    :func:`collect`.
    """

    medium: Literal["television", "music", "mlb", "nhl", "bundesliga"]
    target: str | None = None
    venue: str | None = None
    city: str | None = None
    season: int | None = None
    matchday: int | None = None
    side: Literal["home", "away"] | None = None
    decade: int | None = None


def _television(text: str, suggestion: str | None) -> EntertainmentRoute | None:
    work = _TV_WORK.search(text)
    catalog = _TV_CATALOG.search(text)
    entry = _TV_ENTRY.search(text)
    if not (work or catalog or entry):
        return None
    if _TV_ELSEWHERE.search(text):
        return None
    quoted = re.search(rf"[{_QUOTES}]([^{_QUOTES}\n]{{2,120}})[{_QUOTES}]", text)
    if quoted:
        # The older rules already read an explicitly quoted title.
        return None
    describes = _TV_DESCRIBES.search(text)
    if not (work or describes):
        return None
    if not (entry or catalog or suggestion):
        # A bare description without a catalog reference stays with the older rules.
        return None
    title = _clean(suggestion) if suggestion else None
    if title is None:
        return EntertainmentRoute(
            medium="television",
            clarify="Which TV show title should I look up?",
        )
    return EntertainmentRoute(
        medium="television",
        target=title,
        calls=[call("tvmaze", "shows.search", query=title, limit=10)],
        scope="TV show title and catalog entry records",
        subject=title,
        unique=True,
    )


def _music(text: str, suggestion: str | None) -> EntertainmentRoute | None:
    identifier = _MUSIC_IDENTIFIER.search(text) and _MUSIC_NOUN.search(text)
    if not (_MUSIC_REFERENCE.search(text) or identifier or _MUSIC_DESCRIPTION.search(text)):
        return None
    if _MUSIC_ELSEWHERE.search(text):
        return None
    artist = _framed_name(_ARTIST_FRAME, text)
    if artist is None:
        artist = _clean(suggestion) if suggestion else None
    if artist is None:
        return EntertainmentRoute(
            medium="music",
            clarify="Which music artist should I look up?",
        )
    return EntertainmentRoute(
        medium="music",
        target=artist,
        calls=[call("musicbrainz", "artists.search", query=artist, limit=10)],
        scope="Music artist identity records",
        subject=artist,
        unique=True,
    )


def _bundesliga(text: str) -> EntertainmentRoute | None:
    if not (_FINAL_ROUND.search(text) or _LIGA3.search(text)):
        return None
    if _AMERICAN_FOOTBALL.search(text):
        return None
    if _LIGA2.search(text):
        league = "bl2"
    elif _BUNDESLIGA.search(text):
        league = "bl1"
    elif _LIGA3.search(text):
        league = "bl3"
    else:
        return None
    if not _FINAL_ROUND.search(text):
        return None
    season = _season(text)
    clubs = _proper_names(text)
    if season is None or not clubs:
        return None
    side: Literal["home", "away"] | None = None
    if _SIDE_AWAY.search(text):
        side = "away"
    elif _SIDE_HOME.search(text):
        side = "home"
    matchday = _ROUNDS[league]
    return EntertainmentRoute(
        medium="bundesliga",
        target=clubs[0],
        season=season,
        matchday=matchday,
        side=side,
        calls=[
            call(
                "openliga",
                "matches.matchday",
                league=league,
                season=season,
                matchday=matchday,
            )
        ],
        scope=f"Fixtures for matchday {matchday} of the {season} {league} season",
        subject=clubs[0],
    )


def _team(text: str, medium: Literal["mlb", "nhl"]) -> EntertainmentRoute | None:
    cue = _MLB if medium == "mlb" else _NHL
    if not cue.search(text) or _PLAYERS.search(text):
        return None
    target = _framed_name(_TEAM_FRAME, text)
    venue = _framed_name(_HOME_PARK, text, "venue") if medium == "mlb" else None
    city = _framed_name(_CITY, text, "city")
    if target is None and venue is None and city is None:
        # A directory or league-wide request stays with the older rules.
        return None
    options: dict[str, JsonValue] = {}
    query = target or city
    if query:
        options["query"] = query[:80]
    season = _season(text) if medium == "mlb" else None
    if season is not None:
        options["season"] = season
    return EntertainmentRoute(
        medium=medium,
        target=target,
        venue=venue,
        city=city,
        season=season,
        calls=[call(f"{medium}-stats" if medium == "mlb" else "nhl", "teams.search", **options)],
        scope="MLB team directory" if medium == "mlb" else "NHL team directory",
        subject=target or venue or city,
        unique=True,
    )


def interpret(question: str, *, suggestion: str | None = None) -> Route | None:
    """Return an entertainment identification route, or None for other domains."""
    text = _SPACE.sub(" ", question).strip()
    if not text or "://" in text:
        return None
    return (
        _television(text, suggestion)
        or _music(text, suggestion)
        or _bundesliga(text)
        or _team(text, "mlb")
        or _team(text, "nhl")
    )


def research_route(question: str) -> Route | None:
    """Use an identifiable song or a plot as the first hop when no title was supplied."""
    route = interpret(question)
    if not isinstance(route, EntertainmentRoute) or not route.clarify:
        return route
    if route.medium == "music":
        song = re.search(r"""(?<!\w)["'‘“]([^"'’”]{2,120})['"’”](?!\w)""", question)
        if song and _MUSIC_DESCRIPTION.search(question):
            era = re.search(r"\b((?:19|20)\d0)['’]?s\b", question)
            return EntertainmentRoute(
                medium="music",
                subject=song[1],
                decade=int(era[1]) if era else None,
                calls=[call("itunes", "media.search", query=song[1], media="music", limit=10)],
                scope="Song credits checked against the artist catalog",
            )
    if route.medium == "television":
        subject = re.search(
            r"\b(sitcom|series|show) (?:follows|is about|centers? on|revolves? around) "
            r"(?:an? |the )?([^,?!.]+)",
            question,
            re.I,
        )
        if not subject:
            return route
        description = subject[2]
        if named := re.search(r"([\w-]+) named ([A-Z][\w-]*)", description):
            terms = [named[1], named[2], subject[1]]
        else:
            topic = re.split(r"\b(?:of|in|at|who|that|where)\b", description)[0].strip()
            terms = [subject[1], topic]
            if setting := re.search(r"\b([\w-]+) (?:in|near) ([A-Z][\w-]*)", description):
                terms.extend((setting[1], setting[2]))
        if len(" ".join(terms).split()) < 3:
            return route
        return EntertainmentRoute(
            medium="television",
            calls=[call("wikipedia", "pages.search", query=" ".join(terms), limit=8)],
            scope="Series described in the encyclopedia, checked against TV catalog summaries",
        )
    return route


def wants_suggestion(question: str) -> bool:
    """Whether this question identifies a work by description alone.

    Only then may the caller supply an inferred title or artist; every other
    missed subject is a genuine clarification, not an invitation to guess.
    """
    text = _SPACE.sub(" ", question).strip()
    if not text or "://" in text:
        return False
    for route in (_television(text, None), _music(text, None)):
        if route is not None and route.clarify:
            return True
    return False


# --------------------------------------------------------------------------- collection

_TV_COLUMNS = ("id", "network", "premiered", "status")
_MUSIC_COLUMNS = ("mbid", "artist_type", "country", "disambiguation")
_MLB_COLUMNS = ("id", "league", "division", "venue", "location", "team_name", "season")
_NHL_COLUMNS = ("id", "franchise_id", "common_name", "abbreviation")
_MATCH_COLUMNS = (
    "match_id",
    "home_team",
    "away_team",
    "kickoff_utc",
    "matchday",
    "stadium",
    "city",
)
_DIRECTORY_SIZE = 40


def _best(scored: list[tuple[int, Pick]]) -> list[Pick]:
    if not scored:
        return []
    top = max(score for score, _ in scored)
    if top <= 0:
        return []
    return [pick for score, pick in scored if score == top]


def _missing(run: Run, description: str) -> None:
    """Say whether nothing matched or the publisher failed: they differ for the reader."""
    reported = getattr(getattr(run, "report", None), "sources", [])
    failed = next((source for source in reported if source.status == "error"), None)
    if failed is not None:
        code = getattr(getattr(failed, "error", None), "code", None)
        suffix = f" ({code})" if code else ""
        run.note(
            f"The publisher lookup for {description} failed{suffix}; no record is cited.",
            incomplete=True,
        )
    else:
        run.note(f"No publisher record matched {description}.", incomplete=True)


def _rows(run: Run, picks: list[Pick], description: str) -> list[Row]:
    if not picks:
        _missing(run, description)
        return []
    rows = [pick.row() for pick in picks]
    if len(rows) > 1:
        run.note(
            f"Several publisher records match {description}; a detail is needed to choose.",
            incomplete=True,
        )
        for row in rows:
            for fact in row.fields.values():
                fact.confidence = "candidate"
    return rows


def _context_score(text: str, pick: Pick) -> int:
    """Words the question and the publisher's own description share.

    Two publishers can carry the same name for different entities. The
    question's wording ("Swedish pop quartet") is only used to read the
    publisher's metadata, never as evidence on its own.
    """
    facts = pick.record.facts
    described: list[str] = []
    for key in ("summary", "disambiguation", "artist_type", "entity_type", "country"):
        value = facts.get(key)
        if isinstance(value, str):
            described.append(value)
    for key in ("tags", "labels"):
        value = facts.get(key)
        if isinstance(value, list):
            described.extend(item for item in value if isinstance(item, str))
    offered = set(_normal(" ".join(described)).split())
    wanted = {word for word in _normal(text).split() if len(word) >= 4}
    return len(wanted & offered)


def _name_rows(run: Run, picks: list[Pick], proposal: str, what: str) -> list[Row]:
    scored = [(_name_score(proposal, pick.record.title), pick) for pick in picks]
    contenders = _best(scored)
    if len(contenders) > 1:
        context = {
            pick.record.id: _context_score(run.request.question, pick) for pick in contenders
        }
        best = max(context.values())
        preferred = [pick for pick in contenders if context[pick.record.id] == best]
        if best > 0 and len(preferred) == 1:
            contenders = preferred
    return _rows(run, contenders, f"the proposed {what} {proposal!r}")


def _clues(question: str, summary: str) -> set[str]:
    ignored = {
        "which",
        "what",
        "this",
        "does",
        "about",
        "follows",
        "that",
        "with",
        "where",
        "show",
        "series",
        "television",
        "sitcom",
        "american",
        "catalog",
        "give",
        "entry",
        "number",
        "home",
        "their",
        "from",
        "they",
        "after",
        "before",
        "through",
        "when",
        "into",
        "around",
    }
    clues = {w for w in _normal(question).split() if len(w) >= 4 and w not in ignored}
    return clues.intersection(_normal(summary).split())


async def _described_show(run: Run, route: EntertainmentRoute) -> list[Row]:
    candidates: list[tuple[int, Pick]] = []
    for page in await run.read(route.calls[0], 8):
        if not re.search(r"\((?:[^()]+ )?(?:TV|television) series\)$", page.record.title, re.I):
            continue
        score = len(_clues(run.request.question, str(page.record.facts.get("summary", ""))))
        candidates.append((score, page))
    best = _best(candidates)
    if len(best) != 1:
        _missing(run, "a unique series description")
        return []
    page = best[0]
    title = page.record.title.rsplit(" (", 1)[0]
    if not 1 <= len(title) <= 120:
        return []
    shows = await run.read(
        call("tvmaze", "shows.search", query=title, limit=10), 10, columns=_TV_COLUMNS
    )
    relevant = [
        p
        for p in shows
        if _normal(p.record.title) == _normal(title)
        and len(_clues(run.request.question, str(p.record.facts.get("summary", "")))) >= 2
    ]
    rows = _rows(run, relevant, "the same title and plot clues in both catalogs")
    for row in rows:
        row.fields.update({"reference_" + k: cell for k, cell in page.row().fields.items()})
    if rows:
        run.note("The entry matches the title and plot clues in two catalog summaries.")
    return rows


async def _song_credit(run: Run, route: EntertainmentRoute) -> list[Row]:
    songs = await run.read(route.calls[0], 10)
    credited: dict[str, Pick] = {}
    for song in songs:
        artist = song.record.facts.get("artist")
        released = str(song.record.facts.get("released_at", ""))[:4]
        if not isinstance(artist, str) or not 1 <= len(artist) <= 120:
            continue
        if _normal(song.record.title) != _normal(route.subject or ""):
            continue
        if route.decade and (not released.isdigit() or int(released) // 10 != route.decade // 10):
            continue
        credited.setdefault(artist, song)
    if len(credited) != 1:
        _missing(run, "a unique artist credit for the recording")
        return []
    artist, recording = next(iter(credited.items()))
    hits = await run.read(
        call("musicbrainz", "artists.search", query=artist, limit=10), 10, columns=_MUSIC_COLUMNS
    )
    rows = _name_rows(run, hits, artist, "credited artist")
    for row in rows:
        row.fields.update({"recording_" + k: cell for k, cell in recording.row().fields.items()})
    if rows:
        run.note(
            "The recording credits this artist name. The search covers a bounded page of releases."
        )
    return rows


async def _television_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    assert route.target is not None
    picks = await run.read(route.calls[0], 10, columns=_TV_COLUMNS)
    rows = _name_rows(run, picks, route.target, "show title")
    if rows:
        run.note("The title came from a proposal and is cited only as the matched record.")
    return rows


async def _music_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    assert route.target is not None
    picks = await run.read(route.calls[0], 10, columns=_MUSIC_COLUMNS)
    rows = _name_rows(run, picks, route.target, "artist")
    if rows:
        run.note("The artist came from a proposal and is cited only as the matched record.")
    return rows


def _club_value(pick: Pick, *names: str) -> str:
    facts = pick.record.facts
    for name in names:
        value = facts.get(name)
        if isinstance(value, str) and value:
            return value
    return ""


def _club_rows(run: Run, picks: list[Pick], route: EntertainmentRoute) -> list[Row]:
    scored: list[tuple[int, Pick]] = []
    description = f"club {route.target or route.venue or route.city!r}"
    for pick in picks:
        facts = pick.record.facts
        title = pick.record.title
        if route.venue:
            score = _name_score(route.venue, _club_value(pick, "venue"))
            description = f"home park {route.venue!r}"
        elif route.city:
            named = " ".join(
                filter(None, (title, _club_value(pick, "location"), _club_value(pick, "name")))
            )
            score = 3 if _fits(route.city, named) else 0
            description = f"city {route.city!r}"
        elif route.target:
            score = _name_score(
                route.target,
                " ".join(filter(None, (title, str(facts.get("name") or "")))),
            )
            description = f"club {route.target!r}"
        else:
            score, description = 0, "the requested club"
        scored.append((score, pick))
    return _rows(run, _best(scored), description)


async def _mlb_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    picks = await run.read(route.calls[0], _DIRECTORY_SIZE, columns=_MLB_COLUMNS)
    return _club_rows(run, picks, route)


async def _nhl_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    picks = await run.read(route.calls[0], _DIRECTORY_SIZE, columns=_NHL_COLUMNS)
    return _club_rows(run, picks, route)


def _sides(pick: Pick) -> tuple[str, str]:
    home, _, away = pick.record.title.partition(" vs ")
    home = str(pick.record.facts.get("home_team") or home).strip()
    away = str(pick.record.facts.get("away_team") or away).strip()
    return home, away


def _club_overlap(club: str, team: str) -> int:
    """Length of the longest meaningful word the club and team share.

    Club names differ between publishers and questions (translated city names),
    but a distinctive word is stable; a short shared word proves nothing.
    """
    wanted = {word for word in _normal(club).split() if len(word) >= 5}
    offered = set(_normal(team).split())
    return max((len(word) for word in wanted & offered), default=0)


async def _bundesliga_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    assert route.target is not None and route.matchday is not None
    picks = await run.read(route.calls[0], 10, columns=_MATCH_COLUMNS)
    day = route.matchday
    picks = [pick for pick in picks if str(pick.record.facts.get("matchday") or day) == str(day)]
    scored: list[tuple[int, Pick]] = []
    for pick in picks:
        home, away = _sides(pick)
        if route.side == "home":
            score = _club_overlap(route.target, home)
        elif route.side == "away":
            score = _club_overlap(route.target, away)
        else:
            score = max(_club_overlap(route.target, home), _club_overlap(route.target, away))
        scored.append((score, pick))
    return _rows(run, _best(scored), f"club {route.target!r} on matchday {day}")


async def collect(run: Run, route: EntertainmentRoute) -> list[Row]:
    """Read publisher records and keep only the entity the question identifies."""
    if not isinstance(route, EntertainmentRoute):
        raise TypeError("collect() needs an EntertainmentRoute")
    match route.medium:
        case "television":
            if route.calls[0].provider == "wikipedia":
                return await _described_show(run, route)
            return await _television_rows(run, route)
        case "music":
            if route.calls[0].provider == "itunes":
                return await _song_credit(run, route)
            return await _music_rows(run, route)
        case "mlb":
            return await _mlb_rows(run, route)
        case "nhl":
            return await _nhl_rows(run, route)
        case "bundesliga":
            return await _bundesliga_rows(run, route)
    raise ValueError("Unsupported entertainment medium")
