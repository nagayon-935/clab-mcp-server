"""実行環境（ホスト接続・clab・Docker・ラボ検出）の診断。"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional

import clab_client
import nornir_runtime
import settings
import topology
from tool_results import ToolInputError, ToolResponse, error_detail, failure, response


def diagnose(
    lab_name: Optional[str] = None,
    check_node_connections: bool = False,
) -> ToolResponse:
    """MCP ツール ``diagnose_environment`` の実装。"""
    if check_node_connections and not lab_name:
        return failure(
            "diagnose_environment",
            ToolInputError(
                "INVALID_ARGUMENT", "ノード接続診断には lab_name を指定してください"
            ),
        )
    checks: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    def check(name: str, action: Callable[[], Any]) -> bool:
        try:
            result = action()
            checks.append({"name": name, "status": "success", "detail": result})
            return True
        except Exception as exc:  # noqa: BLE001
            error = error_detail(exc)
            checks.append({"name": name, "status": "error", "error": error})
            errors.append({**error, "check": name})
            return False

    def host_probe(argv: list[str]) -> str:
        proc = clab_client._run_host_command(argv, 15, "環境診断")
        if proc.returncode:
            raise RuntimeError(
                f"環境診断失敗 (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout.strip() or "接続に成功しました"

    host_ok = True
    if settings.CLAB_HOST:
        host_ok = check(
            "host_ssh",
            lambda: host_probe(clab_client._remote_argv(["true"], timeout=15)),
        )
    else:
        checks.append(
            {"name": "host_ssh", "status": "skipped", "detail": "ローカル実行です"}
        )
    if host_ok:
        check(
            "clab_version",
            lambda: clab_client._run_clab(["version"], timeout=15).stdout.strip(),
        )
        check(
            "docker_access",
            lambda: host_probe(
                clab_client._host_argv(
                    ["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15
                )
            ),
        )
    else:
        for name in ("clab_version", "docker_access"):
            checks.append(
                {
                    "name": name,
                    "status": "skipped",
                    "detail": "ホストSSH接続を先に修復してください",
                }
            )
    check(
        "topology_search",
        lambda: {
            "search_dir": os.getcwd(),
            "file_count": len(topology._topology_files(".")),
            "location": "mcp_server",
        },
    )
    if host_ok or settings.CLAB_API_URL:
        check(
            "lab_discovery",
            lambda: {"container_count": len(clab_client._inspect_containers())},
        )
    else:
        checks.append(
            {
                "name": "lab_discovery",
                "status": "skipped",
                "detail": "ホスト接続に失敗しました",
            }
        )
    if lab_name and (host_ok or settings.CLAB_API_URL):

        def lab_check() -> dict[str, Any]:
            nodes = clab_client._inspect_nodes(lab_name)
            detail: dict[str, Any] = {"lab_name": lab_name, "node_count": len(nodes)}
            if check_node_connections:
                detail["results"] = nornir_runtime._execute_selected_nodes(
                    nodes, nornir_runtime._connection_check_task
                )
            return detail

        check("lab_nodes", lab_check)
        if checks[-1]["status"] == "success" and check_node_connections:
            for node, result in checks[-1]["detail"]["results"].items():
                if result["status"] == "error":
                    errors.append(result["error"])
                    checks.append(
                        {
                            "name": f"node:{node}",
                            "status": "error",
                            "error": result["error"],
                        }
                    )
                else:
                    checks.append(
                        {
                            "name": f"node:{node}",
                            "status": result["status"],
                            "detail": result.get("result") or result.get("reason"),
                        }
                    )
    elif lab_name:
        checks.append(
            {
                "name": "lab_nodes",
                "status": "skipped",
                "detail": "ホスト接続に失敗しました",
            }
        )
    succeeded = sum(c["status"] == "success" for c in checks)
    skipped = sum(c["status"] == "skipped" for c in checks)
    unchecked_nodes = any(
        c["name"].startswith("node:") and c["status"] == "skipped" for c in checks
    )
    return response(
        "diagnose_environment",
        f"診断: 成功{succeeded}件、失敗{len(errors)}件、未実施{skipped}件。",
        data={"checks": checks, "context": clab_client._execution_context()},
        errors=errors,
        succeeded=succeeded,
        failed=len(errors),
        skipped=skipped,
        status="partial"
        if (errors and succeeded) or unchecked_nodes
        else "error"
        if errors
        else "success",
    )
