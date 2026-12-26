import logging
import re
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel

from .config import Settings

logger = logging.getLogger(__name__)
_REDACTED = '[REDACTED]'
_KEY = r'(?:password|token|api[_-]?key|secret(?:[_-]?key)?|langfuse[_-]public[_-]key|authorization|cookie)'
_SENSITIVE = re.compile(r'(?:^|[_-])' + _KEY + r'$', re.I)
_INLINE_SECRET = re.compile(_KEY + r'''["']?\s*[:=]''', re.I)


def _redact(value, secrets):
    if isinstance(value, BaseModel):
        value = value.model_dump(mode='json')
    if isinstance(value, Mapping):
        return {
            _redact(str(key), secrets): _REDACTED if _SENSITIVE.search(str(key)) else _redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item, secrets) for item in value]
    if value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, str):
        # 异常消息等自由文本中的凭据可能跨空格，整段隐藏。
        if _INLINE_SECRET.search(value):
            return _REDACTED
        for secret in secrets:
            value = value.replace(secret, _REDACTED)
        return value
    return _REDACTED


@contextmanager
def _guard(action):
    try:
        yield
    except Exception as exc:
        # SDK 异常正文可能含请求凭据。
        logger.warning('Langfuse %s 失败 (%s)', action, type(exc).__name__)


class ObservationHandle:
    def __init__(self, observation=None, payload=None):
        self._observation = observation
        self._payload = payload

    def update(self, *, output=None, metadata=None, usage_details=None, level=None, status_message=None):
        if self._observation is None:
            return
        with _guard('update'):
            self._observation.update(**self._payload(
                output=output, metadata=metadata, usage_details=usage_details,
                level=level, status_message=status_message,
            ))


class Observability:
    def __init__(self, client=None, *, sanitize=None, environment=None):
        self._client = client
        self._sanitize = sanitize
        self._secrets = ()
        self.environment = environment

    @property
    def enabled(self) -> bool:
        return self._client is not None

    @classmethod
    def from_settings(cls, settings: Settings, *, sanitize=None, client_factory=None):
        if not settings.langfuse_ready:
            return cls()
        with _guard('初始化'):
            if client_factory is None:
                from langfuse import Langfuse

                client_factory = Langfuse
            public_key = settings.langfuse_public_key.strip()
            secret_key = settings.langfuse_secret_key.strip()
            client = client_factory(
                public_key=public_key, secret_key=secret_key, base_url=settings.langfuse_base_url,
                environment=settings.langfuse_environment, timeout=settings.langfuse_timeout,
                tracing_enabled=True,
            )
            instance = cls(client, sanitize=sanitize, environment=settings.langfuse_environment)
            keys = (
                public_key, secret_key, settings.openai_api_key.strip(), settings.bocha_api_key.strip(),
                settings.smtp_password, settings.admin_password, settings.initial_user_password,
                settings.live_invite_code.strip(),
            )
            instance._secrets = tuple(sorted(filter(None, keys), key=len, reverse=True))
            return instance
        return cls()

    def _payload(self, **fields):
        data = {key: _redact(value, self._secrets) for key, value in fields.items() if value is not None}
        if self._sanitize is not None:
            with _guard('脱敏'):
                return self._sanitize(data)
        return data

    def trace(self, name, *, user_id=None, session_id=None, tags=None, metadata=None, input=None):
        attributes = dict(trace_name=name, user_id=user_id, session_id=session_id,
                          tags=tags, metadata=metadata, environment=self.environment)
        return self._scope(attributes, name=name, as_type='span', input=input, metadata=metadata)

    def observation(self, name, *, as_type='span', input=None, metadata=None, model=None, model_parameters=None):
        return self._scope(None, name=name, as_type=as_type, input=input, metadata=metadata,
                           model=model, model_parameters=model_parameters)

    @contextmanager
    def _scope(self, attributes, **fields):
        if not self.enabled:
            yield ObservationHandle()
            return

        stack = ExitStack()
        if attributes is not None:
            with _guard('propagate_attributes'):
                from langfuse import propagate_attributes

                attrs = self._payload(**attributes)
                nonempty = {k: v for k, v in attrs.items() if v and not (isinstance(v, str) and v.isspace())}
                if nonempty:
                    stack.enter_context(propagate_attributes(**nonempty))

        observation = None
        with _guard('进入观测'):
            context = self._client.start_as_current_observation(**self._payload(**fields))
            observation = stack.enter_context(context)

        handle = ObservationHandle(observation, self._payload)
        try:
            yield handle
        except Exception as exc:
            with _guard('记录业务异常'):
                handle.update(level='ERROR', status_message=str(exc))
            raise
        finally:
            # 单独关闭上下文，避免 SDK 捕获原始业务异常或覆盖业务返回值。
            with _guard('退出观测'):
                stack.close()

    def score_current_trace(self, name, value, *, data_type=None, comment=None, metadata=None):
        if self.enabled:
            with _guard('score_current_trace'):
                self._client.score_current_trace(**self._payload(
                    name=name, value=value, data_type=data_type, comment=comment, metadata=metadata,
                ))

    def flush(self):
        if self.enabled:
            with _guard('flush'):
                self._client.flush()

    def shutdown(self):
        if self.enabled:
            with _guard('shutdown'):
                self._client.shutdown()
