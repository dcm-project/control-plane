#!/usr/bin/env python3
"""Generate the OpenAPI projection for the pinned UDLM Machine.VM schema."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urldefrag, urljoin, unquote


ROOT = Path(__file__).resolve().parents[3]
BUNDLE = ROOT / "internal/udlm/machinevm/2.6.0"
OUTPUT = (
    ROOT
    / "api/catalog/v1alpha1/servicetypes/vm/udlm/machine-vm-fields.openapi.json"
)

UDLM_COMMIT = "b873489e5fca41c9fced2bda72853935165a1d15"
RESOURCE_TYPE = "Machine.VM"
TYPE_REF = "https://udlm.dev/registry/udlm/1.0/Machine.VM/2.6.0"

SCHEMA_FILES = {
    "https://udlm.dev/registry/udlm/1.0/Machine.VM/2.6.0": BUNDLE
    / "machine.vm.json",
    "https://udlm.dev/registry/udlm/1.0/common-elements.schema.json": BUNDLE
    / "common-elements.schema.json",
    "https://udlm.dev/registry/udlm/1.0/data-reference.schema.json": BUNDLE
    / "data-reference.schema.json",
}

PINNED_SHA256 = {
    "machine.vm.json": "982bcdf77e4658dea2a3ffab29dfb9827a56633be51b53a2286e2055e2742302",
    "common-elements.schema.json": "9a3f9dbdde06fddf79d9966cf0b29c4179126b02ef89dff1deaa97ebe31dbb60",
    "data-reference.schema.json": "078cadc871de9839f070a953f1031a549865ad2d0f8b3d38eacc6e0c33c7f638",
}

OAS_SCHEMA_KEYS = {
    "additionalProperties",
    "allOf",
    "anyOf",
    "default",
    "description",
    "enum",
    "example",
    "exclusiveMaximum",
    "exclusiveMinimum",
    "format",
    "items",
    "maximum",
    "maxItems",
    "maxLength",
    "maxProperties",
    "minimum",
    "minItems",
    "minLength",
    "minProperties",
    "multipleOf",
    "not",
    "nullable",
    "oneOf",
    "pattern",
    "properties",
    "readOnly",
    "required",
    "title",
    "type",
    "uniqueItems",
    "writeOnly",
}

META_SCHEMA_KEYS = {"$comment", "$defs", "$id", "$schema"}


def read_documents() -> tuple[dict[str, dict], dict[str, str]]:
    documents: dict[str, dict] = {}
    hashes: dict[str, str] = {}
    for uri, path in SCHEMA_FILES.items():
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        expected = PINNED_SHA256[path.name]
        if digest != expected:
            raise ValueError(
                f"{path.relative_to(ROOT)} has SHA-256 {digest}; expected {expected}"
            )
        document = json.loads(raw)
        if document.get("$id") != uri:
            raise ValueError(f"{path.relative_to(ROOT)} has an unexpected $id")
        documents[uri] = document
        hashes[path.name] = digest
    return documents, hashes


def pointer_value(document: dict, fragment: str) -> dict:
    if not fragment:
        return document
    if not fragment.startswith("/"):
        raise ValueError(f"unsupported JSON Pointer fragment #{fragment}")

    value = document
    for raw_token in fragment[1:].split("/"):
        token = unquote(raw_token).replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            value = value[int(token)]
        else:
            value = value[token]
    if not isinstance(value, dict):
        raise ValueError(f"schema reference #{fragment} does not point to an object")
    return value


def component_prefix(document_uri: str) -> str:
    if document_uri == TYPE_REF:
        return "MachineVM"
    if document_uri.endswith("/common-elements.schema.json"):
        return "CommonElements"
    if document_uri.endswith("/data-reference.schema.json"):
        return "DataReference"
    raise ValueError(f"no OpenAPI component prefix for {document_uri}")


def component_name(document_uri: str, fragment: str) -> str:
    leaf = fragment.split("/")[-1] if fragment else "Root"
    leaf = leaf.replace("~1", "/").replace("~0", "~")
    words = re.findall(r"[A-Za-z0-9]+", leaf)
    suffix = "".join(word[:1].upper() + word[1:] for word in words) or "Root"
    key = f"{document_uri}#{fragment}"
    digest = hashlib.sha256(key.encode()).hexdigest()[:8]
    return f"{component_prefix(document_uri)}{suffix}_{digest}"


class OpenAPIProjection:
    def __init__(self, documents: dict[str, dict]):
        self.documents = documents
        self.components: dict[str, dict] = {"MachineVMFields": {}}
        self.registered: dict[str, str] = {}

    def add_reference(self, ref: str, source_uri: str) -> dict:
        target_uri, fragment = urldefrag(urljoin(source_uri, ref))
        if target_uri not in self.documents:
            raise ValueError(f"schema ref resolves outside the pinned bundle: {ref}")
        name = component_name(target_uri, fragment)
        key = f"{target_uri}#{fragment}"
        if key not in self.registered:
            self.registered[key] = name
            self.components[name] = {}
            target = pointer_value(self.documents[target_uri], fragment)
            self.components[name] = self.convert_schema(target, target_uri)
        return {"$ref": f"#/components/schemas/{name}"}

    def convert_schema(self, schema: dict, source_uri: str) -> dict:
        if "$ref" in schema:
            reference = self.add_reference(schema["$ref"], source_uri)
            sibling_keys = [key for key in schema if key != "$ref"]
            if not sibling_keys:
                return reference
            siblings = {
                key: value for key, value in schema.items() if key != "$ref"
            }
            return {
                "allOf": [reference],
                **self.convert_schema(siblings, source_uri),
            }

        output: dict = {}
        for key, value in schema.items():
            if key in META_SCHEMA_KEYS:
                continue
            if key == "const":
                output["enum"] = [value]
            elif key == "examples":
                if value:
                    output["example"] = value[0]
            elif key == "read_only":
                output["readOnly"] = value
            elif key == "reference_data_type":
                output["x-udlm-reference-data-type"] = value
            elif key in {"exclusiveMinimum", "exclusiveMaximum"}:
                self.convert_exclusive_bound(output, key, value)
            elif key == "type" and isinstance(value, list):
                non_null = [item for item in value if item != "null"]
                if len(non_null) != 1:
                    raise ValueError(f"OpenAPI 3.0 cannot represent type union: {value}")
                output["type"] = non_null[0]
                output["nullable"] = len(non_null) != len(value)
            elif key == "properties":
                output[key] = {
                    property_name: self.convert_schema(property_schema, source_uri)
                    for property_name, property_schema in value.items()
                }
            elif key in {"items", "additionalProperties", "not"}:
                output[key] = (
                    self.convert_schema(value, source_uri)
                    if isinstance(value, dict)
                    else value
                )
            elif key in {"allOf", "anyOf", "oneOf"}:
                output[key] = [
                    self.convert_schema(item, source_uri) for item in value
                ]
            elif key in OAS_SCHEMA_KEYS:
                output[key] = value
            elif key.startswith("x-"):
                output[key] = value
            else:
                raise ValueError(f"unsupported UDLM schema keyword: {key}")
        return output

    @staticmethod
    def convert_exclusive_bound(output: dict, key: str, value) -> None:
        bound_name = "minimum" if key == "exclusiveMinimum" else "maximum"
        if isinstance(value, bool):
            output[key] = value
            return
        if bound_name in output and output[bound_name] != value:
            raise ValueError(
                f"cannot safely convert {key} alongside {bound_name}"
            )
        output[bound_name] = value
        output[key] = True

    def build(self, hashes: dict[str, str]) -> dict:
        machine_schema = self.documents[TYPE_REF]
        machine_spec = machine_schema.get("spec")
        if not isinstance(machine_spec, dict):
            raise ValueError("pinned Machine.VM schema has no spec object")
        self.components["MachineVMFields"] = self.convert_schema(
            machine_spec, TYPE_REF
        )
        self.apply_dcm_v1_constraints()
        self.components["MachineVMFields"]["description"] = (
            "UDLM Machine.VM spec fields. Generated from the pinned schema bundle "
            "with the documented DCM v1 authorized_keys limits."
        )
        return {
            "openapi": "3.0.4",
            "info": {
                "title": "UDLM Machine.VM fields",
                "version": "2.6.0",
                "description": "Generated OpenAPI projection; runtime validation uses the pinned UDLM JSON Schema.",
                "x-udlm-resource-type": RESOURCE_TYPE,
                "x-udlm-type-ref": TYPE_REF,
                "x-udlm-source-commit": UDLM_COMMIT,
                "x-udlm-schema-sha256": hashes,
                "x-dcm-v1-overrides": {
                    "authorized_keys": (
                        "At most one inline public key is accepted; credential_ref "
                        "is not supported."
                    )
                },
            },
            "paths": {},
            "components": {"schemas": self.components},
        }

    def apply_dcm_v1_constraints(self) -> None:
        properties = self.components["MachineVMFields"].get("properties", {})
        authorized_keys = properties.get("authorized_keys")
        if not isinstance(authorized_keys, dict):
            raise ValueError("pinned Machine.VM schema has no authorized_keys array")
        items = authorized_keys.get("items")
        if not isinstance(items, dict):
            raise ValueError("authorized_keys items schema is not an object")
        key_properties = items.get("properties")
        if not isinstance(key_properties, dict) or "public_key" not in key_properties:
            raise ValueError("authorized_keys no longer defines inline public_key")
        alternatives = items.get("oneOf")
        if not isinstance(alternatives, list) or len(alternatives) != 2:
            raise ValueError("authorized_keys options changed; review DCM v1 limits")
        items.pop("oneOf")
        items["required"] = ["public_key"]
        key_properties.pop("credential_ref", None)
        authorized_keys["maxItems"] = 1
        authorized_keys["description"] = (
            "At most one SSH key by value is accepted in DCM v1. "
            "The login is optional; credential_ref is not supported."
        )


def render() -> str:
    documents, hashes = read_documents()
    projection = OpenAPIProjection(documents).build(hashes)
    return json.dumps(projection, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail if the generated projection is missing or stale",
    )
    args = parser.parse_args()

    try:
        generated = render()
        if args.check:
            if not OUTPUT.exists() or OUTPUT.read_text() != generated:
                print(f"stale generated schema: {OUTPUT.relative_to(ROOT)}", file=sys.stderr)
                return 1
            return 0
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(generated)
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        print(f"cannot generate UDLM Machine.VM OpenAPI projection: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
