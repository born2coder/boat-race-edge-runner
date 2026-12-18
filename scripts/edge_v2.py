#!/usr/bin/env python3
"""Full120 prospective observer; raw observations are immutable and versioned."""
from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import boatcast_program, edge_shadow, prepare_forward, edge_official, build_fixture
from scripts.edge_v2_model import predict_full
from scripts.edge_v2_metrics import VERSION, PHASES, comparison, aggregate_days, snapshot_hash, snapshot_deadline, iso

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state" / "edge_v2"
SITE = "https://boat-race-edge-runner.vercel.app"
WINDOWS = {"t30": (35, 27), "t20": (25, 17), "t15": (17, 13), "t10": (12, 8), "t5": (7, 2)}


class RaceCardsPending(RuntimeError):
    """The upstream daily cards have not arrived; no inference is possible yet."""


def require_race_cards(data, date):
    path = prepare_forward._day_path(data, "programs/race_cards", date)
    if not path.exists():
        raise RaceCardsPending(f"No race cards for {date}")
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        if not rows.fieldnames or "レースコード" not in rows.fieldnames:
            raise ValueError("Invalid race card header")
        if next(rows, None) is None:
            raise RaceCardsPending(f"No race cards for {date}")


def utcnow():
    return datetime.now(timezone.utc)


def raw_id(value):
    return str(value).replace("BR:", "").replace(":", "")


class InvalidOfficialOdds(ValueError):
    """Reject the entire source grid and retain bounded public evidence."""
    def __init__(self, odds, timing):
        super().__init__("Invalid odds")
        invalid = [(combination, value) for combination, value in odds.items()
                   if not 0 < value <= 100000]
        self.evidence = {**timing, "invalid_count": len(invalid),
                         "invalid_samples": [{"combination": str(c)[:12], "value": str(v)[:32]}
                                             for c, v in invalid[:5]]}


def phase_due(race, now):
    minutes = (iso(race["start_at"]) - now).total_seconds() / 60
    return next((phase for phase, (high, low) in WINDOWS.items()
                 if low <= minutes <= high and phase not in race.get("snapshots", {})
                 and phase not in race.get("forward_skipped_phases", {})), None)


def fetch_grid(race, verify_identity=False):
    started = utcnow()
    url = edge_shadow.ODDS_URL.format(date=race["race_date"].replace("-", ""),
                                      venue=int(race["venue_code"]), race_no=race["race_no"])
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 FuneNoKotowari/2.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    # A brief official-site transport interruption must not consume a
    # prospective phase. Retry once inside the same window; a second failure
    # still reaches the daily transport guard unchanged.
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                html = response.read().decode("utf-8")
            break
        except urllib.error.HTTPError as error:
            if error.code != 403 or attempt:
                raise
        except (TimeoutError, urllib.error.URLError):
            if attempt:
                raise
        time.sleep(2)
    if verify_identity:
        edge_official.document(html, race, "odds3t")
    odds, official = edge_shadow.parse_odds_html(html)
    finished = utcnow()
    timing = {"request_started_at": started.isoformat(), "observed_at": finished.isoformat(),
              "official_update_time": official, "source_sha256": prepare_forward._sha_bytes(html.encode())}
    if verify_identity:
        timing["race_identity_verified"] = race["race_id"]
    if any(not 0 < value <= 100000 for value in odds.values()):
        raise InvalidOfficialOdds(odds, timing)
    return odds, timing


def capture(race, phase, grid, models, computed_at):
    odds, timing = grid
    observed = iso(timing["observed_at"])
    high, low = WINDOWS[phase]
    minutes = (iso(race["start_at"]) - observed).total_seconds() / 60
    if not low <= minutes <= high:
        raise ValueError("Request completed outside its prospective window")
    if not timing["official_update_time"]:
        raise ValueError("Official odds timestamp missing")
    # BOAT RACE emits single-digit morning hours, e.g. "8:18".
    official = datetime.strptime(race["race_date"] + " " + timing["official_update_time"] + " +0900", "%Y-%m-%d %H:%M %z")
    age = (observed - official).total_seconds()
    if age < -60 or age > 300:
        raise ValueError("Official odds are stale or from the future")
    morning = models["morning"]
    if morning is None:
        raise ValueError("Morning distribution missing")
    exhibition = models.get("exhibition")
    combos = morning["combinations"]
    if exhibition and exhibition["combinations"] != combos:
        raise ValueError("Model combination ordering differs")
    snapshot = {
        "version": VERSION, "race_id": race["race_id"], "phase": phase, **timing,
        "computed_at": computed_at, "minutes_before": minutes, "close_at": race["start_at"],
        "combinations": combos, "odds": [odds[c] for c in combos],
        "morning": morning["probabilities"],
        "exhibition": exhibition["probabilities"] if exhibition else None,
        "exhibition_source_ready_at": exhibition["source_ready_at"] if exhibition else None,
        "exhibition_status": "available" if exhibition else race.get("preview_status", "source_not_ready"),
        "model_bundle_sha256": prepare_forward.MODEL_SHA256,
    }
    snapshot["snapshot_id"] = snapshot_hash(snapshot)
    # setdefault preserves the first observation across restarts/retries.
    race.setdefault("snapshots", {}).setdefault(phase, snapshot)
    return snapshot


def public_json(path):
    with urllib.request.urlopen(SITE + path, timeout=15) as response:
        return json.load(response)


def refresh_results(state):
    response = public_json("/api/edge/v2/results?date=" + state["date"])
    for result in response.get("results", []):
        race = state["races"].get(raw_id(result["race_id"]))
        if race:
            # Full-grid final odds and official payout are different evidence.
            if race.get("result") and race["result"] != result:
                race.setdefault("result_corrections", []).append({"previous": race["result"], "at": utcnow().isoformat()})
            race["result"] = result


def final_grid(race, grid):
    odds, timing = grid
    result = race.get("result")
    if not result or iso(timing["observed_at"]) <= iso(race["start_at"]):
        raise ValueError("Result is required before labeling final odds")
    from scripts.edge_calibration import COMBOS, finite
    if set(odds) != COMBOS or not all(finite(value, 0, 100000) for value in odds.values()):
        raise ValueError("Final grid must contain all 120 valid odds")
    if result.get("cancelled") or result.get("refunded_lanes"):
        raise ValueError("Nonstandard results are excluded from final-odds calibration")
    # Never pass a still-moving pre-close grid off as confirmed odds.
    if abs(odds.get(result["combination"], -1) * 100 - result["payout_per_100_yen"]) > 0.01:
        raise ValueError("Closing grid does not match official winning payout")
    race.setdefault("final", {**timing, "odds": odds, "validation": "official-result-payout-match"})


def progress(state, now):
    races = list(state["races"].values())
    return {"scheduled": len(races), "checked": sum(bool(r.get("snapshots")) for r in races),
            "phases": {p: sum(p in r.get("snapshots", {}) for r in races) for p in PHASES},
            "missed": {p: sum(p not in r.get("snapshots", {}) and
                                 (iso(r["start_at"]) - now).total_seconds() / 60 < WINDOWS[p][1]
                                 for r in races) for p in PHASES},
            "final_grids": sum(bool(r.get("final")) for r in races),
            "results": sum(bool(r.get("result")) for r in races),
            "pending_results": sum(not r.get("result") and iso(r["start_at"]) < now for r in races),
            "exhibition": {p: sum(r.get("snapshots", {}).get(p, {}).get("exhibition") is not None for r in races) for p in PHASES},
            "result_error": state.get("result_error"),
            "last_tick_at": state.get("last_tick_at"), "last_error": state.get("last_error")}


def write_state(state):
    path = STATE / "days" / (state["date"] + ".json")
    prepare_forward._atomic_json(path, state)
    summary = {"date": state["date"], "version": VERSION, "progress": progress(state, utcnow()),
               "comparison": comparison(list(state["races"].values()))}
    prepare_forward._atomic_json(STATE / "summaries" / (state["date"] + ".json"), summary)
    days = [json.loads(p.read_text()) for p in sorted((STATE / "summaries").glob("*.json"), reverse=True)]
    prepare_forward._atomic_json(STATE / "index.json", {"version": VERSION,
        "updated_at": utcnow().isoformat(), "days": [{"date": d["date"], "progress": d["progress"]} for d in days],
        "comparison": aggregate_days(days)})
    return path


def confirm_publication(state, revision):
    """Acknowledge only snapshots read back from the public production data branch.

    The owner's site middleware protects /api/edge/v2/receipt, so the watcher
    cannot call it. The site itself reads this same public edge-data branch.
    Use the immutable commit just pushed to the branch, as the site does after
    resolving its branch revision. Never use a mutable CDN branch alias here.
    """
    repository = os.environ.get("GITHUB_REPOSITORY", "born2coder/boat-race-edge-runner")
    if not all(part and part.replace("-", "").replace("_", "").isalnum()
               for part in repository.split("/")) or len(repository.split("/")) != 2:
        raise ValueError("Invalid repository for publication receipt")
    if len(state["date"]) != 10 or not state["date"].replace("-", "").isdigit():
        raise ValueError("Invalid publication date")
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError("Invalid published revision")
    url = (f"https://raw.githubusercontent.com/{repository}/{revision}/"
           f"state/edge_v2/days/{state['date']}.json?receipt={time.time_ns()}")
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    # Allow a slow immutable public read without issuing another request.
    # This is not the application ingestion endpoint; its budget is unchanged.
    with urllib.request.urlopen(request, timeout=45) as response:
        published = json.load(response)
    if published.get("date") != state["date"] or published.get("version") != VERSION:
        raise ValueError("Published observation does not match requested day")
    confirmed = {snapshot["snapshot_id"] for race in published.get("races", {}).values()
                 for snapshot in race.get("snapshots", {}).values()}
    served = utcnow().isoformat()
    for race in state["races"].values():
        for snapshot in race.get("snapshots", {}).values():
            if snapshot["snapshot_id"] in confirmed:
                race.setdefault("receipts", {}).setdefault(snapshot["snapshot_id"], served)
    return {"storage_branch": "edge-data", "served_at": served,
            "snapshot_ids": sorted(confirmed)}


class Observer:
    def __init__(self, session):
        self.use_boatcast = False
        self.session = session
        self.models = None
        self.frozen_date = None
        self.preview_cache = {}
        self.archive_checks = {}
        self.official_deadlines = {}

    def apply_schedule(self, source, bundle, races):
        evidence = bundle["evidence"]
        for race in races.values():
            if (race["race_date"] != source["race_date"] or race["venue_code"] != source["venue_code"]
                    or race.get("result")):
                continue
            previous = race.get("deadline_evidence")
            if previous and iso(previous["obtained_at"]) >= iso(evidence["obtained_at"]):
                continue
            clock = bundle["deadlines"][int(race["race_no"])]
            deadline = f"{race['race_date']}T{clock}:00+09:00"
            if iso(deadline) != iso(race["start_at"]):
                # Freeze the old assessment boundary outside immutable raw snapshots.
                for snapshot in race.get("snapshots", {}).values():
                    race.setdefault("snapshot_deadlines", {}).setdefault(
                        snapshot["snapshot_id"], snapshot_deadline(race, snapshot))
                race.setdefault("deadline_changes", []).append({
                    "previous": race["start_at"], "current": deadline, "evidence": evidence})
            race["start_at"], race["start_time_jst"] = deadline, clock
            race["deadline_evidence"] = evidence
            self.official_deadlines[raw_id(race["race_id"])] = clock

    def overlay_deadlines(self, data, date):
        """Update only the disposable input checkout, before the frozen loader runs."""
        import pandas as pd
        if not self.official_deadlines:
            return
        path = prepare_forward._day_path(data, "programs/title", date)
        titles = pd.read_csv(path, dtype={"レースコード": str})
        clocks = titles["レースコード"].map(self.official_deadlines)
        titles.loc[clocks.notna(), "電話投票締切予定"] = clocks[clocks.notna()]
        titles.to_csv(path, index=False)

    def overlay_previews(self, data, date, due, races):
        """Fresh official inputs, obtained before inference; never backfill old snapshots."""
        import pandas as pd
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(edge_official.fetch_preview_bundle, races[rid]): rid for rid in due}
            for future in as_completed(futures):
                rid = futures[future]
                try:
                    bundle = future.result()
                    self.apply_schedule(races[rid], bundle, races)
                    preview = bundle["preview"]
                    if preview is None:
                        raise ValueError(bundle["error"])
                    if iso(preview["evidence"]["obtained_at"]) >= iso(races[rid]["start_at"]):
                        raise ValueError("Preview arrived after closing")
                    self.preview_cache[rid] = preview
                    races[rid]["preview_status"] = "official_source_ready"
                    races[rid].pop("preview_error", None)
                    phase = phase_due(races[rid], utcnow())
                    if phase:
                        races[rid].setdefault("preview_observations", {})[phase] = preview
                except Exception as error:
                    races[rid]["preview_status"] = "official_source_unavailable"
                    races[rid]["preview_error"] = {"at": utcnow().isoformat(), "reason": str(error)[:160]}
        for source in ("tkz", "stt", "sui"):
            path = prepare_forward._day_path(data, "previews/" + source, date)
            existing = pd.read_csv(path, dtype={"レースコード": str}) if path.exists() else pd.DataFrame()
            rows = [v[source] for rid, v in self.preview_cache.items() if rid in due]
            if rows:
                combined = pd.concat([existing, pd.DataFrame(rows)], ignore_index=True)
                combined["レースコード"] = combined["レースコード"].astype(str)
                path.parent.mkdir(parents=True, exist_ok=True)
                combined.drop_duplicates("レースコード", keep="last").to_csv(path, index=False)

    def load(self, date):
        if not self.use_boatcast:
            try:
                data = prepare_forward._clone_data(self.session / "boatracecsv", date)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                self.use_boatcast = True
                print("Public CSV checkout unavailable; reading the BOATCAST program", flush=True)
        if self.use_boatcast:
            data = boatcast_program.refresh(self.session / "boatcast", date)
        require_race_cards(data, date)
        self.overlay_deadlines(data, date)
        extracted = self.session / "model"
        if not extracted.exists():
            encrypted, plain = self.session / prepare_forward.MODEL_FILENAME, self.session / "model.tar.gz"
            prepare_forward._download_model(encrypted)
            prepare_forward._decrypt_model(encrypted, plain)
            prepare_forward._safe_extract(plain, extracted)
        if str(extracted) not in sys.path:
            sys.path.insert(0, str(extracted))
        from edge_research import hybrid_forward, models
        if self.models is None:
            self.manifest, self.models, _, _ = hybrid_forward.load_frozen(extracted / "artifacts/frozen_w_morning_badge_v1")
        self.hybrid, self.module = hybrid_forward, models
        if date < self.manifest["genuine_forward_not_before"]:
            raise ValueError("Date precedes model forward boundary")
        return data, prepare_forward._load_service_day_compatible(hybrid_forward, data, date)

    def tick(self, state, max_observations=None):
        import pandas as pd
        self.official_deadlines = {raw_id(r["race_id"]): r["start_time_jst"]
                                   for r in state["races"].values() if r.get("deadline_evidence")}
        data, schedule = self.load(state["date"])
        now = utcnow()
        cards, titles = prepare_forward._load_cards(data, state["date"])
        for _, frame in schedule.iterrows():
            raw = str(frame["race_id"])
            race = prepare_forward._race_record(frame, cards, titles)
            if raw not in state["races"]:
                # Keep missing/scratched races in coverage, but do not forecast them.
                state["races"][raw] = {k: v for k, v in race.items() if k != "entries"}
                state["races"][raw]["eligible_roster"] = prepare_forward._race_is_publishable(race)
                state["races"][raw]["snapshots"] = {}
            # Cards can become complete after the first schedule read.
            state["races"][raw]["eligible_roster"] = prepare_forward._race_is_publishable(race)
            state["races"][raw]["roster"] = [{"lane_no": e["lane_no"], "racer_id": e["racer_id"]} for e in race["entries"]]
        due = {rid: phase_due(r, now) for rid, r in state["races"].items() if r.get("eligible_roster")}
        due = {rid: phase for rid, phase in due.items() if phase}
        if max_observations is not None:
            # Bound capture before network/model work. Deferred races stay due
            # and are captured fresh on a later tick, never queued as old odds.
            ordered = sorted(due, key=lambda rid: (state["races"][rid]["start_at"], rid))
            due = {rid: due[rid] for rid in ordered[:max_observations]}
        morning, exhibition = {}, {}
        if due:
            self.overlay_previews(data, state["date"], due, state["races"])
            self.overlay_deadlines(data, state["date"])
            # A changed deadline can move this request into another phase, or outside
            # every window. Do not consume a phase using the old schedule or retry POSTs.
            due = {rid: phase_due(state["races"][rid], utcnow()) for rid in due}
            due = {rid: phase for rid, phase in due.items() if phase}
            refreshed = prepare_forward._load_service_day_compatible(self.hybrid, data, state["date"])
            exhibition_frame = refreshed[refreshed["race_id"].astype(str).isin(due)].copy()
            morning = predict_full(exhibition_frame, self.models["morning"], self.hybrid, self.module,
                                   "morning", pd.Timestamp(utcnow()))
            rejected = {}
            exhibition = predict_full(exhibition_frame, self.models["exhibition"], self.hybrid, self.module,
                                      "exhibition", pd.Timestamp(utcnow()), diagnostics=rejected)
            for rid in due:
                if rid not in exhibition:
                    reason = rejected.get(rid, "model_input_incomplete")
                    state["races"][rid].setdefault("exhibition_rejections", {})[due[rid]] = reason
                    state["races"][rid]["preview_status"] = reason
        computed_at = utcnow().isoformat()
        # Fetch pre-race snapshots first; result recovery must not delay them.
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(fetch_grid, state["races"][rid]): rid for rid in due}
            for future in as_completed(futures):
                rid = futures[future]
                try:
                    capture(state["races"][rid], due[rid], future.result(),
                            {"morning": morning.get(rid), "exhibition": exhibition.get(rid)}, computed_at)
                    state["races"][rid].get("errors", {}).pop(due[rid], None)
                except Exception as error:
                    state["races"][rid].setdefault("errors", {})[due[rid]] = {"at": utcnow().isoformat(), "reason": str(error)[:180]}
                    if isinstance(error, InvalidOfficialOdds):
                        state["races"][rid]["errors"][due[rid]]["evidence"] = error.evidence
        state["last_tick_at"] = utcnow().isoformat()
        state["last_error"] = None

    def settle(self, state):
        if not state["races"]:
            # Before the schedule is loaded, there are no results to recover.
            state["result_error"] = None
            return
        now = utcnow()
        date = state["date"]
        # The official daily archive recovers ALL races, independently of site cron.
        if time.monotonic() - self.archive_checks.get(date, -10000) >= 900:
            self.archive_checks[date] = time.monotonic()
            try:
                artifact = build_fixture.fetch_artifact("K", date)
                parsed = build_fixture.parse_results(artifact)
                evidence = {"url": artifact.url, "obtained_at": artifact.fetched_at,
                            "sha256": artifact.content_sha256, "source": "official_archive"}
                for rid, result in parsed.items():
                    race = state["races"].get(raw_id(rid))
                    value = edge_official.archive_result(rid, result, evidence)
                    if race is not None and value:
                        race["result"] = value
                        race.pop("result_error", None)
                state["result_archive"] = evidence
                state["result_error"] = None
                # Also repair the existing site's result table using its signed API.
                if os.environ.get("EDGE_RESEARCH_FORWARD") != "1" and os.environ.get("EDGE_SITE_INGEST_SECRET") and os.environ.get("EDGE_SITE_INGEST_ENDPOINT"):
                    payload = {"schema_version": "boat-race-edge-ingest/v1", "generated_at": now.isoformat(),
                               "service_date": date, "artifacts": [{"kind": artifact.kind, "date": artifact.date,
                                   "url": artifact.url, "fetched_at": artifact.fetched_at,
                                   "content_sha256": artifact.content_sha256, "byte_length": artifact.byte_length}],
                               "races": [], "decisions": [], "predictions": [],
                               "results": [{"race_id": rid, **r} for rid, r in parsed.items() if "combination" in r]}
                    path = self.session / (date + "-results.json")
                    prepare_forward._atomic_json(path, payload)
                    sent = subprocess.run([sys.executable, str(ROOT / "scripts/send_payload.py"), str(path)],
                                          capture_output=True, text=True, timeout=70)
                    if sent.returncode:
                        state["result_error"] = {"at": utcnow().isoformat(), "kind": "site_result_sync_failed"}
            except urllib.error.HTTPError as error:
                # Today's daily K archive is normally absent until publication.
                # Live race result pages below continue to settle overdue races.
                if error.code == 404 and date == now.astimezone(prepare_forward.JST).date().isoformat():
                    state["result_error"] = None
                else:
                    state["result_error"] = {"at": utcnow().isoformat(), "kind": type(error).__name__}
            except Exception as error:
                state["result_error"] = {"at": utcnow().isoformat(), "kind": type(error).__name__}
        # Between archive updates, poll a bounded batch of overdue official pages.
        overdue = [r for r in state["races"].values() if not r.get("result") and r.get("roster")
                   and (now - iso(r["start_at"])).total_seconds() >= 120]
        overdue.sort(key=lambda r: r.get("result_attempt_at", ""))
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(edge_official.fetch_result, r): r for r in overdue[:8]}
            for future in as_completed(futures):
                race = futures[future]; race["result_attempt_at"] = utcnow().isoformat()
                try:
                    race["result"] = future.result()
                    race.pop("result_error", None)
                except Exception as error:
                    race["result_error"] = str(error)[:160]
        forward = os.environ.get("EDGE_RESEARCH_FORWARD") == "1"
        # Use only idle slots within the existing eight-request settlement batch.
        # Result settlement takes priority; at most two grids, three attempts per
        # race, 15 minutes apart. No retry or quota ceiling is increased.
        final_limit = min(2, max(0, 8 - len(overdue[:8]))) if forward else 8
        pending = [r for r in state["races"].values() if r.get("result") and not r["result"].get("cancelled")
                   and not r["result"].get("refunded_lanes")
                   and not r.get("final") and r.get("snapshots")
                   and (not forward or (
                       r.get("final_attempt_count", 0) < 3
                       and any(s["snapshot_id"] in state.get("forward_observations_sent", [])
                               for s in r["snapshots"].values())
                       and (not r.get("final_attempt_at") or
                            (now - iso(r["final_attempt_at"])).total_seconds() >= 900)))]
        # Bounded work; prioritize oldest overdue races, retry missing grids later.
        pending.sort(key=lambda r: r.get("final_attempt_at", ""))
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(fetch_grid, r, True): r for r in pending[:final_limit]}
            for future in as_completed(futures):
                race = futures[future]
                race["final_attempt_at"] = utcnow().isoformat()
                race["final_attempt_count"] = race.get("final_attempt_count", 0) + 1
                try:
                    final_grid(race, future.result())
                    race.pop("final_error", None)
                except Exception as error:
                    race["final_error"] = str(error)[:180]
                    if isinstance(error, urllib.error.HTTPError) and error.code in (401, 403, 429):
                        raise


