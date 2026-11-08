"""``rebase problem check``, ``rebase problem plot`` and ``rebase problem submit``.

The three commands close the loop between a problem as sdflow defines it and the
platform's record of it:

- ``check`` loads the problem (a registered name, or an ``rb://`` / directory manifest
  reference), compares its fingerprint with the registered versions, loads the data,
  counts the origins per split, runs the truncation-invariance leak check on a baseline
  and reports the baseline's score as the floor.
- ``plot`` draws the leaderboard of a problem version in the terminal (a bar per model
  and split against the reference scores), or to a PNG when matplotlib is installed.
- ``submit`` loads a submission module (sdflow's ``load_submission`` contract), checks it
  for leaks, evaluates it on a split and records the score on the registered version.

The functions that do the work take the client and the framework module as arguments,
so they are testable with fakes; the typer commands are thin.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Annotated, Any

import typer
from rich import box
from rich.console import Console
from rich.table import Table

from rebase._framework import framework_module
from rebase.client import Problem, RebaseError, problem_fingerprint, problem_spec

MIN_FRAMEWORK = "0.1.3"  # manifest references, truncation_invariance, training view at the first origin

STATUS_STYLE = {"ok": "rebase.success", "warn": "rebase.warning", "fail": "rebase.error", "skip": "rebase.muted"}


class Check(dict[str, Any]):
    """One row of a check report: ``{"check", "status", "detail"}``."""

    def __init__(self, check: str, status: str, detail: str) -> None:
        super().__init__(check=check, status=status, detail=detail)


# -- loading -------------------------------------------------------------------------------------


def is_manifest_reference(name: str) -> bool:
    return "/" in name or "://" in name


def load_problem(name: str, *, client: Any, framework: Any) -> tuple[Problem, Any]:
    """The platform ``Problem`` and the loaded framework problem for ``name``.

    A manifest reference (``rb://dataset/o/n:v``, ``o/n:v`` or a directory) is loaded by
    the framework first; the platform then knows it by the problem's own name.
    """
    loaded = framework.load_problem(name)
    problem = Problem(str(loaded.name) if is_manifest_reference(name) else name, client=client)
    problem._loaded = loaded
    return problem, loaded


def _framework_version(framework: Any) -> str:
    return str(getattr(framework, "__version__", "0"))


def _version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in version.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def framework_is_recent(framework: Any) -> bool:
    return _version_tuple(_framework_version(framework)) >= _version_tuple(MIN_FRAMEWORK)


# -- check -----------------------------------------------------------------------------------------


def registration_check(problem: Problem, spec: dict[str, Any], *, client: Any) -> Check:
    """Does the platform hold a version with this spec's fingerprint, and is it the latest?"""
    fingerprint = problem_fingerprint(spec)
    try:
        record = client.get_problem(problem.name)
        versions = client.list_problem_versions(problem.name)
    except RebaseError as exc:
        if getattr(exc, "status_code", None) == 404:
            return Check(
                "registration", "warn", f"{problem.name} is not registered; `rebase problem register` registers it"
            )
        return Check("registration", "warn", f"platform unreachable: {exc}")
    except Exception as exc:  # noqa: BLE001 - a check reports, it does not crash
        return Check("registration", "warn", f"platform unreachable: {exc}")
    latest = (record or {}).get("latest_version") or {}
    matching = [v for v in versions if v.get("fingerprint") == fingerprint]
    if not matching:
        latest_no = latest.get("version_number")
        return Check(
            "registration",
            "fail",
            f"no registered version has this spec (latest is v{latest_no}); "
            "the local definition drifted, `rebase problem register` mints the next version",
        )
    number = matching[0].get("version_number")
    if latest.get("fingerprint") == fingerprint:
        return Check("registration", "ok", f"registered as v{number} (latest)")
    return Check("registration", "warn", f"matches v{number}, but latest is v{latest.get('version_number')}")


def dataset_check(loaded: Any) -> tuple[Check, list[dict[str, Any]]]:
    started = time.perf_counter()
    try:
        dataset = loaded.load_dataset()
    except Exception as exc:  # noqa: BLE001
        return Check("dataset", "fail", f"load_dataset failed: {exc}"), []
    elapsed = time.perf_counter() - started
    fields: list[dict[str, Any]] = []
    for name, field in sorted(getattr(dataset, "fields", {}).items()):
        frame = getattr(field, "frame", None)
        fields.append(
            {
                "field": name,
                "kind": getattr(field, "kind", "-"),
                "rows": int(len(frame)) if frame is not None else None,
                "lag": str(getattr(field, "availability_lag", "-")),
            }
        )
    return Check("dataset", "ok", f"{len(fields)} fields loaded in {elapsed:.1f}s"), fields


def origins_check(loaded: Any) -> tuple[Check, dict[str, int]]:
    counts: dict[str, int] = {}
    for split in ("validation", "holdout"):
        try:
            counts[split] = len(loaded.origins(split))
        except Exception:  # noqa: BLE001
            counts[split] = 0
    empty = [split for split, n in counts.items() if n == 0]
    detail = ", ".join(f"{split} {n}" for split, n in counts.items())
    if empty:
        return Check("origins", "fail", f"{detail}; no origins in {', '.join(empty)}"), counts
    return Check("origins", "ok", detail), counts


def baseline_factory(framework: Any, loaded: Any) -> Callable[[], Any]:
    """A deterministic baseline for leak checks and floors: the training mean of the target.

    It is built from the environment the problem makes, so it forecasts the right
    field, column and quantiles without knowing the problem.
    """
    predictor_base = framework.models.Predictor
    forecast = framework.models.frames.forecast
    env = loaded.env("validation")
    target_field = env.target_field
    target_column = getattr(env, "target_column", None)
    levels = getattr(env, "quantiles", None)

    class TrainMean(predictor_base):  # type: ignore[misc, valid-type]
        output_kind = "quantiles" if levels else "point"
        quantiles = tuple(float(q) for q in levels) if levels else None

        def __init__(self) -> None:
            super().__init__(name="train-mean")
            self.value = 0.0

        def fit(self, train: Any) -> TrainMean:
            frame = train.history(target_field)
            column = target_column if target_column in frame.columns else frame.columns[0]
            self.value = float(frame[column].dropna().mean())
            return self

        def predict(self, obs: Any) -> Any:
            if self.quantiles:
                return forecast(obs.target_index, quantiles={q: self.value for q in self.quantiles})
            return forecast(obs.target_index, point=self.value)

    return TrainMean


def leak_check(loaded: Any, make_model: Callable[[], Any], *, framework: Any, split: str, k: int) -> Check:
    """Truncation invariance of ``make_model`` on ``loaded``: decisions must not change
    when the dataset is physically cut at each origin."""
    check = getattr(framework, "truncation_invariance", None)
    if check is None:
        installed = _framework_version(framework)
        return Check("leak check", "skip", f"needs sdflow>={MIN_FRAMEWORK} (installed {installed})")
    try:
        report = check(loaded, make_model, split=split, k=k)
    except Exception as exc:  # noqa: BLE001
        return Check("leak check", "fail", f"could not run: {exc}")
    checked = len(getattr(report, "checked", []))
    violations = list(getattr(report, "violations", []))
    if violations:
        first = violations[0]
        detail = f"{len(violations)} of {checked} origins differ when truncated; first: {first}"
        return Check("leak check", "fail", detail)
    return Check("leak check", "ok", f"{checked} origins invariant under truncation")


def baseline_check(loaded: Any, make_model: Callable[[], Any], *, framework: Any, split: str) -> tuple[Check, Any]:
    try:
        result = framework.evaluate(loaded, make_model(), split=split)
    except Exception as exc:  # noqa: BLE001
        return Check("baseline", "fail", f"evaluate failed: {exc}"), None
    return (
        Check(
            "baseline",
            "ok",
            f"train-mean {result.objective} {float(result.score):.4g} over {result.n_origins} origins ({split})",
        ),
        result,
    )


def run_check(
    name: str,
    *,
    client: Any,
    framework: Any,
    split: str = "validation",
    leak: bool = True,
    k: int = 4,
) -> dict[str, Any]:
    """Every check for one problem; the report is what the command prints or emits as JSON."""
    report: dict[str, Any] = {"name": name, "checks": [], "fields": [], "origins": {}, "reference_scores": []}
    try:
        problem, loaded = load_problem(name, client=client, framework=framework)
    except Exception as exc:  # noqa: BLE001
        report["checks"].append(Check("load", "fail", f"{type(exc).__name__}: {exc}"))
        report["ok"] = False
        return report
    report["problem"] = problem.name
    report["description"] = getattr(loaded, "description", None)
    report["checks"].append(
        Check("load", "ok", f"{problem.name} via {framework.__name__} {_framework_version(framework)}")
    )

    spec = problem_spec(loaded)
    report["fingerprint"] = problem_fingerprint(spec)
    report["objective"] = (spec.get("objective") or {}).get("metric")
    report["splits"] = spec.get("splits")
    report["reference_scores"] = spec.get("reference_scores") or []
    report["checks"].append(registration_check(problem, spec, client=client))

    dataset_result, fields = dataset_check(loaded)
    report["checks"].append(dataset_result)
    report["fields"] = fields
    origins_result, counts = origins_check(loaded)
    report["checks"].append(origins_result)
    report["origins"] = counts

    if dataset_result["status"] == "ok" and counts.get(split, 0) > 0:
        try:
            make_model = baseline_factory(framework, loaded)
        except Exception as exc:  # noqa: BLE001
            report["checks"].append(Check("baseline", "fail", f"could not build the baseline: {exc}"))
        else:
            if leak:
                report["checks"].append(leak_check(loaded, make_model, framework=framework, split=split, k=k))
            baseline_result, result = baseline_check(loaded, make_model, framework=framework, split=split)
            report["checks"].append(baseline_result)
            if result is not None:
                report["baseline"] = {"score": float(result.score), "n_origins": int(result.n_origins), "split": split}
    report["ok"] = all(c["status"] != "fail" for c in report["checks"])
    return report


def check_table(report: dict[str, Any], table_factory: Callable[[str], Table]) -> Table:
    table = table_factory(f"Check {report.get('problem') or report['name']}")
    table.add_column("Check", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail")
    for check in report["checks"]:
        style = STATUS_STYLE.get(check["status"], "")
        table.add_row(check["check"], f"[{style}]{check['status']}[/{style}]", check["detail"])
    return table


def fields_table(fields: list[dict[str, Any]], table_factory: Callable[[str], Table]) -> Table:
    table = table_factory("Fields")
    table.add_column("Field", no_wrap=True)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Rows", justify="right")
    table.add_column("Lag", no_wrap=True)
    for field in fields:
        rows = f"{field['rows']:,}" if field["rows"] is not None else "-"
        table.add_row(field["field"], str(field["kind"]), rows, field["lag"])
    return table


# -- plot ------------------------------------------------------------------------------------------

BAR_WIDTH = 30


def leaderboard_rows(
    scores: Iterable[dict[str, Any]],
    *,
    reference_scores: Iterable[dict[str, Any]] = (),
    lower_is_better: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Scores grouped by split, best first, with the reference scores folded into every split."""
    by_split: dict[str, list[dict[str, Any]]] = {}
    for score in scores:
        if score.get("score") is None:
            continue
        by_split.setdefault(str(score.get("split") or "validation"), []).append(
            {"model": str(score.get("model") or "-"), "score": float(score["score"]), "kind": "recorded"}
        )
    references = [
        {"model": str(ref.get("team") or "-"), "score": float(ref["score"]), "kind": "reference"}
        for ref in reference_scores
        if ref.get("score") is not None
    ]
    for rows in by_split.values():
        rows.extend(dict(ref) for ref in references)
        rows.sort(key=lambda row: row["score"], reverse=not lower_is_better)
    return by_split


def plot_table(
    problem_name: str,
    scores: Iterable[dict[str, Any]],
    *,
    reference_scores: Iterable[dict[str, Any]] = (),
    lower_is_better: bool = True,
    metric: str | None = None,
    table_factory: Callable[[str], Table],
) -> Table | None:
    grouped = leaderboard_rows(scores, reference_scores=reference_scores, lower_is_better=lower_is_better)
    if not grouped:
        return None
    direction = "lower" if lower_is_better else "higher"
    table = table_factory(f"Leaderboard {problem_name}" + (f" ({metric}, {direction} is better)" if metric else ""))
    table.add_column("Split", no_wrap=True)
    table.add_column("Model", style="rebase.value")
    table.add_column("Score", justify="right", no_wrap=True)
    table.add_column("", no_wrap=True)
    for split, rows in grouped.items():
        top = max(abs(row["score"]) for row in rows) or 1.0
        for i, row in enumerate(rows):
            width = max(1, round(BAR_WIDTH * abs(row["score"]) / top))
            bar = "█" * width
            style = "rebase.muted" if row["kind"] == "reference" else ("rebase.success" if i == 0 else "rebase.value")
            label = row["model"] + ("  (reference)" if row["kind"] == "reference" else "")
            table.add_row(split if i == 0 else "", label, f"{row['score']:.4g}", f"[{style}]{bar}[/{style}]")
    return table


def plot_png(
    problem_name: str,
    scores: Iterable[dict[str, Any]],
    out: Path,
    *,
    reference_scores: Iterable[dict[str, Any]] = (),
    lower_is_better: bool = True,
    metric: str | None = None,
) -> Path:
    """The same leaderboard as a PNG; needs matplotlib (``pip install matplotlib``)."""
    try:
        import matplotlib  # ty: ignore[unresolved-import]

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt  # ty: ignore[unresolved-import]
    except ImportError as exc:
        raise RuntimeError("plotting to a file needs matplotlib: pip install matplotlib") from exc
    grouped = leaderboard_rows(scores, reference_scores=reference_scores, lower_is_better=lower_is_better)
    if not grouped:
        raise RuntimeError(f"no scores recorded on {problem_name}")
    height = 1.2 + 0.5 * sum(len(rows) for rows in grouped.values())
    fig, axes = plt.subplots(len(grouped), 1, figsize=(8, height), squeeze=False)
    for ax, (split, rows) in zip(axes[:, 0], grouped.items(), strict=True):
        labels = [row["model"] for row in rows][::-1]
        values = [row["score"] for row in rows][::-1]
        colors = ["#9aa0a6" if row["kind"] == "reference" else "#1a73e8" for row in rows][::-1]
        ax.barh(labels, values, color=colors)
        ax.set_title(f"{split}" + (f" — {metric}" if metric else ""), loc="left", fontsize=10)
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="x", alpha=0.3)
    fig.suptitle(f"{problem_name} ({'lower' if lower_is_better else 'higher'} is better)", fontsize=11)
    fig.tight_layout()
    out = Path(out)
    fig.savefig(out, dpi=150)
    plt.close(fig)
    return out


def problem_reference(client: Any, name: str) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Reference scores, direction and metric of the latest registered version."""
    try:
        record = client.get_problem(name)
    except Exception:  # noqa: BLE001
        return [], True, None
    spec = ((record or {}).get("latest_version") or {}).get("spec") or {}
    objective = spec.get("objective") or {}
    lower_is_better = bool(objective.get("lower_is_better", True))
    return list(spec.get("reference_scores") or []), lower_is_better, objective.get("metric")


# -- submit ----------------------------------------------------------------------------------------


def run_submit(
    path: Path,
    name: str,
    *,
    client: Any,
    framework: Any,
    split: str = "holdout",
    model_name: str | None = None,
    leak: bool = True,
    k: int = 4,
    record: bool = True,
) -> dict[str, Any]:
    """Load a submission, leak-check it, evaluate it on ``split`` and record the score."""
    load_submission = framework.run.submission.load_submission
    problem, loaded = load_problem(name, client=client, framework=framework)
    report: dict[str, Any] = {"problem": problem.name, "submission": str(path), "split": split, "checks": []}

    def make_model() -> Any:
        model = load_submission(path)
        if model_name:
            model.name = model_name
        return model

    if leak:
        check = leak_check(loaded, make_model, framework=framework, split=split, k=k)
        report["checks"].append(check)
        if check["status"] == "fail":
            report["ok"] = False
            return report

    result = framework.evaluate(loaded, make_model(), split=split)
    report["model"] = str(result.model)
    report["metric"] = str(result.objective)
    report["score"] = float(result.score)
    report["n_origins"] = int(result.n_origins)
    rank = getattr(result, "rank_against", None)
    if callable(rank):
        try:
            report["rank"] = rank(loaded)
        except Exception:  # noqa: BLE001
            report["rank"] = None
    if record:
        recorded = problem.record(result, source={"submission": Path(path).name})
        report["recorded"] = {"id": recorded.get("id"), "version_number": recorded.get("version_number")}
    report["ok"] = True
    return report


def run_register(name: str, *, client: Any, framework: Any) -> dict[str, Any]:
    """Register ``name`` (a registered name or a manifest reference) with the active workspace.

    Idempotent: an unchanged spec returns the existing version, a changed one mints the next.
    A manifest reference is recorded in the version's source so the leaderboard can say
    where the data lives.
    """
    problem, loaded = load_problem(name, client=client, framework=framework)
    spec = problem_spec(loaded)
    source: dict[str, Any] = {
        "framework": getattr(framework, "__name__", "sdflow"),
        "framework_version": _framework_version(framework),
    }
    if is_manifest_reference(name):
        source["reference"] = name
    result = client.register_problem(problem.name, spec=spec, description=spec.get("description"), source=source)
    version = result.get("version") or {}
    return {
        "problem": problem.name,
        "created": bool(result.get("created")),
        "version_number": version.get("version_number"),
        "fingerprint": problem_fingerprint(spec),
    }


# -- commands --------------------------------------------------------------------------------------


def register(
    app: typer.Typer,
    *,
    client_factory: Callable[[], Any],
    console: Console,
    print_json: Callable[[Any], None],
    table_factory: Callable[[str], Table] | None = None,
) -> None:
    """Attach the ``register``, ``check``, ``plot`` and ``submit`` commands to ``rebase problem``."""

    def _table(title: str) -> Table:
        if table_factory is not None:
            return table_factory(title)
        return Table(title=title, box=box.ASCII, show_header=True)

    @app.command("register")
    def problem_register_command(
        name: Annotated[str, typer.Argument(help="Problem name or manifest reference (`rb://dataset/o/n:v`).")],
        json_output: Annotated[bool, typer.Option("--json", "-j", help="Print machine-readable JSON output.")] = False,
    ) -> None:
        """Register a problem's spec with the workspace; an unchanged spec is a no-op."""
        report = run_register(name, client=client_factory(), framework=framework_module())
        if json_output:
            print_json(report)
            return
        verb = "Registered" if report["created"] else "Already registered"
        console.print(
            f"[rebase.success]{verb}[/rebase.success] [rebase.value]{report['problem']}[/rebase.value] "
            f"as v{report['version_number']} (spec {report['fingerprint'][:12]})."
        )

    @app.command("check")
    def problem_check_command(
        name: Annotated[
            str,
            typer.Argument(
                help="Problem name ('icing-no:odal') or manifest reference ('rb://dataset/<owner>/<repo>:<variant>')."
            ),
        ],
        split: Annotated[
            str, typer.Option("--split", "-s", help="Split for the leak check and the baseline floor.")
        ] = "validation",
        leak: Annotated[
            bool, typer.Option("--leak-check/--no-leak-check", "-l", help="Run the truncation-invariance leak check.")
        ] = True,
        origins: Annotated[int, typer.Option("--origins", "-k", help="Origins sampled by the leak check.")] = 4,
        json_output: Annotated[bool, typer.Option("--json", "-j", help="Print machine-readable JSON output.")] = False,
    ) -> None:
        """Check a problem: it loads, its spec is registered, its data resolves, its splits have origins,
        a baseline passes the leak check, and what the floor is."""
        report = run_check(
            name, client=client_factory(), framework=framework_module(), split=split, leak=leak, k=origins
        )
        if json_output:
            print_json(report)
        else:
            console.print(check_table(report, _table))
            if report.get("fields"):
                console.print(fields_table(report["fields"], _table))
            if report.get("reference_scores"):
                refs = ", ".join(f"{r.get('team')} {float(r['score']):.4g}" for r in report["reference_scores"])
                console.print(f"[rebase.muted]Reference scores: {refs}[/rebase.muted]")
        if not report.get("ok"):
            raise typer.Exit(code=1)

    @app.command("plot")
    def problem_plot_command(
        name: Annotated[str, typer.Argument(help="Problem name, e.g. 'icing-no:odal'.")],
        version: Annotated[
            int | None, typer.Option("--version", "-v", help="Problem version; defaults to the latest.")
        ] = None,
        split: Annotated[str | None, typer.Option("--split", "-s", help="Only this split.")] = None,
        out: Annotated[
            Path | None,
            typer.Option("--out", "-o", help="Write a PNG here instead of drawing in the terminal (matplotlib)."),
        ] = None,
    ) -> None:
        """Draw the leaderboard of a problem version: a bar per model and split against the reference scores."""
        client = client_factory()
        scores = client.list_problem_scores(name, version=version, split=split, model=None, best=True)
        references, lower_is_better, metric = problem_reference(client, name)
        if out is not None:
            try:
                written = plot_png(
                    name, scores, out, reference_scores=references, lower_is_better=lower_is_better, metric=metric
                )
            except RuntimeError as exc:
                console.print(f"[rebase.error]{exc}[/rebase.error]")
                raise typer.Exit(code=1) from None
            console.print(f"[rebase.success]Wrote {written}[/rebase.success]")
            return
        table = plot_table(
            name,
            scores,
            reference_scores=references,
            lower_is_better=lower_is_better,
            metric=metric,
            table_factory=_table,
        )
        if table is None:
            console.print(
                f"No scores recorded on {name}. `rebase problem submit <module.py> --problem {name}` records one."
            )
            return
        console.print(table)

    @app.command("submit")
    def problem_submit_command(
        path: Annotated[
            Path,
            typer.Argument(
                help="Submission module: `model = ...` or `get_model()` returning an sdflow Predictor or Agent."
            ),
        ],
        problem: Annotated[str, typer.Option("--problem", "-p", help="Problem name or manifest reference.")],
        split: Annotated[str, typer.Option("--split", "-s", help="Split to score.")] = "holdout",
        model_name: Annotated[
            str | None, typer.Option("--name", "-n", help="Record the score under this model name.")
        ] = None,
        leak: Annotated[
            bool,
            typer.Option(
                "--leak-check/--no-leak-check",
                "-l",
                help="Refuse to record a submission that fails truncation invariance.",
            ),
        ] = True,
        origins: Annotated[int, typer.Option("--origins", "-k", help="Origins sampled by the leak check.")] = 4,
        dry_run: Annotated[bool, typer.Option("--dry-run", "-d", help="Evaluate and print, record nothing.")] = False,
        json_output: Annotated[bool, typer.Option("--json", "-j", help="Print machine-readable JSON output.")] = False,
    ) -> None:
        """Evaluate a submission on a problem split and record the score on the registered version."""
        if not path.exists():
            console.print(f"[rebase.error]{path} does not exist[/rebase.error]")
            raise typer.Exit(code=2)
        report = run_submit(
            path, problem, client=client_factory(), framework=framework_module(), split=split,
            model_name=model_name, leak=leak, k=origins, record=not dry_run,
        )  # fmt: skip
        if json_output:
            print_json(report)
        else:
            for check in report["checks"]:
                style = STATUS_STYLE.get(check["status"], "")
                console.print(f"[{style}]{check['check']}: {check['status']}[/{style}] {check['detail']}")
            if report.get("ok"):
                rank = f", rank {report['rank']} against the reference scores" if report.get("rank") else ""
                console.print(
                    f"[rebase.value]{report['model']}[/rebase.value] on {report['problem']} [{split}]: "
                    f"{report['metric']} {report['score']:.4g} over {report['n_origins']} origins{rank}"
                )
                recorded = report.get("recorded")
                if recorded:
                    version, score_id = recorded.get("version_number"), recorded.get("id")
                    console.print(f"[rebase.success]Recorded on v{version} (score {score_id}).[/rebase.success]")
                elif dry_run:
                    console.print("[rebase.muted]Dry run: nothing recorded.[/rebase.muted]")
        if not report.get("ok"):
            raise typer.Exit(code=1)
