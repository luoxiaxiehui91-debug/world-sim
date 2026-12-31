"""Additive feed health, independent of process exit codes and business data.

Disabled unless an explicit policy is present. The CLI is local-only by default:
no HTTP, subscription access, PG, or automatic recovery of operator hold.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import argparse
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import time
import uuid
from urllib.parse import urlsplit

SCHEMA = "feed-health-1.0"
MONITOR_JOB = "feed_health"
REGISTRY = {
    "commodity_yahoo": "commodity_yahoo.json",
    "crypto": "crypto_history/crypto_latest.json",
    "crypto_extra": "crypto_history/crypto_extra_latest.json",
    "news": "news_risk.json",
    "health_geo": "health_geo.json",
    "gdelt_geo": "news_geo.json",
    "energy_eia": "energy_eia.json",
    "airroutes": "airroutes.json",
    "earthquake": "earthquake_risk.json",
    "airtraffic_opensky": "airtraffic_opensky.json",
}
ENDPOINTS = {
    "gdelt_lastupdate": "http://data.gdeltproject.org/gdeltv2/lastupdate.txt",
    "gstatic_204": "https://www.gstatic.com/generate_204",
}
PROVIDER_TIME_JOBS = {"commodity_yahoo", "airtraffic_opensky"}


def iso(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def read_json(path):
    try:
        with Path(path).open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def finite_json(value):
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(finite_json(item) for item in value.values())
    if isinstance(value, list):
        return all(finite_json(item) for item in value)
    return True


def source_time(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    if timestamp(value) is not None:
        return value
    if re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", value):
        return value
    return None


def valid_artifact(job, payload):
    """Minimal structural contract, not a substitute for upstream business validation."""
    if not isinstance(payload, dict) or not finite_json(payload):
        return False
    if job == "gdelt_geo":
        return isinstance(payload.get("events"), list)  # A valid empty event window is allowed.
    if payload.get("status") not in ("ok", "partial"):
        return False
    fields = {
        "news": ("articles", list), "commodity_yahoo": ("commodities", dict),
        "crypto": ("coins", list), "health_geo": ("events", list),
        "energy_eia": ("series", dict), "airroutes": ("routes", list),
        "earthquake": ("top_events", list), "airtraffic_opensky": ("coordinates", list),
    }
    if job == "crypto_extra":
        return any(isinstance(payload.get(key), dict) and payload[key].get("status") == "ok"
                   for key in ("binance", "kraken"))
    if job not in fields:
        return False
    name, kind = fields[job]
    value = payload.get(name)
    return isinstance(value, kind) and (bool(value) if job in ("crypto", "commodity_yahoo", "energy_eia") else True)


def published_time_evidence(job, record):
    """Time evidence belongs to the published artifact, not a later failed attempt."""
    flag = record.get("published_provider_time_present")
    if (not isinstance(flag, bool)
            and record.get("published_generation") == record.get("generation")):
        # Safely interpret the reviewed legacy record only for its matching generation.
        evidence = record.get("source_evidence", {})
        flag = evidence.get("provider_time_present") if isinstance(evidence, dict) else None
    flag = flag if isinstance(flag, bool) and job in PROVIDER_TIME_JOBS else None
    value = source_time(record.get("source_as_of"))
    if job in PROVIDER_TIME_JOBS:
        if flag is False:
            value, kind = None, "fallback_now"
        elif flag is True and value is not None:
            kind = "provider"
        else:
            value, kind = None, "unverified"
    else:
        kind = "reported_or_generated" if value is not None else "unverified"
    return {"provider_time_present": flag, "source_as_of": value, "source_as_of_kind": kind}


def bounded_call(function, timeout, *args):
    """Kill only this owned worker if an injected transport exceeds its wall budget."""
    import multiprocessing
    context = multiprocessing.get_context("fork")
    parent, child = context.Pipe(duplex=False)

    def worker():
        parent.close()
        try:
            child.send((True, function(*args)))
        except BaseException:
            child.send((False, None))
        finally:
            child.close()

    process = context.Process(target=worker)
    process.start()
    child.close()
    try:
        if not parent.poll(timeout):
            raise TimeoutError("owned_transport_deadline")
        try:
            ok, result = parent.recv()
        except EOFError:
            raise RuntimeError("owned_transport_failed") from None
        if not ok:
            raise RuntimeError("owned_transport_failed")
        return result
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()
        process.join(0.5)
        if process.is_alive():
            process.kill()
            process.join()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()  # This call owns this exact tmp, never another process's file.


@contextmanager
def file_lock(path, timeout=0.2):
    import fcntl  # Linux/NAS interprocess lock, never a threading-only substitute.
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("health_lock_timeout")
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def data_root():
    try:
        from optim_config import DATA_DIR
        return Path(DATA_DIR)
    except ImportError:
        # Preserve the base fetcher's existing ImportError fallback; feature remains opt-in.
        return Path(os.environ.get("OPENCLAW_WORKSPACE", str(Path(__file__).resolve().parent.parent))) / "data"


def load_policy(root):
    policy = read_json(Path(root).parent / "config" / "feed_health_policy.json")
    policy.setdefault("enabled", False)
    policy.setdefault("operator_hold", True)
    policy.setdefault("active_probe", False)
    return policy


def activation_valid(policy, now):
    activated = timestamp(policy.get("activated_at"))
    return activated is not None and activated <= now


class HealthStore:
    def __init__(self, root, clock=time.time):
        self.root = Path(root)
        self.states = self.root / ".feed_health"
        self.clock = clock

    def path(self, job):
        if job not in REGISTRY:
            raise ValueError("unregistered_job")
        return self.states / (job + ".json")

    def begin(self, job):
        path = self.path(job)
        with file_lock(path.with_suffix(".lock")):
            previous = read_json(path)
            generation = int(previous.get("generation", 0)) + 1
            record = dict(previous)
            record.update(schema_version=SCHEMA, job_id=job, generation=generation,
                          run_id=uuid.uuid4().hex, last_attempt_at=iso(self.clock()),
                          fetch_status="running", publish_status="pending", reason_codes=[],
                          source_evidence={}, coverage=None, previous_good_preserved=False)
            atomic_json(path, record)
        return generation

    def update(self, job, generation, changes):
        path = self.path(job)
        with file_lock(path.with_suffix(".lock")):
            record = read_json(path)
            if record.get("generation") != generation:
                return False  # An older run must not replace a newer run's health.
            record.update(changes)
            if (changes.get("publish_status") == "ok"
                    and changes.get("published_generation") == generation):
                # A current publication supersedes cache use, not fetch/quality evidence.
                record["reason_codes"] = [reason for reason in record.get("reason_codes", [])
                                          if reason not in ("previous_good_preserved",
                                                            "preserved_provenance_unverified")]
            if (record.get("fetch_status") == "ok"
                    and record.get("publish_status") == "ok"
                    and record.get("published_generation") == generation):
                record["last_good_at"] = iso(self.clock())
            atomic_json(path, record)
        return True

    def finish(self, job, generation, result, evidence=None):
        raw = result.get("status") if isinstance(result, dict) else None
        status = {"ok": "ok", "partial": "partial", "all_failed": "failed",
                  "unavailable": "failed", "blocked": "blocked"}.get(raw, "failed")
        if raw == "no_new":
            status = "unknown"
        previous = read_json(self.path(job))
        failures = int(previous.get("consecutive_failures", 0))
        changes = {"fetch_status": status, "finished_at": iso(self.clock()),
                   "consecutive_failures": (0 if status == "ok" else
                                            failures + 1 if status in ("failed", "blocked") else failures),
                   "reason_codes": [] if status == "ok" else ["fetch_" + status],
                    "source_evidence": evidence or {}}
        if (previous.get("generation") == generation
                and previous.get("publish_status") == "pending"
                and status not in ("ok", "partial")):
            changes["publish_status"] = "not_published"
        if status in ("ok", "partial"):
            changes["last_fetch_success_at"] = iso(self.clock())
        if previous.get("generation") == generation and previous.get("previous_good_preserved") is True:
            changes["reason_codes"].append("previous_good_preserved")
            if "preserved_provenance_unverified" in previous.get("reason_codes", []):
                changes["reason_codes"].append("preserved_provenance_unverified")
        if isinstance(result, dict) and job == "gdelt_geo":
            successful = result.get("slots_pulled", [])
            failed = result.get("slots_failed", [])
            changes["coverage"] = {"successful_slots": len(successful), "failed_slots": len(failed),
                                   "last_successful_slot": max(successful) if successful else None}
        return self.update(job, generation, changes)

    def publish(self, job, generation, path, payload, evidence=None):
        path = Path(path).resolve()
        expected = (self.root / REGISTRY[job]).resolve()
        if path != expected:
            return False
        if read_json(path) != payload:
            return self.update(job, generation, {"publish_status": "conflict",
                                                 "reason_codes": ["artifact_publish_conflict"]})
        good = valid_artifact(job, payload)
        record = read_json(self.path(job))
        if evidence is None:
            evidence = record.get("source_evidence", {}) if record.get("generation") == generation else {}
        flag = evidence.get("provider_time_present") if isinstance(evidence, dict) else None
        flag = flag if isinstance(flag, bool) and job in PROVIDER_TIME_JOBS else None
        value = source_time(payload.get("as_of")) if isinstance(payload, dict) and good else None
        if job in PROVIDER_TIME_JOBS and flag is not True:
            value = None  # Never label fallback-now or unverified time as an upstream timestamp.
        changes = {"publish_status": "ok" if good else "unavailable",
                   "published_generation": generation, "last_publish_at": iso(self.clock()),
                   "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                   "source_as_of": value, "published_provider_time_present": flag,
                   "previous_good_preserved": False}
        return self.update(job, generation, changes)

    def preserve(self, job, generation, path, payload):
        """Called only after the collector's original cache predicate accepts it.

        Never promotes this to a current fetch/publication or invents last_good/time.
        """
        path = Path(path).resolve()
        if path != (self.root / REGISTRY[job]).resolve() or not valid_artifact(job, payload):
            return False
        with file_lock(self.path(job).with_suffix(".lock")):
            record = read_json(self.path(job))
            if (record.get("generation") != generation
                    or record.get("publish_status") not in ("pending", "not_published")
                    or read_json(path) != payload):
                return False
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            reasons = list(record.get("reason_codes", [])) + ["previous_good_preserved"]
            if record.get("artifact_sha256") != digest:
                # Accepted legacy/external cache bytes do not prove upstream provenance.
                record.update(source_as_of=None, published_provider_time_present=None,
                              published_generation=None)
                reasons.append("preserved_provenance_unverified")
            record.update(publish_status="preserved", previous_good_preserved=True,
                          artifact_sha256=digest, reason_codes=sorted(set(reasons)))
            atomic_json(self.path(job), record)
        return True


class Recorder:
    """Telemetry failure must not change the existing collector return contract."""
    def __init__(self, job, root=None, clock=time.time):
        self.job = job
        self.store = HealthStore(root or data_root(), clock)
        policy = load_policy(self.store.root)
        self.enabled = (job in REGISTRY and policy.get("enabled") is True
                        and activation_valid(policy, clock()))
        self.generation = None
        self.evidence = {}

    def safe(self, method, *args):
        if not self.enabled:
            return None
        try:
            return method(*args)
        except Exception as error:
            logging.warning("feed_health %s: %s", self.job, type(error).__name__)
            return None  # No URLs, credentials or arbitrary exception text in health output.

    def begin(self):
        self.evidence = {}
        self.generation = self.safe(self.store.begin, self.job)

    def note_time(self, valid):
        self.evidence["provider_time_present"] = (
            self.evidence.get("provider_time_present", True) and bool(valid))

    def finish(self, result):
        if self.generation is not None:
            self.safe(self.store.finish, self.job, self.generation, result, dict(self.evidence))

    def publish(self, path, payload):
        if self.generation is not None:
            # Also works when collect() publishes before finish() persists source_evidence.
            self.safe(self.store.publish, self.job, self.generation, path, payload, dict(self.evidence))

    def publish_failed(self):
        if self.generation is not None:
            self.safe(self.store.update, self.job, self.generation,
                      {"publish_status": "failed", "reason_codes": ["publish_failed"]})

    def preserve(self, path, payload):
        if self.generation is not None:
            self.safe(self.store.preserve, self.job, self.generation, path, payload)


def public_feed(store, job, scheduler, paused, now):
    record = read_json(store.path(job))
    path = store.root / REGISTRY[job]
    payload = read_json(path)
    valid = valid_artifact(job, payload)
    reasons = list(record.get("reason_codes", [])) if record.get("schema_version") == SCHEMA else ["health_record_missing"]
    attempt = timestamp(record.get("last_attempt_at"))
    triggered = scheduler.get(job, {}).get("last_run_ts")
    missing = (record.get("schema_version") != SCHEMA or attempt is None or attempt > now + 300
               or record.get("publish_status") == "conflict")
    if (job not in paused and isinstance(triggered, (int, float)) and math.isfinite(triggered)
            and now - triggered > 60 and (attempt is None or triggered - attempt > 1)):
        missing = True
        reasons.append("new_attempt_record_missing")
    if valid and record.get("artifact_sha256"):
        if hashlib.sha256(path.read_bytes()).hexdigest() != record["artifact_sha256"]:
            missing = True
            reasons.append("artifact_record_mismatch")
    fetch = record.get("fetch_status", "unknown") if not missing else "unknown"
    current_publish = (record.get("publish_status") == "ok"
                       and record.get("published_generation") == record.get("generation"))
    availability = ("unavailable" if not valid else
                    ("available" if not missing and fetch in ("ok", "partial") and current_publish else "cached"))
    freshness = "unknown"
    age = None
    if job == "news" and valid:
        stamp = timestamp(payload.get("updated"))
        if stamp is not None and stamp <= now + 300:
            age = max(0, now - stamp)
            freshness = "stale" if age >= 4 * 3600 else ("unknown" if age >= 2 * 3600 else "fresh")
            if 2 * 3600 <= age < 4 * 3600:
                reasons.append("news_content_delayed_2h_4h")
    if missing:
        health = "unknown"
    elif not valid:
        health = "unavailable"
    elif freshness == "stale":
        health = "stale"
    elif fetch in ("failed", "blocked", "partial") or record.get("publish_status") == "failed":
        health = "degraded"
    elif freshness == "fresh" and fetch == "ok":
        health = "ok"
    else:
        health = "unknown"
        reasons.append("content_freshness_unverified")
    time_evidence = published_time_evidence(job, record)
    if time_evidence["provider_time_present"] is False:
        reasons.append("provider_time_fallback")
    elif job in PROVIDER_TIME_JOBS and time_evidence["provider_time_present"] is None:
        reasons.append("provider_time_unverified")
    return {"job_id": job, "fetch_status": fetch, "availability": availability,
            "publish_status": record.get("publish_status", "unknown") if not missing else "unknown",
            "previous_good_preserved": not missing and record.get("previous_good_preserved") is True,
            "freshness": freshness, "data_health": health, "reason_codes": sorted(set(reasons)),
            "last_attempt_at": record.get("last_attempt_at"), "last_good_at": record.get("last_good_at"),
            "last_fetch_success_at": record.get("last_fetch_success_at"),
            **time_evidence, "age_seconds": age,
            "paused": job in paused, "coverage": record.get("coverage")}


def route_digest(policy):
    value = {key: policy.get(key) for key in ("endpoint_ids", "proxy_url", "rule_fingerprint")}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def route_verified(policy, proof, now):
    ids = policy.get("endpoint_ids", [])
    return (len(ids) == 2 and len(set(ids)) == 2 and all(item in ENDPOINTS for item in ids)
            and bool(policy.get("rule_fingerprint")) and proof.get("route") == "PROXY"
            and proof.get("policy_digest") == route_digest(policy)
            and isinstance(proof.get("valid_until"), (int, float)) and proof["valid_until"] > now)


class Monitor:
    def __init__(self, root, clock=time.time, probe=None, sender=None):
        self.store = HealthStore(root, clock)
        self.clock, self.probe, self.sender = clock, probe, sender

    def event(self, state, kind, counts, now):
        path = self.store.states / "notification_state.json"
        key = state["episode_id"] + ":" + kind
        with file_lock(path.with_suffix(".lock")):
            ledger = read_json(path)
            entry = ledger.get(key, {"attempts": 0, "status": "pending"})
            if entry.get("status") in ("server_acknowledged", "suppressed") or entry["attempts"] >= 2:
                return entry
            if self.sender is None:
                entry.update(status="disabled")
                ledger[key] = entry
                atomic_json(path, ledger)
                return entry
            entry.update(attempts=entry["attempts"] + 1, status="inflight")
            entry.setdefault("body", "episode=" + state["episode_id"] + "; event=" + kind
                             + "; monitored=10; counts=" + json.dumps(counts, sort_keys=True))
            ledger[key] = entry
            atomic_json(path, ledger)
        try:
            receipt = bounded_call(self.sender, 8, "外源健康 " + kind, entry["body"])
            status = receipt.get("status", "unknown") if isinstance(receipt, dict) else "unknown"
        except Exception:
            status = "unknown"
        if status not in ("server_acknowledged", "failed", "unknown", "disabled"):
            status = "unknown"
        with file_lock(path.with_suffix(".lock")):
            ledger = read_json(path)
            current = ledger.get(key, {})
            if current.get("attempts") == entry["attempts"]:
                current.update(status=status, updated_at=iso(now))
                ledger[key] = current
                atomic_json(path, ledger)
        return read_json(path).get(key, {"status": "unknown", "attempts": entry["attempts"]})

    def drain_event(self, state, path, now):
        pending = state.get("pending_events", [])
        if not pending:
            return
        event = pending[0]
        receipt = self.event({"episode_id": event["episode_id"]}, event["kind"], event["counts"], now)
        if (receipt.get("status") in ("server_acknowledged", "disabled", "suppressed")
                or receipt.get("attempts", 0) >= 2):
            state["pending_events"] = pending[1:]
            state["last_notification"] = {"key": event["episode_id"] + ":" + event["kind"],
                                          "status": receipt.get("status"), "attempts": receipt.get("attempts", 0)}
            atomic_json(path, state)

    def cycle(self):
        policy = load_policy(self.store.root)
        if policy.get("enabled") is not True:
            return {"status": "disabled", "covered_sources": 10, "proxy_state": "UNKNOWN"}
        if not activation_valid(policy, self.clock()):
            return {"status": "unknown", "reason": "activation_missing_or_invalid",
                    "covered_sources": 10, "proxy_state": "UNKNOWN", "feeds": {}}
        with file_lock(self.store.states / ".monitor.lock", timeout=0):
            now = self.clock()
            scheduler = read_json(self.store.root / "scheduler_state.json")
            paused = set(read_json(self.store.root / "control_pause.json").get("paused", []))
            feeds = {job: public_feed(self.store, job, scheduler, paused, now) for job in REGISTRY}
            counts = {name: sum(feed["data_health"] == name for feed in feeds.values())
                      for name in ("ok", "degraded", "unavailable", "stale", "unknown")}
            path = self.store.states / "proxy_state.json"
            state = read_json(path)
            state.setdefault("episode_id", uuid.uuid4().hex)
            state.setdefault("pending_events", [])
            before = state.get("state", "UNKNOWN")
            requests = [stamp for stamp in state.get("request_times", [])
                        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                        and math.isfinite(stamp) and 0 <= now - stamp < 86400]
            state.update(updated_at=iso(now), request_times=requests)
            event = None
            if policy.get("operator_hold") is True:
                if before == "UP":
                    state.update(episode_id=uuid.uuid4().hex, outage_origin="operator_hold")
                state.setdefault("outage_origin", "operator_hold")
                state.update(state="DOWN", reason="user_confirmed_hold", bad_cycles=0, good_cycles=0,
                              operator_hold=True, notification_status="suppressed")
                if state["pending_events"]:
                    state["last_notification"] = {"status": "suppressed", "reason": "operator_hold",
                                                  "count": len(state["pending_events"])}
                    state["pending_events"] = []
            elif policy.get("active_probe") is not True or self.probe is None:
                state.update(state="UNKNOWN", reason="active_probe_disabled", operator_hold=False,
                             bad_cycles=0, good_cycles=0)
            elif not route_verified(policy, read_json(self.store.states / "route_validation.json"), now):
                state.update(state="UNKNOWN", reason="route_unverified", operator_hold=False,
                             bad_cycles=0, good_cycles=0)
            elif len(requests) + 3 > 864:
                state.update(state="UNKNOWN", reason="request_budget_exhausted", operator_hold=False,
                             bad_cycles=0, good_cycles=0)
            else:
                # Probe is an injected transport. This candidate CLI never selects a live transport.
                replies = []
                deadline = time.monotonic() + 12
                for endpoint in policy["endpoint_ids"]:
                    state["request_times"].append(now)  # Include failed calls in the request budget.
                    atomic_json(path, state)
                    try:
                        remaining = min(3, deadline - time.monotonic())
                        if remaining <= 0:
                            raise TimeoutError("probe_cycle_deadline")
                        replies.append(bounded_call(self.probe, remaining, endpoint, True) is True)
                    except Exception:
                        replies.append(False)
                good = all(replies)
                bad = not any(replies)
                if bad and before == "UP":
                    state.update(episode_id=uuid.uuid4().hex, outage_origin="automatic")
                state.update(operator_hold=False, bad_cycles=(int(state.get("bad_cycles", 0)) + 1 if bad else 0),
                             good_cycles=(int(state.get("good_cycles", 0)) + 1 if good else 0))
                if bad:
                    state["request_times"].append(now)
                    atomic_json(path, state)
                    try:
                        remaining = min(3, deadline - time.monotonic())
                        if remaining <= 0:
                            raise TimeoutError("probe_cycle_deadline")
                        direct = bounded_call(self.probe, remaining, policy["endpoint_ids"][0], False) is True
                    except Exception:
                        direct = False
                    state["reason"] = "proxy_path_failed" if direct else "external_connectivity_unknown"
                    state["state"] = "DOWN" if state["bad_cycles"] >= 2 else "SUSPECT"
                elif good:
                    state["state"] = "UP" if state["good_cycles"] >= 2 else "RECOVERING"
                    state["reason"] = "verified_endpoint_samples"
                else:
                    state.update(state="SUSPECT", reason="partial_endpoint_failure")
                if state["state"] == "DOWN" and before != "DOWN":
                    event = "verification_failed" if state.get("outage_origin") == "operator_hold" else "outage"
                elif state["state"] == "UP" and before != "UP":
                    event = "recovered"
            if event:
                # Commit intent with the transition, before any summary or sender call.
                key = state["episode_id"] + ":" + event
                if not any(item["episode_id"] + ":" + item["kind"] == key for item in state["pending_events"]):
                    state["pending_events"].append({"episode_id": state["episode_id"], "kind": event,
                                                    "counts": dict(counts), "created_at": iso(now)})
            atomic_json(path, state)
            summary = {"schema_version": SCHEMA, "checked_at": iso(now), "covered_sources": 10,
                       "counts": counts, "feeds": feeds, "proxy_state": state["state"],
                       "proxy_reason": state.get("reason"), "operator_hold": bool(state.get("operator_hold")),
                       "request_count_24h": len(state.get("request_times", [])), "billing_bytes": None}
            atomic_json(self.store.root / "feed_degradation.json", summary)
            if policy.get("operator_hold") is not True:
                self.drain_event(state, path, now)
            return summary


class FixedHTTPProbe:
    """Fixed lightweight endpoints only; selected solely after an explicit future live gate.

    Monitor still requires bound route proof and executes this in a 3s owned worker.
    A session factory is injectable for offline tests; no manager/subscription API is used.
    """
    def __init__(self, policy, session_factory=None):
        self.policy = policy
        self.session_factory = session_factory
        self.allowed_proxy_hosts = {"127.0.0.1"}
        try:
            from optim_config import PROXY_URL
            configured = urlsplit(PROXY_URL)
            if (configured.scheme in ("http", "https") and configured.hostname
                    and configured.port == 7890 and not configured.username and not configured.password):
                self.allowed_proxy_hosts.add(configured.hostname)
            elif PROXY_URL:
                logging.warning("feed_health trusted proxy configuration invalid; loopback-only")
        except (ImportError, AttributeError, TypeError, ValueError):
            logging.warning("feed_health trusted proxy configuration unavailable; loopback-only")

    def __call__(self, endpoint, via_proxy):
        if endpoint not in ENDPOINTS:
            raise ValueError("endpoint_not_allowlisted")
        proxies = {}
        if via_proxy:
            proxy = self.policy.get("proxy_url", "")
            parsed = urlsplit(proxy)
            if (parsed.scheme not in ("http", "https") or parsed.username or parsed.password
                    or parsed.hostname not in self.allowed_proxy_hosts
                    or parsed.port != 7890):
                raise ValueError("proxy_not_allowlisted")
            proxies = {"http": proxy, "https": proxy}
        if self.session_factory is None:
            import requests
            factory = requests.Session
        else:
            factory = self.session_factory
        client = factory()
        client.trust_env = False
        response = None
        try:
            response = client.get(ENDPOINTS[endpoint], proxies=proxies, timeout=3,
                                  stream=True, allow_redirects=False, verify=True)
            if endpoint == "gstatic_204":
                return response.status_code == 204
            if response.status_code != 200:
                return False
            body = next(response.iter_content(chunk_size=1024), b"")
            return bool(body) and b".export.CSV.zip" in body and len(body) <= 1024
        except Exception:
            return False
        finally:
            if response is not None:
                response.close()
            client.close()


def summary_structure_valid(result):
    names = {"ok", "degraded", "unavailable", "stale", "unknown"}
    feeds, counts = result.get("feeds"), result.get("counts")
    if (result.get("schema_version") != SCHEMA or result.get("covered_sources") != 10
            or not isinstance(feeds, dict) or set(feeds) != set(REGISTRY)
            or not isinstance(counts, dict) or set(counts) != names):
        return False
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in counts.values()):
        return False
    if any(not isinstance(feed, dict) or feed.get("job_id") != job
           or feed.get("data_health") not in names for job, feed in feeds.items()):
        return False
    return all(counts[name] == sum(feed["data_health"] == name for feed in feeds.values()) for name in names)


def read_summary(root, now=None):
    now = time.time() if now is None else now
    policy = load_policy(root)
    if policy.get("enabled") is not True:
        return {"status": "disabled", "covered_sources": 10, "proxy_state": "UNKNOWN", "feeds": {}}
    result = read_json(Path(root) / "feed_degradation.json")
    checked = timestamp(result.get("checked_at"))
    activated = timestamp(policy.get("activated_at"))
    if (not activation_valid(policy, now) or not summary_structure_valid(result)
            or checked is None or checked < activated or checked > now + 300
            or now - checked > 900):
        return {"status": "unknown", "covered_sources": 10, "proxy_state": "UNKNOWN", "feeds": {}}
    return dict(result, status="ok")


def watchdog(root, now=None):
    now = time.time() if now is None else now
    policy = load_policy(root)
    if policy.get("enabled") is not True:
        return [("INFO", "feed_health: disabled")]
    if not activation_valid(policy, now):
        return [("WARN", "feed_health: activation missing/invalid; monitor and telemetry disabled")]
    summary = read_json(Path(root) / "feed_degradation.json")
    checked = timestamp(summary.get("checked_at"))
    scheduler = read_json(Path(root) / "scheduler_state.json")
    activated = timestamp(policy.get("activated_at"))
    if (checked is None or checked < activated) and 0 <= now - activated <= 600:
        return [("INFO", "feed_health: initial two-cycle startup grace")]
    if MONITOR_JOB not in scheduler.get("jobs", []):
        return [("CRIT", "feed_health: monitor job missing")]
    if checked is None or checked < activated or checked > now + 300 or not summary_structure_valid(summary):
        return [("CRIT", "feed_health: missing/invalid summary")]
    job = scheduler.get(MONITOR_JOB, {})
    triggered = job.get("last_run_ts")
    if (not isinstance(triggered, (int, float)) or isinstance(triggered, bool)
            or not math.isfinite(triggered) or triggered > now + 300):
        return [("CRIT", "feed_health: monitor trigger missing/invalid")]
    if job.get("last_ok") is False:
        return [("CRIT", "feed_health: monitor process failed")]
    if now - triggered > 60 and checked < triggered - 60:
        return [("CRIT", "feed_health: triggered run has no matching complete summary")]
    age = now - checked
    age = max(age, now - triggered)
    return [("CRIT" if age > 1800 else ("WARN" if age > 900 else "OK"),
             "feed_health: summary age=" + str(int(age)) + "s; known hold does not suppress watchdog")]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="local state only, no HTTP or ntfy")
    parser.add_argument("--allow-network", action="store_true", help="future release gate; policy must also explicitly allow")
    args = parser.parse_args()
    root = data_root()
    policy = load_policy(root)
    probe = sender = None
    # Two independent opt-ins. Scheduler candidate always passes --dry-run.
    if args.allow_network and not args.dry_run and policy.get("allow_live_requests") is True:
        probe = FixedHTTPProbe(policy)
        if policy.get("allow_live_notifications") is True:
            from ntfy_utils import push_text_checked
            sender = push_text_checked
    try:
        result = bounded_call(Monitor(root, probe=probe, sender=sender).cycle, 30)
        print(json.dumps({"status": result.get("status", "local_only"),
                          "covered_sources": result.get("covered_sources"),
                          "proxy_state": result.get("proxy_state")}, ensure_ascii=False))
    except TimeoutError:
        print("feed_health: another monitor owns lock; skipped")


if __name__ == "__main__":
    main()
