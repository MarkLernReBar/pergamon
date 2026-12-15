"""Identify catalog subjects by published song, plot, venue and fixture details."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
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
    "a an the and or of for in on at from with to by as is was are were be been do does did "
    "what which who whom whose when where how why this that these those it its there "
    "season seasons matchday round final last closing club clubs team teams "
    "franchise league record records catalog catalogue entry number show series "
    "music artist band group".split()
)
_LEAGUE_WORDS = frozenset(
    "baseball hockey soccer football bundesliga liga mlb nhl german germany deutsch".split()
)
# A sentence may open with a count ("One fixture ..."); that capital is grammar.
_NUMBER_WORDS = frozenset("one two three four five six seven eight nine ten".split())
# Clock labels are units, never a subject.
_ZONES = frozenset("utc gmt cet cest bst est edt".split())

_MONTHS: dict[str, int] = {
    name: index
    for index, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}
_WEEKDAYS: dict[str, int] = {
    name: index
    for index, name in enumerate(
        ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    )
}
_CALENDAR = frozenset(_MONTHS) | frozenset(_WEEKDAYS)

# Words that name what the question asks for, or that describe any work of the
# medium. They are useful for reading an answer frame but not for finding the
# subject, so they never enter an encyclopedia query.
_QUERY_FRAME = (
    _STOP
    | _CALENDAR
    | _LEAGUE_WORDS
    | frozenset(
        """
        identify identifies entry entries artist artists
        genre genres tag tags style styles episode episodes guide identifier id numeric
        name title release released album songs song track tracks attach attaches attached
        label labels set discography formation formed founded founding retired retirement
        disbanded kickoff timestamp opponent opponents fixture fixtures play played plays
        performs performed performance star starred starring turn turned turns announce
        announced carry carried carries describe describes described represent represents
        represented given assign assigned filed file files list lists listed compete
        competed competing compile compiled division feed
        follows followed following about centers centres revolves revolve focuses focused
        examines depicts features based chronicles tells
        put out
        give gives giving them they their it us we you
        first second third fourth fifth sixth seventh eighth ninth tenth
        over under during between within after before whose while also only just
        several former current currently home away who which what
        spent spend spends devoted
        """.split()
    )
    | _NUMBER_WORDS
)


def _normal(value: str) -> str:
    """Casefolded ASCII words, so ``München`` and ``Munchen`` compare alike."""
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text.casefold()))


def _without_article(value: str) -> str:
    return re.sub(r"^(?:the|a|an)\s+", "", _normal(value))


def _clean(value: str) -> str | None:
    """Trim a proposal to a query string; keep its words, drop quoting noise."""
    text = _SPACE.sub(" ", value).strip().strip(_QUOTES).strip(" .,;:!?)]}(")
    # A club named in the plural possessive ("the Hurricanes'") still names the club.
    text = text.rstrip("'’").strip()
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


# A question may say which namesake it does not want ("X, as opposed to the Y band").
# Those words describe the other entity: they must not be searched for, read as
# the subject's context, or count in favour of the record they describe.
_EXCLUSION = re.compile(
    r"[,;]?\s*\b(?:as\s+opposed\s+to|as\s+distinct\s+from|as\s+distinguished\s+from|"
    r"rather\s+than|instead\s+of|other\s+than|apart\s+from|not\s+to\s+be\s+confused\s+with|"
    r"excluding|except(?:\s+for)?|(?:and|but)\s+not|not\s+(?:the|an?))\b[^,;.?!)]*",
    re.I,
)


def _split_exclusion(text: str) -> tuple[str, str]:
    """The question without its exclusion clauses, and the words those clauses carried."""
    excluded = " ".join(match.group(0) for match in _EXCLUSION.finditer(text))
    if not excluded:
        return text, ""
    return _SPACE.sub(" ", _EXCLUSION.sub("", text)).strip(), excluded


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
# A question that names the catalog itself asks for that catalog's record, even
# with no word saying that the subject is a television work.
_TV_REFERENCE = re.compile(r"\btvmaze\b", re.I)
_TV_DESCRIBES = re.compile(
    r"\b(?:show|series|sitcom)\b[^.!?]{0,24}\bfollows\b"
    r"|\b(?:show|series|sitcom)\s+(?:is\s+about|centers?\s+on|revolves?\s+around)\b",
    re.I,
)
# Only the interrogative frames belong to other domains. Words such as "seasons"
# or "aired" are ordinary background in a context-rich description.
_TV_ELSEWHERE = re.compile(
    r"\bhow\s+many\s+(?:episodes?|seasons?|series)\b"
    r"|\bwho\s+(?:plays?|played|stars?|voices?)\b"
    r"|\b(?:which|what)\s+network\b"
    r"|\bwhen\s+(?:did|does|was|were)\b[^.!?]{0,48}\b(?:air|airs|aired|premiere[sd]?)\b"
    r"|\bcast\s+(?:list|member|members|of)\b"
    r"|\b(?:episode|season)\s+list\b|\blist\s+of\s+(?:episodes|seasons)\b",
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
    r"[^.!?]{0,60}\b(?:behind|recorded|released|sang|sings|performed|performing|formed|founded|"
    r"called it a day|called it quits|split up|splitting up|broke up|breaking up|"
    r"broken up|disbanded|disbanding|dissolved|retired|retiring|"
    r"hung up|went their separate ways|parted ways|called time|"
    r"(?:known|famous|noted|remembered|celebrated)\s+for)\b"
    # An act's retirement can be announced after a long gloss on the act.
    r"|\b(?:quartet|trio|duo|band|group|singer|songwriter|musician|dj)\b"
    r"[^.!?]{0,120}\bannounc\w*\b[^.!?]{0,60}\b(?:retir\w+|split\w*|disband\w*|farewell)\b",
    re.I,
)
_MUSIC_ELSEWHERE = re.compile(
    r"\bhow\s+many\s+(?:albums?|songs?|tracks?|members?)\b"
    r"|\bwho\s+(?:sings?|sang|performs?)\b"
    r"|\bmembers?\s+of\s+the\s+band\b|\bline-?up\b|\btrack\s?list\b"
    r"|\blist\s+(?:the\s+)?(?:members|albums|songs)\b",
    re.I,
)
_ARTIST_FRAME = re.compile(
    r"\b(?:for|about|of)\s+(?:the\s+)?"
    r"(?P<name>[A-Z][\w'’&.-]*(?:\s+(?:[A-Z][\w'’&.-]*|of|the|and|&))*)"
    r"(?=[,.;:!?]|\s+(?:and|who|which|that|is|was|has|had|with)\b|$)"
)
# "the Minnesota indie rock band Low": the act's own name follows the noun that kinds it.
_ARTIST_AFTER_KIND = re.compile(
    r"\b(?:band|group|duo|trio|quartet|quintet|singer|songwriter|rapper|musician|dj)\s+"
    r"(?P<name>[A-Z][\w'’&.-]*(?:\s+(?:[A-Z][\w'’&.-]*|of|the|and|&))*)"
    r"(?=\s*[,.;:!?]|\s+(?:and|who|which|that|is|was|has|had|with|from)\b|\s*$)"
)
# A question may open with the act itself and then gloss it: "X, the Icelandic
# post-rock band that recorded Y". The name is the run before the comma; the
# appositive only has to name what kind of act it is.
_LEAD_ARTIST = re.compile(
    r"^(?P<name>[A-Z][\w'’&.-]*(?:\s+[A-Z][\w'’&.-]*){0,3}),\s+\S+\s+"
    r"(?P<appositive>(?:\S+\s+){0,6}\S+)"
)

# A description of a work, not a request for a count, a cast or a schedule.
_DESCRIBES = re.compile(
    r"\b(?:follows?|followed|about|cent(?:ers?|res?)|revolv(?:es?|ing)|focus(?:es|ed)?|"
    r"chronicl(?:es?|ing)|look(?:s|ed|ing)?\s+at|examines?|depicts?|starring|features?|tells?)\b"
    # A work placed in a setting ("set around a study group", "set at a college")
    # is described by that setting as clearly as by a plot verb.
    r"|\bsets?\s+(?:in|at|on|around|during)\b|\btakes?\s+place\b"
    # "Baltimore-set" places a work as plainly as "set in Baltimore", and a run
    # "spent five seasons on <subject>" says what the seasons covered.
    r"|\w-set\b|\b(?:spent|spends|devoted)\s+(?:\w+\s+){0,3}seasons?\s+(?:on|with|covering|exploring)\b",
    re.I,
)
_TV_NOUN = re.compile(r"\b(?:series|show|sitcom|episodes?|seasons?|television|tv)\b", re.I)
_FILM_WORK = re.compile(r"\b(?:film|movie|feature|documentary)\b", re.I)

_FINAL_ROUND = re.compile(r"\b(?:final|last|closing)\s+(?:match\s?day|round|fixtures?)\b", re.I)
_BUNDESLIGA = re.compile(r"\bbundesliga\b", re.I)
_LIGA2 = re.compile(r"\b(?:2\.?\s*bundesliga|zweite\s+bundesliga|second\s+bundesliga)\b", re.I)
_LIGA3 = re.compile(r"\b(?:3\.?\s*liga|third\s+liga)\b", re.I)
_AMERICAN_FOOTBALL = re.compile(r"\b(?:nfl|super\s+bowl|american\s+football)\b", re.I)
# A season of a German league is a double round-robin, so its final round is
# 2 x (clubs - 1): 34 for the two 18-club Bundesligas, 38 for the 20-club 3. Liga.
_ROUNDS: dict[str, int] = {"bl1": 34, "bl2": 34, "bl3": 38}
_MATCHDAY = re.compile(
    r"\b(?:match\s?day|spieltag)[\s-]*(?:number\s*)?(\d{1,2})\b"
    r"|\b(\d{1,2})(?:st|nd|rd|th)?[\s-]+(?:match\s?day|spieltag)\b",
    re.I,
)
# A round may be spelled out ("fifth matchday", "matchday five").
_ROUND_WORDS: dict[str, int] = {
    word: index
    for index, words in enumerate(
        (
            ("one", "first"),
            ("two", "second"),
            ("three", "third"),
            ("four", "fourth"),
            ("five", "fifth"),
            ("six", "sixth"),
            ("seven", "seventh"),
            ("eight", "eighth"),
            ("nine", "ninth"),
            ("ten", "tenth"),
            ("eleven", "eleventh"),
            ("twelve", "twelfth"),
        ),
        start=1,
    )
    for word in words
}
_MATCHDAY_WORD = re.compile(
    r"\b(?:match\s?day|spieltag)[\s-]+(" + "|".join(_ROUND_WORDS) + r")\b"
    r"|\b(" + "|".join(_ROUND_WORDS) + r")[\s-]+(?:match\s?day|spieltag)\b",
    re.I,
)
_ROUND_LABEL = re.compile(r"(?:match\s?day|spieltag|game\s?week|round|week|season)\s+\d{1,4}")
# Competitions whose matchdays this fixture feed does not publish. Naming one
# keeps a question out of the German leagues rather than reading it as one.
_OTHER_COMPETITION = re.compile(
    r"\b(?:premier\s+league|epl|la\s+liga|serie\s+a|ligue\s+1|champions\s+league|"
    r"europa\s+league|mls|eredivisie|primeira\s+liga|world\s+cup|copa|dfb-?pokal|"
    r"baseball|basketball|hockey|cricket|rugby|tennis|golf|mlb|nhl|nba)\b",
    re.I,
)

_MLB = re.compile(r"\b(?:mlb|major\s+league\s+baseball)\b", re.I)
_NHL = re.compile(r"\b(?:nhl|national\s+hockey\s+league)\b", re.I)
# A relocation is about clubs only when the question carries a sport signal. Company
# questions such as "who is moving from HubSpot to Salesforce" share the wording and
# must not reach a team directory.
_SPORT_HINT = re.compile(
    r"\b(?:hockey|baseball|basketball|football|soccer|cricket|rugby|tennis|golf|sport\w*)\b",
    re.I,
)
# A league or its feed named in a question is context; a club's name may sit right beside it.
_LEAGUE_PHRASE = re.compile(
    r"\b(?:(?:mlb|nhl)\s+)?stats\s+api\b|" + _MLB.pattern + "|" + _NHL.pattern, re.I
)
_TEAM_FRAME = re.compile(
    r"\b(?:(?:did|does|for|of|named|called|about)\s+(?:the\s+)?"
    r"|(?:division|league|conference)\s+(?:were|are|was|is|did|do|does|housed|held|included|"
    r"contained|carried|had|has)\s+(?:the\s+)?"
    r"|(?:division|league|conference)\s+the\s+)"
    r"(?P<name>[A-Z][\w'’&.-]*(?:\s+(?:[A-Z0-9][\w'’&.-]*|\d{1,2}))*)"
    r"(?=[,.;:!?]|\s+(?:compete|competed|competes|play|plays|played|carry|carries|assign|assigned|"
    r"belong|belongs|belonged|sit|sits|sat|finish|finished|appear|appeared|"
    r"list|listed|record|records|host|hosted|which|who|and|that|in|during)\b|$)"
)
# What a league directory is being asked for. Without one of these a directory
# request ("list the teams") is not an identification.
_TEAM_FEED = re.compile(
    r"\b(?:team\s+(?:id|identifier|number|feed)|numeric\s+(?:team\s+)?(?:id|identifier)|"
    r"franchise|common\s+name|abbreviation|relocat\w+)\b",
    re.I,
)
# A division exists outside sport too, so only a feed or identifier cue lets the
# club name alone choose the league.
_TEAM_ATTR = re.compile(_TEAM_FEED.pattern + r"|\bdivision\b", re.I)
_RELOCATION = re.compile(
    r"\b(?i:relocat\w*|moved|moves|moving|transferred?|shifted)\s+(?i:(?:the\s+\w+\s+)?(?:from\s+)?)"
    r"(?P<origin>[A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,2})\s+"
    r"(?i:to|into)\s+(?P<destination>[A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,2})"
)
_HOME_PARK = re.compile(
    r"\b(?:calls?|called|named)\s+"
    r"(?P<venue>[A-Z][\w'’&.-]*(?:\s+[A-Z0-9][\w'’&.-]*){0,4})\s+"
    r"(?:its|their|his)\s+home\b",
    re.I,
)
# Venues are named, not filed: a directory carries a ground's name but never a
# park as a city. Only an explicit "plays at" plus a ground-shaped name counts.
_VENUE_NOUN = (
    r"(?:Ballpark|Park|Field|Stadium|Arena|Centre|Center|Garden|Gardens|Dome|"
    r"Coliseum|Bowl|Grounds|Speedway|Complex)"
)
_PLAYS_AT = re.compile(
    r"\b(?i:play(?:s|ed)?|compete[sd]?|host(?:s|ed)?)\s+"
    r"(?i:(?:(?:their|its|his)\s+(?:home\s+)?(?:games?|fixtures?|matches?)\s+)?)"
    r"(?i:at|in)\s+"
    r"(?P<venue>[A-Z][\w'’&.-]*(?:\s+[A-Z][\w'’&.-]*){0,3}\s+" + _VENUE_NOUN + r")"
    r"(?=[,.;:!?]|\s+(?i:and|which|who|that|for|on|during|when|where|is|was)\b|$)"
)
_CITY = re.compile(
    r"\b(?:in|at|from|near)\s+"
    r"(?P<city>[A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*){0,2})"
    # A city may close a clause with a dash or parenthesis, not only a stop or a
    # following conjunction: "... in Boston — which one?".
    r"(?=[?!,.;:—–)]|\s*[—–-]|\s+(?:and|which|who|that|on|with|for|to|plays?|played|"
    r"competes?|competed|belongs?|sits?)\b|$)"
)
_PROPER_RUN = re.compile(r"\b[A-Z][\w'’&.-]*(?:\s+(?:[A-Z][\w'’&.-]*|\d{1,2}))*")
# A sentence may open with the club and gloss it afterwards: "<Club>, 2023 season: ...".
_LEAD_TEAM = re.compile(r"^(?P<name>[A-Z][\w'’&.-]*(?:\s+[A-Z0-9][\w'’&.-]*){0,3})\s*[,:–—]\s")
_PLAYERS = re.compile(
    r"\b(?:players?|pitchers?|goaltenders?|rosters?|coaches?|manager|"
    r"does\s+[\w'’.-]+(?:\s+[\w'’.-]+){0,3}\s+play)\b",
    re.I,
)
# "Does <club> play ..." asks where a club plays; only a person is a player.
_CLUB_PLAYS = re.compile(r"\b(?:club|team|franchise|side)\s+play$", re.I)
# A division is a grouping of clubs, never a club: "National League West", "NL West".
_DIVISION = re.compile(
    r"\b(?:(?i:(American|National)\s+League)|(AL|NL))\s+(?i:(East|Central|West))\b"
)
_SIDE_HOME = re.compile(
    r"\b(?:hosted|hosts?|hosting|home\s+(?:fixtures?|games?|matches?|tie|leg)|at\s+home)\b",
    re.I,
)
_SIDE_AWAY = re.compile(
    r"\b(?:away\s+from\s+home|away\s+(?:fixtures?|games?|matches?)|on\s+the\s+road|"
    r"visited|visiting)\b",
    re.I,
)

_YEAR = re.compile(r"\b((?:1[89]|20)\d{2})(?:\s*[-/]\s*(?:\d{2}|\d{4}))?\b")
_DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\.?,?\s+((?:1[89]|20)\d{2})\b")
_MONTH_DAY = re.compile(r"\b([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+((?:1[89]|20)\d{2})\b")
_ISO_DATE = re.compile(r"\b((?:1[89]|20)\d{2})-(\d{2})-(\d{2})\b")
# "... that began play in 2000": the year says when a club started, not which
# season of a feed is wanted, and only a publisher's own account can confirm it.
_START_FAMILIES: dict[str, tuple[str, ...]] = {
    "began": ("began", "begin", "begins", "start", "started", "starts", "commenced", "debuted"),
    "joined": ("joined", "entered", "admitted"),
    "founded": ("founded", "established", "created", "formed"),
}
_STARTED = re.compile(
    r"\b(?P<verb>" + "|".join(v for verbs in _START_FAMILIES.values() for v in verbs) + r")\b"
    r"[^.,;?!]{0,24}?\b(?:in|during|from|by)\s+(?:the\s+)?(?P<year>(?:1[89]|20)\d{2})\b",
    re.I,
)
_CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\s*(UTC|GMT|Z|CET|CEST|BST|EST|EDT)\b", re.I)
_OFFSETS = {"utc": 0, "gmt": 0, "z": 0, "cet": 1, "cest": 2, "bst": 1, "est": -5, "edt": -4}


def _clauses(text: str) -> list[str]:
    """Split at sentence ends, keeping abbreviations such as ``St.`` inside a clause."""
    parts: list[str] = []
    start = 0
    for match in re.finditer(r"[A-Za-z]{3,}[.!?]\s+", text):
        parts.append(text[start : match.end()])
        start = match.end()
    parts.append(text[start:])
    return parts


def _proper_names(text: str) -> list[str]:
    found: list[str] = []
    for clause in _clauses(text):
        _named_run(clause, found)
    return found


def _named_run(text: str, found: list[str]) -> None:
    for match in _PROPER_RUN.finditer(text):
        name = match.group(0).strip(" ,;:.").rstrip("'’").strip()
        # A club named in the possessive ("Leverkusen's last home game") still
        # names the club, not the club plus a stray genitive.
        name = re.sub(r"['’]s$", "", name).strip()
        tokens = _normal(name).split()
        if not tokens or all(token in _STOP | _NUMBER_WORDS for token in tokens):
            continue
        if _ROUND_LABEL.fullmatch(" ".join(tokens)):
            # "Matchday 5" is a round, not a club that merely has a capital letter.
            continue
        if any(token in _LEAGUE_WORDS or token in _CALENDAR or token in _ZONES for token in tokens):
            continue
        if len(tokens) == 1 and len(tokens[0]) < 3:
            continue
        found.append(name)


def _is_league_name(name: str) -> bool:
    """Whether a framed phrase names the league rather than the club under it.

    "What does <league>'s record carry for <club>" frames a phrase after "for"
    twice; the league phrase comes first and is not a team.
    """
    if _MLB.search(name) or _NHL.search(name) or _BUNDESLIGA.search(name) or _DIVISION.search(name):
        return True
    return any(token in _LEAGUE_WORDS for token in _normal(name).split())


def _division(text: str) -> str | None:
    """The named division as the directory spells it, normalised for comparison."""
    match = _DIVISION.search(text)
    if match is None:
        return None
    league = "american" if (match[1] or match[2]).casefold() in {"american", "al"} else "national"
    return f"{league} league {match[3].casefold()}"


def _asks_about_players(text: str) -> bool:
    return any(not _CLUB_PLAYS.search(match[0]) for match in _PLAYERS.finditer(text))


def _framed_name(
    pattern: re.Pattern[str],
    text: str,
    group: str = "name",
    *,
    reject: Callable[[str], bool] | None = None,
) -> str | None:
    """The first framed phrase that could name the subject.

    A rejected candidate (a league, say) is not the answer, but it is also not a
    reason to stop: the club is named later in the same clause.
    """
    for clause in _clauses(text):
        for match in pattern.finditer(clause):
            name = match.group(group).strip(" ,;:.")
            tokens = _normal(name).split()
            if not tokens or all(token in _STOP for token in tokens):
                continue
            if any(token in _CALENDAR for token in tokens):
                continue
            if reject is not None and reject(name):
                continue
            return name
    return None


# A full-text search ANDs its terms, so a whole sentence of qualifiers can match
# nothing at all, and the encyclopedia reports no match as a failure. The page
# gate in :func:`_described_entity`, not the query, drops other media; the
# queries only have to carry the words a right page is likeliest to share, from
# the narrowest search to a looser ranked one.
_SEARCH_TERMS = 8
_NAMED_TERMS = 5
# The catalog a question asks about is where the answer is read, never part of
# what the subject is called.
_CATALOGS = frozenset("tvmaze musicbrainz wikipedia wikidata itunes imdb discogs deezer".split())
_DESCRIBE_FRAME = _QUERY_FRAME - _LEAGUE_WORDS


def _search_words(text: str) -> list[tuple[str, bool]]:
    """Content words in the order asked, each flagged when it is a proper name.

    Words keep their own accents (folded away, a title becomes a word no page
    contains) and are lower-cased, which a search ignores. A capitalised word
    inside a sentence is a name, and names narrow a search far better than
    ordinary vocabulary.
    """
    words: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for match in re.finditer(r"[^\W_]+", text):
        word = match.group(0)
        key = word.casefold()
        if len(key) < 3 or key in seen or word.isdigit() or re.fullmatch(r"\d+s", key):
            continue
        if key in _CATALOGS or key in _DESCRIBE_FRAME or _normal(word) in _DESCRIBE_FRAME:
            continue
        before = text[: match.start()].rstrip()
        named = word[0].isupper() and bool(before) and before[-1] not in ".!?"
        if not named and key.endswith(("ed", "ing", "ment")):
            continue
        seen.add(key)
        words.append((key, named))
    return words


def _search_queries(text: str) -> list[str]:
    """Encyclopedia queries for a described work, narrowest first."""
    words = _search_words(text)
    names = [word for word, named in words if named]
    others = [word for word, named in words if not named]

    def longest(items: list[str], count: int) -> set[str]:
        ranked = sorted(items, key=lambda word: (-len(word), items.index(word)))
        return set(ranked[: max(count, 0)])

    kept_names = longest(names, _NAMED_TERMS)
    queries: list[str] = []
    for extra in (_SEARCH_TERMS - len(kept_names), 2):
        chosen = kept_names | longest(others, extra)
        queries.append(" ".join(word for word, _ in words if word in chosen))
    # A ranked search ranks by how many words a page shares, so it still finds a
    # page whose wording differs from the question in one or two of them.
    priority = [
        *sorted(kept_names, key=lambda w: -len(w)),
        *sorted(longest(others, 8), key=lambda w: -len(w)),
    ]
    loose = list(dict.fromkeys(priority))[:_SEARCH_TERMS]
    # With few words the narrow query already uses them all, so a ranked one adds nothing.
    if len(words) > _SEARCH_TERMS // 2:
        queries.append(" OR ".join(loose))
    unique = [q[:290] for q in dict.fromkeys(queries) if len(q.split()) >= 2]
    return unique


def _query_terms(text: str) -> list[str]:
    """Content words worth sending to an encyclopedia search.

    Grammar words, the medium's own vocabulary and the answer-frame nouns are
    dropped: they recur in every article and distinguish none. Derived forms and
    bare numbers go too; they say when or how, not which subject.
    """
    terms: list[str] = []
    for word in _normal(text).split():
        if len(word) < 3 or word.isdigit() or word in _QUERY_FRAME:
            continue
        if re.fullmatch(r"\d{3,4}s", word):
            continue
        if word.endswith(("ed", "ing", "ment")):
            continue
        if word not in terms:
            terms.append(word)
    return terms


def _season(text: str, *, low: int = 1876) -> int | None:
    match = _YEAR.search(text)
    if not match:
        return None
    year = int(match.group(1))
    return year if low <= year <= 2100 else None


def _iso_date(text: str) -> str | None:
    if iso := _ISO_DATE.search(text):
        return _stamp(f"{iso.group(1)}-{iso.group(2)}-{iso.group(3)}")
    for pattern, day_first in ((_DAY_MONTH, True), (_MONTH_DAY, False)):
        match = pattern.search(text)
        if not match:
            continue
        raw_month = match.group(2) if day_first else match.group(1)
        month = _MONTHS.get(_normal(raw_month))
        if month is None:
            continue
        day = int(match.group(1) if day_first else match.group(2))
        return _stamp(f"{match.group(3)}-{month:02d}-{day:02d}")
    return None


def _stamp(value: str) -> str | None:
    """An ISO date that names a real calendar day, otherwise nothing."""
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        return None


def _weekday(text: str) -> int | None:
    for name, index in _WEEKDAYS.items():
        if re.search(rf"\b{name}\b", text, re.I):
            return index
    return None


def _kickoff(text: str) -> str | None:
    """A stated kickoff reduced to UTC minutes after midnight."""
    match = _CLOCK.search(text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    offset = _OFFSETS[match.group(3).lower()]
    minutes = (hour * 60 + minute - offset * 60) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _start_query(club: str, started: tuple[str, int]) -> str:
    return f"{club[:80]} {_START_FAMILIES[started[0]][0]} {started[1]}"


def _started(text: str) -> tuple[str, int] | None:
    """The start verb's family and the year a question says a club started."""
    match = _STARTED.search(text)
    if match is None:
        return None
    verb = match.group("verb").casefold()
    family = next(name for name, verbs in _START_FAMILIES.items() if verb in verbs)
    return family, int(match.group("year"))


# --------------------------------------------------------------------------- routes


class EntertainmentRoute(Route):
    """A lookup whose rows must be matched against a named publisher entity.

    ``target`` is the club/work/artist the question or the caller's proposal
    identifies. ``venue`` and ``city`` are identifier clues taken from the
    question itself. ``season``/``matchday``/``side`` place a fixture; ``date``,
    ``weekday`` and ``kickoff`` narrow it, and ``origin`` records the city a club
    moved from. None of these is evidence: each is checked against publisher
    records by :func:`collect`.
    """

    medium: Literal["television", "music", "mlb", "nhl", "bundesliga", "team"]
    release: tuple[str, str] | None = None
    # Further encyclopedia queries to try, narrowest first, when a search finds no page.
    queries: tuple[str, ...] = ()
    target: str | None = None
    # A second club named in the same question; it checks the fixture, never selects it.
    opponent: str | None = None
    venue: str | None = None
    city: str | None = None
    # A named division narrows clubs that share a city or name; it never names a club.
    division: str | None = None
    origin: str | None = None
    season: int | None = None
    matchday: int | None = None
    side: Literal["home", "away"] | None = None
    date: str | None = None
    weekday: int | None = None
    kickoff: str | None = None
    decade: int | None = None
    # When the question says a club started ("began play in 2000"): verb family and year.
    started: tuple[str, int] | None = None


# A title is a run of capitalised words; a lower-case connector joins them only
# when another capitalised word follows ("Parks and Recreation").
_TITLE_RUN = re.compile(
    r"\b[A-Z][\w'’&.-]*(?:\s+(?:[A-Z0-9][\w'’&.-]*|(?:of|the|and|&|in|on|to|a)(?=\s+[A-Z0-9])))*"
)


_PLACED = re.compile(r"\b(?:in|at|near|from|across|throughout)\s+(?:the\s+)?$", re.I)


def _catalog_title(text: str) -> str | None:
    """The one title a question names for a catalog, or None when it names none or several.

    A capitalised run may start with the question's own grammar ("What", "Tell")
    and may carry the catalog's name or an identifier label ("TVmaze ID"); those
    words are not part of a title. Inside a sentence only the labels are trimmed,
    since a title can itself be a question word ("Doctor Who").
    """
    labels = _CATALOGS | {"tv", "television", "id", "ids", "url", "uuid"}
    links = frozenset({"of", "and", "&", "in", "on", "to"})
    titles: dict[str, tuple[str, bool]] = {}
    for clause in _clauses(text):
        for match in _TITLE_RUN.finditer(clause):
            words = re.sub(r"['’]s\b", "", match.group(0)).split()
            lead = match.start() == 0
            while words and _normal(words[-1]) in labels | links | {"", "a", "the", "an"}:
                words.pop()
            drop = (_QUERY_FRAME | labels if lead else labels) | links
            first = next((i for i, w in enumerate(words) if _normal(w) not in drop), len(words))
            # An article directly before the title belongs to it ("The Wire").
            if 0 < first < len(words) and _normal(words[first - 1]) in {"the", "a", "an"}:
                first -= 1
            title = _clean(" ".join(words[first:]))
            if title is None:
                continue
            # A lone capitalised word opening the sentence is grammar ("Tell me ..."), and a
            # run right after a locative preposition ("set in New York") is a place; either
            # is only a title when nothing else in the question could be.
            placed = _PLACED.search(clause[: match.start()]) is not None
            grammar = lead and first == 0 and len(words) == 1
            titles.setdefault(_normal(title), (title, grammar or placed))
    named = [title for title, lone in titles.values() if not lone] or [
        title for title, _ in titles.values()
    ]
    return named[0] if len(named) == 1 else None


def _television(text: str, suggestion: str | None) -> EntertainmentRoute | None:
    work = _TV_WORK.search(text)
    catalog = _TV_CATALOG.search(text)
    entry = _TV_ENTRY.search(text)
    reference = _TV_REFERENCE.search(text)
    if not (work or catalog or entry or reference):
        return None
    if _TV_ELSEWHERE.search(text):
        return None
    text = _split_exclusion(text)[0]
    quoted = re.search(rf"(?<!\w)[{_QUOTES}]([^\n]{{2,120}}?)[{_QUOTES}](?!\w)", text)
    describes = _TV_DESCRIBES.search(text)
    # "tell me about <title>" asks for a record; any other plot wording describes a
    # work whose title is not given, and a capitalised word in it (a place) is not one.
    plot = any(m[0].casefold() not in {"about", "tell"} for m in _DESCRIBES.finditer(text))
    if reference and not (describes or plot):
        # The catalog is named and so is the title: look the title up there.
        named = _clean(quoted[1]) if quoted else _catalog_title(text)
        if named is None:
            # A described show in a named catalog has no title to look up yet.
            if _DESCRIBES.search(text):
                return EntertainmentRoute(
                    medium="television", clarify="Which TV show title should I look up?"
                )
            return None
        return EntertainmentRoute(
            medium="television",
            target=named,
            calls=[call("tvmaze", "shows.search", query=named, limit=10)],
            scope="TV show title and catalog entry records",
            subject=named,
            unique=True,
        )
    if quoted:
        # The older rules already read an explicitly quoted title.
        return None
    if not (work or describes):
        return None
    if not (entry or catalog or reference or suggestion):
        # A bare description without a catalog reference stays with the older rules.
        return None
    title = _clean(_split_exclusion(suggestion)[0]) if suggestion else None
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


_NAME_OF = re.compile(r"(?P<lead>[A-Z][\w'’&.-]*)\s+of\s+(?:the\s+)?$")


def _joined_name(text: str, name: str) -> str:
    """Restore a name's own leading words when the frame word sits inside it.

    "of" frames a subject ("the entry of <act>"), but it also joins the words of
    a name ("Boards of Canada"). A capitalised word before "of" that is not part
    of the question's own frame belongs to the name, so reading only what follows
    "of" would look up a different subject.
    """
    start = text.rfind(name)
    if start <= 0:
        return name
    joined = _NAME_OF.search(text[:start])
    if joined is None:
        return name
    lead = _normal(joined.group("lead"))
    if not lead or lead in _QUERY_FRAME or lead in _CATALOGS:
        return name
    return text[joined.start("lead") : start + len(name)]


def _music(text: str, suggestion: str | None) -> EntertainmentRoute | None:
    identifier = _MUSIC_IDENTIFIER.search(text) and _MUSIC_NOUN.search(text)
    if not (_MUSIC_REFERENCE.search(text) or identifier or _MUSIC_DESCRIPTION.search(text)):
        return None
    if _MUSIC_ELSEWHERE.search(text):
        return None
    text = _split_exclusion(text)[0]
    artist = _framed_name(_ARTIST_FRAME, text) or _framed_name(_ARTIST_AFTER_KIND, text)
    if artist is not None:
        artist = _joined_name(text, artist)
    if artist is None:
        # "X, the Icelandic post-rock band ...": the act opens the sentence and
        # its description follows, so the appositive has to name a kind of act.
        appositive = _LEAD_ARTIST.search(_clauses(text)[0])
        if appositive and _ACT_NOUN.search(appositive.group("appositive")):
            artist = _clean(appositive.group("name"))
    if artist is None:
        artist = _clean(_split_exclusion(suggestion)[0]) if suggestion else None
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


def _matchday(text: str, league: str) -> int | None:
    match = _MATCHDAY.search(text)
    if match:
        value = int(match.group(1) or match.group(2))
        return value if 1 <= value <= _ROUNDS[league] else None
    if spelled := _MATCHDAY_WORD.search(text):
        return _ROUND_WORDS[(spelled.group(1) or spelled.group(2)).casefold()]
    return _ROUNDS[league] if _FINAL_ROUND.search(text) else None


def _german_leagues(text: str) -> list[str]:
    """Only search unnamed divisions for an identifiable football fixture."""
    if _LIGA2.search(text):
        return ["bl2"]
    if _BUNDESLIGA.search(text):
        return ["bl1"]
    if _LIGA3.search(text):
        return ["bl3"]
    if _OTHER_COMPETITION.search(text) or not re.search(
        r"\b(?:football|soccer|spieltag|match\s?day)\b", text, re.I
    ):
        return []
    return ["bl1", "bl2", "bl3"]


def _bundesliga(text: str) -> EntertainmentRoute | None:
    if _AMERICAN_FOOTBALL.search(text):
        return None
    leagues = _german_leagues(text)
    if not leagues:
        return None
    clubs = _proper_names(text)
    if len(leagues) > 1:
        # Without a league, only a stated final round of a named club's season
        # has a round to ask each league for. A bare matchday number would be
        # three different rounds, so that stays a clarification elsewhere.
        if not clubs or not _FINAL_ROUND.search(text):
            return None
        matchdays = {league: _ROUNDS[league] for league in leagues}
    else:
        matchday = _matchday(text, leagues[0])
        if matchday is None:
            return None
        matchdays = {leagues[0]: matchday}
    date = _iso_date(text)
    span = _YEAR.search(text)
    if span and re.search(r"\b(?:1[89]|20)\d{2}\s*[-/]", text):
        season = _season(text, low=2002)
    elif date is not None:
        # A European league season straddles the new year: July starts the next one.
        season = int(date[:4]) - (1 if int(date[5:7]) < 7 else 0)
    else:
        season = _season(text, low=2002)
    if season is None:
        return None
    weekday = _weekday(text)
    kickoff = _kickoff(text)
    if not (clubs or date or weekday or kickoff):
        return None
    if _SIDE_AWAY.search(text):
        side: Literal["home", "away"] | None = "away"
    elif _SIDE_HOME.search(text):
        side = "home"
    else:
        side = None
    target = clubs[0] if clubs else None
    opponent = next((club for club in clubs[1:] if club != target), None)
    rounds = sorted(set(matchdays.values()))
    calls = [
        call("openliga", "matches.matchday", league=league, season=season, matchday=day)
        for league, day in matchdays.items()
    ]
    if len(matchdays) > 1:
        scope = f"Fixtures for the final matchday of the {season} German league season"
    else:
        scope = f"Fixtures for matchday {rounds[0]} of the {season} {leagues[0]} season"
    return EntertainmentRoute(
        medium="bundesliga",
        target=target,
        opponent=opponent,
        season=season,
        matchday=rounds[0] if len(rounds) == 1 else None,
        side=side,
        date=date,
        weekday=weekday,
        kickoff=kickoff,
        calls=calls,
        # A name that is no club's (a derby) is read from the encyclopedia afterwards;
        # naming that source here discloses it with the plan.
        alternatives=(
            [call("wikipedia", "pages.search", query=target[:120], limit=8)] if target else []
        ),
        scope=scope,
        subject=target,
    )


def _team(text: str) -> EntertainmentRoute | None:
    if _asks_about_players(text):
        return None
    leagues = [medium for pattern, medium in ((_MLB, "mlb"), (_NHL, "nhl")) if pattern.search(text)]
    target = _framed_name(_TEAM_FRAME, text, reject=_is_league_name)
    venue = _framed_name(_HOME_PARK, text, "venue") or _framed_name(_PLAYS_AT, text, "venue")
    city = _framed_name(_CITY, text, "city")
    if venue is not None and city is not None and (_fits(city, venue) or _fits(venue, city)):
        # The same words served as both clues; the ground is the finer one.
        city = None
    moved = next(
        (found for clause in _clauses(text) if (found := _RELOCATION.search(clause))), None
    )
    if moved is not None:
        origin = _clean(moved.group("origin"))
        destination = _clean(moved.group("destination"))
        if (
            origin
            and destination
            and not (leagues and "nhl" not in leagues)
            and (leagues or _SPORT_HINT.search(text))
        ):
            return EntertainmentRoute(
                medium="nhl",
                origin=origin,
                city=destination,
                season=_season(text),
                calls=[
                    call("nhl", "teams.search", query=destination[:80]),
                    call("nhl", "teams.search", query=origin[:80]),
                ],
                scope="NHL team directory",
                subject=destination,
            )
    wants_attribute = _TEAM_ATTR.search(text) is not None
    if target is None and venue is None and city is None and leagues and wants_attribute:
        apart = _LEAGUE_PHRASE.sub(",", text)
        names = [name for name in _proper_names(apart) if not _is_league_name(name)]
        target = names[-1] if names else None
    if target is None and venue is None and city is None and _TEAM_FEED.search(text):
        target = _framed_name(_LEAD_TEAM, text, reject=_is_league_name)
    if target is None and venue is None and city is None:
        # A directory or league-wide request stays with the older rules.
        return None
    if not leagues:
        # The question asks for a feed field but never names a league: the club
        # name itself decides which directory carries it.
        if not (_TEAM_FEED.search(text) and target is not None):
            return None
        leagues = ["mlb", "nhl"]
    started = _started(text)
    season = _season(_STARTED.sub(" ", text)) if "mlb" in leagues else None
    calls = []
    for league in leagues:
        options: dict[str, JsonValue] = {}
        # A park name never appears in a team name, so it is a selector, not a query.
        query = target or city
        if query:
            options["query"] = query[:80]
        if league == "mlb" and season is not None:
            options["season"] = season
        calls.append(call("mlb-stats" if league == "mlb" else "nhl", "teams.search", **options))
    scope = "MLB and NHL team directories"
    if leagues == ["mlb"]:
        scope = "MLB team directory"
    elif leagues == ["nhl"]:
        scope = "NHL team directory"
    return EntertainmentRoute(
        medium=leagues[0] if len(leagues) == 1 else "team",
        target=target,
        venue=venue,
        city=city,
        division=_division(text),
        season=season,
        started=started,
        calls=calls,
        # Clubs sharing a name are told apart by the encyclopedia's account of their start.
        alternatives=(
            [call("wikipedia", "pages.search", query=_start_query(target, started), limit=5)]
            if started and target
            else []
        ),
        scope=scope,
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
        or _team(text)
    )


def _tv_described(text: str) -> bool:
    # Naming a TV catalog says the subject is a show as plainly as the word "show".
    if not ((_TV_NOUN.search(text) or _TV_REFERENCE.search(text)) and _DESCRIBES.search(text)):
        return False
    if _TV_ELSEWHERE.search(text):
        return False
    if _FILM_WORK.search(text) and not re.search(
        r"\b(?:television|tv|tvmaze|series|episode|season|sitcom|aired|network)\b", text, re.I
    ):
        return False
    return re.search(rf"(?<!\w)[{_QUOTES}].+?[{_QUOTES}](?!\w)", text) is None


def _music_described(text: str) -> bool:
    if not _MUSIC_DESCRIPTION.search(text) or _MUSIC_ELSEWHERE.search(text):
        return False
    return re.search(rf"(?<!\w)[{_QUOTES}].+?[{_QUOTES}](?!\w)", text) is None


# The work may come first: "<Title> came out in 1977 from a ... band".
_RELEASE_FIRST = re.compile(
    r"(?:^|[.!?]\s+)[\"'“]?([A-Z][\w-]*(?:\s+[A-Z][\w-]*){0,5})[\"'”]?\s+"
    r"(?i:came\s+out|was\s+(?:released|issued|recorded|put\s+out|brought\s+out)|dropped)\s+"
    r"(?i:in|during)\s+((?:19|20)\d{2})\b"
)


# The year may come before the kind of release: "the 1998 album <Title>".
_RELEASE_YEAR_FIRST = re.compile(
    r"\b((?:19|20)\d{2})\s+(?i:album|single|song|EP|LP|record|release|mixtape)\s+"
    r"[\"'“]?([A-Z][\w-]*(?:\s+[A-Z][\w-]*){0,5})[\"'”]?"
    # Without a year after it, only a clause end shows where the title stops.
    r"(?=\s*(?:[,.;:!?)]|$)|\s+(?i:and|which|that|who)\b)"
)


def _described_route(text: str) -> EntertainmentRoute | None:
    """A description with no title: the encyclopedia supplies the candidate name."""
    terms = _query_terms(text)
    if len(terms) < 2:
        return None
    queries = _search_queries(text)
    if not queries:
        return None
    first, later = queries[0], tuple(queries[1:])
    if _tv_described(text):
        return EntertainmentRoute(
            medium="television",
            queries=later,
            calls=[call("wikipedia", "pages.search", query=first, limit=8)],
            scope="Series described in the encyclopedia, checked against TV catalog summaries",
        )
    if _music_described(text):
        # A release title and year identify a recording more precisely than genre words.
        release = re.search(
            r"(?i:\b(?:released|recorded|wrote|performed|put out|brought out|issued|"
            r"dropped|cut)\s+(?:the\s+)?(?:album\s+)?)"
            r"[\"'“]?([A-Z][\w-]*(?:\s+[A-Z][\w-]*){0,5})[\"'”]?\s+"
            r"(?i:in|during)\s+((?:19|20)\d{2})\b",
            text,
        ) or _RELEASE_FIRST.search(text)
        titled = (release[1], release[2]) if release else None
        if titled is None and (early := _RELEASE_YEAR_FIRST.search(text)):
            titled = (early[2], early[1])
        if titled and (act := _ACT_NOUN.search(text)):
            first = f"{act[0]} {titled[0]} {titled[1]}"
        return EntertainmentRoute(
            medium="music",
            release=titled,
            queries=later,
            calls=[call("wikipedia", "pages.search", query=first, limit=8)],
            scope="Artist described in the encyclopedia, checked against music catalog records",
        )
    return None


def research_route(question: str) -> Route | None:
    """Use an identifiable song or a plot as the first hop when no title was supplied."""
    route = interpret(question)
    if isinstance(route, EntertainmentRoute) and not route.clarify:
        return route
    text = _split_exclusion(_SPACE.sub(" ", question).strip())[0]
    if isinstance(route, EntertainmentRoute) and route.medium == "music":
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
    if described := _described_route(text):
        return described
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

_TV_COLUMNS = ("id", "network", "premiered", "status", "genres", "language")
_MUSIC_COLUMNS = ("mbid", "artist_type", "country", "disambiguation", "tags")
_MLB_COLUMNS = ("id", "league", "division", "venue", "location", "team_name", "season")
_NHL_COLUMNS = ("id", "franchise_id", "common_name", "abbreviation")
_TEAM_COLUMNS = (*_MLB_COLUMNS, *_NHL_COLUMNS)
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

# A page that describes one series or one act, rather than a season, an album or a list.
_TV_PAGE_EXCLUDE = re.compile(
    r"\b(?:list\s+of|lists\s+of|discography)\b|\bseason\s+\d+\b"
    r"|\((?:[^)]*\b(?:season|episode|album|song|film|book|novel|character)\b[^)]*)\)",
    re.I,
)
_SERIES_MARK = re.compile(
    r"\b(?:tv|television)\b[^.!?]{0,48}\b(?:series|sitcom|serial|miniseries)\b", re.I
)
_ACT_NOUN = re.compile(
    r"\b(?:band|group|duo|trio|quartet|quintet|sextet|duet|singer|songwriter|musicians?|"
    r"artists?|dj|producers?|composers?|orchestra|choir|ensemble|collective)\b",
    re.I,
)
_WORK_NOUN = re.compile(
    r"\b(?:album|song|single|film|series|episode|season|book|novel|list|discography|"
    r"compilation|soundtrack|mixtape|tour|concert)\b",
    re.I,
)
_MIN_PAGE_SCORE = 3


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


def _summary(pick: Pick) -> str:
    return str(pick.record.facts.get("summary") or "")


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0]


def _series_page(page: Pick) -> bool:
    title = page.record.title
    if _TV_PAGE_EXCLUDE.search(title):
        return False
    # "Name (American TV series)" says the page is a series; "Daystar Television Network" does not.
    if re.search(r"\([^)]*\b(?:tv|television)\b[^)]*\)", title, re.I):
        return True
    sentence = _first_sentence(_summary(page))
    return bool(_SERIES_MARK.search(sentence)) and not re.search(
        r"\b(?:character|episode|premiere|finale|spin-off film|actor|actress)\b", sentence, re.I
    )


def _act_page(page: Pick) -> bool:
    title = page.record.title
    if _TV_PAGE_EXCLUDE.search(title) or _WORK_NOUN.search(title):
        return False
    sentence = _first_sentence(_summary(page))
    act = _ACT_NOUN.search(sentence)
    if act is None:
        return False
    work = _WORK_NOUN.search(sentence)
    # "Rumours is the eleventh studio album by ... band" is a work, not the act.
    return work is None or act.start() < work.start()


def _page_score(question: str, page: Pick) -> int:
    """How the encyclopedia's own description answers the clues in the question."""
    offered = set(_normal(page.record.title + " " + _summary(page)).split())
    score = 0
    for name in _proper_names(question):
        tokens = [token for token in _normal(name).split() if token not in _QUERY_FRAME]
        if tokens and all(token in offered for token in tokens):
            score += 2
    for year in _YEAR.findall(question):
        if year in offered:
            score += 2
    # Distinguish the group from a biography of one of its members.
    group = re.search(r"\b(?:band|duo|trio|quartet|quintet|orchestra|ensemble)\b", question, re.I)
    if group and _music_described(question):
        category = _ACT_NOUN.search(_first_sentence(_summary(page)))
        if not category or category[0].casefold() != group[0].casefold():
            return 0
    return score + sum(1 for term in _query_terms(question) if term in offered)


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
    asked, barred = _split_exclusion(text)
    wanted = {word for word in _normal(asked).split() if len(word) >= 4}
    # A description of the namesake the question rules out counts against a record.
    unwanted = {word for word in _normal(barred).split() if len(word) >= 4} - wanted
    return len(wanted & offered) - len(unwanted & offered)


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
    clues = {
        w
        for w in _normal(question).split()
        if len(w) >= 4 and w not in ignored and w not in _QUERY_FRAME
    }
    return clues.intersection(_normal(summary).split())


def _same_title(title: str, pick: Pick) -> bool:
    return _without_article(pick.record.title) == _without_article(title)


def _intro(text: str, sentences: int = 2) -> str:
    """The opening sentences, without the pronunciation and translation asides."""
    flat = re.sub(r"\s*\([^)]*\)", "", text).strip()
    return " ".join(re.split(r"(?<=[.!?])\s+(?=[A-Z])", flat)[:sentences])


_CREDIT_BY = re.compile(
    r"\b(?:album|single|song|recording|EP|LP|mixtape|soundtrack|release|record)\s+by\s+"
    r"(?P<tail>[^.;!?]+)"
)
_CREDIT_END = re.compile(
    r",|\s*\(|\s+(?:released|recorded|produced|featuring|which|that|with|on|in|from|issued|"
    r"written)\b"
)
_NAME_JOIN = frozenset({"and", "of", "the", "&", "de", "la", "van", "von", "n"})


def _credited_act(intro: str) -> str | None:
    """The act a work page credits: the last capitalised run before the clause ends.

    "... album by English electronic music band Portishead, released ..." names
    its act after a gloss of any length ("band", "rapper", "singer-songwriter"),
    so the name is read from the end of the credit rather than from a word list.
    """
    match = _CREDIT_BY.search(intro)
    if not match:
        return None
    tokens = _CREDIT_END.split(match.group("tail"), maxsplit=1)[0].split()
    run: list[str] = []
    for token in reversed(tokens):
        if token[:1].isupper() or token[:1].isdigit():
            run.append(token)
        elif token.casefold() in _NAME_JOIN and run:
            run.append(token)
        else:
            break
    while run and run[-1].casefold() in _NAME_JOIN:
        run.pop()
    name = " ".join(reversed(run)).strip(" ,;:.")
    return name if 1 <= len(name) <= 120 else None


def _credit(page: Pick, question: str, release: tuple[str, str] | None) -> str | None:
    """The act credited on a work page whose title and release year the question states.

    The page must carry the work's title as the question wrote it, say it was
    released in a year the question gives, and credit one act. A tour, a
    biography or a work of another year fails one of those.
    """
    title = page.record.title.rsplit(" (", 1)[0]
    wanted = _normal(title)
    if not wanted:
        return None
    if release is not None:
        if wanted != _normal(release[0]):
            return None
        years = [release[1]]
    else:
        if f" {wanted} " not in f" {_normal(question)} ":
            return None
        years = sorted(set(re.findall(r"\b((?:1[89]|20)\d{2})\b(?!s)", question)))
    intro = _intro(_summary(page))
    for year in years:
        dated = re.search(
            rf"\b(?:released|recorded)\b[^.!?]{{0,48}}\b{year}\b"
            rf"|\b{year}\b[^.!?]{{0,24}}\b(?:album|single|song|EP|recording)\b",
            intro,
            re.I,
        )
        if dated:
            return _credited_act(intro)
    return None


async def _search_pages(run: Run, route: EntertainmentRoute, index: int) -> list[Pick]:
    """One encyclopedia query of the route: its first, or a looser later one."""
    if index == 0:
        return await run.read(route.calls[0], 8)
    item = call("wikipedia", "pages.search", query=route.queries[index - 1], limit=8)
    return await run.read(item, 8)


def _artist_candidates(
    question: str, pages: list[Pick], route: EntertainmentRoute
) -> tuple[list[Pick], list[str]]:
    """Pages describing the act asked about, and the acts credited by dated works."""
    scored = [(_page_score(question, page), page) for page in pages if _act_page(page)]
    selected = _best([(score, page) for score, page in scored if score >= _MIN_PAGE_SCORE])
    if route.release:
        # A named, dated release is answered by the credit on its page alone.
        selected = []
    credits: list[str] = []
    for page in pages:
        name = _credit(page, question, route.release)
        if name is not None and _without_article(name) not in {
            _without_article(known) for known in credits
        }:
            credits.append(name)
    return selected, credits


_CANDIDATES_PER_SEARCH = 4
_SERIES_NAMED = re.compile(
    r"\b(?i:(?:tv|television)\s+(?:series|sitcom|miniseries|serial))\s+(?P<tail>[A-Z0-9][^;!?]*)"
)
_ABBREVIATION = 4


def _parent_series(page: Pick) -> str | None:
    """The series an encyclopedia page about one of its parts says it belongs to.

    An episode or character page names its series in its first sentence ("... of the
    American television series <Name>."). The name is a nomination only: the TV
    catalog still has to carry that exact title with the question's wording.
    """
    match = _SERIES_NAMED.search(_first_sentence(_summary(page)))
    if match is None:
        return None
    run: list[str] = []
    for token in match.group("tail").split():
        word = token.rstrip(",.:;)")
        if word[:1].isupper() or word[:1].isdigit():
            run.append(word)
        elif word.casefold() in _NAME_JOIN and run:
            run.append(word)
        else:
            break
        # A stop ends the name, except the full stop of an abbreviation ("Mrs.").
        if token.endswith((",", ":", ";", ")")) or (
            token.endswith(".") and len(word) > _ABBREVIATION
        ):
            break
    while run and run[-1].casefold() in _NAME_JOIN:
        run.pop()
    name = _clean(" ".join(run))
    return name if name and _normal(name) != _normal(_title_of(page)) else None


@dataclass
class _Nominee:
    title: str
    pages: int = 0
    score: int = 0
    series_page: Pick | None = None


def _nominees(question: str, pages: list[Pick]) -> list[_Nominee]:
    """Series titles the search results agree on, best supported first.

    A series page nominates its own title; an episode or character page nominates
    the series it belongs to. A title more result pages name ranks higher, then
    the one whose page answers more of the question's wording.
    """
    found: dict[str, _Nominee] = {}
    for page in pages:
        series = _series_page(page)
        title = _title_of(page) if series else _parent_series(page)
        if title is None:
            continue
        nominee = found.setdefault(_normal(title), _Nominee(title))
        nominee.pages += 1
        nominee.score = max(nominee.score, _page_score(question, page))
        if series and nominee.series_page is None:
            nominee.series_page = page
    return sorted(found.values(), key=lambda n: (-n.pages, -n.score))


async def _described_series(run: Run, route: EntertainmentRoute) -> list[Row]:
    """Find a series by plot wording: the encyclopedia nominates, the TV catalog decides.

    An encyclopedia introduction rarely repeats a plot detail, but its full-text
    search finds the article that does. So a result only nominates a title; the
    series is accepted when the TV catalog's own summary for that exact title
    shares the question's wording, and the nominee sharing most of it wins.
    """
    question = _split_exclusion(run.request.question)[0]
    checked: dict[str, tuple[int, Pick | None, list[Pick]]] = {}
    tied = False
    for index in range(1 + len(route.queries)):
        pages = await _search_pages(run, route, index)
        scored = sorted(
            ((_page_score(question, page), page) for page in pages if _series_page(page)),
            key=lambda entry: -entry[0],
        )
        fresh = [(s, p) for s, p in scored if _normal(_title_of(p)) not in checked]
        if len(fresh) > 1 and fresh[0][0] > 0 and fresh[0][0] == fresh[1][0] and not checked:
            # Two introductions answer the question equally well, so the
            # encyclopedia cannot name one; the catalog is not asked to guess.
            tied = True
            break
        nominees = [
            nominee
            for nominee in _nominees(question, pages)
            if _normal(nominee.title) not in checked
        ][:_CANDIDATES_PER_SEARCH]
        shown = await run.read_many(
            [call("tvmaze", "shows.search", query=n.title, limit=10) for n in nominees],
            10,
            columns=_TV_COLUMNS,
        )
        for nominee, shows in zip(nominees, shown, strict=False):
            clues = {
                pick.record.id: len(_clues(question, _summary(pick)))
                for pick in shows
                if _same_title(nominee.title, pick)
            }
            matched = [pick for pick in shows if clues.get(pick.record.id, 0) >= 2]
            checked[_normal(nominee.title)] = (
                max(clues.values(), default=0),
                nominee.series_page,
                matched,
            )
        if any(matched for _, _, matched in checked.values()):
            break
    best = max((score for score, _, matched in checked.values() if matched), default=0)
    winners = [
        (page, matched) for score, page, matched in checked.values() if matched and score == best
    ]
    if not winners:
        _missing(
            run,
            "a unique series description"
            if tied
            else "the same title and plot clues in both catalogs",
        )
        return []
    rows: list[Row] = []
    for page, matched in winners:
        for row in _rows(run, matched, "the same title and plot clues in both catalogs"):
            if page is not None:
                row.fields.update({"reference_" + k: cell for k, cell in page.row().fields.items()})
            rows.append(row)
    if len(rows) > 1:
        run.note(
            "Several series share the question's wording equally; a detail is needed to choose.",
            incomplete=True,
        )
        for row in rows:
            for fact in row.fields.values():
                fact.confidence = "candidate"
    else:
        run.note(
            "The entry matches the title and plot clues in two catalog summaries; the "
            "encyclopedia search only nominated the title."
        )
    return rows


def _title_of(page: Pick) -> str:
    return page.record.title.rsplit(" (", 1)[0]


async def _described_entity(run: Run, route: EntertainmentRoute) -> list[Row]:
    """Identify an act from the encyclopedia, then read its music catalog record."""
    if route.medium == "television":
        return await _described_series(run, route)
    asked_in_full = run.request.question
    question = _split_exclusion(asked_in_full)[0]
    page: Pick | None = None
    credited: str | None = None
    sole = False
    for index in range(1 + len(route.queries)):
        pages = await _search_pages(run, route, index)
        selected, credits = _artist_candidates(question, pages, route)
        if len(credits) == 1:
            credited = credits[0]
            page = next(p for p in pages if _credit(p, question, route.release) == credited)
            break
        if len(credits) > 1 or len(selected) > 1:
            break
        if selected:
            page = selected[0]
            break
    if page is None:
        _missing(
            run,
            "a unique credit for that release and year"
            if route.release
            else "a unique artist description",
        )
        return []
    title = credited or _title_of(page)
    if not 1 <= len(title) <= 120:
        return []
    artists = await run.read(
        call("musicbrainz", "artists.search", query=title, limit=10),
        10,
        columns=_MUSIC_COLUMNS,
    )
    named = [pick for pick in artists if _same_title(title, pick)]
    if credited:
        # The dated credit is the identity evidence; the catalog only has to carry
        # that exact name, and context chooses between namesakes.
        relevant = named
    else:
        relevant = [pick for pick in named if _context_score(asked_in_full, pick) >= 2]
        if not relevant and len(named) == 1:
            # The encyclopedia page already answers the question's wording. Catalog
            # metadata is thin (a type, a country, a few tags), so a sole artist of
            # that exact name is the page's subject rather than a namesake.
            relevant = named
            sole = True
    if len(relevant) > 1:
        context = {p.record.id: _context_score(asked_in_full, p) for p in relevant}
        best = max(context.values())
        narrower = [pick for pick in relevant if context[pick.record.id] == best]
        if len(narrower) == 1 or best > 0:
            relevant = narrower
    rows = _rows(run, relevant, "the same name and description in both catalogs")
    if rows and credited:
        run.note(
            "The artist is the one credited on the encyclopedia page for that titled, "
            "dated release; the music catalog was searched by that name, and its "
            "release records were not consulted."
        )
    elif rows and sole:
        run.note(
            "The artist is the one the encyclopedia page describes; the music catalog lists "
            "only one artist of that exact name, and its own metadata does not repeat the "
            "question's wording."
        )
    elif rows:
        run.note("The entry matches the artist name and description in two catalog records.")
    for row in rows:
        row.fields.update({"reference_" + k: cell for k, cell in page.row().fields.items()})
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
        run.note("The catalog matched the artist name. Other biographical clues may be unverified.")
    return rows


def _club_value(pick: Pick, *names: str) -> str:
    facts = pick.record.facts
    for name in names:
        value = facts.get(name)
        if isinstance(value, str) and value:
            return value
    return ""


def _club_scores(picks: list[Pick], route: EntertainmentRoute) -> list[tuple[int, Pick]]:
    scored: list[tuple[int, Pick]] = []
    for pick in picks:
        facts = pick.record.facts
        title = pick.record.title
        # A requested season is a constraint, never a name match: a record that
        # states a different season is not the club the question asks about.
        stated = str(facts.get("season") or "")
        if route.season is not None and stated and stated != str(route.season):
            scored.append((0, pick))
            continue
        # Only a record that states the same division can be the club asked for.
        if route.division and _normal(_club_value(pick, "division")) != route.division:
            scored.append((0, pick))
            continue
        if route.venue:
            score = _name_score(route.venue, _club_value(pick, "venue"))
        elif route.city:
            named = " ".join(
                filter(None, (title, _club_value(pick, "location"), _club_value(pick, "name")))
            )
            score = 3 if _fits(route.city, named) else 0
        elif route.target:
            named = " ".join(filter(None, (title, str(facts.get("name") or ""))))
            score = _name_score(route.target, named)
            if score == 0 and _fits(route.target, f"{named} {_club_value(pick, 'location')}"):
                # A city or a nickname alone ("Seattle's club"): weaker than a full
                # name, and several clubs sharing it stay candidates.
                score = 1
        else:
            score = 0
        scored.append((score, pick))
    return scored


def _club_description(route: EntertainmentRoute) -> str:
    if route.division and route.city:
        return f"city {route.city!r} in the {route.division} division"
    if route.venue:
        return f"home park {route.venue!r}"
    if route.city:
        return f"city {route.city!r}"
    if route.target:
        return f"club {route.target!r}"
    return "the requested club"


def _note_partial_name(
    run: Run,
    route: EntertainmentRoute,
    rows: list[Row],
    scored: list[tuple[int, Pick]],
    *,
    start_checked: bool = False,
) -> None:
    """Say when a club was reached through only part of its name."""
    if rows and route.target and not route.venue and not route.city:
        if max((score for score, _ in scored), default=0) == 1:
            unchecked = (
                ""
                if start_checked or route.started is None
                else "; other wording in the question (such as when a club began play) "
                "was not checked"
            )
            run.note(
                f"{route.target!r} matched a city or nickname, not a full club name{unchecked}."
            )


def _start_stated(pick: Pick, route: EntertainmentRoute) -> bool:
    """Whether the encyclopedia's account of a club says it started in the asked year."""
    assert route.started is not None
    family, year = route.started
    verbs = "|".join(_START_FAMILIES[family])
    text = f"{_summary(pick)} {pick.record.facts.get('extract') or ''}"
    return any(
        re.search(rf"\b(?:{verbs})\b[^.!?]{{0,80}}\b{year}\b", sentence, re.I)
        for sentence in re.split(r"(?<=[.!?])\s", text)
    )


async def _by_start(
    run: Run, route: EntertainmentRoute, picks: list[Pick]
) -> tuple[list[Pick], bool]:
    """Tell clubs of one name apart by when each says it started.

    The team feeds carry no start year, so the encyclopedia page of each tied
    club is asked. Clubs whose page does not state the year are dropped only when
    at least one that does remains; otherwise every candidate stays.
    """
    assert route.started is not None
    family, year = route.started
    verb = _START_FAMILIES[family][0]
    searches = [
        call(
            "wikipedia",
            "pages.search",
            query=_start_query(pick.record.title, route.started),
            limit=5,
        )
        for pick in picks
    ]
    groups = await run.read_many(searches, 5, columns=("extract",))
    stated: list[Pick] = []
    for pick, pages in zip(picks, groups, strict=False):
        page = next((p for p in pages if _name_score(pick.record.title, p.record.title) >= 3), None)
        if page is not None and _start_stated(page, route):
            stated.append(pick)
    if not stated:
        run.note(
            f"No encyclopedia page confirmed which club {verb} in {year}; the candidates "
            "are listed without that check."
        )
        return picks, False
    run.note(
        f"The team feed has no start year; the encyclopedia page of each club was read, and "
        f"{'the club' if len(stated) == 1 else 'these clubs'} stated a start in {year}."
    )
    return stated, True


async def _rows_for_clubs(
    run: Run, scored: list[tuple[int, Pick]], route: EntertainmentRoute
) -> list[Row]:
    chosen = _best(scored)
    checked = False
    if route.started is not None and len(chosen) > 1:
        chosen, checked = await _by_start(run, route, chosen)
    rows = _rows(run, chosen, _club_description(route))
    _note_partial_name(run, route, rows, scored, start_checked=checked)
    return rows


async def _mlb_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    picks = await run.read(route.calls[0], _DIRECTORY_SIZE, columns=_MLB_COLUMNS)
    rows = await _rows_for_clubs(run, _club_scores(picks, route), route)
    if rows and route.venue is not None:
        run.note("The home ground was matched against the venue field of the same feed.")
    return rows


async def _nhl_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    picks = await run.read(route.calls[0], _DIRECTORY_SIZE, columns=_NHL_COLUMNS)
    rows = await _rows_for_clubs(run, _club_scores(picks, route), route)
    if route.venue is not None and not rows:
        run.note(
            "The NHL team directory states no home venue, so a ground name cannot "
            "choose a club from it.",
            incomplete=True,
        )
    return rows


async def _team_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    """One question, both league directories: whichever publisher carries the club."""
    groups = await run.read_many(route.calls, _DIRECTORY_SIZE, columns=_TEAM_COLUMNS)
    scored = [entry for group in groups for entry in _club_scores(group, route)]
    rows = await _rows_for_clubs(run, scored, route)
    if rows and route.venue is not None and any(c.provider == "nhl" for c in route.calls):
        run.note("Only the MLB feed states a home venue; the NHL directory has none.")
    if rows:
        run.note("The club name, not the question wording, chose the league directory.")
        if route.season is not None:
            run.note(
                f"Both directories were searched by club name; the MLB feed was asked "
                f"for the {route.season} season, and the NHL directory has no season field."
            )
    return rows


async def _relocation_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    """A club identified by the city it moved from and the city it moved to."""
    assert route.origin is not None and route.city is not None
    if len(route.calls) < 2:
        return await _nhl_rows(run, route)
    groups = await run.read_many(route.calls, _DIRECTORY_SIZE, columns=_NHL_COLUMNS)
    destination = groups[0] if groups else []
    origin = groups[1] if len(groups) > 1 else []
    franchises = {
        str(pick.record.facts.get("franchise_id"))
        for pick in origin
        if _fits(route.origin, pick.record.title)
    }
    franchises.discard("None")
    scored: list[tuple[int, Pick]] = []
    for pick in destination:
        franchise = str(pick.record.facts.get("franchise_id"))
        score = 3 if _fits(route.city, pick.record.title) and franchise in franchises else 0
        scored.append((score, pick))
    rows = _rows(
        run,
        _best(scored),
        f"a club named for {route.city!r} in the same franchise as {route.origin!r}",
    )
    if rows:
        run.note(
            "The team feed carries no season column; the club is identified by its name "
            "and franchise rather than by the season in the question."
        )
    return rows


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


def _shares_word(first: str, second: str) -> bool:
    offered = {word for word in _normal(second).split() if len(word) >= 4}
    return any(len(word) >= 4 and word in offered for word in _normal(first).split())


def _opposes(route: EntertainmentRoute, pick: Pick) -> bool:
    """Whether the other club of a fixture is the opponent the question names."""
    assert route.target is not None and route.opponent is not None
    home, away = _sides(pick)
    if _club_overlap(route.target, home):
        return _shares_word(route.opponent, away)
    if _club_overlap(route.target, away):
        return _shares_word(route.opponent, home)
    return False


def _kickoff_stamp(pick: Pick) -> str:
    return str(pick.record.facts.get("kickoff_utc") or "")


def _kickoff_date(value: str) -> str | None:
    match = re.match(r"((?:1[89]|20)\d{2}-\d{2}-\d{2})", value)
    return match.group(1) if match else None


def _kickoff_time(value: str) -> str | None:
    match = re.search(r"T(\d{2}):(\d{2})", value)
    return f"{match.group(1)}:{match.group(2)}" if match else None


def _kickoff_weekday(value: str) -> int | None:
    day = _kickoff_date(value)
    if day is None:
        return None
    try:
        return datetime.fromisoformat(day).weekday()
    except ValueError:
        return None


async def _named_fixtures(run: Run, route: EntertainmentRoute, picks: list[Pick]) -> list[Pick]:
    """Fixtures of the round between two clubs whose encyclopedia pages use the name.

    A name that matches no club of the round (a derby's name, not a club's) is
    searched in the encyclopedia. A club's page that mentions the name ties that
    club to it, and the name selects a fixture only when both sides of it are so
    tied; one tied club alone is not a fixture.
    """
    assert route.target is not None
    name = f" {_normal(route.target)} "
    pages = await run.read(
        call("wikipedia", "pages.search", query=route.target, limit=8), 8, columns=("extract",)
    )
    users = [
        page.record.title
        for page in pages
        if name in f" {_normal(_summary(page) + ' ' + str(page.record.facts.get('extract', '')))} "
    ]

    def tied(club: str) -> bool:
        return any(_name_score(club, title) >= 2 for title in users)

    return [pick for pick in picks if all(tied(club) for club in _sides(pick))]


async def _bundesliga_rows(run: Run, route: EntertainmentRoute) -> list[Row]:
    groups = (
        await run.read_many(route.calls, 10, columns=_MATCH_COLUMNS)
        if len(route.calls) > 1
        else [await run.read(route.calls[0], 10, columns=_MATCH_COLUMNS)]
    )
    picks: list[Pick] = []
    for item, group in zip(route.calls, groups, strict=False):
        # Each league publishes its own final round, so the round belongs to the
        # call that asked for it; only a named league has one round for all rows.
        asked = str(item.options.get("matchday") or route.matchday or "")
        picks.extend(
            pick for pick in group if str(pick.record.facts.get("matchday") or asked) == asked
        )
    rounds = ", ".join(sorted({str(item.options.get("matchday") or "") for item in route.calls}))
    if route.date is not None:
        picks = [pick for pick in picks if _kickoff_date(_kickoff_stamp(pick)) == route.date]
    if route.weekday is not None:
        picks = [pick for pick in picks if _kickoff_weekday(_kickoff_stamp(pick)) == route.weekday]
    if route.kickoff is not None:
        picks = [pick for pick in picks if _kickoff_time(_kickoff_stamp(pick)) == route.kickoff]
    scored: list[tuple[int, Pick]] = []
    for pick in picks:
        home, away = _sides(pick)
        if route.target is None:
            scored.append((1, pick))
        elif route.side == "home":
            scored.append((_club_overlap(route.target, home), pick))
        elif route.side == "away":
            scored.append((_club_overlap(route.target, away), pick))
        else:
            shared = max(_club_overlap(route.target, home), _club_overlap(route.target, away))
            scored.append((shared, pick))
    description = (
        f"club {route.target!r} on matchday {rounds}"
        if route.target
        else f"a fixture on matchday {rounds}"
    )
    chosen = _best(scored)
    named = False
    if route.target and not chosen and picks:
        chosen = await _named_fixtures(run, route, picks)
        named = bool(chosen)
        if named:
            run.note(
                f"{route.target!r} matches no club of the round; the encyclopedia pages of "
                "both clubs of the fixture mention it."
            )
    if route.target and route.opponent and chosen and not named:
        # A club plays once per round, so its own name selects the fixture; a
        # second named club can only confirm it. A different opponent means the
        # question and the publisher disagree, and neither is silently preferred.
        agreeing = [pick for pick in chosen if _opposes(route, pick)]
        if not agreeing:
            home, away = _sides(chosen[0])
            run.note(
                f"The publisher lists {home} vs {away} for {route.target!r} on matchday "
                f"{rounds}, which does not involve {route.opponent!r}; no record is cited.",
                incomplete=True,
            )
            return []
        chosen = agreeing
    return _rows(run, chosen, description)


async def collect(run: Run, route: EntertainmentRoute) -> list[Row]:
    """Read publisher records and keep only the entity the question identifies."""
    if not isinstance(route, EntertainmentRoute):
        raise TypeError("collect() needs an EntertainmentRoute")
    match route.medium:
        case "television":
            if route.calls[0].provider == "wikipedia":
                return await _described_entity(run, route)
            return await _television_rows(run, route)
        case "music":
            if route.calls[0].provider == "itunes":
                return await _song_credit(run, route)
            if route.calls[0].provider == "wikipedia":
                return await _described_entity(run, route)
            return await _music_rows(run, route)
        case "mlb":
            return await _mlb_rows(run, route)
        case "nhl":
            if route.origin is not None:
                return await _relocation_rows(run, route)
            return await _nhl_rows(run, route)
        case "team":
            return await _team_rows(run, route)
        case "bundesliga":
            return await _bundesliga_rows(run, route)
    raise ValueError("Unsupported entertainment medium")
