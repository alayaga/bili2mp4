#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站离线缓存视频导出工具

功能
- 通过可视化界面添加一个或多个缓存文件夹
- 自动查找 video.m4s、audio.m4s 和 entry.json
- 使用 FFmpeg 直接复制音视频流，不重新编码
- 根据元数据按 UP 主和标题组织输出
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import END, EXTENDED, NORMAL, DISABLED, BooleanVar, StringVar, Tk, filedialog, messagebox
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText


APP_TITLE = "B站离线缓存视频导出工具"
DEFAULT_OUTPUT_NAME = "导出结果"
INVALID_FILENAME_CHARS = {
    "<": "＜",
    ">": "＞",
    ":": "：",
    '"': "＂",
    "/": "／",
    "\\": "＼",
    "|": "｜",
    "?": "？",
    "*": "＊",
}
RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
TITLE_KEYS = ("title", "video_title", "videotitle", "part", "pagename", "episode_title")
UP_KEYS = (
    "up_name",
    "upname",
    "uploader",
    "uploader_name",
    "author",
    "author_name",
    "owner_name",
    "uname",
    "upper_name",
)


@dataclass
class CacheItem:
    folder: Path
    video: Path
    audio: Path | None
    title: str
    uploader: str
    complete: bool | None


def clean_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        text = str(value)
    else:
        return ""
    text = re.sub(r"\s+", " ", text).strip()
    return text


def sanitize_filename(value: object, fallback: str, max_length: int = 150) -> str:
    text = clean_text(value)
    if not text:
        text = fallback
    chars: list[str] = []
    for char in text:
        if ord(char) < 32:
            chars.append("_")
        else:
            chars.append(INVALID_FILENAME_CHARS.get(char, char))
    text = "".join(chars).rstrip(" .")
    if not text:
        text = fallback
    if text.upper() in RESERVED_WINDOWS_NAMES:
        text = "_" + text
    if len(text) > max_length:
        text = text[:max_length].rstrip(" .")
    return text or fallback


def find_direct_file(folder: Path, filename: str) -> Path | None:
    target = filename.casefold()
    try:
        for child in folder.iterdir():
            if child.is_file() and child.name.casefold() == target:
                return child
    except (OSError, PermissionError):
        return None
    return None


def read_json_file(path: Path) -> object | None:
    try:
        raw = path.read_bytes()
    except (OSError, PermissionError):
        return None
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return json.loads(raw.decode(encoding))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return None


def iter_mapping_items(value: object):
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key), child
            yield from iter_mapping_items(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_mapping_items(child)


def metadata_title(data: object, fallback: str) -> str:
    if isinstance(data, dict):
        for key in ("title", "video_title", "videotitle"):
            value = clean_text(data.get(key))
            if value:
                return value

        page_data = data.get("page_data")
        if isinstance(page_data, dict):
            for key in ("title", "part", "pagename", "name"):
                value = clean_text(page_data.get(key))
                if value:
                    return value

        for key, value in iter_mapping_items(data):
            if key.casefold() in TITLE_KEYS:
                text = clean_text(value)
                if text:
                    return text

    return fallback


def metadata_uploader(data: object) -> str:
    if not isinstance(data, (dict, list)):
        return ""

    if isinstance(data, dict):
        # 常见的 owner / up / author 对象
        for container_key in ("owner", "up", "upper", "author", "user", "uploader"):
            container = data.get(container_key)
            if isinstance(container, dict):
                for name_key in ("name", "uname", "username", "nickname", "user_name"):
                    value = clean_text(container.get(name_key))
                    if value:
                        return value
            elif isinstance(container, str) and clean_text(container):
                return clean_text(container)

        for key in UP_KEYS:
            value = clean_text(data.get(key))
            if value:
                return value

    for key, value in iter_mapping_items(data):
        if key.casefold() in UP_KEYS:
            text = clean_text(value)
            if text:
                return text

    return ""


def metadata_complete(data: object) -> bool | None:
    if not isinstance(data, dict):
        return None
    for key in ("is_completed", "iscomplete", "completed", "complete"):
        value = data.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().casefold()
            if lowered in {"true", "yes", "1", "completed"}:
                return True
            if lowered in {"false", "no", "0", "incomplete"}:
                return False
    for key, value in iter_mapping_items(data):
        if key.casefold() in {"is_completed", "iscomplete"} and isinstance(value, bool):
            return value
    return None


def cache_folder_has_video(folder: Path) -> bool:
    video = find_direct_file(folder, "video.m4s")
    try:
        return video is not None and video.stat().st_size > 0
    except OSError:
        return False


def discover_cache_folders(selected_folders: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for root in selected_folders:
        root = root.expanduser()
        if not root.exists() or not root.is_dir():
            continue
        if cache_folder_has_video(root):
            found.add(root.resolve())
            continue
        try:
            for video_path in root.rglob("*"):
                if (
                    video_path.is_file()
                    and video_path.name.casefold() == "video.m4s"
                    and video_path.stat().st_size > 0
                ):
                    found.add(video_path.parent.resolve())
        except (OSError, PermissionError):
            continue
    return sorted(found, key=lambda p: str(p).casefold())


def load_cache_item(folder: Path) -> CacheItem | None:
    video = find_direct_file(folder, "video.m4s")
    if video is None:
        return None
    try:
        if video.stat().st_size <= 0:
            return None
    except OSError:
        return None

    audio = find_direct_file(folder, "audio.m4s")
    try:
        if audio is not None and audio.stat().st_size <= 0:
            audio = None
    except OSError:
        audio = None

    metadata_objects: list[object] = []
    for metadata_name in ("entry.json", "index.json", "video.json", "metadata.json"):
        metadata_path = find_direct_file(folder, metadata_name)
        if metadata_path is not None:
            metadata = read_json_file(metadata_path)
            if metadata is not None:
                metadata_objects.append(metadata)

    title = folder.name
    uploader = ""
    complete: bool | None = None
    for metadata in metadata_objects:
        if title == folder.name:
            title = metadata_title(metadata, folder.name)
        if not uploader:
            uploader = metadata_uploader(metadata)
        if complete is None:
            complete = metadata_complete(metadata)

    uploader = uploader or "未识别UP主"
    return CacheItem(
        folder=folder,
        video=video,
        audio=audio,
        title=title,
        uploader=uploader,
        complete=complete,
    )


def detect_ffmpeg() -> str:
    candidates: list[Path] = []
    from_path = shutil.which("ffmpeg")
    if from_path:
        candidates.append(Path(from_path))
    script_dir = Path(__file__).resolve().parent
    candidates.extend(
        [
            script_dir / "ffmpeg.exe",
            script_dir / "tools" / "ffmpeg.exe",
        ]
    )
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def format_size(size: int) -> str:
    value = float(size)
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


def choose_destination(
    output_root: Path,
    item: CacheItem,
    organize_by_up: bool,
    collision_mode: str,
) -> tuple[Path | None, bool, str]:
    folder_name = sanitize_filename(item.uploader, "未识别UP主")
    title = sanitize_filename(re.sub(r"\.mp4$", "", item.title, flags=re.IGNORECASE), "未命名视频")
    parent = output_root / folder_name if organize_by_up else output_root
    destination = parent / f"{title}.mp4"

    if not destination.exists():
        return destination, False, ""

    if collision_mode == "跳过":
        return None, False, f"目标已存在，跳过 {destination.name}"

    if collision_mode == "覆盖":
        return destination, True, ""

    stem = destination.stem
    suffix = destination.suffix
    for number in range(2, 100000):
        candidate = parent / f"{stem} ({number}){suffix}"
        if not candidate.exists():
            return candidate, False, f"目标已存在，自动使用 {candidate.name}"
    return None, False, "无法为同名文件生成新文件名"


def run_ffmpeg(ffmpeg: str, item: CacheItem, destination: Path, overwrite: bool) -> tuple[bool, str]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y" if overwrite else "-n",
        "-i",
        str(item.video),
    ]
    if item.audio is not None:
        command.extend(
            [
                "-i",
                str(item.audio),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "copy",
            ]
        )
    else:
        command.extend(["-map", "0:v:0", "-c:v", "copy"])

    command.append(str(destination))
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creation_flags,
        )
    except OSError as exc:
        return False, str(exc)

    if completed.returncode == 0:
        try:
            if destination.stat().st_size > 0:
                return True, ""
        except OSError:
            pass
        return False, "FFmpeg 返回成功，但输出文件不存在或为空"

    error = completed.stderr.strip()
    if len(error) > 1800:
        error = error[-1800:]
    try:
        if destination.exists():
            destination.unlink()
    except OSError:
        pass
    return False, error or f"FFmpeg 退出码 {completed.returncode}"


class ExporterApp(Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1120x760")
        self.minsize(960, 650)

        self.selected_folders: list[Path] = []
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.running = False

        self.output_var = StringVar(value=str(Path(__file__).resolve().parent / DEFAULT_OUTPUT_NAME))
        self.ffmpeg_var = StringVar(value=detect_ffmpeg())
        self.ffmpeg_var.trace_add("write", lambda *_args: self._refresh_ffmpeg_status())
        self.organize_var = BooleanVar(value=True)
        self.skip_incomplete_var = BooleanVar(value=False)
        self.collision_var = StringVar(value="自动加序号")
        self.progress_var = StringVar(value="尚未开始")
        self.progress_value = tk.DoubleVar(value=0)

        self._build_ui()
        self.after(100, self._drain_events)

    def _build_ui(self) -> None:
        ui_bg = "#F5F6F7"
        card_bg = "#FFFFFF"
        text = "#18191C"
        muted = "#9499A0"
        pink = "#FB7299"
        pink_active = "#FF85A8"
        border = "#E7E9EC"
        cyan = "#00AEEC"
        log_bg = "#20242A"

        self._ui_colors = {
            "info": (cyan, "#EAF8FF"),
            "success": ("#22B573", "#EAF9F1"),
            "warning": ("#C88920", "#FFF6DF"),
            "danger": ("#D94F6D", "#FFECEF"),
        }
        self.configure(bg=ui_bg)

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("App.TFrame", background=ui_bg)
        style.configure("Card.TFrame", background=card_bg)
        style.configure("Card.TLabel", background=card_bg, foreground=text)
        style.configure("Muted.Card.TLabel", background=card_bg, foreground=muted)
        style.configure(
            "Primary.TButton",
            background=pink,
            foreground="#FFFFFF",
            padding=(18, 9),
            font=("Microsoft YaHei UI", 10, "bold"),
            borderwidth=0,
        )
        style.map(
            "Primary.TButton",
            background=[("active", pink_active), ("pressed", "#E45E84"), ("disabled", "#E5B8C4")],
            foreground=[("disabled", "#FFFFFF")],
        )
        style.configure(
            "Secondary.TButton",
            background="#FFFFFF",
            foreground=text,
            padding=(12, 8),
            font=("Microsoft YaHei UI", 10),
            borderwidth=1,
        )
        style.map(
            "Secondary.TButton",
            background=[("active", "#FFF0F4"), ("pressed", "#FFE3EB"), ("disabled", "#F3F4F5")],
            foreground=[("disabled", "#B7BBC2")],
        )
        style.configure(
            "Danger.TButton",
            background="#FFFFFF",
            foreground="#D94F6D",
            padding=(12, 8),
            font=("Microsoft YaHei UI", 10),
            borderwidth=1,
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#FFF0F3"), ("pressed", "#FFE2E8"), ("disabled", "#F3F4F5")],
            foreground=[("disabled", "#C9AAB1")],
        )
        style.configure("Card.TCheckbutton", background=card_bg, foreground=text, padding=(0, 5))
        style.map("Card.TCheckbutton", background=[("active", card_bg)])
        style.configure("Path.TEntry", padding=(10, 7), fieldbackground="#FFFFFF")
        style.configure("Path.TCombobox", padding=(8, 6), fieldbackground="#FFFFFF")
        style.configure(
            "Bili.Horizontal.TProgressbar",
            troughcolor="#FFE1EA",
            background=pink,
            bordercolor="#FFE1EA",
            lightcolor=pink,
            darkcolor=pink,
            thickness=10,
        )

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        header = tk.Frame(self, bg=pink, height=100)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_propagate(False)
        header_inner = tk.Frame(header, bg=pink)
        header_inner.pack(fill="both", expand=True, padx=26, pady=11)
        header_inner.columnconfigure(1, weight=1)

        logo = tk.Label(
            header_inner,
            text="bilibili",
            bg=pink,
            fg="#FFFFFF",
            font=("Arial Rounded MT Bold", 24, "bold"),
        )
        logo.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 18))
        tk.Label(
            header_inner,
            text="离线缓存导出",
            bg=pink,
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 19, "bold"),
        ).grid(row=0, column=1, sticky="sw")
        tk.Label(
            header_inner,
            text="把手机里的 B 站缓存，原样封装成可播放的 MP4",
            bg=pink,
            fg="#FFEAF0",
            font=("Microsoft YaHei UI", 10),
        ).grid(row=1, column=1, sticky="nw", pady=(2, 0))
        tk.Label(
            header_inner,
            text="无损流复制  ·  本地处理",
            bg="#FFFFFF",
            fg=pink,
            padx=12,
            pady=6,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).grid(row=0, column=2, rowspan=2, sticky="e")

        main = ttk.Frame(self, style="App.TFrame", padding=(20, 13, 20, 11))
        main.grid(row=1, column=0, sticky="nsew")
        main.columnconfigure(0, weight=3)
        main.columnconfigure(1, weight=2)
        main.rowconfigure(0, weight=1)

        body = ttk.Frame(main, style="App.TFrame")
        body.grid(row=0, column=0, columnspan=2, sticky="nsew")
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)

        left = ttk.Frame(body, style="App.TFrame")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=3)
        left.rowconfigure(1, weight=2)
        left.rowconfigure(2, weight=1)

        right = ttk.Frame(body, style="App.TFrame")
        right.grid(row=0, column=1, sticky="nsew", padx=(10, 0))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        right.rowconfigure(1, weight=3)

        def make_card(parent: tk.Misc, title: str, subtitle: str) -> tuple[tk.Frame, ttk.Frame]:
            card = tk.Frame(
                parent,
                bg=card_bg,
                highlightbackground=border,
                highlightcolor=border,
                highlightthickness=1,
                bd=0,
            )
            card.columnconfigure(0, weight=1)
            card.rowconfigure(1, weight=1)
            heading = tk.Frame(card, bg=card_bg)
            heading.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 3))
            heading.columnconfigure(0, weight=1)
            tk.Label(
                heading,
                text=title,
                bg=card_bg,
                fg=text,
                font=("Microsoft YaHei UI", 11, "bold"),
                anchor="w",
            ).grid(row=0, column=0, sticky="w")
            tk.Label(
                heading,
                text=subtitle,
                bg=card_bg,
                fg=muted,
                font=("Microsoft YaHei UI", 9),
                anchor="w",
            ).grid(row=1, column=0, sticky="w", pady=(3, 0))
            content = ttk.Frame(card, style="Card.TFrame", padding=(14, 5, 14, 11))
            content.grid(row=1, column=0, sticky="nsew")
            content.columnconfigure(0, weight=1)
            return card, content

        source_card, source_content = make_card(
            left,
            "① 选择缓存来源",
            "可添加单个视频文件夹，也可以选择 download 上级目录",
        )
        source_card.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
        source_content.rowconfigure(0, weight=1)

        list_frame = ttk.Frame(source_content, style="Card.TFrame")
        list_frame.grid(row=0, column=0, sticky="nsew")
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.folder_list = tk.Listbox(
            list_frame,
            selectmode=EXTENDED,
            height=4,
            exportselection=False,
            bg="#F8F9FA",
            fg=text,
            selectbackground="#FFE1EA",
            selectforeground=text,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=border,
            highlightcolor=pink,
            activestyle="none",
            font=("Microsoft YaHei UI", 9),
        )
        self.folder_list.grid(row=0, column=0, sticky="nsew")
        folder_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.folder_list.yview)
        folder_scroll.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        self.folder_list.configure(yscrollcommand=folder_scroll.set)

        source_footer = ttk.Frame(source_content, style="Card.TFrame")
        source_footer.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        source_footer.columnconfigure(0, weight=1)
        self.source_count_var = StringVar(value="还没有添加缓存文件夹")
        ttk.Label(
            source_footer,
            textvariable=self.source_count_var,
            style="Muted.Card.TLabel",
        ).grid(row=0, column=0, sticky="w")
        source_buttons = ttk.Frame(source_footer, style="Card.TFrame")
        source_buttons.grid(row=0, column=1, sticky="e")
        self.add_button = ttk.Button(
            source_buttons,
            text="＋ 添加文件夹",
            command=self.add_folder,
            style="Primary.TButton",
        )
        self.add_button.grid(row=0, column=0, padx=(0, 6))
        self.remove_button = ttk.Button(
            source_buttons,
            text="移除选中",
            command=self.remove_selected,
            style="Secondary.TButton",
        )
        self.remove_button.grid(row=0, column=1, padx=(0, 6))
        self.clear_button = ttk.Button(
            source_buttons,
            text="清空",
            command=self.clear_folders,
            style="Secondary.TButton",
        )
        self.clear_button.grid(row=0, column=2)

        output_card, output_content = make_card(
            left,
            "② 设置导出位置",
            "输出到电脑硬盘，源缓存保持不变",
        )
        output_card.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        output_content.columnconfigure(1, weight=1)

        ttk.Label(output_content, text="导出目录", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10), pady=(2, 8)
        )
        self.output_entry = ttk.Entry(
            output_content,
            textvariable=self.output_var,
            style="Path.TEntry",
        )
        self.output_entry.grid(row=0, column=1, sticky="ew", pady=(0, 8))
        self.output_button = ttk.Button(
            output_content,
            text="选择目录",
            command=self.choose_output,
            style="Secondary.TButton",
        )
        self.output_button.grid(row=0, column=2, padx=(8, 0), pady=(0, 8))

        ttk.Label(output_content, text="FFmpeg", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 10), pady=(2, 2)
        )
        self.ffmpeg_entry = ttk.Entry(
            output_content,
            textvariable=self.ffmpeg_var,
            style="Path.TEntry",
        )
        self.ffmpeg_entry.grid(row=1, column=1, sticky="ew")
        self.ffmpeg_button = ttk.Button(
            output_content,
            text="选择程序",
            command=self.choose_ffmpeg,
            style="Secondary.TButton",
        )
        self.ffmpeg_button.grid(row=1, column=2, padx=(8, 0))
        self.ffmpeg_status_var = StringVar()
        self.ffmpeg_status_label = tk.Label(
            output_content,
            textvariable=self.ffmpeg_status_var,
            bg=card_bg,
            fg="#22B573" if self.ffmpeg_var.get() else "#D94F6D",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self.ffmpeg_status_label.grid(row=2, column=1, columnspan=2, sticky="w", pady=(4, 0))
        self._refresh_ffmpeg_status()

        options_card, options_content = make_card(
            left,
            "③ 导出规则",
            "按你的习惯整理文件名和目录",
        )
        options_card.grid(row=2, column=0, sticky="nsew")
        options_content.columnconfigure(0, weight=0)
        options_content.columnconfigure(1, weight=0)
        self.organize_check = ttk.Checkbutton(
            options_content,
            text="按 UP 主建立文件夹",
            variable=self.organize_var,
            style="Card.TCheckbutton",
        )
        self.organize_check.grid(row=0, column=0, sticky="w")
        self.skip_check = ttk.Checkbutton(
            options_content,
            text="跳过未完成缓存",
            variable=self.skip_incomplete_var,
            style="Card.TCheckbutton",
        )
        self.skip_check.grid(row=0, column=1, sticky="w", padx=(14, 0))
        ttk.Label(options_content, text="同名文件", style="Card.TLabel").grid(
            row=0, column=2, sticky="w", padx=(18, 5)
        )
        self.collision_combo = ttk.Combobox(
            options_content,
            textvariable=self.collision_var,
            values=("自动加序号", "覆盖", "跳过"),
            state="readonly",
            width=12,
            style="Path.TCombobox",
        )
        self.collision_combo.grid(row=0, column=3, sticky="w")

        status_card, status_content = make_card(
            right,
            "导出状态",
            "实时查看扫描和合并进度",
        )
        status_card.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
        status_content.columnconfigure(0, weight=1)
        self.status_badge = tk.Label(
            status_content,
            text="准备就绪",
            bg="#EAF8FF",
            fg=cyan,
            padx=10,
            pady=3,
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
        )
        self.status_badge.grid(row=0, column=0, sticky="w", pady=(2, 13))
        self.progress = ttk.Progressbar(
            status_content,
            variable=self.progress_value,
            maximum=100,
            style="Bili.Horizontal.TProgressbar",
        )
        self.progress.grid(row=1, column=0, sticky="ew")
        self.progress_var.set("选择缓存文件夹后开始")
        ttk.Label(
            status_content,
            textvariable=self.progress_var,
            style="Card.TLabel",
            font=("Microsoft YaHei UI", 10, "bold"),
        ).grid(row=2, column=0, sticky="w", pady=(12, 2))
        self.progress_detail_var = StringVar(value="等待添加缓存文件夹")
        ttk.Label(
            status_content,
            textvariable=self.progress_detail_var,
            style="Muted.Card.TLabel",
        ).grid(row=3, column=0, sticky="w")
        self.stats_var = StringVar(value="成功 0  ·  跳过 0  ·  失败 0")
        ttk.Label(
            status_content,
            textvariable=self.stats_var,
            style="Muted.Card.TLabel",
        ).grid(row=4, column=0, sticky="w", pady=(10, 0))
        ttk.Label(
            status_content,
            text="原始缓存不会被删除，导出过程可以随时停止",
            style="Muted.Card.TLabel",
            wraplength=310,
        ).grid(row=5, column=0, sticky="w", pady=(12, 0))

        log_card, log_content = make_card(
            right,
            "运行日志",
            "扫描、合并和错误信息会显示在这里",
        )
        log_card.grid(row=1, column=0, sticky="nsew")
        log_content.rowconfigure(1, weight=1)
        log_toolbar = ttk.Frame(log_content, style="Card.TFrame")
        log_toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        log_toolbar.columnconfigure(0, weight=1)
        self.clear_log_button = ttk.Button(
            log_toolbar,
            text="清空日志",
            command=self.clear_log,
            style="Secondary.TButton",
        )
        self.clear_log_button.grid(row=0, column=1, sticky="e")
        self.log_text = ScrolledText(
            log_content,
            width=42,
            height=7,
            wrap="word",
            state=DISABLED,
            bg=log_bg,
            fg="#E9EDF1",
            insertbackground=pink,
            selectbackground="#454B54",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            font=("Cascadia Mono", 9),
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")

        action_bar = tk.Frame(main, bg=ui_bg)
        action_bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        action_bar.columnconfigure(0, weight=1)
        tk.Label(
            action_bar,
            text="●  音视频流复制，不重新编码",
            bg=ui_bg,
            fg="#6B7078",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")
        action_buttons = ttk.Frame(action_bar, style="App.TFrame")
        action_buttons.grid(row=0, column=1, sticky="e")
        self.stop_button = ttk.Button(
            action_buttons,
            text="停止",
            command=self.stop_export,
            state=DISABLED,
            style="Danger.TButton",
        )
        self.stop_button.grid(row=0, column=0, padx=(0, 8))
        self.start_button = ttk.Button(
            action_buttons,
            text="开始导出  →",
            command=self.start_export,
            style="Primary.TButton",
        )
        self.start_button.grid(row=0, column=1)

        self.bind("<Control-o>", lambda _event: self.add_folder())
        self.bind("<Control-Return>", lambda _event: self.start_export())
        self.bind("<Escape>", lambda _event: self.stop_export())
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _refresh_ffmpeg_status(self) -> None:
        if not hasattr(self, "ffmpeg_status_label"):
            return
        if self.ffmpeg_var.get().strip() and Path(self.ffmpeg_var.get().strip().strip('"')).is_file():
            self.ffmpeg_status_var.set("● 已找到 FFmpeg，可以直接导出")
            self.ffmpeg_status_label.configure(fg="#22B573")
        else:
            self.ffmpeg_status_var.set("● 尚未找到 FFmpeg，请选择 ffmpeg.exe")
            self.ffmpeg_status_label.configure(fg="#D94F6D")

    def _update_folder_count(self) -> None:
        count = len(self.selected_folders)
        if count == 0:
            self.source_count_var.set("还没有添加缓存文件夹")
        elif count == 1:
            self.source_count_var.set("已添加 1 个缓存文件夹")
        else:
            self.source_count_var.set(f"已添加 {count} 个缓存文件夹")

    def _set_status_badge(self, text: str, tone: str = "info") -> None:
        if not hasattr(self, "status_badge"):
            return
        foreground, background = self._ui_colors.get(tone, self._ui_colors["info"])
        self.status_badge.configure(text=text, fg=foreground, bg=background)

    def append_log(self, text: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=NORMAL)
        self.log_text.insert(END, f"[{timestamp}] {text}\n")
        self.log_text.see(END)
        self.log_text.configure(state=DISABLED)

    def clear_log(self) -> None:
        self.log_text.configure(state=NORMAL)
        self.log_text.delete("1.0", END)
        self.log_text.configure(state=DISABLED)

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(title="选择一个B站离线缓存视频文件夹")
        if not folder:
            return
        path = Path(folder).resolve()
        if path in self.selected_folders:
            self.append_log("该文件夹已经在列表中")
            return
        self.selected_folders.append(path)
        self.folder_list.insert(END, str(path))
        self._update_folder_count()
        self.append_log(f"已添加：{path}")

    def remove_selected(self) -> None:
        indexes = list(self.folder_list.curselection())
        for index in reversed(indexes):
            self.folder_list.delete(index)
            del self.selected_folders[index]
        self._update_folder_count()

    def clear_folders(self) -> None:
        self.folder_list.delete(0, END)
        self.selected_folders.clear()
        self._update_folder_count()

    def choose_output(self) -> None:
        folder = filedialog.askdirectory(title="选择导出目录")
        if folder:
            self.output_var.set(folder)

    def choose_ffmpeg(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 ffmpeg.exe",
            filetypes=(("FFmpeg 可执行文件", "ffmpeg.exe"), ("所有文件", "*.*")),
        )
        if path:
            self.ffmpeg_var.set(path)
            self._refresh_ffmpeg_status()

    def set_controls(self, enabled: bool) -> None:
        state = NORMAL if enabled else DISABLED
        for widget in (
            self.folder_list,
            self.add_button,
            self.remove_button,
            self.clear_button,
            self.output_entry,
            self.output_button,
            self.ffmpeg_entry,
            self.ffmpeg_button,
            self.organize_check,
            self.skip_check,
        ):
            widget.configure(state=state)
        self.collision_combo.configure(state="readonly" if enabled else DISABLED)
        self.start_button.configure(state=state)
        self.stop_button.configure(state=DISABLED if enabled else NORMAL)

    def start_export(self) -> None:
        if self.running:
            return
        if not self.selected_folders:
            messagebox.showwarning(APP_TITLE, "请先添加至少一个B站缓存文件夹。")
            return
        ffmpeg = self.ffmpeg_var.get().strip().strip('"')
        if not ffmpeg:
            messagebox.showerror(APP_TITLE, "没有找到 FFmpeg。请在界面中选择 ffmpeg.exe。")
            return
        if not Path(ffmpeg).is_file():
            messagebox.showerror(APP_TITLE, f"FFmpeg 文件不存在：\n{ffmpeg}")
            return
        output_text = self.output_var.get().strip().strip('"')
        if not output_text:
            messagebox.showerror(APP_TITLE, "请选择导出目录。")
            return
        output = Path(output_text).expanduser()
        try:
            output.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"无法创建导出目录：\n{exc}")
            return

        self.running = True
        self.stop_event.clear()
        self.progress_value.set(0)
        self.progress_var.set("正在扫描缓存文件夹……")
        self.progress_detail_var.set("请稍候")
        self.stats_var.set("处理中……")
        self._set_status_badge("正在扫描", "info")
        self.append_log("开始扫描。原始缓存不会被删除。")
        self.set_controls(False)
        args = (
            list(self.selected_folders),
            output,
            ffmpeg,
            self.organize_var.get(),
            self.skip_incomplete_var.get(),
            self.collision_var.get(),
        )
        self.worker_thread = threading.Thread(target=self.worker, args=args, daemon=True)
        self.worker_thread.start()

    def stop_export(self) -> None:
        if self.running:
            self.stop_event.set()
            self._set_status_badge("正在停止", "warning")
            self.progress_var.set("当前文件完成后停止")
            self.append_log("已请求停止，将在当前文件处理完后停止。")
            self.stop_button.configure(state=DISABLED)


    def worker(
        self,
        selected_folders: list[Path],
        output: Path,
        ffmpeg: str,
        organize_by_up: bool,
        skip_incomplete: bool,
        collision_mode: str,
    ) -> None:
        log_path = Path(__file__).resolve().parent / "导出工具.log"

        def emit_log(message: str) -> None:
            self.events.put(("log", message))
            try:
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(f"[{datetime.now().isoformat(timespec='seconds')}] {message}\n")
            except OSError:
                pass

        exported = 0
        skipped = 0
        failed = 0
        stopped = False
        fatal_message = ""
        try:
            cache_folders = discover_cache_folders(selected_folders)
            emit_log(f"扫描到 {len(cache_folders)} 个缓存视频文件夹。")
            items: list[CacheItem] = []
            for folder in cache_folders:
                item = load_cache_item(folder)
                if item is not None:
                    items.append(item)

            if not items:
                fatal_message = "没有找到包含有效 video.m4s 的缓存文件夹。"
                self.events.put(("fatal", fatal_message))
                return

            self.events.put(("total", len(items)))
            for index, item in enumerate(items, start=1):
                if self.stop_event.is_set():
                    stopped = True
                    break

                state = "完整性未标记"
                if item.complete is False:
                    state = "entry.json 标记为未完成"
                    if skip_incomplete:
                        skipped += 1
                        emit_log(f"[{index}/{len(items)}] 跳过未完成：{item.folder}")
                        self.events.put(("progress", (index, len(items), f"已跳过 {item.title}")))
                        continue
                elif item.complete is True:
                    state = "已完成"
                stream_note = "视频+音频" if item.audio is not None else "仅视频"
                emit_log(f"[{index}/{len(items)}] {item.title} | {item.uploader} | {stream_note} | {state}")

                destination, overwrite, note = choose_destination(
                    output, item, organize_by_up, collision_mode
                )
                if destination is None:
                    skipped += 1
                    emit_log(f"跳过：{note}")
                    self.events.put(("progress", (index, len(items), f"已跳过 {item.title}")))
                    continue
                if note:
                    emit_log(note)

                try:
                    relative_source = item.folder.resolve().relative_to(output.resolve())
                    emit_log(f"提示：输出目录位于源缓存内（{relative_source}），请确认这是有意的。")
                except (ValueError, OSError):
                    pass

                ok, error = run_ffmpeg(ffmpeg, item, destination, overwrite)
                if ok:
                    exported += 1
                    emit_log(f"完成：{destination}")
                else:
                    failed += 1
                    emit_log(f"失败：{item.folder}\n{error}")
                percent = index / len(items) * 100
                self.events.put(("progress", (percent, len(items), f"{index}/{len(items)}")))
        except Exception as exc:
            fatal_message = str(exc)
            emit_log("发生未预期错误：" + repr(exc))
            emit_log(traceback.format_exc())
            self.events.put(("fatal", fatal_message))
            return
        finally:
            self.events.put(
                (
                    "done",
                    {
                        "exported": exported,
                        "skipped": skipped,
                        "failed": failed,
                        "stopped": stopped,
                        "fatal": fatal_message,
                        "log_path": str(log_path),
                    },
                )
            )

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.append_log(str(payload))
                elif kind == "total":
                    self.progress_value.set(0)
                    self.progress_var.set(f"发现 {payload} 个缓存，准备导出")
                    self.progress_detail_var.set(f"0 / {payload}")
                    self._set_status_badge("处理中", "info")
                elif kind == "progress":
                    percent, total, text = payload
                    if isinstance(percent, int) and percent <= total:
                        percent_value = percent / total * 100
                    else:
                        percent_value = float(percent)
                    self.progress_value.set(percent_value)
                    self.progress_var.set("正在处理")
                    self.progress_detail_var.set(str(text))
                elif kind == "fatal":
                    self.append_log("错误：" + str(payload))
                    self.progress_var.set("处理失败")
                    self.progress_detail_var.set("请查看运行日志")
                    self.stats_var.set("没有成功导出的文件")
                    self._set_status_badge("失败", "danger")
                    messagebox.showerror(APP_TITLE, str(payload))
                elif kind == "done":
                    result = payload
                    self.running = False
                    self.set_controls(True)
                    if result.get("fatal"):
                        self.progress_var.set("处理失败")
                        self.progress_detail_var.set("请查看运行日志")
                        self.stats_var.set("导出未完成")
                        self._set_status_badge("失败", "danger")
                        continue
                    self.stats_var.set(
                        f"成功 {result['exported']}  ·  跳过 {result['skipped']}  ·  失败 {result['failed']}"
                    )
                    self.progress_detail_var.set(
                        f"共 {result['exported'] + result['skipped'] + result['failed']} 个缓存已处理"
                    )
                    if result["stopped"]:
                        self.progress_var.set("已停止")
                        self._set_status_badge("已停止", "warning")
                    else:
                        self.progress_value.set(100)
                        self.progress_var.set("处理完成")
                        self._set_status_badge("完成", "success")
                    summary = (
                        f"导出完成\n\n"
                        f"成功：{result['exported']}\n"
                        f"跳过：{result['skipped']}\n"
                        f"失败：{result['failed']}\n\n"
                        f"日志：{result['log_path']}"
                    )
                    self.append_log(summary.replace("\n", " | "))
                    messagebox.showinfo(APP_TITLE, summary)
        except queue.Empty:
            pass
        self.after(100, self._drain_events)

    def on_close(self) -> None:
        if self.running:
            should_close = messagebox.askyesno(
                APP_TITLE,
                "导出正在进行，关闭窗口会中断界面监控。确定关闭吗？",
            )
            if not should_close:
                return
            self.stop_event.set()
        self.destroy()


def run_self_test() -> int:
    print(APP_TITLE)
    print("Python:", sys.version.split()[0])
    print("Tkinter: 可用")
    ffmpeg = detect_ffmpeg()
    print("FFmpeg:", ffmpeg or "未找到")
    if not ffmpeg:
        return 2
    try:
        completed = subprocess.run(
            [ffmpeg, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        print(completed.stdout.splitlines()[0] if completed.stdout else "FFmpeg 可执行")
        return completed.returncode
    except OSError as exc:
        print("FFmpeg 检查失败:", exc)
        return 2


def main() -> int:
    if "--self-test" in sys.argv:
        return run_self_test()
    app = ExporterApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
