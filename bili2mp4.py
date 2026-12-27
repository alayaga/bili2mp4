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
        self.geometry("960x700")
        self.minsize(780, 560)

        self.selected_folders: list[Path] = []
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.running = False

        self.output_var = StringVar(value=str(Path(__file__).resolve().parent / DEFAULT_OUTPUT_NAME))
        self.ffmpeg_var = StringVar(value=detect_ffmpeg())
        self.organize_var = BooleanVar(value=True)
        self.skip_incomplete_var = BooleanVar(value=False)
        self.collision_var = StringVar(value="自动加序号")
        self.progress_var = StringVar(value="尚未开始")
        self.progress_value = tk.DoubleVar(value=0)

        self._build_ui()
        self.after(100, self._drain_events)

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        main = ttk.Frame(self, padding=12)
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)
        main.rowconfigure(5, weight=1)

        source_frame = ttk.LabelFrame(main, text="1. B站缓存文件夹（可重复添加多个）", padding=8)
        source_frame.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        source_frame.columnconfigure(0, weight=1)
        source_frame.rowconfigure(0, weight=1)

        list_frame = ttk.Frame(source_frame)
        list_frame.grid(row=0, column=0, sticky="nsew")
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.folder_list = tk_list = tk.Listbox(
            list_frame, selectmode=EXTENDED, height=5, exportselection=False
        )
        tk_list.grid(row=0, column=0, sticky="nsew")
        folder_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=tk_list.yview)
        folder_scroll.grid(row=0, column=1, sticky="ns")
        tk_list.configure(yscrollcommand=folder_scroll.set)

        source_buttons = ttk.Frame(source_frame)
        source_buttons.grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.add_button = ttk.Button(source_buttons, text="添加缓存文件夹", command=self.add_folder)
        self.add_button.grid(row=0, column=0, padx=(0, 6))
        self.remove_button = ttk.Button(source_buttons, text="移除选中", command=self.remove_selected)
        self.remove_button.grid(row=0, column=1, padx=(0, 6))
        self.clear_button = ttk.Button(source_buttons, text="清空列表", command=self.clear_folders)
        self.clear_button.grid(row=0, column=2)

        output_frame = ttk.LabelFrame(main, text="2. 导出设置", padding=8)
        output_frame.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        output_frame.columnconfigure(1, weight=1)

        ttk.Label(output_frame, text="导出到").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        self.output_entry = ttk.Entry(output_frame, textvariable=self.output_var)
        self.output_entry.grid(row=0, column=1, sticky="ew", pady=3)
        self.output_button = ttk.Button(output_frame, text="选择目录", command=self.choose_output)
        self.output_button.grid(row=0, column=2, padx=(8, 0), pady=3)

        ttk.Label(output_frame, text="FFmpeg").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        self.ffmpeg_entry = ttk.Entry(output_frame, textvariable=self.ffmpeg_var)
        self.ffmpeg_entry.grid(row=1, column=1, sticky="ew", pady=3)
        self.ffmpeg_button = ttk.Button(output_frame, text="选择 ffmpeg.exe", command=self.choose_ffmpeg)
        self.ffmpeg_button.grid(row=1, column=2, padx=(8, 0), pady=3)

        options = ttk.Frame(output_frame)
        options.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.organize_check = ttk.Checkbutton(options, text="按 UP 主建立文件夹", variable=self.organize_var)
        self.organize_check.grid(row=0, column=0, padx=(0, 18))
        self.skip_check = ttk.Checkbutton(
            options,
            text="跳过 entry.json 标记为未完成的缓存",
            variable=self.skip_incomplete_var,
        )
        self.skip_check.grid(row=0, column=1, padx=(0, 18))
        ttk.Label(options, text="同名文件").grid(row=0, column=2, padx=(0, 5))
        self.collision_combo = ttk.Combobox(
            options,
            textvariable=self.collision_var,
            values=("自动加序号", "覆盖", "跳过"),
            state="readonly",
            width=10,
        )
        self.collision_combo.grid(row=0, column=3)

        action_frame = ttk.Frame(main)
        action_frame.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        action_frame.columnconfigure(1, weight=1)
        self.start_button = ttk.Button(action_frame, text="开始导出", command=self.start_export)
        self.start_button.grid(row=0, column=0, padx=(0, 10))
        self.stop_button = ttk.Button(action_frame, text="停止", command=self.stop_export, state=DISABLED)
        self.stop_button.grid(row=0, column=1, sticky="w")
        self.progress = ttk.Progressbar(action_frame, variable=self.progress_value, maximum=100)
        self.progress.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(action_frame, textvariable=self.progress_var).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(3, 0)
        )

        log_frame = ttk.LabelFrame(main, text="运行日志", padding=6)
        log_frame.grid(row=5, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = ScrolledText(log_frame, height=12, wrap="word", state=DISABLED)
        self.log_text.grid(row=0, column=0, sticky="nsew")

        note = (
            "说明：导出使用 FFmpeg 直接复制音视频流，不重新编码。"
            "没有 audio.m4s 的缓存会导出为仅视频 MP4。原始缓存不会被删除。"
        )
        ttk.Label(main, text=note, foreground="#555555", wraplength=900).grid(
            row=6, column=0, sticky="w", pady=(8, 0)
        )

    def append_log(self, text: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=NORMAL)
        self.log_text.insert(END, f"[{timestamp}] {text}\n")
        self.log_text.see(END)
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
        self.append_log(f"已添加：{path}")

    def remove_selected(self) -> None:
        indexes = list(self.folder_list.curselection())
        for index in reversed(indexes):
            self.folder_list.delete(index)
            del self.selected_folders[index]

    def clear_folders(self) -> None:
        self.folder_list.delete(0, END)
        self.selected_folders.clear()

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

    def set_controls(self, enabled: bool) -> None:
        state = NORMAL if enabled else DISABLED
        for widget in (
            self.add_button,
            self.remove_button,
            self.clear_button,
            self.output_entry,
            self.output_button,
            self.ffmpeg_entry,
            self.ffmpeg_button,
            self.organize_check,
            self.skip_check,
            self.collision_combo,
        ):
            widget.configure(state=state)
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
                    self.progress_var.set(f"共 {payload} 个缓存，准备导出")
                elif kind == "progress":
                    percent, total, text = payload
                    if isinstance(percent, int) and percent <= total:
                        percent_value = percent / total * 100
                    else:
                        percent_value = float(percent)
                    self.progress_value.set(percent_value)
                    self.progress_var.set(str(text))
                elif kind == "fatal":
                    self.append_log("错误：" + str(payload))
                    messagebox.showerror(APP_TITLE, str(payload))
                elif kind == "done":
                    result = payload
                    self.running = False
                    self.set_controls(True)
                    if result.get("fatal"):
                        self.progress_var.set("处理失败")
                        continue
                    if result["stopped"]:
                        self.progress_var.set("已停止")
                    else:
                        self.progress_value.set(100)
                        self.progress_var.set("处理完成")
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
