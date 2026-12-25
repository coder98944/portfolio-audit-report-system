"""Reusable transformation of supplied reporting metadata."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping

METADATA_TRANSFORMATION_ID = "audit_system.reporting-metadata.normalize/1"


def normalize_reporting_metadata(metadata: Mapping[str, object] | None) -> dict[str, str]:
    """Coerce and normalize metadata exactly once, without presentation escaping."""

    if not metadata:
        return {}
    effective: dict[str, str] = {}
    for key, raw_value in metadata.items():
        value = "" if raw_value is None else str(raw_value).strip()
        if value:
            effective[normalize_metadata_key(key)] = value
    return effective


def normalize_metadata_key(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value).strip().lower())
    return "".join(character for character in text if not unicodedata.combining(character))
