# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""构造离线安装用的最小 wheel 和模型目录，共用只读字节，按测试独立落盘。"""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache
from io import BytesIO
import json
from importlib import metadata
import struct
import sys
import zipfile
from pathlib import Path

import pytest

from docrestore.runtime.dependencies import GUEST_PYTHON_EXECUTABLE
from docrestore.runtime.paddle_profile import (
    PADDLE_ARTIFACT_IDS,
    PADDLE_ARTIFACT_KEYS,
    PADDLE_ARTIFACT_REVISIONS,
    PADDLE_PROFILE_ID,
    PADDLE_PROFILE_REVISION,
    PADDLE_VL_PIPELINE_VERSION,
    PADDLE_VL_SERVER_MODEL_NAME,
)
from docrestore.runtime.staging import PaddleModelSource, StagingSpec


_CORE_VERSION = "1.2.3"
_FRONTEND_VERSION = "4.5.6"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_MODULES = (
    "config.py",
    "dependencies.py",
    "host.py",
    "manifest.py",
    "paddle_server_bootstrap.py",
    "paddle_profile.py",
    "state.py",
)
_SUPERVISOR_MODULES = (
    "__init__.py",
    "base.py",
    "ownership.py",
    "posix.py",
    "watchdog.py",
)


_CP312_WHEEL_FIXTURE_ONLY = pytest.mark.skipif(
    sys.implementation.cache_tag != "cpython-312",
    reason="完整 staging fixture 必须从当前 3.12 解释器重打 native wheel",
)


def _write_fake_safetensors(path: Path) -> None:
    data = b"data"
    header = json.dumps(
        {
            "weight": {
                "dtype": "F32",
                "shape": [1],
                "data_offsets": [0, len(data)],
            },
        },
        separators=(",", ":"),
    ).encode("utf-8")
    path.write_bytes(struct.pack("<Q", len(header)) + header + data)


def _materialize_paddle_model(model_root: Path, key: str) -> None:
    """写入满足 production 内容身份门禁的最小模型 fixture。"""
    if key != "vl-recognition":
        yaml_lines = ["Global:", f"  model_name: {PADDLE_ARTIFACT_IDS[key]}"]
        if key in {"structure-layout", "vl-layout"}:
            yaml_lines.append("arch: DETR")
        if key in {"canvas-text-detection", "text-detection"}:
            yaml_lines.extend(("PostProcess:", "  name: DBPostProcess"))
        if key in {"canvas-text-recognition", "text-recognition"}:
            yaml_lines.extend(
                (
                    "PostProcess:",
                    "  name: CTCLabelDecode",
                    "  character_dict:",
                    "  - a",
                ),
            )
        (model_root / "inference.yml").write_text(
            "\n".join(yaml_lines) + "\n",
            encoding="utf-8",
        )
        (model_root / "inference.json").write_text(
            json.dumps(
                {"base_code": {"magic": "pir"}, "program": {"regions": [{}]}},
            ),
            encoding="utf-8",
        )
        (model_root / "inference.pdiparams").write_bytes(b"parameters")
        return

    (model_root / "inference.yml").write_text(
        "Global:\n  model_name: PaddleOCR-VL-1.6-0.9B\n",
        encoding="utf-8",
    )
    for filename in (
        "configuration_paddleocr_vl.py",
        "image_processing_paddleocr_vl.py",
        "modeling_paddleocr_vl.py",
        "processing_paddleocr_vl.py",
    ):
        (model_root / filename).write_text("# model code\n", encoding="utf-8")
    processor_auto_map = {
        "AutoProcessor": "processing_paddleocr_vl.PaddleOCRVLProcessor",
    }
    json_payloads: dict[str, object] = {
        "config.json": {
            "architectures": ["PaddleOCRVLForConditionalGeneration"],
            "model_type": "paddleocr_vl",
            "auto_map": {
                "AutoConfig": "configuration_paddleocr_vl.PaddleOCRVLConfig",
                "AutoModel": (
                    "modeling_paddleocr_vl.PaddleOCRVLForConditionalGeneration"
                ),
                "AutoModelForCausalLM": (
                    "modeling_paddleocr_vl.PaddleOCRVLForConditionalGeneration"
                ),
            },
        },
        "tokenizer_config.json": {
            "auto_map": processor_auto_map,
            "processor_class": "PaddleOCRVLProcessor",
            "tokenizer_class": "LlamaTokenizer",
        },
        "processor_config.json": {
            "auto_map": processor_auto_map,
            "processor_class": "PaddleOCRVLProcessor",
        },
        "preprocessor_config.json": {
            "auto_map": {
                "AutoImageProcessor": (
                    "image_processing_paddleocr_vl.PaddleOCRVLImageProcessor"
                ),
                **processor_auto_map,
            },
            "processor_class": "PaddleOCRVLProcessor",
            "image_processor_type": "PaddleOCRVLImageProcessor",
        },
        "tokenizer.json": {"model": {"type": "BPE", "vocab": {"token": 0}}},
    }
    for filename, payload in json_payloads.items():
        (model_root / filename).write_text(
            json.dumps(payload),
            encoding="utf-8",
        )
    (model_root / "tokenizer.model").write_bytes(b"sentencepiece")
    _write_fake_safetensors(model_root / "model.safetensors")


def _record_identity(payload: bytes) -> tuple[str, str]:
    """生成 wheel/RECORD 使用的 urlsafe SHA-256 与十进制 size。"""
    encoded = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=")
    return f"sha256={encoded.decode('ascii')}", str(len(payload))


def _write_installed_distribution_wheel(root: Path, name: str) -> Path:
    """每次写入独立副本，篡改、截断和删除只影响当前用例。"""
    filename, payload = _installed_wheel(name)
    wheel = root / "dist" / filename
    wheel.parent.mkdir(parents=True, exist_ok=True)
    wheel.write_bytes(payload)
    return wheel


@lru_cache(maxsize=8)
def _installed_wheel(name: str) -> tuple[str, bytes]:
    """只复用同一解释器内固定安装的八个依赖，待测 wheel 仍逐例构造。"""
    distribution = metadata.distribution(name)
    wheel_metadata = distribution.read_text("WHEEL")
    assert wheel_metadata is not None
    tags = [
        line.removeprefix("Tag: ").strip()
        for line in wheel_metadata.splitlines()
        if line.startswith("Tag: ")
    ]
    assert tags
    wheel_name = name.replace("-", "_")
    filename = f"{wheel_name}-{distribution.version}-{tags[0]}.whl"
    files = distribution.files
    assert files is not None
    relative_files = [Path(str(relative)) for relative in files]
    dist_infos = {
        relative.parent
        for relative in relative_files
        if relative.name == "WHEEL" and relative.parent.name.endswith(".dist-info")
    }
    assert len(dist_infos) == 1
    dist_info = next(iter(dist_infos))
    generated_install_metadata = {
        dist_info / "INSTALLER",
        dist_info / "RECORD",
        dist_info / "REQUESTED",
        dist_info / "direct_url.json",
    }
    archived: list[tuple[str, str, str]] = []
    wheel = BytesIO()
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative_path in sorted(relative_files, key=str):
            if (
                ".." in relative_path.parts
                or "__pycache__" in relative_path.parts
                or relative_path.suffix == ".pyc"
                or relative_path in generated_install_metadata
            ):
                continue
            source = Path(str(distribution.locate_file(relative_path)))
            if source.is_file() and not source.is_symlink():
                archive.write(source, relative_path.as_posix())
                hash_value, size_value = _record_identity(source.read_bytes())
                archived.append(
                    (relative_path.as_posix(), hash_value, size_value),
                )
        record_name = (dist_info / "RECORD").as_posix()
        record = "".join(
            f"{path},{hash_value},{size_value}\n"
            for path, hash_value, size_value in sorted(archived)
        )
        archive.writestr(record_name, record + f"{record_name},,\n")
    return filename, wheel.getvalue()


def _runtime_host_payloads() -> dict[str, str]:
    """收集最小 wheel 中 host import 闭包所需源码。"""
    payloads: dict[str, str] = {}
    runtime_root = _PROJECT_ROOT / "backend/docrestore/runtime"
    for filename in _RUNTIME_MODULES:
        payloads[f"docrestore/runtime/{filename}"] = (
            runtime_root / filename
        ).read_text(encoding="utf-8")
    supervisor_root = _PROJECT_ROOT / "backend/docrestore/supervisor"
    for filename in _SUPERVISOR_MODULES:
        payloads[f"docrestore/supervisor/{filename}"] = (
            supervisor_root / filename
        ).read_text(encoding="utf-8")
    return payloads


def _write_minimal_wheel(
    root: Path,
    *,
    include_host: bool = True,
    include_canvas: bool = True,
    empty_host: bool = False,
    traversal_member: bool = False,
    requires_dist: str | None = None,
    include_direct_url_resource: bool = False,
    include_nested_license_material: bool = False,
    hijack_control_python: bool = False,
) -> Path:
    """直接生成不需 build/network 的最小 docrestore wheel fixture。"""
    wheel = root / "dist" / f"docrestore-{_CORE_VERSION}-py3-none-any.whl"
    wheel.parent.mkdir(parents=True, exist_ok=True)
    dist_info = f"docrestore-{_CORE_VERSION}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: docrestore\nVersion: {_CORE_VERSION}\n"
    if requires_dist is not None:
        metadata += f"Requires-Dist: {requires_dist}\n"
    payloads: dict[str, str] = {
        "docrestore/__init__.py": f'__version__ = "{_CORE_VERSION}"\n',
        "docrestore/examples/example.txt": "development example\n",
        "docrestore/runtime/__init__.py": "\n",
        "docrestore/tests/test_fixture.py": "FIXTURE = True\n",
        f"{dist_info}/METADATA": metadata,
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: DocRestore test\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
        f"{dist_info}/licenses/LICENSE.txt": "fixture license\n",
    }
    if include_direct_url_resource:
        payloads["docrestore/direct_url.json"] = "package resource\n"
    if include_nested_license_material:
        payloads[f"{dist_info}/licenses/examples/NOTICE.txt"] = (
            "nested license notice\n"
        )
    if hijack_control_python:
        payloads[f"docrestore-{_CORE_VERSION}.data/scripts/python"] = (
            "#!/bin/sh\nprintf executed > pip-check-executed\nexit 91\n"
        )
    if include_host and empty_host:
        payloads["docrestore/runtime/host.py"] = "def main() -> int:\n    return 0\n"
        payloads["docrestore/runtime/paddle_server_bootstrap.py"] = (
            _PROJECT_ROOT / "backend/docrestore/runtime/paddle_server_bootstrap.py"
        ).read_text(encoding="utf-8")
    elif include_host:
        payloads.update(_runtime_host_payloads())
    canvas_root = _PROJECT_ROOT / "backend/docrestore/canvas"
    if include_canvas:
        payloads.update({
            f"docrestore/canvas/{path.name}": path.read_text(encoding="utf-8")
            for path in canvas_root.glob("*.py")
        })
        payloads["docrestore/source_formats.py"] = (
            canvas_root.parent / "source_formats.py"
        ).read_text(encoding="utf-8")
    if traversal_member:
        payloads["../outside.py"] = "escaped = True\n"
    record_name = f"{dist_info}/RECORD"
    payloads[record_name] = "".join(
        f"{name},{hash_value},{size_value}\n"
        for name, payload in sorted(payloads.items())
        for hash_value, size_value in [_record_identity(payload.encode("utf-8"))]
    )
    payloads[record_name] += f"{record_name},,\n"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in sorted(payloads.items()):
            member = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            member.compress_type = zipfile.ZIP_DEFLATED
            member.external_attr = 0o100644 << 16
            archive.writestr(member, payload)
    return wheel


def _write_named_minimal_wheel(
    root: Path,
    name: str,
    *,
    version: str = "1.0.0",
    requires_dist: tuple[str, ...] = (),
    paddlex_extras: tuple[str, ...] = ("genai-client", "ocr", "ocr-core"),
    import_marker: Path | None = None,
) -> Path:
    """生成仅用于 staging 依赖角色测试的无外部依赖 wheel。"""
    normalized = name.replace("-", "_").replace(".", "_")
    import_name = (
        "paddle" if name in {"paddlepaddle", "paddlepaddle-gpu"} else normalized
    )
    dist_info = f"{normalized}-{version}.dist-info"
    wheel = root / "paddle-dist" / f"{normalized}-{version}-py3-none-any.whl"
    wheel.parent.mkdir(parents=True, exist_ok=True)
    payloads = {
        f"{import_name}/__init__.py": f'__version__ = "{version}"\n',
        f"{dist_info}/METADATA": (
            "Metadata-Version: 2.1\n"
            f"Name: {name}\n"
            f"Version: {version}\n"
            + "".join(
                f"Requires-Dist: {requirement}\n" for requirement in requires_dist
            )
        ),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: DocRestore Paddle staging test\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
        f"{dist_info}/licenses/LICENSE.txt": "fixture license\n",
    }
    if name == "flash-attn":
        payloads[f"{import_name}/__init__.py"] = (
            f'__version__ = "{version}"\n'
            "def flash_attn_func(*args, **kwargs):\n"
            "    return None\n"
            "def flash_attn_varlen_func(*args, **kwargs):\n"
            "    return None\n"
        )
        payloads.update(
            {
                "flash_attn/utils/testing.py": "RUNTIME_HELPER = True\n",
                "hopper/__init__.py": "\n",
                "hopper/test_flash_attn.py": "TEST_ONLY = True\n",
            },
        )
    if name == "paddlex":
        if import_marker is not None:
            payloads[f"{import_name}/__init__.py"] += (
                "from pathlib import Path\n"
                f"Path({str(import_marker)!r}).write_text('executed')\n"
            )
        payloads.update(
            {
                "paddlex/utils/__init__.py": "\n",
                "paddlex/utils/deps.py": (
                    "from importlib import metadata\n"
                    "def is_dep_available(name):\n"
                    "    try:\n"
                    "        metadata.version(name)\n"
                    "    except metadata.PackageNotFoundError:\n"
                    "        return False\n"
                    "    return True\n"
                    "def is_genai_engine_plugin_available(backend):\n"
                    "    return (backend == 'vllm-server' and "
                    "is_dep_available('vllm') and "
                    "is_dep_available('xformers') and "
                    "is_dep_available('flash-attn'))\n"
                    "def is_extra_available(name):\n"
                    f"    return name in {tuple(sorted(paddlex_extras))!r}\n"
                ),
                "paddlex/inference/__init__.py": (
                    "def load_pipeline_config(name):\n"
                    "    return {'pipeline_name': name}\n"
                ),
                "paddlex/inference/genai/__init__.py": "\n",
                "paddlex/inference/genai/server.py": (
                    "def get_arg_parser():\n    return None\n"
                ),
            },
        )
    if name == "paddleocr":
        payloads[f"{import_name}/__init__.py"] = (
            f'__version__ = "{version}"\n'
            "class PaddleOCR:\n"
            "    pass\n"
            "class PPStructureV3:\n"
            "    pass\n"
            "class PaddleOCRVL:\n"
            "    pass\n"
        )
    if name == "numpy":
        payloads.update(
            {
                "numpy/_core/__init__.py": "\n",
                "numpy/_core/tests/__init__.py": "\n",
                "numpy/_core/tests/_natype.py": "pd_NA = object()\n",
                "numpy/testing/__init__.py": (
                    "from numpy._core.tests._natype import pd_NA\n"
                ),
                "numpy/tests/test_development.py": "TEST_ONLY = True\n",
            },
        )
    if name == "vllm":
        payloads.update(
            {
                "vllm/entrypoints/__init__.py": "\n",
                "vllm/entrypoints/openai/__init__.py": "\n",
                "vllm/entrypoints/openai/api_server.py": (
                    "import numpy.testing\nSERVER_REGISTERED = True\n"
                ),
                "vllm/tests/test_development.py": "TEST_ONLY = True\n",
            },
        )
    record_name = f"{dist_info}/RECORD"
    payloads[record_name] = "".join(
        f"{path},{hash_value},{size_value}\n"
        for path, payload in sorted(payloads.items())
        for hash_value, size_value in [_record_identity(payload.encode("utf-8"))]
    )
    payloads[record_name] += f"{record_name},,\n"
    with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, payload in sorted(payloads.items()):
            member = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            member.compress_type = zipfile.ZIP_DEFLATED
            member.external_attr = 0o100644 << 16
            archive.writestr(member, payload)
    return wheel


def _make_sources(
    tmp_path: Path, *, package_resources: bool = False,
) -> tuple[Path, StagingSpec]:
    """创建一套完全本地的 staging 输入。"""
    source = tmp_path / "source"
    source.mkdir()
    wheel = _write_minimal_wheel(
        source, include_direct_url_resource=package_resources,
        include_nested_license_material=package_resources,
    )
    runtime_wheels = tuple(
        _write_installed_distribution_wheel(source, distribution)
        for distribution in (
            "annotated-types",
            "pydantic-core",
            "PyYAML",
            "typing-extensions",
            "typing-inspection",
            "pydantic",
        )
    )
    paddle_wheels = {
        name: _write_named_minimal_wheel(source, name)
        for name in (
            "flash-attn",
            "lxml",
            "numpy",
            "paddleocr",
            "paddlepaddle-gpu",
            "paddlex",
            "torch",
            "vllm",
            "xformers",
        )
    }
    paddle_wheels["paddlepaddle-gpu"] = _write_named_minimal_wheel(
        source,
        "paddlepaddle-gpu",
        requires_dist=("setuptools",),
    )
    paddle_wheels["setuptools"] = _write_named_minimal_wheel(
        source,
        "setuptools",
    )
    for name in ("markdown-it-py", "mdurl"):
        paddle_wheels[name] = _write_installed_distribution_wheel(source, name)

    frontend = source / "frontend-dist"
    assets = frontend / "assets"
    assets.mkdir(parents=True)
    (frontend / "index.html").write_text(
        '<!doctype html><script src="/assets/app.js"></script>\n',
        encoding="utf-8",
    )
    (assets / "app.js").write_text("globalThis.ready = true;\n", encoding="utf-8")
    (assets / "app.js.map").write_text('{"sources": ["private.ts"]}\n')

    lock = source / "frontend-package-lock.json"
    lock.write_text(
        json.dumps(
            {
                "name": "frontend",
                "version": _FRONTEND_VERSION,
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {
                        "name": "frontend",
                        "version": _FRONTEND_VERSION,
                    },
                },
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    workers = source / "workers"
    workers.mkdir()
    paddle = workers / "paddle_source.py"
    paddle.write_text("PROTOCOL = 'jsonl-v1'\n", encoding="utf-8")
    config = source / "configs" / "ppocr.yaml"
    config.parent.mkdir()
    config.write_text("backend: fixture\n", encoding="utf-8")

    model_sources: list[PaddleModelSource] = []
    for key in PADDLE_ARTIFACT_KEYS:
        model_root = source / "models" / key
        model_root.mkdir(parents=True)
        _materialize_paddle_model(model_root, key)
        (model_root / ".gitattributes").write_text(
            "*.safetensors filter=lfs diff=lfs merge=lfs -text\n",
            encoding="utf-8",
        )
        model_sources.append(
            PaddleModelSource(
                key=key,
                id=PADDLE_ARTIFACT_IDS[key],
                revision=PADDLE_ARTIFACT_REVISIONS[key],
                path=model_root.relative_to(source),
            ),
        )

    target = tmp_path / "output" / "runtime-prefix"
    target.parent.mkdir()
    spec = StagingSpec(
        source_root=source,
        target=target,
        wheels=(
            wheel.relative_to(source),
            *(item.relative_to(source) for item in runtime_wheels),
        ),
        paddle_client_wheels=tuple(
            paddle_wheels[name].relative_to(source)
            for name in (
                "lxml",
                "markdown-it-py",
                "mdurl",
                "paddleocr",
                "paddlepaddle-gpu",
                "paddlex",
                "setuptools",
            )
        ),
        paddle_server_wheels=tuple(
            paddle_wheels[name].relative_to(source)
            for name in (
                "flash-attn",
                "numpy",
                "paddlex",
                "setuptools",
                "torch",
                "vllm",
                "xformers",
            )
        ),
        paddle_models=tuple(model_sources),
        paddle_profile_id=PADDLE_PROFILE_ID,
        paddle_profile_revision=PADDLE_PROFILE_REVISION,
        paddle_server_model_name=PADDLE_VL_SERVER_MODEL_NAME,
        paddle_server_pipeline_version=PADDLE_VL_PIPELINE_VERSION,
        paddle_server_backend_config_name=config.name,
        frontend_dist=frontend.relative_to(source),
        frontend_lock=lock.relative_to(source),
        paddle_worker=paddle.relative_to(source),
        configs=(config.relative_to(source),),
        runtime_version=_CORE_VERSION,
        core_version=_CORE_VERSION,
        frontend_version=_FRONTEND_VERSION,
        source_revision="0123456789abcdef0123456789abcdef01234567",
        build_id="test-build-1",
        python_executable=Path(GUEST_PYTHON_EXECUTABLE),
    )
    return source, spec
