"""Unit tests for Vinted `/catalog` and `/items/<id>` HTML/JSON parsers."""

from __future__ import annotations

import json

from vinted_sniper.scraper.parser import (
    parse_catalog_html,
    parse_item_detail_html,
    parse_price,
)


def _wrap_catalog_html(items: list[dict]) -> str:
    payload = json.dumps(items, ensure_ascii=False).replace("\\", "\\\\").replace('"', '\\"')
    return f'<html><script>self.__next_f.push([1,"...\\"items\\":{{\\"items\\":{payload},\\"meta\\":{{}}}}..."])</script></html>'


def test_parse_price_variants() -> None:
    assert parse_price({"amount": "120.50", "currencyCode": "EUR"}) == 120.50
    assert parse_price("45,90 €") == 45.90
    assert parse_price("1.200,00 €") == 1200.0
    assert parse_price("1,200.50 €") == 1200.50
    assert parse_price("1.200 €") == 1200.0
    assert parse_price(80) == 80.0
    assert parse_price(None) is None
    assert parse_price(True) is None
    assert parse_price("nan") is None
    assert parse_price(float("inf")) is None
    assert parse_price("invalid") is None


def test_parse_catalog_html_handles_lowercase_labels_and_deduplicates() -> None:
    entry = {
        "productItem": {
            "id": 11260887701,
            "title": "New Balance 2002R gris fonces",
            "url": "/items/11260887701-new-balance-2002r",
            "price": {"amount": "60.00", "currencyCode": "EUR"},
            "totalItemPrice": {"amount": "63.70", "currencyCode": "EUR"},
            "isPromoted": False,
            "favouriteCount": 9,
            "photos": [{"url": "https://images1.vinted.net/item.webp"}],
            "user": {"id": 42, "isBusiness": False},
            "itemBox": {
                "firstLine": "New Balance",
                "secondLine": "42 · New with tags",
                "accessibilityLabel": "new balance 2002r, brand: New Balance, condition: New with tags, size: 42, 60.00 €, 63.70 €",
            },
        }
    }
    html = _wrap_catalog_html([entry, entry])
    listings = parse_catalog_html(html)
    assert len(listings) == 1
    item = listings[0]
    assert item.item_id == "11260887701"
    assert item.price == 60.00
    assert item.total_price == 63.70
    assert item.brand == "New Balance"
    assert item.size == "42"
    assert item.condition == "New with tags"
    assert item.url == "https://www.vinted.pt/items/11260887701-new-balance-2002r"
    assert item.photo_url == "https://images1.vinted.net/item.webp"


def test_parse_catalog_html_fallback_second_line() -> None:
    entry = {
        "productItem": {
            "id": 777,
            "title": "Salomon XT-6",
            "url": "/items/777-salomon-xt6",
            "price": {"amount": "90.00", "currencyCode": "EUR"},
            "totalItemPrice": {"amount": "95.20", "currencyCode": "EUR"},
            "itemBox": {
                "firstLine": "Salomon",
                "secondLine": "43 · Very good",
                "accessibilityLabel": "",
            },
        }
    }
    listings = parse_catalog_html(_wrap_catalog_html([entry]))
    assert len(listings) == 1
    assert listings[0].size == "43"
    assert listings[0].condition == "Very good"
    assert listings[0].brand == "Salomon"


def test_parse_item_detail_html_extracts_ld_json_and_seller_reputation() -> None:
    html = (
        '<html><head><script type="application/ld+json">'
        '{"@type":"Product","name":"Nvidia RTX 3060","description":"Usada apenas para gaming, envio em caixa AMD",'
        '"brand":{"@type":"Brand","name":"Gigabyte"},'
        '"offers":{"@type":"Offer","price":180,"availability":"InStock","itemCondition":"UsedCondition"},'
        '"category":"Graphics cards","color":"Black"}'
        "</script></head><body>"
        '{\\"can_buy\\":true,\\"is_hidden\\":false,\\"is_reserved\\":false}'
        '{\\"business\\":false,\\"feedback_count\\":96,\\"feedback_reputation\\":0.92,'
        '\\"item_id\\":\\"11260121065\\",\\"name\\":\\"jbonnm\\",\\"photo\\":{\\"id\\":\\"123\\"}}'
        "</body></html>"
    )
    detail = parse_item_detail_html("11260121065", html)
    assert detail.description == "Usada apenas para gaming, envio em caixa AMD"
    assert detail.brand == "Gigabyte"
    assert detail.availability == "InStock"
    assert detail.can_buy is True
    assert detail.is_reserved is False
    assert detail.seller_name == "jbonnm"
    assert detail.seller_feedback_count == 96
    assert detail.seller_reputation == 0.92
    assert detail.seller_stars == 4.6
    assert detail.seller_has_photo is True


def test_parse_item_detail_html_detects_reserved_and_no_photo() -> None:
    html = (
        '<html><body>'
        '{\\"can_buy\\":false,\\"is_hidden\\":false,\\"is_reserved\\":true}'
        '{\\"business\\":false,\\"feedback_count\\":0,\\"feedback_reputation\\":0.0,'
        '\\"name\\":\\"newuser123\\",\\"photo\\":null}'
        "</body></html>"
    )
    detail = parse_item_detail_html("555", html)
    assert detail.parsed_ok is True
    assert detail.can_buy is False
    assert detail.is_reserved is True
    assert detail.seller_feedback_count == 0
    assert detail.seller_has_photo is False


def test_parse_item_detail_html_marks_challenge_page_unparsed() -> None:
    html = "<html><head><title>Just a moment...</title></head><body>Checking browser</body></html>"
    detail = parse_item_detail_html("999", html)
    assert detail.parsed_ok is False


def test_parse_item_detail_html_anchors_to_target_item_over_recommended() -> None:
    html = (
        "<html><body>"
        '{\\"item_id\\":\\"111\\",\\"can_buy\\":false,\\"is_hidden\\":false,\\"is_reserved\\":true}'
        + ("x" * 7000)
        + '{\\"item_id\\":\\"222\\",\\"can_buy\\":true,\\"is_hidden\\":false,\\"is_reserved\\":false,'
        '\\"business\\":false,\\"feedback_count\\":25,\\"feedback_reputation\\":0.96,'
        '\\"name\\":\\"real_seller\\",\\"photo\\":{\\"id\\":\\"1\\"}}'
        "</body></html>"
    )
    detail = parse_item_detail_html("222", html)
    assert detail.parsed_ok is True
    assert detail.can_buy is True
    assert detail.is_reserved is False
    assert detail.seller_name == "real_seller"
    assert detail.seller_feedback_count == 25


def test_parse_catalog_html_drops_empty_url_and_bad_fav_count() -> None:
    bad_url_entry = {
        "productItem": {
            "id": 1,
            "title": "No URL item",
            "url": "",
            "price": {"amount": "100.00", "currencyCode": "EUR"},
        }
    }
    bad_fav_entry = {
        "productItem": {
            "id": 2,
            "title": "Valid item",
            "url": "/items/2",
            "price": {"amount": "100.00", "currencyCode": "EUR"},
            "favouriteCount": "N/A",
        }
    }
    listings = parse_catalog_html(_wrap_catalog_html([bad_url_entry, bad_fav_entry]))
    assert len(listings) == 1
    assert listings[0].item_id == "2"
    assert listings[0].favourite_count == 0
