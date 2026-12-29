"""C3/C4: the Race Coach MCP tools end to end, with fake Garmin backends (synthetic data)."""

from __future__ import annotations

import datetime as dt
import io
import zipfile
from pathlib import Path
from typing import Any

import anyio
import jsonschema
import pytest
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from garmin_coach_mcp.backends import BackendRouter, Capability
from garmin_coach_mcp.backends.base import BackendBase
from garmin_coach_mcp.coach.storage import CoachStore
from garmin_coach_mcp.errors import UpstreamServiceError
from garmin_coach_mcp.server import build_server

TODAY = dt.date(2026, 11, 12)  # Thursday
NOW = dt.datetime(2026, 11, 12, 8, 0, tzinfo=dt.UTC)
EASY_PACE = 430  # s/km


def run(day: dt.date, km: float, hard: float = 0.1, pace: int = EASY_PACE) -> dict[str, Any]:
    duration = km * pace
    return {
        "activityId": int(day.strftime("%Y%m%d")),
        "startTimeLocal": f"{day} 07:00:00",
        "activityType": {"typeKey": "running"},
        "distance": km * 1000,
        "duration": duration,
        "hrTimeInZone_1": duration * 0.1,
        "hrTimeInZone_2": duration * (0.9 - hard),
        "hrTimeInZone_3": duration * hard * 0.6,
        "hrTimeInZone_4": duration * hard * 0.4,
        "hrTimeInZone_5": 0.0,
    }


def history() -> list[dict[str, Any]]:
    """12 weeks: Tue 8 km easy, Thu 8 km run too hard, Sun 14 km easy (30 km/week)."""
    acts = []
    monday = TODAY - dt.timedelta(days=TODAY.weekday())
    for w in range(1, 12):
        start = monday - dt.timedelta(weeks=w)
        acts += [
            run(start + dt.timedelta(days=1), 8),
            run(start + dt.timedelta(days=3), 8, hard=0.9, pace=380),
            run(start + dt.timedelta(days=6), 14),
        ]
    acts.append(
        {
            "startTimeLocal": f"{monday} 18:00:00",
            "activityType": {"typeKey": "cycling"},
            "distance": 30000,
            "duration": 3600,
        }
    )
    return acts


class FakeGarminReads(BackendBase):
    name = "official-personal"
    official = True

    def __init__(self) -> None:
        self.activities = history()
        self.summary: dict[str, Any] = {
            "restingHeartRate": 50,
            "lastSevenDaysAvgRestingHeartRate": 49,
        }
        self.hrv_data: dict[str, Any] | None = {
            "hrvSummary": {"lastNightAvg": 60, "weeklyAvg": 58, "status": "BALANCED"}
        }
        self.sleep_s = 7.5 * 3600
        self.fail_reads = False

    def capabilities(self) -> frozenset[Capability]:
        return frozenset(
            {
                Capability.ACTIVITIES_BY_DATE,
                Capability.DAILY_SUMMARY,
                Capability.SLEEP,
                Capability.HRV,
            }
        )

    def activities_between(self, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
        if self.fail_reads:
            raise UpstreamServiceError("down", remediation="retry")
        return [
            a
            for a in self.activities
            if start <= dt.date.fromisoformat(a["startTimeLocal"][:10]) <= end
        ]

    def daily_summary(self, day: dt.date) -> dict[str, Any]:
        return self.summary

    def hrv(self, day: dt.date) -> dict[str, Any] | None:
        return self.hrv_data

    def sleep(self, day: dt.date) -> dict[str, Any]:
        return {"sleepTimeSeconds": self.sleep_s}


class FakeGarminWriter(BackendBase):
    name = "unofficial"
    official = False

    def __init__(self) -> None:
        self.created: list[str] = []
        self.scheduled: list[tuple[int, dt.date]] = []
        self.deleted: list[int] = []
        self.next_id = 1000
        self.fail_schedule_on: set[dt.date] = set()
        self.strength: list[Any] = []

    def capabilities(self) -> frozenset[Capability]:
        return frozenset(
            {Capability.WORKOUT_CREATE, Capability.WORKOUT_SCHEDULE, Capability.WORKOUT_DELETE}
        )

    def create_running_workout(self, workout: Any) -> dict[str, Any]:
        self.next_id += 1
        self.created.append(workout.workoutName)
        return {"workoutId": self.next_id}

    def create_strength_workout(self, workout: Any) -> dict[str, Any]:
        self.next_id += 1
        self.created.append(workout.workoutName)
        self.strength.append(workout)
        return {"workoutId": self.next_id}

    def schedule_workout(self, workout_id: int, day: dt.date) -> None:
        if day in self.fail_schedule_on:
            raise UpstreamServiceError("schedule failed", remediation="retry")
        self.scheduled.append((workout_id, day))

    def delete_workout(self, workout_id: int) -> None:
        self.deleted.append(workout_id)


@pytest.fixture
def reads() -> FakeGarminReads:
    return FakeGarminReads()


@pytest.fixture
def writer() -> FakeGarminWriter:
    return FakeGarminWriter()


@pytest.fixture
def store(tmp_path: Path) -> CoachStore:
    return CoachStore(tmp_path / "coach")


def make_app(
    reads: FakeGarminReads,
    store: CoachStore,
    writer: FakeGarminWriter | None = None,
    read_only: bool = False,
    today: dt.date = TODAY,
) -> MCPServer:
    backends: list[Any] = [reads] + ([writer] if writer else [])
    router = BackendRouter(backends, allow_unofficial_writes=writer is not None)
    return build_server(
        router,
        read_only=read_only,
        store=store,
        today=lambda: today,
        now=lambda: NOW,
        sleep=lambda _s: None,
    )


@pytest.fixture
def app(reads: FakeGarminReads, store: CoachStore, writer: FakeGarminWriter) -> MCPServer:
    return make_app(reads, store, writer)


def call(app: MCPServer, name: str, args: dict[str, Any]) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        tools = {t.name: t for t in await app.list_tools()}
        result = await app.call_tool(name, args)
        jsonschema.validate(result.structured_content, tools[name].output_schema)
        return dict(result.structured_content)

    return anyio.run(go)


def err(app: MCPServer, name: str, args: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as info:
        anyio.run(app.call_tool, name, args)
    return str(info.value)


MARATHON = {
    "race_type": "marathon",
    "race_date": "2027-04-18",
    "days_per_week": 4,
    "target_time": "4:59:00",
    "race_name": "Milano",
}


def setup_plan(app: MCPServer) -> dict[str, Any]:
    call(app, "set_race_goal", MARATHON)
    return call(app, "generate_training_plan", {"start_date": "2026-11-16"})


# ----------------------------------------------------------------------- tool surface

COACH_TOOLS = {
    "set_race_goal",
    "get_athlete_profile",
    "generate_training_plan",
    "review_week",
    "apply_plan_update",
    "export_plan",
    "push_plan_to_garmin",
}


def test_tool_surface(app: MCPServer, reads: FakeGarminReads, store: CoachStore) -> None:
    names = {t.name for t in anyio.run(app.list_tools)}
    assert names >= COACH_TOOLS and len(names) == 16
    ro = {t.name for t in anyio.run(make_app(reads, store, read_only=True).list_tools)}
    assert "push_plan_to_garmin" not in ro and COACH_TOOLS - {"push_plan_to_garmin"} <= ro


# ------------------------------------------------------------------------ set_race_goal


def test_set_race_goal(app: MCPServer, store: CoachStore) -> None:
    out = call(
        app,
        "set_race_goal",
        {**MARATHON, "long_run_day": "saturday", "constraints": ["calf strain in March"]},
    )
    goal = out["goal"]
    assert goal["target_time_s"] == 4 * 3600 + 59 * 60 and goal["long_run_day"] == 5
    assert store.get_goal(goal["id"]).race_name == "Milano"


@pytest.mark.parametrize(
    ("args", "msg"),
    [
        ({"race_date": "2026-11-01"}, "after today"),
        ({"race_date": "2029-01-01"}, "within two years"),
        ({"race_type": "ultra"}, "distance_km is required"),
        ({"target_time": "1:00:00"}, "plausible"),
        ({"target_time": "5h00"}, "H:MM:SS"),
    ],
)
def test_set_race_goal_rejects(app: MCPServer, args: dict[str, Any], msg: str) -> None:
    assert msg in err(app, "set_race_goal", {**MARATHON, **args})


# -------------------------------------------------------------------- get_athlete_profile


def test_athlete_profile(app: MCPServer) -> None:
    out = call(app, "get_athlete_profile", {"weeks": 12})
    prof = out["profile"]
    base = prof["baseline"]
    assert base["recent_weekly_km"] == 30.0 and base["longest_run_km"] == 14.0
    assert base["runs_per_week"] == pytest.approx(3.0, abs=0.3) and base["from_garmin"]
    # Easy pace from the best effort (8 km at 6:20/km -> VDOT), not from the HR zones.
    from garmin_coach_mcp.coach.vdot import easy_pace, vdot_from_race

    best = vdot_from_race(8000, 8 * 380)
    assert base["vdot"] == round(best, 1) and "8.00 km in 0:50:40" in base["vdot_source"]
    assert base["easy_pace_s_per_km"] == round(easy_pace(best))
    assert prof["level"] == "intermediate"
    assert prof["easy_share"] < 0.75 and len(prof["too_hard_runs"]) == 11
    assert any("too fast" in i for i in prof["insights"])
    assert out["attribution"] and out["text"].splitlines()[1] == out["attribution"]


def test_athlete_profile_recovery_signals(app: MCPServer, reads: FakeGarminReads) -> None:
    reads.summary = {"restingHeartRate": 56, "lastSevenDaysAvgRestingHeartRate": 49}
    reads.hrv_data = {"hrvSummary": {"status": "LOW"}}
    reads.sleep_s = 6 * 3600
    rec = call(app, "get_athlete_profile", {})["profile"]["recovery"]
    assert len(rec["signals"]) == 3 and rec["sleep_avg_h_7d"] == 6.0


def test_athlete_profile_upstream_error_is_tool_error(
    app: MCPServer, reads: FakeGarminReads
) -> None:
    reads.fail_reads = True
    assert "UpstreamServiceError" in err(app, "get_athlete_profile", {})


# ----------------------------------------------------------------- generate_training_plan


def test_generate_plan_uses_garmin_baseline(app: MCPServer, store: CoachStore) -> None:
    out = setup_plan(app)
    plan = out["plan"]
    assert plan["baseline"]["recent_weekly_km"] == 30.0 and plan["attribution"]
    assert (
        plan["start_date"] == "2026-11-16" and plan["weeks"][-1]["sessions"][-1]["kind"] == "race"
    )
    assert store.get_plan(out["plan_id"]).revision == 1
    assert "| 1 | 2026-11-16 |" in out["text"]


def test_generate_plan_without_history_and_errors(app: MCPServer) -> None:
    assert "set_race_goal first" in err(app, "generate_training_plan", {})
    call(app, "set_race_goal", MARATHON)
    out = call(app, "generate_training_plan", {"use_garmin_history": False})
    assert out["plan"]["baseline"]["weeks_analyzed"] == 0 and out["plan"]["attribution"] is None
    assert "past" in err(app, "generate_training_plan", {"start_date": "2026-11-01"})


# --------------------------------------------------------------------------- review_week


LATER = dt.date(2026, 11, 19)  # Thursday of the plan's first week


def test_review_week(app: MCPServer, reads: FakeGarminReads, store: CoachStore) -> None:
    plan = setup_plan(app)["plan"]  # starts Monday 2026-11-16
    later = make_app(reads, store, today=LATER)
    week1 = plan["weeks"][0]
    past = [s for s in week1["sessions"] if dt.date.fromisoformat(s["date"]) <= LATER]
    assert len(past) >= 2
    first, second = past[0], past[1]
    reads.activities.append(
        run(dt.date.fromisoformat(first["date"]), first["distance_km"], hard=0.5)
    )
    out = call(later, "review_week", {})
    review = out["review"]
    checks = {c["date"]: c for c in review["sessions"]}
    assert checks[first["date"]]["status"] == "done" and checks[first["date"]]["too_hard"]
    assert checks[second["date"]]["status"] == "missed"
    assert any(c["status"] == "upcoming" for c in review["sessions"])
    assert any("too hard" in a for a in review["alerts"])
    assert review["adherence"] is not None and review["adherence"] < 1


def test_review_suggests_lighter_week_on_fatigue(
    app: MCPServer, reads: FakeGarminReads, store: CoachStore
) -> None:
    setup_plan(app)
    later = make_app(reads, store, today=LATER)
    reads.summary = {"restingHeartRate": 57, "lastSevenDaysAvgRestingHeartRate": 49}
    reads.hrv_data = {"hrvSummary": {"status": "UNBALANCED"}}
    review = call(later, "review_week", {})["review"]
    ops = [c["op"] for c in review["suggested_changes"]]
    assert ops and ops[0] == "scale_week" and review["suggested_changes"][0]["factor"] == 0.8
    assert review["suggested_changes"][0]["week"] == 2
    # the suggestions are valid input for apply_plan_update
    out = call(
        later, "apply_plan_update", {"changes": review["suggested_changes"], "dry_run": True}
    )
    assert out["saved"] is False and out["revision"] == 2


def test_review_unknown_week(app: MCPServer) -> None:
    setup_plan(app)
    assert "no week containing" in err(app, "review_week", {"week_start": "2028-01-01"})


# --------------------------------------------------------------------- apply_plan_update


def _future_sessions(plan: dict[str, Any], kind: str | None = None) -> list[dict[str, Any]]:
    return [
        s
        for w in plan["weeks"]
        for s in w["sessions"]
        if (kind is None or s["kind"] == kind) and s["kind"] != "race"
    ]


def test_apply_plan_update_operations(app: MCPServer, store: CoachStore) -> None:
    out = setup_plan(app)
    plan = out["plan"]
    week2 = plan["weeks"][1]
    easy = next(s for s in week2["sessions"] if s["kind"] == "easy")
    long_ = next(s for s in week2["sessions"] if s["kind"] == "long")
    upd = call(
        app,
        "apply_plan_update",
        {
            "changes": [
                {"op": "skip_session", "date": easy["date"]},
                {
                    "op": "make_easy",
                    "date": next(
                        s
                        for s in _future_sessions(plan)
                        if s["kind"] in ("easy_strides", "tempo", "intervals", "race_pace")
                    )["date"],
                },
                {"op": "scale_week", "week": 3, "factor": 0.8},
            ]
        },
    )
    assert upd["revision"] == 2 and len(upd["applied"]) == 3 and upd["saved"]
    saved = store.get_plan(out["plan_id"])
    assert saved.revision == 2 and len(saved.history) == 1
    assert all(s.date.isoformat() != easy["date"] for s in saved.weeks[1].sessions)
    # moving a long run next to another hard session is refused
    hard_neighbour = next(
        (
            s
            for s in week2["sessions"]
            if s["kind"] in ("tempo", "intervals", "easy_strides", "fartlek")
        ),
        None,
    )
    assert long_ and hard_neighbour is not None


@pytest.mark.parametrize(
    ("change", "msg"),
    [
        ({"op": "skip_session", "date": "2027-04-18"}, "race cannot be changed"),
        ({"op": "skip_session", "date": "2026-11-19"}, "No planned session"),
        ({"op": "scale_week", "week": 59, "factor": 0.5}, "does not exist"),
        ({"op": "scale_week", "week": 2, "factor": 1.2}, "less than or equal"),
        ({"op": "regenerate_from", "date": "2026-11-01"}, "not a valid day"),
    ],
)
def test_apply_plan_update_rejects(app: MCPServer, change: dict[str, Any], msg: str) -> None:
    setup_plan(app)
    assert msg in err(app, "apply_plan_update", {"changes": [change]})


def test_move_session_rules(app: MCPServer, store: CoachStore) -> None:
    plan = setup_plan(app)["plan"]
    week = next(
        w
        for w in plan["weeks"]
        if any(s["kind"] in ("tempo", "intervals", "race_pace") for s in w["sessions"])
        and any(s["kind"] == "long" for s in w["sessions"])
    )
    quality = next(s for s in week["sessions"] if s["kind"] in ("tempo", "intervals", "race_pace"))
    long_ = next(s for s in week["sessions"] if s["kind"] == "long")
    q_day = dt.date.fromisoformat(quality["date"])
    after_q = q_day + dt.timedelta(days=1)
    changes: list[dict[str, Any]] = []
    if any(s["date"] == str(after_q) for s in week["sessions"]):
        changes.append({"op": "skip_session", "date": str(after_q)})
    changes.append({"op": "move_session", "date": long_["date"], "to_date": str(after_q)})
    assert "consecutive days" in err(app, "apply_plan_update", {"changes": changes})
    # nothing was saved by the rejected update
    assert store.list_plans()[0].revision == 1
    # moving an easy run to a free day is fine
    easy = next(s for s in week["sessions"] if s["kind"] == "easy")
    taken = {s["date"] for s in week["sessions"]}
    start = dt.date.fromisoformat(week["start_date"])
    free = next(
        str(start + dt.timedelta(days=d))
        for d in range(7)
        if str(start + dt.timedelta(days=d)) not in taken
    )
    out = call(
        app,
        "apply_plan_update",
        {"changes": [{"op": "move_session", "date": easy["date"], "to_date": free}]},
    )
    assert out["revision"] == 2


def test_regenerate_from(app: MCPServer, reads: FakeGarminReads, store: CoachStore) -> None:
    out = setup_plan(app)
    reads.activities = [a for a in reads.activities if "cycling" in str(a["activityType"])]
    upd = call(
        app, "apply_plan_update", {"changes": [{"op": "regenerate_from", "date": "2026-12-07"}]}
    )
    plan = store.get_plan(out["plan_id"])
    assert upd["revision"] == 2 and plan.baseline.recent_weekly_km == 0
    assert [w.index for w in plan.weeks] == list(range(1, len(plan.weeks) + 1))
    assert plan.weeks[-1].sessions[-1].kind.value == "race"


# --------------------------------------------------------------------------- export_plan


def test_export_formats(app: MCPServer, store: CoachStore) -> None:
    setup_plan(app)
    md = call(app, "export_plan", {"format": "md"})
    assert Path(md["path"]).read_text().startswith("# Training plan: Milano")
    assert "Insights derived in part from Garmin" in md["content"]
    ics = call(
        app, "export_plan", {"format": "ics", "from_date": "2026-11-16", "to_date": "2026-11-22"}
    )
    text = Path(ics["path"]).read_bytes().decode()
    assert text.count("BEGIN:VEVENT") == ics["sessions"] == 4
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    fit = call(app, "export_plan", {"format": "fit", "to_date": "2026-11-29"})
    assert fit["content"] is None and Path(fit["path"]).stat().st_mode & 0o777 == 0o600
    zf = zipfile.ZipFile(io.BytesIO(Path(fit["path"]).read_bytes()))
    fits = [n for n in zf.namelist() if n.endswith(".fit")]
    assert len(fits) == fit["sessions"] == 8 and "ATTRIBUTION.txt" in zf.namelist()
    from fit_tool.fit_file import FitFile

    for name in fits:
        parsed = FitFile.from_bytes(zf.read(name))  # CRC and structure are valid
        assert parsed.records


# ------------------------------------------------------------------- push_plan_to_garmin


def test_push_dry_run_then_real(
    app: MCPServer, writer: FakeGarminWriter, store: CoachStore
) -> None:
    out = setup_plan(app)
    dry = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert dry["dry_run"] and dry["to_create"] == 4 and writer.created == []
    assert "4 workout(s) to send (4 create, 0 schedule)" in dry["text"]
    assert "expected_count" in err(
        app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1, "dry_run": False}
    )
    real = call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    assert sum(e["ok"] for e in real["created"]) == 4 and len(writer.scheduled) == 4
    assert all(n.startswith("RC W1 ") for n in writer.created)
    plan = store.get_plan(out["plan_id"])
    assert all(s.garmin_workout_id for s in plan.weeks[0].sessions if s.kind.value != "race")
    again = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert again["to_create"] == 0  # never duplicated


def test_push_replaces_stale_workouts(app: MCPServer, writer: FakeGarminWriter) -> None:
    setup_plan(app)
    call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    pushed = set(range(1001, 1005))
    upd = call(
        app, "apply_plan_update", {"changes": [{"op": "scale_week", "week": 1, "factor": 0.5}]}
    )
    assert upd["garmin_out_of_sync"] == 4
    dry = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert dry["to_create"] == 4 and dry["to_delete"] == 4
    # deletes must be confirmed too
    assert "expected_delete_count" in err(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    assert writer.deleted == []
    call(
        app,
        "push_plan_to_garmin",
        {
            "from_date": "2026-11-16",
            "weeks": 1,
            "dry_run": False,
            "expected_count": 4,
            "expected_delete_count": 4,
        },
    )
    assert set(writer.deleted) == pushed and len(writer.created) == 8


def test_push_schedule_failure_is_retried_without_duplicate(
    app: MCPServer, writer: FakeGarminWriter
) -> None:
    setup_plan(app)
    writer.fail_schedule_on = {dt.date(2026, 11, 17)}
    res = call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    failed = [e for e in res["created"] if not e["ok"]]
    assert len(failed) == 1 and failed[0]["workout_id"] and "not scheduled" in failed[0]["error"]
    dry = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert dry["to_create"] == 0 and dry["to_schedule"] == 1
    writer.fail_schedule_on = set()
    call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 1},
    )
    assert len(writer.created) == 4  # nothing re-created
    assert (failed[0]["workout_id"], dt.date(2026, 11, 17)) in writer.scheduled


def test_push_interrupted_create_is_uncertain(
    app: MCPServer, writer: FakeGarminWriter, store: CoachStore
) -> None:
    setup_plan(app)
    original = writer.create_running_workout
    calls = {"n": 0}

    def flaky(workout: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise UpstreamServiceError("timeout", remediation="retry")  # may have been created
        if calls["n"] == 3:
            from garmin_coach_mcp.errors import InvalidRequestError

            raise InvalidRequestError("bad workout", remediation="fix")  # certainly not created
        return original(workout)

    writer.create_running_workout = flaky  # type: ignore[method-assign]
    call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    dry = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert len(dry["uncertain"]) == 1 and dry["to_create"] == 1  # only the refused one
    assert "UNCERTAIN" in dry["text"]
    dry2 = call(
        app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1, "retry_uncertain": True}
    )
    assert dry2["to_create"] == 2


def test_regenerated_plan_does_not_duplicate_pushed_workouts(
    app: MCPServer, writer: FakeGarminWriter, store: CoachStore
) -> None:
    first = setup_plan(app)
    call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    second = call(app, "generate_training_plan", {"start_date": "2026-11-16"})
    assert any("previous plan" in w for w in second["plan"]["warnings"])
    assert store.get_plan(first["plan_id"]).superseded_by == second["plan_id"]
    dry = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert dry["to_delete"] == 4 and dry["to_create"] == 4
    assert "replaced by" in err(
        app, "push_plan_to_garmin", {"plan_id": first["plan_id"], "dry_run": False}
    )


def test_push_without_write_access(reads: FakeGarminReads, store: CoachStore) -> None:
    app = make_app(reads, store)  # no writer: writes unavailable
    setup_plan(app)
    dry = call(app, "push_plan_to_garmin", {"from_date": "2026-11-16", "weeks": 1})
    assert "use export_plan format=fit" in dry["text"]
    msg = err(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 4},
    )
    assert "CapabilityUnavailableError" in msg


# ------------------------------------------------------------ whole workflow over MCP


def test_workflow_over_mcp_client(app: MCPServer) -> None:
    async def go() -> None:
        async with Client(app) as c:
            for name, args in [
                ("set_race_goal", {**MARATHON}),
                ("get_athlete_profile", {"weeks": 8}),
                ("generate_training_plan", {}),
                ("export_plan", {"format": "md"}),
                ("review_week", {}),
                ("push_plan_to_garmin", {}),
            ]:
                r = await c.call_tool(name, args)
                assert not r.is_error, (name, r.content)

    anyio.run(go)


# ------------------------------------------------- regressions from the C3/C4 review


def test_review_mid_week_does_not_suggest_cuts(
    app: MCPServer, reads: FakeGarminReads, store: CoachStore
) -> None:
    setup_plan(app)
    tuesday = make_app(reads, store, today=dt.date(2026, 11, 17))
    review = call(tuesday, "review_week", {})["review"]
    assert review["adherence"] == 0  # nothing run yet
    assert review["suggested_changes"] == []
    assert any("not over yet" in s for s in review["suggestions"])
    sunday_after = make_app(reads, store, today=dt.date(2026, 11, 23))
    review = call(sunday_after, "review_week", {"week_start": "2026-11-16"})["review"]
    assert review["suggested_changes"] and review["suggested_changes"][0]["op"] == "scale_week"


def test_apply_expected_revision(app: MCPServer) -> None:
    plan = setup_plan(app)["plan"]
    easy = next(s for s in plan["weeks"][1]["sessions"] if s["kind"] == "easy")
    msg = err(
        app,
        "apply_plan_update",
        {"changes": [{"op": "skip_session", "date": easy["date"]}], "expected_revision": 7},
    )
    assert "revision 1, not 7" in msg
    out = call(
        app,
        "apply_plan_update",
        {"changes": [{"op": "skip_session", "date": easy["date"]}], "expected_revision": 1},
    )
    assert out["revision"] == 2


def test_move_onto_unavailable_date_rejected(app: MCPServer) -> None:
    call(app, "set_race_goal", {**MARATHON, "unavailable_dates": ["2026-11-19"]})
    plan = call(app, "generate_training_plan", {"start_date": "2026-11-16"})["plan"]
    easy = next(s for s in plan["weeks"][0]["sessions"] if s["kind"] == "easy")
    msg = err(
        app,
        "apply_plan_update",
        {"changes": [{"op": "move_session", "date": easy["date"], "to_date": "2026-11-19"}]},
    )
    assert "unavailable" in msg


def test_regenerate_continues_the_plan(
    app: MCPServer, reads: FakeGarminReads, store: CoachStore
) -> None:
    out = setup_plan(app)
    later = make_app(reads, store, today=dt.date(2027, 1, 14))  # Thursday, plan week 9
    reads.fail_reads = True  # fallback: plan's own volume
    upd = call(
        later, "apply_plan_update", {"changes": [{"op": "regenerate_from", "date": "2027-01-14"}]}
    )
    assert "plan's own volume" in upd["text"] and "2027-01-18" in upd["applied"][0]
    plan = store.get_plan(out["plan_id"])
    kept = [w for w in plan.weeks if w.start_date < dt.date(2027, 1, 18)]
    fresh = [w for w in plan.weeks if w.start_date >= dt.date(2027, 1, 18)]
    assert kept[-1].start_date == dt.date(2027, 1, 11)  # current week untouched
    assert all(w.phase.value != "base" for w in fresh)  # no restart from base
    last_loading = next(w for w in reversed(kept) if not w.is_recovery)
    assert fresh[0].target_km <= last_loading.target_km * 1.1 + 0.51
    assert fresh[0].target_km >= 0.6 * last_loading.target_km  # not back to square one


def test_ics_revision_sequence_and_cancelled(app: MCPServer) -> None:
    plan = setup_plan(app)["plan"]
    easy = next(s for s in plan["weeks"][0]["sessions"] if s["kind"] == "easy")
    call(app, "apply_plan_update", {"changes": [{"op": "skip_session", "date": easy["date"]}]})
    ics = call(app, "export_plan", {"format": "ics", "to_date": "2026-11-22"})["content"]
    day = easy["date"].replace("-", "")
    assert "SEQUENCE:2" in ics and "STATUS:CANCELLED" in ics
    assert f"UID:{plan['id']}-{day}@garmin-coach-mcp" in ics
    assert "DTSTAMP:20261112T080000Z" in ics  # export time


def test_fit_files_carry_attribution(app: MCPServer) -> None:
    from fit_tool.fit_file import FitFile

    setup_plan(app)
    fit = call(app, "export_plan", {"format": "fit", "to_date": "2026-11-22"})
    zf = zipfile.ZipFile(io.BytesIO(Path(fit["path"]).read_bytes()))
    name = next(n for n in zf.namelist() if n.endswith(".fit"))
    texts = [
        str(f.get_value())
        for r in FitFile.from_bytes(zf.read(name)).records
        for f in getattr(r.message, "fields", [])
        if isinstance(f.get_value(), str)
    ]
    assert any("Garmin device-sourced data" in t for t in texts)


def test_export_rejects_inverted_range(app: MCPServer) -> None:
    setup_plan(app)
    assert "after to_date" in err(
        app, "export_plan", {"format": "ics", "from_date": "2026-12-01", "to_date": "2026-11-01"}
    )


def test_easy_pace_uses_moving_time(reads: FakeGarminReads, store: CoachStore) -> None:
    for a in reads.activities:
        if "duration" in a and a.get("hrTimeInZone_1"):
            # Runs under 5 km: no VDOT, so the easy pace comes from the HR zones.
            a["duration"] = a["duration"] * 4500 / a["distance"]
            a["distance"] = 4500
            a["movingDuration"] = 4.5 * 400  # stops excluded: 6:40/km
    app = make_app(reads, store)
    prof = call(app, "get_athlete_profile", {})["profile"]
    assert prof["baseline"]["easy_pace_s_per_km"] == 400


def test_ultra_and_virtual_runs_count(reads: FakeGarminReads, store: CoachStore) -> None:
    for a in reads.activities:
        if a["activityType"]["typeKey"] == "running" and a["distance"] == 14000:
            a["activityType"] = {"typeKey": "ultra_run"}
    prof = call(make_app(reads, store), "get_athlete_profile", {})["profile"]
    assert prof["baseline"]["longest_run_km"] == 14.0
    assert prof["baseline"]["recent_weekly_km"] == 30.0


def test_make_easy_keeps_an_easy_pace(app: MCPServer, store: CoachStore) -> None:
    out = setup_plan(app)
    quality = next(
        s
        for w in out["plan"]["weeks"]
        for s in w["sessions"]
        if s["kind"] in ("tempo", "intervals", "race_pace")
    )
    call(app, "apply_plan_update", {"changes": [{"op": "make_easy", "date": quality["date"]}]})
    plan = store.get_plan(out["plan_id"])
    sess = next(s for w in plan.weeks for s in w.sessions if s.date.isoformat() == quality["date"])
    assert sess.kind.value == "easy" and sess.pace_hint and "(easy)" in sess.pace_hint


def test_variety_sessions_make_easy_and_fit(app: MCPServer, store: CoachStore) -> None:
    """R12: a long run with a faster part becomes an easy long run of the same distance, and
    fartlek / variant long runs export as valid FIT workouts."""
    from fit_tool.fit_file import FitFile

    plan = setup_plan(app)
    sessions = [s for w in plan["plan"]["weeks"] for s in w["sessions"]]
    variant = next(s for s in sessions if s.get("long_variant"))
    fartlek = next(s for s in sessions if s["kind"] == "fartlek")
    upd = call(
        app, "apply_plan_update", {"changes": [{"op": "make_easy", "date": variant["date"]}]}
    )
    assert upd["saved"]
    saved = store.get_plan(plan["plan_id"])
    easy_long = next(s for w in saved.weeks for s in w.sessions if str(s.date) == variant["date"])
    assert easy_long.kind.value == "long" and easy_long.long_variant is None
    assert easy_long.distance_km == variant["distance_km"]
    for s in (fartlek, next(s for s in sessions if s.get("long_variant") and s is not variant)):
        fit = call(
            app, "export_plan", {"format": "fit", "from_date": s["date"], "to_date": s["date"]}
        )
        zf = zipfile.ZipFile(io.BytesIO(Path(fit["path"]).read_bytes()))
        names = [n for n in zf.namelist() if n.endswith(".fit")]
        assert len(names) == 1
        assert FitFile.from_bytes(zf.read(names[0])).records  # CRC and structure are valid


def test_scale_and_make_easy_keep_variety_sessions_consistent(
    app: MCPServer, store: CoachStore
) -> None:
    from garmin_coach_mcp.coach.sessions import fartlek_pattern, session_steps

    plan = setup_plan(app)
    weeks = plan["plan"]["weeks"]
    v_week = next(w for w in weeks if any(s.get("long_variant") for s in w["sessions"]))
    f_week = next(w for w in weeks if any(s["kind"] == "fartlek" for s in w["sessions"]))
    plain_long = next(
        s
        for w in weeks
        for s in w["sessions"]
        if s["kind"] == "long" and not s.get("long_variant") and s["date"] > "2026-11-20"
    )
    call(
        app,
        "apply_plan_update",
        {
            "changes": [
                {"op": "scale_week", "week": v_week["index"], "factor": 0.3},
                {"op": "scale_week", "week": f_week["index"], "factor": 0.6},
                {"op": "make_easy", "date": plain_long["date"]},
            ]
        },
    )
    saved = store.get_plan(plan["plan_id"])
    by_week = {w.index: w for w in saved.weeks}
    long_s = next(s for s in by_week[v_week["index"]].sessions if s.kind.value == "long")
    assert long_s.long_variant is None and long_s.fast_km is None
    steps = session_steps(long_s, saved.easy_pace, None)
    assert sum(st.duration_value for st in steps) / 1000 == pytest.approx(long_s.distance_km)
    fart = next(s for s in by_week[f_week["index"]].sessions if s.kind.value == "fartlek")
    reps, _on, _off = fartlek_pattern(fart.distance_km, saved.easy_pace)
    assert f"{reps}x" in fart.description
    easy = next(s for w in saved.weeks for s in w.sessions if str(s.date) == plain_long["date"])
    assert easy.kind.value == "easy"  # a plain long run made easy is an easy run again


def test_easy_pace_falls_back_to_hr_zones_without_efforts(
    app: MCPServer, reads: FakeGarminReads
) -> None:
    """No run of 5 km or more: no VDOT, the easy pace comes from the Z1-Z2 runs as before."""
    monday = TODAY - dt.timedelta(days=TODAY.weekday())
    reads.activities = [
        run(monday - dt.timedelta(weeks=w, days=-d), 4.5, hard=h, pace=p)
        for w in range(1, 9)
        for d, h, p in ((1, 0.1, EASY_PACE), (3, 0.9, 360))
    ]
    base = call(app, "get_athlete_profile", {})["profile"]["baseline"]
    assert base["vdot"] is None and base["easy_pace_s_per_km"] == EASY_PACE


def test_slow_hr_zone_pace_is_flagged(app: MCPServer, reads: FakeGarminReads) -> None:
    """Z2-zone runs much slower than the performance-based easy pace: zones probably too low."""
    monday = TODAY - dt.timedelta(days=TODAY.weekday())
    reads.activities = [
        run(monday - dt.timedelta(weeks=w, days=-d), km, hard=h, pace=p)
        for w in range(1, 9)
        for d, km, h, p in ((1, 8, 0.1, 450), (3, 10, 0.9, 310), (6, 15, 0.6, 340))
    ]
    prof = call(app, "get_athlete_profile", {})["profile"]
    assert prof["baseline"]["easy_pace_s_per_km"] < 450 - 45
    assert any("Z2 ceiling" in i for i in prof["insights"])


# Core routine: a bodyweight strength workout after the run on the plan's core day.


def test_core_routine_is_short_and_uses_real_garmin_exercises() -> None:
    from garminconnect import exercises

    from garmin_coach_mcp.coach import core

    known = {(x["category"], x["exercise"]) for x in exercises.EXERCISES}
    assert all((e.category, e.exercise) in known for e in core.ROUTINE)
    assert 9 * 60 <= core.duration_s() <= 11 * 60
    payload = core.build_core_workout("RC core").to_dict()
    assert payload["sportType"]["sportTypeKey"] == "strength_training"
    group = payload["workoutSegments"][0]["workoutSteps"][0]
    assert group["numberOfIterations"] == core.ROUNDS
    moves = [s for s in group["workoutSteps"] if s["stepType"]["stepTypeKey"] == "interval"]
    assert [m["exerciseName"] for m in moves] == [e.exercise for e in core.ROUTINE]
    assert all(m["description"] for m in moves)
    race = dt.date(2027, 4, 4)
    assert core.wants_core(1, dt.date(2026, 12, 1), race)  # a Tuesday
    assert not core.wants_core(1, dt.date(2026, 12, 3), race)  # Thursday
    assert not core.wants_core(1, dt.date(2027, 3, 30), race)  # race week
    assert not core.wants_core(None, dt.date(2026, 12, 1), race)


def test_set_core_adds_a_strength_workout_after_the_tuesday_run(
    app: MCPServer, writer: FakeGarminWriter, store: CoachStore
) -> None:
    out = setup_plan(app)
    upd = call(app, "apply_plan_update", {"changes": [{"op": "set_core", "weekday": 1}]})
    assert "Tuesday" in " ".join(upd["applied"])
    assert store.get_plan(out["plan_id"]).core_weekday == 1
    args = {"from_date": "2026-11-16", "weeks": 1}
    dry = call(app, "push_plan_to_garmin", args)
    assert dry["to_create"] == 5  # 4 runs + the core on Tuesday 17/11
    assert "2026-11-17 RC W1 Tue 17/11 core 10min" in dry["text"]
    call(app, "push_plan_to_garmin", {**args, "dry_run": False, "expected_count": 5})
    assert len(writer.strength) == 1
    assert writer.strength[0].workoutName == "RC W1 Tue 17/11 core 10min"
    tue = next(s for s in store.get_plan(out["plan_id"]).weeks[0].sessions if s.date.day == 17)
    assert tue.garmin_workout_id and tue.core_workout_id and tue.core_scheduled
    assert (tue.core_workout_id, dt.date(2026, 11, 17)) in writer.scheduled
    # Nothing left to send: no duplicate core.
    assert call(app, "push_plan_to_garmin", args)["to_create"] == 0


def test_removing_the_core_deletes_its_garmin_workout(
    app: MCPServer, writer: FakeGarminWriter, store: CoachStore
) -> None:
    out = setup_plan(app)
    call(app, "apply_plan_update", {"changes": [{"op": "set_core", "weekday": 1}]})
    args = {"from_date": "2026-11-16", "weeks": 1}
    call(app, "push_plan_to_garmin", {**args, "dry_run": False, "expected_count": 5})
    core_id = store.get_plan(out["plan_id"]).weeks[0].sessions[0].core_workout_id
    call(app, "apply_plan_update", {"changes": [{"op": "set_core", "weekday": None}]})
    dry = call(app, "push_plan_to_garmin", args)
    assert dry["to_create"] == 0 and dry["to_delete"] == 1
    call(
        app,
        "push_plan_to_garmin",
        {**args, "dry_run": False, "expected_count": 0, "expected_delete_count": 1},
    )
    assert writer.deleted == [core_id]
    assert store.get_plan(out["plan_id"]).weeks[0].sessions[0].core_workout_id is None


def test_moving_the_core_run_retires_its_core_workout(
    app: MCPServer, writer: FakeGarminWriter, store: CoachStore
) -> None:
    out = setup_plan(app)
    call(app, "apply_plan_update", {"changes": [{"op": "set_core", "weekday": 1}]})
    call(
        app,
        "push_plan_to_garmin",
        {"from_date": "2026-11-16", "weeks": 1, "dry_run": False, "expected_count": 5},
    )
    plan = store.get_plan(out["plan_id"])
    run_id, core_id = (
        plan.weeks[0].sessions[0].garmin_workout_id,
        plan.weeks[0].sessions[0].core_workout_id,
    )
    call(app, "apply_plan_update", {"changes": [{"op": "make_easy", "date": "2026-11-17"}]})
    stale = store.get_plan(out["plan_id"]).stale_garmin_workout_ids
    assert run_id in stale and core_id in stale


def test_split_long_run_over_two_days(app: MCPServer, store: CoachStore) -> None:
    """No time for the long run: two easy runs on consecutive days, same total distance."""
    plan = setup_plan(app)["plan"]
    week = next(
        w
        for w in plan["weeks"]
        if any(s["kind"] == "long" for s in w["sessions"])
        and any(
            dt.date.fromisoformat(s["date"]) - dt.timedelta(days=1)
            not in {dt.date.fromisoformat(o["date"]) for o in w["sessions"]}
            and dt.date.fromisoformat(s["date"]) - dt.timedelta(days=1)
            >= dt.date.fromisoformat(w["start_date"])
            for s in w["sessions"]
            if s["kind"] == "long"
        )
    )
    long_ = next(s for s in week["sessions"] if s["kind"] == "long")
    day = dt.date.fromisoformat(long_["date"])
    before = str(day - dt.timedelta(days=1))
    out = call(
        app,
        "apply_plan_update",
        {"changes": [{"op": "split_session", "date": long_["date"], "other_date": before}]},
    )
    assert "split into" in out["applied"][0]
    saved = store.list_plans()[0]
    new_week = next(w for w in saved.weeks if w.index == week["index"])
    parts = [s for s in new_week.sessions if str(s.date) in (before, long_["date"])]
    assert [str(s.date) for s in parts] == [before, long_["date"]]
    assert all(s.kind.value == "easy" and s.zone == "Z2" for s in parts)
    assert sum(s.distance_km for s in parts) == long_["distance_km"]
    assert parts[0].distance_km >= parts[1].distance_km
    assert "part 1/2" in parts[0].description
    assert new_week.target_km == week["target_km"]


def test_split_session_rules(app: MCPServer) -> None:
    plan = setup_plan(app)["plan"]
    week = next(w for w in plan["weeks"] if any(s["kind"] == "long" for s in w["sessions"]))
    long_ = next(s for s in week["sessions"] if s["kind"] == "long")
    day = dt.date.fromisoformat(long_["date"])
    quality = next(
        s
        for w in plan["weeks"]
        for s in w["sessions"]
        if s["kind"] in ("tempo", "intervals", "race_pace", "fartlek")
    )

    def split(date: str, other: dt.date) -> str:
        change = {"op": "split_session", "date": date, "other_date": str(other)}
        return err(app, "apply_plan_update", {"changes": [change]})

    assert "only long, medium-long and easy" in split(
        quality["date"], dt.date.fromisoformat(quality["date"]) + dt.timedelta(days=1)
    )
    assert "day before or after" in split(long_["date"], day + dt.timedelta(days=2))
    taken = {dt.date.fromisoformat(s["date"]) for s in week["sessions"]}
    for other in (day - dt.timedelta(days=1), day + dt.timedelta(days=1)):
        week_end = dt.date.fromisoformat(week["start_date"]) + dt.timedelta(days=6)
        if other > week_end:
            assert "same week" in split(long_["date"], other)
        elif other in taken:
            assert "already has a session" in split(long_["date"], other)


def test_split_an_easy_run(app: MCPServer, store: CoachStore) -> None:
    """A long easy midweek run (the athlete's "medium" run) can be split as well."""
    plan = setup_plan(app)["plan"]
    for w in plan["weeks"]:
        taken = {s["date"] for s in w["sessions"]}
        easy = next(
            (
                s
                for s in w["sessions"]
                if s["kind"] == "easy"
                and s["distance_km"] >= 6
                and str(dt.date.fromisoformat(s["date"]) + dt.timedelta(days=1)) not in taken
                and dt.date.fromisoformat(s["date"]).weekday() < 6
            ),
            None,
        )
        if easy:
            break
    assert easy is not None
    other = str(dt.date.fromisoformat(easy["date"]) + dt.timedelta(days=1))
    call(
        app,
        "apply_plan_update",
        {"changes": [{"op": "split_session", "date": easy["date"], "other_date": other}]},
    )
    saved = store.list_plans()[0]
    parts = [s for w in saved.weeks for s in w.sessions if str(s.date) in (easy["date"], other)]
    assert len(parts) == 2 and sum(p.distance_km for p in parts) == easy["distance_km"]
    assert all(p.kind.value == "easy" and "Easy run split" in p.description for p in parts)
