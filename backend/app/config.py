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

    smtp_host: str = ''
    smtp_port: int = 465
    smtp_username: str = ''
    smtp_password: str = Field(default='', repr=False)
    smtp_from: str = ''
    smtp_use_ssl: bool = True
    email_code_ttl_seconds: int = 600
    email_code_cooldown_seconds: int = 60
    email_code_max_attempts: int = 5
    email_code_rate_limit: int = 6
    email_code_daily_limit: int = 20
    email_code_dev_echo: bool = False

    langfuse_enabled: bool = False
    langfuse_public_key: str = Field(default='', repr=False)
    langfuse_secret_key: str = Field(default='', repr=False)
    langfuse_base_url: str = 'https://cloud.langfuse.com'
    langfuse_environment: str = 'development'
    langfuse_timeout: int = 5

    @property
    def langfuse_ready(self) -> bool:
        return bool(self.langfuse_enabled and self.langfuse_public_key.strip() and self.langfuse_secret_key.strip())

    @property
    def smtp_ready(self) -> bool:
        return bool(self.smtp_host.strip() and self.smtp_username.strip() and self.smtp_password.strip())

    @property
    def email_code_enabled(self) -> bool:
        return self.smtp_ready or self.email_code_dev_echo

    @property
    def ready(self):
        return bool(self.openai_api_key.strip() and self.openai_model.strip())
