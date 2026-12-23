"""test.yml の探索・読み込みと PASS/FAIL 判定を行うテストエンジン。"""

from __future__ import annotations

import glob
import os
import re
import shlex
from typing import Any, Optional

from nornir.core.task import Result, Task

import nornir_runtime
import topology


def _discover_test_files(path: str) -> list[str]:
    """パスから test.yml を再帰的に収集する。"""
    if os.path.isfile(path):
        return [path]
    if os.path.isdir(path):
        found = glob.glob(os.path.join(path, "**", "test.yml"), recursive=True)
        found += glob.glob(os.path.join(path, "**", "test.yaml"), recursive=True)
        return sorted(set(found))
    raise RuntimeError(f"テストパスが存在しません: {path}")


def _load_test_cases(test_file: str) -> tuple[Optional[str], list[dict[str, Any]]]:
    """test.yml をロードし (lab_name, cases) を返す。"""
    data = topology._load_yaml(test_file)
    cases: Any
    if data is None:
        data = {}
    if isinstance(data, list):
        lab_name, cases = None, data
    elif isinstance(data, dict):
        lab_name = data.get("lab") or data.get("lab_name")
        cases = data.get("tests", data.get("cases", []))
    else:
        raise RuntimeError(
            f"テスト YAML はマッピングまたはリストで指定してください: {test_file}"
        )
    if lab_name is not None and not isinstance(lab_name, str):
        raise RuntimeError(f"lab は文字列で指定してください: {test_file}")
    if cases is None:
        cases = []
    if not isinstance(cases, list) or any(not isinstance(case, dict) for case in cases):
        raise RuntimeError(
            f"tests はテストケースのマッピングのリストで指定してください: {test_file}"
        )
    return lab_name, cases


_MAX_REGEX_INPUT_LEN = 100_000  # regex アサーション評価対象の上限文字数（ReDoS対策）


def _evaluate_assertion(output: str, assertion: dict[str, Any]) -> tuple[bool, str]:
    """contains / regex / exit_code 判定を行う。"""
    if "contains" in assertion:
        needle = str(assertion["contains"])
        ok = needle in output
        return ok, f"contains {needle!r}: {'OK' if ok else 'NG'}"

    if "regex" in assertion:
        pat = str(assertion["regex"])
        # ReDoS 対策: 破局的バックトラッキングの被害を限定するため評価対象を切り詰める。
        target = output[:_MAX_REGEX_INPUT_LEN]
        ok = re.search(pat, target) is not None
        return ok, f"regex {pat!r}: {'OK' if ok else 'NG'}"

    if "exit_code" in assertion:
        expected = int(assertion["exit_code"])
        match = re.search(r"(?:^|\n)__RC__=(\d+)\s*\Z", output)
        if not match:
            # __RC__ マーカーの付与は linux kind のみ（_run_test_case 参照）。
            # マーカーが無い場合に actual=0 とみなすと、コマンド自体が失敗
            # している NOS ノードでも exit_code: 0 が誤って PASS してしまう
            # ため、判定不能として明示的に FAIL とする。
            return False, (
                "exit_code 判定不能: 出力に __RC__ マーカーがありません"
                "（exit_code アサーションは linux kind のみサポートしています）"
            )
        actual = int(match.group(1))
        ok = actual == expected
        return (
            ok,
            f"exit_code expected={expected} actual={actual}: {'OK' if ok else 'NG'}",
        )

    return False, "アサーション条件がありません (contains/regex/exit_code)"


def _test_failure(name: str, node: str, detail: str) -> dict[str, Any]:
    return {"test": name, "node": node, "passed": False, "detail": detail}


def _run_test_case(lab_name: str, case: dict[str, Any]) -> list[dict[str, Any]]:
    """1 テストケースを対象ノード群で並列実行し結果リストを返す。"""
    name = case.get("name", "unnamed")
    command_or_alias = case.get("command") or case.get("alias")
    node_filter = case.get("nodes", case.get("node"))
    assertion = case.get("assert")
    if assertion is None:
        assertion = {}

    if not command_or_alias:
        return [_test_failure(name, "-", "command 未指定")]
    if not isinstance(command_or_alias, str) or not isinstance(assertion, dict):
        return [
            _test_failure(
                name, "-", "command は文字列、assert はマッピングで指定してください"
            )
        ]
    if node_filter is not None and not isinstance(node_filter, (str, list)):
        return [
            _test_failure(
                name, "-", "nodes はノード名リストまたは正規表現で指定してください"
            )
        ]

    try:
        nodes, warnings = topology._command_nodes(
            lab_name,
            node_filter if isinstance(node_filter, list) else None,
            node_filter if isinstance(node_filter, str) else None,
            case.get("node_labels"),
        )
    except (RuntimeError, ValueError) as exc:
        return [_test_failure(name, "-", str(exc))]

    # exit_code 判定がある場合は linux コマンドに RC 収集を付与
    wants_exit_code = "exit_code" in assertion

    def _test_task(task: Task) -> Result:
        kind = task.host.data.get("kind", "linux")
        command = nornir_runtime.resolve_command(command_or_alias, kind)
        if wants_exit_code:
            if kind != "linux":
                raise RuntimeError(
                    "exit_code アサーションは linux kind のみサポートしています"
                )
            # 別シェルに閉じ込め、exit や末尾コメントでも RC 収集を実行する。
            command = f"sh -c {shlex.quote(command)}; printf '\\n__RC__=%s\\n' \"$?\""
        output = nornir_runtime._dispatch_command(
            task, kind, command, use_textfsm=False
        )
        return Result(host=task.host, result=output)

    try:
        results = nornir_runtime._execute_selected_nodes(nodes, _test_task)
    except RuntimeError as exc:
        return [_test_failure(name, str(node_filter or "*"), str(exc))]

    outcomes: list[dict[str, Any]] = []
    for host_name, res in results.items():
        if res["status"] != "success":
            detail = (
                res["error"]["message"] if res["status"] == "error" else res["reason"]
            )
            outcomes.append(_test_failure(name, host_name, detail))
            continue
        ok, detail = _evaluate_assertion(str(res["result"]), assertion)
        outcomes.append(
            {
                "test": name,
                "node": host_name,
                "passed": ok,
                "detail": detail,
                "warnings": warnings,
            }
        )
    return outcomes
