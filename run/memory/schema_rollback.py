"""Prepare one offline memory DB for a rollback from the additive v5 schema."""

import argparse
from pathlib import Path

from run.memory import prepare_memory_v4


def main():
    parser = argparse.ArgumentParser(description="框架已停机时，将指定记忆库准备为旧代码可打开的 v4")
    parser.add_argument("database", type=Path, help="现有 memory.sqlite3 的路径")
    parser.add_argument("--offline", action="store_true", required=True, help="确认所有框架进程已停止访问该库")
    args = parser.parse_args()
    backup = prepare_memory_v4(args.database)
    print(f"记忆库已准备为 v4；回退前备份：{backup}")


if __name__ == "__main__":
    main()
