"""通用模式执行；设备操作由经过验证的服务适配器提供。"""
from core.modes import plan_mode
from .store import TERMINAL
from .errors import UnconfirmedNodeAction


class ModeExecutor:
    def __init__(self, tasks, modes, adapter):
        self.tasks, self.modes, self.adapter = tasks, modes, adapter

    def run(self, task_id, *, before_mutation=None):
        task = self.tasks.get(task_id)
        if task['status'] in TERMINAL:
            return task
        if task['status'] != 'queued' or task['action'] != 'apply_mode':
            raise ValueError('任务不可自动执行，需要核对类型和实际状态')
        target = self.modes.get(task['payload']['mode_id'], task['payload']['revision'])
        try:
            initial = self.adapter.snapshot()
            plan = plan_mode(target, initial)
        except Exception as exc:
            self.tasks.fail_if_queued(task_id, '变更前检查未通过：' + str(exc))
            return self.tasks.get(task_id)
        # 当前使用全局入口锁；具体业务入口完成登记后可按实际依赖细化。
        self.tasks.claim(task_id, plan['lock_resources'] + ['entry:managed'])
        gate_attempted = False
        try:
            locked_plan, locked_catalog = self._plan(target, plan['lock_resources'])
            original = {key: locked_catalog['services'][key]['state'] for key in target['desired']}
            self.tasks.checkpoint(task_id, 'before_apply', {
                'mode_id': target['id'], 'mode_revision': target['revision'],
                'original': original, 'plan': locked_plan,
                'entries': locked_catalog.get('entries', {}), 'lock_resources': plan['lock_resources'],
            })
            self.tasks.transition(task_id, 'waiting_drain', '检查通过，暂停新增请求并等待排空')
            if before_mutation is not None: before_mutation()
            gate_attempted = True
            self.adapter.drain(locked_plan)
            current_plan, _ = self._plan(target, plan['lock_resources'])
            self.tasks.checkpoint(task_id, 'after_drain', {'plan': current_plan})
            if not self.tasks.begin_running(task_id):
                self._cancel(task_id, target)
                return self.tasks.get(task_id)
            for step in current_plan['steps']:
                self.adapter.apply(step)
            self.tasks.transition(task_id, 'verifying', '核对目标服务实际状态')
            if not self.adapter.verify(target['desired']):
                raise RuntimeError('目标服务验证未通过')
            self.adapter.open_entries(target['desired'])
            self.tasks.transition(task_id, 'succeeded', '目标配置与服务验证通过')
        except UnconfirmedNodeAction as exc:
            self.tasks.transition(task_id, 'needs_attention', str(exc))
        except Exception as exc:
            status = self.tasks.get(task_id)['status']
            if status in ('checking', 'waiting_drain'):
                try:
                    if gate_attempted:
                        if self.tasks.cancel_requested(task_id):
                            self._cancel(task_id, target)
                            return self.tasks.get(task_id)
                        before = self.tasks.checkpoints(task_id)['before_apply']
                        if not self.adapter.verify(before['original']):
                            self._rollback(task_id, target, str(exc))
                            return self.tasks.get(task_id)
                        self.adapter.restore_entries(before['entries'])
                    self.tasks.transition(task_id, 'failed', '执行前停止：' + str(exc))
                except Exception as restore:
                    self.tasks.transition(task_id, 'needs_attention', '入口恢复未确认：' + str(restore))
            else:
                self._rollback(task_id, target, str(exc))
        return self.tasks.get(task_id)

    def _plan(self, target, held_resources):
        catalog = self.adapter.snapshot()
        plan = plan_mode(target, catalog)
        if not set(plan['lock_resources']).issubset(held_resources):
            raise ValueError('服务依赖或锁范围发生变化，需重新提交')
        return plan, catalog

    def _cancel(self, task_id, target):
        try:
            before = self.tasks.checkpoints(task_id)['before_apply']
            if not self.adapter.verify(before['original']):
                self._rollback(task_id, target, '取消任务，恢复排空期间的变化', cancelled=True)
                return
            self.adapter.restore_entries(before['entries'])
            self.tasks.finish_cancel(task_id)
        except Exception as exc:
            self.tasks.transition(task_id, 'needs_attention', '取消后的入口恢复未确认：' + str(exc))

    def _rollback(self, task_id, target, reason, cancelled=False):
        self.tasks.transition(task_id, 'rolling_back', '按实际状态核对恢复：' + reason)
        try:
            before = self.tasks.checkpoints(task_id)['before_apply']
            original = before['original']
            restore = {key: target[key] for key in ('name', 'description', 'scope')}
            if 'catalog_revision' in target:
                restore['catalog_revision'] = target['catalog_revision']
            restore['desired'] = original
            # 回执丢失不能证明动作没执行，重新采样后只补偿实际差异。
            # 入口可能部分放行后失败；即使状态未知，也先关闭受管入口再检查补偿计划。
            self.adapter.drain_for_recovery(before['plan'])
            plan, _ = self._plan(restore, before['lock_resources'])
            self.tasks.checkpoint(task_id, 'rollback_after_drain', {'plan': plan})
            for step in plan['steps']:
                self.adapter.apply(step)
            if not self.adapter.verify(original):
                raise RuntimeError('原服务状态验证未通过')
            self.adapter.restore_entries(before['entries'])
            if cancelled:
                self.tasks.finish_cancel(task_id)
            else:
                self.tasks.transition(task_id, 'rolled_back', '已验证原服务状态并恢复入口')
        except Exception as exc:
            self.tasks.transition(task_id, 'needs_attention', '恢复未确认，保留锁和检查点：' + str(exc))
