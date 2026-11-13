# Python 3.12兼容性修复

基于codex/backups的fd9402d，当前只在隔离树操作，未部署。

修复前Python3.12.14专项复现：test_model_runtime.py 18项、两个运行时ERROR（Connection:close读完后已关fd再次settimeout；深AST解析MemoryError未转成未知）；test_runtime_sandbox.py 39项、一个测试设置ERROR（patch importlib.import_module后再按字符串解析signal.signal，被前一mock劫持）。日志build/runtime-python312-red.log、build/sandbox-python312-red.log。前两项为业务缺陷RED，第三项是测试隔离问题，不冒称业务RED。380693a检查点说明误写了20/26项，此处按实际日志更正，原提交不重写。

后续修复须保留真实socket用例、时间/大小预算和未知状态语义；信号mock使用真实signal模块对象。最终数值与发布包待验证后补记。

## 完成证据

380693a → c69538d完成关闭响应、深AST及mock设置修复，18/39专项通过；6c1d040 → d9fd666补成功JSON/tar截断、已关闭空体超预算及只读0.9版本；c1e7e7b → 5dc084f补GET按时、HEAD响应头超总预算的实际RED/GREEN。先前831、833全量通过是阶段证据；最终Python3.12.14全量834项67.228秒通过，日志build/python312-final834-full-green.log。agents/core/controller覆盖6041/6484行（93.17%），coverage7.17.3，非分支覆盖。系统Python3.9.6运行时21项与sandbox专项也通过；之前831项全量是改动前基准，不冒称最新834项已在3.9全跑。

闭环措施：bounded_body在进入和返回时检查总预算，避免对已关闭fd设置timeout，检查非零剩余Content-Length；docker_response取得响应头后再检查总预算，保证HEAD同样受约束；异常仍在finally关闭响应和连接。深AST解析MemoryError保留未知元数据。测试用真实socketpair成功JSON/完整tar但声明多10字节的截断响应，以及HEAD受控时钟超时；mock按真实signal模块对象替换，不再被importlib.import_module劫持。

只读节点发布候选独立升级为0.9.0，不能用正式0.8版本静默替换新源码；控制0.8仍是未部署候选。完整源码包在build/runtime312-release-final-ro3bmlwy：只读5文件摘要29800bc59726d719f0d6a3ce0e9c1209197d920e6704e7ee4858c780e41b0a64；控制17文件摘要05e49a130ae6dbff5fe433bff00729a9cb0123d728dd1f19bdf570a5d0e0f549。两包均在独立cwd使用python3.9与3.12的-I -B导入通过，无SSH安装。发布脚本调用只由本地capture夹具接收，未发往设备。Python只读终审通过。

协调0.23的37份源码包不包含agents/model_runtime.py，因此此前摘要0c4170242e9b8e74b4a92c2985715d10f1e48b59a3daf73253404833b88dc950未因本次节点修复改变。本轮没有正式升级、释放原GPU锁或执行Docker窗口。完整目标继续，待合并候选/正式升级时必须重核完整组件版本和摘要。
