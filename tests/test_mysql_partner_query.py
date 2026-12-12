import asyncio
import json
import re
from contextlib import nullcontext
from decimal import Decimal
from unittest.mock import MagicMock

import httpx
import pyarrow as pa
import pytest

from backend.common.crypto import decrypt_password, encrypt_password
from backend.common.db import datasource_db
from backend.common.partner_query import PartnerQueryError
from backend.modules.catalog.services import datasource_service as service
from backend.semantics.execution.cache import to_ipc
from backend.semantics.execution.connectors import get_connector
from backend.semantics.execution.connectors.remote_http import ARROW_STREAM


EXTRA = {"connection_mode": "remote_http", "gateway_url": "https://partner.example/custom/sql",
         "remote_datasource": "reporting"}
ROW = {"id": 42, "db_type": "mysql", "database_name": "sales", "extra_config": EXTRA,
       "password": encrypt_password("test-only-token")}


@pytest.fixture
def gateway_url():
    return EXTRA["gateway_url"]


@pytest.fixture
def gateway(monkeypatch, gateway_url):
    client = httpx.Client

    def connect(handler):
        monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
        return get_connector("mysql", config={**ROW, "extra_config": {**EXTRA, "gateway_url": gateway_url}})

    return connect


@pytest.mark.parametrize("values", [[], [None], [Decimal("7.25")]])
@pytest.mark.parametrize("gateway_url", ["http://partner.example:8899/custom/run/?site=us",
                                         "https://partner.example/proxy/v2/query"])
def test_arrow_query_and_empty_schema(gateway, gateway_url, values):
    sql = "WITH s AS (SELECT amount FROM sales.orders WHERE tenant=3) SELECT amount FROM s LIMIT 5 OFFSET 1"
    expected = pa.table({"amount": pa.array(values, type=pa.decimal128(12, 2))})

    def handle(req):
        body = json.loads(req.content)
        assert req.method == "POST" and str(req.url) == gateway_url
        assert req.headers["Authorization"] == "Bearer test-only-token"
        assert req.headers["Accept"] == ARROW_STREAM
        assert len(body.pop("request_id")) == 32
        assert body == {"datasource": "reporting", "sql": sql, "max_rows": 5, "timeout_ms": 7000}
        return httpx.Response(200, headers={"Content-Type": ARROW_STREAM}, content=to_ipc(expected))

    assert gateway(handle).execute_pushdown(sql, timeout_sec=7, max_rows=5).equals(expected)


@pytest.mark.parametrize("status,code", [(400, "INVALID_REQUEST"), (401, "INVALID_TOKEN"),
                                        (403, "SOURCE_FORBIDDEN"), (422, "ROW_LIMIT_EXCEEDED"),
                                        (429, "SOURCE_BUSY"), (503, "DB_UNAVAILABLE"),
                                        (504, "QUERY_TIMEOUT"), (500, "EXECUTION_FAILED")])
def test_error_response_reaches_governed_api(monkeypatch, gateway, status, code):
    from backend.core import query_executor
    from backend.core.enforcer import PermissionResult
    from backend.modules.catalog.api import datasources as api

    requests = []

    def handle(req):
        body = json.loads(req.content)
        requests.append(body)
        return httpx.Response(status, json={"request_id": body["request_id"], "code": code,
                                            "message": "网关返回的消息"})

    gateway(handle)
    async def source(_):
        return ROW

    monkeypatch.setattr(api.datasource_service, "get_datasource_raw", source)
    monkeypatch.setattr(datasource_db, "get_datasource_by_id", lambda _: ROW)
    monkeypatch.setattr(query_executor, "_is_es_datasource", lambda _: False)
    monkeypatch.setattr("backend.core.query_gate.slot_for_datasource", lambda _: nullcontext())
    monkeypatch.setattr(query_executor, "secure_read_sql",
                        lambda sql, ds, uid, ws: (f"{sql} WHERE tenant_id = {uid}", PermissionResult()))
    monkeypatch.setattr(query_executor, "log_audit", lambda **kw: None)
    response = asyncio.run(api.execute_sql(42, {"sql": "SELECT id FROM orders"},
                                           user={"user_id": 7}, workspace_id=0))
    assert response.status_code == status
    assert len(requests) == 1 and "tenant_id = 7" in requests[0]["sql"]
    request_id = requests[0]["request_id"]
    assert response.headers["X-Request-ID"] == request_id
    assert json.loads(response.body) == {"request_id": request_id, "code": code, "message": "网关返回的消息"}


@pytest.mark.parametrize("bad,code", [("redirect", "INVALID_RESPONSE"), ("html", "INVALID_RESPONSE"),
                                     ("broken", "INVALID_RESPONSE"), ("timeout", "QUERY_TIMEOUT"),
                                     ("interrupt", "GATEWAY_UNAVAILABLE"), ("excess", "ROW_LIMIT_EXCEEDED")])
def test_failure_never_becomes_an_empty_table(gateway, bad, code):
    calls = []

    def handle(req):
        calls.append(req.url)
        if bad == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.example/"})
        if bad == "html":
            return httpx.Response(200, text="error")
        if bad == "timeout":
            raise httpx.ReadTimeout("timeout")
        if bad == "interrupt":
            raise httpx.ReadError("interrupted")
        encoded = to_ipc(pa.table({"x": [1, 2]}))
        return httpx.Response(200, headers={"Content-Type": ARROW_STREAM},
                              content=encoded if bad == "excess" else encoded[:16])

    with pytest.raises(PartnerQueryError) as caught:
        gateway(handle).execute_pushdown("SELECT x FROM orders", max_rows=1)
    assert caught.value.payload["code"] == code
    assert len(calls) == 1


@pytest.fixture
def metadata_cursor(monkeypatch):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(service, "get_metadata_conn", lambda: conn)
    monkeypatch.setattr(service, "datasource_cache", MagicMock())
    monkeypatch.setattr(service, "_validated_site_code", lambda value: "")
    monkeypatch.setattr(service, "_sync_query_gate", lambda _: None)
    monkeypatch.setattr(service, "_supports_column", lambda conn, col: True)
    cur.fetchone.return_value = None
    return cur


def test_create_update_and_missing_migration(monkeypatch, metadata_cursor):
    cur = metadata_cursor
    token = "long-token-" * 100
    data = {"name": "partner", "db_type": "mysql", "database_name": "sales", "extra_config": EXTRA,
            "gateway_token": token}
    asyncio.run(service.datasource_service.create_datasource(data))
    insert, args = cur.execute.call_args.args
    assert "extra_config" in insert and args[3:6] == ("", 0, "")
    assert decrypt_password(args[6]) == token and token not in repr(args)
    assert json.loads(args[-1]) == EXTRA
    cur.fetchone.return_value = {**ROW, "extra_config": None, "password": "old-password"}
    with pytest.raises(ValueError, match="Token"):
        asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": EXTRA}))
    asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": EXTRA, "gateway_token": token}))
    update, args = cur.execute.call_args.args
    assert "password = %s" in update and args[1:4] == ["", 0, ""]
    assert decrypt_password(args[4]) == token
    assert json.loads(args[-2]) == EXTRA
    monkeypatch.setattr(service, "_supports_column", lambda conn, col: False)
    with pytest.raises(ValueError, match="extra_config"):
        asyncio.run(service.datasource_service.create_datasource(data))
    cur.fetchone.return_value = {"db_type": "mysql", "database_name": "sales"}
    with pytest.raises(ValueError, match="extra_config"):
        asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": EXTRA}))


def test_keep_rotate_and_clear_token(metadata_cursor):
    cur = metadata_cursor
    cur.fetchone.return_value = ROW.copy()
    new_path = {**EXTRA, "gateway_url": "https://partner.example/new/path"}
    asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": new_path, "gateway_token": ""}))
    assert "password =" not in cur.execute.call_args.args[0]
    moved = {**EXTRA, "gateway_url": "http://another.example/api"}
    with pytest.raises(ValueError, match="重新填写"):
        asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": moved}))
    asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": moved, "gateway_token": "rotated"}))
    assert decrypt_password(cur.execute.call_args.args[1][4]) == "rotated"
    asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": None, "host": "db.example"}))
    query, args = cur.execute.call_args.args
    assert "password = %s" in query and args[2] == ""


def test_upgrade_existing_gateway_reference(metadata_cursor):
    legacy = {**ROW, "password": "", "extra_config": {"connection_mode": "remote_http",
              "gateway_ref": "us", "remote_datasource": "reporting"}}
    metadata_cursor.fetchone.return_value = legacy
    with pytest.raises(PartnerQueryError, match="数据源页面"):
        get_connector("mysql", config=legacy).execute_pushdown("SELECT 1")
    asyncio.run(service.datasource_service.update_datasource(42, {"extra_config": EXTRA, "gateway_token": "new"}))
    update, args = metadata_cursor.execute.call_args.args
    assert update.startswith("UPDATE adh_datasources") and args[-1] == 42
    assert json.loads(args[-2]) == EXTRA and decrypt_password(args[4]) == "new"


@pytest.mark.parametrize("bad_url", ["", "/relative", "ftp://host/path", "http://host:99999/path",
                                      "https://user:pass@host/run", "https://host/run#fragment"])
def test_reject_invalid_endpoint_before_persisting(metadata_cursor, bad_url):
    with pytest.raises(ValueError, match="地址"):
        asyncio.run(service.datasource_service.create_datasource({
            "name": "partner", "db_type": "mysql", "database_name": "sales", "gateway_token": "new",
            "extra_config": {**EXTRA, "gateway_url": bad_url},
        }))
    metadata_cursor.execute.assert_not_called()


def test_unreadable_token_never_leaves_backend(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(httpx, "Client", client)
    connector = get_connector("mysql", config={**ROW, "password": "invalid-stored-token"})
    with pytest.raises(PartnerQueryError, match="重新保存 Bearer Token") as exc:
        connector.execute_pushdown("SELECT 1")
    assert "invalid-stored-token" not in str(exc.value)
    client.assert_not_called()


def test_public_detail_and_list_hide_credentials(metadata_cursor, monkeypatch):
    metadata_cursor.fetchone.side_effect = lambda: ROW.copy()
    detail = asyncio.run(service.datasource_service.get_datasource(42))
    assert detail["password"] == "***" and detail["extra_config"] == EXTRA
    monkeypatch.setattr(service.datasource_service, "_ensure_default_datasource", lambda: None)
    metadata_cursor.fetchall.return_value = [{"id": 42, "extra_config": EXTRA}]
    rows = asyncio.run(service.datasource_service.list_datasources())
    query = metadata_cursor.execute.call_args.args[0]
    assert "*" not in query and "password" not in query.lower()
    assert rows[0]["extra_config"] == EXTRA
    raw = asyncio.run(service.datasource_service.get_datasource_raw(42))
    assert raw["password"] == ROW["password"]


def test_federation_refused_before_first_read(gateway, monkeypatch):
    from backend.semantics.execution.engine import SemanticEngine
    from backend.semantics.execution.connectors.mysql import MySQLConnector

    monkeypatch.setattr(MySQLConnector, "execute_pushdown", lambda *a, **kw: pytest.fail("unexpected read"))
    sources = [{"name": "a", "db_type": "mysql", "config": {"host": "direct"}, "tables": ["t"]},
               {"name": "b", "db_type": "mysql", "config": ROW, "tables": ["u"]}]
    for ordered in (sources, list(reversed(sources))):
        with pytest.raises(ValueError, match="联邦"):
            SemanticEngine().execute_federated("SELECT * FROM a.t JOIN b.u ON t.id=u.id", ordered)


def test_users_receive_only_their_rows_and_visible_columns(monkeypatch, gateway):
    from backend.core import query_executor
    from backend.core.enforcer import PermissionResult
    from backend.core.governed_query import governed_execute
    from backend.semantics.execution import shadow

    seen = []

    def handle(request):
        sql = json.loads(request.content)["sql"]
        seen.append(sql)
        uid = int(re.search(r"tenant_id\s*=\s*(\d+)", sql).group(1))
        rows = [] if uid == 9 else [{"id": uid, "private": "hidden", "phone": "123456789",
                                     "amount": Decimal("123456789012345678.90"), "blob": b"\xff"}]
        table = pa.Table.from_pylist(rows, schema=pa.schema([
            ("id", pa.int64()), ("private", pa.string()), ("phone", pa.string()),
            ("amount", pa.decimal128(22, 2)), ("blob", pa.binary())]))
        return httpx.Response(200, headers={"Content-Type": ARROW_STREAM}, content=to_ipc(table))

    gateway(handle)
    monkeypatch.setattr(shadow, "SHADOW_ENABLED", True)
    monkeypatch.setattr(datasource_db, "get_datasource_by_id", lambda _: ROW)
    monkeypatch.setattr(query_executor, "_is_es_datasource", lambda _: False)
    monkeypatch.setattr("backend.core.query_gate.slot_for_datasource", lambda _: nullcontext())
    monkeypatch.setattr(query_executor, "log_read_success_audit", lambda *args, **kw: None)
    monkeypatch.setattr(query_executor, "log_audit", lambda **kw: None)
    monkeypatch.setattr("backend.common.rls_loader.load_rls_policies_for_query",
                        lambda user_id, **kw: [{"row_filter": f"tenant_id = {user_id}", "tables": ["orders"]}])
    decision = PermissionResult()
    decision.hidden_columns = ["private"]
    decision.masked_columns = {"phone": "null"}
    monkeypatch.setattr(query_executor, "secure_read_sql", lambda sql, *args: (sql, decision))
    for uid in (7, 8, 9):
        result = governed_execute("SELECT * FROM orders", 42, uid, workspace_id=1)
        assert result["columns"] == ["id", "phone", "amount", "blob"]
        assert result["rows"] == ([] if uid == 9 else [
            {"id": uid, "phone": None, "amount": "123456789012345678.90", "blob": "/w=="}])
    assert len(seen) == 3


def test_probe_and_explain_use_the_same_gateway(monkeypatch, gateway):
    from backend.core.enforcer import PermissionResult, permission_enforcer
    from backend.core.query_executor import explain_query_with_permission

    seen = []

    def handle(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, headers={"Content-Type": ARROW_STREAM},
                              content=to_ipc(pa.table({"plan": ["ok"]})))

    gateway(handle)
    async def source(_):
        return ROW

    monkeypatch.setattr(service.datasource_service, "get_datasource_raw", source)
    monkeypatch.setattr(datasource_db, "get_datasource_by_id", lambda _: ROW)
    monkeypatch.setattr(permission_enforcer, "enforce_sql",
                        lambda **kw: (kw["sql"] + " WHERE tenant_id=7", PermissionResult()))
    assert asyncio.run(service.datasource_service.test_connection(42))["success"]
    assert explain_query_with_permission("SELECT id FROM orders", 42)
    assert [r["sql"] for r in seen] == ["SELECT 1 LIMIT 1", "EXPLAIN SELECT id FROM orders WHERE tenant_id=7"]
    assert seen[1]["max_rows"] == 200


def test_datasource_controls_address_and_response_budget(gateway):
    connector = gateway(lambda req: httpx.Response(
        200, headers={"Content-Type": ARROW_STREAM}, content=to_ipc(pa.table({"x": [1]}))))
    connector.config["extra_config"]["max_response_bytes"] = 16
    with pytest.raises(PartnerQueryError) as caught:
        connector.execute_pushdown("SELECT 1")
    assert caught.value.payload["code"] == "RESULT_TOO_LARGE"
    connector.config["extra_config"]["gateway_url"] = "ftp://other"
    with pytest.raises(PartnerQueryError) as caught:
        connector.execute_pushdown("SELECT 1")
    assert caught.value.payload["code"] == "GATEWAY_CONFIG"
