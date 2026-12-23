"""コンテナ IF のキャプチャを ssh 経由でローカル Wireshark へ流す処理。"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from typing import Optional

import settings
from tool_results import ToolInputError, ToolResponse, failure, response


def _find_wireshark() -> Optional[str]:
    """Wireshark 実行ファイルを OS 非依存に探索する。見つからなければ None。

    PATH 上の ``wireshark``/``Wireshark`` を優先し、無ければ主要 OS の既定
    インストール先を確認する。macOS 専用の絶対パスをハードコードしていた
    旧実装は Windows/Linux クライアントから呼ぶと必ず失敗していたため、
    プラットフォーム別の候補リストに分離した。
    """
    found = shutil.which("wireshark") or shutil.which("Wireshark")
    if found:
        return found
    candidates: list[str] = []
    if sys.platform == "darwin":
        candidates.append("/Applications/Wireshark.app/Contents/MacOS/Wireshark")
    elif sys.platform.startswith("win"):
        candidates += [
            r"C:\Program Files\Wireshark\Wireshark.exe",
            r"C:\Program Files (x86)\Wireshark\Wireshark.exe",
        ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def _stop_capture_process(proc: subprocess.Popen) -> None:
    """キャプチャプロセスを終了し、終了待ちでプロセスを回収する。"""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    else:
        proc.wait()


def start_capture(
    remote_host: str, container_name: str, interface_name: str
) -> ToolResponse:
    """MCP ツール ``trigger_packet_capture`` の実装。"""
    # 入力バリデーション（コマンドインジェクション防止のため厳格に）
    token = re.compile(r"^[A-Za-z0-9_.:@\-]+$")
    for label, value in (
        ("remote_host", remote_host),
        ("container_name", container_name),
        ("interface_name", interface_name),
    ):
        if not value or value.startswith("-") or not token.fullmatch(value):
            return failure(
                "trigger_packet_capture",
                ToolInputError("INVALID_ARGUMENT", f"不正な {label}: {value!r}"),
            )

    wireshark = _find_wireshark()
    if not wireshark:
        return failure(
            "trigger_packet_capture",
            ToolInputError(
                "NOT_FOUND",
                "Wireshark が見つかりません。インストールするか PATH に追加してください",
            ),
        )

    sudo_prefix = "sudo -n " if settings.CLAB_SUDO else ""
    remote_capture = (
        f"{sudo_prefix}ip netns exec {shlex.quote(container_name)} "
        f"tshark -i {shlex.quote(interface_name)} -U -w -"
    )
    # -n: ssh 自身の stdin を継承しない（MCP サーバーの JSON-RPC ストリーム
    #     を誤って消費しないため）。BatchMode によりホストキー/パスワード
    #     プロンプトでもハングしない。ServerAlive* により、ネットワーク瞬断
    #     時に ssh 自身が自律的に終了し、Wireshark 側は EOF でキャプチャを
    #     止める（リモート側の後始末は下記の監視スレッドが担う）。
    ssh_cmd = [
        "ssh",
        "-n",
        *settings.SSH_BATCH_OPTS,
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        remote_host,
        remote_capture,
    ]

    ssh_proc: Optional[subprocess.Popen] = None
    try:
        ssh_proc = subprocess.Popen(
            ssh_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        ws_proc = subprocess.Popen(
            [wireshark, "-k", "-i", "-"],
            stdin=ssh_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if ssh_proc.stdout:
            ssh_proc.stdout.close()  # SIGPIPE を Wireshark 側へ伝播させる

        capture_proc = ssh_proc

        def _wait_and_cleanup() -> None:
            """Wireshark 終了後、ssh（延いてはリモート tshark）を確実に終了させる。

            ユーザーが Wireshark を閉じても SIGPIPE がリモート tshark まで
            正しく伝播しない場合があるため、ssh がまだ生きていれば明示的に
            terminate/kill する。ssh の切断により sshd がリモートプロセスへ
            SIGHUP を送るため、リモート側の tshark ゾンビ化も防げる。
            """
            try:
                ws_proc.wait()
            finally:
                _stop_capture_process(capture_proc)

        threading.Thread(target=_wait_and_cleanup, daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        if ssh_proc is not None:
            if ssh_proc.stdout:
                ssh_proc.stdout.close()
            _stop_capture_process(ssh_proc)
        return failure("trigger_packet_capture", exc)

    return response(
        "trigger_packet_capture",
        "キャプチャプロセスを起動しました。",
        data={
            "remote_host": remote_host,
            "container": container_name,
            "interface": interface_name,
            "ssh_pid": ssh_proc.pid,
            "wireshark_pid": ws_proc.pid,
            "command": shlex.join(ssh_cmd),
        },
        succeeded=1,
    )
