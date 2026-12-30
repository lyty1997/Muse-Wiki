# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""独立核验离线 wheel 的角色、依赖及安装失败，使用各自的临时安装目录。"""

from __future__ import annotations

from collections.abc import Sequence
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from docrestore.runtime import staging as staging_module
from docrestore.runtime.dependencies import GUEST_PYTHON_EXECUTABLE
from docrestore.runtime.paddle_profile import PADDLE_SERVER_REQUIRED_DISTRIBUTIONS
from docrestore.runtime.staging import StagingError, build_runtime_prefix
from tests.runtime.staging_sources import (
    _CP312_WHEEL_FIXTURE_ONLY,
    _make_sources,
    _write_minimal_wheel,
    _write_named_minimal_wheel,
)


def _paddle_wheel_paths(
    source: Path,
    names: Sequence[str],
) -> tuple[Path, ...]:
    """生成并返回相对 source root 的 Paddle role fixture wheel。"""
    return tuple(
        _write_named_minimal_wheel(source, name).relative_to(source) for name in names
    )


@pytest.mark.parametrize("environment", ["client", "server"])
def test_requires_nonempty_paddle_runtime_wheel_sets(
    tmp_path: Path,
    environment: str,
) -> None:
    """client/server 都不得以空 wheel 集合生成宿主依赖的假自包含环境。"""
    source = tmp_path / "source"
    source.mkdir()

    with pytest.raises(StagingError, match="至少需要一个离线 wheel"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            (),
            environment=environment,
        )


def test_requires_exactly_one_paddlepaddle_client_distribution(
    tmp_path: Path,
) -> None:
    """client 必须在 CPU/GPU PaddlePaddle family 中恰好选择一个。"""
    source = tmp_path / "source"
    source.mkdir()
    without_runtime = _paddle_wheel_paths(
        source,
        ("lxml", "paddleocr", "paddlex"),
    )
    with_both = (
        *without_runtime,
        *_paddle_wheel_paths(source, ("paddlepaddle", "paddlepaddle-gpu")),
    )

    for wheels in (without_runtime, with_both):
        with pytest.raises(StagingError, match="PaddlePaddle family"):
            staging_module._validate_paddle_runtime_wheels(
                source,
                wheels,
                environment="client",
            )


@pytest.mark.parametrize("missing", ["lxml", "markdown-it-py"])
def test_rejects_missing_required_paddle_client_distribution(
    tmp_path: Path, missing: str,
) -> None:
    """lxml 等实际 import 闭包不能继续从 user-site 泄漏取得。"""
    source = tmp_path / "source"
    source.mkdir()
    wheels = _paddle_wheel_paths(
        source,
        tuple(name for name in (
            "paddleocr", "paddlepaddle-gpu", "paddlex", "lxml", "markdown-it-py",
        ) if name != missing),
    )

    with pytest.raises(StagingError, match="缺少必须 distribution"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment="client",
        )


def test_rejects_paddle_client_headless_opencv_python(
    tmp_path: Path,
) -> None:
    """client 固定拒绝已知与 PaddleX/OpenCV owner 冲突的 headless 变体。"""
    source = tmp_path / "source"
    source.mkdir()
    wheels = _paddle_wheel_paths(
        source,
        (
            "lxml",
            "markdown-it-py",
            "opencv-python-headless",
            "paddleocr",
            "paddlepaddle-gpu",
            "paddlex",
        ),
    )

    with pytest.raises(StagingError, match="禁止 opencv-python-headless"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment="client",
        )


@pytest.mark.parametrize("environment", ["client", "server"])
def test_rejects_pip_wheel_in_paddle_runtime(
    tmp_path: Path,
    environment: str,
) -> None:
    """Paddle venv 可保留运行依赖 setuptools，但不交付可变更环境的 pip。"""
    source = tmp_path / "source"
    source.mkdir()
    required = (
        ("lxml", "paddleocr", "paddlepaddle", "paddlex")
        if environment == "client"
        else ("paddlex", "torch", "vllm")
    )
    wheels = _paddle_wheel_paths(source, (*required, "pip"))

    with pytest.raises(StagingError, match="不得交付 pip wheel"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment=environment,
        )


@pytest.mark.parametrize(
    "forbidden",
    ["opencv-contrib-python", "paddleocr", "paddlepaddle", "paddlepaddle-gpu"],
)
def test_rejects_forbidden_paddle_server_distributions(
    tmp_path: Path,
    forbidden: str,
) -> None:
    """VL server 不得重新耦合 client OCR/PaddlePaddle 或冲突 OpenCV owner。"""
    source = tmp_path / "source"
    source.mkdir()
    wheels = _paddle_wheel_paths(
        source,
        (forbidden, *sorted(PADDLE_SERVER_REQUIRED_DISTRIBUTIONS)),
    )

    with pytest.raises(StagingError, match="包含禁止 distribution"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment="server",
        )


@pytest.mark.parametrize("missing", ["flash-attn", "xformers"])
def test_rejects_missing_required_paddle_server_distribution(
    tmp_path: Path,
    missing: str,
) -> None:
    """server 必须显式包含 CUDA 条件分支的 plugin 闭包。"""
    source = tmp_path / "source"
    source.mkdir()
    wheels = _paddle_wheel_paths(
        source,
        tuple(sorted(PADDLE_SERVER_REQUIRED_DISTRIBUTIONS - {missing})),
    )

    with pytest.raises(StagingError, match="缺少必须 distribution"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment="server",
        )


@pytest.mark.parametrize(
    ("environment", "required", "opencv_names"),
    [
        (
            "client",
            ("lxml", "paddleocr", "paddlepaddle-gpu", "paddlex"),
            ("opencv-python", "opencv-contrib-python"),
        ),
        (
            "server",
            ("paddlex", "torch", "vllm"),
            ("opencv-python", "opencv-contrib-python-headless"),
        ),
    ],
)
def test_rejects_multiple_opencv_distributions_in_one_environment(
    tmp_path: Path,
    environment: str,
    required: tuple[str, ...],
    opencv_names: tuple[str, ...],
) -> None:
    """同一 venv 只允许一个 OpenCV distribution owner。"""
    source = tmp_path / "source"
    source.mkdir()
    wheels = _paddle_wheel_paths(source, (*required, *opencv_names))

    with pytest.raises(StagingError, match="多个 OpenCV distribution"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment=environment,
        )


def test_rejects_duplicate_distribution_in_paddle_wheel_set(
    tmp_path: Path,
) -> None:
    """同名不同版本也不得让 pip 的安装顺序决定最终 runtime。"""
    source = tmp_path / "source"
    source.mkdir()
    wheels = (
        *_paddle_wheel_paths(source, ("lxml", "paddleocr", "paddlepaddle")),
        _write_named_minimal_wheel(source, "paddlex", version="1.0.0").relative_to(
            source,
        ),
        _write_named_minimal_wheel(source, "paddlex", version="2.0.0").relative_to(
            source,
        ),
    )

    with pytest.raises(StagingError, match="重复 distribution"):
        staging_module._validate_paddle_runtime_wheels(
            source,
            wheels,
            environment="client",
        )


@_CP312_WHEEL_FIXTURE_ONLY
def test_client_role_probe_rejects_missing_paddlex_extra(
    tmp_path: Path,
) -> None:
    """client 顶层 import 成功也不得掩盖 genai-client 缺失。"""
    source, spec = _make_sources(tmp_path)
    _write_named_minimal_wheel(
        source,
        "paddlex",
        paddlex_extras=("ocr", "ocr-core"),
    )

    with pytest.raises(StagingError, match="本地构建命令失败"):
        build_runtime_prefix(spec)


def test_rejects_wheel_without_production_canvas_before_target(tmp_path: Path) -> None:
    """缺失画布 worker 的旧 wheel 不能构建可启动的新版 prefix。"""
    source, spec = _make_sources(tmp_path)
    wheel = _write_minimal_wheel(source, include_canvas=False)
    with pytest.raises(StagingError, match="缺少文档画布组件"):
        build_runtime_prefix(
            replace(spec, wheels=(wheel.relative_to(source), *spec.wheels[1:])),
        )
    assert not spec.target.exists()


def test_rejects_runtime_and_core_version_drift_before_target(tmp_path: Path) -> None:
    """builder 不生成随后必被 host verifier 拒绝的版本漂移 prefix。"""
    _, spec = _make_sources(tmp_path)

    with pytest.raises(StagingError, match="与 core_version 完全一致"):
        build_runtime_prefix(replace(spec, runtime_version="9.9.9"))

    assert not spec.target.exists()


@_CP312_WHEEL_FIXTURE_ONLY
def test_rejects_host_wheel_that_cannot_self_verify(tmp_path: Path) -> None:
    """存在 host.py 但没有真实 verifier 的空壳 wheel 不能通过 staging。"""
    source, spec = _make_sources(tmp_path)
    empty_host = _write_minimal_wheel(source, empty_host=True)
    dependency_wheels = tuple(spec.wheels[1:])

    with pytest.raises(StagingError, match="安装自检输出无效"):
        build_runtime_prefix(
            replace(
                spec,
                wheels=(empty_host.relative_to(source), *dependency_wheels),
            ),
        )

    assert not spec.target.exists()


def test_rejects_wheel_replacing_control_python_before_pip_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恶意 .data/scripts/python 必须在再次执行解释器前失败关闭。"""
    source = tmp_path / "source"
    source.mkdir()
    wheel = _write_minimal_wheel(source, hijack_control_python=True)
    metadata_row = staging_module._read_wheel_metadata(wheel)
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    calls: list[tuple[str, ...]] = []
    original_run_checked = staging_module._run_checked

    def observed_run_checked(
        args: Sequence[str],
        *,
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(args))
        return original_run_checked(args, cwd=cwd)

    monkeypatch.setattr(staging_module, "_run_checked", observed_run_checked)

    with pytest.raises(StagingError, match="control Python 在 wheel 安装期间发生变化"):
        staging_module._create_control_environment(
            prefix=prefix,
            python_executable=Path(GUEST_PYTHON_EXECUTABLE),
            wheels=(metadata_row,),
        )

    assert len(calls) == 2
    assert not any(call[-1] == "check" for call in calls)
    assert not (prefix / "pip-check-executed").exists()


def test_control_pip_uses_private_wheel_snapshot_after_source_replacement(
    tmp_path: Path,
) -> None:
    """control source 在快照后被替换也不能改变真实 pip 安装字节。"""
    source = tmp_path / "source"
    source.mkdir()
    wheel = _write_minimal_wheel(source)
    metadata_row = staging_module._read_wheel_metadata(wheel)
    snapshot_root = tmp_path / "snapshots"
    snapshot_root.mkdir(mode=0o700)
    snapshots = staging_module._snapshot_wheel_set(
        (metadata_row,),
        snapshot_root,
        "control",
    )
    replacement = _write_minimal_wheel(
        tmp_path / "replacement",
        include_direct_url_resource=True,
    )
    os.replace(replacement, wheel)

    prefix = tmp_path / "prefix"
    prefix.mkdir()
    staging_module._create_control_environment(
        prefix=prefix,
        python_executable=Path(GUEST_PYTHON_EXECUTABLE),
        wheels=snapshots,
    )

    assert not (
        prefix
        / "runtime/control/lib/python3.12/site-packages/docrestore/direct_url.json"
    ).exists()


def test_paddle_role_probe_uses_snapshot_not_replaced_source(
    tmp_path: Path,
) -> None:
    """Paddle source 替换 payload 不能在 role import probe 中执行。"""
    source, spec = _make_sources(tmp_path)
    inputs = staging_module._validated_inputs(spec)
    snapshot_root = tmp_path / "snapshots"
    snapshot_root.mkdir(mode=0o700)
    snapshots = staging_module._snapshot_wheel_set(
        inputs.paddle_client_wheels,
        snapshot_root,
        "paddle-client",
    )
    paddlex_source = next(
        wheel.source_path
        for wheel in inputs.paddle_client_wheels
        if wheel.normalized_name == "paddlex"
    )
    marker = tmp_path / "replaced-paddlex-executed"
    replacement = _write_named_minimal_wheel(
        tmp_path / "replacement",
        "paddlex",
        import_marker=marker,
    )
    os.replace(replacement, paddlex_source)

    prefix = tmp_path / "prefix"
    prefix.mkdir()
    staging_module._create_python_environment(
        prefix=prefix,
        relative_path=staging_module.PADDLE_CLIENT_RELATIVE_PATH,
        python_executable=Path(GUEST_PYTHON_EXECUTABLE),
        wheels=snapshots,
    )

    assert not marker.exists()


def test_rejects_wheel_archive_path_traversal(tmp_path: Path) -> None:
    """恶意 wheel 不能借 pip 写出 control venv。"""
    source, spec = _make_sources(tmp_path)
    malicious = _write_minimal_wheel(source, traversal_member=True)

    with pytest.raises(StagingError, match="wheel 包含越界路径"):
        build_runtime_prefix(replace(spec, wheels=(malicious.relative_to(source),)))

    assert not spec.target.exists()


def test_rejects_missing_offline_wheel_dependency(tmp_path: Path) -> None:
    """pip check 必须阻止只有项目 wheel、依赖却未进入离线输入的 prefix。"""
    source, spec = _make_sources(tmp_path)
    incomplete = _write_minimal_wheel(source, requires_dist="missing-runtime>=1")

    with pytest.raises(StagingError, match="本地构建命令失败"):
        build_runtime_prefix(replace(spec, wheels=(incomplete.relative_to(source),)))

    assert not spec.target.exists()
    assert not tuple(spec.target.parent.glob(".runtime-prefix.staging-*"))
