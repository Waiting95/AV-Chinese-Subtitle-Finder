# 中文字幕批量查找

在 Windows 上从视频文件名识别番号，向 Subtitle Cat 查询中文来源的字幕，并把字幕保存到视频旁。例如，`DEMO-123-U-LTX.mp4` 对应 `DEMO-123-U-LTX.srt`。

```mermaid
flowchart LR
    A[选择视频文件夹] --> B[扫描文件名]
    B --> C[跳过已有字幕的视频]
    B --> D[为其余视频搜索中文来源]
    D --> E[核对候选并下载同名 SRT]
```

## Windows 快速使用

1. 使用发布附件 `SubtitleFinder.exe`（Windows x64），双击打开即可。自行构建时，文件位于 `dist` 目录。
2. 点「选择文件夹」。工具会立即扫描。勾选「包含子文件夹」可重新扫描下级目录。
3. 点「批量搜索」，选中视频查看候选。双击候选可打开来源网页。
4. 点「下载选中字幕」，或点「下载全部最佳候选」为每个视频选用排名第一的候选。有多个剪辑或分段版本时，建议先核对候选。

## 匹配与保存规则

- 只接受番号匹配、且网站标为 `translated from Chinese` 的条目。详情页须有简体或繁体 SRT 下载链接。工具优先下载简体。来源标签由网站提供。
- 视频旁已有同名 `.srt`，或番号后含独立的 `-C`、`-UC` 标记时会跳过，包括 `DEMO-123-UC.mp4`。搜索只向网站发送识别出的番号。
- 更换文件夹会刷新视频和候选列表。手动编辑路径后可点「扫描视频」或「批量搜索」。
- 「未搜索到中文字幕」表示本次返回的候选中没有可用字幕。「查询失败，可重试」表示请求出错，可再次点「批量搜索」。部分请求失败时仍可下载已找到的候选。
- 下载会先校验 SRT 时间码，再写入同目录的临时文件，成功后才生成最终文件。已有字幕会受到覆盖保护。

## 从源码运行

已在 Windows x64、Python 3.12.10（含 Tkinter）上验证。应用运行只需 Python 标准库。

```powershell
python subtitle_finder.py
python subtitle_finder.py "D:\视频" --recursive
python subtitle_finder.py "D:\视频" --download
```

第一条打开图形界面。后两条使用命令行，分别递归搜索、搜索并下载。也可双击仓库中的「启动字幕查找.bat」。

## 测试和打包

在项目目录运行以下 PowerShell 命令。测试使用临时文件和模拟网页，其中一项会创建 Tk 窗口，需要桌面环境。

```powershell
python -m unittest discover -s tests -v
python -m venv .venv
.\.venv\Scripts\python -m pip install pyinstaller==6.22.3
.\.venv\Scripts\python -m PyInstaller --onefile --windowed --name SubtitleFinder subtitle_finder.py
```

使用 64 位 Windows Python 构建后，将 `dist\SubtitleFinder.exe` 作为 GitHub Release 附件上传。
