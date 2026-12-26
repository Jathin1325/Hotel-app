"""Parse booking comments into hard suitability constraints and soft preferences."""

from __future__ import annotations

import re

from hotel_runner.models import CommentConstraints

_ORDINAL_FLOORS = {
    "ground": 1,
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
    "top": 4,
}

_AVOID_FLOOR_RE = re.compile(
    r"\b(?:not|no|avoid|skip|never|don't want|dont want|away from)\s+(?:on\s+)?(?:the\s+)?"
    r"(?:floor\s*(\d)|(\d)(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth|top)\s+floor)\b",
    re.IGNORECASE,
)

_REQUIRE_FLOOR_RE = re.compile(
    r"\b(?:floor\s*(\d)|(\d)(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth|top)\s+floor)\b",
    re.IGNORECASE,
)

_AVOID_ROOM_RE = re.compile(
    r"\b(?:not|no|avoid|skip|never|(?:do\s+not|don't|dont)\s+put\s+(?:us|me)\s+in|away\s+from|stay\s+out\s+of)\s+"
    r"(?:room\s*)?([1-4]0[1-5])\b",
    re.IGNORECASE,
)

_PREFER_ROOM_RE = re.compile(
    r"\b(?:prefer|want|request|same|love|please)\s+(?:room\s*)?([1-4]0[1-5])\b",
    re.IGNORECASE,
)

_ONLY_ROOM_RE = re.compile(r"\b(?:only|must be|specifically)\s+room\s*([1-4]0[1-5])\b", re.IGNORECASE)

_STEP_FREE_RE = re.compile(
    r"\b(?:step[\s-]?free|stair[\s-]?free|level\s+access|no\s+steps?|wheelchair|"
    r"no\s+stairs|avoid\s+stairs|cannot\s+do\s+stairs|can't\s+do\s+stairs|cant\s+do\s+stairs|"
    r"can(?:'|no)?t\s+manage\s+(?:a\s+single\s+|any\s+)?steps?|can(?:'|no)?t\s+climb|"
    r"struggle(?:s)?\s+with\s+stairs|mobility|crutches|walker|accessible|disabled|"
    r"bad\s+knees?|knee\s+surgery|hip\s+replacement|broken\s+leg|sprained\s+ankle|"
    r"elderly.*stairs|stairs.*difficult|stroller|pushchair|buggy|"
    r"ground\s+level\s+only|first\s+level\s+only|"
    r"zimmer\s+im\s+erdgeschoss|silla\s+de\s+ruedas|fauteuil\s+roulant|sedia\s+a\s+rotelle)\b",
    re.IGNORECASE,
)

_HIGH_FLOOR_RE = re.compile(r"\b(?:high(?:er)?\s+floor|upper\s+floor|top\s+floor|penthouse|far from street)\b", re.IGNORECASE)
_LOW_FLOOR_RE = re.compile(r"\b(?:low(?:er)?\s+floor|bottom\s+floor|ground\s+floor)\b", re.IGNORECASE)
_QUIET_RE = re.compile(
    r"\b(?:quiet|peaceful|silent|light sleeper|noise[\s-]?sensitive|away from noise|no noise|calm|"
    r"street noise|noise keeps (?:me|us)|keeps (?:me|us) awake|"
    r"(?:bins|buses|traffic|road|street|trucks?|lorries).*(?:woke|wake|loud|noise)|"
    r"woke\s+(?:us|me)\s+(?:up|at)|away\s+from\s+the\s+(?:street|road|bins|buses|traffic))\b",
    re.IGNORECASE,
)
_FLOOR_OR_HIGHER_RE = re.compile(
    r"\b(?:floor\s*([1-4])|([1-4])(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth)\s+floor)\s+or\s+(?:higher|above|up)\b",
    re.IGNORECASE,
)
_FLOOR_OR_LOWER_RE = re.compile(
    r"\b(?:floor\s*([1-4])|([1-4])(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth)\s+floor)\s+or\s+(?:lower|below|down)\b",
    re.IGNORECASE,
)
_NEAR_ELEV_RE = re.compile(r"\b(?:near|close to|next to|by)\s+(?:the\s+)?(?:elevator|lift)\b", re.IGNORECASE)
_AWAY_ELEV_RE = re.compile(r"\b(?:away from|far from|not near|avoid)\s+(?:the\s+)?(?:elevator|lift)\b", re.IGNORECASE)
_VIEW_RE = re.compile(r"\b(?:nice view|good view|view|scenic|balcony|city view)\b", re.IGNORECASE)
_FAMILY_HINT_RE = re.compile(r"\b(?:crib|cot|baby|toddler|infant|extra bed|rollaway|child|children|kids|family)\b", re.IGNORECASE)
_UPGRADE_REQUIRED_RE = re.compile(
    r"\b(?:bigger\s+(?:bed|room)|larger\s+(?:bed|room)|more\s+space|upgrade\s+(?:me|us|my\s+room|to)|"
    r"is\s+joining\s+(?:me|us)|are\s+joining\s+(?:me|us)|extra\s+(?:guest|person|adult)|"
    r"(?:one|two)\s+more\s+(?:person|people|guest|guests)|bigger\s+than\s+i\s+booked|"
    r"booked\s+for\s+(?:one|1)\b.*(?:partner|wife|husband|friend|sister|brother|someone|colleague|plus\s*one|two|2)|"
    r"(?:partner|wife|husband|friend|sister|brother|colleague|fianc[eé]e?|boyfriend|girlfriend)\b.*"
    r"(?:coming|joining|got\s+the\s+days?\s+off|days?\s+off\s+too|with\s+me|along)|"
    r"room\s+for\s+(?:two|2|three|3)|need\s+(?:space|room|a\s+bed)\s+for\s+(?:two|2|three|3)|"
    r"now\s+(?:two|2)\s+of\s+us|two\s+people\s+now|instead\s+of\s+one|plus\s+one)\b",
    re.IGNORECASE,
)
_TOP_HALF_RE = re.compile(
    r"\b(?:top\s+half|upper\s+half|(?:top|upper|highest)\s+two\s+(?:floors?|levels?)|"
    r"two\s+(?:top|upper|highest)\s+(?:floors?|levels?)|(?:floors?|levels?)\s*3\s*(?:or|and|-|to)\s*4|"
    r"as\s+high\s+(?:up\s+)?as\s+possible)\b",
    re.IGNORECASE,
)
_BOTTOM_HALF_RE = re.compile(
    r"\b(?:bottom\s+half|lower\s+half|(?:bottom|lower|lowest)\s+two\s+(?:floors?|levels?)|"
    r"two\s+(?:bottom|lower|lowest)\s+(?:floors?|levels?)|(?:floors?|levels?)\s*1\s*(?:or|and|-|to)\s*2|"
    r"stay\s+(?:low|down\s+low)|not\s+too\s+high|no\s+high\s+floors?)\b",
    re.IGNORECASE,
)
_HIGHER_THAN_RE = re.compile(
    r"\b(?:above|higher than)\s+(?:the\s+)?(?:floor\s*(\d)|(\d)(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth)\s+floor)\b",
    re.IGNORECASE,
)
_LOWER_THAN_RE = re.compile(
    r"\b(?:below|lower than|nothing\s+above|no\s+higher\s+than|not\s+above|max(?:imum)?|at\s+most)\s+"
    r"(?:the\s+)?(?:floor\s*(\d)|(\d)(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth|top)\s+floor)\b",
    re.IGNORECASE,
)
_NO_LOWER_THAN_RE = re.compile(
    r"\b(?:nothing\s+below|no\s+lower\s+than|not\s+below|at\s+least|min(?:imum)?)\s+"
    r"(?:the\s+)?(?:floor\s*(\d)|(\d)(?:st|nd|rd|th)\s+floor|(ground|first|second|third|fourth|top)\s+floor)\b",
    re.IGNORECASE,
)
_HEIGHTS_FEAR_RE = re.compile(
    r"\b(?:scared\s+of\s+heights|afraid\s+of\s+heights|fear\s+of\s+heights|hate(?:s)?\s+heights|"
    r"vertigo|acrophobia|panics?\s+when\s+(?:he|she|they|i)\s+look(?:s)?\s+down|"
    r"dizzy\s+(?:up\s+high|looking\s+down))\b",
    re.IGNORECASE,
)
_HARD_INTENT_RE = re.compile(r"\b(?:must|need|require|required|cannot|can't|cant|only|strictly|allergic|medical|no\s+stairs|essential|nothing\s+above|nothing\s+below|no\s+higher|no\s+lower)\b", re.IGNORECASE)


def _match_to_floor(groups: tuple[str | None, ...]) -> int | None:
    for g in groups:
        if not g:
            continue
        gl = g.lower()
        if gl.isdigit():
            val = int(gl)
            if 1 <= val <= 4:
                return val
        if gl in _ORDINAL_FLOORS:
            return _ORDINAL_FLOORS[gl]
    return None


def parse_booking_comment(comment: str) -> CommentConstraints:
    """Extract hard and soft room-suitability constraints from a booking comment."""
    text = (comment or "").strip()
    if not text:
        return CommentConstraints()

    constraints = CommentConstraints()
    matched_any = False

    # Step-free / mobility constraints -> hard floor 1 requirement.
    if _STEP_FREE_RE.search(text):
        constraints.requires_step_free = True
        constraints.required_floor = 1
        matched_any = True

    # Avoid specific floors.
    for match in _AVOID_FLOOR_RE.finditer(text):
        fl = _match_to_floor(match.groups())
        if fl is not None:
            constraints.avoid_floors.add(fl)
            matched_any = True

    # "above floor N" / "below floor N"
    lower_spans = [m.span() for m in _LOWER_THAN_RE.finditer(text)]
    for match in _HIGHER_THAN_RE.finditer(text):
        # Never treat "nothing above the second floor" / "not above floor 2" as "above floor 2"!
        if any(start <= match.start() < end for start, end in lower_spans):
            continue
        fl = _match_to_floor(match.groups())
        if fl is None and "ground" in match.group(0).lower():
            fl = 1
        if fl is not None and fl < 4:
            constraints.min_floor = max(constraints.min_floor or 1, fl + 1)
            matched_any = True

    for match in _LOWER_THAN_RE.finditer(text):
        fl = _match_to_floor(match.groups())
        if fl is None:
            continue
        matched_any = True
        phrase = match.group(0).lower()
        # "nothing above the second floor" / "no higher than floor 2" is inclusive (max_floor = 2).
        # "below floor 3" / "lower than floor 3" is exclusive (max_floor = 2).
        if any(k in phrase for k in ("nothing above", "no higher", "not above", "max", "at most")):
            constraints.max_floor = min(constraints.max_floor or 4, fl)
        elif fl > 1:
            constraints.max_floor = min(constraints.max_floor or 4, fl - 1)
        constraints.prefers_low_floor = True

    for match in _NO_LOWER_THAN_RE.finditer(text):
        fl = _match_to_floor(match.groups())
        if fl is not None:
            constraints.min_floor = max(constraints.min_floor or 1, fl)
            constraints.prefers_high_floor = True
            matched_any = True

    if _TOP_HALF_RE.search(text):
        constraints.min_floor = max(constraints.min_floor or 1, 3)
        constraints.prefers_high_floor = True
        matched_any = True

    if _BOTTOM_HALF_RE.search(text):
        constraints.max_floor = min(constraints.max_floor or 4, 2)
        constraints.prefers_low_floor = True
        matched_any = True

    if _HEIGHTS_FEAR_RE.search(text):
        constraints.prefers_low_floor = True
        if constraints.max_floor is None and constraints.required_floor is None:
            constraints.max_floor = 2
        matched_any = True

    for match in _FLOOR_OR_HIGHER_RE.finditer(text):
        fl = _match_to_floor(match.groups())
        if fl is not None:
            constraints.min_floor = max(constraints.min_floor or 1, fl)
            constraints.prefers_high_floor = True
            matched_any = True

    for match in _FLOOR_OR_LOWER_RE.finditer(text):
        fl = _match_to_floor(match.groups())
        if fl is not None:
            constraints.max_floor = min(constraints.max_floor or 4, fl)
            constraints.prefers_low_floor = True
            matched_any = True

    # Specific floor mentions (skip substrings already handled as avoid or range constraints).
    skip_spans = [
        m.span()
        for rx in (
            _AVOID_FLOOR_RE,
            _HIGHER_THAN_RE,
            _LOWER_THAN_RE,
            _NO_LOWER_THAN_RE,
            _FLOOR_OR_HIGHER_RE,
            _FLOOR_OR_LOWER_RE,
        )
        for m in rx.finditer(text)
    ]
    for match in _REQUIRE_FLOOR_RE.finditer(text):
        if any(start <= match.start() < end for start, end in skip_spans):
            continue
        fl = _match_to_floor(match.groups())
        if fl is None:
            continue
        matched_any = True
        lower_phrase = match.group(0).lower()
        is_hard = bool(_HARD_INTENT_RE.search(text)) or "ground" in lower_phrase
        if "top" in lower_phrase:
            constraints.prefers_high_floor = True
            if _HARD_INTENT_RE.search(text):
                constraints.required_floor = 4
        elif is_hard:
            # Ground floor or explicit requirement like "must be on floor 2".
            if constraints.requires_step_free and fl != 1:
                constraints.unparsed_warnings.append(
                    f"Conflicting floor requirement ({fl}) with step-free requirement (floor 1)"
                )
            else:
                constraints.required_floor = fl
        elif fl == 1:
            constraints.prefers_low_floor = True
        elif fl >= 3:
            constraints.prefers_high_floor = True

    # Room avoid / prefer hints.
    for match in _AVOID_ROOM_RE.finditer(text):
        constraints.avoid_rooms.add(int(match.group(1)))
        matched_any = True

    for match in _PREFER_ROOM_RE.finditer(text):
        room_num = int(match.group(1))
        if room_num not in constraints.avoid_rooms:
            constraints.preferred_rooms.add(room_num)
            matched_any = True

    for match in _ONLY_ROOM_RE.finditer(text):
        room_num = int(match.group(1))
        constraints.preferred_rooms.add(room_num)
        matched_any = True

    if _HIGH_FLOOR_RE.search(text):
        constraints.prefers_high_floor = True
        matched_any = True
    if _LOW_FLOOR_RE.search(text):
        constraints.prefers_low_floor = True
        matched_any = True
    if _QUIET_RE.search(text):
        constraints.prefers_quiet = True
        matched_any = True
    if _AWAY_ELEV_RE.search(text):
        constraints.prefers_away_from_elevator = True
        matched_any = True
    elif _NEAR_ELEV_RE.search(text):
        constraints.prefers_near_elevator = True
        matched_any = True
    if _VIEW_RE.search(text):
        constraints.prefers_view = True
        matched_any = True
    if _FAMILY_HINT_RE.search(text):
        constraints.prefers_family_upgrade = True
        matched_any = True
    if _UPGRADE_REQUIRED_RE.search(text):
        constraints.requires_upgrade = True
        constraints.min_upgrade_steps = max(constraints.min_upgrade_steps, 1)
        matched_any = True

    # Surface unrecognized comments so operators can inspect subtle edge cases mid-day.
    if not matched_any:
        constraints.unparsed_warnings.append(f"Review comment manually: {text}")
    elif _HARD_INTENT_RE.search(text) and not (
        constraints.requires_step_free
        or constraints.required_floor is not None
        or constraints.min_floor is not None
        or constraints.max_floor is not None
        or constraints.avoid_floors
        or constraints.avoid_rooms
    ):
        constraints.unparsed_warnings.append(f"Hard-sounding comment may need review: {text}")

    # Guarantee consistency: step_free always locks floor 1, and warn on contradictory bounds.
    if constraints.requires_step_free:
        constraints.required_floor = 1
    if (
        constraints.min_floor is not None
        and constraints.max_floor is not None
        and constraints.min_floor > constraints.max_floor
    ):
        constraints.unparsed_warnings.append(
            f"Contradictory floor bounds (min_floor={constraints.min_floor} > max_floor={constraints.max_floor}) for: {text}"
        )

    return constraints
