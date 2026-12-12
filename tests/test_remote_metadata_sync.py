"""remote_http 数据源的网关 metadata 通道：客户端、同步分派、目录浏览。

契约与 mysql-mcp 侧计划 A §2 对齐（docs/partner-metadata-api-plan.md）：
operation="metadata"、action=list_tables|list_columns、JSON 响应带 X-Request-ID 回显。
"""
import json
from unittest.mock import MagicMock

import httpx
import pytest

from backend.common.crypto import encrypt_password
from backend.common.partner_query import PartnerQueryError, partner_metadata_request

EXTRA = {"connection_mode": "remote_http", "gateway_url": "https://partner.example/v1/open/partner",
         "remote_datasource": "test_alb"}
ROW = {"id": 42, "db_type": "mysql", "database_name": "stardb", "extra_config": EXTRA,
       "password": encrypt_password("test-only-token")}

TABLES_OK = {"request_id": None, "action": "list_tables",
             "tables": [{"name": "t_order_record", "comment": "订单记录"},
                        {"name": "t_user_customer", "comment": ""}]}
COLUMNS_OK = {"request_id": None, "action": "list_columns", "table": "t_order_record",
              "columns": [{"name": "id", "type": "bigint", "comment": "主键",
                           "key": "PRI", "nullable": False},
                          {"name": "note", "type": "varchar", "comment": None,
                           "key": "", "nullable": True}]}


@pytest.fixture
def gateway(monkeypatch):
    client = httpx.Client

    def connect(handler):
        monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))

    return connect


def test_list_tables_request_shape_and_response(gateway):
    seen = []

    def handle(req):
        body = json.loads(req.content)
        seen.append(body)
        assert req.headers["Authorization"] == "Bearer test-only-token"
        assert req.headers["Accept"] == "application/json"
        return httpx.Response(200, headers={"Content-Type": "application/json",
                                            "X-Request-ID": body["request_id"]},
                              json={**TABLES_OK, "request_id": body["request_id"]})

    gateway(handle)
    payload = partner_metadata_request(ROW, "list_tables")
    assert [t["name"] for t in payload["tables"]] == ["t_order_record", "t_user_customer"]
    body = seen[0]
    assert body["operation"] == "metadata" and body["action"] == "list_tables"
    assert body["datasource"] == "test_alb" and "table" not in body and "sql" not in body
    assert len(body["request_id"]) == 32


def test_list_columns_carries_table(gateway):
    def handle(req):
        body = json.loads(req.content)
        assert body["table"] == "t_order_record"
        return httpx.Response(200, headers={"Content-Type": "application/json",
                                            "X-Request-ID": body["request_id"]},
                              json={**COLUMNS_OK, "request_id": body["request_id"]})

    gateway(handle)
    payload = partner_metadata_request(ROW, "list_columns", table="t_order_record")
    assert [c["name"] for c in payload["columns"]] == ["id", "note"]


def test_list_columns_requires_table():
    with pytest.raises(PartnerQueryError, match="表名"):
        partner_metadata_request(ROW, "list_columns")


@pytest.mark.parametrize("status,code", [(403, "SOURCE_FORBIDDEN"), (503, "METADATA_UNAVAILABLE"),
                                         (400, "INVALID_REQUEST")])
def test_gateway_error_raises_partner_error(gateway, status, code):
    def handle(req):
        body = json.loads(req.content)
        return httpx.Response(status, json={"request_id": body["request_id"], "code": code,
                                            "message": "网关未开启元数据授权"})

    gateway(handle)
    with pytest.raises(PartnerQueryError) as caught:
        partner_metadata_request(ROW, "list_tables")
    assert caught.value.payload["code"] == code


def test_error_message_hides_token(gateway):
    def handle(req):
        body = json.loads(req.content)
        return httpx.Response(401, json={"request_id": body["request_id"], "code": "INVALID_TOKEN",
                                         "message": "token test-only-token 已失效"})

    gateway(handle)
    with pytest.raises(PartnerQueryError) as caught:
        partner_metadata_request(ROW, "list_tables")
    assert "test-only-token" not in str(caught.value)


def test_request_id_mismatch_is_protocol_error(gateway):
    def handle(req):
        body = json.loads(req.content)
        return httpx.Response(200, headers={"Content-Type": "application/json",
                                            "X-Request-ID": "0" * 32},
                              json={**TABLES_OK, "request_id": body["request_id"]})

    gateway(handle)
    with pytest.raises(PartnerQueryError) as caught:
        partner_metadata_request(ROW, "list_tables")
    assert caught.value.payload["code"] == "INVALID_RESPONSE"


def test_bad_gateway_config_fails_before_network(gateway):
    gateway(lambda req: pytest.fail("unexpected request"))
    with pytest.raises(PartnerQueryError) as caught:
        partner_metadata_request({**ROW, "extra_config": {**EXTRA, "gateway_url": "ftp://x/y"}},
                                 "list_tables")
    assert caught.value.payload["code"] == "GATEWAY_CONFIG"


# ---------------------------------------------------------------------------
# metadata_sync 分派
# ---------------------------------------------------------------------------

def test_remote_config_and_sync_dispatch(monkeypatch):
    from backend.modules.catalog.services import metadata_sync as ms

    monkeypatch.setattr(ms, "_get_doris_conn", lambda db=None: MagicMock())
    monkeypatch.setattr(ms, "_get_datasource_config",
                        lambda ds_id: {"db_type": "mysql", "connection_mode": "remote_http", "row": ROW})
    calls = []

    def fake_request(row, action, table=None):
        calls.append((action, table))
        return TABLES_OK if action == "list_tables" else COLUMNS_OK

    monkeypatch.setattr("backend.common.partner_query.partner_metadata_request", fake_request)
    applied = {}

    def fake_apply(ds_id, dst_conn, tables, fetch_columns):
        applied["tables"] = tables
        applied["columns"] = fetch_columns("t_order_record")
        return {"tables_deleted": [], "columns_deleted": 0}

    monkeypatch.setattr(ms, "_apply_sync", fake_apply)
    summary = ms.sync_metadata(42)
    assert summary == {"tables_deleted": [], "columns_deleted": 0}
    # 输出与直连 fetcher 同构（TABLE_NAME/COLUMN_NAME 键空间）
    assert applied["tables"] == [{"TABLE_NAME": "t_order_record", "TABLE_COMMENT": "订单记录"},
                                 {"TABLE_NAME": "t_user_customer", "TABLE_COMMENT": ""}]
    assert applied["columns"] == [
        {"COLUMN_NAME": "id", "DATA_TYPE": "bigint", "COLUMN_COMMENT": "主键",
         "COLUMN_KEY": "PRI", "IS_NULLABLE": "NO"},
        {"COLUMN_NAME": "note", "DATA_TYPE": "varchar", "COLUMN_COMMENT": "",
         "COLUMN_KEY": "", "IS_NULLABLE": "YES"}]
    assert calls == [("list_tables", None), ("list_columns", "t_order_record")]


def test_remote_empty_table_list_refused(monkeypatch):
    """网关返回空清单 → 拒收（不冒清空 adh_table_info 的险）。"""
    from backend.modules.catalog.services import metadata_sync as ms

    monkeypatch.setattr(ms, "_get_doris_conn", lambda db=None: MagicMock())
    monkeypatch.setattr("backend.common.partner_query.partner_metadata_request",
                        lambda row, action, table=None: {"tables": []})
    with pytest.raises(ValueError, match="未返回任何表"):
        ms._sync_remote_metadata(42, ROW)


def test_remote_table_relations_still_refused(monkeypatch):
    from backend.modules.catalog.services import metadata_sync as ms

    monkeypatch.setattr(ms, "_get_datasource_config",
                        lambda ds_id: {"db_type": "mysql", "connection_mode": "remote_http", "row": ROW})
    with pytest.raises(ValueError, match="外键"):
        ms.sync_table_relations(42)


# ---------------------------------------------------------------------------
# 目录浏览分派
# ---------------------------------------------------------------------------

def test_catalog_browse_uses_metadata_channel(monkeypatch):
    import asyncio

    from backend.modules.catalog.services import datasource_service as svc

    def fake_request(row, action, table=None):
        assert row is ROW
        return TABLES_OK if action == "list_tables" else COLUMNS_OK

    monkeypatch.setattr("backend.common.partner_query.partner_metadata_request", fake_request)
    # 直连工厂若被调用即失败（证明 remote 源不再走 pymysql）
    monkeypatch.setattr(svc.datasource_service, "get_datasource_conn_from_dict",
                        lambda ds: pytest.fail("unexpected direct connection"))
    tables = asyncio.run(svc.datasource_service._list_db_tables(ROW))
    assert tables[0]["TABLE_NAME"] == "t_order_record" and tables[0]["TABLE_ROWS"] is None
    columns = asyncio.run(svc.datasource_service._list_db_columns(ROW, "t_order_record"))
    assert columns[0] == {"COLUMN_NAME": "id", "DATA_TYPE": "bigint", "COLUMN_COMMENT": "主键",
                          "COLUMN_KEY": "PRI", "IS_NULLABLE": "NO"}
