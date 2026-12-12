"""Compare two benchmark runs without changing the gold answer key."""
from collections import Counter
import json
from math import ceil
from pathlib import Path
from statistics import median
import sys

from .corpus import BOOKS, CASES, HOLDOUT

FORMATS = {
    "电子 PDF": ["algebra.pdf", "physics.pdf", "answer.pdf", "hold.pdf"],
    "扫描 PDF": ["scan.pdf"],
    "照片": ["camera.jpg"],
    "混合 PDF": ["mixed.pdf"],
    "双栏 PDF": ["columns.pdf"],
    "分开排印的上标 PDF": ["raised.pdf"],
    "DOCX 表格与程序": ["lab.docx"],
    "纯文本": ["notes.txt", "other/notes.txt", "conflict.txt"],
    "Markdown": ["algorithms.md", "decoy.md", "reserve.md"],
    "长文档全文": ["long.txt"],
}
SYMBOLS = {
    "notes.txt": ["x¹"], "other/notes.txt": ["x⁻¹", "x ≠ 0"],
    "physics.pdf": ["+12 mV", "-12 mV", "-12 V", "not allowed", "are allowed"],
    "lab.docx": ["red\t-25 mA", "blue\t+25 mA", "x > 0"], "decoy.md": ["x < 0"],
    "algorithms.md": ["(lo + hi) // 2"], "mixed.pdf": ["18 mV"],
    "reserve.md": ["y⁻²"], "hold.pdf": ["-17 K", "+17 K"],
    "raised.pdf": ["x⁻¹", "x¹"],
}


def read(path, key):
    return json.loads((path / (key + ".json")).read_text())


def rate(num, den):
    return f"{num}/{den}" if den else "—"


def metrics(rows):
    positive = [r for r in rows if r["expected"]]
    negative = [r for r in rows if not r["expected"]]
    matches = [m for r in rows for m in r["matches"]]
    relevant = sum(len(r["expected"]) for r in positive)
    ranks = [rate(sum(len(set(r["expected"]) & {m["location"] for m in r["matches"][:k]})
                      for r in positive), relevant) for k in (3, 5)]
    # Repeated delivery of a page does not increase relevant evidence.
    hits = sum(len({m["location"] for m in r["matches"] if m["correct"]}) for r in rows)
    return [rate(sum(bool(r["matches"]) and r["matches"][0]["correct"] for r in positive), len(positive)),
            *ranks, rate(sum(r["context"] for r in positive), len(positive)),
            rate(sum(bool(r["matches"]) for r in negative), len(negative)),
            rate(hits, len(matches)), rate(sum(m["citation"] for m in matches), len(matches)),
            rate(sum(m["original"] for m in matches), len(matches))]


def compare(old, new):
    books = [read(path, "pages") for path in (old, new)]
    assert set(BOOKS) == set(books[0]) == set(books[1]) == {b for bs in FORMATS.values() for b in bs}
    assert all(books[0][k]["sha256"] == books[1][k]["sha256"] for k in BOOKS)
    sets = [read(path, "development") + read(path, "reserve") for path in (old, new)]
    for rows in sets:
        assert [(r["kind"], r["query"], r["expected"]) for r in rows] == [
            (kind, query, expected) for kind, query, _, expected, _ in CASES + HOLDOUT]
    print("| 类别 | 版本 | 首条正确 | 召回@3 | 召回@5 | 必要上下文 | 无答案误报 | 去重相关片段 | 引用定位 | 原件回读 |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for group in [*dict.fromkeys(r["kind"] for r in sets[0]), "合计"]:
        for label, rows in zip(["前", "后"], sets):
            selected = [r for r in rows if group == "合计" or r["kind"] == group]
            print("| " + " | ".join([group, label, *metrics(selected)]) + " |")
    print("\n| 格式 | 前后全文一致 | 前后关键符号错误 | 前后 OCR 次数 | 前后入库秒数 |")
    print("|---|---|---|---|---|")
    for kind, keys in [*FORMATS.items(), ("合计", list(BOOKS))]:
        scores, errors, calls, times = [], [], [], []
        for report in books:
            pages = [p for k in keys for p in report[k]["pages"]]
            scores.append(rate(sum(p["exact"] for p in pages), len(pages)))
            mistakes = [token not in "\n".join(p["text"] for p in report[k]["pages"])
                        for k in keys for token in SYMBOLS.get(k, [])]
            errors.append(rate(sum(mistakes), len(mistakes)))
            calls.append(str(sum(report[k]["summary"]["usage"]["initial_calls"] for k in keys)))
            times.append(f"{sum(report[k]['elapsed'] for k in keys):.2f}")
        print("| " + kind + " | " + " | ".join(" → ".join(pair) for pair in (scores, errors, calls, times)) + " |")
    for path, rows in zip([old, new], sets):
        print(f"\n**{path.name}**")
        for cold in (True, False):
            times = sorted(t * 1000 for row in rows for t, built in zip(row["times"], row["builds"]) if built == cold)
            if times:
                print(f"\n{'建索引' if cold else '复用索引'} {len(times)} 次，中位 {median(times):.1f} ms，"
                      f"P95 {times[ceil(len(times) * .95) - 1]:.1f} ms。")
        usage = read(path, "resources")
        scale = 1024 ** 2 if usage["platform"] == "darwin" else 1024
        print(f"\n总耗时 {usage['elapsed']:.2f} s，主进程和子进程 CPU 分别为 {usage['cpu_s']:.2f} s、"
              f"{usage['child_cpu_s']:.2f} s，峰值 RSS 分别为 {usage['maxrss']/scale:.1f}、"
              f"{usage['child_maxrss']/scale:.1f} MiB。")
    print("\n**仍失败的搜索**")
    errors = 0
    for i, row in enumerate(sets[1]):
        if (not row["context"] or Counter(row["expected"]) != Counter(m["location"] for m in row["matches"])):
            print(f"\n- 第 {i+1} 条 {row['query']}，期望 {row['expected']}，实际 {[m['location'] for m in row['matches']]}")
            errors += 1
    if not errors:
        print("\n按预标页段与上下文检查，未发现未通过的搜索。")


if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]))
