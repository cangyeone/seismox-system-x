"""Generate or check the versioned API contract and complete operation inventory."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def artifacts():
    from backend.http.docs import contract

    schema = contract()
    lines = [
        "# HTTP 接口索引",
        "",
        "由 `scripts/export_api.py` 生成，请勿手工修改。请求字段、类型和约束见 [OpenAPI](openapi.json)，鉴权、返回结构和调用例子见 [API开发手册](API开发手册.md)。",
        "",
    ]
    for path, methods in sorted(schema["paths"].items()):
        for method, op in sorted(methods.items()):
            lines += [
                f"## {method.upper()} `{path}`",
                "",
                f"模块 `{op['x-module']}` · 权限 `{op['x-access']}` · 操作 `{op['operationId']}`",
                "",
                op["description"],
                "",
            ]
            for p in op.get("parameters", []):
                lines += [
                    f"- `{p['name']}`：{p['in']}，{'必填' if p.get('required') else '可选'}，`{json.dumps(p['schema'], ensure_ascii=False)}`"
                ]
            if "requestBody" in op:
                body = op["requestBody"]["content"]["application/json"]["schema"]
                lines += [
                    f"- JSON 请求体：`{body.get('$ref', json.dumps(body, ensure_ascii=False))}`"
                ]
            lines += [""]
    return {
        ROOT / "docs/openapi.json": json.dumps(
            schema, ensure_ascii=False, sort_keys=True, indent=2
        )
        + "\n",
        ROOT / "docs/API接口索引.md": "\n".join(lines),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for path, content in artifacts().items():
        if args.check:
            if not path.exists() or path.read_text() != content:
                raise SystemExit(
                    f"API contract drift: run python scripts/export_api.py ({path.name})"
                )
        else:
            path.write_text(content)
    print("API contract verified" if args.check else "API contract generated")


if __name__ == "__main__":
    main()
