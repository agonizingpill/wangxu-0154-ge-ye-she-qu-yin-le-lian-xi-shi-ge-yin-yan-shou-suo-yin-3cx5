"""把题目中的整晚排练故事在一次性临时库上完整走一遍并自检。

运行：``python3 -m app rehearsal-demo``
覆盖：场号登记与覆盖度名额裁决、四台琴谱架同场同词版次一致、停发后重试
不改版次、新场次用原版、晚到撤回后版次照旧而报告消失、480 次查询 p95≤8ms。
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app import seed
from domain import change, generation, report, rehearsal as rh
from runtime import dispatch, storage
from runtime.errors import BusinessError


def run_demo():
    checks = []

    def check(name, condition, detail=None):
        checks.append({"name": name, "ok": bool(condition), "detail": detail})
        if not condition:
            raise AssertionError(f"story check failed: {name} :: {detail}")

    with TemporaryDirectory(prefix="rehearsal-story-") as directory:
        db = Path(directory) / "story.sqlite3"
        seed(db)
        story = json.loads(rh.STORY_FIXTURE.read_text(encoding="utf-8"))
        night = story["night"]

        with storage.transaction(db) as conn:
            # 新版索引代际与父代同游标，包含已验收的 report9（quiet cello）。
            built = generation.build_generation(
                conn, {"generation": "next", "parent": "base", "through": 1}, "admin"
            )
            check("new-generation-ready", built["generation"] == "next", built)

            loaded = rh.load_story(conn, {}, "operator")
            plan = loaded["plan"]
            check("quota-filled", loaded["allocation"]["applied_count"] == 2, loaded["allocation"])
            check("promised-east-farewell-kept",
                  plan["selected"][0] == "east-farewell-1", plan["selected"])
            check("second-slot-covers-west-hall",
                  plan["selected"][1] == "west-farewell", plan["selected"])
            check("coverage-2-halls-1-piece",
                  (plan["halls"], plan["pieces"]) == (2, 1),
                  {"halls": plan["halls"], "pieces": plan["pieces"]})
            check("waste-duplicate-excluded-from-frontier",
                  all("east-farewell-2" not in p["selected"] for p in plan["pareto"]),
                  plan["pareto"])

            # 开排：已分配的 A/C 钉在新版；未分配的 B 开排时钉原版。
            rh.start_rehearsal(conn, {"night": night, "session": "east-farewell-1"}, "operator")
            rh.start_rehearsal(conn, {"night": night, "session": "west-farewell"}, "operator")
            started_b = rh.start_rehearsal(
                conn, {"night": night, "session": "east-jasmine"}, "operator"
            )
            check("unplanned-session-uses-original",
                  started_b["resolved_generation"] == "base", started_b["resolved_generation"])

            # 同一场排练、同样两个词、四台琴谱架（不同 visitor/stand）。
            consistency = {}
            for session, expected in (("east-farewell-1", "next"), ("west-farewell", "next"),
                                       ("east-jasmine", "base")):
                versions, report_sets = [], []
                for stand in range(1, 5):
                    answer = rh.search_by_session(
                        conn,
                        {"night": night, "session": session,
                         "query": story["query"], "visitor": f"stand-{stand}"},
                    )
                    versions.append(answer["generation"])
                    report_sets.append([doc["report"] for doc in answer["documents"]])
                consistency[session] = {"versions": versions, "reports": report_sets}
                check(f"four-stands-same-version:{session}",
                      versions == [expected] * 4, versions)
                check(f"four-stands-same-documents:{session}",
                      all(items == report_sets[0] for items in report_sets), report_sets)
                check(f"report-visible-before-withdrawal:{session}",
                      "report9" in report_sets[0], report_sets[0])

            latency = rh.latency_workload(
                conn, night=night, stands_per_session=4, query=story["query"]
            )
            check("workload-is-120x4", latency["queries"] == 480, latency["queries"])
            check("p95-under-8ms", latency["within_limit"],
                  {"p95_ms": latency["p95_ms"], "max_ms": latency["max_ms"]})

            # 排练中途停发试用名额。
            stopped = rh.stop_issuance(conn, {"night": night}, "admin")
            check("night-stopped", stopped["state"] == "stopped", stopped["state"])

            # 已开排场次断线后重试（同一连接内幂等再开 + 版次不变）。
            retry_start = rh.start_rehearsal(
                conn, {"night": night, "session": "east-farewell-1"}, "operator"
            )
            check("retry-start-keeps-pin",
                  retry_start["retried"] is True
                  and retry_start["resolved_generation"] == "next", retry_start)

            # 停发后才新开排的场次一律原版（116 个填充场次编号 R001..R116）。
            new_session = rh.start_rehearsal(
                conn, {"night": night, "session": "R116"}, "operator"
            )
            check("new-session-after-stop-uses-original",
                  new_session["resolved_generation"] == "base",
                  new_session["resolved_generation"])

            # 停发后再申请新试用名额被拒。
            try:
                rh.allocate(conn, {
                    "night": night,
                    "selections": [{"session": "east-farewell-2", "generation": "next"}],
                }, "admin")
                check("post-stop-allocation-rejected", False)
            except BusinessError as error:
                check("post-stop-allocation-rejected", error.code == "trial_stopped",
                      error.payload())

        # 以下请求每次都走完整 dispatch（新开 SQLite 连接），模拟琴谱架断线重连。
        def search_over_wire(session, stand):
            return dispatch.invoke(
                "search-reports",
                {"query": story["query"], "session": session, "visitor": stand},
                "viewer", db,
            )

        before_b = search_over_wire("east-jasmine", "stand-2")
        before_a = search_over_wire("east-farewell-1", "stand-1")
        check("post-stop-retry-version-a", before_a["generation"] == "next", before_a["generation"])
        check("post-stop-retry-version-b", before_b["generation"] == "base", before_b["generation"])
        check("still-finds-report-before-late-withdrawal",
              any(doc["report"] == "report9" for doc in before_b["documents"]),
              before_b["documents"])

        # 验收员晚到的撤回记录在停发之后才送达：撤回 + remove 事件。
        with storage.transaction(db) as conn:
            withdrawn = report.withdraw_report(
                conn, {"report": "report9", "revision": 1}, "admin"
            )
            check("withdrawal-revision-2", withdrawn["revision"] == 2, withdrawn)
            erased = change.append_change(conn, {
                "change": "erase-late", "report": "report9",
                "revision": 2, "action": "remove",
            }, "operator")
            check("late-remove-event-recorded", erased["change"] == "erase-late", erased)

        # 同一琴谱架、原场号再查：版次照旧，报告已不在结果中。
        after_b = search_over_wire("east-jasmine", "stand-2")
        after_a = search_over_wire("east-farewell-1", "stand-1")
        check("late-withdrawal-version-holds-b", after_b["generation"] == "base",
              after_b["generation"])
        check("late-withdrawal-report-gone-b",
              after_b["reason"] == "no_current_report" and after_b["documents"] == [],
              after_b)
        check("late-withdrawal-version-holds-a", after_a["generation"] == "next",
              after_a["generation"])
        check("late-withdrawal-report-gone-a",
              after_a["reason"] == "no_current_report" and after_a["documents"] == [],
              after_a)

        with storage.transaction(db, write=False) as conn:
            night_row = rh.get_night(conn, night)
            pin_a = rh.get_rehearsal(conn, night, "east-farewell-1")
            pin_b = rh.get_rehearsal(conn, night, "east-jasmine")
        check("durable-pins-survive-reconnect",
              night_row["state"] == "stopped"
              and pin_a["generation"] == "next" and pin_b["generation"] == "base",
              {"night": night_row["state"], "a": pin_a["generation"], "b": pin_b["generation"]})

    return {
        "ok": all(item["ok"] for item in checks),
        "check_count": len(checks),
        "checks": checks,
        "allocation_answer": {
            "promised": "east-farewell-1 东馆《送别》第一场（照旧试用新版）",
            "second_slot": "west-farewell 西馆《送别》",
            "coverage": {"halls": 2, "pieces": 1,
                        "halls_covered": ["东馆", "西馆"],
                        "pieces_covered": ["送别"]},
            "alternative_if_piece_breadth_first": {
                "session": "east-jasmine 东馆《茉莉花》", "halls": 1, "pieces": 2},
            "unused": "east-farewell-2 东馆另一场《送别》（不增加馆或曲目，浪费名额）",
        },
        "latency": latency,
        "final_queries": {"east-jasmine/stand-2": after_b,
                          "east-farewell-1/stand-1": after_a},
    }
