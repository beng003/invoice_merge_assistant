#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发票合并小助手 (Invoice Merge Assistant)

把多张发票 PDF 与图片（手机拍的照片、扫描件）合并成一个 PDF，并自动处理横向 /
纵向页面的方向与尺寸问题。图片一律按「其他材料」对待：同样参与分类排序、拼版、
转扫描件，一张图片算一页。

两种用法
--------
图形界面：  python invoice_merge.py
命令行：    python invoice_merge.py --folder ./发票 -o 合并结果.pdf
报销场景：  python invoice_merge.py --folder ./发票 --size a4-rotate --sort pinyin

核心保证
--------
1. 内部按"保真"方式逐页复制（PyMuPDF insert_pdf），不改动原始内容，
   不重新压缩图像、不丢失文字层，因此不存在旋转或裁切导致的失真。
2. 尺寸策略只有两种：默认「统一 A4 纵向（横向页旋转填满）」，或「保持原始尺寸」
   逐页沿用原方向原大小。
3. 若页面被 CropBox 裁掉了内容，自动把裁剪框扩回内容范围（不超出 MediaBox）。
4. 若内容在页面里是横躺的，按需旋转页面扶正。
5. 缩放一律用 contain 方式居中放置，绝不拉伸变形、绝不裁切。
6. "统一 A4 纵向（横向页旋转填满）"模式把横向材料整体转 90° 后填满纸面，
   与人工粘贴报销凭证的习惯一致；纵向材料不受影响。
7. 默认在写盘前把整份输出转成扫描件（每页一张 300dpi 整页图片，无文字层），
   等同打印再扫回去；要保留矢量与文字层用 --no-scan 或取消界面上的勾选。
"""

from __future__ import annotations

import argparse
import atexit
import json
import locale
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__version__ = "1.4.0"

# --------------------------------------------------------------------------
# 依赖
# --------------------------------------------------------------------------

try:
    import pymupdf as fitz
except ImportError:  # 兼容旧版本的导入名
    try:
        import fitz  # type: ignore
    except ImportError:  # pragma: no cover
        sys.stderr.write(
            "缺少依赖 PyMuPDF。请先安装（Windows 的解释器名是 python，其余是 python3）：\n"
            "    python -m pip install pymupdf\n"
        )
        raise SystemExit(2)

# PyMuPDF 2.0 起捆绑了 onnx 布局模型，PyInstaller 不会打包那批资源，
# 打出来的 app 会一启动就 FileNotFoundError。1.x 才是本工具验证过的版本。
_PYMUPDF_MAJOR = 1
try:
    _pu_ver = getattr(fitz, "version", None)
    _pu_major = int(str(_pu_ver[0]).split(".")[0]) if _pu_ver else 0
except Exception:  # pragma: no cover - 版本号读不出来就别拦
    _pu_major = 0
if _pu_major and _pu_major > _PYMUPDF_MAJOR:
    sys.stderr.write(
        "PyMuPDF 版本过新（%s）：本工具按 1.x 验证，2.x 的 onnx 布局模型会让打包版启动失败。\n"
        "请改用 1.x：\n    python -m pip install 'pymupdf<2'\n" % (_pu_ver[0],)
    )
    raise SystemExit(2)

try:
    import numpy as _np
except Exception:  # pragma: no cover - numpy 只是加速项
    _np = None


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

A4_W, A4_H = 595.276, 841.89          # A4 纵向，单位 pt
MM = 72.0 / 25.4                       # 1 毫米对应的 pt

# 可作为报销材料的文件：PDF，以及手机拍照 / 扫描得到的图片。
# 图片在打开时先转成「一页 PDF」，之后拼版、扫描件、打印全走同一条流水线，
# 下游代码不需要区分「这是 PDF 还是图片」。
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff",
                  ".webp", ".gif", ".heic", ".heif")
SOURCE_SUFFIXES = (".pdf",) + IMAGE_SUFFIXES
# 这些格式 PyMuPDF 解不了（没编进解码器），macOS 上借系统 sips 先转 PNG。
SYSTEM_DECODE_SUFFIXES = (".heic", ".heif", ".webp")

SIZE_KEEP = "keep"                     # 保持每页原始尺寸与方向
SIZE_A4_ROTATE = "a4-rotate"           # 统一 A4 纵向，横向页内容旋转 90° 填满

SIZE_LABELS = {
    SIZE_KEEP: "保持原始尺寸",
    SIZE_A4_ROTATE: "统一 A4 纵向（横向页旋转填满）（推荐）",
}

# 尺寸策略的排列顺序，GUI 与命令行共用
SIZE_ORDER = (SIZE_KEEP, SIZE_A4_ROTATE)

# 横向页在"旋转填满"模式下统一转到的文字角度：内容顶部朝右，与拼版路径
# 的 BAND_ROTATE 摆向一致 —— 整本材料转着看的方向才是统一的。
# 注意这是「文本书写角度」，和 show_pdf_page 的 rotate 参数不是同一套记法，
# 两者数值相同不代表摆向相同，别顺手把它们合并成一个常量。
PORTRAIT_TEXT_ANGLE = 90

SORT_NATURAL = "natural"               # 自然排序：发票2 排在 发票10 前面
SORT_PINYIN = "pinyin"                 # 中文按拼音，拉丁 / 数字开头的排在中文之后
SORT_NAME = "name"                     # 纯文件名字典序
SORT_MTIME = "mtime"                   # 按修改时间

SORT_LABELS = {
    SORT_NATURAL: "自然排序（数字按大小）",
    SORT_PINYIN: "拼音顺序（中文习惯）",
    SORT_NAME: "文件名顺序",
    SORT_MTIME: "修改时间顺序",
}

SORT_ORDER = (SORT_NATURAL, SORT_PINYIN, SORT_NAME, SORT_MTIME)

# 报销材料的业务归类。启用"整理材料顺序"后按 CATEGORY_ORDER 排列：
# 酒店发票在最前（要拼版），差旅费报销单次之，票据粘贴单封面垫底。
CATEGORY_HOTEL = "hotel"            # 酒店发票（酒店结账单归"其他材料"，见 SETTLEMENT_HINTS）
CATEGORY_REIMBURSE = "reimburse"    # 差旅费报销单
CATEGORY_TRAVEL = "travel"          # 火车票、机票、登机凭证、行程单
CATEGORY_OTHER = "other"            # 其余材料
CATEGORY_COVER = "cover"            # 票据粘贴单封面

CATEGORY_ORDER = (CATEGORY_HOTEL, CATEGORY_REIMBURSE, CATEGORY_TRAVEL,
                  CATEGORY_OTHER, CATEGORY_COVER)

CATEGORY_LABELS = {
    CATEGORY_HOTEL: "酒店发票",
    CATEGORY_REIMBURSE: "差旅费报销单",
    CATEGORY_TRAVEL: "火车 / 飞机票据",
    CATEGORY_OTHER: "其他材料",
    CATEGORY_COVER: "票据粘贴单封面",
}

# 判定关键词，按先后顺序匹配，越靠前优先级越高。
# 封面关键词最具体故最先判定，避免"票据粘贴单封面"被别的规则抢走。
CATEGORY_KEYWORDS = (
    (CATEGORY_COVER, ("票据粘贴单", "粘贴单", "凭证封面", "报销封面", "封面")),
    (CATEGORY_REIMBURSE, ("差旅费报销单", "差旅报销单", "差旅费报销", "报销单", "报销审批单")),
    (CATEGORY_HOTEL, ("酒店", "宾馆", "旅店", "旅馆", "民宿", "客房", "住宿",
                      "入住", "房费", "饭店")),
    (CATEGORY_TRAVEL, ("机票", "飞机票", "登机", "航班", "行程单", "客票",
                       "火车票", "火车", "高铁", "动车", "铁路", "12306")),
)

# 本工具的输出文件名特征。文件夹模式下必须排除，否则"把整个文件夹合并"
# 会把上一次的合并结果再合并一遍。
OUTPUT_MARKERS = ("_合并_", "发票合并_", "_报告")

# 酒店出具的消费明细，不是税务发票 —— 归「其他材料」，不按酒店那样固定两张一页。
# 必须优先判定：这类单据正文里通常写着酒店名称，否则会被酒店关键词命中。
# 「水单」是携程 / 酒店给的宾客水单（住宿明细），和结账单同性质，一并归入。
# 「账单」单列：酒店前台打印的水单常存成扫描件（没有文字层），文件名叫
# 「04_住宿账单_…_8607房_1晚_419.09元.pdf」，只能靠文件名判断；名字里带「住宿」
# 会被酒店关键词抢走，于是被当成第二张酒店发票跟前一晚的发票拼在一页上。
# 「发票」二字仍然排除在外，所以「住宿账单发票.pdf」这种真发票不受影响。
SETTLEMENT_HINTS = ("结账单", "结帐单", "消费明细", "账单", "水单")

# 同样归「其他材料」的单据：电子登机凭证只是乘机时打出来的 A4 纸，
# 出差申请审批单是流程单据，都不是票据本身。必须早于火车 / 飞机关键词判定，
# 否则"登机"会被交通关键词抢走。
OTHER_DOC_HINTS = ("登机凭证", "登机牌", "boarding pass", "出差申请", "出差审批")

# 航旅纵横等平台出的「行程校验单」只是验真用的行程信息单（票价、航段、票号），
# 不是税务发票 —— 归「其他材料」。真正的机票发票长这样：
# 「电子发票（航空运输电子客票行程单）」，带"行程单"三个字但不带"校验单"。
# 它往往和校验单同一次行程各占一份，早先因为都含"机票"被并成一类，
# 结果去程发票配了回程校验单。同样排除带"发票"字样的文件，
# 避免把「发票+校验单」合并在一起的 PDF 误判成非发票。
VERIFY_HINTS = ("行程校验", "校验单")

# 拼版（band 排版）策略：把小材料各占纸张的一条横向区域，多张合排到一张纸上。
# 取值 = (最少条带, 最多条带, 允许旋转)。
# 酒店发票不再拿两张不同票凑一页：每张发票独占一页，同一页上下放两份相同的票
# （贴票时常要一式两份）。机票 / 火车票仍固定两张不同票据一页；其他材料三张一页，
# 且竖版单据转 90° 横躺进带子里成像更大 —— 同样一份 A4 竖版单据，横过来比硬塞着
# 不转大约一成半。
HOTEL_COPIES_ON_PAGE = 2
BAND_POLICIES: Dict[str, Tuple[int, int, bool]] = {
    CATEGORY_HOTEL: (HOTEL_COPIES_ON_PAGE, HOTEL_COPIES_ON_PAGE, False),
    CATEGORY_TRAVEL: (2, 2, False),
    CATEGORY_OTHER: (1, 3, True),
}

# 内容转 90° 后「顶部朝右」，与人工把竖版单据横贴在报销单上的方向一致
BAND_ROTATE = 270

# 每条带四周的呼吸空间：内容不贴边、不压虚线。相邻两份材料之间因此空出
# 2 倍的距离，裁切虚线正好走在这条通道的正中，下剪子不会碰到字。
BAND_INSET_MM = 6.0
BAND_LINE_COLOR = (0.42, 0.42, 0.42)
BAND_LINE_WIDTH = 0.7
BAND_LINE_DASHES = "[4 3] 0"

INK_THRESHOLD = 245                    # 灰度低于该值视为有内容
# 「极淡墨迹」的门槛：整条带上最深的像素都还比这亮，就只当它是水印 / 底纹，
# 不算内容。典型场景是系统导出的审批单、证明文件，正文只占上半页，下半页铺满
# 「20258604 王新龙 2026/11/09 10:07」这类极淡的斜向水印（实测灰度 217 起）——
# 按 INK_THRESHOLD 算会把内容框撑满整页，拼版时正文白白缩掉三成、下面留一大片
# 什么也没有的空白。正常文字的灰度都在 200 以下（黑字 0 起），200 这条线很安全；
# 一页里全是浅色时所有带子都会被剔掉，调用方按「没法判断」退回整页处理，不会误裁。
LIGHT_INK_LUMA = 200                   # 灰度 >= 该值的带子视为水印/底纹，不计入内容框
EDGE_TOL = 2.0                         # 内容距页边小于该值(pt)视为贴边
CLIP_TOL = 1.0                         # 内容超出页面超过该值(pt)判定为被裁切

# 报销金额汇总
DEFAULT_ALLOWANCE_PER_DAY = 200.0      # 伙食 + 市内交通补助：默认 200 元/天
CENT = Decimal("0.01")
ZERO_YUAN = Decimal("0.00")

# 内容框里剔除「孤立小碎片」的门槛。典型场景：整页 A4 单据的正文只占上半页，
# 底部单独一行「第 1 页 / 共 1 页」。若不剔除，墨迹框会被这行 8pt 小字撑满整页，
# 拼到半页带子里只能缩到 49%，正文小到看不清 —— 用户反馈"下面一小点可以忽略"。
# 判据必须保守：行距大的稀疏单据（正文各行间也隔着四五十 pt）不能被当成碎片。
# 所以要求「离主体极远」+「自身又薄又少墨」同时成立，宁可少剔不要误伤。
INK_ISOLATE_GAP_RATIO = 0.45           # 与主体的垂直间隔超过页高的该比例即视为孤立
INK_ISOLATE_GAP_MIN = 120.0            # 且至少有这么多 pt 的空白
INK_TINY_BAND_RATIO = 0.02             # 自身高度不足页高的该比例即视为薄片
INK_TINY_BAND_MAX = 16.0               # 且绝对高度不超过这么多 pt
INK_TINY_KEEP_SHARE = 0.15             # 薄片墨量超过主体的该比例就不动它（可能真是内容）


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------

class AnalyzeError(Exception):
    """分析阶段的可跳过错误。"""


class PdfLockedError(AnalyzeError):
    pass


class PdfEmptyError(AnalyzeError):
    pass


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------

@dataclass
class PageInfo:
    """单个源页面的分析结果。坐标均为「页面视觉坐标」，单位为 pt。"""

    source: Path
    page_no: int                       # 源文件内从 0 开始的页序号
    vis_w: float = 0.0                 # 视觉宽（已计入 rotation 属性）
    vis_h: float = 0.0
    rotation: int = 0                  # 源页 rotation 属性
    text_angle: Optional[int] = None    # 文本书写方向量化的角度 0/90/180/270
    text_share: float = 0.0            # 该方向的字符占比
    content_box: Optional[Tuple[float, float, float, float]] = None
    clipped: bool = False              # 内容是否被 CropBox 裁掉
    new_crop: Optional[Tuple[float, float, float, float]] = None
    fix_rotation: Optional[int] = None  # 输出时应设置的旋转角（None 表示保持原样）
    warnings: List[str] = field(default_factory=list)
    error: str = ""

    @property
    def landscape(self) -> bool:
        return self.vis_w > self.vis_h

    @property
    def orientation(self) -> str:
        return "横向" if self.landscape else "纵向"

    @property
    def unrotated_size(self) -> Tuple[float, float]:
        """去掉 rotation 属性后的原始页面尺寸。"""
        if self.rotation % 180:
            return (self.vis_h, self.vis_w)
        return (self.vis_w, self.vis_h)

    @property
    def final_size(self) -> Tuple[float, float]:
        """应用扶正旋转后，该页在输出中的视觉尺寸。"""
        rot = self.rotation if self.fix_rotation is None else self.fix_rotation
        uw, uh = self.unrotated_size
        return (uh, uw) if rot % 180 else (uw, uh)

    @property
    def final_landscape(self) -> bool:
        w, h = self.final_size
        return w > h

    @property
    def text_display_angle(self) -> Optional[int]:
        """文字在屏幕上实际呈现的角度：0 为水平可读。"""
        if self.text_angle is None:
            return None
        rot = self.rotation if self.fix_rotation is None else self.fix_rotation
        return (self.text_angle + rot) % 360

    @property
    def size_mm(self) -> Tuple[float, float]:
        return (self.vis_w / MM, self.vis_h / MM)


@dataclass
class SourceInfo:
    """单个输入文件的分析结果。"""

    path: Path
    page_count: int = 0
    pages: List[PageInfo] = field(default_factory=list)
    error: str = ""
    category: str = CATEGORY_OTHER
    category_hit: str = ""              # 命中的关键词，便于人工核对分类
    is_image: bool = False              # 输入是图片（一张图 = 一页，归「其他材料」）

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def kind_label(self) -> str:
        return "图片" if self.is_image else "PDF"

    @property
    def category_label(self) -> str:
        return CATEGORY_LABELS.get(self.category, self.category)

    def orientation_summary(self) -> str:
        if not self.pages:
            return "-"
        land = sum(1 for p in self.pages if p.landscape)
        port = len(self.pages) - land
        if land and port:
            return "纵横混排"
        return "横向" if land else "纵向"


@dataclass
class Options:
    """合并选项。"""

    size_mode: str = SIZE_A4_ROTATE       # 默认：统一 A4 纵向，横向页旋转填满
    sort_mode: str = SORT_NATURAL
    auto_rotate: bool = True            # 识别到内容横躺时自动扶正
    fix_clipping: bool = True           # 自动恢复被 CropBox 裁掉的内容
    recursive: bool = False             # 文件夹模式是否含子目录
    margin_mm: float = 0.0              # 四周留白（毫米）
    analysis_dpi: int = 72              # 内容检测的渲染精度
    output: Optional[Path] = None
    write_report: bool = True
    organize: bool = True               # 按报销业务顺序整理材料
    band_merge: bool = True             # 拼版：酒店每张一页同页双份；机票两张一纸，其他材料三张一转一纸
    scan_output: bool = True            # 输出为扫描件：整页转图片，不留文字层
    scan_dpi: int = 300                 # 扫描件分辨率，300 对应 A4 上 2480x3508
    auto_print: bool = False            # 合并完成后直接送打印
    printer: Optional[str] = None       # 目标打印机，None 表示系统默认
    print_copies: int = 1
    summarize: bool = True              # 识别发票金额并汇总报销总额
    allowance_per_day: float = DEFAULT_ALLOWANCE_PER_DAY   # 补助标准（元/天）
    trip_days: int = 0                  # 出差天数；0 = 自动识别（审批单 → 文件夹名）
    ocr_scanned: bool = True            # 扫描件/图片无文字层时尝试 OCR（需系统 tesseract）
    input_folder: Optional[Path] = None # 文件夹输入时的根目录，用于读取日期范围


@dataclass
class InvoiceInfo:
    """识别到的一张发票。金额为票面含税合计（价税合计 / 票价 / 合计）。"""

    path: Path
    page_no: int
    kind: str
    invoice_number: str
    amount: Decimal
    issued_date: str = ""
    source: str = "text"                # text=PDF 文字层；ocr=OCR 识别
    note: str = ""

    @property
    def where(self) -> str:
        return "%s 第%d页" % (self.path.name, self.page_no + 1)


@dataclass
class TripRange:
    """一段出差日期（含首尾两天）。"""

    start: date
    end: date
    source: str = ""
    stated_days: int = 0

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass
class ReimbursementSummary:
    """报销汇总：发票去重合计 + 出差天数 × 补助标准。"""

    invoices: List[InvoiceInfo] = field(default_factory=list)
    duplicates: List[Tuple[str, str]] = field(default_factory=list)    # (位置, 说明)
    unrecognized: List[Tuple[str, str]] = field(default_factory=list)  # (文件/页, 说明)
    invoice_total: Decimal = field(default_factory=lambda: ZERO_YUAN)
    allowance_per_day: Decimal = field(
        default_factory=lambda: Decimal(str(DEFAULT_ALLOWANCE_PER_DAY)).quantize(CENT))
    trip_days: int = 0
    trip_ranges: List[TripRange] = field(default_factory=list)
    trip_source: str = ""
    allowance_total: Decimal = field(default_factory=lambda: ZERO_YUAN)
    grand_total: Decimal = field(default_factory=lambda: ZERO_YUAN)
    notes: List[str] = field(default_factory=list)
    ocr_used: int = 0
    ocr_available: bool = False


@dataclass
class MergeReport:
    """合并结果。"""

    output: Optional[Path] = None
    total_files: int = 0
    ok_files: int = 0
    image_files: int = 0                                             # 其中图片材料数
    total_pages: int = 0
    written_pages: int = 0
    skipped: List[Tuple[str, str]] = field(default_factory=list)     # (文件, 原因)
    warnings: List[Tuple[str, str]] = field(default_factory=list)    # (文件, 说明)
    actions: List[str] = field(default_factory=list)                 # 处理动作明细
    report_path: Optional[Path] = None
    elapsed: float = 0.0
    output_size: int = 0
    error: str = ""
    reimbursement: Optional[ReimbursementSummary] = None

    @property
    def ok(self) -> bool:
        return self.error == "" and self.output is not None


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------

_NUM_RE = re.compile(r"(\d+)")

# 拼音排序依赖系统的中文 collation，初始化时探测一次
PINYIN_AVAILABLE = False
for _loc in ("zh_CN.UTF-8", "zh_CN.utf8", "zh_CN", "zh_CN.GB18030"):
    try:
        locale.setlocale(locale.LC_COLLATE, _loc)
        PINYIN_AVAILABLE = True
        break
    except Exception:
        continue


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF
            or 0xF900 <= o <= 0xFAFF or 0x3000 <= o <= 0x303F)


def natural_key(text: str):
    """自然排序键：让 "发票2" 排在 "发票10" 前面。"""
    return [int(t) if t.isdigit() else t.lower() for t in _NUM_RE.split(text)]


def pinyin_key(text: str):
    """中文按拼音排序，数字按大小，拉丁 / 数字开头的名字排在中文之后。

    排序结果与 Windows 资源管理器、多数国产办公软件一致：中文材料按拼音
    先后排列，`dzfp_xxx.pdf` 这类英文开头的文件落在最后一档。
    """
    key = [0 if (text and _is_cjk(text[0])) else 1]
    for i, part in enumerate(_NUM_RE.split(text)):
        if i % 2 == 1:                      # 数字段按数值比较
            key.append((1, int(part)))
        elif part:
            try:
                key.append((0, locale.strxfrm(part)))
            except Exception:
                key.append((0, part))
    return key


def sort_paths(paths: Sequence[Path], mode: str) -> List[Path]:
    items = list(paths)
    if mode == SORT_MTIME:
        return sorted(items, key=lambda p: (p.stat().st_mtime if p.exists() else 0, natural_key(p.name)))
    if mode == SORT_PINYIN and PINYIN_AVAILABLE:
        return sorted(items, key=lambda p: pinyin_key(p.name))
    if mode == SORT_NAME:
        return sorted(items, key=lambda p: p.name.lower())
    return sorted(items, key=lambda p: natural_key(p.name))


def _document_digest(doc, max_pages: int = 3, max_chars: int = 4000) -> str:
    """抽取前几页的文字，用于判断材料类别。只取少量页与字符，避免拖慢分析。"""
    parts: List[str] = []
    total = 0
    for i in range(min(doc.page_count, max_pages)):
        try:
            text = doc[i].get_text()
        except Exception:
            continue
        if text:
            parts.append(text)
            total += len(text)
            if total >= max_chars:
                break
    return "\n".join(parts)[:max_chars]


def classify_document(name: str, text: str = "") -> Tuple[str, str]:
    """按文件名与正文判断材料类别，返回 (类别, 命中的关键词)。

    文件名和正文一起看：像"结账单20260731.pdf"这种文件名看不出用途的，
    靠正文里的"酒店"字样才能认出来。

    两条前置规则：

    1. **结账单是酒店出具的消费明细，不是发票**，归入「其他材料」。判断时把
       "发票"字样排除在外，避免误伤文件名里带"结账单"三个字的真发票。
    2. **电子登机凭证、出差申请审批单也只是 A4 单据**，同样归「其他材料」，
       以便和结账单一起三张一转拼到一页。这条必须走在交通关键词前面，
       否则"登机"会被火车 / 飞机那组抢走。
    3. **行程校验单不是机票**，是平台给的验真行程信息单，同样归「其他材料」。
       机票发票是「电子发票（航空运输电子客票行程单）」。这条也必须走在前头：
       文件名里通常带着"机票"两个字，否则会被交通关键词抢走。
    """
    haystack = ("%s\n%s" % (name, text)).lower()

    if "发票" not in haystack:
        # 标语里带上真正命中的那个词，报告里才看得出是"结账单"还是"账单"认出来的
        for hint in SETTLEMENT_HINTS:
            if hint in haystack:
                return CATEGORY_OTHER, "%s（非发票）" % hint

    if any(hint in haystack for hint in VERIFY_HINTS) and "发票" not in haystack:
        return CATEGORY_OTHER, "行程校验单（非发票）"

    for hint in OTHER_DOC_HINTS:
        if hint in haystack:
            return CATEGORY_OTHER, hint

    for category, words in CATEGORY_KEYWORDS:
        for word in words:
            if word.lower() in haystack:
                return category, word
    return CATEGORY_OTHER, ""


# 「其他材料」里东西很杂，但性质并不一样：水单、校验单、审批单、订单截图各是一摞。
# 若按用户选的文件顺序直接排，同一摞会被别的材料隔开（05 校验单、06 截图、15 校验单…），
# 贴票时得来回翻。这里再切一层小类，让同类的挨在一起。
# 顺序有意义：先长串的、更具识别度的关键词放前面，免得"住宿账单"被"订单"之类抢走。
OTHER_SUBTYPE_HINTS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("消费明细", ("水单", "结账单", "结帐单", "消费明细", "账单", "明细")),
    ("行程校验单", ("校验单", "行程校验")),
    ("出差审批单", ("出差审批", "出差申请", "审批单")),
    ("登机凭证", ("登机凭证", "登机牌", "boarding")),
    ("订单截图", ("订单", "截图", "待支付", "购票")),
)


def other_subtype(si: "SourceInfo") -> str:
    """把「其他材料」再分小类，用于排序时把同类拢在一起。

    先看文件名（截图、水单这类图片没有文本层，只能靠文件名），再看分类时命中的关键词，
    都没有就落到小类叫「其他材料」，也就是彼此还能挨着。
    """
    if si.category != CATEGORY_OTHER:
        return ""
    hay = ("%s\n%s" % (si.path.name, si.category_hit or "")).lower()
    for label, hints in OTHER_SUBTYPE_HINTS:
        if any(h in hay for h in hints):
            return label
    return "其他材料"


def organize_sources(sources: Sequence["SourceInfo"]) -> List["SourceInfo"]:
    """按报销业务顺序排列材料：酒店发票 → 差旅费报销单 → 火车/飞机 → 其他 → 封面。

    组内保持调用方传入的先后（即用户选择的排序方式），不做二次排序；
    唯一的例外是「其他材料」：它内部按小类（水单 / 校验单 / 审批单 / 截图 / 登机牌…）
    再归拢一次，同类的挨在一起，小类之间按首次出现的先后排。
    """
    ordered: List["SourceInfo"] = []
    for category in CATEGORY_ORDER:
        group = [si for si in sources if si.category == category]
        if category == CATEGORY_OTHER:
            buckets: Dict[str, List["SourceInfo"]] = {}
            order_seen: List[str] = []
            for si in group:
                key = other_subtype(si)
                if key not in buckets:
                    buckets[key] = []
                    order_seen.append(key)
                buckets[key].append(si)
            group = [si for key in order_seen for si in buckets[key]]
        ordered.extend(group)
    # 兜底：万一有类别不在预设顺序里，也不能丢材料
    seen = {id(si) for si in ordered}
    ordered.extend(si for si in sources if id(si) not in seen)
    return ordered


def is_tool_output(path: Path) -> bool:
    """判断是否为本工具先前生成的产物（合并结果或报告），用于避免重复合并。"""
    stem = path.stem
    return any(marker in stem for marker in OUTPUT_MARKERS)


def is_image_path(path: Path) -> bool:
    """是不是图片材料（按后缀判断，大小写不敏感）。"""
    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def is_source_path(path: Path) -> bool:
    """能不能作为材料：PDF 或图片。"""
    return Path(path).suffix.lower() in SOURCE_SUFFIXES


def list_sources(folder: Path, recursive: bool = False) -> List[Path]:
    """列出文件夹内可作为材料的文件：PDF 与图片。

    忽略隐藏文件、Office 临时文件（~$）与本工具自己的输出。
    """
    folder = Path(folder)
    found: List[Path] = []
    pattern = "**/*" if recursive else "*"
    for p in folder.glob(pattern):
        if not p.is_file():
            continue
        if p.name.startswith(".") or p.name.startswith("~$"):
            continue
        if not is_source_path(p):
            continue
        if is_tool_output(p):
            continue
        found.append(p)
    return found


def list_pdfs(folder: Path, recursive: bool = False) -> List[Path]:
    """只列出 PDF（保留旧语义：只认 PDF，不把图片混进来）。"""
    return [p for p in list_sources(folder, recursive) if not is_image_path(p)]


def human_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if v < 1024 or unit == "GB":
            return "%.0f %s" % (v, unit) if unit == "B" else "%.1f %s" % (v, unit)
        v /= 1024
    return "%.1f GB" % v


def unique_path(path: Path) -> Path:
    """若目标已存在，追加 (1)(2)… 避免覆盖。"""
    if not path.exists():
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    i = 1
    while True:
        cand = parent / ("%s (%d)%s" % (stem, i, suffix))
        if not cand.exists():
            return cand
        i += 1


def writable_fallback(filename: str) -> Optional[Path]:
    """按顺序找一个可写目录来放置输出文件。"""
    for cand in (Path.home() / "Desktop", Path.home() / "Documents", Path.home()):
        try:
            if cand.is_dir() and os.access(str(cand), os.W_OK):
                return cand / filename
        except Exception:
            continue
    return None


def default_output_path(inputs: Sequence[Path], base_name: Optional[str] = None) -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = ("%s_合并_%s" % (base_name, ts)) if base_name else ("发票合并_%s" % ts)
    if inputs:
        first = Path(inputs[0])
        out_dir = first.parent if first.parent.exists() else Path.home()
    else:
        out_dir = Path.home() / "Desktop"
        if not out_dir.exists():
            out_dir = Path.home()
    return out_dir / (stem + ".pdf")


# --------------------------------------------------------------------------
# 用户设置：记住上次用过的目录，下次打开文件对话框直接停在那里
# --------------------------------------------------------------------------

SETTINGS_DIR_NAME = "InvoiceMergeAssistant"


def settings_path() -> Path:
    """配置文件位置 —— 用 macOS 标准的 Application Support 目录。"""
    return (Path.home() / "Library" / "Application Support"
            / SETTINGS_DIR_NAME / "settings.json")


def load_settings() -> Dict[str, object]:
    try:
        with open(settings_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data: Dict[str, object]) -> None:
    """写配置。失败就静默放过 —— 记不住路径是小事，不能影响合并本身。"""
    try:
        target = settings_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    except Exception:
        pass


# --------------------------------------------------------------------------
# 页面分析
# --------------------------------------------------------------------------

def _open_pdf(path: Path):
    """打开 PDF，处理加密与空文档，失败时抛出 AnalyzeError 子类。"""
    try:
        doc = fitz.open(str(path))
    except Exception as exc:
        raise AnalyzeError(str(exc) or exc.__class__.__name__) from exc

    if doc.is_encrypted and doc.needs_pass:
        if not doc.authenticate(""):
            doc.close()
            raise PdfLockedError("已加密，需要密码")
    try:
        n = doc.page_count
    except Exception as exc:
        doc.close()
        raise AnalyzeError("无法读取页数：%s" % exc) from exc
    if n <= 0:
        doc.close()
        raise PdfEmptyError("文档没有任何页面")
    return doc


# 需要外部解码器的图片格式（MuPDF 没编进解码器）的临时目录与缓存：
# 分析、合并各要打开一次，转好的 PNG 缓存起来别转两遍。
_TEMP_DIR: Optional[Path] = None
_CONVERT_CACHE: Dict[Path, Path] = {}


def _temp_dir() -> Path:
    global _TEMP_DIR
    if _TEMP_DIR is None or not _TEMP_DIR.exists():
        _TEMP_DIR = Path(tempfile.mkdtemp(prefix="invoice_merge_img_"))
        atexit.register(shutil.rmtree, str(_TEMP_DIR), True)
    return _TEMP_DIR


def _sips_path() -> Optional[str]:
    """macOS 上返回系统 sips 的路径，其他平台返回 None。

    单独抽成函数是为了让自检能模拟「这台机器不是 mac」——
    直接改 sys.platform 会连带影响 shutil / subprocess 的内部判断。
    """
    if sys.platform != "darwin":
        return None
    return shutil.which("sips")


def _image_dpi(img) -> Optional[Tuple[float, float]]:
    """读出图片自己声明的分辨率（每英寸像素），读不到就返回 None。

    iPhone 的 HEIC 不写 info["dpi"]，而是把分辨率放在 EXIF 的 282/283 标签里；
    只看 info 会让同一张照片在 macOS（sips，读得到）和 Windows（Pillow，读不到）
    上算出不同的页面尺寸。
    """
    pair: Optional[Tuple[float, float]] = None
    dpi = img.info.get("dpi")
    try:
        if dpi:
            pair = (float(dpi[0]), float(dpi[1]))
    except Exception:
        pair = None
    if pair is None:
        try:
            ex = img.getexif()
            x, y = ex.get(282), ex.get(283)
            unit = ex.get(296) or 2          # 2 = 英寸，3 = 厘米
            if x and y:
                pair = (float(x), float(y))
                if unit == 3:                # 每厘米 → 每英寸
                    pair = (pair[0] * 2.54, pair[1] * 2.54)
        except Exception:
            pair = None
    if pair is None or not all(1.0 <= v <= 2400.0 for v in pair):
        return None
    return pair


def _convert_with_pillow(path: Path, target: Path) -> bool:
    """有 Pillow 就用它转（Windows 上最省事的一条路；没装就跳过）。

    HEIC 还要额外装 pillow-heif，装了就在这里注册解码器；PNG 里不带 EXIF，
    所以必须先 exif_transpose，否则手机竖拍的照片会躺着出去 ——
    走 MuPDF 那条路时方向是解码器自动应用的，两条路的结果必须一致。
    """
    try:
        from PIL import Image, ImageOps  # type: ignore[import-not-found]
    except Exception:
        return False
    try:
        import pillow_heif  # type: ignore[import-not-found]

        pillow_heif.register_heif_opener()
    except Exception:
        pass
    try:
        with Image.open(path) as img:
            # Pillow 存 PNG 默认写 96dpi，会让同一张图经这条路转完变大 4/3；
            # 沿用图片自己的 DPI，没有就按 72 —— 与走 MuPDF / sips 的结果对齐。
            pair = _image_dpi(img)
            opts = {"dpi": pair} if pair else {}
            ImageOps.exif_transpose(img).convert("RGB").save(target, "PNG", **opts)
        return target.exists() and target.stat().st_size > 0
    except Exception:
        return False


def _convert_with_cli(path: Path, target: Path) -> bool:
    """挨个试系统里可能装了的命令行转换器 —— 只要有任意一个能出图就算成功。

    macOS 自带 sips，能解 HEIC 与 WebP；装了 ImageMagick / libheif / ffmpeg 的
    Windows / Linux 机器也能走到这里，不必让用户先手动转格式。
    """
    sips = _sips_path()
    plans = [["sips", "-s", "format", "png", str(path), "--out", str(target)]] if sips else []
    magick = shutil.which("magick") or shutil.which("convert")
    if magick:
        plans.append([magick, str(path), str(target)])
    heif = shutil.which("heif-convert")
    if heif:
        plans.append([heif, str(path), str(target)])
    dwebp = shutil.which("dwebp")
    if dwebp and path.suffix.lower() == ".webp":
        plans.append([dwebp, "-quiet", str(path), "-o", str(target)])
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        plans.append([ffmpeg, "-y", "-loglevel", "error", "-i", str(path),
                      "-frames:v", "1", "-update", "1", str(target)])
    for cmd in plans:
        target.unlink(missing_ok=True)
        try:
            done = subprocess.run(cmd, capture_output=True, timeout=60)
        except Exception:
            continue
        if done.returncode == 0 and target.exists() and target.stat().st_size > 0:
            return True
    return False


def _system_convert(path: Path) -> Path:
    """把 MuPDF 解不了的图片（HEIC / HEIF / WebP）先转成 PNG 再读。

    HEIC 是 iPhone 的默认格式，WebP 在 PyMuPDF 的多数构建里都没编进解码器。
    这里按「Pillow → 系统命令行工具」的顺序试，能转就转；全都不可用时给一句
    能直接照做的提示，而不是抛一句看不懂的异常。
    """
    cached = _CONVERT_CACHE.get(path)
    if cached is not None and cached.exists():
        return cached
    label = path.suffix.lstrip(".").upper() or "该"
    stem = re.sub(r"[^0-9A-Za-z_-]+", "_", path.stem)[:40] or "image"
    target = _temp_dir() / ("%s_%s.png" % (stem, uuid.uuid4().hex[:8]))
    if _sips_path():
        converted = _convert_with_cli(path, target) or _convert_with_pillow(path, target)
    else:
        converted = _convert_with_pillow(path, target) or _convert_with_cli(path, target)
    if not converted:
        target.unlink(missing_ok=True)
        raise AnalyzeError(
            "%s 图片需要先转成 JPG 或 PNG 再合并（本机没有可用的转换器："
            "装 Pillow 或 ImageMagick 后可自动处理）" % label)
    _CONVERT_CACHE[path] = target
    return target


def _open_source(path: Path):
    """打开材料：PDF 原样打开，图片转成「一页 PDF」再返回。

    图片转 PDF 之后，insert_pdf / show_pdf_page 这些下游代码不必区分来源类型；
    图片的 EXIF 方向由 MuPDF 解码时应用，手机竖拍的照片不会横躺。
    """
    path = Path(path)
    if not is_image_path(path):
        return _open_pdf(path)

    target = _system_convert(path) if path.suffix.lower() in SYSTEM_DECODE_SUFFIXES else path
    try:
        doc = fitz.open(str(target))
    except Exception as exc:
        raise AnalyzeError("无法读取图片（格式不受支持或文件已损坏）：%s"
                           % (str(exc) or exc.__class__.__name__)) from exc
    try:
        if doc.page_count <= 0:
            raise PdfEmptyError("图片没有可用的画面")
        pdf_bytes = doc.convert_to_pdf()
    except AnalyzeError:
        raise
    except Exception as exc:
        raise AnalyzeError("无法读取图片（格式不受支持或文件已损坏）：%s"
                           % (str(exc) or exc.__class__.__name__)) from exc
    finally:
        try:
            doc.close()
        except Exception:
            pass

    try:
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise AnalyzeError("图片转换 PDF 失败：%s" % exc) from exc
    if pdf.page_count <= 0:
        pdf.close()
        raise PdfEmptyError("图片转换后没有页面")
    return pdf


def _page_has_marks(doc, page_no: int) -> bool:
    """该页是否带批注或表单字段（电子签名通常是签名域 Widget，不在页面内容流里）。"""
    try:
        page = doc[page_no]
        return page.first_annot is not None or page.first_widget is not None
    except Exception:
        return False


def _flatten_marks(doc) -> None:
    """把批注与表单字段烘焙成页面永久内容，保住手写签名 / 电子签章。

    show_pdf_page 只绘制页面内容流，不携带批注和 Widget。电子签名的签名外观
    通常挂在 /Widget（/FT /Sig）的 /AP 里，直接置入会整个消失 —— 实测
    「王新龙-出差申请补办情况说明」里的两处签名就是这样丢的。insert_pdf 虽然
    会复制批注，但随后一旦走 show_pdf_page 重绘就没了。所以在临时单页文档里
    先 bake 成普通页面内容，后续取内容框、置入、旋转、栅格化都会带着签名。
    """
    try:
        has_marks = any(
            (p.first_annot is not None or p.first_widget is not None) for p in doc
        )
    except Exception:
        has_marks = False
    if not has_marks:
        return
    doc.bake(annots=True, widgets=True)


# --------------------------------------------------------------------------
# 发票金额识别与报销汇总
# --------------------------------------------------------------------------

_TESSERACT_STATE: Optional[Dict[str, object]] = None


def _norm_nfkc(text: str) -> str:
    """全角 / 兼容汉字（如 PDF 里的「⽇」「⼦」）统一成常用字符，方便正则。"""
    return unicodedata.normalize("NFKC", text or "")


def _to_decimal(text: str) -> Optional[Decimal]:
    s = str(text).replace(",", "").replace("，", "").strip()
    if not s:
        return None
    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _fmt_money(value: Decimal) -> str:
    return "¥%s" % format(value.quantize(CENT, rounding=ROUND_HALF_UP), ",.2f")


def _ocr_tool() -> Optional[str]:
    """系统里可用、且带 chi_sim 语言包的 tesseract 路径；没有就返回 None。"""
    global _TESSERACT_STATE
    if _TESSERACT_STATE is None:
        exe = shutil.which("tesseract")
        ok = False
        if exe:
            try:
                proc = subprocess.run(
                    [exe, "--list-langs"], capture_output=True, timeout=10,
                    text=True, errors="ignore")
                out = (proc.stdout or "") + (proc.stderr or "")
                ok = proc.returncode == 0 and "chi_sim" in out
            except Exception:
                ok = False
        _TESSERACT_STATE = {"exe": exe if ok else None}
    return _TESSERACT_STATE.get("exe")  # type: ignore[return-value]


def _ocr_page_texts(page, psms: Sequence[str] = ("4",)) -> List[str]:
    """把一页渲染成图片后按多个 psm 模式跑 tesseract；工具缺失/失败返回空串列表。

    单次 psm 结果不稳定：同一张扫描发票，psm 4/6 常拿到明细行却漏掉
    「（小写）」那一行，psm 11 能拿到合计但拿不到部分标签。所以扫描发票
    会先跑 psm 11，确认像发票后再补跑 psm 6 / 4，金额取各模式中的票面合计。
    """
    exe = _ocr_tool()
    if not exe:
        return []
    temp = Path(tempfile.mkdtemp(prefix="invoice_ocr_"))
    try:
        long_side = max(page.rect.width, page.rect.height, 1.0)
        zoom = min(300.0 / 72.0, 3600.0 / long_side)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom),
                              colorspace=fitz.csRGB, alpha=False)
        pix.save(str(temp / "page.png"))
        env = dict(os.environ)
        env.setdefault("OMP_THREAD_LIMIT", "1")
        # 传相对路径并以临时目录为工作目录：个别 macOS 环境里 tesseract
        # 用绝对 /tmp 路径会读不到刚写出的图片。
        results: List[str] = []
        for psm in psms:
            proc = subprocess.run(
                [exe, "page.png", "stdout", "-l", "chi_sim+eng", "--psm", str(psm)],
                cwd=str(temp), capture_output=True, timeout=60, env=env)
            if proc.returncode == 0:
                results.append(proc.stdout.decode("utf-8", errors="ignore"))
            else:
                results.append("")
        return results
    except Exception:
        return []
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def _ocr_page(page) -> str:
    """单个 psm 模式的 OCR 文本（保留给诊断/测试用）。"""
    texts = _ocr_page_texts(page, ("4",))
    return texts[0] if texts else ""


def _prep_words(page) -> List[Tuple[float, float, float, float, str]]:
    """取页面的词及坐标，文字做 NFKC 归一化。"""
    out: List[Tuple[float, float, float, float, str]] = []
    try:
        raw = page.get_text("words")
    except Exception:
        return out
    for item in raw:
        x0, y0, x1, y1, txt = item[:5]
        t = _norm_nfkc(str(txt)).strip()
        if t:
            out.append((float(x0), float(y0), float(x1), float(y1), t))
    return out


def _currency_amounts(text: str) -> List[Decimal]:
    """提取文本里带 ¥/￥/CNY/RMB 标记的金额（支持负数）。"""
    s = _norm_nfkc(text)
    pat = re.compile(
        r"(?P<pre>-)?\s*(?:CNY|RMB|[¥￥])\s*(?P<post>-)?\s*"
        r"(?P<num>\d[\d,]*(?:\.\d{1,2})?)", re.I)
    out: List[Decimal] = []
    for m in pat.finditer(s):
        value = _to_decimal(m.group("num"))
        if value is None:
            continue
        if m.group("pre") or m.group("post"):
            value = -abs(value)
        out.append(value)
    return out


def _guess_total_from_amounts(amounts: Sequence[Decimal]) -> Optional[Decimal]:
    """兜底选票面合计：正常发票取最大值（价税合计 ≥ 不含税金额 / 税额），
    全是负数（红字发票）取绝对值最大的负值。"""
    if not amounts:
        return None
    pos = [a for a in amounts if a > 0]
    if pos:
        return max(pos)
    neg = [a for a in amounts if a < 0]
    if neg:
        return min(neg)
    return ZERO_YUAN


def _row_amount_after_label(
    words: Sequence[Tuple[float, float, float, float, str]],
    label: Tuple[float, float, float, float, str],
) -> Optional[Decimal]:
    """取同一行里标签右侧的金额（「小写 ¥ 869.67」「票价: ￥208.00」）。"""
    cy = (label[1] + label[3]) / 2.0
    h = max(1.0, label[3] - label[1])
    row = [
        w for w in words
        if abs((w[1] + w[3]) / 2.0 - cy) <= max(6.0, 0.9 * max(h, w[3] - w[1]))
        and w[2] >= label[0] - 0.5
    ]
    row.sort(key=lambda w: w[0])
    seg = " ".join(w[4] for w in row)
    for pat in (
        r"(?:CNY|RMB|[¥￥])\s*-?\s*(\d[\d,]*(?:\.\d{1,2})?)",
        r"(-?\d[\d,]*(?:\.\d{1,2})?)",
    ):
        m = re.search(pat, seg, re.I)
        if m:
            # 若负号在货币符号前，上面第一式已把符号与数字一起匹配但未带上前置负号
            start = m.start(0)
            text = seg[max(0, start - 1):m.end(1)]
            val = _to_decimal(m.group(1))
            if val is not None and text.lstrip().startswith("-"):
                val = -abs(val)
            if val is not None:
                return val
    return None


def _air_total_from_words(
    words: Sequence[Tuple[float, float, float, float, str]],
) -> Optional[Decimal]:
    """航空行程单：标签行下面是数值行，「合计」列对应最右侧的 CNY 金额。"""
    for lab in words:
        if not re.fullmatch(r"合计", lab[4].strip()):
            continue
        band = [
            w for w in words
            if lab[3] + 1.0 <= w[1] <= lab[3] + 30.0 and w[0] >= lab[0] - 30.0
        ]
        if not band:
            continue
        band.sort(key=lambda w: (round(w[1], 1), w[0]))
        amounts = _currency_amounts(" ".join(w[4] for w in band))
        if amounts:
            return _guess_total_from_amounts(amounts)
    return None


def _extract_amount(
    norm_text: str,
    words: Optional[Sequence[Tuple[float, float, float, float, str]]],
    kind_key: str,
) -> Optional[Decimal]:
    if words:
        if kind_key == "air":
            val = _air_total_from_words(words)
            if val is not None:
                return val
        if kind_key == "vat":
            for lab in words:
                if "小写" in lab[4]:
                    val = _row_amount_after_label(words, lab)
                    if val is not None:
                        return val
        elif kind_key == "rail":
            for lab in words:
                if "票价" in lab[4]:
                    val = _row_amount_after_label(words, lab)
                    if val is not None:
                        return val
        # 通用标签兜底
        for key in ("小写", "票价", "价税合计", "合计"):
            for lab in words:
                if key in lab[4] and not (key == "合计" and "价税" in lab[4]):
                    val = _row_amount_after_label(words, lab)
                    if val is not None:
                        return val
    # 文本兜底：带货币符号的金额里选票面合计（OCR 文本也走这里）
    return _guess_total_from_amounts(_currency_amounts(norm_text))


def _detect_invoice_kind(norm_text: str) -> Tuple[str, str]:
    """返回 (内部类别, 展示名称)；不是发票时返回 ("", "")。"""
    compact = re.sub(r"\s+", "", norm_text)
    if "航空运输电子客票行程单" in compact:
        return "air", "航空运输电子客票行程单"
    if "铁路电子客票" in compact:
        return "rail", "铁路电子客票"
    if "增值税专用发票" in compact:
        return "vat", "增值税专用发票"
    if "增值税普通发票" in compact or "普通发票" in compact:
        return "vat", "电子发票（普通发票）"
    if "发票号码" in compact:
        if "价税合计" in compact:
            return "vat", "发票（增值税）"
        if "票价" in compact:
            return "generic", "票据（票价）"
        return "generic", "发票"
    if "电子发票" in compact and ("价税合计" in compact or "票价" in compact):
        return "generic", "电子发票"
    return "", ""


def _extract_invoice_number(
    norm_text: str,
    words: Optional[Sequence[Tuple[float, float, float, float, str]]] = None,
) -> str:
    # 1) 用词坐标：标签和号码常在同一行但相距一段距离（PDF 文本流顺序会打乱）
    if words:
        for lab in words:
            if "发票号码" not in lab[4]:
                continue
            m = re.search(r"发票号码\D*?(\d{8,24})", lab[4])
            if m:
                return m.group(1)
            cy = (lab[1] + lab[3]) / 2.0
            same_row = [
                w for w in words
                if w is not lab
                and abs((w[1] + w[3]) / 2.0 - cy)
                <= max(6.0, 0.9 * max(lab[3] - lab[1], w[3] - w[1]))
                and w[0] >= lab[2] - 2.0
                and re.fullmatch(r"\d{8,24}", w[4].replace(" ", ""))
            ]
            if same_row:
                same_row.sort(key=lambda w: w[0] - lab[2])
                return same_row[0][4].replace(" ", "")
            # 少数版式号码在标签左侧
            left = [
                w for w in words
                if w is not lab
                and abs((w[1] + w[3]) / 2.0 - cy)
                <= max(6.0, 0.9 * max(lab[3] - lab[1], w[3] - w[1]))
                and w[2] <= lab[0] + 2.0
                and re.fullmatch(r"\d{8,24}", w[4].replace(" ", ""))
            ]
            if left:
                left.sort(key=lambda w: lab[0] - w[2])
                return left[0][4].replace(" ", "")
    # 2) 文本行：铁路票 / OCR 常见同一行
    lines = [ln.strip() for ln in norm_text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        if "发票号码" not in line:
            continue
        after = line.split("发票号码", 1)[1]
        m = re.search(r"\D*?(\d{8,24})(?!\d)", after)
        if m:
            return m.group(1)
        for nxt in lines[i + 1:i + 4]:
            m = re.fullmatch(r"\s*(\d{8,24})\s*", nxt)
            if m:
                return m.group(1)
    # 3) 兜底：全篇只有一个 20 位候选时（数电票号码）
    compact = re.sub(r"\s+", "", norm_text)
    cands = re.findall(r"(?<!\d)(\d{20})(?!\d)", compact)
    unique = list(dict.fromkeys(cands))
    if len(unique) == 1:
        return unique[0]
    return ""


def _extract_issued_date(
    norm_text: str,
    words: Optional[Sequence[Tuple[float, float, float, float, str]]] = None,
) -> str:
    if words:
        for lab in words:
            if "开票日期" not in lab[4] and "填开日期" not in lab[4]:
                continue
            cy = (lab[1] + lab[3]) / 2.0
            row = [
                w for w in words
                if abs((w[1] + w[3]) / 2.0 - cy)
                <= max(6.0, 0.9 * max(lab[3] - lab[1], w[3] - w[1]))
                and w[0] >= lab[0] - 1.0
            ]
            row.sort(key=lambda w: w[0])
            seg = "".join(w[4] for w in row)
            m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", seg)
            if not m:
                m = re.search(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", seg)
            if m:
                try:
                    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
                except ValueError:
                    pass
    m = re.search(
        r"(?:开票日期|填开日期)\s*:?\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
        norm_text)
    if not m:
        m = re.search(
            r"(?:开票日期|填开日期)\s*:?\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})",
            norm_text)
    if not m:
        return ""
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return ""


def _parse_invoice_text(
    text: str,
    words: Optional[Sequence[Tuple[float, float, float, float, str]]] = None,
) -> Optional[Tuple[str, str, Optional[Decimal], str]]:
    """识别一页里的发票要素，返回 (票种, 发票号码, 价税合计, 开票日期)。

    不是发票返回 None。是发票但字段缺失时仍返回，调用方把缺失项记入待确认。
    """
    norm = _norm_nfkc(text)
    kind_key, kind_label = _detect_invoice_kind(norm)
    if not kind_label:
        return None
    number = _extract_invoice_number(norm, words)
    amount = _extract_amount(norm, words, kind_key)
    issued = _extract_issued_date(norm, words)
    return kind_label, number, amount, issued


def _parse_approval_page(text: str, source: str = "") -> Optional[TripRange]:
    """从「出差申请审批单」读出起止日期（含首尾）。"""
    norm = _norm_nfkc(text)
    compact = re.sub(r"\s+", "", norm)
    if "出差申请审批单" not in compact and "出差审批单" not in compact:
        return None

    def _date_after(label: str) -> Optional[date]:
        m = re.search(
            label + r"\s*:?\s*(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})",
            norm)
        if not m:
            m = re.search(
                label + r"\s*:?\s*(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})",
                compact)
        if not m:
            return None
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    start = _date_after("起始日期")
    end = _date_after("结束日期")
    if start is None or end is None or end < start:
        return None
    m = re.search(r"出差天数\s*:?\s*(\d+)", compact)
    stated = int(m.group(1)) if m else 0
    return TripRange(start=start, end=end, source=source, stated_days=stated)


def _folder_date_range(folder: Optional[Path]) -> Optional[TripRange]:
    if folder is None:
        return None
    m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})\s*[-–—~至]\s*"
                  r"(20\d{2})(\d{2})(\d{2})(?!\d)", folder.name)
    if not m:
        return None
    try:
        start = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        end = date(int(m.group(4)), int(m.group(5)), int(m.group(6)))
    except ValueError:
        return None
    if end < start:
        return None
    return TripRange(start=start, end=end, source="文件夹名 %s" % folder.name)


def _guess_input_folder(paths: Sequence[Path], opts: Options) -> Optional[Path]:
    if opts.input_folder and Path(opts.input_folder).is_dir():
        return Path(opts.input_folder)
    parents = []
    for p in paths:
        try:
            parent = Path(p).expanduser().resolve().parent
        except Exception:
            continue
        if parent not in parents:
            parents.append(parent)
    if len(parents) == 1:
        return parents[0]
    # 文件来自不同目录时，尝试从第一个文件的上级里找到带日期范围的目录
    for parent in parents:
        for cand in [parent] + list(parent.parents)[:3]:
            if _folder_date_range(cand) is not None:
                return cand
    return parents[0] if parents else None


def _union_days(ranges: Sequence[TripRange]) -> int:
    if not ranges:
        return 0
    ordered = sorted(ranges, key=lambda r: (r.start, r.end))
    total = 0
    cur_s, cur_e = ordered[0].start, ordered[0].end
    for r in ordered[1:]:
        if r.start <= cur_e + timedelta(days=1):
            if r.end > cur_e:
                cur_e = r.end
        else:
            total += (cur_e - cur_s).days + 1
            cur_s, cur_e = r.start, r.end
    total += (cur_e - cur_s).days + 1
    return total


def _ocr_invoice(
    page,
    name: str = "",
) -> Tuple[Optional[Tuple[str, str, Optional[Decimal], str]], str]:
    """对一个无文字层页面做 OCR 并合并多 psm 的识别结果。

    先用稀疏布局 psm 11 快速试探；像发票（有发票字样/号码，或文件名带发票）
    再补跑 psm 6 / 4。多个模式给出的金额取票面合计（正常票取最大），
    这样 psm 漏掉「（小写）」那一行时，其它模式仍能把真实合计补回来。
    """
    def _strong(text: str) -> bool:
        c = re.sub(r"\s+", "", _norm_nfkc(text))
        return any(k in c for k in (
            "发票号码", "电子发票", "增值税专用发票", "增值税普通发票",
            "铁路电子客票", "航空运输电子客票行程单"))

    results: List[Tuple[str, str, Optional[Decimal], str]] = []
    raw_parts: List[str] = []
    first = _ocr_page_texts(page, ("11",))
    raw = first[0] if first else ""
    raw_parts.append(raw)
    parsed = _parse_invoice_text(raw, None) if raw else None
    if parsed is not None:
        results.append(parsed)
    name_l = name.lower()
    name_hint = any(h in name_l for h in (
        "发票", "专票", "普票", "dzfp", "fapiao", "invoice",
        "铁路电子客票", "行程单"))
    if results or _strong(raw) or name_hint:
        for text in _ocr_page_texts(page, ("6", "4")):
            if not text:
                continue
            raw_parts.append(text)
            p = _parse_invoice_text(text, None)
            if p is not None:
                results.append(p)
    if not results:
        return None, "\n".join(x for x in raw_parts if x)
    kinds = [x[0] for x in results]
    kind = next(
        (k for k in kinds if any(w in k for w in ("增值税", "铁路", "航空"))),
        kinds[0])
    numbers = [x[1] for x in results if x[1]]
    number = ""
    if numbers:
        # 取出现次数最多、同次数取较长的（20 位数电票号码）
        number = max(set(numbers), key=lambda n: (numbers.count(n), len(n)))
    amounts = [x[2] for x in results if x[2] is not None]
    amount = _guess_total_from_amounts(amounts)
    dates = [x[3] for x in results if x[3]]
    issued = dates[0] if dates else ""
    return (kind, number, amount, issued), "\n".join(x for x in raw_parts if x)


def build_reimbursement_summary(
    sources: Sequence[SourceInfo],
    input_paths: Sequence[Path],
    opts: Options,
) -> ReimbursementSummary:
    """在合并之前逐份识别原始材料，汇总发票金额与补助（不读取合并结果，避免双份重复）。"""
    summary = ReimbursementSummary()
    summary.allowance_per_day = Decimal(str(max(0.0, float(opts.allowance_per_day)))).quantize(CENT)
    summary.ocr_available = _ocr_tool() is not None
    seen_numbers: Dict[str, InvoiceInfo] = {}
    approvals: List[TripRange] = []

    def _where(name: str, pno: int) -> str:
        return "%s 第%d页" % (name, pno + 1) if pno >= 0 else name

    for si in sources:
        if not si.ok:
            continue
        try:
            doc = _open_source(si.path)
        except Exception:
            continue
        try:
            for pno in range(doc.page_count):
                page = doc[pno]
                try:
                    text = page.get_text()
                except Exception:
                    text = ""
                norm = _norm_nfkc(text)
                compact = re.sub(r"\s+", "", norm)

                approval = _parse_approval_page(text, "%s 第%d页" % (si.path.name, pno + 1))
                if approval is not None:
                    approvals.append(approval)
                    continue

                words = _prep_words(page) if len(compact) >= 5 else None
                parsed = _parse_invoice_text(text, words)
                if parsed is not None:
                    kind, number, amount, issued = parsed
                    where = _where(si.path.name, pno)
                    if not number or amount is None:
                        missing = []
                        if not number:
                            missing.append("发票号码")
                        if amount is None:
                            missing.append("票面金额")
                        summary.unrecognized.append(
                            (where, "识别为%s，但缺少%s，未计入合计" % (kind, "、".join(missing))))
                        continue
                    info = InvoiceInfo(si.path, pno, kind, number, amount,
                                       issued_date=issued, source="text")
                    _register_invoice(summary, info, seen_numbers)
                    continue

                # 无文字层 / 扫描件：尝试 OCR（仅当可用且启用）
                low_text = len(compact) < 30
                if low_text and opts.ocr_scanned and summary.ocr_available:
                    parsed_ocr, ocr_text = _ocr_invoice(page, si.path.name)
                    if parsed_ocr is not None:
                        kind, number, amount, issued = parsed_ocr
                        where = _where(si.path.name, pno)
                        if not number or amount is None:
                            summary.unrecognized.append(
                                (where, "OCR 识别到%s但要素不完整（请人工核对）" % kind))
                            continue
                        info = InvoiceInfo(si.path, pno, kind, number, amount,
                                           issued_date=issued, source="ocr",
                                           note="OCR识别，建议核对票面")
                        summary.ocr_used += 1
                        _register_invoice(summary, info, seen_numbers)
                        continue
                    if not ocr_text:
                        # OCR 运行失败不一定是发票；只在文件名/分类像发票时提示
                        if _looks_like_invoice_source(si, norm):
                            summary.unrecognized.append(
                                (_where(si.path.name, pno),
                                 "无文字层，OCR 未得到结果；如是发票请人工核对或录入金额"))
                        continue
                    if ocr_text and _looks_like_invoice_source(si, ocr_text):
                        summary.unrecognized.append(
                            (_where(si.path.name, pno),
                             "OCR 文本中未识别到完整发票要素，请人工核对"))
                        continue
                elif low_text and _looks_like_invoice_source(si, norm):
                    if not opts.ocr_scanned:
                        reason = "无文字层且已关闭 OCR（可人工核对或安装带 chi_sim 的 tesseract）"
                    elif not summary.ocr_available:
                        reason = "无文字层且 OCR 不可用（需安装带 chi_sim 的 tesseract），请人工核对票面金额"
                    else:
                        reason = "无文字层且未运行 OCR，请人工核对票面金额"
                    summary.unrecognized.append((_where(si.path.name, pno), reason))
        finally:
            try:
                doc.close()
            except Exception:
                pass

    summary.invoice_total = sum((inv.amount for inv in summary.invoices), ZERO_YUAN).quantize(CENT)

    # ---- 出差天数：手动优先，其次审批单日期并集，最后文件夹名日期范围 ----
    folder_range = _folder_date_range(_guess_input_folder(input_paths, opts))
    if opts.trip_days and opts.trip_days > 0:
        summary.trip_days = int(opts.trip_days)
        summary.trip_source = "手动指定（--trip-days / 界面出差天数）"
        summary.trip_ranges = approvals or ([folder_range] if folder_range else [])
    elif approvals:
        # 去重（同一份审批单被重复选中时不重复展示）
        uniq: List[TripRange] = []
        for r in approvals:
            if not any(u.start == r.start and u.end == r.end for u in uniq):
                uniq.append(r)
        uniq.sort(key=lambda r: (r.start, r.end))
        summary.trip_ranges = uniq
        summary.trip_days = _union_days(uniq)
        summary.trip_source = "出差审批单"
        if folder_range is not None and folder_range.days != summary.trip_days:
            summary.notes.append(
                "文件夹名日期范围为 %d 天（%s 至 %s），出差审批单按日期并集为 %d 天，已按审批单计算。"
                % (folder_range.days, folder_range.start.isoformat(),
                   folder_range.end.isoformat(), summary.trip_days))
    elif folder_range is not None:
        summary.trip_ranges = [folder_range]
        summary.trip_days = folder_range.days
        summary.trip_source = "文件夹名日期范围（未识别到出差审批单）"
    else:
        summary.trip_days = 0
        summary.trip_source = ""
        summary.notes.append("未识别到出差天数（没有出差审批单，文件夹名也无日期范围）；补助按 0 计，可用 --trip-days 指定。")

    # 审批单里填写的「出差天数」和日期区间不一致时给出提示
    for r in summary.trip_ranges:
        if r.stated_days and r.stated_days != r.days:
            summary.notes.append(
                "审批单「%s」填写出差 %d 天，但起止日期含首尾为 %d 天；按日期区间计。"
                % (r.source, r.stated_days, r.days))

    summary.allowance_total = (
        summary.allowance_per_day * Decimal(summary.trip_days)
    ).quantize(CENT)
    summary.grand_total = (summary.invoice_total + summary.allowance_total).quantize(CENT)
    return summary


def _looks_like_invoice_source(si: SourceInfo, text: str = "") -> bool:
    """判断一个无文字层/OCR 失败的页面是否可能承载发票，用于只对可疑项提示人工核对。"""
    name = si.path.name.lower()
    name_hints = ("发票", "dzfp", "fapiao", "invoice", "专票", "普票",
                  "铁路电子客票", "行程单")
    if any(h in name for h in name_hints):
        return True
    compact = re.sub(r"\s+", "", _norm_nfkc(text))
    if any(k in compact for k in (
            "发票号码", "电子发票", "增值税专用发票", "增值税普通发票",
            "铁路电子客票", "航空运输电子客票行程单")):
        return True
    # 扫描版 PDF 没有文字层时，只能靠文件名/分类判断；图片不凭文件名瞎猜
    return (not text and not si.is_image
            and si.category in (CATEGORY_HOTEL, CATEGORY_TRAVEL))


def _register_invoice(
    summary: ReimbursementSummary,
    info: InvoiceInfo,
    seen_numbers: Dict[str, InvoiceInfo],
) -> None:
    prev = seen_numbers.get(info.invoice_number)
    if prev is not None:
        summary.duplicates.append(
            (info.where, "与 %s 发票号 %s 相同，未重复计入" % (prev.where, info.invoice_number)))
        return
    seen_numbers[info.invoice_number] = info
    summary.invoices.append(info)


def summary_console_lines(summary: ReimbursementSummary) -> List[str]:
    """终端 / 界面日志用的简明汇总（详细明细在报告里）。"""
    lines = ["", "报销金额汇总："]
    lines.append("  发票金额：%s（%d 张，已按发票号去重）"
                 % (_fmt_money(summary.invoice_total), len(summary.invoices)))
    if summary.trip_source:
        lines.append("  出差天数：%d 天（%s）" % (summary.trip_days, summary.trip_source))
    else:
        lines.append("  出差天数：未识别（补助按 0 计，可用 --trip-days 指定）")
    lines.append("  伙食/市内交通补助：%d 天 × %s/天 = %s"
                 % (summary.trip_days, _fmt_money(summary.allowance_per_day),
                    _fmt_money(summary.allowance_total)))
    lines.append("  报销总额：%s（发票 %s + 补助 %s）"
                 % (_fmt_money(summary.grand_total), _fmt_money(summary.invoice_total),
                    _fmt_money(summary.allowance_total)))
    return lines


def summary_report_lines(summary: ReimbursementSummary) -> List[str]:
    """写进报告文件的完整汇总：发票逐张明细、重复项、待确认项与补助计算。"""
    lines: List[str] = ["报销金额汇总", "-" * 46]
    lines.append("发票金额（去重后 %d 张）：%s"
                 % (len(summary.invoices), _fmt_money(summary.invoice_total)))
    if summary.invoices:
        lines.append("已计入发票（按发票号去重；酒店同页双份只算一次）：")
        for idx, inv in enumerate(summary.invoices, 1):
            extra = []
            if inv.issued_date:
                extra.append(inv.issued_date)
            if inv.source == "ocr":
                extra.append("OCR识别，建议核对")
            if inv.note and inv.note not in extra:
                extra.append(inv.note)
            lines.append(
                "  %02d. %s  %s  发票号 %s%s  %s"
                % (idx, _fmt_money(inv.amount), inv.kind, inv.invoice_number,
                   ("  " + "；".join(extra)) if extra else "", inv.where))
    else:
        lines.append("未识别到可用发票；请核对材料是否有文字层/是否已做 OCR。")
    if summary.duplicates:
        lines.append("")
        lines.append("重复发票（未重复计入）：")
        for where, msg in summary.duplicates:
            lines.append("  - %s：%s" % (where, msg))
    if summary.unrecognized:
        lines.append("")
        lines.append("未计入 / 待人工确认：")
        for where, msg in summary.unrecognized:
            lines.append("  - %s：%s" % (where, msg))
    lines.append("")
    if summary.trip_source:
        lines.append("出差天数：%d 天（来源：%s）" % (summary.trip_days, summary.trip_source))
        for r in summary.trip_ranges:
            lines.append("  - %s 至 %s，%d 天（%s）"
                         % (r.start.isoformat(), r.end.isoformat(), r.days, r.source))
    else:
        lines.append("出差天数：未识别（补助按 0 计）")
    lines.append("补助标准：%s/天（伙食 + 市内交通）" % _fmt_money(summary.allowance_per_day))
    lines.append("补助金额：%d 天 × %s/天 = %s"
                 % (summary.trip_days, _fmt_money(summary.allowance_per_day),
                    _fmt_money(summary.allowance_total)))
    lines.append("报销总额：%s（发票 %s + 补助 %s）"
                 % (_fmt_money(summary.grand_total), _fmt_money(summary.invoice_total),
                    _fmt_money(summary.allowance_total)))
    if summary.notes:
        lines.append("")
        lines.append("汇总说明：")
        for note in summary.notes:
            lines.append("  - " + note)
    lines.append("")
    return lines


def _ink_box(page, dpi: int) -> Optional[fitz.Rect]:
    """渲染页面后求非白像素包围盒，返回视觉坐标下的 Rect。"""
    try:
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    except Exception:
        return None
    if pix.width <= 0 or pix.height <= 0:
        return None
    scale = 72.0 / dpi

    if _np is not None:
        arr = _np.frombuffer(pix.samples, dtype=_np.uint8).reshape(pix.height, pix.stride)[:, : pix.width]
        mask = arr < INK_THRESHOLD
        if not mask.any():
            return None
        ys, xs = _np.where(mask)
        return fitz.Rect(
            float(xs.min()) * scale, float(ys.min()) * scale,
            float(xs.max() + 1) * scale, float(ys.max() + 1) * scale,
        )

    # 无 numpy 时的纯 Python 回退
    samples, stride, w, h = pix.samples, pix.stride, pix.width, pix.height
    minx, miny, maxx, maxy = w, h, -1, -1
    for y in range(h):
        row = samples[y * stride: y * stride + w]
        if min(row) >= INK_THRESHOLD:
            continue
        if y < miny:
            miny = y
        if y > maxy:
            maxy = y
        for x, v in enumerate(row):
            if v < INK_THRESHOLD:
                if x < minx:
                    minx = x
                if x > maxx:
                    maxx = x
    if maxx < 0:
        return None
    return fitz.Rect(minx * scale, miny * scale, (maxx + 1) * scale, (maxy + 1) * scale)


def _ink_bands(page, dpi: int) -> Optional[List[Tuple[float, float, float, float, int]]]:
    """渲染页面后按行切出墨迹带，返回 [(y0, y1, x0, x1, 墨量, 最深灰度)]，单位 pt。

    只把「上下相邻、中间没有空白行」的像素算同一条带；带与带之间的空白留给
    调用方按需合并 —— 一段正常文字的行距会产生很多条带，页脚页码则是单独一条。
    最后一项是该带最深的灰度，供 _main_ink_box 区分正文与极淡的水印底纹。
    """
    try:
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    except Exception:
        return None
    if pix.width <= 0 or pix.height <= 0:
        return None
    scale = 72.0 / dpi
    w, h, stride, samples = pix.width, pix.height, pix.stride, pix.samples

    spans: List[Tuple[int, int]] = []
    if _np is not None:
        arr = _np.frombuffer(samples, dtype=_np.uint8).reshape(h, stride)[:, :w]
        mask = arr < INK_THRESHOLD
        rows = _np.where(mask.any(axis=1))[0]
        if len(rows) == 0:
            return []
        start = prev = int(rows[0])
        for r in rows[1:]:
            r = int(r)
            if r - prev > 1:
                spans.append((start, prev))
                start = r
            prev = r
        spans.append((start, prev))
        bands: List[Tuple[float, float, float, float, int, int]] = []
        for a, b in spans:
            sub = mask[a:b + 1]
            cols = _np.where(sub.any(axis=0))[0]
            vals = arr[a:b + 1][sub]
            bands.append((a * scale, (b + 1) * scale,
                          float(cols[0]) * scale, float(cols[-1] + 1) * scale,
                          int(sub.sum()), int(vals.min())))
        return bands

    # 无 numpy 时的纯 Python 回退
    for y in range(h):
        row = samples[y * stride: y * stride + w]
        if min(row) >= INK_THRESHOLD:
            continue
        if spans and y - spans[-1][1] <= 1:
            spans[-1] = (spans[-1][0], y)
        else:
            spans.append((y, y))
    bands = []
    for a, b in spans:
        minx, maxx, area, dark = w, -1, 0, 255
        for y in range(a, b + 1):
            row = samples[y * stride: y * stride + w]
            for x, v in enumerate(row):
                if v < INK_THRESHOLD:
                    area += 1
                    if v < dark:
                        dark = v
                    if x < minx:
                        minx = x
                    if x > maxx:
                        maxx = x
        if maxx < 0:
            continue
        bands.append((a * scale, (b + 1) * scale,
                      minx * scale, (maxx + 1) * scale, area, dark))
    return bands


def _union_band_box(bands) -> fitz.Rect:
    """把若干条带合成一个外框。"""
    return fitz.Rect(
        min(b[2] for b in bands), min(b[0] for b in bands),
        max(b[3] for b in bands), max(b[1] for b in bands),
    )


def _main_ink_box(page, dpi: int) -> Optional[fitz.Rect]:
    """内容外框，但剔除与主体隔得很远的极小碎片（页脚页码之类）。

    和 `_ink_box` 的区别只在这一点：`_ink_box` 取全部墨迹的包围盒，适合判断
    "有没有被裁切"；这里要的是"内容到底占多大"，所以孤立的页码小字不参与。
    剔除后内容框会变小，拼版时同样的条带能放下更大的成像。

    第二条剔除规则：整条带上最深的像素都还比 LIGHT_INK_LUMA 亮，说明这一条只有
    水印 / 底纹，不是正文。系统导出的审批单、证明文件常在下半页铺满极淡的斜向
    水印，按"有墨就是内容"算会把框撑到整页，正文被压小、下面留一大片空白。
    """
    bands = _ink_bands(page, dpi)
    if bands is None:
        return None
    if not bands:
        return None
    # 只有水印/底纹的带子不算内容：一排排浅色斜字能把内容框一路撑到页底
    solid = [b for b in bands if b[5] < LIGHT_INK_LUMA]
    if not solid:
        return None                  # 整页都是浅色（可能是曝光过度的扫描），退回别处判断
    bands = solid

    page_h = float(page.rect.height)
    gap_thr = max(INK_ISOLATE_GAP_MIN, INK_ISOLATE_GAP_RATIO * page_h)
    tiny_thr = max(INK_TINY_BAND_MAX, INK_TINY_BAND_RATIO * page_h)

    # 按垂直间隔聚类：间隔小于门槛的算同一块内容
    clusters: List[List[Tuple[float, float, float, float, int]]] = [[bands[0]]]
    for b in bands[1:]:
        if b[0] - clusters[-1][-1][1] <= gap_thr:
            clusters[-1].append(b)
        else:
            clusters.append([b])

    if len(clusters) == 1:
        return _union_band_box(clusters[0])

    main = max(clusters, key=lambda c: sum(b[4] for b in c))
    main_area = sum(b[4] for b in main) or 1
    main_top = min(b[0] for b in main)
    main_bottom = max(b[1] for b in main)

    keep = [main]
    for c in clusters:
        if c is main:
            continue
        top = min(b[0] for b in c)
        bottom = max(b[1] for b in c)
        area = sum(b[4] for b in c)
        gap = min(abs(top - main_bottom), abs(main_top - bottom))
        if bottom - top < tiny_thr and area < INK_TINY_KEEP_SHARE * main_area and gap > gap_thr:
            continue                    # 孤立小碎片：不参与内容框
        keep.append(c)

    return _union_band_box([b for c in keep for b in c])


def _vector_extent(page) -> Optional[fitz.Rect]:
    """页面所有元素（文本 / 图像 / 矢量）在未旋转坐标系下的并集包围盒。

    坐标原点是 CropBox 左上角，与 get_drawings 的约定一致。
    """
    rects: List[fitz.Rect] = []
    try:
        for blk in page.get_text("blocks"):
            r = fitz.Rect(blk[0], blk[1], blk[2], blk[3])
            if not r.is_empty and r.is_valid:
                rects.append(r)
    except Exception:
        pass
    try:
        for item in page.get_images(full=True):
            try:
                for r in page.get_image_rects(item[0]):
                    if not r.is_empty and r.is_valid:
                        rects.append(r)
            except Exception:
                pass
    except Exception:
        pass
    if not rects:
        # 纯矢量页面才去取绘制路径，避免在复杂页面上浪费性能
        try:
            for d in page.get_drawings():
                r = d.get("rect")
                if r is not None and not r.is_empty and r.is_valid:
                    rects.append(r)
        except Exception:
            pass
    if not rects:
        return None
    union = rects[0]
    for r in rects[1:]:
        union |= r
    return union


def _text_direction(page) -> Tuple[Optional[int], float]:
    """统计文本书写方向，返回 (量化的角度, 该方向的字符占比)。

    角度含义：0 = 正常横排；90 = 文字自下而上（内容被逆时针转过 90）；
    180 = 倒置；270 = 文字自上而下。
    """
    votes: Dict[int, int] = {}
    try:
        blocks = page.get_text("dict").get("blocks", [])
    except Exception:
        return None, 0.0
    for blk in blocks:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines", []):
            txt = "".join(sp.get("text", "") for sp in line.get("spans", []))
            n = len(txt.strip())
            if n == 0:
                continue
            dx, dy = line.get("dir", (1.0, 0.0))
            ang = math.degrees(math.atan2(dy, dx)) % 360.0
            bucket = int(round(ang / 90.0)) % 4
            votes[bucket] = votes.get(bucket, 0) + n
    if not votes:
        return None, 0.0
    total = sum(votes.values())
    best = max(votes, key=lambda k: votes[k])
    return best * 90, votes[best] / float(total)


def _analyze_page(doc, page_no: int, source: Path, opts: Options) -> PageInfo:
    page = doc[page_no]
    vrect = page.rect                       # 视觉矩形，rotation 属性已计入
    info = PageInfo(source=source, page_no=page_no,
                    vis_w=float(vrect.width), vis_h=float(vrect.height),
                    rotation=int(page.rotation) % 360)

    # ---- 内容范围（渲染法，直接反映肉眼所见）----
    ink = _ink_box(page, opts.analysis_dpi)
    if ink is not None:
        info.content_box = (ink.x0, ink.y0, ink.x1, ink.y1)

    # ---- 文本书写方向（用于判断内容是否横躺）----
    angle, share = _text_direction(page)
    info.text_angle, info.text_share = angle, share

    # ---- 是否被 CropBox 裁掉内容 ----
    if opts.fix_clipping:
        edge_touch = ink is not None and (
            ink.x0 - vrect.x0 < EDGE_TOL or ink.y0 - vrect.y0 < EDGE_TOL
            or vrect.x1 - ink.x1 < EDGE_TOL or vrect.y1 - ink.y1 < EDGE_TOL
        )
        if edge_touch or ink is None:
            extent = _vector_extent(page)
            if extent is not None:
                vis_extent = extent * page.rotation_matrix
                over = max(
                    vrect.x0 - vis_extent.x0, vrect.y0 - vis_extent.y0,
                    vis_extent.x1 - vrect.x1, vis_extent.y1 - vrect.y1,
                )
                if over > CLIP_TOL:
                    crop = page.cropbox
                    unrot = vis_extent * page.derotation_matrix
                    abs_extent = fitz.Rect(
                        unrot.x0 + crop.x0, unrot.y0 + crop.y0,
                        unrot.x1 + crop.x0, unrot.y1 + crop.y0,
                    )
                    merged = crop | abs_extent
                    merged = merged & page.mediabox
                    info.clipped = True
                    info.new_crop = (merged.x0, merged.y0, merged.x1, merged.y1)
                    info.warnings.append(
                        "内容超出裁剪框，已自动扩展裁剪范围恢复完整内容"
                    )

    # ---- 内容横躺判定与旋转纠正 ----
    # 关键：判断依据是「文字书写方向 ⊕ 页面 rotation 属性」的合成结果，
    # 只有合成后仍不水平（0°）时才需要干预。
    # "统一 A4 纵向 + 横向内容旋转"模式有自己的一套方向规则，此处不介入。
    if opts.size_mode == SIZE_A4_ROTATE:
        if info.landscape:
            info.warnings.append("横向页，内容将旋转 90° 后填满 A4 纵向")
    elif opts.auto_rotate and angle is not None and share >= 0.6:
        display = (angle + info.rotation) % 360
        if display != 0:
            target_rot = (360 - angle) % 360
            if target_rot != info.rotation:
                info.fix_rotation = target_rot
                info.warnings.append(
                    "内容在页面中呈 %d° 摆放，已扶正为%s页" % (display, "横" if target_rot % 180 else "纵")
                )
    elif angle is None and ink is not None and not is_image_path(source):
        # 无文本层：只能用内容形状做粗判，属于低置信度，仅提示不改动。
        # 图片跳过这条：EXIF 方向已由解码器应用，照片内容本就未必填满画面，
        # 再按宽高比提示「方向可能异常」只会制造噪音。
        w = ink.x1 - ink.x0
        h = ink.y1 - ink.y0
        if h > 1 and w > 1:
            ratio = w / h
            if (not info.landscape and ratio > 1.6) or (info.landscape and ratio < 0.63):
                info.warnings.append(
                    "该页为图片内容且形状与页面方向不一致，方向可能异常，请人工确认"
                )
    return info


def analyze_source(path: Path, opts: Options) -> SourceInfo:
    """分析一个 PDF：页数、每页方向、尺寸、裁切与旋转诊断。"""
    path = Path(path)
    info = SourceInfo(path=path)
    if not path.exists():
        info.error = "文件不存在"
        return info
    if not path.is_file():
        info.error = "不是文件"
        return info
    if not is_source_path(path):
        info.error = "不是 PDF 或图片文件"
        return info
    info.is_image = is_image_path(path)
    try:
        doc = _open_source(path)
    except AnalyzeError as exc:
        info.error = str(exc)
        return info
    except Exception as exc:
        info.error = "%s: %s" % (exc.__class__.__name__, exc)
        return info

    try:
        info.page_count = doc.page_count
        if info.is_image:
            # 图片不参与关键词分类：一张照片不是「酒店发票」也不是「火车票」，
            # 用户明确要求图片一律当「其他材料」，可拼版、排在封面之前。
            info.category, info.category_hit = CATEGORY_OTHER, "图片（按其他材料）"
        else:
            # 先认类别：文件名看不出用途的（如"结账单20260731.pdf"）要靠正文里的关键词
            info.category, info.category_hit = classify_document(
                path.name, _document_digest(doc)
            )
        for pno in range(doc.page_count):
            try:
                info.pages.append(_analyze_page(doc, pno, path, opts))
            except Exception as exc:
                info.pages.append(PageInfo(
                    source=path, page_no=pno, error="%s: %s" % (exc.__class__.__name__, exc)
                ))
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return info


# --------------------------------------------------------------------------
# 合并
# --------------------------------------------------------------------------

def portrait_target_rotation(info: PageInfo) -> int:
    """在"统一 A4 纵向 + 横向内容旋转"模式下，该页应设置的 rotation。

    规律：横向页的内容统一转成 PORTRAIT_TEXT_ANGLE（内容顶部朝右），
    纵向页保持水平。这样处理与人工排版的报销材料一致 —— 横向材料
    旋转后能填满 A4 纵向纸面，打印出来把纸转 90° 看；摆向与拼版页统一。

    注意这里算的是「覆盖」用的 rotation 值（set_rotation 会替换源页的
    rotation 属性，不是叠加），因此必须基于内容流的原始角度 text_angle
    反推，而不是在页面的当前视觉角度上累加。
    """
    target = PORTRAIT_TEXT_ANGLE if info.landscape else 0
    if info.text_angle is not None:
        return (target - info.text_angle) % 360
    return target if info.landscape else 0


def _a4_cap(w: float, h: float) -> Tuple[float, float]:
    """同样摆向下 A4 的长宽（横向内容拿横版 A4 当上限）。"""
    return (A4_H, A4_W) if w > h else (A4_W, A4_H)


def image_exceeds_a4(pi: "PageInfo") -> bool:
    """图片的原始尺寸是否超过 A4 —— 手机原图按 72dpi 折算常有 4000pt 见方，
    直接照搬会印出一张 1.4 米宽的纸，那已经不是「保持原始尺寸」而是失控。"""
    if pi.vis_w <= 0 or pi.vis_h <= 0:
        return False
    cap_w, cap_h = _a4_cap(pi.vis_w, pi.vis_h)
    return pi.vis_w > cap_w + 0.5 or pi.vis_h > cap_h + 0.5


def write_image_keep_page(out, doc, pi: "PageInfo") -> float:
    """「保持原始尺寸」模式下写一张超 A4 的图片：按 A4 上限等比缩小后单独成页。

    只缩不放，且保持长宽比；返回缩放比例（1.0 表示没缩）。
    """
    w, h = pi.vis_w, pi.vis_h
    cap_w, cap_h = _a4_cap(w, h)
    scale = min(1.0, cap_w / w, cap_h / h) if w > 0 and h > 0 else 1.0
    tmp = fitz.open()
    stage = fitz.open()
    try:
        tmp.insert_pdf(doc, from_page=pi.page_no, to_page=pi.page_no)
        tp = tmp[0]
        if pi.new_crop:
            tp.set_cropbox(fitz.Rect(*pi.new_crop))
        tp.remove_rotation()
        # 先在暂存文档里把这一页排好，成功后再整体插进 out ——
        # 否则中途出错会在输出里留下半张空白页（这条坑在拼版路径上踩过）。
        newpage = stage.new_page(width=max(1.0, w * scale), height=max(1.0, h * scale))
        newpage.show_pdf_page(newpage.rect, tmp, 0, keep_proportion=True)
        out.insert_pdf(stage)
    finally:
        stage.close()
        tmp.close()
    return scale


def _open_cached(cache: Dict[Path, object], path: Path):
    doc = cache.get(path)
    if doc is None:
        doc = _open_source(path)
        cache[path] = doc
    return doc


def _band_rects(tw: float, th: float, bands: int, margin: float,
                heights: Optional[Sequence[float]] = None) -> List[fitz.Rect]:
    """把纸张纵向分成 bands 条，返回每条的可用区域。

    默认等分；给了 heights（每条内容区的高度，pt，已扣掉条带之间的通道）就按
    这份高度排 —— 「整页表单」占一条高的带子，同页的其它材料分剩下的高度。

    每条四周留 BAND_INSET_MM（不小于页边留白 margin）的呼吸空间，相邻两条
    因此空出两倍距离，裁切虚线正走在这条通道中间。
    """
    pad = max(margin, BAND_INSET_MM * MM)
    x0, x1 = pad, max(pad + 1.0, tw - pad)
    if heights is None:
        band_h = th / bands
        return [fitz.Rect(x0, i * band_h + pad, x1, max(i * band_h + pad + 1.0,
                                                        (i + 1) * band_h - pad))
                for i in range(bands)]
    rects: List[fitz.Rect] = []
    y = pad
    for h in heights:
        h = max(1.0, h)
        rects.append(fitz.Rect(x0, y, x1, y + h))
        y += h + 2 * pad
    return rects


def _content_size(page) -> Tuple[float, float]:
    """页面上实际墨迹的宽高（pt），与拼版取框同口径。"""
    ink = _main_ink_box(page, 72)
    if ink is None or ink.is_empty:
        return page.rect.width, page.rect.height
    box = ink & page.rect
    if box.is_empty or not box.width or not box.height:
        return page.rect.width, page.rect.height
    return box.width, box.height


def _form_band_heights(unit: Sequence[Tuple["SourceInfo", PageInfo]],
                       sizes: Sequence[Tuple[float, float]],
                       th: float, margin: float) -> Optional[List[float]]:
    """同一页里混着「整页表单」时，给每条带分配高度；没有就返回 None（等分）。

    出差审批单这类 A4 表单单张就是半页宽的表格，三条带等分时只能缩到 69%：
    表单宽高比 1.4，条带 2.3，宽度空出来一半，而高度先到顶 —— 空着的纸没处
    可用。所以给它按原大（1:1）留足高度，剩下的高度再按各材料的内容高度分给
    其余材料。表单看着仍是「一页的三分之一上下」，同页别的东西只让出一点。

    只认「出差审批单」这一小类：水单、校验单、订单截图没有必须原大的理由，
    等分最省事，也免得同类材料之间互相挤。一页里有两张以上审批单时同样走等分
    —— 三张表单抢一条高带子，只会把每张都压得更小。
    """
    if len(unit) < 2:
        return None
    forms = [i for i, (si, _pi) in enumerate(unit) if other_subtype(si) == "出差审批单"]
    if len(forms) != 1:
        return None
    pad = max(margin, BAND_INSET_MM * MM)
    avail = th - 2 * pad - (len(unit) - 1) * 2 * pad
    # 表单一般是横躺的（宽 > 高）；竖版单据进带子时会转 90°，高度取它的宽
    wanted = [h if w >= h else w for w, h in sizes]
    take: Dict[int, float] = {}
    for i in forms:
        take[i] = min(wanted[i], avail * 0.55)
    rest = max(0.0, avail - sum(take.values()))
    others = [i for i in range(len(unit)) if i not in take]
    total = sum(wanted[i] for i in others) or 1.0
    return [take[i] if i in take else rest * wanted[i] / total
            for i in range(len(unit))]



def band_policy(category: str) -> Optional[Tuple[int, int, bool]]:
    """该类别的拼版策略 (最少条带, 最多条带, 允许旋转)；None 表示不拼版。"""
    return BAND_POLICIES.get(category)


def band_applies(category: str, opts: Options) -> bool:
    """该类别在当前选项下是否真的参与拼版。

    「保持原始尺寸」不参与：拼版必然要重绘并统一到一张纸上，与该选项
    "逐页原样复制、零质量损失"的承诺冲突。
    """
    return bool(opts.band_merge and opts.size_mode != SIZE_KEEP
                and band_policy(category) is not None)


def build_units(plan: Sequence[Tuple["SourceInfo", PageInfo]],
                opts: Options) -> List[Tuple[List[Tuple["SourceInfo", PageInfo]], int, bool]]:
    """把待写入的页编组，返回 [(组内页面, 该页分几条带, 是否允许旋转)]。

    同类材料就近凑满一张纸，不同类不混排 —— 酒店票和登机凭证对转不转的诉求
    不一样，混在一页上裁出来的尺寸就乱了。差旅费报销单、封面各占一页。

    酒店发票是例外：每张发票独占一页，同页上下放两份相同的发票（见
    HOTEL_COPIES_ON_PAGE），不再拿两张不同发票凑成一页；每页仍画裁切虚线，
    对半裁开后就是两张完整的票。
    """
    units: List[Tuple[List[Tuple["SourceInfo", PageInfo]], int, bool]] = []
    buf: List[Tuple["SourceInfo", PageInfo]] = []
    buf_cat: Optional[str] = None
    buf_pol: Optional[Tuple[int, int, bool]] = None
    buf_sub: Optional[str] = None

    def flush() -> None:
        nonlocal buf, buf_cat, buf_pol, buf_sub
        if buf:
            lo, _hi, rot = buf_pol
            units.append((buf, max(lo, len(buf)), rot))
            buf, buf_cat, buf_pol, buf_sub = [], None, None, None

    def same_subtype_run(start: int, sub: str) -> int:
        """从 start 起、同属一个小类（其他材料）的页数，用来判断换页会不会把一摞拆开。"""
        count = 0
        for j in range(start, len(plan)):
            sj = plan[j][0]
            if sj.category != CATEGORY_OTHER or other_subtype(sj) != sub:
                break
            count += 1
        return count

    for idx, item in enumerate(plan):
        si = item[0]
        pol = band_policy(si.category) if band_applies(si.category, opts) else None
        if pol is None:
            flush()
            units.append(([item], 1, False))
            continue
        if si.category == CATEGORY_HOTEL:
            # 酒店发票：一张票一页、同页放两份相同的（上下各一条带）。
            # 不与相邻发票凑对，也不跨页拆票。
            flush()
            copies = max(HOTEL_COPIES_ON_PAGE, pol[0])
            units.append(([item] * copies, copies, False))
            continue
        if buf_cat != si.category or len(buf) >= pol[1]:
            flush()
        else:
            sub = other_subtype(si) if si.category == CATEGORY_OTHER else None
            # 换小类时，如果这一摞摆在剩下的条带里放不下，就整摞挪到下一页；
            # 放得下就顺着排，不为凑整多费一张纸。
            if (sub is not None and buf_sub is not None and sub != buf_sub
                    and len(buf) + same_subtype_run(idx, sub) > pol[1]):
                flush()
        buf.append(item)
        buf_cat, buf_pol = si.category, pol
        buf_sub = other_subtype(si) if si.category == CATEGORY_OTHER else None
    flush()
    return units


def estimate_output_pages(sources: Sequence[SourceInfo], opts: Options) -> int:
    """按当前选项预估输出页数，供界面与 --dry-run 显示。"""
    plan = [(si, pi) for si in sources if si.ok
            for pi in si.pages if not pi.error]
    return len(build_units(plan, opts)) if plan else 0


def _place_content(page, src_doc, src_page, dst: fitz.Rect,
                   allow_rotate: bool) -> Tuple[int, float]:
    """把 src_page 的内容放进 page 上的 dst 条带，返回 (旋转角, 成像比例)。

    这里曾经按页高比例硬切，结果把横向小票切残了 —— 比如 600×400 的电子发票
    正文占满整页，切一半正好把"价税合计"那几行切掉。

    正确理解是"几张材料各占纸张的几条带"，而不是"把发票截掉一半"：只去掉四周
    空白，内容一律完整保留；放不下就整张缩小，只是小一点，不丢信息。竖版单据
    横过来通常比硬塞着不转成像更大（A4 竖版进三条带约 47% 对 33%），故两种摆法取大的。
    唯一的例外是先剔除页脚页码这类孤立小碎片，理由见 _main_ink_box。
    """
    ink = _main_ink_box(src_page, 72)
    if ink is None or ink.is_empty:
        page.show_pdf_page(dst, src_doc, 0, keep_proportion=True)
        return 0, 1.0
    # 四周空白都按实际墨迹范围去掉 —— 早先只去上下、保留整页宽，
    # 结果横向留白把内容撑成"宽扁一条"，旋转该不该转就判反了。
    # 用 _main_ink_box 而不是 _ink_box：底部孤零零的「第 1 页 / 共 1 页」
    # 会把内容框撑满整页，让正文白白缩掉一半。
    band = ink & src_page.rect
    if band.is_empty or not band.width or not band.height:
        page.show_pdf_page(dst, src_doc, 0, keep_proportion=True)
        return 0, 1.0
    rot, scale = 0, min(dst.width / band.width, dst.height / band.height)
    if allow_rotate:
        turn = min(dst.width / band.height, dst.height / band.width)
        if turn > scale + 1e-6:
            rot, scale = BAND_ROTATE, turn
    page.show_pdf_page(dst, src_doc, 0, clip=band, keep_proportion=True, rotate=rot)
    return rot, scale


def _draw_cut_lines(page, rects: Sequence[fitz.Rect], margin: float) -> None:
    """在相邻条带之间的通道正中画裁切虚线，两端离纸边留一段方便下剪子。

    条带高度可以不相等（「整页表单」占一条高的），所以界线按相邻两条的
    实际边界算，不能再用 i * 页高 / 条数。
    """
    if len(rects) < 2:
        return
    tw = page.rect.width
    inset = max(margin, BAND_INSET_MM * MM)
    for above, below in zip(rects, rects[1:]):
        y = (above.y1 + below.y0) / 2
        page.draw_line(fitz.Point(inset, y), fitz.Point(tw - inset, y),
                       color=BAND_LINE_COLOR, width=BAND_LINE_WIDTH,
                       dashes=BAND_LINE_DASHES)


def _write_band_unit(
    out,
    unit: Sequence[Tuple["SourceInfo", PageInfo]],
    bands: int,
    allow_rotate: bool,
    opts: Options,
    doc_cache: Dict[Path, object],
    margin: float,
) -> None:
    """把一组小材料纵向排进同一张纸的条带里，条带间画裁切虚线。

    条带默认等高；同页有「整页表单」（出差审批单）时，那张按原大占更高的一条，
    其余材料分剩下的高度，理由见 _form_band_heights。

    allow_rotate 为假时固定按页面的自然方向取内容，不套用横向页旋转 90° 的规则：
    票据本是宽扁的一条，上下叠放正好，转成竖躺反而浪费纸。
    """
    tw, th = A4_W, A4_H        # 拼版只在统一 A4 纵向模式下发生
    newpage = out.new_page(width=tw, height=th)

    # 先备好每页的临时文档并量出内容尺寸：要不要给某一条带加高，得先知道
    # 每份材料有多大。临时文档留着给下面直接用，别为量尺寸再排一遍版。
    tmps: List[fitz.Document] = []
    sizes: List[Tuple[float, float]] = []
    try:
        for si, pi in unit:
            doc = _open_cached(doc_cache, si.path)
            tmp = fitz.open()
            tmp.insert_pdf(doc, from_page=pi.page_no, to_page=pi.page_no)
            _flatten_marks(tmp)              # 签名等批注先并入内容，再量尺寸
            tp = tmp[0]
            if pi.new_crop:
                tp.set_cropbox(fitz.Rect(*pi.new_crop))
            tp.remove_rotation()             # 烘焙旋转，坐标即以视觉呈现为准
            tmps.append(tmp)
            sizes.append(_content_size(tp))

        rects = _band_rects(tw, th, bands, margin,
                            _form_band_heights(unit, sizes, th, margin))
        for idx, (si, pi) in enumerate(unit):
            _rot, scale = _place_content(newpage, tmps[idx], tmps[idx][0],
                                         rects[idx], allow_rotate)
            if scale < 1.0 - 1e-6:
                msg = "内容放不下这条带子，已缩小到约 %d%%" % round(scale * 100)
                if msg not in pi.warnings:      # 同页双份的同一张票只告警一次
                    pi.warnings.append(msg)
    finally:
        for tmp in tmps:
            tmp.close()

    _draw_cut_lines(newpage, rects, margin)


def rasterize_pages(src, dpi: int):
    """把每页整页渲染成图片后重组成新文档 —— 出来就是一份扫描件。

    页面尺寸沿用源页原样，只换内容的表示方式：没有文字层、不能选中复制，
    和打印出去再扫回来基本等价。dpi 用 300 时 A4 上是 2480x3508 像素，
    与常见扫描仪的默认档一致。
    """
    out = fitz.open()
    for page in src:
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
        newpage = out.new_page(width=page.rect.width, height=page.rect.height)
        newpage.insert_image(newpage.rect, pixmap=pix)
        pix = None                      # 单页 RGB 位图约 26MB，尽早放手
    return out


def merge_pdfs(
    files: Sequence[Path],
    opts: Options,
    log: Optional[Callable[[str], None]] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> MergeReport:
    """执行合并。单个文件失败不会中断整体流程。"""
    started = datetime.now()
    report = MergeReport()
    say = log or (lambda _m: None)

    paths = [Path(p) for p in files]
    report.total_files = len(paths)

    def stopped() -> bool:
        return bool(should_stop and should_stop())

    # ---------- 1. 分析 ----------
    say("正在分析 %d 个文件…" % len(paths))
    sources: List[SourceInfo] = []
    for i, p in enumerate(paths, 1):
        if stopped():
            report.error = "已取消"
            return report
        si = analyze_source(p, opts)
        sources.append(si)
        if si.ok:
            report.ok_files += 1
            report.total_pages += si.page_count
            if si.is_image:
                report.image_files += 1
        else:
            report.skipped.append((p.name, si.error))
            say("  跳过 %s：%s" % (p.name, si.error))
        if progress:
            progress(i, len(paths))

    if report.ok_files == 0:
        report.error = "没有任何可用的 PDF 或图片文件"
        return report

    # 按报销业务顺序整理材料：酒店发票 → 差旅费报销单 → 火车 / 飞机 → 其他 → 封面
    if opts.organize:
        before = [si.path.name for si in sources if si.ok]
        sources = organize_sources(sources)
        after = [si.path.name for si in sources if si.ok]
        if before != after:
            say("已按报销顺序整理材料：")
            for si in sources:
                if si.ok:
                    hit = ("（命中「%s」）" % si.category_hit) if si.category_hit else ""
                    say("  [%s] %s%s" % (si.category_label, si.path.name, hit))

    # 需要复制的页序列
    plan: List[Tuple[SourceInfo, PageInfo]] = []
    for si in sources:
        if not si.ok:
            continue
        for pi in si.pages:
            if pi.error:
                report.skipped.append(("%s 第 %d 页" % (si.path.name, pi.page_no + 1), pi.error))
                continue
            plan.append((si, pi))

    if not plan:
        report.error = "所有页面都无法处理"
        return report

    # 发票金额 / 报销总额：在合并前识别原始材料，按发票号去重；不读合并结果
    if opts.summarize:
        try:
            say("正在识别发票金额与报销总额…")
            report.reimbursement = build_reimbursement_summary(sources, paths, opts)
        except Exception as exc:
            report.warnings.append(
                ("报销金额汇总", "识别失败：%s: %s" % (exc.__class__.__name__, exc)))

    # 编组：可拼版的材料多张合排一张纸，其余材料各占一页
    units = build_units(plan, opts)
    if opts.band_merge:
        banded = [u for u, bands, _r in units if bands > 1]
        if banded:
            counts: Dict[str, int] = {}
            seen_pages = set()
            for u in banded:
                for s, p in u:
                    key = (id(s), p.page_no)   # 同页双份只算一张源材料
                    if key in seen_pages:
                        continue
                    seen_pages.add(key)
                    counts[s.category] = counts.get(s.category, 0) + 1
            parts = []
            for c, n in counts.items():
                if c == CATEGORY_HOTEL:
                    parts.append("%s %d 张（每张同页双份）" % (CATEGORY_LABELS[c], n))
                else:
                    parts.append("%s %d 页" % (CATEGORY_LABELS[c], n))
            say("拼版（带间已画裁切虚线）：%s，共 %d 页合排为 %d 张纸" % (
                "、".join(parts), len(seen_pages), len(banded)))

    # ---------- 2. 写入 ----------
    out = fitz.open()
    margin = max(0.0, opts.margin_mm) * MM
    doc_cache: Dict[Path, object] = {}
    total = len(units)

    try:
        for order, (unit, bands, allow_rotate) in enumerate(units, 1):
            if stopped():
                report.error = "已取消"
                break
            si, pi = unit[0]
            try:
                if bands > 1:
                    # 拼版页：每张材料占纸面一条等高带，带间画裁切虚线
                    _write_band_unit(out, unit, bands, allow_rotate,
                                     opts, doc_cache, margin)
                    report.written_pages += 1
                    names = " + ".join(u[0].path.name for u in unit)
                    imgs = sum(1 for u in unit if u[0].is_image)
                    if all(u is unit[0] for u in unit):
                        # 同一张材料在一页里重复放：酒店发票同页双份
                        report.actions.append(
                            "第%d页 %s同页双份（同一张票放 %d 份%s，带间裁切虚线）：%s"
                            % (order,
                               CATEGORY_LABELS.get(si.category, si.category),
                               len(unit),
                               "、含图片" if si.is_image else "",
                               si.path.name))
                    else:
                        report.actions.append(
                            "第%d页 拼版（%d 张合排%s%s，带间裁切虚线）：%s"
                            % (order, len(unit),
                               "、竖版转 90°" if allow_rotate else "",
                               "、含图片 %d 张" % imgs if imgs else "", names))
                    warned = set()
                    for u in unit:
                        if id(u) in warned:
                            continue
                        warned.add(id(u))
                        for w in u[1].warnings:
                            report.warnings.append(
                                ("%s 第%d页" % (u[0].path.name, u[1].page_no + 1), w))
                    if progress:
                        progress(order, total)
                    continue

                doc = _open_cached(doc_cache, si.path)

                shrunk = 1.0
                if opts.size_mode == SIZE_KEEP and si.is_image and image_exceeds_a4(pi):
                    # 图片没有「原始纸张尺寸」可言：手机原图按 72dpi 折算是 1.4 米宽的纸。
                    # 按 A4 上限等比缩小，既保留整张照片，又不产出没法打印的页面。
                    shrunk = write_image_keep_page(out, doc, pi)
                elif opts.size_mode == SIZE_KEEP:
                    # 保真路径：原样复制页面对象，零重绘、零质量损失
                    if _page_has_marks(doc, pi.page_no):
                        # 有签名等批注：先烘焙成页面内容再复制，免得后续丢失
                        tmp = fitz.open()
                        try:
                            tmp.insert_pdf(doc, from_page=pi.page_no, to_page=pi.page_no)
                            _flatten_marks(tmp)
                            out.insert_pdf(tmp)
                        finally:
                            tmp.close()
                    else:
                        out.insert_pdf(doc, from_page=pi.page_no, to_page=pi.page_no)
                    page = out[out.page_count - 1]

                    if pi.new_crop:
                        page.set_cropbox(fitz.Rect(*pi.new_crop))
                    if pi.fix_rotation is not None:
                        page.set_rotation(pi.fix_rotation)
                else:
                    # 重绘路径：先把旋转烘焙进内容，再 contain 居中放进 A4 纵向页
                    tmp = fitz.open()
                    try:
                        tmp.insert_pdf(doc, from_page=pi.page_no, to_page=pi.page_no)
                        _flatten_marks(tmp)      # 签名并入内容后再旋转 / 置入
                        tp = tmp[0]
                        if pi.new_crop:
                            tp.set_cropbox(fitz.Rect(*pi.new_crop))
                        # 横向内容统一转成竖躺姿态，填满 A4 纵向纸面
                        tp.set_rotation(portrait_target_rotation(pi))
                        # 走到这里必须烘焙，否则 show_pdf_page 会忽略 rotation 属性
                        tp.remove_rotation()

                        newpage = out.new_page(width=A4_W, height=A4_H)
                        dst = fitz.Rect(margin, margin,
                                        max(margin + 1.0, A4_W - margin),
                                        max(margin + 1.0, A4_H - margin))
                        newpage.show_pdf_page(dst, tmp, 0, keep_proportion=True)
                    finally:
                        tmp.close()

                report.written_pages += 1
                acts = []
                if si.is_image:
                    acts.append("图片按其他材料处理")
                if shrunk < 1.0 - 1e-9:
                    acts.append("原始尺寸超 A4，已等比缩小到约 %d%%" % round(shrunk * 100))
                if pi.new_crop:
                    acts.append("恢复被裁切内容")
                if pi.fix_rotation is not None:
                    acts.append("旋转扶正 %d°" % pi.fix_rotation)
                if opts.size_mode == SIZE_A4_ROTATE:
                    acts.append("横向内容旋转 90° 填满" if pi.landscape else "置入 A4 纵向")
                if acts:
                    report.actions.append(
                        "第%d页 %s：%s" % (order, si.path.name, "、".join(acts))
                    )
                for w in pi.warnings:
                    report.warnings.append(("%s 第%d页" % (si.path.name, pi.page_no + 1), w))
            except Exception as exc:
                where = " + ".join(u[0].path.name for u in unit)
                report.skipped.append(
                    (where, "%s: %s" % (exc.__class__.__name__, exc))
                )
                say("  第 %d 组处理失败：%s" % (order, exc))
            if progress:
                progress(order, total)

        if report.error:
            out.close()
            return report

        if out.page_count == 0:
            out.close()
            report.error = "没有成功写入任何页面"
            return report

        # ---------- 3. 转扫描件 ----------
        if opts.scan_output:
            say("正在转为扫描件（%d dpi，不留文字层）…" % opts.scan_dpi)
            scanned = rasterize_pages(out, opts.scan_dpi)
            out.close()
            out = scanned
            report.actions.append("整份输出为扫描件：%d 页 @ %d dpi"
                                 % (out.page_count, opts.scan_dpi))

        # ---------- 4. 保存 ----------
        target = Path(opts.output) if opts.output else default_output_path(paths)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        if not os.access(str(target.parent), os.W_OK):
            if opts.output is not None:
                # 用户明确指定的路径不可写，直接报错，不擅自换地方
                out.close()
                report.error = "输出目录不可写：%s" % target.parent
                return report
            fallback = writable_fallback(target.name)
            if fallback is None:
                out.close()
                report.error = "找不到可写入的输出位置"
                return report
            say("目标目录不可写，改为写入 %s" % fallback.parent)
            target = fallback
        if target.exists():
            target = unique_path(target)
        say("正在写入 %s" % target)
        try:
            out.save(str(target), garbage=3, deflate=True)
        except Exception:
            try:
                out.save(str(target), garbage=0, deflate=True)
            except Exception as exc2:
                out.close()
                report.error = "无法写入输出文件：%s" % exc2
                return report

        # 回读校验，确认文件完整
        try:
            check = fitz.open(str(target))
            n = check.page_count
            check.close()
            if n != out.page_count:
                out.close()
                report.error = "输出文件校验失败：页数不一致（%d != %d）" % (n, out.page_count)
                return report
        except Exception as exc:
            out.close()
            report.error = "输出文件校验失败：%s" % exc
            return report

        report.output = target
        report.output_size = target.stat().st_size
        out.close()
    finally:
        for d in doc_cache.values():
            try:
                d.close()
            except Exception:
                pass
        if not out.is_closed:
            try:
                out.close()
            except Exception:
                pass

    report.elapsed = (datetime.now() - started).total_seconds()
    say("完成：%d 页 -> %s（%s，耗时 %.1f 秒）"
        % (report.written_pages, report.output.name if report.output else "-",
           human_size(report.output_size), report.elapsed))

    if opts.write_report and report.output:
        try:
            report.report_path = _write_report(report, opts)
        except Exception as exc:  # 报告失败不影响主结果
            say("报告写入失败：%s" % exc)

    return report


def list_printers() -> List[Tuple[str, bool]]:
    """列出系统里可用的打印机，返回 [(名称, 是否默认)]。

    macOS / Linux 走 CUPS。踩过的坑：macOS 的 lpstat 输出会随系统语言本地化，
    中文环境下打印机名与后面的说明文字之间**没有空格**（如"PDFwriter正在接受请求，…"），
    按空格切分取不到正确名字。所以名单改用 `lpstat -e`（每行只输出名字），
    默认机则从 `lpstat -d` 里连全角冒号一起用正则取。

    Windows 没有 CUPS，改用 PowerShell 的 Win32_Printer 清单，默认机看 Default 属性。
    """
    if sys.platform == "win32":
        return _list_printers_win()

    names: List[str] = []
    try:
        r = subprocess.run(["lpstat", "-e"], capture_output=True, text=True, timeout=6)
        names = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    except Exception:
        pass

    default = ""
    try:
        r = subprocess.run(["lpstat", "-d"], capture_output=True, text=True, timeout=6)
        m = re.search(r"[：:]\s*(\S+)\s*$", (r.stdout or "").strip())
        if m:
            default = m.group(1)
    except Exception:
        pass

    return [(name, name == default) for name in names]


def _list_printers_win() -> List[Tuple[str, bool]]:
    """Windows 下的打印机清单：PowerShell 一行一条 `名称<TAB>是否默认`。"""
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "Get-CimInstance Win32_Printer | ForEach-Object "
          '{ "{0}`t{1}" -f $_.Name, $_.Default }')
    out = ""
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15)
        out = r.stdout or ""
    except Exception:
        pass
    names: List[str] = []
    default = ""
    for ln in out.splitlines():
        if "\t" not in ln:
            continue
        name, _, flag = ln.rpartition("\t")
        name = name.strip()
        if not name:
            continue
        names.append(name)
        if not default and flag.strip().lower() == "true":
            default = name
    return [(name, name == default) for name in names]


def print_pdf(path: Path, printer: Optional[str] = None,
              copies: int = 1) -> Tuple[bool, str]:
    """把 PDF 送到打印机。返回 (是否成功, 说明)。"""
    path = Path(path)
    if not path.exists():
        return False, "文件不存在：%s" % path
    if sys.platform == "win32":
        return _print_pdf_win(path, printer, copies)
    cmd = ["lp"]
    if printer:
        cmd += ["-d", str(printer)]
    if copies and int(copies) > 1:
        cmd += ["-n", str(int(copies))]
    cmd.append(str(path))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return False, "系统没有 lp 命令，无法直接打印，可用预览程序手动打印"
    except Exception as exc:
        return False, "调用打印机失败：%s" % exc
    if r.returncode == 0:
        return True, (r.stdout or "").strip() or "已发送到打印机"
    return False, ((r.stderr or r.stdout) or "").strip() or "打印命令返回失败"


def _print_pdf_win(path: Path, printer: Optional[str],
                   copies: int) -> Tuple[bool, str]:
    """Windows 打印：ShellExecute 的 printto / print 动词，交给 PDF 关联程序处理。

    局限（Windows 体系决定的，如实告知用户）：这是"打开即打印"语义，份数传不进关联程序，
    部分阅读器（如 Edge）没注册打印动词，会静默失败 —— 那就提示手动打印。
    """
    import ctypes

    verb, params = ("printto", '"%s"' % printer) if printer else ("print", None)
    try:
        # SW_HIDE = 0；返回值 > 32 表示成功，否则是 SE_ERR_* 错误码。
        ret = ctypes.windll.shell32.ShellExecuteW(0, verb, str(path), params, None, 0)
    except Exception as exc:
        return False, "调用打印机失败：%s" % exc
    if ret > 32:
        note = ("；Windows 下 --copies 由打印程序决定，可能不生效"
                if copies and int(copies) > 1 else "")
        return True, "已交给系统按 %s 打印，请留意打印机输出%s" % (
            printer if printer else "默认打印机", note)
    if ret == 31:  # SE_ERR_NOASSOC：没有关联打印处理程序
        return False, ("PDF 关联程序不支持静默打印。可打开文件手动打印；"
                       "或安装 SumatraPDF 并设为默认 PDF 阅读器后重试")
    return False, "调用打印机失败（ShellExecute 错误码 %d）" % ret


def _write_report(report: MergeReport, opts: Options) -> Optional[Path]:
    if not report.output:
        return None
    rp = report.output.with_name(report.output.stem + "_报告.txt")
    lines: List[str] = []
    lines.append("发票合并报告")
    lines.append("=" * 46)
    lines.append("生成时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("输出文件：%s" % report.output)
    lines.append("文件大小：%s" % human_size(report.output_size))
    lines.append("尺寸策略：%s" % SIZE_LABELS.get(opts.size_mode, opts.size_mode))
    lines.append("输出形式：%s" % ("扫描件（整页图片，%d dpi，无文字层）" % opts.scan_dpi
                                  if opts.scan_output else "矢量（保留文字层）"))
    lines.append("排序方式：%s" % SORT_LABELS.get(opts.sort_mode, opts.sort_mode))
    lines.append("自动扶正：%s" % ("开" if opts.auto_rotate else "关"))
    lines.append("恢复裁切：%s" % ("开" if opts.fix_clipping else "关"))
    lines.append("")
    lines.append("输入文件：%d 个（可用 %d 个）" % (report.total_files, report.ok_files))
    if report.image_files:
        lines.append("图片材料：%d 个（按「其他材料」处理，一张一页）" % report.image_files)
    lines.append("输入页数：%d" % report.total_pages)
    lines.append("输出页数：%d" % report.written_pages)
    lines.append("处理用时：%.1f 秒" % report.elapsed)
    lines.append("")
    if report.reimbursement is not None:
        lines.extend(summary_report_lines(report.reimbursement))
    if report.actions:
        lines.append("处理明细")
        lines.append("-" * 46)
        lines.extend(report.actions)
        lines.append("")
    if report.warnings:
        lines.append("提示与警告")
        lines.append("-" * 46)
        for where, msg in report.warnings:
            lines.append("[%s] %s" % (where, msg))
        lines.append("")
    if report.skipped:
        lines.append("已跳过")
        lines.append("-" * 46)
        for where, msg in report.skipped:
            lines.append("[%s] %s" % (where, msg))
        lines.append("")
    rp.write_text("\n".join(lines), encoding="utf-8")
    return rp


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="invoice_merge",
        description="发票合并小助手：把多张发票 PDF / 图片合并为一个，自动处理横竖方向与尺寸。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python invoice_merge.py                                  # 打开图形界面\n"
            "  python invoice_merge.py --folder ~/Desktop/发票\n"
            "  python invoice_merge.py --files a.pdf b.pdf -o 合并.pdf\n"
            "  python invoice_merge.py --files 发票.pdf 车票.jpg -o 合并.pdf\n"
            "  python invoice_merge.py --folder ./发票 --size keep --sort mtime\n"
        ),
    )
    src = p.add_argument_group("输入（二选一）")
    src.add_argument("--files", nargs="+", metavar="FILE",
                     help="手动指定若干 PDF 或图片文件"
                          "（图片支持 jpg/jpeg/png/bmp/tif/tiff/webp/gif/heic/heif）")
    src.add_argument("--folder", metavar="DIR", help="合并该文件夹内的所有 PDF 与图片")
    src.add_argument("--recursive", action="store_true", help="文件夹模式包含子目录")

    out = p.add_argument_group("输出")
    out.add_argument("-o", "--output", metavar="FILE", help="输出 PDF 路径")
    out.add_argument("--no-report", action="store_true", help="不生成合并报告")

    opt = p.add_argument_group("选项")
    opt.add_argument("--size", choices=list(SIZE_ORDER),
                     default=SIZE_A4_ROTATE,
                     help="页面尺寸策略：a4-rotate（默认，推荐）或 keep（保持原始尺寸）")
    opt.add_argument("--sort", choices=list(SORT_ORDER),
                     default=SORT_NATURAL, help="排序方式，默认 natural")
    opt.add_argument("--margin", type=float, default=0.0, metavar="MM",
                     help="四周留白（毫米），默认 0")
    opt.add_argument("--no-auto-rotate", action="store_true",
                     help="关闭内容方向自动扶正")
    opt.add_argument("--no-fix-clipping", action="store_true",
                     help="关闭被裁切内容的自动恢复")
    opt.add_argument("--no-organize", action="store_true",
                     help="关闭报销顺序整理（默认按 酒店发票→报销单→火车/飞机→其他→封面 排列）")
    opt.add_argument("--no-band-merge", action="store_true",
                     help="关闭拼版（默认酒店发票每张一页、同页双份；机票 / 火车票两张一页、其他材料三张一页且竖版转 90°，"
                          "带间画裁切虚线；--size keep 下本就不生效）")
    opt.add_argument("--no-hotel-merge", action="store_true",
                     dest="no_band_merge", help=argparse.SUPPRESS)   # 旧名，等同 --no-band-merge
    opt.add_argument("--no-scan", action="store_true",
                     help="不转扫描件，输出保留文字层的矢量 PDF（默认整页转成图片的扫描件）")
    opt.add_argument("--scan-dpi", type=int, default=300, metavar="N",
                     help="扫描件分辨率，默认 300（A4 上 2480x3508）")

    calc = p.add_argument_group("报销汇总")
    calc.add_argument("--no-summary", action="store_true",
                      help="不识别发票金额、不统计报销总额")
    calc.add_argument("--allowance", type=float, default=DEFAULT_ALLOWANCE_PER_DAY,
                      metavar="YUAN",
                      help="伙食 + 市内交通补助标准（元/天），默认 %.0f" % DEFAULT_ALLOWANCE_PER_DAY)
    calc.add_argument("--trip-days", type=int, default=0, metavar="N",
                      help="出差天数；默认自动取出差审批单日期并集，其次文件夹名日期范围")
    calc.add_argument("--no-ocr", action="store_true",
                      help="扫描件/图片无文字层时不尝试 OCR（需系统 tesseract，带 chi_sim）")

    prt = p.add_argument_group("打印")
    prt.add_argument("--print", dest="do_print", action="store_true",
                     help="合并完成后送打印")
    prt.add_argument("--printer", metavar="NAME", help="指定打印机，缺省用系统默认")
    prt.add_argument("--copies", type=int, default=1, metavar="N", help="打印份数，默认 1")
    prt.add_argument("--list-printers", action="store_true", help="列出可用打印机后退出")
    opt.add_argument("--dpi", type=int, default=72, help="内容检测渲染精度，默认 72")
    opt.add_argument("--dry-run", action="store_true", help="只分析并打印诊断，不生成文件")
    opt.add_argument("-v", "--version", action="version", version="发票合并小助手 %s" % __version__)
    return p


def run_cli(argv: Sequence[str]) -> int:
    args = build_parser().parse_args(list(argv))

    if args.list_printers:
        printers = list_printers()
        if not printers:
            print("系统里没有检测到打印机。")
            print("可以在「系统设置 → 打印机与扫描仪」里添加后重试。")
            return 1
        print("可用打印机：")
        for name, is_default in printers:
            print("   %s%s" % (name, "（默认）" if is_default else ""))
        return 0

    if not args.files and not args.folder:
        build_parser().print_help()
        print("\n提示：不带参数运行将打开图形界面。")
        return 2

    files: List[Path] = []
    input_folder: Optional[Path] = None
    if args.folder:
        folder = Path(args.folder).expanduser()
        if not folder.is_dir():
            print("错误：文件夹不存在 %s" % folder, file=sys.stderr)
            return 2
        input_folder = folder
        files = list_sources(folder, args.recursive)
        if not files:
            print("错误：该文件夹内没有 PDF 或图片文件", file=sys.stderr)
            return 2
    if args.files:
        files = [Path(f).expanduser() for f in args.files] + files

    opts = Options(
        size_mode=args.size,
        sort_mode=args.sort,
        auto_rotate=not args.no_auto_rotate,
        fix_clipping=not args.no_fix_clipping,
        recursive=args.recursive,
        margin_mm=args.margin,
        analysis_dpi=args.dpi,
        output=Path(args.output).expanduser() if args.output else None,
        write_report=not args.no_report,
        organize=not args.no_organize,
        band_merge=not args.no_band_merge,
        scan_output=not args.no_scan,
        scan_dpi=max(72, args.scan_dpi),
        auto_print=args.do_print,
        printer=args.printer,
        print_copies=args.copies,
        summarize=not args.no_summary,
        allowance_per_day=max(0.0, float(args.allowance)),
        trip_days=max(0, int(args.trip_days)),
        ocr_scanned=not args.no_ocr,
        input_folder=input_folder,
    )

    files = sort_paths(files, opts.sort_mode)

    if args.dry_run:
        print("将要合并 %d 个文件：\n" % len(files))
        infos: List[SourceInfo] = [analyze_source(f, opts) for f in files]
        if opts.organize:
            infos = organize_sources(infos)
            print("按报销顺序整理后的排列：")
        total = 0
        for si in infos:
            if si.ok:
                total += si.page_count
                hit = ("  命中「%s」" % si.category_hit) if si.category_hit else ""
                kind = "（图片）" if si.is_image else ""
                print("  [%s] %s%s  共 %d 页  %s%s"
                      % (si.category_label, si.path.name, kind, si.page_count,
                         si.orientation_summary(), hit))
                for pi in si.pages:
                    flags = []
                    if pi.fix_rotation is not None:
                        flags.append("扶正%d°" % pi.fix_rotation)
                    if pi.clipped:
                        flags.append("恢复裁切")
                    if pi.error:
                        flags.append("错误:" + pi.error)
                    print("      第%2d页 %s %.0fx%.0fpt %s"
                          % (pi.page_no + 1, pi.orientation, pi.vis_w, pi.vis_h,
                             " ".join(flags)))
            else:
                print("  [跳过] %s  原因：%s" % (si.path.name, si.error))

        out_pages = estimate_output_pages(infos, opts)
        print("\n输入 %d 页" % total, end="")
        if out_pages != total:
            print("（拼版省 %d 页）" % (total - out_pages), end="")
        print(" → 预计输出 %d 页" % out_pages)
        if opts.summarize:
            summary = build_reimbursement_summary(infos, files, opts)
            for line in summary_console_lines(summary):
                print(line)
        return 0

    def say(msg: str) -> None:
        print(msg, flush=True)

    try:
        report = merge_pdfs(files, opts, log=say)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    except Exception as exc:
        print("\n发生未预期的错误：%s: %s" % (exc.__class__.__name__, exc), file=sys.stderr)
        traceback.print_exc()
        return 1

    if report.error:
        print("\n失败：%s" % report.error, file=sys.stderr)
        return 1
    print("\n输出：%s" % report.output)
    print("页数：%d    大小：%s" % (report.written_pages, human_size(report.output_size)))
    if report.skipped:
        print("跳过 %d 项：" % len(report.skipped))
        for where, why in report.skipped:
            print("  - %s：%s" % (where, why))
    if report.report_path:
        print("报告：%s" % report.report_path)
    if report.reimbursement is not None:
        for line in summary_console_lines(report.reimbursement):
            print(line)

    if opts.auto_print:
        printer = opts.printer
        if not printer:
            found = list_printers()
            printer = next((n for n, d in found if d), found[0][0] if found else None)
        if not printer:
            print("\n未检测到打印机，已跳过打印。可在系统设置里添加打印机后重试。",
                  file=sys.stderr)
        else:
            ok, msg = print_pdf(report.output, printer, opts.print_copies)
            if ok:
                print("已送打印 → %s（%d 份）" % (printer, max(1, opts.print_copies)))
            else:
                print("打印失败：%s" % msg, file=sys.stderr)
    return 0


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------

def _build_gui():
    """构建图形界面，返回 (root, app)；无法启动 Tk 时返回 None。

    单独抽成函数是为了让自检能真实构建界面、操作控件（比如打开打印对话框），
    而不进入事件循环 —— GUI 代码以前完全没有测试覆盖，出过一个只有在点按钮
    时才会暴露的 NameError。
    """
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    class App:
        def __init__(self, root: "tk.Tk") -> None:
            self.root = root
            self.files: List[Path] = []
            self.infos: Dict[Path, SourceInfo] = {}
            self.msg_q: "queue.Queue[Tuple[str, object]]" = queue.Queue()
            self.worker: Optional[threading.Thread] = None
            self.stop_flag = threading.Event()
            self.last_report: Optional[MergeReport] = None
            self.base_dir: Optional[Path] = None
            self._print_dialog = None
            # 上次用过的目录，跨次启动保留（存在 Application Support 里）
            self.settings = load_settings()
            _last = str(self.settings.get("last_dir", "") or "")
            self.last_dir: Optional[Path] = (
                Path(_last) if _last and Path(_last).is_dir() else None)

            root.title("发票合并小助手")
            root.geometry("880x660")
            root.minsize(760, 560)

            self.var_size = tk.StringVar(value=SIZE_A4_ROTATE)
            self.var_sort = tk.StringVar(value=SORT_NATURAL)
            self.var_recursive = tk.BooleanVar(value=False)
            self.var_autorot = tk.BooleanVar(value=True)
            self.var_fixclip = tk.BooleanVar(value=True)
            self.var_report = tk.BooleanVar(value=True)
            self.var_organize = tk.BooleanVar(value=True)
            self.var_band = tk.BooleanVar(value=True)
            self.var_scan = tk.BooleanVar(value=True)
            self.var_summary = tk.BooleanVar(value=True)
            self.var_allowance = tk.StringVar(value="%.0f" % DEFAULT_ALLOWANCE_PER_DAY)
            self.var_trip_days = tk.StringVar(value="0")
            self.var_output = tk.StringVar(value="")
            # 输出路径框里"我们自动填的那个值"，等于它或为空时才允许随材料刷新
            self._auto_output = ""
            self.var_status = tk.StringVar(value="请选择要合并的 PDF / 图片文件或文件夹")

            self._build_widgets()
            self._pump()

        # ---------- 界面 ----------
        def _build_widgets(self) -> None:

            top = ttk.Frame(self.root, padding=(12, 12, 12, 6))
            top.pack(fill="x")
            ttk.Button(top, text="选择多个 PDF / 图片文件…", command=self.pick_files).pack(side="left")
            ttk.Button(top, text="选择一个文件夹…", command=self.pick_folder).pack(side="left", padx=(8, 0))
            ttk.Button(top, text="清空列表", command=self.clear_files).pack(side="left", padx=(8, 0))
            ttk.Button(top, text="移除选中", command=self.remove_selected).pack(side="left", padx=(8, 0))
            ttk.Button(top, text="上移", command=lambda: self.move_one(-1)).pack(side="left", padx=(8, 0))
            ttk.Button(top, text="下移", command=lambda: self.move_one(1)).pack(side="left", padx=(4, 0))
            ttk.Button(top, text="移到最前", command=lambda: self.move_selected(-1)).pack(side="left", padx=(4, 0))
            ttk.Button(top, text="移到末尾", command=lambda: self.move_selected(1)).pack(side="left", padx=(4, 0))

            mid = ttk.Frame(self.root, padding=(12, 0, 12, 6))
            mid.pack(fill="both", expand=True)
            cols = ("name", "category", "pages", "orient", "size", "note")
            self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=10,
                                      selectmode="extended")
            for c, text, width, anchor in (
                ("name", "文件", 300, "w"),
                ("category", "类别", 110, "w"),
                ("pages", "页数", 55, "center"),
                ("orient", "方向", 80, "center"),
                ("size", "页面尺寸", 130, "center"),
                ("note", "诊断", 150, "w"),
            ):
                self.tree.heading(c, text=text)
                self.tree.column(c, width=width, anchor=anchor)
            vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vsb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vsb.pack(side="right", fill="y")

            opts = ttk.LabelFrame(self.root, text="选项", padding=(12, 8))
            opts.pack(fill="x", padx=12, pady=(0, 6))

            row1 = ttk.Frame(opts)
            row1.pack(fill="x")
            ttk.Label(row1, text="输出尺寸：").grid(row=0, column=0, sticky="w")
            for idx, mode in enumerate(SIZE_ORDER):
                ttk.Radiobutton(row1, text=SIZE_LABELS[mode], value=mode,
                                 variable=self.var_size).grid(
                    row=idx // 3, column=idx % 3 + 1, sticky="w", padx=(0, 12), pady=1)

            row2 = ttk.Frame(opts)
            row2.pack(fill="x", pady=(6, 0))
            ttk.Label(row2, text="排序：").pack(side="left")
            combo = ttk.Combobox(row2, state="readonly", width=24,
                                  values=[SORT_LABELS[m] for m in SORT_ORDER])
            combo.current(0)
            combo.pack(side="left")
            self.combo_sort = combo
            ttk.Checkbutton(row2, text="包含子文件夹", variable=self.var_recursive).pack(side="left", padx=(12, 0))
            ttk.Checkbutton(row2, text="自动扶正横躺内容", variable=self.var_autorot).pack(side="left", padx=(12, 0))
            ttk.Checkbutton(row2, text="恢复被裁切内容", variable=self.var_fixclip).pack(side="left", padx=(12, 0))
            ttk.Checkbutton(row2, text="生成报告", variable=self.var_report).pack(side="left", padx=(12, 0))

            row2b = ttk.Frame(opts)
            row2b.pack(fill="x", pady=(4, 0))
            ttk.Checkbutton(
                row2b, variable=self.var_organize, command=self._apply_organize,
                text="整理报销顺序：酒店发票 → 差旅费报销单 → 火车 / 飞机 → 其他 → 票据粘贴单封面",
            ).pack(side="left")
            ttk.Checkbutton(
                row2b, variable=self.var_band, command=self._refresh_tree,
                text="拼版：酒店每张一页同页双份，机票两张一页，其他材料三张一转一页",
            ).pack(side="left", padx=(12, 0))
            ttk.Checkbutton(
                row2b, variable=self.var_scan,
                text="输出为扫描件（整页图片 300dpi，不留文字层）",
            ).pack(side="left", padx=(12, 0))

            row2c = ttk.Frame(opts)
            row2c.pack(fill="x", pady=(4, 0))
            ttk.Checkbutton(row2c, variable=self.var_summary,
                            text="识别发票并统计报销总额").pack(side="left")
            ttk.Label(row2c, text="补助标准（元/天）：").pack(side="left", padx=(12, 0))
            ttk.Spinbox(row2c, from_=0, to=9999, increment=10, width=8,
                        textvariable=self.var_allowance).pack(side="left")
            ttk.Label(row2c, text="出差天数（0=自动）：").pack(side="left", padx=(12, 0))
            ttk.Spinbox(row2c, from_=0, to=366, width=6,
                        textvariable=self.var_trip_days).pack(side="left")

            row3 = ttk.Frame(opts)
            row3.pack(fill="x", pady=(6, 0))
            ttk.Label(row3, text="输出到：").pack(side="left")
            ttk.Entry(row3, textvariable=self.var_output).pack(side="left", fill="x", expand=True, padx=(0, 6))
            ttk.Button(row3, text="另存为…", command=self.pick_output).pack(side="left")

            act = ttk.Frame(self.root, padding=(12, 0, 12, 6))
            act.pack(fill="x")
            self.btn_run = ttk.Button(act, text="开始合并", command=self.start_merge)
            self.btn_run.pack(side="left")
            self.btn_stop = ttk.Button(act, text="取消", command=self.cancel_merge, state="disabled")
            self.btn_stop.pack(side="left", padx=(8, 0))
            self.btn_open = ttk.Button(act, text="在访达中显示", command=self.reveal_output, state="disabled")
            self.btn_open.pack(side="left", padx=(8, 0))
            self.btn_print = ttk.Button(act, text="打印…", command=self.print_output, state="disabled")
            self.btn_print.pack(side="left", padx=(8, 0))
            self.progress = ttk.Progressbar(act, mode="determinate", length=280)
            self.progress.pack(side="right")

            logf = ttk.LabelFrame(self.root, text="日志", padding=(8, 6))
            logf.pack(fill="both", expand=False, padx=12, pady=(0, 4))
            self.txt = tk.Text(logf, height=9, wrap="word", state="disabled")
            lsb = ttk.Scrollbar(logf, orient="vertical", command=self.txt.yview)
            self.txt.configure(yscrollcommand=lsb.set)
            self.txt.pack(side="left", fill="both", expand=True)
            lsb.pack(side="right", fill="y")

            status = ttk.Label(self.root, textvariable=self.var_status, anchor="w", padding=(14, 0, 14, 10))
            status.pack(fill="x")

        # ---------- 列表 ----------
        def _refresh_tree(self) -> None:
            self.tree.delete(*self.tree.get_children())
            for i, f in enumerate(self.files, 1):
                si = self.infos.get(f)
                if si is None:
                    vals = (f.name, "…", "", "", "", "")
                elif not si.ok:
                    vals = (f.name, "-", "-", "-", "-", si.error)
                else:
                    sizes = sorted({(round(p.vis_w), round(p.vis_h)) for p in si.pages})
                    size_txt = ", ".join("%dx%d" % s for s in sizes[:2])
                    if len(sizes) > 2:
                        size_txt += " 等"
                    notes = []
                    if band_applies(si.category, self._collect_options()):
                        notes.append("拼版")
                    if any(p.clipped for p in si.pages):
                        notes.append("需恢复裁切")
                    if any(p.fix_rotation for p in si.pages):
                        notes.append("需扶正")
                    warns = sum(len(p.warnings) for p in si.pages)
                    if warns and not notes:
                        notes.append("%d 条提示" % warns)
                    vals = (f.name, si.category_label, si.page_count,
                            si.orientation_summary(), size_txt, " ".join(notes))
                self.tree.insert("", "end", iid=str(i - 1), values=vals)

        def _apply_organize(self) -> None:
            """分析完成后把列表排成最终输出顺序，让界面与结果一致。"""
            if not self.var_organize.get():
                self._refresh_tree()
                return
            infos = [self.infos.get(f) for f in self.files]
            if not infos or any(si is None for si in infos):
                return
            ok_infos = [si for si in infos if si.ok]
            failed = [si for si in infos if not si.ok]
            self.files = ([si.path for si in organize_sources(ok_infos)]
                          + [si.path for si in failed])
            self._refresh_tree()

        def _set_files(self, paths: Sequence[Path], base_dir: Optional[Path] = None) -> None:
            self.files = sort_paths(paths, self._current_sort())
            self.infos.clear()
            if base_dir is not None:
                self.base_dir = base_dir
            self._sync_output_path()
            self._refresh_tree()
            self._log("已选择 %d 个文件，正在分析…" % len(self.files))
            self._start_analysis()

        def _sync_output_path(self) -> None:
            """输出路径跟着当前材料走，别留在上一次那个文件夹里。

            只在"用户没动过这个框"时刷新：内容为空、或还是上次自动填的那个值。
            """
            current = self.var_output.get().strip()
            if current and current != self._auto_output:
                return
            if not self.files:
                self._auto_output = ""
                self.var_output.set("")
                return
            self._auto_output = str(default_output_path(
                self.files, self.base_dir.name if self.base_dir else None))
            self.var_output.set(self._auto_output)

        def _dialog_dir(self) -> str:
            """文件对话框的起始目录：优先上次用过的，其次桌面。"""
            if self.last_dir and self.last_dir.is_dir():
                return str(self.last_dir)
            desktop = Path.home() / "Desktop"
            return str(desktop if desktop.is_dir() else Path.home())

        def _remember_dir(self, path) -> None:
            """记下这次用过的目录，下次打开对话框直接停在这里。"""
            if not path:
                return
            p = Path(path)
            folder = p if p.is_dir() else p.parent
            if not folder.is_dir():
                return
            self.last_dir = folder
            self.settings["last_dir"] = str(folder)
            save_settings(self.settings)

        def pick_files(self) -> None:
            paths = filedialog.askopenfilenames(
                title="选择要合并的 PDF / 图片文件",
                initialdir=self._dialog_dir(),
                filetypes=[("发票文件", " ".join("*" + ext for ext in SOURCE_SUFFIXES)),
                           ("PDF 文件", "*.pdf"),
                           ("图片", " ".join("*" + ext for ext in IMAGE_SUFFIXES)),
                           ("所有文件", "*.*")],
            )
            if not paths:
                return
            self._remember_dir(paths[0])
            self._set_files([Path(p) for p in paths])

        def pick_folder(self) -> None:
            folder = filedialog.askdirectory(
                title="选择包含发票 PDF / 图片的文件夹",
                initialdir=self._dialog_dir(),
            )
            if not folder:
                return
            fdir = Path(folder)
            self._remember_dir(fdir)
            sources = list_sources(fdir, self.var_recursive.get())
            if not sources:
                messagebox.showwarning("没有找到 PDF 或图片",
                                       "该文件夹内没有 PDF 或图片文件。\n可勾选「包含子文件夹」后重试。")
                return
            self._set_files(sources, base_dir=fdir)

        def clear_files(self) -> None:
            self.files = []
            self.infos.clear()
            self.base_dir = None
            self._sync_output_path()
            self._refresh_tree()
            self.var_status.set("请选择要合并的 PDF / 图片文件或文件夹")

        def remove_selected(self) -> None:
            sel = sorted((int(i) for i in self.tree.selection()), reverse=True)
            for i in sel:
                if 0 <= i < len(self.files):
                    self.files.pop(i)
            self._refresh_tree()
            self._log("已移除 %d 个文件" % len(sel))

        def move_one(self, delta: int) -> None:
            """把选中项上移或下移一格，用于精确排出报销材料的顺序。"""
            sel = sorted(int(i) for i in self.tree.selection())
            if not sel:
                return
            order = sel if delta < 0 else list(reversed(sel))
            moved = []
            for i in order:
                j = i + delta
                if 0 <= j < len(self.files):
                    self.files[i], self.files[j] = self.files[j], self.files[i]
                    moved.append(j)
                else:
                    moved.append(i)
            self._refresh_tree()
            self.tree.selection_set([str(i) for i in sorted(moved)])

        def move_selected(self, direction: int) -> None:
            sel = sorted(int(i) for i in self.tree.selection())
            if not sel:
                return
            if direction < 0:
                for i in sel:
                    if i > 0:
                        self.files.insert(i - 1, self.files.pop(i))
            else:
                for i in reversed(sel):
                    if i < len(self.files) - 1:
                        self.files.insert(i + 1, self.files.pop(i))
            self._refresh_tree()
            self.tree.selection_set([str(i) for i in sel])

        def pick_output(self) -> None:
            initial = Path(self.var_output.get().strip() or "发票合并.pdf")
            start = str(initial.parent) if initial.parent.is_dir() else self._dialog_dir()
            path = filedialog.asksaveasfilename(
                title="保存合并结果",
                defaultextension=".pdf",
                initialfile=initial.name,
                initialdir=start,
                filetypes=[("PDF 文件", "*.pdf")],
            )
            if path:
                self._auto_output = ""   # 手动选过，之后换材料不再自动改
                self.var_output.set(path)
                self._remember_dir(path)

        # ---------- 分析 ----------
        def _current_sort(self) -> str:
            combo = getattr(self, "combo_sort", None)
            if combo is None:
                return SORT_NATURAL
            i = combo.current()
            return SORT_ORDER[max(0, min(i, len(SORT_ORDER) - 1))]

        def _start_analysis(self) -> None:
            files = list(self.files)
            opts = self._collect_options()      # Tk 变量只在主线程读取

            def work() -> None:
                for f in files:
                    si = analyze_source(f, opts)
                    self.msg_q.put(("analyzed", (f, si)))
                self.msg_q.put(("analysis_done", None))

            threading.Thread(target=work, daemon=True).start()

        # ---------- 合并 ----------
        def _collect_options(self) -> Options:
            try:
                allowance = float(self.var_allowance.get().strip() or DEFAULT_ALLOWANCE_PER_DAY)
            except ValueError:
                allowance = DEFAULT_ALLOWANCE_PER_DAY
            try:
                trip_days = int(float(self.var_trip_days.get().strip() or "0"))
            except ValueError:
                trip_days = 0
            return Options(
                size_mode=self.var_size.get(),
                sort_mode=self._current_sort(),
                auto_rotate=self.var_autorot.get(),
                fix_clipping=self.var_fixclip.get(),
                recursive=self.var_recursive.get(),
                output=Path(self.var_output.get()).expanduser() if self.var_output.get().strip() else None,
                write_report=self.var_report.get(),
                organize=self.var_organize.get(),
                band_merge=self.var_band.get(),
                scan_output=self.var_scan.get(),
                summarize=self.var_summary.get(),
                allowance_per_day=max(0.0, allowance),
                trip_days=max(0, trip_days),
                input_folder=self.base_dir,
            )

        def start_merge(self) -> None:
            if self.worker and self.worker.is_alive():
                return
            if not self.files:
                messagebox.showinfo("还没有文件", "请先选择要合并的 PDF / 图片文件或文件夹。")
                return
            opts = self._collect_options()
            # 界面上的顺序就是最终输出顺序。用户可能用「上移 / 下移」手动调过，
            # 这里不能再排一次，否则手动调整会被冲掉。
            files = list(self.files)
            self.stop_flag.clear()
            self.last_report = None
            self.btn_run.configure(state="disabled")
            self.btn_stop.configure(state="normal")
            self.btn_open.configure(state="disabled")
            self.progress.configure(value=0, maximum=100)
            self._log("=" * 40)
            self._log("开始合并 %d 个文件" % len(files))

            def work() -> None:
                try:
                    rep = merge_pdfs(
                        files, opts,
                        log=lambda m: self.msg_q.put(("log", m)),
                        progress=lambda a, b: self.msg_q.put(("progress", (a, b))),
                        should_stop=self.stop_flag.is_set,
                    )
                    self.msg_q.put(("done", rep))
                except Exception as exc:
                    self.msg_q.put(("crash", "%s: %s" % (exc.__class__.__name__, exc)
                                    + "\n" + traceback.format_exc()))

            self.worker = threading.Thread(target=work, daemon=True)
            self.worker.start()

        def cancel_merge(self) -> None:
            self.stop_flag.set()
            self._log("已请求取消，正在收尾…")
            self.btn_stop.configure(state="disabled")

        def reveal_output(self) -> None:
            if self.last_report and self.last_report.output:
                subprocess.run(["open", "-R", str(self.last_report.output)], check=False)

        def _open_in_preview(self) -> None:
            if self.last_report and self.last_report.output:
                subprocess.run(["open", str(self.last_report.output)], check=False)

        def print_output(self) -> None:
            """弹出打印对话框：选打印机、填份数，然后送打印。"""
            if not (self.last_report and self.last_report.output):
                return
            # 避免重复点按弹出多个对话框
            if self._print_dialog is not None and self._print_dialog.winfo_exists():
                self._print_dialog.lift()
                self._print_dialog.focus_force()
                return
            printers = list_printers()
            if not printers:
                if messagebox.askyesno(
                    "没有可用的打印机",
                    "系统里没有检测到打印机。\n\n"
                    "可以到「系统设置 → 打印机与扫描仪」添加后再打印。\n\n"
                    "要现在用预览程序打开这份 PDF 手动打印吗？",
                ):
                    self._open_in_preview()
                return

            dlg = tk.Toplevel(self.root)
            dlg.title("打印合并结果")
            dlg.transient(self.root)
            dlg.resizable(False, False)
            self._print_dialog = dlg
            body = ttk.Frame(dlg, padding=16)
            body.pack(fill="both", expand=True)

            default_idx = next((i for i, (_n, d) in enumerate(printers) if d), 0)
            labels = ["%s%s" % (n, "（默认）" if d else "") for n, d in printers]

            ttk.Label(body, text="打印机：").grid(row=0, column=0, sticky="w")
            combo = ttk.Combobox(body, state="readonly", width=34, values=labels)
            combo.current(default_idx)
            combo.grid(row=0, column=1, sticky="w", padx=(8, 0))

            ttk.Label(body, text="份数：").grid(row=1, column=0, sticky="w", pady=(10, 0))
            var_copies = tk.StringVar(value="1")
            ttk.Spinbox(body, from_=1, to=99, width=6,
                        textvariable=var_copies).grid(row=1, column=1, sticky="w",
                                                      padx=(8, 0), pady=(10, 0))

            info = ttk.Label(body, text="文件：%s" % self.last_report.output.name,
                             foreground="#666666")
            info.grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))

            def close_dialog() -> None:
                self._print_dialog = None
                try:
                    dlg.destroy()
                except Exception:
                    pass

            def do_print() -> None:
                idx = combo.current()
                if idx < 0:                     # 没选中任何项时退回默认打印机
                    idx = default_idx
                name = printers[idx][0]
                try:
                    copies = max(1, int(var_copies.get()))
                except Exception:
                    copies = 1
                close_dialog()
                ok, msg = print_pdf(self.last_report.output, name, copies)
                if ok:
                    self._log("已送打印 → %s（%d 份）：%s" % (name, copies, msg))
                    messagebox.showinfo(
                        "已提交打印任务",
                        "已送到「%s」，共 %d 份。\n\n"
                        "如果长时间没出纸，请确认打印机已开机、联机、有纸。"
                        % (name, copies))
                else:
                    messagebox.showerror("打印失败", msg)

            btns = ttk.Frame(body)
            btns.grid(row=3, column=0, columnspan=2, sticky="e", pady=(16, 0))
            ttk.Button(btns, text="打印", command=do_print).pack(side="left")
            ttk.Button(btns, text="取消", command=close_dialog).pack(side="left", padx=(8, 0))
            dlg.protocol("WM_DELETE_WINDOW", close_dialog)
            dlg.grab_set()

        # ---------- 消息泵 ----------
        def _pump(self) -> None:
            try:
                while True:
                    kind, payload = self.msg_q.get_nowait()
                    if kind == "log":
                        self._log(str(payload))
                    elif kind == "progress":
                        done, total = payload  # type: ignore[misc]
                        self.progress.configure(maximum=max(1, total), value=done)
                        self.var_status.set("处理中 %d / %d" % (done, total))
                    elif kind == "analyzed":
                        f, si = payload  # type: ignore[misc]
                        self.infos[f] = si
                        self._refresh_tree()
                    elif kind == "analysis_done":
                        self._apply_organize()
                    elif kind == "done":
                        self._on_done(payload)  # type: ignore[arg-type]
                    elif kind == "crash":
                        self._log("发生未预期的错误：\n" + str(payload))
                        messagebox.showerror("出错了", str(payload).splitlines()[0])
                        self.btn_run.configure(state="normal")
                        self.btn_stop.configure(state="disabled")
            except queue.Empty:
                pass
            self.root.after(120, self._pump)

        def _on_done(self, rep: MergeReport) -> None:
            self.last_report = rep
            self.btn_run.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            self.progress.configure(value=self.progress["maximum"])
            if rep.ok:
                self.btn_open.configure(state="normal")
                self.btn_print.configure(state="normal")
                self.var_status.set("完成：%d 页 -> %s" % (rep.written_pages, rep.output.name))
                self._log("完成：%s" % rep.output)
                summary_text = ""
                if rep.reimbursement is not None:
                    for line in summary_console_lines(rep.reimbursement):
                        if line.strip():
                            self._log(line)
                    summary_text = "\n".join(summary_console_lines(rep.reimbursement)).strip()
                if rep.skipped:
                    self._log("跳过 %d 项，详见报告" % len(rep.skipped))
                detail = "输出：%s\n页数：%d\n大小：%s\n耗时：%.1f 秒" % (
                    rep.output, rep.written_pages, human_size(rep.output_size), rep.elapsed)
                if summary_text:
                    detail += "\n\n" + summary_text
                if rep.skipped:
                    detail += "\n\n跳过 %d 项：\n" % len(rep.skipped)
                    for where, why in rep.skipped[:6]:
                        detail += "  · %s：%s\n" % (where, why)
                    if len(rep.skipped) > 6:
                        detail += "  …（详见报告文件）\n"
                messagebox.showinfo("合并完成", detail)
            else:
                self.var_status.set("失败：%s" % rep.error)
                messagebox.showerror("合并失败", rep.error or "未知错误")

        def _log(self, msg: str) -> None:
            self.txt.configure(state="normal")
            self.txt.insert("end", str(msg) + "\n")
            self.txt.see("end")
            self.txt.configure(state="disabled")

    try:
        root = tk.Tk()
    except Exception as exc:  # pragma: no cover
        print("无法启动图形界面：%s" % exc, file=sys.stderr)
        print("可改用命令行模式，例如：python invoice_merge.py --folder ./发票", file=sys.stderr)
        return None

    try:
        root.tk.call("tk", "scaling", 1.0)
    except Exception:
        pass
    app = App(root)
    return root, app


def run_gui() -> int:
    """打开图形界面。

    优先使用 PySide6 版界面（gui_qt.py）；没装 PySide6 或启动失败时，
    自动退回内置的 Tkinter 版，保证功能始终可用。
    """
    try:
        import gui_qt
    except Exception:
        pass
    else:
        try:
            return int(gui_qt.run())
        except Exception as exc:  # pragma: no cover
            print("PySide6 界面启动失败，改用内置界面：%s" % exc, file=sys.stderr)

    built = _build_gui()
    if built is None:
        return 1
    root, _app = built
    root.mainloop()
    return 0


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def _setup_stdio() -> None:
    """Windows 下管道输出默认走本地编码（中文系统是 GBK），统一成 UTF-8，
    免得调用方（agent）按 UTF-8 读到乱码。macOS / Linux 上本来就已是 UTF-8，无感。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return run_gui()
    return run_cli(args)


if __name__ == "__main__":
    _setup_stdio()
    raise SystemExit(main())
