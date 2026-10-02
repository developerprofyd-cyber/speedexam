import re
from dataclasses import dataclass
from typing import Dict, List, Optional

from app.core.countries import WORLD_COUNTRIES


@dataclass(frozen=True)
class SchoolingConfig:
    country: str
    term: str
    min_level: int
    max_level: int


SUPPORTED_COUNTRIES = ["USA", "UK", "Ireland", "Australia", "Canada", "New Zealand"]

SCHOOLING_CONFIGS = {
    "USA": SchoolingConfig("USA", "Grade", 1, 12),
    "UK": SchoolingConfig("UK", "Year", 1, 13),
    "Ireland": SchoolingConfig("Ireland", "Year", 1, 13),
    "Australia": SchoolingConfig("Australia", "Year", 1, 12),
    "Canada": SchoolingConfig("Canada", "Grade", 1, 12),
    "New Zealand": SchoolingConfig("New Zealand", "Year", 1, 13),
}

_COUNTRY_LOOKUP = {
    country.lower(): country
    for country in SCHOOLING_CONFIGS
}

_COUNTRY_ALIASES = {
    "us": "USA",
    "usa": "USA",
    "u.s.a": "USA",
    "u.s.a.": "USA",
    "united states": "USA",
    "united states of america": "USA",
    "uk": "UK",
    "united kingdom": "UK",
    "england": "UK",
    "great britain": "UK",
    "gb": "UK",
    "ireland": "Ireland",
    "ie": "Ireland",
    "republic of ireland": "Ireland",
    "australia": "Australia",
    "au": "Australia",
    "canada": "Canada",
    "ca": "Canada",
    "new zealand": "New Zealand",
    "nz": "New Zealand",
}

# Every other country is open for registration too. It's stored under its
# English name (e.g. "Pakistan") and accepted either by name or ISO code.
# The six featured countries above keep their canonical names, so the aliases
# win over this table.
_WORLD_LOOKUP: Dict[str, str] = {}
for _code, _name, _dial in WORLD_COUNTRIES:
    _WORLD_LOOKUP[_code.lower()] = _name
    _WORLD_LOOKUP[_name.lower()] = _name


def normalize_country(country: Optional[str]) -> Optional[str]:
    if country is None:
        return None

    normalized = " ".join(country.strip().split())
    if not normalized:
        return None

    normalized_key = normalized.lower()
    return (
        _COUNTRY_LOOKUP.get(normalized_key)
        or _COUNTRY_ALIASES.get(normalized_key)
        or _WORLD_LOOKUP.get(normalized_key)
    )


def normalize_school_level(country: Optional[str], school_level: str) -> str:
    # Country is only used to validate the Grade/Year *number range* for that
    # country's system, and to phrase the error message. It is NOT required —
    # bulk CSV imports (e.g. an organization's roster) may not carry a country
    # at all, in which case we still accept "Grade N (Level)" / "Year N (Level)"
    # and fall back to a generous 1-13 range (the widest across every
    # featured country) — the same fallback every non-featured country gets — so an obvious typo like "Grade 99" is still caught.
    normalized_country = normalize_country(country)
    config = SCHOOLING_CONFIGS.get(normalized_country) if normalized_country else None

    # CSV files commonly contain ranges (for example, "Year 3–4") and may
    # arrive with mojibake instead of an en dash. Preserve the term entered by
    # the user so "Year 3" remains "Year 3" instead of becoming "Grade 3".
    normalized_level = " ".join(school_level.strip().replace("â€“", "-").split())
    normalized_level = normalized_level.replace("–", "-").replace("—", "-")
    match = re.fullmatch(
        r"(Grade|Year)\s+(\d+)(?:(?:\s*-\s*|\s+)(\d+))?(?:\s*\(.*\))?",
        normalized_level,
        flags=re.IGNORECASE,
    )

    if not match:
        if config:
            raise ValueError(
                f"{config.country} school level must use {config.term} "
                f"{config.min_level}-{config.max_level}"
            )
        raise ValueError(
            'School level must look like "Grade 3" or "Year 3" '
            '(optionally with a level name, e.g. "Grade 3 (Novas)")'
        )

    term = match.group(1).capitalize()
    level = int(match.group(2))
    end_level = int(match.group(3)) if match.group(3) else None
    min_level, max_level = (config.min_level, config.max_level) if config else (1, 13)
    range_label = config.country if config else "School"

    if level < min_level or level > max_level:
        raise ValueError(f"{range_label} level must be {term} {min_level}-{max_level}")

    # Preserve optional parenthetical label, e.g. "(Cadets)" from "Grade 4 (Cadets)"
    paren_match = re.search(r"\(.*?\)", normalized_level)
    suffix = f" {paren_match.group(0)}" if paren_match else ""

    if end_level is not None:
        if end_level < level or end_level > max_level:
            raise ValueError(f"{range_label} level must be {term} {min_level}-{max_level}")
        return f"{term} {level}–{end_level}{suffix}"

    return f"{term} {level}{suffix}"


# ── Level names ────────────────────────────────────────────────────────────
# Country-agnostic level labels. The frontend embeds one as a parenthetical
# suffix on year_group at registration, e.g. "Grade 3 (Novas)" (USA/Canada) or
# "Year 3 (Novas)" (UK/Ireland/Australia/New Zealand) — "Novas" always means
# the same level regardless of which country's grade/year numbering produced
# it. Keep this list in sync with LEVEL_NAMES in the frontend
# (lib/schooling.ts, app/register/page.tsx, app/admin/quizzes/create/page.tsx).
LEVEL_NAMES = [
    "Novas", "Cadets", "Voyagers", "Quasars",
    "Titans", "Guardians", "Sentinels", "Legends",
]

_LEVEL_LOOKUP = {name.lower(): name for name in LEVEL_NAMES}


def extract_level(year_group: Optional[str]) -> Optional[str]:
    """
    Pull the country-agnostic level name out of a stored year_group value,
    e.g. "Grade 3 (Novas)" -> "Novas". Returns None when no recognized level
    label is present (legacy data with no parenthetical suffix).
    """
    if not year_group:
        return None
    match = re.search(r"\(([^)]+)\)", year_group)
    if not match:
        return None
    return _LEVEL_LOOKUP.get(match.group(1).strip().lower())


def schooling_options() -> List[Dict]:
    return [
        {
            "country": config.country,
            "term": config.term,
            "min": config.min_level,
            "max": config.max_level,
            "options": [
                f"{config.term} {level}"
                for level in range(config.min_level, config.max_level + 1)
            ],
        }
        for config in SCHOOLING_CONFIGS.values()
    ]
