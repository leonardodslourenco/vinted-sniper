"""Multilingual filters for titles/descriptions, size/condition matching, and RAM parsing."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from vinted_sniper.core.models import Listing, ListingDetail, TargetSKU

# Multilingual defect / broken / parts-only terms (PT, ES, FR, IT, EN, DE)
DEFECT_BLACKLIST: tuple[str, ...] = (
    "avariado",
    "avariada",
    "avaria",
    "para pecas",
    "defeito",
    "com defeito",
    "nao liga",
    "nao funciona",
    "nao da imagem",
    "sem sinal",
    "artefactos",
    "artifacts",
    "pinos tortos",
    "bent pins",
    "hs",
    "hors service",
    "casse",
    "cassee",
    "pour pieces",
    "ne s allume pas",
    "ne fonctionne pas",
    "roto",
    "rota",
    "no funciona",
    "no enciende",
    "para piezas",
    "rotura",
    "non funzionante",
    "rotto",
    "rotta",
    "per pezzi",
    "broken",
    "for parts",
    "not working",
    "faulty",
    "defective",
    "dead",
    "spares",
    "defekt",
    "bastler",
    "sola descolada",
    "descolado",
    "descolada",
    "rasgado",
    "rasgada",
    "ecra partido",
    "tela partida",
    "pantalla rota",
    "ecran casse",
)

# Empty-box / box-only listings (deliberately avoids matching plain "caixa" / "box")
EMPTY_BOX_BLACKLIST: tuple[str, ...] = (
    "caixa vazia",
    "so caixa",
    "apenas caixa",
    "somente caixa",
    "boite vide",
    "boite seule",
    "seulement boite",
    "caja vacia",
    "solo caja",
    "scatola vuota",
    "solo scatola",
    "empty box",
    "box only",
    "only box",
    "ovp",
    "nur ovp",
    "sem grafica",
    "sem gpu",
    "sem processador",
    "no gpu",
    "no cpu",
)

# Counterfeit / replica indicators
REPLICA_BLACKLIST: tuple[str, ...] = (
    "replica",
    "replicas",
    "rep",
    "reps",
    "fake",
    "falso",
    "falsa",
    "falsificado",
    "contrefacon",
    "imitation",
    "imitacao",
    "imitacion",
    "1:1",
    "ua batch",
    "ljr",
    "pk batch",
    "gx batch",
    "dhgate",
    "pandabuy",
    "hagobuy",
    "cnfans",
    "sugargoo",
)

# Non-sale / placeholder / WTB / trade listings
PLACEHOLDER_BLACKLIST: tuple[str, ...] = (
    "nao comprar",
    "nao compres",
    "no comprar",
    "ne pas acheter",
    "do not buy",
    "dont buy",
    "reservado para",
    "reserve pour",
    "reserved for",
    "procuro",
    "busco",
    "je cherche",
    "looking for",
    "wtb",
    "iso",
    "troco por",
    "aceito trocas apenas",
)

# RAM DDR4 SO-DIMM constants
RAM_BLACKLIST: tuple[str, ...] = (
    "ddr2",
    "ddr3",
    "ddr5",
    "desktop",
    "torre",
    "fixo",
    "udimm",
    "rdimm",
    "ecc",
    "server",
    "servidor",
)
RAM_SODIMM_TERMS: tuple[str, ...] = (
    "so-dimm",
    "sodimm",
    "so dimm",
    "portatil",
    "portable",
    "laptop",
    "notebook",
    "260-pin",
    "260 pin",
)
VALID_RAM_GB: frozenset[int] = frozenset({2, 4, 8, 16, 32, 64, 128})


def normalize_text(text: str | None) -> str:
    """Lowercase and strip diacritics for consistent multilingual regex matching."""
    raw = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return stripped.lower()


@lru_cache(maxsize=256)
def compile_terms(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    """Compile a tuple of terms with alphanumeric word boundaries."""
    if not terms:
        return None
    parts: list[str] = []
    for term in terms:
        norm = normalize_text(term).strip()
        if not norm:
            continue
        escaped = re.escape(norm).replace(r"\ ", r"\s+").replace(r"\-", r"[\s-]?")
        parts.append(escaped)
    if not parts:
        return None
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(parts) + r")(?![a-z0-9])")


_RE_DEFECT = compile_terms(DEFECT_BLACKLIST)
_RE_EMPTY_BOX = compile_terms(EMPTY_BOX_BLACKLIST)
_RE_REPLICA = compile_terms(REPLICA_BLACKLIST)
_RE_PLACEHOLDER = compile_terms(PLACEHOLDER_BLACKLIST)

_RE_RAM_BLACKLIST = compile_terms(RAM_BLACKLIST)
_RE_RAM_SODIMM = compile_terms(RAM_SODIMM_TERMS)
_RE_RAM_DDR4 = re.compile(r"(?<![a-z0-9])(?:ddr\s?4l?|pc4l?)(?![a-z0-9])")
_RE_RAM_KIT = re.compile(r"(?<![a-z0-9])(\d{1,2})\s*x\s*(\d{1,3})\s*(?:gb|go)?(?![a-z0-9])")
_RE_RAM_GB = re.compile(r"(?<![\d.,])(\d{1,3})\s*(?:gb|go)(?![a-z])")

_RE_SHOE_SIZE = re.compile(r"(?<!\d)(3[5-9]|4[0-9]|50)(?:[.,]([05])|\s*1/2)?(?!\d)")
_RE_CLOTHING_SIZE = re.compile(r"(?<![a-z0-9])(xxs|xs|s|m|l|xl|xxl|xxxl|2xl|3xl)(?![a-z0-9])")

CONDITION_MAP: dict[str, str] = {
    "new with tags": "new_with_tags",
    "novo com etiquetas": "new_with_tags",
    "neuf avec etiquette": "new_with_tags",
    "nuevo con etiquetas": "new_with_tags",
    "nuovo con cartellino": "new_with_tags",
    "newcondition": "new_with_tags",
    "new without tags": "new_without_tags",
    "novo sem etiquetas": "new_without_tags",
    "neuf sans etiquette": "new_without_tags",
    "nuevo sin etiquetas": "new_without_tags",
    "nuovo senza cartellino": "new_without_tags",
    "very good": "very_good",
    "muito bom": "very_good",
    "tres bon etat": "very_good",
    "muy bueno": "very_good",
    "ottime": "very_good",
    "good": "good",
    "bom": "good",
    "bon etat": "good",
    "bueno": "good",
    "buone": "good",
    "satisfactory": "satisfactory",
    "satisfatorio": "satisfactory",
    "satisfaisant": "satisfactory",
    "satisfactorio": "satisfactory",
    "discreto": "satisfactory",
}


@dataclass(frozen=True, slots=True)
class FilterResult:

    passed: bool
    reason: str | None = None
    extra_metrics: dict[str, Any] = field(default_factory=dict)


def normalize_size_token(raw: str | None) -> str | None:
    """Normalize clothing (XS-3XL, e.g. 'M / 38 / 10') or shoe (EU 35-50) sizes."""
    if not raw:
        return None
    norm = normalize_text(raw).strip()
    clothing = _RE_CLOTHING_SIZE.search(norm)
    if clothing:
        token = clothing.group(1)
        if token == "2xl":
            return "xxl"
        if token == "3xl":
            return "xxxl"
        return token
    shoe = _RE_SHOE_SIZE.search(norm)
    if shoe:
        base = shoe.group(1)
        if shoe.group(2) == "5" or "1/2" in shoe.group(0):
            return f"{base}.5"
        return base
    return norm or None


_CANONICAL_CONDITIONS: frozenset[str] = frozenset(CONDITION_MAP.values())
_CONDITION_ITEMS_BY_LEN: tuple[tuple[str, str], ...] = tuple(
    sorted(CONDITION_MAP.items(), key=lambda kv: len(kv[0]), reverse=True)
)


def normalize_condition(raw: str | None) -> str | None:
    """Map multilingual Vinted condition labels to canonical identifiers."""
    if not raw:
        return None
    norm = normalize_text(raw).strip()
    if norm in _CANONICAL_CONDITIONS:
        return norm
    if norm in CONDITION_MAP:
        return CONDITION_MAP[norm]
    for key, canonical in _CONDITION_ITEMS_BY_LEN:
        if key in norm:
            return canonical
    return None


def find_global_blacklist_hit(text: str) -> str | None:
    """Return the rejection reason if text triggers any global blacklist."""
    norm = normalize_text(text)
    if _RE_DEFECT and _RE_DEFECT.search(norm):
        return "defect_blacklist"
    if _RE_EMPTY_BOX and _RE_EMPTY_BOX.search(norm):
        return "empty_box_blacklist"
    if _RE_REPLICA and _RE_REPLICA.search(norm):
        return "replica_blacklist"
    if _RE_PLACEHOLDER and _RE_PLACEHOLDER.search(norm):
        return "placeholder_blacklist"
    return None


def matches_target_title(listing: Listing, target: TargetSKU) -> tuple[bool, str | None]:
    """Check whether a listing title (+ brand) matches a TargetSKU's inclusion/exclusion rules."""
    title_norm = normalize_text(listing.title)
    combined_norm = normalize_text(f"{listing.brand or ''} {listing.title}")

    for group in target.required_groups:
        pat = compile_terms(tuple(group))
        if pat and not pat.search(combined_norm):
            return False, f"missing_required_group:{'/'.join(group)}"

    if target.exclude_keywords:
        excl_pat = compile_terms(tuple(target.exclude_keywords))
        if excl_pat and excl_pat.search(title_norm):
            return False, "target_exclude_keyword"

    return True, None


def matches_size(listing: Listing, target: TargetSKU) -> bool:
    """Return True if target has no size restriction or listing matches an allowed size."""
    if not target.allowed_sizes:
        return True
    allowed = {normalize_size_token(s) for s in target.allowed_sizes}
    allowed.discard(None)
    if not allowed:
        return True

    candidate = normalize_size_token(listing.size)
    if candidate is None:
        candidate = normalize_size_token(listing.title)
    return candidate in allowed


def matches_condition(
    condition_raw: str | None, target: TargetSKU
) -> bool:
    """Return True if target has no condition restriction or listing condition is allowed."""
    if not target.allowed_conditions:
        return True
    allowed = {
        normalize_condition(c) or normalize_text(c) for c in target.allowed_conditions
    }
    cond = normalize_condition(condition_raw)
    if cond is None:
        return True  # Do not drop if condition wasn't provided by Vinted
    return cond in allowed


def extract_ram_capacity_gb(title_norm: str) -> int | None:
    """Extract total RAM capacity in GB (supports kits like 2x8GB and French 'Go')."""
    kit = _RE_RAM_KIT.search(title_norm)
    if kit:
        total = int(kit.group(1)) * int(kit.group(2))
        if total in VALID_RAM_GB:
            return total
    for match in _RE_RAM_GB.finditer(title_norm):
        val = int(match.group(1))
        if val in VALID_RAM_GB:
            return val
    return None


def evaluate_ram_ddr4_sodimm(
    listing: Listing,
    target: TargetSKU,
    *,
    for_calibration: bool = False,
) -> FilterResult:
    """Specialized filter + €/GB metric evaluator for DDR4 SO-DIMM laptop RAM."""
    title_norm = normalize_text(listing.title)
    if _RE_RAM_BLACKLIST and _RE_RAM_BLACKLIST.search(title_norm):
        return FilterResult(passed=False, reason="ram_blacklist")
    if not _RE_RAM_DDR4.search(title_norm):
        return FilterResult(passed=False, reason="missing_ddr4")

    gb = extract_ram_capacity_gb(title_norm)
    sodimm_confirmed = bool(_RE_RAM_SODIMM and _RE_RAM_SODIMM.search(title_norm))
    eur_per_gb = round(listing.total_price / gb, 2) if gb else None

    if target.ram_min_gb is not None and (gb is None or gb < target.ram_min_gb):
        return FilterResult(passed=False, reason="ram_below_min_gb")

    if (
        not for_calibration
        and target.ram_max_eur_per_gb is not None
        and eur_per_gb is not None
        and eur_per_gb > target.ram_max_eur_per_gb
    ):
        return FilterResult(passed=False, reason="ram_above_max_eur_per_gb")

    return FilterResult(
        passed=True,
        extra_metrics={
            "capacity_gb": gb,
            "eur_per_gb": eur_per_gb,
            "sodimm_confirmed": sodimm_confirmed,
        },
    )


def filter_listing_stage1(
    listing: Listing,
    target: TargetSKU,
    *,
    for_calibration: bool = False,
) -> FilterResult:
    """Fast Stage 1 filter applied on `/catalog` listings (title, size, condition, min price)."""
    if listing.price < target.min_price_eur:
        return FilterResult(passed=False, reason="below_min_price_floor")

    hit = find_global_blacklist_hit(listing.title)
    if hit is not None:
        return FilterResult(passed=False, reason=f"title_{hit}")

    matched, reason = matches_target_title(listing, target)
    if not matched:
        return FilterResult(passed=False, reason=reason)

    if not matches_size(listing, target):
        return FilterResult(passed=False, reason="size_not_liquid")

    if not matches_condition(listing.condition, target):
        return FilterResult(passed=False, reason="condition_not_allowed")

    if target.special_evaluator == "ram_ddr4_sodimm":
        return evaluate_ram_ddr4_sodimm(listing, target, for_calibration=for_calibration)

    return FilterResult(passed=True)


def filter_listing_stage2(detail: ListingDetail, target: TargetSKU) -> FilterResult:
    """Verify-first Stage 2 filter applied on `/items/<id>` detail page."""
    if not detail.can_buy:
        return FilterResult(passed=False, reason="cannot_buy")
    if detail.is_reserved:
        return FilterResult(passed=False, reason="item_reserved")
    if detail.is_hidden:
        return FilterResult(passed=False, reason="item_hidden")
    if detail.availability and normalize_text(detail.availability) == "outofstock":
        return FilterResult(passed=False, reason="out_of_stock")

    if detail.description:
        hit = find_global_blacklist_hit(detail.description)
        if hit is not None:
            return FilterResult(passed=False, reason=f"description_{hit}")

    if detail.condition and not matches_condition(detail.condition, target):
        return FilterResult(passed=False, reason="detail_condition_not_allowed")

    return FilterResult(passed=True)
