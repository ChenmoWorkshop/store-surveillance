"""Collect fresh want counts for the enabled Xianyu products in the monitor pool."""

import argparse
import json
import sys

from . import platforms, storage, xianyu_product


def main(argv=None):
    parser = argparse.ArgumentParser(description="实时读取闲鱼商品的想要数")
    parser.add_argument("urls", nargs="*", help="闲鱼商品链接。留空时读取现有监控池中启用的闲鱼商品。")
    parser.add_argument("--login", action="store_true", help="在本机专用浏览器中登录，需提供一条商品链接。")
    args = parser.parse_args(argv)
    if args.login and len(args.urls) != 1:
        parser.error("--login 需要一条闲鱼商品链接")

    products = {}
    failed = False
    if args.urls:
        for url in args.urls:
            try:
                target = platforms.resolve(url)
                if not xianyu_product.supported(target.platform, target.kind):
                    raise ValueError("仅支持闲鱼商品")
                products[target.external_id] = target.url
            except (OSError, RuntimeError, ValueError) as error:
                print(f"{url}: {error}", file=sys.stderr)
                failed = True
    elif storage.DB_FILE.is_file():
        with storage.database() as db:
            products = dict(db.execute(
                """SELECT external_id, url FROM targets
                   WHERE platform='xianyu' AND kind='product'
                     AND enabled=1 AND deleted_at IS NULL ORDER BY id"""
            ).fetchall())
    else:
        parser.error("监控池数据库不存在，请先启动监控台或传入商品链接")

    rows = []
    if products:
        try:
            if args.login:
                print("请在弹出的闲鱼页面登录。如果登录后未显示商品详情，请在同一标签页刷新。",
                      file=sys.stderr)
            with xianyu_product.public_product_reader(allow_login=args.login) as read:
                for item_id, url in products.items():
                    try:
                        reading = read(item_id)
                        if "want_count" not in reading:
                            raise RuntimeError("商品未显示可核对的想要数")
                        rows.append({"url": url, "want_count": reading["want_count"]})
                    except RuntimeError as error:
                        print(f"商品 {item_id}: {error}", file=sys.stderr)
                        failed = True
        except RuntimeError as error:
            print(error, file=sys.stderr)
            failed = True
    print(json.dumps(rows, ensure_ascii=True))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
