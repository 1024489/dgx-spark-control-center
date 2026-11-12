"""SSH 固定入口：只转发版本化 JSON 到私有 Unix socket。"""
import json
import sys
from pathlib import Path
from .daemon import MAX_REQUEST, rpc_exchange
from .rpc import RPCService


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if not raw or len(raw) > MAX_REQUEST:
            raise ValueError('管理请求缺失或超限')
        request = json.loads(raw)
        result = rpc_exchange(Path.home() / '.local/state/sparkmanager/control.sock', request)
    except (OSError, ValueError):
        result = RPCService.error(None, 'unavailable', '管理服务未连接，请检查安装和运行状态')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
