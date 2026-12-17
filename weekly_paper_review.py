"""紙上執行週檢討（獨立執行版）。

worker 會在每週 PAPER_REVIEW_WEEKDAY（預設週一，台北時間）的每日
報告時段自動以 Telegram 發送同一份檢討；本腳本供在 Railway
Console 或本機手動產出（只印出，不發送）。
"""
import sqlite3
import sys
from datetime import datetime, timezone

from db_path import resolve_db_path
from paper_exec import init_paper, build_weekly_review


def main():
    db, _source = resolve_db_path()
    conn = sqlite3.connect(db, timeout=30)
    init_paper(conn)
    print(build_weekly_review(conn, datetime.now(timezone.utc)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
