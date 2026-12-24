"""Cottage catalog (data/cottages.json): types, descriptions, photos, rules."""
import json
from functools import lru_cache
from pathlib import Path

CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "cottages.json"
PHOTOS_PER_MESSAGE = 4


@lru_cache
def load() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def types() -> dict[str, dict]:
    return {t["type"]: t for t in load()["types"]}


def type_of_unit(unit: str) -> dict | None:
    for t in load()["types"]:
        if unit in t["units"]:
            return t
    return None


def photos(type_key: str) -> list[str]:
    t = types().get(type_key)
    return t["photos"][:PHOTOS_PER_MESSAGE] if t else []


def prompt_section() -> str:
    """Catalog as text for the system prompt (static -> cacheable)."""
    lines = []
    for t in load()["types"]:
        numbers = ", ".join(u for u in t["units"])
        lines.append(f"### type={t['type']} — {t['name_ua']} (units: {numbers}; max guests per unit: {t['max_guests']};"
                     f" location: {t['location']})")
        lines.append(f"Ready answer: {t['answer']}")
        lines.append(f"Beds: {t['beds']}")
        lines.append(f"About: {t['about']}")
        lines.append("Included: " + "; ".join(t["included"]))
        if t.get("extra"):
            lines.append("For extra payment: " + "; ".join(t["extra"]))
        if t.get("on_request"):
            lines.append("On request: " + "; ".join(t["on_request"]))
        lines.append(f"Area (say ONLY if the guest asks about size/area): {t['area_only_if_asked']}")
        lines.append(f"Photos available: {len(t['photos'])}")
        lines.append("")
    lines.append("### Resort rules (JSON). Never mix the two locations.")
    lines.append(json.dumps(load()["rules"], ensure_ascii=False, indent=0))
    return "\n".join(lines)
