"""turngreen.config: one place for every path, port and name, and for every project-specific behavior. Defaults are neutral. The order of
priority is env, then config file, then default. There are also two lints. No module hardcodes paths or ports. Nothing in the framework names a particular
project, pipeline or model (a deployment's config file holds those)."""
import json, os, pathlib, re, subprocess, sys, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(env_extra=None, home=None):
    home = home or tempfile.mkdtemp(prefix="turngreen-test-")
    env = {k: v for k, v in os.environ.items() if not k.startswith("TURNGREEN_")}
    env.update(HOME=home, PYTHONPATH=str(ROOT), **(env_extra or {}))
    p = subprocess.run([sys.executable, "-c", "import json; from turngreen.config import load; print(json.dumps(load().as_dict()))"],
                       env=env, capture_output=True, text=True, cwd=str(ROOT))
    if p.returncode:
        raise AssertionError(p.stderr[-2000:])
    return json.loads(p.stdout), home


class Defaults(unittest.TestCase):
    def test_defaults_are_neutral(self):
        c, h = load()
        self.assertEqual(c["home"], f"{h}/.turngreen")
        self.assertEqual((c["url"], c["model"], c["search_url"], c["quiet_file"]), ("", "", "", ""))
        self.assertEqual((c["agent"], c["branch_prefix"], c["default_branch"]), ("turngreen", "turngreen/", ""))
        self.assertEqual(c["queue_dir"], f"{h}/.turngreen/queue")
        self.assertEqual(c["max_runs_file"], f"{h}/.turngreen/MAXRUNS")
        self.assertEqual(c["board_file"], f"{h}/.turngreen/board.json")
        self.assertEqual(c["engine"], {"kind": "", "label": ""})
        self.assertEqual((c["writable_globs"], c["lead_paths"], c["shell_warnings"], c["tools"]), ([], [], [], {}))
        self.assertEqual(c["job_env_allow"], ["TURNGREEN_MODEL"])
        self.assertEqual((c["max_runs"], c["stagger_s"], c["min_free_gb"]), (8, 12, 12))
        self.assertTrue(c["bwrap"].endswith("bwrap"))
        self.assertEqual(c["worker_cmd"][1:], ["-m", "turngreen.worker"])

    def test_project_settings_from_the_config_file(self):
        h = tempfile.mkdtemp(prefix="turngreen-test-"); gh = pathlib.Path(h) / "gh"; gh.mkdir()
        (gh / "config.toml").write_text("""agent = "bot"\nlead_paths = ["checks/"]\n[engine]\nkind = "sglang_docker_logs"\ncontainer = "c1"
[health]\nidle_turns = 50\n[tuning]\ncompact_at = 5000\n[tools.render]\ndescription = "x"\ncommand = ["render.sh", "{script}"]
[[shell_warnings]]\npattern = "x"\nmessage = "y"\n""")
        c, _ = load({"TURNGREEN_HOME": str(gh)}, home=h)
        self.assertEqual((c["agent"], c["lead_paths"], c["engine"]["container"], c["engine"]["label"]), ("bot", ["checks/"], "c1", "sglang_docker_logs"))
        self.assertEqual((c["health"]["idle_turns"], c["health"]["long_min"], c["tuning"]["compact_at"]), (50, 180, 5000))
        self.assertEqual(c["tools"]["render"]["command"], ["render.sh", "{script}"])
        self.assertEqual(c["shell_warnings"], [{"pattern": "x", "message": "y"}])

    def test_worker_cmd_env_is_shell_words(self):
        c, _ = load({"TURNGREEN_WORKER_CMD": "python3 /x/legacy.py --flag"})
        self.assertEqual(c["worker_cmd"], ["python3", "/x/legacy.py", "--flag"])


class Precedence(unittest.TestCase):
    def test_env_overrides(self):
        c, _ = load({"TURNGREEN_HOME": "/tmp/gh-x", "TURNGREEN_URL": "http://h:1", "TURNGREEN_MODEL": "m",
                     "TURNGREEN_BRANCH_PREFIX": "gh/", "TURNGREEN_MAX_RUNS": "3", "TURNGREEN_STAGGER_S": "0"})
        self.assertEqual((c["home"], c["url"], c["model"], c["branch_prefix"], c["max_runs"], c["stagger_s"]),
                         ("/tmp/gh-x", "http://h:1", "m", "gh/", 3, 0))

    def test_config_file_then_env(self):
        h = tempfile.mkdtemp(prefix="turngreen-test-"); gh = pathlib.Path(h) / "gh"; gh.mkdir()
        (gh / "config.toml").write_text('model = "from-file"\nbranch_prefix = "f/"\nwritable_globs = ["out/*.json"]\nmax_runs = 5\n')
        c, _ = load({"TURNGREEN_HOME": str(gh)}, home=h)
        self.assertEqual((c["model"], c["branch_prefix"], c["writable_globs"], c["max_runs"]), ("from-file", "f/", ["out/*.json"], 5))
        c, _ = load({"TURNGREEN_HOME": str(gh), "TURNGREEN_MODEL": "from-env"}, home=h)
        self.assertEqual(c["model"], "from-env")

    def test_config_path_env(self):
        h = tempfile.mkdtemp(prefix="turngreen-test-"); f = pathlib.Path(h) / "x.toml"; f.write_text('url = "http://file:9"\n')
        c, _ = load({"TURNGREEN_CONFIG": str(f)}, home=h)
        self.assertEqual(c["url"], "http://file:9")


BANNED = [r"/home/", r"/Users/", r"linuxbrew", r"Path\.home\(\)", r"(?:localhost|127\.0\.0\.1):\d{2,5}"]
# The framework must not name any project, pipeline or model (code, comments and the page). A deployment's config file names them.
# A deployment can add its own names (one regex per line) in tests/.project_words (git-ignored). Then its lint stays local.
PROJECT_WORDS = [r"[\"']master[\"']"]
_LOCAL = ROOT / "tests" / ".project_words"
PRIVATE_WORDS = []
if _LOCAL.exists():
    PRIVATE_WORDS = [l.strip() for l in _LOCAL.read_text().splitlines() if l.strip() and not l.startswith("#")]


class NoHardcodedValues(unittest.TestCase):
    def test_only_config_holds_paths_ports_names(self):
        files = [p for p in (ROOT / "turngreen").rglob("*.py") if p.name != "config.py"]
        self.assertTrue(files, "turngreen package has no modules yet")
        bad = []
        for p in files:
            for i, line in enumerate(p.read_text().splitlines(), 1):
                code = line.split("#", 1)[0]
                for pat in BANNED:
                    if re.search(pat, code):
                        bad.append(f"{p.relative_to(ROOT)}:{i}: {pat}: {line.strip()[:120]}")
        self.assertEqual(bad, [], "\n" + "\n".join(bad))

    def test_no_machine_or_engine_specifics_outside_adapters(self):
        # platform and engine details live in turngreen/adapters.py (opt-in) or a deployment's config file
        words = [r"WSL", r"(?i)nvidia-smi", r"(?i)sglang", r"(?i)docker", r"/mnt/", r"(?i)131k"]
        files = [p for p in list((ROOT / "turngreen").rglob("*.py")) + list((ROOT / "turngreen").rglob("*.html")) if p.name != "adapters.py"]
        bad = [f"{p.relative_to(ROOT)}:{i}: {pat}: {line.strip()[:120]}"
               for p in files for i, line in enumerate(p.read_text().splitlines(), 1) for pat in words if re.search(pat, line)]
        self.assertEqual(bad, [], "\n" + "\n".join(bad))

    def test_framework_names_no_project(self):
        files = list((ROOT / "turngreen").rglob("*.py")) + list((ROOT / "turngreen").rglob("*.html"))
        bad = [f"{p.relative_to(ROOT)}:{i}: {pat}"
               for p in files for i, line in enumerate(p.read_text().splitlines(), 1) for pat in PROJECT_WORDS if re.search(pat, line)]
        self.assertEqual(bad, [], "\n" + "\n".join(bad))

    def test_no_private_deployment_names_in_shared_files(self):
        # Report locations only. A private regex or matching source line can itself identify a deployment.
        if not PRIVATE_WORDS:
            return
        files = [p for folder in ("turngreen", "tests", "scripts") for p in (ROOT / folder).rglob("*.py")]
        files += list((ROOT / "turngreen").rglob("*.html")) + list((ROOT / "examples").glob("*.toml"))
        files += list(ROOT.glob("*.md")) + list((ROOT / "docs").glob("*.md"))
        bad = [f"{p.relative_to(ROOT)}:{i}: private deployment name"
               for p in files for i, line in enumerate(p.read_text().splitlines(), 1)
               if any(re.search(pat, line) for pat in PRIVATE_WORDS)]
        self.assertEqual(bad, [], "\n" + "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
