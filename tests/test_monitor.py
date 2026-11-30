import io
import sqlite3
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from monitor import platforms, storage, worker, xhs_product, xhs_public, xianyu_product, xianyu_shop
from monitor.models import Reading


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        db_patch = patch.object(storage, "DB_FILE", Path(self.directory.name) / "test.db")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        storage.init()
        for module in (xhs_product, xianyu_product):
            live_product = patch.object(module, "read_product", side_effect=RuntimeError("测试默认关闭实时采集"))
            live_product.start()
            self.addCleanup(live_product.stop)
        self.slot = datetime(2026, 11, 22, 10, tzinfo=storage.CST)

    def target(self, platform, external_id):
        with storage.database() as db:
            identifier = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES (?,'product',?,'https://example.test/','Sample',?)""",
                (platform, external_id, storage.stamp(self.slot - timedelta(days=2))),
            ).lastrowid
            return dict(db.execute("SELECT * FROM targets WHERE id=?", (identifier,)).fetchone())

    def add(self, target, offset, **reading):
        slot = self.slot + timedelta(hours=offset)
        with storage.database() as db:
            storage.record(db, target, Reading(**reading), slot + timedelta(minutes=5), "scheduled", slot)

    def test_links_are_classified_and_notes_are_rejected(self):
        a = platforms.resolve("https://www.goofish.com/item?categoryId=0&id=1066323490724")
        b = platforms.resolve("https://www.xiaohongshu.com/goods-detail/664c48fb12abc123")
        self.assertEqual((a.platform, a.external_id), ("xianyu", "1066323490724"))
        self.assertEqual((b.platform, b.kind), ("xiaohongshu", "product"))
        with self.assertRaises(ValueError):
            platforms.resolve("https://www.xiaohongshu.com/discovery/item/664c48fb12abc123")
        with self.assertRaises(ValueError):
            platforms.resolve("https://127.0.0.1/item?id=12345")


    def test_xianyu_share_text_and_html_short_link(self):
        raw = r"https\://m.tb.cn/h.sample?tk=test" + chr(92)
        link, = platforms.links(raw)
        self.assertEqual(link, "https://m.tb.cn/h.sample?tk=test")
        page = b"""<script>
        var url = 'https://h5.m.goofish.com/item?itemId=12345&id=12345&tracking=test';
        </script>"""
        with patch.object(platforms, "open_once", return_value=io.BytesIO(page)):
            target = platforms.resolve(link)
        self.assertEqual(target.url, "https://www.goofish.com/item?id=12345")
        other = page.replace(b"h5.m.goofish.com", b"example.test")
        with patch.object(platforms, "open_once", return_value=io.BytesIO(other)):
            with self.assertRaises(ValueError):
                platforms.resolve(link)

    def test_import_keeps_resolved_identity_and_labels_share_title(self):
        from monitor.app import import_links
        from monitor.models import ImportLinks

        fish = "https://www.goofish.com/item?id=12345"
        book = "https://www.xiaohongshu.com/goods-detail/abcdef1234567890"
        text = f"【闲鱼】{fish} abc 「快来捡漏【示例商品甲】」\n【小红书】示例商品乙 😆 abc123 😆 {book}"
        rows = import_links(ImportLinks(text=text))["items"]
        self.assertEqual([(r["platform"], r["external_id"], r["title"], r["title_source"]) for r in rows], [
            ("xianyu", "12345", "示例商品甲", "share"),
            ("xiaohongshu", "abcdef1234567890", "示例商品乙", "share"),
        ])
        self.assertEqual(rows[0]["resolved_url"], fish)
        repeated, = import_links(ImportLinks(text=fish))["items"]
        self.assertEqual((repeated["status"], repeated["title"], repeated["title_source"]),
                         ("existing", "示例商品甲", "saved"))
        wrong, = import_links(ImportLinks(text=f"【小红书】错误标题 😆 abc123 😆 {fish.replace('12345','12346')}"))["items"]
        self.assertEqual((wrong["platform"], wrong["title_source"]), ("xianyu", "unavailable"))

    def test_import_modes_only_save_links_matching_the_selected_kind(self):
        from monitor.app import import_links
        from monitor.models import ImportLinks

        fish = "https://www.goofish.com/item?id=12345"
        book = "https://www.xiaohongshu.com/goods-detail/abcdef1234567890"
        shop = "https://www.goofish.com/personal?userId=56789"
        with patch.object(platforms, "target_configured", return_value=False):
            products = import_links(ImportLinks(text="\n".join([fish, book, shop]), kind="product"))["items"]
            self.assertEqual([item["status"] for item in products], ["created", "created", "rejected"])
            self.assertIn("添加店铺链接", products[-1]["reason"])
            with storage.database() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM targets WHERE kind='shop'").fetchone()[0], 0)
            shops = import_links(ImportLinks(text=shop + "\n" + fish, kind="shop"))["items"]
        self.assertEqual([item["status"] for item in shops], ["created", "rejected"])
        self.assertIn("添加商品链接", shops[-1]["reason"])

    def test_visible_xianyu_text_records_active_price_and_want_count(self):
        from monitor.app import add_visible_reading, target_series
        from monitor.models import VisibleReading, xianyu_visible_reading

        target = self.target("xianyu", "12345")
        body = VisibleReading(text="活动价 ￥2.00 原价 ¥6 包邮 78 人想要 为你推荐 ¥1 999 人想要")
        result = add_visible_reading(target["id"], body)
        self.assertEqual((result["price_fen"], result["want_count"]), (200, 78))
        reading, = target_series(target["id"], 10)["items"]
        self.assertEqual((reading["price_fen"], reading["want_count"], reading["source"]), (200, 78, "manual"))
        self.assertEqual(xianyu_visible_reading("¥ 0 .50 0 人想要").want_count, 0)
        with self.assertRaises(ValueError):
            xianyu_visible_reading("¥2 78人想要 ¥8 90人想要")

    def test_xianyu_detail_parses_want_count_price_and_state(self):
        from monitor import xianyu_product

        payload = {"ret": ["SUCCESS::调用成功"], "data": {"itemDO": {
            "itemId": "123456",
            "wantCnt": 82,
            "soldPrice": "2",
            "promotionPriceDO": {"promotionName": "活动价", "promotionPriceMin": "2.00"},
            "title": "示例闲鱼商品",
            "itemStatusStr": "在线",
            "imageInfos": [{"url": "http://img.alicdn.com/bao/uploaded/a.jpg?x=1"}],
        }}}
        result = xianyu_product.parse_detail(payload, "123456")
        self.assertEqual((result["want_count"], result["price_fen"]), (82, 200))
        self.assertEqual((result["listing_state"], result["price_label"]), ("active", "活动价"))
        self.assertEqual(result["cover_url"], "https://img.alicdn.com/bao/uploaded/a.jpg?x=1")
        Reading.model_validate(result)
        with self.assertRaises(ValueError):
            xianyu_product.parse_detail(payload, "999999")
        item = payload["data"]["itemDO"]
        item["wantCnt"] = "0"
        self.assertEqual(xianyu_product.parse_detail(payload, "123456")["want_count"], 0)
        item["wantCntUnit"] = "万"
        self.assertNotIn("want_count", xianyu_product.parse_detail(payload, "123456"))
        item.update(wantCnt=802, wantCntUnit="人想要", browseCnt=4380)
        self.assertEqual(xianyu_product.parse_detail(payload, "123456")["want_count"], 802)

    def test_xianyu_pool_reads_only_enabled_products_and_keeps_explicit_zero(self):
        from monitor import xianyu_pool

        wanted = self.target("xianyu", "12345")
        missing = self.target("xianyu", "12346")
        disabled = self.target("xianyu", "12347")
        self.target("xiaohongshu", "a" * 24)
        with storage.database() as db:
            db.execute("UPDATE targets SET enabled=0 WHERE id=?", (disabled["id"],))
        read = Mock(side_effect=[{"want_count": 0}, {"listing_state": "delisted"}])
        output, errors = io.StringIO(), io.StringIO()
        with (patch.object(xianyu_product, "public_product_reader") as reader,
              redirect_stdout(output), redirect_stderr(errors)):
            reader.return_value.__enter__.return_value = read
            self.assertEqual(xianyu_pool.main([]), 1)
        self.assertEqual([c.args[0] for c in read.call_args_list],
                         [wanted["external_id"], missing["external_id"]])
        self.assertEqual(json.loads(output.getvalue()), [{"url": wanted["url"], "want_count": 0}])
        self.assertIn(missing["external_id"], errors.getvalue())

    def test_xianyu_pool_login_uses_one_explicit_product(self):
        from monitor import xianyu_pool

        url = "https://www.goofish.com/item?id=942990450126"
        output, errors = io.StringIO(), io.StringIO()
        with (patch.object(xianyu_product, "public_product_reader") as reader,
              redirect_stdout(output), redirect_stderr(errors)):
            read = reader.return_value.__enter__.return_value
            read.return_value = {"want_count": 802}
            self.assertEqual(xianyu_pool.main(["--login", url]), 0)
            reader.assert_called_once_with(allow_login=True)
            read.assert_called_once_with("942990450126")
        self.assertEqual(json.loads(output.getvalue()), [{"url": url, "want_count": 802}])

    def test_xianyu_local_sample_interval_survives_reopening_state(self):
        profile = Path(self.directory.name) / "browser"
        with (patch.object(xianyu_product, "LOCAL_PROFILE", profile),
              patch.object(xianyu_product.time, "time", side_effect=[1000, 1001, 1060]),
              patch.object(xianyu_product.time, "sleep") as sleep):
            xianyu_product._wait_for_local_sample(False)
            xianyu_product._wait_for_local_sample(False)
        sleep.assert_called_once_with(59)

    def test_xianyu_sites_replays_saved_observation_after_disconnect_and_restart(self):
        from contextlib import closing
        from monitor import xianyu_sites

        db_path = Path(self.directory.name) / "outbox.sqlite3"
        endpoint = "https://site.test/api/v1/collector/xianyu"
        result = {"id": 1, "lease": "a" * 32, "action": "complete", "want_count": 802,
                  "observed_at_ms": 1795737600000}
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE pending_readings (id INTEGER PRIMARY KEY, endpoint TEXT, payload TEXT NOT NULL)")
            xianyu_sites.save_result(db, endpoint, result)
            with patch.object(xianyu_sites, "sites_call", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    xianyu_sites.send_saved_result(db, endpoint, {})

        with (closing(sqlite3.connect(db_path)) as db,
              patch.object(xianyu_sites, "sites_call", return_value={"state": "success"}) as call,
              patch.object(xianyu_product, "read_product") as read,
              redirect_stderr(io.StringIO())):
            self.assertTrue(xianyu_sites.send_saved_result(db, endpoint, {}))
            self.assertFalse(xianyu_sites.send_saved_result(db, endpoint, {}))
            call.assert_called_once_with(endpoint, {}, result)
            read.assert_not_called()

    def test_xianyu_local_sample_pauses_until_reopened_for_login(self):
        profile = Path(self.directory.name) / "browser"
        pause = xianyu_product.XianyuSamplingPaused
        with (patch.object(xianyu_product, "LOCAL_PROFILE", profile),
              patch.object(xianyu_product.time, "time", side_effect=[1000, 1060]),
              patch.object(xianyu_product, "_read_public_page",
                           side_effect=[pause("闲鱼商品详情触发访问校验或限流"), {"want_count": 802}]) as read):
            for _ in range(2):
                with self.assertRaises(pause):
                    xianyu_product._read_local_page(None, "942990450126", allow_login=False)
            self.assertEqual(read.call_count, 1)
            result = xianyu_product._read_local_page(None, "942990450126", allow_login=True)
            self.assertEqual(result["want_count"], 802)

    def test_product_status_distinguishes_explicit_removal_from_access_errors(self):
        item_id = "a" * 24
        product = {
            "descriptionH5": {"skuId": item_id},
            "priceH5": {"highlightPrice": "3.98", "itemAnalysisDataText": "已售2027"},
        }
        payload = {"success": True, "data": {"template_data": [product]}}
        self.assertNotIn("listing_state", xhs_product.parse_json_product(payload, item_id))
        product["bottomBarMainH5"] = {"buttons": [{"text": "立即购买", "type": "instantBuy", "actionType": "instantBuy"}]}
        self.assertEqual(xhs_product.parse_json_product(payload, item_id)["listing_state"], "active")
        for message, expected in (("该商品已下架", "delisted"), ("该商品因违规被删除", "removed_violation"),
                                  ("商品不存在", "unavailable")):
            with self.subTest(message=message):
                xhs = xhs_product.parse_json_product({"success": False, "msg": message}, item_id)
                fish = xianyu_product.parse_detail({"ret": ["FAIL_ITEM::" + message]}, "123456")
                self.assertEqual(Reading.model_validate(xhs).listing_state, expected)
                self.assertEqual(Reading.model_validate(fish).listing_state, expected)
        with self.assertRaises(ValueError):
            xhs_product.parse_json_product({"success": False, "msg": "请登录"}, item_id)
        with self.assertRaises(RuntimeError):
            xianyu_product.parse_detail({"ret": ["FAIL_ACCESS::访问受限"]}, "123456")

    def test_product_and_shop_metadata_survives_samples_without_metadata(self):
        from monitor.app import shop_products, target_series

        product = self.target("xianyu", "12345")
        with storage.database() as db:
            shop_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xianyu','shop','56789','https://www.goofish.com/personal?userId=56789','店铺',?)""",
                (storage.stamp(self.slot),),
            ).lastrowid
            shop = dict(db.execute("SELECT * FROM targets WHERE id=?", (shop_id,)).fetchone())
            catalog = {"active_count": 1, "items": [{"id": "12345", "title": "商品"}]}
            storage.record(db, shop, Reading(follower_count=0, shop_opened_at="2020-07-01", shop_catalog=catalog),
                           self.slot, "refresh")
            storage.record(db, shop, Reading(shop_catalog=catalog), self.slot + timedelta(minutes=10), "refresh")
        self.assertIn("catalog_fetched_at", target_series(product["id"], 10)["observation"])
        with storage.database() as db:
            storage.record(db, product, Reading(listed_at="2024-08-15T18:05:31+08:00"), self.slot, "refresh")
            storage.record(db, product, Reading(price_fen=800, listed_at="unknown"),
                           self.slot + timedelta(minutes=11), "refresh")
        saved = shop_products(shop_id)
        self.assertEqual((saved["target"]["follower_count"], saved["target"]["shop_opened_at"]), (0, "2020-07-01"))
        self.assertEqual(saved["latest"]["observed_at"], storage.stamp(self.slot + timedelta(minutes=10)))
        detail = target_series(product["id"], 10)
        self.assertEqual(detail["target"]["listed_at"], "2024-08-15T10:05:31+00:00")
        self.assertEqual(detail["observation"]["last_fetched_at"], storage.stamp(self.slot + timedelta(minutes=11)))

    def test_shop_listing_dates_use_public_shelf_time_and_match_product_sku(self):
        from monitor.app import shop_products, target_series

        seller_id = "c" * 24
        product = self.target("xiaohongshu", "a" * 24)
        source = {"componentVOList": [{"defaultGoodsComponentVO": {"baseInfo": {
            "sellerId": seller_id, "itemId": "b" * 24, "skuId": product["external_id"], "title": "上新商品",
            "itemOnShelfTime": 1753295040, "itemOnShelfTimeFormatZero": 1792684800,
        }}}]}
        catalog = {"active_count": 1, "items": list(xhs_public.goods_items(source, seller_id).values())}
        with storage.database() as db:
            shop_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xiaohongshu','shop',?,'https://www.xiaohongshu.com/shop/','店铺',?)""",
                (seller_id, storage.stamp(self.slot)),
            ).lastrowid
            shop = dict(db.execute("SELECT * FROM targets WHERE id=?", (shop_id,)).fetchone())
            storage.record(db, shop, Reading(shop_catalog=catalog), self.slot, "scheduled", self.slot)
        expected = storage.stamp(datetime.fromtimestamp(1753295040, storage.CST))
        results = shop_products(shop_id)
        self.assertEqual(results["products"][0]["listed_at"], expected)
        self.assertEqual(results["latest"]["latest_listed_at"], expected)
        self.assertEqual(target_series(product["id"], 10)["target"]["listed_at"], expected)

    def test_legacy_readable_products_are_backfilled_once(self):
        target = self.target("xiaohongshu", "sample")
        self.add(target, 0, exact_sales=20)
        self.add(target, 1, price_fen=399, listing_state="delisted")
        with storage.database() as db:
            storage.record(db, target, Reading(price_fen=399), self.slot + timedelta(hours=2), "manual")
            db.execute("PRAGMA user_version=1")
        storage.init()
        self.add(target, 3, exact_sales=21)
        storage.init()
        with storage.database() as db:
            self.assertEqual([row["listing_state"] for row in storage.series(db, target["id"], 10)],
                             [None, None, "delisted", "active"])

    def test_shop_deltas_follow_active_listing_count(self):
        with storage.database() as db:
            target_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xiaohongshu','shop','a' * 24,'https://www.xiaohongshu.com/shop/x',
                          '店铺',?)""",
                (storage.stamp(self.slot - timedelta(days=2)),),
            ).lastrowid
            target = dict(db.execute("SELECT * FROM targets WHERE id=?", (target_id,)).fetchone())
        self.add(target, 0, shop_catalog={"active_count": 24, "items": [], "has_more": False})
        self.add(target, 1, shop_catalog={"active_count": 27, "items": [], "has_more": False})
        with storage.database() as db:
            latest = storage.series(db, target["id"], 10)[0]
            self.assertEqual((latest["hourly_delta"], latest["daily_delta"]), (3, 3))

    def test_precise_delta_and_alert_deduplication(self):
        target = self.target("xiaohongshu", "sample")
        self.add(target, -11, exact_sales=990)
        self.add(target, 0, exact_sales=1000)
        self.add(target, 1, exact_sales=1006, price_fen=2900)
        self.add(target, 2, raw_sales="1000+")
        self.add(target, 3, exact_sales=1030)
        self.add(target, 5, exact_sales=1100)
        with storage.database() as db:
            rows = storage.series(db, target["id"], 10)
            # 缺采的整点不放弃，回溯到最近一条有效读数计算；跨 11 小时超出上限仍留空。
            self.assertEqual([r["hourly_delta"] for r in rows], [70, 24, None, 6, None, None])
            self.assertEqual(rows[3]["daily_delta"], 6)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE notify=1").fetchone()[0], 1)

    def test_counter_reset_restarts_daily_baseline(self):
        target = self.target("xiaohongshu", "sample")
        self.add(target, -11, exact_sales=1000)
        self.add(target, 0, exact_sales=1010)
        self.add(target, 1, exact_sales=990)
        self.add(target, 2, exact_sales=1020)
        with storage.database() as db:
            rows = storage.series(db, target["id"], 10)
            self.assertEqual(rows[1]["quality"], "counter_reset")
            # 回退样本本身即当日新基准，今日增量从 0 起算而不是留空。
            self.assertEqual(rows[1]["daily_delta"], 0)
            # 回退时读到的新值成为当日新基准，后续整点不再整天空白
            self.assertEqual((rows[0]["hourly_delta"], rows[0]["daily_delta"]), (30, 30))
            self.assertEqual(rows[0]["daily_baseline_at"], rows[1]["observed_at"])

    def test_recompute_replays_deltas_for_existing_snapshots(self):
        target = self.target("xiaohongshu", "sample")
        self.add(target, 0, exact_sales=1000)
        self.add(target, 1, exact_sales=1010)
        self.add(target, 2, exact_sales=1016)
        with storage.database() as db:
            expected = [(row["hourly_delta"], row["daily_delta"]) for row in storage.series(db, target["id"], 10)]
            db.execute("UPDATE snapshots SET hourly_delta=NULL,daily_delta=NULL,daily_baseline_at=NULL")
            self.assertEqual(storage.recompute_deltas(db), 3)
            replayed = [(row["hourly_delta"], row["daily_delta"]) for row in storage.series(db, target["id"], 10)]
            self.assertEqual(replayed, expected)

    def test_refresh_counts_from_previous_valid_sample_and_keeps_first_daily_baseline(self):
        from monitor.app import refresh_target, targets

        target = self.target("xiaohongshu", "demo")
        start = self.slot - timedelta(minutes=36)
        samples = [(start, 7275), (self.slot + timedelta(minutes=16), 7281),
                   (self.slot + timedelta(minutes=23), 7281)]
        with patch.object(platforms, "target_configured", return_value=True):
            for index, (instant, count) in enumerate(samples):
                if index == 1:
                    self.add(target, 0, exact_sales=7278)
                with patch("monitor.app.now", return_value=instant), patch.object(platforms, "observe", return_value={"exact_sales": count}):
                    refresh_target(target["id"])

        with storage.database() as db:
            expected = [(0, 6), (3, 6), (None, 3), (0, 0)]
            self.assertEqual([(r["hourly_delta"], r["daily_delta"]) for r in storage.series(db, target["id"], 10)], expected)
            db.execute("UPDATE snapshots SET hourly_delta=NULL,daily_delta=NULL,daily_baseline_at=NULL")
            storage.recompute_deltas(db)
            self.assertEqual([(r["hourly_delta"], r["daily_delta"]) for r in storage.series(db, target["id"], 10)], expected)
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        with patch.object(storage, "now", return_value=samples[-1][0]):
            item, = targets(q="", offset=0, limit=20)["items"]
        self.assertEqual((item["hourly_delta"], item["daily_delta"]), (0, 6))

    def test_idle_state_transition_is_not_sales(self):
        target = self.target("xianyu", "12345")
        with storage.database() as db:
            db.execute("UPDATE rules SET settings=? WHERE id=1", ('{"state_alerts":true,"price_drop_fen":100}',))
        self.add(target, 0, price_fen=5900, listing_state="active")
        self.add(target, 1, price_fen=4900, listing_state="sold")
        self.add(target, 2, price_fen=4900, listing_state="sold")
        with storage.database() as db:
            rows = storage.series(db, target["id"], 10)
            self.assertTrue(all(row["hourly_delta"] is None for row in rows))
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE notify=1").fetchone()[0], 1)

    def test_import_shows_authorized_product_metrics_without_writing_history(self):
        from monitor.app import import_links, target_series, targets
        from monitor.models import ImportLinks

        payload = {"external_id": "12345", "price_fen": 200, "want_count": 78}
        with (
            patch.object(platforms, "provider_configured", return_value=True),
            patch.object(platforms, "observe", return_value=payload) as observe,
        ):
            imported, = import_links(ImportLinks(text="https://www.goofish.com/item?id=12345"))["items"]
        observe.assert_called_once()
        self.assertEqual((imported["source_preview"]["price_fen"], imported["source_preview"]["want_count"]),
                         (200, 78))
        self.assertIsNone(imported["reading"])
        saved, = targets("xianyu", "product", "", "", 0, 10)["items"]
        self.assertEqual((saved["price_fen"], saved["want_count"]), (200, 78))
        self.assertIsNone(saved["observed_at"])
        self.assertEqual(target_series(imported["id"], 10)["items"], [])

    def test_xhs_import_reads_displayed_price_and_sales_without_history(self):
        from monitor.app import import_links, target_series, targets
        from monitor.models import ImportLinks

        result = xhs_product.parse_product_metric("¥\n5.9", "已售42", "券后价")
        link = "https://www.xiaohongshu.com/goods-detail/" + "b" * 24
        with (
            patch.object(platforms, "provider_configured", return_value=False),
            patch.object(xhs_product, "read_product", return_value=result),
        ):
            item, = import_links(ImportLinks(text=link))["items"]
        self.assertEqual(item["source_preview"]["price_label"], "券后价")
        row, = targets("xiaohongshu", "product", "", "", 0, 10)["items"]
        self.assertEqual((row["price_fen"], row["raw_sales"], row["price_label"]), (590, "已售42", "券后价"))
        self.assertEqual(target_series(item["id"], 10)["items"], [])

    def test_import_does_not_start_unscheduled_sampling(self):
        from monitor.app import import_links, target_series
        from monitor.models import ImportLinks

        instant = self.slot.replace(hour=4, minute=55)
        with (
            patch.object(worker, "now", return_value=instant),
            patch.object(worker, "target_configured", return_value=True),
            patch.object(worker, "observe") as observe,
            patch.object(worker, "channels", return_value={}),
        ):
            imported, = import_links(ImportLinks(text="https://www.goofish.com/item?id=12345"))["items"]
            worker.cycle()
            observe.assert_not_called()
        self.assertIsNone(imported["reading"])
        self.assertEqual(target_series(imported["id"], 10)["items"], [])

    def test_public_xhs_shop_retries_and_saves_partial_catalog(self):
        from monitor.app import shop_products

        seller_id = "a" * 24
        url = "https://www.xiaohongshu.com/shop/" + seller_id
        card = {
            "defaultGoodsComponentVO": {
                "baseInfo": {"sellerId": seller_id, "itemId": "b" * 24,
                             "title": "真题", "itemSaleNum": 0},
                "marketingInfo": {"priceInfo": {"expectedPrice": {"priceStr": "¥0.98"}}},
                "tagStrategyMap": {"afterPrice": [{"content": "已售4686"}]},
            }
        }
        document = {"xhs_shop_home_data": [{
            "componentName": "DefaultMixCardComponent",
            "componentData": {"total": 24, "hasMore": True, "componentVOList": [card]},
        }]}
        page = ("window.__SETUP_SERVER_STATE__=" + json.dumps(document)).encode()
        with storage.database() as db:
            target_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xiaohongshu','shop',?,?,'店铺',?)""",
                (seller_id, url, storage.stamp(self.slot)),
            ).lastrowid
        with (
            patch.object(worker, "now", return_value=self.slot + timedelta(minutes=2)),
            patch.object(platforms, "provider_configured", return_value=False),
            patch.dict("os.environ", {"MONITOR_XIAOHONGSHU_ENDPOINT": ""}),
            patch.object(platforms, "open_once", side_effect=[TimeoutError(), io.BytesIO(page)]) as fetch,
            patch.object(xhs_public, "fetch_shop_page", side_effect=TimeoutError()),
            patch.object(worker, "channels", return_value={}),
        ):
            worker.cycle()
            fetch.assert_called()
            self.assertEqual(fetch.call_count, 2)
        result = shop_products(target_id)
        self.assertEqual(result["pagination"]["total"], 1)
        self.assertEqual(result["latest"]["active_count"], 24)
        self.assertTrue(result["latest"]["has_more"])
        self.assertFalse(result["latest"]["complete"])
        item, = result["products"]
        self.assertEqual((item["price_fen"], item["raw_sales"]), (98, "已售4686"))

        from monitor.app import import_links, target_series
        from monitor.models import ImportLinks

        body = ImportLinks(text=item["url"])
        imported, = import_links(body)["items"]
        repeated, = import_links(body)["items"]
        self.assertIsNone(imported["reading"])
        self.assertEqual(imported["catalog_preview"]["observed_at"], result["latest"]["observed_at"])
        self.assertEqual(imported["catalog_preview"]["raw_sales"], "已售4686")
        from monitor.app import targets
        preview, = targets("xiaohongshu", "product", "", "", 0, 10)["items"]
        self.assertEqual((preview["raw_sales"], preview["price_fen"]), ("已售4686", 98))
        self.assertIsNone(preview["observed_at"])
        self.assertEqual(preview["catalog_observed_at"], result["latest"]["observed_at"])
        self.assertEqual(repeated["status"], "existing")
        self.assertEqual(target_series(imported["id"], 10)["items"], [])


    def test_xhs_shop_collects_desktop_pages_until_count_is_verified(self):
        seller_id = "a" * 24
        target = {"external_id": seller_id, "url": "https://www.xiaohongshu.com/shop/" + seller_id}
        ids = ["b" * 24, "c" * 24, "d" * 24]

        def component(items, total, more, page_number, owner=seller_id):
            return {"component_name": "DefaultMixCardComponent", "component_data": {
                "total": total, "has_more": more, "page_param": {"page": page_number},
                "component_vo_list": [{"default_goods_component_vo": {"base_info": {
                    "seller_id": owner, "item_id": item, "title": "商品 " + item,
                }}} for item in items],
            }}

        first = xhs_public.camel_case(component(ids[:1], 3, True, 1))
        html = "window.__SETUP_SERVER_STATE__=" + json.dumps({"xhs_shop_home_data": [first]})
        pages = [component(ids[:2], 3, True, 1), component(ids[1:], 3, True, 2)]
        pages[1]["component_data"]["component_vo_list"] += (
            component(["e" * 24], 3, True, 2, owner="f" * 24)["component_data"]["component_vo_list"]
        )

        def fetch(url, headers, *, data=None):
            if data is None:
                self.assertEqual(url, target["url"])
                return io.BytesIO(html.encode())
            self.assertEqual(url, xhs_public.SHOP_COMPONENTS_URL)
            body = json.loads(data)
            self.assertEqual(body["biz_identity"]["scene"], "shop_pc")
            self.assertEqual(body["common_param"]["seller_id"], seller_id)
            page = body["component_param"]["mix_card_component_param"][0]["page_param"]["page"]
            response = {"success": True, "data": {"components": [pages[page]]}}
            return io.BytesIO(json.dumps(response).encode())

        with patch.object(platforms, "open_once", side_effect=fetch) as requests:
            result = platforms.observe_public_shop(target)["shop_catalog"]
        self.assertEqual(requests.call_count, 3)
        self.assertEqual([item["id"] for item in result["items"]], ids)
        self.assertFalse(result["has_more"])

    def test_xianyu_shop_refresh_exports_all_pages_once(self):
        from monitor.app import import_links, refresh_target, shop_products, target_catalog_csv
        from monitor.models import ImportLinks

        seller_id = "56789"
        url = "https://www.goofish.com/personal?userId=" + seller_id
        head = {"data": {"baseInfo": {"kcUserId": seller_id},
                         "module": {"tabs": {"item": {"number": 3}}}}}

        def page(ids, more, **paging):
            return {"data": {"cardList": [{"cardData": {"id": item, "title": "商品 " + item}}
                                          for item in ids], "nextPage": more} | paging}

        first = page(["10001", "10002"], True, nextPageModel="cursor-1", nextPageNum="opaque")
        imported, = import_links(ImportLinks(text=url))["items"]

        def observe(target):
            self.assertEqual(target["external_id"], seller_id)

            def fetch(query):
                self.assertEqual(query, {"userId": seller_id, "pageSize": 20, "pageNumber": 2,
                                         "nextPageModel": "cursor-1", "nextPageNum": "opaque"})
                return page(["10002", "10003"], False)

            return xianyu_shop.collect_catalog(seller_id, head, first, fetch)

        with patch.object(platforms, "observe", side_effect=observe):
            refresh_target(imported["id"])
        result = shop_products(imported["id"], page_size=2)
        self.assertTrue(result["latest"]["complete"])
        self.assertEqual(result["pagination"]["total"], 3)
        csv = target_catalog_csv(imported["id"]).body.decode("utf-8-sig")
        self.assertEqual(csv.count("https://www.goofish.com/item?id="), 3)
        self.assertIn("https://www.goofish.com/item?id=10003", csv)

        partial = xianyu_shop.collect_catalog(seller_id, head, first, lambda query: first)
        self.assertTrue(partial["shop_catalog"]["has_more"])
        self.assertEqual(len(partial["shop_catalog"]["items"]), 2)

    def test_shop_products_paginate_a_large_catalog_in_collection_order(self):
        from monitor.app import shop_products

        items = [{"id": str(10000 + index), "title": f"商品 {index}"} for index in range(503)]
        with storage.database() as db:
            target_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xianyu','shop','56789','https://www.goofish.com/personal?userId=56789','店铺',?)""",
                (storage.stamp(self.slot),),
            ).lastrowid
            target = dict(db.execute("SELECT * FROM targets WHERE id=?", (target_id,)).fetchone())
            storage.record(db, target, Reading(shop_catalog={"active_count": 520, "items": items}),
                           self.slot, "manual")

        first = shop_products(target_id)
        second = shop_products(target_id, page=2)
        last = shop_products(target_id, page=99, page_size=100)
        self.assertEqual(len(first["products"]), 20)
        self.assertEqual(second["products"][0]["id"], "10020")
        self.assertEqual(last["pagination"], {
            "page": 6, "page_size": 100, "page_count": 6, "total": 503, "offset": 500,
        })
        self.assertEqual([item["id"] for item in last["products"]], ["10500", "10501", "10502"])
        self.assertEqual(last["latest"]["active_count"], 520)
        self.assertNotIn("items", last["latest"])

    def test_search_finds_catalog_links_without_duplicating_monitored_products(self):
        from monitor.app import targets

        standalone = self.target("xiaohongshu", "a" * 24)
        shop_only = self.target("xiaohongshu", "b" * 24)
        with storage.database() as db:
            db.execute("UPDATE targets SET title='剪映 调色' WHERE id=?", (standalone["id"],))
            db.execute("UPDATE targets SET shop_only=1,title='剪映 调色包' WHERE id=?", (shop_only["id"],))
            shop_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,shop_name,active_since)
                   VALUES('xiaohongshu','shop',?,'https://www.xiaohongshu.com/shop/','店铺编号','文行文化',?)""",
                ("c" * 24, storage.stamp(self.slot)),
            ).lastrowid
            shop = dict(db.execute("SELECT * FROM targets WHERE id=?", (shop_id,)).fetchone())
            old = [{"id": "d" * 24, "title": "剪映 旧链接"}]
            active = [
                {"id": "e" * 24, "sku_id": "a" * 24, "title": "剪映 调色", "price_fen": 230},
                {"id": "b" * 24, "title": "剪映 调色包", "price_fen": 540},
                {"id": "f" * 24, "title": "剪映 LUT 调色包", "price_fen": 100},
            ]
            for offset, items in enumerate((old, active)):
                storage.record(db, shop, Reading(shop_catalog={"active_count": len(items), "items": items}),
                               self.slot + timedelta(hours=offset), "manual")

        pool = targets(q="", offset=0, limit=20)
        self.assertEqual({item["id"] for item in pool["items"]}, {standalone["id"], shop_id})
        matches = targets(q="剪映 调色", sort="price_asc", offset=0, limit=2)
        self.assertEqual(matches["total"], 3)
        self.assertEqual([item["id"] for item in matches["items"]], [None, standalone["id"]])
        self.assertTrue(all(item["search_shop_id"] == shop_id for item in matches["items"]))
        rest = targets(q="剪映 调色", kind="product", sort="price_asc", offset=2, limit=2)
        self.assertEqual(rest["items"][0]["id"], shop_only["id"])
        self.assertEqual(targets(q="LUT", platform="xianyu", offset=0, limit=20)["total"], 0)
        self.assertEqual(targets(q="lut", kind="shop", offset=0, limit=20)["total"], 0)
        self.assertEqual(targets(q="文行文化", offset=0, limit=20)["items"][0]["id"], shop_id)
        self.assertEqual(targets(q="旧链接", offset=0, limit=20)["total"], 0)
        self.assertEqual(targets(q="e" * 24, offset=0, limit=20)["items"][0]["id"], standalone["id"])

    def test_shop_products_keep_sampling_outside_the_root_list(self):
        from monitor.app import change_shop_monitoring, save_import_target, shop_products, target_series, targets
        from monitor.models import ShopMonitoringChange

        standalone = self.target("xianyu", "12345")
        with storage.database() as db:
            shop_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xianyu','shop','56789','https://www.goofish.com/personal?userId=56789','店铺',?)""",
                (storage.stamp(self.slot),),
            ).lastrowid
            shop = dict(db.execute("SELECT * FROM targets WHERE id=?", (shop_id,)).fetchone())
            items = [{"id": "12345", "title": "单独添加"}, {"id": "12346", "title": "店铺添加"}]
            storage.record(db, shop, Reading(shop_catalog={"active_count": 2, "items": items}), self.slot, "manual")

        with patch("monitor.app.now", return_value=self.slot):
            change_shop_monitoring(shop_id, ShopMonitoringChange(enabled=True))
        products = shop_products(shop_id)["products"]
        self.assertTrue(all(item["monitoring"] for item in products))
        shop_product_id = products[1]["target_id"]
        self.assertIsNone(products[1]["hourly_delta"])
        self.assertIsNone(products[1]["daily_delta"])
        self.assertEqual([item["id"] for item in targets(q="", offset=0, limit=20)["items"]],
                         [standalone["id"], shop_id])
        self.assertEqual(targets(kind="product", sort="price", q="", offset=0, limit=20)["total"], 1)

        with storage.database() as db:
            product = dict(db.execute("SELECT * FROM targets WHERE id=?", (shop_product_id,)).fetchone())
            storage.record(db, product, Reading(want_count=5), self.slot, "scheduled", self.slot)
        with (patch.object(worker, "now", return_value=self.slot + timedelta(hours=1, minutes=5)),
              patch.object(worker, "target_configured", side_effect=lambda platform, kind: kind == "product"),
              patch.object(worker, "observe", return_value={"want_count": 7}),
              patch.object(worker, "send_pending"), patch.object(worker, "queue_deliveries")):
            worker.cycle()
        self.assertEqual(target_series(shop_product_id, 10)["items"][0]["want_count"], 7)
        with patch.object(storage, "now", return_value=self.slot + timedelta(hours=1)):
            sampled = shop_products(shop_id)["products"][1]
            self.assertEqual((sampled["hourly_delta"], sampled["daily_delta"]), (2, 2))
        with patch.object(storage, "now", return_value=self.slot + timedelta(days=1)):
            previous = shop_products(shop_id)["products"][1]
            self.assertEqual((previous["hourly_delta"], previous["daily_delta"]), (None, None))
        change_shop_monitoring(shop_id, ShopMonitoringChange(enabled=False, item_id="12346"))
        self.assertFalse(shop_products(shop_id)["products"][1]["monitoring"])

        url = "https://www.goofish.com/item?id=12346"
        save_import_target(url, platforms.resolve(url), None)
        root = targets(kind="product", q="", offset=0, limit=20)["items"]
        self.assertEqual([item["id"] for item in root], [shop_product_id, standalone["id"]])
        self.assertEqual(target_series(shop_product_id, 10)["items"][0]["want_count"], 7)

    def test_delete_stops_sampling_and_reimport_restores_history(self):
        from fastapi import HTTPException
        from monitor.app import delete_target, import_links, target_series, targets
        from monitor.models import ImportLinks

        target = self.target("xianyu", "12345")
        target_id = target["id"]
        self.add(target, 0, price_fen=4900, want_count=12)
        with storage.database() as db:
            slot = storage.stamp(self.slot + timedelta(hours=1))
            db.execute("INSERT INTO jobs(target_id,slot,next_at) VALUES(?,?,?)", (target_id, slot, slot))

        self.assertTrue(delete_target(target_id)["deleted"])
        self.assertTrue(delete_target(target_id)["deleted"])
        self.assertEqual(targets("xianyu", "", "", "", 0, 20)["total"], 0)
        with self.assertRaises(HTTPException) as error:
            target_series(target_id, 10)
        self.assertEqual(error.exception.status_code, 404)
        with storage.database() as db:
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone()[0], "canceled")

        result, = import_links(ImportLinks(text="https://www.goofish.com/item?id=12345"))["items"]
        self.assertEqual((result["status"], result["id"]), ("restored", target_id))
        history = target_series(target_id, 10)
        self.assertTrue(history["target"]["enabled"])
        self.assertEqual(history["items"][0]["want_count"], 12)

    def test_daily_details_use_last_observation_adjacent_days_and_exact_values(self):
        from monitor.app import target_series

        target = self.target("xiaohongshu", "sample")
        self.add(target, 0, exact_sales=100)
        self.add(target, 1, exact_sales=102)
        self.add(target, 24, exact_sales=109)
        self.add(target, 72, exact_sales=117)
        self.add(target, 96, raw_sales="100+")
        latest, gap, adjacent, first = target_series(target["id"], 100)["days"]
        self.assertEqual(first["value"], 102)
        self.assertEqual(adjacent["delta"], 7)
        self.assertIsNone(gap["delta"])
        self.assertEqual(latest["display"], "100+")
        self.assertIsNone(latest["value"])
        self.assertIsNone(latest["delta"])

    def test_detail_saves_full_title_store_and_category_separately(self):
        from monitor.app import target_series, update_target
        from monitor.models import TargetPatch

        target = self.target("xiaohongshu", "sample")
        long_title = "完整商品标题" * 35
        with storage.database() as db:
            storage.record(db, target, Reading(raw_sales="已售12", official_title=long_title,
                                               shop_name="示例资料的店"),
                           self.slot, "refresh")
        update_target(target["id"], TargetPatch(category="自定义笔试"))
        detail = target_series(target["id"], 100)
        self.assertEqual(detail["target"]["official_title"], long_title)
        self.assertEqual(detail["target"]["title"], "Sample")
        self.assertEqual(detail["target"]["shop_name"], "示例资料的店")
        self.assertEqual(detail["target"]["category"], "自定义笔试")
        self.assertIn("自定义笔试", detail["categories"])
        self.assertEqual(detail["observation"]["last_fetched_at"], storage.stamp(self.slot))
        self.assertIsNone(detail["three_hour_delta"])

    def test_three_hour_change_requires_three_adjacent_valid_deltas(self):
        hours = [{"slot": storage.stamp(self.slot - timedelta(hours=index)), "state": "success",
                  "hourly_delta": value} for index, value in enumerate([2, 0, 3])]
        self.assertEqual(storage.three_hour_delta(hours), 5)
        self.assertIsNone(storage.three_hour_delta(hours[:2]))
        self.assertIsNone(storage.three_hour_delta([*hours[:2], hours[2] | {"state": "missed"}]))
        gap = hours[2] | {"slot": storage.stamp(self.slot - timedelta(hours=3))}
        self.assertIsNone(storage.three_hour_delta([*hours[:2], gap]))

    def test_midnight_resets_daily_delta_but_keeps_adjacent_hour_delta(self):
        target = self.target("xiaohongshu", "sample")
        self.add(target, -11, exact_sales=200)
        self.add(target, -10, exact_sales=203)
        self.add(target, -9, exact_sales=209)
        with storage.database() as db:
            newest, midnight, _ = storage.series(db, target["id"], 10)
        self.assertEqual((midnight["hourly_delta"], midnight["daily_delta"]), (3, 0))
        self.assertEqual((newest["hourly_delta"], newest["daily_delta"]), (6, 6))
        self.assertEqual(newest["daily_baseline_at"], midnight["observed_at"])

    def test_want_count_allows_negative_changes_without_sales_alerts(self):
        target = self.target("xianyu", "12345")
        self.add(target, 0, want_count=78)
        self.add(target, 1, want_count=90)
        self.add(target, 2, want_count=77)
        with storage.database() as db:
            latest, previous, _ = storage.series(db, target["id"], 10)
            self.assertEqual((previous["hourly_delta"], previous["daily_delta"]), (12, 12))
            self.assertEqual((latest["hourly_delta"], latest["daily_delta"]), (-13, -1))
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE notify=1").fetchone()[0], 0)

    def test_unconfigured_source_records_slot_without_fake_observation(self):
        from monitor.app import target_series

        # 平台组合还没有数据源时，只占位不伪造读数（按需模拟，不依赖真实缺口）。
        with storage.database() as db:
            target_id = db.execute(
                """INSERT INTO targets(platform,kind,external_id,url,title,active_since)
                   VALUES('xianyu','shop','12345','https://www.goofish.com/personal?userId=12345',
                          '店铺',?)""",
                (storage.stamp(self.slot - timedelta(days=2)),),
            ).lastrowid
        with (
            patch.object(worker, "now", return_value=self.slot.replace(hour=0, minute=3)),
            patch.object(worker, "target_configured", return_value=False),
            patch.object(worker, "observe") as observe,
            patch.object(worker, "channels", return_value={}),
        ):
            worker.cycle()
            observe.assert_not_called()
        history = target_series(target_id, 10)
        hour, = history["hours"]
        self.assertEqual(hour["state"], "unavailable")
        self.assertIsNone(hour["observed_at"])
        self.assertIsNone(history["observation"]["first_observed_at"])
        self.assertEqual(history["items"], [])

    def test_scheduler_does_not_duplicate_the_same_slot(self):
        target = self.target("xianyu", "12345")
        instant = self.slot + timedelta(minutes=2)
        with (
            patch.object(worker, "now", return_value=instant),
            patch.object(worker, "target_configured", return_value=True),
            patch.object(worker, "observe", return_value={"price_fen": 4900}),
            patch.object(worker, "channels", return_value={}),
        ):
            worker.cycle()
            worker.cycle()
        with storage.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE state='success'").fetchone()[0], 1)
            self.assertEqual(storage.series(db, target["id"], 10)[0]["price_fen"], 4900)


    def test_database_backup_round_trip(self):
        target = self.target("xiaohongshu", "abc123abc123abc123abc123")
        self.add(target, 0, exact_sales=100, price_fen=990)
        dump = storage.dump_database()
        self.assertEqual(dump["counts"]["targets"], 1)
        self.assertEqual(dump["counts"]["snapshots"], 1)
        self.assertEqual(dump["counts"]["rules"], 1)
        with self.assertRaises(ValueError):
            storage.restore_database(dump)
        storage.restore_database(dump, replace=True)
        self.assertEqual(storage.dump_database()["tables"], dump["tables"])
        with self.assertRaises(ValueError):
            storage.restore_database({"version": 99, "tables": {}})
        with self.assertRaises(ValueError):
            storage.restore_database({"version": 1, "tables": {"targets": []}})
        with tempfile.TemporaryDirectory() as path:
            with patch.object(storage, "DB_FILE", Path(path) / "fresh.db"):
                storage.init()
                storage.restore_database(dump)
                self.assertEqual(storage.dump_database()["tables"], dump["tables"])


if __name__ == "__main__":
    unittest.main()
