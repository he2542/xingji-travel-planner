from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / '.env', extra='ignore')
    openai_base_url: str = 'https://api.openai.com/v1'
    openai_model: str = 'gpt-4o-mini'
    openai_api_key: str = Field(default='', repr=False)
    bocha_api_key: str = Field(default='', repr=False)
    database_path: str = str(ROOT / 'data/travel.sqlite3')
    task_timeout: float = 600
    model_timeout: float = 180
    tool_timeout: float = 15
    queue_limit: int = 10
    root_path: str = ''
    allowed_origins: str = 'http://127.0.0.1:5173,http://localhost:5173'

    session_cookie_name: str = 'xingji_session'
    session_ttl_days: int = 14
    cookie_secure: bool = False
    trust_proxy_headers: bool = False
    live_invite_code: str = Field(default='', repr=False)
    live_daily_limit: int = 20
    rate_limit_enabled: bool = True
    auth_rate_limit: int = 15
    write_rate_limit: int = 20
    export_rate_limit: int = 15
    read_rate_limit: int = 120
    max_sse_per_user: int = 4
    max_request_bytes: int = 65536
    initial_user_email: str = ''
    initial_user_password: str = Field(default='', repr=False)
    initial_user_name: str = '行迹用户'
    admin_email: str = ''
    admin_password: str = Field(default='', repr=False)
    admin_name: str = '管理员'

    @property
    def ready(self):
        return bool(self.openai_api_key.strip() and self.openai_model.strip())
