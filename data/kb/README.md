# 知识库数据导入说明（真实数据接入规范）

本目录用于存放店铺真实知识库文件，系统启动或调用 `POST /api/kb/reload` 时会自动加载到 SQLite（`data/app.db`）：

1. **`policies.md`**（已内置通用电商规则）：按二级标题 `## 标题` 自动拆分为通用售后/物流政策切片（`scope = global`）。
2. **`forbidden_words.json`**（已内置合规词表）：定义违禁承诺词正则与高危转人工触发词。
3. **`products.json`**（可选，需由你导入真实店铺商品）：格式如下：
   ```json
   [
     {
       "product_id": "PDD_1001",
       "name": "商品真实标题",
       "category": "女装/连衣裙",
       "price": 129.0,
       "promo_price": 99.0,
       "material": "棉95% 氨纶5%",
       "fit_type": "常规修身",
       "elasticity": "微弹",
       "thickness": "适中",
       "care_guide": "冷水轻柔手洗",
       "ship_from": "杭州",
       "ship_time": "48小时内发货",
       "support_7d_return": true,
       "has_freight_insurance": true,
       "skus": ["白色/S", "白色/M", "黑色/L"],
       "size_charts": [
         {
           "size_label": "M",
           "height_min": 158,
           "height_max": 166,
           "weight_min_jin": 96,
           "weight_max_jin": 112,
           "chest_cm": 96,
           "length_cm": 64,
           "fit_note": "合身建议选本码，喜欢宽松可拍大一码"
         }
       ]
     }
   ]
   ```
4. **`promotions.json`**（可选，带有效期活动规则）：`start_time` / `end_time` 使用 `YYYY-MM-DD HH:MM:SS`，过期规则检索时自动屏蔽。
5. **文件批量导入（推荐）**：在「知识库管理」拖拽上传 `.xlsx` / `.csv` / `.json` 文件，先预览新增/更新/错误行，确认后写入数据库；商品表必填 `product_id`、`name`，活动表必填 `promo_id`、`title`。
6. **命令行导入（备用）**：运行 `python scripts/import_dataset.py --csv your_products.csv` 或 `--json your_products.json`。
7. **在线管理**：商品支持在「知识库管理」中搜索、新增、编辑、删除（含尺码表），保存后立即参与检索。
