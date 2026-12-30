# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Linux runtime staging prefix 的离线与 fail-closed 回归。"""

from __future__ import annotations

from collections.abc import Callable
import csv
import hashlib
import json
import os
import stat
import subprocess
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import cast

import pytest

from docrestore.runtime import staging as staging_module
from docrestore.runtime.paddle_profile import (
    PADDLE_ARTIFACT_KEYS,
    PADDLE_PROFILE_RELATIVE_PATH,
    PADDLE_VL_ARTIFACT_ID,
    PADDLE_VL_PIPELINE_VERSION,
    PADDLE_VL_SERVER_MODEL_NAME,
)
from docrestore.runtime.staging import (
    MANIFEST_RELATIVE_PATH,
    StagingError,
    StagingResult,
    StagingSpec,
    build_runtime_prefix,
)
from tests.runtime.staging_sources import (
    _CORE_VERSION,
    _CP312_WHEEL_FIXTURE_ONLY,
    _make_sources,
    _record_identity,
    _write_installed_distribution_wheel,
    _write_named_minimal_wheel,
)


_PRUNABLE_CONTROL_PARTS = frozenset(
    {"benchmark", "benchmarks", "examples", "test", "tests"},
)
_GCC = Path("/usr/bin/gcc")


@dataclass(frozen=True, slots=True)
class _ControlPruningFixture:
    """直接测试 control pruning 使用的最小已安装 distribution。"""

    control: Path
    site_root: Path
    record: Path
    test_file: Path
    example_file: Path
    license_file: Path


@dataclass(frozen=True, slots=True)
class _FlashAttnHopperFixture:
    """精确测试 flash-attn 顶层 hopper 裁剪的已安装文件图。"""

    control: Path
    site_root: Path
    record: Path
    hopper: Path
    hopper_files: tuple[Path, ...]
    runtime_file: Path


def _installed_record_row(path: Path, site_root: Path) -> tuple[str, str, str]:
    """为测试已安装文件生成完整 RECORD 行。"""
    hash_value, size_value = _record_identity(path.read_bytes())
    return path.relative_to(site_root).as_posix(), hash_value, size_value


def test_installed_wheel_snapshot_isolation(tmp_path: Path) -> None:
    first = _write_installed_distribution_wheel(tmp_path / "a", "mdurl")
    second = _write_installed_distribution_wheel(tmp_path / "b", "mdurl")
    first.write_bytes(b"broken")
    third = _write_installed_distribution_wheel(tmp_path / "c", "mdurl")
    assert zipfile.is_zipfile(second)
    assert third.read_bytes() == second.read_bytes()


def test_reads_only_top_level_wheel_metadata(tmp_path: Path) -> None:
    """合法 wheel 内的 vendored dist-info 不能冒充第二个 distribution。"""
    source = tmp_path / "source"
    wheel = _write_named_minimal_wheel(source, "setuptools", version="84.0.0")
    with zipfile.ZipFile(wheel, "a", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "setuptools/_vendor/packaging-26.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: packaging\nVersion: 26.0\n",
        )

    wheel_metadata = staging_module._read_wheel_metadata(wheel)

    assert wheel_metadata.name == "setuptools"
    assert wheel_metadata.version == "84.0.0"


def test_accepts_owned_vendored_dist_info_and_preserves_license(
    tmp_path: Path,
) -> None:
    """vendored metadata 不是安装 owner，其许可证仍需由外层 RECORD 绑定。"""
    control = tmp_path / "control"
    site_root = control / "lib/python3.12/site-packages"
    package_root = site_root / "demo"
    vendored = package_root / "_vendor/packaging-26.0.dist-info"
    direct = site_root / "demo-1.0.0.dist-info"
    payloads = {
        package_root / "__init__.py": b"",
        vendored / "METADATA": (
            b"Metadata-Version: 2.1\nName: packaging\nVersion: 26.0\n"
        ),
        vendored / "licenses/examples/NOTICE": b"vendored notice\n",
        direct / "METADATA": (b"Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n"),
    }
    for path, payload in payloads.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    record = direct / "RECORD"
    record_rows = [
        (*_installed_record_row(path, site_root),) for path in sorted(payloads)
    ]
    record_rows.append((record.relative_to(site_root).as_posix(), "", ""))
    with record.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle, lineterminator="\n").writerows(record_rows)

    staging_module._verify_control_distribution_files(control)

    notice = vendored / "licenses/examples/NOTICE"
    relative = PurePosixPath(notice.relative_to(control).as_posix())
    assert staging_module._is_distribution_license_material(
        relative,
        control_prefix=PurePosixPath(),
    )
    assert notice.read_bytes() == b"vendored notice\n"


def test_normalises_identical_nvidia_namespace_record_owners(
    tmp_path: Path,
) -> None:
    """CUDA wheels 的同字节 namespace marker 归入稳定的单一 RECORD。"""
    control = tmp_path / "control"
    site_root = control / "lib/python3.12/site-packages"
    namespace_init = site_root / "nvidia/__init__.py"
    namespace_init.parent.mkdir(parents=True)
    namespace_init.write_bytes(b"")
    dist_infos = (
        site_root / "nvidia_cublas_cu12-12.8.4.1.dist-info",
        site_root / "nvidia_cuda_runtime_cu12-12.8.90.dist-info",
    )
    for dist_info in dist_infos:
        metadata_path = dist_info / "METADATA"
        metadata_path.parent.mkdir(parents=True)
        metadata_path.write_text(
            "Metadata-Version: 2.1\nName: fixture\nVersion: 1\n",
            encoding="utf-8",
        )
        record = dist_info / "RECORD"
        record_rows = [
            _installed_record_row(namespace_init, site_root),
            _installed_record_row(metadata_path, site_root),
            (record.relative_to(site_root).as_posix(), "", ""),
        ]
        with record.open("w", newline="", encoding="utf-8") as handle:
            csv.writer(handle, lineterminator="\n").writerows(record_rows)

    staging_module._normalise_nvidia_namespace_ownership(control)
    records = staging_module._installed_distribution_records(control)
    owners = staging_module._record_owner_index(records)

    assert [owner.path.parent.name for owner, _entry in owners[namespace_init]] == [
        dist_infos[0].name,
    ]
    staging_module._verify_control_distribution_files(control)


def _json_object(path: Path) -> dict[str, object]:
    """读取测试生成的 JSON object。"""
    parsed = cast(object, json.loads(path.read_text(encoding="utf-8")))
    assert isinstance(parsed, dict)
    return cast(dict[str, object], parsed)


@pytest.mark.parametrize(
    "mutation",
    ["server_model", "pipeline_version", "vl_artifact"],
)
def test_rejects_vl_model_pipeline_identity_drift_before_staging(
    tmp_path: Path,
    mutation: str,
) -> None:
    _source, spec = _make_sources(tmp_path)
    if mutation == "server_model":
        drifted = replace(
            spec,
            paddle_server_model_name=PADDLE_VL_ARTIFACT_ID,
        )
    elif mutation == "pipeline_version":
        drifted = replace(
            spec,
            paddle_server_pipeline_version="v1",
        )
    else:
        models = tuple(
            replace(model, id=PADDLE_VL_SERVER_MODEL_NAME)
            if model.key == "vl-recognition"
            else model
            for model in spec.paddle_models
        )
        drifted = replace(spec, paddle_models=models)

    expected_error = "固定模型 ID" if mutation == "vl_artifact" else "Paddle VL"
    with pytest.raises(StagingError, match=expected_error):
        staging_module._validated_inputs(drifted)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("paddle_profile_id", "alternate-paddle-suite"),
        ("paddle_profile_revision", "alternate-profile-v1"),
    ],
)
def test_rejects_aggregate_profile_identity_drift_before_staging(
    tmp_path: Path,
    field: str,
    value: str,
) -> None:
    _source, spec = _make_sources(tmp_path)
    if field == "paddle_profile_id":
        drifted = replace(spec, paddle_profile_id=value)
    else:
        drifted = replace(spec, paddle_profile_revision=value)

    with pytest.raises(StagingError, match="固定供应链身份"):
        staging_module._validated_inputs(drifted)

    assert not spec.target.exists()


def test_rejects_non_vl_model_identity_drift_before_staging(
    tmp_path: Path,
) -> None:
    _source, spec = _make_sources(tmp_path)
    models = tuple(
        replace(model, id="different-detector")
        if model.key == "text-detection"
        else model
        for model in spec.paddle_models
    )

    with pytest.raises(StagingError, match="固定模型 ID"):
        staging_module._validated_inputs(replace(spec, paddle_models=models))


def _manifest_paths(manifest: dict[str, object]) -> set[str]:
    """提取 manifest files 的严格路径集合。"""
    rows = cast(list[object], manifest["files"])
    paths: set[str] = set()
    for raw_row in rows:
        assert isinstance(raw_row, dict)
        row = cast(dict[str, object], raw_row)
        path = row["path"]
        assert isinstance(path, str)
        paths.add(path)
    return paths


def _actual_file_paths(prefix: Path) -> set[str]:
    """枚举 prefix 内所有普通文件，测试中同步拒绝 symlink。"""
    paths: set[str] = set()
    for path in prefix.rglob("*"):
        assert not path.is_symlink()
        if path.is_file():
            paths.add(path.relative_to(prefix).as_posix())
    return paths


def _write_record(path: Path, rows: list[tuple[str, str, str]]) -> None:
    """写入严格三列的测试 RECORD。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)


def _read_record(path: Path) -> list[tuple[str, str, str]]:
    """读取测试 RECORD 并固定三列类型。"""
    with path.open(newline="", encoding="utf-8") as handle:
        raw_rows = list(csv.reader(handle))
    assert all(len(row) == 3 for row in raw_rows)
    return [(row[0], row[1], row[2]) for row in raw_rows]


def _make_control_pruning_fixture(
    tmp_path: Path,
    *,
    own_forbidden_files: bool = True,
) -> _ControlPruningFixture:
    """创建不依赖 pip 的最小 control/site-packages/RECORD 图。"""
    control = tmp_path / "control"
    site_root = control / "lib/python3.12/site-packages"
    package = site_root / "demo_package"
    normal_file = package / "runtime.py"
    test_file = package / "tests/test_runtime.py"
    example_file = package / "examples/example.txt"
    dist_info = site_root / "demo_package-1.0.0.dist-info"
    license_file = dist_info / "licenses/LICENSE.txt"
    record = dist_info / "RECORD"
    for path, payload in (
        (normal_file, "RUNTIME = True\n"),
        (test_file, "TEST_ONLY = True\n"),
        (example_file, "development example\n"),
        (license_file, "fixture license\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8")

    owned_files = [normal_file, license_file]
    if own_forbidden_files:
        owned_files.extend((test_file, example_file))
    rows = [
        _installed_record_row(path, site_root)
        if path == license_file
        else (path.relative_to(site_root).as_posix(), "", "")
        for path in owned_files
    ]
    rows.append((record.relative_to(site_root).as_posix(), "", ""))
    _write_record(record, rows)
    return _ControlPruningFixture(
        control=control,
        site_root=site_root,
        record=record,
        test_file=test_file,
        example_file=example_file,
        license_file=license_file,
    )


def _make_flash_attn_hopper_fixture(tmp_path: Path) -> _FlashAttnHopperFixture:
    """创建 flash-attn 2.8.2 的最小顶层 hopper 安装图。"""
    control = tmp_path / "control"
    site_root = control / "lib/python3.12/site-packages"
    hopper = site_root / "hopper"
    hopper_files = (
        hopper / "flash_attn_interface.py",
        hopper / "test_flash_attn.py",
    )
    runtime_file = site_root / "flash_attn/utils/testing.py"
    for path, payload in (
        (hopper_files[0], "HOPPER_INTERFACE = True\n"),
        (hopper_files[1], "TEST_ONLY = True\n"),
        (runtime_file, "RUNTIME_HELPER = True\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8")

    record = site_root / "flash_attn-2.8.2.dist-info/RECORD"
    rows = [
        *(
            _installed_record_row(path, site_root)
            for path in (*hopper_files, runtime_file)
        ),
        (record.relative_to(site_root).as_posix(), "", ""),
    ]
    _write_record(record, rows)
    return _FlashAttnHopperFixture(
        control=control,
        site_root=site_root,
        record=record,
        hopper=hopper,
        hopper_files=hopper_files,
        runtime_file=runtime_file,
    )


def test_local_build_commands_clear_loader_and_tool_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """venv/pip 构建子进程不能继承 loader、Python、Conda 或 PIP 注入。"""
    contaminated = (
        "CONDA_PREFIX",
        "LD_AUDIT",
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        "PIP_CONFIG_FILE",
        "PIP_INDEX_URL",
        "PYTHONHOME",
        "PYTHONPATH",
        "VIRTUAL_ENV",
    )
    for name in contaminated:
        monkeypatch.setenv(name, f"fixture-{name.lower()}")
    monkeypatch.setenv("DOCRESTORE_TEST_MARKER", "preserved")
    observed: dict[str, str] = {}

    def fake_run(
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        check: bool,
        capture_output: bool,
        text: bool,
    ) -> subprocess.CompletedProcess[str]:
        assert args == ["/usr/bin/true"]
        assert cwd == tmp_path
        assert check is True
        assert capture_output is True
        assert text is True
        observed.update(env)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    staging_module._run_checked(("/usr/bin/true",), cwd=tmp_path)

    assert all(name not in observed for name in contaminated)
    assert {name for name in observed if name.startswith("PIP_")} == {
        "PIP_DISABLE_PIP_VERSION_CHECK",
        "PIP_NO_INPUT",
    }
    assert observed["DOCRESTORE_TEST_MARKER"] == "preserved"
    assert observed["PIP_DISABLE_PIP_VERSION_CHECK"] == "1"
    assert observed["PIP_NO_INPUT"] == "1"


@pytest.fixture(scope="module")
def offline_spec(tmp_path_factory: pytest.TempPathFactory) -> StagingSpec:
    """仅供只读核对共用，所有篡改和失败用例仍使用各自的输入树。"""
    return _make_sources(tmp_path_factory.mktemp("offline"), package_resources=True)[1]


@pytest.fixture(scope="module")
def offline_result(offline_spec: StagingSpec) -> StagingResult:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PIP_INDEX_URL", "https://network.invalid/simple")
        patch.setenv("PIP_EXTRA_INDEX_URL", "https://network.invalid/extra")
        return build_runtime_prefix(offline_spec)


@pytest.fixture(scope="module")
def empty_target_result(offline_spec: StagingSpec) -> tuple[StagingResult, int]:
    """相同输入另建空目标，独立执行第二次安装、发布和快照回收。"""
    target = offline_spec.target.parent.parent / "second-output" / "prefix"
    target.mkdir(parents=True)
    cleanup_snapshot = staging_module._cleanup_wheel_snapshot
    cleanup_calls: list[Path] = []

    def track_cleanup(path: Path) -> None:
        cleanup_calls.append(path)
        cleanup_snapshot(path)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(staging_module, "_cleanup_wheel_snapshot", track_cleanup)
        result = build_runtime_prefix(replace(offline_spec, target=target))
    return result, len(cleanup_calls)


@_CP312_WHEEL_FIXTURE_ONLY
def test_builds_offline_prefix_with_complete_allowlist(
    tmp_path: Path, offline_spec: StagingSpec, offline_result: StagingResult,
) -> None:
    """builder 离线安装 wheel，排除 map，并完整登记 prefix 文件。"""
    source, spec, result = offline_spec.source_root, offline_spec, offline_result
    prefix = result.prefix
    assert prefix == spec.target
    assert result.excluded_sourcemaps == ("assets/app.js.map",)
    assert not (prefix / "share/docrestore/frontend/assets/app.js.map").exists()
    assert (prefix / "share/docrestore/frontend/assets/app.js").is_file()
    assert (prefix / "libexec/docrestore/paddle_ocr_worker.py").is_file()
    assert (prefix / "libexec/docrestore/paddle_server_bootstrap.py").is_file()
    assert not (prefix / "libexec/docrestore/deepseek_ocr_worker.py").exists()
    profile_path = prefix / PADDLE_PROFILE_RELATIVE_PATH.as_posix()
    assert profile_path.is_file()
    assert (prefix / "share/docrestore/config/ppocr.yaml").is_file()
    paddle_client = prefix / "runtime/paddle-client"
    paddle_server = prefix / "runtime/paddle-server"
    assert [path.name for path in (paddle_client / "bin").iterdir()] == ["python"]
    assert [path.name for path in (paddle_server / "bin").iterdir()] == ["python"]
    for paddle_environment in (paddle_client, paddle_server):
        preserved_runtime_subtrees = (
            staging_module._paddle_server_runtime_subtrees(
                paddle_environment,
            )
            if paddle_environment == paddle_server
            else frozenset()
        )
        staging_module._verify_control_distribution_files(
            paddle_environment,
            preserved_runtime_subtrees=preserved_runtime_subtrees,
        )
        site_roots = tuple(
            paddle_environment.glob("lib/python*/site-packages"),
        )
        assert len(site_roots) == 1
        assert tuple(site_roots[0].glob("setuptools-*.dist-info"))
        assert not (site_roots[0] / "pip").exists()
        assert not tuple(site_roots[0].glob("pip-*.dist-info"))
        assert not tuple(
            paddle_environment.glob(
                "lib/python*/site-packages/*.dist-info/direct_url.json",
            ),
        )
    server_site_root = next(
        iter(paddle_server.glob("lib/python*/site-packages")),
    )
    assert (server_site_root / "numpy/_core/tests/_natype.py").is_file()
    assert {
        path.relative_to(server_site_root / "numpy/_core/tests").as_posix()
        for path in (server_site_root / "numpy/_core/tests").rglob("*")
        if path.is_file()
    } == {"_natype.py"}
    assert not (server_site_root / "numpy/tests").exists()
    assert not (server_site_root / "vllm/tests").exists()
    assert not (server_site_root / "hopper").exists()
    assert (server_site_root / "flash_attn/utils/testing.py").is_file()

    wrapper = prefix / "bin/runtime-host"
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o755
    wrapper_text = wrapper.read_text(encoding="utf-8")
    assert "PYTHONDONTWRITEBYTECODE=1" in wrapper_text
    assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in wrapper_text
    assert "DOCRESTORE_RUNTIME_WRAPPER=1" in wrapper_text
    assert "unset LD_AUDIT LD_LIBRARY_PATH LD_PRELOAD" in wrapper_text
    assert 'python" -B -I' in wrapper_text
    assert "docrestore.runtime.host" in wrapper_text
    assert str(prefix) not in wrapper_text
    assert str(source) not in wrapper_text
    control = prefix / "runtime/control"
    assert [path.name for path in (control / "bin").iterdir()] == ["python"]
    assert not tuple(
        control.glob("lib/python*/site-packages/*.dist-info/direct_url.json"),
    )
    installed_records = staging_module._installed_distribution_records(control)
    assert all(
        entry.target.is_file()
        for document in installed_records
        for entry in document.entries
    )
    assert all(
        not entry.row[0].startswith("../../../bin/")
        for document in installed_records
        for entry in document.entries
    )
    for path in control.rglob("*"):
        relative = PurePosixPath(path.relative_to(control).as_posix())
        if not staging_module._is_distribution_license_material(
            relative,
            control_prefix=PurePosixPath(),
        ):
            assert _PRUNABLE_CONTROL_PARTS.isdisjoint(relative.parts)
    site_root = control / "lib/python3.12/site-packages"
    docrestore_dist_info = site_root / f"docrestore-{_CORE_VERSION}.dist-info"
    license_file = docrestore_dist_info / "licenses/LICENSE.txt"
    assert license_file.read_text(encoding="utf-8") == "fixture license\n"
    docrestore_record = _read_record(docrestore_dist_info / "RECORD")
    # 样本含一份恰好嵌在 examples 中的许可证。精确核对路径、大小和摘要，
    # 其余命中开发目录的记录仍一条都不能残留。
    notice = docrestore_dist_info / "licenses/examples/NOTICE.txt"
    assert [
        row for row in docrestore_record
        if _PRUNABLE_CONTROL_PARTS.intersection(PurePosixPath(row[0]).parts)
    ] == [_installed_record_row(notice, site_root)]
    assert _installed_record_row(license_file, site_root) in docrestore_record
    source_marker = os.fsencode(source)
    prefix_marker = os.fsencode(prefix)
    for path in control.rglob("*"):
        if path.is_file():
            payload = path.read_bytes()
            assert source_marker not in payload
            assert prefix_marker not in payload

    manifest = _json_object(result.manifest_path)
    assert manifest["schema_version"] == 1
    build = cast(dict[str, object], manifest["build"])
    assert build["core_version"] == _CORE_VERSION
    protocols = cast(dict[str, object], manifest["protocols"])
    assert protocols["workers"] == {"paddle": "jsonl-v1"}
    models = cast(list[object], manifest["models"])
    assert models == [
        {
            "engine": "paddle",
            "id": spec.paddle_profile_id,
            "manifest_digest": hashlib.sha256(profile_path.read_bytes()).hexdigest(),
            "required": True,
            "revision": spec.paddle_profile_revision,
        },
    ]
    profile = _json_object(profile_path)
    assert cast(dict[str, object], profile["profile"])["id"] == (spec.paddle_profile_id)
    assert cast(dict[str, object], profile["server"]) == {
        "backend_config": "share/docrestore/config/ppocr.yaml",
        "model_name": PADDLE_VL_SERVER_MODEL_NAME,
        "pipeline_version": PADDLE_VL_PIPELINE_VERSION,
    }
    artifacts = cast(list[object], profile["artifacts"])
    assert [cast(dict[str, object], item)["key"] for item in artifacts] == list(
        PADDLE_ARTIFACT_KEYS,
    )
    profile_environments = cast(dict[str, object], profile["environments"])
    profile_server = cast(dict[str, object], profile_environments["server"])
    profile_server_wheels = cast(list[object], profile_server["wheels"])
    assert {
        cast(str, cast(dict[str, object], item)["name"])
        for item in profile_server_wheels
    }.issuperset({"flash-attn", "xformers"})
    listed = _manifest_paths(manifest)
    actual = _actual_file_paths(prefix)
    assert actual == listed | {MANIFEST_RELATIVE_PATH.as_posix()}
    assert result.file_count == len(actual)
    manifest_rows = cast(list[object], manifest["files"])
    roles_by_path = {
        cast(str, cast(dict[str, object], row)["path"]): cast(
            str,
            cast(dict[str, object], row)["role"],
        )
        for row in manifest_rows
    }
    assert {
        role
        for path, role in roles_by_path.items()
        if path.startswith("runtime/paddle-client/")
    } == {"paddle-client-runtime"}
    assert {
        role
        for path, role in roles_by_path.items()
        if path.startswith("runtime/paddle-server/")
    } == {"paddle-server-runtime"}
    assert roles_by_path[PADDLE_PROFILE_RELATIVE_PATH.as_posix()] == ("paddle-profile")
    assert (
        roles_by_path["libexec/docrestore/paddle_server_bootstrap.py"]
        == "server-bootstrap"
    )
    assert {
        role
        for path, role in roles_by_path.items()
        if path.startswith("share/docrestore/models/paddle/")
    } == {"paddle-model"}
    assert not tuple(
        (prefix / "share/docrestore/models/paddle").rglob(".gitattributes"),
    )
    assert all(
        (source / "models" / key / ".gitattributes").is_file()
        for key in PADDLE_ARTIFACT_KEYS
    )

    dependencies = _json_object(result.dependencies_path)
    distribution = cast(dict[str, object], dependencies["distribution"])
    assert distribution == {
        "c0_approved": False,
        "channel": "internal-staging",
    }
    frontend = cast(dict[str, object], dependencies["frontend"])
    assert frontend["node_runtime_required"] is False
    python = cast(dict[str, object], dependencies["python"])
    assert python["deployment"] == "rootfs-system-v1"
    assert python["guest_paths"] == {
        "base_executable": "/usr/bin/python3",
        "base_prefix": "/usr",
        "executable": "/usr/bin/python3.12",
        "stdlib": "/usr/lib/python3.12",
        "venv_home": "/usr/bin",
    }
    runtime = cast(dict[str, object], python["runtime"])
    assert cast(str, runtime["version"]).startswith("3.12.")
    assert runtime["cache_tag"] == "cpython-312"
    executable = cast(dict[str, object], python["executable"])
    assert executable["path"] == "/usr/bin/python3.12"
    assert executable["resolved_path"] == "/usr/bin/python3.12"
    base_executable = cast(dict[str, object], python["base_executable"])
    assert base_executable["path"] == "/usr/bin/python3"
    assert base_executable["link_target"] == "python3.12"
    assert base_executable["resolved_path"] == "/usr/bin/python3.12"
    assert base_executable["sha256"] == executable["sha256"]
    stdlib = cast(dict[str, object], python["stdlib"])
    assert stdlib["projection"] == "no-bytecode-no-top-level-test-v1"
    assert stdlib["digest_algorithm"] == "sha256-python-stdlib-tree-v1"
    assert cast(int, stdlib["entry_count"]) > 0
    elf = cast(dict[str, object], python["elf"])
    assert elf["rpath"] == []
    assert elf["runpath"] == []
    wheels = cast(list[object], python["wheels"])
    assert len(wheels) == 7
    assert "PyYAML" in {
        cast(str, cast(dict[str, object], wheel)["name"]) for wheel in wheels
    }
    wheel = next(
        cast(dict[str, object], item)
        for item in wheels
        if cast(dict[str, object], item)["name"] == "docrestore"
    )
    assert wheel["name"] == "docrestore"
    assert wheel["version"] == _CORE_VERSION
    pyvenv = (control / "pyvenv.cfg").read_text(encoding="utf-8")
    assert pyvenv == (
        "home = /usr/bin\n"
        "include-system-site-packages = false\n"
        f"version = {runtime['version']}\n"
        "executable = /usr/bin/python3.12\n"
    )

    control_python = prefix / "runtime/control/bin/python"
    environment = dict(os.environ)
    for name in ("CONDA_PREFIX", "PYTHONPATH", "VIRTUAL_ENV"):
        environment.pop(name, None)
    imported = subprocess.run(  # noqa: S603
        [str(control_python), "-B", "-I", "-c", "import docrestore"],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    assert imported.returncode == 0, imported.stderr
    for interpreter, statement in (
        (
            paddle_client / "bin/python",
            (
                "import lxml, paddleocr, paddlex; "
                "from paddleocr import PaddleOCR, PPStructureV3, PaddleOCRVL; "
                "from paddlex.inference import load_pipeline_config; "
                "from paddlex.utils.deps import is_extra_available; "
                "assert all(is_extra_available(name) for name in "
                "('ocr', 'ocr-core', 'genai-client')); "
                "assert all(isinstance(cls, type) for cls in "
                "(PaddleOCR, PPStructureV3, PaddleOCRVL)); "
                "assert load_pipeline_config('PaddleOCR-VL-1.6')"
                "['pipeline_name'] == 'PaddleOCR-VL-1.6'"
            ),
        ),
        (
            paddle_server / "bin/python",
            (
                "import flash_attn, paddlex, torch, vllm, xformers; "
                "import numpy.testing; "
                "import paddlex.inference.genai.server; "
                "import vllm.entrypoints.openai.api_server"
            ),
        ),
    ):
        paddle_imported = subprocess.run(  # noqa: S603
            [str(interpreter), "-B", "-I", "-c", statement],
            cwd=tmp_path,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert paddle_imported.returncode == 0, paddle_imported.stderr


def test_prunes_owned_subtrees_and_updates_only_owner_record(
    tmp_path: Path,
) -> None:
    """合法开发目录被删除、owner RECORD 同步，licenses 保留。"""
    fixture = _make_control_pruning_fixture(tmp_path)

    staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert not fixture.test_file.parent.exists()
    assert not fixture.example_file.parent.exists()
    assert fixture.license_file.read_text(encoding="utf-8") == "fixture license\n"
    rows = _read_record(fixture.record)
    assert all(
        _PRUNABLE_CONTROL_PARTS.isdisjoint(PurePosixPath(row[0]).parts) for row in rows
    )
    assert _installed_record_row(fixture.license_file, fixture.site_root) in rows


def test_prunes_flash_attn_hopper_and_updates_its_record(tmp_path: Path) -> None:
    """server 只删除 flash-attn 顶层 hopper，并保留同包运行时 helper。"""
    fixture = _make_flash_attn_hopper_fixture(tmp_path)

    staging_module._prune_flash_attn_hopper(fixture.control)
    staging_module._verify_control_distribution_files(fixture.control)

    assert not fixture.hopper.exists()
    assert fixture.runtime_file.read_text(encoding="utf-8") == (
        "RUNTIME_HELPER = True\n"
    )
    rows = _read_record(fixture.record)
    assert _installed_record_row(fixture.runtime_file, fixture.site_root) in rows
    assert all(
        not PurePosixPath(row[0]).is_relative_to(PurePosixPath("hopper"))
        for row in rows
    )


def test_rejects_flash_attn_hopper_owned_by_another_distribution(
    tmp_path: Path,
) -> None:
    """其他 distribution 不能借 RECORD 接管 flash-attn 的 hopper 文件。"""
    fixture = _make_flash_attn_hopper_fixture(tmp_path)
    stolen = fixture.hopper_files[0]
    _write_record(
        fixture.record,
        [
            row
            for row in _read_record(fixture.record)
            if row[0] != stolen.relative_to(fixture.site_root).as_posix()
        ],
    )
    malicious_record = fixture.site_root / "malicious-1.0.dist-info/RECORD"
    _write_record(
        malicious_record,
        [
            _installed_record_row(stolen, fixture.site_root),
            (
                malicious_record.relative_to(fixture.site_root).as_posix(),
                "",
                "",
            ),
        ],
    )

    with pytest.raises(StagingError, match="owner 不属于 flash-attn"):
        staging_module._prune_flash_attn_hopper(fixture.control)

    assert fixture.hopper.is_dir()
    assert stolen.is_file()


def test_rejects_unrecorded_flash_attn_hopper_file(tmp_path: Path) -> None:
    """hopper 出现未登记普通文件时必须在改写 RECORD 前失败。"""
    fixture = _make_flash_attn_hopper_fixture(tmp_path)
    unrecorded = fixture.hopper / "generate_kernels.py"
    unrecorded.write_text("BUILD_ONLY = True\n", encoding="utf-8")
    rows_before = _read_record(fixture.record)

    with pytest.raises(StagingError, match="缺少唯一 RECORD owner"):
        staging_module._prune_flash_attn_hopper(fixture.control)

    assert unrecorded.is_file()
    assert _read_record(fixture.record) == rows_before


def test_server_preserves_only_numpy_runtime_tests_subtree(
    tmp_path: Path,
) -> None:
    """server 只保留 numpy.testing 真实导入的精确 RECORD 子树。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    natype = fixture.site_root / "numpy/_core/tests/_natype.py"
    numpy_test = fixture.site_root / "numpy/tests/test_development.py"
    vllm_test = fixture.site_root / "vllm/tests/test_development.py"
    for path in (natype, numpy_test, vllm_test):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("RUNTIME_FIXTURE = True\n", encoding="utf-8")
    numpy_record = fixture.site_root / "numpy-2.2.6.dist-info/RECORD"
    vllm_record = fixture.site_root / "vllm-0.10.2.dist-info/RECORD"
    _write_record(
        numpy_record,
        [
            _installed_record_row(natype, fixture.site_root),
            _installed_record_row(numpy_test, fixture.site_root),
            (numpy_record.relative_to(fixture.site_root).as_posix(), "", ""),
        ],
    )
    _write_record(
        vllm_record,
        [
            _installed_record_row(vllm_test, fixture.site_root),
            (vllm_record.relative_to(fixture.site_root).as_posix(), "", ""),
        ],
    )
    preserved = staging_module._paddle_server_runtime_subtrees(
        fixture.control,
    )

    staging_module._prune_control_forbidden_subtrees(
        fixture.control,
        preserved_runtime_subtrees=preserved,
    )
    staging_module._verify_control_distribution_files(
        fixture.control,
        preserved_runtime_subtrees=preserved,
    )

    assert natype.is_file()
    assert not numpy_test.parent.exists()
    assert not vllm_test.parent.exists()
    assert not fixture.test_file.parent.exists()
    assert _installed_record_row(natype, fixture.site_root) in _read_record(
        numpy_record,
    )


def _make_pycryptodome_selftest_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, Path, tuple[Path, ...], Path]:
    """创建 Paddle client 中 PyCryptodome SelfTest 与直接 owner 图。"""
    control = tmp_path / "paddle-client"
    site_root = control / "lib/python3.12/site-packages"
    selftest_files = (
        site_root / "Crypto/SelfTest/__init__.py",
        site_root / "Crypto/SelfTest/Cipher/test_pkcs1_15.py",
    )
    runtime_file = site_root / "Crypto/Cipher/PKCS1_v1_5.py"
    for path in (*selftest_files, runtime_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"FIXTURE = {path.name!r}\n", encoding="utf-8")
    record = site_root / "pycryptodome-3.23.0.dist-info/RECORD"
    _write_record(
        record,
        [
            *(
                _installed_record_row(path, site_root)
                for path in (*selftest_files, runtime_file)
            ),
            (record.relative_to(site_root).as_posix(), "", ""),
        ],
    )
    return control, site_root, record, selftest_files, runtime_file


@pytest.mark.parametrize(
    "environment_relative_path",
    [
        staging_module.PADDLE_CLIENT_RELATIVE_PATH,
        staging_module.PADDLE_SERVER_RELATIVE_PATH,
    ],
)
def test_prunes_paddle_pycryptodome_selftests(
    tmp_path: Path,
    environment_relative_path: PurePosixPath,
) -> None:
    """Paddle client/server 均在同步 owner RECORD 后删除 SelfTest。"""
    control, site_root, record, selftest_files, runtime_file = (
        _make_pycryptodome_selftest_fixture(tmp_path)
    )

    staging_module._prune_paddle_pycryptodome_selftests(
        control,
        environment_relative_path=environment_relative_path,
    )
    staging_module._verify_control_distribution_files(control)

    assert not (site_root / "Crypto/SelfTest").exists()
    assert all(not path.exists() for path in selftest_files)
    assert runtime_file.is_file()
    assert _installed_record_row(runtime_file, site_root) in _read_record(record)
    assert all(
        not PurePosixPath(row[0]).is_relative_to(
            PurePosixPath("Crypto/SelfTest"),
        )
        for row in _read_record(record)
    )


@pytest.mark.parametrize("owner_state", ["unregistered", "multiple", "wrong"])
def test_rejects_pycryptodome_selftest_malicious_owner(
    tmp_path: Path,
    owner_state: str,
) -> None:
    """未登记、多 owner 或非 PyCryptodome owner 都不得先改 RECORD。"""
    control, site_root, record, selftest_files, _runtime_file = (
        _make_pycryptodome_selftest_fixture(tmp_path)
    )
    target = selftest_files[-1]
    target_name = target.relative_to(site_root).as_posix()
    original_rows = _read_record(record)
    malicious_record = site_root / "malicious-1.0.dist-info/RECORD"
    if owner_state in {"unregistered", "wrong"}:
        _write_record(
            record,
            [row for row in original_rows if row[0] != target_name],
        )
    if owner_state in {"multiple", "wrong"}:
        _write_record(
            malicious_record,
            [
                _installed_record_row(target, site_root),
                (malicious_record.relative_to(site_root).as_posix(), "", ""),
            ],
        )
    rows_before = _read_record(record)
    malicious_rows_before = (
        _read_record(malicious_record) if malicious_record.exists() else None
    )

    expected = "缺少唯一 RECORD owner" if owner_state != "wrong" else "owner 不匹配"
    with pytest.raises(StagingError, match=expected):
        staging_module._prune_paddle_pycryptodome_selftests(
            control,
            environment_relative_path=(staging_module.PADDLE_CLIENT_RELATIVE_PATH),
        )

    assert target.is_file()
    assert _read_record(record) == rows_before
    if malicious_rows_before is not None:
        assert _read_record(malicious_record) == malicious_rows_before


@pytest.mark.parametrize("field", ["hash", "size"])
def test_rejects_pycryptodome_selftest_record_identity_gap(
    tmp_path: Path,
    field: str,
) -> None:
    """SelfTest 文件缺 hash/size 时必须保留物理树和原 RECORD。"""
    control, site_root, record, selftest_files, _runtime_file = (
        _make_pycryptodome_selftest_fixture(tmp_path)
    )
    target_name = selftest_files[-1].relative_to(site_root).as_posix()
    rows = _read_record(record)
    _write_record(
        record,
        [
            (
                path,
                "" if field == "hash" else hash_value,
                "" if field == "size" else size_value,
            )
            if path == target_name
            else (path, hash_value, size_value)
            for path, hash_value, size_value in rows
        ],
    )
    rows_before = _read_record(record)

    with pytest.raises(StagingError, match="缺少 hash 或 size"):
        staging_module._prune_paddle_pycryptodome_selftests(
            control,
            environment_relative_path=(staging_module.PADDLE_CLIENT_RELATIVE_PATH),
        )

    assert all(path.is_file() for path in selftest_files)
    assert _read_record(record) == rows_before


@pytest.mark.parametrize("entry_kind", ["symlink", "fifo"])
def test_rejects_pycryptodome_selftest_unsafe_entry_type(
    tmp_path: Path,
    entry_kind: str,
) -> None:
    """SelfTest 树内 symlink/特殊文件不得被当普通测试物静默删除。"""
    control, _site_root, record, selftest_files, runtime_file = (
        _make_pycryptodome_selftest_fixture(tmp_path)
    )
    target = selftest_files[-1]
    target.unlink()
    if entry_kind == "symlink":
        target.symlink_to(runtime_file)
    else:
        os.mkfifo(target)
    rows_before = _read_record(record)

    with pytest.raises(StagingError, match="符号链接|特殊文件"):
        staging_module._prune_paddle_pycryptodome_selftests(
            control,
            environment_relative_path=(staging_module.PADDLE_CLIENT_RELATIVE_PATH),
        )

    assert target.exists() or target.is_symlink()
    assert _read_record(record) == rows_before


def test_rejects_pycryptodome_selftest_pruning_from_control(
    tmp_path: Path,
) -> None:
    """control 角色不能复用 Paddle SelfTest 裁剪口。"""
    control, _site_root, record, selftest_files, _runtime_file = (
        _make_pycryptodome_selftest_fixture(tmp_path)
    )
    rows_before = _read_record(record)

    with pytest.raises(StagingError, match="只允许从 Paddle client/server 裁剪"):
        staging_module._prune_paddle_pycryptodome_selftests(
            control,
            environment_relative_path=staging_module.CONTROL_RELATIVE_PATH,
        )

    assert all(path.is_file() for path in selftest_files)
    assert _read_record(record) == rows_before


def _make_release_pruning_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, dict[str, Path]]:
    """创建真实 package-relative 发行开发物与完整 owner 图。"""
    control = tmp_path / "release-control"
    site_root = control / "lib/python3.12/site-packages"
    paths = {
        "ray": site_root / "ray/dashboard/client/build/static/js/main.js.map",
        "ray_runtime": site_root / "ray/dashboard/modules/dashboard_sdk.py",
        "pandas": site_root / "pandas/pyproject.toml",
        "pandas_runtime": site_root / "pandas/__init__.py",
        "litellm_gitignore": site_root / "litellm/proxy/.gitignore",
        "litellm_agents": (
            site_root / "litellm/proxy/_experimental/mcp_server/AGENTS.md"
        ),
        "litellm_claude": (
            site_root / "litellm/proxy/_experimental/mcp_server/CLAUDE.md"
        ),
        "litellm_runtime": site_root / "litellm/__init__.py",
    }
    for name, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{name}\n", encoding="utf-8")
    distributions = {
        "ray-2.56.0.dist-info/RECORD": (paths["ray"], paths["ray_runtime"]),
        "pandas-3.0.5.dist-info/RECORD": (
            paths["pandas"],
            paths["pandas_runtime"],
        ),
        "litellm-1.96.0.dist-info/RECORD": (
            paths["litellm_gitignore"],
            paths["litellm_agents"],
            paths["litellm_claude"],
            paths["litellm_runtime"],
        ),
    }
    for relative_record, owned in distributions.items():
        record = site_root / relative_record
        _write_record(
            record,
            [
                *(_installed_record_row(path, site_root) for path in owned),
                (record.relative_to(site_root).as_posix(), "", ""),
            ],
        )
    return control, site_root, paths


def test_prunes_only_fixed_release_development_artifacts(tmp_path: Path) -> None:
    """真实 Ray/pandas/LiteLLM 开发物按唯一 owner 精确裁剪。"""
    control, _site_root, paths = _make_release_pruning_fixture(tmp_path)

    staging_module._prune_release_development_artifacts(control)
    staging_module._verify_control_distribution_files(control)

    for name in (
        "ray",
        "pandas",
        "litellm_gitignore",
        "litellm_agents",
        "litellm_claude",
    ):
        assert not paths[name].exists()
    for name in ("ray_runtime", "pandas_runtime", "litellm_runtime"):
        assert paths[name].is_file()
    assert not (paths["ray"].parents[2] / "build").exists()


def test_rejects_release_development_artifact_wrong_owner(
    tmp_path: Path,
) -> None:
    """恶意 distribution 不能通过 RECORD 接管精确发行裁剪目标。"""
    control, site_root, paths = _make_release_pruning_fixture(tmp_path)
    ray_record = site_root / "ray-2.56.0.dist-info/RECORD"
    ray_path = paths["ray"].relative_to(site_root).as_posix()
    _write_record(
        ray_record,
        [row for row in _read_record(ray_record) if row[0] != ray_path],
    )
    malicious_record = site_root / "malicious-1.0.dist-info/RECORD"
    _write_record(
        malicious_record,
        [
            _installed_record_row(paths["ray"], site_root),
            (malicious_record.relative_to(site_root).as_posix(), "", ""),
        ],
    )

    with pytest.raises(StagingError, match="owner 不匹配"):
        staging_module._prune_release_development_artifacts(control)

    assert paths["ray"].is_file()


@pytest.mark.parametrize("field", ["hash", "size"])
def test_rejects_release_development_artifact_record_identity_drift(
    tmp_path: Path,
    field: str,
) -> None:
    """发行开发物 RECORD hash/size 缺失或漂移时不先删除文件。"""
    control, site_root, paths = _make_release_pruning_fixture(tmp_path)
    pandas_record = site_root / "pandas-3.0.5.dist-info/RECORD"
    pandas_path = paths["pandas"].relative_to(site_root).as_posix()
    rows = _read_record(pandas_record)
    _write_record(
        pandas_record,
        [
            (
                path,
                "" if field == "hash" else hash_value,
                "" if field == "size" else size_value,
            )
            if path == pandas_path
            else (path, hash_value, size_value)
            for path, hash_value, size_value in rows
        ],
    )

    with pytest.raises(StagingError, match="缺少 hash 或 size"):
        staging_module._prune_release_development_artifacts(control)

    assert paths["pandas"].is_file()


def test_rejects_unrecorded_numpy_test_before_pruning(tmp_path: Path) -> None:
    """NumPy tests 未登记 payload 不能在精确裁剪中被静默移除。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    natype = fixture.site_root / "numpy/_core/tests/_natype.py"
    unrecorded = fixture.site_root / "numpy/_core/tests/test_hidden.py"
    for path in (natype, unrecorded):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("RUNTIME_FIXTURE = True\n", encoding="utf-8")
    numpy_record = fixture.site_root / "numpy-2.2.6.dist-info/RECORD"
    _write_record(
        numpy_record,
        [
            _installed_record_row(natype, fixture.site_root),
            (numpy_record.relative_to(fixture.site_root).as_posix(), "", ""),
        ],
    )

    with pytest.raises(StagingError, match="缺少唯一 RECORD owner"):
        staging_module._prune_paddle_server_numpy_tests(fixture.control)

    assert natype.is_file()
    assert unrecorded.is_file()


def _make_elf_search_path_fixture(
    tmp_path: Path,
    *,
    search_path: str,
) -> tuple[Path, Path, Path]:
    """构造一个带 RUNPATH 的已安装 ELF 与完整 RECORD。"""
    control = tmp_path / "elf-control"
    site_root = control / "lib/python3.12/site-packages"
    library = site_root / "native/libfixture.so"
    source = tmp_path / "elf-fixture.c"
    source.write_text("int docrestore_fixture(void) { return 48; }\n", encoding="utf-8")
    library.parent.mkdir(parents=True)
    subprocess.run(  # noqa: S603
        [
            str(_GCC),
            "-shared",
            "-fPIC",
            f"-Wl,-rpath,{search_path}",
            "-o",
            str(library),
            str(source),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    record = site_root / "native-1.0.dist-info/RECORD"
    _write_record(
        record,
        [
            _installed_record_row(library, site_root),
            (record.relative_to(site_root).as_posix(), "", ""),
        ],
    )
    return control, library, record


@pytest.mark.skipif(not _GCC.is_file(), reason="ELF fixture 需要系统 GCC")
def test_normalises_elf_search_path_in_place_and_updates_record(
    tmp_path: Path,
) -> None:
    """空项/宿主绝对项从 RUNPATH 移除，安全 ORIGIN 与 RECORD 同步。"""
    control, library, record = _make_elf_search_path_fixture(
        tmp_path,
        search_path=(
            "$ORIGIN:$ORIGIN/missing:/usr/lib/x86_64-linux-gnu:"
            "/__w/_temp/conda_environment/lib:"
            "/usr/lib/libnvinfer.so:"
        ),
    )
    before = library.read_bytes()
    before_record = _read_record(record)

    staging_module._normalise_control_elf_search_paths(control)
    staging_module._verify_control_distribution_files(control)

    after = library.read_bytes()
    after_record = _read_record(record)
    assert len(after) == len(before)
    assert after != before
    assert b"/__w/_temp" not in after
    assert b"/usr/lib/libnvinfer.so" not in after
    dynamic = subprocess.run(  # noqa: S603
        ["/usr/bin/readelf", "--wide", "--dynamic", str(library)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "Library runpath: [$ORIGIN]" in dynamic
    assert after_record != before_record
    assert _installed_record_row(library, record.parent.parent) in after_record


@pytest.mark.skipif(not _GCC.is_file(), reason="ELF fixture 需要系统 GCC")
def test_removes_elf_search_path_tag_when_no_safe_entry(tmp_path: Path) -> None:
    """RUNPATH 全部来自宿主绝对目录时删除 dynamic tag，不留下空路径。"""
    control, library, _record = _make_elf_search_path_fixture(
        tmp_path,
        search_path="/__w/_temp/build/lib:/usr/lib/libnvinfer.so",
    )
    before = library.read_bytes()
    assert b"/__w/_temp/build/lib" in before
    assert b"/usr/lib/libnvinfer.so" in before

    staging_module._normalise_control_elf_search_paths(control)

    after = library.read_bytes()
    assert b"/__w/_temp/build/lib" not in after
    assert b"/usr/lib/libnvinfer.so" not in after
    dynamic = subprocess.run(  # noqa: S603
        ["/usr/bin/readelf", "--wide", "--dynamic", str(library)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "RUNPATH" not in dynamic
    assert "RPATH" not in dynamic


@pytest.mark.skipif(not _GCC.is_file(), reason="ELF fixture 需要系统 GCC")
def test_rejects_unowned_elf_before_search_path_edit(tmp_path: Path) -> None:
    """没有唯一 RECORD owner 的 ELF 不得先被原位修改。"""
    control, library, record = _make_elf_search_path_fixture(
        tmp_path,
        search_path="$ORIGIN:",
    )
    _write_record(
        record,
        [(record.relative_to(record.parent.parent).as_posix(), "", "")],
    )
    before = library.read_bytes()

    with pytest.raises(StagingError, match="缺少唯一 RECORD owner"):
        staging_module._normalise_control_elf_search_paths(control)

    assert library.read_bytes() == before


@pytest.mark.skipif(not _GCC.is_file(), reason="ELF fixture 需要系统 GCC")
def test_rejects_unsupported_relative_elf_search_path(tmp_path: Path) -> None:
    """非 ORIGIN 相对路径不能被当作安全 guest 路径保留或静默删除。"""
    control, library, _record = _make_elf_search_path_fixture(
        tmp_path,
        search_path="relative/build/lib",
    )
    before = library.read_bytes()

    with pytest.raises(StagingError, match="不受支持的相对项"):
        staging_module._normalise_control_elf_search_paths(control)

    assert library.read_bytes() == before


def test_rejects_broad_runtime_tests_preservation(tmp_path: Path) -> None:
    """调用方不能把 NumPy 精确例外扩展到其他 package。"""
    fixture = _make_control_pruning_fixture(tmp_path)

    with pytest.raises(StagingError, match="不在精确 allowlist"):
        staging_module._prune_control_forbidden_subtrees(
            fixture.control,
            preserved_runtime_subtrees=frozenset(
                {fixture.site_root / "demo_package/tests"},
            ),
        )

    assert fixture.test_file.is_file()


def test_preserves_and_audits_nested_distribution_license_materials(
    tmp_path: Path,
) -> None:
    """许可证树中的 examples 同名目录不得被发行面裁剪或最终扫描拒绝。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    nested_notice = fixture.record.parent / "licenses/examples/NOTICE.txt"
    nested_notice.parent.mkdir(parents=True)
    nested_notice.write_text("nested license notice\n", encoding="utf-8")
    rows = _read_record(fixture.record)
    rows.insert(-1, _installed_record_row(nested_notice, fixture.site_root))
    _write_record(fixture.record, rows)

    staging_module._prune_control_forbidden_subtrees(fixture.control)
    staging_module._verify_control_distribution_files(fixture.control)
    final_files = {
        relative.as_posix()
        for _path, relative in staging_module._iter_tree_files(
            fixture.control,
            control_prefix=PurePosixPath(),
        )
    }

    assert nested_notice.read_text(encoding="utf-8") == "nested license notice\n"
    assert nested_notice.relative_to(fixture.control).as_posix() in final_files
    assert _installed_record_row(
        nested_notice,
        fixture.site_root,
    ) in _read_record(fixture.record)


def test_rejects_unowned_distribution_license_material(tmp_path: Path) -> None:
    """许可证路径例外不豁免唯一 RECORD owner 审计。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    unowned_notice = fixture.record.parent / "licenses/tests/NOTICE.txt"
    unowned_notice.parent.mkdir(parents=True)
    unowned_notice.write_text("unowned notice\n", encoding="utf-8")

    with pytest.raises(StagingError, match="许可证文件缺少唯一 owner"):
        staging_module._verify_control_distribution_files(fixture.control)


@pytest.mark.parametrize(
    "relative_name",
    [
        "LiCeNsE_FiLeS/examples/NOTICE.txt",
        "LiCeNsEs/examples/NOTICE.txt",
        "LICENSE.extra",
        "lIcEnCe.md",
        "NOTICE.third-party",
        "CoPyInG.txt",
    ],
)
def test_audits_all_distribution_license_material_name_variants(
    tmp_path: Path,
    relative_name: str,
) -> None:
    """许可证目录与美英拼写 direct 文件均须唯一 owner、hash、size。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    material = fixture.record.parent / relative_name
    material.parent.mkdir(parents=True, exist_ok=True)
    material.write_text("variant license material\n", encoding="utf-8")
    rows = _read_record(fixture.record)
    rows.insert(-1, _installed_record_row(material, fixture.site_root))
    _write_record(fixture.record, rows)

    staging_module._prune_control_forbidden_subtrees(fixture.control)
    staging_module._verify_control_distribution_files(fixture.control)

    assert material.read_text(encoding="utf-8") == "variant license material\n"


def test_rejects_license_material_without_record_hash_or_size(
    tmp_path: Path,
) -> None:
    """PEP 376 可空字段不满足发行许可证材料的强身份契约。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    rows = _read_record(fixture.record)
    license_path = fixture.license_file.relative_to(fixture.site_root).as_posix()
    rows = [(license_path, "", "") if row[0] == license_path else row for row in rows]
    _write_record(fixture.record, rows)

    with pytest.raises(StagingError, match="许可证 RECORD 缺少 hash 或 size"):
        staging_module._verify_distribution_license_materials(
            staging_module._installed_distribution_records(fixture.control),
        )


def test_audits_license_material_before_removing_bytecode(tmp_path: Path) -> None:
    """未登记 licenses/__pycache__ 不能先被 bytecode 清理掩盖。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    bytecode = fixture.record.parent / "licenses/__pycache__/notice.pyc"
    bytecode.parent.mkdir(parents=True)
    bytecode.write_bytes(b"unowned license bytecode\n")
    records = staging_module._installed_distribution_records(fixture.control)

    with pytest.raises(StagingError, match="构建输入树包含禁止目录或文件"):
        staging_module._remove_control_bytecode_and_reject_links(
            fixture.control,
            records,
        )

    assert bytecode.read_bytes() == b"unowned license bytecode\n"


@pytest.mark.parametrize("forbidden_name", [".git", "__pycache__"])
def test_license_material_does_not_bypass_other_forbidden_names(
    tmp_path: Path,
    forbidden_name: str,
) -> None:
    """许可证树只豁免五个开发目录名，不豁免源码控制或 bytecode cache。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    forbidden_file = fixture.record.parent / "licenses" / forbidden_name / "payload.txt"
    forbidden_file.parent.mkdir(parents=True)
    forbidden_file.write_text("forbidden payload\n", encoding="utf-8")
    rows = _read_record(fixture.record)
    rows.insert(
        -1,
        (
            forbidden_file.relative_to(fixture.site_root).as_posix(),
            "",
            "",
        ),
    )
    _write_record(fixture.record, rows)

    with pytest.raises(StagingError, match="构建输入树包含禁止目录或文件"):
        staging_module._verify_control_distribution_files(fixture.control)


def test_final_verification_rejects_unowned_site_package_file(
    tmp_path: Path,
) -> None:
    """最终 site-packages 的普通文件不得游离于 distribution 安装图。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    unowned = fixture.site_root / "demo_package/unowned.dat"
    unowned.write_text("unowned\n", encoding="utf-8")
    staging_module._prune_control_forbidden_subtrees(fixture.control)

    with pytest.raises(StagingError, match="缺少唯一 distribution owner"):
        staging_module._verify_control_distribution_files(fixture.control)


def test_trim_control_bin_updates_exact_owner_record(tmp_path: Path) -> None:
    """删除 console script 时同步 owner RECORD，固定 venv 文件无需伪造 owner。"""
    control = tmp_path / "control"
    bin_root = control / "bin"
    site_root = control / "lib/python3.12/site-packages"
    dist_info = site_root / "demo_package-1.0.0.dist-info"
    record = dist_info / "RECORD"
    bin_root.mkdir(parents=True)
    control_python = bin_root / "python"
    python_copy = bin_root / "python3.12"
    activation = bin_root / "activate"
    console_script = bin_root / "demo-cli"
    control_python.write_bytes(b"python fixture\n")
    python_copy.write_bytes(control_python.read_bytes())
    activation.write_text("activate fixture\n", encoding="utf-8")
    console_script.write_text("console fixture\n", encoding="utf-8")
    _write_record(
        record,
        [
            ("../../../bin/demo-cli", "", ""),
            (record.relative_to(site_root).as_posix(), "", ""),
        ],
    )

    assert staging_module._trim_control_bin(control) == control_python

    assert sorted(path.name for path in bin_root.iterdir()) == ["python"]
    assert _read_record(record) == [
        (record.relative_to(site_root).as_posix(), "", ""),
    ]
    staging_module._verify_control_distribution_files(control)


@pytest.mark.parametrize("owned_name", ["activate", "python3"])
def test_rejects_distribution_owner_for_fixed_venv_bin(
    tmp_path: Path,
    owned_name: str,
) -> None:
    """distribution 不得把任一固定 venv bin 文件纳入安装图。"""
    control = tmp_path / "control"
    site_root = control / "lib/python3.12/site-packages"
    record = site_root / "demo_package-1.0.0.dist-info/RECORD"
    fixed_file = control / "bin" / owned_name
    fixed_file.parent.mkdir(parents=True)
    fixed_file.write_text("fixed venv file\n", encoding="utf-8")
    _write_record(
        record,
        [
            (f"../../../bin/{owned_name}", "", ""),
            (record.relative_to(site_root).as_posix(), "", ""),
        ],
    )

    records = staging_module._installed_distribution_records(control)
    with pytest.raises(StagingError, match="不得拥有固定 venv bin 文件"):
        staging_module._reject_distribution_owned_fixed_venv_bin(
            control,
            records,
        )


@pytest.mark.parametrize("mutation", ["content", "mode"])
def test_control_python_identity_detects_same_inode_changes(
    tmp_path: Path,
    mutation: str,
) -> None:
    """descriptor identity 同时覆盖同 inode 内容 hash 与 mode 变化。"""
    control_python = tmp_path / "python"
    control_python.write_bytes(b"python-a\n")
    expected = staging_module._control_python_identity(control_python)
    original_inode = control_python.stat().st_ino
    if mutation == "content":
        control_python.write_bytes(b"python-b\n")
    else:
        control_python.chmod(0o755)
    assert control_python.stat().st_ino == original_inode

    with pytest.raises(StagingError, match="wheel 安装期间发生变化"):
        staging_module._verify_control_python_identity(control_python, expected)


def test_final_record_verification_rejects_missing_target(tmp_path: Path) -> None:
    """非裁剪目标也不能在最终 RECORD 中成为不存在的悬空声明。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    rows = _read_record(fixture.record)
    rows.insert(-1, ("demo_package/missing.py", "", ""))
    _write_record(fixture.record, rows)

    with pytest.raises(StagingError, match="无法复核 RECORD 声明文件"):
        staging_module._verify_control_distribution_files(fixture.control)


def test_removes_only_direct_dist_info_direct_url_metadata(tmp_path: Path) -> None:
    """PEP 610 元数据按精确目标删除，包内同名资源与 RECORD 行必须保留。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    package_resource = fixture.site_root / "demo_package/direct_url.json"
    metadata = fixture.record.parent / "direct_url.json"
    package_resource.write_text("package resource\n", encoding="utf-8")
    metadata.write_text("{}\n", encoding="utf-8")
    rows = _read_record(fixture.record)
    rows[-1:-1] = [
        (package_resource.relative_to(fixture.site_root).as_posix(), "", ""),
        (metadata.relative_to(fixture.site_root).as_posix(), "", ""),
    ]
    _write_record(fixture.record, rows)

    staging_module._prune_control_forbidden_subtrees(fixture.control)
    staging_module._remove_direct_url_records(fixture.control)

    assert package_resource.read_text(encoding="utf-8") == "package resource\n"
    assert not metadata.exists()
    final_rows = _read_record(fixture.record)
    assert (
        package_resource.relative_to(fixture.site_root).as_posix(),
        "",
        "",
    ) in final_rows
    metadata_record_path = metadata.relative_to(fixture.site_root).as_posix()
    assert all(row[0] != metadata_record_path for row in final_rows)
    staging_module._verify_control_distribution_files(fixture.control)


@_CP312_WHEEL_FIXTURE_ONLY
def test_full_build_preserves_package_resource_and_nested_license(
    offline_result: StagingResult,
) -> None:
    """真实 pip 安装与完整 staging 仍保留同名包资源及嵌套许可证材料。"""
    control = offline_result.prefix / "runtime/control"
    site_root = control / "lib/python3.12/site-packages"
    package_resource = site_root / "docrestore/direct_url.json"
    nested_notice = (
        site_root / f"docrestore-{_CORE_VERSION}.dist-info/licenses/examples/NOTICE.txt"
    )
    assert package_resource.read_text(encoding="utf-8") == "package resource\n"
    assert nested_notice.read_text(encoding="utf-8") == "nested license notice\n"
    assert not tuple(site_root.glob("*.dist-info/direct_url.json"))
    staging_module._verify_control_distribution_files(control)


def test_rejects_unowned_forbidden_file_without_deleting(
    tmp_path: Path,
) -> None:
    """物理文件没有 RECORD owner 时不得先删目录。"""
    fixture = _make_control_pruning_fixture(
        tmp_path,
        own_forbidden_files=False,
    )
    original_record = fixture.record.read_bytes()

    with pytest.raises(StagingError, match="缺少唯一 distribution owner"):
        staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert fixture.test_file.is_file()
    assert fixture.example_file.is_file()
    assert fixture.record.read_bytes() == original_record


def test_rejects_ambiguous_record_owner_without_deleting(tmp_path: Path) -> None:
    """两个 distribution 同时声明待删文件时失败关闭。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    second_record = fixture.site_root / "other_package-1.0.0.dist-info/RECORD"
    _write_record(
        second_record,
        [
            (
                fixture.test_file.relative_to(fixture.site_root).as_posix(),
                "",
                "",
            ),
            (second_record.relative_to(fixture.site_root).as_posix(), "", ""),
        ],
    )
    original_record = fixture.record.read_bytes()

    with pytest.raises(StagingError, match="缺少唯一 distribution owner"):
        staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert fixture.test_file.is_file()
    assert fixture.record.read_bytes() == original_record


def test_rejects_record_path_escape_without_deleting(tmp_path: Path) -> None:
    """RECORD 的合法相对脚本语义不能被用于越过 control 根。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    rows = _read_record(fixture.record)
    rows.insert(0, ("../../../../escape.txt", "", ""))
    _write_record(fixture.record, rows)
    original_record = fixture.record.read_bytes()

    with pytest.raises(StagingError, match="路径越过 control venv"):
        staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert fixture.test_file.is_file()
    assert fixture.record.read_bytes() == original_record


def test_rejects_malformed_record_without_deleting(tmp_path: Path) -> None:
    """异常 CSV 列数不能被裁剪过程容错吞掉。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    fixture.record.write_text("demo_package/tests/test_runtime.py,,\nbroken,row\n")
    original_record = fixture.record.read_bytes()

    with pytest.raises(StagingError, match="严格为三列"):
        staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert fixture.test_file.is_file()
    assert fixture.record.read_bytes() == original_record


def test_rejects_symlink_before_forbidden_subtree_deletion(
    tmp_path: Path,
) -> None:
    """即将删除的 subtree 也必须先拒绝 symlink。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    link = fixture.test_file.parent / "license-link"
    link.symlink_to(fixture.license_file)

    with pytest.raises(StagingError, match="不得包含符号链接"):
        staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert link.is_symlink()
    assert fixture.test_file.is_file()


def test_rejects_special_file_before_forbidden_subtree_deletion(
    tmp_path: Path,
) -> None:
    """即将删除的 subtree 也不能藏入 FIFO 等特殊文件。"""
    fixture = _make_control_pruning_fixture(tmp_path)
    fifo = fixture.test_file.parent / "events.fifo"
    os.mkfifo(fifo)

    with pytest.raises(StagingError, match="不得包含特殊文件"):
        staging_module._prune_control_forbidden_subtrees(fixture.control)

    assert stat.S_ISFIFO(fifo.lstat().st_mode)
    assert fixture.test_file.is_file()


@_CP312_WHEEL_FIXTURE_ONLY
def test_two_targets_generate_identical_manifests(
    offline_result: StagingResult, empty_target_result: tuple[StagingResult, int],
) -> None:
    """相同显式输入不能把随机 staging/target 路径写入 manifest。"""
    first, second = offline_result, empty_target_result[0]
    assert first.prefix != second.prefix

    assert first.manifest_path.read_bytes() == second.manifest_path.read_bytes()
    assert first.dependencies_path.read_bytes() == second.dependencies_path.read_bytes()
    first_manifest = _json_object(first.manifest_path)
    second_manifest = _json_object(second.manifest_path)
    assert _manifest_paths(first_manifest) == _manifest_paths(second_manifest)


def test_rejects_nonempty_target_without_touching_contents(tmp_path: Path) -> None:
    """不存在 force；非空目标必须保持原样。"""
    _, spec = _make_sources(tmp_path)
    spec.target.mkdir()
    marker = spec.target / "keep.txt"
    marker.write_text("keep\n", encoding="utf-8")

    with pytest.raises(StagingError, match="不存在或为空目录"):
        build_runtime_prefix(spec)

    assert marker.read_text(encoding="utf-8") == "keep\n"
    assert sorted(spec.target.iterdir()) == [marker]


def test_rejects_non_fixed_python_before_creating_target(tmp_path: Path) -> None:
    """builder 不接受 PATH、Conda 或固定 guest 路径之外的解释器。"""
    _, spec = _make_sources(tmp_path)

    with pytest.raises(StagingError, match="固定为 /usr/bin/python3.12"):
        build_runtime_prefix(
            replace(spec, python_executable=Path("/usr/bin/false")),
        )

    assert not spec.target.exists()


@_CP312_WHEEL_FIXTURE_ONLY
def test_accepts_existing_empty_target(
    empty_target_result: tuple[StagingResult, int],
) -> None:
    """已存在空目录可被完整 prefix 原子替换。"""
    result, cleanup_calls = empty_target_result
    assert result.manifest_path.is_file()
    assert cleanup_calls == 1


def test_atomic_replace_failure_preserves_existing_empty_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原子替换失败不能把调用方已有的空 target 删除。"""
    staging = tmp_path / "staging"
    target = tmp_path / "target"
    staging.mkdir()
    target.mkdir()

    def fail_replace(_source: Path, _target: Path) -> None:
        raise OSError("fixture replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(StagingError, match="无法原子完成"):
        staging_module._finalise_target(staging, target)

    assert target.is_dir()
    assert not tuple(target.iterdir())
    assert staging.is_dir()


def test_wheel_snapshot_cleanup_failure_prevents_target_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照未确认删除时不得调用最终原子发布。"""
    staging = tmp_path / "staging"
    target = tmp_path / "target"
    snapshot_root = tmp_path / "snapshots"
    staging.mkdir()
    snapshot_root.mkdir()
    published: list[tuple[Path, Path]] = []

    def fail_cleanup(_path: Path) -> None:
        raise OSError("fixture snapshot cleanup failure")

    def record_publish(source: Path, destination: Path) -> None:
        published.append((source, destination))

    monkeypatch.setattr(
        "docrestore.runtime.staging.shutil.rmtree",
        fail_cleanup,
    )
    monkeypatch.setattr(staging_module, "_finalise_target", record_publish)

    with pytest.raises(StagingError, match="无法清理私有 wheel 快照"):
        staging_module._publish_runtime_prefix(staging, target, snapshot_root)

    assert published == []
    assert not target.exists()
    assert snapshot_root.is_dir()


def test_rejects_worker_symlink_even_when_target_stays_inside_root(
    tmp_path: Path,
) -> None:
    """显式来源也不接受“安全目标”的 symlink，避免构建时换链。"""
    source, spec = _make_sources(tmp_path)
    worker = source / "workers/paddle_source.py"
    real_worker = source / "workers/paddle_real.py"
    worker.rename(real_worker)
    worker.symlink_to(real_worker.name)

    with pytest.raises(StagingError, match="不得经过符号链接"):
        build_runtime_prefix(spec)

    assert not spec.target.exists()


def test_rejects_symlinked_sourcemap_in_frontend_tree(tmp_path: Path) -> None:
    """即使 .map 会被排除，也必须先拒绝 symlink，不能把异常藏在排除规则后。"""
    source, spec = _make_sources(tmp_path)
    source_map = source / "frontend-dist/assets/app.js.map"
    source_map.unlink()
    source_map.symlink_to(source / "frontend-dist/assets/app.js")

    with pytest.raises(StagingError, match="不得包含符号链接"):
        build_runtime_prefix(spec)

    assert not spec.target.exists()


def test_rejects_source_outside_declared_root(tmp_path: Path) -> None:
    """显式路径也不能越过 source_root。"""
    _, spec = _make_sources(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("PROTOCOL = 'jsonl-v1'\n", encoding="utf-8")

    with pytest.raises(StagingError, match="必须位于来源根内"):
        build_runtime_prefix(replace(spec, paddle_worker=outside))

    assert not spec.target.exists()


def test_rejects_symlink_target_without_touching_destination(tmp_path: Path) -> None:
    """target symlink 不能把原子替换导向另一个目录。"""
    _, spec = _make_sources(tmp_path)
    destination = tmp_path / "target-destination"
    destination.mkdir()
    spec.target.symlink_to(destination, target_is_directory=True)

    with pytest.raises(StagingError, match="目标 prefix 不得为符号链接"):
        build_runtime_prefix(spec)

    assert spec.target.is_symlink()
    assert not tuple(destination.iterdir())


def test_rejects_target_overlapping_frontend_source(tmp_path: Path) -> None:
    """输出不能放进显式输入树，避免构建产物反向污染来源。"""
    source, spec = _make_sources(tmp_path)
    overlapping = source / "frontend-dist/generated-prefix"

    with pytest.raises(StagingError, match="不得重叠"):
        build_runtime_prefix(replace(spec, target=overlapping))

    assert not overlapping.exists()


def test_rejects_inline_sourcemap(tmp_path: Path) -> None:
    """内联 source map 不能靠排除 .map 文件消除。"""
    source, spec = _make_sources(tmp_path)
    app = source / "frontend-dist/assets/app.js"
    app.write_text(
        "//# sourceMappingURL=data:application/json;base64,AAAA\n",
        encoding="utf-8",
    )

    with pytest.raises(StagingError, match="内联 source map"):
        build_runtime_prefix(spec)

    assert not spec.target.exists()


def test_inline_sourcemap_scan_uses_same_descriptor_as_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """来源路径在旧扫描/复制间被替换时，实际复制字节仍须过内联 map 门禁。"""
    source = tmp_path / "frontend"
    assets = source / "assets"
    assets.mkdir(parents=True)
    (source / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
    asset = assets / "app.js"
    asset.write_text("console.log('safe');\n", encoding="utf-8")
    replacement = tmp_path / "replacement.js"
    replacement.write_text(
        "//# sourceMappingURL=data:application/json;base64,AAAA\n",
        encoding="utf-8",
    )
    original_copy = staging_module._copy_regular_file
    replaced = False

    def replace_then_copy(
        source_file: Path,
        target_file: Path,
        *,
        mode: int = 0o644,
        content_validator: Callable[[bytes], None] | None = None,
    ) -> None:
        nonlocal replaced
        if source_file == asset and not replaced:
            os.replace(replacement, asset)
            replaced = True
        original_copy(
            source_file,
            target_file,
            mode=mode,
            content_validator=content_validator,
        )

    monkeypatch.setattr(staging_module, "_copy_regular_file", replace_then_copy)

    with pytest.raises(StagingError, match="内联 source map"):
        staging_module._copy_frontend(source, tmp_path / "target")

    assert replaced is True


@pytest.mark.parametrize("filename", ["APP.JS", "APP.MJS", "APP.CSS"])
def test_rejects_inline_sourcemap_with_uppercase_suffix_and_whitespace(
    tmp_path: Path,
    filename: str,
) -> None:
    """扩展名大小写和 sourceMappingURL 空白都不能绕过内联 map 扫描。"""
    source, spec = _make_sources(tmp_path)
    asset = source / "frontend-dist/assets" / filename
    asset.write_text(
        "//# sourceMappingURL \t= \tdata:application/json;base64,AAAA\n",
        encoding="utf-8",
    )

    with pytest.raises(StagingError, match="内联 source map"):
        build_runtime_prefix(spec)

    assert not spec.target.exists()


@pytest.mark.parametrize("filename", ["app.js.map.gz", "app.css.MAP.br"])
def test_excludes_frontend_compound_source_map_suffix(
    tmp_path: Path,
    filename: str,
) -> None:
    """压缩后缀不能把复合路径中的独立 .map 段带入发行树。"""
    source = tmp_path / "frontend"
    assets = source / "assets"
    assets.mkdir(parents=True)
    (source / "index.html").write_text("<!doctype html>\n", encoding="utf-8")
    (assets / filename).write_text("source map fixture\n", encoding="utf-8")
    target = tmp_path / "frontend-copy"

    excluded = staging_module._copy_frontend(source, target)

    assert excluded == (f"assets/{filename}",)
    assert not (target / "assets" / filename).exists()
