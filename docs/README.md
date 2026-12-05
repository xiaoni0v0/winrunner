# WinRunner

把一台 Windows 竞价实例作为 HTTP 算力节点。调用方提交 Git 仓库里的脚本或临时 Windows 命令，轮询状态，取回日志和文件。接口见 [API.md](<API.md>)。

## 安装 DSH 插件

在 DSH 的 **插件** 页面点击 **添加插件**，在「包名或地址」填入 `github:xiaoni0v0/winrunner`。本地开发时选择仓库根目录，而不是 `dsh-winrunner/`。插件只连接已单独部署的 WinRunner 服务，不安装或启动 Python 服务。地址和令牌配置见 [插件说明](<../dsh-winrunner/README.md>)。

## 运行 Python 服务

- 支持 Windows 10 / Windows Server 2016 或更新版本。需要 Python 3.10+、CMD、Windows PowerShell，以及 `PATH` 上的 Git for Windows（安装中须包含 Git Bash）。Runner 从 `git.exe` 对应的 Git 安装目录查找 Bash；如果 `git.exe` 是转发程序，会用 `git --exec-path` 定位安装目录。不使用 WSL 或 `PATH` 上的其他 `bash.exe`。Runner 不依赖第三方 Python 包。
- 服务端配置统一放在 [winrunner/config.py](<../winrunner/config.py>)，[main.py](<../main.py>) 只负责启动。先把 `TOKEN = "123456"` 改为自己的随机令牌；占位值不能启动。监听地址和端口设为 `0.0.0.0:18080`，不需要设置环境变量。不要提交真实令牌，制作通用镜像前应还原占位值。
- **启动前在云安全组中只允许调用端的出口 IP 访问 TCP 18080。** 所有 API 均要求 `Authorization: Bearer <token>`。HTTP 不防窃听或篡改；任务以 Runner 账号权限运行，不做沙箱，只接收可信调用方和脚本。
- 数据目录默认是项目目录下的 `.winrunner-data`；Runner 每次启动会清掉其中的旧项目和缓存。
- 启动时先检查 Git、CMD、Windows PowerShell、Git Bash 和 [config.py](<../winrunner/config.py>) 中的每个 Action 解释器。检查不通过时会列出缺失项并退出，不监听端口，也不清理数据目录。默认白名单含 `python`、`python3` 和 `node`，因此默认配置还要求安装 Node.js 并把 `node.exe` 加入 `PATH`。

在 PowerShell 中从项目目录启动（升级旧部署时，把本机配置值迁入新的 `winrunner/config.py`，并将启动命令改为 `python main.py`；不要提交令牌）：

```powershell
python main.py
```

默认同时打开 WinRunner 本机控制台。点关闭会短暂隐藏窗口，随后自动打开，不影响服务和任务；要停止服务并取消正在运行的任务，请在启动服务的终端按 **Ctrl+C**。如果任务或文件操作未能及时退出，服务会停止接收新工作、记录警告并分轮重试清理；确认退出前不会释放数据目录的锁。纯命令行或无桌面环境使用 `python main.py --nogui`（不加载 Tkinter）。Windows 上可用 `python -m unittest discover -s tests -v` 运行测试。

服务日志输出到控制台，并追加到 `winrunner/winrunner.log`，不自动轮转，每行最多 80 列。除 `127.0.0.1` 外，HTTP 请求在请求头解析完成后、读取正文前记一次：方法、路由模板、来源 IP，以及能识别的项目名、命令 ID、筛选与分页参数、`Content-Length` 或单段 `Range`。不记鉴权头、幂等键、原始 URL、文件路径、请求正文、响应状态码、耗时或任务结果。启动、连接满额及服务故障等诊断日志仍保留。任务输出仍只存在内存中，可用 API 或本机控制台读取。

## 本机控制台

内置窗口和 HTTP 服务操作同一个 Runner。GUI 不占 HTTP 连接，也不产生 HTTP 请求日志。窗口标题显示 WinRunner 版本，与 `/health` 返回的 `version` 一致。顶部约每秒刷新 CPU（含 5 秒和 60 秒平均值）、内存、磁盘、运行时长和 Runner ID。后台刷新线程暂时无法启动时，窗口会提示并自动重试，不需要重新打开。

- **项目**：「创建项目」打开独立窗口填写项目名和公开 HTTPS 仓库地址。选中项目可查看仓库和状态、打开项目文件或删除项目。删除时会先确认；成功后清理项目工作树、Git 缓存、任务记录和日志。
- **Action**：在选中项目后点「运行 Action」，填写提交哈希或前缀、解释器和脚本相对路径；有参数时填 JSON 字符串数组。提交前会提示新一轮将重置工作树、覆盖上轮 Action 记录；「取消 Action」只停止该轮，保留日志和当时仍可用的文件。
- **命令**：「项目」和「全局命令」各有六个状态复选框，默认全选；两张表可独立筛选，刷新时保留设置。可以提交 CMD、Windows PowerShell 或 Git Bash 命令，后两种支持多行。「取消命令」停止进程树但保留记录和日志；「删除命令」还会丢弃该条记录和日志。命令表默认按 36 进制 ID 数值降序（最新在上）；点击任意表头可排序，再点反转。刷新后按当前排序重新排列；同值时仍按 ID 降序，未记录的时间视为正无穷。
- **文件**：「项目文件」打开可独立操作的窗口。双击目录或输入项目相对目录路径可进入目录；列表支持分页。选中文件可下载完整文件或单个字节范围（如 `bytes=0-1023`），不会跳离当前目录。关闭文件窗口可取消尚未完成的下载。下载和日志导出会先写临时文件，成功后才替换目标；失败时不会覆盖原文件。如果临时文件未能删除，原因会写入服务日志。
- **日志**：选中命令或点「查看 Action」打开详情；可查看开始和结束时间、退出码、诊断、分页日志及命令原文。stdout 和 stderr 都可按最近一次刷新读到的长度跳到末尾，不会持续跟随新输出。取消命令和跳到末尾使用图标按钮，鼠标悬停可查看说明。两张命令表也显示开始和结束时间，均使用 Runner 所在机器的本地时区。stdout 和 stderr 页都可将当前已保存的原始字节导出到本机文件；导出和下载的目标须在 Runner 数据目录之外。命令原文和输出可能包含敏感信息，分享屏幕时请留意。

任务提交窗口的「进阶选项」支持设置等待时间（默认 `0`，立即返回；留空用服务默认值）和幂等键。幂等键与 HTTP 共用；重放需使用相同的作用域、字段和值。克隆、任务提交、取消、删除及文件读写都在后台执行；关闭提交窗口不会取消已经提交的任务。

本机控制台需要带 Tcl/Tk 的 Python 和交互桌面；用 `--nogui` 启动时不会打开窗口，也不能事后附加独立窗口。

本机控制台、HTTP 和 DSH 插件操作同一个 Runner。控制台取消 Action 时会核对当前选中的轮次；HTTP 和 DSH 按项目名取消当时的当前轮。控制台会在提交前检查表单；直接调用 HTTP 时，部分校验失败的提交仍会留下任务记录。DSH 覆盖 HTTP 的各类操作，但对单次文件、日志和 JSON 响应设有大小限制；细节见 [DSH 插件说明](<../dsh-winrunner/README.md>)。

## 任务和结果

[Project](<API.md#项目>) 同步克隆公开 HTTPS 仓库。项目下可以浏览文件、提交 Action，也可以在当前工作树里运行命令：

- [Action](<API.md#action>)：同一项目一次只能跑一个。新请求一旦占槽，就替换旧 Action 日志并尝试重置工作树，即使请求随后校验失败。取消 Action 会保留当时的日志和文件。
- [项目命令](<API.md#项目命令>)：支持 CMD、PowerShell 和 Git Bash，从当前工作树启动。每条命令有独立的 ID 和日志，不重置目录，也不覆盖已有记录。可以与其他命令和 Action 并行；共享文件由调用方协调。取消命令会强制终止其进程树但保留记录和日志；删除命令还会丢弃记录和日志，删除项目会一并清理其命令。

[全局命令](<API.md#全局命令>) 同样支持并行，但从 Runner 账号的用户目录启动，有独立的 ID 集合。

`timeout` 只限制 POST 等待响应的时间，不限制任务运行时长。每项任务用独立的 Windows Job Object 管理进程树。任务输出可通过 API 增量读取；日志只存在内存中，不限量、不自动淘汰。服务重启或实例回收前，请取走所需的日志、文件和检查点。

## 开发检查

若本机未安装 Black 或 mypy，可将它们装进项目的 `.venv`；运行服务和 GUI 不依赖这两个工具。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install black==26.3.1 mypy==1.19.1
$sources = @(git ls-files '*.py')
.\.venv\Scripts\python.exe -m black --config dev/pyproject.toml --check @sources
.\.venv\Scripts\python.exe -m mypy --config-file dev/pyproject.toml
npm test  # DSH 插件回归测试，无需启动 Runner。
```
