# PaperHub 0.8.0 验证记录

## 已执行的检查

- 在 Linux x86_64、CPython 3.12 上从源码包启动，解压路径含中文和空格。启动器安装依赖后 `pip check` 通过。根目录测试共 60 项通过，含 12 项托管相关测试。测试客户端有一条 Starlette 对 httpx 的弃用提示。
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
