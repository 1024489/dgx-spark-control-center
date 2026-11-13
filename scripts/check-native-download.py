#!/usr/bin/env python3
"""原生下载三进程协议联调；错误阶段和错绑标记不得提前清除原journal。"""
import argparse
import hashlib
import json
import os
import signal
from pathlib import Path
import sqlite3
import subprocess
import tempfile



def run_check(command,log,timeout=30):
    # Foundation可能为Python另设进程组；仅回收本次新会话内的组。
    with subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True) as process:
        def stop():
            groups=set()
            try:
                pids=subprocess.check_output(['/bin/ps','-axo','pid='],text=True,timeout=2).split()
                for value in pids:
                    try:
                        pid=int(value)
                        if os.getsid(pid)==process.pid:groups.add(os.getpgid(pid))
                    except (ProcessLookupError,PermissionError):pass
            finally:
                if process.poll() is None:groups.add(process.pid)
                for group in groups:
                    try:os.killpg(group,signal.SIGKILL)
                    except ProcessLookupError:pass
        try:
            try:stdout,stderr=process.communicate(timeout=timeout)
            except BaseException:
                stop();stdout,stderr=process.communicate();log.write_text(stdout+stderr);raise
            log.write_text(stdout+stderr)
            return subprocess.CompletedProcess(command,process.returncode,stdout,stderr)
        finally:
            stop();process.wait()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checks-binary',type=Path,required=True)
    parser.add_argument('--repository',type=Path,required=True)
    parser.add_argument('--python',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    root=Path(tempfile.mkdtemp(prefix='native-download-proof-',dir=args.output)).resolve()
    results=[]
    for case in ('wrong_recover','wrong_download_key','repeated_resume'):
        directory=root/case
        count=0
        def run(phase,success=True):
            nonlocal count
            count+=1
            command=[str(args.checks_binary.resolve()),'--download-'+phase,str(directory),str(args.repository.resolve()),str(args.python.resolve())]
            outcome=run_check(command,root/(case+'-'+str(count)+'-'+phase+'.log'))
            if (outcome.returncode==0)!=success:raise AssertionError('原生阶段返回不符：'+case+'/'+phase)
        run('prepare')
        if case=='repeated_resume':run('resume')
        journal=directory/'pending-mode.local.json';before=journal.read_bytes()
        marker=directory/'download-journey.json';original=marker.read_bytes()
        if case=='wrong_download_key':
            value=json.loads(original);value['download_key']='another-original-key';marker.write_text(json.dumps(value))
        run('recover' if case=='wrong_recover' else 'resume',success=False)
        if not journal.exists() or journal.read_bytes()!=before:raise AssertionError('拒绝错误阶段或错绑标记后必须逐字节保留原journal：'+case)
        marker.write_bytes(original)
        if case!='repeated_resume':run('resume')
        run('recover')
        if journal.exists():raise AssertionError('正确恢复后原journal未清理')
        with sqlite3.connect('file:'+str(directory/'controller/control.sqlite')+'?mode=ro',uri=True) as db:
            counts={name:db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in ('tasks','download_tasks','download_assets','resource_locks')}
            if counts!=dict(tasks=2,download_tasks=1,download_assets=1,resource_locks=0):raise AssertionError(counts)
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchall():raise AssertionError('原下载数据库完整性失败')
            if db.execute('SELECT COUNT(*) FROM download_tasks WHERE call_active!=0').fetchone()[0]:raise AssertionError('原调用未退出')
        results.append(dict(case=case,journal_preserved_sha256=hashlib.sha256(before).hexdigest(),processes=count,counts=counts))
    proof=dict(scope='native_core_rpc_protocol_fixture_no_ssh_or_real_download',root=str(root),cases=results)
    (root/'proof.json').write_text(json.dumps(proof,ensure_ascii=False,indent=2))
    print(json.dumps(proof,ensure_ascii=False))


if __name__=='__main__':main()
