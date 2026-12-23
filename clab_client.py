"""containerlab ホスト上でのコマンド実行と clab / docker のイントロスペクション。"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import settings


def _remote_argv(local: list[str], timeout: Optional[int] = None) -> list[str]:
    """ローカル argv を、``CLAB_HOST`` 設定時は ssh 経由のリモート argv にラップする。

    ``clab`` サブプロセスに限らず、docker exec など「containerlab ホスト上で
    実行すべきコマンド」全般で共有する変換ロジック。

    ``timeout`` を指定すると、リモートコマンドを coreutils の ``timeout`` で
    ラップする。ローカル側の ``subprocess.run(timeout=...)`` はローカルの ssh
    プロセスしか強制終了できず、リモート側で起動された実際の clab/docker exec
    プロセスには終了シグナルが伝わらずゾンビ化しうるため、リモート側にも
    自前でタイムアウトを課す。ssh 自体は ``BatchMode=yes`` で非対話にし、
    ホストキー確認やパスワード入力プロンプトによる無限ハングを防ぐ。
    """
    if not settings.CLAB_HOST:
        return local
    target = (
        f"{settings.CLAB_SSH_USER}@{settings.CLAB_HOST}"
        if settings.CLAB_SSH_USER
        else settings.CLAB_HOST
    )
    remote = [*local]
    if timeout is not None:
        remote = ["timeout", str(timeout), *remote]
    remote_cmd = " ".join(shlex.quote(part) for part in remote)
    return ["ssh", *settings.SSH_BATCH_OPTS, target, remote_cmd]


def _clab_argv(args: list[str], timeout: Optional[int] = None) -> list[str]:
    """clab 呼び出しの argv を組み立てる（ローカル or ssh リモート）。"""
    return _host_argv([settings.CLAB_BIN, *args], timeout=timeout)


def _host_argv(local: list[str], timeout: Optional[int] = None) -> list[str]:
    """ホストコマンドに非対話 sudo とリモート実行設定を適用する。"""
    if settings.CLAB_SUDO:
        local = ["sudo", "-n", *local]
    return _remote_argv(local, timeout=timeout)


def _run_argv(argv: list[str], timeout: int, label: str) -> subprocess.CompletedProcess:
    """任意の argv を実行し CompletedProcess を返す（バイナリ不在/タイムアウトは RuntimeError）。

    ``stdin=subprocess.DEVNULL`` を指定し、MCP サーバーの stdin（LLM との
    JSON-RPC 通信ストリーム）を子プロセス（ssh 等）が誤って継承・消費しない
    ようにする。継承したままだと ssh のパスワードプロンプト待ちで通信が
    壊れたりハングしたりする。
    """
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:  # 対象バイナリ（clab / docker / ssh）が無い
        raise RuntimeError(
            f"実行バイナリが見つかりません: {argv[0]!r} ({exc})"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"{label} がタイムアウトしました"
            "（CLAB_HOST 使用時はリモート側の timeout ラップにより通常はリモート"
            "プロセスも終了しますが、ネットワーク断等で残存する可能性があります）"
        ) from exc


def _run_clab(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    """clab コマンドを実行し CompletedProcess を返す。失敗時は RuntimeError。"""
    proc = _run_host_command(
        _clab_argv(args, timeout=timeout), timeout, f"clab コマンド: {' '.join(args)}"
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"clab コマンド失敗 (rc={proc.returncode}): {' '.join(args)}\n"
            f"stderr:\n{proc.stderr.strip()}\nstdout:\n{proc.stdout.strip()}"
        )
    return proc


def _run_host_command(
    argv: list[str], timeout: int, label: str
) -> subprocess.CompletedProcess:
    """構築済みホストコマンドに、リモート側 timeout 回収用の猶予を適用する。"""
    local_timeout = (
        timeout + settings.REMOTE_TIMEOUT_MARGIN if settings.CLAB_HOST else timeout
    )
    return _run_argv(argv, local_timeout, label)


def _normalize_inspect_json(
    raw: Any, include_lab_names: bool = False
) -> list[dict[str, Any]]:
    """clab のバージョン差を吸収して container リストへ正規化する。"""
    if isinstance(raw, list):
        if not all(isinstance(item, dict) for item in raw):
            raise RuntimeError("clab inspect のコンテナ情報が不正です")
        return raw
    if isinstance(raw, dict):
        if "containers" in raw and isinstance(raw["containers"], list):
            return _normalize_inspect_json(raw["containers"])
        # 新しめの clab は {labname: [ ... ]} 形式で返す場合がある
        flattened: list[dict[str, Any]] = []
        found_list = False
        for lab, value in raw.items():
            if isinstance(value, list):
                found_list = True
                entries = _normalize_inspect_json(value)
                flattened.extend(
                    {"lab_name": lab, **v} if include_lab_names else v for v in entries
                )
        if flattened or found_list or not raw:
            return flattened
    raise RuntimeError("clab inspect の JSON 構造を解釈できませんでした")


def _strip_cidr(addr: Optional[str]) -> Optional[str]:
    if not addr or addr in ("N/A", "-"):
        return None
    return addr.split("/", 1)[0].strip()


def _short_node_name(full_name: str, lab_name: Optional[str]) -> str:
    """コンテナ名 (clab-<lab>-<node>) からノード短名を推定する。"""
    if lab_name:
        prefix = f"clab-{lab_name}-"
        if full_name.startswith(prefix):
            return full_name[len(prefix) :]
    if full_name.startswith("clab-"):
        # ラボ名に '-' を含む可能性があるため最後の要素を採用
        return full_name.split("-")[-1]
    return full_name


def _inspect_nodes(lab_name: str) -> list[dict[str, Any]]:
    """稼働中ラボのノード情報を取得し正規化した dict のリストを返す。

    返却各要素: {name(短名), container(フル名), kind, mgmt_ip, image, state}
    """
    containers = _inspect_containers(lab_name)

    nodes: list[dict[str, Any]] = []
    for c in containers:
        full = c.get("name") or c.get("container") or ""
        if not full:
            continue
        # 別ラボのコンテナが混ざる場合を除外
        c_lab = c.get("lab_name") or c.get("labName")
        if c_lab and lab_name and c_lab != lab_name:
            continue
        nodes.append(
            {
                "name": _short_node_name(full, lab_name),
                "container": full,
                "kind": c.get("kind") or c.get("Kind") or "linux",
                "mgmt_ip": _strip_cidr(
                    c.get("ipv4_address")
                    or c.get("ipv4-address")
                    or c.get("IPv4Address")
                ),
                "image": c.get("image") or c.get("Image"),
                "state": c.get("state") or c.get("State"),
                "labels": c.get("labels") or c.get("Labels"),
            }
        )
    if not nodes:
        raise RuntimeError(f"ラボ '{lab_name}' の稼働ノードが見つかりませんでした")
    return nodes


def _inspect_containers(lab_name: Optional[str] = None) -> list[dict[str, Any]]:
    if settings.CLAB_API_URL:
        return _inspect_via_api(lab_name)
    target = ["--name", lab_name] if lab_name else ["--all"]
    proc = _run_clab(["inspect", *target, "--format", "json"], timeout=120)
    try:
        return _normalize_inspect_json(json.loads(proc.stdout), include_lab_names=True)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"clab inspect の JSON パースに失敗: {exc}") from exc


def _inspect_via_api(lab_name: Optional[str] = None) -> list[dict[str, Any]]:
    """clab-api-server 経由でノード情報を取得する（CLAB_API_URL 設定時のみ）。"""
    import httpx

    assert settings.CLAB_API_URL is not None  # 呼び出し元が CLAB_API_URL 設定時のみ呼ぶ

    url = f"{settings.CLAB_API_URL.rstrip('/')}/api/v1/labs"
    if lab_name:
        url += f"/{quote(lab_name, safe='')}"
    try:
        resp = httpx.get(url, timeout=60.0)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"clab-api-server への問い合わせに失敗: {exc}") from exc
    return _normalize_inspect_json(resp.json(), include_lab_names=True)


def _execution_context() -> dict[str, Any]:
    return {
        "discovery_backend": "api"
        if settings.CLAB_API_URL
        else "ssh"
        if settings.CLAB_HOST
        else "local",
        "discovery_host": (urlsplit(settings.CLAB_API_URL).hostname or "API server")
        if settings.CLAB_API_URL
        else settings.CLAB_HOST or "localhost",
        "host_command_backend": "ssh" if settings.CLAB_HOST else "local",
        "execution_host": settings.CLAB_HOST or "localhost",
        "local_working_dir": os.getcwd(),
        "topology_files_location": "mcp_server",
        "sudo": settings.CLAB_SUDO,
    }


def _inspect_node_labels(nodes: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    containers = [node["container"] for node in nodes]
    template = '{"Name":{{json .Name}},"Labels":{{json .Config.Labels}}}'
    proc = _run_host_command(
        _host_argv(
            ["docker", "inspect", "--format", template, "--", *containers], timeout=30
        ),
        30,
        "稼働ラベルの取得",
    )
    if proc.returncode:
        raise RuntimeError(
            f"docker inspect 失敗 (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    entries = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    labels = {}
    for entry in entries:
        values = entry.get("Labels") or {}
        if not isinstance(values, dict):
            raise RuntimeError("docker inspect のラベル情報が不正です")
        labels[entry["Name"].lstrip("/")] = {str(k): str(v) for k, v in values.items()}
    return labels


def _clab_host_fs_warning() -> list[str]:
    """CLAB_HOST 使用時、snapshot/restore がローカル FS にしか読み書きしない旨の警告行。

    snapshot_and_save_configs / restore_startup_configs はこの MCP サーバーの
    ローカルファイルシステムに対してのみ読み書きする（``deploy_lab`` 等と異なり
    リモートホストへは書き込まない）。CLAB_HOST 設定時にこれを黙って実行すると、
    「ローカルに保存したのにリモートに反映されない」といった不整合に気付き
    にくいため、結果サマリの先頭に明示する。
    """
    if not settings.CLAB_HOST:
        return []
    return [
        f"⚠ CLAB_HOST={settings.CLAB_HOST} が設定されていますが、ファイル読み書きはこの MCP "
        "サーバーのローカルファイルシステムに対して行われました。リモート側と"
        "ディレクトリを同期していない場合、復元/デプロイに反映されません。",
    ]


def _docker_exec_argv(
    container: str, command: str, timeout: Optional[int] = None
) -> list[str]:
    """linux kind ノードへの docker exec 呼び出し argv を組み立てる。"""
    return _host_argv(
        ["docker", "exec", container, "sh", "-c", command], timeout=timeout
    )


class _DockerExecError(RuntimeError):
    """docker exec の終了コードを保持し、取得対象外と実行失敗を区別する。"""

    def __init__(self, proc: subprocess.CompletedProcess) -> None:
        self.returncode = proc.returncode
        super().__init__(
            f"docker exec 失敗 (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )


def _run_docker_exec(container: str, command: str, timeout: int) -> str:
    """linux kind ノードへ docker exec でコマンドを送り、標準出力を返す。

    containerlab の linux/FRR 系イメージは通常 sshd を持たないため、Netmiko(SSH)
    ではなく docker exec でコンテナへ直接コマンドを送り込む（scripts/clab-exec-all,
    scripts/clab-cli と同じ方式）。``CLAB_HOST`` 設定時は ssh 経由でリモートの
    containerlab ホスト上で docker exec を実行する。
    """
    proc = _run_host_command(
        _docker_exec_argv(container, command, timeout=timeout),
        timeout,
        f"docker exec ({container})",
    )
    if proc.returncode != 0:
        raise _DockerExecError(proc)
    return proc.stdout
