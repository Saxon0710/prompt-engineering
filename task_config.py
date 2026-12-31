"""Task metadata and validation for an independently configured first version."""

import json
import re

from jsonschema import Draft202012Validator

from evaluation import critical_human_minimum, load_cases
from runtime import INPUT_VARIABLE, placeholder_for, reject_constant, unique_keys


DEFAULT_TASK = {
    "id": "customer-support", "name": "客服工单分类", "description": "按工单内容分类，或在信息不足时请求补充。",
    "input_label": "工单", "input_variable": INPUT_VARIABLE,
}
TASK_FIELDS = ("id", "name", "description", "input_label", "input_variable")
EVALUATION_ASSETS = ("schema", "suite", "rubric", "policy")


def valid_task_id(value):
    return re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", value) is not None and len(value) <= 48


def validate_task(task):
    if not valid_task_id(task["id"]):
        raise ValueError("任务标识须以小写字母开头，可包含小写字母、数字和连字符，最多 48 个字符。")
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,47}", task["input_variable"]):
        raise ValueError("输入变量名须以字母或下划线开头，可包含字母、数字和下划线，最多 48 个字符。")
    if not (1 <= len(task["name"]) <= 120 and 1 <= len(task["input_label"]) <= 64):
        raise ValueError("请填写任务名称和输入名称。")
    if len(task["description"]) > 300:
        raise ValueError("任务说明最多 300 个字符。")


def initial_settings(task):
    schema = {"type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"], "additionalProperties": False}
    rubric = {"dimensions": {
        "accuracy": {"0": "内容有误。", "1": "主要结果准确，但有次要错误。", "2": "内容准确。"},
        "completeness": {"0": "缺少关键信息。", "1": "主要要求已覆盖。", "2": "覆盖全部要求。"},
    }, "max_total": 4}
    policy = {"minimum_accuracy": 0.95, "minimum_format_compliance": 1.0, "minimum_human_mean": 3.5,
              "require_all_critical_cases": True}
    return {
        "version": "v1.0.0", "change": "首个版本", "system_prompt": "",
        "user_prompt": f"请处理以下{task['input_label']}。\n{placeholder_for(task['input_variable'])}",
        "model": {"name": "", "timeout_seconds": 30, "parameters": {}}, "suite": "",
        **{key: json.dumps(value, ensure_ascii=False, indent=2)
           for key, value in (("schema", schema), ("rubric", rubric), ("policy", policy))},
    }


def read_config_json(text, label):
    try:
        return json.loads(text.removeprefix("\ufeff"), object_pairs_hook=unique_keys, parse_constant=reject_constant)
    except ValueError as error:
        raise ValueError(f"{label} JSON 无效：{error}") from None


def suite_example(input_key):
    fields = {"ticket": "收不到验证码"} if input_key == "ticket" else {"input": "示例输入"}
    expected = {"status": "classified", "category": "account"} if input_key == "ticket" else {"result": "预期结果"}
    sample = {"id": "S01", **fields, "expected": expected, "tags": ["常规"], "critical": True,
              "human_review": True, "basis": "按照评分规则核对结果。"}
    return json.dumps(sample, ensure_ascii=False, separators=(",", ":"))


def validate_suite(suite_text, schema_text, input_key="input"):
    schema = read_config_json(schema_text, "输出约束")
    Draft202012Validator.check_schema(schema)
    return load_cases(suite_text, Draft202012Validator(schema), input_key)


def validate_evaluation_assets(settings, input_key="input"):
    cases = validate_suite(settings["suite"], settings["schema"], input_key)

    rubric = read_config_json(settings["rubric"], "评分规则")
    dimensions = rubric.get("dimensions") if isinstance(rubric, dict) else None
    if not dimensions or not isinstance(dimensions, dict) or any(
        not key.strip() or not isinstance(levels, dict) or set(levels) != {"0", "1", "2"}
        or any(not isinstance(desc, str) or not desc.strip() for desc in levels.values())
        for key, levels in dimensions.items()
    ):
        raise ValueError("评分规则需定义每个评分维度的 0、1、2 分说明。")
    if rubric.get("max_total") != len(dimensions) * 2:
        raise ValueError("评分满分必须等于维度数乘以 2。")

    policy = read_config_json(settings["policy"], "发布门槛")
    limits = {"minimum_accuracy": 1, "minimum_format_compliance": 1, "minimum_human_mean": rubric["max_total"]}
    if not isinstance(policy, dict) or type(policy.get("require_all_critical_cases")) is not bool:
        raise ValueError("发布门槛需包含布尔值 require_all_critical_cases。")
    for key, max_value in limits.items():
        value = policy.get(key)
        if key == "minimum_accuracy" and key in policy and value is None:
            continue
        if type(value) not in (int, float) or not 0 <= value <= max_value:
            raise ValueError(f"发布门槛 {key} 必须在 0 到 {max_value} 之间。")
    critical_human_minimum(policy, rubric["max_total"])
    if policy["minimum_accuracy"] is not None and all(case.get("match") == "human" for case in cases):
        raise ValueError("评测集仅包含人工评分样本时，请把 minimum_accuracy 设为 null。")
