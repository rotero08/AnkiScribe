"""The shell installers and run.sh, in a scratch HOME.

PATH holds only links to a few coreutils plus fakes, so the real systemctl, ss, uv and pip
cannot be reached from here.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ["sh", "env", "dirname", "basename", "cat", "mkdir", "rm", "cp", "chmod", "grep", "sed", "tr", "cut",
         "head", "sleep", "printf"]

pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("sh", path="/usr/bin:/bin"),
                                reason="needs a POSIX shell")


def q(path) -> str:
    return shlex.quote(str(path))


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def box(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in TOOLS:
        real = shutil.which(tool, path="/usr/bin:/bin")
        if real:
            (bin_dir / tool).symlink_to(real)
    log = tmp_path / "calls.log"
    log.touch()
    script(bin_dir / "systemctl", f'echo "systemctl $*" >> {q(log)}\n'
                                  'case "$*" in *"show -p MainPID"*) echo 0 ;; esac')
    script(bin_dir / "ss", "exit 0")
    cli_dirs = []
    for name in ("claude", "node"):
        folder = tmp_path / f"tools {name}"
        script(folder / name, "exit 0")
        cli_dirs.append(folder)
    repo = tmp_path / "My 100% $HOME repo"  # spaces and systemd's special characters
    # (a quote or an apostrophe too: systemd rejects those in a program's own path)
    shutil.copytree(ROOT / "scripts", repo / "scripts")
    shutil.copytree(ROOT / "addon", repo / "addon", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "ankiscribe" / "web").mkdir(parents=True)
    shutil.copy(ROOT / "ankiscribe" / "web" / "icon.svg", repo / "ankiscribe" / "web")
    shutil.copy(ROOT / "run.sh", repo)
    script(repo / ".venv" / "bin" / "python", 'echo "venv python: $*"')
    home = tmp_path / "my home"
    home.mkdir()
    return SimpleNamespace(tmp=tmp_path, bin=bin_dir, log=log, repo=repo, home=home,
                           path=os.pathsep.join(map(str, [bin_dir, *cli_dirs])),
                           units=home / ".config" / "systemd" / "user",
                           launcher=home / ".local" / "bin" / "ankiscribe",
                           desktop=home / ".local" / "share" / "applications" / "ankiscribe.desktop")


def run(box, name, *args, path=None, **env):
    full = {"HOME": str(box.home), "PATH": path or box.path, "AIVIS_DIR": str(box.tmp / "no-aivis"), **env}
    return subprocess.run([str(box.bin / "sh"), str(box.repo / name), *args], env=full, cwd=box.tmp,
                          capture_output=True, text=True, timeout=60)


def install(box, *args, **env):
    return run(box, "scripts/install_services.sh", *args, **env)


def calls(box):
    return box.log.read_text().splitlines()


def test_install_writes_quoted_unit_launcher_and_menu_entry(box):
    done = install(box)
    assert done.returncode == 0, done.stdout + done.stderr
    unit = (box.units / "ankiscribe.service").read_text()
    escaped = str(box.repo).replace("%", "%%")
    run_by_sh = ':/bin/sh -c \'exec "$0" "$@"\' '  # systemd refuses quotes in a program's own path
    assert f'ExecStart={run_by_sh}"{escaped}/.venv/bin/python" -m ankiscribe --no-browser\n' in unit
    assert f"WorkingDirectory={escaped}\n" in unit
    path = next(line for line in unit.splitlines() if line.startswith('Environment="PATH='))
    assert f"{box.tmp}/tools claude:" in path and f"{box.tmp}/tools node:" in path
    assert "node//bin" not in unit and path.count("/usr/bin:") == 1
    order = [line.split("--user ")[1] for line in calls(box)]
    assert order.index("enable ankiscribe.service") < order.index("restart ankiscribe.service")
    assert not any("aivisspeech" in line for line in order)

    assert os.access(box.launcher, os.X_OK)
    started = subprocess.run([str(box.launcher), "add", "two words"], capture_output=True, text=True,
                             env={"PATH": str(box.bin), "HOME": str(box.home)})
    assert started.stdout == "venv python: -m ankiscribe add two words\n"

    desktop = box.desktop.read_text()
    assert f'Exec="{box.launcher}" open\n' in desktop and f'Exec="{box.launcher}" add --clipboard\n' in desktop
    assert f"Icon={box.repo}/ankiscribe/web/icon.svg\n" in desktop
    validate = shutil.which("desktop-file-validate")
    if validate:
        checked = subprocess.run([validate, str(box.desktop)], capture_output=True, text=True)
        assert checked.returncode == 0, checked.stdout + checked.stderr


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="needs systemd")
def test_systemd_accepts_the_unit_for_awkward_folder_names(box):
    awkward = box.tmp / "John's \"quoted\" 100% $HOME folder"
    shutil.copytree(box.repo, awkward, symlinks=True)
    box.repo = awkward
    assert install(box).returncode == 0
    runtime = box.tmp / "runtime"
    runtime.mkdir(mode=0o700)
    checked = subprocess.run([shutil.which("systemd-analyze"), "--user", "verify",
                              str(box.units / "ankiscribe.service")], capture_output=True, text=True, timeout=60,
                             env={"PATH": "/usr/bin:/bin", "HOME": str(box.home), "XDG_RUNTIME_DIR": str(runtime)})
    assert "ankiscribe.service:" not in checked.stderr and "fatal" not in checked.stderr, checked.stderr
    started = subprocess.run([str(box.launcher), "open"], capture_output=True, text=True,
                             env={"PATH": str(box.bin), "HOME": str(box.home)})
    assert started.stdout == "venv python: -m ankiscribe open\n", started.stderr


def test_install_without_node_on_path(box):
    done = install(box, path=str(box.bin))
    assert done.returncode == 0, done.stderr
    assert "node/" not in (box.units / "ankiscribe.service").read_text()


def test_reinstall_and_remove_only_touch_our_files(box):
    assert install(box).returncode == 0 and install(box).returncode == 0
    own = box.units / "aivisspeech.service"
    own.write_text("[Unit]\nDescription=my own voice engine\n")
    old = box.units / "aivisspeech-proxy.socket"  # written by an older version: no marker line
    old.write_text("[Unit]\nDescription=AivisSpeech on-demand socket (127.0.0.1:10101)\n")
    box.log.write_text("")
    done = install(box, "--remove")
    assert done.returncode == 0, done.stderr
    assert not (box.units / "ankiscribe.service").exists() and not old.exists()
    assert own.exists() and "Left" in done.stdout
    assert not box.launcher.exists() and not box.desktop.exists()
    assert not any("aivisspeech.service" in line for line in calls(box))


def test_foreign_launcher_is_never_overwritten(box):
    box.launcher.parent.mkdir(parents=True)
    box.launcher.write_text("#!/bin/sh\necho mine\n")
    done = install(box)
    assert done.returncode == 0, done.stderr
    assert box.launcher.read_text() == "#!/bin/sh\necho mine\n"
    assert not box.desktop.exists()
    install(box, "--remove")
    assert box.launcher.exists()


def test_custom_port(box):
    done = install(box, ANKISCRIBE_PORT="9123")
    assert done.returncode == 0, done.stderr
    assert "--no-browser --port 9123" in (box.units / "ankiscribe.service").read_text()
    assert 'ANKISCRIBE_PORT="${ANKISCRIBE_PORT:-9123}"' in box.launcher.read_text()
    assert "http://127.0.0.1:9123" in done.stdout
    assert install(box, ANKISCRIBE_PORT="12ab").returncode == 1


def test_aivisspeech_units(box):
    engine = box.tmp / "Aivis Speech"
    script(engine / "run", "exit 0")
    done = install(box, AIVIS_DIR=str(engine))
    assert done.returncode == 0, done.stderr
    unit = (box.units / "aivisspeech.service").read_text()
    assert f'ExecStart=:/bin/sh -c \'exec "$0" "$@"\' "{engine}/run" --host 127.0.0.1 --port 10102' in unit
    assert (box.units / "aivisspeech-proxy.socket").exists()
    assert "systemctl --user enable --now aivisspeech-proxy.socket" in calls(box)


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
@pytest.mark.parametrize("marker, ours", [(["-m", "ankiscribe"], True), (["/x/.venv/bin/ankiscribe"], True),
                                          (["-m", "something-else"], False)])
def test_only_a_hand_started_ankiscribe_is_stopped(box, marker, ours):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *marker])
    try:
        script(box.bin / "ss", "echo 'LISTEN 0 5 127.0.0.1:8977 0.0.0.0:* "
                               f'users:(("python",pid={other.pid},fd=3))\'')
        done = install(box)
        if ours:
            assert done.returncode == 0, done.stderr
            assert other.wait(timeout=5) != 0
        else:
            assert done.returncode == 1 and "Another program" in done.stdout
            assert other.poll() is None
    finally:
        other.kill()
        other.wait()


# ------------------------------------------------------------------ install_addon.sh

def test_install_addon_given_a_folder_with_spaces(box):
    base = box.tmp / "My Anki Data"
    done = run(box, "scripts/install_addon.sh", str(base))
    assert done.returncode == 0, done.stderr
    assert (base / "addons21" / "ankiscribe" / "__init__.py").exists()
    assert not (box.tmp / "My").exists() and not (box.tmp / "Data").exists()


def test_install_addon_finds_every_layout_and_keeps_settings(box):
    data = box.tmp / "xdg data"
    bases = [data / "Anki2", box.home / "Library" / "Application Support" / "Anki2",
             box.home / ".anki_data" / "My Anki"]
    for base in bases:
        (base / "addons21").mkdir(parents=True)
    kept = bases[2] / "addons21" / "ankiscribe" / "meta.json"
    kept.parent.mkdir()
    kept.write_text("{}")
    done = run(box, "scripts/install_addon.sh", XDG_DATA_HOME=str(data))
    assert done.returncode == 0, done.stderr
    for base in bases:
        assert (base / "addons21" / "ankiscribe" / "config.schema.json").exists(), base
    assert kept.read_text() == "{}"


def test_install_addon_without_anki_says_so(box):
    done = run(box, "scripts/install_addon.sh")
    assert done.returncode == 1 and "No Anki data folder" in done.stderr


# ------------------------------------------------------------------ run.sh

def fake_python_env(box, uv: bool):
    """A venv whose python only "has" edge_tts once the fake pip installed it."""
    venv = box.repo / ".venv"
    ready = venv / "has_edge_tts"
    log, python_file = q(box.log), q(venv / "bin" / "python")
    python = ('case "$*" in\n'
              f'  "-c import edge_tts") [ -f {q(ready)} ] ;;\n'
              f'  "-m pip install"*) echo "pip $*" >> {log}; : > {q(ready)} ;;\n'
              f'  "-m pip --version"|"-m ensurepip") echo "pip $*" >> {log} ;;\n'
              '  *) echo "venv python: $*" ;;\nesac')
    script(venv / "bin" / "python", python)
    shutil.copy(venv / "bin" / "python", box.tmp / "python")
    recreate = f'mkdir -p {q(venv / "bin")}; rm -f {python_file}; cp {q(box.tmp / "python")} {python_file}'
    if uv:
        script(box.bin / "uv", f'echo "uv $*" >> {log}\n'
                               f'case "$*" in "pip install"*) : > {q(ready)} ;; "venv"*) {recreate} ;; esac')
    else:
        script(box.bin / "python3", f'echo "python3 $*" >> {log}\n{recreate}')
    return venv, ready


@pytest.mark.parametrize("uv", [True, False])
def test_run_sh_finishes_a_failed_setup_without_deleting_the_venv(box, uv):
    venv, ready = fake_python_env(box, uv)
    (venv / "keep-me").write_text("x")  # a first run that failed half way left a venv behind
    done = run(box, "run.sh", "--no-browser")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "venv python: -m ankiscribe --no-browser"
    assert (venv / "keep-me").exists() and ready.exists()
    assert any(("uv pip install" if uv else "pip -m pip install") in line for line in calls(box))

    box.log.write_text("")  # set up: nothing is installed again
    assert run(box, "run.sh").returncode == 0 and calls(box) == []


@pytest.mark.parametrize("uv", [True, False])
@pytest.mark.parametrize("state", ["missing", "broken"])
def test_run_sh_creates_or_repairs_the_venv(box, uv, state):
    venv, ready = fake_python_env(box, uv)
    shutil.rmtree(venv)
    if state == "broken":  # the interpreter it pointed at is gone
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(box.tmp / "gone")
        (venv / "keep-me").write_text("x")
    done = run(box, "run.sh")
    assert done.returncode == 0, done.stderr
    assert ready.exists() and (state == "missing" or (venv / "keep-me").exists())
    first = calls(box)[0]
    if uv:
        assert first == "uv venv -q --allow-existing .venv"
    else:
        assert first == ("python3 -m venv .venv" if state == "missing" else "python3 -m venv --upgrade .venv")
