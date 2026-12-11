"""Tkinter GUI for ASS danmaku density control."""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from filter_ass import (
    AssDocument,
    export_filtered,
    find_sibling_video,
    load_ass,
    preview_stats,
)

DEFAULT_ASS = Path()


class DensityApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("本地 ASS 弹幕密度控制")
        self.geometry("640x420")
        self.minsize(560, 380)

        self.doc: Optional[AssDocument] = None
        self.last_output: Optional[Path] = None

        self.path_var = tk.StringVar()
        self.max_var = tk.IntVar(value=40)
        self.mode_var = tk.StringVar(value="concurrent")
        self.ratio_var = tk.DoubleVar(value=0.3)
        self.comment_var = tk.BooleanVar(value=True)
        self.stats_var = tk.StringVar(value="请先选择 ASS 弹幕文件")

        self._build_ui()

        if DEFAULT_ASS.is_file():
            self.path_var.set(str(DEFAULT_ASS))
            self._load_path(DEFAULT_ASS)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}
        frm = ttk.Frame(self, padding=12)
        frm.pack(fill=tk.BOTH, expand=True)

        # File row
        file_row = ttk.Frame(frm)
        file_row.pack(fill=tk.X, **pad)
        ttk.Label(file_row, text="ASS 文件:").pack(side=tk.LEFT)
        ent = ttk.Entry(file_row, textvariable=self.path_var)
        ent.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        ttk.Button(file_row, text="浏览…", command=self._browse).pack(side=tk.LEFT)
        ttk.Button(file_row, text="加载", command=self._reload).pack(side=tk.LEFT, padx=(6, 0))

        # Mode
        mode_row = ttk.LabelFrame(frm, text="过滤模式", padding=8)
        mode_row.pack(fill=tk.X, **pad)
        ttk.Radiobutton(
            mode_row,
            text="同屏上限（推荐）",
            variable=self.mode_var,
            value="concurrent",
            command=self._on_param_change,
        ).pack(anchor=tk.W)
        ttk.Radiobutton(
            mode_row,
            text="保留比例（整体抽样）",
            variable=self.mode_var,
            value="ratio",
            command=self._on_param_change,
        ).pack(anchor=tk.W)

        # Concurrent slider
        conc_row = ttk.Frame(frm)
        conc_row.pack(fill=tk.X, **pad)
        ttk.Label(conc_row, text="同屏上限:").pack(side=tk.LEFT)
        self.conc_scale = ttk.Scale(
            conc_row,
            from_=1,
            to=200,
            orient=tk.HORIZONTAL,
            command=self._on_scale,
        )
        self.conc_scale.set(40)
        self.conc_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.conc_label = ttk.Label(conc_row, text="40", width=4)
        self.conc_label.pack(side=tk.LEFT)

        # Ratio slider
        ratio_row = ttk.Frame(frm)
        ratio_row.pack(fill=tk.X, **pad)
        ttk.Label(ratio_row, text="保留比例:").pack(side=tk.LEFT)
        self.ratio_scale = ttk.Scale(
            ratio_row,
            from_=0.05,
            to=1.0,
            orient=tk.HORIZONTAL,
            command=self._on_ratio_scale,
        )
        self.ratio_scale.set(0.3)
        self.ratio_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.ratio_label = ttk.Label(ratio_row, text="30%", width=5)
        self.ratio_label.pack(side=tk.LEFT)

        ttk.Checkbutton(
            frm,
            text="丢弃的弹幕改为 Comment 注释保留（可再恢复）",
            variable=self.comment_var,
        ).pack(anchor=tk.W, **pad)

        # Stats
        stats_box = ttk.LabelFrame(frm, text="统计预览", padding=8)
        stats_box.pack(fill=tk.BOTH, expand=True, **pad)
        ttk.Label(stats_box, textvariable=self.stats_var, justify=tk.LEFT).pack(
            anchor=tk.W
        )

        # Buttons
        btn_row = ttk.Frame(frm)
        btn_row.pack(fill=tk.X, **pad)
        ttk.Button(btn_row, text="刷新预览", command=self._refresh_preview).pack(
            side=tk.LEFT
        )
        ttk.Button(btn_row, text="导出过滤后的 ASS", command=self._export).pack(
            side=tk.LEFT, padx=8
        )
        ttk.Button(btn_row, text="打开对应视频", command=self._open_video).pack(
            side=tk.LEFT
        )

        tip = (
            "导出后用 PotPlayer 打开视频，加载 *_densityN.ass；"
            "可同时保留原来的 .srt 对白字幕。"
        )
        ttk.Label(frm, text=tip, foreground="#555").pack(anchor=tk.W, **pad)

    def _on_scale(self, _value: str = "") -> None:
        v = int(round(float(self.conc_scale.get())))
        self.max_var.set(v)
        self.conc_label.config(text=str(v))
        self._refresh_preview()

    def _on_ratio_scale(self, _value: str = "") -> None:
        v = float(self.ratio_scale.get())
        self.ratio_var.set(v)
        self.ratio_label.config(text=f"{int(round(v * 100))}%")
        self._refresh_preview()

    def _on_param_change(self) -> None:
        self._refresh_preview()

    def _browse(self) -> None:
        initial = self.path_var.get() or str(Path.home())
        path = filedialog.askopenfilename(
            title="选择 ASS 弹幕文件",
            initialdir=str(Path(initial).parent) if initial else None,
            filetypes=[("ASS 字幕/弹幕", "*.ass"), ("所有文件", "*.*")],
        )
        if path:
            self.path_var.set(path)
            self._load_path(Path(path))

    def _reload(self) -> None:
        p = self.path_var.get().strip()
        if not p:
            messagebox.showwarning("提示", "请先选择 ASS 文件")
            return
        self._load_path(Path(p))

    def _load_path(self, path: Path) -> None:
        if not path.is_file():
            messagebox.showerror("错误", f"文件不存在:\n{path}")
            return
        try:
            self.doc = load_ass(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("加载失败", str(exc))
            self.doc = None
            return
        self.path_var.set(str(path))
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        if self.doc is None:
            self.stats_var.set("请先选择 ASS 弹幕文件")
            return

        total = self.doc.count_danmaku()
        mode = self.mode_var.get()
        if mode == "concurrent":
            max_c = int(self.max_var.get())
            stats = preview_stats(self.doc.events, max_c)
            text = (
                f"文件: {self.doc.source_path.name if self.doc.source_path else '?'}\n"
                f"编码: {self.doc.encoding}\n"
                f"弹幕 Dialogue 总数: {total}\n"
                f"同屏上限: {max_c}\n"
                f"预计保留: {stats['kept']}\n"
                f"预计丢弃: {stats['dropped']} "
                f"({stats['drop_ratio'] * 100:.1f}%)"
            )
        else:
            ratio = float(self.ratio_var.get())
            keep_n = int(round(total * ratio))
            drop_n = total - keep_n
            text = (
                f"文件: {self.doc.source_path.name if self.doc.source_path else '?'}\n"
                f"编码: {self.doc.encoding}\n"
                f"弹幕 Dialogue 总数: {total}\n"
                f"保留比例: {ratio * 100:.0f}%\n"
                f"预计保留: {keep_n}\n"
                f"预计丢弃: {drop_n} "
                f"({(drop_n / total * 100) if total else 0:.1f}%)"
            )
        self.stats_var.set(text)

    def _export(self) -> None:
        if self.doc is None:
            messagebox.showwarning("提示", "请先加载 ASS 文件")
            return
        try:
            if self.mode_var.get() == "concurrent":
                out, stats = export_filtered(
                    self.doc,
                    int(self.max_var.get()),
                    comment_dropped=self.comment_var.get(),
                )
            else:
                out, stats = export_filtered(
                    self.doc,
                    int(self.max_var.get()),
                    comment_dropped=self.comment_var.get(),
                    keep_ratio=float(self.ratio_var.get()),
                )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("导出失败", str(exc))
            return

        self.last_output = out
        messagebox.showinfo(
            "导出成功",
            f"已保存:\n{out}\n\n"
            f"保留 {stats['kept']} / 丢弃 {stats['dropped']} "
            f"({stats['drop_ratio'] * 100:.1f}%)",
        )
        self._refresh_preview()

    def _open_video(self) -> None:
        if self.doc is None or self.doc.source_path is None:
            messagebox.showwarning("提示", "请先加载 ASS 文件")
            return
        video = find_sibling_video(self.doc.source_path)
        if video is None:
            messagebox.showwarning("未找到视频", "同目录下没有匹配的视频文件")
            return
        try:
            os.startfile(str(video))  # type: ignore[attr-defined]
        except AttributeError:
            subprocess.Popen(["xdg-open", str(video)])
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打开失败", str(exc))


def main() -> None:
    # Ensure local imports work when launched from other cwd
    tool_dir = Path(__file__).resolve().parent
    if str(tool_dir) not in sys.path:
        sys.path.insert(0, str(tool_dir))
    app = DensityApp()
    app.mainloop()


if __name__ == "__main__":
    main()

