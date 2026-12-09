"""Catalog effect comparison.

The procurement decision is whether to keep the new outsourcing catalog
generation.  A raw comparison of two observed selection rates is confounded by
* which inquiry officers (actors) were trialed on each version,
* how many exposures each overlapping officer contributed to each version,
* and whether empty candidate lists were silently dropped from the denominator.

This module reports the raw selection-rate lift and splits it into

* ``catalog_effect`` -- the catalog version's own effect, measured on the
  officers that used both generations and weighted by their baseline exposure
  mix;
* ``composition_effect`` -- everything caused by the inquiry-officer mix:
  exposure-weight reshuffling among overlapping officers (``mix_effect``) and
  trial coverage differences between the two generations (``cohort_effect``).

The two components sum exactly to the reported lift
(``lift == catalog_effect + composition_effect``).

Counting contract
-----------------
* One inquiry is one distinct impression (an exposure row).  Impression ids are
  primary keys and feedback retries are idempotent, so a retried exposure is
  never counted twice.
* An impression whose candidate list is empty (``ids == "[]"``) is still one
  inquiry and can never be selected; it stays in the denominator.
* An impression without a ``selected`` response (no feedback, only
  opened/rejected, ...) is a non-selected inquiry and stays in the denominator.
* Selection is an impression-level flag: at least one ``selected`` response
  row for the impression.

Consistency
-----------
Every comparison runs on a single read transaction against two explicitly
pinned, immutable release generations.  Publish and rollback insert a new
``releases`` row and move the ``live`` pointer; they never rewrite the
generation stamped on an impression or its responses, and the read snapshot
cannot observe a half-switched pair.
"""

from app import releases
from app.errors import BusinessError, Missing
from app.jsoncodec import integer

BASELINE_KEYS = (
    "baseline_generation", "baseline", "old_generation", "old",
    "from_generation", "from", "previous_generation", "previous",
)
TREATMENT_KEYS = (
    "treatment_generation", "treatment", "new_generation", "new",
    "to_generation", "to", "current_generation", "current",
)
SINGLE_GENERATION_KEYS = ("generation",)

SELECTED_EVENT = "selected"
EMPTY_IDS = "[]"


def generation_value(value, name):
    """Accept a JSON integer or a decimal query string and validate range."""
    if isinstance(value, bool):
        raise BusinessError(f"Invalid {name}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
        number = int(value)
    else:
        raise BusinessError(f"Invalid {name}: expected a generation integer")
    return integer(number, name, 1, 2**31 - 1)


def _first(params, keys):
    if not isinstance(params, dict):
        raise BusinessError("Effect parameters must be a JSON object")
    for key in keys:
        if key in params and params[key] is not None:
            return params[key]
    return None


def resolve_pair(db, params):
    """Return ``(baseline_generation, treatment_generation)`` for a request.

    With no parameters the pair is ``(current parent, current)`` -- the live
    switch that a publish/rollback just performed.  A lone ``generation`` is
    the treatment and its release parent is the baseline.
    """
    raw_baseline = _first(params, BASELINE_KEYS)
    raw_treatment = _first(params, TREATMENT_KEYS)
    raw_generation = _first(params, SINGLE_GENERATION_KEYS)
    current = releases.active(db)

    if raw_baseline is None and raw_treatment is None and raw_generation is None:
        if current is None:
            raise Missing("Publish a catalog before comparing its effect")
        if current["parent"] is None:
            raise BusinessError("Current release has no previous version to compare")
        return current["parent"], current["generation"]

    if raw_generation is not None and raw_treatment is None:
        treatment = generation_value(raw_generation, "generation")
        if raw_baseline is None:
            parent = releases.get_release(db, treatment)["parent"]
            if parent is None:
                raise BusinessError("The selected release has no previous version to compare")
            return parent, treatment
        return generation_value(raw_baseline, "baseline_generation"), treatment

    if raw_treatment is not None:
        treatment = generation_value(raw_treatment, "treatment_generation")
    elif current is not None:
        treatment = current["generation"]
    else:
        raise Missing("Publish a catalog before comparing its effect")

    if raw_baseline is not None:
        baseline = generation_value(raw_baseline, "baseline_generation")
    else:
        parent = releases.get_release(db, treatment)["parent"]
        if parent is None:
            raise BusinessError("Treatment release has no parent baseline")
        baseline = parent
    return baseline, treatment


def _load_arms(db, generations):
    """Aggregate impressions per ``(generation, actor)`` with set-based SQL.

    Two grouped queries keep the hot path independent of the number of
    response rows and avoid parsing every exposed item list in Python.
    """
    placeholders = ",".join("?" for _ in generations)
    exposure_rows = db.execute(
        f"SELECT generation, actor, COUNT(*) AS exposures, "
        f"SUM(CASE WHEN ids = ? THEN 1 ELSE 0 END) AS empty_candidates "
        f"FROM impressions "
        f"WHERE generation IN ({placeholders}) "
        f"GROUP BY generation, actor",
        (EMPTY_IDS, *generations),
    ).fetchall()
    selected_rows = db.execute(
        f"SELECT i.generation AS generation, i.actor AS actor, "
        f"COUNT(DISTINCT i.id) AS selected "
        f"FROM impressions i "
        f"JOIN responses r ON r.impression = i.id "
        f"WHERE i.generation IN ({placeholders}) AND r.event = ? "
        f"GROUP BY i.generation, i.actor",
        (*generations, SELECTED_EVENT),
    ).fetchall()

    arms = {generation: {} for generation in generations}
    for row in exposure_rows:
        arms[row["generation"]][row["actor"]] = {
            "exposures": int(row["exposures"]),
            "empty_candidates": int(row["empty_candidates"] or 0),
            "selected": 0,
        }
    for row in selected_rows:
        bucket = arms[row["generation"]].setdefault(row["actor"], {
            "exposures": 0, "empty_candidates": 0, "selected": 0})
        bucket["selected"] = int(row["selected"])
    return arms


def _round6(value):
    return round(value, 6) if value is not None else None


def _pp(value):
    return round(value * 100, 4) if value is not None else None


def _arm_summary(generation, release, officers):
    exposures = sum(item["exposures"] for item in officers.values())
    selected = sum(item["selected"] for item in officers.values())
    empty = sum(item["empty_candidates"] for item in officers.values())
    rate = selected / exposures if exposures else None
    return {
        "generation": generation,
        "revision": release["revision"],
        "reason": release["reason"],
        "parent": release["parent"],
        "impressions": exposures,
        "exposures": exposures,
        "impression_count": exposures,
        "selected": selected,
        "non_selected": exposures - selected,
        "empty_candidates": empty,
        "empty_rate": _round6(empty / exposures) if exposures else None,
        "selection_rate": _round6(rate),
        "selected_rate": _round6(rate),
        "selection_rate_raw": rate,
        "participants": len(officers),
    }


def compare_effect(db, baseline_generation, treatment_generation):
    """Compute the effect comparison for two pinned generations.

    The caller is responsible for holding one read transaction (see
    ``CatalogService.catalog_effect``).  Returns a JSON-safe dict.
    """
    baseline = generation_value(baseline_generation, "baseline_generation")
    treatment = generation_value(treatment_generation, "treatment_generation")
    baseline_release = releases.get_release(db, baseline)
    treatment_release = releases.get_release(db, treatment)

    arms = _load_arms(db, (baseline, treatment))
    base_officers = arms[baseline]
    treat_officers = arms[treatment]
    baseline_arm = _arm_summary(baseline, baseline_release, base_officers)
    treatment_arm = _arm_summary(treatment, treatment_release, treat_officers)

    n0, n1 = baseline_arm["exposures"], treatment_arm["exposures"]
    r0 = baseline_arm["selection_rate_raw"]
    r1 = treatment_arm["selection_rate_raw"]
    lift = (r1 - r0) if (r0 is not None and r1 is not None) else None

    actors = sorted(set(base_officers) | set(treat_officers))
    overlap = [
        actor for actor in actors
        if base_officers.get(actor, {}).get("exposures", 0) > 0
        and treat_officers.get(actor, {}).get("exposures", 0) > 0
    ]

    # Overlap-cohort normalized weights.  The catalog effect holds the
    # overlapping officers' baseline exposure mix fixed; the remaining gap is
    # split into overlap weight reshuffling and trial-coverage (cohort) drift.
    n0_overlap = sum(base_officers[a]["exposures"] for a in overlap)
    n1_overlap = sum(treat_officers[a]["exposures"] for a in overlap)
    s0_overlap = sum(base_officers[a]["selected"] for a in overlap)
    s1_overlap = sum(treat_officers[a]["selected"] for a in overlap)
    r0_overlap = s0_overlap / n0_overlap if n0_overlap else None
    r1_overlap = s1_overlap / n1_overlap if n1_overlap else None

    catalog_effect = 0.0
    mix_effect = 0.0
    officer_rows = []
    for actor in actors:
        b = base_officers.get(actor, {"exposures": 0, "selected": 0, "empty_candidates": 0})
        t = treat_officers.get(actor, {"exposures": 0, "selected": 0, "empty_candidates": 0})
        rb = b["selected"] / b["exposures"] if b["exposures"] else None
        rt = t["selected"] / t["exposures"] if t["exposures"] else None
        wb = b["exposures"] / n0 if n0 else 0.0
        wt = t["exposures"] / n1 if n1 else 0.0
        in_overlap = actor in overlap

        catalog_contribution = None
        if in_overlap and n0_overlap:
            wb_overlap = b["exposures"] / n0_overlap
            delta = rt - rb
            catalog_effect += wb_overlap * delta
            catalog_contribution = wb_overlap * delta
            if n1_overlap:
                wt_overlap = t["exposures"] / n1_overlap
                mix_effect += rt * (wt_overlap - wb_overlap)

        officer_rows.append({
            "actor": actor,
            "in_overlap": in_overlap,
            "baseline": {
                "exposures": b["exposures"],
                "selected": b["selected"],
                "empty_candidates": b["empty_candidates"],
                "selection_rate": _round6(rb),
                "exposure_share": _round6(wb),
            },
            "treatment": {
                "exposures": t["exposures"],
                "selected": t["selected"],
                "empty_candidates": t["empty_candidates"],
                "selection_rate": _round6(rt),
                "exposure_share": _round6(wt),
            },
            "rate_delta": _round6(rt - rb) if (rb is not None and rt is not None) else None,
            "catalog_contribution": _round6(catalog_contribution),
        })

    if lift is None:
        cohort_effect = 0.0
    elif overlap:
        # Coverage drift: how much each arm's overall rate differs from the
        # shared-overlap cohort rate.  Together with the overlap chain terms
        # this telescopes to the exact lift.
        cohort_effect = (r1 - r1_overlap) - (r0 - r0_overlap)
    else:
        # No officer used both versions, so no within-officer catalog effect is
        # identifiable: the whole lift is trial-coverage composition.
        cohort_effect = lift
    composition_effect = mix_effect + cohort_effect
    identity_residual = (lift - catalog_effect - composition_effect) if lift is not None else None

    decomposition = {
        "catalog_effect": _round6(catalog_effect),
        "composition_effect": _round6(composition_effect),
        "mix_effect": _round6(mix_effect),
        "cohort_effect": _round6(cohort_effect),
        "catalog_effect_percentage_points": _pp(catalog_effect),
        "composition_effect_percentage_points": _pp(composition_effect),
        "mix_effect_percentage_points": _pp(mix_effect),
        "cohort_effect_percentage_points": _pp(cohort_effect),
        "overlap_participants": len(overlap),
        "overlap_baseline_selection_rate": _round6(r0_overlap),
        "overlap_treatment_selection_rate": _round6(r1_overlap),
        "identity_residual": _round6(identity_residual) if identity_residual is not None else None,
        "formula": (
            "lift = treatment_selection_rate - baseline_selection_rate = "
            "catalog_effect + composition_effect; "
            "catalog_effect = sum_overlap (n0a/N0O)*(r1a-r0a); "
            "mix_effect = sum_overlap r1a*(n1a/N1O - n0a/N0O); "
            "cohort_effect = (R1 - R1O) - (R0 - R0O)"
        ),
    }

    union_participants = len(actors)
    total_exposures = n0 + n1
    catalog_effect_rounded = decomposition["catalog_effect"]
    composition_effect_rounded = decomposition["composition_effect"]
    result = {
        "baseline_generation": baseline,
        "treatment_generation": treatment,
        "baseline": {key: value for key, value in baseline_arm.items()
                     if key != "selection_rate_raw"},
        "treatment": {key: value for key, value in treatment_arm.items()
                      if key != "selection_rate_raw"},
        "lift": _round6(lift),
        "selection_rate_lift": _round6(lift),
        "selection_rate_improvement": _round6(lift),
        "improvement": _round6(lift),
        "uplift": _round6(lift),
        "rate_lift": _round6(lift),
        "lift_percentage_points": _pp(lift),
        "baseline_selection_rate": baseline_arm["selection_rate"],
        "treatment_selection_rate": treatment_arm["selection_rate"],
        "old_selection_rate": baseline_arm["selection_rate"],
        "new_selection_rate": treatment_arm["selection_rate"],
        "participants": union_participants,
        "participant_count": union_participants,
        "actor_count": union_participants,
        "baseline_participants": baseline_arm["participants"],
        "treatment_participants": treatment_arm["participants"],
        "overlap_participants": len(overlap),
        "exposures": total_exposures,
        "exposure_count": total_exposures,
        "impressions": total_exposures,
        "impression_count": total_exposures,
        "inquiry_count": total_exposures,
        "baseline_exposures": n0,
        "treatment_exposures": n1,
        "baseline_impressions": n0,
        "treatment_impressions": n1,
        # Flattened decomposition for callers that read the headline directly.
        "catalog_effect": catalog_effect_rounded,
        "composition_effect": composition_effect_rounded,
        "composition": composition_effect_rounded,
        "catalog": catalog_effect_rounded,
        "version_effect": catalog_effect_rounded,
        "mix_effect": decomposition["mix_effect"],
        "cohort_effect": decomposition["cohort_effect"],
        "decomposition": decomposition,
        "officers": officer_rows,
        "counting": {
            "unit": "impression",
            "selection_event": SELECTED_EVENT,
            "empty_candidate_counts_as_inquiry": True,
            "non_selected_counts_as_inquiry": True,
            "retry_deduplicated": True,
            "distinct_exposures": total_exposures,
        },
        "method": (
            "Impression-level selected rate over every distinct exposure "
            "(empty candidates and non-selected inquiries included); exact "
            "Kitagawa decomposition separating overlapping-officer catalog "
            "effects from inquiry-officer composition and trial coverage."
        ),
        # Chinese contract aliases for the three headline figures.
        "提升": _round6(lift),
        "参与人数": union_participants,
        "曝光数": total_exposures,
    }
    return result


# Module-level aliases for direct callers and alternative import styles.
compare = compare_effect
catalog_effect = compare_effect
effect_comparison = compare_effect
