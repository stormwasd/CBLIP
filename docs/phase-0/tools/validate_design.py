"""Validate the phase-0 design artifacts offline; does not test a running API."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "contracts/openapi.json"
out = ROOT / "evidence/offline-validation.json"
out.parent.mkdir(exist_ok=True)
out.touch(exist_ok=True)  # The report links to itself and is finalized below.
spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
errors = []


def require(condition, message):
    if not condition:
        errors.append(message)


def resolve(pointer):
    current = spec
    for part in pointer[2:].split("/"):
        current = current[part.replace("~1", "/").replace("~0", "~")]
    return current


def walk(value):
    if isinstance(value, dict):
        if "$ref" in value:
            try:
                require(value["$ref"].startswith("#/"), "Unexpected external reference")
                resolve(value["$ref"])
            except (KeyError, TypeError):
                errors.append("Broken reference: " + value["$ref"])
        if value.get("type") == "object":
            require(set(value.get("required", [])) <= set(value.get("properties", {})),
                    "Required property missing from object")
        for child in value.values():
            walk(child)
    elif isinstance(value, list):
        for child in value:
            walk(child)


walk(spec)
operation_ids = []
for path, methods in spec["paths"].items():
    for method, operation in methods.items():
        operation_ids.append(operation["operationId"])
        expected_params = set(re.findall(r"\{([^}]+)\}", path))
        params = operation.get("parameters", [])
        actual_params = {p["name"] for p in params if p["in"] == "path" and p.get("required")}
        require(expected_params == actual_params, f"Path parameter mismatch: {method} {path}")
        require(bool(operation.get("x-required-action")), f"Missing action policy: {path}")
        require("401" in operation["responses"], f"Missing auth error: {path}")
        if method != "get":
            require(any(p["name"] == "Idempotency-Key" and p.get("required") for p in params),
                    f"Missing idempotency key: {path}")
        for response in operation["responses"].values():
            media = response.get("content", {}).get("application/json", {})
            if "example" in media:
                schema = resolve(media["schema"]["$ref"])
                require(set(schema.get("required", [])) <= set(media["example"]),
                        f"Example missing required fields: {path}")
require(len(operation_ids) == len(set(operation_ids)), "Duplicate operationId")
require(spec.get("security"), "Missing API security")

matrix = (ROOT / "01需求基线与验收矩阵.md").read_text(encoding="utf-8")
requirements = re.findall(r"^\| (R\d{2}) ", matrix, re.M)
require(requirements == [f"R{i:02}" for i in range(1, 29)], "Requirements are missing or duplicated")
for requirement in requirements:
    require("AC-" + requirement in matrix, "Missing acceptance ID: " + requirement)
require("AC-S09" in matrix and "两人实时共同编辑" in matrix, "Missing realtime collaboration requirement")

link_count = 0
for doc in [ROOT.parents[1] / "README.md", ROOT.parent / "项目分阶段实施计划.md", *ROOT.glob("*.md")]:
    require(doc.exists(), "Missing document: " + str(doc))
    if not doc.exists():
        continue
    text = doc.read_text(encoding="utf-8")
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
        if "://" in target or target.startswith("#"):
            continue
        link_count += 1
        require((doc.parent / target.split("#")[0]).exists(), f"Broken local link: {doc.name}: {target}")

result = {
    "status": "PASS" if not errors else "FAIL",
    "operations": len(operation_ids),
    "schemas": len(spec["components"]["schemas"]),
    "requirements": len(requirements),
    "local_links_checked": link_count,
    "errors": errors,
    "scope": "Offline design references, shape, examples and consistency only; not live API validation.",
}
out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(result, ensure_ascii=False, indent=2))
raise SystemExit(1 if errors else 0)
