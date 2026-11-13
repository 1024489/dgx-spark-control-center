# Python 3.12兼容性修复

基于codex/backups的fd9402d，当前只在隔离树操作，未部署。

修复前Python3.12.14专项复现：test_model_runtime.py 18项、两个运行时ERROR（Connection:close读完后已关fd再次settimeout；深AST解析MemoryError未转成未知）；test_runtime_sandbox.py 39项、一个测试设置ERROR（patch importlib.import_module后再按字符串解析signal.signal，被前一mock劫持）。日志build/runtime-python312-red.log、build/sandbox-python312-red.log。前两项为业务缺陷RED，第三项是测试隔离问题，不冒称业务RED。380693a检查点说明误写了20/26项，此处按实际日志更正，原提交不重写。

后续修复须保留真实socket用例、时间/大小预算和未知状态语义；信号mock使用真实signal模块对象。最终数值与发布包待验证后补记。
