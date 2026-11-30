import os
from dotenv import load_dotenv

load_dotenv()


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if not value or not value.strip():
        raise ValueError(f"Відсутня обов'язкова змінна оточення: {name}")
    return value.strip()


class Settings:
    """Конфігурація застосунку згідно з принципами 12-Factor App."""

    def __init__(self) -> None:
        self.bot_token: str = _require_env("BOT_TOKEN")
        self.google_api_key: str = _require_env("GOOGLE_API_KEY")
        self.gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        self.log_level: str = os.getenv("LOG_LEVEL", "INFO")

        self.db_host: str = os.getenv("POSTGRES_HOST", "db")
        self.db_port: int = int(os.getenv("POSTGRES_PORT", "5432"))
        self.db_name: str = os.getenv("POSTGRES_DB", "career_agent")
        self.db_user: str = os.getenv("POSTGRES_USER", "postgres")
        self.db_password: str = os.getenv("POSTGRES_PASSWORD", "")


settings = Settings()