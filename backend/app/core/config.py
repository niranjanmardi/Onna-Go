from typing import List, Union
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
import os

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

INSECURE_DEFAULT_SECRETS = {
    "onnago-super-secret-key-change-in-production-2026-xyz-security",
    "onnago-production-secret-key-change-this-now-1234567890",
    "changeme",
    "secret",
}

class Settings(BaseSettings):
    PROJECT_NAME: str = "ONNA-GO"
    TAGLINE: str = "Ride Together. Vibe Together. Split Together."
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"
    
    # Security
    SECRET_KEY: str = "onnago-super-secret-key-change-in-production-2026-xyz-security"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    COOKIE_NAME: str = "onnago_session"
    SECURE_COOKIE: bool = False  # Set to True in production with HTTPS
    SAME_SITE: str = "lax"
    RATE_LIMIT_ENABLED: bool = True
    TRUST_PROXY_HEADERS: bool = False
    TRUSTED_PROXY_HOPS: int = 1

    # Password recovery (safely disabled until secure email delivery is configured)
    PASSWORD_RESET_ENABLED: bool = False
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    
    # Database
    # Defaults to local SQLite for zero-config run, seamlessly supports PostgreSQL (postgresql+psycopg://...)
    DATABASE_URL: str = "sqlite:///./splitmate.db"
    
    # CORS
    BACKEND_CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://localhost:4173",
        "capacitor://localhost",
        "http://localhost",
        "https://localhost",
    ]
    
    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            v_strip = v.strip()
            if v_strip.startswith("[") and v_strip.endswith("]"):
                import json
                try:
                    return json.loads(v_strip)
                except Exception:
                    pass
            return [i.strip() for i in v_strip.split(",") if i.strip()]
        elif isinstance(v, list):
            return v
        return []
    
    # File Storage
    STORAGE_DIR: str = os.path.join(BACKEND_DIR, "uploads")
    MAX_UPLOAD_SIZE_BYTES: int = 5 * 1024 * 1024  # 5 MB

    @property
    def is_production(self) -> bool:
        return (
            self.SECURE_COOKIE
            or self.ENVIRONMENT.strip().lower() == "production"
            or bool(os.getenv("RENDER"))
        )

    @property
    def is_email_delivery_configured(self) -> bool:
        return bool(self.SMTP_HOST.strip() and self.SMTP_FROM.strip())

    @property
    def should_trust_proxy_headers(self) -> bool:
        return self.TRUST_PROXY_HEADERS or bool(os.getenv("RENDER"))
    
    model_config = SettingsConfigDict(
        env_file=(
            os.path.join(BACKEND_DIR, ".env"),
            os.path.join(BACKEND_DIR, ".env.local"),
            ".env",
            ".env.local",
        ),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )

def validate_runtime_secrets(cfg: Settings) -> None:
    """Fails fast in production if mandatory cryptographic secrets are missing or weak."""
    key = (cfg.SECRET_KEY or "").strip()
    is_weak = (len(key) < 32) or (key in INSECURE_DEFAULT_SECRETS)
    if cfg.is_production and is_weak:
        raise RuntimeError(
            "FATAL: A strong, non-default SECRET_KEY (>= 32 characters) must be configured in production."
        )

settings = Settings()
validate_runtime_secrets(settings)
os.makedirs(settings.STORAGE_DIR, exist_ok=True)
