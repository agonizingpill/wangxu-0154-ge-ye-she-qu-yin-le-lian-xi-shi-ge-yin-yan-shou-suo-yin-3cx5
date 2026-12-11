"""排练场次灰度层回归：场号粘滞、名额裁决、停发与晚到撤回。"""
from domain.rehearsal import select_allocation
from domain.rehearsal_demo import run_demo
from tests.base import ScenarioCase

STORY_SESSIONS = [
    {"session": "east-farewell-1", "centre": "东馆", "piece": "送别",
     "ordinal": 1, "promised": True},
    {"session": "east-jasmine", "centre": "东馆", "piece": "茉莉花", "ordinal": 2},
    {"session": "west-farewell", "centre": "西馆", "piece": "送别", "ordinal": 3},
    {"session": "east-farewell-2", "centre": "东馆", "piece": "送别", "ordinal": 4},
]


class RehearsalRegistryTests(ScenarioCase):
    def test_register_record_and_role_boundary(self):
        response = self.call(
            "register-rehearsal", STORY_SESSIONS[0], role="operator"
        )
        self.assertEqual(response["session"], "east-farewell-1")
        self.assertEqual(response["centre"], "东馆")
        self.assertEqual(response["piece"], "送别")
        self.assertEqual(response["promised"], 1)

        recorded = self.call(
            "rehearsal-record",
            {"night": "tonight", "session": "east-farewell-1"},
            role="viewer",
        )
        self.assertTrue(recorded["found"])
        self.assertEqual(recorded["resolved_generation"], "base")

        self.rejected(
            409, "register-rehearsal", STORY_SESSIONS[0], role="operator", code="constraint"
        )
        self.rejected(
            403, "register-rehearsal", STORY_SESSIONS[1], role="viewer", code="forbidden"
        )
        self.rejected(
            400, "register-rehearsal",
            {"session": "x", "centre": "东馆"}, role="operator", code="invalid_input",
        )

    def test_bulk_registration_and_pagination(self):
        sessions = [
            {"session": f"L{i:03d}", "centre": "东馆" if i % 2 else "西馆",
             "piece": "送别" if i % 3 else "茉莉花"}
            for i in range(1, 121)
        ]
        response = self.call(
            "register-rehearsals", {"night": "load", "sessions": sessions},
            role="operator",
        )
        self.assertEqual(response["registered"], 120)
        page = self.call("rehearsal-list", {"night": "load"})
        self.assertEqual(page["count"], 100)
        self.assertEqual(page["total"], 120)
        self.assertTrue(page["truncated"])
        full = self.call("rehearsal-list", {"night": "load", "limit": 200})
        self.assertEqual(full["count"], 120)
        self.assertFalse(full["truncated"])

    def test_unknown_session_search_is_missing(self):
        self.rejected(
            404, "search-reports",
            {"query": "quiet cello", "session": "ghost"},
            role="viewer", code="missing_record",
        )


class AllocationPlanTests(ScenarioCase):
    def _register_story(self, night="story"):
        self.call(
            "open-rehearsal-night",
            {"night": night, "total": 120, "quota": 60,
             "stands": 4, "live_generation": "base", "gray_generation": "next"},
            role="admin",
        )
        self.call("register-rehearsals", {"night": night, "sessions": STORY_SESSIONS})

    def test_persisted_plan_prefers_halls_and_keeps_promise(self):
        self._register_story()
        plan = self.call(
            "plan-trial-allocation", {"night": "story", "quota": 2}, role="viewer"
        )
        self.assertEqual(plan["selected"], ["east-farewell-1", "west-farewell"])
        self.assertEqual(plan["recommended"], "west-farewell")
        self.assertEqual((plan["halls"], plan["pieces"]), (2, 1))
        self.assertEqual(plan["halls_covered"], ["东馆", "西馆"])
        self.assertEqual(plan["pieces_covered"], ["送别"])

        by_session = {item["session"]: item for item in plan["candidates"]}
        self.assertEqual(by_session["east-jasmine"]["adds_piece"], 1)
        self.assertEqual(by_session["east-jasmine"]["halls_after"], 1)
        self.assertEqual(by_session["east-jasmine"]["pieces_after"], 2)
        self.assertTrue(by_session["east-jasmine"]["admissible"])
        self.assertFalse(by_session["east-farewell-2"]["admissible"])
        self.assertEqual(by_session["east-farewell-2"]["adds_hall"], 0)
        self.assertEqual(by_session["east-farewell-2"]["adds_piece"], 0)
        frontier_sessions = {tuple(p["selected"]) for p in plan["pareto"]}
        self.assertIn(("east-farewell-1", "west-farewell"), frontier_sessions)
        self.assertIn(("east-farewell-1", "east-jasmine"), frontier_sessions)

    def test_inline_plan_can_prioritize_pieces(self):
        plan = self.call(
            "choose-trial-sessions",
            {"quota": 2, "priority": "pieces", "fixed": "east-farewell-1",
             "candidates": STORY_SESSIONS},
            role="viewer",
        )
        self.assertEqual(plan["selected"], ["east-farewell-1", "east-jasmine"])
        self.assertEqual((plan["halls"], plan["pieces"]), (1, 2))

    def test_pure_selector_is_deterministic(self):
        first = select_allocation(STORY_SESSIONS, quota=2)
        second = select_allocation([dict(item) for item in STORY_SESSIONS], quota=2)
        self.assertEqual(first["selected"], second["selected"])
        self.assertEqual(first["selected"][1], "west-farewell")

    def test_coverage_command_reports_applied_trials(self):
        self._register_story()
        self.call("build-generation",
                  {"generation": "next", "parent": "base", "through": 1}, role="admin")
        self.call("allocate-trial", {"night": "story", "plan": True}, role="admin")
        coverage = self.call("trial-coverage", {"night": "story"}, role="viewer")
        self.assertEqual(coverage["halls"], 2)
        self.assertEqual(coverage["pieces"], 1)
        self.assertEqual({item["session"] for item in coverage["trials"]},
                         {"east-farewell-1", "west-farewell"})


class SessionPinnedSearchTests(ScenarioCase):
    def _ready_world(self, night="story"):
        self.call("build-generation",
                  {"generation": "next", "parent": "base", "through": 1}, role="admin")
        self.call(
            "open-rehearsal-night",
            {"night": night, "total": 120, "quota": 60, "stands": 4,
             "live_generation": "base", "gray_generation": "next"},
            role="admin",
        )
        self.call("register-rehearsals", {"night": night, "sessions": STORY_SESSIONS})
        self.call("allocate-trial", {"night": night, "plan": True}, role="admin")
        for session in ("east-farewell-1", "west-farewell", "east-jasmine"):
            self.call("start-rehearsal", {"night": night, "session": session}, role="operator")

    def test_four_stands_same_session_same_version_and_documents(self):
        self._ready_world()
        for session, expected in (("east-farewell-1", "next"),
                                  ("west-farewell", "next"),
                                  ("east-jasmine", "base")):
            versions, docs = [], []
            for stand in range(1, 5):
                answer = self.call(
                    "search-reports",
                    {"query": "quiet cello", "session": session,
                     "visitor": f"stand-{stand}"},
                    role="viewer",
                )
                self.assertEqual(answer["generation"], expected)
                self.assertEqual(answer["routed_by"], "session_pin")
                versions.append(answer["generation"])
                docs.append([item["report"] for item in answer["documents"]])
            self.assertEqual(versions, [expected] * 4)
            self.assertTrue(all(items == docs[0] for items in docs))
            self.assertIn("report9", docs[0])

        # 专用别名命令与 stand 键同样走场号粘滞路由。
        alias = self.call(
            "rehearsal-search",
            {"night": "story", "session": "east-farewell-1",
             "stand_id": "stand-3", "query": "quiet cello"},
            role="viewer",
        )
        self.assertEqual(alias["generation"], "next")
        self.assertEqual(alias["stand"], "stand-3")

    def test_session_pin_overrides_gray_bucket_and_later_traffic_shift(self):
        self._ready_world()
        # 把 route-base 全量切到新版并改 revision；场号钉住的版次不受影响。
        self.call("shift-traffic", {
            "route": "route-base", "revision": 1,
            "live_generation": "base", "gray_generation": "next", "percent": 100,
        }, role="admin")
        pinned_base = self.call(
            "search-reports",
            {"query": "quiet cello", "session": "east-jasmine", "visitor": "visitor-7"},
            role="viewer",
        )
        self.assertEqual(pinned_base["generation"], "base")
        pinned_new = self.call(
            "search-reports",
            {"query": "quiet cello", "session": "east-farewell-1", "visitor": "visitor-99"},
            role="viewer",
        )
        self.assertEqual(pinned_new["generation"], "next")

    def test_running_pin_cannot_change_and_retry_is_stable(self):
        self._ready_world()
        self.rejected(
            409, "pin-rehearsal-version",
            {"night": "story", "session": "east-farewell-1", "generation": "base"},
            role="admin", code="version_pinned",
        )
        retry = self.call(
            "start-rehearsal", {"night": "story", "session": "east-farewell-1"},
            role="operator",
        )
        self.assertTrue(retry["retried"])
        self.assertEqual(retry["resolved_generation"], "next")
        again = self.call(
            "search-reports",
            {"query": "quiet cello", "session": "east-farewell-1", "visitor": "stand-1"},
            role="viewer",
        )
        self.assertEqual(again["generation"], "next")


class QuotaStopAndWithdrawalTests(ScenarioCase):
    def test_stop_freezes_new_grants_new_sessions_use_original(self):
        self.call("build-generation",
                  {"generation": "next", "parent": "base", "through": 1}, role="admin")
        self.call(
            "open-rehearsal-night",
            {"night": "story", "total": 120, "quota": 2,
             "live_generation": "base", "gray_generation": "next"},
            role="admin",
        )
        self.call("register-rehearsals", {"night": "story", "sessions": STORY_SESSIONS})
        self.call("allocate-trial", {"night": "story", "plan": True}, role="admin")
        self.call("start-rehearsal", {"night": "story", "session": "east-farewell-1"})

        stopped = self.call("stop-trial-issuance", {"night": "story"}, role="admin")
        self.assertEqual(stopped["state"], "stopped")
        self.assertTrue(self.call("stop-trials", {"night": "story"}, role="admin")["already_stopped"])

        # 已开排场次断线后经完整命令入口重试，版次仍是 next。
        for _ in range(2):
            answer = self.call(
                "search-reports",
                {"query": "quiet cello", "session": "east-farewell-1",
                 "visitor": "stand-4"},
                role="viewer",
            )
            self.assertEqual(answer["generation"], "next")

        # 停发后新开排的未分配场次钉原版。
        opened = self.call(
            "start-rehearsal", {"night": "story", "session": "east-jasmine"},
            role="operator",
        )
        self.assertEqual(opened["resolved_generation"], "base")

        # 停发后再发试用名额被拒。
        self.rejected(
            409, "allocate-trial",
            {"night": "story",
             "selections": [{"session": "east-farewell-2", "generation": "next"}]},
            role="admin", code="trial_stopped",
        )

    def test_late_withdrawal_holds_version_but_report_disappears(self):
        self.call("build-generation",
                  {"generation": "next", "parent": "base", "through": 1}, role="admin")
        self.call(
            "open-rehearsal-night",
            {"night": "w", "live_generation": "base", "gray_generation": "next"},
            role="admin",
        )
        self.call("register-rehearsal",
                  {"night": "w", "session": "w-session", "centre": "西馆", "piece": "送别"})
        self.call("start-rehearsal", {"night": "w", "session": "w-session"})

        before = self.call(
            "search-reports",
            {"query": "quiet cello", "session": "w-session", "visitor": "stand-1"},
            role="viewer",
        )
        self.assertEqual(before["generation"], "base")
        self.assertIn("report9", [d["report"] for d in before["documents"]])

        # 晚到的撤回记录（停发之后送达；这里直接验证撤回链路本身）。
        self.call("withdraw-report", {"report": "report9", "revision": 1}, role="admin")
        self.call("append-change", {
            "change": "late-erase", "report": "report9",
            "revision": 2, "action": "remove",
        }, role="operator")

        after = self.call(
            "search-reports",
            {"query": "quiet cello", "session": "w-session", "visitor": "stand-1"},
            role="viewer",
        )
        self.assertEqual(after["generation"], "base")
        self.assertEqual(after["reason"], "no_current_report")
        self.assertEqual(after["documents"], [])

    def test_quota_enforcement(self):
        self.call(
            "open-rehearsal-night",
            {"night": "q", "quota": 1, "live_generation": "base", "gray_generation": "next"},
            role="admin",
        )
        self.call("register-rehearsals", {"night": "q", "sessions": [
            {"session": "a", "centre": "东馆", "piece": "送别"},
            {"session": "b", "centre": "西馆", "piece": "送别"},
        ]})
        self.call("allocate-trial", {
            "night": "q", "selections": [{"session": "a", "generation": "base"}]},
            role="admin",
        )
        self.rejected(
            409, "allocate-trial",
            {"night": "q", "selections": [{"session": "b", "generation": "base"}]},
            role="admin", code="quota_exhausted",
        )


class LatencyAndStoryDemoTests(ScenarioCase):
    def test_480_query_workload_meets_8ms_p95(self):
        sessions = [
            {"session": f"S{i:03d}",
             "centre": "东馆" if i % 2 else "西馆",
             "piece": "送别" if i % 2 else "茉莉花"}
            for i in range(1, 121)
        ]
        self.call("register-rehearsals", {"night": "perf", "sessions": sessions})
        report = self.call(
            "rehearsal-latency",
            {"night": "perf", "stands": 4, "query": "quiet cello"},
            role="operator",
        )
        self.assertEqual(report["queries"], 120 * 4)
        self.assertEqual(report["limit_ms"], 8.0)
        self.assertTrue(report["within_limit"])
        self.assertLessEqual(report["p95_ms"], 8.0)

    def test_full_narrative_walkthrough_is_green(self):
        result = run_demo()
        self.assertTrue(result["ok"], msg=[c for c in result["checks"] if not c["ok"]])
        self.assertGreaterEqual(result["check_count"], 30)
        self.assertEqual(result["allocation_answer"]["second_slot"],
                         "west-farewell 西馆《送别》")
        self.assertTrue(result["latency"]["within_limit"])
