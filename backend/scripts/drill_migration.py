#!/usr/bin/env python3
"""观测时间迁移本地演练入口。

用法（在 backend/ 目录下）：

    .venv/bin/python scripts/drill_migration.py
    python3 scripts/drill_migration.py                 # 仅依赖标准库 + app 种子数据
    python3 scripts/drill_migration.py --db /tmp/drill.db --report /tmp/report.json
    python3 scripts/drill_migration.py --keep         # 不重置已有演练库

脚本会：
1. 在指定 SQLite 库（默认 backend/var/drill_migration.db）执行完整场景演练；
2. 打印中文演练报告（每一步观察 + 逐项 PASS/FAIL + 场景结论）；
3. 把机器可读报告写到 JSON（默认 backend/var/drill_report.json）；
4. 全部断言通过时退出码 0，否则退出码 1。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from app.temporal.drill import run_drill, write_report_json  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="观测时间精度升级 · 数据迁移演练")
    parser.add_argument(
        "--db", default=str(BACKEND_DIR / "var" / "drill_migration.db"),
        help="演练 SQLite 数据库路径（默认 backend/var/drill_migration.db）")
    parser.add_argument(
        "--report", default=str(BACKEND_DIR / "var" / "drill_report.json"),
        help="机器可读 JSON 报告输出路径（默认 backend/var/drill_report.json）")
    parser.add_argument("--keep", action="store_true",
                        help="保留并复用已有演练库（默认每次重置，保证可重复）")
    parser.add_argument("--no-json", action="store_true", help="不写 JSON 报告")
    args = parser.parse_args()

    report = run_drill(args.db, reset=not args.keep)
    print(report.render_text())

    if not args.no_json:
        report_path = write_report_json(report, args.report)
        print(f"\n机器可读报告已写入：{report_path}")

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
