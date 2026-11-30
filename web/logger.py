"""单例 logger：文件（每日滚动，保留天数可设置）+ 控制台 + error 告警。

用法：
    from logger import get_logger
    log = get_logger(__name__)
    log.info("hello")

日志默认写到本文件同级的 logs/ 目录，每个 name 一个 <name>.log。
如需改目录，设置环境变量 LOG_DIR，或直接改下面的 LOG_DIR。

ERROR 及以上日志通过集群内网提交至 OPC 告警入口。
"""

import json
import logging
import os
import socket
import sys
import traceback
import urllib.request
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

LOG_DIR = Path(os.environ.get("LOG_DIR", Path(__file__).resolve().parent / "logs"))

OPC_ALERT_URL = "http://opc-host:18952/api/alerts"
ALERT_TIMEOUT_SECONDS = 5

_loggers: dict[str, logging.Logger] = {}


class OpcAlertHandler(logging.Handler):
    """将 ERROR 和 CRITICAL 日志上报到 OPC。"""

    def __init__(self, endpoint: str = "") -> None:
        super().__init__(level=logging.ERROR)
        self.endpoint = endpoint or os.environ.get("OPC_ALERT_URL") or OPC_ALERT_URL

    def emit(self, record: logging.LogRecord) -> None:
        try:
            hostname = socket.gethostname()
            message = (
                f"[{record.name}] {record.getMessage()}\n"
                f"机器：{hostname}\n"
                f"位置：{record.pathname}:{record.lineno} ({record.funcName})"
            )
            if record.exc_info:
                message += "\n\n" + "".join(
                    traceback.format_exception(*record.exc_info)
                ).rstrip()
            payload = json.dumps(
                {
                    "dedep_key": f"{hostname}:{record.name}:{record.pathname}:{record.lineno}",
                    "level": "critical" if record.levelno >= logging.CRITICAL else "error",
                    "message": message,
                }
            ).encode("utf-8")
            request = urllib.request.Request(
                self.endpoint,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=ALERT_TIMEOUT_SECONDS):
                pass
        except (OSError, ValueError):
            # 日志文件和控制台已记录原事件，网络故障不影响业务。
            pass


def get_logger(name: str, log_backup_days: int = 14) -> logging.Logger:
    if name in _loggers:
        return _loggers[name]

    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    formatter = logging.Formatter(
        fmt="[%(asctime)s.%(msecs)03d][%(filename)s:%(lineno)d][%(funcName)s][%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    file_handler = TimedRotatingFileHandler(
        filename=str(LOG_DIR / f"{name}.log"),
        when="midnight",
        backupCount=log_backup_days,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(logging.INFO)
    stream_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    # pytest 进程内不挂告警 handler：测试里的 error 路径不该惊动 admin
    if "pytest" not in sys.modules:
        logger.addHandler(OpcAlertHandler())

    _loggers[name] = logger
    return logger
