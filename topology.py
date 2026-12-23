"""トポロジ YAML の読み込み、パス解決、対象ノードの選択。"""

from __future__ import annotations

import os
import re
from typing import Any, Optional

import yaml

import clab_client
from tool_results import ToolInputError


def _load_topo_yaml(topo_path: str) -> dict[str, Any]:
    data = _load_yaml(topo_path)
    if not isinstance(data, dict):
        raise RuntimeError(f"トポロジ YAML の内容が不正です: {topo_path}")
    _topo_nodes_and_links(data)
    return data


def _load_yaml(path: str) -> Any:
    """YAML の読み込み失敗を、呼び出し側が扱える RuntimeError に統一する。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise RuntimeError(f"YAML の読み込みに失敗: {path} ({exc})") from exc


def _find_topo_for_lab(lab_name: str) -> Optional[str]:
    """カレントディレクトリ配下から lab_name に一致する *.clab.yml を探す。

    ``name`` が一致するファイルが見つからない場合は None を返す。カレント
    ディレクトリに複数ラボのトポロジ YAML が存在しうる環境で、無関係な
    候補（例: 最初に見つかった別ラボのファイル）へフォールバックすると、
    ``snapshot_and_save_configs(mode="startup")`` 等で別ラボの
    startup-config を誤って上書きする恐れがあるため、フォールバックはしない。
    """
    candidates = _topology_files(".")
    matches: list[str] = []
    for path in candidates:
        try:
            data = _load_topo_yaml(path)
        except RuntimeError:
            continue
        if data.get("name") == lab_name:
            matches.append(path)
    if len(matches) > 1:
        raise ToolInputError(
            "AMBIGUOUS_TOPOLOGY",
            f"同じラボ名のトポロジが複数あります: {', '.join(matches)}",
        )
    return matches[0] if matches else None


def _topology_files(search_dir: str) -> list[str]:
    if not os.path.isdir(search_dir):
        raise ToolInputError(
            "NOT_FOUND", f"探索ディレクトリが存在しません: {search_dir}"
        )
    files: list[str] = []
    for root, directories, names in os.walk(search_dir):
        directories[:] = sorted(d for d in directories if not d.startswith("."))
        for name in sorted(names):
            if name.endswith((".clab.yml", ".clab.yaml")):
                path = os.path.join(root, name)
                files.append(os.path.relpath(path) if search_dir == "." else path)
    return files


def _select_nodes(
    nodes: list[dict[str, Any]],
    node_names: Optional[list[str]] = None,
    node_filter_regex: Optional[str] = None,
    node_labels: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    if node_names is not None:
        if not node_names or any(not isinstance(n, str) or not n for n in node_names):
            raise ToolInputError(
                "INVALID_ARGUMENT",
                "node_names は空でないノード名のリストで指定してください",
            )
        if node_filter_regex is not None:
            raise ToolInputError(
                "INVALID_ARGUMENT",
                "node_names と node_filter_regex は同時に指定できません",
            )
        missing = sorted(set(node_names) - {n["name"] for n in nodes})
        if missing:
            available = ", ".join(n["name"] for n in nodes)
            raise ToolInputError(
                "NODE_NOT_FOUND",
                f"ノードが見つかりません: {', '.join(missing)}。候補: {available}",
            )
    pattern = None
    if node_filter_regex:
        try:
            pattern = re.compile(node_filter_regex)
        except re.error as exc:
            raise ToolInputError(
                "INVALID_ARGUMENT", f"不正な node_filter_regex: {exc}"
            ) from exc
    if node_labels is not None and (
        not isinstance(node_labels, dict)
        or any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in node_labels.items()
        )
    ):
        raise ToolInputError(
            "INVALID_ARGUMENT", "node_labels は文字列のキーと値で指定してください"
        )
    selected = [
        n
        for n in nodes
        if (node_names is None or n["name"] in node_names)
        and (pattern is None or pattern.search(n["name"]))
        and all(
            (n.get("labels") or {}).get(k) == v for k, v in (node_labels or {}).items()
        )
    ]
    if not selected:
        raise ToolInputError("NO_NODES_SELECTED", "条件に一致するノードがありません")
    return selected


def _labels_from_topology(topo: dict[str, Any], node: dict[str, Any]) -> dict[str, str]:
    topology = topo.get("topology") or {}
    definition = (topology.get("nodes") or {}).get(node["name"]) or {}
    kind = definition.get("kind") or node.get("kind")
    layers = [
        topology.get("defaults") or {},
        (topology.get("kinds") or {}).get(kind) or {},
        (topology.get("groups") or {}).get(definition.get("group")) or {},
        definition,
    ]
    labels: dict[str, str] = {}
    for layer in layers:
        values = layer.get("labels") or {}
        if not isinstance(values, dict):
            raise ToolInputError(
                "INVALID_TOPOLOGY", "トポロジの labels はマッピングで指定してください"
            )
        labels.update({str(k): str(v) for k, v in values.items()})
    return labels


def _command_nodes(
    lab_name: str,
    node_names: Optional[list[str]],
    node_filter_regex: Optional[str],
    node_labels: Optional[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[str]]:
    nodes = clab_client._inspect_nodes(lab_name)
    warnings: list[str] = []
    if node_labels and any(n.get("labels") is None for n in nodes):
        missing = [n for n in nodes if n.get("labels") is None]
        try:
            live_labels = clab_client._inspect_node_labels(missing)
            nodes = [
                {**n, "labels": live_labels[n["container"]]}
                if n.get("labels") is None
                else n
                for n in nodes
            ]
        except (RuntimeError, ValueError, KeyError) as exc:
            topo_path = _find_topo_for_lab(lab_name)
            if topo_path:
                topo = _load_topo_yaml(topo_path)
                nodes = [
                    {**n, "labels": _labels_from_topology(topo, n)}
                    if n.get("labels") is None
                    else n
                    for n in nodes
                ]
                warnings.append(
                    f"稼働ラベルを取得できず、ローカルトポロジ YAML から補完しました ({exc})。稼働構成との一致を確認してください。"
                )
            else:
                raise ToolInputError(
                    "LABELS_UNAVAILABLE",
                    f"稼働ラベルを取得できず、一致するローカルトポロジ YAML もありません: {exc}",
                ) from exc
    return _select_nodes(nodes, node_names, node_filter_regex, node_labels), warnings


def _topo_nodes_and_links(topo: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
    topology = topo.get("topology", {}) or {}
    if not isinstance(topology, dict):
        raise RuntimeError("トポロジの topology はマッピングで指定してください")
    nodes = topology.get("nodes", {}) or {}
    links = topology.get("links", []) or []
    if not isinstance(nodes, dict) or any(
        not isinstance(name, str) or not isinstance(node, (dict, type(None)))
        for name, node in nodes.items()
    ):
        raise RuntimeError("トポロジの nodes はノード名とマッピングで指定してください")
    if not isinstance(links, list):
        raise RuntimeError("トポロジの links はリストで指定してください")
    for node in nodes.values():
        if (
            node
            and node.get("startup-config") is not None
            and not isinstance(node["startup-config"], str)
        ):
            raise RuntimeError("startup-config はパス文字列で指定してください")
    return nodes, links


def _safe_join(base_dir: str, *parts: str) -> str:
    """base_dir 配下に限定してパスを結合する。

    トポロジ YAML の ``startup-config`` フィールドやノード名（YAML の dict
    キーであり、外部入力に由来しうる）が ``../`` や絶対パスで base_dir を
    脱出しようとする場合に備えた防御。脱出を検出すると ValueError を送出する。
    """
    base_abs = os.path.realpath(base_dir or ".")
    target_abs = os.path.realpath(os.path.join(base_abs, *parts))
    if os.path.commonpath([base_abs, target_abs]) != base_abs:
        raise ValueError(
            f"許可されたディレクトリ外へのパスです: {os.path.join(*parts)!r} (base={base_dir})"
        )
    return target_abs


def _ensure_parent_dir(path: str) -> None:
    """ファイルの親ディレクトリを作成する（存在しなければ）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)


def _startup_path_for_node(
    topo: dict[str, Any],
    node_name: str,
    default_startup_dir: str,
    base_dir: str = ".",
) -> str:
    """トポロジ定義から node の startup-config パスを解決（未定義なら既定パス）。

    ``base_dir`` 配下に限定して解決する。トポロジ YAML の内容やノード名が
    base_dir を脱出しようとする場合は ValueError を送出する（呼び出し側で
    ノード単位のエラーとして扱うこと）。
    """
    nodes, _ = _topo_nodes_and_links(topo)
    node_def = nodes.get(node_name, {}) or {}
    startup = node_def.get("startup-config")
    if startup:
        return _safe_join(base_dir, startup)
    return _safe_join(base_dir, default_startup_dir, f"{node_name}.conf")
