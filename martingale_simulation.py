# -*- coding: utf-8 -*-
"""
真实轮盘赌（红18、黑18、绿2）背景下「翻倍加一」策略蒙特卡洛模拟

策略说明（Martingale / 翻倍加一）：
  - 玩家始终押注「红色」，赔率 1:1
  - 初始下注 1 元；每输一局，下一局下注金额翻倍
  - 一旦赢一局，净赚 1 元并重新开始新一轮
  - 不设下注上限与资金上限（理论分析场景）

轮盘：美式 38 格（18 红 + 18 黑 + 2 绿）
  P(红) = 18/38，P(非红) = 20/38
"""

import random
from dataclasses import dataclass
from typing import List, Tuple

# ── 轮盘参数 ──────────────────────────────────────────────
RED_COUNT = 18
BLACK_COUNT = 18
GREEN_COUNT = 2
TOTAL_SLOTS = RED_COUNT + BLACK_COUNT + GREEN_COUNT  # 38

P_WIN = RED_COUNT / TOTAL_SLOTS       # 押红获胜概率
P_LOSE = 1 - P_WIN                    # 押红失败概率（黑或绿）


def spin_roulette() -> bool:
    """模拟一次轮盘旋转，返回 True 表示开出红色（玩家赢）。"""
    return random.randint(1, TOTAL_SLOTS) <= RED_COUNT


def martingale_bet_after_losses(n_losses: int) -> int:
    """
    连续输掉 n 局后，下一局应下注的金额（翻倍策略）。
    n_losses=0 时下注 1 元；每多输一局，下注翻倍。
    """
    return 2 ** n_losses


def cumulative_loss_after_n_losses(n: int) -> int:
    """连续输掉 n 局后，累计已损失的金额。"""
    if n == 0:
        return 0
    return 2 ** n - 1


def capital_needed_to_survive_n_losses(n: int) -> int:
    """
    连续输 n 局后仍能下注下一局所需的总资金。
    = 已累计损失 + 下一局下注额
    """
    return cumulative_loss_after_n_losses(n) + martingale_bet_after_losses(n)


def prob_n_consecutive_losses(n: int) -> float:
    """连续输掉 n 局的概率（几何分布）。"""
    return P_LOSE ** n


@dataclass
class SimulationResult:
    """单次完整 Martingale 周期（从 1 元开始直到赢一局）的结果。"""
    consecutive_losses: int   # 本周期连续输了几局
    total_wagered: int        # 本周期总下注额
    peak_bet: int             # 本周期最大单注
    capital_at_peak: int      # 达到最大单注前所需资金


def run_one_martingale_cycle() -> SimulationResult:
    """
    执行一轮 Martingale：从 1 元下注开始，直到赢一局为止。
    返回该轮的连续输局数、总下注额等信息。
    """
    losses = 0
    bet = 1
    total_wagered = 0
    peak_bet = 1
    capital_needed = 1

    while True:
        total_wagered += bet
        peak_bet = max(peak_bet, bet)
        capital_needed = max(capital_needed, capital_needed_to_survive_n_losses(losses))

        if spin_roulette():
            # 赢一局，净赚 1 元，本轮结束
            return SimulationResult(
                consecutive_losses=losses,
                total_wagered=total_wagered,
                peak_bet=peak_bet,
                capital_at_peak=capital_needed,
            )
        else:
            losses += 1
            bet = martingale_bet_after_losses(losses)


def simulate_many(n_cycles: int = 100_000) -> List[SimulationResult]:
    """重复 n_cycles 轮 Martingale，收集统计样本。"""
    return [run_one_martingale_cycle() for _ in range(n_cycles)]


def analyze_results(results: List[SimulationResult]) -> None:
    """打印模拟统计摘要。"""
    n = len(results)
    max_losses = max(r.consecutive_losses for r in results)
    avg_losses = sum(r.consecutive_losses for r in results) / n
    avg_wagered = sum(r.total_wagered for r in results) / n

    # 统计各连续输局数的频次
    freq = {}
    for r in results:
        freq[r.consecutive_losses] = freq.get(r.consecutive_losses, 0) + 1

    print("=" * 60)
    print("Martingale 策略蒙特卡洛模拟结果")
    print(f"模拟轮数: {n:,}  |  P(红)={P_WIN:.6f}  P(非红)={P_LOSE:.6f}")
    print("=" * 60)
    print(f"平均每轮连续输局数: {avg_losses:.4f}")
    print(f"平均每轮总下注额:   {avg_wagered:.2f} 元")
    print(f"观测到最大连续输局: {max_losses} 局")
    print()
    print(f"{'连续输n局':>10} {'模拟频率':>12} {'理论概率':>14} {'下一注(元)':>12} {'翻盘需资金(元)':>16}")
    print("-" * 68)

    for k in range(min(max_losses + 1, 20)):
        sim_freq = freq.get(k, 0) / n
        theory = prob_n_consecutive_losses(k) * P_WIN  # 恰好输k局后赢
        next_bet = martingale_bet_after_losses(k)
        capital = capital_needed_to_survive_n_losses(k)
        print(f"{k:>10} {sim_freq:>12.6f} {theory:>14.8f} {next_bet:>12,} {capital:>16,}")

    print()
    print("理论公式对照（连续输 n 局后翻盘）：")
    print(f"{'n':>4} {'累计损失':>14} {'下一注':>14} {'总需资金':>14} {'P(≥n连输)':>14}")
    print("-" * 64)
    for n_loss in range(1, 16):
        cum = cumulative_loss_after_n_losses(n_loss)
        nxt = martingale_bet_after_losses(n_loss)
        cap = capital_needed_to_survive_n_losses(n_loss)
        prob = prob_n_consecutive_losses(n_loss)
        print(f"{n_loss:>4} {cum:>14,} {nxt:>14,} {cap:>14,} {prob:>14.8f}")


def theoretical_table(max_n: int = 20) -> List[Tuple]:
    """生成理论分析表格，供报告引用。"""
    rows = []
    for n in range(max_n + 1):
        rows.append((
            n,
            cumulative_loss_after_n_losses(n),
            martingale_bet_after_losses(n),
            capital_needed_to_survive_n_losses(n),
            prob_n_consecutive_losses(n),
            prob_n_consecutive_losses(n) * P_WIN,
        ))
    return rows


if __name__ == "__main__":
    random.seed(42)
    print("【理论分析表】连续输 n 局后的翻盘条件\n")
    print(f"{'n':>3} {'累计损失':>12} {'本局下注':>12} {'翻盘需资金':>14} "
          f"{'P(连输≥n)':>12} {'P(恰输n后赢)':>14}")
    print("-" * 72)
    for row in theoretical_table(20):
        n, cum, bet, cap, p_ge, p_eq = row
        print(f"{n:>3} {cum:>12,} {bet:>12,} {cap:>14,} {p_ge:>12.6f} {p_eq:>14.8f}")

    print("\n")
    results = simulate_many(200_000)
    analyze_results(results)
