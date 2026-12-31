# PaperHub 0.8.1 验证记录

## 增量扫描实测

Linux 本地临时工作区，100 个子目录，20,000 份内容不同的单页合成 PDF。单独测量扫描与托管，未启用正文提取、索引或聚类。使用 Python 审计钩子统计打开的不同原始 PDF 路径，并校验任务明细和托管文件数。每次扫描仍遍历目录和文件属性。

| 场景 | 打开的原始 PDF | 跳过 | 进入处理队列 | 本次耗时 |
| --- | ---: | ---: | ---: | ---: |
| 首次导入 | 20,000 | 0 | 20,000 | 153.033 秒 |
| 无变化 | 0 | 20,000 | 0 | 2.210 秒 |
| 新增 5 份 | 5 | 20,000 | 5 | 2.755 秒 |
| 再次无变化 | 0 | 20,005 | 0 | 2.053 秒 |

可用 `.venv/bin/python scripts/check_incremental.py --count 20000 --add 5` 复测。Windows 使用 `.\.venv\Scripts\python.exe`。磁盘、目录结构、文件系统、缓存和实时防护软件都会影响耗时。合成数据结果不能用于预测真实大文件的首次导入时间。

- 用已发布的 0.8.0 创建有 5 份 PDF 的工作区，升级后首扫跳过 5 份，未读取 PDF 内容。
- Chromium 在真实服务上对两个来源执行全部增量扫描，记录分别跳过 3 份和 1 份。对第一个目录单独全量校验，核对 3 份，跳过 0 份。全文检索结果仍为 3 篇。
- 测试包括新文件带旧时间、文件替换后大小和修改时间未变、托管副本缺失、下载证据变化、延迟解析、定时任务、同步扫描、强制校验和修复。

## 回归检查和上版已有验证

- 在 Linux x86_64、CPython 3.12 上从源码包启动，解压路径含中文和空格。启动器安装依赖后 `pip check` 通过。根目录测试共 64 项通过，含 16 项托管相关测试。测试客户端有一条 Starlette 对 httpx 的弃用提示。
- 在 Chromium 中操作实际服务，配置两个目录，扫描四个位置的三份不同 PDF。页面显示两个来源、三份托管文件、四条来源记录。全文检索命中三篇。检查了文件夹浏览、时间证据、详情返回、编辑、暂停、启用以及窄屏布局。未观察到脚本异常或失败的 HTTP 请求。
- 独立 HTTP 测试同时启动服务和工作进程。移走两处原件后，仍能从搜索结果打开字节一致的托管 PDF。聚类、组内成员和文件修改时间线返回预期结果。
- 用 0.7.0 创建真实格式的临时工作区并导入一份嵌套目录下的 PDF。用 0.8.0 补托管，未托管数从 1 变为 0。停用原目录，生成快照并移动到其他路径，移走原工作区。两边只读校验均为 0 个错误，原层级和文件字节一致。
- 自动用例还覆盖空目录、排除目录、重叠来源、定时扫描、反复扫描、不同文件同名替换、托管副本损坏后修复、补托管原件缺失、历史版本打开和离线重新解析。用模拟的 Chrome、Edge 共用格式及 Firefox 下载数据库验证时间匹配、冲突保留和换副本后避免丢失已确认时间。用模拟下载响应验证本地文件和在线采集共用托管库。

## 验证边界

本次没有使用个人真实论文或浏览器记录。未执行真实两万篇 PDF 的吞吐量测试、线上会议采集、云端训练或 OCR 效果评测。原生 Windows 和实际跨操作系统迁移尚未实测。Windows 启动器、Windows 和 Ubuntu 的 [CI 示例](docs/ci/smoke.yml.example) 随源码提供。

## 本机复测

在解压后的项目根目录运行。`smoke.py` 使用临时工作区，完整回归测试需要额外的测试依赖。对实际托管库的只读校验请使用 README 里的 `verify_vault.py`。

Windows PowerShell

```powershell
.\start.bat --setup-only
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe scripts\smoke.py
.\.venv\Scripts\python.exe -m pip install "pytest>=8" "httpx==0.28.1"
.\.venv\Scripts\python.exe -m pytest -q
```

Linux

```sh
sh start.sh --setup-only
.venv/bin/python -m pip check
.venv/bin/python scripts/smoke.py
.venv/bin/python -m pip install 'pytest>=8' 'httpx==0.28.1'
.venv/bin/python -m pytest -q
```
