# Automated Data Collection Dashboard

自动化视频数据采集与管理平台

在同一个看板里检索 YouTube 和 Bilibili、预检候选、下载所选内容并跟踪任务。自动采集可按多个关键词检索和去重。链接下载支持平台原生解析、GreenVideo、BugPk、Wanyi 和视频直链。服务器执行采集、音视频质检和历史登记，无需部署大模型。

[安装](#安装) · [启动与访问](#启动与访问) · [验证](#验证) · [配置](#配置) · [操作指南与待办](scarpy_web/README.md)

## 安装

适用于 Linux x86-64 的普通用户。安装脚本使用独立的 Conda 前缀和 Wanyi 虚拟环境，无需激活虚拟环境。已验证的系统为 Ubuntu 20.04 x86-64、glibc 2.31。Windows 和 macOS 可通过 SSH 转发访问已部署的看板。

### 准备

- 使用 Git 获取完整仓库，进入同时含有 `scripts/`、`requirements/` 和 `scarpy_web/` 的根目录。选用可写、允许执行程序的空白副本。已有实例请先备份配置、登录信息和数据，另选目录进行新安装。
- 需要 Bash、Git、系统 CA 证书、[Conda / Miniforge](https://github.com/conda-forge/miniforge) 和 [uv](https://github.com/astral-sh/uv)。Ubuntu 20.04 还需 `dpkg-deb`。验收使用 Conda 24.11.3 和 uv 0.12.15。若命令装在用户目录，先把对应的 `bin` 目录加入 PATH。
- 安装时需要访问 conda-forge、PyPI、GitHub Releases、Chrome for Testing 和 Ubuntu 软件源。下载前请预留运行环境、安装缓存和媒体存储空间。自动采集会检查 5 GiB 的剩余空间下限。
- 浏览器采用无头模式。Linux 精简镜像可能仍缺少系统动态库。先参考[故障排查](#故障排查)，无需图形桌面。

### 新安装

```bash
conda --version
uv --version
bash scripts/install-linux.sh
```

脚本仅用于新目录。它依次创建环境、安装依赖、校验工具包、初始化空白数据目录，并实际启动一次无头 Chromium。显示 `Runtime checks passed.` 后可启动服务。脚本检测到已存在的运行环境、数据或服务目录会退出，避免覆盖旧实例。安装中断时先保留错误信息，排除问题后在新的干净目录重试。

### 依赖与落盘位置

|用途|版本定义或来源|安装位置|
|---|---|---|
|主服务、Python 3.11、FFmpeg 和 FFprobe|[主环境锁](requirements/main-linux-64.lock)、[Python 清单](requirements/requirements.txt)|`runtime/main/`|
|Bilibili 音视频工具|[媒体环境锁](requirements/bili-media-linux-64.lock)|`runtime/bili-media/`|
|YouTube 解析和 JavaScript 运行时|[yt-dlp、EJS 清单](requirements/youtube.txt)、[Deno 2.9.9](https://github.com/denoland/deno/releases/tag/v2.9.9)|`runtime/youtube/packages/`、`runtime/youtube/bin/`|
|Bilibili 与 GreenVideo 浏览器|[Playwright 及依赖](requirements/bilibili.txt)、Chromium Headless Shell 145.0.7632.6、Ubuntu 20.04 用户目录共享库|`runtime/browser/`|
|Bilibili 下载器|[BBDownT 2.1.7](https://github.com/LOVAHE/BBDownT/releases/tag/v2.1.7)|`runtime/bbdown/BBDownT_linux-x64`|
|Wanyi 解析|[项目依赖](wanyi/wanyi-watermark-master/pyproject.toml)、[uv 锁文件](wanyi/wanyi-watermark-master/uv.lock)|`wanyi/.venv/`|

[安装脚本](scripts/install-linux.sh)列出准确的环境创建命令。[工具下载器](scripts/fetch_tools.py)记录外部二进制文件、下载地址和 SHA-256。各渠道在固定子目录中查找工具。单独安装主环境的 Python 清单只覆盖表格第一行中的 Python 包。

## 启动与访问

在仓库根目录执行下列命令。默认地址为 [http://127.0.0.1:18766](http://127.0.0.1:18766/#download)。

```bash
./scarpy_web/bin/workbench start
./scarpy_web/bin/workbench status
```

远程部署时，在客户端终端保持 SSH 会话。按实际情况替换用户名、主机和 SSH 端口。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18766:127.0.0.1:18766 -p 22 username@server.example
```

服务仅监听服务器回环地址。请求会校验 Host 和 Origin，浏览器与服务使用相同的端口和 `127.0.0.1`。如已改端口，SSH 转发两端及浏览器地址须同步修改。

停止前先在看板确认没有运行中的检索或下载。重启时依次执行 stop 和 start，原有数据保留。

```bash
./scarpy_web/bin/workbench stop
```

## 验证

1. 可随时运行 `runtime/main/bin/python -I -B scripts/check_runtime.py` 检查本地依赖，不会提交下载。
2. 启动后进入「下载与检索」。查看手动与自动采集是否均显示两个平台，链接下载是否显示五种渠道。新实例应为零记录、零批次。
3. 使用自己有权采集的短视频进行一次小范围检索。先不限时长和画质，下载一个通过预检的候选，在「采集结果」核对音视频和「历史记录」中的条目。
4. 用一个目标测试自动采集，再用一条公开链接检查解析和下载。重复解析已完成的链接时应提示已有记录。重启后再次核对批次及历史。

也可在服务器用下列命令验证渠道是否注册。默认配置下应看到 `youtube` 和 `bilibili`，链接渠道应有 `native`、`greenvideo`、`bugpk`、`wanyi`、`direct`。

```bash
runtime/main/bin/python - <<'PY'
import json, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for name in ("searches", "auto", "links"):
    with opener.open("http://127.0.0.1:18766/api/" + name, timeout=5) as response:
        result = json.load(response)
        print(name, result.get("available_platforms"), result.get("available_providers", []))
PY
```

## 配置

默认读取 `scarpy_web/config/` 下的 `*.example.json`。无需为首次启动手动创建配置。如需修改端口或关闭某个渠道，停止服务后复制完整模板，再编辑自己的配置。

```bash
cp -n scarpy_web/config/web.example.json scarpy_web/config/web.json
```

- 本机同名配置会整体替代模板。只写 `port` 会漏掉访客设置。端口区间为 1024–65535，18765 保留。默认 `data_dir` 为 `scarpy_web/data/`，自定义时建议使用同级的 `data-实例名/`，保持在忽略范围内。
- `providers` 开关控制各渠道。YouTube 默认允许无登录文件访问公开内容。需要账号时，使用本人获授权的 Netscape 格式文件 `scarpy_web/private_cookies/youtube-cookies.txt`，设为仅本人可读写。BBDownT 的登录状态同样在本机单独管理。未登录时可用清晰度和候选可能减少。
- 需要自定义平台参数时同样从完整的 `agent.example.json` 和 `youtube.example.json` 复制。服务启动时会重新生成数据目录内的 `.settings/`，请勿直接修改派生文件。
- 工作台会在数据目录下创建 `history/`、`batches/` 和 `youtube_auto/`。服务日志位于 `scarpy_web/logs/workbench.log`。迁移前先停止任务并备份本机数据与配置。

## 故障排查

|现象|检查步骤|
|---|---|
|启动器找不到 Python|确认从仓库根目录完成了首次安装，且 `runtime/main/bin/python` 存在。Conda 前缀不宜直接移动。|
|首页正常但平台缺失|运行本地自检，检查浏览器、Deno、BBDownT、Wanyi 及配置开关。只检查首页状态无法确认各渠道可用。|
|Chromium 缺少系统库|在与脚本相同的系统环境安装。Ubuntu 20.04 会在本地解包 libgbm1 和 libwayland-server0。用下方命令检查仍然缺少的库，并通过系统包管理器或管理员补齐。|
|YouTube 要求登录、媒体分片超时|先区分账号验证和媒体网络问题。卡住的分片可能长期占用下载位置，必要时从看板停止该轮，保留已完成条目。暂不承诺大批量无人值守下载。|
|链接解析失败|检查来源公开权限、临时链接有效期和对应服务状态。渠道已注册只表示本机具备相应入口。|

```bash
LD_LIBRARY_PATH="$PWD/runtime/browser/sysroot/usr/lib/x86_64-linux-gnu:$PWD/runtime/main/lib" \
  ldd runtime/browser/browsers/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell
```

## 数据、许可与发布范围

请仅处理拥有或获准使用的内容。GreenVideo 和 BugPk 会把输入的链接发送到对应的外部服务，勿提交私密链接或登录凭据。仓库不包含个人登录信息、真实配置、测试样例、视频、历史记录、虚拟环境和工具二进制文件。

保留 [工作台应用的 MIT 声明](scarpy_web/app/LICENSE) 和 [Wanyi 的 Apache-2.0 许可](wanyi/wanyi-watermark-master/LICENSE)。[Wanyi 上游项目](https://github.com/Ryan7t/wanyi-watermark)及其他独立工具各自适用原有条款。GitHub 仓库根目录保留了 [Apache-2.0 许可证](https://github.com/yinghaopeng/Automated-Data-Collection-Dashboard/blob/main/LICENSE)。发布文件指纹见[源码清单](docs/RELEASE_MANIFEST.json)。
