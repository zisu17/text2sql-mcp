"""BUILT_FROM reads: column impact through built columns, table lineage, definition columns, /read routes."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from starlette.testclient import TestClient

from text2sql_mcp.contracts import GraphError
from text2sql_mcp.graph_repository import GraphRepository


class Record:
    def __init__(self, value):
        self.value = value

    def data(self):
        return self.value


def key(schema, table, column=None):
    out = {"source_id": "databricks", "catalog": "olist", "schema": schema, "table": table}
    return {**out, "column": column} if column else out


class FakeTx:
    def __init__(self):
        self.cypher = []

    def run(self, cypher, params):
        self.cypher.append(cypher)
        if "ActiveVersion" in cypher:
            return [Record({"version": "v1", "roots": 1})]
        if "toString(c.removed_at) AS removed_at" in cypher and "RETURN c.name" in cypher:
            return [Record({"name": params["column"], "removed_at": None})]
        if "c.name AS through" in cypher:  # impact: one direct row, one through a Silver column
            base = {"dataset": "order_lines", "metric": "revenue", "status": "approved",
                    "roles": ["measure"], "role": "measure"}
            return [Record({**base, "field": "order_lines.price", "source_id": None, "catalog": None,
                            "schema": None, "table": None, "through": None}),
                    Record({**base, "field": "order_items.price", "source_id": "databricks",
                            "catalog": "olist", "schema": "silver", "table": "order_items", "through": "price"})]
        if "RETURN t.name AS name" in cypher:
            return [Record({"name": params["table"]})]
        if "MATCH path" in cypher:
            side = "silver" if "]->(o:Table)" in cypher else "gold"
            return [Record({**key(side, "order_items"), "dbt_name": "order_items", "depth": 1})]
        if "collect(DISTINCT f.ref)" in cypher:
            return [Record({**key("silver", "order_items", "price"), "removed_at": "2026-12-17T00:00:00Z",
                            "fields": ["order_lines.price"],
                            "metrics": [{"dataset": "order_lines", "metric": "revenue", "status": "approved"}]})]
        raise AssertionError(cypher)


def _repo():
    repo = GraphRepository.__new__(GraphRepository)
    repo.config = SimpleNamespace(tenant="olist_dbx", default_model="olist_sales")
    repo.tx = FakeTx()
    repo._read = lambda action, limit=None: action(repo.tx)
    return repo


class BuiltFromTest(unittest.TestCase):
    def test_column_impact_marks_metrics_reached_through_a_built_column(self):
        repo = _repo()
        out = repo.get_column_impact("databricks", "olist", "bronze", "order_items", "price")
        direct, through = out["impacts"]
        self.assertNotIn("through", direct)  # same shape as before for a column read directly
        self.assertEqual(through["through"], key("silver", "order_items", "price"))
        self.assertNotIn("removed_at", out["column"])
        self.assertTrue(any("BUILT_FROM*0..8" in c for c in repo.tx.cypher))

    def test_table_lineage_reports_both_sides_and_validates_depth(self):
        out = _repo().get_table_lineage("databricks", "olist", "bronze", "order_items", depth=2)
        self.assertEqual([t["schema"] for t in out["upstream"]], ["silver"])
        self.assertEqual([t["schema"] for t in out["downstream"]], ["gold"])
        self.assertEqual(out["table"], key("bronze", "order_items"))
        for bad in (0, 9, "3"):
            with self.assertRaises(GraphError):
                _repo().get_table_lineage("databricks", "olist", "bronze", "order_items", depth=bad)

    def test_definition_columns_lists_fields_metrics_and_removed_columns(self):
        out = _repo().get_definition_columns()
        (column,) = out["columns"]
        self.assertEqual((column["table"], column["column"], column["removed_at"]),
                         ("order_items", "price", "2026-12-17T00:00:00Z"))
        self.assertEqual(column["metrics"], [{"dataset": "order_lines", "metric": "revenue", "status": "approved"}])


class FakeReads:
    def get_table_lineage(self, source_id, catalog, schema, table, depth=3, model=None):
        return {"table": key(schema, table), "depth": depth}

    def get_definition_columns(self, model=None):
        return {"columns": [], "model": model}


class ReadRouteTest(unittest.TestCase):
    def test_read_routes_need_the_token_and_named_keys(self):
        token = "t" * 40
        env = {"MCP_PUBLIC_HOST": "mcp.example.test", "MCP_API_TOKEN": token}
        with patch.dict(os.environ, env):
            from text2sql_mcp.http_app import create_app
        app = create_app(env)
        auth = {"Authorization": f"Bearer {token}"}
        with TestClient(app, base_url="http://mcp.example.test") as client, \
                patch("text2sql_mcp.http_app.repository", return_value=FakeReads()):
            self.assertEqual(client.post("/read/table-lineage", json={}).status_code, 401)
            ok = client.post("/read/table-lineage", headers=auth, json={
                "source_id": "databricks", "catalog": "olist", "schema": "bronze", "table": "orders", "depth": 2})
            self.assertEqual((ok.status_code, ok.json()["depth"]), (200, 2))
            self.assertEqual(client.post("/read/definition-columns", headers=auth, json={}).json()["columns"], [])
            self.assertEqual(client.post("/read/table-lineage", headers=auth, json={"cypher": "x"}).status_code, 400)
            self.assertEqual(client.post("/read/table-lineage", headers=auth, json={"depth": "2"}).status_code, 400)
            self.assertEqual(client.post("/read/table-lineage", headers=auth, json={"table": "orders"}).status_code, 400)
            self.assertEqual(client.post("/read/anything", headers=auth, json={}).status_code, 404)
            self.assertEqual(client.get("/read/table-lineage", headers=auth).status_code, 405)


if __name__ == "__main__":
    unittest.main()
