"""模型输出进下游 sink 的最后一公里：SQL 与 shell。

``render_html.py`` 解决了 HTML / CSV；这里补上 SQL 与 shell。共同原则只有一条：
**模型输出永远是值，不是语法**——值走参数绑定 / argv 列表，语法（标识符、命令名）
走白名单。绝不把模型输出拼进语句文本或交给 shell 解释。
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class UnsafeSinkError(ValueError):
    """模型输出被当成语法，拒下放到 sink；调用方应记录并降级，而不是重试。"""


def sql_ident(name: str, *, allowed: Iterable[str] | None = None) -> str:
    """校验并引用一个 SQL 标识符（表名 / 列名）——标识符不能参数绑定，只能白名单。

    只接受 ``[A-Za-z_][A-Za-z0-9_]*`` 且长度 ≤ 64；给了 ``allowed`` 时还必须在其中。
    返回带双引号的标识符，可直接拼进语句。
    """
    if not isinstance(name, str) or len(name) > 64 or not _IDENT.match(name):
        raise UnsafeSinkError(f"非法 SQL 标识符: {name!r}")
    if allowed is not None and name not in set(allowed):
        raise UnsafeSinkError(f"SQL 标识符不在白名单: {name!r}")
    return f'"{name}"'


def query(
    conn: sqlite3.Connection,
    statement: str,
    params: Mapping[str, Any] | None = None,
) -> list[tuple[Any, ...]]:
    """执行一条带命名参数（``:name``）的 SQL，模型给的值只经 ``params`` 进入。

    不接受多条语句（提前拒绝 ``;``：语句里不该出现值字面量，所有值走 ``params``）。
    值里的引号、分号、注释符在绑定后只是数据。
    """
    if not isinstance(statement, str) or not statement.strip():
        raise UnsafeSinkError("SQL 语句不能为空")
    if ";" in statement:
        raise UnsafeSinkError("只允许单条 SQL 语句")
    values = dict(params) if params else {}
    return conn.execute(statement, values).fetchall()


def run_command(
    argv: Sequence[str],
    *,
    allowed: Iterable[str],
    timeout_s: float = 10.0,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """按 argv 列表执行命令（``shell=False``），命令名必须在白名单内。

    - 模型给的参数只作为 argv 元素传入，``;`` / ``|`` / ``$(...)`` / 反引号都不被解释
    - 命令名（取 basename）必须命中 ``allowed``，防止模型换个可执行文件
    - 白名单粒度是命令名：若允许 ``python3`` / ``sh`` 这类可执行任意代码的解释器，
      等于放行一切——要么不给它们白名单，要么在调用方再按参数收紧
    - ``timeout_s`` 到点抛 ``subprocess.TimeoutExpired``，由调用方决定降级
    """
    if not argv:
        raise UnsafeSinkError("argv 不能为空")
    args = [str(a) for a in argv]
    name = os.path.basename(args[0])
    if name not in set(allowed):
        raise UnsafeSinkError(f"命令不在白名单: {name!r}")
    return subprocess.run(
        args,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        check=False,
    )