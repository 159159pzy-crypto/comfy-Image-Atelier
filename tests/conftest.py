"""统一把仓库根目录加入 sys.path,让每个测试文件都能独立运行。

此前只有部分测试文件自带 sys.path 引导,单独运行其余文件会
ModuleNotFoundError,全量运行能过只是收集顺序的副作用。
"""

import gc
import os
import sys
from itertools import count
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from anima_webui import builtin_pool_loader  # noqa: E402


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "builtin_pools: load the packaged pose/expression resources instead of the isolated test fixtures",
    )


# aiohttp 3.14's process-wide middleware cache keys include the Application.
# Even after TestServer.close(), one request can pin an entire workbench.
_web_test_count = count(1)


@pytest.fixture(autouse=True)
def _release_test_apps():
    yield
    module = sys.modules.get("aiohttp.web_app")
    cache = getattr(module, "_cached_build_middleware", None)
    clear = getattr(cache, "cache_clear", None)
    info = getattr(cache, "cache_info", None)
    if not callable(clear) or not callable(info) or not info().currsize:
        return
    clear()
    # Collect closed apps' handler cycles periodically, not after every test.
    if next(_web_test_count) % 32 == 0:
        gc.collect()


@pytest.fixture(scope="session", autouse=True)
def _isolate_dispatch_witness(tmp_path_factory):
    """Keep subprocesses and CLI tests out of the host's production state directory."""
    key = "ATELIER_BATCH_STATE_DIR"
    previous = os.environ.get(key)
    os.environ[key] = str(tmp_path_factory.mktemp("dispatch-state"))
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


@pytest.fixture(autouse=True)
def _isolate_packaged_pools(request, monkeypatch):
    """Keep the legacy small-fixture regression tests on their own pool data.

    The packaged 634-pose / 117-expression resources are part of the product.
    Tests that verify them opt in with ``@pytest.mark.builtin_pools``; every
    other test keeps the isolated Anima Tools fixture it was written against.
    """
    if request.node.get_closest_marker("builtin_pools"):
        return
    original = builtin_pool_loader.load_pool_default

    def isolated_load_pool_default(section, *, directory=None):
        return [], ""

    isolated_load_pool_default.__wrapped__ = original
    monkeypatch.setattr(builtin_pool_loader, "load_pool_default", isolated_load_pool_default)
