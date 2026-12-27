"""Who bought whom, read from the headline of an announcement and its first lines.

The wire files closing dates, dividends, the notices of advisers and the sale of buildings under the
same heading as purchases of companies. A purchase is kept only when both sides can be read. The
others are named by kind, so that a caller can count what was left out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Left = Literal[
    "news_about_a_deal", "adviser_or_law_firm", "property_or_rights", "no_buyer_or_company_named"
]
Stage = Literal["agreed", "completed", "announced"]

_IGNORE = re.IGNORECASE
# The stock symbols of a company, and the marks that some writers set after a name.
_SYMBOL = re.compile(r"\s*\((?:[^()]*:[^()]*|\"[^()]*\"|[\"\u201c][^()]*[\"\u201d])\)")
_ABOUT = re.compile(
    r"\b(?:acqui\w+|merge[sdr]?|mergers?|merging|buys?|buying|to purchase|purchases|takes? over|"
    r"(?:sale|divestiture) of|(?:to|agrees? to) (?:sell|divest)|sells|divests|"
    r"combin(?:e|es|ing|ation) with|strategic combination)\b",
    _IGNORE,
)
_ADVISER = re.compile(
    r"^.{2,90}? (?:advises|advised|represents?|represented|facilitates?|facilitated|counsels) |"
    r"\b(?:investigat\w+|alert:|class action|shareholders? (?:rights|are)|fiduciary)\b",
    _IGNORE,
)
_NEWS = re.compile(
    r"\b(?:(?:anticipated|expected) .{0,30}clos\w+|closing date|dividends?|stock split|"
    r"waiting period|approv(?:es?|ed|al|als)|tender offers?|exchange offers?|own shares|"
    r"outstanding shares|(?:non-voting|common) (?:shares|stock)|separate trading|"
    r"initial public offering|ipo|progress(?:es)?|reports? (?:on )?successful|special meeting|"
    r"definitive proxy|registration statement|terminat\w+|abandons?|withdraws?|rejects?|"
    r"urges?|unsolicited|proposals?|offers? to (?:acquire|purchase|buy)|letter of intent|loi|"
    r"integration of|post-merger|appoints?|names? .{0,60}\b(?:ceo|chief|president|director)|"
    r"customer acquisition|talent acquisition|digital acquisition|user acquisition|"
    r"market (?:worth|to reach|size)|acquisition-led|purchase agreement with|c o r r e c t i o n|"
    r"right of first refusal|repurchases?)\b",
    _IGNORE,
)
# A verb straight between two names is a purchase whatever else the headline tells.
_STILL_NEWS = re.compile(
    r"\b(?:own shares|outstanding shares|(?:non-voting|common) (?:shares|stock)|tender offers?|"
    r"(?:proposal|offers?|proposes|seeks|intends|plans) to (?:acquire|purchase|buy)|"
    r"letter of intent|option to|c o r r e c t i o n|repurchases?|buy(?:s|ing)? ?backs?|"
    r"(?:will|does|did|do|is|are|may|would|has|have) not|"
    r"(?:won|does|did|is|has)n['\u2019]t|no longer|"
    r"calls? for|den(?:y|ies|ied)|calls? off|scraps?|drops? (?:its )?(?:plan|bid)|"
    r"(?:terminat\w+|abandons?|withdraws?|rejects?) )",
    _IGNORE,
)
_NOT_THE_PLACE = (
    r"(?! (?:manage\w*|serv\w*|solu\w*|soft\w*|tech\w*|insur\w*|prod\w*|mater\w*|suppl\w*|"
    r"maint\w*|(?:& |and )?casualty|autom\w*|group|brands?|compan\w+|partners?|"
    r"systems?|operat\w*|"
    r"contract\w*|controls?|safety|develop\w*|equipment|platform|business|brokerage)\b)"
)
_PLACE = re.compile(
    r"(?:\b(?:acres?|sq\.? ?ft|sf|square[- ]feet|square[- ]foot|apartments?|multifamily|"
    r"(?:shopping|retail|industrial|travel|office|medical office|town) (?:center|park)s?|"
    r"spectrum portfolio|\d+ (?:[\w-]+ ){1,5}projects|\d+ (?:[\w-]+ ){0,3}communities|"
    r"concessions?|(?:office|apartment|residential) towers?|"
    r"distribution centers?|industrial propert\w+|theater site|parking lots?|"
    r"land(?: package)?|real estate portfolio|royalt(?:y|ies)|rights|licen[cs]es?|"
    r"(?:patent|solar|wind|hydroelectric) portfolio|(?:solar|wind) (?:project|farm|park)|"
    r"net energy metering|collectibles?|claims|"
    r"(?:manufactured|mobile) (?:housing|home) community|senior living community|"
    r"(?:hampton|holiday) inn|class a)\b|\b\d[\d,]*-(?:unit|bed|room|key|acre|lot)\b|"
    r"\b(?:facility|facilities|building|buildings|campus|plaza|plants?|hotels?|resorts?|warehouses?|"
    r"propert(?:y|ies)|headquarters)\b" + _NOT_THE_PLACE + r"|-anchored\b)",
    _IGNORE,
)
_LANDLORD = re.compile(
    r"\b(?:real estate|realty|equities|properties|communities|reit|hospitality|hotels?|multifamily|"
    r"apartments|self storage)\b(?!.*\bservices\b)",
    _IGNORE,
)
_COMPANY = re.compile(
    r"\b(?:inc|llc|ltd|corp\w*|group|compan\w+|partners|management|services|holdings|systems|"
    r"advisors|business|solutions|technolog\w+|trust|realty|properties)\b",
    _IGNORE,
)
_VERBS = (
    r"(?:builds|integrates|establishes|expands|becomes|launches|appoints|strengthens|opens|adds|"
    r"accelerates|enters|creates|names|welcomes|completes|announces|deepens|enhances|grows|"
    r"extends|forms|unveils|introduces|gains|secures|raises|begins|marks|plans)"
)

_DID = (
    r"(?:(?:has|have|had|successfully|today|officially|also|will|to|jointly|formally|"
    r"signs?|signed|reach(?:es|ed)?|enters?(?: into)?|entered(?: into)?|agrees?|agreed|announces?|"
    r"announced|completes?|completed|closes?|closed|finalizes?|finalized|executes?|"
    r"an?|the|its|definitive|binding|merger|agreements?|plans?|intent|deal|and|"
    r"(?:share|stock|asset|equity) purchase|"
    r"previously|closing|completion|of) )*"
)
_BUYS = (
    r"(?:(?:is |are )?acquiring|acquires?|(?<!newly )acquired|buys?|buying|"
    r"purchases?(?! (?:and sale )?agreement)|takes over)"
)
_NOUN = (
    r"(?:(?:completes?|completed|complete|closes?(?: out)?|closed|announces?|announced|finalizes?|"
    r"finalized|makes?|made|seals?|celebrates?|confirms?|concludes?|signs?|"
    r"enters?(?: into)?) "
    r"(?:(?!acquisition|merger|and |with )[\w.%$'\u2019&/-]+ ){0,7}?acquisitions? of)"
)
# Headlines that name the purchase as the way to something else.
_GROWS = (
    r"(?:expands?|strengthens?|enhances?|grows?|broadens?|deepens?|enters?|continues?|accelerates?|"
    r"creates?|establishes|surpasses|adds?|boosts?|builds?|bolsters?|extends?|advances?|"
    r"increases?|doubles?|scales?|launches|marks?|solidifies|reinforces?|unlocks?|elevates?|"
    r"diversifies|gains?|brings?|forms?|tops?|reaches|drives?|completes|welcomes|positions|"
    r"amplifies|furthers?|fuels?|transforms?|cements?|to (?!acquire|buy|purchase|merge|sell)"
    r"(?:more than )?\w+)"
)
_PERCENT = r"(?:up to )?[\d.]+ ?(?:%|percent)"
# The noun and "in" must follow. Equity Homes and Full Sail are names.
_STAKE = (
    r"(?:all (?:of )?(?:the )?(?:(?:issued|outstanding|and) )*shares (?:in|of) |"
    rf"(?:an? |the |its )?(?:(?:additional|remaining|majority|minority|controlling|strategic|"
    rf"significant|full|equity|non-controlling|ownership|{_PERCENT}(?: of)?) )*"
    r"(?:interests?|stakes?|shareholding|ownership|shares?|control) (?:in|of) |"
    rf"(?:an? |the )?(?:additional |remaining )?{_PERCENT} (?:of |in )?|(?:a |the )?majority of )"
)
_AFTER_BUYER = (
    r"to|from|for|in|as|at|following|after|amid|on|through|via|with|within|under|expanding|"
    r"strengthening|creating|adding|enhancing|accelerating|bringing|advancing|marking|becoming|"
    r"across|out of|overseeing|totaling|based on|who|which|that|is|has"
)
_STOP = (
    r"(?:[,;](?= )|(?<!\b[A-Z]\.[A-Z])(?<! St)\.(?= )| [-\u2013\u2014|]+ |"
    r"(?<=\w)[-\u2013\u2014] |\u2014|\.\.\.| and (?=VERBS\b)| (?:WORDS) |"
    r"(?:(?<!\bInc)(?<!\bLtd)(?<!\bCorp)(?<!\bCo)(?<!\.[A-Z])\.)?$)"
).replace("VERBS", _VERBS)
_END = _STOP.replace("WORDS", f"by|{_AFTER_BUYER}")
_BUYER_END = _STOP.replace("WORDS", _AFTER_BUYER)
# "The" goes, except where little of the name would be left, as in The Limited.
_T = (
    rf"(?P<stake>{_STAKE})?"
    r"(?:the (?![\w&\u00ae]+(?:[,.;]|$| (?:group|company|to|from|for|in|at)\b)))?(?P<bought>.+?)"
)

# In this order, because the later forms also fit parts of the earlier ones.
_FORMS = tuple(
    re.compile(form, _IGNORE)
    for form in (
        rf"^(?P<bought>.+?) (?:(?:to be|has been|have been|is|are|was|is being|will be|"
        rf"announces? (?:it )?(?:has been |was )?|agrees to be|enters .{{0,40}}to be) )*"
        rf"acquired by (?P<buyer>.+?){_BUYER_END}",
        rf"^.+? announces? (?P<buyer>[^,;]+?)(?:'|\u2019)s? acquisition of {_T}{_END}",
        rf"^(?:.+? )?(?:the |its )?acquisition of {_T} by (?P<buyer>.+?){_BUYER_END}",
        rf"^(?P<seller>.+?) {_DID}(?:the |its )?(?:sale|divestiture) of {_T} to "
        rf"(?P<buyer>.+?){_BUYER_END}",
        rf"^(?P<seller>.+?) {_DID}(?:sells?|divests?) {_T} to (?P<buyer>.+?){_BUYER_END}",
        rf"\bagreement for (?P<buyer>.+?) to acquire {_T}{_END}",
        rf"^(?P<buyer>.+?) {_DID}(?:{_BUYS}|{_NOUN}) {_T}{_END}",
        rf"^(?P<buyer>.+?) (?:{_GROWS}|announces?)\b.{{0,120}}?(?:,| and) acquires {_T}{_END}",
        rf"^(?P<buyer>.+?) {_GROWS}\b.{{0,140}}? (?:with|through|via|by|following|after) "
        rf"(?:[\w'\u2019-]+ ){{0,4}}?acquisitions? of {_T}{_END}",
        # The company that was bought speaks, or the group that now owns it.
        rf"^(?P<bought>.+?) announces? (?:the |its )?(?:successful )?(?:completion|close|closing) "
        rf"of (?:its |the )?acquisition by (?P<buyer>.+?){_BUYER_END}",
        rf"^.+? welcomes (?P<bought>.+?) to .*\b(?:following|after) (?:its |the )?acquisition by "
        rf"(?P<buyer>.+?){_BUYER_END}",
        rf"^(?P<bought>.+?) (?:begins?|enters?|starts?|continues?|accelerates?|expands?|launches|"
        rf"announces?)\b.*\b(?:following|after) (?:its |the )?acquisition by "
        rf"(?P<buyer>.+?){_BUYER_END}",
        # "Birch Completes Oak Foods Acquisition" and "Birch Grows with Oak Foods Acquisition".
        r"^(?P<buyer>.+?) (?:completes?|closes?|announces?|finalizes?|signs?)"
        r"(?: (?:the |its )?(?:close|closing|completion) of)?(?: the| its)? "
        r"(?P<named>(?:(?!with |through |via )\S+ ){1,6}?)acquisition\b(?! corp)",
        rf"^(?P<buyer>.+?) {_GROWS}\b.{{0,140}}? (?:with|through|via|following|after) "
        r"(?:the |its )?(?P<named>(?:\S+ ){1,5}?)acquisition\b(?! corp)",
    )
)
_MERGERS = tuple(
    re.compile(form, _IGNORE)
    for form in (
        rf"\bmerger (?:of|between) (?P<one>.+?) (?:and|with) (?P<other>.+?){_END}",
        r"^(?P<one>.+?) and (?P<other>.+?) to (?:create|form|become)\b.*\bmerger\b",
        rf"^(?P<one>.+?) {_GROWS}\b.{{0,140}}? (?:with|through|via|by) (?:an? )?(?:strategic )?"
        rf"(?:merger|combination) with (?P<other>.+?){_END}",
        rf"^(?P<one>.+?) and (?P<other>.+?) (?:(?:to|will|have|agree to|announce|plan to|"
        rf"officially|formally|complete|completes|their|its|legal|strategic|proposed|historic|"
        r"intent to|an?|definitive|agreement to|sign) )*"
        rf"(?:merge|merged|merger|combine|unite){_END}",
        rf"^(?P<one>.+?) {_DID}(?:(?:\$[\d.]+ \w+|reverse|strategic|transformative|all-stock|"
        rf"legal|proposed|transaction|closing|completion|the) )*"
        rf"(?:merges?|merged|merger|merger transaction|combines?|combination|"
        rf"business combination) with (?P<other>.+?){_END}",
    )
)
# Words that tell which purchase it was and do not name what was bought.
_NO_NAME = re.compile(
    r"^(?:(?:\d[\d,.]*(?:st|nd|rd|th)?|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|"
    r"tenth|two|three|four|five|six|seven|another|new|new[- ]\w+|latest|major|strategic|"
    r"transformative|transformational|significant|add-on|bolt-on|tuck-in|landmark|key|recent|"
    r"previously|announced|proposed|pending|planned|asset|assets|business|branch|company|companies|"
    r"platform|portfolio|dealership|german|french|italian|spanish|indian|canadian|uk|u\.?s\.?|"
    r"european|american|north|south|east|west|eastern|western|northern|southern|central|"
    r"midwest|southwest|southeast|northeast|northwest|shore|coast|state|k-12|independent|"
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|"
    r"hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
    r"michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|hampshire|jersey|mexico|"
    r"york|carolina|dakota|ohio|oklahoma|oregon|pennsylvania|rhode|island|tennessee|texas|utah|"
    r"vermont|virginia|washington|wisconsin|wyoming|atlanta|dallas|houston|chicago|boston|"
    r"denver|phoenix|miami|seattle|toronto|london|a|an|the|its|of|and|in|"
    r"successful|accretive|multi-?\w*|majority|minority|controlling|remaining|"
    r"interest|stake|equity|practice|firm|firms|brands?|products?|services?|facility|"
    r"business(?:es)?|operations|technology|healthcare|dental|insurance|bank|center|travel)\s*)+$",
    _IGNORE,
)
_UNNAMED = re.compile(
    r"^(?:(?:two|three|four|five|six|seven|eight|nine|ten|several|multiple)\b.*s$|"
    r"\d+ (?:(?-i:[a-z])|.*\b(?:locations|practices|branches|stores|clinics|dealerships)$)|"
    r"(?:digital|new|leading) platform$|(?:insurance agency|assets related|option|"
    r"(?:\w+ )?(?:stakes?|shareholdings?)|"
    r"interests?|shares|up)$|"
    r"\$[\d.,]+ ?\w* (?:\w+ )?(?:firm|company|business|agency|practice)$)",
    _IGNORE,
)
# A treasury of coins, an aircraft or customers. None of them is a company.
_THING = re.compile(
    r"^(?:.*\b(?:bitcoins?|btc|eth|ether|crypto(?:currency|currencies)?|tokens)\b(?! \w)"
    r"(?:.*\d.*)?|"
    r"\D{0,25}\d[\d,.]* ?\w* (?:bitcoins?|btc|eth|ether|sol|tokens|customers|shares)\b.*|"
    r"(?:bitcoins?|btc|eth|ether) (?:worth|for|at)\b.*|"
    r"(?:(?:\d+|(?-i:[a-z])\w*|an?|the|its|first|second|third|two|three|four|five|six|new|newbuild|used|"
    r"additional|modern|boeing|airbus|drilling|offshore|jack-up|cargo|product|lng|dry|bulk) )*"
    r"(?:aircraft|jets?|helicopters?|vessels?|ships?|tankers?|carriers?|rigs?|barges?))$",
    _IGNORE,
)
_BOUGHT_IT = re.compile(rf"\b{_BUYS} (?:{_STAKE})?(?:the )?$", _IGNORE)
_LATER = re.compile(r"\b(?:following|after|amid|before|ahead of) ", _IGNORE)
_SELLS_FOR_OTHERS = re.compile(
    r"\b(?:investment bank\w*|advis[eo]rs?|advisory|securities|capital markets|m&a)\b", _IGNORE
)
_NOBODY = re.compile(
    r"^(?:how|why|what|when|where|who|should|can|could|more|most|many|half)\b|\d ?% of|\bnot$",
    _IGNORE,
)
_PART_OF = re.compile(
    r"^(?:(?:substantially all|certain|all|the|select|strategic) )*(?P<what>business|assets|shares)"
    r" of (?:the )?(?=\w)",
    _IGNORE,
)
_FIRST_WORDS = re.compile(
    r"^(?P<buyer>[A-Z0-9][^,(\u201c\"]{1,80}?)(?:,| \(|\u00ae|\u2122| today| has | have | announce|"
    r" said | is pleased)"
)
_TELLS = re.compile(
    rf"\b(?:acquisition of|has acquired|have acquired|to acquire|agreement to acquire|"
    rf"it acquired|acquired) (?P<stake>{_STAKE})?(?:the )?"
    r"(?P<bought>[A-Z0-9][^,(\u201c\"]*?)"
    r"(?:,| \(|[.] | from | in | to | at | for | by | as | and (?=[a-z])| a | with | which | that )"
)
_TELLS_BUYER = re.compile(
    r"^(?P<bought>[A-Z0-9][^,(]{1,80}?)(?:,.*?|)(?: today)? (?:has )?announced"
    r"(?: today)? (?:its|the|that it has been|it has been)? ?(?:acquisition|acquired) by "
    r"(?P<buyer>[A-Z0-9][^,(]*?)(?:,| \(|[.] )"
)
_TELLS_SALE = re.compile(
    rf"\b(?:has sold|sold|to sell|to divest|sale of) (?:its (?:full |entire )?)?"
    rf"(?P<stake>{_STAKE})?(?:its |the )?(?:portfolio company,? )?"
    r"(?P<bought>[A-Z][^,(]*?) to (?P<buyer>[A-Za-z][^,(]*?)(?:,| \(|[.] | for | in )"
)
_AGREED = re.compile(
    r"\b(?:to (?:acquire|buy|purchase|be acquired|sell|divest|merge|combine)|will|"
    r"agree(?:s|d|ment)?|intent|proposed|enters? into)\b",
    _IGNORE,
)
_COMPLETED = re.compile(
    r"\b(?:complet\w+|clos(?:es?|ed|ing)|finali[sz]\w+|has acquired|legal merger)\b", _IGNORE
)
_OPENING = re.compile(
    r"^(?:.*: |(?:entering|following|after)\b.*?, )|^(?:.* )?(?:announces?|announced) that ",
    _IGNORE,
)
_BOUGHT_BY = _FORMS[0]
_BUYS_NAME, _GROWS_BY = _FORMS[6], _FORMS[8]
_GROUPS = re.compile(r"\b(?:brands|assets|businesses|companies)\b", _IGNORE)
_LISTED_NAME = (
    r"(?!(?i:(?!(?:plumb|heat|cool|roof|engineer|consult|manufactur|market|test)ing)\w+ing|"
    rf"an?|the|{_VERBS})\b)"
    r"[A-Z0-9][\w&'\u2019./\u00ae\u2122-]*(?: [A-Z0-9][\w&'\u2019./\u00ae\u2122-]*){0,4}"
)
_LIST = re.compile(rf"(?:, {_LISTED_NAME})*,? (?:and|&) {_LISTED_NAME}")


@dataclass(frozen=True, slots=True)
class Purchase:
    """Two sides of one deal. In a merger neither side is said to buy the other."""

    buyer: str | None
    bought: str | None
    stage: Stage
    merging: tuple[str, str] | None = None
    share: str | None = None
    seller: str | None = None
    from_first_lines: bool = False


def speaks_of_a_purchase(title: str) -> bool:
    return bool(_ABOUT.search(title))


def read_purchase(title: str, lead: str = "") -> Purchase | Left:
    """The deal that a headline announces, or why it is not a purchase of a company."""
    plain = " ".join(_SYMBOL.sub("", title[:600]).split())
    lines = " ".join(_SYMBOL.sub("", lead).split())
    if _STILL_NEWS.search(plain):
        return "news_about_a_deal"
    if _ADVISER.search(plain):
        return "adviser_or_law_firm"
    if _COMPLETED.search(plain) and not re.search(r"\bto (?:acquire|buy)\b", plain, _IGNORE):
        stage: Stage = "completed"
    else:
        stage = "agreed" if _AGREED.search(plain) else "announced"
    news = bool(_NEWS.search(plain))
    for form in _FORMS:
        match = form.search(plain)
        if match is None or (news and form not in (_BOUGHT_BY, _BUYS_NAME)):
            continue
        sides = match.groupdict()
        named = "named" in sides
        if news and form is _BUYS_NAME and not _BOUGHT_IT.search(plain[: match.start("bought")]):
            continue  # It announces a vote or an approval, and the purchase is older.
        seller = sides.get("seller")
        bought = sides.get("bought") or sides.get("named") or ""
        buyer = re.sub(r", (?:an?|the) .*", "", _party(sides["buyer"]), flags=_IGNORE)
        if named and (bought.startswith("$") or _NO_NAME.match(bought) or _LATER.search(bought)):
            continue
        if form in (_BUYS_NAME, _GROWS_BY):
            bought = _whole(bought, plain[match.end("bought") :], lines)
        share = _share(sides.get("stake"))
        if part := _PART_OF.match(bought):
            bought, share = bought[part.end() :], share or part["what"].lower()
        bought = _party(bought)
        if bought.casefold() in buyer.casefold():  # All sides of the deal speak together.
            buyer = _party(re.split(r" and |, ", buyer)[-1])
        if not _is_name(buyer) or not _is_name(bought) or _UNNAMED.match(bought):
            continue
        if _THING.match(bought):
            return "property_or_rights"
        if _NOBODY.search(buyer):
            return "no_buyer_or_company_named"
        if bought.casefold() == buyer.casefold():
            continue
        if _is_property(plain[match.start("named" if named else "bought") :], buyer, bought):
            return "property_or_rights"
        if seller and re.search(r"announce", plain[match.end("seller") :][:40], _IGNORE):
            seller = None  # An adviser announces sales in the same words.
        if seller and _SELLS_FOR_OTHERS.search(seller):
            seller = None
        return Purchase(
            buyer, bought, stage, share=share, seller=_party(seller) if seller else None
        )
    if news:
        return "news_about_a_deal"
    for form in _MERGERS:
        if match := form.search(plain):
            one, other = _party(match["one"]), _party(match["other"])
            if _is_name(one) and _is_name(other):
                return Purchase(None, None, stage, merging=(one, other))
    return _from_lines(lines, stage)


def _is_property(rest: str, buyer: str, bought: str) -> bool:
    """Land, a building or a right, judged on the words that describe what was bought."""
    said = re.match(r".*?(?=[,;] (?!(?:an?|the|\d[\d,]*)\b)| to [A-Za-z]|$)", rest, _IGNORE)
    if _PLACE.search(said[0] if said else rest):
        return True
    return bool(_LANDLORD.search(buyer)) and not _COMPANY.search(bought)


def _from_lines(lines: str, stage: Stage) -> Purchase | Left:
    """The sides from the first lines, for a headline that names only one of them."""
    found = _TELLS_BUYER.search(lines) or _TELLS_SALE.search(lines)
    first = _FIRST_WORDS.search(lines)
    told = _TELLS.search(lines)
    if found:
        buyer, bought, share = _party(found["buyer"]), _party(found["bought"]), None
        buyer = re.sub(r"^(?:an? )?(?:affiliates? of|funds? \w+ by) ", "", buyer)
    elif first and told and told.start() >= first.end() - 12:
        buyer, bought = _party(first["buyer"]), _party(told["bought"])
        share = _share(told["stake"])
    else:
        return "no_buyer_or_company_named"
    if not _is_name(buyer) or not _is_name(bought) or _UNNAMED.match(bought):
        return "no_buyer_or_company_named"
    if _is_property(lines[lines.find(bought) :], buyer, bought):
        return "property_or_rights"
    return Purchase(buyer, bought, stage, share=share, from_first_lines=True)


def _whole(bought: str, rest: str, lines: str) -> str:
    """The name with the parts that a reader would cut off, such as Home to Stay."""
    again = re.escape(bought.split()[-1]) if bought else ""
    if again and (twice := re.match(rf" to {again} [A-Z][\w&-]*", rest)):  # Coast to Coast Paving
        return bought + twice[0]
    if after := re.match(r" (?:to|for) [A-Z]\w*", rest):
        # The first lines write the words after a name in small letters.
        if bought + after[0] in lines:
            return bought + after[0]
    if not bought.isupper() and (more := _LIST.match(rest)):
        end = rest[more.end() :]
        if _GROUPS.search(more[0]) or re.match(rf"{_END}", end):
            return bought + more[0]
    return bought


def _share(text: str | None) -> str | None:
    said = " ".join((text or "").split())
    said = re.sub(r"^(?:an?|the|its) | (?:in|of)$", "", said, flags=_IGNORE)
    return said or None


def _party(text: str) -> str:
    """A name without what a headline sets before it."""
    name = _OPENING.sub("", text)
    name = re.sub(rf" {_VERBS} .* and$", "", name, flags=_IGNORE)
    # Birch Enters Joint Venture With Elm To Acquire Oak
    name = re.sub(
        r"(?<=\w) (?:signs|enters|forms(?! (?:&|and|inc))|partners? with|announces?)(?: \S+)+$",
        "",
        name.rpartition("; ")[2],
        flags=_IGNORE,
    )
    name = re.sub(r"^(?:proposed|pending|planned|portfolio company) (?=\S)", "", name, flags=re.I)
    name = re.sub(r"^(?:of|the acquisition of|its) ", "", name, flags=_IGNORE)
    name = re.sub(r",? (?:today|jointly|successfully|officially|has|have)$", "", name.strip())
    return " ".join(name.split()).strip(" ,;")


def _is_name(text: str) -> bool:
    return (
        1 < len(text) <= 110
        and not text.startswith("$")
        # A few companies write their name in small letters.
        and bool(re.search(r"[A-Z0-9]", text) or re.fullmatch(r"[\w.-]+", text))
        and not re.search(
            r"\b(?:acquisitions?(?! (?:corp|compan|holding|inc))|merger with|"
            r"announces?|appoints)\b",
            text,
            _IGNORE,
        )
    )
