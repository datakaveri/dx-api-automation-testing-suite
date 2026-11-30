"""Test profiles (the k6 test types) -> a list of stages.

A stage is {kind, x | rps | vus, duration (s), ramp (bool)}:
  x    = multiple of the target's peak (peak_rps, or peak_vus for model: closed)
  rps  = absolute rate for the whole target (split over its users by weight)
  ramp = linear change from the previous level over `duration`; otherwise the level
         is reached immediately (1 s step) and held

Profiles come from config/profiles/*.yaml. A profile either lists `stages` directly or
uses a `builder` (smoke/load/stress/spike/soak/step/breakpoint/custom) with `params`.
Every param can be overridden from the CLI: --param minutes=60 --param levels=0.5,1
"""
import re

from .util import LtkError, fmt_duration, to_seconds

# kinds the report judges capacity on (steady levels); everything else is a transition
STEADY_KINDS = {"hold", "smoke", "soak", "baseline", "spike", "recovery", "plateau", "step-hold", "peak", "break"}
TRANSITION_KINDS = {"ramp", "warmup", "rampdown", "spike-up", "spike-down", "step", "cooldown"}


def _num_list(v):
    if isinstance(v, (list, tuple)):
        return [float(x) for x in v]
    return [float(x) for x in re.split(r"[\s,]+", str(v)) if x]


def _st(kind, duration, x=None, rps=None, vus=None, ramp=False):
    s = {"kind": kind, "duration": max(1.0, float(duration)), "ramp": bool(ramp)}
    if x is not None:
        s["x"] = float(x)
    if rps is not None:
        s["rps"] = float(rps)
    if vus is not None:
        s["vus"] = float(vus)
    return s


def b_smoke(p):
    return [_st("smoke", to_seconds(p.get("duration", "1m")), rps=p.get("rps", 1), vus=p.get("vus"))]


def b_load(p):
    ramp_t = to_seconds(p.get("ramp", "1m"))
    st = [
        _st("warmup", to_seconds(p.get("warmup", "2m")), x=0.25, ramp=True),
        _st("warmup", to_seconds(p.get("warmup_hold", "1m")), x=0.25),
    ]
    for lvl in _num_list(p.get("levels", [0.5])):
        st += [_st("ramp", ramp_t, x=lvl, ramp=True), _st("hold", to_seconds(p.get("level_hold", "3m")), x=lvl)]
    st += [
        _st("ramp", ramp_t, x=1, ramp=True),
        _st("hold", to_seconds(p.get("hold", "10m")), x=1),
        _st("rampdown", to_seconds(p.get("rampdown", "1m")), x=0.1, ramp=True),
    ]
    return st


def b_stress(p):
    st = [_st("warmup", to_seconds(p.get("warmup", "2m")), x=0.25, ramp=True)]
    for lvl in _num_list(p.get("levels", [0.5, 1, 1.5, 2, 3, 4, 6])):
        st += [_st("ramp", to_seconds(p.get("ramp", "1m")), x=lvl, ramp=True),
               _st("hold", to_seconds(p.get("hold", "4m")), x=lvl)]
    rec = float(p.get("recovery_level", 0.25))
    st += [_st("rampdown", to_seconds(p.get("rampdown", "30s")), x=rec, ramp=True),
           _st("recovery", to_seconds(p.get("recovery", "5m")), x=rec)]
    return st


def b_spike(p):
    base = float(p.get("baseline", 0.2))
    peak = float(p.get("spike", 5))
    return [
        _st("warmup", to_seconds(p.get("warmup", "1m")), x=base, ramp=True),
        _st("baseline", to_seconds(p.get("baseline_hold", "2m")), x=base),
        _st("spike-up", to_seconds(p.get("rise", "10s")), x=peak, ramp=True),
        _st("spike", to_seconds(p.get("spike_hold", "2m")), x=peak),
        _st("spike-down", to_seconds(p.get("fall", "10s")), x=base, ramp=True),
        _st("recovery", to_seconds(p.get("recovery", "4m")), x=base),
    ]


def b_soak(p):
    lvl = float(p.get("level", 0.7))
    return [
        _st("warmup", to_seconds(p.get("warmup", "2m")), x=lvl, ramp=True),
        _st("soak", to_seconds(f"{p.get('minutes', 120)}m"), x=lvl),
    ]


def b_step(p):
    levels = _num_list(p.get("levels", [0.75, 1]))
    if not levels:
        raise LtkError("step profile needs levels, e.g. --param levels=0.75,1")
    hold = to_seconds(f"{p.get('minutes', 10)}m")
    st = [_st("warmup", to_seconds(p.get("warmup", "1m")), x=levels[0], ramp=True)]
    for i, lvl in enumerate(levels):
        if i:
            st.append(_st("step", to_seconds(p.get("step", "30s")), x=lvl, ramp=True))
        st.append(_st("hold", hold, x=lvl))
    return st


def b_breakpoint(p):
    """Keep increasing the load in small steps until the system breaks (k6 aborts on the
    abort thresholds), to find the breaking point."""
    start, end, step = float(p.get("start", 0.25)), float(p.get("end", 10)), float(p.get("step", 0.25))
    hold = to_seconds(p.get("step_duration", "1m"))
    st, lvl = [], start
    st.append(_st("warmup", to_seconds(p.get("warmup", "1m")), x=start, ramp=True))
    while lvl <= end + 1e-9:
        # continuous ramp (as Grafana recommends), cut into labelled steps for the report
        st.append(_st("break", hold, x=lvl, ramp=True))
        lvl = round(lvl + step, 6)
    return st


def b_custom(p):
    """stages="ramp:0.5:60,hold:0.5:300,ramp:1:30,hold:1:600[:label]" (x-multipliers, seconds)."""
    spec = p.get("stages")
    if not spec:
        raise LtkError('custom profile needs --param stages="ramp:0.5:60,hold:0.5:300"')
    st = []
    for part in [s.strip() for s in str(spec).split(",") if s.strip()]:
        bits = part.split(":")
        if len(bits) < 3 or bits[0] not in ("ramp", "hold"):
            raise LtkError(f"Bad custom stage '{part}' - use type:multiplier:duration[:label], type = ramp|hold")
        st.append(_st(bits[3] if len(bits) > 3 else bits[0], to_seconds(bits[2]), x=float(bits[1]), ramp=bits[0] == "ramp"))
    return st


BUILDERS = {
    "smoke": b_smoke, "load": b_load, "stress": b_stress, "spike": b_spike, "soak": b_soak,
    "step": b_step, "breakpoint": b_breakpoint, "custom": b_custom,
}


def build_profile(name, spec, overrides=None, time_scale=1.0):
    """-> dict(name, kind, model, stages[], params, abort, description, gate)."""
    params = dict(spec.get("params") or {})
    params.update(overrides or {})
    if spec.get("stages"):
        stages = []
        for s in spec["stages"]:
            if "steps" in s:  # {steps: [0.5,1,2], ramp: 1m, hold: 4m}
                for lvl in _num_list(s["steps"]):
                    stages.append(_st("ramp", to_seconds(s.get("ramp", "1m")), x=lvl, ramp=True))
                    stages.append(_st(s.get("kind", "hold"), to_seconds(s.get("hold", "4m")), x=lvl))
                continue
            stages.append(_st(s.get("kind", "hold"), to_seconds(s.get("duration")), x=s.get("x"),
                              rps=s.get("rps"), vus=s.get("vus"), ramp=s.get("ramp", False)))
    else:
        b = spec.get("builder", name)
        if b not in BUILDERS:
            raise LtkError(f"Profile '{name}': unknown builder '{b}' (use {', '.join(BUILDERS)})")
        stages = BUILDERS[b](params)
    if not stages:
        raise LtkError(f"Profile '{name}' has no stages")
    ts = float(time_scale or 1)
    for s in stages:
        s["duration"] = max(1.0, round(s["duration"] * ts))
    end = 0
    for i, s in enumerate(stages):
        end += s["duration"]
        s["end"] = end
        lvl = f"x{s['x']:g}" if "x" in s else (f"{s['rps']:g}rps" if "rps" in s else f"{s.get('vus', 0):g}vus")
        s["label"] = f"{i + 1:02d}-{s['kind']}@{lvl}"
        s["steady"] = s["kind"] not in TRANSITION_KINDS and not (s["ramp"] and s["kind"] not in ("break",))
    return {
        "name": name,
        "kind": spec.get("kind", spec.get("builder", name)),
        "description": spec.get("description", ""),
        "model": spec.get("model", "open"),
        "params": params,
        "abort": spec.get("abort"),
        "gate": spec.get("gate", False),
        "heavy": bool(spec.get("heavy", False)),
        "stages": stages,
        "total_seconds": end,
        "human_duration": fmt_duration(end),
    }
