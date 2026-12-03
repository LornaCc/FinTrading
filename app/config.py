"""集中读取配置：全部来自环境变量 / .env，密钥只在服务端进程内。"""
import os
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
except ImportError:  # 未安装 python-dotenv 时直接使用进程环境
    load_dotenv = None

BASE_DIR = Path(__file__).resolve().parent.parent


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _optional_price(name: str) -> float | None:
    """空值代表没有配置价目；错误价目不能静默生成费用。"""
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        price = float(value)
    except ValueError as e:
        raise ValueError(f"{name} 必须为非负有限数字") from e
    if not math.isfinite(price) or price < 0:
        raise ValueError(f"{name} 必须为非负有限数字")
    return price


def _outbound_proxy() -> str | None:
    value = os.environ.get('OUTBOUND_PROXY_URL', '').strip()
    if not value:
        return None
    try:
        parsed = urlparse(value)
        valid = (parsed.scheme in {'http', 'https'} and parsed.hostname
                 and parsed.path in {'', '/'} and not parsed.query and not parsed.fragment)
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            valid = False
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('OUTBOUND_PROXY_URL 必须为有效 HTTP(S) 代理地址')
    return value


@dataclass(frozen=True)
class Settings:
    base_dir: Path
    data_dir: Path
    db_path: Path
    upload_dir: Path
    # 模型
    model_provider: str
    model_api_base: str
    model_api_key: str
    model_name: str
    model_retries: int
    # Agent 限制
    max_steps: int
    call_timeout: float
    total_timeout: float
    read_budget: int
    # 上传 / URL
    upload_max_bytes: int
    url_fetch_max_bytes: int
    url_fetch_timeout: float
    # 服务
    host: str
    port: int
    # 自行配置的价目快照；不自动假设任何服务商价格。
    input_price_per_million: float | None = None
    cached_input_price_per_million: float | None = None
    output_price_per_million: float | None = None
    price_currency: str = "USD"
    price_note: str = ""
    sec_user_agent: str = ""
    search_provider: str = "tavily"
    search_api_key: str = ""
    provider_timeout: float = 20.0
    provider_retries: int = 2
    provider_max_requests: int = 30
    provider_max_bytes: int = 10 * 1024 * 1024
    provider_cache_ttl: float = 300.0
    max_sources: int = 30
    outbound_proxy_url: str | None = None
    domestic_data_enabled: bool = False
    domestic_data_timeout: float = 30.0
    domestic_data_cache_ttl: float = 900.0

    document_search_backend: str = "dense"
    bge_m3_model_dir: str = ""
    bge_m3_device: str = "cpu"
    bge_m3_batch_size: int = 8

    @property
    def model_configured(self) -> bool:
        return bool(
            self.model_api_base.strip()
            and self.model_api_key.strip()
            and self.model_name.strip()
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    if load_dotenv:
        load_dotenv(BASE_DIR / ".env", override=False)
    data_dir = Path(os.environ.get("DATA_DIR") or (BASE_DIR / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    upload_dir = data_dir / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    backend = os.environ.get("DOCUMENT_SEARCH_BACKEND", "dense").strip().lower()
    if backend not in {"fts5", "dense"}:
        raise ValueError("DOCUMENT_SEARCH_BACKEND 必须是 fts5 或 dense")
    device = os.environ.get("BGE_M3_DEVICE", "cpu").strip().lower()
    if device not in {"cpu", "mps"}:
        raise ValueError("BGE_M3_DEVICE 必须是 cpu 或 mps")
    return Settings(
        document_search_backend=backend,
        bge_m3_model_dir=os.environ.get("BGE_M3_MODEL_DIR", "").strip(),
        bge_m3_device=device,
        bge_m3_batch_size=max(1, min(32, _get_int("BGE_M3_BATCH_SIZE", 8))),
        base_dir=BASE_DIR,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        upload_dir=upload_dir,
        model_provider=os.environ.get("MODEL_PROVIDER", "openai_compatible").strip(),
        model_api_base=os.environ.get("MODEL_API_BASE", "").strip().rstrip("/"),
        model_api_key=os.environ.get("MODEL_API_KEY", "").strip(),
        model_name=os.environ.get("MODEL_NAME", "").strip(),
        model_retries=_get_int("MODEL_RETRIES", 3),
        max_steps=_get_int("AGENT_MAX_STEPS", 32),
        call_timeout=_get_float("AGENT_CALL_TIMEOUT_SECONDS", 120.0),
        total_timeout=_get_float("AGENT_TOTAL_TIMEOUT_SECONDS", 900.0),
        read_budget=_get_int("AGENT_READ_BUDGET_CHUNKS", 400),
        upload_max_bytes=_get_int("UPLOAD_MAX_BYTES", 20 * 1024 * 1024),
        url_fetch_max_bytes=_get_int("URL_FETCH_MAX_BYTES", 20 * 1024 * 1024),
        url_fetch_timeout=_get_float("URL_FETCH_TIMEOUT_SECONDS", 20.0),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=_get_int("PORT", 8000),
        input_price_per_million=_optional_price("MODEL_PRICE_INPUT_PER_MILLION"),
        cached_input_price_per_million=_optional_price("MODEL_PRICE_CACHED_INPUT_PER_MILLION"),
        output_price_per_million=_optional_price("MODEL_PRICE_OUTPUT_PER_MILLION"),
        price_currency=os.environ.get("MODEL_PRICE_CURRENCY", "USD").strip() or "USD",
        price_note=os.environ.get("MODEL_PRICE_NOTE", "").strip(),
        sec_user_agent=os.environ.get("SEC_USER_AGENT", "").strip(),
        search_provider=os.environ.get("SEARCH_PROVIDER", "tavily").strip(),
        search_api_key=os.environ.get("SEARCH_API_KEY", "").strip(),
        provider_timeout=max(1.0, _get_float("PROVIDER_TIMEOUT_SECONDS", 20.0)),
        provider_retries=max(1, min(5, _get_int("PROVIDER_RETRIES", 2))),
        provider_max_requests=max(1, _get_int("PROVIDER_MAX_REQUESTS", 30)),
        provider_max_bytes=max(1024, _get_int("PROVIDER_MAX_BYTES", 10 * 1024 * 1024)),
        provider_cache_ttl=max(0.0, _get_float("PROVIDER_CACHE_TTL_SECONDS", 300.0)),
        max_sources=max(1, min(100, _get_int("AGENT_MAX_SOURCES", 30))),
        outbound_proxy_url=_outbound_proxy(),
        domestic_data_enabled=os.environ.get('DOMESTIC_DATA_ENABLED', '').strip().lower() in {'1', 'true', 'yes'},
        domestic_data_timeout=max(1.0, min(120.0, _get_float('DOMESTIC_DATA_TIMEOUT_SECONDS', 30.0))),
        domestic_data_cache_ttl=max(0.0, min(86400.0, _get_float('DOMESTIC_DATA_CACHE_TTL_SECONDS', 900.0))),
    )


def reset_settings_cache() -> None:
    """测试用：清空配置缓存，使新的环境变量生效。"""
    get_settings.cache_clear()
