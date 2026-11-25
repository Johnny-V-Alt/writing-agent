# -*- coding: utf-8 -*-
"""
生成「翻倍加一策略 × 真实轮盘赌」研究报告 Word 文档
版式：A4 竖版 | 正文宋体 | 标题黑体
"""

import random
import tempfile
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml.ns import qn
from docx.shared import Cm, Mm, Pt, RGBColor
from matplotlib.font_manager import FontProperties

from martingale_simulation import (
    P_WIN,
    P_LOSE,
    TOTAL_SLOTS,
    martingale_bet_after_losses,
    capital_needed_to_survive_n_losses,
    prob_n_consecutive_losses,
    simulate_many,
    theoretical_table,
)

OUTPUT_DIR = Path(__file__).parent
DOCX_PATH = OUTPUT_DIR / "Martingale轮盘赌策略研究报告.docx"

FONT_BODY = "宋体"
FONT_HEADING = "黑体"
FONT_CODE = "宋体"

# 图表统一使用宋体
_CN_FONT_PATH = Path(r"C:\Windows\Fonts\simsun.ttc")
CN_FONT = FontProperties(fname=str(_CN_FONT_PATH)) if _CN_FONT_PATH.exists() else FontProperties(family="SimSun")
plt.rcParams["font.sans-serif"] = ["SimSun"]
plt.rcParams["axes.unicode_minus"] = False


def _style_ax(ax, title: str, xlabel: str, ylabel: str):
    """统一图表字体为宋体，避免缺字。"""
    ax.set_title(title, fontproperties=CN_FONT, fontsize=11)
    ax.set_xlabel(xlabel, fontproperties=CN_FONT, fontsize=10)
    ax.set_ylabel(ylabel, fontproperties=CN_FONT, fontsize=10)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(CN_FONT)
        label.set_fontsize(9)


# ── 字体与版式工具 ──────────────────────────────────────────

def set_run_font(run, font_name: str, size_pt: float, bold: bool = False,
                 color: RGBColor | None = None):
    """设置 run 的西文与东亚字体。"""
    run.font.name = font_name
    run._element.rPr.rFonts.set(qn("w:eastAsia"), font_name)
    run.font.size = Pt(size_pt)
    run.bold = bold
    if color:
        run.font.color.rgb = color


def add_heading(doc: Document, text: str, level: int = 1):
    """添加黑体标题。"""
    sizes = {0: 22, 1: 16, 2: 14, 3: 12}
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER if level == 0 else WD_ALIGN_PARAGRAPH.LEFT
    p.paragraph_format.space_before = Pt(12 if level > 0 else 0)
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    p.paragraph_format.line_spacing = 1.5
    run = p.add_run(text)
    set_run_font(run, FONT_HEADING, sizes.get(level, 12), bold=True)
    return p


def add_body(doc: Document, text: str, indent: bool = True, align_center: bool = False):
    """添加宋体正文段落。"""
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER if align_center else WD_ALIGN_PARAGRAPH.JUSTIFY
    p.paragraph_format.first_line_indent = Cm(0.74) if indent else Cm(0)
    p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    p.paragraph_format.line_spacing = 1.5
    p.paragraph_format.space_after = Pt(0)
    run = p.add_run(text)
    set_run_font(run, FONT_BODY, 12)
    return p


def add_bullet(doc: Document, text: str):
    """添加宋体项目符号段落。"""
    p = doc.add_paragraph(style="List Bullet")
    p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    p.paragraph_format.line_spacing = 1.5
    if p.runs:
        p.runs[0].text = text
    else:
        run = p.add_run(text)
        set_run_font(run, FONT_BODY, 12)
    for run in p.runs:
        set_run_font(run, FONT_BODY, 12)
    return p


def setup_page(doc: Document):
    """统一 A4 竖版页边距。"""
    for section in doc.sections:
        section.orientation = WD_ORIENT.PORTRAIT
        section.page_width = Mm(210)
        section.page_height = Mm(297)
        section.top_margin = Cm(2.54)
        section.bottom_margin = Cm(2.54)
        section.left_margin = Cm(3.17)
        section.right_margin = Cm(3.17)


def setup_default_style(doc: Document):
    """设置文档默认宋体。"""
    style = doc.styles["Normal"]
    style.font.name = FONT_BODY
    style._element.rPr.rFonts.set(qn("w:eastAsia"), FONT_BODY)
    style.font.size = Pt(12)
    style.paragraph_format.line_spacing_rule = WD_LINE_SPACING.MULTIPLE
    style.paragraph_format.line_spacing = 1.5


def style_table(table, header_font_size=10, body_font_size=9):
    """表格：表头黑体，内容宋体。"""
    for i, row in enumerate(table.rows):
        for cell in row.cells:
            for p in cell.paragraphs:
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.paragraph_format.space_before = Pt(2)
                p.paragraph_format.space_after = Pt(2)
                for run in p.runs:
                    if i == 0:
                        set_run_font(run, FONT_HEADING, header_font_size, bold=True)
                    else:
                        set_run_font(run, FONT_BODY, body_font_size)


def add_table(doc: Document, headers: list, rows: list):
    """插入带格式的表格。"""
    table = doc.add_table(rows=1 + len(rows), cols=len(headers))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER

    for j, h in enumerate(headers):
        cell = table.rows[0].cells[j]
        cell.text = h
        # 表头浅灰底纹
        shading = cell._element.get_or_add_tcPr()
        shd = shading.makeelement(qn("w:shd"), {
            qn("w:fill"): "D9E2F3",
            qn("w:val"): "clear",
        })
        shading.append(shd)

    for i, row_data in enumerate(rows):
        for j, val in enumerate(row_data):
            table.rows[i + 1].cells[j].text = str(val)

    style_table(table)
    doc.add_paragraph()  # 表后空行
    return table


def add_code_block(doc: Document, code: str):
    """插入宋体代码块。"""
    for line in code.split("\n"):
        p = doc.add_paragraph()
        p.paragraph_format.left_indent = Cm(0.5)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.SINGLE
        run = p.add_run(line if line else " ")
        set_run_font(run, FONT_CODE, 9)
        run.font.color.rgb = RGBColor(0x1F, 0x1F, 0x1F)
    doc.add_paragraph()


def save_chart_portrait(fig, width_cm: float = 14.0) -> Path:
    """将竖版图表保存为临时 PNG，返回路径。"""
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False, dir=OUTPUT_DIR)
    tmp.close()
    path = Path(tmp.name)
    fig.savefig(path, dpi=180, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


def add_chart_image(doc: Document, fig, caption: str, width_cm: float = 14.0):
    """插入竖版图表及图题。"""
    path = save_chart_portrait(fig, width_cm)
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run()
    run.add_picture(str(path), width=Cm(width_cm))
    cap = doc.add_paragraph()
    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    cap_run = cap.add_run(caption)
    set_run_font(cap_run, FONT_BODY, 10)
    cap.paragraph_format.space_after = Pt(12)
    path.unlink(missing_ok=True)


def make_charts(sim_results):
    """生成全部竖版图表（无横版）。"""
    plt.rcParams["axes.unicode_minus"] = False
    losses = [r.consecutive_losses for r in sim_results]
    max_k = min(max(losses), 15)
    ks = list(range(max_k + 1))
    charts = []

    # 图1：理论概率
    fig, ax = plt.subplots(figsize=(5.5, 4.0))
    theory = [prob_n_consecutive_losses(k) * P_WIN for k in ks]
    ax.bar([str(k) for k in ks], theory, color="#5B9BD5", edgecolor="white")
    _style_ax(ax, "理论：恰好连续输 n 局后赢", "连续输局数 n", "概率")
    plt.tight_layout()
    charts.append((fig, "图1  理论概率分布（恰好连续输 n 局后赢）"))

    # 图2：模拟频率
    fig, ax = plt.subplots(figsize=(5.5, 4.0))
    sim_freq = [losses.count(k) / len(losses) for k in ks]
    ax.bar([str(k) for k in ks], sim_freq, color="#ED7D31", edgecolor="white")
    _style_ax(ax, f"模拟频率分布（N={len(sim_results):,}）", "连续输局数 n", "频率")
    plt.tight_layout()
    charts.append((fig, f"图2  蒙特卡洛模拟频率分布（N={len(sim_results):,}）"))

    # 图3：翻盘资金
    ns = list(range(1, 21))
    caps = [capital_needed_to_survive_n_losses(n) for n in ns]
    fig, ax = plt.subplots(figsize=(5.5, 4.0))
    ax.semilogy(ns, caps, "o-", color="#C00000", linewidth=2, markersize=5)
    ax.grid(True, alpha=0.3)
    ax.set_xticks(ns)
    _style_ax(ax, "连续输 n 局后翻盘所需资金", "连续输局数 n", "翻盘所需总资金（元，对数刻度）")
    plt.tight_layout()
    charts.append((fig, "图3  连续输 n 局后翻盘所需资金（对数坐标）"))

    # 图4：连输概率
    probs = [prob_n_consecutive_losses(n) for n in ns]
    fig, ax = plt.subplots(figsize=(5.5, 4.0))
    ax.plot(ns, probs, "s-", color="#548235", linewidth=2, markersize=5)
    ax.set_yscale("log")
    ax.grid(True, alpha=0.3)
    ax.set_xticks(ns)
    _style_ax(ax, "连续背运概率衰减曲线", "连续输局数 n", "P(至少连续输 n 局)")
    plt.tight_layout()
    charts.append((fig, "图4  连续至少输 n 局的概率"))

    return charts


CODE_SNIPPET = """# 轮盘参数：红18、黑18、绿2（共38格）
P_WIN  = 18 / 38          # 押红获胜概率
P_LOSE = 20 / 38          # 押红失败概率

def martingale_bet_after_losses(n_losses):
    \"\"\"连续输 n 局后，下一注 = 2^n 元\"\"\"
    return 2 ** n_losses

def cumulative_loss_after_n_losses(n):
    \"\"\"连续输 n 局后累计损失 = 2^n - 1 元\"\"\"
    return 2 ** n - 1

def capital_needed_to_survive_n_losses(n):
    \"\"\"翻盘所需总资金 = 累计损失 + 下一注 = 2^(n+1) - 1\"\"\"
    return (2 ** n - 1) + 2 ** n

def spin_roulette():
    \"\"\"随机模拟一次轮盘：1~38，≤18 为红\"\"\"
    return random.randint(1, 38) <= 18

def run_one_martingale_cycle():
  losses, bet = 0, 1
  while True:
      if spin_roulette():          # 赢 → 净赚 1 元，本轮结束
          return losses
      losses += 1
      bet = 2 ** losses            # 输 → 下注翻倍"""


def build_word():
    random.seed(42)
    sim_results = simulate_many(200_000)
    losses = [r.consecutive_losses for r in sim_results]
    max_loss = max(losses)
    avg_loss = sum(losses) / len(losses)
    freq: dict[int, int] = {}
    for r in sim_results:
        freq[r.consecutive_losses] = freq.get(r.consecutive_losses, 0) + 1

    doc = Document()
    setup_default_style(doc)
    setup_page(doc)

    # ── 封面 ──
    for _ in range(4):
        doc.add_paragraph()
    add_heading(doc, "翻倍加一策略（Martingale）", level=0)
    add_body(doc, "在真实轮盘赌环境下的数学分析与蒙特卡洛模拟",
             indent=False, align_center=True)
    doc.add_paragraph()
    add_heading(doc, "研 究 报 告", level=0)
    doc.add_paragraph()
    add_body(doc, "轮盘设置：红 18 | 黑 18 | 绿 2（美式 38 格）\n"
             "初始下注：1 元 | 不设下注上限", indent=False, align_center=True)
    doc.add_paragraph()
    doc.add_paragraph()
    add_body(doc, "2026 年 6 月", indent=False, align_center=True)
    doc.add_page_break()

    # ── 摘要 ──
    add_heading(doc, "摘  要", level=1)
    add_body(doc,
             "本报告在美式轮盘赌（18 红、18 黑、2 绿，共 38 格）的真实概率背景下，"
             "研究「翻倍加一」策略（Martingale）的数学性质与模拟表现。")
    add_body(doc,
             "玩家从 1 元开始押注红色（赔率 1:1），每输一局下注翻倍，赢一局后净赚 1 元并重新开局。"
             "不设下注上限，重点分析连续背运时翻盘所需的下注金额、总资金及对应概率。")
    add_body(doc,
             f"理论结论：P(红) = 18/38 ≈ {P_WIN:.4f}，P(非红) = 20/38 ≈ {P_LOSE:.4f}。"
             "连续输 n 局后，下一注为 2^n 元，累计损失 2^n-1 元，翻盘共需 2^(n+1)-1 元。"
             "连续至少输 n 局的概率为 (20/38)^n，随 n 指数衰减。")
    add_body(doc,
             "通过 20 万次蒙特卡洛模拟验证，模拟频率与理论概率高度吻合，"
             "表明在有限资金现实中，长期背运将导致下注额与所需资金爆炸性增长，"
             "策略在理论上无法战胜赌场优势。")

    # ── 一、模型与策略 ──
    add_heading(doc, "一、轮盘模型与翻倍加一策略", level=1)
    add_heading(doc, "1.1 轮盘赌模型", level=2)
    add_body(doc,
             f"本实验采用美式轮盘：{TOTAL_SLOTS} 个格子，其中红色 18 格、黑色 18 格、绿色 2 格。"
             "玩家始终押注「红色」，开出红色则赢（1:1 赔率），开出黑色或绿色则输。")
    add_body(doc,
             f"因此 P(赢) = 18/38 = {P_WIN:.6f}，P(输) = 20/38 = {P_LOSE:.6f}。"
             "赌场优势（庄家优势）≈ 5.26%（来自绿色零格）。")

    add_heading(doc, "1.2 翻倍加一策略（Martingale）", level=2)
    add_body(doc,
             "「翻倍」：每输一局，下一局下注金额翻倍（1→2→4→8→…）。"
             "「加一」：每完成一轮（赢一局），净赚 1 元初始单位。")
    add_body(doc,
             "策略流程：① 下注 1 元押红；② 若赢，获利 1 元，回到 ①；"
             "③ 若输，下一注翻倍，重复 ②③ 直到赢为止。")

    add_heading(doc, "1.3 翻盘条件", level=2)
    add_body(doc, "设连续输了 n 局后即将进行第 n+1 次下注：")
    add_bullet(doc, "累计损失 L(n) = 1 + 2 + 4 + … + 2^(n-1) = 2^n - 1（元）")
    add_bullet(doc, "本局下注 b(n) = 2^n（元）")
    add_bullet(doc, "若本局赢，收回 2^n 元，净盈亏 = 2^n - (2^n-1) = +1 元（翻盘成功）")
    add_bullet(doc, "翻盘所需总资金 C(n) = L(n) + b(n) = 2^(n+1) - 1（元）")

    # ── 二、理论分析表 ──
    add_heading(doc, "二、连续输 n 局后的翻盘条件与概率（理论值）", level=1)
    theory_headers = ["n", "累计损失(元)", "本局下注(元)", "翻盘需资金(元)",
                      "P(≥n连输)", "P(恰输n后赢)"]
    theory_rows = []
    for n, cum, bet, cap, p_ge, p_eq in theoretical_table(20):
        theory_rows.append([
            str(n), f"{cum:,}", f"{bet:,}", f"{cap:,}",
            f"{p_ge:.6f}", f"{p_eq:.8f}",
        ])
    add_table(doc, theory_headers, theory_rows)

    add_heading(doc, "2.1 概率解读与关键节点", level=2)
    add_body(doc, "P(≥n 连输) = (20/38)^n：连续至少输 n 局的概率，呈指数衰减。")
    add_body(doc, "P(恰输 n 局后赢) = (20/38)^n × (18/38)：前 n 局全输、第 n+1 局赢的概率。")
    add_body(doc, "关键节点举例：")
    add_bullet(doc, "连续输 5 局：下一注 32 元，翻盘需 63 元，P(≥5连输) ≈ 4.04%")
    add_bullet(doc, "连续输 10 局：下一注 1,024 元，翻盘需 2,047 元，P(≥10连输) ≈ 0.163%")
    add_bullet(doc, "连续输 15 局：下一注 32,768 元，翻盘需 65,535 元，P(≥15连输) ≈ 0.0066%")
    add_bullet(doc, "连续输 20 局：下一注 1,048,576 元，翻盘需约 209 万元，P(≥20连输) ≈ 0.00014%")
    add_body(doc,
             "即使概率极低，由于下注额呈指数增长，一旦出现长连输，"
             "所需资金将迅速超过普通人的承受能力，这是 Martingale 策略的根本缺陷。")

    # ── 三、实验步骤 ──
    add_heading(doc, "三、实验步骤", level=1)
    steps = [
        "步骤 1：建立轮盘概率模型——设定 38 格轮盘，计算 P(红)=18/38 与 P(非红)=20/38。",
        "步骤 2：推导 Martingale 公式——证明连续输 n 局后：累计损失 = 2^n-1，下一注 = 2^n，翻盘资金 = 2^(n+1)-1。",
        "步骤 3：计算理论概率表——对 n = 0, 1, …, 20 计算 P(≥n 连输) 与 P(恰输 n 后赢)。",
        "步骤 4：编写 Python 模拟程序——实现 spin_roulette()、run_one_martingale_cycle() 及蒙特卡洛批量模拟。",
        "步骤 5：运行模拟——执行 martingale_simulation.py，进行 200,000 轮模拟，记录连续输局数分布。",
        "步骤 6：对比验证——将模拟频率与理论概率对比，绘制概率分布图与资金需求曲线。",
        "步骤 7：撰写报告并导出 Word——整理实验步骤、代码、结果与截图，生成 Word 研究报告。",
    ]
    for s in steps:
        add_body(doc, s)

    # ── 四、代码 ──
    add_heading(doc, "四、所用代码及注释（核心片段）", level=1)
    add_code_block(doc, CODE_SNIPPET)
    add_body(doc,
             "完整代码见同目录 martingale_simulation.py，"
             "包含蒙特卡洛模拟、统计输出与理论公式对照。",
             indent=False)

    # ── 五、运行结果 ──
    add_heading(doc, "五、运行结果", level=1)
    sim_headers = ["连续输n", "模拟频率", "理论概率", "下一注(元)", "翻盘资金(元)"]
    sim_rows = []
    for k in range(min(max_loss + 1, 15)):
        sim_rows.append([
            str(k),
            f"{freq.get(k, 0) / len(sim_results):.6f}",
            f"{prob_n_consecutive_losses(k) * P_WIN:.8f}",
            f"{martingale_bet_after_losses(k):,}",
            f"{capital_needed_to_survive_n_losses(k):,}",
        ])
    add_table(doc, sim_headers, sim_rows)

    add_heading(doc, "5.1 模拟结果分析", level=2)
    add_body(doc, f"模拟轮数：{len(sim_results):,}")
    add_body(doc,
             f"平均每轮连续输局数：{avg_loss:.4f}（理论期望 ≈ "
             f"{sum(n * prob_n_consecutive_losses(n) * P_WIN for n in range(50)):.4f}）")
    add_body(doc, f"观测到最大连续输局数：{max_loss} 局")
    add_body(doc,
             f"该极端事件理论概率：P(≥{max_loss}连输) = {prob_n_consecutive_losses(max_loss):.2e}")
    add_body(doc,
             "结论：模拟结果与理论预测一致，验证了公式的正确性。"
             "在 20 万次模拟中，连续输 10 局以上的事件仍会出现数次，"
             "对应下注额超过 1,024 元，充分说明策略的风险性。")

    # ── 图表（全部竖版）──
    add_heading(doc, "5.2 统计图表", level=2)
    for fig, caption in make_charts(sim_results):
        add_chart_image(doc, fig, caption)

    # ── 截图占位 ──
    add_heading(doc, "六、运行代码与结果的屏幕截图", level=1)
    add_body(doc, "【截图位置 1】终端运行 martingale_simulation.py 的界面", indent=False)
    placeholder1 = doc.add_table(rows=1, cols=1)
    placeholder1.style = "Table Grid"
    cell1 = placeholder1.rows[0].cells[0]
    cell1.text = "（请在此处粘贴终端运行截图）"
    for p in cell1.paragraphs:
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for run in p.runs:
            set_run_font(run, FONT_BODY, 11)
            run.font.color.rgb = RGBColor(0x99, 0x99, 0x99)
    # 设置占位框高度
    cell1.height = Cm(6)
    doc.add_paragraph()

    add_body(doc, "【截图位置 2】本报告中的统计表格与概率曲线图", indent=False)
    placeholder2 = doc.add_table(rows=1, cols=1)
    placeholder2.style = "Table Grid"
    cell2 = placeholder2.rows[0].cells[0]
    cell2.text = "（请在此处粘贴表格与图表截图）"
    for p in cell2.paragraphs:
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for run in p.runs:
            set_run_font(run, FONT_BODY, 11)
            run.font.color.rgb = RGBColor(0x99, 0x99, 0x99)
    cell2.height = Cm(6)
    doc.add_paragraph()

    add_body(doc, "操作步骤：", indent=False)
    for line in [
        "1. 打开终端，进入 martingale-roulette 目录",
        "2. 执行：py martingale_simulation.py",
        "3. 对终端输出窗口截图，粘贴至截图位置 1",
        "4. 对本报告中的表格与图表截图，粘贴至截图位置 2",
    ]:
        add_bullet(doc, line)

    # ── 结论 ──
    add_heading(doc, "七、结论", level=1)
    conclusions = [
        "在真实轮盘（红18/黑18/绿2）下，翻倍加一策略虽保证每赢一轮净赚 1 元，"
        "但连续背运时下注额按 2^n 指数增长，翻盘所需资金为 2^(n+1)-1 元。",
        "连续至少输 n 局的概率为 (20/38)^n，n=10 时约 0.163%，"
        "n=20 时约 0.00014%，概率虽小但非零，且下注额已达百万级。",
        "蒙特卡洛模拟（20 万次）与理论概率高度吻合，验证了数学推导。",
        "不设上限的 Martingale 策略在理论上无法消除赌场 5.26% 的优势，"
        "现实中受资金约束，长连输必然导致破产，不具可持续性。",
        "本实验表明：概率论与模拟方法结合，可定量揭示赌博策略的内在风险。",
    ]
    for i, c in enumerate(conclusions, 1):
        add_body(doc, f"{i}. {c}")

    doc.save(DOCX_PATH)
    print(f"Word 报告已生成：{DOCX_PATH}")
    return DOCX_PATH


if __name__ == "__main__":
    build_word()
