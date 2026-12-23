"""ノード設定のスナップショット保存と startup-config の復元。"""

from __future__ import annotations

import glob
import os
import shutil
import tempfile
from datetime import datetime
from typing import Any, Optional

import clab_client
import nornir_runtime
import topology
from tool_results import (
    ToolInputError,
    ToolResponse,
    error_detail,
    failure,
    response,
    summarize_node_results,
)


def save_configs(
    lab_name: str,
    mode: str = "snapshot",
    save_dir: str = "save",
    default_startup_dir: str = "startup-configs",
    node_names: Optional[list[str]] = None,
    node_labels: Optional[dict[str, str]] = None,
) -> ToolResponse:
    """MCP ツール ``snapshot_and_save_configs`` の実装。"""
    tool = "snapshot_and_save_configs"
    try:
        if mode not in ("snapshot", "startup"):
            raise ToolInputError(
                "INVALID_ARGUMENT", "mode は snapshot または startup を指定してください"
            )
        topo = None
        base_dir = "."
        if mode == "startup":
            topo_path = topology._find_topo_for_lab(lab_name)
            if not topo_path:
                raise ToolInputError(
                    "NOT_FOUND", "startup モードにはトポロジ YAML が必要です"
                )
            topo = topology._load_topo_yaml(topo_path)
            base_dir = os.path.dirname(os.path.abspath(topo_path))
        nodes, warnings = topology._command_nodes(
            lab_name, node_names, None, node_labels
        )
        results = nornir_runtime._execute_selected_nodes(
            nodes, nornir_runtime._collect_config_task
        )
        target_dir = ""
        if mode == "snapshot":
            os.makedirs(save_dir, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            target_dir = tempfile.mkdtemp(prefix=f"save-{timestamp}-", dir=save_dir)
        kinds = {n["name"]: n.get("kind", "linux") for n in nodes}
        saved = []
        for name, result in results.items():
            if result["status"] != "success":
                continue
            config = str(result.pop("result")).strip()
            if not config:
                result.update(
                    status="skipped",
                    reason=(
                        "vtyshが利用できないか、設定出力が空です"
                        if kinds[name] == "linux"
                        else "設定取得が未対応のkind、または設定出力が空です"
                    ),
                )
                continue
            try:
                dest = (
                    topology._safe_join(target_dir, f"{name}.conf")
                    if mode == "snapshot"
                    else topology._startup_path_for_node(
                        topo or {}, name, default_startup_dir, base_dir
                    )
                )
                topology._ensure_parent_dir(dest)
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write(config + "\n")
                result["path"] = dest
                saved.append(dest)
            except (OSError, ValueError, RuntimeError) as exc:
                result.update(status="error", error=error_detail(exc, name))
        succeeded, failed, skipped, errors = summarize_node_results(results)
        return response(
            tool,
            f"保存成功: {succeeded} 件、失敗: {failed} 件、スキップ: {skipped} 件。",
            data={
                "lab": lab_name,
                "mode": mode,
                "saved": saved,
                "results": results,
                "snapshot_dir": os.path.abspath(target_dir) if target_dir else None,
                "file_location": "mcp_server",
            },
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            errors=errors,
            warnings=warnings + clab_client._clab_host_fs_warning(),
        )
    except Exception as exc:  # noqa: BLE001
        return failure(tool, exc)


def restore_configs(
    topo_path: str,
    snapshot_name: str = "latest",
    save_dir: str = "save",
) -> ToolResponse:
    """MCP ツール ``restore_startup_configs`` の実装。"""
    tool = "restore_startup_configs"
    try:
        topo = topology._load_topo_yaml(topo_path)
        snapshot_dir = _resolve_snapshot_dir(save_dir, snapshot_name)
        base_dir = os.path.dirname(os.path.abspath(topo_path))
        nodes, _ = topology._topo_nodes_and_links(topo)
        results: dict[str, dict[str, Any]] = {}
        for name in nodes:
            try:
                src = topology._safe_join(snapshot_dir, f"{name}.conf")
                dest = topology._startup_path_for_node(
                    topo, name, "startup-configs", base_dir
                )
                if not os.path.isfile(src):
                    results[name] = {
                        "status": "skipped",
                        "reason": "スナップショットに設定がありません",
                    }
                    continue
                topology._ensure_parent_dir(dest)
                shutil.copyfile(src, dest)
                results[name] = {
                    "status": "success",
                    "source": src,
                    "destination": dest,
                }
            except (OSError, ValueError, RuntimeError) as exc:
                results[name] = {"status": "error", "error": error_detail(exc, name)}
        succeeded, failed, skipped, errors = summarize_node_results(results)
        return response(
            tool,
            f"復元成功: {succeeded} 件、失敗: {failed} 件、スキップ: {skipped} 件。",
            data={
                "snapshot_dir": snapshot_dir,
                "results": results,
                "file_location": "mcp_server",
                "applied_to_running_nodes": False,
            },
            succeeded=succeeded,
            failed=failed,
            skipped=skipped,
            errors=errors,
            warnings=clab_client._clab_host_fs_warning(),
        )
    except Exception as exc:  # noqa: BLE001
        return failure(tool, exc)


def _resolve_snapshot_dir(save_dir: str, snapshot_name: str) -> str:
    """latest と明示名の両方で、復元元を save_dir 配下のディレクトリに限定する。"""
    if snapshot_name == "latest":
        candidates = sorted(
            path
            for path in glob.glob(os.path.join(glob.escape(save_dir), "save-*"))
            if os.path.isdir(path)
        )
        if not candidates:
            raise RuntimeError(f"スナップショットが見つかりません ({save_dir})")
        snapshot_name = os.path.basename(candidates[-1])
    snapshot_dir = topology._safe_join(save_dir, snapshot_name)
    if not os.path.isdir(snapshot_dir):
        raise RuntimeError(f"スナップショットが存在しません: {snapshot_dir}")
    return snapshot_dir
