# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""CI 只按已知边界裁剪，路径无法判定时必须全量。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci_routes import GATES, changed_gates, routes


@pytest.mark.parametrize(("paths", "expected"), [
    (["README.md"], set()),
    (["docs/zh/README.md", "README.en.md"], {"diagrams"}),
    (["backend/a.py", "mobile/App.tsx"], {"backend", "mobile"}),
    (["mobile/App.tsx", "mobile/tests/feature.test.ts"], {"mobile"}),
    (["mobile/index.ts"], {"mobile", "android"}),
    (["mobile/modules/docrestore-platform/src/contracts.ts"], {"mobile"}),
    (["mobile/App.tsx", "mobile/app.config.ts"], {"mobile", "android"}),
    (
        ["mobile/modules/docrestore-platform/android/src/test/java/T.kt"],
        {"mobile", "android"},
    ),
    (
        ["mobile/modules/docrestore-platform/android/src/main/AndroidManifest.xml"],
        {"mobile", "android"},
    ),
    (["mobile/modules/docrestore-platform/src/NativeCamera.ts"], {"mobile", "android"}),
    (["mobile/plugins/config.js", "mobile/README.md"], {"mobile", "android"}),
    (["mobile/package-lock.json"], {"mobile", "android"}),
    (["mobile/scripts/patch-expo-launcher.mjs"], {"mobile", "android"}),
    (["mobile/unknown"], {"mobile", "android"}),
    (["frontend/src/App.tsx"], {"frontend"}),
    (["frontend/package-lock.json"], {"backend", "frontend"}),
    (["scripts/start.sh", "docs/a.md"], {"backend", "diagrams"}),
    (["tests/a.py", "test_images/a.jpg", "pyproject.toml"], {"backend"}),
    (["docs/a.md", ".github/workflows/ci.yml"], GATES),
    (["scripts/ci_routes.py"], GATES),
    (["scripts/check_quality.sh"], GATES),
    (["scripts/check_diagrams.sh"], GATES),
    ([".agents/skills/plantuml-in-markdown/scripts/extract_and_compile.sh"], GATES),
    (["backend-other/x.py"], GATES),
    ([], GATES),
    (["scripts/check_quality.py"], GATES),
])
def test_routes(paths: list[str], expected: set[str] | frozenset[str]) -> None:
    assert routes(paths) == expected


def test_android_build_and_manifests(tmp_path: Path) -> None:
    """验证合并调用仍保留所有目标，构建或任一清单失败均不能放行。"""
    root = Path(__file__).resolve().parents[2]
    script = root / "mobile/scripts/check-android.sh"
    android = tmp_path / "android"
    android.mkdir()
    wrapper = android / "gradlew"
    wrapper.write_text("""#!/bin/sh
echo "$NODE_ENV $*" >> calls
echo '> Task :lib:compileDebugKotlin FROM-CACHE'
echo '> Task :lib:compileDebugJavaWithJavac NO-SOURCE'
echo '> Task :lib:compileDebugUnitTestKotlin'
echo '> Task :lib:compileDebugUnitTestKotlin'
if [ "$FAIL" = build ]; then exit 17; fi
""")
    npm = tmp_path / "npm"
    npm.write_text("""#!/bin/sh
echo "$*" >> calls
if [ "$FAIL" = "$2" ]; then exit 19; fi
""")
    wrapper.chmod(0o700)
    npm.chmod(0o700)
    bash = shutil.which("bash")
    assert bash
    calls = tmp_path / "calls"
    success = [
        "development --no-daemon --build-cache --console=plain -p android "
        ":docrestore-platform:testDebugUnitTest "
        ":docrestore-platform:assembleDebugAndroidTest "
        ":docrestore-platform:lintDebug :app:assembleDebug",
        "run verify:manifest:instrumentation",
        "run verify:manifest:app",
    ]
    for failure, count in (
        ("", 3), ("build", 1), ("verify:manifest:instrumentation", 2),
        ("verify:manifest:app", 3),
    ):
        calls.write_text("")
        result = subprocess.run(  # noqa: S603
            [bash, str(script)], cwd=tmp_path, capture_output=True, text=True,
            env={
                **os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "FAIL": failure, "GRADLE_USER_HOME": str(tmp_path / "gradle"),
                "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            },
            check=False,
        )
        assert (result.returncode == 0) == (not failure), result.stderr
        assert calls.read_text().splitlines() == success[:count]
        if not failure:
            assert "FROM-CACHE: 1/2" in result.stdout


@pytest.fixture
def gate(tmp_path: Path) -> Path:
    """在临时检出运行实际入口。保留调度器，只替换它启动的外部工具。"""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = Path(__file__).resolve().parents[2] / "scripts"
    for name in ("check_quality.sh", "check_quality.py"):
        shutil.copyfile(source / name, scripts / name)
    tools = tmp_path / ".venv/bin"
    tools.mkdir(parents=True)
    stub = tools / "probe"
    stub.write_text(r"""#!/bin/sh
set -eu
tool=$(basename "$0")
if [ "$tool" = python3 ] && [ "$1" = scripts/check_quality.py ]; then
    if [ "$BARRIER" = 1 ]; then
        shift
        exec "$CONTROL" -c 'from scripts import check_quality as q
q.capacity = lambda: 48
raise SystemExit(q.main())' "$@"
    fi
    exec "$CONTROL" "$@"
fi
cmd="$tool $*"
[ "$tool" != typos ] || cmd=typos
printf 'probe %s\n' "$cmd"
case "$cmd" in
    "python3 scripts/check_python_checkout.py") touch checkout ;;
    "python3 -m tests.semantics")
        test -f checkout
        test "${PYTHONPATH%%:*}" = "$PWD/backend" ;;
    "python3 -m pytest"*) test -f checkout ;;
esac
if [ "$BARRIER" = 1 ]; then
    key=
    case "$cmd" in
        "python3 -m pytest"*) key=pytest ;;
        "npm --prefix frontend run typecheck") key=web ;;
        "npm --prefix mobile run quality") key=mobile ;;
        mypy*) key=static ;;
    esac
    if [ -n "$key" ]; then
        touch "$key.ready"
        for step in $(seq 1 150); do
            set -- *.ready
            if [ "$#" = 4 ]; then break; fi
            sleep 0.02
        done
        test "$#" = 4 || exit 9
    fi
fi
[ "$cmd" != "$FAIL_COMMAND" ]
""")
    stub.chmod(0o700)
    for name in ("python3", "npm", "mypy", "typos", "ruff"):
        (tools / name).symlink_to(stub)
    return scripts / "check_quality.sh"


def _quality(
    gate: Path, *args: str, workers: str | None = None,
    fail: str = "", barrier: bool = False,
) -> tuple[int, list[str]]:
    bash = shutil.which("bash")
    assert bash
    env = {
        "PATH": os.defpath, "FAIL_COMMAND": fail, "CONTROL": sys.executable,
        "BARRIER": str(int(barrier)),
    }
    if workers is not None:
        env["DOCRESTORE_PYTEST_WORKERS"] = workers
    result = subprocess.run(  # noqa: S603
        [bash, str(gate), *args], env=env, timeout=15,
        check=False, capture_output=True, text=True,
    )
    return result.returncode, [
        line.removeprefix("probe ") for line in result.stdout.splitlines()
        if line.startswith("probe ")
    ]


def test_local_parallel_checks_overlap_and_keep_failure(gate: Path) -> None:
    """四个外部工具必须观察到彼此就绪，任一失败也要等其余检查完成。"""
    status, full = _quality(gate, barrier=True)
    assert status == 0
    parallel = [c for c in full if c.startswith("python3 -m pytest")]
    assert len(parallel) == 1
    assert " --dist loadfile --max-worker-restart=0" in parallel[0]
    assert len(full) == len(set(full)) == 13
    status, failed = _quality(
        gate, fail="npm --prefix mobile run quality", workers="12",
    )
    assert status == 1
    expected = (
        "python3 -m pytest --tb=short --durations=10"
        " -n 12 --dist loadfile --max-worker-restart=0"
    )
    assert expected in failed
    assert "python3 scripts/check_license_boundary.py" in failed
    assert "npm --prefix frontend run lint" in failed


def test_quality_executes_selected_commands_and_fails_closed(gate: Path) -> None:
    serial = "python3 -m pytest --tb=short --durations=10"
    parallel = f"{serial} -n 4 --dist loadfile --max-worker-restart=0"
    identity = "python3 scripts/check_python_checkout.py"
    semantics = "python3 -m tests.semantics"
    web = "npm --prefix frontend run test"
    mobile = "npm --prefix mobile run quality"
    status, full = _quality(gate, workers="1")
    assert status == 0
    assert {serial, identity, semantics, mobile} <= set(full)
    assert any(cmd.startswith(web + " -- --maxWorkers=") for cmd in full)
    common = {
        "typos", "python3 scripts/check_secrets.py",
        "python3 scripts/check_docs_links.py",
        "python3 scripts/check_license_boundary.py",
    }
    status, commands = _quality(gate, "--ci", "false", "false", "false")
    assert status == 0
    assert sorted(commands) == sorted(common)
    status, commands = _quality(gate, "--ci", "false", "false", "false", fail="typos")
    assert status == 1
    assert sorted(commands) == sorted(common)
    status, commands = _quality(gate, "--ci", "false", "true", "false", fail=web)
    assert status == 1
    assert set(commands) == {
        *common, identity, semantics, "npm --prefix frontend run typecheck",
        "npm --prefix frontend run lint", web,
    }
    status, commands = _quality(gate, "--ci", "false", "false", "true")
    assert status == 0
    assert set(commands) == {*common, mobile}
    backend = ("--ci", "true", "false", "false")
    status, commands = _quality(gate, *backend, workers="4", fail=parallel)
    assert status == 1
    assert set(commands) == {
        *common, identity, semantics, parallel, "mypy --strict backend tests scripts",
        "ruff check backend tests scripts",
    }
    assert commands.index(identity) < commands.index(semantics)
    assert commands.index(semantics) < commands.index(parallel)
    status, commands = _quality(gate, *backend, workers="4", fail=identity)
    assert status == 1
    assert parallel not in commands
    assert semantics not in commands
    assert _quality(gate, *backend, workers="8") == (2, [])
    assert _quality(gate, workers="65") == (2, [])
    assert _quality(gate, *backend, workers="0") == (2, [])
    assert _quality(gate, "--ci", "true", "", "false") == (2, [])
    assert _quality(gate, "--ci", "false", "false") == (2, [])


@pytest.mark.parametrize("path", [
    "frontend/src/features/library/Reader.tsx", "frontend/src/api/revisions.ts",
    "frontend/tests/semantics/oracle.ts", "frontend/vitest.config.ts",
    "frontend/package.json", "frontend/package-lock.json", "pyproject.toml",
    "backend/docrestore/output/markdown_refs.py", "tests/semantics/__main__.py",
    "backend/docrestore/llm/cache.py", "backend/docrestore/pipeline/pipeline.py",
    "backend/docrestore/llm/egress_gate.py", "tests/pipeline/resume_cases.py",
    "tests/semantics/private.py", "tests/semantics/resume.py", "tests/conftest.py",
    "frontend/tests/semantics/reader.contract.tsx", "scripts/ci_routes.py",
    "scripts/check_quality.sh", "scripts/check_quality.py", ".github/workflows/ci.yml",
])
def test_semantic_failure_blocks_each_route(gate: Path, path: str) -> None:
    selected = routes([path])
    flags = [str(key in selected).lower() for key in ("backend", "frontend", "mobile")]
    semantics = "python3 -m tests.semantics"
    status, commands = _quality(gate, "--ci", *flags, fail=semantics)
    assert status == 1
    assert commands.count(semantics) == 1
    assert commands.index("python3 scripts/check_python_checkout.py") < commands.index(
        semantics,
    )


def test_git_rename_and_late_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过 300 条变化仍检查末尾改名，名称中的换行不能注入门禁。"""
    monkeypatch.chdir(tmp_path)
    git = shutil.which("git")
    assert git

    def run(*args: str) -> str:
        return subprocess.check_output(  # noqa: S603
            [git, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgSign=false", *args], text=True,
        ).strip()

    run("init", "-q")
    old = tmp_path / "frontend/old name"
    old.parent.mkdir()
    old.write_text("same content")
    run("add", ".")
    run("commit", "-qm", "old")
    base = run("rev-parse", "HEAD")
    (tmp_path / "mobile").mkdir()
    old.rename(tmp_path / "mobile/new\nbackend=true")
    (tmp_path / "docs").mkdir()
    for i in range(301):
        (tmp_path / f"docs/{i}.md").touch()
    run("add", "-A")
    run("commit", "-qm", "new")
    assert changed_gates(base) == {"frontend", "mobile", "android", "diagrams"}
    for missing in ("", "0" * 40, "--stat", "f" * 40):
        assert changed_gates(missing) == GATES


def test_diagram_workers_keep_results_and_propagate_failures(tmp_path: Path) -> None:
    """目录名折叠后相同，空格和换行都不能串日志。任意子进程失败都拒绝放行。"""
    root = Path(__file__).resolve().parents[2]
    gate = tmp_path / "scripts/check_diagrams.sh"
    gate.parent.mkdir()
    shutil.copyfile(root / "scripts" / gate.name, gate)
    helpers = tmp_path / ".agents/skills/plantuml-in-markdown/scripts"
    helper = helpers / "extract_and_compile.sh"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        'mkdir "$2" || exit 1\n'
        'echo "OK   g01  (10 x 20)"\n'
        'if grep -q failure "$1"; then exit 17; fi\n',
    )
    a = tmp_path / "docs/a_b/c x\ny.md"
    b = tmp_path / "docs/a/b_c x\ny.md"
    block = "```plantuml\n@startuml\n@enduml\n```\n"
    for doc in (a, b):
        doc.parent.mkdir(parents=True)
        doc.write_text(block)
    bash = shutil.which("bash")
    assert bash

    def check(workers: str | None = "2") -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "TMPDIR": str(tmp_path)}
        if workers is None:
            env.pop("DOCRESTORE_DIAGRAM_WORKERS", None)
            env["PATH"] = str(tmp_path) + os.pathsep + os.environ["PATH"]
        else:
            env["DOCRESTORE_DIAGRAM_WORKERS"] = workers
        return subprocess.run(  # noqa: S603
            [bash, str(gate)], check=False, capture_output=True, text=True,
            env=env,
        )

    nproc = tmp_path / "nproc"
    nproc.write_text("#!/bin/sh\necho 48\n")
    nproc.chmod(0o700)
    auto = check(None)
    assert auto.returncode == 0, auto.stderr
    assert "diagram workers=8" in auto.stdout
    assert check("9").returncode == 2
    assert check("").returncode == 2
    ok = check()
    assert ok.returncode == 0, ok.stderr
    assert "diagram workers=2" in ok.stdout
    assert ok.stdout.count("OK   g01") == 2
    a.write_text(block + "failure\n")
    assert check().returncode == 1
    a.write_text(block + block)
    assert check().returncode == 1
