"""Load config/suite.yaml, config/profiles/*.yaml and config/targets/*.yaml."""
import glob
import os

from .util import LtkError, deep_merge, glob_any, load_dotenv, load_yaml, path, rel

DEFAULT_SUITE = {
    "results_dir": "results",
    "multi_target": "parallel",  # parallel = all selected targets in one k6 run; sequential = one after another
    "suite": {
        "profiles": ["smoke", "load", "stress", "spike", "soak", "step", "breakpoint"],
        "stop_on_fail": ["smoke"],
        "cooldown": "60s",
    },
    "confirm_heavy": True,
    "defaults": {},
    "k6": {"binary": "k6", "web_dashboard": True, "dashboard_port": 5665, "extra_args": [], "env": {}},
    "report": {"bucket_seconds": 10, "incident_factor": 5, "incident_error_rate": 0.2},
}

TARGET_DEFAULTS = {
    "enabled": True,
    "tags": [],
    "vars": {},
    "sources": [],
    "mode": "weighted",
    "auth": {"type": "none"},
    "users": {},
    "traffic": {"rate_mode": "per_user", "peak_rps": 10, "peak_vus": 10, "max_vus": None, "think_time": 0},
    "slo": {"p95_ms": 500, "p99_ms": 1500, "error_rate": 0.01},
    "generators": {},
    "preflight": {"enabled": True, "users": 3, "all_requests": False},
    "timeout": "30s",
    "insecure": False,
    "request_overrides": {},
    "setup_logins": 50,
}


class Config:
    def __init__(self, root=None):
        load_dotenv()
        self.root = root or path("config")
        suite_file = os.path.join(self.root, "suite.yaml")
        user_suite = load_yaml(suite_file) if os.path.isfile(suite_file) else {}
        self.suite = deep_merge(DEFAULT_SUITE, user_suite)
        if os.environ.get("LTK_RESULTS_DIR"):  # persistent storage outside the checkout
            self.suite["results_dir"] = os.path.abspath(os.environ["LTK_RESULTS_DIR"])
        self.profiles = self._load_profiles()
        self.targets = self._load_targets()

    # ---------------------------------------------------------------- profiles
    def _load_profiles(self):
        out = {}
        for f in sorted(glob.glob(os.path.join(self.root, "profiles", "*.y*ml"))):
            data = load_yaml(f)
            for name, spec in (data or {}).items():
                if not isinstance(spec, dict):
                    raise LtkError(f"{rel(f)}: profile '{name}' must be a mapping")
                spec["_file"] = rel(f)
                out[name] = spec
        if not out:
            raise LtkError(f"No profiles found in {rel(self.root)}/profiles/")
        return out

    def profile(self, name):
        if name not in self.profiles:
            raise LtkError(f"Unknown profile '{name}'. Available: {', '.join(self.profiles)}")
        return self.profiles[name]

    # ----------------------------------------------------------------- targets
    def _load_targets(self):
        out = {}
        files = sorted(glob.glob(os.path.join(self.root, "targets", "*.y*ml")))
        for f in files:
            base = os.path.basename(f)
            if base.startswith("_"):  # _template.yaml etc.
                continue
            data = load_yaml(f)
            items = data if isinstance(data, list) else [data]
            for t in items:
                if not isinstance(t, dict):
                    continue
                name = t.get("name") or os.path.splitext(base)[0]
                if name in out:
                    raise LtkError(f"Duplicate target name '{name}' ({rel(f)} and {out[name]['_file']})")
                merged = deep_merge(deep_merge(TARGET_DEFAULTS, self.suite.get("defaults") or {}), t)
                merged["name"] = name
                merged["_file"] = rel(f)
                out[name] = merged
        return out

    def target(self, name):
        if name not in self.targets:
            raise LtkError(f"Unknown target '{name}'. Available: {', '.join(self.targets) or '(none)'}")
        return self.targets[name]

    def select_targets(self, names=None, tags=None, all_=False, include_disabled=False):
        """names: list of names/globs. tags: list of tags (any). all_: every enabled target."""
        picked = []
        for n, t in self.targets.items():
            if names and not glob_any(n, names):
                continue
            if tags and not set(tags) & set(t.get("tags") or []):
                continue
            if not names and not tags and not all_:
                continue
            if not t.get("enabled", True) and not include_disabled and not (names and n in names):
                continue
            picked.append(t)
        return picked

    def new_target(self, name, **over):
        base = deep_merge(TARGET_DEFAULTS, self.suite.get("defaults") or {})
        t = deep_merge(base, over)
        t["name"] = name
        t["_file"] = "(command line)"
        return t
