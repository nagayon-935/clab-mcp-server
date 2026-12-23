"""in-memory Nornir インベントリの構築とコマンドのディスパッチ・並列実行。"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Optional

from netmiko.exceptions import NetmikoParsingException
from textfsm.parser import TextFSMError
from nornir.core import Nornir
from nornir.core.configuration import Config
from nornir.core.inventory import (
    ConnectionOptions,
    Defaults,
    Groups,
    Host,
    Hosts,
    Inventory,
)
from nornir.core.exceptions import NornirSubTaskError
from nornir.core.plugins.connections import ConnectionPluginRegister
from nornir.core.task import Result, Task
from nornir.plugins.runners import ThreadedRunner
from nornir_netmiko.tasks import netmiko_send_command

import clab_client
import settings
from tool_results import error_detail


# InitNornir を経由せず Nornir を直接構築しているため、netmiko 等の接続
# プラグインが自動登録されない。ここで明示的に auto_register しておく。
ConnectionPluginRegister.auto_register()


def _netmiko_device_type(kind: str) -> str:
    """clab kind から Netmiko device_type を決定する。"""
    if kind == "linux":
        return settings.DEFAULT_LINUX_DEVICE_TYPE
    if kind in settings.CLAB_TO_PLATFORM:
        return settings.CLAB_TO_PLATFORM[kind]
    # ヒューリスティックなフォールバック
    if kind.startswith("arista"):
        return "arista_eos"
    if kind.startswith("juniper"):
        return "juniper_junos"
    if "xr" in kind:
        return "cisco_xr"
    if "n9kv" in kind or "nxos" in kind:
        return "cisco_nxos"
    if kind.startswith("cisco"):
        return "cisco_ios"
    return settings.DEFAULT_LINUX_DEVICE_TYPE


def _credentials_for(kind: str) -> tuple[str, str]:
    """kind の既定認証情報を返す（環境変数で上書き可能）。"""
    default_user, default_pass = settings.KIND_DEFAULTS.get(kind, ("admin", "admin"))
    env_key = kind.upper()
    user = os.environ.get(f"CLAB_USER_{env_key}", default_user)
    password = os.environ.get(f"CLAB_PASS_{env_key}", default_pass)
    return user, password


def _build_host(node: dict[str, Any]) -> Optional[tuple[str, Host]]:
    """正規化ノード dict から Host を生成する。SSH ノードには mgmt_ip が必要。"""
    name = node["name"]
    kind = node.get("kind", "linux")
    mgmt_ip = node.get("mgmt_ip")
    if not mgmt_ip and kind != "linux":
        return None

    device_type = _netmiko_device_type(kind)
    user, password = _credentials_for(kind)

    extras: dict[str, Any] = {
        "device_type": device_type,
        "fast_cli": False,
        "read_timeout_override": settings.NETMIKO_READ_TIMEOUT,
    }
    if settings.NETMIKO_SSH_CONFIG:
        extras["ssh_config_file"] = settings.NETMIKO_SSH_CONFIG

    host = Host(
        name=name,
        hostname=mgmt_ip,
        username=user,
        password=password,
        platform=device_type,
        data={
            "kind": kind,
            "container": node.get("container"),
            "device_type": device_type,
        },
        connection_options={
            "netmiko": ConnectionOptions(
                hostname=mgmt_ip,
                username=user,
                password=password,
                platform=device_type,
                extras=extras,
            )
        },
    )
    return name, host


def _build_nornir(
    nodes: list[dict[str, Any]], node_filter_regex: Optional[str] = None
) -> Nornir:
    """正規化ノード群からメモリ上で Nornir を初期化する（file-free）。

    ``node_filter_regex`` があればノード短名で絞り込む。
    """
    pattern = None
    if node_filter_regex:
        try:
            pattern = re.compile(node_filter_regex)
        except re.error as exc:
            raise RuntimeError(
                f"不正な node_filter_regex です: {node_filter_regex!r} ({exc})"
            ) from exc

    hosts = Hosts()
    for node in nodes:
        if pattern and not pattern.search(node["name"]):
            continue
        built = _build_host(node)
        if built is None:
            continue
        name, host = built
        hosts[name] = host

    if not hosts:
        raise RuntimeError(
            "対象ノードが 0 件です（フィルタ条件または mgmt IP を確認してください）"
        )

    inventory = Inventory(hosts=hosts, groups=Groups(), defaults=Defaults())
    num_workers = max(1, min(len(hosts), settings.NORNIR_WORKERS))
    runner = ThreadedRunner(num_workers=num_workers)
    return Nornir(inventory=inventory, runner=runner, config=Config())


def resolve_command(command_or_alias: str, kind: str) -> str:
    """エイリアスを kind 別コマンドに解決する。未定義はリテラルとして返す。"""
    aliases = settings.COMMAND_ALIASES.get(command_or_alias)
    if aliases is None:
        return command_or_alias  # 完全リテラル
    return aliases.get(
        kind, command_or_alias
    )  # kind 未定義ならリテラルにフォールバック


def _dispatch_command(task: Task, kind: str, command: str, use_textfsm: bool) -> Any:
    """kind に応じてコマンドを実行し、生の結果（構造化データ or 文字列）を返す。

    kind=="linux"（containerlab の FRR/linux 系イメージ）は sshd を持たないのが
    通例のため docker exec 経由で実行し、それ以外（ネットワーク OS kind）は
    Netmiko(SSH) 経由で実行する。``run_parallel_command``/``run_node_command``
    (``_run_command_task``) と ``run_topology_tests``（``_test_task``）の両方が
    この関数を共有することで、docker exec 分岐の適用漏れを防ぐ。
    """
    if kind == "linux":
        container = task.host.data.get("container") or task.host.name
        return clab_client._run_docker_exec(
            container, command, settings.NETMIKO_READ_TIMEOUT
        )

    try:
        sub = task.run(
            task=netmiko_send_command,
            command_string=command,
            use_textfsm=use_textfsm,
            read_timeout=settings.NETMIKO_READ_TIMEOUT,
        )
        return sub.result
    except NornirSubTaskError as exc:
        # task.run()（ネストされたサブタスク呼び出し）は原因の型を問わず常に
        # NornirSubTaskError でラップして再送出するため、実際の原因は
        # exc.result[0].exception を見て判別する必要がある。
        # TextFSM テンプレート不一致等の「解析失敗」のみ生テキストで再試行する。
        # 接続断・認証エラー等はここでは捕捉せず、そのまま呼び出し元へ伝播させる
        # （非冪等コマンドを不必要に再実行しないため）。
        cause = exc.result[0].exception
        if use_textfsm and isinstance(
            cause, (NetmikoParsingException, ValueError, TextFSMError)
        ):
            sub = task.run(
                task=netmiko_send_command,
                command_string=command,
                use_textfsm=False,
                read_timeout=settings.NETMIKO_READ_TIMEOUT,
            )
            return sub.result
        raise


def _run_command_task(task: Task, command_or_alias: str, use_textfsm: bool) -> Result:
    """各ホストでエイリアス解決したコマンドを実行する Nornir タスク。"""
    kind = task.host.data.get("kind", "linux")
    command = resolve_command(command_or_alias, kind)
    output = _dispatch_command(task, kind, command, use_textfsm)
    return Result(host=task.host, result={"command": command, "output": output})


def _collect_config_task(task: Task) -> Result:
    """ノードの設定全文を取得する Nornir タスク。

    kind=="linux"（FRR 系イメージ）は sshd を持たないため docker exec 経由で
    vtysh を叩いて取得する。vtysh を持たないプレーンな linux コンテナ（L2
    スイッチ役等）ではコマンドが失敗するため、その場合は KIND_COMMAND 未定義
    kind と同様に取得対象外としてスキップする。それ以外の kind は
    KIND_COMMAND（未定義なら取得対象外）を用いて Netmiko 経由で取得する。
    """
    kind = task.host.data.get("kind", "linux")

    if kind == "linux":
        container = task.host.data.get("container") or task.host.name
        try:
            config_text = clab_client._run_docker_exec(
                container, settings.LINUX_CONFIG_COMMAND, settings.NETMIKO_READ_TIMEOUT
            )
        except clab_client._DockerExecError as exc:
            if exc.returncode != 127:
                raise
            # vtysh が無い（FRR 以外の）linux コンテナは取得対象外扱いにする
            return Result(
                host=task.host,
                result="",
                failed=False,
                changed=False,
                severity_level=logging.WARNING,
            )
        return Result(host=task.host, result=config_text)

    spec = settings.KIND_COMMAND.get(kind)
    if not spec:
        # KIND_COMMAND 未定義 kind は取得対象外
        return Result(
            host=task.host,
            result="",
            failed=False,
            changed=False,
            severity_level=logging.WARNING,
        )

    conn = task.host.get_connection("netmiko", task.nornir.config)
    lines = spec.split("\n")
    for prep in lines[:-1]:
        prep = prep.strip()
        if prep == "enable":
            try:
                conn.enable()
            except Exception as exc:  # noqa: BLE001 - enable 不要/失敗は続行
                settings.logger.debug(
                    "enable() failed or not required for %s: %s", task.host.name, exc
                )
        elif prep:
            conn.send_command(prep, read_timeout=settings.NETMIKO_READ_TIMEOUT)

    config_text = conn.send_command(
        lines[-1], read_timeout=settings.NETMIKO_READ_TIMEOUT
    )
    return Result(host=task.host, result=config_text)


def _unwrap_exception(exc: BaseException) -> BaseException:
    """NornirSubTaskError のラップを剥がし、実際の原因例外を取り出す。

    ``task.run()``（ネストされたサブタスク呼び出し）は原因の型を問わず常に
    NornirSubTaskError で包んで再送出するため、ユーザー向けのエラー表示では
    ラップを剥がした実際の例外を見せないと診断できない。
    """
    while (
        isinstance(exc, NornirSubTaskError) and exc.result and exc.result[0].exception
    ):
        exc = exc.result[0].exception
    return exc


def _format_results(agg: Any) -> dict[str, dict[str, Any]]:
    """AggregatedResult を LLM 向けの正規化 dict に整形する。"""
    formatted: dict[str, dict[str, Any]] = {}
    for host_name, multi in agg.items():
        top = multi[0]
        if top.failed:
            exc = _unwrap_exception(top.exception) if top.exception else None
            formatted[host_name] = {
                "failed": True,
                "error": f"{type(exc).__name__}: {exc}" if exc else "unknown error",
            }
        else:
            formatted[host_name] = {"failed": False, "result": top.result}
    return formatted


def _run_nornir(
    nr: Nornir, task: Callable[..., Result], **kwargs: Any
) -> dict[str, dict[str, Any]]:
    """Nornir タスクを実行し、接続を確実にクローズして整形結果を返す。"""
    try:
        agg = nr.run(task=task, **kwargs)
        return _format_results(agg)
    finally:
        try:
            nr.close_connections()
        except Exception as exc:  # noqa: BLE001
            settings.logger.warning("close_connections failed: %s", exc)


def _execute_selected_nodes(
    nodes: list[dict[str, Any]],
    task: Callable[..., Result],
    **kwargs: Any,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    eligible = []
    for node in nodes:
        if node.get("kind", "linux") != "linux" and not node.get("mgmt_ip"):
            results[node["name"]] = {
                "status": "skipped",
                "reason": "SSH接続に必要な管理IPがありません",
            }
        else:
            eligible.append(node)
    if eligible:
        raw = _run_nornir(_build_nornir(eligible), task, **kwargs)
        for name, result in raw.items():
            results[name] = (
                {"status": "error", "error": error_detail(result["error"], name)}
                if result["failed"]
                else {"status": "success", "result": result["result"]}
            )
    return results


def _connection_check_task(task: Task) -> Result:
    if task.host.data.get("kind", "linux") == "linux":
        clab_client._run_docker_exec(
            task.host.data.get("container") or task.host.name, "true", 15
        )
    else:
        task.host.get_connection("netmiko", task.nornir.config)
    return Result(host=task.host, result="接続・認証に成功しました")
