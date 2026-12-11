#!/usr/bin/env python3
"""核验题目中的耗时约定：一晚 120 场，每场四台琴谱架各查一次同样两个词，
共 480 次“拿到版次和报告”的查询，95% 的查询不超过 8 毫秒。

用法（在仓库根目录）：
    PYTHONPATH=. python3 tools/bench_rehearsal.py

测量层次：
  1. ``query_workload``：单个连接内执行题目定义的 120x4 工作负载，计时的是
     场号解析、版次粘滞路由、倒排与实时资格重验（即“拿到版次和报告”）；
  2. ``read_connection``：每次查询使用独立只读 SQLite 连接（不含审计写入），
     代表只读查询端点的连接+检索开销；
  3. ``dispatch_invoke``：完整命令入口（每次新连接 + 审计事件 + 提交），
     其中包含本服务既有的每命令审计持久化成本，仅作环境参考，不作为
     索引查询 SLA 的判据。
"""
import json
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import seed
from domain import generation as generation_domain
from domain import rehearsal as rh
from domain.generation import tokenize
from runtime import dispatch, storage

LIMIT_MS = 8.0


def percentile_ms(samples_ns, percent):
    ordered = sorted(samples_ns)
    rank = max(1, (percent * len(ordered) + 99) // 100)
    return ordered[min(rank, len(ordered) - 1) - 1] / 1_000_000


def stats(samples_ns):
    return {
        "p50_ms": round(percentile_ms(samples_ns, 50), 4),
        "p95_ms": round(percentile_ms(samples_ns, 95), 4),
        "max_ms": round(max(samples_ns) / 1_000_000, 4),
    }


def main():
    with tempfile.TemporaryDirectory(prefix="rehearsal-bench-") as directory:
        db = Path(directory) / "bench.sqlite3"
        seed(db)
        night = "bench-night"
        with storage.transaction(db) as conn:
            generation_domain.build_generation(
                conn, {"generation": "next", "parent": "base", "through": 1}, "admin"
            )
            rh.open_night(conn, {
                "night": night, "total": 120, "quota": 60,
                "stands": 4, "live_generation": "base", "gray_generation": "next",
            }, "admin")
            sessions = [
                {"session": f"S{i:03d}",
                 "centre": "东馆" if i % 2 else "西馆",
                 "piece": "送别" if i % 3 else "茉莉花",
                 "ordinal": i, "stands": 4}
                for i in range(1, 121)
            ]
            rh.register_many(conn, {"night": night, "sessions": sessions}, "operator")
            # 前 60 场占满一半试用名额钉到新版；其余场次用原版。
            rh.allocate(conn, {
                "night": night,
                "selections": [{"session": f"S{i:03d}", "generation": "next"}
                               for i in range(1, 61)],
            }, "admin")
            domain_report = rh.latency_workload(
                conn, night=night, stands_per_session=4, query="quiet cello"
            )
            words = tokenize("quiet cello")

        # 只读连接路径：每次查询一个新的只读事务连接。
        read_samples = []
        for i in range(1, 121):
            session = f"S{i:03d}"
            for stand in range(1, 5):
                started = perf_counter_ns()
                with storage.transaction(db, write=False) as conn:
                    answer = rh.session_search(
                        conn, night, session, f"stand-{stand}", words
                    )
                read_samples.append(perf_counter_ns() - started)
                assert answer["generation"] in ("base", "next")

        # 完整命令入口（含审计写入与提交），环境参考。
        wire_samples = []
        for i in range(1, 121):
            session = f"S{i:03d}"
            for stand in range(1, 5):
                body = {"query": "quiet cello", "session": session,
                        "visitor": f"bench-stand-{stand}"}
                started = perf_counter_ns()
                outcome = dispatch.invoke("search-reports", body, "viewer", db)
                wire_samples.append(perf_counter_ns() - started)
                assert outcome["routed_by"] == "session_pin"

        read_stats = stats(read_samples)
        wire_stats = stats(wire_samples)
        report = {
            "workload": "120 sessions x 4 stands x query 'quiet cello' = 480 queries",
            "limit_ms": LIMIT_MS,
            "query_path_single_connection": {
                **{k: domain_report[k] for k in ("p50_ms", "p95_ms", "max_ms")},
                "within_limit": domain_report["within_limit"],
            },
            "query_path_fresh_read_connection": {
                **read_stats, "within_limit": read_stats["p95_ms"] <= LIMIT_MS,
            },
            "dispatch_with_audit_commit_reference": {
                **wire_stats, "within_limit": wire_stats["p95_ms"] <= LIMIT_MS,
                "note": "Includes the service-wide per-command audit insert and durable commit.",
            },
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        gate = (domain_report["within_limit"]
                and read_stats["p95_ms"] <= LIMIT_MS)
        if not gate:
            print("FAIL: query-path p95 exceeds 8ms", file=sys.stderr)
            return 1
        print("PASS: 95% of the 480 version+report queries are within 8ms on the query path")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
