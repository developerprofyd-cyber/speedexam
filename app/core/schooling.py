import re
from dataclasses import dataclass
from typing import Dict, List, Optional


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
    "ireland": "Ireland",
    "republic of ireland": "Ireland",
    "australia": "Australia",
    "canada": "Canada",
    "ca": "Canada",
    "new zealand": "New Zealand",
    "nz": "New Zealand",
}


def normalize_country(country: Optional[str]) -> Optional[str]:
    if country is None:
        return None

    normalized = " ".join(country.strip().split())
    if not normalized:
        return None

    normalized_key = normalized.lower()
    return _COUNTRY_LOOKUP.get(normalized_key) or _COUNTRY_ALIASES.get(normalized_key)


def normalize_school_level(country: Optional[str], school_level: str) -> str:
    normalized_country = normalize_country(country)
    if not normalized_country:
        allowed = ", ".join(SCHOOLING_CONFIGS)
        raise ValueError(f"Country must be one of: {allowed}")

    config = SCHOOLING_CONFIGS[normalized_country]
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
        raise ValueError(
            f"{normalized_country} school level must use {config.term} "
            f"{config.min_level}-{config.max_level}"
        )

    term = match.group(1).capitalize()
    level = int(match.group(2))
    end_level = int(match.group(3)) if match.group(3) else None
    if level < config.min_level or level > config.max_level:
        raise ValueError(
            f"{normalized_country} school level must be {config.term} "
            f"{config.min_level}-{config.max_level}"
        )

    # Preserve optional parenthetical label, e.g. "(Cadets)" from "Grade 4 (Cadets)"
    paren_match = re.search(r"\(.*?\)", normalized_level)
    suffix = f" {paren_match.group(0)}" if paren_match else ""

    if end_level is not None:
        if end_level < level or end_level > config.max_level:
            raise ValueError(
                f"{normalized_country} school level must be {config.term} "
                f"{config.min_level}-{config.max_level}"
            )
        return f"{term} {level}–{end_level}{suffix}"

    return f"{term} {level}{suffix}"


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
