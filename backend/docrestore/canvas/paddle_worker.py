#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 lyty1997
# SPDX-License-Identifier: AGPL-3.0-or-later

"""画布前处理的隔离 PaddleOCR worker，按脚本路径启动时只加载本解释器的依赖。"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib
import importlib.metadata
import json
import os
import signal
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import cv2
import numpy as np

if TYPE_CHECKING or __package__:
    from docrestore.canvas.activity import Phase, Recorder
    from docrestore.canvas.private_cli import private_ocr_command, record_failure
else:
    from activity import Phase, Recorder
    from private_cli import private_ocr_command, record_failure

_STRUCTURE_MODELS = (
    "PP-DocLayout_plus-L",
    "PP-OCRv5_mobile_det",
    "PP-OCRv5_server_rec",
)
_GUARD_MODEL = "PP-DocLayoutV3"
_GUARD_LABELS = frozenset({"table", "image", "chart", "formula"})
_MODEL_FILES = ("inference.yml", "inference.json", "inference.pdiparams")


@dataclass(frozen=True)
class _Model:
    """一个实际加载的模型名和目录。"""

    name: str
    directory: Path


def _bindings(root: Path | None, explicit: list[list[str]]) -> dict[str, _Model]:
    """安装版要求完整四槽；独立对照沿用本地缓存中的实验模型。"""
    defaults = dict(
        zip(
            (
                "structure_layout",
                "canvas_text_detection",
                "canvas_text_recognition",
                "vl_layout",
            ),
            (*_STRUCTURE_MODELS, _GUARD_MODEL),
            strict=True,
        )
    )
    if not explicit:
        if root is None:
            raise ValueError("缺少画布前置的本地模型根或 profile 模型槽")
        return {slot: _Model(name, root / name) for slot, name in defaults.items()}
    models = {slot: _Model(name, Path(path)) for slot, name, path in explicit}
    if (
        set(models) != set(defaults)
        or len(explicit) != len(models)
        or any(not model.directory.is_absolute() for model in models.values())
    ):
        raise ValueError("画布前置需要完整、唯一且使用绝对路径的模型槽")
    return models


def _bind_parent(expected_pid: int) -> None:
    """Linux 上父进程消失时结束 worker，并检查启动竞争窗口。"""
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "无法设置父进程退出信号")
    if os.getppid() != expected_pid:
        raise RuntimeError("实验 worker 的父进程已退出")


def _runtime_info(device: str, models: tuple[_Model, ...]) -> dict[str, object]:
    """记录实际 worker 版本和模型文件，供候选图审计。"""
    versions = {}
    for distribution in (
        "numpy", "paddleocr", "paddlex", "paddlepaddle", "paddlepaddle-gpu",
    ):
        try:
            versions[distribution] = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            continue
    identities = {}
    for model in models:
        checksums = {}
        for filename in _MODEL_FILES:
            try:
                with (model.directory / filename).open("rb") as source:
                    checksums[filename] = hashlib.file_digest(
                        source, "sha256",
                    ).hexdigest()
            except FileNotFoundError:
                record_failure("model_missing")
                raise
            except OSError:
                record_failure("model_unreadable")
                raise
        identities[model.name] = checksums
    return {
        "python": sys.version.split()[0],
        "opencv": cv2.__version__,
        "device": device,
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "distributions": versions,
        "model_sha256": identities,
    }


def _result(value: Any) -> dict[str, Any]:
    """Paddle 结果没有类型标注；结构不符时退出而非伪装为空结果。"""
    data = value.json
    if not isinstance(data, dict):
        raise ValueError("Paddle 返回的 JSON 不是对象")
    result = data.get("res", data)
    if not isinstance(result, dict):
        raise ValueError("Paddle 返回的结果不是对象")
    return result


def _models(
    models: dict[str, _Model], device: str, stack: ExitStack
) -> tuple[Any, Any]:
    """显式使用本地权重，模型生命周期交由调用者管理。"""
    from paddleocr import LayoutDetection, PaddleOCR

    guard = models["vl_layout"]
    detector, recognizer = (
        models["canvas_text_detection"],
        models["canvas_text_recognition"],
    )
    layout = LayoutDetection(
        model_name=guard.name,
        model_dir=str(guard.directory),
        device=device,
        enable_mkldnn=False,
        cpu_threads=4,
    )
    stack.callback(layout.close)
    lines = PaddleOCR(
        text_detection_model_name=detector.name,
        text_detection_model_dir=str(detector.directory),
        text_recognition_model_name=recognizer.name,
        text_recognition_model_dir=str(recognizer.directory),
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        device=device,
        enable_mkldnn=False,
        cpu_threads=4,
        text_det_limit_side_len=1920,
        text_det_limit_type="max",
    )
    stack.callback(lines.close)
    return layout, lines


def _structure_model(models: dict[str, _Model], device: str, stack: ExitStack) -> Any:
    """使用本地 PP-StructureV3 生成版面和逐行结果，不加载表格等附加模型。"""
    from paddleocr import PPStructureV3

    config = importlib.import_module("paddlex.inference").load_pipeline_config(
        "PP-StructureV3",
    )
    config.update(
        use_doc_preprocessor=False,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_region_detection=False,
    )
    layout = models["structure_layout"]
    detector, recognizer = (
        models["canvas_text_detection"],
        models["canvas_text_recognition"],
    )
    model = PPStructureV3(
        paddlex_config=config,
        device=device,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
        use_table_recognition=False,
        use_formula_recognition=False,
        use_chart_recognition=False,
        use_seal_recognition=False,
        use_region_detection=False,
        layout_detection_model_name=layout.name,
        layout_detection_model_dir=str(layout.directory),
        text_detection_model_name=detector.name,
        text_detection_model_dir=str(detector.directory),
        text_recognition_model_name=recognizer.name,
        text_recognition_model_dir=str(recognizer.directory),
        text_det_limit_side_len=3072,
        text_det_limit_type="max",
        text_det_thresh=0.4,
        text_det_box_thresh=0.3,
        text_det_unclip_ratio=1.1,
        enable_mkldnn=False,
        cpu_threads=4,
    )
    stack.callback(model.close)
    return model


def _structure_evidence(
    model: Any, image: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Paddle 没有结构化类型标注；将坐标映射为 JSON 原生数值。"""
    data = _result(
        model.predict(
            image,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_table_recognition=False,
            use_formula_recognition=False,
            use_seal_recognition=False,
            use_chart_recognition=False,
            use_region_detection=False,
        )[0]
    )
    layout = [
        {
            "bbox": [int(v) for v in item["coordinate"]],
            "label": str(item["label"]),
            "score": float(item["score"]),
        }
        for item in data["layout_det_res"]["boxes"]
    ]
    ocr = data["overall_ocr_res"]
    lines = [
        {"bbox": [int(v) for v in box], "text": str(text), "score": float(score)}
        for box, text, score in zip(
            ocr["rec_boxes"],
            ocr["rec_texts"],
            ocr["rec_scores"],
            strict=True,
        )
    ]
    return layout, lines


def _guard_model(guard: _Model, device: str, stack: ExitStack) -> Any:
    """可选第二版面模型只作图表保留证据，不负责识别正文。"""
    from paddleocr import LayoutDetection

    model = LayoutDetection(
        model_name=guard.name,
        model_dir=str(guard.directory),
        device=device,
        enable_mkldnn=False,
        cpu_threads=4,
    )
    stack.callback(model.close)
    return model


def _guard_evidence(model: Any, image: Any) -> list[dict[str, Any]]:
    """只采纳与截图保护相关的标签；未知结构不得当作背景删除。"""
    data = _result(model.predict(image, batch_size=1, layout_nms=True)[0])
    return [
        {
            "bbox": [int(v) for v in item["coordinate"]],
            "label": str(item["label"]),
            "score": float(item["score"]),
        }
        for item in data["boxes"]
        if item["label"] in _GUARD_LABELS and float(item["score"]) >= 0.45
    ]


def _reusable(
    output: Path, images: list[Path], before: dict[str, object], plan_digest: str,
) -> set[str]:
    """只有此解释器能证明当轮的模型与运行时身份。临时文件不符时须重新推理。"""
    raw = (output / ".layout-plan").read_bytes()
    if hashlib.sha256(raw).hexdigest() != plan_digest:
        raise ValueError("画布重用计划在传递期间被替换")
    plan = json.loads(raw)
    if plan["worker"] != {k: v for k, v in before.items() if v is not None}:
        return set()
    hits = set()
    for image in images:
        expected = plan["inputs"].get(image.name)
        if expected is None:
            continue
        name = image.with_suffix(".json").name
        with image.open("rb") as f, (output / "reuse" / name).open("rb") as g:
            actual = [hashlib.file_digest(fp, "sha256").hexdigest() for fp in (f, g)]
        if actual == expected:
            hits.add(image.name)
    return hits


def _progress(progress: Path | None, index: int, total: int, *, reused: bool) -> None:
    if progress is not None:
        pending = progress.with_name(progress.name + ".tmp")
        pending.write_text(
            json.dumps({"completed": index, "total": total}), encoding="utf-8",
        )
        pending.replace(progress)
    action = "核验复用" if reused else "识别"
    print(f"版面与侧栏{action} {index}/{total}", flush=True)  # noqa: T201


@private_ocr_command()
def main() -> None:  # noqa: C901 — 同一进程加载、使用、释放一批页的模型。
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--model-root", type=Path)
    parser.add_argument(
        "--model", nargs=3, action="append", default=[], metavar=("SLOT", "NAME", "DIR")
    )
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--progress-file", type=Path)
    parser.add_argument("--activity-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--pipeline", choices=("layout-lines", "structure"), default="layout-lines"
    )
    parser.add_argument("--guard-layout-v3", action="store_true")
    parser.add_argument("--layout-plan", help=argparse.SUPPRESS)
    parser.add_argument("--verify-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--canvases", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.guard_layout_v3 and args.pipeline != "structure":
        raise ValueError("保护模型仅适用于 PP-Structure 实验")
    _bind_parent(args.parent_pid)
    images = sorted(args.input_dir.glob("*.png"))
    if not images:
        raise ValueError("候选目录为空")
    expected = None
    if args.canvases:
        payload = (args.output_dir / ".canvases").read_bytes()
        if hashlib.sha256(payload).hexdigest() != args.canvases:
            raise ValueError("画布回执不匹配")
        expected = json.loads(payload)
        if (not isinstance(expected, dict)
                or sorted(expected) != [p.name for p in images]):
            raise ValueError("画布批次与实际候选不一致")
    models = _bindings(args.model_root, args.model)
    active = (
        models["structure_layout" if args.pipeline == "structure" else "vl_layout"],
        models["canvas_text_detection"],
        models["canvas_text_recognition"],
    )
    active_models: tuple[_Model, ...] = active
    if args.guard_layout_v3:
        active_models = (*active, models["vl_layout"])
    activity = Recorder(args.activity_file)
    with activity.span(Phase.WEIGHTS):
        before = _runtime_info(args.device, active_models)
    hits: set[str] = set()
    produced: dict[str, str] = {}
    if args.layout_plan:
        identities = before["model_sha256"]
        if (not args.guard_layout_v3 or not isinstance(identities, dict)
                or len(identities) != len(active_models)):
            raise ValueError("画布重用缺少完整模型身份")
        with activity.span(Phase.CACHE):
            hits = _reusable(args.output_dir, images, before, args.layout_plan)
    infer = len(hits) < len(images)
    if args.verify_only and infer:
        # 这里仅有 CPU 许可，不能因为少命中一页就自动进入 CUDA 或模型加载。
        (args.output_dir / ".miss").touch(exist_ok=False)
        return
    if infer and args.device.startswith("gpu:"):
        # 只在需要推理时初始化 CUDA，禁止把不具备该设备的执行记为 GPU 结果。
        import paddle

        if (not paddle.device.is_compiled_with_cuda()
                or paddle.device.cuda.device_count() <= int(args.device.split(":")[1])):
            raise ValueError("Paddle 无法使用指定的画布 GPU")
    with ExitStack() as stack:
        if args.pipeline == "structure":
            structure = None
            if infer:
                with activity.span(Phase.PP_LOAD):
                    structure = _structure_model(models, args.device, stack)
                activity.executor(Phase.PP, structure)
            layout_model, line_model = None, None
        else:
            structure = None
            layout_model, line_model = _models(models, args.device, stack)
        guard_model = None
        if args.guard_layout_v3 and infer:
            with activity.span(Phase.GUARD_LOAD):
                guard_model = _guard_model(models["vl_layout"], args.device, stack)
            activity.executor(Phase.GUARD, guard_model)
        for index, path in enumerate(images, start=1):
            if path.name in hits:
                with activity.span(Phase.HIT, index):
                    _progress(args.progress_file, index, len(images), reused=True)
                continue
            with activity.span(Phase.PNG_READ, index):
                raw = path.read_bytes()
                input_sha256 = hashlib.sha256(raw).hexdigest()
                if expected is not None and expected[path.name] != input_sha256:
                    raise ValueError("识别前画布底图发生变化")
                image = cv2.imdecode(
                    np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR,
                )
            if image is None:
                raise ValueError("候选图片无法解码")
            if structure is not None:
                with activity.span(Phase.PP, index):
                    layout, lines = _structure_evidence(structure, image)
            else:
                if layout_model is None or line_model is None:
                    raise RuntimeError("版面与行识别模型未初始化")
                width = image.shape[1]
                layout_data = _result(
                    layout_model.predict(image, batch_size=1, layout_nms=True)[0]
                )
                layout = [
                    {
                        "bbox": [int(v) for v in item["coordinate"]],
                        "label": str(item["label"]),
                        "score": float(item["score"]),
                    }
                    for item in layout_data["boxes"]
                ]
                lines = []
                for offset, roi in (
                    (0, image[:, : round(width * 0.4)]),
                    (round(width * 0.6), image[:, round(width * 0.6) :]),
                ):
                    result = _result(line_model.predict(roi)[0])
                    for box, text, score in zip(
                        result["rec_boxes"],
                        result["rec_texts"],
                        result["rec_scores"],
                        strict=True,
                    ):
                        coords = [int(v) for v in box]
                        if len(coords) != 4:
                            raise ValueError("行框坐标数量错误")
                        coords[0] += offset
                        coords[2] += offset
                        lines.append(
                            {"bbox": coords, "text": str(text), "score": float(score)}
                        )
            guard_layout = []
            if guard_model is not None:
                with activity.span(Phase.GUARD, index):
                    guard_layout = _guard_evidence(guard_model, image)
            reply = json.dumps({
                "input_sha256": input_sha256, "layout": layout,
                "guard_layout": guard_layout, "lines": lines,
            }, ensure_ascii=False).encode()
            (args.output_dir / f"{path.stem}.json").write_bytes(reply)
            produced[path.name] = hashlib.sha256(reply).hexdigest()
            _progress(args.progress_file, index, len(images), reused=False)
    metadata_dir = args.output_dir / "runtime"
    metadata_dir.mkdir(mode=0o700)
    with activity.span(Phase.WEIGHTS):
        after = _runtime_info(args.device, active_models)
    if before != after:
        raise RuntimeError("实验过程中模型文件发生变化")
    if args.layout_plan:
        (metadata_dir / "hits.json").write_text(
            json.dumps(sorted(hits)), encoding="utf-8",
        )
    (metadata_dir / "metadata.json").write_text(
        json.dumps(before, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if args.canvases:
        # 按实际产出绑定，不能由之后的裁剪进程重新读取文件来推断原始结果。
        runtime = {k: v for k, v in before.items() if v is not None}
        identity = json.dumps([runtime, sorted(hits)], sort_keys=True).encode()
        (args.output_dir / ".received").write_bytes(json.dumps({
            "runtime": hashlib.sha256(identity).hexdigest(), "pages": produced,
        }).encode())


if __name__ == "__main__":
    main()
