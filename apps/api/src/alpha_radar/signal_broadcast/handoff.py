"""Generate matching private operator/receiver configuration without printing credentials."""

import argparse
import json
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from pydantic import SecretStr

from alpha_radar.config import Settings, SignalSubscriber

STREAM_PATH = "/api/v1/signal-broadcast/stream"
DEFAULT_PORT = 18000
PLACEHOLDER_URL = f"ws://REPLACE_WITH_SERVER_IP:{DEFAULT_PORT}{STREAM_PATH}"

RECEIVER_README = """# Alpha Radar 信号接入配置 V1

`connection-parameters.json` 是连接参数清单，并非贵方程序的官方 YAML 格式。
请将 providerId、url、headers.Authorization 及 clientDefaults 映射到贵方现有接收器。
Token 已包含在 Authorization 中；仅用于 HTTP Upgrade 请求头，不放入 URL 或普通日志。
默认使用 ws://服务器IP:18000/api/v1/signal-broadcast/stream，直接连接 API 对外端口。
若 addressConfigured=false，请先向提供方取得实际 IP 和端口，替换占位符再连接。
addressConfigured=true 只表示填写了地址，不表示已部署或联通。

默认 providerId 为 alpha_radar；若贵方分配其他标识，收发双方必须同步修改。
默认接收 BTCUSDT、ETHUSDT 的 10m、30m 信号；up/down 对应上涨/下跌方向。
握手成功即订阅，不发送登录、订阅、ACK 或 JSON 心跳。
标准 Ping 间隔 15 秒、Pong 超时 10 秒，Pong 须与 Ping 载荷匹配。
握手超时 10 秒，重连从 1 秒指数退避至 30 秒并加入随机抖动。
完整消息上限 65536 字节；禁用压缩、重定向。
当前 WS 接入无需 TLS 证书；verifyTlsCertificate 参数仅在 WSS 地址使用时生效。
仅实时推送，连接/重连无历史、缓存或积压补发；断线可能丢失。

推送条件：通过当前模拟账户全部正常开仓风控及已收盘验证后，
广播与实际开仓事务提交并行。接收消息可能早于提交；提交失败仍可能已推送。
V1 无撤回；若事务回滚后重新判定，同一信号保持相同 ID 和正文，贵方应按 ID 去重。
消息不表示接收方已下单、保存成功或本地模拟账本必然已提交。

occurredAt 沿用冻结信号的原始生成时间；
expiresAt = min(确认收盘时间 + 90 秒, 合约到期时间)，不会从收到消息时重新计时。
timeframe 是合约周期，不能作为有效期。价格/评分是精确十进制字符串，评分不是概率。
data.doublingMultiplier 是本笔正式模拟单的有效倍率，使用 JSON 数字。
按冻结的实际下单金额 / 初始下单金额计算。每档 2 倍时，起始、第一档、第二档分别为 1、2、4。
关闭倍投或旧消息缺少字段时按 1 处理。数值范围为 1 至 1,000,000。
V1 使用严格字段校验；不向信号 JSON 加入本文件的连接参数。

此目录和 receiver.zip 可交给对应接入方；operator 目录为提供方部署配置。
凭据应受控传递。此包生成配置，不会启动服务或修改现有环境。
"""


def validate_url(url: str) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme not in ("ws", "wss")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path != STREAM_PATH
        or "?" in url
        or "#" in url
        or any(character.isspace() for character in url)
        or not url.isascii()
    ):
        raise ValueError("Expected a ws/wss stream URL without credentials, query or fragment")
    # Force validation of an explicitly supplied port, too.
    _ = parts.port


def private_write(path: Path, contents: str) -> None:
    with open(
        path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)
    ) as f:
        f.write(contents)


def generate(
    output: Path,
    *,
    url: str | None = None,
    provider_id: str = "alpha_radar",
    subscriber_id: str = "receiver_a",
) -> Path:
    address = url or PLACEHOLDER_URL
    validate_url(address)
    endpoint = urlsplit(address)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", provider_id):
        raise ValueError("Invalid provider identifier")
    token = secrets.token_urlsafe(32)
    subscribers = [{"id": subscriber_id, "token": token}]
    settings = Settings(
        event_signal_shadow_enabled=True,
        event_simulator_enabled=True,
        signal_broadcast_enabled=True,
        signal_broadcast_provider_id=provider_id,
        signal_broadcast_subscribers=[SignalSubscriber(id=subscriber_id, token=SecretStr(token))],
        signal_broadcast_queue_size=16,
        signal_broadcast_connection_limit=100,
        signal_broadcast_per_subscriber_limit=2,
        signal_broadcast_send_timeout_seconds=1,
    )
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    receiver, operator = output / "receiver", output / "operator"
    receiver.mkdir(mode=0o700)
    operator.mkdir(mode=0o700)
    parameters: dict[str, object] = {
        "providerId": provider_id,
        "url": address,
        "addressConfigured": url is not None and address != PLACEHOLDER_URL,
        "headers": {"Authorization": f"Bearer {token}"},
        "clientDefaults": {
            "pingIntervalSeconds": 15,
            "pongTimeoutSeconds": 10,
            "handshakeTimeoutSeconds": 10,
            "reconnectInitialSeconds": 1,
            "reconnectMaxSeconds": 30,
            "reconnectExponentialBackoff": True,
            "reconnectJitter": True,
            "maxMessageBytes": 65536,
            "compression": False,
            "followRedirects": False,
            "verifyTlsCertificate": True,
            "maxFutureClockSkewSeconds": 5,
        },
    }
    private_write(receiver / "connection-parameters.json", json.dumps(parameters, indent=2) + "\n")
    private_write(receiver / "README.md", RECEIVER_README)
    environment = {
        "API_PORT": str((endpoint.port or 80) if url and endpoint.scheme == "ws" else DEFAULT_PORT),
        "NEXT_PUBLIC_API_URL": (
            f"{'https' if endpoint.scheme == 'wss' else 'http'}://{endpoint.netloc}"
        ),
        "EVENT_SIGNAL_SHADOW_ENABLED": "true",
        "EVENT_SIMULATOR_ENABLED": "true",
        "SIGNAL_BROADCAST_ENABLED": "true",
        "SIGNAL_BROADCAST_PROVIDER_ID": settings.signal_broadcast_provider_id,
        "SIGNAL_BROADCAST_SUBSCRIBERS": "'" + json.dumps(subscribers, separators=(",", ":")) + "'",
        "SIGNAL_BROADCAST_QUEUE_SIZE": str(settings.signal_broadcast_queue_size),
        "SIGNAL_BROADCAST_CONNECTION_LIMIT": str(settings.signal_broadcast_connection_limit),
        "SIGNAL_BROADCAST_PER_SUBSCRIBER_LIMIT": str(
            settings.signal_broadcast_per_subscriber_limit
        ),
        "SIGNAL_BROADCAST_SEND_TIMEOUT_SECONDS": str(
            settings.signal_broadcast_send_timeout_seconds
        ),
    }
    private_write(
        operator / "server.env",
        "# Merge into existing API/worker environment, then restart both.\n"
        "# Not applied automatically.\n"
        + "\n".join(f"{key}={value}" for key, value in environment.items())
        + "\n",
    )
    archive = output / "receiver.zip"
    with open(archive, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as bundle:
            for source in sorted(receiver.iterdir()):
                bundle.write(source, arcname=source.name)
    return archive


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--url")
    parser.add_argument("--provider-id", default="alpha_radar")
    parser.add_argument("--subscriber-id", default="receiver_a")
    args = parser.parse_args()
    try:
        archive = generate(
            args.output,
            url=args.url,
            provider_id=args.provider_id,
            subscriber_id=args.subscriber_id,
        )
    except (ValueError, OSError):
        parser.exit(
            2, "Cannot generate handoff: check parameters and use a new output directory.\n"
        )
    print(f"Receiver archive: {archive.resolve()}")


if __name__ == "__main__":
    main()
