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
    "bios locked",
    "bios bloqueada",
    "bios password",
    "mdm",
    "computrace",
    "icloud locked",
    "nao carrega",
    "not charging",
    "no carga",
    "ne charge pas",
    "black screen",
    "ecra preto",
    "pantalla negra",
    "ecran noir",
    "no boot",
    "nao arranca",
    "gpu only",
    "motherboard only",
    "so motherboard",
)

# Empty-box / box-only listings (deliberately avoids matching plain "caixa" / "box" / "mit OVP")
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
    "nur ovp",
    "ohne inhalt",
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
    "don t buy",
    "reservado para",
    "reserve pour",
    "reserved for",
    "procuro",
    "busco",
    "je cherche",
    "looking for",
    "wtb",
    "in search of",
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


_APOSTROPHE_TRANS = str.maketrans({"'": " ", "\u2019": " ", "\u2018": " ", "`": " "})


def normalize_text(text: str | None) -> str:
    """Lowercase, normalize apostrophes, and strip diacritics for multilingual matching."""
    if not text:
        return ""
    if text.isascii():
        return text.translate(_APOSTROPHE_TRANS).lower()
    raw = unicodedata.normalize("NFKD", text.translate(_APOSTROPHE_TRANS))
    stripped = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return stripped.lower()


@lru_cache(maxsize=512)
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
_RE_NEGATION_PREFIX = re.compile(
    r"(?<![a-z0-9])(?:sem|sin|sans|senza|no|not|without|ohne|aucun|aucune|nenhum|nenhuma|ningun|ninguna|zero|0)(?:\s+(?:qualquer|any))?\s+$"
)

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
    "neu mit etikett": "new_with_tags",
    "newcondition": "new_with_tags",
    "new without tags": "new_without_tags",
    "novo sem etiquetas": "new_without_tags",
    "neuf sans etiquette": "new_without_tags",
    "nuevo sin etiquetas": "new_without_tags",
    "nuovo senza cartellino": "new_without_tags",
    "neu ohne etikett": "new_without_tags",
    "very good": "very_good",
    "muito bom": "very_good",
    "tres bon etat": "very_good",
    "muy bueno": "very_good",
    "ottime": "very_good",
    "sehr gut": "very_good",
    "good": "good",
    "bom": "good",
    "bon etat": "good",
    "bueno": "good",
    "buone": "good",
    "gut": "good",
    "usedcondition": "good",
    "satisfactory": "satisfactory",
    "satisfatorio": "satisfactory",
    "satisfaisant": "satisfactory",
    "satisfactorio": "satisfactory",
    "discreto": "satisfactory",
    "zufriedenstellend": "satisfactory",
}


@dataclass(frozen=True, slots=True)
class FilterResult:

    passed: bool
    reason: str | None = None
    extra_metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _CompiledTargetMatcher:
    required_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    exclude_pattern: re.Pattern[str] | None
    description_exclude_pattern: re.Pattern[str] | None
    allowed_sizes: frozenset[str]
    prefer_shoe_sizes: bool
    allowed_conditions: frozenset[str]


_RE_NUMERIC_SHOE = re.compile(r"^\d{2}(?:\.5)?$")


def normalize_size_token(raw: str | None, *, prefer_shoe: bool = False) -> str | None:
    """Normalize clothing (XS-3XL, e.g. 'M / 38 / 10') or shoe (EU 35-50) sizes."""
    if not raw:
        return None
    norm = normalize_text(raw).strip()

    def _match_shoe() -> str | None:
        shoe = _RE_SHOE_SIZE.search(norm)
        if not shoe:
            return None
        base = shoe.group(1)
        if shoe.group(2) == "5" or "1/2" in shoe.group(0):
            return f"{base}.5"
        return base

    def _match_clothing() -> str | None:
        clothing = _RE_CLOTHING_SIZE.search(norm)
        if not clothing:
            return None
        token = clothing.group(1)
        if token == "2xl":
            return "xxl"
        if token == "3xl":
            return "xxxl"
        return token

    if prefer_shoe:
        return _match_shoe() or _match_clothing() or norm or None
    return _match_clothing() or _match_shoe() or norm or None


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


@lru_cache(maxsize=128)
def _compile_target_matcher(
    required_groups: tuple[tuple[str, ...], ...],
    exclude_keywords: tuple[str, ...],
    description_exclude_keywords: tuple[str, ...],
    allowed_sizes: tuple[str, ...],
    allowed_conditions: tuple[str, ...],
) -> _CompiledTargetMatcher:
    req_patterns: list[tuple[str, re.Pattern[str]]] = []
    for group in required_groups:
        pat = compile_terms(group)
        if pat is not None:
            req_patterns.append(("/".join(group), pat))

    norm_sizes = frozenset(
        tok for tok in (normalize_size_token(s) for s in allowed_sizes) if tok is not None
    )
    prefer_shoe = bool(norm_sizes) and all(_RE_NUMERIC_SHOE.match(s) for s in norm_sizes)
    norm_conds = frozenset(
        normalize_condition(c) or normalize_text(c) for c in allowed_conditions if c.strip()
    )
    return _CompiledTargetMatcher(
        required_patterns=tuple(req_patterns),
        exclude_pattern=compile_terms(exclude_keywords),
        description_exclude_pattern=compile_terms(description_exclude_keywords),
        allowed_sizes=norm_sizes,
        prefer_shoe_sizes=prefer_shoe,
        allowed_conditions=norm_conds,
    )


def _get_target_matcher(target: TargetSKU) -> _CompiledTargetMatcher:
    return _compile_target_matcher(
        tuple(tuple(g) for g in target.required_groups),
        tuple(target.exclude_keywords),
        tuple(target.description_exclude_keywords),
        tuple(target.allowed_sizes),
        tuple(target.allowed_conditions),
    )


def _has_non_negated_defect(norm: str) -> bool:
    if not _RE_DEFECT:
        return False
    for match in _RE_DEFECT.finditer(norm):
        prefix = norm[max(0, match.start() - 25) : match.start()]
        if _RE_NEGATION_PREFIX.search(prefix):
            continue
        return True
    return False


def find_global_blacklist_hit(text: str, *, normalized: bool = False) -> str | None:
    """Return the rejection reason if text triggers any global blacklist."""
    norm = text if normalized else normalize_text(text)
    if _has_non_negated_defect(norm):
        return "defect_blacklist"
    if _RE_EMPTY_BOX and _RE_EMPTY_BOX.search(norm):
        return "empty_box_blacklist"
    if _RE_REPLICA and _RE_REPLICA.search(norm):
        return "replica_blacklist"
    if _RE_PLACEHOLDER and _RE_PLACEHOLDER.search(norm):
        return "placeholder_blacklist"
    return None


def matches_target_title(
    listing: Listing,
    target: TargetSKU,
    *,
    title_norm: str | None = None,
    matcher: _CompiledTargetMatcher | None = None,
) -> tuple[bool, str | None]:
    """Check whether a listing title (+ brand) matches a TargetSKU's inclusion/exclusion rules."""
    compiled = matcher or _get_target_matcher(target)
    t_norm = title_norm if title_norm is not None else normalize_text(listing.title)
    brand_norm = normalize_text(listing.brand) if listing.brand else ""
    combined_norm = f"{brand_norm} {t_norm}" if brand_norm else t_norm

    for group_label, pat in compiled.required_patterns:
        if not pat.search(combined_norm):
            return False, f"missing_required_group:{group_label}"

    if compiled.exclude_pattern and compiled.exclude_pattern.search(t_norm):
        return False, "target_exclude_keyword"

    return True, None


def matches_size(
    listing: Listing,
    target: TargetSKU,
    *,
    matcher: _CompiledTargetMatcher | None = None,
) -> bool:
    """Return True if target has no size restriction or listing matches an allowed size."""
    compiled = matcher or _get_target_matcher(target)
    if not compiled.allowed_sizes:
        return True

    candidate = normalize_size_token(listing.size, prefer_shoe=compiled.prefer_shoe_sizes)
    if candidate is None:
        candidate = normalize_size_token(listing.title, prefer_shoe=compiled.prefer_shoe_sizes)
    return candidate in compiled.allowed_sizes


def matches_condition(
    condition_raw: str | None,
    target: TargetSKU,
    *,
    matcher: _CompiledTargetMatcher | None = None,
) -> bool:
    """Return True if target has no condition restriction or listing condition is allowed."""
    compiled = matcher or _get_target_matcher(target)
    if not compiled.allowed_conditions:
        return True
    cond = normalize_condition(condition_raw)
    if cond is None:
        return True  # Do not drop if condition wasn't provided by Vinted
    return cond in compiled.allowed_conditions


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
    title_norm: str | None = None,
) -> FilterResult:
    """Specialized filter + €/GB metric evaluator for DDR4 SO-DIMM laptop RAM."""
    t_norm = title_norm if title_norm is not None else normalize_text(listing.title)
    if _RE_RAM_BLACKLIST and _RE_RAM_BLACKLIST.search(t_norm):
        return FilterResult(passed=False, reason="ram_blacklist")
    if not _RE_RAM_DDR4.search(t_norm):
        return FilterResult(passed=False, reason="missing_ddr4")

    gb = extract_ram_capacity_gb(t_norm)
    sodimm_confirmed = bool(_RE_RAM_SODIMM and _RE_RAM_SODIMM.search(t_norm))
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
    if listing.currency and listing.currency.upper() != "EUR":
        return FilterResult(passed=False, reason="currency_not_eur")

    if listing.price < target.min_price_eur:
        return FilterResult(passed=False, reason="below_min_price_floor")

    title_norm = normalize_text(listing.title)
    hit = find_global_blacklist_hit(title_norm, normalized=True)
    if hit is not None:
        return FilterResult(passed=False, reason=f"title_{hit}")

    matcher = _get_target_matcher(target)
    matched, reason = matches_target_title(listing, target, title_norm=title_norm, matcher=matcher)
    if not matched:
        return FilterResult(passed=False, reason=reason)

    if not matches_size(listing, target, matcher=matcher):
        return FilterResult(passed=False, reason="size_not_liquid")

    if not matches_condition(listing.condition, target, matcher=matcher):
        return FilterResult(passed=False, reason="condition_not_allowed")

    if target.special_evaluator == "ram_ddr4_sodimm":
        return evaluate_ram_ddr4_sodimm(
            listing, target, for_calibration=for_calibration, title_norm=title_norm
        )

    return FilterResult(passed=True)


def filter_listing_stage2(detail: ListingDetail, target: TargetSKU) -> FilterResult:
    """Verify-first Stage 2 filter applied on `/items/<id>` detail page."""
    if not detail.parsed_ok:
        return FilterResult(passed=False, reason="detail_parse_failed")
    if not detail.can_buy:
        return FilterResult(passed=False, reason="cannot_buy")
    if detail.is_reserved:
        return FilterResult(passed=False, reason="item_reserved")
    if detail.is_hidden:
        return FilterResult(passed=False, reason="item_hidden")
    if detail.availability:
        avail_norm = normalize_text(detail.availability)
        if any(tok in avail_norm for tok in ("outofstock", "soldout", "discontinued")):
            return FilterResult(passed=False, reason="out_of_stock")

    matcher = _get_target_matcher(target)
    if detail.description:
        desc_norm = normalize_text(detail.description)
        hit = find_global_blacklist_hit(desc_norm, normalized=True)
        if hit is not None:
            return FilterResult(passed=False, reason=f"description_{hit}")
        if (
            matcher.description_exclude_pattern
            and matcher.description_exclude_pattern.search(desc_norm)
        ):
            return FilterResult(passed=False, reason="description_target_exclude")

    if detail.condition and not matches_condition(detail.condition, target, matcher=matcher):
        return FilterResult(passed=False, reason="detail_condition_not_allowed")

    return FilterResult(passed=True)
