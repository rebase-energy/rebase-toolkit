"""`rebase problem check`, `plot` and `submit`: the loop between a problem and its platform record."""

from __future__ import annotations

import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rebase import problem_cli
from rebase.client import RebaseError, problem_fingerprint, problem_spec

# -- fakes -----------------------------------------------------------------------------------------


def _problem(name: str = "icing-no:odal", *, train_end: str = "2024-10-01") -> SimpleNamespace:
    """What an sdflow Problem looks like to the duck-typed spec extractor and the checks."""
    frame = SimpleNamespace(columns=["power"], __len__=lambda self: 100)

    class Frame(list):
        columns = ["power"]

    power = Frame(range(100))
    dataset = SimpleNamespace(
        fields={
            "power": SimpleNamespace(kind="actual", frame=power, availability_lag="2h"),
            "meps": SimpleNamespace(kind="forecast", frame=Frame(range(2400)), availability_lag="3h"),
        }
    )
    env = SimpleNamespace(target_field="power", target_column="power", quantiles=None)
    problem = SimpleNamespace(
        name=name,
        description="Odal day-ahead output with icing, MAE in MW.",
        objective=SimpleNamespace(
            metric=SimpleNamespace(name="MeanAbsoluteError", aggregate="mean"), lower_is_better=True
        ),
        schedule=SimpleNamespace(
            origin_freq="1D", cover_start="12h", cover_end="35h", target_freq="1h", origin_time="10:00"
        ),
        splits=SimpleNamespace(
            train_end=datetime.fromisoformat(train_end).replace(tzinfo=UTC),
            validation=(datetime(2024, 10, 1, tzinfo=UTC), datetime(2025, 4, 1, tzinfo=UTC)),
            holdout=(datetime(2025, 10, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
        ),
        reference_scores=[SimpleNamespace(rank=1, team="climatology", score=48.46)],
        dataset=lambda: dataset,
        load_dataset=lambda: dataset,
        origins=lambda split: list(range(182 if split == "validation" else 92)),
        env=lambda split="validation": env,
    )
    del frame
    return problem


def _result(**overrides: Any) -> SimpleNamespace:
    result = SimpleNamespace(
        problem="icing-no:odal",
        model="train-mean",
        objective="MeanAbsoluteError",
        lower_is_better=True,
        split="validation",
        score=48.4642,
        n_origins=182,
        n_scored=3371,
        stats=lambda: {"origin_score_min": 3.2, "origin_score_max": 120.5},
        rank_against=lambda problem: 1,
    )
    for key, value in overrides.items():
        setattr(result, key, value)
    return result


class FakePredictor:
    def __init__(self, name: str | None = None) -> None:
        self.name = name or type(self).__name__


def fake_framework(*, problem: Any = None, violations: list | None = None, version: str = "0.1.2") -> Any:
    """A stand-in for sdflow: load_problem, evaluate, truncation_invariance and the model seams."""
    module: Any = types.ModuleType("sdflow")
    module.__version__ = version
    loaded = problem or _problem()
    module.calls = []
    module.load_problem = lambda name: loaded

    def evaluate(problem: Any, model: Any, split: str = "validation", **_: Any) -> SimpleNamespace:
        module.calls.append(("evaluate", getattr(model, "name", None), split))
        return _result(model=getattr(model, "name", "train-mean"), split=split)

    def truncation_invariance(problem: Any, make_model: Any, *, split: str = "validation", k: int = 6, **_: Any):
        module.calls.append(("truncation_invariance", split, k))
        make_model()  # the factory must produce a model
        return SimpleNamespace(checked=list(range(k)), violations=list(violations or []), ok=not violations)

    module.evaluate = evaluate
    if version >= "0.1.1":
        module.truncation_invariance = truncation_invariance
    module.models = SimpleNamespace(Predictor=FakePredictor, frames=SimpleNamespace(forecast=lambda index, **kw: kw))
    module.run = SimpleNamespace(submission=SimpleNamespace(load_submission=lambda path: FakePredictor("my-model")))
    return module


class FakeClient:
    def __init__(
        self, *, registered: bool = True, versions: list[dict[str, Any]] | None = None, spec: dict | None = None
    ) -> None:
        self.registered = registered
        self.spec = spec if spec is not None else problem_spec(_problem())
        self.versions = versions if versions is not None else [
            {"version_number": 1, "fingerprint": problem_fingerprint(self.spec)},
        ]  # fmt: skip
        self.recorded: list[dict[str, Any]] = []
        self.listed: dict[str, Any] = {}

    def _missing(self) -> RebaseError:
        error = RebaseError("problem not found")
        error.status_code = 404
        return error

    def register_problem(self, name: str, **payload: Any) -> dict[str, Any]:
        fingerprint = problem_fingerprint(payload["spec"])
        self.registrations = getattr(self, "registrations", []) + [{"name": name, **payload}]
        if self.registered and self.versions[-1]["fingerprint"] == fingerprint:
            return {"problem": {"name": name}, "version": self.versions[-1], "created": False}
        self.registered = True
        self.versions.append({"version_number": len(self.versions) + 1, "fingerprint": fingerprint})
        return {"problem": {"name": name}, "version": self.versions[-1], "created": True}

    def get_problem(self, name: str) -> dict[str, Any]:
        if not self.registered:
            raise self._missing()
        latest = self.versions[-1]
        return {"name": name, "latest_version": {**latest, "spec": self.spec}}

    def list_problem_versions(self, name: str) -> list[dict[str, Any]]:
        if not self.registered:
            raise self._missing()
        return list(self.versions)

    def record_problem_score(self, name: str, **payload: Any) -> dict[str, Any]:
        self.recorded.append({"name": name, **payload})
        return {"id": "score-1", "problem_name": name, "version_number": self.versions[-1]["version_number"], **payload}

    def list_problem_scores(self, name: str, **params: Any) -> list[dict[str, Any]]:
        self.listed = {"name": name, **params}
        return [
            {
                "split": "validation",
                "model": "ratio-lgbm",
                "score": 31.2,
                "metric": "MeanAbsoluteError",
                "n_origins": 182,
            },
            {
                "split": "validation",
                "model": "wind-only",
                "score": 40.9,
                "metric": "MeanAbsoluteError",
                "n_origins": 182,
            },
            {"split": "holdout", "model": "ratio-lgbm", "score": 28.0, "metric": "MeanAbsoluteError", "n_origins": 92},
        ]


def _statuses(report: dict[str, Any]) -> dict[str, str]:
    return {check["check"]: check["status"] for check in report["checks"]}


# -- check -----------------------------------------------------------------------------------------


class TestCheck:
    def test_all_green_when_registered_and_invariant(self) -> None:
        framework = fake_framework()
        report = problem_cli.run_check("icing-no:odal", client=FakeClient(), framework=framework)
        assert report["ok"] is True
        assert _statuses(report) == {
            "load": "ok", "registration": "ok", "dataset": "ok", "origins": "ok", "leak check": "ok", "baseline": "ok",
        }  # fmt: skip
        assert report["origins"] == {"validation": 182, "holdout": 92}
        assert [f["field"] for f in report["fields"]] == ["meps", "power"]
        assert report["baseline"] == {"score": 48.4642, "n_origins": 182, "split": "validation"}
        assert report["reference_scores"] == [{"rank": 1, "team": "climatology", "score": 48.46}]
        assert ("truncation_invariance", "validation", 4) in framework.calls

    def test_manifest_reference_is_loaded_by_the_framework_and_named_by_the_problem(self) -> None:
        framework = fake_framework()
        report = problem_cli.run_check(
            "rb://dataset/rebase-energy/icing-no:odal", client=FakeClient(), framework=framework
        )
        assert report["problem"] == "icing-no:odal" and report["ok"] is True

    def test_unregistered_is_a_warning_not_a_failure(self) -> None:
        report = problem_cli.run_check("icing-no:odal", client=FakeClient(registered=False), framework=fake_framework())
        assert _statuses(report)["registration"] == "warn"
        assert "rebase problem register" in next(c["detail"] for c in report["checks"] if c["check"] == "registration")
        assert report["ok"] is True

    def test_drifted_spec_fails_registration(self) -> None:
        client = FakeClient(spec=problem_spec(_problem(train_end="2023-10-01")))
        report = problem_cli.run_check("icing-no:odal", client=client, framework=fake_framework())
        assert _statuses(report)["registration"] == "fail" and report["ok"] is False

    def test_spec_matching_an_older_version_warns(self) -> None:
        spec = problem_spec(_problem())
        client = FakeClient(versions=[
            {"version_number": 1, "fingerprint": problem_fingerprint(spec)},
            {"version_number": 2, "fingerprint": "other"},
        ])  # fmt: skip
        report = problem_cli.run_check("icing-no:odal", client=client, framework=fake_framework())
        detail = next(c["detail"] for c in report["checks"] if c["check"] == "registration")
        assert _statuses(report)["registration"] == "warn" and "matches v1" in detail and "latest is v2" in detail

    def test_leak_violations_fail(self) -> None:
        framework = fake_framework(violations=[(datetime(2024, 12, 1, tzinfo=UTC), "decision differs")])
        report = problem_cli.run_check("icing-no:odal", client=FakeClient(), framework=framework)
        assert _statuses(report)["leak check"] == "fail" and report["ok"] is False

    def test_leak_check_skipped_on_an_old_framework(self) -> None:
        report = problem_cli.run_check("icing-no:odal", client=FakeClient(), framework=fake_framework(version="0.1.0"))
        assert _statuses(report)["leak check"] == "skip"
        assert report["ok"] is True

    def test_empty_split_fails_origins_and_skips_the_baseline(self) -> None:
        problem = _problem()
        problem.origins = lambda split: [] if split == "holdout" else list(range(10))
        report = problem_cli.run_check(
            "icing-no:odal", client=FakeClient(), framework=fake_framework(problem=problem), split="holdout"
        )
        statuses = _statuses(report)
        assert statuses["origins"] == "fail" and "baseline" not in statuses and report["ok"] is False

    def test_load_failure_is_the_only_row(self) -> None:
        framework = fake_framework()

        def boom(name: str) -> None:
            raise KeyError(f"unknown problem {name!r}")

        framework.load_problem = boom
        report = problem_cli.run_check("rb://dataset/x/y:z", client=FakeClient(), framework=framework)
        assert _statuses(report) == {"load": "fail"} and report["ok"] is False

    def test_baseline_forecasts_the_envs_target(self) -> None:
        problem = _problem()
        problem.env = lambda split="validation": SimpleNamespace(
            target_field="power", target_column=None, quantiles=[0.1, 0.9]
        )
        make_model = problem_cli.baseline_factory(fake_framework(), problem)
        model = make_model()
        assert model.output_kind == "quantiles" and model.quantiles == (0.1, 0.9)

        class Frame(dict):
            columns = ["power"]

        import pandas as pd

        model.fit(SimpleNamespace(history=lambda name: pd.DataFrame({"power": [1.0, 3.0, None]})))
        assert model.value == 2.0
        assert model.predict(SimpleNamespace(target_index=[0, 1])) == {"quantiles": {0.1: 2.0, 0.9: 2.0}}


# -- plot ------------------------------------------------------------------------------------------


class TestPlot:
    def test_rows_group_by_split_best_first_with_references(self) -> None:
        rows = problem_cli.leaderboard_rows(
            FakeClient().list_problem_scores("icing-no:odal"),
            reference_scores=[{"team": "climatology", "score": 48.46}],
        )
        assert list(rows) == ["validation", "holdout"]
        assert [(r["model"], r["kind"]) for r in rows["validation"]] == [
            ("ratio-lgbm", "recorded"), ("wind-only", "recorded"), ("climatology", "reference"),
        ]  # fmt: skip
        assert [r["model"] for r in rows["holdout"]] == ["ratio-lgbm", "climatology"]

    def test_higher_is_better_reverses(self) -> None:
        rows = problem_cli.leaderboard_rows(
            [{"split": "validation", "model": "a", "score": 1.0}, {"split": "validation", "model": "b", "score": 2.0}],
            lower_is_better=False,
        )
        assert [r["model"] for r in rows["validation"]] == ["b", "a"]

    def test_table_renders_bars(self) -> None:
        from rich.console import Console
        from rich.table import Table

        from rebase.brand import REBASE_THEME

        table = problem_cli.plot_table(
            "icing-no:odal",
            FakeClient().list_problem_scores("icing-no:odal"),
            reference_scores=[{"team": "climatology", "score": 48.46}],
            metric="MeanAbsoluteError",
            table_factory=lambda title: Table(title=title),
        )
        assert table is not None
        console = Console(record=True, width=140, theme=REBASE_THEME)
        console.print(table)
        text = console.export_text()
        assert "lower is better" in text and "climatology  (reference)" in text and "█" in text
        assert problem_cli.plot_table("x", [], table_factory=lambda title: Table(title=title)) is None

    def test_png_needs_matplotlib_or_says_so(self, tmp_path: Path) -> None:
        scores = FakeClient().list_problem_scores("icing-no:odal")
        try:
            import matplotlib  # noqa: F401  # ty: ignore[unresolved-import]
        except ImportError:
            with pytest.raises(RuntimeError, match="matplotlib"):
                problem_cli.plot_png("icing-no:odal", scores, tmp_path / "lb.png")
        else:
            out = problem_cli.plot_png("icing-no:odal", scores, tmp_path / "lb.png")
            assert out.exists() and out.stat().st_size > 0

    def test_reference_from_the_registered_spec(self) -> None:
        references, lower_is_better, metric = problem_cli.problem_reference(FakeClient(), "icing-no:odal")
        assert references == [{"rank": 1, "team": "climatology", "score": 48.46}]
        assert lower_is_better is True and metric == "MeanAbsoluteError"
        assert problem_cli.problem_reference(FakeClient(registered=False), "x") == ([], True, None)


# -- submit ----------------------------------------------------------------------------------------


class TestSubmit:
    def test_evaluates_and_records_on_the_registered_version(self, tmp_path: Path) -> None:
        client, framework = FakeClient(), fake_framework()
        report = problem_cli.run_submit(tmp_path / "sub.py", "icing-no:odal", client=client, framework=framework)
        assert report["ok"] is True and report["model"] == "my-model" and report["split"] == "holdout"
        assert report["rank"] == 1
        assert report["recorded"] == {"id": "score-1", "version_number": 1}
        recorded = client.recorded[0]
        assert recorded["name"] == "icing-no:odal" and recorded["model"] == "my-model"
        assert recorded["fingerprint"] == problem_fingerprint(problem_spec(_problem()))
        assert recorded["source"]["submission"] == "sub.py"
        assert ("truncation_invariance", "holdout", 4) in framework.calls

    def test_leak_failure_refuses_to_record(self, tmp_path: Path) -> None:
        client = FakeClient()
        framework = fake_framework(violations=[(datetime(2025, 11, 1, tzinfo=UTC), "peeks")])
        report = problem_cli.run_submit(tmp_path / "sub.py", "icing-no:odal", client=client, framework=framework)
        assert report["ok"] is False and "score" not in report and client.recorded == []

    def test_dry_run_and_model_name(self, tmp_path: Path) -> None:
        client = FakeClient()
        report = problem_cli.run_submit(
            tmp_path / "sub.py", "icing-no:odal", client=client, framework=fake_framework(),
            split="validation", model_name="renamed", leak=False, record=False,
        )  # fmt: skip
        assert report["model"] == "renamed" and report["checks"] == [] and "recorded" not in report
        assert client.recorded == []


# -- the typer commands --------------------------------------------------------------------------


class TestCommands:
    @pytest.fixture
    def wired(self, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, FakeClient, types.ModuleType]:
        from rebase import cli

        client, framework = FakeClient(), fake_framework()
        monkeypatch.setattr(cli, "Client", lambda *a, **k: client)
        monkeypatch.setattr(problem_cli, "framework_module", lambda: framework)
        return cli, client, framework

    def test_check_prints_and_exits_clean(self, wired, capsys) -> None:
        cli, _, _ = wired
        assert cli.main(["problem", "check", "icing-no:odal", "--no-leak-check"]) == 0
        out = capsys.readouterr().out
        assert "registration" in out and "train-mean" in out and "Reference scores" in out

        assert cli.main(["problem", "check", "icing-no:odal", "--json"]) == 0
        assert '"leak check"' in capsys.readouterr().out

    def test_register_then_check_is_green(self, wired, capsys) -> None:
        cli, client, _ = wired
        client.registered, client.versions = False, []
        assert cli.main(["problem", "check", "icing-no:odal", "--no-leak-check", "--json"]) == 0
        assert "`rebase problem register` registers it" in capsys.readouterr().out
        assert cli.main(["problem", "register", "/staged/icing-no:odal"]) == 0
        out = capsys.readouterr().out
        assert "Registered icing-no:odal as v1" in out
        assert client.registrations[-1]["source"]["reference"] == "/staged/icing-no:odal"
        assert cli.main(["problem", "register", "/staged/icing-no:odal"]) == 0
        assert "Already registered icing-no:odal as v1" in capsys.readouterr().out
        assert cli.main(["problem", "check", "icing-no:odal", "--no-leak-check", "--json"]) == 0
        assert '"registered as v1 (latest)"' in capsys.readouterr().out

    def test_check_exit_code_on_failure(self, wired, monkeypatch: pytest.MonkeyPatch) -> None:
        cli, client, _ = wired
        client.spec = problem_spec(_problem(train_end="2023-10-01"))
        client.versions = [{"version_number": 1, "fingerprint": problem_fingerprint(client.spec)}]
        assert cli.main(["problem", "check", "icing-no:odal", "--no-leak-check"]) == 1

    def test_scores_plot_and_plot_command(self, wired, capsys) -> None:
        cli, client, _ = wired
        assert cli.main(["problem", "scores", "icing-no:odal", "--plot"]) == 0
        out = capsys.readouterr().out
        assert "Leaderboard icing-no:odal" in out and "climatology" in out and "█" in out
        assert cli.main(["problem", "plot", "icing-no:odal", "--split", "holdout"]) == 0
        assert client.listed["split"] == "holdout" and client.listed["best"] is True
        assert "ratio-lgbm" in capsys.readouterr().out

    def test_submit_command(self, wired, capsys, tmp_path: Path) -> None:
        cli, client, _ = wired
        sub = tmp_path / "sub.py"
        sub.write_text("model = None\n")
        assert cli.main(["problem", "submit", str(sub), "--problem", "icing-no:odal", "--dry-run"]) == 0
        assert "Dry run" in capsys.readouterr().out and client.recorded == []
        assert cli.main(["problem", "submit", str(sub), "--problem", "icing-no:odal"]) == 0
        assert "Recorded on v1" in capsys.readouterr().out and len(client.recorded) == 1
        assert cli.main(["problem", "submit", str(tmp_path / "missing.py"), "--problem", "icing-no:odal"]) == 2


# -- against the real framework, when it is new enough -----------------------------------------------


sdflow = pytest.importorskip("sdflow")
_recent = problem_cli.framework_is_recent(sdflow)


@pytest.mark.skipif(not _recent, reason=f"needs sdflow>={problem_cli.MIN_FRAMEWORK}")
class TestRealFramework:
    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        import numpy as np
        import pandas as pd
        import yaml

        index = pd.date_range("2024-01-01", "2024-04-01", freq="1h", tz="UTC", inclusive="left")
        (tmp_path / "a").mkdir()
        rng = np.random.default_rng(0)
        power = pd.DataFrame({"power": 10 + rng.normal(0, 1, len(index))}, index=index)
        power.to_parquet(tmp_path / "a" / "power.parquet")
        manifest = {
            "name": "toy",
            "fields": {"a/power": {"path": "a/power.parquet", "kind": "actual", "availability_lag": "2h"}},
            "problems": {
                "a": {
                    "fields": {"power": "a/power"},
                    "target": {"field": "power", "column": "power"},
                    "objective": {"metric": "mae"},
                    "schedule": {"daily": {"at": "10:00", "covers": ["12h", "35h"], "target_freq": "1h"}},
                    "splits": {
                        "train_end": "2024-02-01T00:00:00Z",
                        "validation": ["2024-02-01T00:00:00Z", "2024-03-01T00:00:00Z"],
                        "holdout": ["2024-03-01T00:00:00Z", "2024-04-01T00:00:00Z"],
                    },
                }
            },
        }
        (tmp_path / "rebase.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
        return tmp_path

    def test_check_runs_the_real_baseline_and_leak_check(self, repo: Path) -> None:
        report = problem_cli.run_check(f"{repo}:a", client=FakeClient(registered=False), framework=sdflow, k=2)
        statuses = _statuses(report)
        assert statuses["load"] == "ok" and statuses["leak check"] == "ok" and statuses["baseline"] == "ok"
        assert report["problem"] == "toy:a" and 0.5 < report["baseline"]["score"] < 1.5

    def test_submit_dry_run_with_a_real_submission(self, repo: Path, tmp_path: Path) -> None:
        sub = tmp_path / "sub.py"
        sub.write_text(
            "from sdflow.models import Predictor\n"
            "from sdflow.models.frames import forecast\n"
            "class Mean(Predictor):\n"
            "    def fit(self, train):\n"
            "        self.m = float(train.history('power')['power'].mean()); return self\n"
            "    def predict(self, obs):\n"
            "        return forecast(obs.target_index, point=self.m)\n"
            "def get_model():\n"
            "    return Mean()\n"
        )
        report = problem_cli.run_submit(
            sub, f"{repo}:a", client=FakeClient(registered=False), framework=sdflow, k=2, record=False
        )
        assert report["ok"] is True and report["model"] == "Mean" and report["n_origins"] > 0
