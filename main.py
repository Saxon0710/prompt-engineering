"""CLI for evaluation, blind review, comparison, promotion, and inference."""

import argparse
import json
import os
import sys
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema.exceptions import SchemaError
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError

from data_archive import export_archive, import_archive, load_archive
from evaluation import (
    attach_scores, check_promotion, comparison, evaluate, evaluate_snapshot, validate_promotion, write_evaluation, write_json,
)
from runtime import PROD, backend_id, describe_release, get_validator, load_release, predict, read_json
from storage import Store
from task_config import DEFAULT_TASK
from team_access import ROLES, TeamAccounts


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def active_version():
    return PROD.read_text(encoding="utf-8-sig").strip()


def saved_comparison(args, store=None):
    candidate = read_json(args.candidate)
    if store is not None:
        baseline_id = read_json(args.baseline)["packet_id"] if args.baseline else None
        return store.compare(baseline_id, candidate["packet_id"])
    if args.baseline is None:
        raise ValueError("文件模式需要基线和候选评测。")
    return comparison(read_json(args.baseline), candidate)


def compare(args, store=None):
    result = saved_comparison(args, store)
    if args.out is not None:
        write_json(args.out, result)
    print_json(result)
    return 0 if result["passed"] else 1


def promote(args, store=None):
    candidate = read_json(args.candidate)
    if store is not None:
        baseline_id = read_json(args.baseline)["packet_id"] if args.baseline else None
        result = store.publish(baseline_id, candidate["packet_id"], args.allow_demo,
                               expected_revision=args.expected_revision)
        print_json(result)
        return 0 if result["passed"] else 1

    if args.expected_revision is not None:
        raise ValueError("--expected-revision 仅用于数据库模式。")
    if args.baseline is None:
        raise ValueError("文件模式需要基线和候选评测。")
    baseline = read_json(args.baseline)
    result = check_promotion(baseline, candidate, args.allow_demo)
    if not result["passed"]:
        print_json(result)
        return 1
    lock = PROD.with_suffix(".lock")
    with lock.open("x", encoding="utf-8"):
        pass
    try:
        validate_promotion(baseline, candidate, active_version(), load_release)
        with TemporaryDirectory(prefix="prod-", dir=PROD.parent) as temporary:
            staged = Path(temporary) / PROD.name
            staged.write_text(result["candidate"] + "\n", encoding="utf-8")
            os.replace(staged, PROD)
    finally:
        lock.unlink()
    print_json({"previous": result["baseline"], "active": result["candidate"], "score_source": result["score_source"]})
    return 0


def offline_demo(out):
    hands_on_scores = {
        "v1.0.0": {"E01": 2, "E05": 2, "E07": 0, "E08": 2},
        "v1.1.0": {"E01": 2, "E05": 2, "E07": 2, "E08": 2},
    }
    reports = []
    for version, sample_scores in hands_on_scores.items():
        run_dir = out / version
        run = evaluate(version, run_dir)
        scores = {case_id: {"evidence": score, "routing": score} for case_id, score in sample_scores.items()}
        first = {"packet_id": run["packet_id"], "reviewer": "demo-1", "scores": scores}
        second = {**first, "reviewer": "demo-2"}
        scored = attach_scores(run, first, second, source="demo")
        write_json(run_dir / "scored.json", scored)
        reports.append(scored)
    result = comparison(*reports)
    write_json(out / "comparison.json", result)
    print_json(result)
    return 0 if result["passed"] else 1


def add_comparison_inputs(parser):
    parser.add_argument("baseline", type=Path, nargs="?", help="在数据库中检查首发时可省略")
    parser.add_argument("candidate", type=Path)


def cli_password(prompt):
    if not sys.stdin.isatty():
        raise ValueError("请输入终端中的密码提示，密码不会回显。")
    return getpass(prompt)


def cli_identity(team, username, permission):
    if not team.enabled():
        return None
    if not username:
        raise ValueError("此数据库已启用团队账号，请在子命令前加 --user <账号>。")
    account = team.authenticate(username, cli_password("账号密码："))
    team.require(account, permission)
    return account["username"]


def build_parser():
    parser = argparse.ArgumentParser(description="prompt-optimize-engineering 提示词版本管理和评测")
    parser.add_argument("--task", default=DEFAULT_TASK["id"], help="数据库中的任务标识")
    parser.add_argument("--user", help="团队模式下执行命令的账号")
    actions = parser.add_subparsers(dest="command", required=True)

    demo = actions.add_parser("demo", help="离线运行基线、候选、演示评分和门禁")
    demo.add_argument("--out", type=Path, required=True)

    evaluation = actions.add_parser("evaluate", help="运行固定评测集并生成盲评材料")
    evaluation.add_argument("version")
    evaluation.add_argument("--out", type=Path, required=True)
    evaluation.add_argument("--adapter", type=Path)

    score = actions.add_parser("score", help="合并两份独立评分和可选的分歧裁决")
    score.add_argument("run", type=Path)
    score.add_argument("first", type=Path)
    score.add_argument("second", type=Path)
    score.add_argument("--adjudication", type=Path)
    score.add_argument("--out", type=Path, required=True)

    diff = actions.add_parser("compare", help="比较两个已评分版本并检查门槛")
    add_comparison_inputs(diff)
    diff.add_argument("--out", type=Path)

    activation = actions.add_parser("promote", help="通过门禁后原子更新本地 prod.txt")
    add_comparison_inputs(activation)
    activation.add_argument("--allow-demo", action="store_true")
    activation.add_argument("--expected-revision", type=int, help="数据库中的预期发布状态修订号")

    rollback = actions.add_parser("rollback", help="回滚到任务曾启用过的版本并记录原因")
    rollback.add_argument("version", help="回滚目标版本")
    rollback.add_argument("--from", dest="expected_active", required=True, help="预期的当前启用版本")
    rollback.add_argument("--reason", required=True, help="回滚原因")
    rollback.add_argument("--expected-revision", type=int, help="数据库中的预期发布状态修订号")

    for name, help_text in (
        ("export-task", "导出数据库中的单个任务"), ("import-task", "导入任务归档"),
        ("backup", "备份数据库工作区"), ("restore", "将工作区备份恢复到空数据库"),
    ):
        archive = actions.add_parser(name, help=help_text)
        archive.add_argument("file", type=Path, help="归档 JSON 文件")
    actions.add_parser("db-upgrade", help="应用数据库结构升级")
    account = actions.add_parser("create-user", help="创建团队账号")
    account.add_argument("username", help="新账号")
    account.add_argument("--role", required=True, choices=tuple(ROLES), help="账号角色")

    inference = actions.add_parser("infer", help="使用任务的当前启用版本执行推理")
    source = inference.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", "--ticket", dest="ticket")
    source.add_argument("--input-file", "--ticket-file", dest="ticket_file", type=Path)
    inference.add_argument("--adapter", type=Path)
    return parser


def run(args):
    if args.command == "demo":
        if args.task != DEFAULT_TASK["id"]:
            raise ValueError("内置 demo 面向客服工单分类。")
        return offline_demo(args.out)
    store = None
    if args.command == "create-user":
        if not os.environ.get("PROMPT_DATABASE_URL"):
            raise ValueError("请先设置 PROMPT_DATABASE_URL，指定账号所属数据库。")
        store = Store()
        store.initialize()
        team = TeamAccounts(store)
        actor = cli_identity(team, args.user, "manage")
        password = cli_password("新密码：")
        if password != cli_password("再次输入新密码："):
            raise ValueError("两次输入的密码不同。")
        username = team.create(args.username, password, args.role, actor=actor)
        print_json({"username": username, "role": args.role})
        return 0

    archive_commands = {"export-task", "import-task", "backup", "restore", "db-upgrade"}
    if args.command in archive_commands:
        if not os.environ.get("PROMPT_DATABASE_URL"):
            raise ValueError("请先设置 PROMPT_DATABASE_URL，指定数据维护命令使用的数据库。")
        store = Store()
        version = store.initialize(bootstrap=args.command not in {"import-task", "restore"})
        actor = cli_identity(TeamAccounts(store), args.user, "manage")
        if args.command == "db-upgrade":
            print_json({"schema_version": version})
        elif args.command in {"export-task", "backup"}:
            archive = export_archive(store, args.task if args.command == "export-task" else None)
            write_json(args.file, archive)
            print_json({"scope": archive["scope"], "file": str(args.file), "task_count": len(archive["data"]["tasks"])})
        else:
            if args.command == "import-task" and inspect(store.engine).has_table("prompt_state"):
                store.bootstrap()
            scope = "task" if args.command == "import-task" else "workspace"
            task_ids = import_archive(store, load_archive(args.file.read_bytes()), scope, actor=actor)
            print_json({"scope": scope, "tasks": task_ids})
        return 0

    if os.environ.get("PROMPT_DATABASE_URL"):
        store = Store()
        store.initialize()
        team = TeamAccounts(store)
        if args.command == "score" and team.enabled():
            raise ValueError("团队评审请由两位评审员各自登录 Web 后提交评分。")
        permissions = {"evaluate": "edit", "score": "review", "compare": "read", "promote": "release",
                       "rollback": "release", "infer": "read"}
        actor = cli_identity(team, args.user, permissions[args.command])
        store = store.for_task(args.task, actor=actor)
    elif args.task != DEFAULT_TASK["id"]:
        raise ValueError("请设置 PROMPT_DATABASE_URL 以访问独立任务。")
    if args.command == "evaluate":
        if store is None:
            result = evaluate(args.version, args.out, args.adapter)
        else:
            result, packet, template = evaluate_snapshot(store.snapshot(args.version), args.adapter, out=args.out)
            write_evaluation(args.out, result, packet, template)
            store.save_run(result, packet)
        print_json({"version": args.version, "metrics": result["metrics"], "report": str(args.out / "run.json")})
        return 0
    if args.command == "score":
        adjudication = read_json(args.adjudication) if args.adjudication is not None else None
        run_data, first, second = read_json(args.run), read_json(args.first), read_json(args.second)
        if args.out.exists():
            raise FileExistsError(f"输出文件已存在：{args.out}")
        if store is None:
            scored = attach_scores(run_data, first, second, adjudication)
        else:
            scored = store.record_scores(run_data["packet_id"], first, second, adjudication)
        write_json(args.out, scored)
        print_json(scored["metrics"])
        return 0
    if args.command == "compare":
        return compare(args, store)
    if args.command == "promote":
        return promote(args, store)
    if args.command == "rollback":
        if store is None:
            raise ValueError("请设置 PROMPT_DATABASE_URL 以回滚数据库中的启用版本。")
        print_json(store.rollback(args.expected_active, args.version, args.reason,
                                  expected_revision=args.expected_revision))
        return 0

    version = active_version() if store is None else store.active_version()
    if version is None:
        raise ValueError("此任务尚未启用版本。请先通过首发门禁。")
    snapshot = store.snapshot(version) if store is not None else None
    release = describe_release(snapshot) if snapshot is not None else load_release(version)
    assets = snapshot["assets"] if snapshot is not None else None
    backend_id(release, args.adapter)
    ticket = args.ticket_file.read_text(encoding="utf-8-sig") if args.ticket_file is not None else args.ticket
    result = predict(release, ticket, get_validator(release, assets), args.adapter, assets)
    if not result["format_ok"]:
        print_json({"version": version, "error": result["error"]})
        return 1
    print_json({"version": version, "result": result["parsed"]})
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run(build_parser().parse_args()))
    except SQLAlchemyError:
        print("错误：数据库操作失败，请检查数据库连接和权限。", file=sys.stderr)
        raise SystemExit(2) from None
    except (LookupError, OSError, SchemaError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        raise SystemExit(2) from error
