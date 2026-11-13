"""配置GUI专用回环SSH入口：仅转发模式及登记配置，不能执行设备动作。"""
import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from acceptance_bridge import control_command, validate_fixture_root

READS={'system.capabilities','catalog.get','registry.get','modes.list','modes.get','modes.preflight','recipes.list','tasks.list','tasks.get','tasks.find','tasks.events','tasks.result','schedules.list','schedules.get','schedules.runs','backups.list','backups.get','backups.access','storage.summary','storage.list'}
ACTIONS={'mode_save','mode_clone','mode_archive','registry_save'}


def checked_request(command,raw):
    if command!=control_command or len(raw)>1024*1024:raise ValueError('隔离入口只支持固定配置协议')
    request=json.loads(raw)
    if (not isinstance(request,dict) or set(request)!={'version','id','method','params'}
            or type(request['version']) is not int or request['version']!=1
            or not isinstance(request['id'],str) or not 1<=len(request['id'])<=200
            or not isinstance(request['params'],dict) or not isinstance(request['method'],str)):
        raise ValueError('隔离配置请求格式无效')
    if request['method'] not in READS:
        action=request['params'].get('action')
        if request['method'] not in ('tasks.submit','tasks.withdraw') or not isinstance(action,str) or action not in ACTIONS:
            raise ValueError('隔离入口禁止其他写操作')
    return request


def suppress(root,request,response):
    params=request['params']
    if request['method']!='tasks.submit' or params.get('action')!='mode_save':return False
    if response.get('version')!=1 or response.get('id')!=request['id'] or response.get('ok') is not True:return False
    task=response.get('result')
    if (not isinstance(task,dict) or not isinstance(task.get('id'),str) or not re.fullmatch(r'[0-9a-f]{32}',task['id'])
            or task.get('status')!='succeeded' or task.get('actor')!='uid:'+str(os.geteuid())
            or task.get('action')!=params['action'] or task.get('idem_key')!=params.get('key') or task.get('payload')!=params.get('payload')):
        return False
    try:(root/'suppress-next-mode-save').unlink()
    except FileNotFoundError:return False
    return True


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository',type=Path);parser.add_argument('root',type=Path)
    args=parser.parse_args();root=validate_fixture_root(args.root)
    sys.path.insert(0,str(args.repository.resolve(strict=True)))
    from controller.daemon import rpc_exchange
    request=checked_request(os.environ.get('SSH_ORIGINAL_COMMAND',''),sys.stdin.buffer.read(1024*1024+1))
    response=rpc_exchange(root/'backend/control.sock',request)
    with (root/'relay-requests.jsonl').open('a') as out:
        out.write(json.dumps(dict(method=request['method'],action=request['params'].get('action'),ok=response.get('ok')))+'\n')
    if suppress(root,request,response):return 74
    print(json.dumps(response,ensure_ascii=False));return 0


if __name__=='__main__':
    try:sys.exit(main())
    except Exception:
        print('隔离配置协议未完成，未执行任意命令',file=sys.stderr);sys.exit(65)
