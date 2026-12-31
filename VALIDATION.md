# PaperHub 0.7.0 验证记录

## 复现与修复范围

在 0.6.1 新工作区中，页面在没有当前索引时会走旧库接口。聚类返回 HTTP 409，时间线在缺少外部库时返回 HTTP 500。0.7.0 只使用当前工作区。空库打开检索、聚类、时间线均能返回正常空结果，未建索引时引导去采集或建索引。索引不可读时可重新构建。时间线不依赖索引。

## 已执行

- 在 Linux x86_64、CPython 3.12.16 上解压到含中文和空格的路径，从零安装，pip check 通过。用默认工作区和指定配置分别启动过服务。
- 根目录 tests 共 48 项通过。覆盖本地采集、任务恢复、单篇与重复文本、组内检索、分页、跨年 ISO 周、不完整发表日期、同一论文多份文件、索引失败回退、索引删除与损坏、变更文件重新提取、重复扫描复用，以及收件箱、综述和训练的已有用例。测试客户端依赖有一条 Starlette 关于 httpx 的弃用提示。
- 用独立服务进程、真实工作进程和临时工作区跑 HTTP 检查。目录带有中文、空格和 #，扫描大写扩展名 PDF，检索只出现在正文的词，打开原 PDF 对照字节，核对分组成员与时间线。
- Chromium 网页操作使用 9 份生成的文本型 PDF。全部提取到正文，自动分成 3 组，acoustic 命中 2 篇。点击分组、论文详情、返回列表及时间线柱条均可用。指定 2 组后能切回原来的 3 组索引。检查期间未观察到页面脚本异常或失败的 HTTP 请求。
- 2 万条合成题名和摘要的检查使用 10 种模板和 25 个发表年份。聚类成员总数 20,000，时间线合计 20,000，acoustic 命中 2,000。此项只校验数据覆盖与检索计数，不能用于推断 2 万篇真实 PDF 的解析速度、磁盘需求或聚类质量。

## 平台和范围限制

Windows x64 提供批处理启动器，已对 CPython 3.12 检查 PyMuPDF、NumPy、SciPy、scikit-learn、PyArrow 和 Pydantic 等主要依赖的 Windows 安装包解析。未在原生 Windows 运行。[Windows 和 Ubuntu 的 GitHub Actions 配置示例](docs/ci/smoke.yml.example) 随源码提供。仓库未启用此工作流，可按下方步骤在本机复测。

本次使用独立测试材料。未访问用户的实际论文目录，未执行云端训练、线上采集验收或 OCR 效果评估。网络服务和可选模型需按本机环境配置。

## 自行复测

先按 README 启动一次，或给启动器加 --setup-only。下述脚本在临时目录创建数据。基础验收可只执行 smoke.py，规模检查不读取论文库。完整回归测试需安装额外测试依赖。

Windows PowerShell

```powershell
.\.venv\Scripts\python.exe scripts\smoke.py
.\.venv\Scripts\python.exe scripts\check_scale.py --count 20000
.\.venv\Scripts\python.exe -m pip install "pytest>=8" "httpx==0.28.1"
.\.venv\Scripts\python.exe -m pytest -q
```

Linux

```sh
.venv/bin/python scripts/smoke.py
.venv/bin/python scripts/check_scale.py --count 20000
.venv/bin/python -m pip install 'pytest>=8' 'httpx==0.28.1'
.venv/bin/python -m pytest -q
```

## 网页示例

主题聚类显示关键词、成员数和组内检索入口。

![9 篇测试论文的分组和已选分组的成员](docs/clusters.png)

文件修改时间视图展开所选月份，点击论文题名可看详情。

![论文时间线按月份展开](docs/timeline.png)
