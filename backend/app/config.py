from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / '.env', extra='ignore')
    openai_base_url: str = 'https://api.openai.com/v1'
    openai_model: str = 'gpt-4o-mini'
    openai_api_key: str = ''
    bocha_api_key: str = ''
    database_path: str = str(ROOT / 'data/travel.sqlite3')
    task_timeout: float = 600
    model_timeout: float = 180
    tool_timeout: float = 15
    queue_limit: int = 10
    root_path: str = ''
    allowed_origins: str = 'http://127.0.0.1:5173,http://localhost:5173'

    @property
    def ready(self):
        return bool(self.openai_api_key.strip() and self.openai_model.strip())
