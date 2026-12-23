"""定数（kind 別データ）と環境変数設定。

他モジュールは ``from settings import X`` で値を複製せず、必ず ``settings.X`` と
属性参照する（テスト等での差し替えを全モジュールへ確実に反映させるため）。"""

from __future__ import annotations

import logging
import os
import sys

COMMAND_ALIASES: dict[str, dict[str, str]] = {
    "bgp-summary": {
        "linux": "vtysh -c 'show ip bgp summary'",
        "juniper_crpd": "cli -c 'show bgp summary'",
        "juniper_vjunosrouter": "show bgp summary",
        "juniper_vjunosswitch": "show bgp summary",
        "cisco_xrd": "show bgp summary",
        "cisco_xrv9k": "show bgp summary",
        "arista_ceos": "show ip bgp summary",
    },
    "ip-route": {
        "linux": "ip route",
        "juniper_crpd": "cli -c 'show route'",
        "juniper_vjunosrouter": "show route",
        "juniper_vjunosswitch": "show route",
        "cisco_xrd": "show route",
        "cisco_xrv9k": "show route",
        "arista_ceos": "show ip route",
    },
    "interfaces": {
        "linux": "ip addr",
        "juniper_crpd": "cli -c 'show interfaces terse'",
        "juniper_vjunosrouter": "show interfaces terse",
        "juniper_vjunosswitch": "show interfaces terse",
        "cisco_xrd": "show interfaces description",
        "cisco_xrv9k": "show interfaces description",
        "arista_ceos": "show interfaces status",
    },
}

# kind ごとの「設定を全文取得する」コマンド列（\n 区切り。最終行の出力を設定とみなす）
KIND_COMMAND: dict[str, str] = {
    "cisco_xrd": "terminal length 0\nshow running-config",
    "cisco_xrv9k": "terminal length 0\nshow running-config",
    "cisco_csr1000v": "terminal length 0\nshow running-config",
    "cisco_n9kv": "terminal length 0\nshow running-config",
    "cisco_iol": "terminal length 0\nshow running-config",
    "arista_ceos": "enable\nshow running-config | no-more",
    "arista_veos": "enable\nshow running-config | no-more",
    "juniper_crpd": "show configuration | no-more",
    "juniper_vmx": "show configuration | no-more",
    "juniper_vsrx": "show configuration | no-more",
    "juniper_vjunosrouter": "show configuration | no-more",
    "juniper_vjunosswitch": "show configuration | no-more",
    "juniper_cjunosevolved": "show configuration | no-more",
    "nokia_srlinux": "info from running",
}

# kind=="linux"（FRR 系イメージ）の設定取得コマンド。docker exec 経由で実行するため
# KIND_COMMAND とは別に持つ（Netmiko の enable/prep ステップは不要）。
LINUX_CONFIG_COMMAND = "vtysh -c 'show running-config'"

# kind ごとの既定認証情報 (username, password)
KIND_DEFAULTS: dict[str, tuple[str, str]] = {
    "cisco_xrd": ("clab", "clab@123"),
    "cisco_xrv9k": ("clab", "clab@123"),
    "cisco_csr1000v": ("admin", "admin"),
    "cisco_n9kv": ("admin", "admin"),
    "cisco_iol": ("admin", "admin"),
    "arista_ceos": ("admin", "admin"),
    "arista_veos": ("admin", "admin"),
    "juniper_crpd": ("root", "clab123"),
    "juniper_vmx": ("admin", "admin@123"),
    "juniper_vsrx": ("admin", "admin@123"),
    "juniper_vjunosrouter": ("admin", "admin@123"),
    "juniper_vjunosswitch": ("admin", "admin@123"),
    "juniper_cjunosevolved": ("admin", "admin@123"),
    "nokia_srlinux": ("admin", "NokiaSrl1!"),
}

# clab kind -> Netmiko/Nornir platform (device_type)
CLAB_TO_PLATFORM: dict[str, str] = {
    "juniper_vjunosrouter": "juniper_junos",
    "juniper_vjunosswitch": "juniper_junos",
    "juniper_crpd": "juniper_junos",
    "arista_ceos": "arista_eos",
    "cisco_xrd": "cisco_xr",
    "cisco_xrv9k": "cisco_xr",
    "cisco_n9kv": "cisco_nxos",
}

# MCP は stdout を JSON-RPC 専用に使うため、ログは必ず stderr へ出す。
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
logger = logging.getLogger("clab_hybrid")


def _env_int(name: str, default: int) -> int:
    """環境変数を int として読む。不正値は警告を出して既定値へフォールバックする。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning(
            "環境変数 %s の値 %r を整数として解釈できません。既定値 %d を使用します",
            name,
            raw,
            default,
        )
        return default


CLAB_BIN = os.environ.get("CLAB_BIN", "clab")
CLAB_HOST = os.environ.get("CLAB_HOST")
CLAB_SSH_USER = os.environ.get("CLAB_SSH_USER")
CLAB_SUDO = os.environ.get("CLAB_SUDO", "0") in ("1", "true", "yes")
CLAB_API_URL = os.environ.get("CLAB_API_URL")
NORNIR_WORKERS = _env_int("NORNIR_WORKERS", 20)
NETMIKO_READ_TIMEOUT = _env_int("NETMIKO_READ_TIMEOUT", 60)
NETMIKO_SSH_CONFIG = os.environ.get("NETMIKO_SSH_CONFIG")
DEFAULT_LINUX_DEVICE_TYPE = "linux"

# MCP サーバーは非対話で動くため、ssh がホストキー確認やパスワード入力の
# プロンプトを出すと入力待ちで永久にハングする。リモート実行はすべて
# 非対話モード（BatchMode）で行い、接続確立にも上限を設ける。
SSH_BATCH_OPTS: list[str] = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]

# CLAB_HOST 実行時はリモート側の coreutils timeout を先に発火させ、rc=124 と
# stderr を回収できるよう、ローカル subprocess の timeout にはこのマージン秒を足す。
REMOTE_TIMEOUT_MARGIN = 10
