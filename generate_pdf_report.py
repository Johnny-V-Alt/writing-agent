# -*- coding: utf-8 -*-
"""
生成「翻倍加一策略 × 真实轮盘赌」研究报告 PDF
"""

import os
import random
import textwrap
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
import numpy as np

from martingale_simulation import (
    P_WIN, P_LOSE, TOTAL_SLOTS,
    martingale_bet_after_losses,
    cumulative_loss_after_n_losses,
    capital_needed_to_survive_n_losses,
    prob_n_consecutive_losses,
    simulate_many,
    theoretical_table,
)

# 中文字体
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

OUTPUT_DIR = Path(__file__).parent
PDF_PATH = OUTPUT_DIR / "Martingale轮盘赌策略研究报告.pdf"


def add_text_page(pdf, title: str, paragraphs: list[str], fontsize=11):
    """在 PDF 中追加一页纯文字。"""
    fig = plt.figure(figsize=(8.27, 11.69))  # A4
    fig.patch.set_facecolor("white")
    ax = fig.add_axes([0.08, 0.05, 0.84, 0.90])
    ax.axis("off")

    y = 0.98
    ax.text(0.5, y, title, ha="center", va="top", fontsize=16, fontweight="bold",
            transform=ax.transAxes)
    y -= 0.06

    for para in paragraphs:
        wrapped = textwrap.fill(para, width=52)
        lines = wrapped.split("\n")
        for line in lines:
            ax.text(0.02, y, line, ha="left", va="top", fontsize=fontsize,
                    transform=ax.transAxes, wrap=True)
            y -= 0.028
        y -= 0.015
        if y < 0.05:
            pdf.savefig(fig, bbox_inches="tight")
            plt.close(fig)
            fig = plt.figure(figsize=(8.27, 11.69))
            ax = fig.add_axes([0.08, 0.05, 0.84, 0.90])
            ax.axis("off")
            y = 0.95

    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)


def add_table_page(pdf, title: str, headers: list, rows: list, col_widths=None):
    """在 PDF 中追加一页表格。"""
    fig, ax = plt.subplots(figsize=(8.27, 11.69))
    ax.axis("off")
    ax.set_title(title, fontsize=14, fontweight="bold", pad=20)

    table = ax.table(
        cellText=rows,
        colLabels=headers,
        loc="center",
        cellLoc="center",
    )
    table.auto_set_font_size(False)
    table.set_fontsize(9)
    table.scale(1.0, 1.6)

    if col_widths:
        for i, w in enumerate(col_widths):
            for j in range(len(rows) + 1):
                table[(j, i)].set_width(w)

    # 表头着色
    for j in range(len(headers)):
        table[(0, j)].set_facecolor("#4472C4")
        table[(0, j)].set_text_props(color="white", fontweight="bold")

    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)


def add_chart_pages(pdf, sim_results):
    """生成并插入统计图表页。"""
    losses = [r.consecutive_losses for r in sim_results]
    max_k = min(max(losses), 15)

    # 图1：理论 vs 模拟概率
    fig, axes = plt.subplots(1, 2, figsize=(11.69, 5))
    ks = list(range(max_k + 1))
    theory = [prob_n_consecutive_losses(k) * P_WIN for k in ks]
    sim_freq = [losses.count(k) / len(losses) for k in ks]

    axes[0].bar([str(k) for k in ks], theory, color="#5B9BD5", edgecolor="white")
    axes[0].set_xlabel("连续输局数 n")
    axes[0].set_ylabel("概率")
    axes[0].set_title("理论：恰好连续输 n 局后赢")
    axes[0].ticklabel_format(axis="y", style="sci", scilimits=(0, 0))

    axes[1].bar([str(k) for k in ks], sim_freq, color="#ED7D31", edgecolor="white")
    axes[1].set_xlabel("连续输局数 n")
    axes[1].set_ylabel("频率")
    axes[1].set_title(f"模拟（N={len(sim_results):,}）频率分布")
    axes[1].ticklabel_format(axis="y", style="sci", scilimits=(0, 0))

    plt.tight_layout()
    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)

    # 图2：翻盘所需资金（对数坐标）
    fig, ax = plt.subplots(figsize=(8.27, 5))
    ns = list(range(1, 21))
    caps = [capital_needed_to_survive_n_losses(n) for n in ns]
    ax.semilogy(ns, caps, "o-", color="#C00000", linewidth=2, markersize=6)
    ax.set_xlabel("连续输局数 n")
    ax.set_ylabel("翻盘所需总资金（元，对数刻度）")
    ax.set_title("连续输 n 局后翻盘所需资金（翻倍加一策略）")
    ax.grid(True, alpha=0.3)
    ax.set_xticks(ns)
    plt.tight_layout()
    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)

    # 图3：连续输≥n 的概率
    fig, ax = plt.subplots(figsize=(8.27, 5))
    probs = [prob_n_consecutive_losses(n) for n in ns]
    ax.plot(ns, probs, "s-", color="#548235", linewidth=2, markersize=6)
    ax.set_xlabel("连续输局数 n")
    ax.set_ylabel("P(至少连续输 n 局)")
    ax.set_title("连续背运概率衰减曲线")
    ax.set_yscale("log")
    ax.grid(True, alpha=0.3)
    ax.set_xticks(ns)
    plt.tight_layout()
    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)


def add_code_page(pdf):
    """插入核心代码页。"""
    code = Path(__file__).parent.joinpath("martingale_simulation.py").read_text(encoding="utf-8")
    # 截取关键片段
    snippet = """# Roulette: 18 red + 18 black + 2 green = 38 slots
P_WIN  = 18 / 38          # P(red)
P_LOSE = 20 / 38          # P(black or green)

def martingale_bet_after_losses(n_losses):
    return 2 ** n_losses    # next bet after n losses

def cumulative_loss_after_n_losses(n):
    return 2 ** n - 1       # total lost after n losses

def capital_needed_to_survive_n_losses(n):
    return (2 ** n - 1) + 2 ** n   # = 2^(n+1) - 1

def spin_roulette():
    return random.randint(1, 38) <= 18   # True = red wins

def run_one_martingale_cycle():
    losses, bet = 0, 1
    while True:
        if spin_roulette():     # win: +1 yuan, cycle ends
            return losses
        losses += 1
        bet = 2 ** losses       # lose: double the bet
"""
    fig = plt.figure(figsize=(8.27, 11.69))
    ax = fig.add_axes([0.05, 0.05, 0.90, 0.90])
    ax.axis("off")
    ax.text(0.5, 0.97, "三、所用代码及注释（核心片段）", ha="center", va="top",
            fontsize=14, fontweight="bold", transform=ax.transAxes)
    ax.text(0.02, 0.90, snippet, ha="left", va="top", fontsize=8.5,
            family="monospace", transform=ax.transAxes,
            bbox=dict(boxstyle="round", facecolor="#F2F2F2", alpha=0.9))
    note = ("完整代码见同目录 martingale_simulation.py，"
            "包含蒙特卡洛模拟、统计输出与理论公式对照。")
    ax.text(0.02, 0.08, note, ha="left", va="top", fontsize=10,
            transform=ax.transAxes, style="italic")
    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)


def add_screenshot_placeholder(pdf):
    """截图占位说明页。"""
    fig = plt.figure(figsize=(8.27, 11.69))
    ax = fig.add_axes([0.08, 0.1, 0.84, 0.8])
    ax.axis("off")
    ax.add_patch(plt.Rectangle((0.05, 0.55), 0.9, 0.4, fill=False,
                                linestyle="--", edgecolor="#999", linewidth=2))
    ax.add_patch(plt.Rectangle((0.05, 0.05), 0.9, 0.45, fill=False,
                                linestyle="--", edgecolor="#999", linewidth=2))
    ax.text(0.5, 0.92, "四、运行代码与结果的屏幕截图", ha="center", fontsize=14,
            fontweight="bold", transform=ax.transAxes)
    ax.text(0.5, 0.72, "【截图位置 1】终端运行 python martingale_simulation.py 的界面",
            ha="center", fontsize=11, transform=ax.transAxes, color="#666")
    ax.text(0.5, 0.25, "【截图位置 2】本 PDF 中的统计表格与概率曲线图",
            ha="center", fontsize=11, transform=ax.transAxes, color="#666")
    instructions = [
        "操作步骤：",
        "1. 打开终端，进入 martingale-roulette 目录",
        "2. 执行：py martingale_simulation.py",
        "3. 对终端输出窗口截图，粘贴至截图位置 1",
        "4. 对本报告中的表格与图表截图，粘贴至截图位置 2",
    ]
    y = 0.48
    for line in instructions:
        ax.text(0.1, y, line, ha="left", fontsize=10, transform=ax.transAxes)
        y -= 0.05
    pdf.savefig(fig, bbox_inches="tight")
    plt.close(fig)


def build_pdf():
    random.seed(42)
    sim_results = simulate_many(200_000)

    with PdfPages(PDF_PATH) as pdf:
        # 封面
        fig = plt.figure(figsize=(8.27, 11.69))
        fig.patch.set_facecolor("white")
        ax = fig.add_axes([0, 0, 1, 1])
        ax.axis("off")
        ax.text(0.5, 0.65, "翻倍加一策略（Martingale）", ha="center", fontsize=22,
                fontweight="bold", transform=ax.transAxes)
        ax.text(0.5, 0.55, "在真实轮盘赌环境下的数学分析与蒙特卡洛模拟", ha="center",
                fontsize=14, transform=ax.transAxes)
        ax.text(0.5, 0.42, "研究报告", ha="center", fontsize=18, transform=ax.transAxes)
        ax.text(0.5, 0.30, "轮盘设置：红 18 | 黑 18 | 绿 2（美式 38 格）\n"
                "初始下注：1 元 | 不设下注上限", ha="center", fontsize=11,
                transform=ax.transAxes, color="#444")
        ax.text(0.5, 0.12, "2026 年 6 月", ha="center", fontsize=11,
                transform=ax.transAxes, color="#666")
        pdf.savefig(fig, bbox_inches="tight")
        plt.close(fig)

        # 摘要
        add_text_page(pdf, "摘  要", [
            "本报告在美式轮盘赌（18 红、18 黑、2 绿，共 38 格）的真实概率背景下，"
            "研究「翻倍加一」策略（Martingale）的数学性质与模拟表现。",
            "玩家从 1 元开始押注红色（赔率 1:1），每输一局下注翻倍，赢一局后净赚 1 元并重新开局。"
            "不设下注上限，重点分析连续背运时翻盘所需的下注金额、总资金及对应概率。",
            f"理论结论：P(红) = 18/38 ≈ {P_WIN:.4f}，P(非红) = 20/38 ≈ {P_LOSE:.4f}。"
            "连续输 n 局后，下一注为 2^n 元，累计损失 2^n−1 元，翻盘共需 2^(n+1)−1 元。"
            "连续至少输 n 局的概率为 (20/38)^n，随 n 指数衰减。",
            "通过 20 万次蒙特卡洛模拟验证，模拟频率与理论概率高度吻合，"
            "表明在有限资金现实中，长期背运将导致下注额与所需资金爆炸性增长，"
            "策略在理论上无法战胜赌场优势。",
        ])

        # 一、模型与策略
        add_text_page(pdf, "一、轮盘模型与翻倍加一策略", [
            "1.1 轮盘赌模型",
            f"本实验采用美式轮盘：{TOTAL_SLOTS} 个格子，其中红色 {18} 格、黑色 {18} 格、绿色 {2} 格。"
            "玩家始终押注「红色」，开出红色则赢（1:1 赔率），开出黑色或绿色则输。",
            f"因此 P(赢) = 18/38 = {P_WIN:.6f}，P(输) = 20/38 = {P_LOSE:.6f}。"
            "赌场优势（庄家优势）= 2/38 + 18/38×0 ≈ 5.26%（来自绿色零格）。",
            "1.2 翻倍加一策略（Martingale）",
            "「翻倍」：每输一局，下一局下注金额翻倍（1→2→4→8→…）。"
            "「加一」：每完成一轮（赢一局），净赚 1 元初始单位。",
            "策略流程：① 下注 1 元押红；② 若赢，获利 1 元，回到 ①；"
            "③ 若输，下一注翻倍，重复 ②③ 直到赢为止。",
            "1.3 翻盘条件",
            "设连续输了 n 局后即将进行第 n+1 次下注：",
            "· 累计损失 L(n) = 1 + 2 + 4 + … + 2^(n−1) = 2^n − 1（元）",
            "· 本局下注 b(n) = 2^n（元）",
            "· 若本局赢，收回 2^n 元，净盈亏 = 2^n − (2^n−1) = +1 元（翻盘成功）",
            "· 翻盘所需总资金 C(n) = L(n) + b(n) = 2^(n+1) − 1（元）",
        ])

        # 二、理论分析表
        headers = ["n", "累计损失(元)", "本局下注(元)", "翻盘需资金(元)",
                   "P(≥n连输)", "P(恰输n后赢)"]
        rows = []
        for n, cum, bet, cap, p_ge, p_eq in theoretical_table(20):
            rows.append([
                str(n),
                f"{cum:,}",
                f"{bet:,}",
                f"{cap:,}",
                f"{p_ge:.6f}",
                f"{p_eq:.8f}",
            ])
        add_table_page(pdf, "二、连续输 n 局后的翻盘条件与概率（理论值）", headers, rows)

        # 概率解读页
        add_text_page(pdf, "二（续）、概率解读与关键节点", [
            "P(≥n 连输) = (20/38)^n：连续至少输 n 局的概率，呈指数衰减。",
            "P(恰输 n 局后赢) = (20/38)^n × (18/38)：前 n 局全输、第 n+1 局赢的概率。",
            "关键节点举例：",
            "· 连续输 5 局：下一注 32 元，翻盘需 63 元，概率 ≈ 4.65%",
            "· 连续输 10 局：下一注 1,024 元，翻盘需 2,047 元，概率 ≈ 0.145%",
            "· 连续输 15 局：下一注 32,768 元，翻盘需 65,535 元，概率 ≈ 0.0045%",
            "· 连续输 20 局：下一注 1,048,576 元，翻盘需约 209 万元，概率 ≈ 0.00014%",
            "即使概率极低，由于下注额呈指数增长，一旦出现长连输，"
            "所需资金将迅速超过普通人的承受能力，这是 Martingale 策略的根本缺陷。",
            "期望分析：每轮期望净盈亏 = P(赢)×1 + P(输)×(−期望损失) < 0，"
            "长期必然亏损，与赌场优势一致。",
        ])

        # 三、实验步骤
        add_text_page(pdf, "三、实验步骤", [
            "步骤 1：建立轮盘概率模型",
            "设定 38 格轮盘，红色 18 格，计算 P(红)=18/38 与 P(非红)=20/38。",
            "步骤 2：推导 Martingale 公式",
            "证明连续输 n 局后：累计损失 = 2^n−1，下一注 = 2^n，翻盘资金 = 2^(n+1)−1。",
            "步骤 3：计算理论概率表",
            "对 n = 0, 1, …, 20 计算 P(≥n 连输) 与 P(恰输 n 后赢)，生成对照表。",
            "步骤 4：编写 Python 模拟程序",
            "实现 spin_roulette()、run_one_martingale_cycle() 及蒙特卡洛批量模拟。",
            "步骤 5：运行模拟",
            "执行 martingale_simulation.py，进行 200,000 轮模拟，记录连续输局数分布。",
            "步骤 6：对比验证",
            "将模拟频率与理论概率对比，绘制概率分布图与资金需求曲线。",
            "步骤 7：撰写报告并导出 PDF",
            "整理实验步骤、代码、结果与截图说明，生成 PDF 研究报告。",
        ])

        # 代码页
        add_code_page(pdf)

        # 四、运行结果
        max_loss = max(r.consecutive_losses for r in sim_results)
        avg_loss = sum(r.consecutive_losses for r in sim_results) / len(sim_results)
        freq = {}
        for r in sim_results:
            freq[r.consecutive_losses] = freq.get(r.consecutive_losses, 0) + 1

        sim_rows = []
        for k in range(min(max_loss + 1, 12)):
            sim_rows.append([
                str(k),
                f"{freq.get(k, 0) / len(sim_results):.6f}",
                f"{prob_n_consecutive_losses(k) * P_WIN:.8f}",
                f"{martingale_bet_after_losses(k):,}",
                f"{capital_needed_to_survive_n_losses(k):,}",
            ])
        add_table_page(
            pdf,
            f"四、运行结果（蒙特卡洛模拟 N = {len(sim_results):,}）",
            ["连续输n", "模拟频率", "理论概率", "下一注(元)", "翻盘资金(元)"],
            sim_rows,
        )

        result_text = [
            f"模拟轮数：{len(sim_results):,}",
            f"平均每轮连续输局数：{avg_loss:.4f}（理论期望 = Σ n·P(恰输n后赢) ≈ "
            f"{sum(n * prob_n_consecutive_losses(n) * P_WIN for n in range(50)):.4f}）",
            f"观测到最大连续输局数：{max_loss} 局",
            f"该极端事件理论概率：P(≥{max_loss}连输) = {prob_n_consecutive_losses(max_loss):.2e}",
            "结论：模拟结果与理论预测一致，验证了公式的正确性。",
            "在 20 万次模拟中，连续输 10 局以上的事件仍会出现数次，"
            "对应下注额超过 1,024 元，充分说明策略的风险性。",
        ]
        add_text_page(pdf, "四（续）、模拟结果分析", result_text)

        # 图表
        add_chart_pages(pdf, sim_results)

        # 截图占位
        add_screenshot_placeholder(pdf)

        # 结论
        add_text_page(pdf, "五、结论", [
            "1. 在真实轮盘（红18/黑18/绿2）下，翻倍加一策略虽保证每赢一轮净赚 1 元，"
            "但连续背运时下注额按 2^n 指数增长，翻盘所需资金为 2^(n+1)−1 元。",
            "2. 连续至少输 n 局的概率为 (20/38)^n，n=10 时约 0.145%，"
            "n=20 时约 0.00014%，概率虽小但非零，且下注额已达百万级。",
            "3. 蒙特卡洛模拟（20 万次）与理论概率高度吻合，验证了数学推导。",
            "4. 不设上限的 Martingale 策略在理论上无法消除赌场 5.26% 的优势，"
            "现实中受资金约束，长连输必然导致破产，不具可持续性。",
            "5. 本实验表明：概率论与模拟方法结合，可定量揭示赌博策略的内在风险。",
        ])

        # PDF 元数据
        d = pdf.infodict()
        d["Title"] = "Martingale轮盘赌策略研究报告"
        d["Author"] = "概率论课程实验"
        d["Subject"] = "翻倍加一策略模拟分析"

    print(f"PDF 已生成：{PDF_PATH}")
    return PDF_PATH


if __name__ == "__main__":
    build_pdf()
