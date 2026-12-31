"""Render role-separated prompts and validate the model response."""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parent
PROD = ROOT / "prod.txt"
INPUT_VARIABLE = "ticket_text_json"
RELEASE_ASSETS = ("system_prompt", "user_prompt", "schema", "suite", "rubric", "policy")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_version(version):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version) or len(version) > 64:
        raise ValueError(f"无效版本号：{version}")


def load_snapshot(version):
    validate_version(version)
    manifest = ROOT / "releases" / f"{version}.json"
    manifest_text = manifest.read_bytes().decode("utf-8")
    release = json.loads(manifest_text.removeprefix("\ufeff"))
    if release["version"] != version:
        raise ValueError(f"清单版本与文件名不一致：{version}")
    return {
        "manifest": manifest_text,
        "assets": {key: (ROOT / release[key]).read_bytes().decode("utf-8") for key in RELEASE_ASSETS},
    }


def describe_release(snapshot):
    manifest = snapshot["manifest"]
    release = json.loads(manifest.removeprefix("\ufeff"))
    files = {**snapshot["assets"], "manifest": manifest}
    release["sha256"] = {key: hashlib.sha256(content.encode("utf-8")).hexdigest() for key, content in files.items()}
    return release


def load_release(version):
    return describe_release(load_snapshot(version))


def get_validator(release, assets=None):
    schema = read_json(ROOT / release["schema"]) if assets is None else asset_json(assets, "schema")
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def asset_json(assets, key):
    return json.loads(assets[key].removeprefix("\ufeff"))


def placeholder_for(input_variable):
    return "{{" + input_variable + "}}"


def render_templates(system, template, value, input_variable=INPUT_VARIABLE):
    system = system.replace("\r\n", "\n").replace("\r", "\n").strip()
    template = template.replace("\r\n", "\n").replace("\r", "\n").strip()
    placeholder = placeholder_for(input_variable)
    if template.count(placeholder) != 1:
        raise ValueError(f"用户提示模板必须恰好包含一个 {placeholder}")
    user = template.replace(placeholder, json.dumps(value, ensure_ascii=False, allow_nan=False))
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def render_messages(release, ticket, assets=None):
    if assets is None:
        assets = {key: (ROOT / release[key]).read_text(encoding="utf-8") for key in ("system_prompt", "user_prompt")}
    return render_templates(assets["system_prompt"], assets["user_prompt"], ticket, release.get("input_variable", INPUT_VARIABLE))


def backend_id(release, adapter):
    model = release["model"]
    runtime_digest = sha256(Path(__file__))
    if model["name"] == "offline-demo":
        if "input_variable" in release:
            raise ValueError("离线演示模型仅用于客服工单。请为此任务配置模型适配器。")
        if adapter is not None:
            raise ValueError("离线模拟版本不接受 --adapter。请创建接入真实模型的新版本。")
        return {"kind": "offline-demo", "sha256": runtime_digest}
    if adapter is None:
        raise ValueError("此模型需要通过 --adapter 指定 Python 适配器。")
    adapter_digest = sha256(adapter)
    if model.get("adapter_sha256") != adapter_digest:
        raise ValueError("适配器哈希与发布清单不一致。")
    return {"kind": "python-adapter", "sha256": adapter_digest, "runtime_sha256": runtime_digest}


def demo_response(ticket, system_prompt):
    """A deterministic fixture for testing the workflow without a model."""
    ambiguous = "同样紧急" in ticket and "同等主要" in system_prompt
    if not ticket.strip() or ticket == "帮我处理一下" or ambiguous:
        return json.dumps({"status": "need_info", "category": None})
    category = "other"
    for keywords, matched in (
        (("账号", "验证码"), "account"),
        (("扣款", "扣了"), "billing"),
        (("500", "附件"), "technical"),
    ):
        if any(keyword in ticket for keyword in keywords):
            category = matched
            break
    return json.dumps({"status": "classified", "category": category})


def call_model(release, messages, schema, adapter):
    model = release["model"]
    request = {
        "messages": messages,
        "response_schema": schema,
        "model": model["name"],
        "parameters": model["parameters"],
    }
    try:
        result = subprocess.run(
            [sys.executable, str(adapter.resolve())],
            input=json.dumps(request, ensure_ascii=False),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=model["timeout_seconds"],
        )
    except subprocess.TimeoutExpired:
        return None, "adapter_timeout"
    if result.returncode:
        return None, f"adapter_exit_{result.returncode}"
    return result.stdout, None


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复 JSON 字段：{key}")
        result[key] = value
    return result


def reject_constant(token):
    raise ValueError(f"无效 JSON 常量：{token}")


def predict(release, ticket, validator, adapter=None, assets=None):
    messages = render_messages(release, ticket, assets)
    if adapter is None:
        raw, error = demo_response(ticket, messages[0]["content"]), None
    else:
        raw, error = call_model(release, messages, validator.schema, adapter)
    result = {"raw": raw, "parsed": None, "format_ok": False, "error": error}
    if error:
        return result
    try:
        parsed = json.loads(raw, object_pairs_hook=unique_keys, parse_constant=reject_constant)
    except ValueError:
        result["error"] = "invalid_json"
        return result
    result["parsed"] = parsed
    result["format_ok"] = validator.is_valid(parsed)
    if not result["format_ok"]:
        result["error"] = "schema_violation"
    return result
