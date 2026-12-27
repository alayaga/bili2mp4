# B站离线缓存视频导出工具

这是一个 Windows 本地桌面工具，用于把 B 站 Android 离线缓存文件夹导出为 MP4。

工具会读取每个缓存文件夹中的 video.m4s、audio.m4s 和 JSON 元数据，并调用 FFmpeg 直接复制音视频流。视频和音频不会重新编码，因此不会因为导出而降低画质或音质。

## 重要说明：先把手机缓存取到电脑

这个工具处理的是 Windows 上已经可以访问的文件夹。它不会自动登录 B 站，不会自动操作手机，也不会绕过 Android 的存储权限。

B 站 Android App 的缓存通常位于：

    内部存储/Android/data/tv.danmaku.bili/download/

缓存目录中每个视频通常是一个独立文件夹，里面可能包含：

    某个缓存文件夹    ├─ video.m4s
    ├─ audio.m4s
    ├─ entry.json
    └─ 其他缓存文件

请尽量复制完整的视频文件夹，不要只复制 video.m4s。缺少 audio.m4s 时，工具只能导出为仅视频 MP4。

### 方法一：USB 文件传输

1. 用 USB 数据线连接手机和电脑，并解锁手机。
2. 在手机的 USB 用途中选择“文件传输”或“MTP”，不要选择“仅充电”。
3. 在 Windows 文件资源管理器中打开手机的内部存储。
4. 进入 Android、data、tv.danmaku.bili、download。
5. 把需要的视频缓存文件夹复制到电脑，例如：

    D:B站缓存download
6. 在本工具中选择复制到电脑后的文件夹，或者选择 download 上级目录。

Android 11 及更高版本可能限制 Windows 或普通文件管理器访问 Android/data。如果 Windows 看不到这个目录，这是手机系统的存储权限限制，不是本工具的报错。

### 方法二：使用 ADB 复制

如果手机已经开启 USB 调试，并且电脑安装了 Android SDK Platform-Tools，可以尝试在 PowerShell 中执行：

    adb devices

首次连接时请在手机上允许 USB 调试。设备状态显示为 device 后，可以尝试：

    adb pull /sdcard/Android/data/tv.danmaku.bili/download "D:B站缓存download"

如果 adb 未找到，请先安装 Platform-Tools 并把 adb.exe 加入 PATH。如果显示 unauthorized，请解锁手机并确认授权提示。如果显示没有权限，说明该手机或系统阻止了 ADB 读取这个目录，此时请改用 USB 文件传输、手机文件管理器或其他允许访问 Android/data 的方式。

### 方法三：先用手机文件管理器复制

部分手机文件管理器可以在获得系统授权后访问 Android/data。可以先把 download 中的缓存文件夹复制到手机的 Download 目录或 SD 卡，再通过 USB 传到电脑。

### 能不能让工具直接读取手机

如果 Windows 把手机目录以可访问的文件夹形式提供给 Python，理论上可以在界面中直接选择它。但不同手机的 MTP 文件夹并不一定能被 Python 当作普通路径使用，处理大量文件时也容易中断。

因此推荐先把缓存完整复制到电脑，再用本工具处理。工具当前不负责自动连接 USB、执行 MTP 操作或调用 ADB。

## 快速开始

1. 安装 Python 3，并确认包含 Tkinter。
2. 安装 FFmpeg，并让 ffmpeg.exe 位于系统 PATH 中。
3. 先按上面的方式把 B 站缓存文件夹复制到电脑。
4. 双击 启动工具.bat。
5. 点击“添加缓存文件夹”，可以重复添加多个缓存文件夹。
6. 选择导出目录并点击“开始导出”。

也可以在 PowerShell 中直接运行：

    py -3 ".ili2mp4.py"

## 支持的缓存结构

工具可以选择一个视频缓存文件夹，也可以选择包含多个视频缓存子文件夹的上级目录。它会递归查找含有有效 video.m4s 的文件夹。

如果手机缓存还没有复制完成、文件夹不完整或文件正在被占用，导出可能失败。建议复制完成后再开始处理，并确保电脑有足够的磁盘空间。

## 导出行为

- 默认按 UP 主建立子文件夹。
- 视频文件名优先使用 JSON 元数据中的原标题。
- 无法识别 UP 主时使用“未识别UP主”。
- 没有 audio.m4s 时导出为仅视频 MP4。
- 默认处理 entry.json 标记为未完成的缓存，并在日志中提示。
- 可以在界面中选择跳过未完成缓存。
- 同名文件默认自动添加序号，也可以选择覆盖或跳过。
- 弹幕 XML 不会写入导出目录。
- 原始缓存不会被删除。

## 依赖

- Windows
- Python 3
- Tkinter
- FFmpeg

如果 FFmpeg 不在 PATH 中，可以在界面里手动选择 ffmpeg.exe。

## 无损说明

这里的“无损”指音视频流复制和重新封装。工具不会重新压缩视频或音频，输入缓存本身如果是不完整的，导出的文件也会保留对应的不完整状态。

## 日志

运行日志保存在脚本所在目录的 导出工具.log。日志只记录处理状态和错误，不会删除源文件。
