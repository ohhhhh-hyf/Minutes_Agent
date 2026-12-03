"""独立评测项目配置：从 actions_judge/.env 读取 DeepSeek API 配置。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent
ENV_PATH = PROJECT_ROOT / ".env"


@dataclass(frozen=True)
class DeepSeekSettings:
    api_key: str
    base_url: str
    model: str
    temperature: float
    max_tokens: int


def load_deepseek_settings(env_path: Path | None = None) -> DeepSeekSettings:
    """加载 actions_judge/.env 并返回 DeepSeek 配置。"""
    target_env = env_path or ENV_PATH
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=True)

    api_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
    base_url = (os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip()
    model = (os.getenv("DEEPSEEK_MODEL") or "deepseek-chat").strip()
    temperature = float(os.getenv("DEEPSEEK_TEMPERATURE") or "0.0")
    max_tokens = int(os.getenv("DEEPSEEK_MAX_TOKENS") or "2048")

    return DeepSeekSettings(
        api_key=api_key,
        base_url=base_url,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )
