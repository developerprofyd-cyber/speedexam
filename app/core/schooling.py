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
    match = re.fullmatch(
        rf"{config.term}\s+(\d+)(?:\s*\(.*\))?",
        school_level.strip(),
        flags=re.IGNORECASE,
    )

    if not match:
        raise ValueError(
            f"{normalized_country} school level must use {config.term} "
            f"{config.min_level}-{config.max_level}"
        )

    level = int(match.group(1))
    if level < config.min_level or level > config.max_level:
        raise ValueError(
            f"{normalized_country} school level must be {config.term} "
            f"{config.min_level}-{config.max_level}"
        )

    return f"{config.term} {level}"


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
