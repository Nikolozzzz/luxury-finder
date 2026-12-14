"""Parsers against page shapes seen on the live sites (data here is synthetic)."""
import json

import pytest

from app.marketplaces.base import MarketplaceError
from app.marketplaces.mercari import MercariClient, parse_search_json
from app.marketplaces.yahoo_auctions import YahooAuctionsClient, looks_blocked, parse_search_html


def yahoo_html(items):
    data = {"props": {"pageProps": {"initialState": {"search": {"items": {"listing": {"items": items}}}}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


def test_yahoo_parse():
    html = yahoo_html([{
        "auctionId": "x123", "title": "ルイヴィトン ナイル", "price": 10565, "buyNowPrice": 20000,
        "isFixedPrice": False, "imageUrl": "https://img/1.jpg", "itemCondition": "USED20",
        "startTime": "2026-12-11T18:11:04+09:00", "endTime": "2026-12-15T17:17:54+09:00", "bidCount": 10,
        "categoryPath": [{"id": 2084048638, "name": "ルイ・ヴィトン"}, {"id": 2084024197, "name": "かばん、バッグ"}],
        "category": {"id": 2084024265, "name": "その他"},
    }])
    [l] = parse_search_html(html)
    assert l.external_id == "x123"
    assert l.url == "https://auctions.yahoo.co.jp/jp/auction/x123"
    assert l.price == 10565 and l.buy_now == 20000 and l.is_auction
    assert l.published_at.isoformat() == "2026-12-11T09:11:04"  # stored as UTC
    assert "目立った傷や汚れなし" in l.condition
    assert "2084024197" in l.category_ids and "かばん、バッグ" in l.category_names
    assert l.ends_at.isoformat() == "2026-12-15T08:17:54" and l.bid_count == 10


def test_yahoo_full_size_image():
    from app.marketplaces.yahoo_auctions import full_size_image
    proxied = "https://auc-pctr.c.yimg.jp/i/auctions.c.yimg.jp/images.auctions.yahoo.co.jp/image/a/b.jpg?w=300&h=300"
    assert full_size_image(proxied) == "https://auctions.c.yimg.jp/images.auctions.yahoo.co.jp/image/a/b.jpg"
    assert full_size_image("https://other/x.jpg") == "https://other/x.jpg"


def test_yahoo_layout_change_is_an_error():
    with pytest.raises(MarketplaceError):
        parse_search_html("<html>nothing</html>")


def test_yahoo_block_detection():
    assert looks_blocked(429, "")
    assert looks_blocked(200, "<html>captcha</html>")
    assert not looks_blocked(200, "<html>ok</html>")


def test_yahoo_urls():
    c = YahooAuctionsClient("ua", 5, None, sort_newest=False)
    assert "s1=" not in c.build_url("x") and "n=100" in c.build_url("x")
    c2 = YahooAuctionsClient("ua", 5, None, sort_newest=True)
    assert "s1=new" in c2.build_url("x")
    ending = c2.build_url("x", ending=True, offset=201)
    assert "s1=end" in ending and "o1=a" in ending and "b=201" in ending


def test_mercari_parse():
    data = {"items": [
        {"id": "m111", "name": "LONGINES 腕時計", "price": "9500", "created": "1796981207",
         "itemType": "ITEM_TYPE_MERCARI", "itemConditionId": "4", "status": "ITEM_STATUS_ON_SALE",
         "itemBrand": {"name": "LONGINES"}, "categoryId": "1482", "thumbnails": ["https://t/1.webp"]},
        {"id": "2Jabc", "name": "ロンジン 時計", "price": "38000", "created": "1796979805",
         "itemType": "ITEM_TYPE_BEYOND", "photos": [{"uri": "https://p/2.jpg"}]},
        {"id": "m222", "name": "sold one", "price": "1", "status": "ITEM_STATUS_SOLD_OUT"},
    ]}
    a, b = parse_search_json(data)
    assert a.url == "https://jp.mercari.com/item/m111"
    assert a.image_url.endswith("/orig/photos/m111_1.jpg")
    assert a.price == 9500 and a.brand_hint == "LONGINES" and "やや傷" in a.condition
    assert b.url == "https://jp.mercari.com/shops/product/2Jabc" and b.image_url == "https://p/2.jpg"


def test_mercari_url():
    url = MercariClient("ua", 5, ("20", "34", "255")).build_url("ルイヴィトン")
    assert "sort=created_time" in url and "order=desc" in url and "category_id=20,34,255" in url
