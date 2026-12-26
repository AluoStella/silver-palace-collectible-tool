# -*- coding: utf-8 -*-
"""查点位（命令行）：按点位ID或关键词查看某个位置的收集物、当前状态和判定依据。
用法：白银之城收集状态工具.exe --query EG1001
      白银之城收集状态工具.exe --query 坊间流言
（开发时：python app/query.py EG1001；图形界面「设置 → 高级工具 → 点位查询」是同一套逻辑。）
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import lookup  # noqa: E402


def main():
    q = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    if not q:
        print("用法: 白银之城收集状态工具.exe --query <点位ID或关键词>  例如 EG1001 / RM0504 / 坊间流言")
        return
    total, res = lookup.search(q, limit=25)
    if not res:
        print("没找到：%s" % q)
        return
    if total > 25:
        print("匹配 %d 个点（只列前 25 个，请用更精确的关键词或点位ID）：" % total)
    for r in res:
        print("=" * 60)
        print(lookup.format_result(r))


if __name__ == "__main__":
    main()
