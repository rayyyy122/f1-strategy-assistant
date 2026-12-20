import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env file
load_dotenv()

# Project root
BASE_DIR = Path(__file__).resolve().parent.parent

# DeepSeek API (OpenAI 兼容)
LLM_API_KEY = os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY") or None
LLM_BASE_URL = os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com/v1"
LLM_MODEL = os.getenv("DEEPSEEK_MODEL") or "deepseek-chat"

# SQLite (长期记忆 + 轨迹)
DATABASE_PATH = BASE_DIR / "data" / "f1_strategy.db"

# Trace storage (RL)
TRACE_DIR = BASE_DIR / "data" / "traces"

# Logging
LOG_LEVEL = os.getenv("LOG_LEVEL") or "INFO"
LOG_DIR = BASE_DIR / "logs"

# Frontend access key (防止 /api 被公网蹭用；留空则不校验)
FRONTEND_API_KEY = os.getenv("FRONTEND_API_KEY") or None

# Brave Search API（可选；配置后 web_search 优先走 Brave，未配置走免费多源级联）
BRAVE_SEARCH_API_KEY = os.getenv("BRAVE_SEARCH_API_KEY") or None


# ---- 长期记忆开关与预算（Phase 1 / M1-3）----
# 默认关闭：关闭时既不读也不写长期记忆。灰度开启用 F1_MEMORY_LONG_TERM=on。
# 每次调用都读环境变量，方便测试与运行时切换；缓存键也认 F1_MEMORY_* 前缀。
_TRUE_VALUES = {"on", "1", "true", "yes"}


def long_term_memory_enabled() -> bool:
    """长期记忆总开关。"""
    return (os.getenv("F1_MEMORY_LONG_TERM") or "off").strip().lower() in _TRUE_VALUES


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def memory_max_tokens() -> int:
    """每次模型调用新增记忆内容的 token 上限（需求建议不超过 500）。"""
    return _env_int("F1_MEMORY_MAX_TOKENS", 500)


def memory_max_records() -> int:
    """单次注入的记忆条数上限。"""
    return _env_int("F1_MEMORY_MAX_RECORDS", 8)