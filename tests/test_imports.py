from __future__ import annotations
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from twincheck.cli import main as cli_main
from twincheck.contract import load_contract
from twincheck.imports import import_har, init_from_openapi


class ImportTests(unittest.TestCase):
    def test_openapi_generates_reviewable_stateful_sequence_and_toml(self):
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "Demo API", "version": "1.0.0"},
            "paths": {
                "/items": {
                    "post": {
                        "operationId": "createItem",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["sku"],
                                        "properties": {"sku": {"type": "string"}},
                                    }
                                }
                            },
                        },
                        "responses": {
                            "201": {
                                "description": "created",
                                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}},
                            }
                        },
                    }
                },
                "/items/{itemId}": {
                    "get": {
                        "operationId": "getItem",
                        "responses": {
                            "200": {
                                "description": "item",
                                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}},
                            }
                        },
                    }
                },
            },
            "components": {
                "schemas": {
                    "Item": {
                        "type": "object",
                        "properties": {
                            "itemId": {"type": "string"},
                            "sku": {"type": "string"},
                        },
                    }
                }
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            spec_path = root / "openapi.json"
            output = root / "generated"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            result = init_from_openapi(spec_path, output)
            sequence = json.loads((output / "openapi-sequence.json").read_text(encoding="utf-8"))
            self.assertEqual(result["sequence_steps"], 2)
            self.assertEqual(sequence["steps"][0]["capture"], {"itemId": "/body/itemId"})
            self.assertEqual(sequence["steps"][1]["path"], "/items/{{itemId}}")
            self.assertEqual(sequence["steps"][1]["depends_on"], ["createItem"])
            self.assertTrue((output / "openapi-schemas" / "createItem.schema.json").is_file())
            generated_config = (output / "twincheck.toml").read_text(encoding="utf-8")
            self.assertIn("[http]", generated_config)
            self.assertNotIn("[targets]", generated_config)

    def test_har_import_redacts_secrets_and_links_captured_ids(self):
        archive = {
            "log": {
                "entries": [
                    {
                        "request": {
                            "method": "POST",
                            "url": "http://localhost:8001/carts?access_token=super-secret",
                            "postData": {
                                "mimeType": "application/json",
                                "text": json.dumps({"name": "cart", "password": "dont-export"}),
                            },
                        },
                        "response": {
                            "content": {"mimeType": "application/json", "text": '{"id":"cart-123"}'}
                        },
                    },
                    {
                        "request": {
                            "method": "GET",
                            "url": "http://localhost:8001/carts/cart-123",
                        },
                        "response": {
                            "content": {"mimeType": "application/json", "text": '{"id":"cart-123"}'}
                        },
                    },
                ]
            }
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            har = root / "traffic.har"
            output = root / "sequence.json"
            har.write_text(json.dumps(archive), encoding="utf-8")
            result = import_har(har, output)
            sequence = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["steps"], 2)
            self.assertEqual(sequence["steps"][0]["body"]["password"], "<redacted>")
            self.assertEqual(sequence["steps"][1]["path"], "/carts/{{id}}")
            self.assertEqual(sequence["steps"][1]["depends_on"], ["har-step-1"])
            self.assertNotIn("super-secret", output.read_text(encoding="utf-8"))
            self.assertTrue(Path(str(output) + ".import.json").is_file())


    def test_openapi_crud_reordering_allof_nested_captures_and_v2_value_rules(self):
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "Orders API", "version": "1.0.0"},
            "paths": {
                # Deliberately declared before POST /orders to verify CRUD ordering.
                "/orders/{orderId}": {
                    "delete": {
                        "operationId": "deleteOrder",
                        "responses": {"204": {"description": "deleted"}},
                    },
                    "patch": {
                        "operationId": "updateOrder",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"note": {"type": "string"}},
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {
                                "description": "updated",
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/OrderEnvelope"}
                                    }
                                },
                            }
                        },
                    },
                    "get": {
                        "operationId": "getOrder",
                        "responses": {
                            "200": {
                                "description": "order",
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/OrderEnvelope"}
                                    }
                                },
                            }
                        },
                    },
                },
                "/orders": {
                    "post": {
                        "operationId": "createOrder",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["customer"],
                                        "properties": {"customer": {"type": "string"}},
                                    }
                                }
                            },
                        },
                        "responses": {
                            "201": {
                                "description": "created",
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/OrderEnvelope"}
                                    }
                                },
                            }
                        },
                    }
                },
            },
            "components": {
                "schemas": {
                    "BaseMeta": {
                        "type": "object",
                        "properties": {
                            "createdAt": {"type": "string", "format": "date-time"},
                            "code": {"type": "string", "pattern": "^ORD-[0-9]+$"},
                        },
                    },
                    "OrderEnvelope": {
                        "allOf": [
                            {"$ref": "#/components/schemas/BaseMeta"},
                            {
                                "type": "object",
                                "properties": {
                                    "data": {
                                        "type": "object",
                                        "properties": {
                                            "id": {"type": "string", "format": "uuid"},
                                        },
                                    },
                                    "items": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "sku": {"type": "string", "pattern": "^[A-Z]{3}-[0-9]{2}$"},
                                            },
                                        },
                                    },
                                },
                            },
                        ]
                    },
                }
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            spec_path = root / "orders.json"
            output = root / "out"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            result = init_from_openapi(spec_path, output)
            self.assertEqual(result["sequence_steps"], 4)
            self.assertEqual(result["skipped_for_unresolved_path_parameters"], 0)
            self.assertEqual(result["contract_value_rules"], 4)

            sequence = json.loads((output / "openapi-sequence.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [step["name"] for step in sequence["steps"]],
                ["createOrder", "getOrder", "updateOrder", "deleteOrder"],
            )
            self.assertEqual(sequence["steps"][0]["capture"], {"id": "/body/data/id"})
            for step in sequence["steps"][1:]:
                self.assertEqual(step["path"], "/orders/{{id}}")
                self.assertEqual(step["depends_on"], ["createOrder"])

            contract = load_contract(output / "compatibility-contract.json")
            rules = {ptr: rule.to_dict() for ptr, rule in contract.stdout.value_rules}
            self.assertEqual(rules["/body/data/id"], {"type": "uuid"})
            self.assertEqual(rules["/body/createdAt"], {"type": "iso8601"})
            self.assertEqual(rules["/body/code"], {"type": "regex", "pattern": "^ORD-[0-9]+$"})
            self.assertEqual(rules["/body/items/*/sku"], {"type": "regex", "pattern": "^[A-Z]{3}-[0-9]{2}$"})

    def test_openapi_omits_conflicting_value_rules_across_endpoints(self):
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "Conflict API", "version": "1.0.0"},
            "paths": {
                "/a": {
                    "get": {
                        "operationId": "getA",
                        "responses": {
                            "200": {
                                "description": "ok",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "tag": {"type": "string", "format": "uuid"},
                                                "ts": {"type": "string", "format": "date-time"},
                                            },
                                        }
                                    }
                                },
                            }
                        },
                    }
                },
                "/b": {
                    "get": {
                        "operationId": "getB",
                        "responses": {
                            "200": {
                                "description": "ok",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "tag": {"type": "string", "format": "date-time"},
                                            },
                                        }
                                    }
                                },
                            }
                        },
                    }
                },
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            spec_path = root / "conflict.json"
            output = root / "out"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            result = init_from_openapi(spec_path, output)
            self.assertEqual(result["contract_value_rules"], 1)
            contract = load_contract(output / "compatibility-contract.json")
            rules = {ptr: rule.to_dict() for ptr, rule in contract.stdout.value_rules}
            self.assertNotIn("/body/tag", rules)
            self.assertEqual(rules["/body/ts"], {"type": "iso8601"})

    def test_har_import_cli_flags_and_selective_vs_strict_query(self):
        origin = "http://localhost:8001"
        archive = {
            "log": {
                "entries": [
                    {
                        "request": {"method": "GET", "url": origin + "/static/app.css"},
                        "response": {"status": 200, "content": {"mimeType": "text/css", "text": ""}},
                    },
                    {
                        "request": {"method": "GET", "url": origin + "/api/debug/ping"},
                        "response": {"status": 200, "content": {"mimeType": "application/json", "text": "{}"}},
                    },
                    {
                        "request": {"method": "GET", "url": origin + "/api/items?page=3&token=secret-1"},
                        "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"id":"item-901"}'}},
                    },
                    {
                        "request": {"method": "GET", "url": origin + "/api/items/item-901?expand=full"},
                        "response": {"status": 200, "content": {"mimeType": "application/json", "text": "{}"}},
                    },
                ]
            }
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            har = root / "trace.har"
            out_default = root / "seq_default.json"
            out_strict = root / "seq_strict.json"
            har.write_text(json.dumps(archive), encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                rc1 = cli_main([
                    "import", "har", str(har),
                    "--output", str(out_default),
                    "--include-prefix", "/api/",
                    "--exclude-prefix", "/api/debug",
                ])
            self.assertEqual(rc1, 0)
            seq_default = json.loads(out_default.read_text(encoding="utf-8"))
            self.assertEqual(len(seq_default["steps"]), 2)
            self.assertIn("page=3", seq_default["steps"][0]["path"])
            self.assertNotIn("secret-1", out_default.read_text(encoding="utf-8"))
            self.assertEqual(seq_default["steps"][1]["path"], "/api/items/{{id}}?expand=full")

            with contextlib.redirect_stdout(io.StringIO()):
                rc2 = cli_main([
                    "import", "har", str(har),
                    "--output", str(out_strict),
                    "--include-prefix", "/api/",
                    "--exclude-prefix", "/api/debug",
                    "--redact-all-query",
                    "--max-steps", "1",
                ])
            self.assertEqual(rc2, 0)
            seq_strict = json.loads(out_strict.read_text(encoding="utf-8"))
            self.assertEqual(len(seq_strict["steps"]), 1)
            self.assertNotIn("page=3", seq_strict["steps"][0]["path"])
            meta = json.loads(Path(str(out_strict) + ".import.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["truncated_entries"], 1)


if __name__ == "__main__":
    unittest.main()
