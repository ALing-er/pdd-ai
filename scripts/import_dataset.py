from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import db  # noqa: E402
from app.kb_loader import import_products_csv, import_products_list  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="导入真实商品 CSV/JSON 到系统 SQLite 知识库")
    parser.add_argument("--csv", type=Path, help="真实商品 CSV 文件路径")
    parser.add_argument("--json", type=Path, help="真实商品 JSON 文件路径")
    args = parser.parse_args()

    db.init_db()
    if args.csv:
        count = import_products_csv(args.csv.read_text(encoding="utf-8"))
        print(f"Imported {count} products from {args.csv}")
    if args.json:
        items = json.loads(args.json.read_text(encoding="utf-8"))
        count = import_products_list(items)
        print(f"Imported {count} products from {args.json}")
    if not args.csv and not args.json:
        parser.print_help()


if __name__ == "__main__":
    main()
