英文说明：[../README.md](../README.md)

# Windows 大文件下载工作流

这套脚本用于**公开的 Hugging Face 模型仓库，按文件下载**。分片模型逐个指定文件，保存到同一个目标根目录即可。脚本使用现有网络环境，也支持为单个任务指定 HTTP 代理。计划任务为按需启用。

## 优势

- **断线不丢进度。** 这是这套工具要解决的场景：VPN 切换导致 CDN 关闭连接，或者终端 Ctrl+C 中止后重新运行，有的下载工具会因为下载目录为空、断点续传没有生效而从头重下；这里已收到的字节都即时写入 `<文件>.part`，下一次请求从 `.part` 当前大小开始续传，不会重复下载已有部分。实测多次跨网络切换、Ctrl+C、强杀进程和重启后都能从精确字节续上。
- **固定内容并强制校验。** 第一次运行就固定仓库提交、文件大小与摘要；后续按固定提交续传，`main` 更新不会让半成品拼到另一版内容上。只有大小和 SHA-256（或 Git SHA-1）校验通过才改名为正式文件。
- **后台续传。** 可注册为 Windows 计划任务，登录后由 `pythonw.exe` 静默续传，无执行时长上限，崩溃后自动重试。

## 开始下载

把 `hf_fetch.py` 和 `HfResumeTask.ps1` 放在同一个目录。已在本机用 Python 3.14、requests 2.34 和 urllib3 2.x 测试。若另一个 Python 环境缺少依赖，可在那个环境安装：

```powershell
python -m pip install "requests>=2.32" "urllib3>=2,<3"
```

选定模型后，在脚本目录运行。把 `组织/仓库` 和 `文件名.gguf` 替换成实际值。文件名支持仓库内相对路径：

```powershell
python .\hf_fetch.py '组织/仓库' '文件名.gguf' --dest 'D:\HF-Downloads'
```

默认单连接，分段请求，每段最多 32 MiB。下载限速 **1 MiB/s**。网络繁忙时可设 `--limit-mib 0.3`，想取消限速时设 `--limit-mib 0`。第一次运行会把解析出的提交、大小、校验值保存到任务文件。也可在建任务时用 `--revision` 指定提交或标签，或用 `--sha256` 附上发布者提供的独立 SHA-256。

目标路径为 `D:\HF-Downloads\组织\仓库\文件名.gguf`。下载中会看到同目录的四个文件：

- `.part` 保存已写入的数据。
- `.hf-job.json` 保存任务、固定的提交和校验信息。
- `.hf.log` 保存时间、实时进度、速度、剩余大小、ETA 与重试原因。
- `.hf.lock` 防止前台和后台同时写入，同一进程退出后系统会释放锁。

按 Ctrl+C、程序退出或重启 Windows 后，用启动时打印的任务文件路径续传：

```powershell
python .\hf_fetch.py --job 'D:\HF-Downloads\组织\仓库\文件名.gguf.hf-job.json'
```

其他工具留下的 `.incomplete` 或带 `.aria2` 的半成品，应先用原工具和它的控制文件续传。预分配文件可能包含未下载的空洞，因此不能只按文件长度判定已有字节。

使用 `--job` 会沿用原任务的来源、限速和代理参数。要临时改这些参数，可用原来的仓库、文件、目标目录、`--revision` 及原来提供的 `--sha256` 再执行一次，并明确传入新的选项。固定提交和已保存的数据会复用。若要下载同名文件的另一版，请用新的目标根目录。

```powershell
# 读取本地状态，无网络请求
python .\hf_fetch.py --job '任务文件路径.hf-job.json' --status

# 实时跟踪后台任务
Get-Content -LiteralPath '下载文件路径.gguf.hf.log' -Tail 12 -Wait

# 重新计算已完成文件的校验值
python .\hf_fetch.py --job '任务文件路径.hf-job.json' --verify
```

## 登录后自动续传

还没决定下载时，保留工作流即可。日后可先用 `--prepare` 写任务文件，这一步只写本地配置。然后按需注册计划任务：

```powershell
python .\hf_fetch.py '组织/仓库' '文件名.gguf' --dest 'D:\HF-Downloads' --prepare
$job = 'D:\HF-Downloads\组织\仓库\文件名.gguf.hf-job.json'
.\HfResumeTask.ps1 -Job $job -Action Register
.\HfResumeTask.ps1 -Job $job -Action Start
.\HfResumeTask.ps1 -Job $job -Action Status
```

计划任务在 Windows **重启后该用户登录时**启动，也可手动启动。它用 `pythonw.exe` 隐藏控制台，通过同一个日志文件报告状态，避免重复实例。Windows Task Scheduler 配置了异常退出后每两分钟尝试重启、最多三次。脚本内部对暂时性网络故障有独立重试。任务没有三天执行上限。休眠、关机或代理尚未启动时没有网络传输，环境恢复后再续传。注册和按需启动已经实测，未实际重启 Windows。

选择其他 Python 可在注册时传入 `-Python 'C:\路径\python.exe'`，该 Python 环境需具备上面列出的依赖。删除计划任务用 `.\HfResumeTask.ps1 -Job $job -Action Remove`，已有数据和任务文件可继续手动使用。

脚本会读取进程能看到的代理环境。某些代理环境变量只存在于当前终端，计划任务登录启动时未必能继承。如果你的本地代理地址固定，可以建任务时显式传入 `--proxy http://127.0.0.1:端口`。这只用于该任务，脚本不会保存代理账号密码。代理切换后，原任务可从已写入的位置继续建立连接。

## 为什么能续传

脚本从 Hub 响应确定精确的仓库提交、字节数和校验值。每段从固定提交的 `/resolve/` 入口发起，有新的请求参数以避免复用旧重定向。重试会重新解析签名链接。切换到另一个 Hub 入口前，会核对固定提交、文件大小和校验值。

未完成的数据连续写入 `.part`。重启时，下一次 Range 从磁盘上已有字节数开始。只有响应的 `206`、起止位置和总长度都正确才追加。服务器错误返回整文件的 `200` 或给出错误的 `Content-Range` 时，原数据会保留。写入期间每 10 秒或累计 16 MiB 同步一次，并在正常结束或可捕获错误退出该段时再次同步。硬断电前未落盘的数据可能需要重取，最终校验仍必须通过。

默认连接超时 15 秒、读取无响应超时 35 秒，持续 120 秒且平均低于 1 KiB/s 也会重连。重试采用退避，必要时尊重 `Retry-After`。默认网络重试次数不限，可用 `--attempts 5` 限制连续失败次数。限速值与停滞阈值都可调整，网络常态低于 1 KiB/s 时可相应降低 `--stall-bps`。

大文件用 Hub 公布的 SHA-256 验证，普通 Git 文件使用 Git blob SHA-1。提供额外的 `--sha256` 时也会校验该 SHA-256。通过大小和校验验证后才发布最终文件名。校验失败会保留 `.part`，避免把坏文件交给模型程序。确认需要重下时，可手动把坏文件移到旁边再继续。若第三方给了公开校验清单，优先用其独立 SHA-256 固定预期内容。

下载日志记录来源主机和 HTTP 状态，省略重定向签名和代理凭据。脚本仅支持公开文件。私有或需授权仓库请用官方 `hf download` 和 Hugging Face 官方登录流程。

## 下载源与工具比较

**Hugging Face 官方站**提供提交和内容元数据。实际文件可能经 CDN 签名 URL，也可由官方 `hf_xet` 客户端按块重建和去重。本次模型小文件的固定提交入口返回了可验证的 SHA-256，非零 Range 得到正确的 `206`。[官方文件下载文档](https://huggingface.co/docs/huggingface_hub/package_reference/file_download) · [Xet 下载协议](https://huggingface.co/docs/xet/download-protocol)

**HF-Mirror**是 Hub 兼容入口，但实际供源要看重定向。本机这次 HEAD 先得到 `308`，随后命中官方入口。指定非零 Range 后，官方和镜像最终都从 `us.aws.cdn.hf.co` 返回相同字节段。它可以作为备用入口，单靠更换入口无法判断底层线路是否变化。镜像文档也提到部分 Xet 接口可回退普通 HTTP。[HF-Mirror 使用说明](https://hf-mirror.com/)

**ModelScope、Gitee AI（模力方舟）**可作为独立发布源。ModelScope 的一个小配置文件实测返回 `206 bytes 100-199/726`。Gitee AI 文档说明仓库采用 Git/LFS。文件名相同也可能有不同版本，目前脚本不会把这些平台自动接到同一份 HF 部分文件上。如果发布者在这些平台同步了所选量化，先核对下载文件的 SHA-256 再使用。[ModelScope 项目](https://github.com/modelscope/modelscope) · [模力方舟仓库文档](https://www.moark.com/docs/products/models/repositories)

**huggingface_hub / `hf download`**适合访问授权仓库、整仓选文件、官方缓存和 Xet。实测本机 2.6.0 强制关闭 Xet、走普通 HTTP 时，受控 24 MiB 文件已落盘 10 MiB 后强制结束进程，再次执行仍从字节 0 请求。此结果只覆盖本机该版本的普通 HTTP 路径。[Hugging Face 缓存文档](https://huggingface.co/docs/huggingface_hub/en/guides/manage-cache)

**aria2**原生支持 Range、`.aria2` 控制文件、限速、停滞检测、会话保存及校验。本机 Windows 1.37.0 测试中保留了 1,572,864 字节，重启后真正的数据 Range 也从 1,572,864 开始。保留控制文件，并用固定提交的 `/resolve/` 入口；保存单次签名重定向地址会削弱恢复能力。适合已有 aria2 工作流的场景。[aria2 手册](https://aria2.github.io/manual/en/html/aria2c.html)

**hfd**负责仓库文件清单和筛选，实际下载依赖 Bash 下的 aria2 或 wget。本次只核对了上游脚本。它的 aria2 路径在发现大小不对且缺少 `.aria2` 控制文件时，可能删除该已有文件后重下。Windows PowerShell 下按单文件操作时，随附脚本省去了这一层依赖。[HF-Mirror 的 hfd 源码](https://gist.github.com/padeoe/697678ab8e528b85a2a7bddafea1fa4f)

## 本机验证结果

- **真实 Hub 与镜像。** 同一个公开权重小文件为 453,864 字节，两个入口独立下载并得到同一个 SHA-256。官网下载到 131,072 字节时强制结束进程，之后经 HF-Mirror 从 `131072–453863` 续传，只重新请求了剩余 322,792 字节的有效载荷。
- **受控断线和坏响应。** 本地 2.50 MiB 测试源依次模拟签名失效 403、写入 327,680 字节后断开套接字、读取无响应、忽略 Range 的 200、错误的 206。每次安全保留原数据，最终从 327,680 字节继续并通过 SHA-256。持续滴流测试也触发低速检测，从已写入的 5 字节继续。
- **校验和错误。** 受控源提供错误摘要，脚本保留完整部分文件，最终文件未发布。
- **Windows 后台。** 临时注册任务，通过任务计划程序启动已保存的任务，从 131,072 字节续传、校验并发布。测试任务已移除。真实 Windows 重启、真实代理节点切换和数十 GB 长跑均留待以后选定模型时验证。

