"""需要保留现场、不能继续发起节点变更的错误。"""


class UnconfirmedNodeAction(RuntimeError):
    """节点动作可能仍在执行或回执未保存，不允许猜测后继续写入。"""
