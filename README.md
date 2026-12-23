# SubtitleFinder · AV 中文字幕批量查找

整理视频文件名，按番号批量搜索中文字幕，下载后直接用 PotPlayer 等播放器加载同名字幕。

[官方网站](https://waiting95.github.io/AV-Chinese-Subtitle-Finder/)　·　**[下载 v2.1.0 · Windows x64 免安装版](https://github.com/Waiting95/AV-Chinese-Subtitle-Finder/releases/download/v2.1.0/SubtitleFinder-v2.1.0.exe)**　·　[发布说明与 SHA-256](https://github.com/Waiting95/AV-Chinese-Subtitle-Finder/releases/tag/v2.1.0)　·　[使用指南](使用说明.txt)　·　[更新日志](更新日志.md)

## v2.1.0 · 批量改名与字幕联动

- 将视频或文件夹拖入窗口即可扫描。按住 Ctrl 拖入可追加并去重，单独拖入视频只处理指定文件。
- 按 F2 打开批量重命名编辑器。逐条或多选调整版本标记，例如将 `ABC-123-U.mp4` 改为 `ABC-123-U-LTX.mp4`。确认前可核对目标名、勾选范围与冲突。
- 在软件内改名时，可将同目录、同主文件名的 `.srt` 一起改名。不会监听资源管理器中的外部改名。目标已占用时不覆盖。
- 右键「打开文件所在位置」可在资源管理器中选中视频。无法选中时尝试打开文件夹。
- 修复 115 挂载盘仅文件 ID 变化时，部分无字幕视频改名后仍使用旧路径下载的问题。无法确认时暂停该项下载，请先核对目录并重新扫描。
- 支持小时为一位数字的 SRT 时间码。下载到 404 或 410 错误网页时，重新查询一次并提示原因，避免保存无效字幕。

![Studio 深色工作台](screenshots/v2.0.1/v2-dark.png)

<details><summary>查看浅色主题</summary>

![Studio 浅色工作台](screenshots/v2.0.1/v2-light.png)

</details>

## 第一次使用

1. 下载 EXE 并双击运行，无需 Python。程序未签名，Windows 可能显示 SmartScreen 提示，请核对下载来源和校验值。
2. 选择视频目录，按需开启“包含子文件夹”，点击“扫描”。
3. 在对比视图检查文件名。需要改名时先确认预览并处理冲突，不需要时直接搜索。
4. 点击“批量搜索”，选中视频查看候选。下载前检查右侧保存名，例如 `ABC-123-U-LTX.mp4` 对应 `ABC-123-U-LTX.srt`。

## Studio 三栏工作台
左侧按状态筛选，中间对比原名和规范名，右侧查看字幕候选和最终保存名。支持深浅主题、三档显示密度、独立列宽记忆和 Ctrl+K 命令面板。批量操作可区分选中项、筛选结果和全部文件。

## 重复扫描时少等一会儿
- 每次扫描重新检查本地文件。同名字幕已存在或文件带有 -C、-UC 标记时跳过搜索。
- 同一番号只查询一次。默认缓存未找到结果 7 天、已找到候选 24 小时。网络失败不会被记为未找到，可强制刷新。
- 默认 3 路并发，可在 1～5 之间调整。支持全局限速、退避、进度显示和取消。

## 文件名与字幕
- 识别广告前缀、尾部备注及 restored_wm 等命名，预览后再确认改名。建议先完成重命名，再下载字幕。
- 只接受 Subtitle Cat 标记为 translated from Chinese 的来源。遇到扩展名为 SRT、实际内容为 ASS/SSA 的字幕时，自动转换并检查时间码。
- 每个视频只保存一份同名 .srt，已有字幕不覆盖。改进云盘目录下临时写入失败的重试处理。

## 数据与隐私

视频及文件清单留在本机。在线查询会将番号发送给 Subtitle Cat，查看候选和下载会访问相应链接。来源标记由网站提供，不能保证翻译质量和时间轴匹配。

| 数据 | 默认位置 | 覆盖方式 |
| --- | --- | --- |
| 搜索缓存 | `%LOCALAPPDATA%\SubtitleFinder\cache.db` | `SUBTITLEFINDER_DATA_DIR` |
| 搜索/缓存设置 | `%LOCALAPPDATA%\SubtitleFinder\settings.json` | `SUBTITLEFINDER_DATA_DIR` |
| v2 界面偏好（主题、密度、面板宽度、列宽、排序等） | `%LOCALAPPDATA%\SubtitleFinder\ui-v2.ini` | `SUBTITLEFINDER_UI_SETTINGS`（单文件） |
| 视频与 `.srt` | 用户选择目录内，原位不覆盖 | — |

## 从源码运行

在 Windows x64 上使用 Python 3.12，在仓库根目录打开 PowerShell。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe subtitle_finder.py
```

命令行参数见 [使用说明](使用说明.txt)。测试和构建单文件 EXE 可运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\scripts\build_v2.ps1
```
