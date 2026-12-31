"""Evaluate fixed samples, merge blind ratings, and check the release gate."""

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from runtime import asset_json, backend_id, describe_release, get_validator, load_snapshot, predict, sha256


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")


def sample_metrics(rows):
    total = len(rows)
    automated = [row["correct"] for row in rows if row["correct"] is not None]
    return {
        "sample_count": total,
        "accuracy_sample_count": len(automated),
        "accuracy": sum(automated) / len(automated) if automated else None,
        "format_compliance": sum(row["format_ok"] for row in rows) / total,
    }


def load_cases(text, validator, input_key="ticket"):
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cases, ids = [], set()
    for line_number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
            validate_case(case, validator, input_key)
            if case["id"] in ids:
                raise ValueError(f"样本 ID 重复：{case['id']}")
        except json.JSONDecodeError as error:
            raise ValueError(f"评测集第 {line_number} 行第 {error.colno} 列的 JSON 格式无效。") from None
        except ValueError as error:
            raise ValueError(f"请检查评测集第 {line_number} 行。{error}") from None
        ids.add(case["id"])
        cases.append(case)
    if not cases:
        raise ValueError("评测集不能为空。")
    if not any(case["human_review"] for case in cases):
        raise ValueError("评测集至少需要一条人工评分样本。")
    return cases


def validate_case(case, validator, input_key):
    if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip():
        raise ValueError("每条评测样本都需要非空的字符串 ID。")
    if not isinstance(case.get(input_key), str):
        raise ValueError(f"样本 {case['id']} 的 {input_key} 必须是文本。")
    if (not isinstance(case.get("tags"), list) or any(not isinstance(tag, str) for tag in case["tags"])
            or type(case.get("critical")) is not bool or type(case.get("human_review")) is not bool
            or (case["human_review"] and not isinstance(case.get("basis"), str))):
        raise ValueError(f"请检查样本 {case['id']} 的 tags、critical、human_review 和评分依据。")
    validate_match(case, validator)
    json.dumps(case, allow_nan=False)


def validate_match(case, validator):
    mode = case.get("match", "exact")
    expected = case.get("expected")
    if mode == "human":
        if not case["human_review"]:
            raise ValueError(f"仅人工评分的样本必须设置 human_review 为 true：{case['id']}")
    elif mode == "fields":
        if not isinstance(expected, dict) or not expected:
            raise ValueError(f"字段校验需要用 expected 提供非空对象：{case['id']}")
    elif mode == "any_of":
        if not isinstance(expected, list) or not expected or not all(validator.is_valid(value) for value in expected):
            raise ValueError(f"多答案校验需要用 expected 提供非空数组，每个答案均须符合输出约束：{case['id']}")
    elif mode == "exact":
        if "expected" not in case or not validator.is_valid(expected):
            raise ValueError(f"标准答案不符合输出约束：{case['id']}")
    else:
        raise ValueError(f"样本 match 必须为 exact、fields、any_of 或 human：{case['id']}")


def matches_expected(case, prediction, validator, input_key):
    mode = case.get("match")
    if mode == "human":
        return None
    expected, parsed = case["expected"], prediction["parsed"]
    if mode is None and input_key == "ticket" and isinstance(expected, dict):
        return isinstance(parsed, dict) and all(key in parsed and parsed[key] == value for key, value in expected.items())
    if not prediction["format_ok"]:
        return False

    def equals(actual, desired):
        return validator.evolve(schema={"const": desired}).is_valid(actual)

    if mode == "fields":
        return isinstance(parsed, dict) and all(key in parsed and equals(parsed[key], value) for key, value in expected.items())
    if mode == "any_of":
        return any(equals(parsed, value) for value in expected)
    return equals(parsed, expected)


def evaluate(version, out, adapter=None):
    run, packet, template = evaluate_snapshot(load_snapshot(version), adapter, out=out)
    write_evaluation(out, run, packet, template)
    return run


def write_evaluation(out, run, packet, template):
    write_json(out / "run.json", run)
    write_json(out / "review-packet.json", packet)
    write_json(out / "review-template.json", template)


def evaluate_snapshot(snapshot, adapter=None, *, out=None, progress=None):
    release = describe_release(snapshot)
    assets = snapshot["assets"]
    backend = backend_id(release, adapter)
    validator = get_validator(release, assets)
    input_key = "input" if "input_variable" in release else "ticket"
    cases = load_cases(assets["suite"], validator, input_key)
    rubric = asset_json(assets, "rubric")
    if out is not None:
        out.mkdir(parents=True, exist_ok=False)
    rows = []
    packet_cases = []
    if progress is not None:
        progress(0, len(cases))
    for case in cases:
        prediction = predict(release, case[input_key], validator, adapter, assets)
        correct = matches_expected(case, prediction, validator, input_key)
        rows.append({**case, **prediction, "correct": correct})
        if case["human_review"]:
            packet_cases.append({
                "id": case["id"],
                input_key: case[input_key],
                "basis": case["basis"],
                "response": prediction["raw"],
                "format_ok": prediction["format_ok"],
                "error": prediction["error"],
                **{key: case[key] for key in ("expected", "match") if key in case},
            })
        if progress is not None:
            progress(len(rows), len(cases))
    packet_id = uuid4().hex
    tags = sorted({tag for row in rows for tag in row["tags"]})
    run = {
        "packet_id": packet_id,
        "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
        "release": release,
        "backend": backend,
        "evaluator_sha256": sha256(Path(__file__)),
        "rubric": rubric,
        "policy": asset_json(assets, "policy"),
        "metrics": sample_metrics(rows),
        "by_tag": {tag: sample_metrics([row for row in rows if tag in row["tags"]]) for tag in tags},
        "rows": rows,
    }
    blank = {dimension: None for dimension in rubric["dimensions"]}
    packet = {"packet_id": packet_id, "rubric": rubric, "cases": packet_cases}
    template = {
        "packet_id": packet_id,
        "reviewer": "",
        "scores": {case["id"]: blank for case in packet_cases},
    }
    return run, packet, template


def validate_sheet(run, sheet, required_ids):
    if sheet["packet_id"] != run["packet_id"]:
        raise ValueError("评分表与评测包不匹配。")
    if not isinstance(sheet["reviewer"], str) or not sheet["reviewer"].strip():
        raise ValueError("请填写评分人标识。")
    if set(sheet["scores"]) != required_ids:
        raise ValueError("评分表中的样本 ID 与待评分样本不一致。")
    dimensions = set(run["rubric"]["dimensions"])
    for case_id, scores in sheet["scores"].items():
        if set(scores) != dimensions or any(type(value) is not int or value not in (0, 1, 2)
                                            for value in scores.values()):
            raise ValueError(f"{case_id} 的评分维度必须完整且均为 0、1 或 2。")


def attach_scores(run, first, second, adjudication=None, source="human"):
    review_ids = {row["id"] for row in run["rows"] if row["human_review"]}
    for sheet in (first, second):
        validate_sheet(run, sheet, review_ids)
    reviewers = {sheet["reviewer"].strip().casefold() for sheet in (first, second)}
    if len(reviewers) != 2:
        raise ValueError("两份独立评分必须来自不同评分人。")
    disagreements = review_disagreements(first, second)
    final = dict(first["scores"])
    if disagreements:
        if adjudication is None:
            raise ValueError(f"需要第三人裁决的样本：{', '.join(sorted(disagreements))}")
        validate_sheet(run, adjudication, disagreements)
        if adjudication["reviewer"].strip().casefold() in reviewers:
            raise ValueError("裁决人须不同于两位评分人。")
        final.update(adjudication["scores"])
    elif adjudication is not None:
        raise ValueError("当前评分没有需要裁决的分歧。")
    human_mean = sum(sum(scores.values()) for scores in final.values()) / len(final)
    human = {
        "source": source,
        "sample_count": len(final),
        "max_total": run["rubric"]["max_total"],
        "dimension_means": {
            dimension: sum(scores[dimension] for scores in final.values()) / len(final)
            for dimension in run["rubric"]["dimensions"]
        },
        "individual_reviews": [first, second],
        "adjudication": adjudication,
        "final_scores": final,
    }
    return {**run, "metrics": {**run["metrics"], "human_mean": human_mean}, "human_review": human}


def review_disagreements(first, second):
    return {case_id for case_id, scores in first["scores"].items() if scores != second["scores"][case_id]}


def check_promotion(baseline, candidate, allow_demo=False):
    result = check_initial_release(candidate) if baseline is None else comparison(baseline, candidate)
    if result["passed"] and not allow_demo and not ready_for_live_model(candidate):
        raise ValueError("演示报告不能发布。仅在演示仓库中使用 --allow-demo。")
    return result


def ready_for_live_model(candidate):
    return candidate["human_review"]["source"] == "human" and candidate["backend"]["kind"] == "python-adapter"


def validate_promotion(baseline, candidate, active, read_release):
    baseline_version = baseline["release"]["version"]
    release = candidate["release"]
    migration = release.get("migration")
    if migration is not None:
        if active != migration["source_version"]:
            raise ValueError("启用版本已变化，请从当前启用版本重新迁移。")
    elif active != baseline_version:
        raise ValueError("当前生产指针与已评测的基线不一致，请重新对比。")
    if release["parent"] != baseline_version:
        raise ValueError("候选清单的父版本与生产基线不一致。")
    for run in (baseline, candidate):
        evaluated = run["release"]
        if read_release(evaluated["version"]) != evaluated:
            raise ValueError(f"发布文件或内容哈希在评测后发生变化：{evaluated['version']}")


def case_passed(row):
    return row["format_ok"] and row["correct"] is not False


def critical_human_minimum(policy, max_total):
    key = "minimum_critical_human_score"
    if key not in policy:
        return policy["minimum_human_mean"] if policy["require_all_critical_cases"] else None
    minimum = policy[key]
    if type(minimum) not in (int, float) or not 0 <= minimum <= max_total:
        raise ValueError(f"发布门槛 {key} 必须在 0 到 {max_total} 之间。")
    return minimum


def critical_human_failures(candidate, minimum):
    if minimum is None:
        return []
    scores = candidate["human_review"]["final_scores"]
    failures = []
    for row in candidate["rows"]:
        if row["critical"] and row["human_review"]:
            case_id = row["id"]
            score = sum(scores[case_id].values()) if case_id in scores else None
            if score is None or score < minimum:
                failures.append({"id": case_id, "score": score})
    return sorted(failures, key=lambda failure: failure["id"])


def comparison(baseline, candidate):
    if "human_review" not in baseline or "human_review" not in candidate:
        raise ValueError("基线和候选版都需要先完成评分。")
    base_release, new_release = baseline["release"], candidate["release"]
    if base_release.get("task_id") != new_release.get("task_id"):
        raise ValueError("请选择同一个任务下的基线和候选评测。")
    migration = new_release.get("migration")
    if migration is not None:
        if new_release["version"] != migration["candidate_version"]:
            raise ValueError("请将迁移基线放在基线一栏，并选择对应的迁移候选。")
        if base_release["version"] != migration["baseline_version"] or base_release.get("migration") != migration:
            raise ValueError(f"此候选需要使用配对的迁移基线 {migration['baseline_version']}。")
    baseline_schema = base_release["sha256"].get("schema")
    if not baseline_schema or baseline_schema != new_release["sha256"].get("schema"):
        raise ValueError("基线和候选报告必须使用相同的输出约束（JSON Schema）。")
    comparable = (
        candidate["backend"] == baseline["backend"]
        and candidate["evaluator_sha256"] == baseline["evaluator_sha256"]
        and new_release["model"] == base_release["model"]
        and new_release.get("input_variable") == base_release.get("input_variable")
        and candidate["human_review"]["source"] == baseline["human_review"]["source"]
        and all(new_release["sha256"][key] == base_release["sha256"][key] for key in ("suite", "rubric", "policy"))
    )
    if not comparable:
        raise ValueError("两份报告必须使用同一模型、适配器、评测集、评测器、评分来源、评分规则和门槛。")
    base_rows = {row["id"]: row for row in baseline["rows"]}
    new_rows = {row["id"]: row for row in candidate["rows"]}
    if set(base_rows) != set(new_rows) or new_release["version"] == base_release["version"]:
        raise ValueError("两份报告需要包含相同样本 ID 和不同的版本号。")

    regressions = sorted(case_id for case_id, row in new_rows.items()
                         if case_passed(base_rows[case_id]) and not case_passed(row))
    critical_failures = sorted(case_id for case_id, row in new_rows.items() if row["critical"] and not case_passed(row))
    critical_regressions = [case_id for case_id in regressions if new_rows[case_id]["critical"]]
    result = gate_result(candidate, baseline, critical_failures, regressions, critical_regressions)
    if migration is not None:
        result["migration"] = migration
    return result


def check_initial_release(candidate):
    if candidate["release"].get("migration") is not None:
        raise ValueError("请使用配对的迁移基线检查此候选。")
    critical_failures = sorted(row["id"] for row in candidate["rows"] if row["critical"] and not case_passed(row))
    return gate_result(candidate, None, critical_failures, [], [])


def gate_result(candidate, baseline, critical_failures, regressions, critical_regressions):
    policy = candidate["policy"]
    reasons = []
    metrics = candidate["metrics"]
    changes = {}
    for metric in ("accuracy", "format_compliance", "human_mean"):
        value = metrics[metric]
        minimum = policy[f"minimum_{metric}"]
        if minimum is not None and (value is None or value < minimum):
            reasons.append(f"{metric}_below_minimum")
        if baseline is not None:
            previous = baseline["metrics"][metric]
            changes[metric] = value - previous if value is not None and previous is not None else None
            if minimum is not None and previous is not None and (value is None or value < previous):
                reasons.append(f"{metric}_below_baseline")
    if critical_regressions:
        reasons.append("critical_regression")
    if policy["require_all_critical_cases"] and critical_failures:
        reasons.append("critical_failure")
    minimum_critical = critical_human_minimum(policy, candidate["human_review"]["max_total"])
    human_failures = critical_human_failures(candidate, minimum_critical)
    if human_failures:
        reasons.append("critical_human_score_below_minimum")
    return {
        "passed": not reasons,
        "reasons": reasons,
        "baseline": baseline["release"]["version"] if baseline is not None else None,
        "candidate": candidate["release"]["version"],
        "score_source": candidate["human_review"]["source"],
        "policy": policy,
        "baseline_metrics": baseline["metrics"] if baseline is not None else None,
        "candidate_metrics": metrics,
        "changes": changes,
        "regressions": regressions,
        "critical_failures": critical_failures,
        "critical_regressions": critical_regressions,
        "minimum_critical_human_score": minimum_critical,
        "critical_human_failures": human_failures,
    }
