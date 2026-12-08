"""Packaging verification: sdist/wheel policy and clean-venv install smoke tests.

Fast layer runs offline on every ``unittest discover``. The install matrix is
opt-in via ``AGENT_MONITOR_PACKAGING=1`` (set only by the CI ``package`` job) so
normal test runs stay fast and network-free.
"""
import importlib.util
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.request
import zipfile

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
PYPROJECT = REPO_DIR / "pyproject.toml"
WORKFLOW = REPO_DIR / ".github" / "workflows" / "test.yml"
SLOW = os.environ.get("AGENT_MONITOR_PACKAGING") == "1"

# Files the lean sdist must carry (backend-generated PKG-INFO included); every
# file under the repo's ``ui/`` dir is added at runtime.
SDIST_REQUIRED = (
    "agent_monitor/server.py",
    "board",
    "index.html",
    "brief.html",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "PKG-INFO",
)

# Repo-only trees that must never leak into the sdist.
SDIST_FORBIDDEN = ("tests/", "workflows/", ".github/", "_assets/")

# URL path -> (Content-Type substring, optional body token) for the served assets.
ASSET_EXPECTATIONS = {
    "": ("text/html", None),
    "brief.html": ("text/html", None),
    "ui/board.css": ("text/css", None),
    "ui/brief.css": ("text/css", None),
    "ui/board_feed.js": ("text/javascript", None),
    "ui/board_help.js": ("text/javascript", None),
    "ui/board_logic.js": ("text/javascript", None),
    "ui/brief_ui.js": ("text/javascript", None),
    "ui/board_ui.js": ("text/javascript", "Workspace monitor"),
}


def _run(cmd, cwd=None, env=None):
    """Run ``cmd``, re-raising with captured stderr so failures are actionable."""
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, cmd, output=proc.stdout, stderr=proc.stderr
        )
    return proc


def _static_assets():
    """Import ``agent_monitor.server`` lazily from the repo checkout."""
    if str(REPO_DIR) not in sys.path:
        sys.path.insert(0, str(REPO_DIR))
    from agent_monitor import server

    return server.STATIC_ASSETS


def _sdist_lists_raw(raw):
    """Extract the sdist ``include``/``exclude`` lists without tomllib (py3.9)."""
    start = raw.index("[tool.hatch.build.targets.sdist]")
    block = raw[start:]
    include_match = re.search(r"^include\s*=\s*\[(.*?)\]", block, re.S | re.M)
    exclude_match = re.search(r"^exclude\s*=\s*\[(.*?)\]", block, re.S | re.M)
    include = re.findall(r'"([^"]+)"', include_match.group(1)) if include_match else []
    exclude = re.findall(r'"([^"]+)"', exclude_match.group(1)) if exclude_match else []
    return include, exclude


class ConfigTests(unittest.TestCase):
    """Always on: offline checks over packaging config and asset drift."""

    def test_sdist_policy_is_explicit(self):
        raw = PYPROJECT.read_text(encoding="utf-8")
        expected_include = [
            "/agent_monitor",
            "/board",
            "/index.html",
            "/brief.html",
            "/ui",
            "/README.md",
            "/LICENSE",
            "/pyproject.toml",
        ]
        try:
            import tomllib
        except ImportError:  # Python < 3.11
            include, exclude = _sdist_lists_raw(raw)
        else:
            data = tomllib.loads(raw)
            sdist = data["tool"]["hatch"]["build"]["targets"]["sdist"]
            include = sdist.get("include", [])
            exclude = sdist.get("exclude", [])

        self.assertEqual(include, expected_include, "sdist include list must stay byte-identical")
        self.assertNotIn("/tests", include)
        self.assertNotIn("/workflows", include)
        self.assertIn("/tests", exclude)
        self.assertIn("/workflows", exclude)

    def test_wheel_config_packages_and_force_include(self):
        raw = PYPROJECT.read_text(encoding="utf-8")
        try:
            import tomllib
        except ImportError:  # Python < 3.11
            self.assertIn('packages = ["agent_monitor"]', raw)
            self.assertIn('"index.html" = "agent_monitor/_assets/index.html"', raw)
            self.assertIn('"brief.html" = "agent_monitor/_assets/brief.html"', raw)
            self.assertIn('"ui" = "agent_monitor/_assets/ui"', raw)
            return

        data = tomllib.loads(raw)
        wheel = data["tool"]["hatch"]["build"]["targets"]["wheel"]
        self.assertEqual(wheel["packages"], ["agent_monitor"])
        force_include = wheel["force-include"]
        self.assertEqual(force_include["index.html"], "agent_monitor/_assets/index.html")
        self.assertEqual(force_include["brief.html"], "agent_monitor/_assets/brief.html")
        self.assertEqual(force_include["ui"], "agent_monitor/_assets/ui")

    def test_asset_map_covers_static_assets(self):
        # "" is the URL for the served root asset, which server names "index.html".
        served = {("index.html" if key == "" else key) for key in ASSET_EXPECTATIONS}
        self.assertEqual(served, set(_static_assets()))

    def test_workflow_delegates_to_packaging_module(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("AGENT_MONITOR_PACKAGING", text)
        self.assertIn("discover -s tests -p 'test_packaging.py'", text)
        self.assertNotIn("python3 - <<'PY'", text)
        self.assertNotIn("urllib.request", text)


@unittest.skipUnless(SLOW, "set AGENT_MONITOR_PACKAGING=1")
class PackagingInstallTests(unittest.TestCase):
    """Opt-in: build artifacts, check them, and smoke-install into fresh venvs."""

    @classmethod
    def setUpClass(cls):
        if importlib.util.find_spec("build") is None:
            raise unittest.SkipTest(
                "AGENT_MONITOR_PACKAGING=1 needs `build` (and `twine`/`uv`); "
                "run: python3 -m pip install build twine uv"
            )
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix="pkg-"))
        cls.dist = cls.tmp / "dist"
        cls.dist.mkdir()
        _run(
            [sys.executable, "-m", "build", "--outdir", str(cls.dist)],
            cwd=str(REPO_DIR),
        )
        sdists = sorted(cls.dist.glob("*.tar.gz"))
        wheels = sorted(cls.dist.glob("*.whl"))
        if len(sdists) != 1 or len(wheels) != 1:
            names = [p.name for p in sdists + wheels]
            raise RuntimeError(f"expected exactly one sdist and one wheel, got {names}")
        cls.sdist = sdists[0]
        cls.wheel = wheels[0]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_twine_check(self):
        for artifact in (self.sdist, self.wheel):
            with self.subTest(artifact=artifact.name):
                _run([sys.executable, "-m", "twine", "check", str(artifact)])

    def test_wheel_contents(self):
        static_assets = _static_assets()
        with zipfile.ZipFile(self.wheel) as zf:
            names = {n for n in zf.namelist() if not n.endswith("/")}
            entry_points = zf.read(
                next(n for n in names if n.endswith(".dist-info/entry_points.txt"))
            ).decode("utf-8")

        self.assertFalse(
            any(n.startswith("tests/") or n.startswith("workflows/") for n in names),
            "wheel must not ship repo-only trees",
        )
        implied = {"agent_monitor/_assets/" + asset for asset in static_assets}
        actual_assets = {n for n in names if n.startswith("agent_monitor/_assets/")}
        self.assertEqual(actual_assets, implied)
        for source in sorted((REPO_DIR / "agent_monitor").glob("*.py")):
            self.assertIn("agent_monitor/" + source.name, names)
        self.assertIn("agent-monitor = agent_monitor.cli:main", entry_points)

    def test_sdist_contents(self):
        with tarfile.open(self.sdist) as tar:
            all_names = tar.getnames()

        roots = {n.split("/", 1)[0] for n in all_names if n and n != "."}
        self.assertEqual(len(roots), 1, f"unexpected sdist root dirs: {sorted(roots)}")
        prefix = roots.pop() + "/"
        names = {
            n[len(prefix):]
            for n in all_names
            if n.startswith(prefix) and len(n) > len(prefix)
        }

        required = set(SDIST_REQUIRED)
        required.update(
            str(path.relative_to(REPO_DIR))
            for path in (REPO_DIR / "ui").iterdir()
            if path.is_file()
        )
        missing = required - names
        self.assertFalse(missing, f"sdist missing required files: {sorted(missing)}")
        for name in names:
            for token in SDIST_FORBIDDEN:
                self.assertNotIn(token, name, f"sdist must not ship {name}")

    def _clean_env(self):
        drop = ("AGENT_MONITOR_DIR", "BOARD_DIR", "BOARD_BATCH", "PYTHONPATH")
        return {k: v for k, v in os.environ.items() if k not in drop}

    def _smoke(self, cli):
        ws = pathlib.Path(tempfile.mkdtemp(prefix="ws-", dir=str(self.tmp)))
        (ws / ".team-status").mkdir(parents=True)
        env = self._clean_env()
        check = _run([str(cli), "check"], cwd=str(ws), env=env)
        self.assertIn("CHECK: OK", check.stdout)
        try:
            monitor = _run([str(cli), "monitor"], cwd=str(ws), env=env)
            url = monitor.stdout.strip()
            self.assertTrue(url.startswith("http://127.0.0.1:"), f"bad url: {url!r}")
            for rel, (mime, token) in ASSET_EXPECTATIONS.items():
                with urllib.request.urlopen(url + rel, timeout=5) as resp:
                    self.assertEqual(resp.status, 200, f"{rel} status {resp.status}")
                    ctype = resp.headers.get("Content-Type", "")
                    self.assertIn(mime, ctype, f"{rel} mime {ctype!r}")
                    body = resp.read().decode("utf-8")
                    if token:
                        self.assertIn(token, body, f"{rel} missing {token!r}")
        finally:
            _run([str(cli), "stop"], cwd=str(ws), env=env)

    def _install_smoke(self, mode, install_args):
        with self.subTest(mode=mode):
            venv = self.tmp / ("venv-" + mode)
            _run([sys.executable, "-m", "venv", str(venv)])
            pip = venv / "bin" / "pip"
            _run([str(pip), "install", *install_args], cwd=str(REPO_DIR))
            cli = venv / "bin" / "agent-monitor"
            self.assertTrue(cli.is_file(), f"{mode} install did not produce {cli}")
            self._smoke(cli)

    def test_install_wheel(self):
        self._install_smoke("wheel", [str(self.wheel)])

    def test_install_sdist(self):
        self._install_smoke("sdist", [str(self.sdist)])

    def test_install_editable(self):
        self._install_smoke("editable", ["-e", str(REPO_DIR)])

    def test_uv_tool_install(self):
        uv = shutil.which("uv")
        if uv is None:
            self.skipTest("uv not installed")
        tool_dir = self.tmp / "uv-tools"
        bin_dir = self.tmp / "uv-bin"
        cache_dir = self.tmp / "uv-cache"
        env = self._clean_env()
        env.update(
            {
                "UV_TOOL_DIR": str(tool_dir),
                "UV_TOOL_BIN_DIR": str(bin_dir),
                "UV_CACHE_DIR": str(cache_dir),
            }
        )
        _run([uv, "tool", "install", "--force", str(self.wheel)], env=env)
        cli = bin_dir / "agent-monitor"
        self.assertTrue(cli.is_file(), f"uv tool install did not produce {cli}")
        with self.subTest(mode="uv-tool"):
            self._smoke(cli)


if __name__ == "__main__":
    unittest.main()
