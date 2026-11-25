"""REC-01 崩溃窗口子进程：真实跑到指定阶段后立即退出，供父进程验证恢复。"""
from __future__ import annotations

import os
import sys
import time


def main() -> None:
    root = os.environ["NOVEL_DATA_ROOT"]
    book_id = os.environ["NOVEL_BOOK_ID"]
    request_id = os.environ["NOVEL_REQUEST_ID"]
    target = os.environ["CRASH_AT"]
    if target in ("after_commit", "memory_prepared", "revising"):
        # 这两个窗口存在时间过短，轮询可能错过；改用同一套进程内故障点定点退出
        os.environ["NOVEL_AGENT_FAULT_POINT"] = target
    sys.path.insert(0, os.getcwd())
    from app.config import AppContext
    from app.story.workflow import ChapterWorkflow

    ctx = AppContext(root)
    workflow = ChapterWorkflow(ctx)
    workflow.submit(book_id, request_id, "去码头找人，先别揭穿。")
    deadline = time.time() + 120
    seen = ""
    while time.time() < deadline:
        row = ctx.db.q1("SELECT job_id,state FROM jobs WHERE book_id=? AND request_id=?",
                        (book_id, request_id))
        if row is not None:
            seen = row["state"]
            if seen == target:
                print(f"CRASH_AT={target} job={row['job_id']}", flush=True)
                os._exit(9)
            if seen in ("DELIVERED", "NEEDS_CLARIFICATION", "PAUSED_RESOURCE",
                        "NEEDS_RECOVERY", "CANCELLED") and target != seen:
                # 作业已经走完/失败，目标窗口不可能再出现；快速失败而不是死等
                print(f"TERMINAL_EARLY last_state={seen}", flush=True)
                os._exit(2)
        time.sleep(0.005)
    print(f"TIMEOUT last_state={seen}", flush=True)
    os._exit(1)


if __name__ == "__main__":
    main()
