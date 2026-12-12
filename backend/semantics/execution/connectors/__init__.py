"""远程连接器工厂 —— 按数据源协议分派；不支持即 fail-loud（no-silent-degradation）。"""

from __future__ import annotations

from typing import Any

from backend.semantics.execution.connectors.base import RemoteConnector


def get_connector(db_type: str, datasource_id: int = 0, **kwargs: Any) -> RemoteConnector:
    db_type = (db_type or "mysql").lower()
    from backend.common.db.datasource_db import get_datasource_by_id, is_remote_http

    row = kwargs.get("config")
    if db_type == "mysql" and row is None and datasource_id and not kwargs.get("conn_factory"):
        row = get_datasource_by_id(datasource_id)
        if not row:
            raise ValueError(f"数据源不存在: datasource_id={datasource_id}")
        kwargs["config"] = row
    if row and is_remote_http(row):
        if db_type != "mysql":
            raise ValueError("远程 HTTP 查询仅支持 MySQL 数据源")
        from backend.semantics.execution.connectors.remote_http import RemoteHttpConnector

        return RemoteHttpConnector(row)
    if db_type in ("mysql", "doris"):
        from backend.semantics.execution.connectors.mysql import MySQLConnector

        return MySQLConnector(datasource_id=datasource_id, **kwargs)
    if db_type == "sls":
        # SLS 虽以 PG 协议接入，但**不支持 prepared statement**（只支持 simple query），
        # ADBC 驱动会走 describe prepared statement 而失败；故走 psycopg2 专用连接器。
        from backend.semantics.execution.connectors.sls import SlsConnector

        return SlsConnector(datasource_id=datasource_id, **kwargs)
    if db_type in ("postgres", "postgresql", "pg"):
        from backend.semantics.execution.connectors.postgres import PostgresConnector

        return PostgresConnector(datasource_id=datasource_id, **kwargs)
    raise ValueError(f"不支持的远程连接器 db_type={db_type!r}")


__all__ = ["RemoteConnector", "get_connector"]
