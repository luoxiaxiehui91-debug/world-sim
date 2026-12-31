"""Offline candidate checks T01-T54. No real HTTP, PG or production mounts."""
import ast
import copy
from contextlib import contextmanager
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import feed_health as health


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "data"
        self.root.mkdir()
        self.now = 1798460000.0
        self.store = health.HealthStore(self.root, lambda: self.now)
        self.policy = {"enabled": True, "activated_at": health.iso(self.now),
                        "operator_hold": True, "active_probe": False,
                       "endpoint_ids": list(health.ENDPOINTS), "proxy_url": "http://127.0.0.1:7890",
                       "rule_fingerprint": "mock-rule"}
        self.write_policy()
        self.scheduler = {"jobs": [health.MONITOR_JOB, "news"], "news": {"last_run_ts": self.now, "last_ok": True},
                          health.MONITOR_JOB: {"last_run_ts": self.now, "last_ok": True, "schedule": "I5"}}
        health.atomic_json(self.root / "scheduler_state.json", self.scheduler)
        self.network = []
        def denied(*args, **kwargs):
            self.network.append("real_http")
            raise AssertionError("real HTTP forbidden")
        self.patches = [patch("requests.get", denied), patch("requests.post", denied),
                        patch("requests.sessions.Session.request", denied)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.assertEqual(self.network, [])
        self.temp.cleanup()

    def write_policy(self):
        health.atomic_json(self.root.parent / "config" / "feed_health_policy.json", self.policy)

    def artifact(self, job="news", status="ok", **extra):
        path = self.root / health.REGISTRY[job]
        content = {
            "news": {"articles": []}, "commodity_yahoo": {"commodities": {"mock": {"price": 1}}},
            "crypto": {"coins": [{"id": "mock", "price": 1}]},
            "crypto_extra": {"binance": {"status": "ok"}, "kraken": {"status": "ok"}},
            "health_geo": {"events": []}, "gdelt_geo": {"events": []},
            "energy_eia": {"series": {"mock": {"value": 1}}}, "airroutes": {"routes": []},
            "earthquake": {"top_events": []}, "airtraffic_opensky": {"coordinates": []},
        }
        payload = {"status": status, "updated": health.iso(self.now), **content[job], **extra}
        health.atomic_json(path, payload)
        return path, payload

    def seed(self, job="news", status="ok", payload=None):
        path, body = self.artifact(job, **(payload or {}))
        generation = self.store.begin(job)
        self.store.finish(job, generation, {"status": status})
        self.store.publish(job, generation, path, body)
        return generation

    def feed(self, job="news", paused=None):
        return health.public_feed(self.store, job, self.scheduler, paused or set(), self.now)

    def monitor(self, probe=None, sender=None):
        return health.Monitor(self.root, lambda: self.now, probe, sender)

    def activate(self):
        self.policy.update(operator_hold=False, active_probe=True)
        self.write_policy()
        health.atomic_json(self.store.states / "route_validation.json",
                           {"route": "PROXY", "policy_digest": health.route_digest(self.policy),
                            "valid_until": self.now + 86400})

    def test_T01_hold(self):
        def forbidden(*args):
            raise AssertionError("hold must not probe or notify")
        result = self.monitor(forbidden, forbidden).cycle()
        self.assertEqual(result["proxy_state"], "DOWN")
        self.assertEqual(result["request_count_24h"], 0)
        self.assertFalse((self.store.states / "notification_state.json").exists())

    def test_T02_direct_source(self):
        self.seed("earthquake")
        result = self.monitor().cycle()
        self.assertEqual(result["proxy_state"], "DOWN")
        self.assertEqual(result["feeds"]["earthquake"]["fetch_status"], "ok")

    def test_T03_restart_hold(self):
        one = self.monitor().cycle()
        self.now += 86400
        two = self.monitor().cycle()
        self.assertEqual(one["proxy_state"], two["proxy_state"])
        self.assertEqual(two["request_count_24h"], 0)

    def test_T04_clear_hold(self):
        self.monitor().cycle()
        self.policy["operator_hold"] = False
        self.write_policy()
        self.assertEqual(self.monitor().cycle()["proxy_state"], "UNKNOWN")

    def test_T05_two_bad_cycles(self):
        self.activate()
        probe = lambda endpoint, proxy: not proxy
        self.assertEqual(self.monitor(probe).cycle()["proxy_state"], "SUSPECT")
        self.now += 300
        result = self.monitor(probe).cycle()
        self.assertEqual(result["proxy_state"], "DOWN")
        self.assertLessEqual(300, 900)  # virtual I5 schedule, not a real production SLA

    def test_T06_one_endpoint(self):
        self.activate()
        probe = lambda endpoint, proxy: endpoint == "gdelt_lastupdate"
        self.monitor(probe).cycle()
        self.now += 300
        self.assertEqual(self.monitor(probe).cycle()["proxy_state"], "SUSPECT")

    def test_T07_all_network_failed(self):
        self.activate()
        self.monitor(lambda *args: False).cycle()
        self.now += 300
        result = self.monitor(lambda *args: False).cycle()
        self.assertEqual(result["proxy_reason"], "external_connectivity_unknown")

    def test_T08_admin_or_direct_not_proof(self):
        self.activate()
        health.atomic_json(self.store.states / "route_validation.json", {"route": "DIRECT"})
        result = self.monitor(lambda *args: True).cycle()
        self.assertEqual(result["proxy_state"], "UNKNOWN")
        self.assertEqual(result["request_count_24h"], 0)

    def test_T09_wall_budget_and_lock(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            health.bounded_call(time.sleep, 0.05, 1)
        self.assertLess(time.monotonic() - started, 0.8)
        with health.file_lock(self.store.states / ".monitor.lock"):
            with self.assertRaises(TimeoutError):
                self.monitor().cycle()

    def test_T10_failed_cached(self):
        self.seed()
        original = (self.root / "news_risk.json").read_bytes()
        good = health.read_json(self.store.path("news"))["last_good_at"]
        self.now += 1
        generation = self.store.begin("news")
        self.store.finish("news", generation, {"status": "unavailable"})
        result = self.feed()
        self.assertEqual(result["availability"], "cached")
        self.assertEqual(result["data_health"], "degraded")
        self.assertEqual((self.root / "news_risk.json").read_bytes(), original)
        self.assertEqual(result["last_good_at"], good)

    def test_T11_no_cached_data(self):
        generation = self.store.begin("news")
        self.store.finish("news", generation, None)
        self.assertEqual(self.feed()["availability"], "unavailable")
        self.assertIsNone(self.feed()["source_as_of"])

    def test_T12_partial(self):
        self.seed(status="partial")
        self.assertEqual(self.feed()["data_health"], "degraded")

    def test_T13_valid_empty_events(self):
        generation = self.store.begin("gdelt_geo")
        self.store.finish("gdelt_geo", generation, {"status": "ok", "slots_pulled": ["20261228120000"], "slots_failed": []})
        path, payload = self.artifact("gdelt_geo", events=[])
        self.store.publish("gdelt_geo", generation, path, payload)
        self.assertEqual(self.feed("gdelt_geo")["fetch_status"], "ok")
        self.assertEqual(self.feed("gdelt_geo")["availability"], "available")

    def test_T14_derived_write_not_fetch_success(self):
        generation = self.store.begin("gdelt_geo")
        self.store.finish("gdelt_geo", generation, {"status": "all_failed", "slots_failed": ["20261228120000"]})
        path, payload = self.artifact("gdelt_geo", events=[])
        self.store.publish("gdelt_geo", generation, path, payload)
        result = self.feed("gdelt_geo")
        self.assertEqual(result["fetch_status"], "failed")
        self.assertIsNone(result["last_good_at"])

    def test_T15_publish_failed(self):
        self.seed()
        generation = self.store.begin("news")
        self.store.finish("news", generation, {"status": "ok"})
        self.store.update("news", generation, {"publish_status": "failed"})
        self.assertEqual(self.feed()["data_health"], "degraded")
        self.assertEqual(self.feed()["availability"], "cached")

    def test_T16_two_publish_orders(self):
        for job, first in [("news", True), ("crypto", False)]:
            generation = self.store.begin(job)
            path, payload = self.artifact(job)
            if first:
                self.store.publish(job, generation, path, payload)
                self.assertNotIn("last_good_at", health.read_json(self.store.path(job)))
            self.store.finish(job, generation, {"status": "ok"})
            if not first:
                self.assertNotIn("last_good_at", health.read_json(self.store.path(job)))
                self.store.publish(job, generation, path, payload)
            self.assertIn("last_good_at", health.read_json(self.store.path(job)))

        # Exercise the actual modified base hook, not only the standalone store.
        import fetcher_base
        import optim_config
        class Inside(fetcher_base.FetcherBase):
            name = "news"
            output_file = "news_risk.json"
            def collect(inner):
                result = {"status": "ok", "articles": []}
                inner.save_json(inner.output_file, result)
                return result
        class Outside(fetcher_base.FetcherBase):
            name = "crypto"
            output_file = "crypto_latest.json"
            def collect(inner):
                return {"status": "ok", "coins": [{"id": "mock"}]}
        with patch.object(optim_config, "DATA_DIR", str(self.root)), patch.object(fetcher_base, "LOG_DIR", str(self.root / "logs")):
            inside = Inside(str(self.root))
            self.assertEqual(inside.run(), {"status": "ok", "articles": []})
            self.assertIsNotNone(health.read_json(self.store.path("news")).get("last_good_at"))
            outside = Outside(str(self.root / "crypto_history"))
            before = health.read_json(self.store.path("crypto")).get("last_good_at")
            result = outside.run()
            self.assertEqual(health.read_json(self.store.path("crypto")).get("last_good_at"), before)
            outside.save_json(outside.output_file, result)
            self.assertIsNotNone(health.read_json(self.store.path("crypto")).get("last_good_at"))

    def test_T17_invalid_time_and_numbers(self):
        self.seed()
        record = health.read_json(self.store.path("news"))
        record["last_attempt_at"] = "bad-date"
        health.atomic_json(self.store.path("news"), record)
        self.assertEqual(self.feed()["data_health"], "unknown")
        self.assertFalse(health.finite_json({"value": float("nan")}))
        self.assertIsNone(health.source_time("https://secret.invalid/token"))

    def test_T18_no_calendar_guess(self):
        self.seed("commodity_yahoo", payload={"as_of": "2026-12-24T18:44:59Z"})
        self.assertEqual(self.feed("commodity_yahoo")["freshness"], "unknown")

    def test_T19_provider_time_missing(self):
        self.seed("crypto")
        result = self.feed("crypto")
        self.assertIsNone(result["source_as_of"])
        self.assertEqual(result["freshness"], "unknown")

    def test_T20_old_file_is_not_provenance(self):
        self.artifact()
        self.assertEqual(self.feed()["data_health"], "unknown")
        self.assertEqual(self.feed()["availability"], "cached")

    def test_T21_paused_and_schema(self):
        self.seed()
        self.scheduler["news"]["last_run_ts"] = self.now + 100
        self.now += 200
        self.assertTrue(self.feed(paused={"news"})["paused"])
        summary = self.monitor().cycle()
        self.assertEqual(summary["covered_sources"], 10)
        health.atomic_json(self.root / "feed_degradation.json", {"schema_version": "wrong"})
        self.assertEqual(health.read_summary(self.root, self.now)["status"], "unknown")

    def test_T22_old_generation(self):
        first = self.store.begin("news")
        second = self.store.begin("news")
        self.assertFalse(self.store.finish("news", first, {"status": "ok"}))
        self.assertEqual(health.read_json(self.store.path("news"))["generation"], second)
        path, payload = self.artifact()
        health.atomic_json(path, {"status": "ok", "updated": health.iso(self.now - 100)})
        self.store.publish("news", second, path, payload)
        self.assertEqual(self.feed()["data_health"], "unknown")

    def test_T23_independent_observability(self):
        path = self.root / "observability_2026-12-28.json"
        health.atomic_json(path, {"original": True})
        self.monitor().cycle()
        health.atomic_json(path, {"original": "next flush"})
        self.assertEqual(health.read_summary(self.root, self.now)["covered_sources"], 10)

    def test_T24_missing_new_attempt(self):
        self.seed()
        self.scheduler["news"]["last_run_ts"] = self.now + 100
        self.now += 200
        self.assertEqual(self.feed()["data_health"], "unknown")
        self.assertIn("new_attempt_record_missing", self.feed()["reason_codes"])

    def test_T25_event_dedup(self):
        state = {"episode_id": "mock-episode"}
        monitor = self.monitor(sender=lambda *args: {"status": "server_acknowledged"})
        monitor.event(state, "outage", {}, self.now)
        monitor.event(state, "outage", {"changed": 1}, self.now)
        ledger = health.read_json(self.store.states / "notification_state.json")
        self.assertEqual(ledger["mock-episode:outage"]["attempts"], 1)

    def test_T26_recovery_does_not_clear_data(self):
        self.seed()
        generation = self.store.begin("news")
        self.store.finish("news", generation, None)
        self.activate()
        self.monitor(lambda *args: True).cycle()
        self.now += 300
        result = self.monitor(lambda *args: True).cycle()
        self.assertEqual(result["proxy_state"], "UP")
        self.assertEqual(result["feeds"]["news"]["availability"], "cached")
        previous_episode = health.read_json(self.store.states / "proxy_state.json")["episode_id"]
        self.now += 300
        self.monitor(lambda endpoint, proxy: not proxy).cycle()
        self.assertNotEqual(health.read_json(self.store.states / "proxy_state.json")["episode_id"], previous_episode)
        proof = health.read_json(self.store.states / "route_validation.json")
        self.now += 300
        self.monitor(lambda *args: True).cycle()
        health.atomic_json(self.store.states / "route_validation.json", {"route": "DIRECT"})
        self.assertEqual(self.monitor(lambda *args: True).cycle()["proxy_state"], "UNKNOWN")
        health.atomic_json(self.store.states / "route_validation.json", proof)
        self.now += 300
        self.assertEqual(self.monitor(lambda *args: True).cycle()["proxy_state"], "RECOVERING")

    def receipt(self, code=200, content=None, failure=False):
        import ntfy_utils
        ntfy_utils.NTFY_REPORT_TOPIC = "mock-topic"
        class Session:
            trust_env = True
            def post(inner, url, **kwargs):
                if failure:
                    raise TimeoutError()
                return types.SimpleNamespace(status_code=code, json=lambda: content)
        session = Session()
        result = ntfy_utils.push_text_checked("title", "body", session=session)
        self.assertFalse(session.trust_env)
        return result

    def test_T27_valid_receipt(self):
        self.assertEqual(self.receipt(content={"id": "mock-id", "topic": "mock-topic", "title": "title", "message": "body"})["status"], "server_acknowledged")

    def test_T28_invalid_receipt(self):
        self.assertEqual(self.receipt(500)["status"], "failed")
        self.assertEqual(self.receipt(content={})["status"], "unknown")
        self.assertEqual(self.receipt(content={"id": 1, "topic": "mock-topic", "title": "title", "message": "body"})["status"], "unknown")
        import ntfy_utils
        ntfy_utils.NTFY_REPORT_TOPIC = ""
        self.assertEqual(ntfy_utils.push_text_checked("title", "body")["status"], "disabled")

    def test_T29_unknown_receipt_bounded(self):
        self.assertEqual(self.receipt(failure=True)["status"], "unknown")
        monitor = self.monitor(sender=lambda *args: {"status": "unknown"})
        for _ in range(3):
            monitor.event({"episode_id": "unknown"}, "outage", {}, self.now)
        self.assertEqual(health.read_json(self.store.states / "notification_state.json")["unknown:outage"]["attempts"], 2)

    def test_T30_api_optional_fields(self):
        import control_server
        summary = {"feeds": {"news": {"data_health": "degraded"}}}
        result = control_server._job_to_fetcher("news", self.scheduler, set(), True, summary)
        self.assertEqual(result["last_status"], "success")
        self.assertEqual(result["data_health"]["data_health"], "degraded")
        other = control_server._job_to_fetcher("other", {}, set(), True, summary)
        self.assertEqual(other["monitoring_status"], "not_monitored")
        self.assertIsNone(other["data_health"])

    def test_T31_yahoo_single_guard(self):
        source = Path(__file__).resolve().parent.parent / "fetch_commodity_yahoo.py"
        tree = ast.parse(source.read_text(encoding="utf-8-sig"))
        guards = [node for node in tree.body if isinstance(node, ast.If)
                  and isinstance(node.test, ast.Compare)
                  and any(isinstance(x, ast.Name) and x.id == "__name__" for x in ast.walk(node.test))]
        self.assertEqual(len(guards), 1)
        main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
        runs = [node for node in ast.walk(main) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "run"]
        self.assertEqual(len(runs), 1)
        baseline = source.parent / "tests" / "fixtures" / "yahoo_before.py"
        # Git stores LF; read-only verification proved normalized bytes/AST equal to runtime CRLF.
        self.assertEqual(hashlib.sha256(baseline.read_bytes()).hexdigest(), "27094e95b4095990a2e621c9944fe28657f4801d1d7205ea6ed262ae9664717b")
        def run_entries(text):
            parsed = ast.parse(text)
            selected = [node for node in parsed.body if
                        (isinstance(node, ast.FunctionDef) and node.name == "main") or
                        (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                         and any(isinstance(x, ast.Name) and x.id == "__name__" for x in ast.walk(node.test)))]
            selected = copy.deepcopy(selected)
            for node in selected:
                if isinstance(node, ast.If):
                    node.body = [part for part in node.body if not isinstance(part, ast.Import)
                                 and not (isinstance(part, ast.Expr) and isinstance(part.value, ast.Call)
                                          and ast.unparse(part.value.func) == "sys.path.insert")]
            counter = []
            class Fake:
                def __init__(inner, *args):
                    pass
                def run(inner):
                    counter.append(1)
                    return None
                def load_previous_good(inner):
                    return {"status": "ok"}
            namespace = {"__name__": "__main__", "CommodityYahooFetcher": Fake, "DATA_DIR": "mock",
                         "print": lambda *args: None, "Status": types.SimpleNamespace(OK="ok", PARTIAL="partial")}
            module = ast.Module(body=selected, type_ignores=[])
            ast.fix_missing_locations(module)
            exec(compile(module, "<owned-source-entry-check>", "exec"), namespace)
            return len(counter)
        self.assertEqual(run_entries(baseline.read_text(encoding="utf-8")), 2)
        self.assertEqual(run_entries(source.read_text(encoding="utf-8")), 1)

    def test_T32_no_live_transport(self):
        self.policy.update(operator_hold=False, active_probe=True)
        self.write_policy()
        result = self.monitor().cycle()
        self.assertEqual(result["proxy_reason"], "active_probe_disabled")
        self.assertEqual(self.network, [])
        calls = []
        class Session:
            trust_env = True
            def get(inner, url, **kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(status_code=200,
                    iter_content=lambda **options: iter([b"128 mock /20261228120000.export.CSV.zip"]), close=lambda: None)
            def close(inner):
                pass
        session = Session()
        probe = health.FixedHTTPProbe(self.policy, lambda: session)
        self.assertTrue(probe("gdelt_lastupdate", True))
        self.assertFalse(session.trust_env)
        self.assertFalse(calls[0]["allow_redirects"])
        self.assertTrue(calls[0]["verify"])
        with self.assertRaises(ValueError):
            probe("unknown-endpoint", True)

    def test_T33_watchdog(self):
        self.policy["enabled"] = False
        self.write_policy()
        self.assertEqual(health.watchdog(self.root, self.now)[0][0], "INFO")
        self.policy.update(enabled=True, activated_at=health.iso(self.now))
        self.write_policy()
        self.assertEqual(health.watchdog(self.root, self.now)[0][0], "INFO")
        self.monitor().cycle()
        self.assertEqual(health.watchdog(self.root, self.now + 1000)[0][0], "WARN")
        self.assertEqual(health.watchdog(self.root, self.now + 1900)[0][0], "CRIT")
        changed = dict(self.scheduler)
        changed[health.MONITOR_JOB] = {"last_run_ts": self.now + 100, "last_ok": True}
        health.atomic_json(self.root / "scheduler_state.json", changed)
        self.assertEqual(health.watchdog(self.root, self.now + 200)[0][0], "CRIT")
        health.atomic_json(self.root / "scheduler_state.json", self.scheduler)
        snapshot = health.read_json(self.root / "feed_degradation.json")
        snapshot["counts"]["ok"] = 10
        health.atomic_json(self.root / "feed_degradation.json", snapshot)
        self.assertEqual(health.watchdog(self.root, self.now)[0][0], "CRIT")
        self.assertEqual(health.read_summary(self.root, self.now)["status"], "unknown")

    def test_T34_real_process_lock(self):
        path = self.store.states / "process.lock"
        def child():
            try:
                with health.file_lock(path, 0.05):
                    return True
            except TimeoutError:
                return False
        with health.file_lock(path):
            self.assertFalse(health.bounded_call(child, 1))
        self.assertTrue(health.bounded_call(child, 1))
        context = multiprocessing.get_context("fork")
        receiving, sending = context.Pipe(duplex=False)
        def crash_holder():
            receiving.close()
            with health.file_lock(path):
                sending.send(True)
                time.sleep(10)
        process = context.Process(target=crash_holder)
        process.start()
        sending.close()
        try:
            self.assertTrue(receiving.poll(1))
            self.assertTrue(receiving.recv())
            process.terminate()
            process.join(1)
            self.assertTrue(health.bounded_call(child, 1))
        finally:
            receiving.close()
            if process.is_alive():
                process.kill()
                process.join()

    def test_T35_route_binding(self):
        self.activate()
        proof = health.read_json(self.store.states / "route_validation.json")
        self.assertTrue(health.route_verified(self.policy, proof, self.now))
        proof["policy_digest"] = "wrong"
        self.assertFalse(health.route_verified(self.policy, proof, self.now))
        proof["valid_until"] = self.now - 1
        self.assertFalse(health.route_verified(self.policy, proof, self.now))

    def test_T36_hold_suppression_and_watchdog(self):
        self.monitor(sender=lambda *args: {"status": "server_acknowledged"}).cycle()
        self.assertFalse((self.store.states / "notification_state.json").exists())
        self.assertEqual(health.watchdog(self.root, self.now + 1900)[0][0], "CRIT")
        self.activate()
        sender = lambda *args: {"status": "server_acknowledged"}
        self.monitor(lambda endpoint, proxy: not proxy, sender).cycle()
        self.now += 300
        self.monitor(lambda endpoint, proxy: not proxy, sender).cycle()
        ledger = health.read_json(self.store.states / "notification_state.json")
        self.assertEqual(len(ledger), 1)
        self.assertTrue(next(iter(ledger)).endswith(":verification_failed"))

    def test_T37_unknown_content_does_not_turn_green(self):
        for job in health.REGISTRY:
            self.seed(job)
            if job != "news":
                self.assertEqual(self.feed(job)["freshness"], "unknown")
                self.assertNotEqual(self.feed(job)["data_health"], "ok")

    def test_T38_requests_not_billing(self):
        self.activate()
        result = self.monitor(lambda *args: False).cycle()
        self.assertEqual(result["request_count_24h"], 3)
        self.assertIsNone(result["billing_bytes"])
        state = health.read_json(self.store.states / "proxy_state.json")
        state["request_times"] = [self.now] * 863
        health.atomic_json(self.store.states / "proxy_state.json", state)
        result = self.monitor(lambda *args: True).cycle()
        self.assertEqual(result["proxy_reason"], "request_budget_exhausted")

    def test_T39_fallback_time_is_not_source_time(self):
        for job in health.PROVIDER_TIME_JOBS:
            path, payload = self.artifact(job, as_of=health.iso(self.now))
            before = path.read_bytes()
            generation = self.store.begin(job)
            self.store.finish(job, generation, {"status": "ok"}, {"provider_time_present": False})
            self.store.publish(job, generation, path, payload)
            record = health.read_json(self.store.path(job))
            feed = self.feed(job)
            self.assertIsNone(record["source_as_of"])
            self.assertIsNone(feed["source_as_of"])
            self.assertIs(feed["provider_time_present"], False)
            self.assertEqual(feed["source_as_of_kind"], "fallback_now")
            self.assertEqual(path.read_bytes(), before)

    def test_T40_verified_and_unverified_times(self):
        for job in health.PROVIDER_TIME_JOBS:
            path, payload = self.artifact(job, as_of=health.iso(self.now - 100))
            generation = self.store.begin(job)
            self.store.finish(job, generation, {"status": "ok"}, {"provider_time_present": True})
            self.store.publish(job, generation, path, payload)
            self.assertEqual(self.feed(job)["source_as_of"], payload["as_of"])
            self.assertIs(self.feed(job)["provider_time_present"], True)
            self.assertEqual(self.feed(job)["source_as_of_kind"], "provider")
            generation = self.store.begin(job)
            self.store.finish(job, generation, {"status": "ok"})
            self.store.publish(job, generation, path, payload)
            self.assertIsNone(self.feed(job)["source_as_of"])
            self.assertIsNone(self.feed(job)["provider_time_present"])

    def test_T41_cached_artifact_keeps_its_own_time_evidence(self):
        job = "commodity_yahoo"
        path, payload = self.artifact(job, as_of=health.iso(self.now - 100))
        generation = self.store.begin(job)
        self.store.finish(job, generation, {"status": "ok"}, {"provider_time_present": True})
        self.store.publish(job, generation, path, payload)
        generation = self.store.begin(job)
        self.store.finish(job, generation, None, {"provider_time_present": False})
        feed = self.feed(job)
        self.assertEqual(feed["availability"], "cached")
        self.assertIs(feed["provider_time_present"], True)
        self.assertEqual(feed["source_as_of"], payload["as_of"])

    def test_T42_publish_before_finish_and_legacy_false(self):
        for job in health.PROVIDER_TIME_JOBS:
            path, payload = self.artifact(job, as_of=health.iso(self.now))
            generation = self.store.begin(job)
            self.store.publish(job, generation, path, payload, {"provider_time_present": False})
            self.store.finish(job, generation, {"status": "ok"}, {"provider_time_present": False})
            self.assertIsNone(self.feed(job)["source_as_of"])
            legacy = health.read_json(self.store.path(job))
            legacy.pop("published_provider_time_present")
            legacy["source_as_of"] = payload["as_of"]
            health.atomic_json(self.store.path(job), legacy)
            self.assertIsNone(self.feed(job)["source_as_of"])
            self.assertIs(self.feed(job)["provider_time_present"], False)

    def test_T43_activation_required_and_old_summary_grace(self):
        self.monitor().cycle()
        original = (self.root / "feed_degradation.json").read_bytes()
        for invalid in (None, "bad", "2026-12-28T10:00:00", health.iso(self.now + 1), health.iso(self.now + 301)):
            self.policy["activated_at"] = invalid
            self.write_policy()
            forbidden = lambda *args: self.fail("invalid activation must not use transport")
            self.assertEqual(self.monitor(forbidden, forbidden).cycle()["status"], "unknown")
            self.assertEqual(health.watchdog(self.root, self.now)[0][0], "WARN")
            self.assertEqual(health.read_summary(self.root, self.now)["status"], "unknown")
            recorder = health.Recorder("news", self.root, lambda: self.now)
            recorder.begin()
            self.assertIsNone(recorder.generation)
        self.assertEqual((self.root / "feed_degradation.json").read_bytes(), original)
        self.now += 1
        self.policy["activated_at"] = health.iso(self.now)
        self.write_policy()
        self.assertEqual(health.watchdog(self.root, self.now + 600)[0][0], "INFO")
        self.assertEqual(health.read_summary(self.root, self.now)["status"], "unknown")
        self.assertEqual(health.watchdog(self.root, self.now + 601)[0][0], "CRIT")

    def test_T44_transition_and_intent_survive_crash(self):
        self.activate()
        path = self.store.states / "proxy_state.json"
        real_write = health.atomic_json
        calls = multiprocessing.Value("i", 0)
        def sender(*args):
            with calls.get_lock():
                calls.value += 1
            return {"status": "server_acknowledged"}
        def crash_summary(target, value):
            if Path(target).name == "feed_degradation.json":
                raise RuntimeError("injected death before sender")
            return real_write(target, value)
        for kind, before, probe in (("outage", "SUSPECT", lambda endpoint, proxy: not proxy),
                                    ("recovered", "RECOVERING", lambda *args: True)):
            health.atomic_json(path, {"episode_id": "crash-" + kind, "state": before,
                                      "bad_cycles": 1, "good_cycles": 1})
            with patch.object(health, "atomic_json", crash_summary), self.assertRaises(RuntimeError):
                self.monitor(probe, sender).cycle()
            state = health.read_json(path)
            self.assertEqual(state["state"], "DOWN" if kind == "outage" else "UP")
            self.assertEqual(state["pending_events"][0]["kind"], kind)
            expected_calls = calls.value
            self.monitor(sender=sender).cycle()  # No new transition needed to drain old intent.
            self.assertEqual(calls.value, expected_calls + 1)
            self.assertEqual(health.read_json(path)["pending_events"], [])
            self.monitor(sender=sender).cycle()
            self.assertEqual(calls.value, expected_calls + 1)

    def test_T45_ack_before_cleanup_crash_does_not_resend(self):
        self.policy["operator_hold"] = False
        self.write_policy()
        path = self.store.states / "proxy_state.json"
        health.atomic_json(path, {"episode_id": "ack-crash", "state": "DOWN", "pending_events": [
            {"episode_id": "ack-crash", "kind": "outage", "counts": {"unknown": 10}}]})
        calls = multiprocessing.Value("i", 0)
        def sender(*args):
            with calls.get_lock():
                calls.value += 1
            return {"status": "server_acknowledged"}
        real_write = health.atomic_json
        def crash_cleanup(target, value):
            if Path(target) == path and not value.get("pending_events"):
                raise RuntimeError("injected death after ACK")
            return real_write(target, value)
        with patch.object(health, "atomic_json", crash_cleanup), self.assertRaises(RuntimeError):
            self.monitor(sender=sender).cycle()
        self.assertEqual(calls.value, 1)
        self.assertEqual(len(health.read_json(path)["pending_events"]), 1)
        self.assertEqual(health.read_json(self.store.states / "notification_state.json")["ack-crash:outage"]["status"], "server_acknowledged")
        self.monitor(sender=sender).cycle()
        self.assertEqual(calls.value, 1)
        self.assertEqual(health.read_json(path)["pending_events"], [])

    def test_T46_pending_unknown_bounded_and_hold_suppressed(self):
        self.policy["operator_hold"] = False
        self.write_policy()
        path = self.store.states / "proxy_state.json"
        pending = {"episode_id": "unknown-intent", "kind": "outage", "counts": {"unknown": 10}}
        health.atomic_json(path, {"episode_id": "unknown-intent", "state": "DOWN", "pending_events": [pending]})
        for _ in range(3):
            self.monitor(sender=lambda *args: {"status": "unknown"}).cycle()
        ledger = health.read_json(self.store.states / "notification_state.json")
        self.assertEqual(ledger["unknown-intent:outage"]["attempts"], 2)
        self.assertEqual(ledger["unknown-intent:outage"]["status"], "unknown")
        self.assertEqual(health.read_json(path)["pending_events"], [])
        health.atomic_json(path, {"episode_id": "held", "state": "DOWN", "pending_events": [pending]})
        self.policy["operator_hold"] = True
        self.write_policy()
        forbidden = lambda *args: self.fail("hold must suppress queued notifications")
        self.monitor(forbidden, forbidden).cycle()
        self.assertEqual(health.read_json(path)["last_notification"]["status"], "suppressed")
        self.assertEqual(health.read_json(self.store.states / "notification_state.json"), ledger)

    def test_T47_actual_cache_acceptance_preserves_evidence(self):
        import fetcher_base
        import optim_config
        class Cached(fetcher_base.FetcherBase):
            name = "commodity_yahoo"
            output_file = health.REGISTRY[name]
            def collect(inner):
                return None
        path, payload = self.artifact("commodity_yahoo", updated=health.iso(time.time() - 60),
                                      as_of=health.iso(self.now - 100))
        generation = self.store.begin("commodity_yahoo")
        self.store.finish("commodity_yahoo", generation, {"status": "ok"}, {"provider_time_present": True})
        self.store.publish("commodity_yahoo", generation, path, payload)
        before = path.read_bytes()
        good = health.read_json(self.store.path("commodity_yahoo"))["last_good_at"]
        with patch.object(optim_config, "DATA_DIR", str(self.root)), patch.object(fetcher_base, "LOG_DIR", str(self.root / "logs")):
            fetcher = Cached(str(self.root))
            fetcher._health = health.Recorder(fetcher.name, self.root, lambda: self.now)
            self.assertIsNone(fetcher.run())
            self.assertEqual(self.feed("commodity_yahoo")["publish_status"], "not_published")
            self.assertEqual(fetcher.load_previous_good(), payload)
            result = self.feed("commodity_yahoo")
            self.assertEqual(result["publish_status"], "preserved")
            self.assertTrue(result["previous_good_preserved"])
            self.assertEqual(result["availability"], "cached")
            self.assertEqual(result["last_good_at"], good)
            self.assertIs(result["provider_time_present"], True)
            self.assertEqual(result["source_as_of"], payload["as_of"])
            self.assertIn("previous_good_preserved", result["reason_codes"])
            self.assertEqual(path.read_bytes(), before)

    def test_T48_rejected_cache_and_old_generation_do_not_preserve(self):
        import fetcher_base
        import optim_config
        class Cached(fetcher_base.FetcherBase):
            name = "news"
            output_file = health.REGISTRY[name]
            def collect(inner):
                return None
        with patch.object(optim_config, "DATA_DIR", str(self.root)), patch.object(fetcher_base, "LOG_DIR", str(self.root / "logs")):
            fetcher = Cached(str(self.root))
            fetcher._health = health.Recorder(fetcher.name, self.root, lambda: self.now)
            for extra in ({"status": "unavailable"}, {"updated": health.iso(time.time() - 49 * 3600)}):
                self.artifact(**extra)
                fetcher.run()
                self.assertIsNone(fetcher.load_previous_good())
                self.assertFalse(self.feed()["previous_good_preserved"])
            path, body = self.artifact()
            first = self.store.begin("news")
            second = self.store.begin("news")
            self.assertFalse(self.store.preserve("news", first, path, body))
            self.assertFalse(self.store.preserve("news", second, path, {**body, "articles": [{}]}))
            self.assertTrue(self.store.preserve("news", second, path, body))
            self.store.finish("news", second, None)
            self.assertEqual(self.feed()["publish_status"], "preserved")
            self.assertIsNone(self.feed()["source_as_of"])
            self.assertIsNone(self.feed()["last_good_at"])
            self.assertIn("preserved_provenance_unverified", self.feed()["reason_codes"])
            self.assertIn("previous_good_preserved", self.feed()["reason_codes"])

    def test_T49_news_delay_stays_unknown_and_boundaries_unchanged(self):
        for age, expected in ((7199, "fresh"), (7200, "unknown"), (14399, "unknown"), (14400, "stale")):
            self.seed(payload={"updated": health.iso(self.now - age)})
            feed = self.feed()
            self.assertEqual(feed["freshness"], expected)
            self.assertEqual("news_content_delayed_2h_4h" in feed["reason_codes"], 7200 <= age < 14400)
            if age >= 7200:
                self.assertNotEqual(feed["data_health"], "ok")

    def test_T50_recorder_fixed_root_and_gdelt_no_new_unknown(self):
        import optim_config
        with patch.object(optim_config, "DATA_DIR", str(self.root)):
            recorder = health.Recorder("news")
            self.assertEqual(recorder.store.root, self.root)
        generation = self.store.begin("gdelt_geo")
        self.store.finish("gdelt_geo", generation, {"status": "no_new"})
        self.assertEqual(self.feed("gdelt_geo")["fetch_status"], "unknown")
        self.assertEqual(self.feed("gdelt_geo")["publish_status"], "not_published")
        self.assertNotEqual(self.feed("gdelt_geo")["data_health"], "ok")

    def test_T51_actual_yahoo_success_does_not_retain_cache_reasons(self):
        import fetcher_base
        import fetch_commodity_yahoo as yahoo
        import optim_config
        job = "commodity_yahoo"
        path, body = self.artifact(job, updated=health.iso(time.time() - 60),
                                  as_of=health.iso(self.now - 86400), commodities={"mock": {
                                      "price": 1.0, "as_of": health.iso(self.now - 86400), "spark5": [1.0]}})
        generation = self.store.begin(job)
        self.store.finish(job, generation, {"status": "ok"}, {"provider_time_present": True})
        self.store.publish(job, generation, path, body)
        old_good = health.read_json(self.store.path(job))["last_good_at"]
        self.now += 1
        response = types.SimpleNamespace(json=lambda: {"chart": {"result": [{
            "meta": {"regularMarketPrice": 2.0, "regularMarketTime": self.now},
            "timestamp": [], "indicators": {"quote": [{"close": []}]}}]}})
        with patch.object(optim_config, "DATA_DIR", str(self.root)), \
                patch.object(fetcher_base, "LOG_DIR", str(self.root / "logs")), \
                patch.object(yahoo, "DATA_DIR", str(self.root)), \
                patch.object(yahoo, "SYMBOLS", [("mock", "mock", "mock", "mock", "mock")]):
            fetcher = yahoo.CommodityYahooFetcher(str(self.root))
            fetcher._health = health.Recorder(job, self.root, lambda: self.now)
            real_save = fetcher.save_json
            def save(filename, payload):
                before = health.read_json(self.store.path(job))
                self.assertEqual(before["fetch_status"], "ok")
                self.assertTrue(before["previous_good_preserved"])
                self.assertIn("previous_good_preserved", before["reason_codes"])
                return real_save(filename, payload)
            with patch.object(yahoo, "CommodityYahooFetcher", return_value=fetcher), \
                    patch.object(fetcher, "_get", return_value=response), \
                    patch.object(fetcher, "save_json", side_effect=save) as saved, patch("builtins.print"):
                yahoo.main()  # Real collect/cache predicate/parse/finish/main publication, fake HTTP only.
                saved.assert_called_once()
        record = health.read_json(self.store.path(job))
        feed = self.feed(job)
        self.assertEqual(record["publish_status"], "ok")
        self.assertFalse(record["previous_good_preserved"])
        self.assertNotIn("previous_good_preserved", record["reason_codes"])
        self.assertNotIn("preserved_provenance_unverified", record["reason_codes"])
        self.assertNotIn("previous_good_preserved", feed["reason_codes"])
        self.assertEqual(feed["availability"], "available")
        self.assertIs(feed["provider_time_present"], True)
        self.assertNotEqual(feed["last_good_at"], old_good)
        self.assertEqual(health.read_json(path)["commodities"]["mock"]["change_pct"], 100.0)

    def test_T52_cleanup_is_atomic_selective_and_publication_only(self):
        cache_reasons = ["previous_good_preserved", "preserved_provenance_unverified"]
        for finish_first in (False, True):
            path, body = self.artifact("commodity_yahoo", as_of=health.iso(self.now))
            generation = self.store.begin("commodity_yahoo")
            self.assertTrue(self.store.preserve("commodity_yahoo", generation, path, body))
            if finish_first:
                self.store.finish("commodity_yahoo", generation, {"status": "partial"})
            self.store.update("commodity_yahoo", generation, {
                "reason_codes": cache_reasons + ["fetch_partial", "quality_unverified"]})
            self.store.publish("commodity_yahoo", generation, path, body, {"provider_time_present": True})
            published = health.read_json(self.store.path("commodity_yahoo"))
            self.assertEqual(published["reason_codes"], ["fetch_partial", "quality_unverified"])
            self.assertFalse(published["previous_good_preserved"])
            if not finish_first:
                self.store.finish("commodity_yahoo", generation, {"status": "partial"})
            self.assertTrue(set(cache_reasons).isdisjoint(self.feed("commodity_yahoo")["reason_codes"]))
            self.assertEqual(self.feed("commodity_yahoo")["data_health"], "degraded")

        generation = self.store.begin("commodity_yahoo")
        self.store.finish("commodity_yahoo", generation, None)
        self.assertTrue(self.store.preserve("commodity_yahoo", generation, path, body))
        preserved = health.read_json(self.store.path("commodity_yahoo"))
        before = path.read_bytes()
        self.assertTrue(preserved["previous_good_preserved"])
        self.assertIn("previous_good_preserved", preserved["reason_codes"])
        self.assertFalse(self.store.publish("commodity_yahoo", generation - 1, path, body))
        self.assertEqual(health.read_json(self.store.path("commodity_yahoo")), preserved)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.feed("commodity_yahoo")["availability"], "cached")

    def test_T53_proxy_host_comes_from_trusted_config_not_policy(self):
        import optim_config
        calls = []
        class Session:
            trust_env = True
            def get(inner, url, **kwargs):
                calls.append(kwargs)
                return types.SimpleNamespace(status_code=204, close=lambda: None)
            def close(inner):
                pass
        session = Session()
        with patch.object(optim_config, "PROXY_URL", "http://configured.invalid:7890"):
            policy = {**self.policy, "proxy_url": "http://configured.invalid:7890"}
            probe = health.FixedHTTPProbe(policy, lambda: session)
            self.assertTrue(probe("gstatic_204", True))
            self.assertFalse(session.trust_env)
            self.assertFalse(calls[0]["allow_redirects"])
            self.assertTrue(calls[0]["verify"])
            self.assertEqual(calls[0]["proxies"]["https"], policy["proxy_url"])
            policy["proxy_url"] = "http://untrusted.invalid:7890"
            with self.assertRaises(ValueError):
                probe("gstatic_204", True)
            self.assertEqual(len(calls), 1)

    def test_T54_missing_or_invalid_config_is_loopback_only(self):
        import optim_config
        for configured in ("", "invalid", "ftp://configured.invalid:7890", "http://configured.invalid:7891",
                           "http://user:password@configured.invalid:7890", "http://configured.invalid:bad"):
            with patch.object(optim_config, "PROXY_URL", configured):
                policy = {**self.policy, "proxy_url": "http://configured.invalid:7890"}
                probe = health.FixedHTTPProbe(policy, lambda: self.fail("rejected host must not create client"))
                self.assertEqual(probe.allowed_proxy_hosts, {"127.0.0.1"})
                with self.assertRaises(ValueError):
                    probe("gstatic_204", True)
        with patch.object(optim_config, "PROXY_URL", "http://configured.invalid:7890"):
            for url in ("http://configured.invalid:7891", "http://user:password@configured.invalid:7890"):
                probe = health.FixedHTTPProbe({**self.policy, "proxy_url": url}, lambda: self.fail("invalid endpoint must not create client"))
                with self.assertRaises(ValueError):
                    probe("gstatic_204", True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
