from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class Settings:
    def __init__(self) -> None:
        self.base_dir = BASE_DIR
        self.data_dir = BASE_DIR / "data"
        self.kb_dir = self.data_dir / "kb"
        self.web_dir = BASE_DIR / "web"

        db_env = (os.getenv("DB_PATH") or "").strip()
        self.db_path = Path(db_env) if db_env else self.data_dir / "app.db"

        self.shop_name = (os.getenv("SHOP_NAME") or "小满衣橱").strip()
        self.llm_base_url = (os.getenv("LLM_BASE_URL") or "").strip()
        self.llm_api_key = (os.getenv("LLM_API_KEY") or "").strip()
        self.llm_model = (os.getenv("LLM_MODEL") or "").strip()
        self.llm_timeout = float(os.getenv("LLM_TIMEOUT") or "30")

        self.rag_top_k = int(os.getenv("RAG_TOP_K") or "4")
        self.handoff_threshold = float(os.getenv("HANDOFF_THRESHOLD") or "0.45")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url and self.llm_model)


settings = Settings()
