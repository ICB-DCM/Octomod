"""One sigma per condition (`noise.per: condition`), asserted on a real compile.

`noise.per: condition` renders `sigma_<obs>_<cond>` per condition and fills PEtab's
noiseParameters row by row, the way `per: condition` works for a scale factor.

  1. grammar: the contract declares it; `change_noise_model` takes `new_per`; `apply_patch` sets it;
  2. render: an estimated sigma per training condition, none for the held-out one, lint clean;
  3. readers: `sigma_series` resolves per condition, `resolve_sigmas` has no single number;
     a condition is read from its own rows, the held-out one from the held-out table,
     and one without rows is given no other condition's sigma or scaling;
  4. fit: a seeded multistart recovers the planted asymmetry; each arm is judged separately.

A sigma that comes with the data, one number per row, on the same model:

  5. written and read as a number, held by the simulator row by row, and the
     objective equals the Gaussian likelihood written out by hand.

    uv run python tests/per_condition_sigma_unit.py
"""

from __future__ import annotations

import logging
import math
import numbers
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
logging.disable(logging.WARNING)

from _harness import check, finish  # noqa: E402
from _record import rnd, temp_record  # noqa: E402

from octomod.agents import ROLES  # noqa: E402
from octomod.gates.petab_gates import (  # noqa: E402
    PetabTables,
    noise_band,
    per_condition_sigmas,
    resolve_sigmas,
)
from octomod.orchestration.ledger import Ledger  # noqa: E402
from octomod.result import node as tree  # noqa: E402
from octomod.spec import WorkflowSpec  # noqa: E402
from octomod.workflow_modules.assembly import assembly_edit, petab_io  # noqa: E402
from octomod.workflow_modules.assembly import engine as assembly_module  # noqa: E402
from octomod.workflow_modules.estimation import problem as estimation  # noqa: E402
from octomod.workflow_modules.evaluation.engine import (  # noqa: E402
    _holdout_eval,
    structural_misfit_evidence,
)
from octomod.workflow_modules.model.simwrap import SimError  # noqa: E402

SD_LOW, SD_MID = 0.05, 0.30  # the planted asymmetry between the two training arms
K = 0.3
PARAMETERS = [
    {"id": "kcat", "lb": 1e-3, "ub": 10.0, "nominal_value": K, "estimate": True}
]
# The objective is compared with a closed form, so the only difference is the
# integrator's error, which is orders below this. One sigma shared by the rows
# of a condition moves the objective of the per-row case by more than 100.
LIKELIHOOD_TOL = 1e-4


def _sbml() -> str:
    import antimony

    antimony.clearPreviousLoads()
    antimony.loadAntimonyString(
        "model m\n  compartment cell = 1;\n  species A in cell = 1;\n"
        "  species B in cell = 0;\n  u = 1;\n  kcat = 0.3;\n  J0: A -> B; kcat*u*A;\nend"
    )
    return antimony.getSBMLString(antimony.getMainModuleName())


ASSEMBLY = {
    "observables": [
        {
            "observable_id": "obs_b",
            "maps_to_label": "b",
            "formula": "B",
            "transformation": "lin",
            "rationale": "unit fixture",
        }
    ],
    "noise": [
        {
            "observable_id": "obs_b",
            "distribution": "normal",
            "formula": "sigma_obs_b",
            "estimate_sigma": True,
            "per": "condition",
        }
    ],
    "scaling": [{"observable_id": "obs_b", "mode": "none"}],
    "conditions": [
        {"condition_id": "c_low", "maps_to_label": "u=1", "overrides": {"u": 1.0}},
        {"condition_id": "c_mid", "maps_to_label": "u=2", "overrides": {"u": 2.0}},
        {"condition_id": "c_hold", "maps_to_label": "u=3", "overrides": {"u": 3.0}},
    ],
}


def _long_df(seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    for u, sd in ((1.0, SD_LOW), (2.0, SD_MID), (3.0, 0.1)):
        for t in (0.5, 1.0, 2.0, 4.0, 8.0):
            mean = 1.0 - math.exp(-K * u * t)
            for rep in (1, 2, 3):
                rows.append(
                    {
                        "observable_label": "b",
                        "condition_label": f"u={u:g}",
                        "condition_key": f"u={u:g}",
                        "time": t,
                        "value": mean + rng.normal(0.0, sd),
                        "replicate": rep,
                    }
                )
    return pd.DataFrame(rows)


class _Ctx:
    """Just the surface `_merge_to_petab` touches — on a record (`root` is
    the run record's root node; a single-model round)."""

    def __init__(self, root, spec):
        self.root = root
        self.spec = spec
        self.ledger = Ledger(root)
        self.round_idx = 0
        self.candidate = None
        self.testcase = {"holdout": {"condition_labels": ["u=3"]}}

    @property
    def round(self):
        return rnd(self.root, self.round_idx)

    @property
    def work(self):
        return tree.work_node(self.round, self.candidate)

    @property
    def model(self):
        return tree.model_node(self.round, self.candidate)


def test_grammar() -> None:
    contract = ROLES["observation"].contract
    check(
        "the observation contract declares noise.per with both values",
        '"per": "observable|condition"' in contract and "noise.per" in contract,
    )
    check(
        "the expansion agent is offered the axis form (new_per)",
        "new_per" in ROLES["revision"].contract,
    )
    ents, pars = {"A", "B", "u", "kcat"}, {"kcat", "sigma_obs_b"}
    ok = assembly_edit.validate_patch(
        {"change_noise_model": {"observable_id": "obs_b", "new_per": "condition"}},
        model_entities=ents,
        parameter_ids=pars,
        assembly=ASSEMBLY,
    )
    check("`new_per: condition` alone is a valid change_noise_model", ok == [], str(ok))
    bad = assembly_edit.validate_patch(
        {"change_noise_model": {"observable_id": "obs_b", "new_per": "donor"}},
        model_entities=ents,
        parameter_ids=pars,
        assembly=ASSEMBLY,
    )
    check(
        "an unknown `new_per` is refused naming the legal values",
        any("new_per" in p and "condition" in p for p in bad),
        str(bad),
    )
    asm = {**ASSEMBLY, "noise": [{**ASSEMBLY["noise"][0], "per": "observable"}]}
    out = assembly_edit.apply_patch(
        asm, {"change_noise_model": {"observable_id": "obs_b", "new_per": "condition"}}
    )
    check(
        "apply_patch sets per on the noise block and touches nothing else",
        out["noise"][0]["per"] == "condition"
        and out["noise"][0]["formula"] == "sigma_obs_b"
        and asm["noise"][0]["per"] == "observable",
    )


def test_render_readers_and_fit() -> None:
    spec = WorkflowSpec.load(REPO / "workflows" / "default.yaml")
    with temp_record() as root:
        ctx = _Ctx(root, spec)
        (ctx.model / "parameters").put(PARAMETERS)
        sbml = _sbml()
        long_df = _long_df()
        petab_dir = ctx.work / "petab"  # the unit of work's `petab` group
        assembly_module._merge_to_petab(ctx, ASSEMBLY, sbml, long_df, petab_dir)

        par = (petab_dir / "parameters").table().set_index("parameterId")
        meas = (petab_dir / "measurements").table()
        hold = (petab_dir / "holdout_measurements").table()
        obs = (petab_dir / "observables").table()
        check(
            "two ESTIMATED sigma rows, one per training condition",
            {"sigma_obs_b_c_low", "sigma_obs_b_c_mid"} <= set(par.index)
            and int(par.loc["sigma_obs_b_c_low", "estimate"]) == 1
            and int(par.loc["sigma_obs_b_c_mid", "estimate"]) == 1,
            str(sorted(par.index)),
        )
        check(
            "the held-out condition gets NO sigma parameter (petablint forbids an "
            "unreferenced one; T2' uses the replicate floor)",
            "sigma_obs_b_c_hold" not in par.index,
            str(sorted(par.index)),
        )
        check(
            "no shared sigma_obs_b row remains",
            "sigma_obs_b" not in par.index,
        )
        by_row = dict(
            zip(meas["simulationConditionId"], meas["noiseParameters"], strict=False)
        )
        check(
            "every training row names ITS condition's sigma",
            by_row == {"c_low": "sigma_obs_b_c_low", "c_mid": "sigma_obs_b_c_mid"}
            and meas["noiseParameters"].notna().all(),
            str(by_row),
        )
        check(
            "held-out rows name the held-out sigma",
            set(hold["noiseParameters"]) == {"sigma_obs_b_c_hold"},
            str(set(hold["noiseParameters"])),
        )
        check(
            "the noiseFormula keeps the canonical placeholder",
            obs["noiseFormula"].tolist() == ["noiseParameter1_obs_b"],
            str(obs["noiseFormula"].tolist()),
        )
        rows = [x for x in ctx.ledger.entries() if x.get("noise_per_condition")]
        check(
            "the assembly ledgers the choice: 2 estimated sigmas, each in k, held-out unfitted",
            len(rows) == 1
            and "2 estimated" in rows[0]["note"]
            and "c_hold" in rows[0]["note"]
            and "no sigma parameter" in rows[0]["note"],
            rows[0]["note"][:160] if rows else "no row",
        )
        import petab.v1 as petab

        # the problem from the record: yaml, tables and the model's SBML
        inp = petab_io.from_work(ctx.work, ctx.model)
        problem = petab_io.load_problem(inp)
        check(
            "petablint accepts the problem",
            (petab_dir / "problem_yaml").exists()
            and not petab.lint.lint_problem(problem),
        )

        # -- the readers ------------------------------------------------------
        tables = PetabTables(
            observables=obs,
            conditions=(petab_dir / "conditions").table(),
            measurements=meas,
            parameters=par.reset_index(),
            sbml=sbml,
        )
        values = {"sigma_obs_b_c_low": 0.07, "sigma_obs_b_c_mid": 0.29, "kcat": 0.3}
        s_low = tables.sigma_series("obs_b", "c_low", np.array([1.0, 2.0]), values)
        s_mid = tables.sigma_series("obs_b", "c_mid", np.array([1.0, 2.0]), values)
        check(
            "sigma_series resolves each condition to ITS parameter",
            np.allclose(s_low, 0.07) and np.allclose(s_mid, 0.29),
            f"{s_low} {s_mid}",
        )
        # a noise formula may also carry the observable's own placeholders
        # (PEtab's flattening writes `observableParameter1_<obs> * noiseParameter1_<obs>`)
        scaled = PetabTables(
            observables=obs.assign(
                noiseFormula="observableParameter1_obs_b * noiseParameter1_obs_b"
            ),
            conditions=tables.conditions,
            measurements=meas.assign(observableParameters="xi_b"),
            parameters=par.reset_index(),
            sbml=sbml,
        )
        s_scaled = scaled.sigma_series(
            "obs_b", "c_low", np.array([1.0, 2.0]), {**values, "xi_b": 2.0}
        )
        check(
            "a noise formula's observable-parameter placeholder resolves too",
            scaled.noise_expression("obs_b", "c_low") == "xi_b * sigma_obs_b_c_low"
            and np.allclose(s_scaled, 0.14),
            f"{scaled.noise_expression('obs_b', 'c_low')} {s_scaled}",
        )
        one = resolve_sigmas(tables, values=values)
        check(
            "resolve_sigmas says there is no single number (nan), as for state-dependent noise",
            "obs_b" in one and math.isnan(one["obs_b"]),
            str(one),
        )
        pc = per_condition_sigmas(tables, values=values)
        check(
            "per_condition_sigmas gives both, keyed by condition",
            pc == {"obs_b": {"c_low": 0.07, "c_mid": 0.29}},
            str(pc),
        )

        # -- a condition is read from its own rows ----------------------------
        # c_hold has no training rows; its held-out rows name its own sigma
        with_heldout = PetabTables(
            observables=obs,
            conditions=tables.conditions,
            measurements=meas,
            parameters=par.reset_index(),
            sbml=sbml,
            holdout_measurements=hold,
        )
        check(
            "a held-out condition names the sigma of its own rows",
            with_heldout.noise_expression("obs_b", "c_hold") == "sigma_obs_b_c_hold",
            with_heldout.noise_expression("obs_b", "c_hold"),
        )
        # that sigma was never estimated, so the held-out band carries no noise
        heldout_noise = noise_band(with_heldout, "obs_b", "c_hold", [1.0, 2.0], values)
        check(
            "that sigma has no value, and no other condition's is used for the band",
            heldout_noise is None,
            str(heldout_noise),
        )
        heldout_score = _holdout_eval(with_heldout, hold, values, [], spec)["groups"][0]
        check(
            "the held-out score says that its band carries no noise",
            heldout_score.get("band_source")
            == "ensemble min/max alone: this condition has no sigma",
            str(heldout_score.get("band_source")),
        )
        scaled_observable = obs.assign(
            observableFormula="observableParameter1_obs_b * B"
        )
        scaling_per_condition = meas.assign(
            observableParameters="scale_" + meas["simulationConditionId"].astype(str)
        )
        scaled_per_condition = PetabTables(
            observables=scaled_observable,
            conditions=tables.conditions,
            measurements=scaling_per_condition,
            parameters=par.reset_index(),
            sbml=sbml,
            holdout_measurements=hold.assign(observableParameters="scale_c_hold"),
        )
        check(
            "and the scaling of its own rows",
            scaled_per_condition.observable_expression("obs_b", "c_hold")
            == "scale_c_hold * B",
            scaled_per_condition.observable_expression("obs_b", "c_hold"),
        )
        times = np.array([1.0, 2.0])
        scalings = {"scale_c_low": 2.0, "scale_c_mid": 3.0, "scale_c_hold": 5.0}
        simulated = scaled_per_condition.simulate_observables(
            "c_hold", times, {**scalings, "kcat": K}
        )["obs_b"]
        # c_hold sets u = 3. The simulation is read off 201 points, which is
        # exact to far below 1e-3; another condition's scaling is off by 40%.
        own_scaling = 5.0 * (1.0 - np.exp(-K * 3.0 * times))
        check(
            "so the held-out condition is simulated with its own scaling",
            np.allclose(simulated, own_scaling, rtol=1e-3),
            f"{simulated} vs {own_scaling}",
        )
        # without the held-out table c_hold has no rows at all, and the two
        # training conditions name different sigmas: there is none to give it
        try:
            borrowed, refusal = tables.noise_expression("obs_b", "c_hold"), ""
        except SimError as err:
            borrowed, refusal = None, str(err)
        check(
            "a condition without rows is not given another condition's sigma",
            borrowed is None and "c_hold" in refusal,
            borrowed or refusal,
        )
        training_only = PetabTables(
            observables=scaled_observable,
            conditions=tables.conditions,
            measurements=scaling_per_condition,
            parameters=par.reset_index(),
            sbml=sbml,
        )
        undefined = training_only.simulate_observables(
            "c_hold", times, {**scalings, "kcat": K}
        )["obs_b"]
        check(
            "and an observable without a scaling in a condition has no value there",
            bool(np.all(np.isnan(undefined))),
            str(undefined),
        )
        one_sigma = PetabTables(
            observables=obs,
            conditions=tables.conditions,
            measurements=meas.assign(noiseParameters="sigma_obs_b"),
            parameters=par.reset_index(),
            sbml=sbml,
        )
        check(
            "one sigma on every row is the observable's, in any condition",
            one_sigma.noise_expression("obs_b", "c_hold") == "sigma_obs_b",
            one_sigma.noise_expression("obs_b", "c_hold"),
        )

        # -- the fit: compile, recover the planted asymmetry -------------------
        prob, _pp, _ = estimation.build_problem(inp, {}, spec)
        names = list(prob.x_names)
        check(
            "both training sigmas are FREE parameters of the built problem",
            {"sigma_obs_b_c_low", "sigma_obs_b_c_mid"}
            <= {names[i] for i in prob.x_free_indices}
            and "sigma_obs_b_c_hold" not in names,
            f"free={[names[i] for i in prob.x_free_indices]}",
        )
        result = estimation.run_multistart(prob, 4, 20260914, spec)
        best = result.optimize_result.list[0]
        check(
            "the multistart reaches a finite optimum",
            best.fval is not None and math.isfinite(float(best.fval)),
            str(best.fval),
        )
        x_full = prob.get_full_vector(best.x, prob.x_fixed_vals)
        unscaled = estimation.x_to_unscaled_dict(
            np.asarray(x_full, float), names, estimation.parameter_scales(inp)
        )
        lo, mid = unscaled["sigma_obs_b_c_low"], unscaled["sigma_obs_b_c_mid"]
        check(
            f"the fitted sigmas recover the planted asymmetry ({SD_LOW} vs {SD_MID}): mid/low > 2.5",
            mid / lo > 2.5
            and 0.3 * SD_LOW < lo < 3 * SD_LOW
            and 0.4 * SD_MID < mid < 2.5 * SD_MID,
            f"low {lo:.3f} mid {mid:.3f} kcat {unscaled['kcat']:.3f}",
        )
        # -- the misfit evidence judges each arm against the floor -------------
        train = long_df[long_df["condition_label"] != "u=3"]
        ev = structural_misfit_evidence(
            tables,
            unscaled,
            train,
            [],
            spec,
            obs_labels={"obs_b": "b"},
            cond_labels={"c_low": "u=1", "c_mid": "u=2"},
        )
        recs = {
            r.get("condition"): r
            for r in (ev.get("signals") or {}).get("sigma_vs_floor") or []
        }
        check(
            "sigma_vs_floor carries one record per condition, against the pooled floor",
            set(recs) == {"c_low", "c_mid"}
            and all("floor_dof" in r for r in recs.values()),
            str(list(recs)),
        )
        if set(recs) == {"c_low", "c_mid"}:
            check(
                "the noisy arm's ratio to the floor is the larger one",
                recs["c_mid"]["ratio"] > recs["c_low"]["ratio"],
                f"low {recs['c_low']['ratio']} mid {recs['c_mid']['ratio']}",
            )


def _is_number(cell) -> bool:
    return isinstance(cell, numbers.Number) and not isinstance(cell, bool)


def test_sigma_per_row_from_the_data() -> None:
    """The data carry an error column: the sigma is fixed, one number per row.
    The reference is independent of the engine: the model has a closed-form
    solution and the Gaussian likelihood is written out by hand."""
    spec = WorkflowSpec.load(REPO / "workflows" / "default.yaml")
    with temp_record() as root:
        ctx = _Ctx(root, spec)
        (ctx.model / "parameters").put(PARAMETERS)
        # every row its own sigma: a factor of 80 within a condition, and more
        # than six significant digits
        long_df = _long_df()
        long_df["sigma"] = 0.0123456789 * 1.37 ** (np.arange(len(long_df)) % 15)
        petab_dir = ctx.work / "petab"
        assembly_module._merge_to_petab(ctx, ASSEMBLY, _sbml(), long_df, petab_dir)

        # -- written -----------------------------------------------------------
        meas = (petab_dir / "measurements").table()
        hold = (petab_dir / "holdout_measurements").table()
        par = (petab_dir / "parameters").table()
        written = pd.concat([meas, hold], ignore_index=True)
        cells = list(written["noiseParameters"])
        check(
            "every sigma cell of the fitted and the held-out table is a number",
            all(_is_number(c) for c in cells),
            f"types {sorted({type(c).__name__ for c in cells})}",
        )
        # the measured values are distinct, so a value names its data row
        want = dict(zip(long_df["value"], long_df["sigma"], strict=True))
        got = dict(zip(written["measurement"], cells, strict=True))
        wrong = [v for v in want if v not in got or float(got[v]) != want[v]]
        check(
            "every row carries the sigma of its own data row, unrounded",
            len(got) == len(want) and not wrong,
            f"{len(wrong)} of {len(want)} rows differ",
        )
        check(
            "the data's sigma adds no sigma parameter",
            list(par["parameterId"]) == ["kcat"],
            str(list(par["parameterId"])),
        )

        # -- read --------------------------------------------------------------
        # a record can hold the column as text, and a table read from a file
        # does whenever the column mixes numbers with parameter names
        inp = petab_io.from_work(ctx.work, ctx.model)
        as_text = inp.with_tables(
            measurements=inp.measurements.assign(
                noiseParameters=[
                    repr(float(c)) for c in inp.measurements["noiseParameters"]
                ]
            )
        )
        loaded = list(petab_io.load_problem(as_text).measurement_df["noiseParameters"])
        check(
            "a sigma held as text is read as a number",
            all(_is_number(c) for c in loaded)
            and [float(c) for c in loaded] == [want[v] for v in meas["measurement"]],
            f"types {sorted({type(c).__name__ for c in loaded})}",
        )
        text = list(as_text.measurements["noiseParameters"])
        mixed = as_text.with_tables(
            measurements=as_text.measurements.assign(
                noiseParameters=["sigma_x", "0.1;0.2", *text[2:]]
            )
        )
        kept = list(petab_io.load_problem(mixed).measurement_df["noiseParameters"])
        check(
            "a parameter name and a list of two stay text beside the numbers",
            kept[:2] == ["sigma_x", "0.1;0.2"] and all(_is_number(c) for c in kept[2:]),
            str(kept[:3]),
        )
        # with any other noise formula the cell is a parameter of the formula,
        # not the sigma, and the simulator would take a number as the sigma
        scaled = as_text.with_tables(
            observables=as_text.observables.assign(
                noiseFormula="noiseParameter1_obs_b * obs_b"
            )
        )
        untouched = list(
            petab_io.load_problem(scaled).measurement_df["noiseParameters"]
        )
        check(
            "the cell stays as written when the noise formula is more than the placeholder",
            untouched == text,
            str(untouched[:2]),
        )

        # -- held by the simulator ---------------------------------------------
        # built from the text form, the one that needs the reading above
        prob, petab_problem, _ = estimation.build_problem(as_text, {}, spec)
        held = {}
        for edata in prob.objective.edatas:
            y = np.asarray(edata.get_measurements(), float)
            s = np.asarray(edata.get_noise_scales(), float)
            held.update({float(a): float(b) for a, b in zip(y, s, strict=True)})
        train_want = {float(v): want[v] for v in meas["measurement"]}
        off = [v for v, s in train_want.items() if held.get(v) != s]
        check(
            "the simulator holds each fitted row's own sigma",
            len(held) == len(train_want) and not off,
            f"{len(off)} of {len(train_want)} rows differ",
        )

        # -- in the likelihood -------------------------------------------------
        # the negative log-likelihood at kcat = K, each row with its own sigma
        train = long_df[long_df["condition_label"] != "u=3"]
        u_of = {c["maps_to_label"]: c["overrides"]["u"] for c in ASSEMBLY["conditions"]}
        u = train["condition_label"].map(u_of).to_numpy(float)
        mean = 1.0 - np.exp(-K * u * train["time"].to_numpy(float))
        y = train["value"].to_numpy(float)
        s = train["sigma"].to_numpy(float)
        reference = float(
            np.sum(0.5 * np.log(2 * np.pi * s**2) + 0.5 * ((y - mean) / s) ** 2)
        )
        x = np.asarray(petab_problem.x_nominal_free_scaled, float)
        objective = float(prob.objective(x))
        check(
            "the objective equals the hand-written likelihood with each row's sigma",
            abs(objective - reference) < LIKELIHOOD_TOL,
            f"objective {objective:.6f}, reference {reference:.6f}",
        )


def main() -> int:
    test_grammar()
    test_render_readers_and_fit()
    test_sigma_per_row_from_the_data()
    return finish(
        "\nPER-CONDITION SIGMA",
        "\nper-condition sigma: declared, rendered, compiled, recovered; "
        "per-row sigma: written, read, held by the simulator, in the likelihood",
    )


if __name__ == "__main__":
    sys.exit(main())
