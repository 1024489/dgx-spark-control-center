"""下载GUI专用本机SSH入口：只转发私有候选socket，绝不执行传入命令。"""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from acceptance_bridge import control_command,validate_fixture_root

READS={'system.capabilities','catalog.get','modes.list','recipes.list','tasks.list','tasks.get','tasks.find','tasks.events','tasks.result','schedules.list','schedules.get','schedules.runs','backups.list','backups.get','backups.access','storage.summary','storage.list','storage.node','downloads.catalog','downloads.preview','downloads.resume.preview','downloads.assets','downloads.asset','downloads.manifest'}
ACTIONS={'download_model','pause_download','resume_download'}


def checked_request(command,raw):
    if command!=control_command or len(raw)>1024*1024:raise ValueError('隔离入口仅支持固定下载协议')
    request=json.loads(raw)
    if not isinstance(request,dict) or set(request)!={'version','id','method','params'} or type(request['version']) is not int or request['version']!=1 or not isinstance(request['id'],str) or not 1<=len(request['id'])<=200 or not isinstance(request['params'],dict) or not isinstance(request['method'],str):raise ValueError('隔离下载请求格式无效')
    method=request['method'];params=request['params']
    if method not in READS:
        if method=='tasks.cancel':
            if set(params)!={'task_id'} or not isinstance(params['task_id'],str) or not re.fullmatch(r'[0-9a-f]{32}',params['task_id']):raise ValueError('隔离取消必须指向原下载任务')
        elif method not in ('tasks.submit','tasks.withdraw') or params.get('action') not in ACTIONS:raise ValueError('隔离入口不允许其他写操作')
    return request


def suppress(root,request,response):
    if request['method']!='tasks.submit' or not response.get('ok') or response.get('id')!=request['id']:return False
    action=request['params'].get('action');name={'download_model':'suppress-next-download','resume_download':'suppress-next-resume'}.get(action)
    task=response.get('result')
    if name is None or not isinstance(task,dict) or task.get('actor')!='uid:'+str(os.geteuid()) or task.get('action')!=action or task.get('idem_key')!=request['params'].get('key') or task.get('payload')!=request['params'].get('payload'):return False
    try:(root/name).unlink()
    except FileNotFoundError:return False
    return True


def main():
    os.umask(0o077);parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('repository',type=Path);parser.add_argument('root',type=Path);args=parser.parse_args()
    root=validate_fixture_root(args.root);sys.path.insert(0,str(args.repository.resolve(strict=True)))
    from controller.daemon import rpc_exchange
    request=checked_request(os.environ.get('SSH_ORIGINAL_COMMAND',''),sys.stdin.buffer.read(1024*1024+1))
    if request['method']=='tasks.cancel':
        with sqlite3.connect('file:'+str(root/'backend/control.sqlite')+'?mode=ro',uri=True) as db:row=db.execute('SELECT action FROM tasks WHERE id=?',(request['params']['task_id'],)).fetchone()
        if row is None or row[0]!='download_model':raise ValueError('隔离入口不能取消其他任务')
    response=rpc_exchange(root/'backend/control.sock',request)
    with (root/'relay-requests.jsonl').open('a') as out:out.write(json.dumps(dict(method=request['method'],action=request['params'].get('action'),ok=response.get('ok')))+'\n')
    if suppress(root,request,response):return 74
    print(json.dumps(response,ensure_ascii=False));return 0


if __name__=='__main__':
    try:sys.exit(main())
    except Exception:
        print('隔离下载协议未完成，未执行任意命令',file=sys.stderr);sys.exit(65)
