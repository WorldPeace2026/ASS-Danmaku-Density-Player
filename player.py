"""Local danmaku player: mpv + runtime on-screen density control."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from filter_ass import (
    AssDocument,
    AssScanResult,
    build_ass_text,
    filter_by_max_concurrent,
    find_sibling_ass,
    find_sibling_video,
    load_ass,
    preview_stats,
    scan_folder_for_ass,
)
from mpv_ipc import MpvPlayer, find_mpv_exe

TOOL_DIR = Path(__file__).resolve().parent
DEFAULT_FOLDER = Path()
TEMP_ASS_NAME = "danmaku_density_live.ass"


class DanmakuPlayerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("本地弹幕播放器 · 同屏控量")
        self.geometry("720x580")
        self.minsize(640, 520)

        self.doc: Optional[AssDocument] = None
        self.video_path: Optional[Path] = None
        self.srt_path: Optional[Path] = None
        self.mpv_exe = find_mpv_exe(TOOL_DIR)
        self.player: Optional[MpvPlayer] = None
        self.temp_ass = Path(tempfile.gettempdir()) / TEMP_ASS_NAME
        self._reload_lock = threading.Lock()
        self._reload_pending = False

        self.ass_var = tk.StringVar()
        self.video_var = tk.StringVar()
        self.max_var = tk.IntVar(value=40)
        self.stats_var = tk.StringVar(value="请加载 ASS 弹幕与视频")
        self.status_var = tk.StringVar(
            value=f"mpv: {self.mpv_exe}" if self.mpv_exe else "未找到 mpv.exe"
        )

        self._folder_scan: list[AssScanResult] = []

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if DEFAULT_FOLDER.is_dir():
            self._scan_folder(DEFAULT_FOLDER)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 5}
        root = ttk.Frame(self, padding=12)
        root.pack(fill=tk.BOTH, expand=True)

        # ASS
        row1 = ttk.Frame(root)
        row1.pack(fill=tk.X, **pad)
        ttk.Label(row1, text="弹幕 ASS:").pack(side=tk.LEFT)
        ttk.Entry(row1, textvariable=self.ass_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=6
        )
        ttk.Button(row1, text="浏览", command=self._browse_ass).pack(side=tk.LEFT)
        ttk.Button(row1, text="扫描目录", command=self._browse_folder).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        # Folder scan list
        scan_box = ttk.LabelFrame(root, text="目录内 ASS 弹幕（.srt 是对白不是弹幕）", padding=6)
        scan_box.pack(fill=tk.X, **pad)
        scan_row = ttk.Frame(scan_box)
        scan_row.pack(fill=tk.X)
        self.scan_list = tk.Listbox(scan_row, height=3, exportselection=False)
        self.scan_list.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.scan_list.bind("<Double-Button-1>", self._on_scan_select)
        ttk.Button(scan_row, text="选用", command=self._on_scan_select).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        # Video
        row2 = ttk.Frame(root)
        row2.pack(fill=tk.X, **pad)
        ttk.Label(row2, text="视频文件:").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.video_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=6
        )
        ttk.Button(row2, text="浏览", command=self._browse_video).pack(side=tk.LEFT)

        # Playback controls — pinned near top so they never get pushed off-screen
        play_box = ttk.LabelFrame(root, text="播放控制", padding=8)
        play_box.pack(fill=tk.X, **pad)
        btns = ttk.Frame(play_box)
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="▶ 播放", command=self._play, width=12).pack(
            side=tk.LEFT
        )
        ttk.Button(btns, text="暂停/继续", command=self._toggle_pause, width=12).pack(
            side=tk.LEFT, padx=6
        )
        ttk.Button(btns, text="停止", command=self._stop, width=10).pack(side=tk.LEFT)
        ttk.Button(
            btns, text="应用密度到播放中", command=self._apply_density, width=16
        ).pack(side=tk.LEFT, padx=6)

        # Density
        dens = ttk.LabelFrame(root, text="同屏弹幕上限（拖动即时生效）", padding=8)
        dens.pack(fill=tk.X, **pad)
        row3 = ttk.Frame(dens)
        row3.pack(fill=tk.X)
        ttk.Label(row3, text="上限:").pack(side=tk.LEFT)
        self.scale = ttk.Scale(
            row3, from_=1, to=200, orient=tk.HORIZONTAL, command=self._on_scale
        )
        self.scale.set(40)
        self.scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.max_label = ttk.Label(row3, text="40", width=4)
        self.max_label.pack(side=tk.LEFT)

        # Stats (shrinkable)
        box = ttk.LabelFrame(root, text="状态", padding=8)
        box.pack(fill=tk.BOTH, expand=True, **pad)
        ttk.Label(box, textvariable=self.stats_var, justify=tk.LEFT).pack(anchor=tk.W)
        ttk.Label(box, textvariable=self.status_var, foreground="#555").pack(
            anchor=tk.W, pady=(8, 0)
        )

        tip = (
            "用法：选好弹幕+视频 → 点「▶ 播放」→ 拖同屏上限调节密度。"
            "对白 .srt 会自动挂载。"
        )
        ttk.Label(root, text=tip, wraplength=680, foreground="#444").pack(
            anchor=tk.W, **pad
        )

    def _browse_ass(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 ASS 弹幕",
            filetypes=[("ASS", "*.ass"), ("所有", "*.*")],
        )
        if path:
            self.ass_var.set(path)
            self._load_ass(Path(path))

    def _browse_video(self) -> None:
        path = filedialog.askopenfilename(
            title="选择视频",
            filetypes=[
                ("视频", "*.mp4 *.mkv *.avi *.flv *.webm *.ts"),
                ("所有", "*.*"),
            ],
        )
        if path:
            p = Path(path)
            self.video_var.set(path)
            self.video_path = p
            ass = find_sibling_ass(p)
            if ass:
                self.ass_var.set(str(ass))
                self._load_ass(ass, warn_empty=True)

    def _browse_folder(self) -> None:
        path = filedialog.askdirectory(title="选择视频所在目录")
        if path:
            self._scan_folder(Path(path))

    def _scan_folder(self, folder: Path) -> None:
        self._folder_scan = scan_folder_for_ass(folder)
        self.scan_list.delete(0, tk.END)
        if not self._folder_scan:
            self.scan_list.insert(tk.END, "（此目录没有 .ass 文件）")
            self.status_var.set(f"目录: {folder}")
            return

        first_usable: Optional[Path] = None
        for item in self._folder_scan:
            if item.error:
                label = f"✗ {item.path.name}  解析失败"
            elif item.danmaku_count == 0:
                label = f"○ {item.path.name}  0 条（空文件，Downkyi 导出失败）"
            else:
                label = f"● {item.path.name}  {item.danmaku_count} 条"
                if first_usable is None:
                    first_usable = item.path
            self.scan_list.insert(tk.END, label)

        self.status_var.set(f"已扫描: {folder}（共 {len(self._folder_scan)} 个 ASS）")
        if first_usable:
            self.ass_var.set(str(first_usable))
            self._load_ass(first_usable, warn_empty=True)
        else:
            empty_names = ", ".join(r.path.name for r in self._folder_scan)
            messagebox.showwarning(
                "ASS 均为空",
                f"目录内 ASS 文件均无弹幕内容：\n{empty_names}\n\n"
                "这不是播放器识别问题，而是 Downkyi 导出时弹幕下载失败。\n"
                "请用 Downkyi 重新下载该视频的弹幕（XML/ASS）。\n"
                "注意：.srt 是对白字幕，不是弹幕。",
            )

    def _on_scan_select(self, _event=None) -> None:
        sel = self.scan_list.curselection()
        if not sel or not self._folder_scan:
            return
        idx = sel[0]
        if idx >= len(self._folder_scan):
            return
        item = self._folder_scan[idx]
        self.ass_var.set(str(item.path))
        self._load_ass(item.path, warn_empty=True)

    def _load_ass(self, path: Path, *, warn_empty: bool = True) -> None:
        try:
            self.doc = load_ass(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("加载失败", str(exc))
            return
        if warn_empty and self.doc.count_danmaku() == 0:
            messagebox.showwarning(
                "空弹幕文件",
                f"{path.name}\n\n"
                f"文件大小: {path.stat().st_size} 字节\n"
                "这个 ASS 只有样式头，没有任何 Dialogue 弹幕行。\n\n"
                "原因：Downkyi 导出时弹幕下载失败（不是播放器识别 bug）。\n"
                "解决：用 Downkyi 重新下载该集弹幕。\n\n"
                "提示：同目录的 .srt 是对白字幕，不能当弹幕用。",
            )
        video = find_sibling_video(path)
        if video:
            self.video_path = video
            self.video_var.set(str(video))
        # sibling srt without language suffix preferred
        srt = path.with_suffix(".srt")
        self.srt_path = srt if srt.is_file() else None
        self._refresh_stats()

    def _on_scale(self, _v: str = "") -> None:
        n = int(round(float(self.scale.get())))
        self.max_var.set(n)
        self.max_label.config(text=str(n))
        self._refresh_stats()
        if self.player and self.player.running:
            # Debounce rapid slider moves
            self._reload_pending = True
            self.after(250, self._debounced_apply)

    def _debounced_apply(self) -> None:
        if not self._reload_pending:
            return
        self._reload_pending = False
        self._apply_density()

    def _refresh_stats(self) -> None:
        if self.doc is None:
            self.stats_var.set("请加载 ASS 弹幕与视频")
            return
        n = int(self.max_var.get())
        s = preview_stats(self.doc.events, n)
        name = self.doc.source_path.name if self.doc.source_path else "?"
        srt_info = f"对白字幕: {self.srt_path.name}" if self.srt_path else "对白字幕: 无"
        self.stats_var.set(
            f"弹幕文件: {name}\n"
            f"弹幕总数: {s['total']}\n"
            f"同屏上限: {n}\n"
            f"当前保留: {s['kept']}  丢弃: {s['dropped']} ({s['drop_ratio']*100:.1f}%)\n"
            f"{srt_info}"
        )

    def _write_filtered_ass(self) -> Path:
        if self.doc is None:
            raise RuntimeError("未加载 ASS")
        n = int(self.max_var.get())
        # Drop entirely (no Comment) for smaller/faster reload during playback
        events, kept, dropped = filter_by_max_concurrent(
            self.doc.events, n, comment_dropped=False
        )
        text = build_ass_text(self.doc, events)
        self.temp_ass.write_text(text, encoding="utf-8-sig", newline="\n")
        self.status_var.set(
            f"已生成临时弹幕: 保留 {kept} / 丢弃 {dropped} → {self.temp_ass.name}"
        )
        return self.temp_ass

    def _play(self) -> None:
        if self.mpv_exe is None:
            messagebox.showerror(
                "缺少 mpv",
                "未找到 mpv.exe。请将便携版解压到 danmaku_density_tool/mpv/",
            )
            return
        if self.doc is None:
            messagebox.showwarning("提示", "请先加载 ASS 弹幕")
            return
        video = Path(self.video_var.get().strip() or "")
        if not video.is_file():
            messagebox.showwarning("提示", "请选择有效的视频文件")
            return

        try:
            ass_path = self._write_filtered_ass()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("过滤失败", str(exc))
            return

        try:
            if self.player is None:
                self.player = MpvPlayer(self.mpv_exe)
            elif self.player.running:
                self.player.stop()
            self.player.start(
                video,
                danmaku_ass=ass_path,
                subtitle_srt=self.srt_path,
            )
            self.status_var.set("播放中 — 拖动同屏上限可实时变稀")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("启动 mpv 失败", str(exc))

    def _apply_density(self) -> None:
        if self.doc is None:
            return
        if not (self.player and self.player.running):
            self._refresh_stats()
            return
        if not self._reload_lock.acquire(blocking=False):
            return
        try:
            self._write_filtered_ass()
            self.player.reload_subs()
            self._refresh_stats()
            self.status_var.set(
                f"已热重载弹幕（同屏上限 {int(self.max_var.get())}）"
            )
        except Exception as exc:  # noqa: BLE001
            self.status_var.set(f"重载失败: {exc}")
        finally:
            self._reload_lock.release()

    def _toggle_pause(self) -> None:
        if not (self.player and self.player.running):
            return
        try:
            paused = self.player.command("get_property", "pause")
            self.player.pause(not bool(paused))
        except Exception as exc:  # noqa: BLE001
            self.status_var.set(f"暂停失败: {exc}")

    def _stop(self) -> None:
        if self.player:
            self.player.stop()
        self.status_var.set("已停止")

    def _on_close(self) -> None:
        self._stop()
        try:
            if self.temp_ass.is_file():
                self.temp_ass.unlink()
        except Exception:
            pass
        self.destroy()


def main() -> None:
    if str(TOOL_DIR) not in sys.path:
        sys.path.insert(0, str(TOOL_DIR))
    app = DanmakuPlayerApp()
    app.mainloop()


if __name__ == "__main__":
    main()

