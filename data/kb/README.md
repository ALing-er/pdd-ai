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
5. **文件批量导入（推荐）**：在「知识库管理」拖拽上传 `.xlsx` / `.csv` / `.json` 文件。商品有效行直接入库，错误行会显示行号。商品表必填 `product_id`、`name`。活动表必填 `promo_id`、`title`，预览后确认写入。
6. **命令行导入（备用）**：运行 `python scripts/import_dataset.py --csv your_products.csv` 或 `--json your_products.json`。
7. **在线管理**：商品支持在「知识库管理」中搜索、新增、编辑、删除（含尺码表），保存后立即参与检索。

检索索引在当前进程内复用。商品、尺码表、活动和知识库的提交会让下次检索刷新索引，活动到达生效或截止时间时也会重新检查。

`custom_replies.json` 中标记为 `"source_type": "bundled_faq"` 的标准回复只匹配列出的完整问句，命中后直接使用标准话术。商家自定义回复优先。

商品表的七天无理由和运费险允许留空，留空的新商品会标记为待核实。活动价要参与报价，需填写 `promo_price_end_time`（活动价结束时间），也可填写 `promo_price_start_time`（活动价开始时间）。两列使用 `YYYY-MM-DD HH:MM:SS`。

商品库和知识库在首次建库时加载磁盘预置数据。网页修改或删除的记录会保留到下次启动。显式点击「重载磁盘」会按磁盘内容重新导入对应记录。
