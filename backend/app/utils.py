"""Shared utility functions for stats calculations."""


def calc_kd(pvp_kills: int, deaths: int) -> float:
    """Calculate K/D ratio (PvP kills / deaths). Returns kills if no deaths."""
    if deaths > 0:
        return round(pvp_kills / deaths, 2)
    return float(pvp_kills)


def calc_survival_rate(survived: int, total: int) -> float:
    """Calculate survival rate as percentage."""
    if total > 0:
        return round(survived / total * 100, 1)
    return 0.0


def observed_total(values):
    """Sum recorded values, preserving zero and a completely unobserved field."""
    total = None
    for value in values:
        if value is not None:
            total = value if total is None else total + value
    return total


def observed_kd(runs):
    kills = deaths = samples = 0
    for run in runs:
        if run.runner_eliminations is not None and run.deaths is not None:
            kills += run.runner_eliminations
            deaths += run.deaths
            samples += 1
    return (calc_kd(kills, deaths) if samples else None), samples


def observed_outcomes(runs):
    known = sum(run.survived is not None for run in runs)
    survived = sum(bool(run.survived) for run in runs)
    return {
        "known_outcomes": known,
        "survived": survived if known else None,
        "survival_rate": calc_survival_rate(survived, known) if known else None,
    }
