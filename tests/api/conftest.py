# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""隔离同一进程内的应用启动与鉴权用例。"""

from collections.abc import Iterator

import pytest

from docrestore.api import auth


@pytest.fixture(autouse=True)
def _restore_auth_globals() -> Iterator[None]:
    """create_app 与直接配置都会改写模块状态。恢复环境变量不能撤销这次写入。"""
    saved = auth._API_TOKEN, auth._INSECURE_MODE, auth._TOKEN_SOURCE
    try:
        yield
    finally:
        auth._API_TOKEN, auth._INSECURE_MODE, auth._TOKEN_SOURCE = saved
