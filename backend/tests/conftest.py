from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from app.config import Settings


def pytest_configure(config):
    # Importing app.main during collection initializes the global ASGI application.
    # Isolate it before collection, even when a developer has configured real accounts.
    directory = TemporaryDirectory(prefix='xingji-tests-')
    config.add_cleanup(directory.cleanup)
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setitem(Settings.model_config, 'env_file', None)
    for field in Settings.model_fields:
        patch.delenv(field.upper(), raising=False)
    patch.setenv('DATABASE_PATH', str(Path(directory.name) / 'bootstrap.sqlite3'))
