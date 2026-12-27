"""HTML/JSON parsers for Vinted.pt /catalog and /items/<id> pages."""

from __future__ import annotations

import json
import math
import re
from typing import Any
from urllib.parse import urlparse

from vinted_sniper.core.models import Listing, ListingDetail

BASE_URL = "https://www.vinted.pt"
ITEMS_MARKER = '\\"items\\":{\\"items\\":'

_RE_BRAND = re.compile(r"(?:brand|marca|marque)\s*:\s*([^,]+)", re.IGNORECASE)
_RE_SIZE = re.compile(r"(?:size|tamanho|taille|talla|taglia)\s*:\s*([^,]+)", re.IGNORECASE)
_RE_CONDITION = re.compile(
    r"(?:condition|estado|état|etat|condizione)\s*:\s*([^,]+)", re.IGNORECASE
)
_RE_LD_JSON = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)

_RE_FEEDBACK_COUNT = re.compile(r'"feedback_count":(\d+)')
_RE_FEEDBACK_REP = re.compile(r'"feedback_reputation":([0-9]+(?:\.[0-9]+)?)')
_RE_SELLER_BLOCK = re.compile(
    r'"business":(true|false),"feedback_count":(\d+),"feedback_reputation":([0-9]+(?:\.[0-9]+)?)'
    r'.{0,600}?"name":"([^"]{1,80})".{0,400}?"photo":(null|\{)',
    re.DOTALL,
)
_RE_ITEM_FLAGS = re.compile(
    r'"can_buy":(true|false).{0,400}?"is_hidden":(true|false),"is_reserved":(true|false)',
    re.DOTALL,
)
_RE_CAN_BUY = re.compile(r'"can_buy":(true|false)')
_RE_IS_RESERVED = re.compile(r'"is_reserved":(true|false)')
_RE_IS_HIDDEN = re.compile(r'"is_hidden":(true|false)')
_RE_THOUSANDS_DOT = re.compile(r"^\d{1,3}(?:\.\d{3})+$")
_RE_THOUSANDS_COMMA = re.compile(r"^\d{1,3}(?:,\d{3})+$")


def parse_price(raw: Any) -> float | None:
    """Parse a Vinted price field (dict with `amount`, float, int, or localized string)."""
    if isinstance(raw, dict):
        raw = raw.get("amount")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None

    cleaned = str(raw).replace("€", "").replace("\xa0", "").replace(" ", "").strip()
    if not cleaned:
        return None

    if "," in cleaned and "." in cleaned:
        # Whichever appears last is the decimal separator; the other is thousands grouping.
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        if _RE_THOUSANDS_COMMA.match(cleaned):
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(",", ".")
    elif "." in cleaned and _RE_THOUSANDS_DOT.match(cleaned):
        cleaned = cleaned.replace(".", "")

    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def extract_catalog_raw_items(html: str) -> list[dict[str, Any]]:
    """Extract the embedded Next.js catalog items array from `/catalog` HTML."""
    if not html:
        return []
    idx = html.find(ITEMS_MARKER)
    if idx < 0:
        return []
    idx += len(ITEMS_MARKER)
    decoder = json.JSONDecoder()

    # Bound to the enclosing </script> tag first to avoid multi-MB transient copies.
    script_end = html.find("</script>", idx)
    windows: list[int] = []
    if script_end > idx:
        windows.append(script_end - idx)
    for w in (600_000, 2_000_000, 5_000_000):
        if w not in windows:
            windows.append(w)

    for window in windows:
        segment = html[idx : idx + window].replace('\\"', '"').replace("\\\\", "\\")
        try:
            items, _ = decoder.raw_decode(segment)
            return items if isinstance(items, list) else []
        except json.JSONDecodeError:
            continue
    return []


def _parse_second_line(second_line: str | None) -> tuple[str | None, str | None]:
    """Fallback parser for itemBox.secondLine (e.g. '41 · New with tags' or 'Very good')."""
    if not second_line or not isinstance(second_line, str):
        return None, None
    parts = [part.strip() for part in second_line.split("·") if part.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return None, parts[0]
    return None, None


def normalize_catalog_entry(entry: dict[str, Any]) -> Listing | None:
    """Convert a single raw `/catalog` JSON entry into a typed `Listing`."""
    product = entry.get("productItem")
    if not isinstance(product, dict):
        return None
    item_id_raw = product.get("id")
    if item_id_raw is None:
        return None

    price = parse_price(product.get("price"))
    if price is None or price <= 0:
        return None
    total_price = parse_price(product.get("totalItemPrice"))
    if total_price is None or total_price < price:
        total_price = price

    price_dict = product.get("price") if isinstance(product.get("price"), dict) else {}
    currency = str(price_dict.get("currencyCode") or "EUR")

    box = product.get("itemBox") if isinstance(product.get("itemBox"), dict) else {}
    label = str(box.get("accessibilityLabel") or "")

    brand_match = _RE_BRAND.search(label)
    size_match = _RE_SIZE.search(label)
    cond_match = _RE_CONDITION.search(label)

    fallback_size, fallback_cond = _parse_second_line(box.get("secondLine"))
    brand = (brand_match.group(1).strip() if brand_match else None) or (
        str(box["firstLine"]).strip() if box.get("firstLine") else None
    )
    size = (size_match.group(1).strip() if size_match else None) or fallback_size
    condition = (cond_match.group(1).strip() if cond_match else None) or fallback_cond

    photos = product.get("photos") or []
    first_photo = photos[0] if photos and isinstance(photos[0], dict) else {}
    photo_url = first_photo.get("url") or product.get("thumbnailUrl")

    raw_url = str(product.get("url") or "").strip()
    if not raw_url:
        return None
    if raw_url.startswith("http"):
        host = (urlparse(raw_url).hostname or "").lower()
        if not (host == "vinted.pt" or host.endswith(".vinted.pt")):
            return None
        url = raw_url
    else:
        url = f"{BASE_URL}{raw_url}"

    user = product.get("user") if isinstance(product.get("user"), dict) else {}
    seller_id = str(user["id"]) if user.get("id") is not None else None

    try:
        fav_count = int(product.get("favouriteCount") or 0)
    except (TypeError, ValueError):
        fav_count = 0

    return Listing(
        item_id=str(item_id_raw),
        title=str(product.get("title") or "").strip(),
        url=url,
        price=round(price, 2),
        total_price=round(total_price, 2),
        currency=currency,
        brand=brand,
        size=size,
        condition=condition,
        photo_url=str(photo_url) if photo_url else None,
        is_promoted=bool(product.get("isPromoted", False)),
        favourite_count=fav_count,
        seller_id=seller_id,
        is_business=bool(user.get("isBusiness", False)),
    )


def parse_catalog_html(html: str, limit: int | None = None) -> list[Listing]:
    """Parse `/catalog` HTML into a list of normalized `Listing` instances."""
    raw_items = extract_catalog_raw_items(html)
    listings: list[Listing] = []
    seen_ids: set[str] = set()
    for entry in raw_items:
        listing = normalize_catalog_entry(entry)
        if listing is None or listing.item_id in seen_ids:
            continue
        seen_ids.add(listing.item_id)
        listings.append(listing)
        if limit is not None and len(listings) >= limit:
            break
    return listings


def _extract_product_ld_json(html: str) -> dict[str, Any]:
    """Extract the Schema.org Product JSON-LD block from an item detail page."""
    for match in _RE_LD_JSON.finditer(html):
        raw_block = match.group(1)
        try:
            payload = json.loads(raw_block.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("@type") == "Product":
            return payload
        if isinstance(payload, list):
            for obj in payload:
                if isinstance(obj, dict) and obj.get("@type") == "Product":
                    return obj
    return {}


def _extract_anchored_window(
    html: str,
    anchor_tokens: tuple[str, ...],
    *,
    item_id: str | None = None,
    before: int = 2000,
    after: int = 4000,
) -> str:
    """Return an unescaped bounded window around the first matching anchor token."""
    search_start = 0
    if item_id:
        # Prefer occurrences near the target item_id when Next.js includes recommended items.
        id_patterns = (
            f'\\"item_id\\":\\"{item_id}\\"',
            f'"item_id":"{item_id}"',
            f'\\"id\\":{item_id},',
            f'"id":{item_id},',
        )
        for pat in id_patterns:
            pos = html.find(pat)
            while pos >= 0:
                window_start = max(0, pos - 4000)
                window_end = min(len(html), pos + 6000)
                chunk = html[window_start:window_end]
                if any(tok in chunk for tok in anchor_tokens):
                    return chunk.replace('\\"', '"')
                pos = html.find(pat, pos + len(pat))

    for tok in anchor_tokens:
        pos = html.find(tok, search_start)
        if pos >= 0:
            start = max(0, pos - before)
            end = min(len(html), pos + after)
            return html[start:end].replace('\\"', '"')
    return ""


def parse_item_detail_html(item_id: str, html: str) -> ListingDetail:
    """Parse Vinted `/items/<id>` HTML into a typed `ListingDetail`."""
    if not html:
        return ListingDetail(item_id=str(item_id), parsed_ok=False)

    ld = _extract_product_ld_json(html)
    description = str(ld.get("description") or "").strip()

    brand_obj = ld.get("brand")
    brand = (
        str(brand_obj.get("name")).strip()
        if isinstance(brand_obj, dict) and brand_obj.get("name")
        else None
    )

    offers = ld.get("offers") if isinstance(ld.get("offers"), dict) else {}
    condition = str(offers.get("itemCondition")) if offers.get("itemCondition") else None
    availability = str(offers.get("availability")) if offers.get("availability") else None
    category = str(ld.get("category")) if ld.get("category") else None
    color = str(ld.get("color")) if ld.get("color") else None

    seller_window = _extract_anchored_window(
        html,
        ('\\\"feedback_count\\\":', '"feedback_count":'),
        item_id=str(item_id),
        before=1000,
        after=3000,
    )
    flags_window = _extract_anchored_window(
        html,
        ('\\\"can_buy\\\":', '"can_buy":', '\\\"is_reserved\\\":', '"is_reserved":'),
        item_id=str(item_id),
        before=1000,
        after=2000,
    )

    seller_name: str | None = None
    seller_feedback_count: int | None = None
    seller_reputation: float | None = None
    seller_has_photo: bool | None = None
    seller_is_business = False

    if seller_window:
        seller_match = _RE_SELLER_BLOCK.search(seller_window)
        if seller_match:
            seller_is_business = seller_match.group(1) == "true"
            seller_feedback_count = int(seller_match.group(2))
            seller_reputation = float(seller_match.group(3))
            seller_name = seller_match.group(4)
            seller_has_photo = seller_match.group(5) == "{"
        else:
            fc_match = _RE_FEEDBACK_COUNT.search(seller_window)
            fr_match = _RE_FEEDBACK_REP.search(seller_window)
            if fc_match:
                seller_feedback_count = int(fc_match.group(1))
            if fr_match:
                seller_reputation = float(fr_match.group(1))

    can_buy = True
    is_reserved = False
    is_hidden = False
    found_flags = False

    if flags_window:
        flags_match = _RE_ITEM_FLAGS.search(flags_window)
        if flags_match:
            found_flags = True
            can_buy = flags_match.group(1) == "true"
            is_hidden = flags_match.group(2) == "true"
            is_reserved = flags_match.group(3) == "true"
        else:
            cb_match = _RE_CAN_BUY.search(flags_window)
            res_match = _RE_IS_RESERVED.search(flags_window)
            hid_match = _RE_IS_HIDDEN.search(flags_window)
            if cb_match:
                found_flags = True
                can_buy = cb_match.group(1) == "true"
            if res_match:
                found_flags = True
                is_reserved = res_match.group(1) == "true"
            if hid_match:
                found_flags = True
                is_hidden = hid_match.group(1) == "true"

    parsed_ok = bool(ld) or found_flags

    return ListingDetail(
        item_id=str(item_id),
        description=description,
        brand=brand,
        condition=condition,
        category=category,
        color=color,
        can_buy=can_buy,
        is_reserved=is_reserved,
        is_hidden=is_hidden,
        availability=availability,
        seller_name=seller_name,
        seller_feedback_count=seller_feedback_count,
        seller_reputation=seller_reputation,
        seller_has_photo=seller_has_photo,
        seller_is_business=seller_is_business,
        parsed_ok=parsed_ok,
    )
