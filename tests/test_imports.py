from __future__ import annotations
import json
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
