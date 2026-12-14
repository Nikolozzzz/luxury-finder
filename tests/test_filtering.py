from app.services.filtering import ListingFilter, extract_models, normalize
from tests.conftest import raw


def check(cfg, title, brand=None, **kw):
    return ListingFilter(cfg).check(raw(title=title, **kw), brand)


def test_brands_in_japanese_and_english(brands_config):
    assert check(brands_config, "LOUIS VUITTON ネヴァーフル トートバッグ").brand_key == "louis_vuitton"
    assert check(brands_config, "ルイ・ヴィトン モノグラム ショルダーバッグ").brand_key == "louis_vuitton"
    assert check(brands_config, "シャネル マトラッセ チェーンショルダー").brand_key == "chanel"
    assert check(brands_config, "グッチ GGマーモント ショルダーバッグ").brand_key == "gucci"
    assert check(brands_config, "HERMÈS バーキン30 トゴ").brand_key == "hermes"
    assert check(brands_config, "エルメス ケリー28 ハンドバッグ").accepted


def test_full_width_names(brands_config):
    assert check(brands_config, "ＣＨＡＮＥＬ サングラス ココマーク").accepted


def test_product_from_title(brands_config):
    assert check(brands_config, "シャネル サングラス ココマーク").product == "sunglasses"
    assert check(brands_config, "GUCCI メガネ フレーム 度なし").product == "sunglasses"
    assert check(brands_config, "グッチ ジャッキー ハンドバッグ").product == "bags"


def test_product_from_mercari_category(brands_config):
    # no product word in the title, the category decides
    assert check(brands_config, "LOUIS VUITTON アルマBB エピ", cats=["208"]).product == "bags"
    assert check(brands_config, "CHANEL 4320 ブラック", cats=["255"]).product == "sunglasses"


def test_product_from_yahoo_category_path(brands_config):
    r = check(brands_config, "ルイヴィトン モノグラム M45244", names=["ルイ・ヴィトン", "かばん、バッグ", "その他"])
    assert r.accepted and r.product == "bags"


def test_other_products_are_dropped(brands_config):
    for t in ["ルイヴィトン 長財布 モノグラム", "シャネル マフラー カシミヤ", "GUCCI スニーカー 26cm",
              "エルメス スカーフ カレ90"]:
        assert not check(brands_config, t).accepted, t


def test_wallets_and_accessories_inside_bag_titles_are_dropped(brands_config):
    for t in ["ルイヴィトン ジッピーウォレット バッグ型", "シャネル バッグチャーム", "ルイヴィトン ショッパー 紙袋 バッグ",
              "エルメス バッグ 保存袋のみ", "シャネル メガネケース サングラス", "グッチ サングラスケース"]:
        r = check(brands_config, t)
        assert not r.accepted and r.reason.startswith("excluded"), t


def test_bag_models_with_tricky_words_are_kept(brands_config):
    assert check(brands_config, "シャネル キャビアスキン チェーンウォレット").accepted
    assert check(brands_config, "LOUIS VUITTON ショッパー トート MM サフラン").accepted  # a real LV model
    assert not check(brands_config, "ルイヴィトン ショッパーのみ 紙袋").accepted


def test_copies_and_junk_are_dropped(brands_config):
    for t in ["バーキン風 バッグ エルメス", "シャネル風 チェーンバッグ", "ルイヴィトン ジャンク ボストンバッグ",
              "ルイヴィトン スーパーコピー バッグ"]:
        assert not check(brands_config, t).accepted, t


def test_brand_from_marketplace_field(brands_config):
    assert check(brands_config, "ショルダーバッグ ブラウン", brand_hint="LOUIS VUITTON").accepted


def test_word_boundary_for_latin_names(brands_config):
    assert not check(brands_config, "Chanelle bag").accepted


def test_model_extraction(brands_config):
    lv = brands_config.brands["louis_vuitton"]
    assert "M45244" in extract_models("ルイヴィトン ナイル M45244 ショルダーバッグ", lv)
    assert extract_models("シャネル バッグ 25cm") == []


def test_normalize():
    assert normalize("  ＧＵＣＣＩ　グッチ ") == "gucci グッチ"


def test_price_range(brands_config):
    from dataclasses import replace
    cfg = replace(brands_config, price_min_jpy=1, price_max_jpy=70000)
    assert check(cfg, "グッチ ジャッキー ハンドバッグ", price=1).accepted
    assert check(cfg, "グッチ ジャッキー ハンドバッグ", price=70000).accepted
    assert check(cfg, "グッチ ジャッキー ハンドバッグ", price=70001).reason == "price above ¥70,000"
    assert check(cfg, "グッチ ジャッキー ハンドバッグ", price=0).reason == "price below ¥1"
    # other currencies (Xianyu CNY) are not checked against a JPY range
    assert check(cfg, "グッチ ジャッキー ハンドバッグ", price=90000, currency="CNY").accepted


def test_accessories_sold_alone_are_dropped(brands_config):
    for t in ["GUCCI ◇USED◇ポーチのBOXのみ", "ルイヴィトン ネームタグ ポワニエ 旅行かばん 名札",
              "HERMES バッグ用 レインカバー", "CHANEL ミニ香水 トワレ ポーチ"]:
        assert not check(brands_config, t).accepted, t
    assert check(brands_config, "ルイヴィトン ナイル ショルダーバッグ 保存袋付き").accepted
