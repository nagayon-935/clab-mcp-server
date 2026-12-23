#!/usr/bin/env python3
"""Containerlab x Nornir/Netmiko ハイブリッド型 MCP サーバー.

Containerlab のライフサイクル管理（deploy / inspect）、既存運用スクリプトの資産
（コマンドエイリアス・コンフィグ保存/復元・トポロジテストエンジン）、そして
Nornir + Netmiko によるマルチベンダー並列オペレーションを 1 つの MCP サーバーに融合する。

設計思想
--------
* stateless: 固定インベントリファイルを持たない。ツール呼び出しのたびに
  ``clab inspect`` で最新ノード状態を取得し、メモリ上で Nornir インベントリを
  file-free に組み立て、その場で ThreadedRunner を初期化して並列実行する。
* 両対応: ``CLAB_HOST`` 未設定ならローカルで ``clab`` を subprocess 実行、
  設定されていれば ``ssh`` 経由でリモート Containerlab ホスト上で実行する。
* subprocess 主軸: deploy / inspect は ``clab`` CLI が主。``CLAB_API_URL`` が
  設定されている場合のみ clab-api-server への httpx 呼び出しにフォールバックする。

環境変数
--------
CLAB_BIN              : Containerlab バイナリ名（既定: ``clab``）
CLAB_HOST            : 設定するとリモートホスト上で ssh 経由 clab 実行
CLAB_SSH_USER        : リモート clab ホストへの ssh ユーザー
CLAB_SUDO            : "1" で clab コマンドに sudo を付与
CLAB_API_URL         : 設定すると deploy/inspect を clab-api-server(httpx)で実行
NORNIR_WORKERS       : 並列スレッド上限（既定: 20）
NETMIKO_READ_TIMEOUT : Netmiko の read_timeout 秒（既定: 60）
NETMIKO_SSH_CONFIG   : Netmiko に渡す ssh_config ファイル（ProxyJump 等）
CLAB_USER_<KIND>     : kind 別のユーザー名上書き（例: CLAB_USER_ARISTA_CEOS）
CLAB_PASS_<KIND>     : kind 別のパスワード上書き

依存
----
mcp[cli], nornir, nornir-netmiko, netmiko, ntc-templates, pyyaml, httpx
"""

from __future__ import annotations

import os
import sys
from typing import Any, Optional
from urllib.parse import quote

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

import clab_client
import config_snapshots
import diagnostics
import lab_tests
import nornir_runtime
import packet_capture
import settings
import topology
from tool_results import (
    OUTPUT_STORE,
    ToolInputError,
    ToolResponse,
    error_detail,
    failure,
    present_output,
    response,
    summarize_node_results,
    validate_output_limit,
)


mcp = FastMCP("clab-hybrid")


def _command_response(
    tool: str,
    lab_name: str,
    command: str,
    nodes: list[dict[str, Any]],
    results: dict[str, dict[str, Any]],
    max_output_chars: int,
    warnings: list[str],
) -> ToolResponse:
    by_name = {node["name"]: node for node in nodes}
    truncated = False
    for name, result in results.items():
        node = by_name[name]
        kind = node.get("kind", "linux")
        result.update(
            kind=kind,
            connection={
                "method": "docker_exec" if kind == "linux" else "ssh",
                "destination": node.get("container")
                if kind == "linux"
                else node.get("mgmt_ip"),
            },
        )
        if result["status"] == "success":
            raw = result.pop("result")
            result["command"] = (
                raw.get("command", command) if isinstance(raw, dict) else command
            )
            output = raw.get("output") if isinstance(raw, dict) else raw
            result["output"], result["output_info"] = present_output(
                output, max_output_chars
            )
            truncated |= result["output_info"]["truncated"]
    succeeded, failed, skipped, errors = summarize_node_results(results)
    if truncated:
        warnings.append(
            "一部の出力を省略しました。output_info を確認してください。JSONの場合はテキスト断片です。"
        )
    return response(
        tool,
        f"{len(results)}台中{succeeded}台で成功、{failed}台で失敗、{skipped}台をスキップしました。",
        data={
            "lab": lab_name,
            "command": command,
            "results": results,
            "selected_nodes": list(by_name),
            "context": clab_client._execution_context(),
        },
        succeeded=succeeded,
        failed=failed,
        skipped=skipped,
        errors=errors,
        warnings=warnings,
        next_steps=[
            "output_id と next_offset を read_command_output に渡すと続きを取得できます。"
        ]
        if truncated
        else [],
    )


def _success_output(tool: str, summary: str, output: Any, **data: Any) -> ToolResponse:
    value, info = present_output(output, 5000)
    return response(
        tool,
        summary,
        data={
            **data,
            "output": value,
            "output_info": info,
            "context": clab_client._execution_context(),
        },
        succeeded=1,
        warnings=["出力を省略しました。output_info を確認してください。"]
        if info["truncated"]
        else [],
    )


def _run_topology_command(
    tool: str,
    subcommand: str,
    topo_yaml_path: str,
    summary: str,
    flags: list[str],
    **data: Any,
) -> ToolResponse:
    """トポロジ YAML を対象とする clab サブコマンドを実行する。"""
    # CLAB_HOST 使用時のパスはリモート側のものなので、ローカルでは存在確認しない。
    if not settings.CLAB_HOST and not os.path.isfile(topo_yaml_path):
        raise ToolInputError(
            "NOT_FOUND", f"トポロジファイルが見つかりません: {topo_yaml_path}"
        )
    proc = clab_client._run_clab(
        [subcommand, "-t", topo_yaml_path, *flags], timeout=600
    )
    return _success_output(
        tool, summary, proc.stdout.strip(), topology_path=topo_yaml_path, **data
    )


def _run_commands(
    tool: str,
    lab_name: str,
    command_or_alias: str,
    max_output_chars: int,
    *,
    node_names: Optional[list[str]] = None,
    node_filter_regex: Optional[str] = None,
    node_labels: Optional[dict[str, str]] = None,
) -> ToolResponse:
    """対象ノードを選択してコマンドを並列実行し、共通結果形式で返す。"""
    validate_output_limit(max_output_chars)
    nodes, warnings = topology._command_nodes(
        lab_name, node_names, node_filter_regex, node_labels
    )
    results = nornir_runtime._execute_selected_nodes(
        nodes,
        nornir_runtime._run_command_task,
        command_or_alias=command_or_alias,
        use_textfsm=True,
    )
    return _command_response(
        tool, lab_name, command_or_alias, nodes, results, max_output_chars, warnings
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_labs() -> ToolResponse:
    """稼働ホストのラボ一覧を取得する。ラボ名が分からないとき最初に使う。

    ラボ名、ノード数、状態、ホスト側トポロジパスを返す。ローカルの未デプロイ
    トポロジは list_topologies で探索する。毎回最新の inspect 結果を取得する。
    """
    try:
        containers = clab_client._inspect_containers()
        labs: dict[str, dict[str, Any]] = {}
        errors: list[dict[str, Any]] = []
        for container in containers:
            lab = container.get("lab_name") or container.get("labName")
            if not lab:
                errors.append(
                    error_detail(
                        ToolInputError(
                            "LAB_NAME_MISSING",
                            f"ラボ名を判別できません: {container.get('name', '(unknown)')}",
                        )
                    )
                )
                continue
            entry = labs.setdefault(
                lab,
                {
                    "lab_name": lab,
                    "execution_host": clab_client._execution_context()[
                        "discovery_host"
                    ],
                    "topology_path": container.get("absLabPath")
                    or container.get("labPath"),
                    "topology_path_location": "execution_host",
                    "nodes": [],
                },
            )
            entry["nodes"].append(
                {
                    "name": clab_client._short_node_name(
                        container.get("name") or container.get("container") or "", lab
                    ),
                    "kind": container.get("kind") or container.get("Kind"),
                    "state": container.get("state")
                    or container.get("State")
                    or "unknown",
                }
            )
        for entry in labs.values():
            entry["node_count"] = len(entry["nodes"])
            states = {node["state"] for node in entry["nodes"]}
            entry["state"] = next(iter(states)) if len(states) == 1 else "mixed"
        entries = [labs[name] for name in sorted(labs)]
        return response(
            "list_labs",
            f"{len(entries)}件のラボが見つかりました。",
            data={"labs": entries, "context": clab_client._execution_context()},
            succeeded=len(entries),
            failed=len(errors),
            errors=errors,
            next_steps=["inspect_lab_topology に lab_name を渡して構成を確認できます。"]
            if entries
            else [],
        )
    except Exception as exc:  # noqa: BLE001
        return failure(
            "list_labs", exc, data={"context": clab_client._execution_context()}
        )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_topologies(search_dir: str = ".") -> ToolResponse:
    """MCPサーバー側で *.clab.yml / *.clab.yaml を再帰探索する。

    ラボ名、絶対パス、ノード名、ノード数、リンク数を返す。リモートホストの
    ファイル探索ではない。同じラボ名の複数ファイルも省略せず列挙する。
    """
    entries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        for path in topology._topology_files(search_dir):
            try:
                topo = topology._load_topo_yaml(path)
                nodes, links = topology._topo_nodes_and_links(topo)
                if not isinstance(topo.get("name"), str) or not topo["name"]:
                    raise ToolInputError(
                        "INVALID_TOPOLOGY", "name にラボ名を指定してください"
                    )
                entries.append(
                    {
                        "lab_name": topo["name"],
                        "path": os.path.abspath(path),
                        "node_names": sorted(nodes),
                        "node_count": len(nodes),
                        "link_count": len(links),
                        "location": "mcp_server",
                    }
                )
            except (RuntimeError, ValueError) as exc:
                errors.append({**error_detail(exc), "path": os.path.abspath(path)})
        return response(
            "list_topologies",
            f"{len(entries)}件のトポロジが見つかりました。",
            data={
                "topologies": entries,
                "search_dir": os.path.abspath(search_dir),
                "context": clab_client._execution_context(),
            },
            succeeded=len(entries),
            failed=len(errors),
            errors=errors,
        )
    except Exception as exc:  # noqa: BLE001
        return failure("list_topologies", exc)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def diagnose_environment(
    lab_name: Optional[str] = None,
    check_node_connections: bool = False,
) -> ToolResponse:
    """読み取り操作でホスト接続、clab、Docker、探索場所、ラボ検出を診断する。

    check_node_connections=True と lab_name を指定すると、Linuxは docker exec
    true、それ以外は管理IPへのNetmiko接続・認証を確認する。設定変更は行わない。
    APIモードでもCLI専用ツールのためホストのclab/Dockerは別々に診断する。
    """
    return diagnostics.diagnose(
        lab_name,
        check_node_connections,
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_command_output(
    output_id: str, offset: int = 0, max_output_chars: int = 5000
) -> ToolResponse:
    """省略されたコマンド出力の続きを取得する。元のコマンドは再実行しない。

    output_id と next_offset を前の結果から渡す。出力はこのサーバープロセス内で
    最大1時間・100件保持する。文字オフセットであり、JSONのページはテキスト断片。
    """
    try:
        data = OUTPUT_STORE.read(output_id, offset, max_output_chars)
        return response(
            "read_command_output",
            f"出力の{offset}文字目から取得しました。",
            data=data,
            succeeded=1,
        )
    except Exception as exc:  # noqa: BLE001
        return failure("read_command_output", exc)


@mcp.tool()
def deploy_lab(topo_yaml_path: str, reconfigure: bool = False) -> ToolResponse:
    """Containerlab トポロジ YAML から新規ラボをデプロイする。

    ``CLAB_HOST`` が設定されていれば ssh 経由でリモートホスト上に、未設定なら
    ローカルで ``clab deploy`` を実行する。``CLAB_API_URL`` 設定時は
    clab-api-server(httpx) 経由でデプロイする。

    Args:
        topo_yaml_path: デプロイする *.clab.yml トポロジファイルのパス。
        reconfigure: True の場合 ``clab deploy --reconfigure`` を付与し、
            既存の設定成果物を再生成して上書きする（``CLAB_API_URL`` 使用時は無視）。

    Returns:
        共通結果形式。data.output に実行出力、errors に原因と確認方法を含む。
    """
    try:
        if settings.CLAB_API_URL:
            import httpx

            topo = topology._load_topo_yaml(topo_yaml_path)
            url = f"{settings.CLAB_API_URL.rstrip('/')}/api/v1/labs"
            resp = httpx.post(url, json={"topology": topo}, timeout=600.0)
            resp.raise_for_status()
            return _success_output(
                "deploy_lab",
                "API デプロイ成功",
                resp.text,
                topology_path=topo_yaml_path,
            )

        return _run_topology_command(
            "deploy_lab",
            "deploy",
            topo_yaml_path,
            "デプロイ成功",
            flags=["--reconfigure"] if reconfigure else [],
        )
    except Exception as exc:  # noqa: BLE001
        return failure("deploy_lab", exc)


@mcp.tool()
def apply_lab(topo_yaml_path: str, dry_run: bool = False) -> ToolResponse:
    """トポロジ YAML と稼働中ラボの差分だけを反映する（containerlab 0.77+ の ``apply``）。

    ラボが存在しなければ新規デプロイし、既に稼働中ならノード/リンクの追加・削除など
    サポートされる変更のみを検出して反映する（全体再作成の ``deploy --reconfigure``
    や ``redeploy`` と異なり、変更の無いノードは再起動・再作成されない）。
    ``CLAB_HOST`` が設定されていれば ssh 経由でリモートホスト上で実行する。
    containerlab 0.77 未満には ``apply`` サブコマンド自体が存在しない点に注意。
    ``deploy_lab``/``destroy_lab`` と異なり ``CLAB_API_URL``（clab-api-server
    経由実行）には対応していない。設定されていても常に subprocess/ssh 経由で
    ``clab`` を実行する。

    Args:
        topo_yaml_path: 適用する *.clab.yml トポロジファイルのパス。
        dry_run: True の場合 ``--dry-run`` を付与し、実際には適用せず変更内容のみ表示する。

    Returns:
        共通結果形式。data.output に実行出力、errors に原因と確認方法を含む。
    """
    try:
        return _run_topology_command(
            "apply_lab",
            "apply",
            topo_yaml_path,
            "変更内容を確認しました（未適用）" if dry_run else "適用成功",
            flags=["--dry-run"] if dry_run else [],
            dry_run=dry_run,
        )
    except Exception as exc:  # noqa: BLE001
        return failure("apply_lab", exc)


@mcp.tool()
def destroy_lab(topo_yaml_path: str, cleanup: bool = False) -> ToolResponse:
    """Containerlab トポロジ YAML からラボを破棄する。

    ``CLAB_HOST`` が設定されていれば ssh 経由でリモートホスト上に、未設定なら
    ローカルで ``clab destroy`` を実行する。``CLAB_API_URL`` 設定時は
    clab-api-server(httpx) 経由で破棄する。

    Args:
        topo_yaml_path: 破棄する *.clab.yml トポロジファイルのパス。
        cleanup: True の場合 ``clab destroy --cleanup`` を付与し、ラボディレクトリ
            (生成された設定・証明書等)ごと完全に削除する（``CLAB_API_URL`` 使用時は無視）。

    Returns:
        共通結果形式。data.output に実行出力、errors に原因と確認方法を含む。
    """
    try:
        if settings.CLAB_API_URL:
            import httpx

            topo = topology._load_topo_yaml(topo_yaml_path)
            lab_name = topo.get("name")
            if not lab_name:
                return failure(
                    "destroy_lab",
                    ToolInputError(
                        "INVALID_TOPOLOGY",
                        "トポロジ YAML に name フィールドがありません",
                    ),
                )
            url = f"{settings.CLAB_API_URL.rstrip('/')}/api/v1/labs/{quote(lab_name, safe='')}"
            resp = httpx.delete(url, timeout=600.0)
            resp.raise_for_status()
            return _success_output(
                "destroy_lab", "API 破棄成功", resp.text, topology_path=topo_yaml_path
            )

        return _run_topology_command(
            "destroy_lab",
            "destroy",
            topo_yaml_path,
            "破棄成功",
            flags=["--cleanup"] if cleanup else [],
        )
    except Exception as exc:  # noqa: BLE001
        return failure("destroy_lab", exc)


@mcp.tool()
def redeploy_lab(topo_yaml_path: str, cleanup: bool = False) -> ToolResponse:
    """ラボを破棄してから同じトポロジ YAML で再デプロイする（``clab redeploy``）。

    ``destroy_lab`` に続けて ``deploy_lab`` を呼ぶのと違い、containerlab 自身の
    ``redeploy`` サブコマンドを1回の呼び出しで実行する。``CLAB_HOST`` が設定されて
    いれば ssh 経由でリモートホスト上で実行する。``deploy_lab``/``destroy_lab``
    と異なり ``CLAB_API_URL``（clab-api-server 経由実行）には対応していない。
    設定されていても常に subprocess/ssh 経由で ``clab`` を実行する。

    Args:
        topo_yaml_path: 対象の *.clab.yml トポロジファイルのパス。
        cleanup: True の場合 ``--cleanup`` を付与し、破棄時にラボディレクトリ
            (生成された設定・証明書等)ごと削除してから再デプロイする。

    Returns:
        共通結果形式。data.output に実行出力、errors に原因と確認方法を含む。
    """
    try:
        return _run_topology_command(
            "redeploy_lab",
            "redeploy",
            topo_yaml_path,
            "再デプロイ成功",
            flags=["--cleanup"] if cleanup else [],
        )
    except Exception as exc:  # noqa: BLE001
        return failure("redeploy_lab", exc)


@mcp.tool()
def restart_lab_nodes(
    lab_name: str, node_names: Optional[list[str]] = None
) -> ToolResponse:
    """稼働中ラボのノードを再起動する（``clab restart``、seamless dataplane）。

    ``node_names`` を省略するとラボ内の全ノードを再起動する。破棄・再作成は
    行わないため、他ノードのデータプレーンには影響しない（containerlab 側の
    「seamless dataplane」restart）。

    Args:
        lab_name: 対象ラボ名（clab トポロジの name フィールド）。
        node_names: 再起動するノード短名のリスト（省略時は全ノード）。

    Returns:
        共通結果形式。data.output に実行出力、errors に原因と確認方法を含む。
    """
    try:
        if node_names is not None:
            topology._select_nodes(
                clab_client._inspect_nodes(lab_name), node_names=node_names
            )
        args = ["restart", "--name", lab_name]
        if node_names:
            args += ["-n", ",".join(node_names)]
        proc = clab_client._run_clab(args, timeout=300)
        return _success_output(
            "restart_lab_nodes",
            "再起動成功",
            proc.stdout.strip(),
            lab=lab_name,
            node_names=node_names,
        )
    except Exception as exc:  # noqa: BLE001
        return failure("restart_lab_nodes", exc)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def inspect_lab_topology(lab_name: str) -> ToolResponse:
    """稼働中ラボのノード、管理IP、kind、接続方式、リンクを取得する。

    リンクはMCPサーバー側で一致するトポロジYAMLを探して補完する。
    トポロジが無くても稼働ノードを返し、リンク不足をwarningsに明示する。
    """
    try:
        nodes = clab_client._inspect_nodes(lab_name)
        warnings: list[str] = []
        links: list[Any] = []
        topo_path = None
        try:
            topo_path = topology._find_topo_for_lab(lab_name)
            if topo_path:
                _, links = topology._topo_nodes_and_links(
                    topology._load_topo_yaml(topo_path)
                )
            else:
                warnings.append(
                    "一致するローカルトポロジ YAML が見つからずリンク情報は空です"
                )
        except (RuntimeError, ValueError) as exc:
            warnings.append(f"リンク情報の取得に失敗: {exc}")
        for node in nodes:
            node["connection_method"] = (
                "docker_exec" if node["kind"] == "linux" else "ssh"
            )
        return response(
            "inspect_lab_topology",
            f"{len(nodes)}台のノードと{len(links)}件のリンクを取得しました。",
            data={
                "lab": lab_name,
                "topo_path": topo_path,
                "nodes": nodes,
                "links": links,
                "context": clab_client._execution_context(),
            },
            warnings=warnings,
            succeeded=len(nodes),
        )
    except Exception as exc:  # noqa: BLE001
        return failure("inspect_lab_topology", exc, data={"lab": lab_name})


@mcp.tool()
def run_parallel_command(
    lab_name: str,
    command_or_alias: str,
    node_filter_regex: Optional[str] = None,
    node_names: Optional[list[str]] = None,
    node_labels: Optional[dict[str, str]] = None,
    max_output_chars: int = 5000,
) -> ToolResponse:
    """指定ラボのノードへ並列コマンドを実行する。

    node_names は短名の完全一致リスト（r1 は r10 に一致しない）。正規表現と
    同時指定は不可。node_labels はラベルの完全一致で、名前指定と組み合わせ可能。
    省略時は全ノード。存在しない名前があれば実行前にエラーを返す。
    コマンドはkind別エイリアスまたはリテラル。出力はノードごとに最大
    max_output_chars文字。省略分は read_command_output で再実行せず取得できる。
    """
    try:
        return _run_commands(
            "run_parallel_command",
            lab_name,
            command_or_alias,
            max_output_chars,
            node_names=node_names,
            node_filter_regex=node_filter_regex,
            node_labels=node_labels,
        )
    except Exception as exc:  # noqa: BLE001
        return failure("run_parallel_command", exc, data={"lab": lab_name})


@mcp.tool()
def run_node_command(
    lab_name: str,
    node_name: str,
    command: Optional[str] = None,
    max_output_chars: int = 5000,
) -> ToolResponse:
    """短名が完全一致する1ノードだけでコマンドを実行する。

    command省略時はinterfaces。接続方式・宛先・解決したコマンド・出力・
    エラーの原因を共通結果形式で返す。省略された出力はread_command_outputで取得。
    """
    try:
        return _run_commands(
            "run_node_command",
            lab_name,
            command or "interfaces",
            max_output_chars,
            node_names=[node_name],
        )
    except Exception as exc:  # noqa: BLE001
        return failure(
            "run_node_command", exc, data={"lab": lab_name, "node": node_name}
        )


@mcp.tool()
def snapshot_and_save_configs(
    lab_name: str,
    mode: str = "snapshot",
    save_dir: str = "save",
    default_startup_dir: str = "startup-configs",
    node_names: Optional[list[str]] = None,
    node_labels: Optional[dict[str, str]] = None,
) -> ToolResponse:
    """ノードの設定を並列回収してローカルファイルに保存する。

    mode=snapshotは一意なスナップショット、mode=startupはstartup-configへの
    上書き。node_namesは完全一致、node_labelsはラベル一致で絞り込む。
    Linux/FRRはdocker exec、他kindはSSH。非対応kindやvtysh不在はスキップ。
    ファイルI/OはCLAB_HOSTにかかわらずMCPサーバー側。稼働機器には反映しない。
    """
    return config_snapshots.save_configs(
        lab_name,
        mode,
        save_dir,
        default_startup_dir,
        node_names,
        node_labels,
    )


@mcp.tool()
def restore_startup_configs(
    topo_path: str,
    snapshot_name: str = "latest",
    save_dir: str = "save",
) -> ToolResponse:
    """スナップショットからstartup-configを復元し、ノードごとの結果を返す。

    ファイルの読み書きはMCPサーバー側。稼働中機器への反映は行わない。
    snapshot_nameはlatestまたはsave_dir配下のディレクトリ名。
    """
    return config_snapshots.restore_configs(
        topo_path,
        snapshot_name,
        save_dir,
    )


@mcp.tool()
def run_topology_tests(test_file_or_dir: str) -> ToolResponse:
    """test.yml/test.yamlを探索して実行し、共通形式でPASS/FAILを返す。

    nodesは完全一致の短名リスト、または従来の正規表現文字列。node_labelsは
    ラベルによる絞り込み。assertはcontains/regex/exit_code。exit_codeはLinuxのみ。
    ファイル読み込みや対象指定の失敗も失敗件数に含む。
    """
    tool = "run_topology_tests"
    try:
        files = lab_tests._discover_test_files(test_file_or_dir)
    except RuntimeError as exc:
        return failure(tool, exc)
    if not files:
        return response(
            tool,
            "テストファイルが見つかりませんでした。",
            data={"verdict": "NO TESTS", "outcomes": []},
            status="skipped",
        )
    outcomes: list[dict[str, Any]] = []
    for path in files:
        try:
            lab_name, cases = lab_tests._load_test_cases(path)
            if not lab_name:
                raise ToolInputError("INVALID_TEST_FILE", "lab / lab_name が未指定です")
        except Exception as exc:  # noqa: BLE001
            outcomes.append(
                {**lab_tests._test_failure(path, "-", str(exc)), "file": path}
            )
            continue
        for case in cases:
            try:
                results = lab_tests._run_test_case(lab_name, case)
            except Exception as exc:  # noqa: BLE001
                results = [
                    lab_tests._test_failure(case.get("name", "unnamed"), "-", str(exc))
                ]
            outcomes.extend({**result, "file": path} for result in results)
    succeeded = sum(o["passed"] for o in outcomes)
    failed = len(outcomes) - succeeded
    verdict = "FAILURES" if failed else "ALL PASS" if outcomes else "NO TESTS"
    errors = []
    for outcome in outcomes:
        if not outcome["passed"]:
            error = error_detail(
                ToolInputError("TEST_FAILED", outcome["detail"]), outcome["node"]
            )
            error.update(
                test=outcome["test"],
                file=outcome["file"],
                next_step="テスト定義と対象ノードの状態を確認してください。",
            )
            errors.append(error)
    return response(
        tool,
        f"{verdict}: 合計{len(outcomes)}件、PASS {succeeded}件、FAIL {failed}件。",
        data={"verdict": verdict, "outcomes": outcomes, "test_files": files},
        succeeded=succeeded,
        failed=failed,
        errors=errors,
        warnings=list(
            dict.fromkeys(w for o in outcomes for w in o.get("warnings", []))
        ),
        status="skipped" if not outcomes else None,
    )


@mcp.tool()
def trigger_packet_capture(
    remote_host: str, container_name: str, interface_name: str
) -> ToolResponse:
    """リモートホスト上のコンテナIFを tshark でキャプチャし、ローカル Wireshark に流す。

    リモートホストで ``ip netns exec <container> tshark`` をバックグラウンド起動し、
    その pcap ストリームを ssh 経由でローカルの Wireshark にパイプする。

    注意: ``remote_host`` への ssh は、他ツールが使う ``NETMIKO_SSH_CONFIG``
    (mgmt IP 宛の ProxyJump 設定) を経由せず、素の ``ssh <remote_host>``
    （ユーザーの通常の ``~/.ssh/config``）で接続する。踏み台が必要な環境では
    ``~/.ssh/config`` 側に ``remote_host`` 宛のエイリアス/ProxyJump を定義して
    おくこと。``sudo`` は ``CLAB_SUDO`` 設定時のみ非対話（``-n``）で付与する。

    Args:
        remote_host: Containerlab が稼働するリモートホスト（ssh 到達可能名。
            ``~/.ssh/config`` で到達可能なエイリアスを指定できる）。
        container_name: キャプチャ対象コンテナ名（netns 名）。
        interface_name: キャプチャ対象のインターフェース名（例: eth1）。

    Returns:
        共通結果形式。data に起動したコマンドと PID を含む。
    """
    return packet_capture.start_capture(
        remote_host,
        container_name,
        interface_name,
    )


if __name__ == "__main__":
    try:
        mcp.run()
    except KeyboardInterrupt:
        print("shutting down clab-hybrid MCP server", file=sys.stderr)
